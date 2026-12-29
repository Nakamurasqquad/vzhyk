"""Відео з Twitch, Kick і YouTube. Запис стріму не завантажується цілком: беруться звук, чат і шматки під самі кліпи.

Чат - список [[секунда, текст], ...]. Для повністю завантаженого відео він лежить поруч як <відео>.chat.json.
"""
import json
import re
import subprocess
import tempfile
import time
from bisect import bisect_left, bisect_right
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import cache
from pathlib import Path
from urllib.parse import urljoin

import numpy as np
from rich.markup import escape

from config import VIDEO_EXT, PipelineError
from media import FFMPEG, SR, hwaccel, probe, read_audio

LINKS = 24  # одночасних з'єднань: шматки дрібні, по одному вони йшли б у рази довше
TWITCH_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"  # відкритий ідентифікатор сайту Twitch, його ж використовує yt-dlp
COMMON = {
    "outtmpl": "%(title).80B [%(id)s].%(ext)s", "windowsfilenames": True, "noplaylist": True,
    "js_runtimes": {"deno": {}, "node": {}},  # YouTube вимагає JS-рушій
    "format_sort": ["res:1080", "fps:60", "vcodec:h264"],
    "quiet": True, "no_warnings": True, "noprogress": True,
}


class NoPieces(PipelineError):
    """Цей запис не можна брати шматками, лише завантажити цілком."""


class LiveNow(PipelineError):
    """Посилання веде на ефір, який ще триває, а не на запис."""
    page: dict


def chat_path(video: Path) -> Path:
    return video.with_name(video.stem + ".chat.json")


@cache
def _net():
    import urllib3
    return urllib3.PoolManager(maxsize=LINKS, timeout=30, retries=urllib3.Retry(
        6, backoff_factor=0.5, status_forcelist=(429, 500, 502, 503, 504), allowed_methods=None))


def _get(url: str, headers: dict | None = None, body: bytes | None = None) -> bytes | None:
    """None - такого файлу на сервері немає."""
    import urllib3
    try:
        r = _net().request("POST" if body else "GET", url, headers=headers, body=body)
    except urllib3.exceptions.HTTPError as e:
        raise PipelineError(f"Немає зв'язку з сервером відео: {type(e).__name__}") from e
    if r.status in (403, 404, 410):
        return None
    if r.status != 200:
        raise PipelineError(f"Сервер відео відповів {r.status}")
    return r.data


class Playlist:
    """Перелік шматків запису (HLS) із часом початку кожного."""

    def __init__(self, text: str, base: str):
        if "#EXT-X-ENDLIST" not in text and "#EXT-X-PLAYLIST-TYPE:EVENT" not in text:
            raise LiveNow("Це прямий ефір")
        heads = {urljoin(base, x) for x in re.findall(r'#EXT-X-MAP:.*?URI="([^"]+)"', text)}
        if "#EXT-X-KEY" in text or "BYTERANGE" in text or len(heads) > 1:
            raise NoPieces("незвичний формат запису")
        self.head = next(iter(heads), None)
        self.urls, self.starts, self.duration, length = [], [], 0.0, 0.0
        for line in map(str.strip, text.splitlines()):
            if line.startswith("#EXTINF:"):
                length = float(line[8:].split(",")[0])
            elif line and not line.startswith("#"):
                self.urls.append(urljoin(base, line))
                self.starts.append(self.duration)
                self.duration += length
        if not self.urls:
            raise NoPieces("запис порожній")

    def between(self, start: float, end: float) -> tuple[list[str], float]:
        """Шматки, що накривають проміжок, і секунда, з якої починається перший."""
        first = max(0, bisect_right(self.starts, start) - 1)
        return self.urls[first:max(first + 1, bisect_left(self.starts, end))], self.starts[first]


class LocalVideo:
    """Файл на диску."""

    def __init__(self, path: Path):
        self.path, self.name, self.info, self.channel = path, path.name, probe(path), ""

    def read(self, start: float, seconds: float) -> np.ndarray:
        return np.concatenate(list(read_audio(self.path, start, seconds)) or [np.zeros(0, np.float32)])

    def inputs(self, start: float, end: float, folder: Path) -> list:
        return [*hwaccel(), "-ss", start, "-t", round(end - start, 2), "-i", self.path, "-map", "0:v:0", "-map", "0:a:0"]

    def chat(self, seconds: float, enough: Callable) -> list | None:
        path = chat_path(self.path)
        return json.loads(path.read_text("utf-8")) if path.exists() else None


