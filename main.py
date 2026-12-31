"""Конвеєр: стрім → чернетки → вертикальні ролики.

  python main.py --streamer nick --url "https://..."   нарізати чернетки зі стріму, не завантажуючи його цілком
  python main.py --streamer nick --url "kick.com/nick"  дивитися ефір і різати його, поки він іде (Twitch, Kick)
  python main.py --streamer nick                       нарізати файли з 01_input/nick
  python main.py --streamer nick --clips 7d            взяти найпопулярніші кліпи каналу twitch.tv/nick за тиждень
  python main.py --streamer nick --url "..." --auto 5  конвеєр: нарізати і одразу зібрати 5 найкращих
  python main.py --streamer nick --render              зібрати ролики з чернеток, що лишилися
  python main.py --streamer nick --test-mode           перші 5 хвилин, до 2 роликів, одразу з рендером

Вікно з редактором: studio.bat
"""
import argparse
import json
import re
import shutil
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import AbstractContextManager
from datetime import datetime
from pathlib import Path

import numpy as np
from rich.console import Console
from rich.markup import escape
from rich.progress import BarColumn, Progress, TaskProgressColumn, TextColumn, TimeElapsedColumn
from rich.table import Table
from rich.text import Text

import farm
import highlights
import keys
import live as broadcast
import render
import transcribe
from config import (LANGUAGES, ROOT, VIDEO_EXT, Audio, Dirs, Montage, PipelineError, Profile, Subtitles, Track, check_name,
                    full_channel, load_profile, locked, profile_of, save_json, save_video, unique_path, write_profile)
from download import LiveNow, LocalVideo, Vod, chat_path, download, download_clip, list_clips, open_vod
from media import probe, read_audio, run_ffmpeg, video_encoder
from words import say

TEST_SECONDS, TEST_CLIPS = 300, 2
PART_CLIPS = 3  # чернеток з однієї порції ефіру
SHORT_FILE = 180  # свій файл до 3 хвилин стає кліпом цілком, довший нарізається
WATCH = ROOT / "profiles" / "_watch.json"  # канали, де студія шукає популярні кліпи
FOUND = ROOT / "02_candidates" / "found.json"
FOUND_PER_CHANNEL = 8
POPULAR = ["buster", "stariy_bog", "evelone2004", "recrent", "leb1ga", "just_ns", "nix", "stray228", "ramzes",
           "gorgc", "quin69", "caseoh_", "jynxzi", "kaicenat", "tarik", "shroud", "kick.com/n1kki_fn"]
EVENTS = False  # --events: замість тексту друкуємо рядки JSON, їх читає студія (app.py)
console = Console()


def emit(event: str, **data) -> None:
    print(json.dumps({"event": event, **data}, ensure_ascii=False), flush=True)


def log(message: str) -> None:
    if EVENTS:
        level = next((name for tag, name in (("[red]", "error"), ("[yellow]", "warn"), ("[green]", "ok"))
                      if tag in message), "info")
        emit("log", text=Text.from_markup(message).plain.strip(), level=level)
    else:
        console.print(message, highlight=False)


class EventBar:
    """Та частина rich.Progress, яку використовує конвеєр, але з виводом подій."""

    def __init__(self):
        self.state, self.sent = {}, 0.0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def add_task(self, description: str, total: float | None) -> int:
        self.update(0, description=description, completed=0, total=total)
        return 0

    def update(self, _task: int, **fields) -> None:
        if "description" in fields:
            fields["description"] = Text.from_markup(fields["description"]).plain
        renamed = fields.get("description", self.state.get("description")) != self.state.get("description")
        self.state |= fields
        if renamed or time.monotonic() - self.sent > 0.2 or self.state["completed"] == self.state["total"]:
            self.sent = time.monotonic()
            emit("progress", **self.state)

    def track(self, items: list, description: str):
        self.add_task(description, len(items))
        for n, item in enumerate(items, 1):
            yield item
            self.update(0, completed=n)


def progress_bar() -> Progress | EventBar:
    return EventBar() if EVENTS else Progress(
        TextColumn("{task.description}"), BarColumn(), TaskProgressColumn(), TimeElapsedColumn(), console=console)


# --- Маніфест і правки -------------------------------------------------------

def load_manifest(dirs: Dirs) -> dict:
    return json.loads(dirs.manifest.read_text("utf-8")) if dirs.manifest.exists() else {}


def changing(dirs: Dirs) -> AbstractContextManager[dict]:
    return locked(dirs.manifest)


