#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x ".venv/bin/python" ]; then
  echo "[CoinPilot Lab] 최초 실행 환경을 구성합니다 (.venv 생성 중)..."
  python3 -m venv .venv
  echo "[CoinPilot Lab] 필수 패키지를 설치합니다..."
  .venv/bin/python -m pip install -r requirements.txt
fi

exec .venv/bin/python launcher.py "$@"
