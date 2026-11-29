#!/usr/bin/env bash
# Linux / macOS uzstadisana
set -e
command -v ffmpeg >/dev/null || { echo "Uzstadi ffmpeg (sudo apt install ffmpeg  vai  brew install ffmpeg)"; exit 1; }
python3 -m pip install -r requirements.txt
echo "Gatavs. Ieraksti tokenu config.yaml, tad: python3 test_telegram.py"
