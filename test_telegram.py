"""Pārbauda, vai Telegram bots var nosūtīt tev ziņu. Palaid: python test_telegram.py"""
import os
from pathlib import Path

import requests
import yaml

cfg = yaml.safe_load((Path(__file__).parent / "config.yaml").read_text(encoding="utf-8"))
tg = cfg["telegram"]
token = str(tg["bot_token"]).strip()
if token.startswith("${") and token.endswith("}"):
    token = os.environ.get(token[2:-1], "")
token = token or os.environ.get("TELEGRAM_TOKEN", "")
if not token or "IELIEC" in token:
    raise SystemExit(
        "Nav bota tokena. Ieliec to config.yaml (telegram.bot_token) vai "
        "vides mainīgajā TELEGRAM_TOKEN."
    )
r = requests.get(
    f"https://api.telegram.org/bot{token}/sendMessage",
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
