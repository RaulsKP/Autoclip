#!/usr/bin/env python3
"""Auto-klipotāja vadības panelis (atveras pārlūkā, strādā tikai uz šī datora).

Palaid: dubultklikšķis uz autoclip_panel.pyw  vai  python autoclip_panel.py
Vajag tikai Python bibliotēkas, kas jau ir uzstādītas (pyyaml, requests).
"""
import collections
import copy
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests
import yaml

BASE = Path(__file__).resolve().parent
CONFIG = BASE / "config.yaml"
CLIPS = BASE / "clips"
SCRIPT = BASE / "autoclip.py"
PORT = int(os.environ.get("AUTOCLIP_PANEL_PORT", "8765"))
TOKEN = secrets.token_urlsafe(16)
IS_WIN = os.name == "nt"
PY = sys.executable
if IS_WIN and PY.lower().endswith("pythonw.exe"):
    PY = PY[:-5] + ".exe"  # bērna procesam vajag parasto python (pythonw nesaprot pipes)


# ------------------------------------------------------------------ procesa vadība
class Runner:
    def __init__(self):
        self.proc = None
        self.lines = collections.deque(maxlen=4000)
        self.total = 0
        self.lock = threading.Lock()
        self.label = ""
        self.started = 0.0
        self.auto_restart = False
        self.stopping = False
        self.restarts = 0
        self.waiting_restart = False
        self.args = []

    def log(self, msg, who="panel"):
        with self.lock:
            self.lines.append(f"[{who}] {msg}")
            self.total += 1

    def _add_line(self, line):
        with self.lock:
            self.lines.append(line.rstrip("\r\n"))
            self.total += 1

    def get_lines(self, since):
        with self.lock:
            first = self.total - len(self.lines)
            since = max(since, first)
            return self.total, list(self.lines)[since - first:]

    def running(self):
        return (self.proc is not None and self.proc.poll() is None) or self.waiting_restart

    def start(self, args, label, auto_restart=False):
        if self.running():
            return False, "Jau darbojas / Already running"
        if not SCRIPT.exists():
            return False, "autoclip.py nav atrasts šajā mapē / autoclip.py not found in this folder"
        self.args, self.label = args, label
        self.auto_restart = auto_restart
        self.stopping = False
        self.restarts = 0
        self._spawn()
        threading.Thread(target=self._supervise, daemon=True).start()
        return True, ""

    def _spawn(self):
        env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        kw = {}
        if IS_WIN:
            kw["creationflags"] = 0x00000200 | 0x08000000  # jauna procesu grupa + bez melna loga
        else:
            kw["start_new_session"] = True
        self.proc = subprocess.Popen(
            [PY, "-u", str(SCRIPT)] + self.args,
            cwd=str(BASE), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", **kw,
        )
        self.started = time.time()
        self.log(f"Palaists: {self.label} (PID {self.proc.pid})")
        threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()

    def _read(self, proc):
        for line in proc.stdout:
            self._add_line(line)

    def _supervise(self):
        while True:
            proc = self.proc
            proc.wait()
            time.sleep(0.3)
            if self.stopping:
                self.log(f"Apturēts: {self.label}")
                return
            if not self.auto_restart:
                self.log(f"Beidzies (kods {proc.returncode}): {self.label}")
                return
            self.waiting_restart = True
            self.log(f"Procesa darbība apstājās (kods {proc.returncode}). Pārstartēju pēc 10 s...")
            for _ in range(100):
                if self.stopping:
                    self.waiting_restart = False
                    self.log(f"Apturēts: {self.label}")
                    return
                time.sleep(0.1)
            self.waiting_restart = False
            self.restarts += 1
            self._spawn()

    def stop(self):
        self.stopping = True
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                if IS_WIN:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                   capture_output=True, timeout=20)
                else:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception as e:
                self.log(f"Apturēšanas kļūda: {e}")
                try:
                    proc.kill()
                except Exception:
                    pass
        return True


RUNNER = Runner()


# ------------------------------------------------------------------ konfigurācija
def load_config():
    if not CONFIG.exists():
        return {}
    return yaml.safe_load(CONFIG.read_text(encoding="utf-8")) or {}


def deep_merge(base, new):
    for k, v in new.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            deep_merge(base[k], v)
        else:
            base[k] = v
    return base


_backed_up = {"v": False}


def save_config(cfg):
    if CONFIG.exists() and not _backed_up["v"]:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        (BASE / f"config.backup_{stamp}.yaml").write_text(
            CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
        _backed_up["v"] = True
    text = yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False, default_flow_style=None,
                          width=1000)
    tmp = CONFIG.with_suffix(".tmp")
    tmp.write_text("# Šo failu ģenerē vadības panelis (komentāri netiek saglabāti).\n" + text,
                   encoding="utf-8")
    tmp.replace(CONFIG)


def masked(cfg):
    out = copy.deepcopy(cfg)
    tg = out.setdefault("telegram", {})
    tok = str(tg.get("bot_token", ""))
    tg["bot_token"] = ""
    tg["_token_set"] = bool(tok) and "IELIEC" not in tok
    return out


def clean_streamer(s):
    out = {"platform": str(s.get("platform", "twitch")).strip().lower(),
           "name": str(s.get("name", "")).strip()}
    for k, cast in (("min_messages", int), ("multiplier", float), ("min_baseline_rate", float)):
        v = s.get(k)
        if v not in (None, ""):
            out[k] = cast(v)
    for k in ("clip_min_messages", "iwh_min_messages", "hype_min_messages", "glitch_min_messages"):
        v = s.get(k)
        if v not in (None, ""):
            out[k] = int(v)
    for k in ("pre_seconds", "post_seconds", "max_post_seconds"):
        v = s.get(k)
        if v not in (None, ""):
            out[k] = float(v)
    if isinstance(s.get("smart_trim"), bool):
        out["smart_trim"] = s["smart_trim"]
    cam = s.get("cam")
    if isinstance(cam, list) and len(cam) == 4:
        out["cam"] = [float(x) for x in cam]
    elif isinstance(cam, str) and cam.strip().lower() == "auto":
        out["cam"] = "auto"
    return out


