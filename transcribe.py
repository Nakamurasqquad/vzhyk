"""Розпізнавання мовлення (faster-whisper на CUDA з відкатом на процесор) і переклад російської на українську."""
import importlib.util
import os
import re
from functools import cache
from pathlib import Path

import numpy as np

from config import PipelineError
from media import SR

# OPUS-MT Гельсінського університету, стиснута для CTranslate2 (Apache 2.0). Версію закріплено.
TRANSLATOR = "manancode/opus-mt-ru-uk-ctranslate2-android"
TRANSLATOR_VERSION = "12b9f0d4e0503876f9c889c49edb25226bd01a10"
# Короткі фрази модель часом повертає без перекладу; за цими словами і літерами їх видно
RUSSIAN = re.compile(r"[ыэъё]|\b(да|нет|верно|молодец|доброе|мой|твой|свой|пошли|что|как|если|меня|тебя|себя|еще|уже|сейчас|"
                     r"хорошо|ладно|конечно|спасибо|привет|очень|только|или|тоже|здесь|был)\b", re.I)

# Титри з навчальних даних, які Whisper «чує» в тиші та музиці
PHANTOM = re.compile(r"dimatorzok|субтитр\w* (сделал|создавал|делал|подогнал|зробив)|редактор субтитров|"
                     r"продолжение следует|amara\.org|thanks for watching|дякую за перегляд", re.I)


def _add_cuda_dlls() -> None:
    """pip-пакети nvidia-* кладуть DLL у site-packages, де Windows їх сама не шукає."""
    for name in ("nvidia.cublas", "nvidia.cudnn"):
        try:
            spec = importlib.util.find_spec(name)
        except ModuleNotFoundError:
            continue
        for base in (spec.submodule_search_locations if spec else ()):
            if (folder := Path(base) / "bin").is_dir():
                os.environ["PATH"] = f"{folder}{os.pathsep}{os.environ['PATH']}"


@cache
def _model():
    _add_cuda_dlls()
    from ctranslate2 import get_cuda_device_count
    from faster_whisper import WhisperModel
    try:
        if not get_cuda_device_count():  # інакше велика модель завантажилася б даремно
            raise ValueError("немає відеокарти NVIDIA")
        model = WhisperModel("large-v3-turbo", device="cuda", compute_type="float16")
        # бракує DLL стає видно лише під час першого обчислення, тому пробуємо одразу
        list(model.transcribe(np.zeros(SR, np.float32), language="en")[0])
        return model, "cuda"
    except (RuntimeError, ValueError) as e:
        return WhisperModel("small", device="cpu", compute_type="int8"), f"процесор, бо CUDA недоступна: {e}"


def device() -> str:
    return _model()[1]


def _listen(audio: np.ndarray, spoken: str | None):
    return _model()[0].transcribe(  # самі сегменти рахуються, лише коли їх читають
        audio, language=spoken, word_timestamps=True, vad_filter=True,
        condition_on_previous_text=False,  # менше зациклень на ігровому шумі
    )


def hear(audio: np.ndarray, spoken: str | None) -> list:
    """Слова Whisper як є, без перекладу. spoken - мова, якою говорять; None - визначити самому."""
    seconds = len(audio) / SR
    for _ in range(3):
        try:
            return [w for s in _listen(audio, spoken)[0] if not PHANTOM.search(s.text) for w in s.words or () if w.start < seconds]
        except IndexError:  # faster-whisper падає, коли на останнє вікно лишаються соті секунди: дотягуємо його тишею
            audio = np.pad(audio, (0, SR))
    raise PipelineError("Мовлення в цьому кліпі розпізнати не вдалося")


def transcribe(audio: np.ndarray, language: str | None) -> list[dict]:
    """Слова з таймкодами: [{"start", "end", "text"}].

    language: uk - українською, російську мову перекладено; ru-uk - переклад завжди; None - визначити мову.
    """
    if language == "ru-uk":
        return translate(join_words(hear(audio, "ru")))
    if language == "uk":  # Whisper російську не перекладає, а пише суржиком
        chance = dict(_listen(audio, None)[1].all_language_probs or ())
        if chance.get("ru", 0) > 2 * chance.get("uk", 0):
            russian, ukrainian = hear(audio, "ru"), hear(audio, "uk")
            if prefer_russian(russian, ukrainian):
                return translate(join_words(russian))
            return join_words(ukrainian)
    return join_words(hear(audio, language))


