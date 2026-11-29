#!/usr/bin/env python3
"""
Auto-klipotājs: Twitch / Kick / YouTube.
Ieraksta straumes rolling bufferī, klausās čatu, un kad čata aktivitāte
pēkšņi uzaug - izgriež klipu un nosūta uz Telegram.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path

import requests
import websockets
import yaml

BASE = Path(__file__).parent
BUFFER = BASE / "buffer"
CLIPS = BASE / "clips"
BUFFER.mkdir(exist_ok=True)
CLIPS.mkdir(exist_ok=True)

_ap = argparse.ArgumentParser(description="Auto-klipotājs")
_ap.add_argument("--config", default=str(BASE / "config.yaml"), help="konfigurācijas fails")
_ap.add_argument("--test", nargs="+", metavar="PLATFORMA:VARDS",
                 help="testa režīms: ieraksta un uzreiz nosūta klipu, piem. --test twitch:kaicenat")
_ap.add_argument("--cam-preview", nargs="+", metavar="PLATFORMA:VARDS",
                 help="nosūta uz Telegram kadru ar iezīmētu kameras apgabalu, piem. --cam-preview twitch:xqc vai --cam-preview all")
_ap.add_argument("--reedit", nargs="+", metavar="KLIPS",
                 help="pārrenderē esošu klipu ar pašreizējo konfigurāciju un nosūta uz Telegram, piem. --reedit clips/twitch_x_123_raw.ts")
ARGS, _ = _ap.parse_known_args()
CFG = yaml.safe_load(Path(ARGS.config).read_text(encoding="utf-8"))
DET = CFG["detection"]
CLIP = CFG["clip"]
_RENDER_SEM = threading.Semaphore(max(1, int(CLIP.get("max_concurrent_renders", 2))))
QUALITY = CFG.get("quality", "1080p60,1080p,720p60,720p,best")
STOP = threading.Event()
PROCS = []
SL = [sys.executable, "-m", "streamlink"]
YTDLP = [sys.executable, "-m", "yt_dlp"]
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36"


def _resolve_token(v) -> str:
    """Pieļauj "${TELEGRAM_TOKEN}" veida atsauci uz vides mainīgo."""
    v = str(v or "").strip()
    if v.startswith("${") and v.endswith("}"):
        return os.environ.get(v[2:-1], "")
    return v


_TG_TOKEN = _resolve_token(CFG.get("telegram", {}).get("bot_token", "")) or os.environ.get("TELEGRAM_TOKEN", "")


def tg_upload(path: Path, data: dict, kind: str, label: str) -> bool:
    """Nosūta failu uz Telegram; pārbauda atbildes saturu un mēģina vēlreiz uz 429/5xx."""
    endpoint = "sendVideo" if kind == "video" else "sendPhoto"
    for attempt in (1, 2):
        try:
            with open(path, "rb") as fh:
                resp = requests.post(
                    f"https://api.telegram.org/bot{_TG_TOKEN}/{endpoint}",
                    data=data, files={kind: fh}, timeout=300,
                )
            try:
                body = resp.json()
            except Exception:
                body = {}
            if resp.ok and body.get("ok"):
                log(f"{label}: nosūtīts ({resp.status_code})")
                return True
            desc = body.get("description") or resp.text[:200]
            log(f"{label}: Telegram atbilde {resp.status_code}: {desc}")
            if attempt == 1 and (resp.status_code == 429 or resp.status_code >= 500):
                wait = int(body.get("parameters", {}).get("retry_after", 5)) if resp.status_code == 429 else 5
                time.sleep(wait + 1)
                continue
            return False
        except Exception as e:
            log(f"{label}: Telegram kļūda: {e}")
            if attempt == 1:
                time.sleep(5)
                continue
            return False
    return False


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


# ---------------------------------------------------------------- straumētāji
@dataclass
class Streamer:
    platform: str
    name: str
    chatroom_id: str = ""
    # pēc izvēles: individuāli sliekšņi šim straumētājam (aizstāj detection vērtības)
    min_messages: int = 0
    multiplier: float = 0.0
    min_baseline_rate: float = 0.0
    clip_min_messages: int = 0      # pēc izvēles: atslēgvārdu sliekšņi šim straumētājam
    iwh_min_messages: int = 0
    pre_seconds: float = 0.0        # pēc izvēles: individuāls klipa garums šim straumētājam
    post_seconds: float = 0.0
    max_post_seconds: float = 0.0
    smart_trim: bool | None = None
    hype_min_messages: int = 0
    glitch_min_messages: int = 0
    cam: list = None  # [x, y, platums, augstums] kā kadra daļas (0..1), kur ir straumētāja kamera

    @property
    def key(self):
        safe = "".join(c for c in self.name if c.isalnum() or c in "_-")
        return f"{self.platform}_{safe}"

    @property
    def url(self):
        if self.platform == "twitch":
            return f"https://www.twitch.tv/{self.name}"
        if self.platform == "kick":
            return f"https://kick.com/{self.name}"
        handle = self.name if self.name.startswith("@") else "@" + self.name
        return f"https://www.youtube.com/{handle}/live"


STREAMERS = [Streamer(**s) for s in CFG.get("streamers", [])]
if ARGS.test or ARGS.cam_preview:
    _cfg_list = list(STREAMERS)
    _cfg_by_key = {f"{x.platform}_{x.name}".lower(): x for x in STREAMERS}
    STREAMERS = []
    for _item in (ARGS.test or ARGS.cam_preview):
        if _item.strip().lower() == "all":  # visi straumētāji no config.yaml
            STREAMERS.extend(_cfg_list)
            continue
        _plat, _, _name = _item.partition(":")
        _new = Streamer(_plat.strip().lower(), _name.strip())
        STREAMERS.append(_cfg_by_key.get(_new.key.lower(), _new))


# ---------------------------------------------------------------- pīķu detektors
KW = DET.get("keywords", {}) or {}
_CLIP_WORDS = KW.get("clip_phrases", [
    r"clip (?:it|that|this)", r"\bclip\b", r"\bclipped\b",
])
_IWH_WORDS = KW.get("iwh_phrases", [
    r"i was here", r"\biwh\b", r"\bwas here\b",
])
_HYPE_WORDS = KW.get("hype_phrases", [
    r"\blmf?ao+\b", r"\bomg+\b", r"\bwtf\b", r"no way", r"\bcrazy\b", r"\binsane\b",
    r"\bwow+\b", r"\bholy\b", r"\bw+\b", r"🔥", r"💀", r"😂", r"🤣", r"😭",
])
_GLITCH_WORDS = KW.get("glitch_phrases", [
    r"\bglitch\w*", r"\bbug(?:s|ged|gy|ging)?\b", r"\bbroke(?:n)?\b", r"\bfroze\b",
    r"\bfrozen\b", r"\bfreez\w*", r"\bt-?pose\w*", r"\bstuck\b", r"\bragdoll\w*",
    r"\bphysics\b", r"\bteleport\w*", r"\binvisible\b", r"\bno collision\b",
    r"through the (?:wall|floor|ground|map|car|door)", r"under the map", r"out of (?:the )?map",
    r"out of bounds", r"(?:fell|falling|fall) through", r"\bflying (?:car|cop|npc|guy)\w*",
    r"\bcar (?:is )?flying\b", r"\bwhat (?:is|was) that\b", r"\bnot supposed to\b",
    r"\bsoft ?lock\w*", r"\bcrash(?:ed|ing)? the game\b", r"🐛", r"🪲",
])
_CLIP_RE = re.compile("|".join(_CLIP_WORDS), re.IGNORECASE) if _CLIP_WORDS else None
_IWH_RE = re.compile("|".join(_IWH_WORDS), re.IGNORECASE) if _IWH_WORDS else None
_GLITCH_RE = re.compile("|".join(_GLITCH_WORDS), re.IGNORECASE) if _GLITCH_WORDS else None
_HYPE_RE = re.compile("|".join(_HYPE_WORDS), re.IGNORECASE) if _HYPE_WORDS else None


class Detector:
    def __init__(self):
        self.events = defaultdict(deque)
        self.clip_ev = defaultdict(deque)
        self.iwh_ev = defaultdict(deque)
        self.hype_ev = defaultdict(deque)
        self.glitch_ev = defaultdict(deque)
        self.first = {}
        self.last_clip = defaultdict(float)
        self.lock = threading.Lock()

    def chat_rate(self, key: str, seconds: float) -> float:
        now = time.time()
        with self.lock:
            return sum(1 for x in self.events[key] if x >= now - seconds) / seconds

    def hit(self, s: Streamer, text: str = ""):
        """Reģistrē vienu čata ziņu. Ja ir pīķis, atgriež (ziņas, koeficients, iemesls)."""
        W, B = DET.get("window_seconds", 10), DET.get("baseline_seconds", 120)
        now = time.time()
        with self.lock:
            d = self.events[s.key]
            self.first.setdefault(s.key, now)
            d.append(now)
            while d and d[0] < now - (W + B):
                d.popleft()
            # atslēgvārdu ziņas (viena ziņa var skaitīties vairākās kategorijās)
            kw_on = KW.get("enabled", True) and text
            if kw_on:
                if _CLIP_RE and _CLIP_RE.search(text):
                    self.clip_ev[s.key].append(now)
                if _IWH_RE and _IWH_RE.search(text):
                    self.iwh_ev[s.key].append(now)
                if _GLITCH_RE and _GLITCH_RE.search(text):
                    self.glitch_ev[s.key].append(now)
                if _HYPE_RE and _HYPE_RE.search(text):
                    self.hype_ev[s.key].append(now)
            for dq in (self.clip_ev[s.key], self.iwh_ev[s.key], self.hype_ev[s.key],
                       self.glitch_ev[s.key]):
                while dq and dq[0] < now - W:
                    dq.popleft()
            if now - self.first[s.key] < B / 2:  # iesilšanās
                return None
            recent = sum(1 for t in d if t >= now - W)
            min_msgs = s.min_messages or DET.get("min_messages", 40)
            mult = s.multiplier or DET.get("multiplier", 3.0)
            floor = s.min_baseline_rate or DET.get("min_baseline_rate", 0.5)
            base_rate = max((len(d) - recent) / B, floor)
            ratio = (recent / W) / base_rate
            cooled = now - self.last_clip[s.key] >= DET.get("cooldown_seconds", 120)
            n_clip = len(self.clip_ev[s.key])
            n_iwh = len(self.iwh_ev[s.key])
            n_hype = len(self.hype_ev[s.key])
            n_glitch = len(self.glitch_ev[s.key])
            clip_min = s.clip_min_messages or int(KW.get("clip_min_messages", 6))
            iwh_min = s.iwh_min_messages or int(KW.get("iwh_min_messages", 6))
            hype_min = s.hype_min_messages or int(KW.get("hype_min_messages", 20))
            glitch_min = s.glitch_min_messages or int(KW.get("glitch_min_messages", 5))
            stats = {"mult": mult, "clip": n_clip, "iwh": n_iwh, "hype": n_hype, "glitch": n_glitch,
                     "clip_min": clip_min, "iwh_min": iwh_min, "hype_min": hype_min,
                     "glitch_min": glitch_min}
            if recent >= min_msgs and ratio >= mult and cooled:
                self.last_clip[s.key] = now
                return recent, ratio, "", stats
            if kw_on and cooled:
                if n_clip >= clip_min:
                    self.last_clip[s.key] = now
                    return recent, ratio, f"💬 {n_clip}× \"clip it / clip that\" čatā", stats
                if n_iwh >= iwh_min:
                    self.last_clip[s.key] = now
                    return recent, ratio, f"💬 {n_iwh}× \"I was here\" čatā", stats
                if n_glitch >= glitch_min:
                    self.last_clip[s.key] = now
                    return recent, ratio, f"🐛 {n_glitch}× glitch/bug ziņas čatā", stats
                if n_hype >= hype_min:
                    self.last_clip[s.key] = now
                    return recent, ratio, f"💬 {n_hype}× hype ziņas (lmao/omg/🔥...)", stats
        return None


detector = Detector()


REC_STATE = {}                     # straumētājs -> None / "off" / "live"
WAKE = defaultdict(threading.Event)
_wake_times = defaultdict(deque)
_last_wake = defaultdict(float)


def _maybe_wake(s: Streamer):
    """Ja straume tika uzskatīta par offline, bet čats pēkšņi kļūst aktīvs, pārbaudām uzreiz."""
    if REC_STATE.get(s.key) != "off":
        return
    now = time.time()
    dq = _wake_times[s.key]
    dq.append(now)
    while dq and dq[0] < now - 10:
        dq.popleft()
    if len(dq) >= int(CFG.get("wake_messages", 8)) and now - _last_wake[s.key] > 60:
        _last_wake[s.key] = now
        log(f"{s.key}: čats ir aktīvs, pārbaudu tiešraidi uzreiz")
        WAKE[s.key].set()


def _wait_or_wake(key: str, seconds: float):
    ev = WAKE[key]
    ev.clear()
    end = time.time() + seconds
    while not STOP.is_set() and time.time() < end:
        if ev.wait(1.0):
            break


def chat_stats_loop():
    """Ik pēc 5 min ieraksta žurnālā īsto čata ātrumu, lai var pareizi uzstādīt sliekšņus."""
    while not STOP.is_set():
        STOP.wait(300)
        if STOP.is_set():
            return
        now = time.time()
        with detector.lock:
            snap = {k: [t for t in d if t >= now - 120] for k, d in detector.events.items()}
        for key, ts in snap.items():
            if len(ts) < 5:
                continue
            W = DET["window_seconds"]
            mx, j = 0, 0
            for i, t0 in enumerate(ts):
                while ts[j] < t0 - W:
                    j += 1
                mx = max(mx, i - j + 1)
            log(f"Čata ātrums {key}: vidēji {len(ts) / 120:.2f} ziņas/s, "
                f"maks. {mx} ziņas/{W}s pēdējās 2 min")


def on_chat_message(s: Streamer, text: str = ""):
    _maybe_wake(s)
    res = detector.hit(s, text)
    if res:
        recent, ratio, reason, stats = res
        log(f"PĪĶIS {s.key}: {recent} ziņas/{DET['window_seconds']}s (x{ratio:.1f}) {reason}")
        threading.Thread(
            target=make_and_send_clip, args=(s, time.time(), recent, ratio, reason, stats),
            daemon=True,
        ).start()


# ---------------------------------------------------------------- straumes ierakstīšana
def recorder_loop(s: Streamer):
    d = BUFFER / s.key
    d.mkdir(exist_ok=True)
    state = None  # None = vēl nezinām, "live" = ierakstām, "off" = nav tiešraidē
    while not STOP.is_set():
        stamp = int(time.time())
        sl = subprocess.Popen(
            SL + ["--stdout", "--quiet", "--twitch-disable-ads", s.url, QUALITY],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        ff = subprocess.Popen(
            [
                "ffmpeg", "-loglevel", "fatal", "-i", "pipe:0",
                "-c", "copy", "-f", "segment", "-segment_time", "2",
                "-segment_format", "mpegts", "-reset_timestamps", "1",
                str(d / f"{stamp}_%05d.ts"),
            ],
            stdin=sl.stdout,
            stderr=subprocess.DEVNULL,  # "Invalid data" = straume nav tiešraidē, nav kļūda
        )
        PROCS.extend([sl, ff])
        sl.stdout.close()
        STOP.wait(8)
        if ff.poll() is None and any(d.glob(f"{stamp}_*.ts")):
            if state != "live":
                log(f"{s.key}: tiešraide, ierakstu")
                state = "live"
                REC_STATE[s.key] = "live"
        ff.wait()
        sl.wait()
        offline_wait = max(30, int(CFG.get("offline_check_seconds", 300)))
        if state == "live":
            log(f"{s.key}: ieraksts beidzies vai pārtrūka, pārbaudu drīz atkal")
            state = "off"
            wait = 30  # ja tikai uz mirkli pārtrūka, ātri mēģinām vēlreiz
        else:
            if state is None:
                log(f"{s.key}: nav tiešraidē, pārbaudu ik pēc {offline_wait // 60 or 1} min"
                    if offline_wait >= 60 else
                    f"{s.key}: nav tiešraidē, pārbaudu ik pēc {offline_wait} s")
                state = "off"
            wait = offline_wait
        REC_STATE[s.key] = state
        _wait_or_wake(s.key, wait)


def clip_params(s: Streamer) -> dict:
    """Klipa garums šim straumētājam: viņa vērtības, citādi globālās no config.yaml -> clip."""
    pre = s.pre_seconds or CLIP["pre_seconds"]
    post = s.post_seconds or CLIP["post_seconds"]
    max_post = max(post, s.max_post_seconds or float(CLIP.get("max_post_seconds", post)))
    trim = CLIP.get("smart_trim", True) if s.smart_trim is None else s.smart_trim
    return {"pre": float(pre), "post": float(post), "max_post": float(max_post),
            "trim": bool(trim), "extend": bool(CLIP.get("extend_while_hot", True))}


def cleanup_loop():
    spans = [CLIP["pre_seconds"] + max(CLIP["post_seconds"], float(CLIP.get("max_post_seconds", 0)))]
    for st in STREAMERS:
        pp = clip_params(st)
        spans.append(pp["pre"] + pp["max_post"])
    keep = max(spans) + 150
    while True:
        cutoff = time.time() - keep
        for f in BUFFER.glob("*/*.ts"):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                pass
        time.sleep(30)


def clips_cleanup_once():
    """Dzēš vecos klipus pēc vecuma un pēc kopējā izmēra limita."""
    max_age = float(CLIP.get("max_age_hours", 48)) * 3600
    max_bytes = float(CLIP.get("max_total_gb", 5)) * 1024**3
    files = []
    for f in CLIPS.iterdir():
        if f.is_file() and f.suffix.lower() in (".mp4", ".ass", ".txt", ".ts", ".wav"):
            try:
                st = f.stat()
                files.append((st.st_mtime, st.st_size, f))
            except OSError:
                pass
    now = time.time()
    removed = 0
    keep = []
    for m, sz, f in files:
        if max_age > 0 and now - m > max_age:
            try:
                f.unlink()
                removed += 1
            except OSError:
                keep.append((m, sz, f))
        else:
            keep.append((m, sz, f))
    total = sum(sz for _, sz, _ in keep)
    if max_bytes > 0 and total > max_bytes:
        for m, sz, f in sorted(keep):  # vecākie vispirms
            if total <= max_bytes:
                break
            try:
                f.unlink()
                total -= sz
                removed += 1
            except OSError:
                pass
    if removed:
        log(f"Tīrīšana: izdzēsti {removed} veci faili no 'clips'")


def clips_cleanup_loop():
    while not STOP.is_set():
        try:
            clips_cleanup_once()
        except Exception as e:
            log(f"Tīrīšanas kļūda: {e}")
        STOP.wait(1800)


# ---------------------------------------------------------------- montāža (vertikāls + subtitri + logo)
MONT = CFG.get("montage", {})
_whisper = None
_whisper_lock = threading.Lock()


def probe_duration(path: Path) -> float:
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True,
    )
    try:
        return float(r.stdout.strip().splitlines()[0])
    except Exception:
        return 0.0


def probe_size(path: Path):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True,
    )
    lines = [l for l in r.stdout.splitlines() if l.strip()]
    if r.returncode != 0 or not lines:
        raise RuntimeError(f"ffprobe nevar nolasīt video izmēru: {path}")
    w, h = lines[0].strip().split(",")[:2]
    return int(w), int(h)


_CASCADES = []
_CV2_TRIED = {"v": False}
_CAM_NOTE = {"v": ""}  # pēdējās auto-noteikšanas piezīme (parādās priekšskatījuma parakstā)


_OPENCV_NAMES = ("opencv-python-headless", "opencv-python",
                 "opencv-contrib-python", "opencv-contrib-python-headless")


def _opencv_installed():
    from importlib import metadata
    found = {}
    for n in _OPENCV_NAMES:
        try:
            found[n] = metadata.version(n)
        except metadata.PackageNotFoundError:
            pass
    return found


def ensure_opencv() -> bool:
    """Nodrošina opencv 4.x (5.x nevar ielādēt sejas modeļus). Uzstāda pats, ja vajag."""
    found = _opencv_installed()
    good = bool(found) and all(int(v.split(".")[0]) < 5 for v in found.values())
    if not good and not _CV2_TRIED["v"]:
        _CV2_TRIED["v"] = True
        log("Uzstādu opencv 4.x automātiskai kameras noteikšanai (vienreiz, ~1 min)...")
        try:
            if found:
                subprocess.run(
                    [sys.executable, "-m", "pip", "uninstall", "-y", "-q", *found.keys()],
                    timeout=300,
                )
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-q",
                 "opencv-python-headless>=4.8,<5"],
                check=True, timeout=900,
            )
            importlib.invalidate_caches()
            log("opencv uzstādīts.")
        except Exception as e:
            log(f"Neizdevās uzstādīt opencv ({e}). Auto-kamera nestrādās, lietoju rezerves vietu.")
            _CAM_NOTE["v"] = "opencv netika uzstādīts"
            return False
    try:
        import cv2  # noqa: F401
        return True
    except Exception as e:
        _CAM_NOTE["v"] = f"opencv nav pieejams ({e})"
        return False


_YUNET_URLS = [
    "https://huggingface.co/opencv/face_detection_yunet/resolve/main/face_detection_yunet_2023mar.onnx",
    "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
]
_YUNET = {"det": None, "failed": False}
_ENGINE = {"v": ""}


def _get_yunet_model():
    """Atgriež ceļu uz YuNet modeli (~230 KB); ja trūkst, lejupielādē vienreiz."""
    models = Path(__file__).resolve().parent / "models"
    models.mkdir(exist_ok=True)
    path = models / "face_detection_yunet_2023mar.onnx"
    if path.exists() and path.stat().st_size > 100_000:
        return path
    for url in _YUNET_URLS:
        try:
            r = requests.get(url, timeout=60)
            r.raise_for_status()
            data = r.content
            if 100_000 < len(data) < 600_000 and not data.lstrip()[:1] == b"<":
                path.write_bytes(data)
                log("Lejupielādēts sejas atpazīšanas modelis (YuNet).")
                return path
            log(f"Modeļa lejupielāde: negaidīts saturs no {url}")
        except Exception as e:
            log(f"Modeļa lejupielāde neizdevās ({url.split('/')[2]}): {e}")
    return None


def _faces_in_frame(frame):
    """Atgriež sejas [(x, y, w, h)] pikseļos no BGR kadra.
    Primāri: YuNet neironu tīkls; ja nav pieejams: vecais Haar (vājāks)."""
    import cv2
    H, W = frame.shape[:2]
    if not _YUNET["failed"]:
        if _YUNET["det"] is None:
            mp = _get_yunet_model()
            if mp is None:
                _YUNET["failed"] = True
                log("YuNet modelis nav pieejams (nav interneta vai bloķēts), lietoju vājāko Haar.")
            else:
                try:
                    _YUNET["det"] = cv2.FaceDetectorYN.create(str(mp), "", (W, H), 0.6, 0.3, 5000)
                except Exception as e:
                    _YUNET["failed"] = True
                    log(f"YuNet neielādējās ({e}), lietoju Haar.")
        det = _YUNET["det"]
        if det is not None:
            det.setInputSize((W, H))
            _, faces = det.detect(frame)
            _ENGINE["v"] = "YuNet"
            out = []
            if faces is not None:
                for f in faces:
                    x, y, w, h = [float(v) for v in f[:4]]
                    out.append((int(max(x, 0)), int(max(y, 0)), int(w), int(h)))
            return out
    # rezerve: Haar
    if not _CASCADES:
        for name in ("haarcascade_frontalface_default.xml", "haarcascade_frontalface_alt2.xml"):
            path = Path(cv2.data.haarcascades) / name
            if path.exists():
                c = cv2.CascadeClassifier(str(path))
                if not c.empty():
                    _CASCADES.append(c)
        if not _CASCADES:
            raise RuntimeError(f"nav sejas modeļu (opencv {cv2.__version__})")
    gray = cv2.equalizeHist(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
    _ENGINE["v"] = "Haar"
    faces = []
    for c in _CASCADES:
        for (x, y, w, h) in c.detectMultiScale(gray, 1.1, 5, minSize=(24, 24)):
            faces.append((int(x), int(y), int(w), int(h)))
    return faces


def auto_detect_cam(raw: Path):
    """Atrod straumētāja kameru pēc sejas, kas vairākos kadros paliek vienā vietā.
    Atgriež [x, y, w, h] (kadra daļas) vai None, ja neizdodas."""
    sp = MONT.get("split", {}) or {}
    if not ensure_opencv():
        return None
    import cv2
    tmp = CLIPS / f"_cam_{raw.stem}"
    tmp.mkdir(exist_ok=True)
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(raw),
             "-vf", "fps=1/2,scale=1280:-2", "-frames:v", "12", str(tmp / "f%02d.png")],
            check=True, timeout=60,
        )
        dets, n_frames = [], 0
        for img in sorted(tmp.glob("f*.png")):
            frame = cv2.imread(str(img))
            if frame is None:
                continue
            n_frames += 1
            H, W = frame.shape[:2]
            for (x, y, w, h) in _faces_in_frame(frame):
                dets.append((n_frames, (x + w / 2) / W, (y + h / 2) / H, w / W, h / H))
        if n_frames == 0:
            _CAM_NOTE["v"] = "nevarēja nolasīt kadrus"
            return None
        if not dets:
            _CAM_NOTE["v"] = "seja netika atrasta"
            return None
        # grupējam sejas pēc pozīcijas; īstā kamera paliek vienā vietā daudzos kadros
        clusters = []
        for fr, cx, cy, fw, fh in dets:
            for c in clusters:
                if abs(c["cx"] - cx) < 0.06 and abs(c["cy"] - cy) < 0.08:
                    c["items"].append((fr, cx, cy, fw, fh))
                    c["cx"] = sum(i[1] for i in c["items"]) / len(c["items"])
                    c["cy"] = sum(i[2] for i in c["items"]) / len(c["items"])
                    break
            else:
                clusters.append({"cx": cx, "cy": cy, "items": [(fr, cx, cy, fw, fh)]})
        best, best_score = None, 0.0
        for c in clusters:
            frames_present = len({i[0] for i in c["items"]})
            if frames_present < max(2, n_frames // 3):
                continue
            score = frames_present
            if (c["cx"] < 0.35 or c["cx"] > 0.65) and (c["cy"] < 0.4 or c["cy"] > 0.6):
                score *= 1.3  # kameras parasti ir stūros
            if score > best_score:
                best, best_score = c, score
        if not best:
            _CAM_NOTE["v"] = "seja neparādījās vienā vietā vairākos kadros"
            return None
        _CAM_NOTE["v"] = f"auto OK ({_ENGINE['v'] or '?'})"
        fw = sum(i[3] for i in best["items"]) / len(best["items"])
        fh = sum(i[4] for i in best["items"]) / len(best["items"])
        vw, vh = probe_size(raw)
        block_aspect = 1080 / (int(sp.get("cam_height", 880)) or 880)
        zoom = float(sp.get("auto_zoom", 3.0))
        cw_px = max(float(sp.get("auto_min_width", 0.18)), min(1.0, fw * zoom)) * vw
        ch_px = cw_px / block_aspect
        if ch_px > vh:
            ch_px = float(vh)
            cw_px = ch_px * block_aspect
        cw, ch = cw_px / vw, ch_px / vh
        cx, cy = best["cx"], best["cy"] + 0.15 * fh  # nedaudz uz leju, lai ietilpst pleci
        x = min(max(cx - cw / 2, 0.0), 1.0 - cw)
        y = min(max(cy - ch / 2, 0.0), 1.0 - ch)
        return [round(x, 4), round(y, 4), round(cw, 4), round(ch, 4)]
    except Exception as e:
        log(f"Auto-kamera kļūda: {e}")
        _CAM_NOTE["v"] = f"kļūda: {e}"
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def cam_for(s, raw: Path | None = None):
    """Kameras apgabals [x, y, w, h] (kadra daļas). Prioritāte: straumētāja cam -> auto -> noklusējums."""
    sp = MONT.get("split", {}) or {}
    own = getattr(s, "cam", None) if s is not None else None
    if isinstance(own, (list, tuple)):
        return [float(v) for v in own]
    setting = own if own == "auto" else sp.get("cam", "auto")
    fallback = sp.get("cam_fallback", [0.0, 0.0, 0.22, 0.23])
    OLD_DEFAULT = [0.0, 0.0, 0.22, 0.23]
    if isinstance(setting, (list, tuple)) and [float(v) for v in setting] == OLD_DEFAULT:
        setting, fallback = "auto", OLD_DEFAULT  # vecā noklusējuma vērtība = automātiski
    if setting == "auto":
        if raw is not None:
            found = auto_detect_cam(raw)
            if found:
                if s is not None:
                    log(f"{s.key}: auto-kamera = {found}")
                return found
            if s is not None:
                log(f"{s.key}: seja netika atrasta, lietoju rezerves kameras vietu")
        return [float(v) for v in fallback]
    return [float(v) for v in setting]


def layout_geometry(vw: int, vh: int, cam=None):
    """Izkārtojums 1080x1920 kadrā. 'full' = viss kadrs vidū; 'split' = kamera augšā, spēle zem tās."""
    fg_h = int(round(1080 * vh / vw / 2)) * 2
    sc = MONT.get("subtitles", {}) or {}
    sub_gap = int(sc.get("gap_below_video", 40))
    dc = MONT.get("disclaimer", {}) or {}
    disc_gap = int(dc.get("gap_above_video", 16))
    sp = MONT.get("split", {}) or {}
    if MONT.get("layout", "full") == "halves" and cam:
        hc = int(sp.get("cam_height", 880)) // 2 * 2
        hg = 1920 - hc
        return {
            "halves": True, "split": False, "fg_h": hg, "fg_y": hc,
            "cam": tuple(cam), "cam_h": hc, "game_h": hg,
            "game_focus_x": float(sp.get("game_focus_x", 0.5)),
            "sub_y": hc,                       # subtitri uz robežas starp kameru un spēli
            "sub_margin": hc, "disc_margin": 1920 - 130,
        }
    if MONT.get("layout", "full") == "split" and cam:
        cx, cy, cw, ch = cam
        aspect = (cw * vw) / (ch * vh)
        cap = int(sp.get("cam_max_height", 720))
        cam_w = min(1080, int(sp.get("cam_max_width", 1080)))
        cam_h = int(round(cam_w / aspect / 2)) * 2
        if cam_h > cap:
            cam_h = cap
            cam_w = int(round(cap * aspect / 2)) * 2
        gap = int(sp.get("gap", 16))
        cam_y = int(sp.get("top_pad", 150))
        fg_y = cam_y + cam_h + gap
        return {
            "split": True, "fg_h": fg_h, "fg_y": fg_y,
            "cam": (cx, cy, cw, ch), "cam_w": cam_w, "cam_h": cam_h,
            "cam_x": (1080 - cam_w) // 2, "cam_y": cam_y,
            "sub_margin": fg_y + fg_h + sub_gap,
            "disc_margin": 1920 - (cam_y - 12) + disc_gap - 16,
        }
    fg_y = (1920 - fg_h) // 2
    return {
        "split": False, "fg_h": fg_h, "fg_y": fg_y,
        "sub_margin": fg_y + fg_h + sub_gap,
        "disc_margin": 1920 - fg_y + disc_gap,
    }


def ass_time(t: float) -> str:
    cs = int(round(t * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


# ---------------------------------------------------------------- lamuvārdu cenzūra subtitros
_PROFANITY_BASE = [
    r"fuck\w*", r"motherfuck\w*", r"shit\w*", r"bullshit\w*", r"bitch\w*", r"bastard\w*",
    r"asshole\w*", r"ass", r"asses", r"dick\w*", r"cocks?", r"pussy", r"pussies", r"cunt\w*",
    r"whore\w*", r"slut\w*", r"nigg\w*", r"fag", r"fags", r"faggot\w*", r"retard\w*",
    r"wtf", r"stfu", r"dumbass\w*", r"jackass\w*", r"badass\w*", r"cum", r"tits?", r"titties",
    r"dildo\w*", r"jerk(?:ing)? ?off", r"blowjob\w*", r"wanker\w*", r"twat\w*", r"prick\w*",
    r"bollocks", r"douche\w*", r"piss\w*",
    r"бл[яе]\w*", r"хуй\w*", r"хуе\w*", r"пизд\w*", r"еба\w*", r"сук[аи]\w*",
    r"nahui", r"pidor\w*", r"suka", r"blyat\w*",
]


def build_censor():
    extra = [re.escape(w) for w in (MONT.get("profanity", {}) or {}).get("extra", [])]
    pat = r"(?<![\w])(?:" + "|".join(_PROFANITY_BASE + extra) + r")(?![\w])"
    return re.compile(pat, re.IGNORECASE)


_CENSOR = None


def censor_text(text: str) -> str:
    """Lamuvārdus pārvērš zvaigznītēs: 'fuck' -> 'f***'."""
    global _CENSOR
    if not (MONT.get("profanity", {}) or {}).get("censor", True):
        return text
    if _CENSOR is None:
        _CENSOR = build_censor()
    return _CENSOR.sub(lambda m: m.group()[0] + "*" * (len(m.group()) - 1), text)


_TRANSCRIPTS = {}


def make_subtitles(raw: Path, ass: Path, cam=None) -> bool:
    """Whisper -> .ass subtitri (3 vārdi rindā, lieli, MAZIE BURTI). Atgriež False, ja nav runas."""
    global _whisper
    sc = MONT.get("subtitles", {})
    wav = raw.with_suffix(".wav")
    words = []
    subs_on = sc.get("enabled", True)
    if subs_on:
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(raw), "-vn",
             "-ac", "1", "-ar", "16000", str(wav)], check=True,
        )
    if subs_on:
        with _whisper_lock:
            if _whisper is None:
                from faster_whisper import WhisperModel
                _whisper = WhisperModel(sc.get("model", "small"), device="cpu", compute_type="int8")
            # audio nolasām paši (apejam av.open), lai nav atkarības no av versijas
            import wave
            import numpy as np
            with wave.open(str(wav), "rb") as wf:
                audio = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)
            audio = audio.astype(np.float32) / 32768.0
            segments, _ = _whisper.transcribe(
                audio, language=sc.get("language"), word_timestamps=True, vad_filter=True
            )
            words = [w for seg in segments for w in (seg.words or [])]
        wav.unlink(missing_ok=True)
        _TRANSCRIPTS[raw.stem] = " ".join(w.word.strip() for w in words)
    groups, cur = [], []
    for w in words:
        if cur and (len(cur) >= 3 or w.start - cur[-1].end > 0.6):
            groups.append(cur)
            cur = []
        cur.append(w)
    if cur:
        groups.append(cur)

    def clean(w):
        t = censor_text(w.word.strip()).upper()
        return t.replace("{", "(").replace("}", ")").replace("\n", " ")

    karaoke = sc.get("karaoke", True)
    hl = str(sc.get("highlight_color", "#FFE600")).lstrip("#")
    if len(hl) != 6:
        hl = "FFE600"
    hl_ass = f"&H00{hl[4:6]}{hl[2:4]}{hl[0:2]}&"  # RGB -> ASS BGR
    pop = int(sc.get("highlight_scale", 100))

    vw, vh = probe_size(raw)
    geo = layout_geometry(vw, vh, cam)
    pre = f"{{\\an5\\pos(540,{geo['sub_y']})}}" if geo.get("halves") else ""

    events = []
    for i, g in enumerate(groups):
        g_start = g[0].start
        g_end = g[-1].end + 0.15
        if i + 1 < len(groups):
            g_end = min(g_end, groups[i + 1][0].start)
        g_end = max(g_end, g_start + 0.25)
        texts = [clean(w) for w in g]
        if not karaoke:
            events.append(
                f"Dialogue: 0,{ass_time(g_start)},{ass_time(g_end)},Main,,0,0,0,,{pre}{' '.join(texts)}"
            )
            continue
        # karaoke: katram vārdam savs notikums, aktīvais vārds ir iekrāsots
        for j, w in enumerate(g):
            st = g_start if j == 0 else w.start
            en = g[j + 1].start if j + 1 < len(g) else g_end
            en = max(en, st + 0.08)
            parts = []
            for k, t in enumerate(texts):
                if k == j:
                    tag = f"{{\\c{hl_ass}"
                    if pop != 100:
                        tag += f"\\fscx{pop}\\fscy{pop}"
                    parts.append(f"{tag}}}{t}{{\\r}}")
                else:
                    parts.append(t)
            events.append(
                f"Dialogue: 0,{ass_time(st)},{ass_time(en)},Main,,0,0,0,,{pre}{' '.join(parts)}"
            )

    # subtitri (augšā centrēti) tieši zem video apgabala
    sub_margin = geo["sub_margin"]

    dc = MONT.get("disclaimer", {}) or {}
    disc_on = dc.get("enabled", True)
    disc_text = dc.get(
        "text", "FICTIONAL VIDEO GAME FOOTAGE - NOT REAL VIOLENCE"
    ).replace("{", "(").replace("}", ")")
    disc_margin = geo["disc_margin"]
    if disc_on:
        disc_end = ass_time(float(dc["seconds"])) if dc.get("seconds") else "9:59:59.00"
        events.append(f"Dialogue: 1,0:00:00.00,{disc_end},Disc,,0,0,0,,{disc_text}")
    hk = MONT.get("hook", {}) or {}
    if hk.get("enabled", False):
        htext = str(hk.get("text", "UZGaidi beigās")).replace("{", "(").replace("}", ")")
        hsec = max(0.5, float(hk.get("seconds", 2.5)))
        events.append(f"Dialogue: 2,0:00:00.00,{ass_time(hsec)},Hook,,0,0,0,,{{\\fad(200,300)}}{htext}")
    if not events:
        return False

    header = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 0\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Main,{sc.get('font', 'Arial')},{sc.get('font_size', 88)},&H00FFFFFF,&H00FFFFFF,"
        f"&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,6,2,8,60,60,{sub_margin},1\n"
        f"Style: Hook,{sc.get('font', 'Arial')},{int(hk.get('font_size', 110))},&H00FFFFFF,&H00FFFFFF,"
        f"&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,8,0,8,60,60,{int(hk.get('top', 380))},1\n"
        f"Style: Disc,{sc.get('font', 'Arial')},{dc.get('font_size', 34)},&H00FFFFFF,&H00FFFFFF,"
        f"&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,3,0,2,40,40,{disc_margin},1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    ass.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return True


def logo_position_exprs(lc: dict, top: int, fg_h: int):
    """x/y izteiksmes logo pozīcijai VIDEO apgabala stūros (ne uz izplūdušā fona,
    lai apgriešana nozāģētu pašu video)."""
    pad = 24
    L, R = str(pad), f"W-w-{pad}"
    T, B = str(top + pad), f"{top + fg_h}-h-{pad}"
    corners = {"top-left": (L, T), "top-right": (R, T), "bottom-left": (L, B), "bottom-right": (R, B)}
    if lc.get("mode", "fixed") == "fixed":
        return corners[lc.get("corner", "top-right")]
    step = lc.get("rotate_seconds", 4)
    order = [corners["top-right"], corners["bottom-left"], corners["top-left"], corners["bottom-right"]]

    def pick(idx):
        expr = order[3][idx]
        for k in (2, 1, 0):
            expr = f"if(eq(mod(floor(t/{step}),4),{k}),{order[k][idx]},{expr})"
        return expr

    return pick(0), pick(1)


def render_vertical(raw: Path, out: Path, ass: Path | None, logo: Path | None, cam=None):
    w, h = probe_size(raw)
    geo = layout_geometry(w, h, cam)
    fg_h, top = geo["fg_h"], geo["fg_y"]
    # bitrate limits: neļauj failam pārsniegt ~44 MB (Telegram robeža botiem ir 50 MB)
    dur = probe_duration(raw) or 60.0
    max_kbps = int(max(1500, min(9000, 44e6 * 8 / dur / 1000 - 192)))
    if geo.get("halves"):
        cx, cy, cw, ch = geo["cam"]
        hc, hg, fx = geo["cam_h"], geo["game_h"], geo["game_focus_x"]
        chain = [
            "[0:v]split=2[b][c]",
            f"[c]crop=trunc(iw*{cw}/2)*2:trunc(ih*{ch}/2)*2:trunc(iw*{cx}/2)*2:trunc(ih*{cy}/2)*2,"
            f"scale=1080:{hc}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop=1080:{hc}[cam]",
            f"[b]scale=-2:{hg}:flags=lanczos,crop=1080:{hg}:(iw-1080)*{fx}:0,"
            "unsharp=5:5:0.4:3:3:0.0[game]",
            "[cam][game]vstack=inputs=2[base]",
        ]
    elif geo["split"]:
        cx, cy, cw, ch = geo["cam"]
        chain = [
            "[0:v]split=3[a][b][c]",
            "[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
            "scale=270:480,boxblur=12:3,scale=1080:1920,eq=brightness=0.03:saturation=1.4[bg]",
            f"[b]scale=1080:{fg_h}:flags=lanczos,unsharp=5:5:0.4:3:3:0.0[fg]",
            f"[c]crop=trunc(iw*{cw}/2)*2:trunc(ih*{ch}/2)*2:trunc(iw*{cx}/2)*2:trunc(ih*{cy}/2)*2,"
            f"scale={geo['cam_w']}:{geo['cam_h']}:flags=lanczos[cam]",
            f"[bg][fg]overlay=0:{top}[t1]",
            f"[t1][cam]overlay={geo['cam_x']}:{geo['cam_y']}[base]",
        ]
    else:
        chain = [
        "[0:v]split=2[a][b]",
        "[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
        "scale=270:480,boxblur=12:3,scale=1080:1920,eq=brightness=0.03:saturation=1.4[bg]",
        f"[b]scale=1080:{fg_h}:flags=lanczos,unsharp=5:5:0.4:3:3:0.0[fg]",
        "[bg][fg]overlay=0:(H-h)/2[base]",
    ]
    last = "base"
    inputs = ["-i", raw.name]
    if logo:
        lc = MONT.get("logo", {})
        x, y = logo_position_exprs(lc, top, fg_h)
        inputs += ["-loop", "1", "-i", str(logo)]
        chain.append(
            f"[1:v]scale={lc.get('width', 120)}:-1,format=rgba,"
            f"colorchannelmixer=aa={lc.get('opacity', 0.85)}[lg]"
        )
        chain.append(f"[{last}][lg]overlay=x='{x}':y='{y}':shortest=1[withlogo]")
        last = "withlogo"
    if ass:
        chain.append(f"[{last}]subtitles={ass.name}[outv]")
    else:
        chain.append(f"[{last}]null[outv]")
    final = "outv"
    pb = MONT.get("progressbar", {}) or {}
    if pb.get("enabled", False):
        ph = int(pb.get("height", 8))
        final = "outv2"
        chain.append(f"[outv]drawbox=x=0:y=ih-{ph}:w='min(iw,iw*t/{max(dur, 1.0):.2f})':h={ph}:"
                     f"color={pb.get('color', 'white@0.75')}:t=fill[{final}]")
    af = ["-af", "loudnorm=I=-14:TP=-1.5:LRA=11"] if MONT.get("loudnorm", True) else []
    r = subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", *inputs,
         "-filter_complex", ";".join(chain), "-map", f"[{final}]", "-map", "0:a?",
         "-c:v", "libx264", "-preset", str(CLIP.get("preset", "faster")),
         "-crf", str(CLIP.get("crf", 20)),
         "-maxrate", f"{max_kbps}k", "-bufsize", f"{max_kbps * 2}k", "-profile:v", "high",
         "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "192k", *af, "-movflags", "+faststart",
         "-shortest", "-fs", "49000000", out.name],
        cwd=CLIPS,
    )
    return r.returncode == 0 and out.exists()


# ---------------------------------------------------------------- klipa izveide + sūtīšana

# ---------------------------------------------------------------- uztraukuma vērtējums (0-100)
SC = CFG.get("score", {}) or {}


def audio_excitement(raw: Path, pre: float | None = None):
    """Skaņas lēciens: cik dB skaļāks ir klipa skaļākais brīdis par parasto līmeni. Bez AI, bez maksas."""
    try:
        import numpy as np
        r = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(raw), "-vn", "-ac", "1", "-ar", "16000",
             "-f", "s16le", "-"], capture_output=True, timeout=120,
        )
        data = np.frombuffer(r.stdout, dtype=np.int16).astype(np.float32) / 32768.0
        win = 8000  # 0,5 s
        n = len(data) // win
        if n < 6:
            return None
        rms = np.sqrt(np.mean(data[: n * win].reshape(n, win) ** 2, axis=1) + 1e-12)
        db = np.maximum(20 * np.log10(rms), -60.0)
        baseline = float(np.median(db))
        start = max(0, int(((pre if pre is not None else CLIP["pre_seconds"]) - 8) * 2))  # ap pīķa brīdi
        region = db[start:] if start < n - 2 else db
        peak = float(np.percentile(region, 95))
        jump = peak - baseline
        score = max(0.0, min(100.0, (jump - 4.0) / 10.0 * 100.0))  # 4 dB = 0, 14 dB = 100
        return {"jump_db": jump, "peak_db": peak, "score": score}
    except Exception as e:
        log(f"Skaņas analīzes kļūda: {e}")
        return None


def speech_excitement(stem: str):
    """Hype, glitch un lamuvārdi runā (no Whisper transkripta)."""
    text = _TRANSCRIPTS.pop(stem, None)
    if text is None:
        return None
    hype = len(_HYPE_RE.findall(text)) if _HYPE_RE else 0
    glitch = len(_GLITCH_RE.findall(text)) if _GLITCH_RE else 0
    swear = len(build_censor().findall(text))
    score = min(100.0, hype * 15 + glitch * 25 + swear * 10)
    return {"hype": hype, "glitch": glitch, "swear": swear, "score": float(score)}


def chat_excitement(ratio: float, stats, reason: str):
    if reason == "test" or not stats:
        return None
    volume = min(100.0, 50.0 * ratio / max(stats["mult"], 0.1))
    kw = 0.0
    for key in ("clip", "iwh", "glitch", "hype"):
        n, need = stats[key], stats[f"{key}_min"]
        if n >= need:
            kw = max(kw, min(100.0, 60.0 + 8.0 * (n - need)))
    return max(volume, kw)


def combine_score(chat, audio, speech):
    """Svērtais vidējais no pieejamajām daļām (svari: config.yaml -> score)."""
    parts = {"chat": chat, "audio": audio["score"] if audio else None,
             "speech": speech["score"] if speech else None}
    weights = {"chat": float(SC.get("chat", 0.4)), "audio": float(SC.get("audio", 0.3)),
               "speech": float(SC.get("speech", 0.3))}
    avail = {k: v for k, v in parts.items() if v is not None and weights[k] > 0}
    total_w = sum(weights[k] for k in avail)
    if not avail or total_w <= 0:
        return None, parts
    total = sum(parts[k] * weights[k] for k in avail) / total_w
    return round(total), parts


def smart_trim(raw: Path, temp: list, trig_off: float | None = None) -> Path:
    """Apgriež klipa sākumu tuvāk spilgtākajam (skaļākajam) brīdim, lai skatītājs nenogaida notikumu.
    Griež bez pārkodēšanas; sākums var būt līdz ~2 s agrāk (tuvākais atslēgkadrs)."""
    lead = float(CLIP.get("trim_lead_seconds", 5))
    tail = float(CLIP.get("trim_tail_seconds", 20))
    try:
        import numpy as np
        r = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(raw), "-vn", "-ac", "1", "-ar", "16000",
             "-f", "s16le", "-"], capture_output=True, timeout=120,
        )
        x = np.frombuffer(r.stdout, dtype=np.int16).astype(np.float32) / 32768.0
        n = len(x) // 8000
        if n < 8:
            return raw
        db = 20 * np.log10(np.sqrt(np.mean(x[: n * 8000].reshape(n, 8000) ** 2, axis=1)) + 1e-9)
        sm = np.convolve(np.pad(db, (1, 0), mode="edge"), np.ones(2) / 2, mode="valid")  # 1 s izlīdzināšana (bez malu kļūdas)
        dur = n * 0.5
        clear_peak = float(sm.max() - np.median(db)) >= 8.0      # skaidri izteikts skaļš brīdis
        if clear_peak:
            p = int(np.argmax(sm)) * 0.5 + 0.25
            how = "skaņas maksimums"
        elif trig_off is not None:
            p = max(0.0, min(dur, trig_off - 5.0))                # notikums parasti ~5 s pirms čata pīķa
            how = "čata pīķis"
        else:
            return raw
        start, end = max(0.0, p - lead), min(dur, p + tail)
        if start < 1.5 and end > dur - 1.5:
            return raw                                          # nav ko apgriezt
        out = raw.with_name(raw.stem + "_trim.ts")
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{start:.2f}", "-i", str(raw),
             "-t", f"{end - start:.2f}", "-c", "copy", "-avoid_negative_ts", "make_zero", str(out)],
            check=True, timeout=120,
        )
        temp.append(out)
        log(f"Apgriezts ({how}): brīdis {p:.0f}. s no {dur:.0f} s, klips tagad ~{end - start:.0f} s")
        return out
    except Exception as e:
        log(f"Apgriešanas kļūda ({e}), turpinu bez tās")
        return raw


def wait_for_end(s: Streamer, t: float, recent: int) -> float:
    """Gaida 'pēc pīķa' laiku. Ja ieraksts sācies vēlu un 'pirms' daļas trūkst, pagarina 'pēc' daļu,
    lai klips būtu tuvu paredzētajam garumam. Pēc izvēles turpina, kamēr čats ir 'karsts'."""
    P = clip_params(s)
    post, max_post = P["post"], P["max_post"]
    mts = [f.stat().st_mtime for f in (BUFFER / s.key).glob("*.ts") if f.exists()]
    if mts:
        avail_pre = max(0.0, t - (min(mts) - 2))
        missing = max(0.0, P["pre"] - avail_pre)
        if missing > 3:
            post = min(post + missing, post + P["pre"])
            log(f"{s.key}: ieraksts sācies vēlu (trūkst ~{missing:.0f} s pirms pīķa), pagarinu 'pēc' daļu")
    STOP.wait(post + 3)
    if P["extend"] and max_post > post:
        trig = max(recent / DET["window_seconds"], 0.5)   # čata ātrums pīķa brīdī (ziņas/s)
        while not STOP.is_set() and time.time() - t < max_post:
            if detector.chat_rate(s.key, 6) < 0.5 * trig:
                break                                    # čats nomierinājies
            STOP.wait(2)
    STOP.wait(3)                                         # īsa aste, lai reakcija beidzas
    return time.time()


def make_and_send_clip(s: Streamer, t: float, recent: int, ratio: float, reason: str = "", stats=None):
    P = clip_params(s)
    pre, post = P["pre"], P["post"]
    if reason == "test":
        pre, post = min(pre, 25), min(post, 10)          # testam pietiek ar īsu klipu
        time.sleep(post + 5)
        t_end = time.time()
    else:
        t_end = wait_for_end(s, t, recent)
    segs = sorted(
        (f.stat().st_mtime, f) for f in (BUFFER / s.key).glob("*.ts") if f.exists()
    )
    chosen = [f for m, f in segs if t - pre <= m <= t_end]
    if not chosen:
        log(f"{s.key}: bufferī nav segmentu (straume offline?), klipu izlaižu")
        return

    stem = f"{s.key}_{int(t)}"
    listfile, raw = CLIPS / f"{stem}.txt", CLIPS / f"{stem}_raw.ts"
    ass, out = CLIPS / f"{stem}.ass", CLIPS / f"{stem}.mp4"
    vertical = MONT.get("vertical", True)
    temp = [listfile, ass, raw.with_suffix(".wav")]
    if not CLIP.get("keep_raw", False):
        temp.append(raw)
    score_text = ""
    _RENDER_SEM.acquire()
    try:
        listfile.write_text("".join(f"file '{f.resolve()}'\n" for f in chosen))
        r = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
             "-i", str(listfile), "-c", "copy", str(raw)]
        )
        if r.returncode != 0:
            log(f"{s.key}: concat kļūda")
            return
        if reason != "test" and P["trim"]:
            first_m = min((m for m, f in segs if f in chosen), default=None)
            raw = smart_trim(raw, temp, (t - (first_m - 2)) if first_m else None)

        if not vertical:  # vecais horizontālais variants
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-i", str(raw), "-vf", "scale=-2:720",
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "27", "-c:a", "aac",
                 "-b:a", "128k", "-movflags", "+faststart", "-fs", "49000000", str(out)]
            )
        else:
            has_subs = False
            cam = cam_for(s, raw)
            if (MONT.get("subtitles", {}).get("enabled", True)
                    or MONT.get("disclaimer", {}).get("enabled", True)
                    or (MONT.get("hook", {}) or {}).get("enabled", False)):
                try:
                    has_subs = make_subtitles(raw, ass, cam)
                except Exception as e:
                    log(f"{s.key}: subtitru kļūda ({e}), turpinu bez tiem")
            logo = None
            lc = MONT.get("logo", {})
            if lc.get("enabled", True) and lc.get("path"):
                p = (BASE / lc["path"]).resolve()
                if p.exists():
                    logo = p
                else:
                    log(f"Logo fails nav atrasts: {p}")
            chat_sc = chat_excitement(ratio, stats, reason)
            audio_info = audio_excitement(raw, pre)
            speech_info = speech_excitement(raw.stem)
            total, parts = combine_score(chat_sc, audio_info, speech_info)
            score_text = ""
            if total is not None:
                bits = []
                if parts["chat"] is not None:
                    bits.append(f"čats {round(parts['chat'])}")
                if parts["audio"] is not None:
                    bits.append(f"skaņa {round(parts['audio'])} (+{audio_info['jump_db']:.0f} dB)")
                if parts["speech"] is not None:
                    bits.append(f"runa {round(parts['speech'])}")
                score_text = f"⭐ Vērtējums: {total}/100 ({' · '.join(bits)})"
                if speech_info and speech_info["glitch"]:
                    score_text += f"\n🐛 Glitch vārdi runā: {speech_info['glitch']}"
                log(f"{s.key}: {score_text.splitlines()[0]}")
                min_score = int(SC.get("min_score", 0))
                if reason != "test" and min_score and total < min_score:
                    log(f"{s.key}: vērtējums {total} < {min_score}, klipu neveidoju")
                    return
            _t_render = time.time()
            if not render_vertical(raw, out, ass if has_subs else None, logo, cam):
                log(f"{s.key}: ffmpeg render kļūda")
                return
            log(f"{s.key}: renderēšana {time.time() - _t_render:.0f} s")
    except Exception as e:
        log(f"{s.key}: montāžas kļūda: {e}")
    finally:
        for f in temp:
            f.unlink(missing_ok=True)
        _RENDER_SEM.release()

    if not out.exists():
        log(f"{s.key}: klips netika izveidots")
        return
    if reason == "test":
        info = "Testa klips (nav īsts čata pīķis)"
    else:
        info = f"Čats: {recent} ziņas/{DET['window_seconds']}s (x{ratio:.1f} virs normas)"
        if reason:
            info += f"\n{reason}"
    if score_text:
        info += f"\n{score_text}"
    tag = s.name.lstrip("@").lower()
    post_text = str(CFG.get("post_text", "{name} 😭 #gta6 #{tag} #streamerclips")).format(
        name=s.name.lstrip("@"), tag=tag)
    caption = f"🔥 {s.name} ({s.platform})\n{info}\n📝 {post_text}\n{s.url}"
    data = {"chat_id": CFG["telegram"]["chat_id"], "caption": caption,
            "supports_streaming": "true"}
    if vertical:
        data.update({"width": 1080, "height": 1920})
    tg_upload(out, data, "video", s.key)
    if not CLIP.get("keep_files", True):
        out.unlink(missing_ok=True)


# ---------------------------------------------------------------- čata klausītāji
async def twitch_chat(s: Streamer):
    while True:
        try:
            async with websockets.connect("wss://irc-ws.chat.twitch.tv:443") as ws:
                await ws.send("PASS SCHMOOPIIE")
                await ws.send("NICK justinfan48213")
                await ws.send(f"JOIN #{s.name.lower()}")
                log(f"Twitch čats pieslēgts: {s.name}")
                async for raw in ws:
                    for line in raw.split("\r\n"):
                        if line.startswith("PING"):
                            await ws.send("PONG :tmi.twitch.tv")
                        elif "PRIVMSG" in line:
                            msg = line.split("PRIVMSG", 1)[1].split(" :", 1)
                            on_chat_message(s, msg[1] if len(msg) > 1 else "")
        except Exception as e:
            log(f"Twitch {s.name} kļūda: {e}")
            await asyncio.sleep(10)


def resolve_kick_chatroom(name: str) -> str:
    r = requests.get(
        f"https://kick.com/api/v2/channels/{name}", headers={"User-Agent": UA}, timeout=15
    )
    r.raise_for_status()
    return str(r.json()["chatroom"]["id"])


_KICK_FALLBACK = ("34bf7a0ff419a2a775b9", "us2")  # zināmā atslēga 2026-10 (Kick to var mainīt)
_kick_key = {"v": None}


def _find_key(obj):
    """Rekursīvi meklē app_key un cluster atbildē (struktūra var atšķirties)."""
    if isinstance(obj, dict):
        if obj.get("app_key") and obj.get("cluster"):
            return str(obj["app_key"]), str(obj["cluster"])
        for v in obj.values():
            r = _find_key(v)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v)
            if r:
                return r
    return None


def resolve_kick_pusher():
    """Iegūst aktuālo Pusher atslēgu no Kick; ja neizdodas, lieto rezerves."""
    try:
        r = requests.post(
            "https://web.kick.com/api/v1/realtime/connection",
            json={"accepted_providers": ["pusher"]},
            headers={"User-Agent": UA, "Accept": "application/json"},
            timeout=15,
        )
        r.raise_for_status()
        found = _find_key(r.json())
        if found:
            return found
        log("Kick: atbildē nav Pusher atslēgas, lietoju rezerves.")
    except Exception as e:
        log(f"Kick: nevar iegūt jauno atslēgu ({e}), lietoju rezerves.")
    return _KICK_FALLBACK


async def kick_chat(s: Streamer):
    chatroom = s.chatroom_id
    while not chatroom:
        try:
            chatroom = await asyncio.to_thread(resolve_kick_chatroom, s.name)
        except Exception as e:
            log(f"Kick {s.name}: nevar dabūt chatroom_id ({e}). "
                f"Ieliec to config.yaml ar roku (skat. README).")
            await asyncio.sleep(60)
    while True:
        try:
            if _kick_key["v"] is None:
                _kick_key["v"] = await asyncio.to_thread(resolve_kick_pusher)
            key, cluster = _kick_key["v"]
            url = (f"wss://ws-{cluster}.pusher.com/app/{key}"
                   "?protocol=7&client=js&version=8.4.0&flash=false")
            async with websockets.connect(url) as ws:
                await ws.send(json.dumps({
                    "event": "pusher:subscribe",
                    "data": {"auth": "", "channel": f"chatrooms.{chatroom}.v2"},
                }))
                log(f"Kick čats pieslēgts: {s.name}")
                async for raw in ws:
                    obj = json.loads(raw)
                    ev = obj.get("event", "")
                    if ev == "pusher:ping":
                        await ws.send(json.dumps({"event": "pusher:pong", "data": {}}))
                    elif ev.endswith("ChatMessageEvent"):
                        txt = ""
                        try:
                            d = obj.get("data")
                            d = json.loads(d) if isinstance(d, str) else (d or {})
                            txt = str(d.get("content", ""))
                        except Exception:
                            pass
                        on_chat_message(s, txt)
        except Exception as e:
            log(f"Kick {s.name} kļūda: {e}")
            if "4001" in str(e):
                _kick_key["v"] = None  # atslēga nederīga, nākamreiz iegūstam no jauna
            await asyncio.sleep(10)


def youtube_chat_thread(s: Streamer):
    import pytchat

    while True:
        try:
            out = subprocess.run(
                YTDLP + ["--print", "id", "--no-warnings", s.url],
                capture_output=True, text=True, timeout=60,
            ).stdout.strip().splitlines()
            if not out:
                time.sleep(60)  # nav tiešraidē
                continue
            chat = pytchat.create(video_id=out[0], interruptable=False)
            log(f"YouTube čats pieslēgts: {s.name} ({out[0]})")
            while chat.is_alive():
                for item in chat.get().sync_items():
                    on_chat_message(s, getattr(item, "message", "") or "")
                time.sleep(1)
        except Exception as e:
            log(f"YouTube {s.name} kļūda: {e}")
        time.sleep(30)


# ---------------------------------------------------------------- automātiskā meklēšana (Twitch)
TWITCH_API = "https://api.twitch.tv/helix"


def twitch_token(cid, secret):
    r = requests.post(
        "https://id.twitch.tv/oauth2/token",
        params={"client_id": cid, "client_secret": secret, "grant_type": "client_credentials"},
        timeout=15,
    )
    r.raise_for_status()
    return r.json()["access_token"]


def twitch_game_streams(d, token, gid):
    h = {"Client-Id": d["client_id"], "Authorization": f"Bearer {token}"}
    if not gid:
        r = requests.get(
            f"{TWITCH_API}/search/categories", headers=h,
            params={"query": d.get("game_name", "Grand Theft Auto VI")}, timeout=15,
        ).json()
        match = [c for c in r.get("data", []) if re.search(r"\b(VI|6)\b", c["name"])]
        if not match:
            raise RuntimeError("GTA VI kategorija Twitch vēl nav atrasta (iznāk 19.11.). "
                               "Vari ielikt game_id ar roku.")
        gid = match[0]["id"]
        log(f"Twitch kategorija: {match[0]['name']} (id {gid})")
    r = requests.get(f"{TWITCH_API}/streams", headers=h,
                     params={"game_id": gid, "first": 100}, timeout=15).json()
    return gid, [(x["user_login"], x["viewer_count"]) for x in r.get("data", [])]


async def discover_twitch():
    d = CFG.get("discovery", {}).get("twitch")
    if not d or not d.get("enabled"):
        return
    known = {s.name.lower() for s in STREAMERS if s.platform == "twitch"}
    gid, added = d.get("game_id"), 0
    while True:
        try:
            token = await asyncio.to_thread(twitch_token, d["client_id"], d["client_secret"])
            gid, streams = await asyncio.to_thread(twitch_game_streams, d, token, gid)
            for login, viewers in streams:  # jau sakārtoti pēc skatītājiem
                if added >= d["max_streamers"]:
                    break
                if viewers < d["min_viewers"] or login in known:
                    continue
                known.add(login)
                added += 1
                s = Streamer("twitch", login)
                STREAMERS.append(s)
                threading.Thread(target=recorder_loop, args=(s,), daemon=True).start()
                asyncio.create_task(twitch_chat(s))
                log(f"Atrasts jauns GTA VI straumētājs: {login} ({viewers} skatītāji)")
        except Exception as e:
            log(f"Discovery kļūda: {e}")
        await asyncio.sleep(d.get("poll_seconds", 300))


# ---------------------------------------------------------------- start
def check_tools():
    ok = True
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        log("KĻŪDA: ffmpeg nav atrasts. Windows: winget install Gyan.FFmpeg (tad restartē logu).")
        ok = False
    if importlib.util.find_spec("streamlink") is None:
        log("KĻŪDA: streamlink nav uzstādīts. Palaid: pip install -r requirements.txt")
        ok = False
    if not _TG_TOKEN:
        log("KĻŪDA: nav Telegram bota tokena. Ieliec to config.yaml (telegram.bot_token) "
            "vai vides mainīgajā TELEGRAM_TOKEN un config.yaml raksti \"${TELEGRAM_TOKEN}\".")
        ok = False
    if not ok:
        sys.exit(1)
    if MONT.get("layout", "full") in ("halves", "split"):
        ensure_opencv()  # uzstāda pats, ja trūkst


async def test_mode():
    log("TESTA REŽĪMS: " + ", ".join(f"{s.platform}:{s.name}" for s in STREAMERS))
    for s in STREAMERS:
        threading.Thread(target=recorder_loop, args=(s,), daemon=True).start()
    wait = 40
    log(f"Ierakstu straumi {wait} sekundes (straumētājam jābūt tiešraidē)...")
    await asyncio.sleep(wait)
    threads = [
        threading.Thread(target=make_and_send_clip, args=(s, time.time(), 0, 0.0, "test"))
        for s in STREAMERS
    ]
    for t in threads:
        t.start()
    log("Veidoju klipu (subtitri pirmajā reizē lejupielādē modeli, var aizņemt vairākas minūtes)...")
    await asyncio.to_thread(lambda: [t.join() for t in threads])
    STOP.set()
    for p in PROCS:
        try:
            p.terminate()
        except Exception:
            pass
    log("Tests pabeigts. Pārbaudi Telegram un mapi 'clips'.")


def cam_preview_mode():
    """Ieraksta ~12 s no tiešraides, nosaka kameru (tāpat kā klipiem), nosūta kadru ar rāmi."""
    for s in STREAMERS:
        tmp = CLIPS / f"campreview_{s.key}.ts"
        img = CLIPS / f"campreview_{s.key}.png"
        sl = subprocess.Popen(
            SL + ["--stdout", "--quiet", "--twitch-disable-ads", s.url, QUALITY],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-i", "pipe:0", "-t", "12",
                 "-c", "copy", str(tmp)],
                stdin=sl.stdout, timeout=120,
            )
        except Exception as e:
            log(f"{s.key}: nevar ierakstīt ({e})")
        finally:
            sl.kill()
        if not tmp.exists() or tmp.stat().st_size < 1000:
            log(f"{s.key}: nav ieraksta (straume offline?)")
            tmp.unlink(missing_ok=True)
            continue
        x, y, w, h = cam_for(s, tmp)
        grid = "drawgrid=width=iw/10:height=ih/10:thickness=2:color=white@0.35"
        mid = "drawgrid=width=iw/2:height=ih/2:thickness=4:color=yellow@0.6"
        box = (f"{grid},{mid},"
               f"drawbox=x=iw*{x}:y=ih*{y}:w=iw*{w}:h=ih*{h}:color=red@0.9:t=6")
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-ss", "6", "-i", str(tmp),
             "-frames:v", "1", "-vf", box, str(img)],
        )
        tmp.unlink(missing_ok=True)
        if not img.exists():
            log(f"{s.key}: kadrs netika izveidots")
            continue
        tg_upload(img, {"chat_id": CFG["telegram"]["chat_id"],
                        "caption": (f"{s.key}: cam = [{x}, {y}, {w}, {h}] (x, y, platums, augstums)"
                                    f"\nauto: {_CAM_NOTE['v'] or 'nav izmantots'}")},
                  "photo", f"{s.key} priekšskatījums")
        img.unlink(missing_ok=True)


def reedit_mode():
    """Pārrenderē norādītos klipus ar pašreizējo konfigurāciju un nosūta uz Telegram.
    Lieto: maini montāžas iestatījumus config.yaml, tad
    python autoclip.py --reedit clips/twitch_x_123_raw.ts"""
    for item in ARGS.reedit:
        p = Path(item)
        if not p.is_absolute():
            p = BASE / item
        raw = p if p.suffix.lower() == ".ts" else p.with_name(p.stem + "_raw.ts")
        if not raw.exists():
            log(f"--reedit: nav faila {raw}")
            continue
        stem = raw.stem[:-4] if raw.stem.endswith("_raw") else raw.stem
        plat, _, name = stem.partition("_")
        s = next((x for x in STREAMERS if x.key == stem), Streamer(plat, name))
        out, ass = CLIPS / f"{stem}_edit.mp4", CLIPS / f"{stem}_edit.ass"
        temp = [ass, raw.with_suffix(".wav")]
        log(f"Pārrediģēju {raw.name} -> {out.name}")
        try:
            has_subs = False
            cam = cam_for(s, raw)
            if (MONT.get("subtitles", {}).get("enabled", True)
                    or MONT.get("disclaimer", {}).get("enabled", True)
                    or (MONT.get("hook", {}) or {}).get("enabled", False)):
                try:
                    has_subs = make_subtitles(raw, ass, cam)
                except Exception as e:
                    log(f"{s.key}: subtitru kļūda ({e}), turpinu bez tiem")
            logo = None
            lc = MONT.get("logo", {})
            if lc.get("enabled", True) and lc.get("path"):
                pp = (BASE / lc["path"]).resolve()
                if pp.exists():
                    logo = pp
            if not render_vertical(raw, out, ass if has_subs else None, logo, cam):
                log(f"{s.key}: render kļūda, {out.name} neizdevās")
                continue
        finally:
            for f in temp:
                f.unlink(missing_ok=True)
        if not out.exists():
            log(f"{s.key}: pārrediģētais klips netika izveidots")
            continue
        data = {"chat_id": CFG["telegram"]["chat_id"],
                "caption": (f"✏️ Pārrediģēts klips: {s.name} ({s.platform})\n"
                            f"Jauns renderis ar pašreizējo konfigurāciju\n{s.url}"),
                "supports_streaming": "true", "width": 1080, "height": 1920}
        tg_upload(out, data, "video", f"{s.key} pārrediģēts")


async def main():
    check_tools()
    if ARGS.cam_preview:
        await asyncio.to_thread(cam_preview_mode)
        return
    if ARGS.test:
        await test_mode()
        return
    if ARGS.reedit:
        await asyncio.to_thread(reedit_mode)
        return
    threading.Thread(target=cleanup_loop, daemon=True).start()
    threading.Thread(target=clips_cleanup_loop, daemon=True).start()
    threading.Thread(target=chat_stats_loop, daemon=True).start()
    tasks = []
    for s in STREAMERS:
        threading.Thread(target=recorder_loop, args=(s,), daemon=True).start()
        if s.platform == "twitch":
            tasks.append(twitch_chat(s))
        elif s.platform == "kick":
            tasks.append(kick_chat(s))
        elif s.platform == "youtube":
            threading.Thread(target=youtube_chat_thread, args=(s,), daemon=True).start()
        else:
            log(f"Nezināma platforma: {s.platform}")
    tasks.append(discover_twitch())
    log(f"Sekoju {len(STREAMERS)} straumētājiem...")
    if tasks:
        await asyncio.gather(*tasks)
    else:
        while True:
            await asyncio.sleep(3600)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
