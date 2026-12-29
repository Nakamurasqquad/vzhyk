"""Buffer: сервіс, якому TikTok та Instagram дозволяють публікувати відкриті пости. Передаємо йому ролик і час, забираємо статистику.

Ключ створює власник у своєму Buffer; він лежить у secrets/ і надсилається лише на сервери Buffer.
"""
import base64
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

import youtube
from config import PipelineError, Wait
from youtube import call, read, write

API = "https://api.buffer.com"
UPLOADS = "https://uploads.buffer.com/uploads"
FILE = "buffer.json"
CHUNK = 48 * 1024 * 1024  # один запит у Buffer може нести до 100 МБ
RETRIES = 5

CHANNELS = """query Channels($input: ChannelsInput!) { channels(input: $input) {
  id name displayName service externalLink isDisconnected isLocked isQueuePaused } }"""
CREATE = """mutation Create($input: CreatePostInput!) { createPost(input: $input) {
  __typename ... on PostActionSuccess { post { id } } ... on MutationError { message } } }"""
DELETE = "mutation Delete($input: DeletePostInput!) { deletePost(input: $input) { __typename ... on MutationError { message } } }"
ASSETS = "query Assets($input: AssetsInput!) { assets(input: $input) { edges { node { id status } } } }"
POSTS = """query Posts($input: PostsInput!, $after: String) { posts(first: 50, after: $after, input: $input) {
  pageInfo { hasNextPage endCursor }
  edges { node { id channelId status dueAt externalLink error { message } metrics { type value } } } } }"""


class Lost(Wait):
    """Відповідь не дійшла, тож невідомо, чи виконано запит."""


def connected() -> bool:
    return bool(read(FILE).get("key"))


def explain(code: int, headers, body: bytes) -> PipelineError:
    try:
        error = json.loads(body)["errors"][0]
        kind, text = error.get("extensions", {}).get("code", ""), error["message"]
    except (ValueError, KeyError, IndexError, TypeError):
        kind, text = "", f"код {code}"
    if code == 429 or kind == "RATE_LIMIT_EXCEEDED":
        after = str(headers["Retry-After"] or "")
        minutes = int(after) // 60 + 1 if after.isdigit() else 10
        return Wait(f"Buffer просить зачекати {minutes} хв: вичерпано ліміт запитів", minutes)
    if code == 401 or kind in ("UNAUTHENTICATED", "UNAUTHORIZED"):
        return Wait("Ключ Buffer не діє. Створіть новий і підключіть ще раз.")
    if code == 403 or kind == "FORBIDDEN":
        return Wait("Ключу Buffer бракує дозволів. Створіть новий з усіма галочками.")
    if code >= 500:
        return Lost(f"Buffer зараз не відповідає ({text})")
    return PipelineError(f"Buffer відмовив: {text}")


def request(method: str, url: str, data: bytes | None, headers: dict):
    try:
        return call(method, url, data, headers)
    except OSError as e:
        raise Lost(f"Немає зв'язку з Buffer: {e}") from e


def auth(key: str | None = None) -> dict:
    key = key or read(FILE).get("key")
    if not key:
        raise Wait("Спершу підключіть Buffer")
    return {"Authorization": f"Bearer {key}"}


def ask(query: str, key: str | None = None, **variables) -> dict:
    code, headers, body = request("POST", API, json.dumps({"query": query, "variables": variables}).encode(),
                                  {**auth(key), "Content-Type": "application/json"})
    try:
        answer = json.loads(body)
    except ValueError:
        answer = {}
    if code != 200 or answer.get("errors") or not answer.get("data"):
        raise explain(code, headers, body)
    return answer["data"]


def done(answer: dict) -> dict:
    """Відмову на зміну Buffer повертає не як помилку, а як відповідь із полем message."""
    if "message" in answer:
        if "scheduled posts limit" in answer["message"].lower():
            raise Wait("У Buffer немає вільного місця. Передам наступний ролик, коли вийде один із запланованих.", 30)
        raise PipelineError(f"Buffer відмовив: {answer['message']}")
    return answer


def connect(key: str) -> None:
    key = key.strip()
    if not re.fullmatch(r"[\x21-\x7e]{8,}", key):
        raise PipelineError("Це не схоже на ключ Buffer. Скопіюйте його ще раз цілком.")
    orgs = [o["id"] for o in ask("query { account { organizations { id } } }", key)["account"]["organizations"]]
    write(FILE, {"key": key, "orgs": orgs})


def forget() -> None:
    (youtube.SECRETS / FILE).unlink(missing_ok=True)