def update_clip(dirs: Dirs, wanted: str, **fields) -> None:
    with changing(dirs) as manifest:
        for clip in (c for entry in manifest.values() for c in entry["clips"] if clip_id(c) == wanted):
            clip.update(fields)


def clip_id(clip: dict) -> str:
    return clip.get("id") or clip["file"]


def load_edits(dirs: Dirs) -> dict:
    """Рішення зі студії: {id: {status, trim, words, subtitles, style, ad, audio, cuts, speed, inserts, texts, look, track}}. Конвеєр цей файл лише читає, тому записи не конфліктують."""
    path = dirs.candidates / "edits.json"
    edits = json.loads(path.read_text("utf-8")) if path.exists() else {}
    for edit in edits.values():  # перша версія студії зберігала для реклами лише секунду
        if isinstance(edit.get("ad"), float):
            edit["ad"] = {"at": edit["ad"]}
    return edits


# --- Чернетки ----------------------------------------------------------------

def analyse(videos: list[Path | Vod], dirs: Dirs, profile: Profile, test: bool, force: bool) -> int:
    """Нарізає чернетки. Повертає кількість відео з помилкою."""
    if test:
        save_json(dirs.manifest, {})  # тест завжди починає з чистого списку
    failed = 0
    for video in videos:
        if video.name in load_manifest(dirs) and not force:
            log(f"[dim]{escape(video.name)}: уже нарізано. Повторити: --force[/]")
            continue
        try:
            analyse_one(video, dirs, profile, test)
        except PipelineError as e:  # одне зіпсоване відео не зупиняє решту
            log(f"[red]{escape(video.name)}: {escape(str(e))}[/]")
            failed += 1
    return failed


def analyse_one(video: Path | Vod, dirs: Dirs, profile: Profile, test: bool) -> None:
    video = LocalVideo(video) if isinstance(video, Path) else video
    info = video.info
    if not info["audio"]:
        raise PipelineError("немає звуку")
    # старі чернетки цього відео прибираємо, щоб вони не змішалися з новими
    with changing(dirs) as manifest:
        for clip in manifest.pop(video.name, {}).get("clips", []):
            (dirs.candidates / clip["file"]).unlink(missing_ok=True)
    log(f"[bold]{escape(video.name)}[/] ({info['width']}x{info['height']}, {info['duration'] / 60:.0f} хв)")
    with progress_bar() as bar:
        task = bar.add_task("Підготовка", total=None)
        clips, total = highlights.find_and_cut(
            video, profile, dirs.candidates, TEST_SECONDS if test else None,
            TEST_CLIPS if test else profile.clips.max_count, log,
            lambda name, done, total: bar.update(task, description=name, completed=done, total=total))
    with changing(dirs) as manifest:
        manifest[video.name] = {"source": str(video.path), "channel": video.channel, "duration": info["duration"],
                                "curve": highlights.curve(total), "clips": clips}
    show(clips)


