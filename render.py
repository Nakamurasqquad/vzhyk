"""Збірка вертикального ролика 1080x1920: камера, гра, субтитри, водяний знак, звук."""
import ctypes
import ctypes.wintypes
import hashlib
import re
import subprocess
import tempfile
import urllib.request
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

import numpy as np

import transcribe
from config import ADS, INSERTS, MUSIC, ROOT, Ad, Audio, Insert, Look, Montage, Note, PipelineError, Profile, Track, Webcam
from media import FFMPEG, SR, hwaccel, probe, read_audio, run_ffmpeg, video_encoder

W, H = 1080, 1920
CAM_H = 672                # 35% висоти
CTA_SECONDS = 3
LEVEL = "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000,aformat=channel_layouts=stereo"  # однакова гучність джерел
HOOK_SECONDS = 3            # перші секунди вирішують, чи глядач лишиться: реклами там немає
YUNET_URL = "https://huggingface.co/opencv/face_detection_yunet/resolve/main/face_detection_yunet_2023mar.onnx"
YUNET_SHA256 = "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4"


# --- Вебкамера ---------------------------------------------------------------

def _yunet() -> bytes:
    path = ROOT / "assets" / "yunet.onnx"
    if not path.exists():
        with urllib.request.urlopen(YUNET_URL, timeout=60) as r:
            data = r.read()
        if hashlib.sha256(data).hexdigest() != YUNET_SHA256:
            raise PipelineError("Модель YuNet завантажилась пошкодженою або її підмінили")
        path.write_bytes(data)
    return path.read_bytes()


def _detector(w: int, h: int):
    import cv2
    # модель передаємо байтами: OpenCV на Windows не відкриває шляхи з кирилицею
    return cv2.FaceDetectorYN.create("onnx", np.frombuffer(_yunet(), np.uint8), np.empty(0, np.uint8), (w, h), 0.7)


def stable_face(frames: list[list[tuple]]) -> tuple | None:
    """Найбільше обличчя з тих, що стоять на місці в більшості кадрів: дрібніші бувають на рекламі поруч із камерою."""
    best = None
    for face in (f for faces in frames for f in faces):
        x, y, w, h = face
        same = [g for faces in frames for g in faces
                if abs(g[0] + g[2] / 2 - x - w / 2) < w and abs(g[1] + g[3] / 2 - y - h / 2) < h]
        hits = sum(any(g in same for g in faces) for faces in frames)
        middle = tuple(np.median(same, axis=0))
        if hits * 2 > len(frames) and (best is None or middle[3] > best[3]):
            best = middle
    return best


def cam_sized(face: tuple, height: int) -> bool:
    """На справжніх стрімах обличчя в камері займає 7-15 % висоти кадру.

    Дрібніше (3,5 %) було на рекламному банері, більше (23-33 %) - коли камера і є весь кадр, як на розмовних і вуличних стрімах.
    """
    return 0.045 <= face[3] / height <= 0.2


def is_drawn(face: tuple, image: np.ndarray, others: list[np.ndarray]) -> bool:
    """Портрет у меню чи на банері між кадрами майже не змінюється, жива людина змінюється завжди.

    Поріг виміряно на справжніх стрімах: у намальованих медіана різниці до 2,6, у живих від 6,9.
    """
    x, y, w, h = (max(0, int(v)) for v in face)
    area = np.s_[y:y + h, x:x + w]
    patch = image[area].astype(np.int16)
    return any(np.abs(patch - other[area]).mean() < 3 for other in others)


def around_face(face: tuple, width: int, height: int) -> Webcam:
    """Рамка пропорцій верхнього блоку навколо обличчя, у відсотках кадру."""
    x, y, w, h = face
    # тісно: краще великий план, ніж шматок гри поруч із камерою
    crop_h = min(h * 1.6, height, width * CAM_H / W)
    crop_w = crop_h * W / CAM_H
    left = min(max(x + w / 2 - crop_w / 2, 0), width - crop_w)
    top = min(max(y + h / 2 - crop_h / 2, 0), height - crop_h)
    # округлення вниз, щоб похибка не вивела рамку за межі кадру
    return Webcam(**{k: int(v * 1000) / 1000 for k, v in dict(
        x=100 * left / width, y=100 * top / height, w=100 * crop_w / width, h=100 * crop_h / height).items()})


