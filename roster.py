"""Стримери у вікні: категорія, фото і чи йде зараз ефір. Усе з відкритих сторінок Twitch і Kick, без входу."""
import hashlib
import json
import re
import threading
import time
from collections import Counter
from pathlib import Path

from config import ROOT, PipelineError, locked
from download import TWITCH_ID, _ask_kick, _get

STORE = ROOT / "profiles" / "_streamers.json"
FACES = ROOT / "profiles" / "_faces"
EVERY = 180  # секунд між перевірками, поки вікно відкрите
CATEGORIES = ("Dota 2", "Counter-Strike", "IRL", "Розмови", "Ігри")
# Що означає розділ Twitch чи Kick. Решта розділів - «Ігри», а None нічого про стримера не каже
KNOWN = {"Dota 2": "Dota 2", "Counter-Strike": "Counter-Strike", "Counter-Strike 2": "Counter-Strike",
         "IRL": "IRL", "Travel & Outdoors": "IRL", "Food & Drink": "IRL", "Just Chatting": "Розмови",
         "Slots & Casino": None, "Slots": None, "Virtual Casino": None}
IMAGES = {b"\x89PNG": "image/png", b"\xff\xd8\xff": "image/jpeg", b"RIFF": "image/webp"}
on_air: dict[str, dict] = {}  # канал -> що там зараз; у файл не пишемо, бо за хвилину застаріє
asked: set[str] = set()
checked = 0.0
busy = threading.Lock()


def guess(games: list[str | None]) -> str:
    """Категорія за розділами останніх ефірів. Dota, CS та IRL переважують розмови вже з чверті ефірів: за це стримера й знають."""
    found = Counter(c for g in games if g and (c := KNOWN.get(g, "Ігри")))
    main = [(n, c) for c, n in found.items() if c in CATEGORIES[:3] and n >= found.total() / 4]
    return max(main)[1] if main else found.most_common(1)[0][0] if found else ""


def load() -> dict:
    data = json.loads(STORE.read_text("utf-8")) if STORE.exists() else {}
    return {"people": {}, **data}


def categories() -> list[str]:
    """Вбудовані та свої. Своя живе, доки в ній хтось є, тому видаляти її не треба."""
    return [*CATEGORIES, *sorted({p["category"] for p in load()["people"].values() if p.get("category")} - {*CATEGORIES})]


def about(channel: str, data: dict) -> dict:
    """Рядок лівої панелі. channel - ключ: twitch.tv/нік, kick.com/нік, а без каналу - назва профілю."""
    saved = data["people"].get(channel.lower(), {})
    return {"category": saved.get("category", ""), "face": saved.get("face", ""), **on_air.get(channel.lower(), {"live": None, "last": None})}


def set_category(channel: str, category: str) -> None:
    category = " ".join(category.split())
    if not 0 < len(category) <= 24:
        raise PipelineError("Назва категорії: від 1 до 24 символів")
    with locked(STORE) as data:
        data.setdefault("people", {}).setdefault(channel.lower(), {})["category"] = category


def refresh(channels: list[str]) -> None:
    """Питає сервери в окремому потоці, щоб вікно не чекало на інтернет. Викликати можна як завгодно часто."""
    global checked
    channels = [c.lower() for c in channels if "/" in c]
    if not channels or time.monotonic() - checked < EVERY and asked.issuperset(channels) or not busy.acquire(blocking=False):
        return
    checked = time.monotonic()
    asked.update(channels)
    threading.Thread(target=look, args=(channels,), daemon=True).start()


