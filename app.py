"""Вжик: локальне вікно для відбору, редагування і публікації кліпів. Запуск: studio.bat

Сервер слухає лише 127.0.0.1. Важку роботу виконує main.py окремим процесом, тому її можна зупинити,
а відеопам'ять звільняється одразу після завершення.
"""
import base64
import ctypes
import hashlib
import html
import json
import math
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from datetime import datetime
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, parse_qs

import numpy as np
import yaml

import buffer_api
import farm
import keys
import phone
import roster
import youtube
from config import (ADS, INSERT_EXT, INSERTS, LANGUAGES, MUSIC, ROOT, VIDEO_EXT, Ad, Audio, Dirs, Montage, PipelineError,
                    Profile, Subtitles, Track, channel_of, check_name, load_profile, full_channel, profile_of,
                    change_settings, save_dir, save_video, settings, unique_path, write_profile)
from main import FOUND, WATCH, clip_id, load_edits, load_manifest, save_json, seen_clips, watched
from media import FFMPEG, probe, read_audio
from render import BADGE, BADGES, SWEAR, stops, track_path
from words import LANGS, language, say, translated

PORT = 47321
VERSION = 13  # вікно звіряє, чи сервер не старіший за нього
HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
CHUNK = 4 * 1024 * 1024
IDLE_EXIT = 180  # секунд без запитів від вікна
MAX_UPLOAD = 20 * 1024 ** 3
# куди вікно може додавати файли і які саме
UPLOADS = {"inserts": (INSERTS, INSERT_EXT), "ads": (ADS, (".mp4",)), "music": (MUSIC, (".mp3", ".m4a", ".wav"))}
LIVE = ROOT / "02_candidates" / "live.jpg"
THUMBS = ROOT / "02_candidates" / "_thumbs"
BRAND = {"/mark.png": "image/png", "/vzhyk.ico": "image/x-icon"}
PHOTO = ROOT / "profiles" / "_background.jpg"  # фото на фон вікна
# Вигляд вікна у відсотках, розмиття в пікселях: початкове значення і межі, у яких текст ще можна прочитати
LOOK = {"clear": (45, 0, 85), "blur": (18, 0, 40), "dim": (50, 0, 90)}
KEEP = {"Cache-Control": "private, max-age=604800, immutable"}  # в адресі є відбиток або час файлу: інша картинка матиме іншу адресу
PLATFORMS = {
    "tiktok": "https://www.tiktok.com/tiktokstudio/upload",
    "instagram": "https://www.instagram.com/",
    "youtube": "https://www.youtube.com/upload",
    "threads": "https://www.threads.com/intent/post?text={text}",
    "x": "https://x.com/intent/post?text={text}",
}
files_lock = threading.Lock()
upload_lock = threading.Lock()
CASTERS = ("streamlabs obs.exe", "streamlabs desktop.exe", "obs64.exe")
pilot = {"text": "", "sent": 0, "size": 0}  # що зараз робить автопілот акаунтів
wake = threading.Event()
leaving = threading.Event()
drawing = threading.Semaphore(4)  # скільки кадрів для списків ffmpeg готує водночас
track_lock = threading.Lock()  # поки повзунок рухають, обличчя в кліпі шукаємо один раз
upload = {"id": 0, "running": False}
last_seen = time.monotonic()


class Conflict(Exception):
    pass


def remove_parts(folder: Path, pattern: str = "*.part.mp4") -> None:
    """Прибирає недороблені відео. Windows ще мить тримає файл щойно зупиненого ffmpeg."""
    for _ in range(20):
        try:
            for part in folder.rglob(pattern):
                part.unlink(missing_ok=True)
            return
        except PermissionError:
            time.sleep(0.25)


def renders(args: list[str]) -> bool:
    return any(a in ("--render", "--test-mode", "--farm", "--voice") or a.startswith("--auto") for a in args)


class Job:
    """Один запуск main.py. Одночасно працює лише один, бо відеокарта спільна, і ще один може тим часом дивитися ефір."""

    def __init__(self):
        self.lock, self.proc = threading.Lock(), None
        self.state = {"id": 0, "running": False, "log": []}

    def start(self, action: str, streamer: str, args: list[str], target: str | None = None) -> None:
        with self.lock:
            if self.state["running"]:
                raise Conflict("Уже дивлюся ефір. Спершу зупиніть його." if self is watcher
                               else "Зачекайте: ще виконується попередня робота")
            if "--live" in args:
                LIVE.parent.mkdir(exist_ok=True)
                LIVE.unlink(missing_ok=True)
            python = Path(sys.executable).with_name("python.exe")
            self.proc = subprocess.Popen(
                [str(python), "main.py", "--events", "--streamer", streamer, *args],
                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace",
                env={**os.environ, "PYTHONUTF8": "1"}, creationflags=subprocess.CREATE_NO_WINDOW)
            self.state = {"id": self.state["id"] + 1, "running": True, "stopped": False, "action": action,
                          "renders": renders(args),
                          "streamer": streamer, "target": target, "progress": None, "log": [], "exit": None, "started": time.time()}
            phone.jobs.append(self.state)
            threading.Thread(target=self._read, args=(self.proc, self.state), daemon=True).start()

    def _read(self, proc: subprocess.Popen, state: dict) -> None:
        other = ""
        for line in proc.stdout:
            try:
                event = json.loads(line)
                kind = event.pop("event")
            except (ValueError, KeyError, AttributeError):
                other = line.strip() or other  # попередження бібліотек або traceback
                continue
            if kind == "log":
                state["log"] = [*state["log"][-199:], event]
            elif kind == "progress":
                state["progress"] = event
            else:
                state[kind] = event[kind]
        code = proc.wait()
        if code and not state["stopped"] and not any(x["level"] == "error" for x in state["log"]):
            state["log"] = [*state["log"], {"text": f"Збій: {other}", "level": "error"}]
        rival = (job if self is watcher else watcher).state
        if state["stopped"] and state["renders"] and not (rival["running"] and rival["renders"]):
            remove_parts(ROOT / "03_ready_to_publish")
        if self is watcher:
            live = ROOT / "01_input" / state["streamer"] / "_live"
            for part in live.glob("*.ts"):  # чернетки обірваної порції ще не потрапили у список
                remove_parts(ROOT / "02_candidates" / state["streamer"], f"{part.stem}_*.mp4")
            shutil.rmtree(live, ignore_errors=True)
        state["exit"], state["ended"], state["running"] = code, time.time(), False

    def stop(self) -> None:
        with self.lock:
            if self.state["running"]:
                self.state["stopped"] = True
                # /T: разом із ffmpeg, який запустив main.py
                subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"], capture_output=True,
                               creationflags=subprocess.CREATE_NO_WINDOW)


