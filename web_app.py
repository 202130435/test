"""Read-only web dashboard for futures paper-trading databases."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import secrets
import sqlite3
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse


DATA_DIRECTORY = Path(os.environ.get("PAPER_DATA_DIR", "/data"))
RECENT_LIMIT = 20

try:
    KST = ZoneInfo("Asia/Seoul")
except ZoneInfoNotFoundError:
    KST = timezone(timedelta(hours=9))

app = FastAPI(
    title="Coin Paper Dashboard",
    description="Read-only status for the BTC, ETH, and SOL paper traders.",
    version="1.1.0",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


def _database_connection(path):
    connection = sqlite3.connect(
        f"file:{Path(path).resolve()}?mode=ro",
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


def _initial_capital_from_state(state, closed_net_pnl=0.0):
    identity = state.get("identity")
    if isinstance(identity, list) and len(identity) >= 2:
        value = identity[1]
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return float(value)
    balance = state.get("balance")
    if isinstance(balance, (int, float)):
        inferred = float(balance) - float(closed_net_pnl)
        if inferred > 0:
            return inferred
    return 1000.0


def summarize_performance(trade_rows, initial_capital):
    """Aggregate closed trades into KST hourly/daily/monthly returns, MDD, and calendar."""
    capital = float(initial_capital) if initial_capital and initial_capital > 0 else 1000.0
    ordered = sorted(trade_rows, key=lambda item: int(item["closed_at"]))

    equity = capital
    peak = capital
    max_drawdown_pct = 0.0
    total_net_pnl = 0.0
    total_fees = 0.0
    wins = 0
    losses = 0

    buckets = {"hourly": {}, "daily": {}, "monthly": {}}

    for row in ordered:
        closed_at = int(row["closed_at"])
        net_pnl = float(row["net_pnl"])
        fees = float(row.get("fees", 0.0))

        total_net_pnl += net_pnl
        total_fees += fees
        if net_pnl > 0:
            wins += 1
        elif net_pnl < 0:
            losses += 1

        equity += net_pnl
        if equity > peak:
            peak = equity
        if peak > 0:
            drawdown = (peak - equity) / peak * 100.0
            if drawdown > max_drawdown_pct:
                max_drawdown_pct = drawdown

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

    current_month = datetime.now(KST).strftime("%Y-%m")
    months = sorted(months_set) if months_set else [current_month]

    count = len(ordered)
    return {
        "initial_capital": round(capital, 2),
        "total_net_pnl": round(total_net_pnl, 4),
        "return_pct": round((total_net_pnl / capital) * 100.0, 3),
        "total_fees": round(total_fees, 4),
        "closed_trades": count,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round((wins / count) * 100.0, 1) if count else 0.0,
        "max_drawdown_pct": round(max_drawdown_pct, 3),
        "series": series,
        "calendar": {
            "months": months,
            "days": days,
        },
    }


def _read_dashboard_with_trades(path, recent_limit=RECENT_LIMIT):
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
            payload.setdefault(
                "price",
                next(
                    (
                        payload[key]
                        for key in ("mark_price", "entry_price", "exit_price")
                        if payload.get(key) is not None
                    ),
                    None,
                ),
            )
            events.append(
                {
                    "candle": item["candle"],
                    "event": item["event"],
                    "payload": payload,
                    "created_at": item["created_at"],
                }
            )

        trades = [
            dict(item)
            for item in database.execute(
                """
                SELECT opened_at,closed_at,side,entry_price,exit_price,quantity,
                       gross_pnl,fees,net_pnl,reason
                FROM trades ORDER BY closed_at DESC LIMIT ?
                """,
                (recent_limit,),
            )
        ]
        all_trade_rows = [
            dict(item)
            for item in database.execute(
                """
                SELECT closed_at,net_pnl,fees
                FROM trades ORDER BY closed_at ASC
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

    symbol = _symbol_from_identity(state.get("identity"), source.stem)
    initial_capital = _initial_capital_from_state(state, totals["net_pnl"])
    return_pct = round((float(totals["net_pnl"]) / initial_capital) * 100.0, 3) if initial_capital > 0 else 0.0
    account = {
        "id": source.stem,
        "symbol": symbol,
        "initial_capital": round(initial_capital, 2),
        "balance": state.get("balance", 0),
        "position": state.get("position"),
        "last_candle": state.get("candle", 0),
        "daily": state.get("daily"),
        "closed_trades": totals["count"],
        "closed_net_pnl": totals["net_pnl"],
        "return_pct": return_pct,
        "total_fees": totals["fees"],
        "recent_events": events,
        "recent_trades": trades,
    }
    return account, all_trade_rows


