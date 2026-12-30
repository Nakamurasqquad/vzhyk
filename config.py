"""Профілі стримерів і папки конвеєра."""
import json
import msvcrt
import os
import re
import shutil
import time
import winreg
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ROOT = Path(__file__).resolve().parent
VIDEO_EXT = {".mp4", ".mkv"}
ADS = ROOT / "assets" / "ads"
MUSIC = ROOT / "assets" / "music"
INSERTS = ROOT / "assets" / "inserts"  # свої відео, які вставляються в ролик
INSERT_EXT = (".mp4", ".mov", ".webm")
LANGUAGES = ("uk", "ru-uk", "ru", "en")  # мови субтитрів, які пропонує вікно; ru-uk - переклад
SETTINGS = ROOT / "profiles" / "_settings.json"


def settings() -> dict:
    """Спільні налаштування цього ПК: save_dir - папка готових роликів, watermark - водяний знак для всіх стримерів,
    решта - вигляд вікна й мова (див. LOOK в app.py)."""
    try:
        found = json.loads(SETTINGS.read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


if (ROOT / "python").is_dir():  # встановлено інсталятором: усе своє лежить поруч
    os.environ["PATH"] = os.pathsep.join([str(ROOT / "ffmpeg"), str(ROOT / "python" / "Scripts"), os.environ["PATH"]])
    os.environ["PYTHONNOUSERSITE"] = "1"  # чужі пакети користувача не підмішуються
    os.environ.setdefault("HF_HOME", str(ROOT / "models"))


class PipelineError(Exception):
    """Очікувана помилка: показуємо текст без traceback."""


class Wait(PipelineError):
    """Ролик ні до чого: немає зв'язку, вхід не діє або вичерпано ліміт. Спробуємо за minutes хвилин."""

    def __init__(self, text: str, minutes: int = 10):
        super().__init__(text)
        self.minutes = minutes


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")  # одруківка в YAML має бути помилкою, а не тишею


class Webcam(Strict):
    x: float = Field(ge=0, lt=100)
    y: float = Field(ge=0, lt=100)
    w: float = Field(gt=0, le=100)
    h: float = Field(gt=0, le=100)

    @model_validator(mode="after")
    def inside_frame(self):
        if self.x + self.w > 100 or self.y + self.h > 100:
            raise ValueError("рамка вебкамери виходить за межі кадру (x+w і y+h мають бути ≤ 100)")
        return self


class Subtitles(Strict):
    enabled: bool = True
    mask: bool = True  # с*ка замість мату: соцмережі гірше монетизують його в тексті
    font: str = "Arial Black"
    size: int = Field(84, ge=20, le=200)
    color: str = Field("#FFFFFF", pattern=r"^#[0-9A-Fa-f]{6}$")
    highlight: str = Field("#FFE600", pattern=r"^#[0-9A-Fa-f]{6}$")  # слово, яке зараз звучить
    outline: str = Field("#000000", pattern=r"^#[0-9A-Fa-f]{6}$")
    caps: bool = True
    y_percent: float = Field(42, ge=5, le=80)
    words_per_line: int = Field(3, ge=1, le=6)

    @field_validator("font")
    @classmethod
    def no_comma(cls, v):
        if "," in v or "\n" in v:
            raise ValueError("кома в назві шрифту ламає формат ASS")
        return v


class Ad(Strict):
    """Короткий рекламний ролик. Напис «Реклама» додається завжди."""
    file: str = Field(pattern=r"(?i)^[^\\/:]+\.mp4$")  # назва файлу в assets/ads
    mode: Literal["pause", "over"] = "pause"  # ролик завмирає, доки грає реклама, або йде далі під нею
    at_percent: float = Field(50, ge=0, le=100)
    x_percent: float = Field(50, ge=0, le=100)
    y_percent: float = Field(50, ge=0, le=100)
    width_percent: float = Field(100, ge=20, le=100)
    volume: float = Field(1, ge=0, le=2)
    duck: float = Field(0.15, ge=0, le=1)  # гучність самого ролика під час реклами
    green: bool = False
    cut_from: float = Field(0, ge=0)  # яку частину рекламного файлу показувати, секунди
    cut_to: float | None = Field(None, gt=0)

    @model_validator(mode="after")
    def not_empty(self):
        if self.cut_to is not None and self.cut_to - self.cut_from < 0.5:
            raise ValueError("від реклами має лишитися хоча б пів секунди")
        return self


class Audio(Strict):
    """Звук одного кліпу. Час тиші - у секундах чернетки."""
    volume: float = Field(1, ge=0, le=2)
    mutes: list[tuple[float, float]] = Field([], max_length=200)
    music: str | None = Field(None, pattern=r"^[^\\/:]+\.(mp3|m4a|wav)$")  # назва файлу в assets/music
    music_volume: float = Field(0.15, ge=0, le=1)

    @field_validator("mutes")
    @classmethod
    def ordered(cls, v):
        if not all(0 <= a < b < 1e6 for a, b in v):  # NaN теж не пройде
            raise ValueError("ділянка тиші має закінчуватися пізніше, ніж починається")
        return v


class Timed(Strict):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Insert(Timed):
    """Свій відеофайл у ролику: поверх кадру (over) або окремим шматком на весь екран (full)."""
    file: str = Field(pattern=r"^[^\\/:]+\.(mp4|mov|webm)$")  # назва файлу в assets/inserts
    mode: Literal["over", "full"] = "over"
    at: float | Literal["start", "end"] = 0  # секунда чернетки; start і end - лише для full
    x_percent: float = Field(50, ge=0, le=100)
    y_percent: float = Field(50, ge=0, le=100)
    width_percent: float = Field(60, ge=10, le=100)
    volume: float = Field(1, ge=0, le=2)
    duck: float = Field(0.3, ge=0, le=1)  # гучність ролика, поки звучить вставка поверх
    green: bool = False
    cut_from: float = Field(0, ge=0)
    cut_to: float | None = Field(None, gt=0)

    @model_validator(mode="after")
    def sane(self):
        if self.cut_to is not None and self.cut_to - self.cut_from < 0.5:
            raise ValueError("від вставки має лишитися хоча б пів секунди")
        if isinstance(self.at, float) and not 0 <= self.at < 1e6:
            raise ValueError("неправильний час вставки")
        return self


class Note(Timed):
    """Власний напис на екрані."""
    text: str = Field(min_length=1, max_length=200)
    start: float = Field(ge=0, le=1e6)
    end: float = Field(gt=0, le=1e6)
    y_percent: float = Field(22, ge=5, le=95)
    size: int = Field(80, ge=20, le=200)
    color: str = Field("#FFFFFF", pattern=r"^#[0-9A-Fa-f]{6}$")

    @model_validator(mode="after")
    def ordered(self):
        if self.end <= self.start:
            raise ValueError("напис має закінчуватися пізніше, ніж починається")
        return self


class Look(Timed):
    brightness: float = Field(0, ge=-0.3, le=0.3)
    saturation: float = Field(1, ge=0, le=2)
    mirror: bool = False
    fade: bool = False  # плавна поява на початку і згасання наприкінці


class Track(Timed):
    """Тестове: вертикальний кадр їде за обличчям. Працює, коли в ролику немає блоку вебкамери."""
    enabled: bool = False
    who: Literal["big", "left", "right"] = "big"  # кого тримати, коли в кадрі кілька людей
    smooth: float = Field(1.5, ge=0.2, le=5)  # секунд: менше = швидше наздоганяє, більше = спокійніше
    zoom: float = Field(1, ge=1, le=2)
    shift: float = Field(0, ge=-40, le=40)  # на скільки відсотків екрана герой стоїть правіше середини


class Montage(Timed):
    """Монтаж одного кліпу. Увесь час - у секундах чернетки."""
    cuts: list[tuple[float, float]] = Field([], max_length=100)  # вирізані шматки
    speed: float = Field(1, ge=0.5, le=2)
    inserts: list[Insert] = Field([], max_length=12)
    texts: list[Note] = Field([], max_length=40)
    look: Look = Look()

    @field_validator("cuts")
    @classmethod
    def ordered(cls, v):
        if not all(0 <= a < b < 1e6 for a, b in v):
            raise ValueError("вирізаний шматок має закінчуватися пізніше, ніж починається")
        return v

    @classmethod
    def of(cls, edit: dict) -> "Montage":
        return cls.model_validate({k: edit[k] for k in cls.model_fields if k in edit})


class Clips(Strict):
    max_count: int = Field(15, ge=1)
    min_score: float = 1.5


class Profile(Strict):
    display_name: str = ""
    channel: str = ""  # twitch.tv/нік або kick.com/нік: плашка в ролику, топ кліпів і «Дивитися ефір»
    badge: Literal["left", "right", "off"] = "left"  # де стоїть плашка каналу; off = замість неї ім'я текстом
    logo: Path | None = None
    watermark: str = Field(default_factory=lambda: settings().get("watermark", ""), max_length=40)  # маленький напис під плашкою на весь ролик
    language: str | None = None
    webcam: Webcam | Literal[False] | None = None  # None = шукати, False = камери немає
    layout: Literal["crop", "fit"] = "crop"
    track: Track = Track()
    subtitles: Subtitles = Subtitles()
    ad: Ad | None = None
    cta: str = "Підписуйся на {name}!"
    clips: Clips = Clips()
    hype_words: list[str] = [
        "omg", "wow", "insane", "crazy", "clutch", "ace", "holy", "god", "unbelievable",
        "жесть", "капець", "боже", "неймовірно", "офігеть", "охренеть", "капец", "ого", "нереально",
        "красава", "изи", "ізі", "рампага", "ультракилл",
    ]
    chat_words: list[str] = [
        "lul", "lulw", "kekw", "omegalul", "lmao", "w", "pog", "pogchamp", "poggers", "clip",
        "wtf", "gg", "ахах", "ахаха", "хаха", "ору", "клип", "кліп", "жесть",
    ]

    @field_validator("channel")
    @classmethod
    def known_site(cls, v):
        if v.strip() and not channel_of(v):
            raise ValueError("канал записується як twitch.tv/нік або kick.com/нік")
        return channel_of(v)


class Dirs:
    """Папки одного стримера. Тестовий режим живе в окремих підпапках _test."""

    def __init__(self, streamer: str, test: bool, root: Path = ROOT):
        sub = Path(streamer) / "_test" if test else Path(streamer)
        self.input = root / "01_input" / streamer
        self.download = root / "01_input" / sub
        self.candidates = root / "02_candidates" / sub
        self.ready = root / "03_ready_to_publish" / sub
        self.archive = root / "04_archive" / streamer
        self.manifest = self.candidates / "manifest.json"
        for d in (self.input, self.download, self.candidates, self.ready, self.archive):
            d.mkdir(parents=True, exist_ok=True)


def channel_of(link: str) -> str:
    """twitch.tv/нік або kick.com/нік із посилання на канал. Порожньо, якщо посилання веде не на канал."""
    m = re.fullmatch(r"(?:https?://)?(?:www\.|m\.)?(twitch\.tv|kick\.com)/([a-z0-9_][a-z0-9_-]*)/?(?:[?#].*)?", link.strip(), re.I)
    return f"{m[1].lower()}/{m[2]}" if m else ""


def check_name(streamer: str) -> str:
    if not re.fullmatch(r"\w[\w-]*", streamer):
        raise PipelineError("Нік стримера: лише літери, цифри, _ та -")
    return streamer


def full_channel(name: str) -> str:
    return name if "/" in name else f"twitch.tv/{name}"


def profile_of(channel: str) -> str:
    """Профіль, у якому записано цей канал. Якщо такого немає - нік каналу."""
    for path in (ROOT / "profiles").glob("[!_]*.yaml"):
        found = re.search(r"^channel:\s*[\"']?([^\s\"'#]+)", path.read_text("utf-8"), re.M)
        if found and channel_of(found[1]).lower() == full_channel(channel).lower():
            return path.stem
    return channel.rpartition("/")[2]


def load_profile(streamer: str) -> tuple[Profile, bool]:
    """Повертає профіль і ознаку, що його щойно створено з шаблону."""
    path = ROOT / "profiles" / f"{streamer}.yaml"
    created = not path.exists()
    if created:
        shutil.copy(ROOT / "profiles" / "_example.yaml", path)
    try:
        profile = Profile.model_validate(yaml.safe_load(path.read_text("utf-8")) or {})
    except (ValueError, yaml.YAMLError) as e:
        raise PipelineError(f"Помилка в {path.name}: {e}") from e
    profile.display_name = profile.display_name or streamer
    if profile.logo:
        profile.logo = ROOT / profile.logo
        if not profile.logo.is_file():
            raise PipelineError(f"Логотип не знайдено: {profile.logo}")
    if profile.ad and not (ADS / profile.ad.file).is_file():
        raise PipelineError(f"Рекламу не знайдено: assets/ads/{profile.ad.file}")
    return profile, created


def write_profile(streamer: str, profile: Profile) -> None:
    text = "# Збережено у студії. Опис усіх полів: _example.yaml\n" + yaml.safe_dump(
        profile.model_dump(mode="json", exclude_defaults=True), allow_unicode=True, sort_keys=False)
    path = ROOT / "profiles" / f"{streamer}.yaml"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, "utf-8")
    tmp.replace(path)


