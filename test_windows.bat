@echo off
setlocal
chcp 65001 >nul
title Autoclip tests
cd /d "%~dp0"

python test_telegram.py
echo.
set /p STREAMER="Ieraksti straumetaju, kas TAGAD ir tiesraide (piem. twitch:kaicenat): "
if "%STREAMER%"=="" set STREAMER=twitch:kaicenat

echo.
echo Testa klips (~40 s ieraksts + montaza; pirmoreiz lejupielade Whisper modeli, var aiznemt vairakas minutes)...
python autoclip.py --test %STREAMER%
echo.
echo Ja klips atnaca uz Telegram, vari palaist run_windows.bat.
pause