def read_dashboard_database(path, recent_limit=RECENT_LIMIT):
    """Read one database without acquiring the trader's exclusive lock."""
    account, _ = _read_dashboard_with_trades(path, recent_limit)
    return account


def discover_databases(data_directory=DATA_DIRECTORY):
    directory = Path(data_directory)
    if not directory.is_dir():
        return []
    return sorted(directory.glob("*.sqlite3"))


def build_dashboard(data_directory=DATA_DIRECTORY, recent_limit=RECENT_LIMIT):
    accounts = []
    errors = []
    analytics = {}
    combined_trades = []
    combined_capital = 0.0

    for path in discover_databases(data_directory):
        try:
            account, trade_rows = _read_dashboard_with_trades(path, recent_limit)
            accounts.append(account)
            combined_trades.extend(trade_rows)
            combined_capital += account["initial_capital"]
            analytics[account["symbol"]] = summarize_performance(
                trade_rows, account["initial_capital"]
            )
        except (OSError, sqlite3.Error, ValueError, json.JSONDecodeError):
            logging.getLogger(__name__).exception("Cannot read dashboard database %s", path.name)
            errors.append({"database": path.name, "error": "database_read_error"})

    analytics["ALL"] = summarize_performance(
        combined_trades, combined_capital if combined_capital > 0 else 1000.0
    )
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "accounts": accounts,
        "analytics": analytics,
        "errors": errors,
    }


@app.middleware("http")
async def security_headers(request, call_next):
    request.state.csp_nonce = secrets.token_urlsafe(24)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        f"style-src 'self' 'nonce-{request.state.csp_nonce}'; "
        f"script-src 'self' 'nonce-{request.state.csp_nonce}'; "
        "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
    )
    return response


@app.get("/health")
def health():
    databases = discover_databases()
    return {"status": "ok", "databases": len(databases)}


@app.get("/api/dashboard")
def dashboard_api():
    return JSONResponse(build_dashboard())