def watch(url: str, page: dict, dirs: Dirs, profile: Profile, test: bool, auto: int | None, voice: bool = False, exact: bool = False) -> int:
    """Ріже ефір, поки він іде. voice - збирати ролик, коли стример каже «кліп». exact - після auto роликів закінчити. Повертає кількість помилок."""
    if test:
        save_json(dirs.manifest, {})
    name = f"{say('Ефір')} {page.get('uploader_id') or page['id']} {datetime.now():%d.%m.%Y %H-%M}"
    failed, made, began, busy, whole = 0, 0, None, 0.0, np.zeros(0)
    entry = {"source": str(dirs.input / name), "clips": []}

    def important(message: str) -> None:
        if "[red]" in message or "[yellow]" in message:
            log(message)

    with broadcast.Broadcast(url, page, dirs.input / "_live", log) as cast:
        log(f"[bold]{escape(name)}[/]: дивлюся, перші моменти будуть за {broadcast.PART // 60} хв")
        while True:
            with progress_bar() as bar:
                task = bar.add_task("Дивлюся ефір", total=broadcast.PART)
                part = cast.next(lambda s: bar.update(task, completed=s))
                if not part:
                    break
                began = began or part.start
                shift = part.start - began
                try:
                    clips, total = highlights.find_and_cut(
                        part, profile, dirs.candidates, None, TEST_CLIPS if test else PART_CLIPS, important,
                        lambda name, done, total: bar.update(task, description=name, completed=done, total=total),
                        (max(part.span[0], busy - shift), part.span[1]), part.calls if voice else None)
                except PipelineError as e:  # одна невдала порція не зупиняє перегляд
                    log(f"[red]{escape(str(e))}[/]")
                    failed += 1
                    continue
                finally:
                    part.path.unlink(missing_ok=True)
            for clip in clips:
                clip |= {key: round(clip[key] + shift, 1) for key in ("start", "end", "peak")}
                busy = max(busy, clip["end"] + highlights.PRE)  # наступна порція не візьме той самий момент
            first = round(shift)
            whole = np.pad(whole, (0, max(0, first + len(total) - len(whole))))
            whole[first:first + len(total)] = np.maximum(whole[first:first + len(total)], total)
            with changing(dirs) as manifest:
                entry = manifest.setdefault(name, entry | {"channel": cast.channel, "clips": []})
                entry |= {"duration": len(whole), "curve": highlights.curve(whole)}
                entry["clips"] += clips
                drop_weak(entry, dirs, profile.clips.max_count)
            clips = [c for c in clips if c in entry["clips"]]
            log(f"[green]{datetime.fromtimestamp(part.start):%H:%M}: нових чернеток {len(clips)}, усього {len(entry['clips'])}[/]"
                if clips else f"{datetime.fromtimestamp(part.start):%H:%M}: спокійно")
            if test:
                return failed
            if exact:
                new = sorted(clips, key=lambda c: (bool(c.get("asked")), c["score"]), reverse=True)[:auto - made]
            else:
                rest = sorted((c for c in entry["clips"] if not c.get("asked")), key=lambda c: -c["score"])[:auto or 0]
                new = [c for c in clips if c.get("asked") or c in rest]
            if new:
                bad = render_all(dirs, profile, False, only={clip_id(c) for c in new})
                failed, made = failed + bad, made + len(new) - bad
            if exact and made >= auto:
                log(f"[green]Зібрано роликів: {made}. Далі ефір не дивлюся.[/]")
                return failed
    log(f"[green]Ефір закінчився, чернеток: {len(entry['clips'])}[/]")
    return failed


def drop_weak(entry: dict, dirs: Dirs, limit: int) -> None:
    """Ефір іде годинами, тому лишаємо limit найкращих чернеток. Ті, які вже правили, відібрали чи зібрали, не чіпаємо."""
    edits = load_edits(dirs)
    free = sorted((c for c in entry["clips"] if clip_id(c) not in edits and not c.get("rendered")), key=lambda c: -c["score"])
    for clip in free[limit:]:
        try:
            (dirs.candidates / clip["file"]).unlink(missing_ok=True)
        except PermissionError:  # саме його зараз дивляться
            continue
        entry["clips"].remove(clip)


def fetch_clips(streamer: str, period: str, dirs: Dirs, profile: Profile, test: bool) -> int:
    """Кладе топ кліпів каналу одразу в чернетки: момент уже вибрали глядачі. Повертає кількість помилок."""
    seen, channel = set() if test else seen_clips(streamer), full_channel(profile.channel or streamer)
    limit = TEST_CLIPS if test else profile.clips.max_count
    found = list_clips(channel, period)
    new = [c for c in found if c["id"] not in seen][:limit]
    if not new:
        raise PipelineError(f"Нових кліпів немає (за період знайдено {len(found)}, усі вже завантажені)" if found else
                            f"У {channel} немає кліпів за цей період, або такого каналу не існує")
    return take_clips(new, dirs, profile, test)


def seen_clips(streamer: str) -> set[str]:
    """Уже взяті кліпи каналу, зокрема відхилені: вдруге їх не пропонуємо."""
    path = ROOT / "04_archive" / streamer / "clips.txt"
    return set(path.read_text("utf-8").split()) if path.exists() else set()


def take_clips(new: list[dict], dirs: Dirs, profile: Profile, test: bool = False) -> int:
    """Завантажує кліпи Twitch і Kick у чернетки. Повертає кількість помилок."""
    if test:
        save_json(dirs.manifest, {})
    clips, failed, top = [], 0, max(c.get("view_count") or 0 for c in new) or 1
    with progress_bar() as bar:
        for item in bar.track(new, description="Завантаження і розпізнавання кліпів"):
            try:
                path = download_clip(item, dirs.candidates)
                audio = np.concatenate(list(read_audio(path)) or [np.zeros(transcribe.SR, np.float32)])
                words = transcribe.transcribe(audio, profile.language)
            except (PipelineError, OSError, ValueError, IndexError, RuntimeError) as e:  # один невдалий кліп не має зупиняти решту
                log(f"[red]{escape(item.get('title') or item['id'])}: {escape(str(e))}[/]")
                failed += 1
                continue
            views = item.get("view_count") or 0
            clip = {"id": uuid.uuid4().hex[:12], "file": path.name, "start": 0, "end": item.get("duration"),
                    "score": round(100 * views / top), "reasons": [f"{views} переглядів", item.get("title") or ""],
                    "url": item["url"], "text": " ".join(w["text"] for w in words), "words": words}
            with changing(dirs) as manifest:
                manifest[path.name] = {"source": str(path), "channel": full_channel(item["channel"]), "clips": [clip]}
            if not test:
                with (dirs.archive / "clips.txt").open("a", encoding="utf-8") as f:
                    f.write(item["id"] + "\n")
            clips.append(clip)
    if clips:
        show(clips)
    return failed