class Vod:
    """Запис на Twitch, Kick або YouTube, з якого беремо лише потрібні проміжки. Методи ті самі, що в LocalVideo."""

    def __init__(self, url: str, page: dict, path: Path, limit: float | None):
        self.url, self.page, self.path, self.name = url, page, path, path.name  # path - де лежав би повний файл
        self.limit, self.channel = limit, page_channel(page)
        self.links, self._playlists = ThreadPoolExecutor(LINKS), {}
        self.formats = page.get("requested_formats") or [page]
        # для пошуку моментів вистачає найлегшої доріжки; відео беремо, лише якщо окремого звуку немає
        sounds = [f for f in page["formats"] if f["protocol"].startswith("m3u8") and f.get("acodec") != "none"]
        self.sound = min(sounds, key=lambda f: (f.get("vcodec") != "none", f.get("tbr") or 0))
        duration = self._playlist(self.sound).duration
        self.info = {"width": self.formats[0]["width"], "height": self.formats[0]["height"],
                     "duration": min(duration, limit or duration), "audio": True}

    def _playlist(self, fmt: dict) -> Playlist:
        if fmt["url"] not in self._playlists:
            text = _get(fmt["url"], fmt.get("http_headers"))
            if text is None:
                raise NoPieces("запис недоступний")
            self._playlists[fmt["url"]] = Playlist(text.decode("utf-8", "replace"), fmt["url"])
        return self._playlists[fmt["url"]]

    def _piece(self, fmt: dict, start: float, end: float) -> tuple[bytes, float]:
        playlist = self._playlist(fmt)
        urls, first = playlist.between(start, end)
        head = [playlist.head] if playlist.head else []
        parts = list(self.links.map(lambda u: _get(u, fmt.get("http_headers")), head + urls))
        if not any(parts[len(head):]):
            raise NoPieces(f"сервер не віддає запис на {start / 60:.0f}-й хвилині")
        return b"".join(p or b"" for p in parts), first

    def read(self, start: float, seconds: float) -> np.ndarray:
        """Моно 16 кГц float32."""
        data, first = self._piece(self.sound, start, start + seconds)
        # aresample заповнює тишею шматки, яких бракує, щоб час не зсунувся; -ss після -i точний і для «голого» AAC
        r = subprocess.run([*FFMPEG, "-i", "pipe:0", "-map", "0:a:0", "-af", "aresample=async=1:first_pts=0",
                            "-ss", f"{start - first:.3f}", "-t", f"{seconds:.3f}", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"],
                           input=data, capture_output=True)
        if r.returncode:
            raise PipelineError(f"Не вдалося прочитати звук: {r.stderr.decode('utf-8', 'replace').strip()[-300:]}")
        return np.frombuffer(r.stdout, np.int16).astype(np.float32) / 32768

    def inputs(self, start: float, end: float, folder: Path) -> list:
        """Кладе потрібні шматки у folder. На YouTube відео і звук лежать окремо, тому входів може бути два."""
        pieces = [self._piece(f, start, end) for f in self.formats]
        base, args = min(first for _, first in pieces), []
        for n, (data, first) in enumerate(pieces):
            path = folder / f"{n}.part"
            path.write_bytes(data)
            args += [*(hwaccel() if n == 0 else ()), "-itsoffset", round(first - base, 3), "-i", path]
        return [*args, "-ss", round(start - base, 3), "-t", round(end - start, 2), "-map", "0:v:0", "-map", f"{len(pieces) - 1}:a:0"]

    def chat(self, seconds: float, enough: Callable) -> list | None:
        return None if self.limit else _chat(self.url, self.page, seconds, enough)  # для короткої проби чат не потрібен


def page_channel(page: dict) -> str:
    """Канал у записі twitch.tv/нік або kick.com/нік. Для інших сайтів порожньо."""
    site = {"TwitchVod": "twitch.tv", "TwitchStream": "twitch.tv", "Kick": "kick.com", "KickVOD": "kick.com"}.get(page["extractor_key"])
    return f"{site}/{page['uploader_id']}" if site and page.get("uploader_id") else ""


def open_page(url: str) -> tuple[dict, str]:
    """Опис відео від yt-dlp і назва файлу для нього."""
    import yt_dlp
    hls = "[protocol^=m3u8]"
    options = {**COMMON, "format": f"bv*{hls}+ba{hls}/b{hls}/bv*+ba/b"}
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            page = ydl.extract_info(url, download=False)
            if "entries" in page:
                raise PipelineError("Посилання має вести на одне відео, а не на плейлист")
            return page, Path(ydl.prepare_filename(page)).with_suffix(".mp4").name
    except yt_dlp.utils.DownloadError as e:
        if "not currently live" in str(e):
            raise PipelineError("Канал зараз не в ефірі") from e
        raise PipelineError(f"yt-dlp: {e}") from e


def open_vod(url: str, folder: Path, limit: float | None, log: Callable) -> Vod | None:
    """Готує запис до вибіркового читання. None - доведеться завантажувати цілком (або він уже лежить на диску)."""
    page, name = open_page(url)
    path = folder / name
    if any(path.with_suffix(x).exists() for x in VIDEO_EXT):
        return None
    try:
        if not all(f["protocol"].startswith("m3u8") for f in page.get("requested_formats") or [page]):
            raise NoPieces("сайт не ділить запис на шматки")
        vod = Vod(url, page, path, limit)
        vod.read(0, 1)
        return vod
    except LiveNow as e:
        e.page = page
        raise
    except NoPieces as e:
        log(f"[yellow]Узяти лише потрібне не вийшло ({escape(str(e))}), тому завантажую відео цілком. Це довше.[/]")
        return None


def download(url: str, folder: Path, test_seconds: int | None, log: Callable, progress: Callable) -> Path:
    """Завантажує відео цілком."""
    import yt_dlp
    from yt_dlp.utils import download_range_func

    def hook(d):
        if d["status"] == "downloading":
            progress(d.get("downloaded_bytes") or 0, d.get("total_bytes") or d.get("total_bytes_estimate"))

    options = {
        **COMMON, "format": "bv*+ba/b", "merge_output_format": "mkv", "outtmpl": str(folder / COMMON["outtmpl"]),
        "concurrent_fragment_downloads": 8, "progress_hooks": [hook],
    }
    if test_seconds:
        options["download_ranges"] = download_range_func(None, [(0, test_seconds)])
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=True)
    except yt_dlp.utils.DownloadError as e:
        raise PipelineError(f"yt-dlp: {e}") from e
    if not info.get("requested_downloads"):
        raise PipelineError("Посилання має вести на одне відео, а не на канал чи плейлист")
    video = Path(info["requested_downloads"][0]["filepath"])

    if not test_seconds:  # для перевірки рамки, шрифту і звуку чат не потрібен
        try:
            messages = _chat(url, info, info.get("duration") or 0)
        except Exception as e:  # чат лише покращує пошук, тому його збій не зупиняє конвеєр
            log(no_chat(e))
        else:
            chat_path(video).write_text(json.dumps(messages, ensure_ascii=False), "utf-8")
            log(f"Чат: {len(messages)} повідомлень")
    return video


