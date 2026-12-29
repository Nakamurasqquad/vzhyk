"""Обгортка над ffmpeg/ffprobe: метадані, кодек, запуск із прогресом, читання звуку."""
import json
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from fractions import Fraction
from functools import cache
from pathlib import Path

import numpy as np

from config import PipelineError

SR = 16000  # частота, яку очікують Silero VAD і Whisper
FFMPEG = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y"]


def probe(path: Path) -> dict:
    """width, height, fps, duration, audio."""
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if r.returncode:
        raise PipelineError(f"Не вдалося прочитати {path.name}: {r.stderr.strip()[-300:]}")
    data = json.loads(r.stdout)
    video = next((s for s in data["streams"] if s["codec_type"] == "video"), None)
    duration = float(data["format"].get("duration", 0))
    if not video or duration <= 0:
        raise PipelineError(f"{path.name}: немає відео або файл пошкоджений")
    num, den = map(int, video["avg_frame_rate"].split("/"))
    return {
        "width": video["width"], "height": video["height"],
        "fps": float(Fraction(num, den)) if num and den else 30.0,
        "duration": duration,
        "audio": any(s["codec_type"] == "audio" for s in data["streams"]),
    }


@cache
def video_encoder() -> tuple[str, ...]:
    """NVENC, якщо він справді кодує на цьому ПК, інакше libx264."""
    nvenc = ("-c:v", "h264_nvenc", "-preset", "p5", "-tune", "hq", "-rc", "vbr", "-cq", "21",
             "-b:v", "0", "-maxrate", "16M", "-bufsize", "32M", "-profile:v", "high", "-pix_fmt", "yuv420p")
    test = subprocess.run(
        [*FFMPEG, "-f", "lavfi", "-i", "color=s=1080x1920:d=0.2", *nvenc, "-f", "null", "-"],
        capture_output=True,
    )
    if test.returncode == 0:
        return nvenc
    return ("-c:v", "libx264", "-preset", "fast", "-crf", "20", "-profile:v", "high", "-pix_fmt", "yuv420p")


def hwaccel() -> list[str]:
    return ["-hwaccel", "cuda" if "h264_nvenc" in video_encoder() else "auto"]


def run_ffmpeg(args: list, on_progress: Callable[[float], None] | None = None, cwd: Path | None = None) -> None:
    """Запускає ffmpeg; on_progress отримує кількість готових секунд."""
    # stderr іде у файл, бо другий незчитаний pipe може заблокувати ffmpeg
    with tempfile.TemporaryFile() as err:
        cmd = [*FFMPEG, "-progress", "pipe:1", *map(str, args)]
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err, text=True, cwd=cwd) as p:
            try:
                for line in p.stdout:
                    key, _, value = line.strip().partition("=")
                    if on_progress and key == "out_time_us" and value.isdigit():
                        on_progress(int(value) / 1e6)
            except BaseException:
                p.kill()
                raise
        if p.returncode:
            err.seek(0)
            raise PipelineError("ffmpeg: " + err.read().decode("utf-8", "replace").strip()[-800:])


def read_audio(path: Path, start: float = 0, duration: float | None = None, chunk: int = 600) -> Iterator[np.ndarray]:
    """Моно 16 кГц float32 шматками по chunk секунд, щоб 10-годинний стрім не займав пам'ять."""
    cmd = [*FFMPEG, "-ss", str(start)]
    if duration:
        cmd += ["-t", str(duration)]
    cmd += ["-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"]
    with tempfile.TemporaryFile() as err, subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err) as p:
        try:
            while data := p.stdout.read(chunk * SR * 2):
                yield np.frombuffer(data[: len(data) // 2 * 2], np.int16).astype(np.float32) / 32768
        except BaseException:
            p.kill()
            raise
        if p.wait():
            err.seek(0)
            raise PipelineError(f"Не вдалося прочитати звук {path.name}: {err.read().decode('utf-8', 'replace')[-300:]}")
