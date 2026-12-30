"""Бот Telegram: готові ролики приходять на телефон, і звідти ж можна попросити нові.

У кожного власника свій бот від @BotFather, тому Вжик говорить із Telegram напряму: спільного сервера немає, і чужих роликів ніхто не бачить.
Бот слухає одну людину: ту, що відкрила його за одноразовим кодом із вікна.
"""
import json
import re
import secrets
import tempfile
import threading
import time
import uuid
from html import escape
from pathlib import Path

import keys
from config import Dirs, PipelineError, Wait, channel_of, load_profile, profile_of, settings, title_of
from download import open_page, page_channel
from media import probe, run_ffmpeg, video_encoder
from words import say
from youtube import call, read, write

API = "https://api.telegram.org"
FILE = "telegram.json"
OLD = Path.home() / "Desktop" / "боти" / "Кліп-бот" / "clip_bot.json"  # бот, який автор під'єднав ще до цього файлу
LIMIT = 49 * 1024 * 1024  # бот може надіслати до 50 МБ
CODE_LIFE, TRIES = 600, 10  # скільки секунд діє код підключення і скільки разів можна помилитися
COUNTS, PERIOD = (3, 5, 10), "7d"
pairing: dict = {}  # бот, який зараз підключають: token, name, code, until, tries
names: dict[str, str] = {}  # токен -> нік бота
jobs: list[dict] = []  # роботи, з яких ще не все надіслано
asked: list[dict] = []  # роботи, які попросили з телефона: їм потрібна відповідь
sent: set = set()
trouble = {"listen": "", "send": ""}
gate = threading.Lock()  # щоб робота з телефона не скінчилася раніше, ніж ми запам'ятаємо, хто її просив


# --- Telegram ----------------------------------------------------------------

