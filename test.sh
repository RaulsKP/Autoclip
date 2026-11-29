#!/usr/bin/env bash
# Lietojums: ./test.sh twitch:kaicenat
python3 test_telegram.py
python3 autoclip.py --test "$@"