DASHBOARD_HTML = r"""<!doctype html>
<html lang="ko">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>CoinPilot Lab</title>
  <style nonce="__CSP_NONCE__">
    :root {
      color-scheme: dark;
      --bg:#080b12; --panel:#111827; --panel-soft:#0d1424; --line:#253047;
      --text:#f3f6fb; --muted:#91a0b8;
      --green:#2dd4a7; --red:#fb7185; --blue:#60a5fa;
    }
    * { box-sizing:border-box; }
    body {
      margin:0;
      background:radial-gradient(circle at top,#14213a 0,#080b12 42%);
      color:var(--text);
      font:15px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif;
    }
    main { width:min(1220px,calc(100% - 32px)); margin:auto; padding:32px 0 64px; }
    header { display:flex; justify-content:space-between; align-items:end; gap:16px; margin-bottom:20px; flex-wrap:wrap; }
    h1 { margin:0; font-size:clamp(26px,4.5vw,40px); letter-spacing:-.04em; }
    h2 { margin:0; font-size:17px; font-weight:700; }
    p { margin:4px 0 0; color:var(--muted); }
    .header-right { display:flex; align-items:center; gap:10px; flex-wrap:wrap; }
    .pill { border:1px solid var(--line); border-radius:999px; padding:6px 12px; color:var(--muted); font-size:13px; background:rgba(17,24,39,.7); }

    .tabs { display:inline-flex; gap:4px; background:var(--panel-soft); border:1px solid var(--line); border-radius:999px; padding:3px; }
    .tab-btn {
      border:0; background:transparent; color:var(--muted); cursor:pointer;
      padding:5px 12px; border-radius:999px; font:600 13px/1.2 inherit; transition:background .15s,color .15s;
    }
    .tab-btn:hover { color:var(--text); }
    .tab-btn.active { background:#1f2d47; color:var(--text); }

    .kpi-grid { display:grid; grid-template-columns:repeat(4,1fr); gap:14px; margin-bottom:16px; }
    .kpi {
      background:rgba(17,24,39,.9); border:1px solid var(--line); border-radius:16px;
      padding:16px 18px; box-shadow:0 10px 30px rgba(0,0,0,.22);
    }
    .kpi span { display:block; font-size:12px; color:var(--muted); letter-spacing:.04em; }
    .kpi strong { display:block; font-size:24px; margin-top:4px; letter-spacing:-.02em; }
    .kpi small { display:block; font-size:12px; color:var(--muted); margin-top:3px; }

    .analytics-grid { display:grid; grid-template-columns:1.25fr 1fr; gap:16px; margin-bottom:16px; }
    .card,.section {
      background:rgba(17,24,39,.9); border:1px solid var(--line); border-radius:18px;
      box-shadow:0 14px 45px rgba(0,0,0,.24);
    }
    .section { padding:20px; margin-top:16px; overflow:hidden; }
    .analytics-grid .section { margin-top:0; display:flex; flex-direction:column; }
    .section-head { display:flex; justify-content:space-between; align-items:center; gap:12px; margin-bottom:14px; flex-wrap:wrap; }

    .chart-box { width:100%; min-height:240px; }
    .chart-svg { width:100%; height:240px; display:block; overflow:visible; }
    .chart-grid { stroke:#1e293b; stroke-dasharray:3 4; stroke-width:1; }
    .chart-zero { stroke:#475569; stroke-width:1.2; }
    .chart-axis-text { fill:#91a0b8; font-size:11px; }
    .chart-bar-pos { fill:var(--green); opacity:.86; cursor:pointer; }
    .chart-bar-neg { fill:var(--red); opacity:.86; cursor:pointer; }
    .chart-bar-pos:hover,.chart-bar-neg:hover { opacity:1; }
    .chart-line { fill:none; stroke:var(--blue); stroke-width:2.2; stroke-linecap:round; stroke-linejoin:round; }
    .chart-dot { fill:var(--blue); stroke:#080b12; stroke-width:1.8; cursor:pointer; }
    .chart-legend { display:flex; gap:14px; font-size:12px; color:var(--muted); margin-top:6px; align-items:center; }
    .dot-swatch { display:inline-block; width:9px; height:9px; border-radius:2px; margin-right:5px; vertical-align:middle; }
    .sw-pos { background:var(--green); } .sw-neg { background:var(--red); } .sw-line { background:var(--blue); border-radius:99px; }
    .detail-bar {
      margin-top:10px; padding:10px 12px; border-radius:12px;
      background:var(--panel-soft); border:1px solid var(--line);
      font-size:13px; color:var(--muted); display:flex; justify-content:space-between; gap:10px; flex-wrap:wrap;
    }
    .detail-bar b { color:var(--text); }

    .cal-nav { display:flex; align-items:center; gap:8px; }
    .cal-btn {
      width:30px; height:30px; border-radius:8px; border:1px solid var(--line);
      background:var(--panel-soft); color:var(--text); cursor:pointer; font:700 13px/1 inherit;
    }
    .cal-btn:hover { background:#1f2d47; }
    .cal-btn:disabled { opacity:.35; cursor:default; }
    .cal-title { font-weight:700; font-size:14px; min-width:96px; text-align:center; }
    .cal-month-badge { font-size:12px; font-weight:700; padding:4px 9px; border-radius:999px; background:var(--panel-soft); border:1px solid var(--line); }
    .cal-weekdays { display:grid; grid-template-columns:repeat(7,1fr); gap:5px; margin-bottom:6px; }
    .cal-weekdays div { text-align:center; font-size:11px; color:var(--muted); font-weight:600; padding:3px 0; }
    .cal-grid { display:grid; grid-template-columns:repeat(7,1fr); gap:5px; }
    .cal-day {
      min-height:58px; border-radius:10px; padding:5px 6px;
      background:var(--panel-soft); border:1px solid rgba(37,48,71,.75);
      display:flex; flex-direction:column; justify-content:space-between;
      cursor:pointer; transition:border-color .12s,transform .12s;
    }
    .cal-day:hover { border-color:#4b638f; }
    .cal-day.empty { background:transparent; border-color:transparent; cursor:default; }
    .cal-day.today { border-color:var(--blue); }
    .cal-day.selected { border-color:#e2e8f0; box-shadow:0 0 0 1px #e2e8f0; }
    .cal-day.pos-1 { background:rgba(45,212,167,.12); border-color:rgba(45,212,167,.35); }
    .cal-day.pos-2 { background:rgba(45,212,167,.22); border-color:rgba(45,212,167,.55); }
    .cal-day.pos-3 { background:rgba(45,212,167,.34); border-color:rgba(45,212,167,.75); }
    .cal-day.neg-1 { background:rgba(251,113,133,.12); border-color:rgba(251,113,133,.35); }
    .cal-day.neg-2 { background:rgba(251,113,133,.22); border-color:rgba(251,113,133,.55); }
    .cal-day.neg-3 { background:rgba(251,113,133,.34); border-color:rgba(251,113,133,.75); }
    .cal-num { font-size:11px; color:var(--muted); display:flex; justify-content:space-between; }
    .cal-cnt { font-size:10px; opacity:.8; }
    .cal-pct { font-size:12px; font-weight:700; letter-spacing:-.02em; }
    .cal-usd { font-size:10px; color:var(--muted); }

    .grid { display:grid; grid-template-columns:repeat(3,1fr); gap:16px; }
    .card { padding:20px; }
    .symbol { display:flex; justify-content:space-between; align-items:center; font-weight:750; font-size:20px; }
    .position { font-size:12px; padding:4px 9px; border-radius:99px; background:#1f2937; }
    .position.long { background:rgba(45,212,167,.18); color:var(--green); }
    .position.short { background:rgba(251,113,133,.18); color:var(--red); }
    .metric { margin-top:16px; }
    .metric span { color:var(--muted); display:block; font-size:12px; text-transform:uppercase; letter-spacing:.08em; }
    .metric strong { display:block; font-size:25px; margin-top:2px; }
    .submetrics { display:grid; grid-template-columns:1fr 1fr; gap:10px; margin-top:14px; }
    .submetrics div { border-top:1px solid var(--line); padding-top:10px; }
    .submetrics span { font-size:12px; color:var(--muted); }
    .submetrics b { display:block; font-size:15px; }
    .positive { color:var(--green); } .negative { color:var(--red); }

    table { width:100%; border-collapse:collapse; min-width:690px; }
    th,td { padding:11px 10px; border-bottom:1px solid var(--line); text-align:left; white-space:nowrap; }
    th { color:var(--muted); font-size:12px; font-weight:600; }
    .table-wrap { overflow:auto; margin-top:12px; }
    .empty { padding:34px 18px; text-align:center; color:var(--muted); border:1px dashed var(--line); border-radius:14px; font-size:14px; }
    .error { color:#fecdd3; background:#4c0519; padding:12px; border-radius:10px; margin-top:10px; }

    @media (max-width:980px) {
      .analytics-grid { grid-template-columns:1fr; }
      .kpi-grid { grid-template-columns:repeat(2,1fr); }
    }
    @media (max-width:800px) {
      .grid { grid-template-columns:1fr; }
      header { align-items:start; flex-direction:column; }
      main { width:min(100% - 22px,1220px); padding-top:20px; }
    }
  </style>
</head>
<body><main>
  <header>
    <div><h1>CoinPilot Lab</h1><p>BTC · ETH · SOL 모의매매 성과 · 기간별 수익률 · 리스크 현황</p></div>
    <div class="header-right">
      <div class="tabs" id="symbol-tabs"></div>
      <div class="pill" id="updated">불러오는 중</div>
    </div>
  </header>

  <section class="kpi-grid" id="kpis"></section>

  <div class="analytics-grid">
    <section class="section">
      <div class="section-head">
        <h2>기간별 수익률 차트</h2>
        <div class="tabs" id="period-tabs">
          <button type="button" class="tab-btn" data-period="hourly">시간별</button>
          <button type="button" class="tab-btn active" data-period="daily">일별</button>
          <button type="button" class="tab-btn" data-period="monthly">월별</button>
        </div>
      </div>
      <div class="chart-box" id="return-chart"></div>
      <div class="chart-legend">
        <span><i class="dot-swatch sw-pos"></i>기간 수익</span>
        <span><i class="dot-swatch sw-neg"></i>기간 손실</span>
        <span><i class="dot-swatch sw-line"></i>누적 수익률(%)</span>
      </div>
      <div class="detail-bar" id="chart-detail">차트의 막대나 점에 마우스를 올리면 상세 수익률이 표시됩니다.</div>
    </section>

    <section class="section">
      <div class="section-head">
        <h2>수익률 캘린더 (KST)</h2>
        <div class="cal-nav">
          <span class="cal-month-badge" id="cal-month-total">-</span>
          <button type="button" class="cal-btn" id="cal-prev" aria-label="이전 달">◀</button>
          <span class="cal-title" id="cal-title">-</span>
          <button type="button" class="cal-btn" id="cal-next" aria-label="다음 달">▶</button>
        </div>
      </div>
      <div class="cal-weekdays"><div>일</div><div>월</div><div>화</div><div>수</div><div>목</div><div>금</div><div>토</div></div>
      <div class="cal-grid" id="pnl-calendar"></div>
      <div class="detail-bar" id="cal-detail">날짜를 클릭하면 해당 일자의 손익과 거래 횟수를 볼 수 있습니다.</div>
    </section>
  </div>

  <div class="grid" id="accounts"></div>
  <section class="section"><h2>최근 청산 거래</h2><div class="table-wrap" id="trades"></div></section>
  <section class="section"><h2>최근 전략 판단</h2><div class="table-wrap" id="events"></div></section>
  <div id="errors"></div>
</main>
<script nonce="__CSP_NONCE__">
const money = v => v == null ? '-' : Number(v).toLocaleString('ko-KR',{minimumFractionDigits:2,maximumFractionDigits:2});
const signedMoney = v => (Number(v) > 0 ? '+' : '') + money(v);
const pct = v => (Number(v) > 0 ? '+' : '') + Number(v || 0).toFixed(2) + '%';
const when = v => v ? new Date(Number(v)).toLocaleString('ko-KR') : '-';
const pnlClass = v => Number(v) >= 0 ? 'positive' : 'negative';
const esc = v => String(v ?? '-').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

const ui = { data: null, symbol: 'ALL', period: 'daily', month: null, selectedDay: null };

function currentKstDate() {
  const now = new Date(Date.now() + 9 * 3600 * 1000);
  return now.toISOString().slice(0, 10);
}

function activeAnalytics() {
  if (!ui.data || !ui.data.analytics) return null;
  return ui.data.analytics[ui.symbol] || ui.data.analytics.ALL || null;
}

function renderSymbolTabs() {
  const tabs = document.querySelector('#symbol-tabs');
  const symbols = ['ALL', ...(ui.data.accounts || []).map(a => a.symbol)];
  if (!symbols.includes(ui.symbol)) ui.symbol = 'ALL';
  tabs.innerHTML = symbols.map(s =>
    `<button type="button" class="tab-btn ${ui.symbol === s ? 'active' : ''}" data-symbol="${esc(s)}">${s === 'ALL' ? '전체' : esc(s)}</button>`
  ).join('');
}

function renderKpis(perf) {
  const box = document.querySelector('#kpis');
  if (!perf) { box.innerHTML = ''; return; }
  const label = ui.symbol === 'ALL' ? '전체 합산' : ui.symbol;
  box.innerHTML = `
    <article class="kpi">
      <span>${esc(label)} 누적 수익률</span>
      <strong class="${pnlClass(perf.return_pct)}">${pct(perf.return_pct)}</strong>
      <small>${signedMoney(perf.total_net_pnl)} USDT (초기 ${money(perf.initial_capital)})</small>
    </article>
    <article class="kpi">
      <span>승률</span>
      <strong>${Number(perf.win_rate_pct).toFixed(1)}%</strong>
      <small>${perf.wins}승 ${perf.losses}패 · 총 ${perf.closed_trades}회 청산</small>
    </article>
    <article class="kpi">
      <span>최대 낙폭 (MDD)</span>
      <strong class="${perf.max_drawdown_pct > 0 ? 'negative' : ''}">-${Number(perf.max_drawdown_pct).toFixed(2)}%</strong>
      <small>실현 자본 곡선 기준</small>
    </article>
    <article class="kpi">
      <span>누적 수수료</span>
      <strong>${money(perf.total_fees)} USDT</strong>
      <small>왕복 수수료 반영 완료</small>
    </article>`;
}

function renderChart(perf) {
  const container = document.querySelector('#return-chart');
  const detail = document.querySelector('#chart-detail');
  const points = (perf && perf.series && perf.series[ui.period]) || [];
  if (!points.length) {
    container.innerHTML = '<div class="empty">아직 청산된 거래가 없어 기간별 차트가 비어 있습니다.<br>거래가 청산되면 시간·일·월별 수익률이 자동으로 그려집니다.</div>';
    detail.textContent = '표시할 청산 데이터가 없습니다.';
    return;
  }

  const W = 640, H = 240, padL = 54, padR = 16, padT = 18, padB = 34;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const allVals = [0, ...points.map(p => p.return_pct), ...points.map(p => p.cumulative_return_pct)];
  let maxV = Math.max(...allVals);
  let minV = Math.min(...allVals);
  if (maxV === minV) { maxV += 1; minV -= 1; }
  const margin = (maxV - minV) * 0.14;
  maxV += margin; minV -= margin;
  const yOf = v => padT + ((maxV - v) / (maxV - minV)) * plotH;
  const zeroY = yOf(0);

  const stepX = plotW / points.length;
  const barW = Math.min(34, Math.max(8, stepX * 0.56));
  const labelEvery = Math.max(1, Math.ceil(points.length / 7));

  let svg = `<svg class="chart-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="기간별 수익률 차트">`;
  [maxV, (maxV + minV) / 2, 0, minV].forEach(val => {
    const y = yOf(val);
    const cls = val === 0 ? 'chart-zero' : 'chart-grid';
    svg += `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" class="${cls}"/>`;
    svg += `<text x="${padL - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" class="chart-axis-text">${val === 0 ? '0%' : pct(val)}</text>`;
  });

  const lineCoords = [];
  points.forEach((p, i) => {
    const cx = padL + stepX * i + stepX / 2;
    const by = yOf(p.return_pct);
    const top = Math.min(by, zeroY);
    const height = Math.max(2, Math.abs(zeroY - by));
    const cls = p.return_pct >= 0 ? 'chart-bar-pos' : 'chart-bar-neg';
    svg += `<rect x="${(cx - barW / 2).toFixed(1)}" y="${top.toFixed(1)}" width="${barW.toFixed(1)}" height="${height.toFixed(1)}" rx="4" class="${cls}" data-idx="${i}"/>`;
    lineCoords.push(`${cx.toFixed(1)},${yOf(p.cumulative_return_pct).toFixed(1)}`);
    if (i % labelEvery === 0 || i === points.length - 1) {
      svg += `<text x="${cx.toFixed(1)}" y="${H - 10}" text-anchor="middle" class="chart-axis-text">${esc(p.label)}</text>`;
    }
  });

  if (lineCoords.length >= 2) {
    svg += `<polyline points="${lineCoords.join(' ')}" class="chart-line"/>`;
  }
  points.forEach((p, i) => {
    const cx = padL + stepX * i + stepX / 2;
    const cy = yOf(p.cumulative_return_pct);
    svg += `<circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="4" class="chart-dot" data-idx="${i}"/>`;
  });
  svg += '</svg>';
  container.innerHTML = svg;

  const showPoint = idx => {
    const p = points[idx];
    if (!p) return;
    detail.innerHTML = `
      <span><b>${esc(p.key)}</b> · 거래 ${p.trades}회 (${p.wins}승)</span>
      <span>기간 <b class="${pnlClass(p.return_pct)}">${pct(p.return_pct)} (${signedMoney(p.net_pnl)} USDT)</b> · 누적 <b class="${pnlClass(p.cumulative_return_pct)}">${pct(p.cumulative_return_pct)}</b></span>`;
  };
  showPoint(points.length - 1);
  container.querySelectorAll('[data-idx]').forEach(el => {
    el.addEventListener('mouseenter', () => showPoint(Number(el.dataset.idx)));
    el.addEventListener('click', () => showPoint(Number(el.dataset.idx)));
  });
}

function intensityClass(retPct) {
  const mag = Math.abs(Number(retPct || 0));
  const prefix = Number(retPct) >= 0 ? 'pos-' : 'neg-';
  if (mag >= 0.8) return prefix + '3';
  if (mag >= 0.3) return prefix + '2';
  return prefix + '1';
}

function renderCalendar(perf) {
  const grid = document.querySelector('#pnl-calendar');
  const title = document.querySelector('#cal-title');
  const badge = document.querySelector('#cal-month-total');
  const detail = document.querySelector('#cal-detail');
  const cal = (perf && perf.calendar) || { months: [currentKstDate().slice(0, 7)], days: {} };
  const months = cal.months && cal.months.length ? cal.months : [currentKstDate().slice(0, 7)];
  if (!ui.month) ui.month = months[months.length - 1];

  const [year, month] = ui.month.split('-').map(Number);
  title.textContent = `${year}년 ${month}월`;

  let monthPnl = 0, monthTrades = 0, monthWins = 0;
  Object.entries(cal.days || {}).forEach(([dayKey, info]) => {
    if (dayKey.startsWith(ui.month + '-')) {
      monthPnl += Number(info.net_pnl);
      monthTrades += Number(info.trades);
      monthWins += Number(info.wins);
    }
  });
  const monthRet = perf && perf.initial_capital ? (monthPnl / perf.initial_capital) * 100 : 0;
  badge.className = 'cal-month-badge ' + (monthTrades ? pnlClass(monthPnl) : '');
  badge.textContent = monthTrades ? `${pct(monthRet)} (${signedMoney(monthPnl)})` : '거래 없음';

  const firstWeekday = new Date(Date.UTC(year, month - 1, 1)).getUTCDay();
  const daysInMonth = new Date(Date.UTC(year, month, 0)).getUTCDate();
  const todayStr = currentKstDate();

  let html = '';
  for (let i = 0; i < firstWeekday; i++) html += '<div class="cal-day empty"></div>';
  for (let d = 1; d <= daysInMonth; d++) {
    const key = `${year}-${String(month).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
    const info = cal.days ? cal.days[key] : null;
    const classes = ['cal-day'];
    if (info) classes.push(intensityClass(info.return_pct));
    if (key === todayStr) classes.push('today');
    if (key === ui.selectedDay) classes.push('selected');
    html += `<div class="${classes.join(' ')}" data-day="${key}">
      <div class="cal-num"><span>${d}</span>${info ? `<span class="cal-cnt">${info.trades}건</span>` : ''}</div>
      ${info
        ? `<div class="cal-pct ${pnlClass(info.return_pct)}">${pct(info.return_pct)}</div><div class="cal-usd">${signedMoney(info.net_pnl)}</div>`
        : '<div class="cal-usd">-</div>'}
    </div>`;
  }
  grid.innerHTML = html;

  const showDay = key => {
    const info = cal.days && cal.days[key];
    if (!info) {
      detail.innerHTML = `<span><b>${esc(key)}</b></span><span>청산된 거래가 없습니다.</span>`;
      return;
    }
    const wr = info.trades ? ((info.wins / info.trades) * 100).toFixed(0) : '0';
    detail.innerHTML = `
      <span><b>${esc(key)}</b> · 거래 ${info.trades}회 (승률 ${wr}%)</span>
      <span class="${pnlClass(info.net_pnl)}"><b>${pct(info.return_pct)} (${signedMoney(info.net_pnl)} USDT)</b></span>`;
  };

  if (ui.selectedDay && ui.selectedDay.startsWith(ui.month + '-')) {
    showDay(ui.selectedDay);
  } else {
    const monthDays = Object.keys(cal.days || {}).filter(k => k.startsWith(ui.month + '-')).sort();
    if (monthDays.length) showDay(monthDays[monthDays.length - 1]);
    else detail.textContent = `${year}년 ${month}월에는 아직 청산된 거래가 없습니다.`;
  }

  grid.querySelectorAll('[data-day]').forEach(el => {
    el.addEventListener('click', () => {
      ui.selectedDay = el.dataset.day;
      renderCalendar(perf);
    });
  });
}

function shiftMonth(delta) {
  const base = ui.month || currentKstDate().slice(0, 7);
  const [y, m] = base.split('-').map(Number);
  const next = new Date(Date.UTC(y, m - 1 + delta, 1));
  ui.month = `${next.getUTCFullYear()}-${String(next.getUTCMonth() + 1).padStart(2, '0')}`;
  renderCalendar(activeAnalytics());
}

function render(data) {
  ui.data = data;
  document.querySelector('#updated').textContent = '갱신 ' + new Date(data.generated_at).toLocaleTimeString('ko-KR');
  renderSymbolTabs();

  const perf = activeAnalytics();
  renderKpis(perf);
  renderChart(perf);
  renderCalendar(perf);

  const visibleAccounts = ui.symbol === 'ALL'
    ? data.accounts
    : data.accounts.filter(a => a.symbol === ui.symbol);

  const accounts = document.querySelector('#accounts');
  accounts.innerHTML = data.accounts.length ? data.accounts.map(a => {
    const side = a.position ? a.position.side.toUpperCase() : '대기';
    const posCls = a.position ? a.position.side : '';
    return `<article class="card"><div class="symbol">${esc(a.symbol)}<span class="position ${esc(posCls)}">${esc(side)}</span></div>
      <div class="metric"><span>가상 잔고</span><strong>${money(a.balance)} USDT</strong></div>
      <div class="submetrics">
        <div><span>누적 손익 (수익률)</span><b class="${pnlClass(a.closed_net_pnl)}">${signedMoney(a.closed_net_pnl)} (${pct(a.return_pct)})</b></div>
        <div><span>청산 거래</span><b>${a.closed_trades}회</b></div>
        <div><span>누적 수수료</span><b>${money(a.total_fees)}</b></div>
        <div><span>마지막 봉</span><b>${when(a.last_candle)}</b></div>
      </div></article>`;
  }).join('') : '<div class="empty">아직 표시할 모의매매 DB가 없습니다.</div>';

  const trades = visibleAccounts.flatMap(a => a.recent_trades.map(t => ({...t, symbol: a.symbol})))
    .sort((a, b) => b.closed_at - a.closed_at).slice(0, 30);
  document.querySelector('#trades').innerHTML = trades.length
    ? `<table><thead><tr><th>시간</th><th>종목</th><th>방향</th><th>진입</th><th>청산</th><th>순손익</th><th>사유</th></tr></thead><tbody>${trades.map(t => `<tr><td>${when(t.closed_at)}</td><td>${esc(t.symbol)}</td><td>${esc(t.side)}</td><td>${money(t.entry_price)}</td><td>${money(t.exit_price)}</td><td class="${pnlClass(t.net_pnl)}">${signedMoney(t.net_pnl)}</td><td>${esc(t.reason)}</td></tr>`).join('')}</tbody></table>`
    : '<div class="empty">아직 청산된 거래가 없습니다.</div>';

  const events = visibleAccounts.flatMap(a => a.recent_events.map(e => ({...e, symbol: a.symbol})))
    .sort((a, b) => b.candle - a.candle).slice(0, 30);
  document.querySelector('#events').innerHTML = events.length
    ? `<table><thead><tr><th>시간</th><th>종목</th><th>판단</th><th>가격</th><th>사유</th></tr></thead><tbody>${events.map(e => `<tr><td>${when(e.candle)}</td><td>${esc(e.symbol)}</td><td>${esc(e.event)}</td><td>${money(e.payload.price)}</td><td>${esc((e.payload.reasons || e.payload.reason || []).toString())}</td></tr>`).join('')}</tbody></table>`
    : '<div class="empty">아직 기록된 전략 판단이 없습니다.</div>';

  document.querySelector('#errors').innerHTML = data.errors.map(e => `<div class="error">${esc(e.database)}: ${esc(e.error)}</div>`).join('');
}

document.querySelector('#symbol-tabs').addEventListener('click', ev => {
  const btn = ev.target.closest('[data-symbol]');
  if (!btn || !ui.data) return;
  ui.symbol = btn.dataset.symbol;
  render(ui.data);
});

document.querySelector('#period-tabs').addEventListener('click', ev => {
  const btn = ev.target.closest('[data-period]');
  if (!btn || !ui.data) return;
  ui.period = btn.dataset.period;
  document.querySelectorAll('#period-tabs .tab-btn').forEach(b => b.classList.toggle('active', b === btn));
  renderChart(activeAnalytics());
});

document.querySelector('#cal-prev').addEventListener('click', () => shiftMonth(-1));
document.querySelector('#cal-next').addEventListener('click', () => shiftMonth(1));

async function refresh() {
  try {
    const response = await fetch('/api/dashboard');
    if (!response.ok) throw new Error('HTTP ' + response.status);
    render(await response.json());
  } catch (error) {
    document.querySelector('#errors').innerHTML = `<div class="error">대시보드를 불러오지 못했습니다: ${esc(error.message)}</div>`;
  }
}
refresh();
setInterval(refresh, 30000);
</script></body></html>"""


@app.get("/", response_class=HTMLResponse)
def dashboard_page(request: Request):
    return HTMLResponse(DASHBOARD_HTML.replace("__CSP_NONCE__", request.state.csp_nonce))