def no_chat(error: Exception) -> str:
    return f"[yellow]Чат не завантажено ({escape(str(error))}). Шукаю моменти лише за звуком і мовою.[/]"


def list_clips(channel: str, period: str) -> list[dict]:
    """До 100 кліпів каналу (нік на Twitch або kick.com/нік), від найпопулярніших: id, url, title, view_count, duration."""
    import yt_dlp
    site, _, channel = channel.rpartition("/")
    if site == "kick.com":
        return _kick_clips(channel, period)
    period = {"24h": "24hr"}.get(period, period)  # на невідомий період yt-dlp мовчки віддає тиждень
    options = {"extract_flat": True, "playlistend": 100, "quiet": True, "no_warnings": True}
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(f"https://www.twitch.tv/{channel}/clips?filter=clips&range={period}", download=False)
    except yt_dlp.utils.DownloadError as e:
        raise PipelineError(f"Не вдалося отримати кліпи {channel}: {e}") from e
    return sorted(({**c, "channel": f"twitch.tv/{channel}"} for c in info["entries"]), key=lambda c: -(c.get("view_count") or 0))


def _ask_kick(path: str) -> dict:
    return json.loads(_get(f"https://{path}", {"Accept": "application/json"}) or b"{}")


def _kick_clips(nick: str, period: str) -> list[dict]:
    channel = _ask_kick(f"kick.com/api/v2/channels/{nick}").get("id")
    if not channel:
        raise PipelineError(f"Канал kick.com/{nick} не знайдено")
    found, cursor = [], ""
    period = {"24h": "day", "7d": "week", "30d": "month"}.get(period, period)
    while cursor is not None and len(found) < 100:
        page = _ask_kick(f"web.kick.com/api/v1/channels/{channel}/clips?sort=views&time={period}&cursor={cursor}").get("data") or {}
        found += [{"id": c["id"], "url": f"https://kick.com/{nick}/clips/{c['id']}", "channel": f"kick.com/{nick}",
                   "title": c["title"], "view_count": c["views_count"], "duration": c["duration"], "thumbnail": c["thumbnail_url"],
                   "timestamp": datetime.fromisoformat(c["created_at"]).timestamp()} for c in page.get("clips") or []]
        cursor = page.get("cursor")
    return found


