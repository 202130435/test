@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

title CoinPilot Lab

if not exist ".venv\Scripts\python.exe" (
    echo [CoinPilot Lab] Setting up virtual environment ^(.venv^)...
    where py >nul 2>nul
    if not errorlevel 1 (
        py -3.12 -m venv .venv 2>nul || py -3 -m venv .venv
    ) else (
        python -m venv .venv
    )
    if not exist ".venv\Scripts\python.exe" (
        echo [ERROR] Python 3.12+ is required. Download from https://www.python.org
        pause
        exit /b 1
    )
)

set "NEED_INSTALL=0"
if not exist ".venv\.installed" set "NEED_INSTALL=1"
if "%NEED_INSTALL%"=="0" (
    ".venv\Scripts\python.exe" -c "import ccxt, fastapi, uvicorn, portalocker" >nul 2>nul
    if errorlevel 1 set "NEED_INSTALL=1"
)

if "%NEED_INSTALL%"=="1" (
    if exist ".venv\.installed" del /f /q ".venv\.installed"
    echo [CoinPilot Lab] Installing required packages...
    ".venv\Scripts\python.exe" -m pip install --upgrade pip >nul
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Failed to install packages. Check network connection.
        pause
        exit /b 1
    )
    ".venv\Scripts\python.exe" -c "import ccxt, fastapi, uvicorn, portalocker" >nul 2>nul
    if errorlevel 1 (
        echo [ERROR] Core package check failed. Delete .venv and retry.
        pause
        exit /b 1
    )
    echo ok>".venv\.installed"
)

".venv\Scripts\python.exe" launcher.py %*
if errorlevel 1 (
    echo.
    echo [ERROR] CoinPilot Lab exited abnormally. Check the output above.
    pause
    exit /b 1
)