def take_file(video: Path, info: dict, dirs: Dirs, profile: Profile) -> None:
    """Свій короткий файл стає чернеткою цілком. Копіюємо: оригінал лишається в 01_input."""
    draft = unique_path(dirs.candidates / f"{video.stem}.mp4")
    part = draft.with_name(draft.stem + ".part.mp4")
    with progress_bar() as bar:
        bar.add_task("Додаю відео і розпізнаю мову", total=None)
        try:
            # збірці потрібна звукова доріжка, тому німому відео додаємо тишу
            silence = [] if info["audio"] else ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
            run_ffmpeg(["-i", video, *silence, "-map", "0:v:0", "-map", "0:a:0" if info["audio"] else "1:a", "-c:v", "copy",
                        "-c:a", "aac", "-b:a", "192k", "-t", info["duration"], "-movflags", "+faststart", part])
            part.replace(draft)
        finally:
            part.unlink(missing_ok=True)
        words = []
        if info["audio"]:
            audio = np.concatenate(list(read_audio(draft)) or [np.zeros(transcribe.SR, np.float32)])
            words = transcribe.transcribe(audio, profile.language)
    clip = {"id": uuid.uuid4().hex[:12], "file": draft.name, "start": 0, "end": info["duration"], "score": 100,
            "reasons": ["Свій файл"], "text": " ".join(w["text"] for w in words), "words": words}
    with changing(dirs) as manifest:
        manifest[video.name] = {"source": str(video), "duration": info["duration"], "clips": [clip]}
    if EVENTS:
        emit("added", added=clip["id"])
    log(f"[green]Відео додано: {escape(draft.name)}[/]")


def watched() -> list[str]:
    return json.loads(WATCH.read_text("utf-8")) if WATCH.exists() else POPULAR


def find_clips(period: str) -> None:
    """Збирає найпопулярніші кліпи зі списку каналів у found.json, звідки їх пропонує студія."""
    found, channels = [], watched()
    if not channels:
        raise PipelineError("Список каналів порожній. Додайте хоча б один.")
    with progress_bar() as bar, ThreadPoolExecutor(4) as pool:
        jobs = {pool.submit(list_clips, c, period): c for c in channels}
        task = bar.add_task("Шукаю кліпи на Twitch і Kick", total=len(jobs))
        for n, done in enumerate(as_completed(jobs), 1):
            bar.update(task, completed=n)
            channel = jobs[done]
            try:
                clips = done.result()
            except PipelineError as e:
                log(f"[yellow]{channel}: {escape(str(e))}[/]")
                continue
            if not clips:
                log(f"{channel}: за цей період кліпів немає")
            found += [{"id": c["id"], "url": c["url"], "channel": c["channel"], "title": c.get("title") or "",
                       "view_count": c.get("view_count") or 0, "duration": c.get("duration"), "timestamp": c.get("timestamp"),
                       "language": c.get("language") or "", "thumbnail": c.get("thumbnail") or ""}
                      for c in clips[:FOUND_PER_CHANNEL]]
    found.sort(key=lambda c: -c["view_count"])
    save_json(FOUND, {"at": datetime.now().isoformat(timespec="minutes"), "period": period, "clips": found})
    log(f"[green]Знайдено кліпів: {len(found)}[/]")


def take_found(ids: set[str], base: Profile, auto: bool, live: Path | None) -> int:
    """Розкладає вибрані знахідки по профілях їхніх стримерів. Новий профіль успадковує стиль поточного."""
    found = json.loads(FOUND.read_text("utf-8"))["clips"] if FOUND.exists() else []
    groups: dict[str, list[dict]] = {}
    for clip in found:
        name = profile_of(clip["channel"])
        if clip["id"] in ids and clip["id"] not in seen_clips(name):
            groups.setdefault(check_name(name), []).append(clip)
    if not groups:
        raise PipelineError("Ці кліпи вже взято або пошук оновився. Виберіть ще раз.")
    failed = 0
    for channel, clips in groups.items():
        if not (ROOT / "profiles" / f"{channel}.yaml").exists():
            # камера, ім'я і мова в кожного стримера свої
            write_profile(channel, base.model_copy(update={"webcam": None, "display_name": "", "language": None,
                                                           "channel": full_channel(clips[0]["channel"])}))
        profile, _ = load_profile(channel)
        dirs = Dirs(channel, False)
        before = set(load_manifest(dirs))
        failed += take_clips(clips, dirs, profile)
        best = best_clips(dirs, set(load_manifest(dirs)) - before, len(clips)) if auto else set()
        if best:
            failed += render_all(dirs, profile, False, only=best, live=live)
    if EVENTS:
        emit("taken", taken=list(groups))
    log(f"[green]Кліпи розкладено за стримерами: {', '.join(groups)}[/]")
    return failed


