"""Unified one-command launcher for CoinPilot Lab.

Starts the BTC/ETH/SOL paper-trading collectors and the read-only web dashboard
from a single console window, opens the browser automatically, and shuts down
every child process cleanly on Ctrl+C.

Usage:
    python run.py                   # Live Binance public-data paper trading + dashboard (port 8080)
    python run.py --dashboard-only  # Open dashboard only for existing data/ (offline-safe)
    python run.py --demo            # Generate real-engine scenario DB in demo_data/ + dashboard (port 8081)
"""

from __future__ import annotations

import argparse
import contextlib
import io
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import types
import urllib.error
import urllib.request
import webbrowser

ROOT = Path(__file__).resolve().parent

DEFAULT_COLLECTORS = (
    ("BTC", "BTC/USDT:USDT", "btc-v1.sqlite3"),
    ("ETH", "ETH/USDT:USDT", "eth-v1.sqlite3"),
    ("SOL", "SOL/USDT:USDT", "sol-v1.sqlite3"),
)


def _port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((host, port)) == 0


def _wait_for_health(url: str, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as response:
                if response.status == 200:
                    return True
        except (OSError, urllib.error.URLError):
            time.sleep(0.25)
    return False


def build_collector_command(
    python_executable: str,
    symbol: str,
    state_path: Path,
    *,
    allow_short: bool = True,
    interval: float = 60.0,
) -> list[str]:
    cmd = [
        python_executable,
        str(ROOT / "futures_paper.py"),
        "--symbol",
        symbol,
        "--state",
        str(state_path),
        "--interval",
        str(interval),
    ]
    if allow_short:
        cmd.append("--allow-short")
    return cmd


def build_dashboard_command(python_executable: str, host: str, port: int) -> list[str]:
    return [
        python_executable,
        "-m",
        "uvicorn",
        "web_app:app",
        "--host",
        host,
        "--port",
        str(port),
    ]


def _make_demo_candles(closes, start_ms, interval_ms, spread_pct=0.0012, volumes=None):
    volumes = volumes or [100.0] * len(closes)
    candles = []
    for index, (close, volume) in enumerate(zip(closes, volumes)):
        open_price = closes[index - 1] if index > 0 else close
        candles.append(
            [
                start_ms + index * interval_ms,
                round(open_price, 2),
                round(max(open_price, close) * (1 + spread_pct), 2),
                round(min(open_price, close) * (1 - spread_pct), 2),
                round(close, 2),
                float(volume),
            ]
        )
    return candles


class _DemoExchange:
    """Offline exchange adapter that drives the real futures_paper engine."""

    def __init__(self, regime: str, base_price: float, trigger_candles, tf_ms: dict[str, int]):
        self.regime = regime
        self.base_price = base_price
        self.trigger = trigger_candles
        self.tf_ms = tf_ms
        self.has = {"fetchOpenInterest": True}

    def milliseconds(self) -> int:
        return self.trigger[-1][0] + self.tf_ms["15m"]

    def fetch_ohlcv(self, symbol, timeframe, limit=250):
        interval = self.tf_ms[timeframe]
        if timeframe in ("1d", "4h"):
            end = (self.milliseconds() // interval) * interval
            if self.regime == "bull":
                closes = [self.base_price * (0.85 + 0.0008 * i) for i in range(220)]
            else:
                closes = [self.base_price * (1.20 - 0.0008 * i) for i in range(220)]
            values = _make_demo_candles(closes, end - 220 * interval, interval)
        else:
            values = self.trigger
        forming = [values[-1][0] + interval, values[-1][4], values[-1][4], values[-1][4], values[-1][4], 0.0]
        return values + [forming]

    def fetch_open_interest(self, symbol):
        return {"openInterestAmount": 50000.0}

    def fetch_funding_rate_history(self, symbol, since=None, limit=100, **kwargs):
        return []

    def amount_to_precision(self, symbol, amount):
        return f"{int(amount * 1000) / 1000:.3f}"

    def price_to_precision(self, symbol, price):
        return f"{price:.2f}"

    def market(self, symbol):
        return {"contractSize": 1, "limits": {"amount": {"min": 0.001}, "cost": {"min": 5}}}


def _run_demo_session(
    state,
    args,
    regime: str,
    base_price: float,
    closes: list[float],
    volumes: list[float],
    session_end_ms: int,
):
    from futures_paper import TF_MS, _process_candle
    from futures_risk import RiskConfig
    from futures_strategy import StrategyConfig

    start_ms = session_end_ms - (len(closes) - 1) * TF_MS["15m"]
    candles = _make_demo_candles(closes, start_ms, TF_MS["15m"], volumes=volumes)
    strategy_config = StrategyConfig(allow_short=True)
    risk_config = RiskConfig()

    def macro(iv):
        end = (session_end_ms // iv) * iv
        seq = (
            [base_price * (0.85 + 0.0008 * i) for i in range(220)]
            if regime == "bull"
            else [base_price * (1.20 - 0.0008 * i) for i in range(220)]
        )
        return _make_demo_candles(seq, end - 220 * iv, iv)

    daily = macro(TF_MS["1d"])
    four_hour = macro(TF_MS["4h"])

    for end in range(22, len(candles) + 1):
        sub = candles[:end]
        exchange = _DemoExchange(regime, base_price, sub, TF_MS)
        _process_candle(
            exchange,
            state,
            args,
            strategy_config,
            risk_config,
            daily=daily,
            four_hour=four_hour,
            trigger=sub,
            allow_entry=True,
        )


def generate_demo_databases(output_dir: Path) -> dict[str, dict[str, float | int | str | None]]:
    """Generate multi-day BTC/ETH/SOL scenario databases using the real futures_paper engine."""
    from futures_paper import PaperState, TF_MS

    output_dir = Path(output_dir)
    if output_dir.exists():
        shutil.rmtree(output_dir, ignore_errors=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    now_15m = (int(time.time() * 1000) // TF_MS["15m"]) * TF_MS["15m"]
    day_ms = TF_MS["1d"]
    hour_ms = 3_600_000

    # Reusable realistic 15m wave patterns (profit, 1R stop-loss, reduced short, blocked+open)
    def bull_win(p):
        c = [p] * 21 + [
            p * 1.0035, p * 1.011, p * 1.022, p * 1.035, p * 1.048,
            p * 1.057, p * 1.064, p * 1.048, p * 1.031, p * 1.013,
        ]
        v = [100] * 21 + [220] + [110] * 9
        return c, v

    def bull_stop(p):
        c = [p] * 21 + [p * 1.0035, p * 0.996]
        v = [100] * 21 + [220, 110]
        return c, v

    def bear_win(p):
        c = [p] * 21 + [
            p * 0.9964, p * 0.984, p * 0.970, p * 0.954, p * 0.939,
            p * 0.928, p * 0.950, p * 0.971, p * 0.989,
        ]
        v = [100] * 21 + [220] + [110] * 8
        return c, v

    def bull_blocked_and_open(p):
        c = (
            [p] * 21 + [p * 1.0033]  # low volume -> blocked!
            + [p * 1.001] * 21 + [p * 1.0044, p * 1.011]  # high volume -> open LONG!
        )
        v = [100] * 21 + [50] + [100] * 21 + [240, 120]
        return c, v

    coin_plans = [
        (
            "btc-v1.sqlite3",
            "BTC/USDT:USDT",
            [
                ("bull", 42800.0, *bull_win(42800.0), now_15m - 22 * day_ms - 4 * hour_ms),
                ("bull", 43500.0, *bull_stop(43500.0), now_15m - 19 * day_ms - 2 * hour_ms),
                ("bull", 44100.0, *bull_win(44100.0), now_15m - 11 * day_ms - 3 * hour_ms),
                ("bull", 44600.0, *bull_win(44600.0), now_15m - 7 * day_ms - 5 * hour_ms),
                ("bull", 45100.0, *bull_stop(45100.0), now_15m - 4 * day_ms - 2 * hour_ms),
                ("bull", 45000.0, *bull_win(45000.0), now_15m - 1 * day_ms - 3 * hour_ms),
                ("bull", 45600.0, *bull_blocked_and_open(45600.0), now_15m),
            ],
        ),
        (
            "eth-v1.sqlite3",
            "ETH/USDT:USDT",
            [
                ("bull", 1320.0, *bull_win(1320.0), now_15m - 21 * day_ms - 5 * hour_ms),
                ("bull", 1350.0, *bull_stop(1350.0), now_15m - 9 * day_ms - 4 * hour_ms),
                ("bull", 1370.0, *bull_win(1370.0), now_15m - 6 * day_ms - 2 * hour_ms),
                ("bull", 1400.0, *bull_stop(1400.0), now_15m - 2 * day_ms - 5 * hour_ms),
                ("bull", 1395.0, *bull_win(1395.0), now_15m - 2 * hour_ms),
            ],
        ),
        (
            "sol-v1.sqlite3",
            "SOL/USDT:USDT",
            [
                ("bear", 59.0, *bear_win(59.0), now_15m - 20 * day_ms - 3 * hour_ms),
                ("bear", 58.0, *bear_win(58.0), now_15m - 8 * day_ms - 6 * hour_ms),
                ("bull", 54.0, *bull_stop(54.0), now_15m - 3 * day_ms - 4 * hour_ms),
                ("bear", 56.0, *bear_win(56.0), now_15m - 1 * hour_ms),
            ],
        ),
    ]

    summary: dict[str, dict[str, float | int | str | None]] = {}

    for filename, symbol, sessions in coin_plans:
        identity = [symbol, 1000.0, 2.0, 0.005, 3.0, 0.0005, 0.0005, 0.0003, 1.2, True]
        state = PaperState(output_dir / filename, identity, 1000.0)
        args = types.SimpleNamespace(
            symbol=symbol,
            leverage=2.0,
            fee=0.0005,
            slippage=0.0005,
            volume_multiplier=1.2,
        )
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                for regime, base_price, closes, volumes, end_ms in sessions:
                    _run_demo_session(state, args, regime, base_price, closes, volumes, end_ms)
            position = state.data.get("position")
            summary[symbol] = {
                "balance": round(float(state.data["balance"]), 2),
                "trades": len(state.data["trades"]),
                "position": position["side"] if position else None,
            }
        finally:
            state.db.close()
            state.lock.close()

    return summary


def _stream_output(label: str, stream, *, hide_already_processed: bool = True) -> None:
    try:
        for line in iter(stream.readline, ""):
            text = line.rstrip()
            if not text:
                continue
            if hide_already_processed and '"event":"already_processed"' in text:
                continue
            print(f"[{label}] {text}", flush=True)
    except ValueError:
        pass


def _shutdown_processes(processes: list[tuple[str, subprocess.Popen]]) -> None:
    for _, proc in processes:
        if proc.poll() is None:
            proc.terminate()
    deadline = time.monotonic() + 5.0
    for _, proc in processes:
        remaining = max(0.0, deadline - time.monotonic())
        if proc.poll() is None:
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                proc.kill()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="CoinPilot Lab unified launcher (collectors + web dashboard)."
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Generate offline scenario databases in demo_data/ and open dashboard.",
    )
    parser.add_argument(
        "--dashboard-only",
        action="store_true",
        help="Run only the read-only web dashboard without starting collectors.",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Directory for SQLite databases (defaults to demo_data in --demo, else data).",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Dashboard bind host (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Dashboard port (default: 8081 in --demo, else 8080).",
    )
    parser.add_argument(
        "--no-short",
        action="store_true",
        help="Disable reduced-size short entries in live paper collectors.",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not automatically open the web browser.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    data_dir = Path(args.data_dir or ("demo_data" if args.demo else "data")).resolve()
    port = args.port if args.port is not None else (8081 if args.demo else 8080)
    url = f"http://{args.host}:{port}"

    if _port_in_use(args.host, port):
        print(
            f"[CoinPilot Lab] 포트 {port}이(가) 이미 사용 중입니다. "
            f"이미 실행 중인 창을 닫거나 '--port {port + 1}' 옵션으로 실행하세요.",
            file=sys.stderr,
        )
        return 1

    if args.demo:
        print(f"[CoinPilot Lab] 시연용 시나리오 DB 생성 중 ({data_dir})...", flush=True)
        summary = generate_demo_databases(data_dir)
        for symbol, info in summary.items():
            pos = info["position"] or "대기"
            print(
                f"  - {symbol}: 잔고 {info['balance']:.2f} USDT / 청산 {info['trades']}회 / 포지션 {pos}",
                flush=True,
            )
    else:
        data_dir.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env["PAPER_DATA_DIR"] = str(data_dir)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    processes: list[tuple[str, subprocess.Popen]] = []
    threads: list[threading.Thread] = []

    def spawn(label: str, cmd: list[str]) -> subprocess.Popen:
        proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        processes.append((label, proc))
        reader = threading.Thread(
            target=_stream_output,
            args=(label, proc.stdout),
            daemon=True,
        )
        reader.start()
        threads.append(reader)
        return proc

    def handle_signal(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, handle_signal)

    try:
        if not args.demo and not args.dashboard_only:
            print("[CoinPilot Lab] BTC · ETH · SOL 실시간 모의매매 수집기 시작...", flush=True)
            for label, symbol, filename in DEFAULT_COLLECTORS:
                spawn(
                    label,
                    build_collector_command(
                        sys.executable,
                        symbol,
                        data_dir / filename,
                        allow_short=not args.no_short,
                    ),
                )

        print(f"[CoinPilot Lab] 웹 대시보드 시작 중 ({url})...", flush=True)
        dashboard_proc = spawn("WEB", build_dashboard_command(sys.executable, args.host, port))

        if _wait_for_health(f"{url}/health", timeout=15.0):
            print(f"\n============================================================", flush=True)
            print(f"  CoinPilot Lab 실행 완료: {url}", flush=True)
            print(f"  데이터 폴더: {data_dir}", flush=True)
            print(f"  종료하려면 이 창에서 Ctrl + C 를 누르세요.", flush=True)
            print(f"============================================================\n", flush=True)
            if not args.no_browser:
                webbrowser.open(url)
        else:
            print(
                "[CoinPilot Lab] 대시보드 응답 대기 시간이 초과되었습니다. 위 로그를 확인하세요.",
                file=sys.stderr,
                flush=True,
            )

        while True:
            if dashboard_proc.poll() is not None:
                print(
                    f"[CoinPilot Lab] 대시보드 서버가 종료되었습니다 (code={dashboard_proc.returncode}).",
                    file=sys.stderr,
                    flush=True,
                )
                return dashboard_proc.returncode or 1
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n[CoinPilot Lab] 안전하게 종료하는 중...", flush=True)
        return 0
    finally:
        _shutdown_processes(processes)
        print("[CoinPilot Lab] 모든 프로세스가 안전하게 종료되었습니다.", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
