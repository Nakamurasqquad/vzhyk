"""Акаунти TikTok, Instagram і YouTube: хто яких стримерів публікує, черга роликів, вибір кліпів і статистика.

Публікує Buffer (buffer_api.py), а на YouTube можна й напряму через Google (youtube.py).
Правила, щоб соцмережі не вважали акаунти спамом: у межах однієї соцмережі кліп іде лише на один акаунт і в кожного
акаунта свої стримери, не більше 5 відео на день і 5 хештегів. В іншій соцмережі той самий ролик повторити можна.
"""
import json
import re
import sys
import uuid
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from html import escape
from math import sqrt
from pathlib import Path
from statistics import median
from typing import NamedTuple

from pydantic import Field, ValidationError, field_validator, model_validator

import buffer_api
import roster
import youtube
from config import ROOT, Dirs, PipelineError, Strict, Wait, load_profile, locked
from render import mask

sys.path.append(str(Path.home() / "Desktop" / "боти" / "Кліп-бот"))
try:
    import telegram_send  # бот власника, який уже шле йому кліпи зі стріму
except ImportError:
    telegram_send = None  # shortcut: на інших ПК цього бота немає, тож немає й вибору «у Telegram»; знадобиться іншим - додати свій

STORE = ROOT / "profiles" / "_accounts.json"


class Net(NamedTuple):
    name: str
    hours: tuple  # найкраща година для кожного дня від понеділка: дослідження Buffer за 2026 рік
    seconds: tuple  # найкоротший і найдовший ролик
    size: int
    text: int


NETS = {
    "tiktok": Net("TikTok", (13, 6, 22, 13, 18, 17, 9), (1, 600), 10 ** 9, 2200),
    "instagram": Net("Instagram", (19, 19, 12, 9, 22, 21, 21), (3, 900), 300 * 10 ** 6, 2200),
    "youtube": Net("YouTube", (19, 19, 19, 19, 16, 19, 19), (1, 180), 10 ** 9, 5000),  # для Shorts відомі лише вечір і п'ятниця 16:00
}
DIRECT = "youtube"  # номер акаунта, на який Вжик завантажує сам, без Buffer
AHEAD = 2  # на скільки днів наперед тримати чергу
ROOM = 10  # стільки запланованих роликів на акаунт тримає безкоштовний Buffer, зайвий відхиляє
LEAD = timedelta(hours=1)
SEARCH_EVERY, SYNC_EVERY = timedelta(hours=3), timedelta(hours=3)  # Buffer оновлює статистику раз на добу і лічить запити
MIN_SECONDS, MIN_VIEWS = 10, 10
SAME_MOMENT = 600  # секунд: глядачі часто ріжуть той самий момент по кілька разів
MAX_TAGS = 5  # обмеження TikTok та Instagram
ENOUGH, SURE = 3, 5  # стільки роликів треба, щоб враховувати стримера у виборі кліпів і щоб робити висновок уголос
EMPTY_TITLE = re.compile(r"(кліп|клип|clip|тест|test|стрім|стрим|stream|момент|хайлайт|highlight)\w*\W*\d*|\W*\w{0,3}\W*", re.I)
WAITING = ("ask", "send", "creating")
FREE = ("no", "error")  # місця в розкладі не тримають
DAY_FULL = re.compile(r"maximum number of posts .* in a day \((\d+)\)", re.I)  # відмова Buffer: на цей день YouTube вже досить
TOPICS = {"Dota 2": "dota2", "Counter-Strike": "cs2", "IRL": "irl"}  # категорія стримера -> хештег теми
MOVES = 7  # скільки разів поспіль ролик переїжджає на інший день, перш ніж питаємо власника
CLEAN = "без реклами"  # підтека готових роликів: ті самі ролики для Instagram і YouTube
LIVE = ("creating", "planned", "sent")  # уже передано
resting: dict[str, tuple[datetime, str]] = {}  # сервіс, який не працює: до якого часу чекаємо і чому


class Account(Strict):
    on: bool = False
    auto: bool = False  # False = кожен ролик чекає на згоду власника
    telegram: bool = False  # ролик приходить власнику в Telegram, а публікує він сам
    streamers: list[str] = []
    follow: str = ""  # акаунт іншої соцмережі, ролики якого тут повторюються; тоді своїх стримерів немає
    per_day: int = Field(1, ge=1, le=5)
    times: list[str] = []  # порожньо = найкраща година для дня тижня
    tags: list[str] = []
    text: str = Field("{title}\n\nСтример: {channel}", max_length=1000)

    @field_validator("times")
    @classmethod
    def clock(cls, v):
        for t in v:
            datetime.strptime(t, "%H:%M")
        return sorted(set(v))

    @field_validator("tags")
    @classmethod
    def words(cls, v):
        return [t for t in dict.fromkeys(re.sub(r"\W", "", t).lower() for t in v) if t]

    @model_validator(mode="after")
    def enough_times(self):
        if self.times and len(self.times) != self.per_day:
            raise ValueError("вкажіть різний час для кожного відео на день")
        if len(self.tags) >= MAX_TAGS or hashtags(self.text) > MAX_TAGS:
            raise ValueError(f"Можна до {MAX_TAGS} хештегів, і один із них - ім'я стримера")
        return self