def accounts() -> list[dict]:
    """Акаунти соцмереж, які власник під'єднав у Buffer."""
    return [{**c, "org": org} for org in read(FILE).get("orgs", [])
            for c in ask(CHANNELS, input={"organizationId": org})["channels"]]


def upload(path: Path, org: str, progress) -> str:
    """Передає файл шматками (протокол tus) і чекає, доки Buffer його обробить. Повертає номер файлу в Buffer."""
    before = path.stat()
    size = before.st_size
    headers = {**auth(), "Tus-Resumable": "1.0.0"}
    about = ",".join(f"{k} {base64.b64encode(v.encode()).decode()}" for k, v in (("filename", path.name), ("organizationId", org)))
    code, answer, body = request("POST", UPLOADS, b"", {**headers, "Upload-Length": str(size), "Upload-Metadata": about})
    if code != 201:
        raise explain(code, answer, body)
    place = urljoin(UPLOADS, answer["Location"] or "")
    if not place.startswith(UPLOADS + "/"):  # інакше ключ пішов би на чужу адресу
        raise PipelineError("Buffer повернув незвичну адресу для завантаження")
    sent = fails = 0
    while True:
        with path.open("rb") as f:  # не тримаємо файл відкритим, щоб він не заважав перезбірці
            f.seek(sent)
            data = f.read(CHUNK)
        now = path.stat()
        if (now.st_size, now.st_mtime_ns) != (size, before.st_mtime_ns):
            raise Wait("Ролик перезібрали під час завантаження")
        try:
            code, answer, body = call("PATCH", place, data, {**headers, "Content-Type": "application/offset+octet-stream",
                                                             "Upload-Offset": str(sent)})
        except OSError:
            code = 503
        if code in (200, 204):
            sent, fails = sent + len(data), 0
            progress(sent, size)
            if sent >= size:
                return ready(org, json.loads(body)["id"])
        elif code in (409, 423) or code >= 500:
            fails += 1
            if fails > RETRIES:
                raise Lost("Зв'язок із Buffer обривається")
            time.sleep(2 ** fails)
            try:
                code, answer, _ = call("HEAD", place, headers=headers)  # скільки байтів дійшло насправді
            except OSError:
                continue
            if code in (200, 204) and (answer["Upload-Offset"] or "").isdigit():
                sent = int(answer["Upload-Offset"])
            if sent >= size:  # дійшло все, але номер файлу загубився разом із відповіддю
                raise Lost("Зв'язок із Buffer обірвався наприкінці завантаження")
        else:
            raise explain(code, answer, body)


def ready(org: str, asset: str) -> str:
    for pause in (0, 5, 10, 20, 40, 60, 60, 60, 60, 60):
        time.sleep(pause)
        found = [e["node"] for e in ask(ASSETS, input={"organizationId": org, "ids": [asset]})["assets"]["edges"]]
        if found and found[0]["status"] == "ready":
            return asset
        if found and found[0]["status"] == "failed":
            raise PipelineError("Buffer не зміг обробити цей ролик")
    raise Wait("Buffer довго обробляє ролик")


def create(net: str, channel: str, text: str, asset: str, when: datetime, paid: bool) -> str:
    """Ставить ролик на час when. Далі публікує сам Buffer, ПК може бути вимкнений."""
    about = {"isBrandedContent": True} if paid else None  # позначка TikTok «Платне партнерство»
    if net == "instagram":
        about = {"type": "reel", "shouldShareToFeed": True}
    elif net == "youtube":
        title, _, text = text.partition("\n")
        text = text.strip() or title
        about = {"type": "short", "title": title, "privacy": "public", "madeForKids": False, "categoryId": youtube.GAMING}
    post = {"channelId": channel, "text": text, "schedulingType": "automatic", "mode": "customScheduled",
            "dueAt": utc(when), "assets": [{"video": {"id": asset}}]}
    if about:
        post["metadata"] = {net: about}
    return done(ask(CREATE, input=post)["createPost"])["post"]["id"]


def delete(post: str) -> None:
    done(ask(DELETE, input={"id": post})["deletePost"])


def posts(org: str, channels: list[str], since: datetime) -> list[dict]:
    found, after = [], None
    while True:
        page = ask(POSTS, input={"organizationId": org, "filter": {"channelIds": channels, "dueAt": {"start": utc(since)}}},
                   after=after)["posts"]
        found += [e["node"] for e in page["edges"] or []]
        after = page["pageInfo"]["endCursor"]
        if not page["pageInfo"]["hasNextPage"]:
            return found


def utc(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
