"""Завантаження роликів на YouTube: вхід через Google (OAuth) і передача файлу, що переживає обрив зв'язку.

Ключ застосунку й вхід лежать у secrets/ і нікуди, крім серверів Google, не надсилаються.
"""
import base64
import hashlib
import http.client
import json
import re
import secrets
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

from config import ROOT, PipelineError, Wait

AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
REVOKE = "https://oauth2.googleapis.com/revoke"
CHANNELS = "https://www.googleapis.com/youtube/v3/channels"
VIDEOS = "https://www.googleapis.com/youtube/v3/videos"
UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.readonly"]
SECRETS = ROOT / "secrets"
CHUNK = 4 * 1024 * 1024  # має бути кратним 256 КБ
RETRIES = 6
PRIVACY = ("private", "unlisted", "public")
GAMING = "20"
HINTS = {
    "accessNotConfigured": "У проєкті Google не увімкнено YouTube Data API v3. Увімкніть і повторіть за кілька хвилин.",
    "quotaExceeded": "Денний ліміт YouTube API вичерпано. Він оновлюється опівночі за тихоокеанським часом.",
    "uploadLimitExceeded": "YouTube тимчасово обмежив кількість завантажень на цей канал. Спробуйте завтра.",
    "youtubeSignupRequired": "На цьому акаунті Google немає каналу YouTube.",
}
pending: dict = {}  # вхід, який зараз триває: state, verifier, redirect


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None  # інакше urllib поніс би токен на іншу адресу; 308 у YouTube взагалі не переадресація


opener = urllib.request.build_opener(NoRedirect)


def call(method: str, url: str, data: bytes | None = None, headers: dict | None = None):
    """Повертає (код, заголовки, тіло) і для помилкових відповідей. Обрив зв'язку: OSError."""
    request = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with opener.open(request, timeout=60) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.headers, e.read()
    except http.client.HTTPException as e:  # відповідь обірвалася посередині
        raise OSError(str(e)) from e


def explain(code: int, body: bytes) -> PipelineError:
    try:
        error = json.loads(body)["error"]
        reason = error["errors"][0]["reason"] if isinstance(error, dict) else error
        text = error["message"] if isinstance(error, dict) else error
    except (ValueError, KeyError, IndexError, TypeError):
        reason, text = "", f"код {code}"
    text = HINTS.get(reason) or f"YouTube відмовив: {re.sub('<[^>]+>', '', text)}"
    return Wait(text, 180) if reason in ("quotaExceeded", "uploadLimitExceeded") else PipelineError(text)


def read(name: str) -> dict:
    path = SECRETS / name
    return json.loads(path.read_text("utf-8")) if path.exists() else {}


def write(name: str, data: dict) -> None:
    SECRETS.mkdir(exist_ok=True)
    (SECRETS / ".gitignore").write_text("*\n", "utf-8")  # щоб ключі не потрапили в бекап на GitHub
    tmp = SECRETS / f"{name}.tmp"
    tmp.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    tmp.replace(SECRETS / name)


# --- Вхід --------------------------------------------------------------------

def status() -> dict:
    return {"client": bool(read("client.json")), "channel": read("token.json").get("channel")}


def save_client(text: str) -> None:
    try:
        data = json.loads(text)
        app = data.get("installed")
    except (ValueError, AttributeError) as e:
        raise PipelineError("Це не той файл. Потрібен JSON, завантажений зі сторінки Clients у Google.") from e
    if not app and "web" in data:
        raise PipelineError("Цей ключ створено для сайту. Створіть новий із типом «Desktop app».")
    if not app or not app.get("client_id") or not app.get("client_secret"):
        raise PipelineError("У файлі немає ключа застосунку «Desktop app».")
    write("client.json", {k: app[k] for k in ("client_id", "client_secret")})


def token_request(**params) -> dict:
    client = read("client.json")
    if not client:
        raise PipelineError("Спершу додайте файл ключа Google")
    try:
        code, _, body = call("POST", TOKEN, urlencode({**client, **params}).encode())
    except OSError as e:
        raise Wait(f"Немає зв'язку з Google: {e}") from e
    if code == 200:
        return json.loads(body)
    if b"invalid_grant" in body:
        (SECRETS / "token.json").unlink(missing_ok=True)
        raise Wait("Вхід у Google більше не діє. Увійдіть ще раз.")
    raise explain(code, body)


def login_url(redirect: str) -> str:
    client = read("client.json")
    if not client:
        raise PipelineError("Спершу додайте файл ключа Google")
    verifier = secrets.token_urlsafe(64)
    pending.clear()
    pending.update(state=secrets.token_urlsafe(32), verifier=verifier, redirect=redirect)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return AUTH + "?" + urlencode({
        "client_id": client["client_id"], "redirect_uri": redirect, "response_type": "code", "scope": " ".join(SCOPES),
        "state": pending["state"], "code_challenge": challenge, "code_challenge_method": "S256",
        "prompt": "consent select_account"})