# --- Сховище -----------------------------------------------------------------

def shape(data: dict) -> dict:
    data.setdefault("accounts", {})
    data.setdefault("queue", [])
    for a in data["accounts"].values():
        a.setdefault("net", "tiktok")  # до версії 8 інших не було
    return data


def load() -> dict:
    return shape(json.loads(STORE.read_text("utf-8")) if STORE.exists() else {})


@contextmanager
def changing():
    with locked(STORE) as data:
        yield shape(data)


def account(data: dict, wanted: str) -> Account:
    if wanted not in data["accounts"]:
        raise PipelineError("Такого акаунта немає")
    return Account.model_validate(data["accounts"][wanted].get("set") or {})


def paced(data: dict, wanted: str) -> Account:
    """Налаштування з поправкою на те, скільки роликів на день пропускає сервіс."""
    own = account(data, wanted)
    return own.model_copy(update={"per_day": min(own.per_day, data["accounts"][wanted].get("daily", own.per_day))})


def items_of(data: dict, wanted: str) -> list[dict]:
    return [i for i in data["queue"] if i["account"] == wanted]


def item(data: dict, wanted: str) -> dict:
    found = next((i for i in data["queue"] if i["id"] == wanted), None)
    if not found:
        raise PipelineError("Цього ролика вже немає в черзі")
    return found


def refresh() -> None:
    """Перечитує з Buffer список акаунтів. Зниклі лишаються з позначкою, щоб не губити їхню статистику."""
    if buffer_api.connected():
        fresh = {c["id"]: c for c in buffer_api.accounts() if c["service"] in NETS}
        with changing() as data:
            for key, c in fresh.items():
                data["accounts"].get(key, {}).pop("daily", None)  # тариф Buffer могли змінити
                data["accounts"][key] = {**data["accounts"].get(key, {}), "name": c["displayName"] or c["name"], "org": c["org"],
                                         "net": c["service"], "link": c["externalLink"] or "", "problem":
                                         f"{NETS[c['service']].name} від'єднав цей акаунт. Оновіть підключення в Buffer." if c["isDisconnected"] else
                                         "Buffer заблокував цей акаунт: забагато акаунтів для вашого тарифу." if c["isLocked"] else
                                         "Чергу цього акаунта зупинено в Buffer." if c["isQueuePaused"] else ""}
            for key in data["accounts"].keys() - fresh.keys() - {DIRECT}:
                data["accounts"][key]["problem"] = "Цього акаунта більше немає у вашому Buffer."
    link_youtube()


def link_youtube() -> None:
    """Канал, у який власник увійшов через Google, стає ще одним акаунтом."""
    if channel := youtube.status()["channel"]:
        with changing() as data:
            data["accounts"][DIRECT] = {**data["accounts"].get(DIRECT, {}), "name": channel, "org": "", "net": "youtube",
                                        "link": "https://studio.youtube.com", "problem": ""}


def streamers_of(data: dict, wanted: str) -> list[str]:
    """Чиї кліпи виходять на акаунті: свої або того, за яким він повторює."""
    own = account(data, wanted)
    return account(data, own.follow).streamers if own.follow else own.streamers


def save_account(wanted: str, settings: dict) -> None:
    try:
        new = Account.model_validate(settings)
    except ValidationError as e:
        raise PipelineError("; ".join(x["msg"].removeprefix("Value error, ") for x in e.errors())) from e
    if new.follow:
        new.streamers = []
    for name in new.streamers:
        if name != Path(name).name or not (ROOT / "profiles" / f"{name}.yaml").is_file():
            raise PipelineError(f"Стримера {name} немає у Вжику")
    if new.on and not new.streamers and not new.follow:
        raise PipelineError("Позначте хоча б одного стримера")
    with changing() as data:
        account(data, wanted)
        accounts = data["accounts"]
        if new.follow:
            if account(data, new.follow).follow or accounts[new.follow]["net"] == accounts[wanted]["net"]:
                raise PipelineError("Повторювати можна лише за акаунтом іншої соцмережі, який сам ні за ким не повторює")
            if any(account(data, key).follow == wanted for key in accounts):
                raise PipelineError("За цим акаунтом уже повторює інший, тож сам він повторювати не може")
        accounts[wanted]["set"] = new.model_dump()
        taken: dict[tuple, str] = {}
        for key, a in accounts.items():
            for name in streamers_of(data, key):
                if (first := taken.setdefault((a["net"], name), key)) != key:
                    raise PipelineError(f"{name} уже на акаунті {accounts[key if first == wanted else first]['name']}. "
                                        f"Однакове на кількох акаунтах {NETS[a['net']].name} вважає спамом.")


