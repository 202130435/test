"""Unified web dashboard, local paper-runner control, and 1R risk calculator."""

import atexit
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time
import urllib.error
from urllib.parse import urlsplit
import urllib.request

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from futures_risk import (
    DailyRiskState,
    RiskConfig,
    build_trade_plan,
    validate_liquidation_buffer,
)
from paper_runner import PaperRunnerManager


BASE_DIRECTORY = Path(__file__).resolve().parent
STATIC_DIRECTORY = BASE_DIRECTORY / "static"


def _default_data_directory():
    configured = os.environ.get("PAPER_DATA_DIR")
    if configured:
        return Path(configured)
    docker_dir = Path("/data")
    if docker_dir.is_dir() and os.access(docker_dir, os.R_OK):
        return docker_dir
    return BASE_DIRECTORY / "data"


DATA_DIRECTORY = _default_data_directory()
RECENT_LIMIT = 20
CANDLE_DURATION_MS = 900_000
STALE_THRESHOLD_SECONDS = 1800.0
MAX_EQUITY_CURVE_POINTS = 200
DEFAULT_RISK_FRACTION = 0.005
DEFAULT_DAILY_LOSS_R = 3.0
DEFAULT_MAX_DAILY_TRADES = 6
DEFAULT_MAX_CONSECUTIVE_LOSSES = 3
FALSY_ENV = {"0", "false", "no", "off"}
DEFAULT_ALLOWED_HOSTS = "127.0.0.1,localhost,::1"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
RUNNER_CONTROL_TOKEN = secrets.token_urlsafe(32)
FX_CACHE_TTL_SECONDS = 60.0
FX_TIMEOUT_SECONDS = 2.0
DEFAULT_USDT_KRW_RATE = 1400.0
UPBIT_USDT_KRW_URL = "https://api.upbit.com/v1/ticker?markets=KRW-USDT"
ER_API_USD_URL = "https://open.er-api.com/v6/latest/USD"

logger = logging.getLogger(__name__)
_fx_lock = threading.Lock()
_fx_cache: dict[str, object] = {"expires_at": 0.0, "payload": None}


def _fx_enabled() -> bool:
    raw = os.environ.get("PAPER_FX_ENABLED", "true").strip().lower()
    return raw not in FALSY_ENV


def _default_fx_rate() -> float:
    raw = os.environ.get("DEFAULT_USDT_KRW_RATE")
    if raw:
        try:
            value = float(raw)
            if math.isfinite(value) and value > 0:
                return value
        except ValueError:
            pass
    return DEFAULT_USDT_KRW_RATE


def _fetch_json(url: str, timeout: float = FX_TIMEOUT_SECONDS):
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "CoinPilot-Lab/2.1"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        if response.status != 200:
            raise OSError(f"HTTP {response.status}")
        return json.loads(response.read().decode("utf-8", errors="replace"))


def _fetch_live_usdt_krw() -> tuple[float, str] | None:
    try:
        data = _fetch_json(UPBIT_USDT_KRW_URL)
        if isinstance(data, list) and data and isinstance(data[0], dict):
            price = float(data[0].get("trade_price") or 0.0)
            if math.isfinite(price) and price > 0:
                return price, "Upbit KRW-USDT"
    except (OSError, urllib.error.URLError, TimeoutError, ValueError, TypeError, json.JSONDecodeError):
        pass

    try:
        data = _fetch_json(ER_API_USD_URL)
        if isinstance(data, dict):
            rates = data.get("rates")
            if isinstance(rates, dict):
                price = float(rates.get("KRW") or 0.0)
                if math.isfinite(price) and price > 0:
                    return price, "USD/KRW 환율"
    except (OSError, urllib.error.URLError, TimeoutError, ValueError, TypeError, json.JSONDecodeError):
        pass

    return None


def get_usdt_krw_rate(*, force_refresh: bool = False) -> dict[str, object]:
    """Return cached live USDT/KRW rate (Upbit primary, USD/KRW fallback, offline safe)."""
    now = time.monotonic()
    with _fx_lock:
        cached = _fx_cache.get("payload")
        if not force_refresh and cached is not None and now < float(_fx_cache.get("expires_at") or 0.0):
            return dict(cached)

    fetched = _fetch_live_usdt_krw() if _fx_enabled() else None
    updated_at = datetime.now(timezone.utc).isoformat()
    with _fx_lock:
        prev = _fx_cache.get("payload")
        if fetched is not None:
            rate, source = fetched
            payload = {
                "rate": round(rate, 2),
                "source": source,
                "live": True,
                "updated_at": updated_at,
            }
        elif isinstance(prev, dict) and _is_positive_number(prev.get("rate")):
            payload = {
                "rate": float(prev["rate"]),
                "source": f"{prev.get('source', '환율')} (캐시)",
                "live": False,
                "updated_at": prev.get("updated_at") or updated_at,
            }
        else:
            payload = {
                "rate": round(_default_fx_rate(), 2),
                "source": "기준 환율 (오프라인)",
                "live": False,
                "updated_at": updated_at,
            }
        _fx_cache["payload"] = payload
        _fx_cache["expires_at"] = time.monotonic() + FX_CACHE_TTL_SECONDS
        return dict(payload)


