"""Ключ Вжика. Його підписує бот продажу закритим ключем, а тут лише відкритий: ним можна перевірити підпис, але не створити новий."""
import base64
import hashlib
import json
import re

from config import ROOT, PipelineError, save_json, settings

N, E = int(
    "8a029cde7a36d2779fd882a78325f38b09b950526edfcc7889d4089fc7a7af5cb1e0de1d8b0a6499bbc4ce19c5bd8f6edbefa3546b3b01f4e2e0425ac92fcda5"
    "599d5e691a3439d68ccc3cb100097035fdaa0c22e64ef5781ddba2f800b653cb73158d97bd80de3a42b80c91521999343bc6f6f9f72296024b837df0a083f1e6"
    "87ad4f0a8e531c126d3f29213ab7c953aaef6cf04d0b1874b4878f93c8fab43993011b4f1dbbe4c225c9548aa0acd4311dd04cd4327864cd8f1402e17b0522c7"
    "9f782bd8b5e562f5cf7bde85a1971fe1a131c6f96c1973cc1524fe4525d8be22fa1cd093f4917044ab15a9d5e805b12361a2a958853a0fe32e00ec1ed850c267", 16), 65537
FREE = 3  # стільки різних роликів можна зібрати без ключа
TRIAL = ROOT / "profiles" / "_trial.json"
BUY = "https://t.me/vzhyksellbot?start=app"  # куди веде кнопка «Купити ключ»; порожньо - кнопки немає


def padded(data: bytes, n: int) -> int:
    """Те, що підписують за RSA PKCS#1 v1.5 із SHA-256."""
    digest = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(data).digest()
    size = (n.bit_length() + 7) // 8
    return int.from_bytes(b"\0\1" + b"\xff" * (size - len(digest) - 3) + b"\0" + digest)


def read(key: str) -> dict | None:
    """Що записано в ключі: номер замовлення, покупець, дата. None - ключ не справжній."""
    try:
        data, sign = (base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
                      for part in re.sub(r"\s+", "", key).removeprefix("VZHYK-").split("."))
        return json.loads(data) if pow(int.from_bytes(sign), E, N) == padded(data, N) else None
    except ValueError:
        return None


def tried() -> list[str]:
    return json.loads(TRIAL.read_text("utf-8")) if TRIAL.exists() else []


def state() -> dict:
    """Для вікна: чий ключ або скільки безплатних роликів лишилося."""
    found = read(settings().get("key", ""))
    return {"who": found and (found.get("who") or f"№ {found.get('n')}"), "left": max(0, FREE - len(tried())), "buy": BUY}


def owned() -> bool:
    return bool(read(settings().get("key", "")))


def allowed(video: str) -> bool:
    """Чи можна зібрати ролик. Зібраний раніше можна перезбирати скільки завгодно."""
    return owned() or video in (done := tried()) or len(done) < FREE


def used(video: str) -> None:
    if video not in (done := tried()) and len(done) < FREE:
        save_json(TRIAL, [*done, video])


def checked(key: str) -> str:
    """Ключ без зайвих пробілів або помилка."""
    if not read(key):
        raise PipelineError("Ключ не підходить. Скопіюйте його з повідомлення бота повністю.")
    return re.sub(r"\s+", "", key)