# --- Розклад і підпис --------------------------------------------------------

def day_times(settings: Account, weekday: int, hours: tuple = NETS["tiktok"].hours) -> list[str]:
    if settings.times:
        return settings.times[:settings.per_day]
    chosen, step = [hours[weekday]], 4 if settings.per_day <= 3 else 2  # рідше 4-5 роликів у день без ночі не стають
    while len(chosen) < settings.per_day:
        chosen.append(max(chosen) + step if max(chosen) + step <= 22 else min(chosen) - step)
    return [f"{h:02d}:00" for h in sorted(chosen)]


def slots(settings: Account, taken: list[str], now: datetime, count: int, hours: tuple = NETS["tiktok"].hours) -> list[str]:
    """Найближчі вільні години. taken - час роликів, які вже мають місце в розкладі."""
    day, found = now.date(), []
    while len(found) < count:
        free = settings.per_day - sum(t.startswith(str(day)) for t in taken)
        times = [f"{day}T{t}" for t in day_times(settings, day.weekday(), hours)]
        found += [t for t in times if t not in taken and datetime.fromisoformat(t) > now + LEAD][:max(0, free)]
        day += timedelta(days=1)
    return found[:count]


def next_slot(data: dict, wanted: str, now: datetime, skip: str = "") -> str:
    taken = [i["when"] for i in items_of(data, wanted) if i["state"] not in FREE and i["id"] != skip]
    return slots(paced(data, wanted), taken, now, 1, NETS[data["accounts"][wanted]["net"]].hours)[0]


def hashtags(text: str) -> int:
    return len(re.findall(r"#\w", text))


def headline(title: str, words: list[dict], used: set[str]) -> str:
    """Назва кліпу без команд чату й посилань. Якщо вона нічого не каже («кліп») або вже була, беремо перші слова з кліпу."""
    clean = " ".join(re.sub(r"https?://\S+|(?<!\S)[!#]\S+", " ", title).split()).strip(" |-–—•,/")
    clean = mask(clean)[:90].strip()
    if clean not in used and not EMPTY_TITLE.fullmatch(clean):
        return clean
    said = ""
    for word in words:
        said = f"{said} {word['text']}".strip()
        if len(said) > 60 or len(said) > 12 and word["text"][-1:] in ".!?…":
            break
    return mask(said) or clean


def caption(settings: Account, streamer: str, channel: str, title: str, net: str = "tiktok") -> str:
    profile = load_profile(streamer)[0]
    name, topic = profile.display_name, TOPICS.get(roster.about(profile.channel or streamer, roster.load())["category"])
    nick = streamer if "." in name else name
    text = settings.text.replace("{title}", title).replace("{channel}", channel).replace("{name}", nick).strip()
    if net == "youtube":  # перший рядок стає назвою: до 100 символів, без < і >
        first, _, rest = re.sub("[<>]", "", text).partition("\n")
        text = f"{first[:100]}\n{rest}"
    own = [topic if topic and t.lower() in TOPICS.values() else t for t in settings.tags]  # #irl у налаштуваннях для стримера Dota стає #dota2
    tags = dict.fromkeys(t for t in (re.sub(r"\W", "", nick).lower(), *own, topic) if t)
    return f"{text}\n\n{' '.join('#' + t for t in list(tags)[:max(0, MAX_TAGS - hashtags(text))])}".strip()


def check_text(text: str, net: str = "tiktok") -> str:
    text, limit = text.strip(), NETS[net].text
    if not text or len(text) > limit:
        raise PipelineError(f"Підпис для {NETS[net].name}: від 1 до {limit} символів")
    if hashtags(text) > MAX_TAGS:
        raise PipelineError(f"Можна до {MAX_TAGS} хештегів")
    if net == "youtube":
        youtube.describe(text, "public", None)  # у YouTube свої вимоги до назви
    return text


# --- Вибір кліпів ------------------------------------------------------------

def weights(items: list[dict]) -> dict[str, float]:
    """Наскільки краще чи гірше за інших заходить кожен стример на цьому акаунті: від 0,5 до 2."""
    views: dict[str, list] = {}
    for i in measured(items):
        views.setdefault(i["streamer"], []).append(i["metrics"]["views"])
    usual = median([v for row in views.values() for v in row] or [0])
    return {k: min(2, max(0.5, median(row) / usual)) for k, row in views.items() if usual and len(row) >= ENOUGH}