def feed(wanted: str, live: Path | None) -> int:
    """Наповнює чергу акаунта: шукає кліпи його стримерів за тиждень, збирає найкращі й ставить у розклад."""
    with farm.changing() as data:
        settings = farm.account(data, wanted)
        data["accounts"][wanted]["searched"] = datetime.now().isoformat(timespec="minutes")
    name, need, found = data["accounts"][wanted]["name"], farm.missing(data, wanted, datetime.now()), []
    if not need:
        log(f"[green]{escape(name)}: черга вже повна[/]")
        return 0
    with progress_bar() as bar:
        for streamer in bar.track(settings.streamers, description="Шукаю кліпи для акаунта"):
            profile, _ = load_profile(streamer)
            seen = seen_clips(streamer)
            try:
                found += [{**c, "streamer": streamer} for c in list_clips(full_channel(profile.channel or streamer), "7d") if c["id"] not in seen]
            except PipelineError as e:
                log(f"[yellow]{escape(streamer)}: {escape(str(e))}[/]")
    chosen, failed, added = farm.pick(found, farm.items_of(data, wanted), need, datetime.now()), 0, 0
    for item in chosen:
        streamer = item["streamer"]
        profile, _ = load_profile(streamer)
        dirs = Dirs(streamer, False)
        before = set(load_manifest(dirs))
        failed += take_clips([item], dirs, profile)
        fresh = best_clips(dirs, set(load_manifest(dirs)) - before, 1)
        if not fresh:
            continue
        failed += render_all(dirs, profile, False, only=fresh, live=live)
        clip = next(c for entry in load_manifest(dirs).values() for c in entry["clips"] if clip_id(c) in fresh)
        if clip.get("output"):
            title = farm.headline(item.get("title") or "", clip["words"], {i["title"] for i in farm.load()["queue"]})
            farm.add(wanted, streamer, clip["output"], title, item["channel"], probe(dirs.ready / clip["output"])["duration"], item.get("timestamp"))
            added += 1
    log(f"[green]{escape(name)}: додано в чергу {added}[/]" if added else f"[yellow]{escape(name)}: нових вдалих кліпів за тиждень немає[/]")
    return failed


def call_to_action(profile: Profile, words: list[dict]) -> str:
    """Типовий заклик - мовою самого кліпу: його слів і написів. Власний текст заклику не чіпаємо."""
    said = " ".join(w["text"] for w in words).lower()
    russian = len(re.findall("[ыэъё]", said)) > len(re.findall("[іїєґ]", said))
    return "Подписывайся на {name}!" if russian and profile.cta == Profile().cta else profile.cta


def show(clips: list[dict]) -> None:
    if not clips:
        log("[yellow]Яскравих моментів не знайдено. Зменшіть clips.min_score у профілі й запустіть з --force.[/]")
        return
    if EVENTS:
        log(f"[green]Чернеток: {len(clips)}[/]")
        return
    table = Table("Файл", "Час", "Оцінка", "Причина")
    for c in clips:
        table.add_row(escape(c["file"]), time.strftime("%H:%M:%S", time.gmtime(c["start"])), str(c["score"]),
                      escape("; ".join(c["reasons"])))
    console.print(table)


def detect(dirs: Dirs, wanted: str) -> int:
    """Шукає камеру для одного кліпу і повідомляє рамку, нічого не змінюючи."""
    for entry in load_manifest(dirs).values():
        for clip in entry["clips"]:
            if clip_id(clip) == wanted:
                cam = render.choose_webcam(footage(entry, dirs), Profile(), log)
                if EVENTS:
                    emit("webcam", webcam=cam.model_dump() if cam else None)
                return 0
    raise PipelineError("Такого кліпу немає")