job, watcher = Job(), Job()


# --- Дані --------------------------------------------------------------------

def shown(state: dict) -> dict:
    """Стан роботи мовою вікна."""
    now = state.get("progress")
    return {**state, "log": [{**line, "text": say(line["text"])} for line in state["log"]],
            "progress": now and {**now, "description": say(now["description"])}}


def streamers() -> list[str]:
    return sorted(p.stem for p in (ROOT / "profiles").glob("*.yaml") if not p.stem.startswith("_"))


def known(streamer: str) -> str:
    if streamer not in streamers():
        raise PipelineError("Такого профілю немає")
    return streamer


def stamp(path: Path) -> int:
    return path.stat().st_mtime_ns if path.exists() else 0


@lru_cache(512)
def channel_at(streamer: str, _: int) -> str:
    """Канал із профілю. Вікно питає про стан щосекунди, тому YAML перечитуємо, лише коли файл змінився."""
    try:
        return raw_profile(streamer).channel
    except PipelineError:
        return ""


@lru_cache(512)
def undecided(streamer: str, *_: int) -> int:
    """Скільки чернеток стримера ще чекає рішення."""
    dirs = Dirs(streamer, False)
    edits = load_edits(dirs)
    return sum(not c.get("rendered") and not edits.get(clip_id(c), {}).get("status") for e in load_manifest(dirs).values() for c in e["clips"])


def people() -> list[dict]:
    """Стримери для лівої панелі."""
    channels = {s: channel_at(s, stamp(ROOT / "profiles" / f"{s}.yaml")) for s in streamers()}
    roster.refresh([*channels.values(), *map(full_channel, watched())])
    saved, drafts = roster.load(), ROOT / "02_candidates"
    return [{"name": s, "channel": c, **roster.about(c or s, saved),
             "new": undecided(s, *(stamp(drafts / s / f) for f in ("manifest.json", "edits.json")))} for s, c in channels.items()]


def read_json(path: Path) -> dict:
    return json.loads(path.read_text("utf-8")) if path.exists() else {}


def raw_profile(streamer: str) -> Profile:
    path = ROOT / "profiles" / f"{streamer}.yaml"
    try:
        return Profile.model_validate(yaml.safe_load(path.read_text("utf-8")) or {})
    except (ValueError, yaml.YAMLError) as e:
        raise PipelineError(f"Помилка в {path.name}: {e}") from e


def project(streamer: str) -> dict:
    dirs = Dirs(known(streamer), False)
    manifest, edits = load_manifest(dirs), load_edits(dirs)
    clips, sources = [], []
    for name, entry in manifest.items():
        sources.append({"name": name, "duration": entry.get("duration"), "curve": entry.get("curve") or []})
        for clip in entry["clips"]:
            path = dirs.candidates / clip["file"]
            if path.exists():
                clips.append({**clip, "reasons": [say(r) for r in clip["reasons"]], "id": clip_id(clip), "source": name, "channel": entry.get("channel") or "", "version": path.stat().st_mtime_ns,
                              "edit": edits.get(clip_id(clip), {})})
    ready = [{"file": p.name, "test": test, "ad": p.name in read_json(folder / "ads.json"), "version": p.stat().st_mtime_ns, "size": p.stat().st_size}
             for test, folder in ((False, dirs.ready), (True, dirs.ready / "_test")) if folder.is_dir()
             for p in sorted(folder.glob("*.mp4"), key=lambda p: -p.stat().st_mtime)
             if not p.name.endswith(".part.mp4")]
    waiting = [p.name for p in dirs.input.iterdir() if p.suffix.lower() in VIDEO_EXT and p.name not in manifest]
    return {"clips": clips, "sources": sources, "ready": ready, "waiting": waiting,
            "music": sorted(p.name for p in MUSIC.glob("*") if p.suffix in (".mp3", ".m4a", ".wav")),
            "badge": BADGE, "badges": BADGES, "swear": SWEAR, "ads": {p.name: p.stat().st_mtime_ns for p in sorted(ADS.glob("*.mp4"))},
            "inserts": sorted(p.name for p in INSERTS.glob("*") if p.suffix.lower() in INSERT_EXT),
            "save_dir": str(save_dir()),
            "profile": raw_profile(streamer).model_dump(mode="json"), "posts": read_json(dirs.ready / "posts.json")}