def pick(found: list[dict], items: list[dict], count: int, now: datetime) -> list[dict]:
    """Найкращі кліпи: перегляди, свіжість і те, як цей стример заходив раніше. Одного стримера двічі поспіль не ставимо."""
    known = weights(items)

    def value(clip):
        fresh = now.timestamp() - (clip.get("timestamp") or 0) < 2 * 86400
        return sqrt(clip.get("view_count") or 0) * known.get(clip["streamer"], 1) * (1 if fresh else 0.6)

    pool = sorted((c for c in found if (c.get("duration") or 0) >= MIN_SECONDS and (c.get("view_count") or 0) >= MIN_VIEWS),
                  key=value, reverse=True)
    last = max(items, key=lambda i: i["when"])["streamer"] if items else None
    moments = [(i["streamer"], i["clip_at"]) for i in items if i.get("clip_at")]
    chosen: list[dict] = []
    while pool and len(chosen) < count:
        clip = next((c for c in pool if c["streamer"] != last), pool[0])
        pool.remove(clip)
        at = clip.get("timestamp")
        if at and any(s == clip["streamer"] and abs(at - t) < SAME_MOMENT for s, t in moments):
            continue
        moments.append((clip["streamer"], at or 0))
        chosen.append(clip)
        last = clip["streamer"]
    return chosen


def missing(data: dict, wanted: str, now: datetime) -> int:
    """Скільки роликів бракує в черзі акаунта."""
    ahead = sum(i["state"] in WAITING or i["state"] == "planned" and i["when"] > now.isoformat() for i in items_of(data, wanted))
    return max(0, paced(data, wanted).per_day * AHEAD - ahead)


# --- Черга -------------------------------------------------------------------
# Стани: ask - чекає на згоду; send - передати; creating - саме передається; planned - у розкладі Buffer чи YouTube;
# sent - опубліковано; error - не вийшло; no - відхилено власником (пам'ятаємо, щоб не пропонувати той самий момент)

def twin(data: dict, net: str, streamer: str, file: str) -> dict | None:
    """Цей самий ролик, який уже стоїть у цій соцмережі."""
    return next((i for i in data["queue"] if (i["streamer"], i["file"]) == (streamer, file) and i["state"] != "no"
                 and data["accounts"][i["account"]]["net"] == net), None)


def uploaded(streamer: str, file: str) -> bool:
    """Чи завантажив власник цей ролик на YouTube вручну, з «Готового»."""
    posts = Dirs(streamer, False).ready / "posts.json"
    return posts.exists() and file in json.loads(posts.read_text("utf-8")).get("youtube", {})


def fits(net: str, seconds: float) -> bool:
    return NETS[net].seconds[0] <= seconds <= NETS[net].seconds[1]


def needs_clean() -> bool:
    """Чи є кому віддавати версію без реклами."""
    return any(a["net"] != "tiktok" for a in load()["accounts"].values())


def version(net: str, video: Path) -> tuple[Path, bool]:
    """Який файл іде в цю соцмережу і чи є в ньому реклама. YouTube не дозволяє вшивати чужу відеорекламу,
    а позначку про неї для Instagram ставить лише сам застосунок, тому з рекламою ролик виходить тільки в TikTok."""
    ads = video.parent / "ads.json"
    paid = ads.exists() and video.name in json.loads(ads.read_text("utf-8"))
    return (video.parent / CLEAN / video.name, False) if paid and net != "tiktok" else (video, paid)


def add(wanted: str, streamer: str, file: str, title: str, channel: str, seconds: float, clip_at: float | None = None,
        text: str = "", when: str = "", approved: bool = False) -> dict:
    now = datetime.now()
    with changing() as data:
        settings, net = account(data, wanted), data["accounts"][wanted]["net"]
        if same := twin(data, net, streamer, file):
            raise PipelineError(f"Цей ролик уже в черзі акаунта {data['accounts'][same['account']]['name']}. Повтори {NETS[net].name} не просуває.")
        if wanted == DIRECT and uploaded(streamer, file):
            raise PipelineError("Цей ролик уже завантажено на YouTube")
        if not fits(net, seconds):
            raise PipelineError(f"{NETS[net].name} приймає ролики від {NETS[net].seconds[0]} до {NETS[net].seconds[1]} с")
        if not when or datetime.fromisoformat(when) < now + timedelta(minutes=15):
            when = next_slot(data, wanted, now)
        new = {"id": uuid.uuid4().hex[:12], "account": wanted, "streamer": streamer, "file": file, "title": title,
               "channel": channel, "seconds": round(seconds, 1), "clip_at": clip_at, "when": when,
               "text": check_text(text or caption(settings, streamer, channel, title, net), net),
               "state": "send" if approved or settings.auto else "ask"}
        data["queue"].append(new)
    return new