def _allowed_hosts() -> frozenset[str]:
    raw = os.environ.get("ALLOWED_HOSTS")
    if raw is None or not raw.strip():
        raw = DEFAULT_ALLOWED_HOSTS
    hosts = set()
    for item in raw.split(","):
        candidate = item.strip().lower()
        if not candidate:
            continue
        if candidate.startswith("[") and candidate.endswith("]"):
            candidate = candidate[1:-1]
        hosts.add(candidate)
    return frozenset(hosts) or LOOPBACK_HOSTS


def _active_data_directory():
    configured = os.environ.get("PAPER_DATA_DIR")
    return Path(configured) if configured else DATA_DIRECTORY


def _runner_enabled():
    raw = os.environ.get("PAPER_RUNNER_ENABLED", "true").strip().lower()
    return raw not in FALSY_ENV


runner_manager = PaperRunnerManager(
    _active_data_directory,
    enabled_getter=_runner_enabled,
)
atexit.register(runner_manager.stop_all)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        yield
    finally:
        runner_manager.stop_all()


app = FastAPI(
    title="CoinPilot Lab Dashboard",
    description="Unified status, local runner control, and 1R risk calculator for BTC, ETH, and SOL paper traders.",
    version="2.1.0",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIRECTORY)), name="static")


class RiskCalcRequest(BaseModel):
    side: str
    equity: float
    risk_pct: float = 0.5
    leverage: float = 2.0
    entry_price: float
    stop_price: float
    fee_pct: float = 0.05
    slippage_pct: float = 0.05


class RunnerControlRequest(BaseModel):
    symbols: list[str] | None = None


