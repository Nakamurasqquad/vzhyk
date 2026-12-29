"""Прямий ефір: запис іде порціями по кілька хвилин, і кожну можна різати, поки пишеться наступна.

Сусідні порції перекриваються, а кожна мить, де може бути пік, належить лише одній із них: момент на межі
не розрізається навпіл і не береться двічі.
"""
import ctypes
import re
import shutil
import socket
import ssl
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
from urllib.parse import urljoin

from config import PipelineError
from download import LocalVideo, _get, kick_chat, open_page, page_channel
from media import hwaccel

PART = 300        # секунд нового в одній порції
OVERLAP = 75      # скільки порція повторює з кінця попередньої
EDGE = 20         # на стільки від початку повтореного піки ще належать попередній порції
CALLS = 15        # на стільки пізніше за піки ділимо між порціями слово «кліп»
SHORTEST = 45     # коротші уривки між рекламою не розглядаємо
WAITING = 5       # скільки порцій може чекати нарізки, поки не почнемо їх пропускати
RETRIES = 4       # скільки разів поспіль, раз на 30 с, перевіряємо, чи ефір справді скінчився


def segments(text: str, base: str) -> tuple[str | None, list[tuple[float, float, str]]]:
    """Заголовний шматок (якщо він є) і шматки ефіру: час, тривалість, адреса. Рекламу Twitch пропускаємо."""
    head = re.search(r'#EXT-X-MAP:.*?URI="([^"]+)"', text)
    result, when, length, title = [], None, 0.0, ""
    for line in map(str.strip, text.splitlines()):
        if line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            when = datetime.fromisoformat(line[25:]).timestamp()
        elif line.startswith("#EXTINF:"):
            length, title = float(line[8:].split(",")[0]), line.partition(",")[2]
        elif line and not line.startswith("#"):
            if when is None or "#EXT-X-KEY" in text:
                raise PipelineError("незвичний формат ефіру")
            if not title.startswith("Amazon"):
                result.append((when, length, urljoin(base, line)))
            when += length
    return head and urljoin(base, head[1]), result


class Part(LocalVideo):
    """Порція ефіру: файл на диску і чат за той самий час."""

    def __init__(self, path: Path, start: float, end: float, span: tuple[float, float], channel: str, chat: Callable):
        super().__init__(path)
        self.info["duration"] = end - start  # у шматків fMP4 тривалість у файлі рахується від початку ефіру
        self.start, self.span, self.channel, self._chat = start, span, channel, chat
        self.calls = self.calls_in(span)

    @staticmethod
    def calls_in(span: tuple[float, float]) -> tuple[float, float]:
        """Де в цій порції слухати «кліп». Слово - про те, що вже минуло, тому межу зсуваємо: перед ним має лишитися досить запису."""
        return span[0] + CALLS if span[0] else 0, span[1] + CALLS

    def inputs(self, start: float, end: float, folder: Path) -> list:
        early = max(0, start - 8)  # у потоці MPEG-TS перемотка стає не на опорний кадр, і кліп починався б без картинки
        return [*hwaccel(), "-ss", early, "-i", self.path, "-ss", round(start - early, 2), "-t", round(end - start, 2),
                "-map", "0:v:0", "-map", "0:a:0"]

    def chat(self, seconds: float, enough: Callable) -> list | None:
        return self._chat(self.start, seconds, enough)