def mirror() -> None:
    """Акаунти, які повторюють за іншим: схвалені там ролики стають і в їхню чергу, зі своїм часом і підписом."""
    data, now = load(), datetime.now()
    week = (now - timedelta(days=7)).isoformat()
    for key, a in data["accounts"].items():
        own = account(data, key)
        if not own.on or not own.follow or a["problem"] or not linked(key):
            continue
        refused = {(i["streamer"], i["file"]) for i in items_of(data, key) if i["state"] == "no"}
        fresh = [i for i in items_of(data, own.follow) if i["state"] in ("send", *LIVE) and i["when"] > week
                 and (i["streamer"], i["file"]) not in refused and not twin(data, a["net"], i["streamer"], i["file"])
                 and fits(a["net"], i["seconds"]) and not (key == DIRECT and uploaded(i["streamer"], i["file"]))
                 and (Dirs(i["streamer"], False).ready / i["file"]).is_file()]
        newest = sorted(fresh, key=lambda i: i["when"], reverse=True)[:missing(data, key, now)]
        for i in reversed(newest):
            add(key, i["streamer"], i["file"], i["title"], i["channel"], i["seconds"], i["clip_at"])


def change(wanted: str, text: str | None = None, when: str | None = None, state: str | None = None) -> None:
    """Правка ролика, який ще не передано: підпис, час, згода (send) або відмова (no)."""
    now = datetime.now()
    with changing() as data:
        i = item(data, wanted)
        if i["state"] not in ("ask", "send", "error"):
            raise PipelineError("Цей ролик уже передано")
        if text is not None:
            i["text"] = check_text(text, data["accounts"][i["account"]]["net"])
        full = DAY_FULL.search(i.get("error") or "") if state == "send" else None
        if full:
            data["accounts"][i["account"]]["daily"] = max(1, int(full[1]))
        busy_day = full and i["when"][:10]
        if when:
            i["when"] = datetime.fromisoformat(when).strftime("%Y-%m-%dT%H:%M")
        if state in ("send", "no"):
            i["state"] = state
            i.pop("error", None)
            i.pop("moved", None)
        same_time = any(o is not i and o["account"] == i["account"] and o["when"] == i["when"] and o["state"] not in FREE for o in data["queue"])
        if i["state"] == "send" and (same_time or i["when"][:10] == busy_day or datetime.fromisoformat(i["when"]) < now + timedelta(minutes=15)):
            i["when"] = next_slot(data, i["account"], now, wanted)


def take_back(wanted: str) -> None:
    """Знімає ролик із розкладу Buffer. Він знову чекає на згоду, і його можна змінити."""
    i = item(load(), wanted)
    if i["state"] != "planned":
        raise PipelineError("Зняти можна лише те, що чекає в розкладі")
    if i["account"] == DIRECT:  # видаляти відео вхід Вжика не дозволяє, і хай так лишається
        raise PipelineError("Це відео вже на YouTube. Зніміть його з розкладу або видаліть у YouTube Studio.")
    buffer_api.delete(i["post"])
    with changing() as data:
        i = item(data, wanted)
        i["state"] = "ask"
        i.pop("post", None)


def to_telegram(i: dict, path: Path, paid: bool) -> None:
    if not telegram_send:
        raise PipelineError("Кліп-бота, через якого ролики йдуть у Telegram, на цьому ПК не знайдено")
    note = "\n\nУ ролику є реклама: публікуючи, увімкніть позначку про неї." if paid else ""
    text = f"{escape(i['streamer'])}\n<b>{escape(i['title'])}</b>{note}\n\nПідпис (натисніть, щоб скопіювати):\n<code>{escape(i['text'][:600])}</code>"  # Telegram бере до 1024 символів
    common = Path(telegram_send.CFG_FILE)
    own = common.with_name(f"telegram-{i['streamer']}.json")  # у стримера може бути окремий бот
    try:
        telegram_send.send_clip(json.loads((own if own.is_file() else common).read_text("utf-8-sig")), str(path), i["seconds"], text, parse_mode="HTML")
    except RuntimeError as e:  # відмова самого Telegram - помилка ролика, а без зв'язку спробуємо пізніше
        raise (PipelineError if re.search(r"Telegram 4(?!29)", str(e)) else Wait)(f"Ролик не надіслано: {e}") from e