def detect_webcam(videos: list[Path], samples: int = 16) -> Webcam | None:
    """Кадри беремо з усього стріму або з усіх чернеток: в одному кліпі нерухомим буває і портрет героя."""
    infos = [probe(v) for v in videos[:samples]]
    w = min(infos[0]["width"], 1280)
    h = round(infos[0]["height"] * w / infos[0]["width"] / 2) * 2
    images = []
    for n in range(samples):
        video, info = videos[n % len(infos)], infos[n % len(infos)]
        r = subprocess.run(
            [*FFMPEG, "-ss", f"{info['duration'] * (n + 0.5) / samples:.2f}", "-i", str(video), "-map", "0:v:0",
             "-frames:v", "1", "-vf", f"scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
            capture_output=True)
        if len(r.stdout) == w * h * 3:
            images.append(np.frombuffer(r.stdout, np.uint8).reshape(h, w, 3))
    if not images:
        raise PipelineError(f"Не вдалося прочитати кадри {videos[0].name}")
    detector = _detector(w, h)
    frames = []
    for n, image in enumerate(images):
        faces = detector.detect(image)[1]
        found = [] if faces is None else [tuple(map(float, f[:4])) for f in faces]
        frames.append([f for f in found if cam_sized(f, h) and not is_drawn(f, image, images[:n] + images[n + 1:])])
    face = stable_face(frames)
    return around_face(face, w, h) if face else None


# --- Кадр за героєм (тестове) ------------------------------------------------

TRACK_FPS = 5  # скільки разів на секунду шукаємо обличчя


@lru_cache(maxsize=32)
def _faces(clip: Path, version: int) -> list[list[tuple]]:
    """Обличчя (центр x, центр y, висота) у частках кадру для кожної 1/TRACK_FPS секунди чернетки."""
    info = probe(clip)
    k = 640 / max(info["width"], info["height"])
    w, h = (round(info[side] * k / 2) * 2 for side in ("width", "height"))
    detector, frames = _detector(w, h), []
    cmd = [*FFMPEG, "-hwaccel", "auto", "-i", str(clip), "-map", "0:v:0", "-vf", f"fps={TRACK_FPS},scale={w}:{h}",
           "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as p:
        while len(data := p.stdout.read(w * h * 3)) == w * h * 3:
            found = detector.detect(np.frombuffer(data, np.uint8).reshape(h, w, 3))[1]
            frames.append([] if found is None else [
                ((x + fw / 2) / w, (y + fh / 2) / h, fh / h) for x, y, fw, fh in found[:, :4].tolist()])
    if not frames:
        raise PipelineError(f"Не вдалося прочитати кадри {clip.name}")
    return frames


def follow_path(frames: list[list[tuple]], seconds: float, who: str = "big") -> list[tuple]:
    """Шлях кадру [(секунда, x, y)], порожній, якщо облич немає.

    big тримає одне обличчя, поки його не заступить помітно більше або воно не зникне на 2 с; left і right - крайнє з кількох.
    """
    seen, last = [], None
    for n, faces in enumerate(frames):
        beside = [g for m in (n - 2, n - 1, n + 1, n + 2) if 0 <= m < len(frames) for g in frames[m]]
        # дрібні - перехожі, афіші й аватарки в чаті; ті, що майнули один раз, - помилка пошуку
        faces = [f for f in faces if f[2] > 0.05 and any(abs(f[0] - g[0]) < 0.2 and g[2] < 2 * f[2] < 4 * g[2] for g in beside)]
        if not faces:
            continue
        big = max(faces, key=lambda f: f[2])
        if who != "big":
            face = (min if who == "left" else max)([f for f in faces if f[2] * 2 > big[2]], key=lambda f: f[0])
        else:
            near = min(faces, key=lambda f: abs(f[0] - last[1][0])) if last and n - last[0] <= 2 * TRACK_FPS else big
            face = near if near is not big and abs(near[0] - last[1][0]) < 0.15 and near[2] * 1.5 > big[2] else big
        last = (n, face)
        seen.append(last)
    if not seen:
        return []
    # обличчя довго не видно: оператор показує щось інше, тому кадр повертається на середину
    middle, points = (0.5, 0.5), []
    for a, b in zip([(-2 * TRACK_FPS, None), *seen], [*seen, (len(frames) + 2 * TRACK_FPS, None)]):
        points += [a] if a[1] else []
        if b[0] - a[0] > 4 * TRACK_FPS:
            points += [(a[0] + 2 * TRACK_FPS, middle), (b[0] - 2 * TRACK_FPS, middle)]
    at, width = np.arange(len(frames)), max(1, round(seconds * TRACK_FPS / 2)) | 1
    lines = []
    for axis in (0, 1):
        line = np.interp(at, [n for n, _ in points], [f[axis] for _, f in points])
        padded = np.pad(line, 3, "edge")  # медіана за 1,4 с прибирає поодинокі хибні обличчя
        line = np.median(np.lib.stride_tricks.sliding_window_view(padded, 7), axis=1)
        for _ in range(2):  # двічі: рух починається і спиняється плавно
            line = np.convolve(np.pad(line, width // 2, "edge"), np.ones(width) / width, "valid")
        lines.append(line)
    return [(n / TRACK_FPS, round(float(x), 4), round(float(y), 4)) for n, x, y in zip(at.tolist(), *lines)]


def track_path(clip: Path, track: Track) -> list[tuple]:
    return follow_path(_faces(clip, clip.stat().st_mtime_ns), track.smooth, track.who)


def track_commands(path: list[tuple], track: Track, start: float, length: float, fps: int) -> str:
    """Команди для sendcmd: де стоїть кадр у кожну мить. За межі картинки crop не вийде сам."""
    t = np.arange(round(length * fps) + 1) / fps
    x, y = (np.interp(t + start, [p[0] for p in path], [p[axis] for p in path]) for axis in (1, 2))
    return "".join(f"{max(0, s - 0.5 / fps):.4f} crop@track x iw*{a:.5f}-ow*{0.5 + track.shift / 100:.3f}, crop@track y ih*{b:.5f}-oh*0.4;\n"
                   for s, a, b in zip(t, x, y))


# --- Субтитри ----------------------------------------------------------------

# Той самий вираз отримує вікно студії, тому тут лише синтаксис, спільний для Python і JavaScript
SWEAR = (r"^((на|по|а|о|ни|ні|до|от|за)?ху[йеёєяїюи].*|(на|по|за|вы|ви|у|до|от|від|про|долбо|довбо|разъ|объ|съ)?([еёє]б[аеиіёуолнкы]|їб[аеиіуо]|йоб([аеиноу]|ів|$)|[её]б$).*"
         r"|.{0,4}(пизд|пізд).*|бля(дь|ть|ди|ді|ха|дск.*)?|су(ка|ки|кі|ку|ке|ко|кой|кою|чка|чара)|мудак.*|пид[ао]р.*|підар.*"
         r"|.*fuck.*|(bull)?shit.*|bitch.*)$")


def mask(text: str) -> str:
    return re.sub(r"[^\W\d_]+", lambda m: m[0][0] + "*" * max(len(m[0]) - 2, 1) + m[0][2:][-1:]
                  if re.match(SWEAR, m[0].lower()) else m[0], text)


def ass_time(t: float) -> str:
    cs = max(0, round(t * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def ass_text(text: str) -> str:
    """Фігурні дужки і зворотна коса риска в ASS - це команди."""
    return text.replace("\\", "/").replace("{", "(").replace("}", ")").replace("\n", " ")


def ass_color(rgb: str) -> str:
    return f"&H{rgb[5:7]}{rgb[3:5]}{rgb[1:3]}&".upper()


def group_words(words: list[dict], limit: int) -> list[list[dict]]:
    """Рядки по кілька слів; новий рядок після паузи або кінця речення."""
    groups: list[list[dict]] = []
    for word in words:
        last = groups[-1] if groups else None
        if (last and len(last) < limit and word["start"] - last[-1]["end"] < 0.6
                and last[-1]["text"][-1] not in ".!?…"
                and sum(len(w["text"]) for w in last) + len(word["text"]) <= 18):
            last.append(word)
        else:
            groups.append([word])
    return groups


def ass_line(start: float, end: float, style: str, text: str) -> str:
    return f"Dialogue: 0,{ass_time(start)},{ass_time(end)},{style},,0,0,0,,{text}"


def ad_mark(ad: dict) -> str:
    above = ad["mode"] == "pause" and ad["y"] > 200  # ролик стоїть, тому напису є місце над рекламою
    y = ad["y"] - 54 if above else max(ad["y"] + 12, 96)
    return ass_line(ad["start"], ad["end"], "Mark", f"{{\\pos({max(ad['x'] + 16, 40)},{y})\\alpha&H00&}}Реклама")


def ass_file(profile: Profile, events: list[str]) -> str:
    sub = profile.subtitles
    return f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Word,{sub.font},{sub.size},{ass_color(sub.color)},&H00FFFFFF,{ass_color(sub.outline)},&H80000000,0,0,0,0,100,100,0,0,1,7,3,5,90,90,0,1
Style: Mark,{sub.font},38,&H50FFFFFF,&H50FFFFFF,&H70000000,&H70000000,0,0,0,0,100,100,0,0,1,3,0,7,0,0,0,1
Style: CTA,{sub.font},64,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,6,3,5,90,90,0,1
Style: Badge,Arial,{BADGE["size"]},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,1,0,0,0,100,100,0,0,1,0,0,4,0,0,0,1
Style: Note,{sub.font},80,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,7,3,5,90,90,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
""" + "\n".join(events) + "\n"


def build_ass(words: list[dict], profile: Profile, duration: float, ad: dict | None = None,
              notes: list[Note] = ()) -> str:
    sub, name = profile.subtitles, ass_text(profile.display_name)
    y = round(H * sub.y_percent / 100)
    events = []

    def add(start, end, style, text):
        if end - start >= 0.01:
            events.append(ass_line(start, end, style, text))

    color, groups = ass_color(sub.highlight), group_words(words, sub.words_per_line)

    def shown(word):
        return ass_text(word["text"]).upper() if sub.caps else ass_text(word["text"])

    for g, group in enumerate(groups):
        next_group = groups[g + 1][0]["start"] if g + 1 < len(groups) else duration
        for i, word in enumerate(group):
            # слово тримається до наступного, щоб рядок не блимав
            end = group[i + 1]["start"] if i + 1 < len(group) else min(word["end"] + 0.25, next_group)
            line = " ".join(
                f"{{\\c{color}\\fscx114\\fscy114\\t(0,120,\\fscx100\\fscy100)}}{shown(w)}{{\\r}}"
                if j == i else shown(w) for j, w in enumerate(group))
            add(word["start"], end, "Word", f"{{\\pos({W // 2},{y})}}{line}")
    for note in notes:  # час уже перерахований на шкалу готового ролика
        text = "\\N".join(ass_text(line) for line in note.text.splitlines())
        add(note.start, note.end, "Note", f"{{\\pos({W // 2},{round(H * note.y_percent / 100)})\\fs{note.size}"
            f"\\c{ass_color(note.color)}}}{text}")
    if ad:
        events.append(ad_mark(ad))
    if not profile.logo:
        for text in badge(profile.channel, profile.badge):
            add(0, duration, "Badge", text)
        if not profile.channel or profile.badge == "off":
            add(0, duration, "Mark", f"{{\\pos(48,150)}}{name}")
    if profile.watermark:
        add(0, duration, "Mark", f"{{\\pos(48,212)}}{ass_text(profile.watermark)}")
    if profile.cta:
        text = ass_text(profile.cta.replace("{name}", profile.display_name))
        # напис виїжджає, а не росте: від зміни масштабу довгий заклик посеред появи розпадався на два рядки
        add(max(0, duration - CTA_SECONDS), duration, "CTA",
            f"{{\\move({W // 2},{round(H * 0.7) + 40},{W // 2},{round(H * 0.7)},0,250)\\fad(200,0)\\c{color}}}{text}")
    return ass_file(profile, events)


# --- Плашка каналу -----------------------------------------------------------

BADGE = {"margin": 48, "y": 132, "height": 64, "radius": 16, "icon": 34, "gap": 10, "pad": 16, "size": 34, "dark": "#18181B"}
# значок складається з багатокутників у квадраті 24x24; вікно малює плашку з цих самих чисел
BADGES = {
    "twitch.tv": {"name": "TWITCH", "color": "#9146FF", "ink": "#FFFFFF", "icon": [
        [6, 0, 1.714, 4.286, 1.714, 19.714, 6.857, 19.714, 6.857, 24, 11.143, 19.714, 14.571, 19.714, 22.286, 12, 22.286, 0],
        [20.571, 11.143, 17.143, 14.571, 13.714, 14.571, 10.714, 17.571, 10.714, 14.571, 6.857, 14.571, 6.857, 1.714, 20.571, 1.714],
        [11.571, 4.714, 13.286, 4.714, 13.286, 9.857, 11.571, 9.857], [16.286, 4.714, 18, 4.714, 18, 9.857, 16.286, 9.857]]},
    "kick.com": {"name": "KICK", "color": "#53FC18", "ink": "#000000", "icon": [
        [1.333, 0, 9.333, 0, 9.333, 5.333, 12, 5.333, 12, 2.667, 14.667, 2.667, 14.667, 0, 22.667, 0, 22.667, 8, 20, 8, 20, 10.667,
         17.333, 10.667, 17.333, 13.333, 20, 13.333, 20, 16, 22.667, 16, 22.667, 24, 14.667, 24, 14.667, 21.333, 12, 21.333,
         12, 18.667, 9.333, 18.667, 9.333, 24, 1.333, 24]]},
}


def text_width(text: str, size: int) -> int:
    """Ширина напису Arial Bold. Windows рахує висоту шрифту так само, як субтитри ASS: разом із виносами."""
    gdi, extent = ctypes.WinDLL("gdi32"), ctypes.wintypes.SIZE()
    for call in (gdi.CreateCompatibleDC, gdi.CreateFontW, gdi.SelectObject):
        call.restype = ctypes.c_void_p
    dc = ctypes.c_void_p(gdi.CreateCompatibleDC(None))
    font = ctypes.c_void_p(gdi.CreateFontW(size * 20, 0, 0, 0, 700, 0, 0, 0, 1, 0, 0, 0, 0, "Arial"))
    old = ctypes.c_void_p(gdi.SelectObject(dc, font))
    gdi.GetTextExtentPoint32W(dc, text, len(text), ctypes.byref(extent))
    gdi.SelectObject(dc, old)
    gdi.DeleteObject(font)
    gdi.DeleteDC(dc)
    return round(extent.cx / 20)  # дрібний шрифт Windows округлює до цілих пікселів на літеру


def badge(channel: str, side: str) -> list[str]:
    """Значок і назва платформи, поруч назва каналу: рядки ASS від нижнього шару до верхнього."""
    if not channel or side == "off":
        return []
    b, (site, nick) = BADGE, channel.split("/")
    look, h, r, pad = BADGES[site], b["height"], b["radius"], b["pad"]
    left = pad + b["icon"] + b["gap"] + text_width(look["name"], b["size"]) + pad
    width = left + pad + text_width(nick, b["size"]) + pad
    x, y, middle = b["margin"] if side == "left" else W - b["margin"] - width, b["y"], b["y"] + h // 2

    def shape(at_x, at_y, color, path, alpha="00"):  # p4: координати у восьмих частках пікселя
        return f"{{\\an7\\pos({at_x},{at_y})\\c{ass_color(color)}\\1a&H{alpha}&\\p4}}{path}"

    def rounded(w, right):  # q - відстань від кута до опорної точки кривої, що замінює дугу
        w, e, o, q = w * 8, h * 8, r * 8, round(r * 8 * 0.4477)
        side = f"l {w - o} 0 b {w - q} 0 {w} {q} {w} {o} l {w} {e - o} b {w} {e - q} {w - q} {e} {w - o} {e}" if right else f"l {w} 0 l {w} {e}"
        return f"m {o} 0 {side} l {o} {e} b {q} {e} 0 {e - q} 0 {e - o} l 0 {o} b 0 {q} {q} 0 {o} 0"

    icon = " ".join("m " + " l ".join(f"{round(px * b['icon'] / 3)} {round(py * b['icon'] / 3)}" for px, py in zip(p[::2], p[1::2]))
                    for p in look["icon"])
    return [shape(x, y, b["dark"], rounded(width, True), "20"), shape(x, y, look["color"], rounded(left, False)),
            shape(x + pad, y + (h - b["icon"]) // 2, look["ink"], icon),
            f"{{\\pos({x + pad + b['icon'] + b['gap']},{middle})\\c{ass_color(look['ink'])}}}{look['name']}",
            f"{{\\pos({x + left + pad},{middle})}}{ass_text(nick)}"]


# --- Реклама -----------------------------------------------------------------

def stops(sound: np.ndarray) -> list[float]:
    """Оцінка кожних 0,05 с як місця, де зупинити ролик на рекламу. Найвища в паузі, після якої одразу гучно: це мить перед кульмінацією."""
    step = SR // 20
    level = 20 * np.log10(np.sqrt((np.pad(sound, (0, -len(sound) % step)).reshape(-1, step) ** 2).mean(axis=1)) + 1e-3)

    def mean(before, after):
        return np.lib.stride_tricks.sliding_window_view(np.pad(level, (before, after), "edge"), before + after + 1).mean(axis=1)

    return np.round(mean(0, 29) - mean(2, 2) / 2, 1).tolist()  # півтори секунди після проти чверті секунди навколо


def stop_time(scores: list[float], kept: list, speed: float, percent: float) -> float:
    """На якій секунді готового ролика він зупиниться: найкраще місце в межах 15% від percent, ближчі мають перевагу."""
    length, spots = out_time(kept[-1][1], kept, speed), []
    for i, score in enumerate(scores):
        at = out_time(i / 20, kept, speed)
        far = abs(at / length - percent / 100)
        if far <= 0.15 and any(a <= i / 20 < b for a, b in kept):
            spots.append((score - 20 * far, at))
    return max(spots, default=(0, length * percent / 100))[1]


def ad_slot(words: list[dict], duration: float, length: float, percent: float) -> float | None:
    """Початок реклами: місце біля percent, де банер перекриє найменше мовлення. Не на початку й не на заклику."""
    first, last = HOOK_SECONDS, duration - CTA_SECONDS - length
    if last < first:
        return None
    target = min(max(duration * percent / 100 - length / 2, first), last)

    def cost(t):
        return sum(max(0, min(w["end"], t + length) - max(w["start"], t)) for w in words) + 0.1 * abs(t - target)

    return min((t for k in range(-16, 17) if first <= (t := target + k / 4) <= last), key=cost)


def clip_ad(default: Ad | None, edit: dict | bool | None) -> tuple[Ad | None, float | None]:
    """Реклама кліпу: налаштування профілю, поверх них правки кліпу. Другим повертає вибраний вручну початок.

    Розмір, обрізка й зелений фон залежать від файлу, тому інший файл їх не успадковує."""
    if edit is False:
        return None, None
    same = default and (edit or {}).get("file", default.file) == default.file
    merged = {**(default.model_dump() if same else {}), **(edit or {})}
    at = merged.pop("at", None)
    return (Ad.model_validate(merged) if merged.get("file") else None), at


def place_ad(ad: Ad, info: dict, words: list[dict], duration: float, at: float | None) -> dict | None:
    """Час і місце реклами у пікселях; at - початок, для зупинки ролика він потрібен завжди. None, якщо реклама не вміщується."""
    length = min(ad.cut_to or info["duration"], info["duration"]) - ad.cut_from
    if length <= 0:
        return None
    if ad.mode == "pause":
        start = min(max(at, 0.1), duration - 0.1)
    elif at is None:
        start = ad_slot(words, duration, length, ad.at_percent)
    else:
        start = min(max(at, 0), duration - length) if length <= duration else None
    if start is None:
        return None
    return overlay_of(ad, ADS, info, start, length)


def overlay_of(item: Ad | Insert, folder: Path, info: dict, start: float, length: float) -> dict:
    """Один відеошар поверх ролика: коли, де і з яким звуком."""
    w = W * item.width_percent / 100
    h = w * info["height"] / info["width"]
    if h > H:
        w, h = w * H / h, H
    w, h = round(w / 2) * 2, round(h / 2) * 2
    return {"file": item.file, "path": folder / item.file, "start": round(start, 3), "end": round(start + length, 3),
            "x": round(min(max(W * item.x_percent / 100 - w / 2, 0), W - w)),
            "y": round(min(max(H * item.y_percent / 100 - h / 2, 0), H - h)), "w": w, "h": h, "audio": info["audio"],
            "volume": item.volume, "duck": item.duck, "green": item.green, "cut_from": item.cut_from, "mode": item.mode}


# --- Монтаж ------------------------------------------------------------------

def kept_ranges(start: float, end: float, cuts: list) -> list[tuple[float, float]]:
    """Що лишається від [start, end] після вирізання шматків."""
    result, t = [], start
    for a, b in sorted(cuts):
        a, b = max(a, t), min(b, end)
        if b > a:
            if a > t:
                result.append((t, a))
            t = b
    if end > t:
        result.append((t, end))
    return result


def out_time(t: float, kept: list, speed: float) -> float:
    """Секунда чернетки → секунда готового ролика."""
    return sum(max(0.0, min(t, b) - a) for a, b in kept) / speed


def output_length(start: float, end: float, montage: Montage) -> float:
    return sum(b - a for a, b in kept_ranges(start, end, montage.cuts)) / montage.speed


def clip_length(item: Insert, info: dict) -> float:
    return min(item.cut_to or info["duration"], info["duration"]) - item.cut_from


def pieces_of(full: list[tuple], length: float) -> list[tuple]:
    """Порядок шматків: ролик ("main", з, до) і повноекранні вставки ("file", ...) між ними. full: [(де, вставка, тривалість, звук)]."""
    result, done = [], 0.0
    for at, item, seconds, sound in sorted(full, key=lambda x: x[0]):
        if at - done > 0.05:
            result.append(("main", done, at))
            done = at
        result.append(("file", INSERTS / item.file, item.cut_from, seconds, item.volume, sound))
    if length - done > 0.05:
        result.append(("main", done, length))
    return result


def splice(main: Path, pieces: list[tuple], fps: int, out: Path, progress: Callable, cwd: Path) -> None:
    """Склеює готовий ролик зі вставками на весь екран; чужі пропорції стають на розмите тло."""
    fill = "scale={0}:{1}:force_original_aspect_ratio=increase:flags=lanczos,crop={0}:{1},setsar=1"
    inputs, graph, labels = [], [], ""
    for i, piece in enumerate(pieces):
        if piece[0] == "main":
            _, a, b = piece
            inputs += ["-ss", round(a, 3), "-t", round(b - a, 3), "-i", main.resolve()]
            graph += [f"[{i}:v]fps={fps},setsar=1,format=yuv420p,setpts=PTS-STARTPTS[v{i}]",
                      f"[{i}:a]aresample=48000,aformat=channel_layouts=stereo,asetpts=PTS-STARTPTS[a{i}]"]
        else:
            _, path, cut_from, seconds, volume, sound = piece
            inputs += ["-ss", cut_from, "-t", round(seconds, 3), "-i", path.resolve()]
            graph += [f"[{i}:v]fps={fps},split[s{i}][f{i}];[s{i}]{fill.format(W // 4, H // 4)},gblur=sigma=8,"
                      f"scale={W}:{H},setsar=1,eq=brightness=-0.12[b{i}];"
                      f"[f{i}]scale={W}:{H}:force_original_aspect_ratio=decrease:flags=lanczos,setsar=1[g{i}];"
                      f"[b{i}][g{i}]overlay=(W-w)/2:(H-h)/2,format=yuv420p,setpts=PTS-STARTPTS[v{i}]",
                      (f"[{i}:a]{LEVEL},volume={volume},apad,atrim=0:{seconds:.3f},asetpts=PTS-STARTPTS[a{i}]" if sound
                       else f"anullsrc=r=48000:cl=stereo,atrim=0:{seconds:.3f}[a{i}]")]
        labels += f"[v{i}][a{i}]"
    graph.append(f"{labels}concat=n={len(pieces)}:v=1:a=1[out][mix];[mix]alimiter=limit=0.84:level=false[audio]")
    run_ffmpeg([*inputs, "-filter_complex", ";".join(graph), "-map", "[out]", "-map", "[audio]", *video_encoder(),
                "-g", fps * 2, "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out.resolve()],
               progress, cwd=cwd)


# --- Рендер ------------------------------------------------------------------

def filter_graph(info: dict, cam: Webcam | None, fps: int, logo: bool, live: bool = False,
                 fit: bool = False, overlays: list[dict] = (), audio: Audio = Audio(),
                 kept: list | None = None, speed: float = 1, look: Look = Look(), length: float = 0,
                 track: Track | None = None) -> str:
    """Входи ffmpeg по порядку: кліп, логотип, відеошари (overlays), музика.

    kept - шматки кліпу, що лишаються (секунди від початку входу). Час тиші в audio і шарів - уже на шкалі готового ролика.
    Шар із mode "pause" - реклама, на якій ролик зупиняється: готове відео стає довшим на її тривалість.
    track - кадр за героєм, команди для нього лежать у track.cmd.
    """
    game_h = H - CAM_H if cam else H
    # Плавний зум 1.00-1.02 з періодом 8 с. perspective рахує частки пікселя, тому немає тремтіння, як у zoompan.
    z = f"0.0098*(1-cos(2*PI*on/{8 * fps}))/2"
    zoom = (f"perspective=x0=W*{z}:y0=H*{z}:x1=W*(1-{z}):y1=H*{z}:x2=W*{z}:y2=H*(1-{z}):"
            f"x3=W*(1-{z}):y3=H*(1-{z}):eval=frame")
    fill = "scale={0}:{1}:force_original_aspect_ratio=increase:flags=lanczos,crop={0}:{1},setsar=1"
    game = f"{fill.format(W, game_h)},{zoom}"
    if fit:  # кадр цілком, а поля заповнює він же, розмитий
        game = (f"split[g1][g2];[g1]{fill.format(W // 4, game_h // 4)},gblur=sigma=8,scale={W}:{game_h},eq=brightness=-0.12[bg];"
                f"[g2]scale={W}:{game_h}:force_original_aspect_ratio=decrease:flags=lanczos,setsar=1[fg];"
                f"[bg][fg]overlay=(W-w)/2:(H-h)/2,{zoom}")
    # вирізані шматки і швидкість: до всього іншого, щоб субтитри й шари жили вже на новій шкалі
    pick = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in kept) if kept else ""
    head, sound = f"[0:v]fps={fps}", "[0:a]"
    if track:  # до вирізання: шлях порахований за часом чернетки
        size = f"{round(W * track.zoom)}:{round(game_h * track.zoom)}"
        head += (f",sendcmd=f=track.cmd,scale={size}:force_original_aspect_ratio=increase:flags=lanczos,"
                 f"crop@track={W}:{game_h}:exact=1,setsar=1")
        game = zoom
    if pick:
        head += f",select='{pick}',setpts=N/{fps}/TB"
        sound += f"aselect='{pick}',asetpts=N/SR/TB,"
    if speed != 1:
        head += f",setpts=PTS/{speed},fps={fps}"
        sound += f"atempo={speed},"
    if cam:
        crop = (f"crop=trunc(iw*{cam.w / 100:.5f}/2)*2:trunc(ih*{cam.h / 100:.5f}/2)*2"
                f":iw*{cam.x / 100:.5f}:ih*{cam.y / 100:.5f}")
        graph = (f"{head},split[a][b];[a]{crop},{fill.format(W, CAM_H)}[cam];"
                 f"[b]{game}[game];[cam][game]vstack")
    else:
        graph = f"{head},{game}"
    graph += f",eq=contrast=1.06:saturation={1.15 * look.saturation:.3f}:brightness={look.brightness}"
    if look.mirror:
        graph += ",hflip"
    if logo:
        graph += "[v];[1:v]scale=200:-1,format=rgba,colorchannelmixer=aa=0.75[logo];[v][logo]overlay=48:140"
    first = 2 if logo else 1  # номер входу першого шару

    def layer(i, o):
        key = ",chromakey=0x00FF00:0.28:0.06" if o["green"] else ""
        return f"[{first + i}:v]fps={fps},scale={o['w']}:{o['h']}:flags=lanczos,setsar=1{key},format=yuva420p"

    stop = next(((i, o) for i, o in enumerate(overlays) if o["mode"] == "pause"), None)
    for i, o in enumerate(overlays):
        if o["mode"] != "pause":
            graph += (f"[va{i}];{layer(i, o)},"
                      f"setpts=PTS-STARTPTS+{o['start']}/TB[ov{i}];[va{i}][ov{i}]overlay={o['x']}:{o['y']}:eof_action=pass:"
                      f"enable='between(t,{o['start']},{o['end']})'")
    graph += ",ass=subs.ass"
    if look.fade:
        graph += f",fade=t=in:d=0.3,fade=t=out:st={max(0, length - 0.5):.3f}:d=0.5"
    if stop:  # завмирає вже складений кадр, з написами і вставками, тому їхній час не зсувається
        i, o = stop
        frame, count = round(o["start"] * fps), round((o["end"] - o["start"]) * fps)
        begin, pause, half = frame / fps, count / fps, 0.5 / fps
        on = f"enable='between(t,{begin - half:.4f},{begin + pause - half:.4f})'"
        # loop рахує кадри з одиниці: завмирає останній кадр перед зупинкою, а наступний іде рівно після реклами
        graph += (f",loop=loop={count}:size=1:start={frame},setpts=N/{fps}/TB,gblur=sigma=16:{on},eq=brightness=-0.12:{on}[held];"
                  f"{layer(i, o)},tpad=stop=-1:stop_mode=clone,trim=duration={pause:.4f},fade=t=in:d=0.2:alpha=1,"
                  f"fade=t=out:st={max(0, pause - 0.2):.4f}:d=0.2:alpha=1,setpts=PTS-STARTPTS+{begin:.4f}/TB[shown];"
                  f"[held][shown]overlay={o['x']}:{o['y']}:eof_action=pass:{on},ass=ad.ass")
    graph += ",format=yuv420p"
    graph += ",split[out][small];[small]fps=3,scale=270:-2[live];" if live else "[out];"
    graph += f"{sound}acompressor=threshold=-18dB:ratio=3:attack=10:release=200,{LEVEL},volume={audio.volume}"
    if audio.mutes:
        graph += ",volume=0:enable='" + "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in audio.mutes) + "'"
    if audio.music:
        graph += (f"[voice];[{first + len(overlays)}:a]{LEVEL},volume={audio.music_volume}[music];"
                  "[voice][music]amix=inputs=2:duration=first:normalize=0")
    loud = [(i, o) for i, o in enumerate(overlays) if o["audio"] and o["mode"] != "pause"]
    if loud:
        graph += "".join(f",volume={o['duck']}:enable='between(t,{o['start']},{o['end']})'" for _, o in loud) + "[clip];"
        graph += "".join(f"[{first + i}:a]{LEVEL},volume={o['volume']},adelay={round(o['start'] * 1000)}:all=1[s{i}];"
                         for i, o in loud)
        graph += "[clip]" + "".join(f"[s{i}]" for i, _ in loud) + f"amix=inputs={len(loud) + 1}:duration=first:normalize=0"
    if audio.music or audio.volume > 1 or loud:
        graph += ",alimiter=limit=0.84:level=false"
    if look.fade:
        graph += f",afade=t=in:d=0.2,afade=t=out:st={max(0, length - 0.5):.3f}:d=0.5"
    if stop:  # короткі згасання, щоб звук не клацав на стику
        graph += (f"[whole];[whole]asplit[w1][w2];[w1]atrim=0:{begin:.4f},afade=t=out:st={max(0, begin - 0.05):.4f}:d=0.05,"
                  f"apad=pad_dur={pause:.4f}[s1];[w2]atrim={begin:.4f},asetpts=PTS-STARTPTS,afade=t=in:d=0.05[s2];"
                  "[s1][s2]concat=n=2:v=0:a=1")
        if o["audio"]:
            graph += (f"[main];[{first + i}:a]{LEVEL},volume={o['volume']},alimiter=limit=0.84:level=false,"
                      f"adelay={round(begin * 1000)}:all=1[brand];[main][brand]amix=inputs=2:duration=first:normalize=0")
    graph += "[audio]"
    return graph


def choose_webcam(videos: list[Path], profile: Profile, log: Callable) -> Webcam | None:
    if profile.webcam is not None:
        return profile.webcam or None  # false у профілі = камери немає
    info = probe(videos[0])
    if info["height"] > info["width"]:
        return None  # чернетка вже вертикальна: другий поділ показав би обличчя двічі
    cam = detect_webcam(videos)
    log(f"Камеру знайдено автоматично → webcam: {{x: {cam.x}, y: {cam.y}, w: {cam.w}, h: {cam.h}}}" if cam else
        "[yellow]Камеру не знайдено, гра займе весь екран. Якщо вона є, впишіть webcam у профіль.[/]")
    return cam


def cut_words(words: list[dict], start: float, end: float, cuts: list = (), speed: float = 1) -> list[dict]:
    """Слова обрізаного кліпу; час рахується на шкалі готового ролика."""
    kept = kept_ranges(start, end, cuts)
    return [{**w, "start": out_time(w["start"], kept, speed), "end": out_time(w["end"], kept, speed)}
            for w in words if any(a <= (w["start"] + w["end"]) / 2 < b for a, b in kept)]


def render(clip: Path, info: dict, profile: Profile, cam: Webcam | None, out: Path, progress: Callable,
           trim: tuple[float, float] | None = None, words: list[dict] | None = None, live: Path | None = None,
           subtitles: bool | None = None, ad_edit: dict | bool | None = None, audio: Audio = Audio(),
           montage: Montage = Montage(), path: list[tuple] = ()) -> dict | None:
    """Збирає ролик і повертає місце реклами або None, якщо її немає.

    trim - початок і кінець у секундах чернетки; words - готові слова; live - куди писати кадр для перегляду;
    subtitles, ad_edit, audio, montage - правки цього кліпу; ad_edit False - без реклами; path - шлях із track_path.
    """
    start, end = trim or (0, info["duration"])
    kept, speed = kept_ranges(start, end, montage.cuts), montage.speed
    length = output_length(start, end, montage)
    if length < 1:
        raise PipelineError("після обрізки й вирізання лишилося менше секунди")

    def when(t):
        return out_time(t, kept, speed)

    show = profile.subtitles.enabled if subtitles is None else subtitles
    if words is None and not show:
        words = []
    elif words is None:
        samples = np.concatenate(list(read_audio(clip, start, end - start)) or [np.zeros(SR, np.float32)])
        words = [{**w, "start": w["start"] + start, "end": w["end"] + start}
                 for w in transcribe.transcribe(samples, profile.language)]
    words = cut_words(words, start, end, montage.cuts, speed)
    (ad, ad_at), slot = clip_ad(profile.ad, ad_edit), None
    audio = audio.model_copy(update={"mutes": [(when(a), when(b)) for a, b in audio.mutes if when(b) > when(a)]})
    if audio.music and not (MUSIC / audio.music).is_file():
        raise PipelineError(f"Музику не знайдено: assets/music/{audio.music}")
    if profile.subtitles.mask:
        words = [{**w, "text": mask(w["text"])} for w in words]

    overlays, full = [], []
    for item in montage.inserts:
        if not (INSERTS / item.file).is_file():
            raise PipelineError(f"Вставку не знайдено: assets/inserts/{item.file}")
        media = probe(INSERTS / item.file)
        seconds = clip_length(item, media)
        if seconds <= 0:
            continue
        at = 0 if item.at == "start" else length if item.at == "end" else when(item.at)
        if item.mode == "full":
            full.append((at, item, seconds, media["audio"]))
        else:
            at = min(at, length - 0.1)
            overlays.append(overlay_of(item, INSERTS, media, at, min(seconds, length - at)))
    pause = 0.0
    if ad:  # реклама лягає верхнім шаром
        at = None if ad_at is None else when(ad_at)
        if ad.mode == "pause" and at is None:
            at = stop_time(stops(np.concatenate(list(read_audio(clip)) or [np.zeros(1, np.float32)])), kept, speed, ad.at_percent)
        slot = place_ad(ad, probe(ADS / ad.file), words, length, at)
        overlays += [slot] if slot else []
        if slot and ad.mode == "pause":  # ролик стане довшим, і повноекранні вставки після зупинки зсунуться
            pause = slot["end"] - slot["start"]
            full = [(t + pause * (t > slot["start"]), *rest) for t, *rest in full]
    if not show:
        words = []
    elif slot and not pause:  # субтитри не змагаються з рекламою
        words = [w for w in words if w["end"] <= slot["start"] or w["start"] >= slot["end"]]
    notes = [n.model_copy(update={"start": when(n.start), "end": when(n.end)}) for n in montage.texts]

    fps = 60 if info["fps"] > 45 else 30
    part = out.with_name(out.stem + ".part.mp4")  # недороблений файл не сплутати з готовим
    base = out.with_name(out.stem + ".base.part.mp4") if full else part
    ranges = [(a - start, b - start) for a, b in kept]
    share = 0.7 if full else 1  # смуга прогресу: монтаж, потім склеювання
    with tempfile.TemporaryDirectory() as tmp:
        # ffmpeg запускаємо з tmp: шлях C:\... усередині фільтра ass довелося б складно екранувати
        Path(tmp, "subs.ass").write_text(build_ass(words, profile, length, None if pause else slot, notes), "utf-8")
        if pause:
            Path(tmp, "ad.ass").write_text(ass_file(profile, [ad_mark(slot)]), "utf-8")
        if path:
            Path(tmp, "track.cmd").write_text(track_commands(path, profile.track, start, end - start, fps), "utf-8")
        logo = ["-i", profile.logo.resolve()] if profile.logo else []
        layers = [x for o in overlays for x in
                  ("-ss", o["cut_from"], "-t", round(o["end"] - o["start"], 3), "-i", o["path"].resolve())]
        music = ["-stream_loop", "-1", "-t", round(length, 3), "-i", (MUSIC / audio.music).resolve()] if audio.music else []
        graph = filter_graph(info, cam, fps, bool(logo), bool(live), profile.layout == "fit", overlays, audio,
                             ranges if ranges != [(0, end - start)] else None, speed, montage.look, length,
                             profile.track if path else None)
        try:
            run_ffmpeg([
                *hwaccel(), "-ss", start, "-t", round(end - start, 3), "-i", clip.resolve(), *logo, *layers, *music,
                "-filter_complex", graph, "-map", "[out]", "-map", "[audio]", *video_encoder(), "-g", fps * 2,
                "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", base.resolve(),
                *(["-map", "[live]", "-update", "1", "-q:v", "5", live.resolve()] if live else []),
            ], lambda s: progress(s * share * length / (length + pause)), cwd=Path(tmp))
            if full:
                pieces = pieces_of(full, length + pause)
                total = sum(p[2] - p[1] if p[0] == "main" else p[3] for p in pieces)
                splice(base, pieces, fps, part, lambda s: progress(length * (share + (1 - share) * s / total)), Path(tmp))
            part.replace(out)
        finally:
            part.unlink(missing_ok=True)
            base.unlink(missing_ok=True)
    return slot
