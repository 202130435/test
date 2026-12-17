"""One-click local launcher for CoinPilot Lab web dashboard and paper runner."""

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import threading
import time
import types
import urllib.error
import urllib.request
import webbrowser

import uvicorn


BASE_DIR = Path(__file__).resolve().parent
DEMO_FRESH_OFFSET_MS = 7 * 60 * 1000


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

    def fetch_open_interest(self, symbol):
        return {"openInterestAmount": 50000.0}

    def fetch_funding_rate_history(self, symbol, since=None, limit=100, **kwargs):
        end_time = (kwargs.get("params") or {}).get("endTime", self.milliseconds())
        if since is None or since > end_time:
            return []
        step = 8 * 3_600_000
        slot = ((int(since) + step - 1) // step) * step
        mark = float(self.trigger[-1][4]) if self.trigger else float(self.base_price)
        rows = []
        while slot <= int(end_time):
            rows.append({"timestamp": slot, "fundingRate": 0.0001, "markPrice": mark})
            slot += step
        return rows

    def amount_to_precision(self, symbol, amount):
        return f"{int(amount * 1000) / 1000:.3f}"

    def price_to_precision(self, symbol, price):
        return f"{price:.2f}"

    def market(self, symbol):
        return {
            "contractSize": 1,
            "limits": {"amount": {"min": 0.001}, "cost": {"min": 5}},
        }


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

    def macro(interval_ms):
        end = (session_end_ms // interval_ms) * interval_ms
        seq = (
            [base_price * (0.85 + 0.0008 * i) for i in range(220)]
            if regime == "bull"
            else [base_price * (1.20 - 0.0008 * i) for i in range(220)]
        )
        return _make_demo_candles(seq, end - 220 * interval_ms, interval_ms)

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


def generate_demo_databases(
    output_dir: Path,
    *,
    now_ms: int | None = None,
) -> dict[str, dict[str, float | int | str | None]]:
    """Generate isolated multi-day BTC/ETH/SOL demo DBs with fresh non-stale timestamps."""
    from futures_paper import PaperState, TF_MS

    output_dir = Path(output_dir)
    if output_dir.exists():
        shutil.rmtree(output_dir, ignore_errors=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    current_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    final_candle_ms = current_ms - DEMO_FRESH_OFFSET_MS
    day_ms = TF_MS["1d"]
    hour_ms = 3_600_000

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
            [p] * 21 + [p * 1.0033]
            + [p * 1.001] * 21 + [p * 1.0044, p * 1.011]
        )
        v = [100] * 21 + [50] + [100] * 21 + [240, 120]
        return c, v

    coin_plans = [
        (
            "btc-v1.sqlite3",
            "BTC/USDT:USDT",
            [
                ("bull", 42800.0, *bull_win(42800.0), final_candle_ms - 22 * day_ms - 4 * hour_ms),
                ("bull", 43500.0, *bull_stop(43500.0), final_candle_ms - 19 * day_ms - 2 * hour_ms),
                ("bull", 44100.0, *bull_win(44100.0), final_candle_ms - 11 * day_ms - 3 * hour_ms),
                ("bull", 44600.0, *bull_win(44600.0), final_candle_ms - 7 * day_ms - 5 * hour_ms),
                ("bull", 45100.0, *bull_stop(45100.0), final_candle_ms - 4 * day_ms - 2 * hour_ms),
                ("bull", 45000.0, *bull_win(45000.0), final_candle_ms - 1 * day_ms - 3 * hour_ms),
                ("bull", 45600.0, *bull_blocked_and_open(45600.0), final_candle_ms),
            ],
        ),
        (
            "eth-v1.sqlite3",
            "ETH/USDT:USDT",
            [
                ("bull", 1320.0, *bull_win(1320.0), final_candle_ms - 21 * day_ms - 5 * hour_ms),
                ("bull", 1350.0, *bull_stop(1350.0), final_candle_ms - 9 * day_ms - 4 * hour_ms),
                ("bull", 1370.0, *bull_win(1370.0), final_candle_ms - 6 * day_ms - 2 * hour_ms),
                ("bull", 1400.0, *bull_stop(1400.0), final_candle_ms - 2 * day_ms - 5 * hour_ms),
                ("bull", 1395.0, *bull_win(1395.0), final_candle_ms),
            ],
        ),
        (
            "sol-v1.sqlite3",
            "SOL/USDT:USDT",
            [
                ("bear", 59.0, *bear_win(59.0), final_candle_ms - 20 * day_ms - 3 * hour_ms),
                ("bear", 58.0, *bear_win(58.0), final_candle_ms - 8 * day_ms - 6 * hour_ms),
                ("bull", 54.0, *bull_stop(54.0), final_candle_ms - 3 * day_ms - 4 * hour_ms),
                ("bear", 56.0, *bear_win(56.0), final_candle_ms),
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
                "last_candle": int(state.data["candle"]),
            }
        finally:
            if hasattr(state, "close"):
                state.close()
            else:
                state.db.close()
                state.lock.close()

    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
    )
    parser.add_argument(
        "--data-dir",
        default=None,
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Generate offline scenario DBs in ./demo_data and run read-only dashboard (default port 8081).",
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
    port = (
        args.port
        if args.port is not None
        else (8081 if args.demo else int(os.environ.get("DASHBOARD_PORT", "8080")))
    )
    if not 1 <= port <= 65535:
        raise ValueError("Port must be between 1 and 65535")

    if args.data_dir is not None:
        data_dir = Path(args.data_dir).resolve()
    elif args.demo:
        data_dir = (BASE_DIR / "demo_data").resolve()
    else:
        data_dir = Path(os.environ.get("PAPER_DATA_DIR", str(BASE_DIR / "data"))).resolve()

    browser_host = "127.0.0.1" if args.host in {"0.0.0.0", "::"} else args.host
    base_url = f"http://{browser_host}:{port}"

    if is_server_running(base_url):
        print(f"이미 CoinPilot Lab이 실행 중입니다: {base_url}", flush=True)
        if not args.no_browser:
            webbrowser.open(base_url)
        return 0

    if args.demo:
        generate_demo_databases(data_dir)
        os.environ["PAPER_DATA_DIR"] = str(data_dir)
        os.environ["PAPER_RUNNER_ENABLED"] = "false"
    else:
        data_dir.mkdir(parents=True, exist_ok=True)
        os.environ["PAPER_DATA_DIR"] = str(data_dir)
        os.environ.setdefault("PAPER_RUNNER_ENABLED", "true")

    import web_app

    if args.auto_start and not args.demo:
        web_app.runner_manager.start()

    if not args.no_browser:
        threading.Thread(
            target=open_browser_when_ready,
            args=(base_url,),
            name="browser-opener",
            daemon=True,
        ).start()

    print("=" * 62, flush=True)
    if args.demo:
        print(f"  CoinPilot Lab 오프라인 데모 대시보드: {base_url}", flush=True)
        print(f"  데모 데이터 경로: {data_dir}", flush=True)
        print("  발표 안전 모드: 외부 거래소 실행 제어(runner) 비활성화됨", flush=True)
    else:
        print(f"  CoinPilot Lab 대시보드: {base_url}", flush=True)
        print(f"  데이터 저장 경로: {data_dir}", flush=True)
        print("  웹 화면의 [▶ 시작 / ■ 중지] 버튼으로 모의매매를 제어하세요.", flush=True)
    print("  종료하려면 이 창을 닫거나 Ctrl+C를 누르세요.", flush=True)
    print("=" * 62, flush=True)

    try:
        uvicorn.run(
            web_app.app,
            host=args.host,
            port=port,
            log_level="warning",
        )
    finally:
        web_app.runner_manager.stop_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
