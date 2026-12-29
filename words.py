"""Мови вікна. Код пишеться українською, а words.txt дає до кожної фрази російську й англійську.

Рядок words.txt: українською|російською|англійською. {} - місце, куди в повідомленні стає назва чи число.
Вікно перекладається цілком ще до показу, тому назви кліпів і текст субтитрів переклад не зачіпає.
"""
import ctypes
import re
from functools import cache, lru_cache

from config import ROOT, settings

LANGS = ("uk", "ru", "en")
# Шматок тексту в studio.html між лапками, тегами чи підстановками. \n та інші \х у JS пропускаємо окремо
CHUNK = re.compile(r"""\\.|[^"`<>{}$\\\n]*[А-яіїєґІЇЄҐ][^"`<>{}$\\\n]*""")


def language() -> str:
    """Вибрана мова, а доки не вибрано - мова Windows."""
    chosen = settings().get("lang")
    if chosen in LANGS:
        return chosen
    return {0x22: "uk", 0x19: "ru"}.get(ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF, "en")


@cache
def table(lang: str) -> dict[str, str]:
    rows = [line.split("|") for line in (ROOT / "words.txt").read_text("utf-8").splitlines() if line and not line.startswith("# ")]
    return {row[0].strip(): row[LANGS.index(lang)].strip() for row in rows}


@cache
def patterns(lang: str) -> list[tuple[re.Pattern, str]]:
    """Фрази з місцями {}: що більше в них сталого тексту, то раніше їх пробуємо."""
    keys = sorted((k for k in table(lang) if "{}" in k), key=lambda k: -len(k.replace("{}", "")))
    return [(re.compile("(.*?)".join(map(re.escape, k.split("{}"))), re.S), table(lang)[k]) for k in keys]


def say(text: str, lang: str | None = None) -> str:
    """Перекладає повідомлення сервера. Незнайоме лишає як є."""
    return _say(text, lang or language())


@lru_cache(4096)  # вікно питає про журнал двічі на секунду
def _say(text: str, lang: str) -> str:
    if lang == "uk" or not text:
        return text
    if (ready := table(lang).get(text.strip())) is not None:
        return ready
    for pattern, ready in patterns(lang):
        if match := pattern.fullmatch(text.strip()):
            parts = iter(match.groups())
            return re.sub(r"\{\}", lambda _: say(next(parts), lang), ready)
    return text


def translated(html: str, lang: str) -> str:
    """Вікно потрібною мовою."""
    if lang == "uk":
        return html

    def swap(match: re.Match) -> str:
        text = match[0]
        ready = table(lang).get(text.strip()) if text[0] != "\\" else None
        return text if ready is None else text.replace(text.strip(), ready)
    return CHUNK.sub(swap, html).replace('<html lang="uk"', f'<html lang="{lang}"').replace('"uk-UA"', {"ru": '"ru-RU"', "en": '"en-GB"'}[lang])