def check_edit(edit: dict) -> dict:
    """Пропускає лише очікувані поля: далі їх читає конвеєр."""
    result = {}
    if edit.get("status") in ("keep", "reject"):
        result["status"] = edit["status"]
    if edit.get("trim"):
        start, end = map(float, edit["trim"])
        if not (math.isfinite(start) and math.isfinite(end) and 0 <= start and end - start >= 1):
            raise PipelineError("Після обрізки має лишитися хоча б секунда")
        result["trim"] = [start, end]
    if isinstance(edit.get("subtitles"), bool):
        result["subtitles"] = edit["subtitles"]
    if edit.get("style"):
        result["style"] = Subtitles.model_validate(edit["style"]).model_dump(include=set(edit["style"]))
    if edit.get("track"):
        result["track"] = Track.model_validate(edit["track"]).model_dump(include=set(edit["track"]))
    if edit.get("ad") is False:
        result["ad"] = False
    elif edit.get("ad"):
        ad = {k: v for k, v in edit["ad"].items() if v is not None}
        at = float(ad.pop("at", 0))
        if not math.isfinite(at) or at < 0:
            raise PipelineError("Неправильний час реклами")
        checked = Ad.model_validate({"file": "x.mp4", **ad}).model_dump()
        result["ad"] = {k: checked[k] for k in ad} | ({"at": at} if edit["ad"].get("at") is not None else {})
    if edit.get("audio"):
        result["audio"] = Audio.model_validate(edit["audio"]).model_dump(mode="json")
    montage = {k: edit[k] for k in Montage.model_fields if edit.get(k) not in (None, [], {})}
    if "texts" in montage:
        montage["texts"] = [t for t in montage["texts"] if str(t.get("text", "")).strip()]
    result.update(Montage.model_validate(montage).model_dump(mode="json", include=set(montage)))
    if edit.get("words") is not None:
        result["words"] = [{"start": float(w["start"]), "end": float(w["end"]), "text": str(w["text"]).strip()}
                           for w in edit["words"] if str(w["text"]).strip()]
    return result


def media_path(kind: str, streamer: str, name: str) -> Path:
    dirs = Dirs(known(streamer), False)
    if kind == "logo":
        logo = raw_profile(streamer).logo
        path = ROOT / logo if logo else None
    elif kind == "music":
        path = MUSIC / name if name == Path(name).name else None
    elif kind == "insert":
        path = INSERTS / name if name == Path(name).name and name.lower().endswith(INSERT_EXT) else None
    else:
        folder = {"ad": ADS, "draft": dirs.candidates, "ready": dirs.ready, "clean": dirs.ready / farm.CLEAN, "test": dirs.ready / "_test"}[kind]
        path = folder / name if name == Path(name).name and name.lower().endswith(".mp4") else None
    if not path or not path.is_file():
        raise FileNotFoundError(name)
    return path