def _database_connection(path):
    connection = sqlite3.connect(
        Path(path).resolve().as_uri() + "?mode=ro",
        uri=True,
        timeout=5,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    connection.execute("PRAGMA busy_timeout=5000")
    return connection


def _symbol_from_identity(identity, fallback):
    if isinstance(identity, list) and identity and isinstance(identity[0], str):
        return identity[0].split("/")[0]
    return fallback.upper()


def _is_positive_number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def _initial_capital(state, closed_net_pnl):
    identity = state.get("identity")
    if isinstance(identity, list) and len(identity) >= 2 and _is_positive_number(identity[1]):
        return float(identity[1])
    position = state.get("position") or {}
    open_entry_fee = float(position.get("entry_fee") or 0.0)
    open_funding_pnl = float(position.get("funding_pnl") or 0.0)
    inferred = (
        float(state.get("balance", 0.0))
        - float(closed_net_pnl)
        + open_entry_fee
        - open_funding_pnl
    )
    return inferred if inferred > 0 else 0.0


def _event_price(payload):
    for key in ("price", "mark_price", "entry_price", "exit_price"):
        if payload.get(key) is not None:
            return payload[key]
    return None


def _event_reason(event_name, payload):
    reasons = payload.get("reasons")
    if isinstance(reasons, list) and reasons:
        return ", ".join(str(item) for item in reasons)
    if reasons and not isinstance(reasons, list):
        return str(reasons)
    if payload.get("reason"):
        return str(payload["reason"])
    if event_name == "entry":
        parts = []
        if payload.get("side"):
            parts.append(str(payload["side"]).upper())
        if payload.get("stop_price") is not None:
            parts.append(f"SL {payload['stop_price']}")
        if parts:
            return " / ".join(parts)
    return ""


def _downsample_equity_curve(points, max_points=MAX_EQUITY_CURVE_POINTS):
    """Downsample equity curve while preserving endpoints, peaks, and troughs."""
    if len(points) <= max_points or max_points < 4:
        return points

    interior = points[1:-1]
    num_buckets = max(1, (max_points - 2) // 2)
    selected_indices = [0]

    for bucket in range(num_buckets):
        start = int(bucket * len(interior) / num_buckets)
        end = int((bucket + 1) * len(interior) / num_buckets)
        if start >= end:
            continue
        min_idx = start
        max_idx = start
        min_val = interior[start]["equity"]
        max_val = interior[start]["equity"]
        for idx in range(start + 1, end):
            val = interior[idx]["equity"]
            if val < min_val:
                min_val = val
                min_idx = idx
            if val > max_val:
                max_val = val
                max_idx = idx
        if min_idx == max_idx:
            selected_indices.append(1 + min_idx)
        elif min_idx < max_idx:
            selected_indices.append(1 + min_idx)
            selected_indices.append(1 + max_idx)
        else:
            selected_indices.append(1 + max_idx)
            selected_indices.append(1 + min_idx)

    selected_indices.append(len(points) - 1)

    sampled = []
    prev_equity = None
    for idx in selected_indices:
        pt = points[idx]
        equity = float(pt["equity"])
        net_pnl = 0.0 if prev_equity is None else equity - prev_equity
        sampled.append(
            {
                "timestamp": pt["timestamp"],
                "equity": equity,
                "net_pnl": net_pnl,
            }
        )
        prev_equity = equity
    return sampled


def _trade_performance(initial_capital, ordered_trades, last_candle):
    equity = float(initial_capital)
    peak = equity
    max_drawdown_amount = 0.0
    max_drawdown_pct = 0.0
    winning_trades = 0
    losing_trades = 0

    start_ts = (
        int(ordered_trades[0]["opened_at"])
        if ordered_trades
        else int(last_candle or 0)
    )
    equity_curve = [{"timestamp": start_ts, "equity": equity, "net_pnl": 0.0}]

    for trade in ordered_trades:
        pnl = float(trade["net_pnl"])
        if pnl > 0:
            winning_trades += 1
        elif pnl < 0:
            losing_trades += 1
        equity += pnl
        equity_curve.append(
            {
                "timestamp": int(trade["closed_at"]),
                "equity": equity,
                "net_pnl": pnl,
            }
        )
        if equity > peak:
            peak = equity
        drawdown = peak - equity
        if drawdown > max_drawdown_amount:
            max_drawdown_amount = drawdown
        if peak > 0:
            drawdown_pct = (drawdown / peak) * 100.0
            if drawdown_pct > max_drawdown_pct:
                max_drawdown_pct = drawdown_pct

    total = len(ordered_trades)
    win_rate = (winning_trades / total * 100.0) if total else 0.0
    return_pct = (
        ((equity - initial_capital) / initial_capital * 100.0)
        if initial_capital > 0
        else 0.0
    )
    return {
        "initial_capital": float(initial_capital),
        "return_pct": return_pct,
        "winning_trades": winning_trades,
        "losing_trades": losing_trades,
        "win_rate": win_rate,
        "max_drawdown_pct": max_drawdown_pct,
        "max_drawdown_amount": max_drawdown_amount,
        "equity_curve": _downsample_equity_curve(equity_curve),
    }


def _risk_summary(state, initial_capital):
    identity = state.get("identity")
    risk_fraction = DEFAULT_RISK_FRACTION
    daily_loss_r = DEFAULT_DAILY_LOSS_R
    if isinstance(identity, list):
        if len(identity) >= 4 and _is_positive_number(identity[3]) and identity[3] < 1:
            risk_fraction = float(identity[3])
        if len(identity) >= 5 and _is_positive_number(identity[4]) and identity[4] >= 1:
            daily_loss_r = float(identity[4])

    daily = state.get("daily")
    if isinstance(daily, dict):
        session_equity = float(daily.get("session_start_equity") or initial_capital or 0.0)
        daily_loss_limit = session_equity * risk_fraction * daily_loss_r
        marked = daily.get("marked_equity_pnl")
        if marked is not None:
            daily_loss_used = max(0.0, -float(marked))
        else:
            gross = float(daily.get("gross_realized_pnl") or 0.0)
            fees = float(daily.get("fees_paid") or 0.0)
            funding = float(daily.get("funding_pnl") or 0.0)
            daily_loss_used = max(0.0, -(gross - fees + funding))
        trade_count = int(daily.get("trade_count") or 0)
        consecutive_losses = int(daily.get("consecutive_losses") or 0)
        halted = bool(daily.get("halted", False))
        halt_reason = daily.get("halt_reason")
    else:
        daily_loss_limit = float(initial_capital) * risk_fraction * daily_loss_r
        daily_loss_used = 0.0
        trade_count = 0
        consecutive_losses = 0
        halted = False
        halt_reason = None

    bankrupt = bool(state.get("bankrupt", False))
    recovery_halt = bool(state.get("recovery_halt", False))
    if bankrupt:
        halted = True
        halt_reason = "account insolvent"
    elif recovery_halt:
        halted = True
        halt_reason = halt_reason or "recovery_halt: history gap detected"

    daily_loss_pct = (
        min(100.0, (daily_loss_used / daily_loss_limit) * 100.0)
        if daily_loss_limit > 0
        else 0.0
    )
    return {
        "daily_loss_used": daily_loss_used,
        "daily_loss_limit": daily_loss_limit,
        "daily_loss_pct": daily_loss_pct,
        "trade_count": trade_count,
        "max_daily_trades": DEFAULT_MAX_DAILY_TRADES,
        "consecutive_losses": consecutive_losses,
        "max_consecutive_losses": DEFAULT_MAX_CONSECUTIVE_LOSSES,
        "halted": halted,
        "halt_reason": halt_reason,
        "bankrupt": bankrupt,
        "recovery_halt": recovery_halt,
    }


def _staleness(last_candle, now_seconds=None):
    if not last_candle:
        return True, None
    now = time.time() if now_seconds is None else float(now_seconds)
    close_seconds = (float(last_candle) + CANDLE_DURATION_MS) / 1000.0
    age = max(0.0, now - close_seconds)
    return age >= STALE_THRESHOLD_SECONDS, age


KST = timezone(timedelta(hours=9))


def summarize_period_returns(ordered_trades, initial_capital, *, now_seconds=None):
    """Aggregate closed trades into KST hourly/daily/monthly return series and calendar."""
    capital = float(initial_capital) if initial_capital and initial_capital > 0 else 1000.0
    sorted_trades = sorted(ordered_trades, key=lambda item: int(item["closed_at"]))
    buckets = {"hourly": {}, "daily": {}, "monthly": {}}

    for trade in sorted_trades:
        closed_at = int(trade["closed_at"])
        net_pnl = float(trade["net_pnl"])
        dt = datetime.fromtimestamp(closed_at / 1000.0, tz=timezone.utc).astimezone(KST)
        keys = (
            ("hourly", dt.strftime("%Y-%m-%d %H:00"), dt.strftime("%m/%d %H시")),
            ("daily", dt.strftime("%Y-%m-%d"), dt.strftime("%m/%d")),
            ("monthly", dt.strftime("%Y-%m"), dt.strftime("%Y.%m")),
        )
        for period, key, label in keys:
            entry = buckets[period].get(key)
            if entry is None:
                entry = {"key": key, "label": label, "net_pnl": 0.0, "trades": 0, "wins": 0}
                buckets[period][key] = entry
            entry["net_pnl"] += net_pnl
            entry["trades"] += 1
            if net_pnl > 0:
                entry["wins"] += 1

    series = {}
    for period in ("hourly", "daily", "monthly"):
        cumulative_pnl = 0.0
        points = []
        for key in sorted(buckets[period].keys()):
            item = buckets[period][key]
            cumulative_pnl += item["net_pnl"]
            points.append(
                {
                    "key": item["key"],
                    "label": item["label"],
                    "net_pnl": round(item["net_pnl"], 4),
                    "return_pct": round((item["net_pnl"] / capital) * 100.0, 3),
                    "cumulative_pnl": round(cumulative_pnl, 4),
                    "cumulative_return_pct": round((cumulative_pnl / capital) * 100.0, 3),
                    "trades": item["trades"],
                    "wins": item["wins"],
                }
            )
        series[period] = points

    days = {}
    months_set = set()
    for point in series["daily"]:
        days[point["key"]] = {
            "net_pnl": point["net_pnl"],
            "return_pct": point["return_pct"],
            "trades": point["trades"],
            "wins": point["wins"],
        }
        months_set.add(point["key"][:7])

    now_dt = (
        datetime.fromtimestamp(float(now_seconds), tz=timezone.utc).astimezone(KST)
        if now_seconds is not None
        else datetime.now(KST)
    )
    months = sorted(months_set) if months_set else [now_dt.strftime("%Y-%m")]
    return {
        "initial_capital": round(capital, 2),
        "series": series,
        "calendar": {
            "months": months,
            "days": days,
        },
    }


def _read_dashboard_with_trades(path, recent_limit=RECENT_LIMIT, *, now_seconds=None):
    """Read one database without acquiring the trader's exclusive lock."""
    if not 1 <= recent_limit <= 100:
        raise ValueError("recent_limit must be between 1 and 100")

    source = Path(path)
    with closing(_database_connection(source)) as database:
        database.execute("BEGIN")
        row = database.execute("SELECT data FROM state WHERE id=1").fetchone()
        if row is None:
            raise ValueError("Database has no state row")
        state = json.loads(row["data"])

        events = []
        for item in database.execute(
            """
            SELECT candle,event,payload,created_at
            FROM events ORDER BY candle DESC LIMIT ?
            """,
            (recent_limit,),
        ):
            try:
                payload = json.loads(item["payload"])
            except json.JSONDecodeError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            price = _event_price(payload)
            if payload.get("price") is None and price is not None:
                payload["price"] = price
            reason = _event_reason(item["event"], payload)
            if item["event"] == "entry" and not payload.get("reasons") and not payload.get("reason") and reason:
                payload["reason"] = reason
            events.append(
                {
                    "candle": item["candle"],
                    "event": item["event"],
                    "price": price,
                    "reason": reason,
                    "payload": payload,
                    "created_at": item["created_at"],
                }
            )

        trade_columns = {
            col[1] for col in database.execute("PRAGMA table_info(trades)")
        }
        funding_select = (
            "funding_pnl" if "funding_pnl" in trade_columns else "0.0 AS funding_pnl"
        )
        trades = [
            dict(item)
            for item in database.execute(
                f"""
                SELECT opened_at,closed_at,side,entry_price,exit_price,quantity,
                       gross_pnl,fees,{funding_select},net_pnl,reason
                FROM trades ORDER BY closed_at DESC LIMIT ?
                """,
                (recent_limit,),
            )
        ]
        ordered_trades = [
            dict(item)
            for item in database.execute(
                """
                SELECT opened_at,closed_at,net_pnl
                FROM trades ORDER BY closed_at ASC, id ASC
                """
            )
        ]
        totals = database.execute(
            """
            SELECT COUNT(*) AS count,
                   COALESCE(SUM(net_pnl),0) AS net_pnl,
                   COALESCE(SUM(fees),0) AS fees
            FROM trades
            """
        ).fetchone()

    last_candle = state.get("candle", 0)
    initial_capital = _initial_capital(state, totals["net_pnl"])
    performance = _trade_performance(initial_capital, ordered_trades, last_candle)
    regime = "unknown"
    if events:
        candidate = events[0]["payload"].get("regime")
        if isinstance(candidate, str) and candidate.strip():
            regime = candidate.strip()
    is_stale, last_candle_age_seconds = _staleness(last_candle, now_seconds=now_seconds)
    risk_summary = _risk_summary(state, initial_capital)
    symbol = _symbol_from_identity(state.get("identity"), source.stem)

    latest_price = None
    for event in events:
        if _is_positive_number(event.get("price")):
            latest_price = float(event["price"])
            break
    if latest_price is None:
        pos = state.get("position") or {}
        if _is_positive_number(pos.get("entry_price")):
            latest_price = float(pos["entry_price"])

    account = {
        "id": source.stem,
        "symbol": symbol,
        "balance": state.get("balance", 0),
        "latest_price": latest_price,
        "position": state.get("position"),
        "last_candle": last_candle,
        "is_stale": is_stale,
        "last_candle_age_seconds": last_candle_age_seconds,
        "regime": regime,
        "daily": state.get("daily"),
        "risk_summary": risk_summary,
        "closed_trades": totals["count"],
        "closed_net_pnl": totals["net_pnl"],
        "total_fees": totals["fees"],
        **performance,
        "recent_events": events,
        "recent_trades": trades,
    }
    return account, ordered_trades


def read_dashboard_database(path, recent_limit=RECENT_LIMIT, *, now_seconds=None):
    """Read one database without acquiring the trader's exclusive lock."""
    account, _ = _read_dashboard_with_trades(
        path, recent_limit, now_seconds=now_seconds
    )
    return account


def discover_databases(data_directory=None):
    directory = Path(data_directory) if data_directory is not None else _active_data_directory()
    if not directory.is_dir():
        return []
    return sorted(directory.glob("*.sqlite3"))


def _build_summary(accounts):
    total_balance = sum(float(a.get("balance") or 0.0) for a in accounts)
    total_initial_capital = sum(float(a.get("initial_capital") or 0.0) for a in accounts)
    total_closed_net_pnl = sum(float(a.get("closed_net_pnl") or 0.0) for a in accounts)
    total_closed_trades = sum(int(a.get("closed_trades") or 0) for a in accounts)
    total_winning_trades = sum(int(a.get("winning_trades") or 0) for a in accounts)
    total_losing_trades = sum(int(a.get("losing_trades") or 0) for a in accounts)
    overall_win_rate = (
        (total_winning_trades / total_closed_trades * 100.0)
        if total_closed_trades > 0
        else 0.0
    )
    total_return_pct = (
        (total_closed_net_pnl / total_initial_capital * 100.0)
        if total_initial_capital > 0
        else 0.0
    )
    active_positions = sum(1 for a in accounts if a.get("position"))
    stale_or_halted_accounts = sum(
        1
        for a in accounts
        if a.get("is_stale") or (a.get("risk_summary") or {}).get("halted")
    )
    worst_account = max(
        accounts,
        key=lambda a: (
            float(a.get("max_drawdown_pct") or 0.0),
            float(a.get("max_drawdown_amount") or 0.0),
        ),
        default=None,
    )
    if worst_account and float(worst_account.get("max_drawdown_amount") or 0.0) > 0:
        worst_drawdown = {
            "symbol": worst_account.get("symbol"),
            "max_drawdown_pct": float(worst_account.get("max_drawdown_pct") or 0.0),
            "max_drawdown_amount": float(worst_account.get("max_drawdown_amount") or 0.0),
        }
    else:
        worst_drawdown = {
            "symbol": None,
            "max_drawdown_pct": 0.0,
            "max_drawdown_amount": 0.0,
        }
    return {
        "total_balance": total_balance,
        "total_initial_capital": total_initial_capital,
        "total_closed_net_pnl": total_closed_net_pnl,
        "total_return_pct": total_return_pct,
        "total_closed_trades": total_closed_trades,
        "total_winning_trades": total_winning_trades,
        "total_losing_trades": total_losing_trades,
        "overall_win_rate": overall_win_rate,
        "active_positions": active_positions,
        "stale_or_halted_accounts": stale_or_halted_accounts,
        "worst_drawdown": worst_drawdown,
    }


def build_dashboard(
    data_directory=None,
    recent_limit=RECENT_LIMIT,
    *,
    include_control_token=True,
    now_seconds=None,
):
    accounts = []
    errors = []
    analytics = {}
    combined_trades = []
    combined_capital = 0.0

    for path in discover_databases(data_directory):
        try:
            account, ordered_trades = _read_dashboard_with_trades(
                path, recent_limit, now_seconds=now_seconds
            )
            accounts.append(account)
            combined_trades.extend(ordered_trades)
            combined_capital += float(account.get("initial_capital") or 0.0)
            analytics[account["symbol"]] = summarize_period_returns(
                ordered_trades,
                account.get("initial_capital") or 1000.0,
                now_seconds=now_seconds,
            )
        except (OSError, sqlite3.Error, ValueError, json.JSONDecodeError):
            logger.exception("Cannot read dashboard database %s", path.name)
            errors.append(
                {"database": path.name, "error": "데이터베이스를 읽지 못했습니다."}
            )

    analytics["ALL"] = summarize_period_returns(
        combined_trades,
        combined_capital if combined_capital > 0 else 1000.0,
        now_seconds=now_seconds,
    )
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "fx": get_usdt_krw_rate(),
        "control_token": (
            RUNNER_CONTROL_TOKEN
            if include_control_token and runner_manager.enabled
            else None
        ),
        "runner": runner_manager.status(),
        "summary": _build_summary(accounts),
        "analytics": analytics,
        "accounts": accounts,
        "errors": errors,
    }


def _parse_host_header(raw_host: str | None) -> tuple[str, int | None] | None:
    if not raw_host:
        return None
    value = raw_host.strip()
    if not value or any(ch in value for ch in ("/", "\\", "@", " ", "\t", "\r", "\n")):
        return None
    try:
        parsed = urlsplit(f"//{value}")
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if (
        not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        return None
    return hostname.lower(), port


def _has_forwarded_headers(headers) -> bool:
    for key in headers.keys():
        lower = key.lower()
        if lower == "forwarded" or lower.startswith("x-forwarded-"):
            return True
    return False


def _effective_port(scheme: str, port: int | None) -> int:
    if port is not None:
        return port
    return 443 if scheme == "https" else 80


def _is_direct_loopback_request(request: Request) -> bool:
    headers = getattr(request, "headers", None) or {}
    if _has_forwarded_headers(headers):
        return False
    client_host = request.client.host if getattr(request, "client", None) else None
    if client_host not in LOOPBACK_HOSTS:
        return False
    parsed_host = _parse_host_header(headers.get("host"))
    if parsed_host is None or parsed_host[0] not in LOOPBACK_HOSTS:
        return False
    return True


def _require_local_runner_access(
    request: Request, *, require_mutation_checks: bool = True
):
    headers = getattr(request, "headers", None) or {}
    if _has_forwarded_headers(headers):
        raise HTTPException(
            status_code=403,
            detail="프록시 경유(Forwarded) 요청에서는 실행 제어가 차단됩니다.",
        )

    client_host = request.client.host if getattr(request, "client", None) else None
    if client_host not in LOOPBACK_HOSTS:
        raise HTTPException(
            status_code=403,
            detail="모의매매 실행 제어는 로컬 접속(127.0.0.1)에서만 허용됩니다.",
        )

    parsed_host = _parse_host_header(headers.get("host"))
    if parsed_host is None or parsed_host[0] not in LOOPBACK_HOSTS:
        raise HTTPException(
            status_code=403,
            detail="허용되지 않은 Host 헤더입니다.",
        )
    host_name, host_port = parsed_host

    if not require_mutation_checks:
        return

    if not runner_manager.enabled:
        raise HTTPException(
            status_code=403,
            detail="읽기 전용 모드에서는 웹 실행 제어가 비활성화되어 있습니다.",
        )

    content_type = (headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(
            status_code=403,
            detail="Content-Type은 application/json이어야 합니다.",
        )

    sec_fetch_site = headers.get("sec-fetch-site")
    origin = headers.get("origin")
    if sec_fetch_site is not None and sec_fetch_site.strip().lower() != "same-origin":
        raise HTTPException(
            status_code=403,
            detail="동일 출처(same-origin) 요청만 허용됩니다.",
        )
    if origin is not None:
        try:
            origin_parsed = urlsplit(origin.strip())
            origin_host = origin_parsed.hostname.lower() if origin_parsed.hostname else None
            origin_port = origin_parsed.port
        except ValueError:
            origin_parsed = None
            origin_host = None
            origin_port = None
        req_url = getattr(request, "url", None)
        req_scheme = (getattr(req_url, "scheme", None) or "http").lower()
        if (
            origin_parsed is None
            or origin_parsed.scheme not in {"http", "https"}
            or origin_parsed.scheme != req_scheme
            or origin_host not in LOOPBACK_HOSTS
            or origin_host != host_name
            or _effective_port(origin_parsed.scheme, origin_port)
            != _effective_port(req_scheme, host_port)
            or origin_parsed.username is not None
            or origin_parsed.password is not None
            or origin_parsed.path not in {"", "/"}
            or origin_parsed.query
            or origin_parsed.fragment
        ):
            raise HTTPException(
                status_code=403,
                detail="허용되지 않은 Origin 헤더입니다.",
            )
    if origin is None and sec_fetch_site is None:
        raise HTTPException(
            status_code=403,
            detail="동일 출처 검증 헤더(Origin 또는 Sec-Fetch-Site)가 필요합니다.",
        )

    provided_token = headers.get("x-coinpilot-token") or ""
    if not provided_token or not secrets.compare_digest(
        provided_token, RUNNER_CONTROL_TOKEN
    ):
        raise HTTPException(
            status_code=403,
            detail="유효한 제어 토큰(X-CoinPilot-Token)이 필요합니다.",
        )


def _apply_security_headers(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "style-src 'self'; "
        "script-src 'self'; "
        "connect-src 'self'; "
        "img-src 'self' data:; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "frame-ancestors 'none'"
    )
    return response


@app.middleware("http")
async def security_headers(request, call_next):
    parsed_host = _parse_host_header(request.headers.get("host"))
    if parsed_host is None or parsed_host[0] not in _allowed_hosts():
        return _apply_security_headers(
            JSONResponse(
                status_code=403,
                content={"detail": "허용되지 않은 Host 헤더입니다."},
            )
        )
    response = await call_next(request)
    return _apply_security_headers(response)


@app.get("/health")
def health():
    databases = discover_databases()
    return {
        "status": "ok",
        "service": "coinpilot-lab",
        "databases": len(databases),
        "runner_running": runner_manager.status()["running"],
    }


@app.get("/api/dashboard")
def dashboard_api(request: Request):
    include_token = runner_manager.enabled and _is_direct_loopback_request(request)
    return JSONResponse(build_dashboard(include_control_token=include_token))


@app.get("/api/runner/status")
def runner_status_api(request: Request):
    _require_local_runner_access(request, require_mutation_checks=False)
    return JSONResponse(runner_manager.status())


@app.post("/api/runner/start")
def runner_start_api(request: Request, payload: RunnerControlRequest | None = None):
    _require_local_runner_access(request, require_mutation_checks=True)
    symbols = payload.symbols if payload is not None else None
    try:
        return JSONResponse(runner_manager.start(symbols))
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error


@app.post("/api/runner/stop")
def runner_stop_api(request: Request, payload: RunnerControlRequest | None = None):
    _require_local_runner_access(request, require_mutation_checks=True)
    symbols = payload.symbols if payload is not None else None
    try:
        return JSONResponse(runner_manager.stop(symbols))
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.post("/api/calc-risk")
def calculate_risk(payload: RiskCalcRequest):
    side = payload.side.strip().lower()
    if side not in {"long", "short"}:
        raise HTTPException(
            status_code=400, detail="방향(side)은 long 또는 short만 허용됩니다."
        )
    numeric = (
        payload.equity,
        payload.risk_pct,
        payload.leverage,
        payload.entry_price,
        payload.stop_price,
        payload.fee_pct,
        payload.slippage_pct,
    )
    if not all(math.isfinite(value) for value in numeric):
        raise HTTPException(status_code=400, detail="모든 입력값은 유한한 숫자여야 합니다.")
    if payload.equity <= 0 or payload.entry_price <= 0 or payload.stop_price <= 0:
        raise HTTPException(
            status_code=400, detail="자본금, 진입가, 손절가는 0보다 커야 합니다."
        )
    if not 0 < payload.risk_pct < 100:
        raise HTTPException(
            status_code=400, detail="1R 리스크 비율(%)은 0보다 크고 100보다 작아야 합니다."
        )
    if not 1 <= payload.leverage <= 2:
        raise HTTPException(
            status_code=400, detail="레버리지는 1배에서 2배 사이로 입력해 주세요."
        )
    if not 0 <= payload.fee_pct < 100 or not 0 <= payload.slippage_pct < 100:
        raise HTTPException(
            status_code=400, detail="수수료와 슬리피지(%)는 0 이상 100 미만이어야 합니다."
        )
    if side == "long" and payload.stop_price >= payload.entry_price:
        raise HTTPException(
            status_code=400, detail="롱 포지션의 손절가는 진입가보다 낮아야 합니다."
        )
    if side == "short" and payload.stop_price <= payload.entry_price:
        raise HTTPException(
            status_code=400, detail="숏 포지션의 손절가는 진입가보다 높아야 합니다."
        )

    try:
        config = RiskConfig(
            risk_fraction=payload.risk_pct / 100.0,
            max_leverage=payload.leverage,
            fee_rate_per_side=payload.fee_pct / 100.0,
            slippage_rate_per_side=payload.slippage_pct / 100.0,
        )
        daily_state = DailyRiskState("calculator", payload.equity)
        plan = build_trade_plan(
            side=side,
            entry_price=payload.entry_price,
            stop_price=payload.stop_price,
            equity=payload.equity,
            leverage=payload.leverage,
            daily_state=daily_state,
            config=config,
        )
        entry_fee = plan.entry_price * plan.quantity * (payload.fee_pct / 100.0)
        if plan.required_margin + entry_fee > payload.equity:
            raise ValueError("필요 증거금과 진입 수수료 합계가 자본금을 초과합니다.")
        liquidation = (
            plan.entry_price * (1 - 1 / plan.leverage) / 0.995
            if side == "long"
            else plan.entry_price * (1 + 1 / plan.leverage) / 1.005
        )
        if not validate_liquidation_buffer(
            side, plan.entry_price, plan.stop_price, liquidation
        ):
            raise ValueError("손절가가 근사 청산가 버퍼 기준을 충족하지 못합니다.")
    except (ValueError, RuntimeError) as error:
        raise HTTPException(
            status_code=400, detail=f"리스크 계산을 완료할 수 없습니다: {error}"
        ) from error

    distance = abs(payload.entry_price - payload.stop_price)
    direction = 1.0 if side == "long" else -1.0
    stop_distance_pct = (distance / payload.entry_price) * 100.0

    return {
        "side": plan.side,
        "entry_price": plan.entry_price,
        "stop_price": plan.stop_price,
        "stop_distance_pct": stop_distance_pct,
        "quantity": plan.quantity,
        "notional": plan.notional,
        "leverage": plan.leverage,
        "required_margin": plan.required_margin,
        "entry_fee": entry_fee,
        "approximate_liquidation_price": liquidation,
        "risk_budget": plan.risk_budget,
        "price_loss": plan.price_loss,
        "estimated_fees": plan.estimated_fees,
        "estimated_slippage": plan.estimated_slippage,
        "funding_buffer": plan.funding_buffer,
        "total_planned_loss": plan.total_planned_loss,
        "take_profit_basis": "price_distance_excluding_costs",
        "take_profit_1r": payload.entry_price + direction * distance,
        "take_profit_2r": payload.entry_price + direction * distance * 2.0,
        "take_profit_3r": payload.entry_price + direction * distance * 3.0,
    }


@app.get("/")
def dashboard_page():
    return FileResponse(STATIC_DIRECTORY / "index.html")