def list_clips(limit=15):
    if not CLIPS.exists():
        return []
    files = sorted(CLIPS.glob("*.mp4"), key=lambda f: f.stat().st_mtime, reverse=True)[:limit]
    return [{"name": f.name, "mb": round(f.stat().st_size / 1e6, 1),
             "time": time.strftime("%d.%m. %H:%M", time.localtime(f.stat().st_mtime))}
            for f in files]


def open_ui(url):
    """Atver paneli kā atsevišķu programmas logu (Edge/Chrome --app); ja neizdodas, parastā pārlūkā."""
    if IS_WIN:
        pf = [os.environ.get("ProgramFiles", r"C:\Program Files"),
              os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
              os.environ.get("LOCALAPPDATA", "")]
        cands = [
            Path(pf[1]) / "Microsoft/Edge/Application/msedge.exe",
            Path(pf[0]) / "Microsoft/Edge/Application/msedge.exe",
            Path(pf[0]) / "Google/Chrome/Application/chrome.exe",
            Path(pf[1]) / "Google/Chrome/Application/chrome.exe",
            Path(pf[2]) / "Google/Chrome/Application/chrome.exe",
        ]
        for exe in cands:
            try:
                if exe.exists():
                    subprocess.Popen([str(exe), f"--app={url}", "--window-size=1240,920"])
                    return
            except Exception:
                pass
    webbrowser.open(url)


def make_shortcut():
    """Izveido saīsni uz darbvirsmas (tikai Windows)."""
    if not IS_WIN:
        return False, "Tikai Windows / Windows only"
    pyw = Path(PY).with_name("pythonw.exe")
    target = str(pyw if pyw.exists() else PY)
    script = str(BASE / "autoclip_panel.py")
    ps = (
        "$d=[Environment]::GetFolderPath('Desktop');"
        "$s=(New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $d 'Auto-klipotajs.lnk'));"
        f"$s.TargetPath='{target}';$s.Arguments='\"{script}\"';"
        f"$s.WorkingDirectory='{BASE}';$s.Description='Auto-klipotaja panelis';$s.Save()"
    )
    r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                       capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        return False, (r.stderr or "PowerShell kļūda").strip()[:200]
    return True, ""


def open_folder(path):
    path.mkdir(exist_ok=True)
    if IS_WIN:
        os.startfile(str(path))  # noqa
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


# ------------------------------------------------------------------ HTTP serveris
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _host_ok(self):
        host = (self.headers.get("Host") or "").lower()
        return host in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8") or "{}")

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, "forbidden", "text/plain")
        path, _, query = self.path.partition("?")
        if path == "/":
            return self._send(200, PAGE.replace("__TOKEN__", TOKEN), "text/html")
        if not path.startswith("/api/"):
            return self._send(404, "not found", "text/plain")
        if self.headers.get("X-Token") != TOKEN:
            return self._json({"error": "bad token"}, 403)
        if path == "/api/state":
            return self._json({
                "running": RUNNER.running(), "label": RUNNER.label,
                "uptime": int(time.time() - RUNNER.started) if RUNNER.running() else 0,
                "restarts": RUNNER.restarts, "auto_restart": RUNNER.auto_restart,
                "waiting_restart": RUNNER.waiting_restart,
                "script_ok": SCRIPT.exists(), "config_ok": CONFIG.exists(),
            })
        if path == "/api/log":
            since = 0
            for part in query.split("&"):
                if part.startswith("since="):
                    since = int(part[6:] or 0)
            total, lines = RUNNER.get_lines(since)
            return self._json({"total": total, "lines": lines})
        if path == "/api/config":
            cfg = load_config()
            return self._json({
                "config": masked(cfg),
                "disabled": cfg.get("streamers_disabled", []) or [],
            })
        if path == "/api/clips":
            return self._json({"clips": list_clips()})
        return self._json({"error": "unknown"}, 404)

    def do_POST(self):
        if not self._host_ok():
            return self._send(403, "forbidden", "text/plain")
        if self.headers.get("X-Token") != TOKEN:
            return self._json({"error": "bad token"}, 403)
        path = self.path
        try:
            data = self._body()
        except Exception:
            return self._json({"ok": False, "error": "bad json"}, 400)
        try:
            if path == "/api/start":
                ok, err = RUNNER.start([], "Klipošana / Clipping", bool(data.get("auto_restart")))
                return self._json({"ok": ok, "error": err})
            if path == "/api/stop":
                RUNNER.stop()
                return self._json({"ok": True})
            if path in ("/api/test", "/api/campreview"):
                if RUNNER.running():
                    return self._json({"ok": False,
                                       "error": "Vispirms aptur klipošanu / Stop clipping first"})
                target = str(data.get("streamer", "")).strip()
                if path == "/api/test":
                    if ":" not in target:
                        return self._json({"ok": False, "error": "Izvēlies straumētāju / Pick a streamer"})
                    ok, err = RUNNER.start(["--test", target], f"Tests {target}")
                else:
                    ok, err = RUNNER.start(["--cam-preview", target or "all"],
                                           f"Kameras pārbaude {target or 'all'}")
                return self._json({"ok": ok, "error": err})
            if path == "/api/shortcut":
                ok, err = make_shortcut()
                return self._json({"ok": ok, "error": err})
            if path == "/api/openclips":
                open_folder(CLIPS)
                return self._json({"ok": True})
            if path == "/api/config":
                cfg = load_config()
                part = data.get("config", {}) or {}
                part.pop("streamers", None)
                part.get("telegram", {}).pop("_token_set", None)
                new_token = (part.get("telegram", {}) or {}).pop("bot_token", None)
                deep_merge(cfg, part)
                if new_token and new_token.strip():
                    cfg.setdefault("telegram", {})["bot_token"] = new_token.strip()
                if "streamers" in data:
                    cfg["streamers"] = [clean_streamer(s) for s in data["streamers"] if s.get("name")]
                if "disabled" in data:
                    cfg["streamers_disabled"] = [clean_streamer(s) for s in data["disabled"] if s.get("name")]
                save_config(cfg)
                return self._json({"ok": True, "running": RUNNER.running()})
            if path == "/api/telegram_test":
                tg = load_config().get("telegram", {})
                tok = str(tg.get("bot_token", ""))
                if not tok or "IELIEC" in tok:
                    return self._json({"ok": False, "error": "Nav bota tokena / No bot token"})
                r = requests.get(f"https://api.telegram.org/bot{tok}/sendMessage",
                                 params={"chat_id": tg.get("chat_id"), "text": "✅ Panelis: bots strādā!"},
                                 timeout=20)
                desc = ""
                try:
                    desc = r.json().get("description", "")
                except Exception:
                    pass
                return self._json({"ok": r.ok, "status": r.status_code, "error": desc})
            if path == "/api/quit":
                RUNNER.stop()
                self._json({"ok": True})
                threading.Thread(target=lambda: (time.sleep(0.5), SERVER.shutdown()), daemon=True).start()
                return
        except Exception as e:  # nekad nenogāzt serveri
            return self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)
        return self._json({"error": "unknown"}, 404)