def thumb(path: Path) -> bytes:
    """Кадр для списків. Готуємо один раз: десятки відео у вікні гальмували б і перегляд, і прокрутку."""
    about = path.stat()
    target = THUMBS / (hashlib.sha1(f"{path}|{about.st_mtime_ns}|{about.st_size}".encode()).hexdigest()[:20] + ".jpg")
    with drawing:
        if not target.exists():
            THUMBS.mkdir(parents=True, exist_ok=True)
            part = target.with_suffix(f".{threading.get_ident()}.part.jpg")
            for at in ("1", "0"):  # у ролика, коротшого за секунду, беремо перший кадр
                subprocess.run([*FFMPEG, "-ss", at, "-i", path, "-frames:v", "1", "-vf", "scale=-2:426", "-q:v", "4", part],
                               capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
                if part.exists():
                    try:
                        part.rename(target)
                    except FileExistsError:  # той самий кадр щойно поклав інший запит
                        part.unlink()
                    break
    return target.read_bytes()


# --- Дії ---------------------------------------------------------------------

def run(body: dict) -> None:
    streamer, action, target = known(body["streamer"]), body["action"], None
    live, channel = ["--live", str(LIVE)], channel_of(body.get("url") or "")
    if action == "watch" or action == "url" and channel:  # посилання на канал, а не на запис: дивимося ефір
        action, channel = "watch", channel or raw_profile(streamer).channel
        if not channel:
            raise PipelineError("Вставте посилання на канал Twitch чи Kick або впишіть канал на вкладці «Стиль»")
        args, live = [f"--url=https://{channel}"] + ["--voice"] * settings().get("voice", True), []
    elif action in ("url", "test") and body.get("url"):
        url = body["url"].strip()
        if urlsplit(url).scheme not in ("http", "https"):
            raise PipelineError("Посилання має починатися з https://")
        args = [f"--url={url}"] + (["--test-mode", *live] if action == "test" else [])
    elif action == "url":
        raise PipelineError("Вставте посилання на стрім")
    elif action == "test":
        args = ["--test-mode", *live]
    elif action == "input":
        args = []
    elif action == "file":
        args = [f"--file={Path(body['name']).name}"]
    elif action == "clips":
        args = [f"--clips={body['period']}"]
    elif action == "render":
        args = ["--render", "--kept", *live]
    elif action in ("only", "detect"):
        target = str(body["id"])
        args = [f"--only={target}", "--render", *live] if action == "only" else [f"--detect={target}"]
        if action == "only" and body.get("save"):
            args.append("--save")
    elif action == "words":
        if body["language"] not in ("", *LANGUAGES):
            raise PipelineError("Невідома мова субтитрів")
        args = [f"--words={body['language']}"]
        if body.get("id"):
            target = str(body["id"])
            args.append(f"--only={target}")
    elif action == "archive":
        args = ["--archive"]
    elif action == "find":
        args = [f"--find={body['period']}"]
        if body["period"] not in ("24h", "7d", "30d", "all"):
            raise PipelineError("Невідомий період")
    elif action == "farm":
        streamer = known((farm.account(farm.load(), str(body["account"])).streamers or [""])[0])
        args = ["--farm", str(body["account"]), *live]
    elif action == "take":
        if not body["ids"]:
            raise PipelineError("Позначте хоча б один кліп")
        args = [f"--take={','.join(map(str, body['ids']))}"]
    else:
        raise PipelineError("Невідома дія")
    if body.get("auto") and action in ("url", "input", "file", "clips", "take", "watch"):
        args += [f"--auto={int(body['auto'])}", *live] + ["--exact"] * bool(body.get("exact"))
        if body.get("language") in ("", *LANGUAGES):  # лише на цей раз, профіль не міняється
            args.append(f"--language={body['language']}")
    if renders(args) and upload["running"]:
        raise Conflict("Зачекайте: ролик ще завантажується на YouTube")
    (watcher if action == "watch" else job).start(action, streamer, args, target)


def save_edit(body: dict) -> None:
    dirs = Dirs(known(body["streamer"]), False)
    edit = check_edit(body["edit"])
    with files_lock:
        edits = load_edits(dirs)
        edits[str(body["id"])] = edit
        save_json(dirs.candidates / "edits.json", edits)


def save_profile(body: dict) -> None:
    streamer = known(body["streamer"])
    try:
        profile = Profile.model_validate(body["profile"])
    except ValueError as e:
        raise PipelineError("; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())) from e
    if profile.logo and not (ROOT / profile.logo).is_file():
        raise PipelineError(f"Логотип не знайдено: {profile.logo}")
    if profile.ad and not (ADS / profile.ad.file).is_file():
        raise PipelineError(f"Рекламу не знайдено: {profile.ad.file}")
    write_profile(streamer, profile)


def save_posts(body: dict) -> None:
    dirs = Dirs(known(body["streamer"]), False)
    with files_lock:
        posts = read_json(dirs.ready / "posts.json")
        if "templates" in body:
            posts["templates"] = {k: str(v) for k, v in body["templates"].items() if k in PLATFORMS}
        if "file" in body:
            posts.setdefault("files", {})[body["file"]] = {
                k: {f: str(v.get(f) or "") for f in ("text", "when", "status")}
                for k, v in body["posts"].items() if k in PLATFORMS}
            if body["file"] in posts.get("youtube", {}):  # вікно могло ще не знати, що завантаження завершилося
                posts["files"][body["file"]].setdefault("youtube", {})["status"] = "done"
        save_json(dirs.ready / "posts.json", posts)


def open_post(body: dict) -> None:
    """Показує файл у Провіднику і відкриває сторінку завантаження у звичному браузері власника."""
    show_file(body)
    webbrowser.open(PLATFORMS[body["platform"]].format(text=quote(str(body.get("text", "")))))


def show_file(body: dict) -> None:
    kind = "draft" if body.get("draft") else "test" if body.get("test") else "ready"
    path = media_path(kind, body["streamer"], body["file"])
    subprocess.Popen(f'explorer /select,"{path}"')


def save_ready(body: dict) -> dict:
    """Копіює готові ролики в папку стримера: один названий або всі нетестові."""
    streamer = known(body["streamer"])
    if body.get("all"):
        files = [p for p in Dirs(streamer, False).ready.glob("*.mp4") if not p.name.endswith(".part.mp4")]
    else:
        files = [media_path("test" if body.get("test") else "ready", streamer, body["file"])]
    saved = [save_video(p, streamer) for p in files]
    return {"count": len(saved), "folder": str(save_dir() / streamer), "name": saved[0].name if saved else ""}


def open_saved(body: dict) -> None:
    folder = save_dir() / known(body["streamer"])
    try:
        folder.mkdir(parents=True, exist_ok=True)
        os.startfile(folder)
    except OSError as e:
        raise PipelineError(f"Не вдалося відкрити {folder}: {e}") from e


def choose_folder(body: dict) -> dict:
    """Звичайне вікно Windows «Вибір папки»: tkinter у вбудованому Python інсталятора немає."""
    script = ("[Console]::OutputEncoding = [Text.Encoding]::UTF8; Add-Type -AssemblyName System.Windows.Forms; "
              "$d = New-Object System.Windows.Forms.FolderBrowserDialog; $d.Description = '" + say("Куди зберігати готові ролики") + "'; "
              "$top = New-Object System.Windows.Forms.Form -Property @{TopMost = $true}; "
              "if ($d.ShowDialog($top) -eq 'OK') { $d.SelectedPath }")
    chosen = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", script], capture_output=True,
                            text=True, encoding="utf-8-sig", errors="replace",
                            creationflags=subprocess.CREATE_NO_WINDOW).stdout.strip()
    if chosen:
        change_settings(save_dir=chosen)
    return {"folder": str(save_dir())}


def look() -> dict:
    """Налаштування самого вікна. photo - коли поставили фото, 0 - фото немає."""
    saved = settings()
    return {"lang": language(), "voice": saved.get("voice", True), "licence": keys.state(), "bot": phone.view(), "photo": saved.get("photo", 0) if PHOTO.exists() else 0,
            **{key: saved.get(key, normal) for key, (normal, _, _) in LOOK.items()}}


def save_look(body: dict) -> dict:
    new = {key: min(high, max(low, int(body[key]))) for key, (_, low, high) in LOOK.items() if key in body}
    if "voice" in body:
        new["voice"] = bool(body["voice"])
    if "bot_all" in body:
        new["bot_all"] = bool(body["bot_all"])
    if body.get("lang") in LANGS:
        new["lang"] = body["lang"]
    if "key" in body:
        new["key"] = keys.checked(str(body["key"]))
    if body.get("photo"):  # вікно вже зменшило фото й перетворило на JPEG
        data = base64.b64decode(body["photo"])
        if not data.startswith(b"\xff\xd8\xff"):
            raise PipelineError("Це фото прочитати не вдалося")
        PHOTO.write_bytes(data)
        new["photo"] = PHOTO.stat().st_mtime_ns // 10 ** 6
    elif "photo" in body:
        PHOTO.unlink(missing_ok=True)
        new["photo"] = 0
    with files_lock:
        change_settings(**new)
    return look()


def page() -> bytes:
    text = translated((ROOT / "studio.html").read_text("utf-8"), language())
    return text.replace('data-look="{}"', f'data-look="{html.escape(json.dumps(look()))}"', 1).encode()


def farm_view() -> dict:
    data = farm.view()
    for row in data["accounts"]:
        report = row["report"]
        row["problem"], report["tips"] = say(row["problem"]), [say(t) for t in report["tips"]]
        report["tables"] = {say(name): [{**r, "name": say(r["name"])} for r in rows] for name, rows in report["tables"].items()}
    for item in data["queue"]:
        item["error"] = say(item.get("error") or "")
    return data


def upload_asset(kind: str, streamer: str, name: str, source, length: int) -> dict:
    """Приймає файл із вікна: в assets або, якщо це відео для нарізки (input), у папку стримера. Наявних файлів не перезаписує."""
    folder, allowed = (Dirs(known(streamer), False).input, tuple(VIDEO_EXT)) if kind == "input" else UPLOADS[kind]
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(". ")[-120:]
    if not name.lower().endswith(allowed) or not Path(name).stem:
        raise PipelineError(f"Потрібен файл {', '.join(allowed)}")
    if not 0 < length <= MAX_UPLOAD:
        raise PipelineError("Файл порожній або більший за 20 ГБ")
    folder.mkdir(parents=True, exist_ok=True)
    stem, suffix = Path(name).stem, Path(name).suffix.lower()
    target = unique_path(folder / (stem + suffix))
    part = target.with_name(target.name + ".part")
    try:
        with part.open("wb") as f:
            while length:
                data = source.read(min(length, CHUNK))
                if not data:
                    raise ConnectionError
                f.write(data)
                length -= len(data)
        if kind != "music":
            try:  # не відео - відмовляємо одразу, а не під час збірки
                probe(part)
            except PipelineError as e:
                raise PipelineError(f"«{name}» не схожий на відео або пошкоджений") from e
        part.replace(target)
    finally:
        part.unlink(missing_ok=True)
    return {"name": target.name, "version": target.stat().st_mtime_ns}


def youtube_login(body: dict) -> None:
    webbrowser.open(youtube.login_url(f"http://127.0.0.1:{PORT}"))


def note_youtube(store: Path, key: str, video: dict) -> None:
    """Запам'ятовує завантажене відео, щоб не надіслати його вдруге."""
    with files_lock:
        posts = read_json(store)
        posts.setdefault("youtube", {})[key] = {
            "id": video["id"], "privacy": video["status"]["privacyStatus"],
            "publish_at": video["status"].get("publishAt"), "at": datetime.now().isoformat(timespec="minutes")}
        posts.setdefault("files", {}).setdefault(key, {}).setdefault("youtube", {})["status"] = "done"
        save_json(store, posts)


def youtube_upload(body: dict) -> None:
    global upload
    streamer, name, test = known(body["streamer"]), body["file"], bool(body.get("test"))
    path, key = media_path("test" if test else "ready", streamer, name), ("test/" if test else "") + name
    meta = youtube.describe(str(body["text"]), body["privacy"], body.get("publish_at"),
                            path.name in read_json(path.parent / "ads.json"))
    store = Dirs(streamer, False).ready / "posts.json"
    with upload_lock:
        if upload["running"]:
            raise Conflict("Зачекайте: попередній ролик ще завантажується")
        if job.state["running"] and job.state["renders"]:
            raise Conflict("Зачекайте, доки завершиться збірка роликів")
        if key in read_json(store).get("youtube", {}) and not body.get("again"):
            raise Conflict("Цей ролик уже завантажено на YouTube")
        if (waiting := farm.twin(farm.load(), "youtube", streamer, name)) and not test and waiting["state"] != "error" and not body.get("again"):
            raise Conflict("Цей ролик уже в черзі на вкладці «Акаунти»")
        upload = state = {"id": upload["id"] + 1, "running": True, "streamer": streamer, "key": key, "sent": 0,
                          "size": path.stat().st_size, "error": None}

    def work():
        try:
            note_youtube(store, key, youtube.upload(path, meta, lambda sent, size: state.update(sent=sent, size=size)))
        except PipelineError as e:
            state["error"] = str(e)
        except Exception as e:
            log_crash()
            state["error"] = f"Збій завантаження: {e}. Перевірте в YouTube Studio, чи не з'явилося відео."
        finally:
            state["running"] = False

    threading.Thread(target=work, daemon=True).start()


# --- Акаунти -----------------------------------------------------------------

def farm_connect(body: dict) -> None:
    buffer_api.connect(str(body["key"]))
    farm.resting.clear()
    farm.refresh()


def farm_add(body: dict) -> dict:
    """Готовий ролик, який власник сам ставить на акаунт."""
    streamer, name = known(body["streamer"]), body["file"]
    path = media_path("ready", streamer, name)
    entry, clip = next(((e, c) for e in load_manifest(Dirs(streamer, False)).values() for c in e["clips"] if c.get("output") == name), ({}, {}))
    new = farm.add(str(body["account"]), streamer, name, path.stem, entry.get("channel") or raw_profile(streamer).channel or streamer,
                   probe(path)["duration"], text=str(body["text"]), when=str(body.get("when") or ""), approved=True)
    wake.set()
    return {"when": new["when"]}


def farm_item(body: dict) -> None:
    if body.get("back"):
        return farm.take_back(str(body["id"]))
    farm.change(str(body["id"]), body.get("text"), body.get("when"), body.get("state"))
    if body.get("state") == "send":
        wake.set()


def farm_refresh(body: dict) -> None:
    farm.resting.clear()
    farm.refresh()
    with farm.changing() as data:
        data.pop("synced", None)  # статистику теж беремо заново
    wake.set()


def quiet(command: list[str]) -> str:
    try:
        return subprocess.run(command, capture_output=True, text=True, errors="replace", creationflags=subprocess.CREATE_NO_WINDOW).stdout
    except OSError:
        return ""


def encoders() -> set[int] | None:
    """Номери процесів, які зараз кодують відео на відеокарті NVIDIA. None - дізнатися не вдалося."""
    try:
        nvml, card, count = ctypes.WinDLL("nvml.dll"), ctypes.c_void_p(), ctypes.c_uint(64)
        sessions = (ctypes.c_uint * 8 * 64)()  # 64 записи по 8 чисел, друге - номер процесу
        if nvml.nvmlInit_v2() or nvml.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(card)) or nvml.nvmlDeviceGetEncoderSessions(
                card, ctypes.byref(count), sessions):
            return None
        return {s[1] for s in sessions[:count.value]}
    except (OSError, AttributeError):
        return None


