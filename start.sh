#!/usr/bin/env sh
set -eu

cd "$(dirname "$0")"
VENV_PY=".venv/bin/python"

if [ ! -x "$VENV_PY" ]; then
    echo "[CoinPilot Lab] First run detected: creating virtual environment..."
    python3 -m venv .venv
    "$VENV_PY" -m pip install -r requirements.txt
elif ! "$VENV_PY" -c "import ccxt, fastapi, uvicorn, portalocker, tzdata" >/dev/null 2>&1; then
    echo "[CoinPilot Lab] Updating missing dependencies..."
    "$VENV_PY" -m pip install -r requirements.txt
fi

exec "$VENV_PY" run.py "$@"