def recognise(dirs: Dirs, language: str | None, only: str | None) -> None:
    """Розпізнає мовлення чернеток заново, вибраною мовою. Правлений у студії текст лежить окремо, його прибирає студія."""
    clips = [c for entry in load_manifest(dirs).values() for c in entry["clips"]
             if (not only or clip_id(c) == only) and (dirs.candidates / c["file"]).exists()]
    if not clips:
        raise PipelineError("Чернеток немає")
    with progress_bar() as bar:
        for clip in bar.track(clips, description="Субтитри"):
            audio = np.concatenate(list(read_audio(dirs.candidates / clip["file"])) or [np.zeros(transcribe.SR, np.float32)])
            words = transcribe.transcribe(audio, language)
            update_clip(dirs, clip_id(clip), words=words, language=language, text=" ".join(w["text"] for w in words))
    log(f"[green]Субтитри готові, кліпів: {len(clips)}[/]")


# --- Ролики ------------------------------------------------------------------

def footage(entry: dict, dirs: Dirs) -> list[Path]:
    """Де шукати камеру: у вихіднику, а якщо його на диску немає - в усіх чернетках із нього."""
    source, drafts = Path(entry["source"]), [dirs.candidates / c["file"] for c in entry["clips"]]
    return [source] if source.exists() else [d for d in drafts if d.exists()]


def choose_clips(entry: dict, edits: dict, dirs: Dirs, kept: bool, only: set[str] | None) -> list[dict]:
    """Що рендерити: названі кліпи (only), лише відібрані у студії (kept) або все невідхилене."""
    result = []
    for clip in entry["clips"]:
        status = edits.get(clip_id(clip), {}).get("status")
        if only:
            wanted = clip_id(clip) in only
        else:
            wanted = not clip.get("rendered") and (status == "keep" if kept else status != "reject")
        if wanted and (dirs.candidates / clip["file"]).exists():
            result.append(clip)
    return result


def render_all(dirs: Dirs, profile: Profile, test: bool, kept: bool = False, only: set[str] | None = None,
               live: Path | None = None, save: bool = False) -> int:
    """Рендерить чернетки. Повертає кількість помилок."""
    manifest, edits, failed, total = load_manifest(dirs), load_edits(dirs), 0, 0
    if not manifest:
        raise PipelineError("Немає чернеток. Спершу запустіть без --render.")
    log(f"Кодек: {video_encoder()[1]}")
    for name, entry in manifest.items():
        todo = choose_clips(entry, edits, dirs, kept, only)
        total += len(todo)
        source_failed, cam = 0, None
        if todo:
            cam = render.choose_webcam(footage(entry, dirs), profile, log)
        for clip in todo:
            video = f"{dirs.input.name}/{clip['file']}"
            if not keys.allowed(video):
                log("[red]Безплатні ролики закінчилися. Введіть ключ: шестерня вгорі праворуч → «Ліцензія»[/]")
                return failed + 1
            draft, started = dirs.candidates / clip["file"], time.monotonic()
            edit = edits.get(clip_id(clip), {})
            look = Subtitles.model_validate(profile.subtitles.model_dump() | edit.get("style", {}))
            track, path = Track.model_validate(profile.track.model_dump() | edit.get("track", {})), []
            out = dirs.ready / clip["file"]
            if only and clip.get("output"):
                out = dirs.ready / clip["output"]  # повторна збірка замінює свій попередній ролик
            elif not test:
                out = unique_path(out)
            try:
                info = probe(draft)
                begin, end = edit.get("trim") or (0, info["duration"])
                end = min(end, info["duration"])
                if end - begin < 1:
                    raise PipelineError("після обрізки лишилося менше секунди")
                montage, words = Montage.of(edit), edit.get("words", clip.get("words"))
                length = render.output_length(begin, end, montage)
                if track.enabled:
                    path = [] if cam else render.track_path(draft, track)
                    if not path:
                        log(f"[yellow]{escape(clip['file'])}: кадр за героєм не ввімкнено, "
                            + ("бо в ролику є блок вебкамери[/]" if cam else "бо облич не знайдено[/]"))
                banner = render.clip_ad(profile.ad, edit.get("ad"))[0]
                if banner and not (render.ADS / banner.file).is_file():  # прибрали з папки: автопошук через це не має ставати
                    log(f"[yellow]{escape(clip['file'])}: реклами «{escape(banner.file)}» вже немає в папці, ролик буде без неї[/]")
                    banner = None
                versions = [(out, edit.get("ad") if banner else False)]
                if not test and banner and farm.needs_clean():
                    (dirs.ready / farm.CLEAN).mkdir(exist_ok=True)
                    versions.insert(0, (dirs.ready / farm.CLEAN / out.name, False))
                with progress_bar() as bar:
                    task = bar.add_task(escape(clip["file"]), total=length * len(versions))
                    for n, (target, ad) in enumerate(versions):
                        slot = render.render(draft, info, profile.model_copy(update={
                            "subtitles": look, "track": track, "channel": entry.get("channel") or profile.channel, "cta": call_to_action(profile, [*(words or []), *edit.get("texts", [])])}), cam, target,
                                      lambda s: bar.update(task, completed=length * n + s),
                                      (begin, end), words, live,
                                      edit.get("subtitles"), ad, Audio(**edit.get("audio", {})), montage, path)
                saved = save_video(out, dirs.input.name) if save else None
            except (PipelineError, OSError, ValueError) as e:
                log(f"[red]{escape(clip['file'])}: {escape(str(e))}[/]")
                source_failed += 1
                continue
            if slot and slot["mode"] == "pause":
                length += slot["end"] - slot["start"]
            log(f"[green]✓[/] {escape(out.name)}: {length:.0f} с відео за {time.monotonic() - started:.0f} с"
                + (f", реклама з {slot['start']:.0f} с" if slot else ""))
            if not slot and banner:
                log(f"[yellow]{escape(out.name)}: реклама не вмістилася: перевірте її довжину й обрізку[/]")
            mark_ad(dirs, out.name, slot and slot["file"])
            keys.used(video)
            if saved:
                log(f"[green]Збережено: {escape(str(saved))}[/]")
            if not test:
                update_clip(dirs, clip_id(clip), rendered=True, output=out.name)
        failed += source_failed
        # студія архівує окремою командою, щоб ролик можна було поправити і зібрати ще раз
        if not (test or kept or only or source_failed):
            archive(dirs, entry)
            with changing(dirs) as manifest:
                manifest.pop(name, None)
    if (kept or only) and not total:
        raise PipelineError("Немає що збирати: відберіть кліпи, які ще не зібрані")
    return failed


