"""Pārbauda, vai Telegram bots var nosūtīt tev ziņu. Palaid: python test_telegram.py"""
from pathlib import Path
import requests
import yaml

cfg = yaml.safe_load((Path(__file__).parent / "config.yaml").read_text(encoding="utf-8"))
tg = cfg["telegram"]
if "IELIEC" in str(tg["bot_token"]):
    raise SystemExit("config.yaml nav ierakstīts bot_token (aizstāj IELIEC_SAVU_TOKENU_SEIT).")
r = requests.get(
    f"https://api.telegram.org/bot{tg['bot_token']}/sendMessage",
    params={"chat_id": tg["chat_id"], "text": "✅ Tests: bots strādā!"},
    timeout=20,
)
print(r.status_code, r.text)
if r.ok:
    print("\nVISS KĀRTĪBĀ - pārbaudi Telegram, jābūt ienākušai ziņai.")
elif r.status_code == 401:
    print("\nTokens nav pareizs. Nokopē to no BotFather un ieliec config.yaml.")
else:
    print("\nJa raksta 'chat not found': atver savu botu Telegram, nospied Start un uzraksti tam ziņu.")