def download_clip(clip: dict, folder: Path) -> Path:
    import yt_dlp
    source, name = clip["url"], "%(title).60B [%(id)s]"
    if source.startswith("https://kick.com/"):  # yt-dlp питає старий API Kick, а там немає кліпів, новіших за середину грудня 2026
        source = (_ask_kick(f"web.kick.com/api/v1/clips/{clip['id']}").get("data") or {}).get("playback_url")
        if not source:
            raise PipelineError("Kick не віддає цей кліп")
        name = yt_dlp.utils.sanitize_filename(f"{clip.get('title') or 'кліп'}"[:50] + f" [{clip['id']}]").replace("%", "%%")
    options = {
        # portrait-* - це вже обрізані Twitch версії, а нам потрібен повний кадр
        "format": "b[format_id!*=portrait]",
        "format_sort": ["res:1080", "fps:60"],
        "outtmpl": str(folder / name) + ".%(ext)s",
        "windowsfilenames": True, "quiet": True, "no_warnings": True, "noprogress": True,
    }
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            return Path(ydl.extract_info(source)["requested_downloads"][0]["filepath"])
    except yt_dlp.utils.DownloadError as e:
        raise PipelineError(f"yt-dlp: {e}") from e


def _chat(url: str, info: dict, seconds: float, enough: Callable = lambda: False) -> list:
    if info["extractor_key"].lower().startswith("twitch"):
        return twitch_chat(info["id"].lstrip("v"), int(seconds) + 1, enough)
    if info["extractor_key"] == "KickVOD":
        return kick_chat(info["channel_id"], info["timestamp"], int(seconds) + 1, enough)
    import yt_dlp
    if "live_chat" not in (info.get("subtitles") or {}):
        raise PipelineError("у цього відео немає запису чату")
    with tempfile.TemporaryDirectory() as tmp:
        options = {**COMMON, "skip_download": True, "writesubtitles": True, "subtitleslangs": ["live_chat"],
                   "outtmpl": str(Path(tmp, "chat.%(ext)s"))}
        with yt_dlp.YoutubeDL(options) as ydl:
            ydl.download([url])
        return parse_youtube(next(Path(tmp).glob("*.live_chat.json")).read_text("utf-8").splitlines())


def _ask_twitch(video: str, starts: list[int]) -> list[dict]:
    """Сторінки чату від кожної з названих секунд, усі одним запитом."""
    query = ("{video(id:%s){comments(contentOffsetSeconds:%d){edges{node{id contentOffsetSeconds "
             "message{fragments{text}}}}pageInfo{hasNextPage}}}}")
    body = json.dumps([{"query": query % (json.dumps(video), t)} for t in starts]).encode()
    for pause in (1, 3, 8, 0):
        answer = json.loads(_get("https://gql.twitch.tv/gql", {"Client-ID": TWITCH_ID}, body) or b"[]")
        pages = [((x.get("data") or {}).get("video") or {}).get("comments") for x in answer]
        if len(pages) == len(starts) and all(pages):
            return pages
        time.sleep(pause)  # сервер перевантажений або чату немає
    raise PipelineError("Twitch не віддає чат цього запису")


