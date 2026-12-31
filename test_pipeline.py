"""Самоперевірка логіки без відеокарти та мережі: python test_pipeline.py"""
import ast
import base64
import json
import re
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import numpy as np
from pydantic import ValidationError

import app
import buffer_api
import config
import farm
import keys
import live
import main
import phone
import roster
import transcribe
import words as lingo
import youtube
from app import CHUNK, check_edit, parse_range
from config import Ad, Audio, Dirs, Insert, Look, Montage, Note, PipelineError, Profile, Subtitles, Track, Webcam, channel_of, check_name, unique_path
from download import LiveNow, Playlist, kick_chat, parse_youtube, twitch_chat
from highlights import CHUNK as PART, SR, analyse_audio
from highlights import LAUGH, MAX_LEN, MIN_LEN, called, chat_signal, pick_windows, score
from main import best_clips, choose_clips, save_json
from render import (ad_slot, around_face, cam_sized, clip_ad, ass_color, ass_text, ass_time, build_ass, cut_words, group_words, filter_graph, follow_path, is_drawn,
                    kept_ranges, mask, out_time, output_length, pieces_of, place_ad, stable_face, stop_time, stops, text_width, track_commands)
from transcribe import PHANTOM, join_words, prefer_russian, spread


def raises(error, call):
    try:
        call()
    except error:
        return True
    return False


# пошук: гучний момент з голосом перемагає, вікна в межах 20-55 с і не перетинаються
rng = np.random.default_rng(1)
loud, speech = -30 + rng.normal(0, 1, 900), np.full(900, 0.4)
loud[300:304] += 20
loud[600:640] += 15
speech[296:310] = speech[595:645] = 1
total, _ = score(loud, speech, None)
windows = sorted(pick_windows(total, speech, 5, 1.5))
assert any(s <= 300 < e for s, e, _ in windows) and any(s <= 610 < e for s, e, _ in windows), windows
assert all(MIN_LEN <= e - s <= MAX_LEN for s, e, _ in windows)
assert all(a[1] <= b[0] for a, b in zip(windows, windows[1:]))
assert pick_windows(score(np.full(400, -40.0), np.zeros(400), None)[0], np.zeros(400), 5, 1.5) == []  # тиша, зокрема на краях
assert pick_windows(np.zeros(100), np.zeros(100), 5, 1.5) == []
assert len(score(np.zeros(3), np.zeros(3), None)[0]) == 3  # дуже коротке відео

# чат: сплеск зсунуто назад на затримку глядачів, емоції важать більше
chat = chat_signal([[106, "KEKW"], [106, "hi"], [2, "рано"]], 200, {"kekw"})
assert 98 <= chat.argmax() <= 102 and abs(chat.sum() - 3) < 1e-6

assert all(map(LAUGH.search, ["ХАХАХАХА", "ахахах", "hahaha"])) and not any(map(LAUGH.search, ["характер", "ах", "what"]))

# формати чату
said = [(i, s) for i, s in enumerate(sorted([*range(0, 1000, 7), *[400] * 9, 1200]))]  # 400-та секунда: більше за сторінку


def fake_twitch(said, size, lost=()):
    calls = []

    def ask(video, starts):
        calls.append(starts)
        pages = []
        for start in starts:
            rest = [] if len(calls) in lost else [x for x in said if x[1] >= start - 3]  # Twitch теж починає сторінку трохи раніше
            pages.append({"pageInfo": {"hasNextPage": len(rest) > size}, "edges": [
                {"node": {"id": i, "contentOffsetSeconds": s, "message": {"fragments": [{"text": "a"}, {"text": "b"}]}}} for i, s in rest[:size]]})
        return pages
    return ask, calls