def deliver(wanted: str, progress) -> dict | None:
    """Передає ролик у Buffer, на YouTube або власнику в Telegram. Wait означає «спробувати пізніше», ролик лишається в черзі.

    Для прямого завантаження повертає відповідь YouTube.
    """
    data = load()
    i = item(data, wanted)
    owner, ready, direct = data["accounts"][i["account"]], Dirs(i["streamer"], False).ready, i["account"] == DIRECT
    net = NETS[owner["net"]]

    def settle(**fields):
        with changing() as fresh:
            i = item(fresh, wanted)
            if i["state"] in ("send", "creating"):  # відмову власника не затираємо
                i.update(fields)
    try:
        if owner.get("problem"):
            raise PipelineError(owner["problem"])
        path, paid = version(owner["net"], ready / i["file"])
        if not path.is_file():
            raise PipelineError("Файл ролика видалено або перенесено" if path.parent == ready else
                                f"У ролику є реклама, а версії без неї для {net.name} немає. Зберіть ролик у редакторі ще раз і натисніть «Повторити».")
        if path.stat().st_size > net.size:
            raise PipelineError(f"Ролик більший за {net.size // 10 ** 6} МБ, {net.name} такого не прийме. Обріжте його й зберіть ще раз.")
        if account(data, i["account"]).telegram:
            to_telegram(i, path, paid)
            settle(state="sent")
            return None
        asset = "" if direct else buffer_api.upload(path, owner["org"], progress)
        with changing() as fresh:
            i = item(fresh, wanted)
            if i["state"] != "send":  # власник передумав, поки файл завантажувався
                return None
            if datetime.fromisoformat(i["when"]) < datetime.now() + timedelta(minutes=15 if direct else 2):
                i["when"] = next_slot(fresh, i["account"], datetime.now(), wanted)
            i["state"] = "creating"
            i = dict(i)
        when = datetime.fromisoformat(i["when"])
        if direct:
            video = youtube.upload(path, youtube.describe(i["text"], "public", when.astimezone().isoformat(), paid), progress)
            settle(state="planned", post=video["id"], link=f"https://www.youtube.com/shorts/{video['id']}")
            return video
        settle(state="planned", post=buffer_api.create(owner["net"], i["account"], i["text"], asset, when, paid))
    except buffer_api.Lost:
        raise  # якщо губиться відповідь на саму публікацію, стан creating розбере sync()
    except buffer_api.Wait:
        settle(state="send")
        raise
    except PipelineError as e:
        full = DAY_FULL.search(str(e))
        if not full or i.get("moved", 0) >= MOVES:
            settle(state="error", error=str(e))
            return None
        with changing() as fresh:  # на цей день місця немає: запам'ятовуємо, скільки їх, і ставимо на перший вільний день далі
            i = item(fresh, wanted)
            fresh["accounts"][i["account"]]["daily"] = max(1, int(full[1]))
            if i["state"] in ("send", "creating"):
                tomorrow = datetime.fromisoformat(i["when"][:10]) + timedelta(days=1)
                i.update(state="send", moved=i.get("moved", 0) + 1, when=next_slot(fresh, i["account"], tomorrow, wanted))
    return None


def from_buffer(data: dict, items: list[dict], since: datetime) -> dict[str, dict | None]:
    """Що Buffer знає про кожен ролик; None - там його немає."""
    groups: dict[str, set] = {}
    for i in items:
        groups.setdefault(data["accounts"][i["account"]]["org"], set()).add(i["account"])
    posts, found = [p for org, channels in groups.items() for p in buffer_api.posts(org, sorted(channels), since)], {}
    for i in items:
        post = next((p for p in posts if (p["id"] == i["post"] if i.get("post") else
                                          p["channelId"] == i["account"] and local(p["dueAt"]) == i["when"])), None)
        found[i["id"]] = post and {
            "post": post["id"], "link": post["externalLink"] or "", "when": local(post["dueAt"]),
            "state": {"sent": "sent", "error": "error"}.get(post["status"], "planned"), "error": (post["error"] or {}).get("message"),
            "metrics": {m["type"]: m["value"] for m in post["metrics"] or []}}
    return found


def from_youtube(items: list[dict]) -> dict[str, dict | None]:
    videos, found = youtube.videos([i["post"] for i in items if i.get("post")]), {}
    for i in items:
        video = videos.get(i.get("post"))
        if not video:
            found[i["id"]] = None
            continue
        status, count = video["status"], video.get("statistics", {})
        broken = status["uploadStatus"] in ("failed", "rejected")
        hidden = status["privacyStatus"] == "private"  # відкрите відео власник міг сховати сам, тоді воно лишається опублікованим
        found[i["id"]] = {
            "post": i["post"], "link": i["link"], "when": local(status.get("publishAt")),
            "state": "error" if broken else "planned" if hidden and i["state"] != "sent" else "sent",
            "error": status.get("rejectionReason") or status.get("failureReason"),
            "metrics": {k: int(count[c]) for k, c in (("views", "viewCount"), ("reactions", "likeCount"), ("comments", "commentCount")) if c in count}}
    return found