def prefer_russian(russian: list, ukrainian: list) -> bool:
    """На шумі українську часом визначено як російську, але тоді й слова в ній розпізнано значно непевніше.

    Виміряно на 30 кліпах: у російських різниця від -0,06, у помилкових -0,19 і -0,24.
    """
    def sure(words):
        return sum(w.probability for w in words) / max(1, len(words))
    return sure(russian) > sure(ukrainian) - 0.12


@cache
def _translator():
    import ctranslate2
    from huggingface_hub import hf_hub_download
    from sentencepiece import SentencePieceProcessor
    try:
        files = [hf_hub_download(TRANSLATOR, name, revision=TRANSLATOR_VERSION)
                 for name in ("source.spm", "target.spm", "config.json", "shared_vocabulary.json", "model.bin")]
    except OSError as e:
        raise PipelineError(f"Не вдалося завантажити перекладач субтитрів (80 МБ), перевірте інтернет: {type(e).__name__}") from e
    source, target = (SentencePieceProcessor(model_proto=Path(f).read_bytes()) for f in files[:2])
    model = ctranslate2.Translator(str(Path(files[0]).parent), device="cpu", compute_type="int8")

    def run(lines: list[str]) -> list[str]:
        results = model.translate_batch([[*source.encode(line, out_type=str), "</s>"] for line in lines],
                                        beam_size=5, num_hypotheses=5)
        variants = [[target.decode(h) for h in r.hypotheses] for r in results]
        return [next((v for v in row if not RUSSIAN.search(v)), row[0]) for row in variants]
    return run


def translate(words: list[dict]) -> list[dict]:
    """Перекладає по реченню: кілька одразу модель скорочує. Речення закінчує розділовий знак або пауза."""
    lines: list[list[dict]] = []
    for word in words:
        if lines and lines[-1][-1]["text"][-1] not in ".!?…" and word["start"] - lines[-1][-1]["end"] < 1:
            lines[-1].append(word)
        else:
            lines.append([word])
    if not lines:
        return []
    ready = _translator()([" ".join(w["text"] for w in line) for line in lines])
    return [w for line, text in zip(lines, ready) for w in (spread(text.split(), line) or line)]


def spread(texts: list[str], words: list[dict]) -> list[dict]:
    """Дає словам перекладу час вихідних слів, а якщо їхня кількість інша - ділить його за довжиною слів."""
    if len(texts) == len(words):
        return [{**w, "text": text} for w, text in zip(words, texts)]

    def edges(items):
        return np.cumsum([0, *map(len, items)]) / max(1, sum(map(len, items)))
    times = np.interp(edges(texts), edges([w["text"] for w in words]), [*(w["start"] for w in words), words[-1]["end"]])
    return [{"start": float(a), "end": float(b), "text": text} for a, b, text in zip(times, times[1:], texts)]


def join_words(words) -> list[dict]:
    """Whisper ділить «наконец-то» на два токени; продовження слова йде без пробілу на початку."""
    result = []
    for w in words:
        text = w.word.strip()
        if result and text and not w.word.startswith(" "):
            result[-1]["text"] += text
            result[-1]["end"] = float(w.end)
        elif text:
            result.append({"start": float(w.start), "end": float(w.end), "text": text})
    return result


def speech_mask(audio: np.ndarray) -> np.ndarray:
    """Частка мовлення в кожній секунді (Silero VAD)."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    mask = np.zeros(-(-len(audio) // SR) * SR, np.float32)
    for part in get_speech_timestamps(audio, VadOptions(min_silence_duration_ms=300)):
        mask[part["start"]:part["end"]] = 1
    return mask.reshape(-1, SR).mean(axis=1)