fast = {"pace": 1e9, "pause": 0}
got = twitch_chat("1", 1100, ask=fake_twitch(said, 5, (4, 5, 6, 9))[0], stride=1, **fast)  # частина відповідей помилково порожня
real, seen = {s for _, s in said if s < 1100}, {s for s, _ in got}
assert real <= seen and seen - real <= set(range(400, 410)) and got[0] == [0, "ab"] and got == sorted(got), seen ^ real
busy = [(i, i // 20) for i in range(20 * 600)] + [(-i, 450) for i in range(1, 2000)]  # 20 повідомлень за секунду і сплеск
ask, calls = fake_twitch(sorted(busy, key=lambda x: x[1]), 60)
got = np.bincount([s for s, _ in twitch_chat("1", 600, ask=ask, **fast)], minlength=600)
assert 15 < got[:400].mean() < 25 and got[10:290].min() > 0 and sum(map(len, calls)) <= 600 / 20 + 2, (got[:400].mean(), sum(map(len, calls)))
even = [(i, i // 2) for i in range(1800)]  # звук уже готовий: по сторінці з кожних 5 хвилин, решта з тією ж частотою
ask, calls = fake_twitch(even, 60)
got = np.bincount([s for s, _ in twitch_chat("1", 900, lambda: True, ask, **fast)], minlength=900)
assert sum(map(len, calls)) == 3 and len(got) == 900 and got.max() <= 5 and all(1.7 < x.mean() < 2.3 for x in np.split(got, 9)), got
part = twitch_chat("1", 900, ask=fake_twitch(even, 60, range(5, 999))[0], **fast)  # Twitch замовк: лишається вже прочитане
assert 1500 < len(part) < 2100, len(part)
silent = {"pageInfo": {"hasNextPage": False}, "edges": []}
assert raises(PipelineError, lambda: twitch_chat("1", 900, ask=lambda video, starts: [silent] * len(starts), **fast))

# запис шматками: беремо лише ті, що накривають проміжок
text = "#EXTM3U\n#EXT-X-PLAYLIST-TYPE:EVENT\n" + "".join(f"#EXTINF:{d},\n{n}.ts\n" for n, d in enumerate((10, 10.5, 9.5, 4)))
playlist = Playlist(text, "https://x/y/list.m3u8")
assert playlist.duration == 34 and playlist.starts == [0, 10, 20.5, 30]
assert playlist.between(12, 25) == (["https://x/y/1.ts", "https://x/y/2.ts"], 10)
assert playlist.between(10, 20.5) == (["https://x/y/1.ts"], 10) and playlist.between(33, 60) == (["https://x/y/3.ts"], 30)
assert Playlist(text.replace("#EXTINF:10,", '#EXT-X-MAP:URI="init.mp4"\n#EXTINF:10,', 1), "https://x/y/").head == "https://x/y/init.mp4"
for bad in (text.replace("#EXT-X-PLAYLIST-TYPE:EVENT", ""), text + '#EXT-X-KEY:METHOD=AES-128,URI="k"\n', "#EXTM3U\n#EXT-X-ENDLIST"):
    assert raises(PipelineError, lambda: Playlist(bad, "https://x/"))

# звук аналізується частинами: гучна секунда лишається на своєму місці, навіть якщо попередня частина коротша
noise = lambda start, seconds: np.concatenate([np.zeros(5 * SR), np.ones(SR), np.zeros(4 * SR)]).astype(np.float32) if start else np.zeros(SR, np.float32)
level, talk = analyse_audio(SimpleNamespace(read=noise), PART + 9.5, lambda s: None)
assert len(level) == len(talk) == PART + 10 and level.argmax() == PART + 5
assert raises(PipelineError, lambda: analyse_audio(SimpleNamespace(read=lambda *_: np.zeros(0, np.float32)), 9, lambda s: None))
line = {"replayChatItemAction": {"videoOffsetTimeMsec": "1500", "actions": [{"addChatItemAction": {"item": {
    "liveChatTextMessageRenderer": {"message": {"runs": [{"text": "gg "}, {"emoji": {"shortcuts": [":lul:"]}}]}}}}}]}}
assert parse_youtube([json.dumps(line), "{}"]) == [[1.5, "gg :lul:"]]

# Whisper: продовження слова клеїться, вигадані титри відсіюються
parts = [SimpleNamespace(start=i, end=i + 1, word=w) for i, w in enumerate([" Наконец", "-то", " мы"])]
assert [(w["text"], w["end"]) for w in join_words(parts)] == [("Наконец-то", 2), ("мы", 3)]
assert PHANTOM.search(" Субтитры сделал DimaTorzok") and not PHANTOM.search("включи субтитры")

# субтитри
assert ass_time(3661.239) == "1:01:01.24" and ass_time(59.999) == "0:01:00.00"
assert ass_color("#FFE600") == "&H00E6FF&" and ass_text(r"{\b1}") == "(/b1)"
words = [{"start": i * 0.4, "end": i * 0.4 + 0.3, "text": t} for i, t in enumerate(["раз", "два.", "три", "чотири"])]
assert [len(g) for g in group_words(words, 3)] == [2, 2]
line = [{"start": 1, "end": 1.4, "text": "если"}, {"start": 1.5, "end": 2, "text": "ради"}]
assert spread(["якщо", "заради"], line) == [{"start": 1, "end": 1.4, "text": "якщо"}, {"start": 1.5, "end": 2, "text": "заради"}]
fresh = spread(["а", "саме", "заради"], line)
assert fresh[0]["start"] == 1 and fresh[-1]["end"] == 2 and all(a["end"] == b["start"] and a["start"] < a["end"] for a, b in zip(fresh, fresh[1:]))
assert spread([], line) == []
sure = lambda *p: [SimpleNamespace(probability=x) for x in p]
assert prefer_russian(sure(.66, .66), sure(.72)) and not prefer_russian(sure(.5, .5), sure(.74)) and prefer_russian([], [])


class Fragile:
    """faster-whisper, який падає на закороткому останньому вікні, а в доданій тиші чує зайве."""
    def transcribe(self, audio, **_):
        def segments():  # справжній теж рахує фрази, лише коли їх читають
            if len(audio) < 2 * transcribe.SR:
                raise IndexError
            yield SimpleNamespace(text="так", words=[SimpleNamespace(start=t, end=t + .1, word=text, probability=1)
                                                     for t, text in ((.5, " так"), (1.5, " привид"))])
        return segments(), SimpleNamespace(all_language_probs=None)


real_model, transcribe._model = transcribe._model, lambda: (Fragile(), "cpu")
assert [w["text"] for w in transcribe.transcribe(np.zeros(transcribe.SR, np.float32), "uk")] == ["так"]
transcribe._model = real_model
assert build_ass(words, Profile(display_name="x"), 5).count(",Word,,") == 4
styled = build_ass([{"start": 0, "end": 1, "text": "Привіт"}], Profile(subtitles=Subtitles(size=120, color="#FF8000", outline="#0000FF", caps=False)), 5)
assert "Arial Black,120,&H0080FF&,&H00FFFFFF,&HFF0000&," in styled and "Привіт" in styled and "ПРИВІТ" not in styled
assert check_edit({"style": {"size": 120, "color": "#FF8000"}}) == {"style": {"size": 120, "color": "#FF8000"}}
assert raises(ValueError, lambda: check_edit({"style": {"color": "red"}})) and raises(ValueError, lambda: check_edit({"style": {"size": 900}}))

assert mask("Сука, бля! нахуй fucking") == "С**а, б*я! н***й f*****g"
assert mask("Йоб твою мать, єбать, заєбісь, не їбіть, довбойоб, ёб") == "Й*б твою мать, є***ь, з*****ь, не ї***ь, д******б, ё*"
assert mask("долбоебы, долбоеб, хлеб, себе") == "д******ы, д*****б, хлеб, себе"
clean = "сукня сукупність худий психует страхует небо обед ребята хутро муха хлеба требует учёба колеба assassin class потреба"
assert mask(clean) == clean, mask(clean)

# камера: нерухоме обличчя стримера, а не персонаж, що бігає
still = [[(100 + i % 2, 500, 60, 70), (i * 90, 200, 80, 80)] for i in range(10)]
assert abs(stable_face(still)[0] - 100) <= 1
assert stable_face([[(900, 100, 36, 46)] + [(100, 500, 60, 80)] * (i % 3 > 0) for i in range(9)])[0] == 100  # персонаж на рекламі дрібніший
assert stable_face([[(i * 200, 0, 50, 50)] for i in range(10)]) is None and stable_face([[]] * 10) is None
frame = rng.integers(0, 255, (100, 100, 3), np.uint8)
assert is_drawn((10, 10, 30, 30), frame, [frame.copy()])
assert not is_drawn((10, 10, 30, 30), frame, [rng.integers(0, 255, (100, 100, 3), np.uint8)])
assert [cam_sized((0, 0, 50, h), 720) for h in (25, 53, 105, 169, 235)] == [False, True, True, False, False]  # банер, дві камери, розмова на весь кадр, вулиця
around_face((1230, 670, 50, 50), 1280, 720)  # біля кута рамка лишається в кадрі
assert raises(ValidationError, lambda: Webcam(x=80, y=0, w=25, h=25))
assert Profile(webcam=False).webcam is False and Profile().webcam is None
real_probe, real_detect = main.render.probe, main.render.detect_webcam
main.render.detect_webcam = lambda videos: Webcam(x=0, y=0, w=25, h=25)
for size, found in ((1080, 1920), False), ((1920, 1080), True):  # вертикальну чернетку вдруге не ділимо
    main.render.probe = lambda _, size=size: dict(zip(("width", "height"), size))
    assert bool(main.render.choose_webcam([Path("x.mp4")], Profile(), lambda *_: None)) is found
main.render.probe, main.render.detect_webcam = real_probe, real_detect
assert raises(ValidationError, lambda: Profile(webcm=None))

# файли
assert raises(PipelineError, lambda: check_name("../x"))
with tempfile.TemporaryDirectory() as d:
    f = Path(d, "a.mp4")
    f.touch()
    assert unique_path(f).name == "a (2).mp4"

# студія: обрізка зсуває слова, відбір керує рендером, відео віддається шматками
assert [(w["text"], round(w["start"], 1)) for w in cut_words(words, 0.4, 1.2)] == [("два.", 0.0), ("три", 0.4)]
with tempfile.TemporaryDirectory() as d:
    clips = [{"id": i, "file": i} for i in "abc"] + [{"id": "d", "file": "d", "rendered": True}]
    for c in clips:
        Path(d, c["file"]).touch()
    pick = lambda *a: [c["id"] for c in choose_clips(
        {"clips": clips}, {"a": {"status": "keep"}, "b": {"status": "reject"}}, SimpleNamespace(candidates=Path(d)), *a)]
    assert pick(False, None) == ["a", "c"] and pick(True, None) == ["a"] and pick(True, {"d"}) == ["d"]
assert check_edit({"status": "bad", "trim": [1, 5], "words": [{"start": 0, "end": 1, "text": " "}]}) == {
    "trim": [1.0, 5.0], "words": []}
assert raises(PipelineError, lambda: check_edit({"trim": [3, 3.5]}))
assert raises(PipelineError, lambda: check_edit({"trim": [0, float("nan")]}))
assert parse_range("bytes=0-", 10) == (0, 9) and parse_range("bytes=-4", 10) == (6, 9)
assert parse_range("bytes=0-", CHUNK * 3) == (0, CHUNK - 1) and parse_range(None, 10) is None

# YouTube: підпис стає назвою й описом, дата робить відео приватним до публікації
soon = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
meta = youtube.describe("Назва\n\nОпис", "public", soon)
assert (meta["snippet"]["title"], meta["snippet"]["description"]) == ("Назва", "Опис")
assert meta["status"]["privacyStatus"] == "private" and meta["status"]["publishAt"].endswith("Z")
for bad in (("", "public", None), ("я" * 101, "public", None), ("<3", "public", None), ("x", "all", None),
            ("x", "public", "2020-01-01T00:00:00+00:00")):
    assert raises(PipelineError, lambda: youtube.describe(*bad)), bad


class FakeGoogle(BaseHTTPRequestHandler):
    """Вхід і завантаження, де сервер губить частину шматка, а останню відповідь замінює на 503."""
    got, calls, scope, videos = b"", [], " ".join(youtube.SCOPES), []

    def log_message(self, *_):
        pass

    def answer(self, code, data=None, **headers):
        body = json.dumps(data).encode() if data is not None else b""
        self.send_response(code)
        for k, v in {**headers, "Content-Length": str(len(body))}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.answer(200, {"items": FakeGoogle.videos if self.path.startswith("/videos") else [{"snippet": {"title": "Мій канал"}}]})

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/token":
            self.answer(200, {"access_token": "a", "refresh_token": "r", "scope": FakeGoogle.scope})
        else:
            FakeGoogle.meta = json.loads(body)
            self.answer(200, Location=f"http://127.0.0.1:{self.server.server_port}/session")

    def do_PUT(self):
        cls, data, span = FakeGoogle, self.rfile.read(int(self.headers["Content-Length"])), self.headers["Content-Range"]
        cls.calls.append(span)
        size = int(span.rpartition("/")[2])
        if data:
            assert int(span[6:].partition("-")[0]) == len(cls.got), span
            cls.got += data[:1000] if len(cls.calls) == 1 else data
        if len(cls.got) < size:
            self.answer(308, Range=f"bytes=0-{len(cls.got) - 1}")
        elif data:
            self.answer(503)
        else:
            self.answer(200, {"id": "abc", "status": {"privacyStatus": "private"}})


google = HTTPServer(("127.0.0.1", 0), FakeGoogle)
threading.Thread(target=google.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{google.server_port}"
youtube.TOKEN, youtube.CHANNELS, youtube.UPLOAD, youtube.VIDEOS = base + "/token", base + "/channels", base + "/upload", base + "/videos"
youtube.REVOKE = base + "/token"
with tempfile.TemporaryDirectory() as d:
    youtube.SECRETS = Path(d, "secrets")
    assert raises(PipelineError, lambda: youtube.save_client('{"web": {}}')) and raises(PipelineError, lambda: youtube.save_client("[]"))
    youtube.save_client(json.dumps({"installed": {"client_id": "i", "client_secret": "s"}}))
    login = lambda: parse_qs(urlsplit(youtube.login_url("http://127.0.0.1:1")).query)["state"][0]
    login()
    assert raises(PipelineError, lambda: youtube.finish_login({"state": "чужий", "code": "c"}))
    FakeGoogle.scope = youtube.SCOPES[0]  # власник зняв одну галочку
    assert raises(PipelineError, lambda: youtube.finish_login({"state": login(), "code": "c"}))
    FakeGoogle.scope = " ".join(youtube.SCOPES)
    state = login()
    assert youtube.finish_login({"state": state, "code": "c"}) == "Мій канал" == youtube.status()["channel"]
    assert raises(PipelineError, lambda: youtube.finish_login({"state": state, "code": "c"}))  # вхід одноразовий
    video = Path(d, "v.mp4")
    video.write_bytes(rng.bytes(youtube.CHUNK + 5000))
    assert youtube.upload(video, meta, lambda *_: None)["id"] == "abc"
    assert FakeGoogle.got == video.read_bytes() and FakeGoogle.meta == meta and FakeGoogle.calls[-1].startswith("bytes */")

# реклама: у паузі біля середини, не на початку й не на заклику; завелика не ставиться
speech_words = [{"start": s, "end": s + 0.9, "text": "x"} for s in range(40) if not 21 <= s < 26]
start = ad_slot(speech_words, 40, 5, 50)
assert 20.9 <= start <= 21, start
assert ad_slot([], 40, 5, 0) == 3 and ad_slot([], 40, 5, 100) == 32 and ad_slot([], 10, 5, 50) is None
banner, size = Ad(file="a.mp4", mode="over", y_percent=62), {"duration": 5, "width": 1280, "height": 720, "audio": True}
place = place_ad(banner, size, [], 40, 38)  # вручну біля краю: зсувається, щоб реклама вмістилася
assert (place["start"], place["end"], place["w"] % 2, place["h"] % 2) == (35, 40, 0, 0)
tall = place_ad(Ad(file="a.mp4", mode="over"), {**size, "width": 1080, "height": 2400}, [], 40, None)
assert tall["h"] == 1920 and tall["y"] == 0 and place_ad(banner, {**size, "duration": 50}, [], 40, 1) is None
assert "Реклама" in build_ass([], Profile(), 40, place)
assert raises(ValidationError, lambda: Ad(file="../x.mp4")) and raises(ValidationError, lambda: Ad(file="x.exe"))
assert check_edit({"subtitles": False, "ad": False}) == {"subtitles": False, "ad": False}
assert check_edit({"ad": {"at": 0, "width_percent": 50, "cut_to": None}}) == {"ad": {"at": 0.0, "width_percent": 50.0}}
assert raises(PipelineError, lambda: check_edit({"ad": {"at": float("inf")}}))
assert youtube.describe("x", "private", None, True)["paidProductPlacementDetails"] == {"hasPaidProductPlacement": True}
with tempfile.TemporaryDirectory() as d:
    dirs = Dirs("nick", False, Path(d))
    entry = {"clips": [{"id": i, "file": i, "score": s} for i, s in (("a", 1), ("b", 3), ("c", 2))]}
    for i in "abc":
        (dirs.candidates / i).touch()
    save_json(dirs.manifest, {"v": entry, "старе": {"clips": [{"id": "z", "file": "a", "score": 9}]}})
    save_json(dirs.candidates / "edits.json", {"b": {"status": "reject"}})
    assert best_clips(dirs, {"v"}, 1) == {"c"} and best_clips(dirs, {"v"}, 9) == {"a", "c"}

# реклама одного кліпу: правки поверх профілю, обрізаний файл, місце збоку
assert clip_ad(banner, False) == (None, None) and clip_ad(None, None) == (None, None) and clip_ad(None, {"at": 3})[0] is None
own, at = clip_ad(banner, {"file": "a.mp4", "at": 7, "cut_from": 1, "cut_to": 3})
assert (own.file, own.mode, own.y_percent, at) == ("a.mp4", "over", 62, 7)
other = clip_ad(banner, {"file": "B.MP4"})[0]  # інший файл налаштувань цього не успадковує
assert (other.file, other.mode, other.y_percent) == ("B.MP4", "pause", 50)
place = place_ad(own.model_copy(update={"x_percent": 0}), size, [], 40, at)
assert (place["start"], place["end"], place["x"], place["file"]) == (7, 9, 0, "a.mp4")
assert place_ad(own.model_copy(update={"cut_from": 9}), size, [], 40, None) is None  # початок за кінцем файлу

# реклама із зупинкою: пауза перед найгучнішим моментом середини, а не гучний початок; вирізане не рахується
loud = np.repeat([0.5, 0.05, 0.001, 0.4, 0.05], [int(s * 16000) for s in (4, 5.5, 0.5, 2, 8)]).astype(np.float32)
scores = stops(loud)
assert len(scores) == 400 and 9.5 <= stop_time(scores, [(0, 20)], 1, 50) <= 10
assert 4.75 <= stop_time(scores, [(0, 20)], 2, 50) <= 5 and 8.5 <= stop_time(scores, [(0, 2), (3, 20)], 1, 50) <= 9
assert stop_time([0] * 400, [(0, 20)], 1, 50) == 10 == stop_time([], [(0, 20)], 1, 50)  # тиша або немає звуку: рівно посередині
hold = place_ad(other, size, [], 6, 9)  # реклама майже така ж довга, як ролик, але він чекає
assert (hold["start"], hold["end"], hold["w"], hold["mode"]) == (5.9, 10.9, 1080, "pause")
graph = filter_graph(size, None, 30, False, overlays=[place, hold], audio=Audio(music="m.mp3"))
assert "loop=loop=150:size=1:start=177" in graph and "[2:v]" in graph and "[2:a]" in graph and "[3:a]" in graph and "apad=pad_dur=5.0" in graph

# звук: межі й порядок входів ffmpeg
sound = Audio(volume=0.5, mutes=[[1, 2], [4, 5]], music="m.mp3")
assert check_edit({"audio": {"mutes": [[1, 2]]}})["audio"]["mutes"] == [[1.0, 2.0]]
for bad in ({"mutes": [[2, 1]]}, {"mutes": [[0, float("nan")]]}, {"music": "../a.mp3"}, {"volume": 9}):
    assert raises(ValueError, lambda: check_edit({"audio": bad})), bad
graph = filter_graph(size, None, 30, True, False, False, [place], sound)
assert "[1:v]" in graph and "[2:a]" in graph and "[3:a]" in graph and "between(t,4.000,5.000)" in graph
assert "[1:a]" in filter_graph(size, None, 30, False, audio=sound)

# знахідки: вже взяті кліпи вдруге не беруться, помилка одного каналу не зупиняє пошук
with tempfile.TemporaryDirectory() as d:
    main.ROOT, main.FOUND, main.WATCH, main.EVENTS = Path(d), Path(d, "found.json"), Path(d, "watch.json"), True
    save_json(main.WATCH, ["a", "b"])

    def fake_list(channel, period):
        if channel == "b":
            raise PipelineError("немає каналу")
        return [{"id": str(n), "url": "https://www.twitch.tv/a/clip/x", "channel": "twitch.tv/a", "view_count": n} for n in range(20)]

    main.list_clips, main.emit = fake_list, lambda *_, **__: None
    main.find_clips("7d")
    clips = json.loads(main.FOUND.read_text("utf-8"))["clips"]
    assert len(clips) == main.FOUND_PER_CHANNEL and clips[0]["view_count"] == 7
    Path(d, "04_archive", "a").mkdir(parents=True)
    Path(d, "04_archive", "a", "clips.txt").write_text("1\n", "utf-8")
    assert raises(PipelineError, lambda: main.take_found({"1", "нема"}, Profile(), False, None))
    # знахідка з каналу, який уже записано у профілі, йде в цей профіль
    config.ROOT = Path(d)
    Path(d, "profiles").mkdir()
    Path(d, "profiles", "Нікі.yaml").write_text("channel: 'kick.com/N1kki_fn'\n", "utf-8")
    assert config.profile_of("kick.com/n1kki_fn") == "Нікі" and config.profile_of("n1kki_fn") == "n1kki_fn"
    config.ROOT = main.ROOT = Path(config.__file__).parent

# канал із посилання і плашка в ролику
assert channel_of("https://www.twitch.tv/Nick?x=1") == "twitch.tv/Nick" and channel_of("kick.com/a-b/") == "kick.com/a-b"
assert not any(map(channel_of, ("https://www.twitch.tv/videos/1", "https://kick.com/a/videos/b", "нік", "https://evil.com/twitch.tv/a", "")))
assert Profile(channel="https://kick.com/a").channel == "kick.com/a" and raises(ValidationError, lambda: Profile(channel="youtube.com/a"))
marked = build_ass([], Profile(channel="kick.com/n1kki_fn", display_name="Ім'я", cta=""), 9)
assert "KICK" in marked and "n1kki_fn" in marked and "Ім'я" not in marked and marked.count(",Badge,,") == 5
assert "Ім'я" in build_ass([], Profile(channel="kick.com/x", badge="off", display_name="Ім'я", cta=""), 9)
assert "KICK" in (signed := build_ass([], Profile(channel="kick.com/x", watermark="мій_нік", cta=""), 9)) and "Mark,,0,0,0,,{\\pos(48,212)}мій_нік" in signed
assert text_width("WWWW", 34) > 2 * text_width("iiii", 34) > 0

# чат Kick читається від кінця відрізка до початку; непрочитане заповнюється середньою частотою
said = [(f"k{n}", 1000 + n / 2, "ха") for n in range(1400)]  # два повідомлення на секунду


def kick_page(channel, before):
    page = [m for m in said if m[1] < before][-25:]
    return page, page[0][1] if page else None


got = np.bincount([int(s) for s, _ in kick_chat("1", 1000, 700, ask=kick_page)], minlength=700)
assert len(got) == 700 and (got == 2).all()
got = np.bincount([int(s) for s, _ in kick_chat("1", 1000, 700, lambda: True, kick_page)], minlength=700)
assert abs(got.sum() - 1400) < 80 and got.max() <= 4, (got.sum(), got.max())

# ефір: рекламні шматки пропускаємо, а кожна секунда, де може бути пік, належить рівно одній порції
playlist = """#EXTM3U
#EXT-X-PROGRAM-DATE-TIME:2026-12-23T13:00:00.000Z
#EXTINF:2.000,live
a.ts
#EXT-X-DISCONTINUITY
#EXT-X-PROGRAM-DATE-TIME:2026-12-23T13:00:02.000Z
#EXTINF:2.000,Amazon|1
ad.ts
#EXTINF:2.000,live
https://z/b.ts
"""
head, found = live.segments(playlist, "https://x/y/list.m3u8")
assert head is None and [(t - found[0][0], url) for t, _, url in found] == [(0, "https://x/y/a.ts"), (4, "https://z/b.ts")]
assert raises(LiveNow, lambda: Playlist(playlist, "https://x/")) and raises(PipelineError, lambda: live.segments("#EXTINF:2,\na.ts", ""))
assert live.chat_line("@badge-info=;tmi-sent-ts=1642696567751;x=1 :a!a@a.tmi.twitch.tv PRIVMSG #b :ого :)\r\n") == (1642696567.751, "ого :)")
assert live.chat_line(":tmi.twitch.tv 001 justinfan1 :Welcome") is None
with tempfile.TemporaryDirectory() as d:
    logs = []
    cast = live.Broadcast("", {"extractor_key": "Kick", "uploader_id": "a", "url": "u", "id": "1"}, Path(d), logs.append)
    cast.head = b"HEAD"
    for n in range(500):  # 1000 секунд, посередині 30 секунд реклами
        if not 300 <= n < 315:
            cast._add(1e9 + 2 * n, 2, b"%03d," % n)
    cast._finish()
    owned, parts = [], []
    while not cast.parts.empty():
        path, begin, end, (first, last) = cast.parts.get()
        owned += range(round(begin + first - 1e9), round(begin + last - 1e9))
        parts.append(path.read_bytes())
        assert parts[-1] == b"HEAD" + b"".join(b"%03d," % n for n in range(round(begin - 1e9) // 2, round(end - 1e9) // 2))
    assert owned == [*range(600), *range(630, 1000)] and len(parts) == 5, (len(owned), len(parts))
    for n in range(live.WAITING + 2):
        cast._add(2e9 + 1000 * n, 60, b"x")
    cast._finish()
    assert cast.parts.qsize() == live.WAITING and len(logs) == 2 and len(list(Path(d).iterdir())) == 5 + live.WAITING
    cast._add(3e9, 10, b"x")
    cast._finish()
    assert cast.parts.qsize() == live.WAITING and len(logs) == 2  # закороткий уривок просто пропускається
peaks = np.zeros(200)
peaks[[10, 100, 190]] = 9, 5, 9
assert [w[2] for w in pick_windows(peaks, np.zeros(200), 5, 1, (np.arange(200) >= 20) & (np.arange(200) < 180))] == [100]

# під час ефіру лишаються найкращі чернетки, а ті, яких уже торкалися, не зникають
with tempfile.TemporaryDirectory() as d:
    dirs = Dirs("nick", False, Path(d))
    entry = {"clips": [{"id": str(n), "file": f"{n}.mp4", "score": n, "rendered": n == 0} for n in range(6)]}
    for n in range(6):
        (dirs.candidates / f"{n}.mp4").touch()
    save_json(dirs.candidates / "edits.json", {"1": {"status": "keep"}})
    main.drop_weak(entry, dirs, 2)
    assert [c["id"] for c in entry["clips"]] == ["0", "1", "4", "5"] and not (dirs.candidates / "2.mp4").exists()
    save_json(dirs.manifest, {"v": {"clips": [{"id": "a", "file": "a"}]}})

    def add(name):  # запис ефіру і збірка міняють маніфест водночас
        for n in range(25):
            with main.changing(dirs) as manifest:
                manifest[f"{name}{n}"] = {"clips": []}

    threads = [threading.Thread(target=add, args=(x,)) for x in "xy"] + [
        threading.Thread(target=lambda: [main.update_clip(dirs, "a", output=str(n)) for n in range(25)])]
    [t.start() for t in threads], [t.join() for t in threads]
    result = main.load_manifest(dirs)
    assert len(result) == 51 and result["v"]["clips"][0]["output"] == "24"

# після завершення обидві роботи, звичайна й ефір, звільняють місце для наступної
for work in (app.job, app.watcher):
    state = {"streamer": "нема", "running": True, "stopped": False, "renders": False, "log": []}
    work._read(SimpleNamespace(stdout=['{"event": "log", "text": "ок", "level": "ok"}\n', "сміття\n"], wait=lambda: 0), state)
    assert state["running"] is False and state["exit"] == 0 and len(state["log"]) == 1

# зупинений ефір прибирає чернетки обірваної порції, але не ролик, який саме збирає інша робота
with tempfile.TemporaryDirectory() as d:
    root, app.ROOT, busy = app.ROOT, Path(d), app.job.state
    names = ["01_input/x/_live/x 2.ts", "02_candidates/x/x 1_01.mp4", "02_candidates/x/x 2_01.mp4", "03_ready_to_publish/x/a.part.mp4"]
    for path in (Path(d, n) for n in names):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    for busy_now, left in ((True, names[1::2]), (False, names[1:2])):
        app.job.state = {"running": busy_now, "renders": True}
        app.watcher._read(SimpleNamespace(stdout=[], wait=lambda: 1),
                          {"streamer": "x", "running": True, "stopped": True, "renders": True, "log": []})
        assert sorted(p.relative_to(d).as_posix() for p in Path(d).rglob("*.*") if p.is_file()) == left
    app.ROOT, app.job.state = root, busy

# посилання на канал відкриває ефір, решта посилань - звичайна нарізка; під час ефіру можна збирати
started = []
app.known, app.raw_profile = lambda name: name, lambda name: Profile(channel="kick.com/own" if name == "a" else "")
app.job.start, app.watcher.start = (lambda *a: started.append(("job", *a))), (lambda *a: started.append(("watch", *a)))
app.run({"streamer": "a", "action": "url", "url": "https://www.twitch.tv/nick", "auto": 3})
app.run({"streamer": "a", "action": "url", "url": "https://www.twitch.tv/videos/1"})
app.run({"streamer": "a", "action": "watch", "url": ""})
assert [(s[0], s[3][0]) for s in started] == [("watch", "--url=https://twitch.tv/nick"), ("job", "--url=https://www.twitch.tv/videos/1"),
                                              ("watch", "--url=https://kick.com/own")] and started[0][3][1:] == ["--voice", "--auto=3"]
assert raises(PipelineError, lambda: app.run({"streamer": "b", "action": "watch", "url": ""}))

# монтаж: вирізані шматки і швидкість зсувають увесь час, вставки стають між шматками
kept = kept_ranges(10, 40, [(5, 12), (20, 25), (24, 26), (50, 60)])
assert kept == [(12, 20), (26, 40)] and out_time(30, kept, 2) == 6 and out_time(22, kept, 1) == 8
assert output_length(10, 40, Montage(cuts=[(20, 25)], speed=2)) == 12.5
said = [{"start": s, "end": s + 1, "text": "x"} for s in (1, 4, 8)]
assert [w["start"] for w in cut_words(said, 0, 10, [(3, 6)], 2)] == [0.5, 2.5]
meme = Insert(file="m.mp4", mode="full", at="end")
assert [p[0] for p in pieces_of([(20, meme, 3, True), (0, meme, 2, False), (5, meme, 1, True)], 20)] == [
    "file", "main", "file", "main", "file"]
assert [p[1:] for p in pieces_of([(5, meme, 1, True)], 20) if p[0] == "main"] == [(0.0, 5), (5, 20)]
cut = filter_graph(size, None, 30, False, kept=[(0, 2), (3, 5)], speed=1.5, look=Look(mirror=True, fade=True), length=2.7)
assert "aselect='between(t,0.000,2.000)+between(t,3.000,5.000)'" in cut and "atempo=1.5" in cut and "hflip" in cut and "afade" in cut
assert "select" not in filter_graph(size, None, 30, False)
assert "Привіт\\Nсвіт" in build_ass([], Profile(), 9, notes=[Note(text="Привіт\nсвіт", start=1, end=3)])
checked = check_edit({"cuts": [[1, 2]], "speed": 1.5, "inserts": [{"file": "a.mp4", "at": "start", "mode": "full"}],
                      "texts": [{"text": "  ", "start": 0, "end": 1}], "look": {"mirror": True}})
assert checked["cuts"] == [[1.0, 2.0]] and checked["speed"] == 1.5 and checked["inserts"][0]["at"] == "start"
assert checked["texts"] == [] and checked["look"]["mirror"] and check_edit({"cuts": []}) == {}
for bad in ({"cuts": [[2, 1]]}, {"speed": 9}, {"inserts": [{"file": "../a.mp4"}]}, {"inserts": [{"file": "a.mp4", "at": float("nan")}]},
            {"texts": [{"text": "x", "start": 2, "end": 1}]}):
    assert raises(ValueError, lambda: check_edit(bad)), bad

# кадр за героєм: одне обличчя, без стрибків на випадкові, а коли довго нікого немає - назад на середину
left, right, blip = (0.2, 0.4, 0.2), (0.8, 0.4, 0.25), (0.6, 0.5, 0.3)
steady = follow_path([[left, right] if n % 2 else [left] for n in range(50)], 1)
assert len(steady) == 50 and all(abs(x - 0.2) < 0.01 for _, x, _ in steady)
assert all(x == 0.2 for _, x, _ in follow_path([[blip] if n == 20 else [left] for n in range(50)], 1))
assert all(x > 0.7 for _, x, _ in follow_path([[left, right]] * 50, 1, "right"))
gap = follow_path([[left]] * 20 + [[]] * 60 + [[right]] * 20, 1)
assert gap[0][1] == 0.2 and gap[50][1] == 0.5 and gap[-1][1] == 0.8
assert all(abs(a[1] - b[1]) < 0.12 for a, b in zip(gap, gap[1:]))
assert follow_path([[], [], []], 1) == [] == follow_path([[(0.5, 0.5, 0.02)]] * 9, 1)
moves = track_commands([(0.0, 0.2, 0.5), (1.0, 0.4, 0.5)], Track(shift=10), 0.5, 0.5, 30).splitlines()
assert len(moves) == 16 and moves[0].startswith("0.0000 crop@track x iw*0.30000-ow*0.600,") and "iw*0.40000" in moves[-1]
led = filter_graph(size, None, 30, False, kept=[(0, 2), (3, 5)], track=Track(zoom=1.5))
assert led.index("sendcmd") < led.index("select=") and "scale=1620:2880" in led and "crop@track=1080:1920" in led
assert check_edit({"track": {"enabled": True, "zoom": 1.3}})["track"] == {"enabled": True, "zoom": 1.3}
assert raises(ValueError, lambda: check_edit({"track": {"zoom": 9}})) and not Profile().track.enabled

# «Зберегти»: папка стримера, старіші версії лишаються, той самий файл не двоїться
with tempfile.TemporaryDirectory() as d:
    config.SETTINGS = Path(d, "settings.json")
    save_json(config.SETTINGS, {"watermark": "мій_нік"})  # спільний водяний знак діє, доки стример не має свого
    config.change_settings(save_dir=str(Path(d, "мої")))
    kept = lambda p: Profile.model_validate(p.model_dump(mode="json", exclude_defaults=True))
    assert Profile().watermark == kept(Profile()).watermark == "мій_нік" and "watermark" not in Profile().model_dump(exclude_defaults=True)
    assert kept(Profile(watermark="")).watermark == "" and kept(Profile(watermark="інший")).watermark == "інший"
    video = Path(d, "стрім  [v123]_07.mp4")
    video.write_bytes(b"one")
    first = config.save_video(video, "nick")
    assert first == Path(d, "мої", "nick", "стрім #7.mp4") and config.save_video(video, "nick") == first
    video.write_bytes(b"two!")
    assert config.save_video(video, "nick").name == "стрім #7 (2).mp4" and first.read_bytes() == b"one"

# заклик мовою кліпу, але лише якщо власник не написав свого
heard = [{"text": "ты"}, {"text": "видел"}]
assert main.call_to_action(Profile(), heard) == "Подписывайся на {name}!" and main.call_to_action(Profile(), [{"text": "їдемо"}]) == Profile().cta
assert main.call_to_action(Profile(cta="Привіт"), heard) == "Привіт" and main.call_to_action(Profile(), []) == Profile().cta

# розклад акаунта: найкраща година дня, не більше денної норми, зайняте пропускаємо
monday = datetime(2026, 12, 21, 12, 30)
one, three = farm.Account(), farm.Account(per_day=3)
assert farm.slots(one, [], monday, 3) == ["2026-12-22T06:00", "2026-12-23T22:00", "2026-12-24T13:00"]  # до 13:00 менше години
assert farm.slots(three, ["2026-12-21T09:15"], monday, 3) == ["2026-12-21T17:00", "2026-12-21T21:00", "2026-12-22T06:00"]
assert farm.slots(farm.Account(times=["19:30"]), ["2026-12-21T19:30"], monday, 1) == ["2026-12-22T19:30"]
assert all(len(set(farm.day_times(three, d))) == 3 for d in range(7))
five = [farm.day_times(farm.Account(per_day=5), d) for d in range(7)]
assert five[3] == ["13:00", "15:00", "17:00", "19:00", "21:00"] and all(len(set(day)) == 5 and "06:00" <= day[0] and day[-1] <= "22:00" for day in five)
for bad in ({"per_day": 6}, {"times": ["25:00"]}, {"times": ["10:00", "12:00"]}, {"tags": list("abcde")}, {"text": "#а #б #в #г #д #е"}):
    assert raises(ValidationError, lambda: farm.Account.model_validate(bad)), bad

# назва: без команд чату; повторна назва стріму замінюється словами з кліпу
said = [{"text": w} for w in "Та ти що, серйозно? Ходімо далі".split()]
assert farm.headline("Їдемо в ліс !tg !donate https://x.y/z", said, set()) == "Їдемо в ліс" and farm.headline("Кліп 2", said, set()) == "Та ти що, серйозно?" and farm.headline("кліп", [], set()) == "кліп"
assert farm.headline("Їдемо в ліс", said, {"Їдемо в ліс"}) == "Та ти що, серйозно?" and farm.headline("сука", [], set()) == mask("сука")
assert raises(PipelineError, lambda: farm.check_text("#1 #2 #3 #4 #5 #6")) and raises(PipelineError, lambda: farm.check_text(" "))

# вибір кліпів: одного стримера двічі поспіль не ставимо, той самий момент удруге не беремо
clip = lambda streamer, views, at, **extra: {"id": f"{streamer}{at}", "streamer": streamer, "view_count": views, "timestamp": at, "duration": 30, **extra}
base_time = monday.timestamp()
pool = [clip("a", 900, base_time), clip("a", 800, base_time + 60), clip("a", 700, base_time - 5000), clip("b", 100, base_time), clip("c", 5000, base_time, duration=5)]
assert [c["view_count"] for c in farm.pick(pool, [], 5, monday)] == [900, 100, 700]
sent = lambda streamer, views, when="2026-12-20T18:00", seconds=40: {"state": "sent", "streamer": streamer, "when": when, "seconds": seconds, "metrics": {"views": views, "averageTimeWatched": 10}}
history = [sent("a", 100)] * 5 + [sent("b", 1000, "2026-12-20T09:00")] * 5
assert farm.weights(history) == {"a": 0.5, "b": 1000 / 550} and farm.pick(pool, history, 1, monday)[0]["streamer"] == "b"
report = farm.report(history)
assert report["views"] == 5500 and report["watched"] == 25 and report["tables"]["Стример"][0] == {"name": "b", "posts": 5, "median": 1000, "views": 5000}
assert any("«b»" in t for t in report["tips"]) and any("25%" in t for t in report["tips"]) and "замало" in farm.report(history[:2])["tips"][0]


class FakeBuffer(BaseHTTPRequestHandler):
    """Buffer, який губить частину файлу, а раз і відповідь на саму публікацію."""
    got, posts, lose_reply, refuse, name = b"", [], False, "", "@one"
    log_message, answer = FakeGoogle.log_message, FakeGoogle.answer

    def do_HEAD(self):
        self.answer(200, **{"Upload-Offset": str(len(FakeBuffer.got))})

    def do_PATCH(self):
        cls, data = FakeBuffer, self.rfile.read(int(self.headers["Content-Length"]))
        assert int(self.headers["Upload-Offset"]) == len(cls.got) and self.headers["Authorization"] == "Bearer test-key-1"
        if not cls.got:
            cls.got += data[:700]
            return self.answer(503)
        cls.got += data
        self.answer(200, {"id": "asset"}) if len(cls.got) == cls.size else self.answer(204)

    def do_POST(self):
        cls, body = FakeBuffer, self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers["Authorization"] != "Bearer test-key-1":
            return self.answer(401, {"errors": [{"message": "no", "extensions": {"code": "UNAUTHENTICATED"}}]})
        if self.path == "/uploads":
            cls.got, cls.size = b"", int(self.headers["Upload-Length"])
            return self.answer(201, Location="/uploads/1")
        body = json.loads(body)
        query, given = body["query"], body["variables"].get("input")
        if "organizations" in query:
            data = {"account": {"organizations": [{"id": "org"}]}}
        elif "channels(" in query:
            same = {"externalLink": None, "isDisconnected": False, "isLocked": False, "isQueuePaused": False}
            data = {"channels": [{"id": "ch1", "name": "one", "displayName": cls.name, "service": "tiktok", **same}, {"id": "ch2", "name": "two", "displayName": None, "service": "tiktok", **same},
                                 {"id": "ig", "name": "ig", "displayName": None, "service": "instagram", **same}, {"id": "ig2", "name": "ig2", "displayName": None, "service": "instagram", **same},
                                 {"id": "tw", "name": "x", "displayName": None, "service": "twitter", **same}]}
        elif "assets(" in query:
            data = {"assets": {"edges": [{"node": {"id": "asset", "status": "ready"}}]}}
        elif "createPost" in query and cls.refuse:
            data = {"createPost": {"__typename": "LimitReachedError", "message": cls.refuse}}
        elif "createPost" in query:
            cls.posts.append({"id": f"p{len(cls.posts)}", "channelId": given["channelId"], "status": "scheduled", "dueAt": given["dueAt"], "externalLink": None, "error": None, "metrics": None, "given": given})
            if cls.lose_reply:
                return self.answer(502)
            data = {"createPost": {"__typename": "PostActionSuccess", "post": {"id": cls.posts[-1]["id"]}}}
        elif "deletePost" in query:
            cls.posts = [p for p in cls.posts if p["id"] != given["id"]]
            data = {"deletePost": {"__typename": "DeletePostSuccess"}}
        else:
            data = {"posts": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "edges": [{"node": p} for p in cls.posts]}}
        self.answer(200, {"data": data})


fake = HTTPServer(("127.0.0.1", 0), FakeBuffer)
threading.Thread(target=fake.serve_forever, daemon=True).start()
buffer_api.API, buffer_api.UPLOADS = f"http://127.0.0.1:{fake.server_port}", f"http://127.0.0.1:{fake.server_port}/uploads"
buffer_api.time = SimpleNamespace(sleep=lambda s: None)
with tempfile.TemporaryDirectory() as d:
    root = Path(d)
    youtube.SECRETS, farm.STORE, farm.ROOT, roster.STORE = root / "secrets", root / "_accounts.json", root, root / "_streamers.json"
    farm.Dirs = lambda streamer, test: Dirs(streamer, test, root)
    farm.load_profile = lambda streamer: (Profile(display_name=streamer), False)
    (root / "profiles").mkdir()
    for nick in ("nick", "other"):
        (root / "profiles" / f"{nick}.yaml").write_text("", "utf-8")
    assert raises(PipelineError, lambda: buffer_api.connect("ключ кирилицею")) and raises(buffer_api.Wait, lambda: buffer_api.connect("wrong-key"))
    assert not buffer_api.connected() and not farm.awake()
    buffer_api.connect(" test-key-1 ")
    farm.refresh()
    assert {k: a["name"] for k, a in farm.load()["accounts"].items()} == {"ch1": "@one", "ch2": "two", "ig": "ig", "ig2": "ig2"}  # X не беремо
    farm.save_account("ch1", {"on": True, "streamers": ["nick"], "tags": ["#Стрім", "твіч"]})
    assert raises(PipelineError, lambda: farm.save_account("ch2", {"streamers": ["nick"]}))  # стример лише на одному акаунті
    assert raises(PipelineError, lambda: farm.save_account("ch2", {"on": True})) and raises(PipelineError, lambda: farm.save_account("ch2", {"streamers": ["../nick"]}))
    assert farm.awake() and farm.hungry(farm.load()) == "ch1" and farm.missing(farm.load(), "ch1", datetime.now()) == 2

    video = Dirs("nick", False, root).ready / "ролик.mp4"
    video.write_bytes(rng.bytes(5000))
    buffer_api.CHUNK = 2000
    new = farm.add("ch1", "nick", "ролик.mp4", "Назва", "twitch.tv/nick", 40)
    assert new["state"] == "ask" and new["text"] == "Назва\n\nСтример: twitch.tv/nick\n\n#nick #стрім #твіч" and farm.to_send(farm.load()) is None
    assert raises(PipelineError, lambda: farm.add("ch2", "nick", "ролик.mp4", "Назва", "x", 40))  # той самий ролик на другий акаунт
    farm.change(new["id"], when="2020-01-01T10:00", state="send")  # згода після часу: беремо найближчий вільний
    entry = lambda: farm.item(farm.load(), new["id"])
    assert entry()["when"] > datetime.now().isoformat() and farm.to_send(farm.load()) == new["id"]
    crowd = farm.load()  # у Buffer немає місця: ролик чекає, поки один із запланованих вийде
    crowd["queue"] += [{"account": "ch1", "state": "planned", "when": "2099-01-01T10:00"} for _ in range(farm.ROOM)]
    assert farm.to_send(crowd) is None
    crowd["queue"][-1]["when"] = "2020-01-01T10:00"
    assert farm.to_send(crowd) == new["id"]

    save_json(video.parent / "ads.json", {"ролик.mp4": "x.mp4"})
    steps = []
    farm.deliver(new["id"], lambda *s: steps.append(s))
    given = FakeBuffer.posts[0]["given"]
    assert FakeBuffer.got == video.read_bytes() and steps[-1] == (5000, 5000) and entry()["state"] == "planned"
    assert given["metadata"] == {"tiktok": {"isBrandedContent": True}} and farm.local(given["dueAt"]) == entry()["when"] and given["assets"] == [{"video": {"id": "asset"}}]
    assert raises(PipelineError, lambda: farm.change(new["id"], text="пізно"))
    farm.take_back(new["id"])
    assert FakeBuffer.posts == [] and entry()["state"] == "ask"

    # відповідь на публікацію загубилася: другого поста не створюємо, а знаходимо перший
    farm.change(new["id"], state="send")
    FakeBuffer.lose_reply = True
    assert raises(buffer_api.Lost, lambda: farm.deliver(new["id"], lambda *_: None)) and entry()["state"] == "creating" and farm.sync_due(farm.load())
    farm.sync()
    assert entry()["state"] == "planned" and entry()["post"] == "p0" and len(FakeBuffer.posts) == 1
    FakeBuffer.posts[0] |= {"status": "sent", "externalLink": "https://www.tiktok.com/x", "metrics": [{"type": "views", "value": 1200}, {"type": "reactions", "value": 90}]}
    farm.sync()
    assert entry()["state"] == "sent" and farm.view()["accounts"][0]["report"]["likes"] == 90 and farm.view()["compare"][0]["median"] == 1200

    # відмова Buffer - помилка саме цього ролика; недійсний ключ ролика не чіпає
    (video.parent / "два.mp4").write_bytes(b"x" * 900)
    two = farm.add("ch1", "nick", "два.mp4", "Два", "twitch.tv/nick", 20, approved=True)
    FakeBuffer.lose_reply, FakeBuffer.refuse = False, "Queue is full"
    farm.deliver(two["id"], lambda *_: None)
    assert farm.item(farm.load(), two["id"])["state"] == "error" and "Queue is full" in farm.item(farm.load(), two["id"])["error"]
    farm.change(two["id"], state="send")
    FakeBuffer.refuse = "Scheduled posts limit reached. You have 10 scheduled posts out of 10 allowed."  # бракує місця - ролик чекає
    assert raises(buffer_api.Wait, lambda: farm.deliver(two["id"], lambda *_: None)) and farm.item(farm.load(), two["id"])["state"] == "send"
    farm.change(two["id"], state="send")
    youtube.write("buffer.json", {"key": "old-key-00", "orgs": ["org"]})
    assert raises(buffer_api.Wait, lambda: farm.deliver(two["id"], lambda *_: None)) and farm.item(farm.load(), two["id"])["state"] == "send"
    farm.change(two["id"], state="no")
    assert farm.to_send(farm.load()) is None and len(farm.view()["queue"]) == 1

    # Instagram і YouTube повторюють за TikTok: схвалений там ролик стає і в їхню чергу, відхилений - ні
    youtube.write("buffer.json", {"key": "test-key-1", "orgs": ["org"]})
    youtube.write("client.json", {"client_id": "i", "client_secret": "s"})
    youtube.write("token.json", {"refresh_token": "r", "channel": "Мій канал"})
    farm.link_youtube()
    farm.save_account("ig", {"on": True, "follow": "ch1", "tags": ["мем"]})
    farm.save_account("youtube", {"on": True, "auto": True, "follow": "ch1"})
    for bad in (("ch2", {"follow": "ch1"}), ("ch1", {"follow": "ig"}), ("ig2", {"follow": "youtube"}), ("ig2", {"streamers": ["nick"]}), ("ig2", {"follow": "ch1"})):
        assert raises(PipelineError, lambda: farm.save_account(*bad)), bad
    assert farm.account(farm.load(), "ch1").streamers == ["nick"] and farm.hungry(farm.load()) == "ch1"
    farm.mirror()
    farm.mirror()
    copies = {i["account"]: i for i in farm.load()["queue"] if i["account"] in ("ig", "youtube")}
    assert len(farm.load()["queue"]) == 4 and {i["file"] for i in copies.values()} == {"ролик.mp4"}
    assert copies["ig"]["state"] == "ask" and copies["ig"]["text"].endswith("#nick #мем") and copies["youtube"]["state"] == "send"
    at = datetime.fromisoformat(copies["ig"]["when"])
    assert at.hour == farm.NETS["instagram"].hours[at.weekday()]
    now_state = lambda net: farm.item(farm.load(), copies[net]["id"])

    # з рекламою ролик іде лише в TikTok, решта отримує версію без неї, а поки її немає - нічого
    shown = lambda: next(i for i in farm.view()["queue"] if i["account"] == "ig")
    assert farm.needs_clean() and farm.version("tiktok", video) == (video, True) and (shown()["ad"], shown()["clean"]) == (False, False)
    farm.change(copies["ig"]["id"], state="send")
    farm.deliver(copies["ig"]["id"], lambda *_: None)
    assert now_state("ig")["state"] == "error" and "реклама" in now_state("ig")["error"]
    clean = video.parent / farm.CLEAN / video.name
    clean.parent.mkdir()
    clean.write_bytes(rng.bytes(4000))
    assert shown()["clean"]
    FakeBuffer.refuse = ""
    farm.change(copies["ig"]["id"], state="send")
    farm.deliver(copies["ig"]["id"], lambda *_: None)
    assert FakeBuffer.got == clean.read_bytes() and now_state("ig")["state"] == "planned" and FakeBuffer.posts[-1]["given"]["metadata"] == {"instagram": {"type": "reel", "shouldShareToFeed": True}}

    # на YouTube - напряму, а далі звідти ж стан і лічильники
    FakeGoogle.got, FakeGoogle.calls = b"", []
    assert farm.deliver(copies["youtube"]["id"], lambda *_: None)["id"] == "abc" and FakeGoogle.got == clean.read_bytes()
    assert FakeGoogle.meta == youtube.describe(copies["youtube"]["text"], "public", FakeGoogle.meta["status"]["publishAt"]) and FakeGoogle.meta["status"]["privacyStatus"] == "private"
    assert now_state("youtube")["state"] == "planned" and farm.local(FakeGoogle.meta["status"]["publishAt"]) == now_state("youtube")["when"]
    assert raises(PipelineError, lambda: farm.take_back(copies["youtube"]["id"]))
    FakeGoogle.videos = [{"id": "abc", "status": {"privacyStatus": "private", "uploadStatus": "processed", "publishAt": "2030-01-01T10:00:00Z"}, "statistics": {}}]
    farm.sync()
    assert now_state("youtube")["state"] == "planned" and now_state("youtube")["when"].startswith("2030-01-01") and now_state("ig")["state"] == "planned"
    FakeGoogle.videos = [{"id": "abc", "status": {"privacyStatus": "public", "uploadStatus": "processed"}, "statistics": {"viewCount": "50", "likeCount": "5"}}]
    with farm.changing() as data:
        farm.item(data, copies["youtube"]["id"])["when"] = datetime.now().isoformat(timespec="minutes")
    farm.sync()
    seen = next(a for a in farm.view()["accounts"] if a["id"] == "youtube")["report"]
    assert now_state("youtube")["state"] == "sent" and (seen["views"], seen["likes"], seen["shares"]) == (50, 5, None)

    # збій YouTube не зупиняє Buffer
    (video.parent / "три.mp4").write_bytes(b"x" * 900)
    three = {key: farm.add(key, "nick", "три.mp4", "Три", "twitch.tv/nick", 20, approved=True, when=f"2030-01-0{n}T10:00")["id"] for n, key in enumerate(("youtube", "ch1"), 1)}
    assert farm.to_send(farm.load()) == three["youtube"]
    crowd = farm.load()  # напряму на YouTube місце не обмежене
    crowd["queue"] += [{"account": "youtube", "state": "planned", "when": "2099-01-01T10:00"}] * farm.ROOM
    assert farm.to_send(crowd) == three["youtube"]
    with farm.patient("youtube"):
        raise youtube.explain(403, b'{"error": {"message": "x", "errors": [{"reason": "quotaExceeded"}]}}')
    assert farm.to_send(farm.load()) == three["ch1"] and "ліміт" in farm.troubles() and farm.resting["youtube"][0] > datetime.now() + timedelta(hours=2)
    farm.resting.clear()
    youtube.forget()
    assert farm.to_send(farm.load()) == three["ch1"] and any(a["problem"] for a in farm.view()["accounts"] if a["id"] == "youtube")

    # вимоги YouTube: до 3 хвилин, назва до 100 символів без < і >; завантажене вручну вдруге не беремо
    assert raises(PipelineError, lambda: farm.add("youtube", "nick", "довгий.mp4", "x", "x", 200))
    save_json(video.parent / "posts.json", {"youtube": {"вручну.mp4": {"id": "z"}}})
    assert raises(PipelineError, lambda: farm.add("youtube", "nick", "вручну.mp4", "x", "x", 20))
    assert farm.caption(farm.Account(), "nick", "twitch.tv/nick", "я <3 " * 40, "youtube").split("\n")[0] == ("я 3 " * 40)[:100]
    assert raises(PipelineError, lambda: farm.check_text("я" * 101, "youtube")) and farm.check_text("я" * 101)

    # хештег теми - за категорією стримера: чужу тему замінює, а власний набір з чотирьох не викидає
    tagged = lambda *tags: farm.caption(farm.Account(tags=list(tags)), "nick", "twitch.tv/nick", "Назва").split("\n")[-1]
    assert tagged("kick", "irl") == "#nick #kick #irl"
    roster.set_category("nick", "Dota 2")
    assert tagged("kick", "irl", "ua") == "#nick #kick #dota2 #ua" and tagged("мем") == "#nick #мем #dota2" and tagged(*"абвг") == "#nick #а #б #в #г"

    # на цей день у Buffer місця немає: ролик сам переїжджає на наступний вільний день, а ліміт запам'ятовується
    farm.save_account("ch2", {"on": True, "auto": True, "streamers": ["other"], "per_day": 2, "times": ["12:00", "18:00"]})
    folder = Dirs("other", False, root).ready
    for name in ("а.mp4", "б.mp4"):
        (folder / name).write_bytes(b"x" * 900)
    first, second = (farm.add("ch2", "other", name, name, "twitch.tv/other", 20, when=f"2031-05-05T{hour}:00")["id"] for name, hour in (("а.mp4", 12), ("б.mp4", 18)))
    state = lambda wanted: farm.item(farm.load(), wanted)
    farm.deliver(first, lambda *_: None)
    FakeBuffer.refuse = "You have already scheduled the maximum number of posts YouTube allows in a day (1). Please consider scheduling this post for another day."
    farm.deliver(second, lambda *_: None)
    assert state(first)["state"] == "planned" and (state(second)["state"], state(second)["when"]) == ("send", "2031-05-06T12:00")
    plan = next(a for a in farm.view()["accounts"] if a["id"] == "ch2")["plan"]
    assert farm.load()["accounts"]["ch2"]["daily"] == 1 and set(map(tuple, plan.values())) == {("12:00",)} and str(datetime.now().date()) in plan
    for _ in range(farm.MOVES):
        farm.deliver(second, lambda *_: None)
    assert state(second)["state"] == "error"  # без кінця не переставляємо
    FakeBuffer.refuse = ""
    # ролик, який не вийшов, місця не тримає, а два ролики на ту саму хвилину не стають
    with farm.changing() as data:
        farm.item(data, second)["when"] = state(first)["when"]
    assert farm.next_slot(farm.load(), "ch2", datetime(2031, 5, 5), first) == "2031-05-05T12:00"
    farm.change(second, state="send")
    assert state(second)["state"] == "send" and state(second)["when"] != state(first)["when"]
    # «Повторити» після відмови не повертає ролик на зайнятий день, а день, який вибрав власник, лишає
    def refused():
        with farm.changing() as data:
            data["accounts"]["ch2"].pop("daily", None)
            farm.item(data, second).update(state="error", error="maximum number of posts YouTube allows in a day (1)", when="2031-05-05T18:00")
    refused(), farm.change(second, state="send")
    assert farm.load()["accounts"]["ch2"]["daily"] == 1 and state(second)["when"][:10] != "2031-05-05"
    refused(), farm.change(second, when="2031-05-07T18:00", state="send")
    assert state(second)["when"] == "2031-05-07T18:00"
    farm.refresh()
    assert "daily" not in farm.load()["accounts"]["ch2"]

    # «Надсилати мені в Telegram»: ролик приходить власнику у свій час, а в Buffer не потрапляє
    letters, posts, fault = [], len(FakeBuffer.posts), []
    def telegram(token, method, video, **fields):
        if fault:
            raise fault[0]
        letters.append((token, video.name, fields["caption"]))
    kept, phone.OLD, phone.read, phone.api, phone.time = (phone.OLD, phone.read, phone.api, phone.time), root / "bot.json", lambda _: {}, telegram, SimpleNamespace(sleep=lambda _: None)
    save_json(root / "bot.json", {"telegram_token": "k", "telegram_chat_id": 1})
    farm.change(second, state="no")
    farm.save_account("ch2", {"on": True, "auto": True, "telegram": True, "streamers": ["other"], "text": "", "tags": ["kick"]})
    (folder / "в.mp4").write_bytes(b"x" * 900)
    mine = farm.add("ch2", "other", "в.mp4", "Я <3", "twitch.tv/other", 20, when="2031-06-01T10:00")["id"]
    hand = lambda: farm.to_send({**farm.load(), "queue": [state(mine)]})
    assert hand() is None  # ще не час
    with farm.changing() as data:
        farm.item(data, mine)["when"] = "2020-01-01T10:00"
    assert hand() == mine
    fault[:] = [config.Wait("Немає зв'язку з Telegram")]
    assert raises(buffer_api.Wait, lambda: farm.deliver(mine, lambda *_: None)) and state(mine)["state"] == "send"
    fault[:] = [PipelineError("Telegram відмовив: bot was blocked by the user")]
    farm.deliver(mine, lambda *_: None)
    assert state(mine)["state"] == "error" and "blocked" in state(mine)["error"]
    fault.clear(), farm.change(mine, state="send")
    farm.deliver(mine, lambda *_: None)
    farm.sync()
    assert state(mine)["state"] == "sent" and "post" not in state(mine) and len(FakeBuffer.posts) == posts and farm.view()["telegram"]
    assert letters == [("k", "в.mp4", letters[0][2])] and "<b>Я &lt;3</b>" in letters[0][2] and "<code>#other #kick</code>" in letters[0][2]
    save_json(root / "telegram-other.json", {"telegram_token": "own", "telegram_chat_id": 1})  # окремий бот стримера
    farm.to_telegram(state(mine), folder / "в.mp4", False)
    farm.to_telegram({**state(mine), "streamer": "third"}, folder / "в.mp4", False)
    assert [x[0] for x in letters] == ["k", "own", "k"]
    phone.OLD, phone.read, phone.api, phone.time = kept

# категорія стримера: Dota, CS та IRL переважують розмови, казино нічого не каже
assert roster.guess(["Just Chatting"] * 6 + ["Dota 2"] * 3) == "Dota 2" and roster.guess(["Just Chatting"] * 9 + ["Dota 2"]) == "Розмови"
assert roster.guess(["ELDEN RING", None]) == "Ігри" and roster.guess(["Slots & Casino"]) == roster.guess([]) == ""
with tempfile.TemporaryDirectory() as d:
    roster.STORE, roster.FACES = Path(d, "_streamers.json"), Path(d, "_faces")
    asked = []

    def fake_site(site, games):
        def ask(nicks, new):
            asked.append((site, nicks, new))
            return {f"{site}/{n}": {"picture": "", "live": {"game": "Dota 2", "viewers": 5, "since": ""} if n == "a" else None, "last": None, "games": games} for n in nicks}
        return ask

    def look():
        roster.busy.acquire()
        roster.look(["twitch.tv/a", "twitch.tv/b", "kick.com/c"], fake_site("twitch.tv", ["Dota 2"]), lambda nicks, new: {}["Kick змінив відповідь"])

    look()
    assert roster.load()["people"] == {"twitch.tv/a": {"category": "Dota 2"}, "twitch.tv/b": {"category": "Dota 2"}} and asked == [("twitch.tv", ["a", "b"], {"a", "b", "c"})]
    roster.set_category("twitch.tv/B", "  Мої   друзі ")
    look()  # вибір власника не перебиваємо
    assert roster.about("twitch.tv/b", roster.load())["category"] == "Мої друзі" and roster.categories()[-1] == "Мої друзі"
    assert roster.about("twitch.tv/a", roster.load())["live"]["viewers"] == 5 and not roster.busy.locked()
    assert raises(PipelineError, lambda: roster.set_category("twitch.tv/a", " ")) and raises(FileNotFoundError, lambda: roster.face("../_accounts.json"))
    assert roster.save_face("https://evil.example/x.png", "старе") == "старе"

# обкладинку того самого кліпу одночасно просять кілька списків: усі отримують картинку, зайвих файлів не лишається
with tempfile.TemporaryDirectory() as d:
    clip, thumbs, app.THUMBS = Path(d, "clip.mp4"), app.THUMBS, Path(d, "_thumbs")
    app.subprocess.run([*app.FFMPEG, "-f", "lavfi", "-i", "testsrc=s=90x160:d=2", clip], check=True)
    with ThreadPoolExecutor(4) as pool:
        assert len(set(pool.map(app.thumb, [clip] * 4))) == 1
    assert [p.suffix for p in app.THUMBS.iterdir()] == [".jpg"]
    app.THUMBS = thumbs

# повний вихід: зайнятий Вжик не закривається, вільний закривається одразу
for running in (True, False):
    app.job.state = {**app.job.state, "running": running}
    assert raises(app.Conflict, lambda: app.quit_app({})) == running
assert app.leaving.wait(3)

# автопілот чекає лише на чужий ефір: власна збірка Вжика теж кодує відео, але йому не заважає
def tasks(*names):
    return lambda command: "\n".join(f'"{name}","{pid}","Console","1","10 K"' for pid, name in enumerate(names, 100))


for names, encoding, waits in ((["obs64.exe", "ffmpeg.exe"], {101}, False), (["obs64.exe", "ffmpeg.exe"], {100, 101}, True), (["obs64.exe"], None, True),
                               (["ffmpeg.exe"], None, False), (["Dota2.exe"], set(), True), ([], None, False)):
    app.quiet, app.encoders = tasks(*names), lambda: encoding
    assert bool(app.playing()) == waits, (names, encoding)
# слово «кліп» в ефірі: беремо те, що було перед ним; повтор команди - той самий момент, а похожі слова не рахуються
def spoken(*pairs):
    return [{"start": t, "end": t + 0.4, "text": text} for t, text in pairs]


assert called(spoken((50, "Клип!"), (52.5, "клип-клип,"), (90, "кліпи"), (120, "кліп"), (128, "Clip."), (300, "клип")), 15, 300) == [(20, 55, 50), (90, 131, 120)]
assert called(spoken((8, "кліп"), (30, "кліп")), 0, 60) == [(0, 11, 8), (11, 33, 30)]
one, two = (live.Part.calls_in(span) for span in ((0, 320), (20, 320)))  # порції перекриваються на 75 с: кожна мить належить одній
assert one == (0, 335) and two == (35, 335) and 375 - 335 == 75 - 35

# мови: перекладено кожну фразу вікна і кожне повідомлення, а код після перекладу лишається кодом
page_text = Path("studio.html").read_text("utf-8")
bare = re.sub(r"/\*.*?\*/|(?<![:\"\w])//[^\n]*", "", page_text, flags=re.S)
own = {"&#1059;країнська", "Русский"}
assert not {m[0].strip() for m in lingo.CHUNK.finditer(bare) if m[0][0] != "\\"} - set(lingo.table("en")) - own
for lang in ("ru", "en"):
    assert not [v for v in lingo.table(lang).values() if not v or re.search(r"[\"`<\\]|\$\{", v) and "знаки" not in v and "accept" not in v]
    assert not re.search("[іїєґІЇЄҐ]", re.sub("|".join(own), "", lingo.translated(bare, lang)))
assert not re.search("[А-яіїєґ]", re.sub("|".join(own), "", lingo.translated(bare, "en")).replace("Щy", ""))
missing = set()
for file in Path().glob("*.py"):
    for node in ast.walk(ast.parse(file.read_text("utf-8"))) if file.name != "test_pipeline.py" else ():
        if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) in ("PipelineError", "Conflict", "Wait", "log", "important", "progress", "add_task", "track", "say") and node.args:
            for part in ast.walk(node.args[0]):
                if isinstance(part, ast.JoinedStr):
                    text = "".join(v.value if isinstance(v, ast.Constant) else "7" for v in part.values)
                elif isinstance(part, ast.Constant) and part is node.args[0]:
                    text = str(part.value)
                else:
                    continue
                text = re.sub(r"\[/?(bold|dim|red|green|yellow)?\]", "", text).strip()
                if re.search("[А-яіїєґ]", lingo.say(text, "en")):
                    missing.add(text)
assert missing == {"7: кадр за героєм не ввімкнено,", ", реклама з 7 с"}, missing  # уривки, які в словнику є цілими реченнями
assert not re.search("[іїє]", lingo.say("✓ а.mp4: 9 с відео за 3 с, реклама з 4 с", "ru") + lingo.say("а: кадр за героєм не ввімкнено, бо облич не знайдено", "ru"))
assert lingo.say("Не вдалося відкрити х.mp4: Файл не знайдено", "en") == "Could not open х.mp4: File not found"
assert lingo.say("Моя назва", "ru") == "Моя назва" and lingo.say("Кліп", "uk") == "Кліп"

# вигляд вікна: межі повзунків, чуже замість фото не береться, прибране фото зникає
with tempfile.TemporaryDirectory() as d:
    config.SETTINGS, app.PHOTO, kept = Path(d, "_settings.json"), Path(d, "_background.jpg"), (config.SETTINGS, app.PHOTO)
    config.change_settings(save_dir="D:/x")
    assert app.save_look({"clear": 500, "lang": "ru", "voice": False}) | {"photo": 0} == {"licence": keys.state(), "bot": phone.view(), "lang": "ru", "voice": False, "photo": 0, "clear": 85, "blur": 18, "dim": 50}
    assert config.settings()["save_dir"] == "D:/x" and app.save_look({"lang": "xx"})["lang"] == "ru"
    assert raises(PipelineError, lambda: app.save_look({"photo": base64.b64encode(b"<svg>").decode()})) and not app.PHOTO.exists()
    assert app.save_look({"photo": base64.b64encode(b"\xff\xd8\xff1").decode()})["photo"] and b'lang="ru" data-look="{&quot;lang' in app.page()
    assert not app.save_look({"photo": None})["photo"] and not app.PHOTO.exists()
    config.SETTINGS, app.PHOTO = kept

# ключ: справжній відкриває все, підроблений і чужий - ні, без ключа три різні ролики
def signed(data, n, d):
    return "VZHYK-" + ".".join(base64.urlsafe_b64encode(b).decode().rstrip("=") for b in (data, pow(keys.padded(data, n), d, n).to_bytes((n.bit_length() + 7) // 8)))


with tempfile.TemporaryDirectory() as d:
    p, q = 2 ** 521 - 1, 2 ** 607 - 1  # прості числа Мерсенна: пара ключів лише для перевірки
    kept, config.SETTINGS, keys.TRIAL, keys.N = (config.SETTINGS, keys.TRIAL, keys.N), Path(d, "_settings.json"), Path(d, "_trial.json"), p * q
    private = pow(keys.E, -1, (p - 1) * (q - 1))
    good = signed(json.dumps({"n": 7, "who": "@нік"}).encode(), keys.N, private)
    assert keys.read(good[:40] + "\n " + good[40:])["n"] == 7
    body, sign = good.split(".")
    assert not any(keys.read(k) for k in ("", "VZHYK-", "a.b", "щось", body, good[:-9], f"{body}A.{sign}", signed(b'{"n": 7}', 3 * q, 5)))
    for name in ("a/1", "a/1", "a/2", "b/1", "a/1"):
        assert keys.allowed(name)
        keys.used(name)
    assert not keys.allowed("b/2") and keys.allowed("a/2") and keys.state()["left"] == 0
    dirs, camera, main.render.choose_webcam = Dirs("b", False, Path(d)), main.render.choose_webcam, lambda *_: None
    (dirs.candidates / "2").touch()
    save_json(dirs.manifest, {"s": {"source": "s", "clips": [{"file": "2"}]}})
    assert main.render_all(dirs, Profile(), False) == 1 and not list(dirs.ready.iterdir())  # збірка справді зупиняється
    main.render.choose_webcam = camera
    assert raises(PipelineError, lambda: app.save_look({"key": body})) and app.save_look({"key": f" {good}\n"})["licence"]["who"] == "@нік"
    assert keys.allowed("b/2")
    config.SETTINGS, keys.TRIAL, keys.N = kept

spoken_by_bot = {m[2] for m in re.finditer(r"""say\((["'])(.+?)\1\)""", Path("phone.py").read_text("utf-8"))} | {*phone.PERIODS.values(), *phone.SUBTITLES.values(), "Як у стримера", "Стримери"}
assert len(spoken_by_bot) > 30 and not spoken_by_bot - set(lingo.table("ru"))

# ефір для телефона: рівно стільки роликів, скільки просили. Сказане «кліп» - першим, невдала збірка не рахується
with tempfile.TemporaryDirectory() as d:
    class Cast:
        channel, __enter__, __exit__ = "kick.com/a", lambda self: self, lambda *_: None
        def __init__(self, *_): self.left = [SimpleNamespace(start=300 * n, span=(0, 300), calls=(0, 300), path=Path(d, "x")) for n in range(9)]
        def next(self, _): return self.left.pop(0) if self.left else None
    made, portion = [], []
    def cut(part, *_):
        n = len(portion)
        portion.append(n)
        return [{"id": f"{n}{k}", "file": f"{n}{k}", "start": 0, "end": 9, "peak": 5, "score": score, "reasons": []} | ({"asked": True} if k == "c" else {}) for k, score in (("a", 50), ("b", 90), ("c", 10))], np.ones(300)
    kept = main.broadcast.Broadcast, main.highlights.find_and_cut, main.render_all
    main.broadcast.Broadcast, main.highlights.find_and_cut = Cast, cut
    main.render_all = lambda *_, only: made.append(sorted(only)) or len(made) == 1  # перша збірка: один ролик не вийшов
    watching = lambda auto, exact: main.watch("u", {"id": "a"}, Dirs("a", False, Path(d)), Profile(), False, auto, exact=exact)
    assert watching(4, True) == 1 and made == [["0a", "0b", "0c"], ["1b", "1c"]] and len(portion) == 2
    made.clear(), portion.clear()
    assert watching(1, True) == 1 and made == [["0c"], ["1c"]]
    made.clear(), portion.clear()
    watching(1, False)
    assert len(portion) == 9 and made[0] == ["0b", "0c"] and all(f"{n}c" in only for n, only in enumerate(made))  # у вікні все як було: до кінця ефіру
    main.broadcast.Broadcast, main.highlights.find_and_cut, main.render_all = kept

# замовлення з телефона доходить до main.py; з вікна команда така, як і була
kept, app.known, launched = (app.job.start, app.known), str, []
app.job.start = lambda action, streamer, args, target: launched.append(args)
app.run({"streamer": "a", "action": "clips", "period": "24h", "auto": 3, "exact": True, "language": "ru"}), app.run({"streamer": "a", "action": "clips", "period": "24h", "auto": 3})
app.run({"streamer": "a", "action": "clips", "period": "24h", "auto": 3, "exact": True, "language": "-"})
assert launched[0][:2] == ["--clips=24h", "--auto=3"] and launched[0][-2:] == ["--exact", "--language=ru"]
assert not {"--exact", "--language=ru"} & set(launched[1]) and launched[2][-1] == "--exact"  # «як у стримера»: мову лишаємо з профілю
app.job.start, app.known = kept

# бот Telegram: лише з ключем, лише для того, хто назвав код; ролики йдуть один раз, а стара кнопка нову роботу не зупиняє
with tempfile.TemporaryDirectory() as d:
    store, said, refuse, started, licensed = {}, [], [], [], [False]
    def telegram(method, url, data, headers):
        name = url.rpartition("/")[2]
        if refuse:
            raise refuse.pop()
        if name == "sendVideo":
            assert headers["Content-Type"].startswith("multipart") and b"FILM" in data
            said.append("ролик")
        elif name in ("sendMessage", "editMessageText"):
            said.append(json.loads(data))
        return 200, {}, json.dumps({"ok": True, "result": {"username": "my_bot"} if name == "getMe" else {}}).encode()
    parts = ("OLD", "read", "write", "call", "Dirs", "probe", "keys", "settings", "time", "open_page")
    kept = [getattr(phone, name) for name in parts]
    phone.OLD, phone.read, phone.write, phone.call = Path(d, "none"), lambda f: store.get(f, {}), store.__setitem__, telegram
    phone.Dirs, phone.probe, phone.settings = lambda s, t: Dirs(s, t, Path(d)), lambda p: {"duration": 9}, lambda: {}
    phone.keys, phone.time = SimpleNamespace(owned=lambda: licensed[0]), SimpleNamespace(time=time.time, sleep=lambda _: None)
    phone.open_page = lambda link: ({"extractor_key": "TwitchVod", "uploader_id": "avice"}, "")
    letter = lambda who, text, kind="private": {"from": {"id": who}, "chat": {"id": who, "type": kind}, "text": text}
    token = "123456:" + "a" * 35
    assert raises(PipelineError, lambda: phone.connect(token)) and not phone.pairing  # без ключа
    licensed[0] = True
    assert raises(PipelineError, lambda: phone.connect("123")) and not phone.pairing
    phone.connect(f"Use this token: {token} Keep it")
    code = phone.view()["pair"]["code"]
    phone.pair(letter(5, "/start")), phone.pair(letter(-9, code, "group"))
    assert not phone.connected() and token not in json.dumps(phone.view())
    phone.pair(letter(7, f"/start {code}"))
    own = phone.account()
    assert own == {"token": token, "name": "my_bot", "chat": 7} and phone.active() and not phone.pairing and len(said) == 1
    phone.connect(token)
    for _ in range(phone.TRIES):
        phone.pair(letter(5, "00"))
    assert not phone.pairing and phone.account()["chat"] == 7  # код не вгадати перебором

    job = SimpleNamespace(state={"id": 1, "running": False}, stop=lambda: started.append("stop"))
    def run(body):
        started.append(body)
        job.state = {"id": 2, "running": True, "stopped": False, "renders": True, "action": "url", "streamer": "avice", "progress": None,
                     "log": [{"text": "Нових кліпів для збірки немає", "level": "warn"}], "started": time.time() - 5}
        phone.jobs.append(job.state)
    desk = SimpleNamespace(run=run, job=job, watcher=SimpleNamespace(state={"id": 0, "running": False}), streamers=lambda: ["avice", "b"], Conflict=app.Conflict,
                           known=str, raw_profile=lambda name: Profile(channel=f"kick.com/{name}", language="ru"), add_streamer=lambda _: None, save_look=lambda new: started.append(new),
                           people=lambda: [{"name": "a", "channel": "twitch.tv/a", "live": None}, {"name": "b", "channel": "kick.com/b", "live": {"game": ""}}, {"name": "без каналу", "channel": "", "live": None}])
    push = lambda who, data, text="": phone.handle(own, desk, {"callback_query": {"id": "1", "from": {"id": who}, "data": data, "message": {"chat": {"id": 7}, "message_id": 4, "text": text}}})
    keys_of = lambda: {b["text"]: b["callback_data"] for row in said[-1]["reply_markup"]["inline_keyboard"] for b in row}
    tap = lambda title: push(7, keys_of()[title], said[-1]["text"])  # натиснути кнопку останнього повідомлення
    said.clear()
    phone.handle(own, desk, {"message": letter(5, "https://twitch.tv/videos/1")}), push(5, "go:url:5:7d:", "https://twitch.tv/videos/1")
    assert not said and not started  # чужий
    phone.handle(own, desk, {"message": letter(7, "глянь https://twitch.tv/videos/1")})
    assert said[-1]["text"].startswith("https://twitch.tv/videos/1\n") and not started
    tap(phone.say("Мова субтитрів").join(["💬 ", ""])), tap(phone.say("Російська")), tap("10"), tap("▶️ " + phone.say("Почати"))
    assert started == [{"streamer": "avice", "action": "url", "url": "https://twitch.tv/videos/1", "period": "7d", "language": "ru", "auto": 10, "exact": True}] and phone.asked == [job.state]
    # меню: стример, джерело, кількість. Мова - з профілю стримера, повідомлення одне й те саме
    phone.handle(own, desk, {"message": letter(7, "/start")}), tap("🎬 " + phone.say("Зробити ролики"))
    assert list(keys_of())[:2] == ["🔴 b", "a"] and said[-1]["message_id"] == 4
    tap("🔴 b")
    assert said[-1]["text"].startswith("b\nhttps://kick.com/b\n") and "✓ 5" in keys_of() and "Kick" in said[-1]["text"] and keys_of()["▶️ " + phone.say("Почати")] == "go:clips:5:7d:ru"
    tap(phone.say("За добу")), tap("3")
    assert keys_of()["▶️ " + phone.say("Почати")] == "go:clips:3:24h:ru"
    tap(phone.say("Прямий ефір")), tap(phone.say("До кінця ефіру"))
    assert keys_of()["▶️ " + phone.say("Почати")] == "go:watch:0:24h:ru" and phone.say("За добу") not in keys_of()
    endless, texts = keys_of()["▶️ " + phone.say("Почати")], said[-1]["text"]
    tap(phone.say("Готові кліпи") + " Kick")
    assert keys_of()["▶️ " + phone.say("Почати")] == "go:clips:5:24h:ru"  # «до кінця ефіру» для кліпів не буває
    push(7, endless, texts)
    assert started[-1] == {"streamer": "b", "action": "watch", "url": "https://kick.com/b", "period": "24h", "language": "ru", "auto": phone.BEST, "exact": False}
    assert max(len(data.encode()) for data in keys_of().values()) <= 64
    phone.handle(own, desk, {"message": letter(7, "/lang")}), tap("English") if "English" in keys_of() else tap("✓ English")
    assert started.pop() == {"lang": "en"} and token not in phone.names
    phone.asked[:], phone.jobs[:], job.state["id"], job.state["streamer"] = [job.state], [job.state], 2, "avice"
    push(7, "stop:job:1")
    assert "stop" not in started
    push(7, "stop:job:2")
    assert started[-1] == "stop"
    # без зв'язку ролик лишається в черзі, потім іде рівно один раз; чорновий файл і старий ролик не йдуть
    folder = Dirs("avice", False, Path(d)).ready
    for name in ("новий.mp4", "x.part.mp4", "старий.mp4"):
        (folder / name).write_bytes(b"FILM")
    app.os.utime(folder / "старий.mp4", (1, 1))
    said.clear(), refuse.extend([OSError()] * 3)
    assert raises(config.Wait, phone.step) and not said
    phone.step(), phone.step()
    assert said == ["ролик"] and phone.jobs and config.title_of(Path("a [v12]_01.mp4")) == "a #1"
    job.state |= {"running": False, "ended": time.time() + 1}
    phone.step(), phone.step()
    assert len(said) == 2 and said[1]["text"] == f"avice\n{phone.say('Готово')}. {phone.say('Роликів')}: 1\n{phone.say('Нових кліпів для збірки немає')}" and not phone.jobs and not phone.asked
    assert phone.report({"stopped": False, "log": [{"text": "Канал зараз не в ефірі", "level": "error"}]}) == f"{phone.say('Роликів')}: 0\n{phone.say('Канал зараз не в ефірі')}"
    # зібране у вікні: з вимкненим перемикачем не йде, а ролики автопілота йдуть за його розкладом
    (folder / "ще.mp4").write_bytes(b"FILM")
    phone.settings = lambda: {"bot_all": False}
    assert not phone.ready(job.state, False) and phone.ready(job.state, True) and not phone.ready(job.state | {"action": "farm"}, True)
    licensed[0] = False
    phone.jobs.append(job.state), phone.step()
    assert len(said) == 2 and not phone.jobs
    phone.forget()
    assert not phone.connected()
    for name, value in zip(parts, kept):
        setattr(phone, name, value)

print("OK")