def sync() -> None:
    """Забирає стан роликів і статистику. Збій одного сервісу не заважає іншому."""
    data, now, found = load(), datetime.now(), {}
    recent = (now - timedelta(days=30)).isoformat()  # довше Buffer статистику не оновлює
    live = [i for i in data["queue"] if i["state"] in LIVE and i["when"] > recent and works(i["account"])]
    for direct in (False, True):
        if items := [i for i in live if (i["account"] == DIRECT) == direct]:
            with patient(items[0]["account"]):
                found |= from_youtube(items) if direct else from_buffer(data, items, now - timedelta(days=31))
    if live and not found:
        return
    with changing() as data:
        for i in data["queue"]:
            if i["id"] not in found or i["state"] not in LIVE:
                continue
            new, site = found[i["id"]], NETS[data["accounts"][i["account"]]["net"]].name
            if new:
                i.update(post=new["post"], link=new["link"], state=new["state"])
                if new["state"] == "error":
                    i["error"] = f"{site} не прийняв ролик: {new['error'] or 'причину не вказано'}"
                    i.pop("post")
                elif new["when"] and new["state"] == "planned":
                    i["when"] = new["when"]  # час могли змінити в самому Buffer чи YouTube Studio
                if new["metrics"]:
                    i["metrics"] = new["metrics"]
            elif i["state"] == "creating":
                i.update(state="error", error="Завантаження обірвалося. Перевірте в YouTube Studio, чи не з'явилося відео, і тоді повторіть."
                         if i["account"] == DIRECT else "Зв'язок обірвався, у Buffer цього ролика немає. Можна повторити.")
            elif i["state"] == "planned":
                i.update(state="error", error="Цього відео більше немає на YouTube." if i["account"] == DIRECT else
                         "Цей ролик прибрали з розкладу в Buffer.")
                i.pop("post")
        data["synced"] = now.isoformat(timespec="minutes")


def local(moment: str | None) -> str:
    return datetime.fromisoformat(moment).astimezone().strftime("%Y-%m-%dT%H:%M") if moment else ""


# --- Що робити далі ----------------------------------------------------------

def passed(moment: str | None, pause: timedelta) -> bool:
    return not moment or datetime.now() - datetime.fromisoformat(moment) > pause


def service(wanted: str) -> str:
    return "youtube" if wanted == DIRECT else "buffer"


def linked(wanted: str) -> bool:
    """Чи підключено сервіс, через який публікує цей акаунт."""
    return bool(youtube.status()["channel"]) if wanted == DIRECT else buffer_api.connected()


def works(wanted: str) -> bool:
    until = resting.get(service(wanted), (datetime.min, ""))[0]
    return linked(wanted) and datetime.now() >= until


@contextmanager
def patient(wanted: str):
    """Збій одного сервісу не має зупиняти решту акаунтів: він відпочиває, а причину видно у вікні."""
    try:
        yield
    except PipelineError as e:
        resting[service(wanted)] = datetime.now() + timedelta(minutes=getattr(e, "minutes", 10)), str(e)


def troubles() -> str:
    return " ".join(dict.fromkeys(why for until, why in resting.values() if datetime.now() < until))


def sync_due(data: dict) -> bool:
    states = {i["state"] for i in data["queue"] if works(i["account"])}
    return "creating" in states or bool(states & {"planned", "sent"}) and passed(data.get("synced"), SYNC_EVERY)


def to_send(data: dict) -> str | None:
    """Найближчий ролик, для якого в Buffer є місце; решта чекає, поки вийдуть заплановані. У Telegram ролик іде у свій час."""
    now = datetime.now()
    leaving = (now - timedelta(minutes=10)).isoformat()  # ролик, який саме виходить, місце ще займає
    by_hand = {key for key in data["accounts"] if account(data, key).telegram}
    held = Counter(i["account"] for i in data["queue"] if i["state"] in ("creating", "planned") and i["when"] > leaving)
    return min((i for i in data["queue"] if i["state"] == "send" and works(i["account"]) and (i["account"] == DIRECT or held[i["account"]] < ROOM)
                and (i["account"] not in by_hand or i["when"] <= now.isoformat())),
               key=lambda i: i["when"], default={}).get("id")


def hungry(data: dict) -> str | None:
    """Акаунт, якому час шукати нові кліпи."""
    return next((key for key, a in data["accounts"].items() if (own := account(data, key)).on and not own.follow and not a["problem"]
                 and linked(key) and passed(a.get("searched"), SEARCH_EVERY) and missing(data, key, datetime.now())), None)


def awake() -> bool:
    """Чи є робота, заради якої програмі варто лишатися у фоні після закриття вікна."""
    data = load()
    return any(account(data, key).on and linked(key) for key in data["accounts"]) or any(
        i["state"] == "send" and linked(i["account"]) for i in data["queue"])


# --- Статистика --------------------------------------------------------------

def measured(items: list[dict]) -> list[dict]:
    return [i for i in items if i["state"] == "sent" and (i.get("metrics") or {}).get("views")]