# ------------------------------------------------------------------ lapa
PAGE = r'''<!doctype html>
<html lang="lv"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Auto-klipotājs</title>
<style>
:root{--bg:#f4f5f8;--card:#fff;--text:#1b2130;--muted:#69718a;--line:#e2e5ee;--accent:#6a4df4;--accent2:#5638de;--ok:#16915a;--err:#d6402f;--warn:#b97d0a;--logbg:#0e1220;--logtext:#d7dcec;--input:#fff}
@media (prefers-color-scheme:dark){:root{--bg:#0f1220;--card:#181c2e;--text:#e8ebf6;--muted:#97a0bd;--line:#2a3050;--accent:#8a73ff;--accent2:#a08cff;--ok:#3ecf8e;--err:#ff6b5b;--warn:#f0b445;--logbg:#080a14;--logtext:#d7dcec;--input:#11142a}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
header{display:flex;align-items:center;gap:14px;padding:14px 22px;background:var(--card);border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5;flex-wrap:wrap}
h1{font-size:19px;margin:0;letter-spacing:.2px}
.pill{padding:4px 12px;border-radius:99px;font-size:13px;font-weight:600;background:var(--line);color:var(--muted)}
.pill.on{background:rgba(22,145,90,.15);color:var(--ok)}
.pill.wait{background:rgba(185,125,10,.18);color:var(--warn)}
.sp{flex:1}
nav{display:flex;gap:4px;padding:10px 22px 0;max-width:1100px;margin:0 auto}
nav button{background:none;border:0;padding:10px 16px;font:inherit;color:var(--muted);cursor:pointer;border-bottom:3px solid transparent;font-weight:600}
nav button.on{color:var(--accent);border-color:var(--accent)}
main{max-width:1100px;margin:0 auto;padding:16px 22px 60px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px 20px;margin-bottom:16px}
.card h2{font-size:15px;margin:0 0 12px;text-transform:uppercase;letter-spacing:.6px;color:var(--muted)}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
button.b{font:inherit;font-weight:600;border:1px solid var(--line);background:var(--card);color:var(--text);padding:9px 16px;border-radius:10px;cursor:pointer}
button.b:hover{border-color:var(--accent)}
button.b:disabled{opacity:.45;cursor:not-allowed}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
button.primary:hover{background:var(--accent2)}
button.danger{color:var(--err)}
button.big{padding:13px 28px;font-size:16px}
input,select{font:inherit;color:var(--text);background:var(--input);border:1px solid var(--line);border-radius:8px;padding:7px 10px;min-width:0}
input[type=checkbox]{width:18px;height:18px;accent-color:var(--accent)}
input[type=color]{padding:2px;height:34px;width:48px}
label.f{display:flex;flex-direction:column;gap:4px;font-size:13px;color:var(--muted)}
label.f input,label.f select{font-size:15px}
label.ck{display:flex;gap:8px;align-items:center;font-size:14px;color:var(--text)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:12px 14px}
.hint{font-size:12.5px;color:var(--muted);margin-top:8px}
#log{background:var(--logbg);color:var(--logtext);border-radius:10px;padding:12px;height:360px;overflow:auto;font:12.5px/1.5 ui-monospace,Consolas,monospace;white-space:pre-wrap;word-break:break-word}
#log div.pik{color:#ffd166;font-weight:700}
#log div.ok{color:#5ee0a0}
#log div.err{color:#ff7b6b}
#log div.mut{color:#7f89a8}
#log div.pnl{color:#8fb4ff}
table{width:100%;border-collapse:collapse}
th{font-size:12px;text-transform:uppercase;letter-spacing:.5px;color:var(--muted);text-align:left;padding:6px 6px}
td{padding:5px 6px;border-top:1px solid var(--line)}
td input,td select{width:100%}
td select.plat{min-width:96px}
.tw{overflow-x:auto}
.toast{position:fixed;right:20px;bottom:20px;background:var(--text);color:var(--bg);padding:11px 18px;border-radius:10px;opacity:0;transition:.25s;pointer-events:none;z-index:9;max-width:380px}
.toast.show{opacity:1}
.toast.err{background:var(--err);color:#fff}
.clip{display:flex;justify-content:space-between;padding:6px 0;border-top:1px solid var(--line);font-size:13.5px}
.clip:first-of-type{border-top:0}
.muted{color:var(--muted)}
.lang{font-weight:700;letter-spacing:.5px}
.banner{background:rgba(185,125,10,.15);border:1px solid var(--warn);color:var(--text);padding:10px 14px;border-radius:10px;margin-bottom:14px;font-size:14px}
</style></head>
<body>
<header>
  <h1>🎬 Auto-klipotājs</h1>
  <span id="pill" class="pill"></span>
  <span class="sp"></span>
  <button class="b" id="shortbtn"></button>
  <button class="b lang" id="langbtn"></button>
  <button class="b danger" id="quitbtn"></button>
</header>
<nav id="nav"></nav>
<main>
  <section id="tab-run"></section>
  <section id="tab-streamers" hidden></section>
  <section id="tab-settings" hidden></section>
</main>
<div id="toast" class="toast"></div>
<script>
const TOKEN="__TOKEN__";
let LANG=localStorage.getItem("lang")||"lv";
const T={
 title:["Auto-klipotājs","Auto-clipper"],
 tabRun:["Vadība","Control"],tabStr:["Straumētāji","Streamers"],tabSet:["Iestatījumi","Settings"],
 running:["Darbojas","Running"],stopped:["Apturēts","Stopped"],restarting:["Pārstartējas…","Restarting…"],
 quit:["Aizvērt programmu","Quit program"],
 shortcut:["🖥 Saīsne uz darbvirsmu","🖥 Desktop shortcut"],shortok:["Saīsne izveidota darbvirsmā ✓","Desktop shortcut created ✓"],
 start:["▶ Sākt klipošanu","▶ Start clipping"],stop:["■ Apturēt","■ Stop"],
 autorestart:["Pārstartēt automātiski, ja apstājas","Restart automatically if it stops"],
 uptime:["Darbojas","Uptime"],restarts:["pārstartēšanas","restarts"],
 tools:["Rīki","Tools"],testclip:["Testa klips","Test clip"],camprev:["Kameras pārbaude (kadrs uz Telegram)","Camera check (frame to Telegram)"],
 allstr:["Visi straumētāji","All streamers"],pick:["Izvēlies…","Pick…"],
 tgtest:["Telegram tests","Telegram test"],openclips:["📂 Atvērt klipu mapi","📂 Open clips folder"],
 log:["Žurnāls","Log"],autoscroll:["Ritināt automātiski","Auto-scroll"],clearlog:["Notīrīt skatu","Clear view"],
 important:["Tikai svarīgais","Important only"],
 recent:["Pēdējie klipi","Recent clips"],noclips:["Vēl nav klipu","No clips yet"],
 needcfg:["config.yaml nav atrasts šajā mapē. Nokopē config.yaml blakus šim failam.","config.yaml not found in this folder."],
 needscript:["autoclip.py nav atrasts šajā mapē.","autoclip.py not found in this folder."],
 strTitle:["Straumētāju saraksts","Streamer list"],
 colOn:["Aktīvs","Active"],colPlat:["Platforma","Platform"],colName:["Vārds / kanāls","Name / channel"],
 colMin:["Min. ziņas","Min. messages"],colMul:["Reizinātājs","Multiplier"],colBase:["Min. bāzes ātrums","Min. base rate"],
 colCam:["Kamera (auto vai x,y,w,h)","Camera (auto or x,y,w,h)"],
 addStr:["+ Pievienot straumētāju","+ Add streamer"],save:["💾 Saglabāt","💾 Save"],
 strHint:["Tukšie lauki izmanto noklusējuma vērtības no iestatījumiem. Kamera: atstāj tukšu vai ieraksti auto, lai atrod seju pats; vai ieraksti 4 skaitļus (x, y, platums, augstums no 0 līdz 1). Neaktīvie straumētāji tiek saglabāti, bet netiek klipoti.",
  "Empty fields use the defaults from Settings. Camera: leave empty or type auto to find the face automatically, or enter 4 numbers (x, y, width, height from 0 to 1). Inactive streamers are kept but not clipped."],
 saved:["Saglabāts","Saved"],savedRestart:["Saglabāts. Pārstartē klipošanu, lai izmaiņas stātos spēkā.","Saved. Restart clipping for changes to take effect."],
 token:["Bota tokens (no @BotFather)","Bot token (from @BotFather)"],tokenSet:["Tokens ir saglabāts. Ieraksti jaunu tikai, ja gribi to nomainīt.","A token is saved. Enter a new one only to replace it."],
 tokenNone:["Tokens vēl nav ierakstīts.","No token saved yet."],
 camHint:["auto vai 4 skaitļi (x,y,w,h)","auto or 4 numbers (x,y,w,h)"],
 scoreHint:["Svari ir sākuma minējumi. Min. vērtējums 0 = sūtīt visus klipus.","Weights are starting guesses. Min score 0 = send every clip."],
 err:["Kļūda","Error"],busy:["Jau darbojas","Already running"],
 confirmQuit:["Aizvērt paneli un apturēt klipošanu?","Close the panel and stop clipping?"],
 closed:["Panelis aizvērts. Vari aizvērt šo logu.","Panel closed. You can close this window."],
 tgok:["Telegram: ziņa nosūtīta ✓","Telegram: message sent ✓"],
};
const t=k=>(T[k]||[k,k])[LANG==="lv"?0:1];

// Iestatījumu shēma: [ceļš, [lv, en], tips, papildu]
const SCHEMA=[
 {g:["Telegram","Telegram"],f:[
  ["telegram.chat_id",["Tavs chat ID","Your chat ID"],"text"]]},
 {g:["Pīķu noteikšana (noklusējums)","Spike detection (defaults)"],f:[
  ["detection.window_seconds",["Loga garums (s)","Window (s)"],"num"],
  ["detection.baseline_seconds",["Normas mērījuma garums (s)","Baseline length (s)"],"num"],
  ["detection.multiplier",["Reizinātājs virs normas","Multiplier above normal"],"num",{step:0.1}],
  ["detection.min_messages",["Min. ziņas logā","Min. messages in window"],"num"],
  ["detection.min_baseline_rate",["Min. normas ātrums (ziņas/s)","Min. baseline (msg/s)"],"num",{step:0.1}],
  ["detection.cooldown_seconds",["Pauze starp klipiem (s)","Cooldown between clips (s)"],"num"],
  ["offline_check_seconds",["Offline pārbaude ik pēc (s)","Offline check every (s)"],"num"]]},
 {g:["Atslēgvārdi čatā","Chat keywords"],f:[
  ["detection.keywords.enabled",["Atslēgvārdu noteikšana","Keyword detection"],"bool"],
  ["detection.keywords.clip_min_messages",["“clip it / clip that” ziņas","“clip it / clip that” messages"],"num"],
  ["detection.keywords.iwh_min_messages",["“I was here” ziņas","“I was here” messages"],"num"],
  ["detection.keywords.glitch_min_messages",["glitch/bug ziņas","glitch/bug messages"],"num"],
  ["detection.keywords.hype_min_messages",["hype ziņas (lmao/omg/🔥)","hype messages (lmao/omg/🔥)"],"num"]]},
 {g:["Klipa garums un krātuve","Clip length and storage"],f:[
  ["clip.pre_seconds",["Sekundes pirms pīķa","Seconds before spike"],"num"],
  ["clip.post_seconds",["Sekundes pēc pīķa","Seconds after spike"],"num"],
  ["clip.max_post_seconds",["Maks. sekundes pēc pīķa (kamēr čats karsts)","Max seconds after spike (while chat is hot)"],"num"],
  ["clip.extend_while_hot",["Pagarināt klipu, kamēr čats ir aktīvs","Extend clip while chat is active"],"bool"],
  ["post_text",["Teksta paraugs publicēšanai ({name}, {tag})","Post text template ({name}, {tag})"],"text"],
  ["clip.smart_trim",["Apgriezt klipa sākumu pie notikuma","Trim the clip start toward the key moment"],"bool"],
  ["clip.trim_lead_seconds",["Sekundes pirms notikuma","Seconds before the key moment"],"num"],
  ["clip.trim_tail_seconds",["Sekundes pēc notikuma","Seconds after the key moment"],"num"],
  ["clip.max_age_hours",["Dzēst klipus vecākus par (h)","Delete clips older than (h)"],"num"],
  ["clip.max_total_gb",["Klipu mapes limits (GB)","Clips folder limit (GB)"],"num",{step:0.5}],
  ["quality",["Ieraksta kvalitāte","Recording quality"],"text"],
  ["clip.preset",["Renderēšanas ātrums","Render speed"],"sel",{opts:[["ultrafast","ultrafast (ātrākais)"],["superfast","superfast"],["veryfast","veryfast"],["faster","faster"],["fast","fast"],["medium","medium (lēnāks, labāks)"]]}],
  ["clip.crf",["Video kvalitāte (CRF, zemāks = labāks)","Video quality (CRF, lower = better)"],"num"],
  ["wake_messages",["Pamodināt offline straumi pie ziņām/10 s","Wake offline stream at msgs/10 s"],"num"]]},
 {g:["Izkārtojums","Layout"],f:[
  ["montage.layout",["Izkārtojums","Layout"],"sel",{opts:[["halves","kamera augšā + spēle apakšā / cam top + game bottom"],["split","ar atstarpēm / with gaps"],["full","viss kadrs / full frame"]]}],
  ["montage.split.cam_height",["Kameras bloka augstums (px no 1920)","Camera block height (px of 1920)"],"num"],
  ["montage.split.game_focus_x",["Spēles centrs (0–1)","Game focus (0–1)"],"num",{step:0.05}],
  ["montage.split.cam",["Noklusējuma kamera","Default camera"],"cam"],
  ["montage.split.auto_zoom",["Auto kameras tuvinājums","Auto camera zoom"],"num",{step:0.1}]]},
 {g:["Subtitri","Subtitles"],f:[
  ["montage.subtitles.enabled",["Subtitri ieslēgti","Subtitles on"],"bool"],
  ["montage.subtitles.karaoke",["Karaoke (vārds iekrāsojas)","Karaoke (word highlight)"],"bool"],
  ["montage.subtitles.highlight_color",["Izcēluma krāsa","Highlight color"],"color"],
  ["montage.subtitles.font_size",["Fonta izmērs","Font size"],"num"],
  ["montage.subtitles.model",["Whisper modelis","Whisper model"],"sel",{opts:[["tiny","tiny (ātrs)"],["base","base"],["small","small"],["medium","medium (precīzs)"]]}],
  ["montage.subtitles.language",["Valoda (tukšs = auto)","Language (empty = auto)"],"text"],
  ["montage.profanity.censor",["Cenzēt lamuvārdus","Censor profanity"],"bool"],
  ["montage.profanity.extra",["Papildu vārdi cenzūrai (ar komatiem)","Extra censored words (comma-separated)"],"list"]]},
 {g:["Logo un uzraksts","Logo and disclaimer"],f:[
  ["montage.logo.enabled",["Logo ieslēgts","Logo on"],"bool"],
  ["montage.logo.path",["Logo fails","Logo file"],"text"],
  ["montage.logo.width",["Logo platums (px)","Logo width (px)"],"num"],
  ["montage.logo.opacity",["Caurspīdīgums (0–1)","Opacity (0–1)"],"num",{step:0.05}],
  ["montage.logo.corner",["Logo stūris","Logo corner"],"sel",{opts:[["top-right","top-right"],["top-left","top-left"],["bottom-right","bottom-right"],["bottom-left","bottom-left"]]}],
  ["montage.disclaimer.enabled",["Uzraksts “izdomāts saturs”","“Fictional content” text"],"bool"],
  ["montage.disclaimer.text",["Uzraksta teksts","Disclaimer text"],"text"],
  ["montage.disclaimer.seconds",["Uzraksts redzams (s, 0 = visu klipu)","Disclaimer visible for (s, 0 = whole clip)"],"num"]]},
 {g:["Uztraukuma vērtējums","Excitement score"],f:[
  ["score.chat",["Svars: čats","Weight: chat"],"num",{step:0.05}],
  ["score.audio",["Svars: skaņa","Weight: sound"],"num",{step:0.05}],
  ["score.speech",["Svars: runa","Weight: speech"],"num",{step:0.05}],
  ["score.min_score",["Min. vērtējums (0 = sūtīt visus)","Min score (0 = send all)"],"num"]]},
];

let CFG={}, STR=[], DIS=[], tokenSet=false;
let logIdx=0, importantOnly=false, autoscroll=true, state={};

const $=s=>document.querySelector(s);
function toast(msg,err){const e=$("#toast");e.textContent=msg;e.className="toast show"+(err?" err":"");clearTimeout(toast.t);toast.t=setTimeout(()=>e.className="toast",3200);}
async function api(path,body){
  const opt=body===undefined?{headers:{"X-Token":TOKEN}}:{method:"POST",headers:{"X-Token":TOKEN,"Content-Type":"application/json"},body:JSON.stringify(body)};
  const r=await fetch(path,opt);return r.json();
}
const getp=(o,p)=>p.split(".").reduce((a,k)=>a==null?undefined:a[k],o);
function setp(o,p,v){const ks=p.split(".");let c=o;ks.slice(0,-1).forEach(k=>{if(typeof c[k]!=="object"||c[k]===null)c[k]={};c=c[k];});c[ks[ks.length-1]]=v;}
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));

function buildNav(){
  const tabs=[["run",t("tabRun")],["streamers",t("tabStr")],["settings",t("tabSet")]];
  const cur=localStorage.getItem("tab")||"run";
  $("#nav").innerHTML=tabs.map(([id,l])=>`<button data-id="${id}" class="${id===cur?"on":""}">${l}</button>`).join("");
  $("#nav").querySelectorAll("button").forEach(b=>b.onclick=()=>showTab(b.dataset.id));
  showTab(cur);
  $("#langbtn").textContent=LANG.toUpperCase()==="LV"?"EN":"LV";
  $("#quitbtn").textContent=t("quit");$("#shortbtn").textContent=t("shortcut");
  document.documentElement.lang=LANG;document.title=t("title");
}
function showTab(id){
  localStorage.setItem("tab",id);
  ["run","streamers","settings"].forEach(x=>$("#tab-"+x).hidden=(x!==id));
  document.querySelectorAll("#nav button").forEach(b=>b.classList.toggle("on",b.dataset.id===id));
}

// ---------------- Vadība
function renderRun(){
  const opts=STR.filter(s=>s.name).map(s=>`<option value="${esc(s.platform)}:${esc(s.name)}">${esc(s.platform)}:${esc(s.name)}</option>`).join("");
  $("#tab-run").innerHTML=`
  <div id="warn"></div>
  <div class="card"><div class="row">
    <button class="b primary big" id="startbtn">${t("start")}</button>
    <button class="b big danger" id="stopbtn">${t("stop")}</button>
    <label class="ck"><input type="checkbox" id="autorst" ${state.auto_restart||localStorage.getItem("autorst")==="1"?"checked":""}>${t("autorestart")}</label>
    <span class="muted" id="upt"></span>
  </div></div>
  <div class="card"><h2>${t("tools")}</h2>
    <div class="row" style="margin-bottom:10px">
      <select id="testsel"><option value="">${t("pick")}</option>${opts}</select>
      <button class="b" id="testbtn">${t("testclip")}</button>
    </div>
    <div class="row" style="margin-bottom:10px">
      <select id="camsel"><option value="all">${t("allstr")}</option>${opts}</select>
      <button class="b" id="cambtn">${t("camprev")}</button>
    </div>
    <div class="row"><button class="b" id="tgbtn">${t("tgtest")}</button>
      <button class="b" id="openbtn">${t("openclips")}</button></div>
  </div>
  <div class="card"><h2>${t("log")}</h2>
    <div class="row" style="margin-bottom:10px">
      <label class="ck"><input type="checkbox" id="asc" ${autoscroll?"checked":""}>${t("autoscroll")}</label>
      <label class="ck"><input type="checkbox" id="imp" ${importantOnly?"checked":""}>${t("important")}</label>
      <button class="b" id="clr">${t("clearlog")}</button>
    </div>
    <div id="log"></div>
  </div>
  <div class="card"><h2>${t("recent")}</h2><div id="clips"></div></div>`;
  $("#startbtn").onclick=async()=>{localStorage.setItem("autorst",$("#autorst").checked?"1":"0");const r=await api("/api/start",{auto_restart:$("#autorst").checked});if(!r.ok)toast(r.error||t("err"),true);poll();};
  $("#stopbtn").onclick=async()=>{await api("/api/stop",{});poll();};
  $("#testbtn").onclick=async()=>{const r=await api("/api/test",{streamer:$("#testsel").value});if(!r.ok)toast(r.error||t("err"),true);poll();};
  $("#cambtn").onclick=async()=>{const r=await api("/api/campreview",{streamer:$("#camsel").value});if(!r.ok)toast(r.error||t("err"),true);poll();};
  $("#tgbtn").onclick=async()=>{const r=await api("/api/telegram_test",{});r.ok?toast(t("tgok")):toast((r.error||"HTTP "+r.status),true);};
  $("#openbtn").onclick=()=>api("/api/openclips",{});
  $("#asc").onchange=e=>autoscroll=e.target.checked;
  $("#imp").onchange=e=>{importantOnly=e.target.checked;const L=$("#log");L.innerHTML="";logIdx=0;};
  $("#clr").onclick=()=>{$("#log").innerHTML="";};
  logIdx=0;
}
function classify(line){
  if(/PĪĶIS/.test(line))return"pik";
  if(/nosūtīts|izdevies|tiešraide, ierakstu|opencv uzstādīts|Lejupielādēts/.test(line))return"ok";
  if(/kļūda|KĻŪDA|Traceback|Error|nav pieejams|neizdevās/i.test(line))return"err";
  if(/nav tiešraidē|gaidu|Tīrīšana/.test(line))return"mut";
  if(/^\[panel\]/.test(line))return"pnl";
  return"";
}
function appendLog(lines){
  const L=$("#log");if(!L)return;
  lines.forEach(l=>{const c=classify(l);if(importantOnly&&!["pik","ok","err","pnl"].includes(c))return;
    const d=document.createElement("div");d.className=c;d.textContent=l;L.appendChild(d);});
  while(L.childElementCount>1500)L.removeChild(L.firstChild);
  if(autoscroll)L.scrollTop=L.scrollHeight;
}
function fmtUp(s){const h=Math.floor(s/3600),m=Math.floor(s%3600/60);return (h?h+" h ":"")+m+" min";}
async function poll(){
  try{
    state=await api("/api/state");
    const p=$("#pill");
    if(state.waiting_restart){p.textContent=t("restarting");p.className="pill wait";}
    else if(state.running){p.textContent=t("running")+(state.label?" · "+state.label:"");p.className="pill on";}
    else{p.textContent=t("stopped");p.className="pill";}
    const sb=$("#startbtn");if(sb){sb.disabled=state.running;$("#stopbtn").disabled=!state.running;
      ["testbtn","cambtn"].forEach(i=>$("#"+i).disabled=state.running);
      $("#upt").textContent=state.running?`${t("uptime")}: ${fmtUp(state.uptime)}`+(state.restarts?` · ${state.restarts} ${t("restarts")}`:""):"";
      const w=[];if(!state.script_ok)w.push(t("needscript"));if(!state.config_ok)w.push(t("needcfg"));
      $("#warn").innerHTML=w.map(x=>`<div class="banner">${esc(x)}</div>`).join("");}
    const r=await api("/api/log?since="+logIdx);logIdx=r.total;appendLog(r.lines);
  }catch(e){const p=$("#pill");p.textContent="⚠";p.className="pill";}
}
async function refreshClips(){
  const r=await api("/api/clips");const el=$("#clips");if(!el)return;
  el.innerHTML=r.clips.length?r.clips.map(c=>`<div class="clip"><span>${esc(c.name)}</span><span class="muted">${c.mb} MB · ${c.time}</span></div>`).join(""):`<span class="muted">${t("noclips")}</span>`;
}

// ---------------- Straumētāji
function camToText(c){return Array.isArray(c)?c.join(", "):(c||"");}
function renderStreamers(){
  const KNOWN=["platform","name","min_messages","multiplier","min_baseline_rate","cam","_on"];
  const extraOf=s=>Object.fromEntries(Object.entries(s).filter(([k])=>!KNOWN.includes(k)));
  const all=[...STR.map(s=>({...s,_on:true})),...DIS.map(s=>({...s,_on:false}))];
  window._rows=all;
  const rows=all.map((s,i)=>`<tr data-i="${i}" data-extra="${esc(JSON.stringify(extraOf(s)))}">
   <td><input type="checkbox" class="on" ${s._on?"checked":""}></td>
   <td><select class="plat">${["twitch","kick","youtube"].map(p=>`<option ${p===s.platform?"selected":""}>${p}</option>`).join("")}</select></td>
   <td><input class="name" value="${esc(s.name)}"></td>
   <td><input class="min" type="number" value="${s.min_messages??""}"></td>
   <td><input class="mul" type="number" step="0.1" value="${s.multiplier??""}"></td>
   <td><input class="base" type="number" step="0.1" value="${s.min_baseline_rate??""}"></td>
   <td><input class="cam" value="${esc(camToText(s.cam))}" placeholder="auto"></td>
   <td><button class="b danger del">✕</button></td></tr>`).join("");
  $("#tab-streamers").innerHTML=`<div class="card"><h2>${t("strTitle")}</h2>
   <div class="tw"><table><thead><tr><th>${t("colOn")}</th><th>${t("colPlat")}</th><th>${t("colName")}</th><th>${t("colMin")}</th><th>${t("colMul")}</th><th>${t("colBase")}</th><th>${t("colCam")}</th><th></th></tr></thead><tbody id="strbody">${rows}</tbody></table></div>
   <div class="row" style="margin-top:14px"><button class="b" id="addstr">${t("addStr")}</button><button class="b primary" id="savestr">${t("save")}</button></div>
   <div class="hint">${t("strHint")}</div></div>`;
  $("#addstr").onclick=()=>{collectStreamers();STR.push({platform:"twitch",name:""});renderStreamers();renderRun();};
  $("#savestr").onclick=saveAll;
  document.querySelectorAll("#strbody .del").forEach(b=>b.onclick=e=>{e.target.closest("tr").remove();});
}
function parseCam(txt){
  txt=(txt||"").trim();if(!txt||txt.toLowerCase()==="auto")return undefined;
  const p=txt.split(/[,; ]+/).map(Number);return(p.length===4&&p.every(x=>!isNaN(x)))?p:undefined;
}
function collectStreamers(){
  const on=[],off=[];
  document.querySelectorAll("#strbody tr").forEach(tr=>{
    let extra={};try{extra=JSON.parse(tr.dataset.extra||"{}");}catch(e){}
    const s={platform:tr.querySelector(".plat").value,name:tr.querySelector(".name").value.trim(),...extra};
    const num=(c,f)=>{const v=tr.querySelector(c).value;if(v!=="")s[f]=Number(v);};
    num(".min","min_messages");num(".mul","multiplier");num(".base","min_baseline_rate");
    const cam=parseCam(tr.querySelector(".cam").value);if(cam)s.cam=cam;
    if(!s.name)return;(tr.querySelector(".on").checked?on:off).push(s);
  });
  STR=on;DIS=off;
}

// ---------------- Iestatījumi
function field(p,label,type,extra){
  const v=getp(CFG,p);const id="f_"+p.replace(/\./g,"_");extra=extra||{};
  const L=label[LANG==="lv"?0:1];
  if(type==="bool")return`<label class="ck"><input type="checkbox" data-p="${p}" data-t="bool" ${v?"checked":""}>${L}</label>`;
  let inner;
  if(type==="sel")inner=`<select data-p="${p}" data-t="sel">${extra.opts.map(([k,l])=>`<option value="${k}" ${k===v?"selected":""}>${l}</option>`).join("")}</select>`;
  else if(type==="num")inner=`<input type="number" data-p="${p}" data-t="num" step="${extra.step||1}" value="${v??""}">`;
  else if(type==="color")inner=`<input type="color" data-p="${p}" data-t="color" value="${esc(v||"#ffe600")}">`;
  else if(type==="list")inner=`<input data-p="${p}" data-t="list" value="${esc((v||[]).join(", "))}">`;
  else if(type==="cam")inner=`<input data-p="${p}" data-t="cam" value="${esc(Array.isArray(v)?v.join(", "):(v||"auto"))}" placeholder="${t("camHint")}">`;
  else inner=`<input data-p="${p}" data-t="text" value="${esc(v??"")}">`;
  return`<label class="f">${L}${inner}</label>`;
}
function renderSettings(){
  const tok=`<div class="card"><h2>Telegram</h2><div class="grid">
    <label class="f">${t("token")}<input type="password" id="tok" autocomplete="off" placeholder="${tokenSet?"••••••••••••":""}"></label>
    ${field("telegram.chat_id",["Tavs chat ID","Your chat ID"],"text")}</div>
    <div class="hint">${tokenSet?t("tokenSet"):t("tokenNone")}</div></div>`;
  const rest=SCHEMA.slice(1).map(g=>`<div class="card"><h2>${g.g[LANG==="lv"?0:1]}</h2><div class="grid">${g.f.map(f=>field(f[0],f[1],f[2],f[3])).join("")}</div></div>`).join("");
  $("#tab-settings").innerHTML=tok+rest+`<div class="row"><button class="b primary big" id="saveset">${t("save")}</button></div><div class="hint" style="margin-top:10px">${t("scoreHint")}</div>`;
  $("#saveset").onclick=saveAll;
}
function collectSettings(){
  const out={};
  document.querySelectorAll("#tab-settings [data-p]").forEach(el=>{
    const p=el.dataset.p,ty=el.dataset.t;let v;
    if(ty==="bool")v=el.checked;
    else if(ty==="num"){if(el.value==="")return;v=Number(el.value);}
    else if(ty==="list")v=el.value.split(",").map(x=>x.trim()).filter(Boolean);
    else if(ty==="cam"){const c=parseCam(el.value);v=c||"auto";}
    else if(ty==="text"&&p==="montage.subtitles.language")v=el.value.trim()||null;
    else v=el.value;
    setp(out,p,v);
  });
  const tok=$("#tok");if(tok&&tok.value.trim())setp(out,"telegram.bot_token",tok.value.trim());
  return out;
}
async function saveAll(){
  if(!$("#tab-streamers").hidden||document.querySelector("#strbody"))collectStreamers();
  const body={config:collectSettings(),streamers:STR,disabled:DIS};
  const r=await api("/api/config",body);
  if(r.ok){toast(r.running?t("savedRestart"):t("saved"));await load();}else toast(r.error||t("err"),true);
}

async function load(){
  const r=await api("/api/config");CFG=r.config;STR=(CFG.streamers||[]).map(s=>({...s}));DIS=(r.disabled||[]).map(s=>({...s}));
  tokenSet=!!(CFG.telegram&&CFG.telegram._token_set);
  renderRun();renderStreamers();renderSettings();refreshClips();poll();
}
$("#langbtn").onclick=()=>{LANG=LANG==="lv"?"en":"lv";localStorage.setItem("lang",LANG);buildNav();renderRun();renderStreamers();renderSettings();refreshClips();};
$("#shortbtn").onclick=async()=>{const r=await api("/api/shortcut",{});r.ok?toast(t("shortok")):toast(r.error||t("err"),true);};
$("#quitbtn").onclick=async()=>{if(!confirm(t("confirmQuit")))return;await api("/api/quit",{});document.body.innerHTML=`<p style="padding:40px;font-size:18px">${t("closed")}</p>`;};
buildNav();load();
setInterval(poll,1200);setInterval(refreshClips,8000);
</script></body></html>
'''

SERVER = None


def main():
    global SERVER
    try:
        SERVER = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"Panelis jau darbojas uz portu {PORT}. Atveru logu...")
        open_ui(f"http://127.0.0.1:{PORT}/")
        return
    url = f"http://127.0.0.1:{PORT}/"
    print(f"Auto-klipotāja panelis: {url}")
    print("Aizver šo logu vai spied 'Aizvērt programmu' panelī, lai beigtu.")
    threading.Timer(0.6, lambda: open_ui(url)).start()
    try:
        SERVER.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        RUNNER.stop()


if __name__ == "__main__":
    main()
