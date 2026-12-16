@echo off
setlocal
cd /d "%~dp0"

set "VENV_PYW=%~dp0.venv\Scripts\pythonw.exe"
set "VENV_PY=%~dp0.venv\Scripts\python.exe"

if exist "%VENV_PYW%" (
    start "" "%VENV_PYW%" -m wble_organizer
    exit /b 0
)

echo Setting up WBLE Organizer virtual environment for the first time...
python -m venv "%~dp0.venv"
if errorlevel 1 (
    echo.
    echo [Error] Python 3 was not found on PATH. Install Python 3.11+ from python.org and retry.
    pause
    exit /b 1
)

"%~dp0.venv\Scripts\pip.exe" install -e "%~dp0."
if errorlevel 1 (
    echo.
    echo [Error] Failed to install dependencies. Check your internet connection and retry.
    pause
    exit /b 1
)

start "" "%VENV_PYW%" -m wble_organizer
exit /b 0