def twitch_chat(video: str, seconds: int, enough: Callable = lambda: False, ask: Callable = _ask_twitch,
                stride: int = 20, pace: float = 6, pause: float = 15) -> list:
    """Сторінка чату вміщує близько 60 повідомлень, тому читаємо відрізками по 5 хвилин, по 10 сторінок за запит.

    Відрізки просуваються по черзі. Коли enough каже, що чекати досить, непрочитане вважається звичайним: там стоять
    порожні повідомлення із середньою частотою цього відрізка, тож сплесків вони не додають і не ховають.
    Дуже жвавий чат читається вибірково: одна сторінка на stride секунд, проміжок до наступної заповнюють її копії.
    """
    # звідки читати далі, кінець відрізка, скільки разів поспіль порожньо, початок відрізка, скільки повідомлень у ньому є
    todo, found, known, waits = [(t, min(t + 300, seconds), 0, t, 0) for t in range(0, seconds, 300)], {}, None, 0
    refused = False
    while todo and not refused and not (enough() and (todo[0][2] or todo[0][0] > todo[0][3])):  # хоч по сторінці з кожного відрізка
        group, todo, empty, started = todo[:10], todo[10:], [], time.monotonic()
        for (at, end, tries, begin, count), page in zip(group, ask(video, [x[0] for x in group])):
            nodes = [e["node"] for e in page["edges"]]
            if not nodes:
                empty.append((at, end, tries + 1, begin, count))
                continue
            known, last = at, nodes[-1]["contentOffsetSeconds"]
            span, more = last - nodes[0]["contentOffsetSeconds"] + 1, page["pageInfo"]["hasNextPage"]
            after = min(max(last, at + stride), end) if more else last
            for node in nodes:
                text = "".join(f["text"] for f in (node["message"] or {}).get("fragments") or ())
                for second in range(node["contentOffsetSeconds"], max(after, last + 1), span):
                    found[node["id"], second] = [second, text]
                    count += second >= at
            if more and after < end:
                todo.append((after, end, 0, begin, count))
        # на часті запити Twitch відповідає порожніми сторінками без помилки: звіряємось із тією, де чат точно є
        while empty and known is not None and not ask(video, [known])[0]["edges"]:
            waits += 1
            refused = waits > 20 or enough()
            if refused:  # обходимось уже прочитаним
                break
            time.sleep(pause)
        todo += [x for x in empty if x[2] < 3 or refused]
        time.sleep(max(0, len(group) / pace - (time.monotonic() - started)))
    if not found:
        raise PipelineError("чат порожній")
    for at, end, _, begin, count in todo:
        for n in range(round(count * (end - at) / (at - begin)) if at > begin else 0):
            found[at, n] = [at + n * (at - begin) // count, ""]
    return sorted(m for m in found.values() if m[0] < seconds)


def _kick_page(channel: str, before: float) -> tuple[list[tuple], float | None]:
    """До 25 повідомлень (id, час, текст), написаних до названої миті, і мить, з якої читати давніші."""
    data = _ask_kick(f"web.kick.com/api/v1/chat/{channel}/history?cursor={round(before * 1e6)}").get("data")
    if data is None:
        raise PipelineError("Kick не віддає чат")
    return ([(m["id"], datetime.fromisoformat(m["created_at"]).timestamp(), m["content"]) for m in data["messages"]],
            int(data["cursor"]) / 1e6 if data.get("cursor") else None)


def kick_chat(channel: str, began: float, seconds: int, enough: Callable = lambda: False, ask: Callable = _kick_page) -> list:
    """Kick віддає чат від пізніших повідомлень до давніших, тому відрізки по 5 хвилин читаємо кожен зі свого кінця.

    Коли enough каже, що чекати досить, непрочитане вважається звичайним, як і в twitch_chat.
    """
    # початок відрізка, до якої секунди ще не прочитано, кінець відрізка, скільки повідомлень уже є
    todo, found = [(t, min(t + 300, seconds), min(t + 300, seconds), 0) for t in range(0, seconds, 300)], {}
    with ThreadPoolExecutor(8) as pool:
        while todo:
            pages, group, todo = pool.map(lambda x: ask(channel, began + x[1]), todo), todo, []
            for (begin, at, end, count), (messages, older) in zip(group, pages):
                fresh = {key: [when - began, text] for key, when, text in messages if begin <= when - began < end and key not in found}
                found |= fresh
                if older is not None and begin < older - began < at:
                    todo.append((begin, older - began, end, count + len(fresh)))
            if enough():
                break
    for begin, at, end, count in todo:
        for n in range(round(count * (at - begin) / (end - at))):
            found[begin, n] = [begin + n * (end - at) / count, ""]
    return sorted(found.values())


def parse_youtube(lines: list[str]) -> list:
    result = []
    for line in lines:
        replay = json.loads(line).get("replayChatItemAction", {})
        for action in replay.get("actions", []):
            item = action.get("addChatItemAction", {}).get("item", {}).get("liveChatTextMessageRenderer")
            if item:
                runs = item.get("message", {}).get("runs", [])
                text = "".join(r.get("text") or r.get("emoji", {}).get("shortcuts", [""])[0] for r in runs)
                result.append([int(replay["videoOffsetTimeMsec"]) / 1000, text])
    return result
