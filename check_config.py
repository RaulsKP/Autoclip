"""Diagnostika: parāda, ko autoclip nolasa no config.yaml (tokens tiek maskēts)."""
import os
import sys
from pathlib import Path

import yaml

BASE = Path(__file__).parent
cfg_path = BASE / "config.yaml"
print(f"Folderis: {BASE}")
print(f"config.yaml: {'ir' if cfg_path.exists() else 'NAV atrasts!'}")
if not cfg_path.exists():
    print("Palaid install_windows.bat velreiz, lai izveido config.yaml.")
    input("Nospied Enter, lai aizvertu...")
    sys.exit(1)
try:
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
except Exception as e:
    print(f"KŁŪDA: config.yaml nav derīgs YAML: {e}")
    print("Parasti vainīgas ir pēdiņas vai atstarpes - salīdzini ar config.example.yaml.")
    input("Nospied Enter, lai aizvertu...")
    sys.exit(1)

tg = cfg.get("telegram", {}) or {}
token = str(tg.get("bot_token", "")).strip()
if token.startswith("${") and token.endswith("}"):
    env = os.environ.get(token[2:-1], "")
    print(f"bot_token: norāde uz vides mainīgo {token} -> "
          f"{'ir iestādīts' if env else 'VIDES MAINĪGAIS NAV IESTĀDĪTS'}")
    token = env
if not token:
    print("bot_token: TUKŠS - skripts tāpēc apstājas!")
    print("Atver config.yaml un ieliec tokenu no @BotFather (rinda bot_token: \"...\").")
elif "IELIEC" in token or token == "123456:ABC-DEF...":
    print("bot_token: vēl joprojām paraugs - nav nomainīts uz īstu tokenu!")
elif ":" not in token:
    print("bot_token: izskatās nepareizs (tokenu formāts ir '123456:AAExxx...')")
else:
    print(f"bot_token: izskatās OK ({token[:8]}...{token[-4:]})")

print(f"chat_id: {tg.get('chat_id', 'NAV!')}")
det = cfg.get("detection", {})
print(f"detection: {'ir' if det else 'NAV'}; streamers: {len(cfg.get('streamers', []))}")
if token and ":" in token:
    try:
        import requests
        r = requests.get(f"https://api.telegram.org/bot{token}/getMe", timeout=10).json()
        if r.get("ok"):
            print(f"Telegram tests: OK, bota vārds: @{r['result']['username']}")
        else:
            print(f"Telegram tests: NEIZDEVĀS - {r.get('description', 'nezināma kļūda')}")
            print("Pārbaudi, vai tokens nokopēts pilnībā un bez atstarpēm.")
    except Exception as e:
        print(f"Telegram tests: nav savienojuma ({e})")
input("Nospied Enter, lai aizvertu...")