def mark_ad(dirs: Dirs, name: str, ad: str | None) -> None:
    """Запам'ятовує, у яких роликах є реклама: про неї треба повідомити соцмережу."""
    path = dirs.ready / "ads.json"
    ads = json.loads(path.read_text("utf-8")) if path.exists() else {}
    if ads.get(name) != ad:
        ads[name] = ad
        save_json(path, {k: v for k, v in ads.items() if v})


def best_clips(dirs: Dirs, videos: set[str], count: int) -> set[str]:
    """Конвеєр: найкращі ще не зібрані кліпи з названих відео."""
    manifest, edits = load_manifest(dirs), load_edits(dirs)
    found = [c for name in videos & manifest.keys() for c in choose_clips(manifest[name], edits, dirs, False, None)]
    return {clip_id(c) for c in sorted(found, key=lambda c: -c["score"])[:count]}


def archive_done(dirs: Dirs) -> None:
    """Архівує відео, де кожен кліп зібрано або відхилено."""
    edits = load_edits(dirs)
    for name, entry in load_manifest(dirs).items():
        waiting = [c for c in entry["clips"] if not c.get("rendered") and (dirs.candidates / c["file"]).exists()
                   and edits.get(clip_id(c), {}).get("status") != "reject"]
        if waiting:
            log(f"{escape(name)}: ще не вирішено кліпів: {len(waiting)}")
            continue
        archive(dirs, entry)
        with changing(dirs) as manifest:
            manifest.pop(name, None)


def archive(dirs: Dirs, entry: dict) -> None:
    source = Path(entry["source"])
    drafts = dirs.archive / "drafts"
    drafts.mkdir(exist_ok=True)
    moves = [(source, dirs.archive), (chat_path(source), dirs.archive)]
    moves += [(dirs.candidates / c["file"], drafts) for c in entry["clips"]]
    for path, folder in moves:
        if path.exists():
            shutil.move(path, unique_path(folder / path.name))
    log(f"[dim]{escape(source.name)} → архів[/]")