def finish_login(query: dict) -> str:
    """Google повернув власника у студію. Повертає назву підключеного каналу."""
    login = dict(pending)
    if not login or not secrets.compare_digest(login["state"].encode(), query.get("state", "").encode()):
        raise PipelineError("Цей вхід застарів. Натисніть «Увійти в Google» у Вжику ще раз.")
    pending.clear()  # одноразовий
    if "code" not in query:
        raise PipelineError("Вхід скасовано")
    token = token_request(grant_type="authorization_code", code=query["code"], code_verifier=login["verifier"],
                          redirect_uri=login["redirect"])
    if not set(SCOPES) <= set(token.get("scope", "").split()):
        raise PipelineError("Не всі дозволи надано. Увійдіть ще раз і поставте обидві галочки.")
    try:
        code, _, body = call("GET", CHANNELS + "?part=snippet&mine=true",
                             headers={"Authorization": "Bearer " + token["access_token"]})
    except OSError as e:
        raise PipelineError(f"Немає зв'язку з YouTube: {e}") from e
    if code != 200:
        raise explain(code, body)
    items = json.loads(body).get("items")
    if not items:
        raise PipelineError(HINTS["youtubeSignupRequired"])
    channel = items[0]["snippet"]["title"]
    write("token.json", {"refresh_token": token["refresh_token"], "channel": channel})
    return channel


def forget() -> None:
    """Відкликає доступ у Google і забуває вхід. Ключ застосунку лишається."""
    if token := read("token.json").get("refresh_token"):
        try:
            call("POST", REVOKE, urlencode({"token": token}).encode())
        except OSError as e:
            raise PipelineError(f"Немає зв'язку з Google, доступ не відкликано: {e}") from e
    (SECRETS / "token.json").unlink(missing_ok=True)


# --- Завантаження ------------------------------------------------------------

def describe(text: str, privacy: str, publish_at: str | None, paid: bool = False) -> dict:
    """Перший рядок підпису стає назвою, решта описом."""
    title, _, description = text.strip().partition("\n")
    title, description = title.strip(), description.strip()
    if not title or len(title) > 100:
        raise PipelineError("Перший рядок підпису - це назва: від 1 до 100 символів")
    if len(description) > 5000:
        raise PipelineError("Опис для YouTube задовгий")
    if "<" in text or ">" in text:
        raise PipelineError("YouTube не приймає знаки < та > у назві й описі")
    if privacy not in PRIVACY:
        raise PipelineError("Невідомий доступ до відео")
    state = {"privacyStatus": privacy, "selfDeclaredMadeForKids": False}
    if publish_at:
        when = datetime.fromisoformat(publish_at)
        if when.tzinfo is None or when <= datetime.now(timezone.utc):
            raise PipelineError("Дата публікації вже минула")
        state |= {"privacyStatus": "private", "publishAt": when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    meta = {"snippet": {"title": title, "description": description, "categoryId": GAMING}, "status": state}
    if paid:
        meta["paidProductPlacementDetails"] = {"hasPaidProductPlacement": True}
    return meta


def access() -> dict:
    refresh = read("token.json").get("refresh_token")
    if not refresh:
        raise Wait("Спершу увійдіть у Google")
    return {"Authorization": "Bearer " + token_request(grant_type="refresh_token", refresh_token=refresh)["access_token"]}


def videos(ids: list[str]) -> dict[str, dict]:
    """Доступ і лічильники власних відео. Видалених у відповіді немає."""
    found, auth = {}, access()
    for n in range(0, len(ids), 50):  # більше за раз YouTube не приймає
        try:
            code, _, body = call("GET", f"{VIDEOS}?part=status,statistics&id={','.join(ids[n:n + 50])}", headers=auth)
        except OSError as e:
            raise Wait(f"Немає зв'язку з YouTube: {e}") from e
        if code != 200:
            raise explain(code, body)
        found |= {v["id"]: v for v in json.loads(body)["items"]}
    return found


def upload(path: Path, meta: dict, progress) -> dict:
    """Повертає опис відео від YouTube. Після обриву питає, скільки байтів дійшло, і продовжує з того місця."""
    auth = access()
    with path.open("rb") as f:
        size = f.seek(0, 2)
        try:
            code, headers, body = call("POST", UPLOAD + "?uploadType=resumable&part=" + ",".join(meta), json.dumps(meta).encode(), {
                **auth, "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Length": str(size), "X-Upload-Content-Type": "video/mp4"})
        except OSError as e:
            raise Wait(f"Немає зв'язку з YouTube: {e}") from e
        if code != 200:
            raise explain(code, body)
        session, sent, fails, asking = headers["Location"], 0, 0, False
        while fails <= RETRIES:
            if asking:
                data, span = b"", f"bytes */{size}"
            else:
                f.seek(sent)
                data = f.read(CHUNK)
                span = f"bytes {sent}-{sent + len(data) - 1}/{size}"
            try:
                code, headers, body = call("PUT", session, data, {**auth, "Content-Type": "video/mp4", "Content-Range": span})
            except OSError:
                code = 503
            if code in (200, 201):
                progress(size, size)
                return json.loads(body)
            if code == 308:
                got = int(headers["Range"].rpartition("-")[2]) + 1 if headers["Range"] else 0
                if got > sent:
                    fails = 0
                elif not asking:
                    fails += 1
                sent, asking = got, got >= size  # усе дійшло, але відео ще не підтверджено: перепитуємо
                progress(sent, size)
                if asking:
                    fails += 1
                    time.sleep(1)
            elif code in (500, 502, 503, 504):
                time.sleep(2 ** fails)
                fails, asking = fails + 1, True
            else:
                raise explain(code, body)
    raise PipelineError("Зв'язок із YouTube обривається. Перевірте в YouTube Studio, чи не з'явилося відео, і повторіть.")
