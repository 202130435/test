@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

title CoinPilot Lab

if not exist ".venv\Scripts\python.exe" (
    echo [CoinPilot Lab] 최초 실행 환경을 구성합니다 (.venv 생성 중)...
    where py >nul 2>nul
    if %errorlevel% equ 0 (
        py -3.12 -m venv .venv 2>nul || py -3 -m venv .venv
    ) else (
        python -m venv .venv
    )
    if not exist ".venv\Scripts\python.exe" (
        echo [오류] Python 3.12 이상이 설치되어 있지 않습니다. https://www.python.org 에서 설치해 주세요.
        pause
        exit /b 1
    )
)

set "NEED_INSTALL=0"
if not exist ".venv\.installed" set "NEED_INSTALL=1"
if "%NEED_INSTALL%"=="0" (
    ".venv\Scripts\python.exe" -c "import ccxt, fastapi, uvicorn, portalocker" >nul 2>nul
    if %errorlevel% neq 0 set "NEED_INSTALL=1"
)

if "%NEED_INSTALL%"=="1" (
    if exist ".venv\.installed" del /f /q ".venv\.installed"
    echo [CoinPilot Lab] 필수 패키지를 설치(또는 복구)합니다...
    ".venv\Scripts\python.exe" -m pip install --upgrade pip >nul
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if %errorlevel% neq 0 (
        echo [오류] 패키지 설치에 실패했습니다. 네트워크 연결을 확인해 주세요.
        pause
        exit /b 1
    )
    ".venv\Scripts\python.exe" -c "import ccxt, fastapi, uvicorn, portalocker" >nul 2>nul
    if %errorlevel% neq 0 (
        echo [오류] 핵심 패키지 확인에 실패했습니다. .venv 폴더를 삭제한 뒤 다시 시도해 주세요.
        pause
        exit /b 1
    )
    echo ok>".venv\.installed"
)

".venv\Scripts\python.exe" launcher.py %*
if %errorlevel% neq 0 (
    echo.
    echo [오류] 프로그램이 비정상 종료되었습니다. 위 메시지를 확인해 주세요.
    pause
    exit /b 1
)