def api(token: str, method: str, video: Path | None = None, **fields):
    if video:
        edge = uuid.uuid4().hex
        parts = [f'--{edge}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items()]
        parts += [f'--{edge}\r\nContent-Disposition: form-data; name="video"; filename="{video.name}"\r\nContent-Type: video/mp4\r\n\r\n'.encode(),
                  video.read_bytes(), f"\r\n--{edge}--\r\n".encode()]
        body, kind = b"".join(parts), f"multipart/form-data; boundary={edge}"
    else:
        body, kind = json.dumps(fields).encode(), "application/json"
    try:
        code, _, answer = call("POST", f"{API}/bot{token}/{method}", body, {"Content-Type": kind})
    except OSError as e:
        raise Wait("Немає зв'язку з Telegram") from e
    try:
        data = json.loads(answer)
    except ValueError:
        data = {}
    if data.get("ok"):
        return data["result"]
    why = data.get("description") or f"код {code}"
    if code == 429 or "too many requests" in why.lower():  # інколи цей ліміт приходить із кодом 400
        time.sleep(min(60, (data.get("parameters") or {}).get("retry_after", 5) + 1))
        raise Wait("Telegram просить зачекати: забагато повідомлень")
    if code == 401:
        raise PipelineError("Токен не підходить. Скопіюйте його з повідомлення @BotFather повністю.")
    if code == 409:
        raise Wait("Цим ботом уже керує інша програма. Створіть для Вжика окремого.")
    raise (Wait if code >= 500 else PipelineError)(f"Telegram відмовив: {why}")


def account(streamer: str = "") -> dict:
    """Токен і співрозмовник. Порожньо - бота немає."""
    own = OLD.with_name(f"telegram-{streamer}.json")  # у стримера може бути окремий бот
    if not (streamer and own.is_file()):
        if saved := read(FILE):
            return saved if saved.get("chat") else {}
        own = OLD
    old = json.loads(own.read_text("utf-8-sig")) if own.is_file() else {}
    return {"token": old["telegram_token"], "chat": old["telegram_chat_id"]} if old.get("telegram_token") and old.get("telegram_chat_id") else {}


def connected() -> bool:
    return bool(account())


def active() -> bool:
    return keys.owned() and connected()


def view() -> dict:
    """Для вікна: без токена."""
    if pairing and time.time() > pairing["until"]:
        pairing.clear()
    own = account()
    return {"on": bool(own), "name": own.get("name") or names.get(own.get("token"), ""), "all": settings().get("bot_all", True), "trouble": say(trouble["listen"] or trouble["send"]),
            "pair": {"name": pairing["name"], "code": pairing["code"], "link": f"https://t.me/{pairing['name']}?start={pairing['code']}"} if pairing else None}


def connect(token: str) -> None:
    if not keys.owned():
        raise PipelineError("Бот працює лише з ключем Вжика")
    if not (found := re.search(r"\d+:[\w-]{30,}", token, re.A)):  # можна вставити й усе повідомлення BotFather
        raise PipelineError("Токен не підходить. Скопіюйте його з повідомлення @BotFather повністю.")
    me = api(found[0], "getMe")
    if api(found[0], "getWebhookInfo").get("url"):
        raise PipelineError("Цим ботом уже керує інша програма. Створіть для Вжика окремого.")
    trouble.update(listen="", send="")
    pairing.update(token=found[0], name=me["username"], code=f"{secrets.randbelow(10 ** 8):08}", until=time.time() + CODE_LIFE, tries=0)


def forget() -> None:
    pairing.clear()
    write(FILE, {"off": True})


def pair(message: dict) -> None:
    """Перший, хто надішле код із вікна, стає власником бота."""
    if message["chat"]["type"] != "private":
        return
    if re.sub(r"\D", "", message.get("text") or "") != pairing["code"]:
        pairing["tries"] += 1
        if pairing["tries"] >= TRIES:
            pairing.clear()
        return
    own = {"token": pairing["token"], "name": pairing["name"], "chat": message["chat"]["id"]}
    write(FILE, own)
    pairing.clear()
    greet(own)


# --- Розмова -----------------------------------------------------------------

def tell(own: dict, text: str, *rows: list[tuple[str, str]]) -> None:
    """rows - рядки кнопок: напис і команда."""
    api(own["token"], "sendMessage", chat_id=own["chat"], text=text[:4000], link_preview_options={"is_disabled": True},
        reply_markup={"inline_keyboard": [[{"text": name, "callback_data": data} for name, data in row] for row in rows]})


def greet(own: dict) -> None:
    tell(own, say("Вжик слухає. Надішліть посилання на стрім Twitch, Kick чи YouTube, і я наріжу його на ролики. Посилання на канал відкриє його ефір і кліпи.") + "\n\n" + say("Готові ролики прийдуть сюди. Комп'ютер має бути ввімкнений, а Вжик запущений."),
         [(say("Стримери"), "people"), (say("Що робить Вжик"), "status")])


def offer(own: dict, link: str) -> None:
    """Що зробити з посиланням. Кнопки беруть його з цього ж повідомлення, тож працюють і після перезапуску Вжика."""
    if channel := channel_of(link):
        tell(own, f"https://{channel}", [(say("Дивитися ефір"), "watch")], [(say("Кліпи за тиждень"), "clips")])
    else:
        tell(own, f"{link}\n\n" + say("Скільки роликів зробити?"), [(str(n), f"cut:{n}") for n in COUNTS])


def people(own: dict, desk) -> None:
    found = sorted((p for p in desk.people() if channel_of(p["channel"]) and len(p["name"].encode()) < 60), key=lambda p: not p["live"])[:40]
    rows = [[(("🔴 " if p["live"] else "") + p["name"], "who:" + p["name"]) for p in found[i:i + 2]] for i in range(0, len(found), 2)]
    tell(own, say("Кого нарізати?") if rows else say("Стримерів ще немає. Надішліть посилання на канал."), *rows)


def status(own: dict, desk) -> None:
    lines, stops = [], []
    for kind, state in (("job", desk.job.state), ("watch", desk.watcher.state)):
        if state["running"]:
            now = state["progress"] or {}
            share = f" {100 * now['completed'] / now['total']:.0f}%" if now.get("total") else ""
            lines.append(f"{state['streamer']}: {say(now.get('description') or 'Готуюся')}{share}")
            stops.append([(say("Зупинити") + f": {state['streamer']}", f"stop:{kind}:{state['id']}")])
    tell(own, "\n".join(lines) or say("Зараз Вжик вільний."), *stops, [(say("Оновити"), "status")])


def streamer_at(desk, link: str) -> str:
    """Профіль для посилання. Нового стримера додає так само, як вікно."""
    channel, nick = channel_of(link), ""
    if not channel:
        page, _ = open_page(link)
        channel, nick = page_channel(page), page.get("uploader_id") or page.get("uploader") or ""
    name = profile_of(channel) if channel else re.sub(r"[^\w-]", "", nick).lstrip("-") or "telegram"
    if name not in desk.streamers():
        desk.add_streamer({"streamer": channel}) if channel else load_profile(name)
    return name


def press(own: dict, desk, command: str, text: str) -> None:
    command, _, value = command.partition(":")
    link = re.search(r"https?://\S+", text)
    if command == "status":
        status(own, desk)
    elif command == "people":
        people(own, desk)
    elif command == "who":
        offer(own, desk.raw_profile(desk.known(value)).channel)
    elif command == "stop":
        kind, _, number = value.partition(":")
        worker = desk.watcher if kind == "watch" else desk.job
        if str(worker.state["id"]) == number and worker.state["running"]:  # кнопка зі старого повідомлення нову роботу не зупинить
            worker.stop()
            tell(own, say("Зупинено"))
        else:
            status(own, desk)
    elif command in ("cut", "watch", "clips") and link:
        body = {"cut": {"action": "url", "url": link[0], "auto": value}, "watch": {"action": "watch", "url": link[0], "auto": 5},
                "clips": {"action": "clips", "period": PERIOD, "auto": 5}}[command]
        name = streamer_at(desk, link[0])
        with gate:
            desk.run({"streamer": name, **body})
            asked.append((desk.watcher if command == "watch" else desk.job).state)
        tell(own, say("Почав. Готові ролики надсилатиму сюди.") + f"\n{name}", [(say("Що робить Вжик"), "status")])


def handle(own: dict, desk, update: dict) -> None:
    button = update.get("callback_query")
    message = button["message"] if button else update.get("message") or {}
    who = (button or message).get("from", {}).get("id")
    if who != own["chat"] or message["chat"]["id"] != own["chat"]:
        return  # чужим бот не відповідає
    if button:
        api(own["token"], "answerCallbackQuery", callback_query_id=button["id"])
        return press(own, desk, button["data"], message.get("text") or "")
    text = (message.get("text") or "").strip()
    link = re.search(r"https?://\S+", text)
    if link or channel_of(text):
        offer(own, link[0] if link else text)
    elif text.startswith(("/status", "/streamers")):
        status(own, desk) if text.startswith("/status") else people(own, desk)
    else:
        greet(own)


def listen(desk) -> None:
    offset: dict[str, int] = {}
    while True:
        try:
            view()  # прострочений код зникає
            now, own = dict(pairing), account()
            token = now.get("token") or own.get("token")
            if not token or not keys.owned():
                time.sleep(2)
                continue
            if token not in names:
                api(token, "setMyCommands", commands=[{"command": "status", "description": say("Що робить Вжик")}, {"command": "streamers", "description": say("Стримери")}])
                names[token] = api(token, "getMe")["username"]
            for update in api(token, "getUpdates", offset=offset.get(token, 0), timeout=10, allowed_updates=["message", "callback_query"]):
                offset[token] = update["update_id"] + 1
                try:
                    if now:
                        if pairing and update.get("message"):
                            pair(update["message"])
                    else:
                        handle(own, desk, update)
                except Wait:
                    raise
                except (PipelineError, desk.Conflict) as e:
                    tell(own, say(str(e)))
            trouble["listen"] = ""
        except PipelineError as e:
            trouble["listen"] = str(e)
            time.sleep(10)
        except Exception as e:
            desk.log_crash()
            trouble["listen"] = f"Збій бота: {e}. Подробиці у studio.log"
            time.sleep(10)


# --- Ролики ------------------------------------------------------------------

def send(path: Path, seconds: float, text: str, streamer: str = "") -> None:
    """Надсилає ролик. Завеликий для Telegram спершу стискає, сам файл не міняється."""
    own = account(streamer)
    if not own:
        raise PipelineError("Бот Telegram не підключено: шестерня вгорі праворуч → «Telegram»")
    with tempfile.TemporaryDirectory(prefix="vzhyk-") as folder:
        if path.stat().st_size > LIMIT:
            small, rate = Path(folder) / "video.mp4", f"{max(500, int(LIMIT * 8 * .93 / 1000 / seconds) - 160)}k"
            run_ffmpeg(["-i", path, "-c:v", video_encoder()[1], "-b:v", rate, "-maxrate", rate, "-bufsize", rate, "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", small])
            path = small
        for left in (2, 1, 0):
            try:
                return api(own["token"], "sendVideo", path, chat_id=own["chat"], caption=text[:1024], parse_mode="HTML", supports_streaming="true",
                           duration=int(seconds), width=1080, height=1920)
            except Wait:
                if not left:
                    raise
                time.sleep(3)


def ready(state: dict, mine: bool) -> list[Path]:
    """Ролики, які зібрала ця робота і яких ще не надіслано. Для акаунтів збирає автопілот: ті приходять за розкладом."""
    if not state["renders"] or state["action"] == "farm" or not (mine or settings().get("bot_all", True)):
        return []
    found = [(p.stat().st_mtime, p) for p in Dirs(state["streamer"], False).ready.glob("*.mp4") if not p.name.endswith(".part.mp4")]
    return [p for at, p in sorted(found) if state["started"] <= at <= state.get("ended", at) and (p, at) not in sent]


def report(state: dict) -> str:
    if state["stopped"]:
        return say("Зупинено")
    told = [x["text"] for x in state["log"] if x["level"] in ("warn", "error")]
    return "\n".join(map(say, told[-3:])) or say("Готово")


def step() -> None:
    """Надсилає все, що вже готове, і звітує про роботи, які попросили з телефона."""
    for state in jobs[:]:
        with gate:
            over, mine = not state["running"], any(state is s for s in asked)  # до пошуку: останній ролик міг з'явитися саме тепер
        if active():
            for path in ready(state, mine):
                mark = path, path.stat().st_mtime
                try:
                    send(path, probe(path)["duration"], f"<b>{escape(title_of(path))}</b>\n{escape(state['streamer'])}")
                    trouble["send"] = ""
                except Wait:
                    raise
                except PipelineError as e:
                    trouble["send"] = str(e)
                sent.add(mark)
            if over and mine:
                tell(account(), f"{state['streamer']}\n{report(state)}")
        if over:
            jobs.remove(state)
            asked[:] = [s for s in asked if s is not state]


def deliver(desk) -> None:
    while True:
        try:
            step()
        except PipelineError as e:  # немає зв'язку: ролики лишаються в черзі
            trouble["send"] = str(e)
            time.sleep(15)
        except Exception:
            desk.log_crash()
            time.sleep(15)
        time.sleep(3)


def start(desk) -> None:
    for work in (listen, deliver):
        threading.Thread(target=work, args=(desk,), daemon=True).start()