def unique_path(path: Path) -> Path:
    """Вільне ім'я поруч із path, щоб нічого не перезаписати."""
    result, n = path, 2
    while result.exists():
        result = path.with_name(f"{path.stem} ({n}){path.suffix}")
        n += 1
    return result


def save_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    for tries in range(20):
        try:
            tmp.replace(path)
            return
        except PermissionError:  # саме цієї миті файл читає студія
            if tries == 19:
                raise
            time.sleep(0.05)


@contextmanager
def locked(path: Path) -> Iterator[dict]:
    """Зміна спільного JSON. Його водночас міняють два процеси, студія чи запис ефіру і збірка, тому читаємо перед самою зміною."""
    with path.with_suffix(".lock").open("a") as lock:
        msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        data = json.loads(path.read_text("utf-8")) if path.exists() else {}
        yield data
        save_json(path, data)


def default_save_dir() -> Path:
    """Робочий стіл беремо з реєстру: у декого він перенесений в OneDrive."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
            desktop = Path(os.path.expandvars(winreg.QueryValueEx(key, "Desktop")[0]))
    except OSError:
        desktop = Path.home() / "Desktop"
    return desktop / "Вжик відео"


def save_dir() -> Path:
    """Папка, куди кнопка «Зберегти» кладе готові ролики, по підпапці на стримера."""
    chosen = settings().get("save_dir")
    return Path(chosen) if chosen else default_save_dir()


def change_settings(**new) -> None:
    save_json(SETTINGS, settings() | new)


def title_of(video: Path) -> str:
    """Назва ролика для людей: без номера запису, а «_01» стає «#1»."""
    name = re.sub(r"_(\d\d)$", lambda m: f" #{int(m[1])}", re.sub(r" \[[^\]]+\]", "", video.stem))
    return " ".join(name.split())


def save_video(video: Path, streamer: str) -> Path:
    """Копіює готовий ролик у папку стримера. Старіші версії не перезаписує; той самий файл вдруге не копіює."""
    name = title_of(video)[:110].strip(". ") or "ролик"
    folder = save_dir() / streamer
    try:
        folder.mkdir(parents=True, exist_ok=True)
        source = video.stat()
        for old in folder.glob("*.mp4"):
            if old.stat().st_size == source.st_size and old.stat().st_mtime_ns == source.st_mtime_ns:
                return old
        target = unique_path(folder / f"{name}.mp4")
        part = target.with_suffix(".part")
        try:
            shutil.copy2(video, part)
            part.replace(target)
        finally:
            part.unlink(missing_ok=True)
    except OSError as e:
        raise PipelineError(f"Не вдалося зберегти в {folder}: {e}") from e
    return target
