@echo off
setlocal
chcp 65001 >nul
title Autoclip uzstadisana
echo === Autoclip uzstadisana ===
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo Python nav atrasts. Lejupieladeju caur winget...
    winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
    echo.
    echo Aizver si loga un palaid install_windows.bat velreiz.
    pause
    exit /b 1
)

where ffmpeg >nul 2>nul
if errorlevel 1 (
    echo ffmpeg nav atrasts. Lejupieladeju caur winget...
    winget install -e --id Gyan.FFmpeg --accept-package-agreements --accept-source-agreements
    echo.
    echo Aizver si logu un palaid install_windows.bat velreiz.
    pause
    exit /b 1
)

echo Uzstadu Python bibliotekas...
python -m pip install --disable-pip-version-check -r "%~dp0requirements.txt"
if errorlevel 1 (
    echo Biblioteku uzstadisana neizdevas.
    pause
    exit /b 1
)

if not exist "%~dp0config.yaml" (
    copy "%~dp0config.example.yaml" "%~dp0config.yaml" >nul
    echo Izveidoju config.yaml no parauga.
)

echo.
echo === Gatavs! ===
echo 1. Atver config.yaml ar Notepad un ieliec Telegram bota tokenu no BotFather
echo    (labakais variants: uzstadi vides mainigo TELEGRAM_TOKEN un config.yaml
echo    atstaj bot_token: "${TELEGRAM_TOKEN}").
echo 2. Palaid test_windows.bat, lai parbauditu.
echo 3. Palaid run_windows.bat, lai klipotu.
echo.
pause
