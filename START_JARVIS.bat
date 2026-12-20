@echo off
setlocal
title J.A.R.V.I.S. Launcher

set "VENV_PY=%~dp0backend\.venv\Scripts\python.exe"
if not exist "%VENV_PY%" set "VENV_PY=python"

echo Starting J.A.R.V.I.S. Backend (port 8000)...
start "JARVIS Backend" /min cmd /k "cd /d "%~dp0backend" && "%VENV_PY%" -m uvicorn main:app --port 8000"

echo Starting J.A.R.V.I.S. Frontend (port 5500)...
start "JARVIS Frontend" /min cmd /k "cd /d "%~dp0frontend" && "%VENV_PY%" -m http.server 5500 --bind 127.0.0.1"

timeout /t 2 /nobreak >nul
start "" "http://127.0.0.1:5500/"

exit /b 0