def look(channels: list[str], twitch=None, kick=None) -> None:
    """Забирає фото, розділи й ефіри. Без інтернету лишається те, що знали раніше."""
    try:
        people = load()["people"]
        new = [c for c in channels if not people.get(c, {}).get("category")]
        found = {}
        for site, ask in (("twitch.tv", twitch or ask_twitch), ("kick.com", kick or ask_kick)):
            try:
                found |= ask([c.partition("/")[2] for c in channels if c.startswith(site)], {c.partition("/")[2] for c in new})
            except (PipelineError, KeyError, TypeError, ValueError, AttributeError):
                continue  # один сайт мовчить або змінив відповідь: другий це не зупиняє
        changes = {}
        for channel, about in found.items():
            on_air[channel] = {"live": about["live"], "last": about["last"]}
            old, change = people.get(channel, {}), {}
            if not old.get("category") and (category := guess(about["games"])):
                change["category"] = category
            if about["picture"] and (face := save_face(about["picture"], old.get("face", ""))) != old.get("face"):
                change["face"] = face
            if change:
                changes[channel] = change
        if changes:
            with locked(STORE) as data:
                for channel, change in changes.items():
                    data.setdefault("people", {}).setdefault(channel, {}).update(change)
    finally:
        busy.release()


def save_face(url: str, old: str) -> str:
    """Кладе фото поруч із профілями. Назва файлу - відбиток адреси: нове фото має нову адресу."""
    name = hashlib.sha1(url.encode()).hexdigest()[:20]
    if (FACES / name).exists():
        return name
    try:
        data = _get(url) if re.match(r"https://(static-cdn\.jtvnw\.net|files\.kick\.com)/", url) else None
    except PipelineError:
        data = None
    if not data or not image_type(data):
        return old
    FACES.mkdir(parents=True, exist_ok=True)
    (FACES / name).write_bytes(data)
    if old and old != name:
        (FACES / old).unlink(missing_ok=True)
    return name


def image_type(data: bytes) -> str:
    return next((kind for start, kind in IMAGES.items() if data.startswith(start)), "")


def face(name: str) -> tuple[bytes, str]:
    path = FACES / name
    if not re.fullmatch(r"[0-9a-f]{20}", name) or not path.is_file():
        raise FileNotFoundError(name)
    data = path.read_bytes()
    return data, image_type(data)


def ask_twitch(nicks: list[str], new: set[str]) -> dict[str, dict]:
    """Усі канали одним запитом. Історію ефірів беремо лише для нових: вона потрібна тільки щоб угадати категорію."""
    found = {}
    about = "login profileImageURL(width:300) stream{createdAt viewersCount game{name}} lastBroadcast{startedAt game{name}}"
    history = " videos(first:20,type:ARCHIVE,sort:TIME){edges{node{game{name}}}}"
    for full in (False, True):
        group = [n for n in nicks if (n in new) == full]
        for i in range(0, len(group), 30):
            query = "{users(logins:%s){%s%s}}" % (json.dumps(group[i:i + 30]), about, history if full else "")
            answer = json.loads(_get("https://gql.twitch.tv/gql", {"Client-ID": TWITCH_ID}, json.dumps({"query": query}).encode()) or b"{}")
            for u in filter(None, answer["data"]["users"]):
                live, last = u["stream"], u["lastBroadcast"] or {}
                name = lambda x: ((x or {}).get("game") or {}).get("name")
                found["twitch.tv/" + u["login"]] = {
                    "picture": u["profileImageURL"], "last": last.get("startedAt"),
                    "live": live and {"game": name(live) or "", "viewers": live["viewersCount"], "since": live["createdAt"]},
                    "games": [name(last), *(name(e["node"]) for e in (u.get("videos") or {}).get("edges", []))]}
    return found


def ask_kick(nicks: list[str], _: set[str]) -> dict[str, dict]:
    found = {}
    for nick in nicks:
        page = _ask_kick(f"kick.com/api/v2/channels/{nick}")
        if not page.get("user"):
            continue
        live, recent = page.get("livestream") or {}, [c["name"] for c in page.get("recent_categories") or []]
        game = next((c["name"] for c in live.get("categories") or []), "")
        found["kick.com/" + nick] = {
            "picture": page["user"].get("profile_pic") or "", "last": None,
            "live": {"game": game, "viewers": live.get("viewer_count") or 0, "since": (live.get("created_at") or "").replace(" ", "T") + "Z"} if live.get("is_live") else None,
            # Kick називає недавні розділи без кількості, від найновішого: беремо перший, який щось каже
            "games": [next((g for g in recent if KNOWN.get(g, "Ігри")), None)]}
    return found