def playing() -> str:
    """Поки власник грає або веде ефір, автопілот не чіпає ні відеокарту, ні інтернет."""
    listed = [line.strip('"').split('","') for line in quiet(["tasklist", "/FO", "CSV", "/NH"]).lower().splitlines()]
    running = {row[1]: row[0] for row in listed if len(row) > 1}
    if "dota2.exe" in running.values():
        return "Чекаю, доки ви закриєте Dota 2"
    # сама відкрита програма ще не ефір: дивимося, чи саме вона щось кодує. Власні збірки Вжика теж кодують, але не заважають
    if casters := {int(pid) for pid, name in running.items() if name in CASTERS}:
        busy = encoders()
        if busy is None or busy & casters:
            return "Чекаю, доки закінчиться ефір або запис"
    return ""


def pilot_step() -> str:
    """Один крок автопілота. Повертає, чого він чекає."""
    farm.mirror()
    data = farm.load()
    if farm.sync_due(data):
        farm.sync()
        data = farm.load()
    parcel, hungry = farm.to_send(data), farm.hungry(data)
    if parcel or hungry:
        if busy := playing():
            return busy
    if parcel:
        i = farm.item(data, parcel)
        pilot.update(text=f"Передаю ролик: {data['accounts'][i['account']]['name']}", sent=0)
        with farm.patient(i["account"]):
            if video := farm.deliver(parcel, lambda sent, size: pilot.update(sent=sent, size=size)):
                note_youtube(Dirs(i["streamer"], False).ready / "posts.json", i["file"], video)
        wake.set()  # одразу до наступного
    elif hungry and not job.state["running"] and not upload["running"]:
        run({"streamer": farm.account(data, hungry).streamers[0], "action": "farm", "account": hungry})
    return farm.troubles()