def hour_band(i: dict) -> str:
    hour = int(i["when"][11:13])
    return "до 12:00" if hour < 12 else "12:00–17:00" if hour < 17 else "17:00–21:00" if hour < 21 else "після 21:00"


def length_band(i: dict) -> str:
    return "до 30 с" if i["seconds"] < 30 else "30–60 с" if i["seconds"] <= 60 else "понад 60 с"


def table(items: list[dict], key) -> list[dict]:
    rows: dict[str, list] = {}
    for i in items:
        rows.setdefault(key(i), []).append(i["metrics"]["views"])
    return sorted(({"name": k, "posts": len(v), "median": round(median(v)), "views": round(sum(v))} for k, v in rows.items()),
                  key=lambda r: -r["median"])


def report(items: list[dict]) -> dict:
    """Скільки набирають ролики і від чого це залежить. Медіана, бо один вистріл не має ховати решту."""
    seen = measured(items)
    total = {k: round(sum(i["metrics"].get(m) or 0 for i in seen)) if not seen or any(m in i["metrics"] for i in seen) else None for k, m in
             (("views", "views"), ("likes", "reactions"), ("comments", "comments"), ("shares", "shares"))}
    watched = [i["metrics"]["averageTimeWatched"] / i["seconds"] for i in seen if i["metrics"].get("averageTimeWatched") and i["seconds"]]
    tables = {"Стример": table(seen, lambda i: i["streamer"]), "Час публікації": table(seen, hour_band), "Довжина": table(seen, length_band)}
    return {**total, "posts": len(seen), "median": round(median([i["metrics"]["views"] for i in seen] or [0])),
            "watched": round(100 * median(watched)) if watched else None, "tables": tables, "tips": tips(tables, watched, len(seen))}


def spaced(number: int) -> str:
    return f"{number:,}".replace(",", " ")


def tips(tables: dict, watched: list[float], posts: int) -> list[str]:
    if posts < 2 * SURE:
        return [f"Для висновків замало даних: роликів зі статистикою {posts}, потрібно щонайменше {2 * SURE}."]
    found = []
    for name, rows in tables.items():
        sure = [r for r in rows if r["posts"] >= SURE]
        if len(sure) > 1 and sure[0]["median"] >= 1.5 * sure[-1]["median"]:
            found.append(f"{name}: найкраще заходить «{sure[0]['name']}», зазвичай {spaced(sure[0]['median'])} переглядів проти {spaced(sure[-1]['median'])} у «{sure[-1]['name']}».")
    if len(watched) >= SURE and median(watched) < 0.5:
        found.append(f"Ролики дивляться в середньому на {round(100 * median(watched))}%. Обрізайте початок, щоб найцікавіше було в перші 2 секунди.")
    return found or ["Помітної різниці між стримерами, часом і довжиною поки немає."]


def view() -> dict:
    """Усе для вкладки «Акаунти»."""
    data, ahead = load(), [date.today() + timedelta(days=n) for n in range(15)]

    def plan(key: str) -> dict:
        """Години публікацій на два тижні вперед: вікно показує ще не зайняті як порожні місця."""
        own = paced(data, key)
        return {str(d): day_times(own, d.weekday(), NETS[data["accounts"][key]["net"]].hours) for d in ahead} if own.on else {}

    rows = [{"id": key, "name": a["name"], "net": a["net"], "site": NETS[a["net"]].name, "link": a["link"], "plan": plan(key), "daily": a.get("daily"),
             "problem": a["problem"] or ("Вхід у Google більше не діє. Увійдіть ще раз." if key == DIRECT and not linked(key) else ""),
             "missing": missing(data, key, datetime.now()), "next": (datetime.fromisoformat(a["searched"]) + SEARCH_EVERY).isoformat(timespec="minutes") if a.get("searched") else None, "set": account(data, key).model_dump(), "report": report(items_of(data, key))}
            for key, a in data["accounts"].items()]
    shown = sorted((i for i in data["queue"] if i["state"] != "no"), key=lambda i: i["when"])[-300:]
    for i in shown:  # власник має бачити саме той файл, який піде в цю соцмережу
        path = Dirs(i["streamer"], False).ready / i["file"]
        if i["state"] != "sent":
            path, i["ad"] = version(data["accounts"][i["account"]]["net"], path)
            i["clean"] = path.parent.name == CLEAN and path.is_file()
        i["version"] = path.stat().st_mtime_ns if path.is_file() else 0
        if DAY_FULL.search(i.get("error") or ""):
            i["error"] = "На той день у Buffer вже немає місця. «Повторити» поставить ролик на вільний день."
    names = {a["id"]: f"{a['name']} · {a['site']}" for a in rows}
    return {"connected": buffer_api.connected(), "telegram": bool(telegram_send), "accounts": rows, "queue": shown, "synced": data.get("synced"),
            "compare": table(measured(data["queue"]), lambda i: names[i["account"]])}
