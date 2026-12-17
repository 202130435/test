@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

set "VENV_PY=.venv\Scripts\python.exe"

if not exist "%VENV_PY%" (
    echo [CoinPilot Lab] First run detected: setting up Python virtual environment...
    where py >nul 2>nul
    if %errorlevel%==0 (
        py -3.12 -m venv .venv 2>nul
        if errorlevel 1 py -3 -m venv .venv
    ) else (
        python -m venv .venv
    )
    if not exist "%VENV_PY%" (
        echo [ERROR] Python 3.12 is required. Download from https://www.python.org/downloads/
        pause
        exit /b 1
    )
    echo [CoinPilot Lab] Installing dependencies...
    "%VENV_PY%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Failed to install dependencies.
        pause
        exit /b 1
    )
) else (
    "%VENV_PY%" -c "import ccxt, fastapi, uvicorn, portalocker, tzdata" >nul 2>nul
    if errorlevel 1 (
        echo [CoinPilot Lab] Updating missing dependencies...
        "%VENV_PY%" -m pip install -r requirements.txt
        if errorlevel 1 (
            echo [ERROR] Failed to install dependencies.
            pause
            exit /b 1
        )
    )
)

"%VENV_PY%" run.py %*
if errorlevel 1 (
    echo.
    pause
)
