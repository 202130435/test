#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x ".venv/bin/python" ]; then
  echo "[CoinPilot Lab] 최초 실행 환경을 구성합니다 (.venv 생성 중)..."
  python3 -m venv .venv
fi

if [ ! -f ".venv/.installed" ] || ! .venv/bin/python -c "import ccxt, fastapi, uvicorn, portalocker" >/dev/null 2>&1; then
  rm -f ".venv/.installed"
  echo "[CoinPilot Lab] 필수 패키지를 설치(또는 복구)합니다..."
  .venv/bin/python -m pip install -r requirements.txt
  .venv/bin/python -c "import ccxt, fastapi, uvicorn, portalocker"
  touch ".venv/.installed"
fi

exec .venv/bin/python launcher.py "$@"
