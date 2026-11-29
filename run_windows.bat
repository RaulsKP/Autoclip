@echo off
setlocal
chcp 65001 >nul
title Autoclip - darbiba
cd /d "%~dp0"

python autoclip.py
echo.
echo Autoclip apstajas. Palaid velreiz, lai turpinatu.
pause
