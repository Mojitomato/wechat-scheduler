@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [setup] creating virtual environment...
    python -m venv .venv || goto :error
)
".venv\Scripts\python.exe" -c "import yaml, uiautomation" 2>nul || (
    echo [setup] installing dependencies...
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto :error
)

if "%~1"=="" (
    start "" ".venv\Scripts\pythonw.exe" gui.py
    exit /b
)
".venv\Scripts\python.exe" main.py %*
exit /b

:error
echo Setup failed. Please make sure Python 3.10+ is installed and on PATH.
pause