def pilot_loop() -> None:
    while True:
        pause = 30
        try:
            pilot.update(text=pilot_step(), size=0)
        except Conflict:
            pass  # саме цієї миті роботу запустив власник
        except PipelineError as e:
            pilot.update(text=str(e), size=0)
            pause = 600
        except Exception as e:
            log_crash()
            pilot.update(text=f"Збій автопілота: {e}. Подробиці у studio.log", size=0)
            pause = 600
        wake.wait(pause)
        wake.clear()


def log_crash() -> None:
    with (ROOT / "studio.log").open("a", encoding="utf-8") as f:
        traceback.print_exc(file=f)


def open_assets(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    os.startfile(folder)


def add_streamer(body: dict) -> dict:
    """Новий профіль за ніком або посиланням на канал."""
    text = body["streamer"].strip()
    name = check_name(channel_of(text).rpartition("/")[2] or text)
    channel = channel_of(text) or (f"twitch.tv/{name}" if name.isascii() else "")
    if load_profile(name)[1] and channel:
        write_profile(name, raw_profile(name).model_copy(update={"channel": channel}))
    return {"streamer": name}


def set_category(body: dict) -> None:
    streamer = known(body["streamer"])
    roster.set_category(raw_profile(streamer).channel or streamer, str(body["category"]))


def save_watch(body: dict) -> None:
    names = []
    for text in (str(n).strip().lower() for n in body["channels"]):
        site, _, nick = channel_of(text).rpartition("/")
        names.append(f"kick.com/{nick}" if site == "kick.com" else check_name(nick or text))
    if len(names) > 60:
        raise PipelineError("Не більше 60 каналів")
    save_json(WATCH, list(dict.fromkeys(names)))


def found() -> dict:
    """Знахідки з позначкою, що вже взято."""
    data = read_json(FOUND) or {"at": None, "period": "7d", "clips": []}
    seen, saved = {c: seen_clips(profile_of(c)) for c in {x["channel"] for x in data["clips"]}}, roster.load()
    return {**data, "channels": [{"name": n, "channel": full_channel(n), **roster.about(full_channel(n), saved)} for n in watched()], "clips": [{**c, "taken": c["id"] in seen[c["channel"]]} for c in data["clips"]]}


def peaks(path: Path, count: int = 800) -> dict:
    """Звук для таймлайну: найгучніше значення в кожній із count частин і оцінки місць, де зупинити ролик на рекламу."""
    sound = np.concatenate(list(read_audio(path)) or [np.zeros(1, np.float32)])
    return {"wave": [round(float(part.max()), 3) if len(part) else 0 for part in np.array_split(np.abs(sound), count)],
            "stops": stops(sound)}


def quit_app(_: dict) -> None:
    """Повний вихід: з увімкненим автопошуком Вжик працює і без вікна. Просить меню вікна або інсталятор."""
    if job.state["running"] or watcher.state["running"] or upload["running"] or pilot["size"]:
        raise Conflict("Вжик зараз збирає або публікує ролик. Дочекайтеся кінця або зупиніть роботу.")
    threading.Timer(0.5, leaving.set).start()  # спершу встигне піти відповідь


ACTIONS = {
    "ads": lambda body: open_assets(ADS), "music": lambda body: open_assets(MUSIC), "watch": save_watch,
    "inserts": lambda body: open_assets(INSERTS), "save": save_ready, "open_saved": open_saved, "save_dir": choose_folder, "look": save_look,
    "yt_client": lambda body: youtube.save_client(body["text"]), "yt_login": youtube_login,
    "yt_forget": lambda body: youtube.forget(), "yt_upload": youtube_upload,
    "run": run, "edit": save_edit, "profile": save_profile, "posts": save_posts, "post": open_post, "show": show_file,
    "farm_connect": farm_connect, "farm_forget": lambda body: buffer_api.forget(), "farm_refresh": farm_refresh,
    "farm_account": lambda body: farm.save_account(str(body["account"]), body["settings"]), "farm_add": farm_add, "farm_item": farm_item,
    "stop": lambda body: (watcher if body.get("watch") else job).stop(), "streamer": add_streamer, "category": set_category, "quit": quit_app,
    "bot_connect": lambda body: phone.pairing.clear() if body.get("cancel") else phone.connect(str(body["token"])), "bot_forget": lambda body: phone.forget(),
    "input": lambda body: os.startfile(Dirs(known(body["streamer"]), False).input),
}


# --- HTTP --------------------------------------------------------------------

def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """Межі шматка включно. Віддаємо не більше CHUNK: інакше браузер тримав би файл відкритим і заважав перезапису."""
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header or "")
    if not match or match.groups() == ("", ""):
        return None
    first, last = match.groups()
    start = int(first) if first else max(0, size - int(last))
    end = int(last) if first and last else size - 1
    return start, min(end, size - 1, start + CHUNK - 1)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def reply(self, code: int, data: bytes, kind: str, headers: dict | None = None) -> None:
        self.send_response(code)
        for key, value in {"Content-Type": kind, "Content-Length": str(len(data)), "Cache-Control": "no-store",
                           "X-Content-Type-Options": "nosniff", **(headers or {})}.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def json(self, data, code: int = 200) -> None:
        self.reply(code, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def handle_safely(self, action) -> None:
        global last_seen
        last_seen = time.monotonic()
        try:
            # чужий сайт не має керувати студією через DNS rebinding
            if self.headers.get("Host") not in HOSTS:
                return self.json({"error": "Заборонено"}, 403)
            action()
        except (ConnectionError, TimeoutError):
            self.close_connection = True  # браузер передумав качати відео
        except Conflict as e:
            self.json({"error": say(str(e))}, 409)
        except FileNotFoundError:
            self.json({"error": say("Файл не знайдено")}, 404)
        except PipelineError as e:
            self.json({"error": say(str(e))}, 400)
        except (KeyError, ValueError, TypeError, AttributeError) as e:
            self.json({"error": say(f"Неправильний запит: {e}")}, 400)
        except Exception as e:
            log_crash()
            self.json({"error": say(f"Збій студії: {e}. Подробиці у studio.log")}, 500)

    def do_GET(self):
        self.handle_safely(self.get)

    def do_POST(self):
        self.handle_safely(self.post)

    def get(self) -> None:
        url = urlsplit(self.path)
        parts = [unquote(p) for p in url.path.strip("/").split("/")]
        if url.path == "/" and "state=" in url.query:
            return self.google_login({k: v[0] for k, v in parse_qs(url.query).items()})
        if url.path == "/":
            return self.reply(200, page(), "text/html; charset=utf-8", {
                "Content-Security-Policy": "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                                           "img-src 'self' data: https://static-cdn.jtvnw.net https://*.twitch.tv https://clips.kick.com; frame-ancestors 'none'"})
        if url.path == "/api/ping":
            return self.json({"app": "shorts-studio"})
        if url.path == "/api/state":
            return self.json({"version": VERSION, "streamers": people(), "categories": roster.categories(), "job": shown(job.state), "watch": shown(watcher.state),
                              "farm": {**pilot, "text": say(pilot["text"]), "stamp": farm.STORE.stat().st_mtime_ns if farm.STORE.exists() else 0, "connected": buffer_api.connected()},
                              "youtube": {**youtube.status(), "upload": {**upload, "error": say(upload.get("error") or "")}}})
        if url.path == "/api/project":
            return self.json(project(parse_qs(url.query)["streamer"][0]))
        if url.path == "/api/found":
            return self.json(found())
        if url.path == "/api/farm":
            return self.json({**farm_view(), "streamers": {s: raw_profile(s).channel for s in streamers()}})
        if url.path == "/api/peaks":
            query = parse_qs(url.query)
            return self.json(peaks(media_path("draft", query["streamer"][0], query["file"][0])))
        if url.path == "/api/track":
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            draft, track = media_path("draft", query["streamer"], query["file"]), Track(smooth=query["smooth"], who=query["who"])
            with track_lock:
                return self.json(track_path(draft, track))
        if url.path == "/background.jpg":
            return self.reply(200, PHOTO.read_bytes(), "image/jpeg", KEEP)
        if url.path in BRAND:
            return self.reply(200, (ROOT / "assets" / "brand" / url.path[1:]).read_bytes(), BRAND[url.path])
        if parts[0] == "face" and len(parts) == 2:
            return self.reply(200, *roster.face(parts[1]), KEEP)
        if parts[0] == "thumb" and len(parts) == 4:
            return self.reply(200, thumb(media_path(*parts[1:])), "image/jpeg", KEEP)
        if url.path == "/live.jpg":
            data = LIVE.read_bytes()
            if not data.endswith(b"\xff\xd9"):  # ffmpeg саме пише цей кадр
                raise FileNotFoundError
            return self.reply(200, data, "image/jpeg")
        if parts[0] == "media" and len(parts) >= 3:
            return self.media(media_path(parts[1], parts[2], parts[3] if len(parts) > 3 else ""))
        raise FileNotFoundError

    def google_login(self, query: dict) -> None:
        try:
            text = f"Канал «{youtube.finish_login(query)}» підключено. Закрийте цю вкладку й поверніться у Вжик."
            farm.resting.pop("youtube", None)
            farm.link_youtube()
            wake.set()
        except PipelineError as e:
            text = str(e)
        page = f'<!doctype html><meta charset="utf-8"><title>Вжик</title><h1>{html.escape(say(text))}</h1>'
        self.reply(200, page.encode(), "text/html; charset=utf-8",
                   {"Content-Security-Policy": "default-src 'none'", "Referrer-Policy": "no-referrer"})

    def media(self, path: Path) -> None:
        size, kind = path.stat().st_size, mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        span = parse_range(self.headers.get("Range"), size)
        if not span:
            return self.reply(200, path.read_bytes(), kind, {"Accept-Ranges": "bytes"})
        start, end = span
        if start > end:
            return self.reply(416, b"", kind, {"Content-Range": f"bytes */{size}"})
        with path.open("rb") as f:
            f.seek(start)
            data = f.read(end - start + 1)
        self.reply(206, data, kind, {"Accept-Ranges": "bytes", "Content-Range": f"bytes {start}-{end}/{size}"})

    def post(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        url = urlsplit(self.path)
        if url.path == "/api/upload":
            self.close_connection = True  # після відмови в потоці лишився б недочитаний файл
            if self.headers.get("X-Studio") != "1":
                return self.json({"error": "Заборонено"}, 403)
            query = parse_qs(url.query)
            return self.json(upload_asset(query["kind"][0], query.get("streamer", [""])[0], query["name"][0], self.rfile, length))
        if length > 5_000_000:
            self.close_connection = True
            return self.json({"error": "Завеликий запит"}, 413)
        data = self.rfile.read(length)
        # браузер не дасть чужому сайту надіслати власний заголовок без нашого дозволу
        if self.headers.get("X-Studio") != "1":
            return self.json({"error": "Заборонено"}, 403)
        body, name = json.loads(data or b"{}"), self.path.removeprefix("/api/")
        if name not in ACTIONS:
            raise FileNotFoundError
        result = ACTIONS[name](body)
        self.json(result if isinstance(result, dict) else {"ok": True})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # на Windows True дозволив би двом студіям сісти на один порт
    request_queue_size = 64  # вікно просить десятки картинок одразу, а в черзі на 5 з'єднань зайвим відмовляють


def open_window() -> None:
    url = f"http://127.0.0.1:{PORT}/"
    for base in (os.environ.get("ProgramFiles(x86)", ""), os.environ.get("ProgramFiles", "")):
        for exe in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"):
            if base and (path := Path(base, exe)).is_file():
                subprocess.Popen([str(path), f"--app={url}", "--window-size=1500,950"])
                return
    webbrowser.open(url)


def main() -> None:
    try:
        server = Server(("127.0.0.1", PORT), Handler)
    except OSError:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/ping", timeout=3) as r:
            if json.load(r).get("app") == "shorts-studio":  # уже запущена: просто показуємо вікно
                open_window()
                return
        raise
    threading.Thread(target=server.serve_forever, daemon=True).start()
    farm.link_youtube()
    for old in THUMBS.glob("*.jpg"):  # кадри вже прибраних роликів; потрібні з'являться знову самі
        if time.time() - old.stat().st_mtime > 30 * 86400:
            old.unlink(missing_ok=True)
    threading.Thread(target=pilot_loop, daemon=True).start()
    phone.start(sys.modules[__name__])
    if "--no-window" not in sys.argv:
        open_window()
    while not leaving.wait(5) and (job.state["running"] or watcher.state["running"] or upload["running"] or farm.awake() or phone.active()
                                   or time.monotonic() - last_seen < IDLE_EXIT):
        pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log_crash()
        raise