class Broadcast:
    """Пише ефір в окремому потоці. Порції забирає next()."""

    def __init__(self, url: str, page: dict, folder: Path, log: Callable):
        self.url, self.folder, self.log = url, folder, log
        self.channel, self.nick = page_channel(page), page.get("uploader_id") or page["id"]
        self.chat_id, self.said = page.get("channel_id"), []
        self.parts, self.stop, self.error = Queue(), Event(), None
        self.file, self.end = None, 0.0
        self._use(page)

    def _use(self, page: dict) -> None:
        if page.get("requested_formats"):
            raise PipelineError("Цей ефір іде окремими потоками звуку й відео, так записувати ще не вмію")
        self.source, self.headers = page["url"], page.get("http_headers")

    def __enter__(self):
        shutil.rmtree(self.folder, ignore_errors=True)  # лишки запису, який зупинили посередині
        self.folder.mkdir(parents=True)
        self.threads = [Thread(target=self._record, daemon=True)]
        if self.channel.startswith("twitch"):
            self.threads.append(Thread(target=self._listen, daemon=True))
        for thread in self.threads:
            thread.start()
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)  # поки пишемо, комп'ютер не засинає
        return self

    def __exit__(self, *_):
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
        self.stop.set()
        self.threads[0].join(40)
        shutil.rmtree(self.folder, ignore_errors=True)

    def next(self, progress: Callable) -> Part | None:
        """Чекає на готову порцію. None - ефір закінчився."""
        while True:
            try:
                item = self.parts.get(timeout=1)
            except Empty:
                progress(min(PART, self.end - self.fresh) if self.file else 0)
                continue
            if item:
                return Part(*item, self.channel, self._chat)
            if self.error:
                raise self.error
            return None

    # --- Відео ---------------------------------------------------------------

    def _record(self) -> None:
        try:
            quiet, tries, text = time.monotonic(), 0, ""
            while not self.stop.wait(2):
                try:
                    last, text = text, (_get(self.source, self.headers) or b"").decode("utf-8", "replace")
                    if text != last and text.rpartition("#EXTINF:")[2].partition(",")[2].startswith("Amazon"):
                        quiet = time.monotonic()  # іде реклама: якщо перевідкрити ефір, вона почнеться спочатку
                    head, found = segments(text, self.source)
                    for when, length, url in found:
                        if when < self.end - 0.5 or self.stop.is_set():
                            continue
                        data = _get(url, self.headers)
                        if data:  # інакше шматок пропав, і далі почнеться нова порція
                            if not self.file:
                                self.head = head and _get(head, self.headers) or b""
                            self._add(when, length, data)
                            quiet, tries = time.monotonic(), 0
                    over = "#EXT-X-ENDLIST" in text
                except PipelineError as e:
                    if "незвичний" in str(e):
                        raise
                    over = False  # зв'язок пропав: пробуємо далі
                if over or time.monotonic() - quiet > 30:
                    quiet, tries = time.monotonic(), tries + 1
                    if tries > RETRIES:
                        break
                    try:
                        self._use(open_page(self.url)[0])  # та сама адреса могла застаріти
                    except PipelineError:
                        self.stop.wait(30)
            self._finish()
        except Exception as e:
            self.error = e if isinstance(e, PipelineError) else PipelineError(f"запис ефіру перервався: {e!r}")
        self.parts.put(None)

    def _open(self, when: float, tail: bytes = b"", fresh: float | None = None) -> None:
        """fresh - звідки починається нове, якщо порція продовжує попередню."""
        self.path, self.begin = self.folder / f"{self.nick} {datetime.fromtimestamp(when):%d.%m %H-%M-%S}.ts", when
        self.fresh, self.lead, self.marks = fresh or when, EDGE if fresh else 0, []
        self.file = self.path.open("wb")
        self.file.write(self.head + tail)

    def _add(self, when: float, length: float, data: bytes) -> None:
        if self.file and when - self.end > 1:  # реклама або обрив зв'язку: через розрив кліп не ріжемо
            self._finish()
        if not self.file:
            self._open(when)
        self.marks.append((when, self.file.tell()))
        self.file.write(data)
        self.end = when + length
        if self.end - self.fresh >= PART:
            start, offset = next(m for m in self.marks if m[0] >= self.end - OVERLAP - 0.01)
            again = [(when, at - offset + len(self.head)) for when, at in self.marks if at >= offset]
            self.file.flush()
            with self.path.open("rb") as f:
                f.seek(offset)
                tail = f.read()
            self._finish(self.end - start)
            self._open(start, tail, self.end)
            self.marks = again

    def _finish(self, again: float = 0) -> None:
        """Закриває порцію. again - скільки секунд із її кінця повторить наступна."""
        if not self.file:
            return
        self.file.close()
        self.file, length = None, self.end - self.begin
        if length >= SHORTEST and self.parts.qsize() < WAITING:
            self.parts.put((self.path, self.begin, self.end, (self.lead, length - max(0, again - EDGE))))
            return
        self.path.unlink()
        if length >= SHORTEST:
            self.log("[yellow]Комп'ютер не встигає за ефіром: частину моментів пропущено[/]")

    # --- Чат -----------------------------------------------------------------

    def _chat(self, start: float, seconds: float, enough: Callable) -> list | None:
        if self.channel.startswith("kick"):
            return kick_chat(self.chat_id, start, int(seconds) + 1, enough)
        if not self.channel:
            return None
        return [[when - start, text] for when, text in self.said if start <= when < start + seconds]

    def _listen(self) -> None:
        """Чат Twitch можна читати без входу, під гостьовим ніком."""
        while not self.stop.is_set():
            try:
                with socket.create_connection(("irc.chat.twitch.tv", 6697), 15) as raw, \
                        ssl.create_default_context().wrap_socket(raw, server_hostname="irc.chat.twitch.tv") as irc:
                    irc.sendall(f"CAP REQ :twitch.tv/tags\r\nNICK justinfan{time.time_ns() % 90000 + 10000}\r\n"
                                f"JOIN #{self.nick.lower()}\r\n".encode())
                    irc.settimeout(400)  # Twitch надсилає PING раз на 5 хвилин
                    for line in irc.makefile("r", encoding="utf-8", errors="replace"):
                        if self.stop.is_set():
                            return
                        if line.startswith("PING"):
                            irc.sendall(line.replace("PING", "PONG", 1).encode())
                        elif said := chat_line(line):
                            self.said.append(said)
            except OSError:
                self.stop.wait(10)


def chat_line(line: str) -> tuple[float, str] | None:
    """Час за годинником Twitch і текст повідомлення."""
    m = re.match(r"@\S*?tmi-sent-ts=(\d+)\S* :\S+ PRIVMSG #\S+ :(.*)", line)
    return (int(m[1]) / 1000, m[2].strip()) if m else None
