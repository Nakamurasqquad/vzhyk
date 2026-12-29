"""Пошук яскравих моментів. Усі сигнали зводяться до оцінки на кожну секунду стріму."""
import math
import re
import tempfile
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

import numpy as np
from rich.markup import escape

import transcribe
from config import PipelineError, Profile
from download import LocalVideo, Vod, no_chat
from media import SR, run_ffmpeg, video_encoder

PRE, POST = 6, 25          # секунд до і після піку
MIN_LEN, MAX_LEN = 20, 55
LAUGH = re.compile(r"(?:х[ахе]|ах|ha|ah){2,}", re.I)  # сміх будь-якої довжини: ХАХАХАХА, ахахах, hahaha
CALL = re.compile(r"(\W*(кл[иі]п|clip|klip))+\W*", re.I)  # саме слово-команда, а не «кліпи» чи «клипмейкер»
CALL_PRE, CALL_POST = 30, 3  # «кліп» кажуть, коли все вже сталося
CHAT_LAG = 6               # чат реагує із запізненням
CHAT_WAIT = 180            # скільки секунд після аналізу звуку ще чекати на чат
CHUNK = 300                # секунд звуку за раз; одночасно аналізується 8 таких частин


def smooth(x: np.ndarray, width: int) -> np.ndarray:
    # край доповнюємо сусіднім значенням: нуль у дБ означав би максимум гучності
    return np.convolve(np.pad(x, width // 2, "edge"), np.ones(width) / width, "valid") if len(x) else x


def rolling_z(x: np.ndarray, floor: float, window: int = 301) -> np.ndarray:
    """Відхилення від медіани сусідніх 5 хвилин: гучна гра не затьмарює тихіші частини стріму."""
    half = min(window, len(x)) // 2
    padded = np.pad(x, half, mode="reflect") if half and len(x) > half else x
    if len(padded) == len(x):
        median = np.full(len(x), np.median(x))
    else:
        median = np.median(np.lib.stride_tricks.sliding_window_view(padded, 2 * half + 1), axis=1)
    deviation = x - median
    return deviation / max(1.4826 * float(np.median(np.abs(deviation))), floor)


def analyse_audio(video: LocalVideo | Vod, duration: float, progress: Callable) -> tuple[np.ndarray, np.ndarray]:
    """Гучність (дБ) і частка мовлення за кожну секунду."""
    def part(start: int) -> tuple[np.ndarray, np.ndarray, bool]:
        seconds = min(CHUNK, math.ceil(duration - start))
        audio = video.read(start, seconds)[:seconds * SR]
        full = np.pad(audio, (0, seconds * SR - len(audio)))  # якщо звуку бракує, далі час не зсувається
        level = 20 * np.log10(np.sqrt((full.reshape(-1, SR) ** 2).mean(axis=1)) + 1e-4)
        return level, transcribe.speech_mask(full), len(audio) > 0

    parts = []
    with ThreadPoolExecutor(8) as pool:
        for result in pool.map(part, range(0, math.ceil(duration), CHUNK)):
            parts.append(result)
            progress(min(len(parts) * CHUNK, duration))
    if not any(p[2] for p in parts):
        raise PipelineError("звук не читається, файл пошкоджений або недозавантажений")
    return np.concatenate([p[0] for p in parts]), np.concatenate([p[1] for p in parts])


def words_in(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


def chat_signal(messages: list, seconds: int, hype: set[str]) -> np.ndarray:
    counts = np.zeros(seconds)
    for t, text in messages:
        t = int(t) - CHAT_LAG
        if 0 <= t < seconds:
            counts[t] += 2 if hype.intersection(words_in(text)) or LAUGH.search(text) else 1
    return smooth(counts, 5)


def score(loud: np.ndarray, speech: np.ndarray, chat: np.ndarray | None) -> tuple[np.ndarray, dict]:
    talk = smooth(speech, 7)
    # гучно без голосу - це найчастіше музика чи заставка, тому вага нижча
    parts = {
        "гучність": np.clip(rolling_z(smooth(loud, 3), 2.0), 0, 6) * (0.3 + 0.7 * np.clip(talk, 0, 1)),
        "мовлення": np.clip(talk - np.median(talk), 0, 1),
    }
    if chat is not None:
        parts["чат"] = np.clip(rolling_z(chat, 0.5), 0, 8) * 0.8
    return sum(parts.values()), parts


def pick_windows(total: np.ndarray, speech: np.ndarray, count: int, min_score: float,
                 allowed: np.ndarray | bool = True) -> list[tuple[int, int, int]]:
    """Найсильніші піки без перетинів: (початок, кінець, секунда піку). allowed - на яких секундах пік може бути."""
    left, result = np.where(allowed, total, -np.inf), []
    free = np.ones(len(total), bool)
    while len(result) < count and len(left) and left.max() >= min_score:
        peak = int(left.argmax())
        start, end = max(0, peak - PRE), min(len(total), peak + POST)
        # дія триває: подовжуємо, поки наприкінці ще гаряче
        while end < min(len(total), start + MAX_LEN - 5) and total[max(start, end - 5):end].max() >= 0.6 * total[peak]:
            end += 1
        # не обриваємо фразу: до 5 секунд чекаємо на паузу
        for _ in range(5):
            if end >= len(total) or speech[end - 1] < 0.3:
                break
            end += 1
        start = max(0, min(start, end - MIN_LEN))
        left[max(0, start - PRE):end + PRE] = -np.inf
        if free[start:end].all():
            free[start:end] = False
            result.append((start, end, peak))
    return result


def called(words: list[dict], start: float, end: float) -> list[tuple[int, int, int]]:
    """Моменти, про які стример сам сказав «кліп» між секундами start і end: (початок, кінець, секунда слова)."""
    result: list[tuple[int, int, int]] = []
    for t in (int(w["start"]) for w in words if start <= w["start"] < end and CALL.fullmatch(w["text"])):
        if result and t < result[-1][1] + 7:  # повторив команду, а не назвав новий момент
            result[-1] = (*result[-1][:1], t + CALL_POST, result[-1][2])
        else:
            result.append((max(t - CALL_PRE, result[-1][1] if result else 0), t + CALL_POST, t))
    return result


def curve(total: np.ndarray, points: int = 600) -> list[float]:
    """Оцінка по всьому стріму, стиснута до points значень: для графіка у студії."""
    return [round(float(part.max()), 2) for part in np.array_split(total, min(points, len(total)))] if len(total) else []


def find_and_cut(video: LocalVideo | Vod, profile: Profile, folder: Path, limit: float | None,
                 max_clips: int, log: Callable, progress: Callable,
                 span: tuple[float, float] | None = None, calls: tuple[float, float] | None = None) -> tuple[list[dict], np.ndarray]:
    """Шукає моменти, ріже чернетки у folder і повертає записи для manifest.json та оцінку кожної секунди.

    span - між якими секундами може бути пік моменту; calls - де слухати слово «кліп». Такі моменти йдуть понад max_clips.
    """
    duration = min(video.info["duration"], limit or video.info["duration"])
    deadline = math.inf
    with ThreadPoolExecutor(1) as side:  # чат читається, поки аналізується звук
        reading = side.submit(video.chat, duration, lambda: time.monotonic() > deadline)
        try:
            loud, speech = analyse_audio(video, duration, lambda s: progress("Аналіз звуку", s, duration))
            deadline = time.monotonic() + CHAT_WAIT
        except BaseException:
            deadline = 0
            raise
        while wait([reading], timeout=1).not_done:
            progress("Читаю чат", min(CHAT_WAIT, CHAT_WAIT - deadline + time.monotonic()), CHAT_WAIT)
        try:
            messages = reading.result()
            if messages is not None:
                log(f"Чат: {len(messages)} повідомлень")
        except Exception as e:  # чат лише покращує пошук, тому його збій не зупиняє конвеєр
            log(no_chat(e))
            messages = None
    chat = None if messages is None else chat_signal(messages, len(loud), {w.lower() for w in profile.chat_words})
    total, parts = score(loud, speech, chat)
    allowed = np.arange(len(total))
    allowed = (allowed >= span[0]) & (allowed < span[1]) if span else allowed >= 0

    # Whisper слухає лише вікна-кандидати (утричі більше, ніж треба), а не весь стрім
    windows = pick_windows(total, speech, max_clips * 3, profile.clips.min_score, allowed)
    if windows or calls:
        progress("Готую розпізнавання мовлення", 0, None)  # уперше тут завантажується модель, 1,6 ГБ
        log(f"Whisper: {escape(transcribe.device())}")
    asked = []
    if calls:
        progress("Слухаю, чи сказали «кліп»", 0, None)
        speaks = {"ru-uk": "ru"}.get(profile.language, profile.language)
        asked = called(transcribe.join_words(transcribe.hear(video.read(0, math.ceil(duration)), speaks)), *calls)
        windows = asked + [w for w in windows if all(w[1] <= a or w[0] >= b for a, b, _ in asked)]
    hype, found = {w.lower() for w in profile.hype_words}, []
    progress("Розпізнавання мовлення", 0, len(windows))
    with ThreadPoolExecutor(4) as pool:
        sounds = list(pool.map(lambda w: video.read(w[0], w[1] - w[0]), windows))
    for n, ((start, end, peak), audio) in enumerate(zip(windows, sounds), 1):
        progress("Розпізнавання мовлення", n, len(windows))
        words = transcribe.transcribe(audio if len(audio) else np.zeros(SR, np.float32), profile.language)
        text = " ".join(w["text"] for w in words)
        hits = [w for w in words_in(text) if w in hype]
        value = float(total[peak]) + min(len(hits), 4) * 0.75
        reasons = [name for name, part in parts.items() if part[peak] >= 0.5]
        if hits:
            reasons.append("слова: " + ", ".join(sorted(set(hits))))
        found.append({
            "id": uuid.uuid4().hex[:12], "start": start, "end": min(end, round(duration, 2)), "peak": peak,
            "score": round(100 * (1 - float(np.exp(-value / 4)))),
            "reasons": reasons, "text": text, "words": words,
        })
        if (start, end, peak) in asked:
            found[-1] |= {"score": 100, "reasons": ["слово «кліп»"], "asked": True}
    found = sorted(found, key=lambda c: -c["score"])[:max_clips + len(asked)]

    ready = []
    for n, clip in enumerate(found, 1):
        progress("Нарізка чернеток", n, len(found))
        clip["file"] = f"{video.path.stem}_{n:02d}.mp4"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                run_ffmpeg([*video.inputs(clip["start"], clip["end"], Path(tmp)), *video_encoder(),
                            "-c:a", "aac", "-b:a", "256k", "-ac", "2", folder / clip["file"]])
            ready.append(clip)
        except PipelineError as e:  # один невдалий момент не губить решту
            log(f"[red]{escape(clip['file'])}: {escape(str(e))}[/]")
            (folder / clip["file"]).unlink(missing_ok=True)
    if found and not ready:
        raise PipelineError("жодного моменту не вдалося вирізати")
    return ready, total