def main() -> int:
    global EVENTS
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--streamer", required=True, help="нік, він же назва профілю")
    parser.add_argument("--url", help="посилання на запис Twitch, Kick чи YouTube або на канал, який зараз в ефірі")
    parser.add_argument("--clips", choices=["24h", "7d", "30d", "all"], metavar="24h|7d|30d|all",
                        help="узяти найпопулярніші кліпи каналу з профілю або Twitch-каналу з назвою --streamer")
    parser.add_argument("--auto", type=int, metavar="N", help="конвеєр: одразу зібрати N найкращих кліпів")
    parser.add_argument("--voice", action="store_true", help="в ефірі: коли стример каже «кліп», одразу зібрати ролик про останні пів хвилини")
    parser.add_argument("--render", action="store_true", help="зібрати ролики з чернеток")
    parser.add_argument("--test-mode", action="store_true", help="перші 5 хвилин, до 2 роликів, без архівування")
    parser.add_argument("--force", action="store_true", help="нарізати заново вже оброблені відео")
    # службові прапорці для студії
    for flag in ("--events", "--kept", "--archive", "--save", "--exact"):
        parser.add_argument(flag, action="store_true", help=argparse.SUPPRESS)
    for option in ("--words", "--language"):
        parser.add_argument(option, choices=["", *LANGUAGES], help=argparse.SUPPRESS)
    for option in ("--only", "--detect", "--live", "--find", "--take", "--file", "--farm"):
        parser.add_argument(option, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.clips and (args.url or args.render):
        parser.error("--clips не поєднується з --url і --render")
    if args.auto is not None and args.auto < 1:
        parser.error("--auto: щонайменше 1")
    EVENTS = args.events
    try:
        for tool in ("ffmpeg", "ffprobe"):
            if not shutil.which(tool):
                raise PipelineError(f"{tool} не знайдено в PATH")
        streamer, test = check_name(args.streamer), args.test_mode
        profile, created = load_profile(streamer)
        if args.language is not None:
            profile.language = args.language or None
        if args.exact:  # зайвих кліпів не беремо: узятий кліп удруге вже не пропонується
            profile.clips.max_count = args.auto if args.clips else max(args.auto, profile.clips.max_count)
        dirs = Dirs(streamer, test)
        if created:
            log(f"[yellow]Створено profiles/{streamer}.yaml з шаблону: впишіть рамку камери, колір і CTA.[/]")
        live = Path(args.live) if args.live else None
        if args.find:
            find_clips(args.find)
            return 0
        if args.take:
            return 1 if take_found(set(args.take.split(",")), profile, bool(args.auto), live) else 0
        if args.farm:
            return 1 if feed(args.farm, live) else 0
        if args.detect:
            return detect(dirs, args.detect)
        if args.words is not None:
            recognise(dirs, args.words or None, args.only)
            return 0
        if args.archive:
            archive_done(dirs)
            return 0
        if args.render:
            only = {args.only} if args.only else None
            return 1 if render_all(dirs, profile, test, args.kept, only, live, args.save) else 0

        videos, before = [], set(load_manifest(dirs))
        if args.file:
            video = dirs.input / Path(args.file).name
            info = probe(video)
            if info["duration"] <= SHORT_FILE:
                take_file(video, info, dirs, profile)
                return 0
            videos = [video]
        elif args.clips:
            failed = fetch_clips(streamer, args.clips, dirs, profile, test)
        elif args.url:
            with progress_bar() as bar:
                task, limit, page = bar.add_task("Відкриваю запис", total=None), TEST_SECONDS if test else None, None
                try:
                    videos = [open_vod(args.url, dirs.download, limit, log) or download(
                        args.url, dirs.download, limit, log,
                        lambda done, total: bar.update(task, description="Завантаження", completed=done, total=total))]
                except LiveNow as e:
                    page = e.page
            if page:
                failed = watch(args.url, page, dirs, profile, test, args.auto, args.voice, args.exact)
                if not test:
                    return 1 if failed else 0
        else:
            videos = sorted(p for p in dirs.input.iterdir() if p.suffix.lower() in VIDEO_EXT)
            if not videos:
                raise PipelineError(f"Покладіть .mp4 або .mkv у {dirs.input} чи передайте --url")
            videos = videos[:1] if test else videos
        if videos:
            failed = analyse(videos, dirs, profile, test, args.force)
        if test:
            return 1 if failed or render_all(dirs, profile, test, live=live) else 0
        if args.auto:
            best = best_clips(dirs, {v.name for v in videos} or set(load_manifest(dirs)) - before, args.auto)
            if best:
                failed += render_all(dirs, profile, False, only=best, live=live)
                log("[green]Ролики зібрано: вони чекають у вкладці «Готове»[/]")
            else:
                log("[yellow]Нових кліпів для збірки немає[/]")
        elif not EVENTS:
            log(f"\nВидаліть невдалі чернетки з {escape(str(dirs.candidates))}, потім: "
                f"[bold]run.bat --streamer {streamer} --render[/]")
        return 1 if failed else 0
    except PipelineError as e:
        log(f"[red]Помилка:[/] {escape(str(e))}")
        return 1
    except KeyboardInterrupt:
        log("\nЗупинено.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
