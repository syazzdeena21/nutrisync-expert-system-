@echo off
setlocal
cd /d "%~dp0"
title NutriSync NEWUI - Port 5000
if not exist ".env" (
    echo Missing .env file. Copy .env from your working original NutriSync folder into this folder.
    echo Do not overwrite or modify the original file.
    pause
    exit /b 1
)
if not exist ".venv\Scripts\python.exe" (
    echo Creating the virtual environment...
    py -m venv .venv
    if errorlevel 1 goto failed
)
if not exist ".venv\.nutrisync_dependencies_ready" (
    echo Installing required packages...
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 goto failed
    type nul > ".venv\.nutrisync_dependencies_ready"
)
echo.
".venv\Scripts\python.exe" check_rules.py
if errorlevel 1 goto failed
echo NutriSync NEWUI: http://127.0.0.1:5000
 echo Keep this window open while using NutriSync. Press Ctrl+C to stop.
".venv\Scripts\python.exe" run.py
if errorlevel 1 goto failed
exit /b 0
:failed
echo.
echo Setup or server startup failed. Please review the error above.
pause
exit /b 1
