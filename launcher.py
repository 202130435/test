"""One-click local launcher for CoinPilot Lab web dashboard and paper runner."""

import argparse
import json
import os
from pathlib import Path
import threading
import time
import urllib.error
import urllib.request
import webbrowser

import uvicorn


BASE_DIR = Path(__file__).resolve().parent


def is_server_running(base_url: str, timeout: float = 0.8) -> bool:
    try:
        with urllib.request.urlopen(f"{base_url}/health", timeout=timeout) as response:
            if response.status != 200:
                return False
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
            return (
                isinstance(payload, dict)
                and payload.get("status") == "ok"
                and payload.get("service") == "coinpilot-lab"
            )
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def open_browser_when_ready(base_url: str, timeout_seconds: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if is_server_running(base_url, timeout=0.5):
            webbrowser.open(base_url)
            return True
        time.sleep(0.15)
    return False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("DASHBOARD_PORT", "8080")),
    )
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("PAPER_DATA_DIR", str(BASE_DIR / "data")),
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not open the web browser automatically.",
    )
    parser.add_argument(
        "--auto-start",
        action="store_true",
        help="Start BTC, ETH, and SOL paper trading immediately on launch.",
    )
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if not 1 <= args.port <= 65535:
        raise ValueError("Port must be between 1 and 65535")

    data_dir = Path(args.data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    os.environ["PAPER_DATA_DIR"] = str(data_dir)
    os.environ.setdefault("PAPER_RUNNER_ENABLED", "true")

    browser_host = "127.0.0.1" if args.host in {"0.0.0.0", "::"} else args.host
    base_url = f"http://{browser_host}:{args.port}"

    if is_server_running(base_url):
        print(f"이미 CoinPilot Lab이 실행 중입니다: {base_url}", flush=True)
        if not args.no_browser:
            webbrowser.open(base_url)
        return 0

    import web_app

    if args.auto_start:
        web_app.runner_manager.start()

    if not args.no_browser:
        threading.Thread(
            target=open_browser_when_ready,
            args=(base_url,),
            name="browser-opener",
            daemon=True,
        ).start()

    print("=" * 62, flush=True)
    print(f"  CoinPilot Lab 대시보드: {base_url}", flush=True)
    print(f"  데이터 저장 경로: {data_dir}", flush=True)
    print("  웹 화면의 [▶ 시작 / ■ 중지] 버튼으로 모의매매를 제어하세요.", flush=True)
    print("  종료하려면 이 창을 닫거나 Ctrl+C를 누르세요.", flush=True)
    print("=" * 62, flush=True)

    try:
        uvicorn.run(
            web_app.app,
            host=args.host,
            port=args.port,
            log_level="warning",
        )
    finally:
        web_app.runner_manager.stop_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
