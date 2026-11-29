@echo off
setlocal
chcp 65001 >nul
title Autoclip diagnostika
cd /d "%~dp0"
python check_config.py
