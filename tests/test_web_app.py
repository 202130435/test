import json
import logging

from fastapi import HTTPException
import pytest

from futures_paper import PaperState, paper_step
from futures_risk import RiskConfig
from futures_strategy import StrategyConfig
from test_futures_paper import Exchange, args as paper_args, complete_assessment
from web_app import (
    RiskCalcRequest,
    STATIC_DIRECTORY,
    app,
    build_dashboard,
    calculate_risk,
    read_dashboard_database,
)


def make_database(path, symbol="BTC/USDT:USDT"):
    state = PaperState(path, [symbol, 1_000, 2, 0.005, 3], 1_000)
    state.record_event(
        1_700_000_000_000,
        "wait",
        {"price": 35_000, "regime": "bull", "reasons": ["waiting for turn"]},
    )
    state.record_trade(
        {
            "opened_at": 1_699_999_000_000,
            "closed_at": 1_700_000_000_000,
            "side": "long",
            "entry_price": 34_000,
            "exit_price": 35_000,
            "quantity": 0.01,
            "gross_pnl": 10,
            "fees": 0.5,
            "net_pnl": 9.5,
            "reason": "target",
        }
    )
    state.data["balance"] = 1_009.5
    state.data["candle"] = 1_700_000_000_000
    state.save()
    return state


def test_dashboard_reads_live_database_without_mutating_it(tmp_path):
    path = tmp_path / "btc-v1.sqlite3"
    state = make_database(path)
    before = path.read_bytes()

    # Candle opened at 1_700_000_000_000 closes at +900s (1_700_000_900).
    result = read_dashboard_database(path, now_seconds=1_700_001_500)

    assert result["symbol"] == "BTC"
    assert result["closed_net_pnl"] == 9.5
    assert result["total_fees"] == 0.5
    assert result["regime"] == "bull"
    assert result["is_stale"] is False
    assert result["last_candle_age_seconds"] == pytest.approx(600.0)
    assert result["recent_events"][0]["price"] == 35_000
    assert result["recent_events"][0]["reason"] == "waiting for turn"
    assert result["recent_events"][0]["payload"]["price"] == 35_000
    assert result["recent_trades"][0]["reason"] == "target"
    assert "funding_pnl" in result["recent_trades"][0]
    assert path.read_bytes() == before
    state.db.close()
    state.lock.close()


def test_dashboard_reads_actual_paper_step_database(tmp_path):
    path = tmp_path / "btc-live.sqlite3"
    exchange = Exchange()
    state = PaperState(path, ["BTC/USDT:USDT", 1_000, 2, 0.005, 3], 1_000)

    paper_step(
        exchange,
        state,
        paper_args(),
        StrategyConfig(),
        RiskConfig(),
        complete_assessment,
    )

    account = read_dashboard_database(
        path, now_seconds=state.data["candle"] / 1000.0 + 900 + 120
    )
    assert account["symbol"] == "BTC"
    assert account["regime"] == "bull"
    assert account["is_stale"] is False
    assert account["recent_events"][0]["event"] == "entry"
    assert account["recent_events"][0]["price"] == pytest.approx(
        state.data["position"]["entry_price"]
    )
    assert "bullish alignment" in account["recent_events"][0]["reason"]
    assert account["risk_summary"]["daily_loss_limit"] == pytest.approx(15.0)
    assert account["risk_summary"]["max_daily_trades"] == 6
    assert account["risk_summary"]["max_consecutive_losses"] == 3

    dashboard = build_dashboard(tmp_path)
    assert dashboard["summary"]["active_positions"] == 1
    assert dashboard["summary"]["total_balance"] == pytest.approx(state.data["balance"])
    assert dashboard["errors"] == []
    state.db.close()
    state.lock.close()


def test_dashboard_calculates_metrics_mdd_and_equity_curve(tmp_path):
    path = tmp_path / "eth-v1.sqlite3"
    state = PaperState(path, ["ETH/USDT:USDT", 1_000, 2, 0.005, 3], 1_000)
    trades = [
        (100, 1_700_000_100_000, 100.0),
        (200, 1_700_000_200_000, -150.0),
        (300, 1_700_000_200_000, -50.0),
        (400, 1_700_000_300_000, 200.0),
    ]
    for opened_at, closed_at, net_pnl in trades:
        state.record_trade(
            {
                "opened_at": opened_at,
                "closed_at": closed_at,
                "side": "long",
                "entry_price": 100.0,
                "exit_price": 100.0 + net_pnl,
                "quantity": 1.0,
                "gross_pnl": net_pnl + 1.0,
                "fees": 1.0,
                "net_pnl": net_pnl,
                "reason": "test",
            }
        )
    state.data["balance"] = 1_100.0
    state.data["candle"] = 1_700_000_300_000
    state.save()

    # Stale once >= 1800s elapsed after candle close (open + 900s).
    result = read_dashboard_database(
        path, now_seconds=1_700_000_300 + 900 + 2_000
    )
    assert result["initial_capital"] == pytest.approx(1_000.0)
    assert result["return_pct"] == pytest.approx(10.0)
    assert result["winning_trades"] == 2
    assert result["losing_trades"] == 2
    assert result["win_rate"] == pytest.approx(50.0)
    assert result["max_drawdown_amount"] == pytest.approx(200.0)
    assert result["max_drawdown_pct"] == pytest.approx(200.0 / 1_100.0 * 100.0)
    assert result["is_stale"] is True
    assert [point["equity"] for point in result["equity_curve"]] == pytest.approx(
        [1_000.0, 1_100.0, 950.0, 900.0, 1_100.0]
    )

    dashboard = build_dashboard(tmp_path)
    assert dashboard["summary"]["total_closed_trades"] == 4
    assert dashboard["summary"]["overall_win_rate"] == pytest.approx(50.0)
    assert dashboard["summary"]["stale_or_halted_accounts"] == 1
    state.db.close()
    state.lock.close()


def test_special_char_uri_path_reads_cleanly(tmp_path):
    import os

    dir_name = "dir #1 %20 test" if os.name == "nt" else "dir #1 %20 ?test"
    special_dir = tmp_path / dir_name
    special_dir.mkdir(parents=True)
    db_path = special_dir / "btc #1.sqlite3"
    state = make_database(db_path)
    try:
        result = read_dashboard_database(
            db_path, now_seconds=1_700_000_000 + 900 + 60
        )
        assert result["symbol"] == "BTC"
        assert result["closed_trades"] == 1
    finally:
        state.db.close()
        state.lock.close()


def test_fifteen_minute_boundary_is_not_stale(tmp_path):
    path = tmp_path / "btc-boundary.sqlite3"
    state = make_database(path)
    try:
        # Open = 1_700_000_000s, Close = +900s, Next candle close = +1800s.
        # At open + 1800s (15m after candle close), age since close is 900s < 1800s -> non-stale.
        result = read_dashboard_database(path, now_seconds=1_700_000_000 + 1_800)
        assert result["is_stale"] is False
        assert result["last_candle_age_seconds"] == pytest.approx(900.0)

        # At close + 1800s (= open + 2700s), age is 1800s -> stale.
        stale = read_dashboard_database(path, now_seconds=1_700_000_000 + 2_700)
        assert stale["is_stale"] is True
        assert stale["last_candle_age_seconds"] == pytest.approx(1_800.0)
    finally:
        state.db.close()
        state.lock.close()


def test_all_tab_summary_mdd_uses_single_worst_account_and_funding_pnl(tmp_path):
    btc_path = tmp_path / "btc-v1.sqlite3"
    eth_path = tmp_path / "eth-v1.sqlite3"

    # BTC: 1,000 capital, -200 loss -> 20% MDD, 200 USDT MDD
    btc = PaperState(btc_path, ["BTC/USDT:USDT", 1_000, 2, 0.005, 3], 1_000)
    btc.record_trade(
        {
            "opened_at": 100,
            "closed_at": 1_700_000_000_000,
            "side": "long",
            "entry_price": 50_000.0,
            "exit_price": 49_000.0,
            "quantity": 0.2,
            "gross_pnl": -198.0,
            "fees": 1.0,
            "funding_pnl": -1.0,
            "net_pnl": -200.0,
            "reason": "stop",
        }
    )
    btc.data["balance"] = 800.0
    btc.data["candle"] = 1_700_000_000_000
    btc.save()

    # ETH: 10,000 capital, -500 loss -> 5% MDD, 500 USDT MDD (larger $ amount, lower %)
    eth = PaperState(eth_path, ["ETH/USDT:USDT", 10_000, 2, 0.005, 3], 10_000)
    eth.record_trade(
        {
            "opened_at": 200,
            "closed_at": 1_700_000_000_000,
            "side": "short",
            "entry_price": 2_000.0,
            "exit_price": 2_100.0,
            "quantity": 5.0,
            "gross_pnl": -495.0,
            "fees": 2.5,
            "funding_pnl": -2.5,
            "net_pnl": -500.0,
            "reason": "stop",
        }
    )
    eth.data["balance"] = 9_500.0
    eth.data["candle"] = 1_700_000_000_000
    eth.save()

    try:
        dashboard = build_dashboard(tmp_path)
        worst = dashboard["summary"]["worst_drawdown"]
        # Must keep BTC's (20%, 200) pair intact — never mix BTC's 20% with ETH's 500!
        assert worst["symbol"] == "BTC"
        assert worst["max_drawdown_pct"] == pytest.approx(20.0)
        assert worst["max_drawdown_amount"] == pytest.approx(200.0)

        btc_account = next(a for a in dashboard["accounts"] if a["symbol"] == "BTC")
        assert btc_account["recent_trades"][0]["funding_pnl"] == pytest.approx(-1.0)
    finally:
        btc.db.close()
        btc.lock.close()
        eth.db.close()
        eth.lock.close()


def test_risk_summary_reflects_recovery_halt_bankrupt_and_marked_equity(tmp_path):
    path = tmp_path / "sol-v1.sqlite3"
    state = PaperState(path, ["SOL/USDT:USDT", 1_000, 2, 0.005, 3], 1_000)
    state.data["candle"] = 1_700_000_000_000
    state.data["recovery_halt"] = True
    state.data["daily"] = {
        "session_id": "2026-01-01",
        "session_start_equity": 1_000.0,
        "gross_realized_pnl": -20.0,
        "fees_paid": 1.0,
        "funding_pnl": 0.0,
        "marked_equity_pnl": -5.0,
        "trade_count": 1,
        "consecutive_losses": 1,
        "halted": False,
        "halt_reason": None,
    }
    state.save()
    try:
        res = read_dashboard_database(path, now_seconds=1_700_000_900 + 60)
        risk = res["risk_summary"]
        assert risk["halted"] is True
        assert risk["recovery_halt"] is True
        assert risk["daily_loss_used"] == pytest.approx(5.0)

        state.data["bankrupt"] = True
        state.save()
        res_bankrupt = read_dashboard_database(path, now_seconds=1_700_000_900 + 60)
        assert res_bankrupt["risk_summary"]["halted"] is True
        assert res_bankrupt["risk_summary"]["bankrupt"] is True
        assert res_bankrupt["risk_summary"]["halt_reason"] == "account insolvent"
    finally:
        state.db.close()
        state.lock.close()


def test_equity_curve_downsampling_preserves_peak_and_trough(tmp_path):
    path = tmp_path / "many-trades.sqlite3"
    state = PaperState(path, ["BTC/USDT:USDT", 1_000, 2, 0.005, 3], 1_000)
    equity = 1_000.0
    max_eq = equity
    min_eq = equity
    for i in range(1, 501):
        pnl = 150.0 if i == 123 else (-350.0 if i == 321 else (1.0 if i % 2 == 0 else -0.5))
        equity += pnl
        max_eq = max(max_eq, equity)
        min_eq = min(min_eq, equity)
        state.record_trade(
            {
                "opened_at": i * 1000,
                "closed_at": i * 1000 + 500,
                "side": "long",
                "entry_price": 100.0,
                "exit_price": 100.0 + pnl,
                "quantity": 1.0,
                "gross_pnl": pnl,
                "fees": 0.0,
                "net_pnl": pnl,
                "reason": "test",
            }
        )
    state.data["balance"] = equity
    state.data["candle"] = 500_500
    state.save()
    try:
        res = read_dashboard_database(path, now_seconds=1_000_000)
        curve = res["equity_curve"]
        assert len(curve) <= 200
        equities = [p["equity"] for p in curve]
        assert equities[0] == pytest.approx(1_000.0)
        assert equities[-1] == pytest.approx(equity)
        assert max(equities) == pytest.approx(max_eq)
        assert min(equities) == pytest.approx(min_eq)
    finally:
        state.db.close()
        state.lock.close()


def test_calc_risk_handler_long_short_and_invalid_stop():
    long_res = calculate_risk(
        RiskCalcRequest(
            side="long",
            equity=1_000.0,
            risk_pct=0.5,
            leverage=2.0,
            entry_price=50_000.0,
            stop_price=49_000.0,
            fee_pct=0.05,
            slippage_pct=0.05,
        )
    )
    assert long_res["side"] == "long"
    assert long_res["stop_distance_pct"] == pytest.approx(2.0)
    assert long_res["risk_budget"] == pytest.approx(5.0)
    assert long_res["quantity"] > 0
    assert long_res["total_planned_loss"] <= long_res["risk_budget"] + 1e-9
    assert long_res["take_profit_basis"] == "price_distance_excluding_costs"
    assert long_res["take_profit_1r"] == pytest.approx(51_000.0)
    assert long_res["take_profit_2r"] == pytest.approx(52_000.0)
    assert long_res["take_profit_3r"] == pytest.approx(53_000.0)

    short_res = calculate_risk(
        RiskCalcRequest(
            side="short",
            equity=1_000.0,
            risk_pct=0.5,
            leverage=2.0,
            entry_price=2_000.0,
            stop_price=2_050.0,
        )
    )
    assert short_res["side"] == "short"
    assert short_res["take_profit_1r"] == pytest.approx(1_950.0)
    assert short_res["take_profit_2r"] == pytest.approx(1_900.0)
    assert short_res["take_profit_3r"] == pytest.approx(1_850.0)

    with pytest.raises(HTTPException) as long_err:
        calculate_risk(
            RiskCalcRequest(
                side="long",
                equity=1_000.0,
                entry_price=50_000.0,
                stop_price=50_500.0,
            )
        )
    assert long_err.value.status_code == 400
    assert "손절가" in long_err.value.detail

    with pytest.raises(HTTPException) as short_err:
        calculate_risk(
            RiskCalcRequest(
                side="short",
                equity=1_000.0,
                entry_price=2_000.0,
                stop_price=1_900.0,
            )
        )
    assert short_err.value.status_code == 400

    # Leverage above 2x must be rejected.
    with pytest.raises(HTTPException) as lev_err:
        calculate_risk(
            RiskCalcRequest(
                side="long",
                equity=1_000.0,
                leverage=3.0,
                entry_price=50_000.0,
                stop_price=49_000.0,
            )
        )
    assert lev_err.value.status_code == 400

    # Stop too close to liquidation at 2x must fail validate_liquidation_buffer.
    with pytest.raises(HTTPException) as liq_err:
        calculate_risk(
            RiskCalcRequest(
                side="long",
                equity=1_000.0,
                risk_pct=50.0,
                leverage=2.0,
                entry_price=100.0,
                stop_price=50.2,
            )
        )
    assert liq_err.value.status_code == 400

    # required_margin + entry_fee > equity must be rejected (e.g. tight stop with high fee).
    with pytest.raises(HTTPException) as margin_err:
        calculate_risk(
            RiskCalcRequest(
                side="long",
                equity=1_000.0,
                risk_pct=20.0,
                leverage=2.0,
                entry_price=100.0,
                stop_price=99.9,
                fee_pct=1.0,
                slippage_pct=0.0,
            )
        )
    assert margin_err.value.status_code == 400


def test_dashboard_isolates_a_broken_database(tmp_path, caplog):
    state = make_database(tmp_path / "btc-v1.sqlite3")
    (tmp_path / "broken.sqlite3").write_text("not sqlite", encoding="utf-8")

    with caplog.at_level(logging.ERROR, logger="web_app"):
        result = build_dashboard(tmp_path)

    assert [account["symbol"] for account in result["accounts"]] == ["BTC"]
    assert result["errors"] == [
        {"database": "broken.sqlite3", "error": "데이터베이스를 읽지 못했습니다."}
    ]
    serialized = json.dumps(result, ensure_ascii=False).lower()
    assert "not a database" not in serialized
    assert "sqlite" not in result["errors"][0]["error"].lower()
    assert any("broken.sqlite3" in record.getMessage() for record in caplog.records)
    state.db.close()
    state.lock.close()


def test_openapi_disabled_and_static_assets_exist():
    assert app.openapi_url is None
    assert (STATIC_DIRECTORY / "index.html").is_file()
    assert (STATIC_DIRECTORY / "styles.css").is_file()
    assert (STATIC_DIRECTORY / "app.js").is_file()
    html = (STATIC_DIRECTORY / "index.html").read_text(encoding="utf-8")
    assert 'max="2"' in html
    assert "1~2x" in html
    js = (STATIC_DIRECTORY / "app.js").read_text(encoding="utf-8")
    assert "로컬(127.0.0.1) 직접 접속 시에만 실행 제어 가능" in js


def test_global_host_header_blocks_dns_rebinding_on_dashboard(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import web_app

    state = make_database(tmp_path / "btc-v1.sqlite3")
    monkeypatch.setenv("PAPER_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ALLOWED_HOSTS", raising=False)
    assert "testserver" not in web_app._allowed_hosts()
    try:
        with TestClient(web_app.app, base_url="http://127.0.0.1:8080") as client:
            ok = client.get("/api/dashboard")
            assert ok.status_code == 200
            assert ok.json()["accounts"][0]["symbol"] == "BTC"

            blocked = client.get("/api/dashboard", headers={"Host": "evil.com:8080"})
            assert blocked.status_code == 403
            assert blocked.headers["x-content-type-options"] == "nosniff"

            blocked_ts = client.get("/api/dashboard", headers={"Host": "testserver"})
            assert blocked_ts.status_code == 403
    finally:
        state.db.close()
        state.lock.close()


def test_allowed_hosts_env_permits_external_read_without_control_token(
    tmp_path, monkeypatch
):
    from fastapi.testclient import TestClient
    import web_app

    state = make_database(tmp_path / "btc-v1.sqlite3")
    monkeypatch.setenv("PAPER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PAPER_RUNNER_ENABLED", "true")
    monkeypatch.setenv("ALLOWED_HOSTS", "127.0.0.1,my-node.ts.net")
    try:
        with TestClient(
            web_app.app,
            base_url="http://127.0.0.1:8080",
            client=("127.0.0.1", 50000),
        ) as client:
            allowed = client.get(
                "/api/dashboard", headers={"Host": "my-node.ts.net"}
            )
            assert allowed.status_code == 200
            body = allowed.json()
            assert body["accounts"][0]["symbol"] == "BTC"
            assert body["control_token"] is None

            blocked = client.get("/api/dashboard", headers={"Host": "evil.com"})
            assert blocked.status_code == 403
    finally:
        state.db.close()
        state.lock.close()


def test_summarize_period_returns_kst_buckets_and_calendar():
    from web_app import summarize_period_returns

    # 2026-11-30 10:00 KST, 2026-11-30 12:00 KST, 2026-12-01 10:00 KST
    trades = [
        {"closed_at": 1796000400000, "net_pnl": 20.0},
        {"closed_at": 1796007600000, "net_pnl": -10.0},
        {"closed_at": 1796086800000, "net_pnl": 15.0},
    ]
    perf = summarize_period_returns(trades, 1000.0)

    assert len(perf["series"]["hourly"]) == 3
    assert [p["key"] for p in perf["series"]["daily"]] == ["2026-11-30", "2026-12-01"]
    assert [p["return_pct"] for p in perf["series"]["daily"]] == [1.0, 1.5]
    assert [p["cumulative_return_pct"] for p in perf["series"]["daily"]] == [1.0, 2.5]
    assert [p["key"] for p in perf["series"]["monthly"]] == ["2026-11", "2026-12"]
    assert perf["calendar"]["months"] == ["2026-11", "2026-12"]
    assert perf["calendar"]["days"]["2026-11-30"]["trades"] == 2
    assert perf["calendar"]["days"]["2026-11-30"]["wins"] == 1
    assert perf["calendar"]["days"]["2026-12-01"]["net_pnl"] == 15.0


def test_dashboard_api_includes_analytics_and_strict_csp_assets(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import web_app

    html = (STATIC_DIRECTORY / "index.html").read_text(encoding="utf-8")
    js = (STATIC_DIRECTORY / "app.js").read_text(encoding="utf-8")
    assert "style=" not in html
    assert "onclick=" not in html
    assert "style=" not in js
    assert "onclick=" not in js
    assert 'id="period-chart"' in html
    assert 'id="pnl-calendar"' in html
    assert 'id="calc-quick-bar"' in html
    assert 'id="fx-pill"' in html

    state = make_database(tmp_path / "btc-v1.sqlite3")
    monkeypatch.setenv("PAPER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PAPER_FX_ENABLED", "false")
    monkeypatch.setitem(web_app._fx_cache, "payload", None)
    monkeypatch.setitem(web_app._fx_cache, "expires_at", 0.0)
    try:
        with TestClient(web_app.app, base_url="http://127.0.0.1:8080") as client:
            page = client.get("/")
            assert page.status_code == 200
            csp = page.headers["content-security-policy"]
            assert "style-src 'self'" in csp
            assert "script-src 'self'" in csp
            assert "unsafe-inline" not in csp

            resp = client.get("/api/dashboard")
            assert resp.status_code == 200
            body = resp.json()
            assert body["accounts"][0]["latest_price"] == 35_000.0
            assert body["fx"]["rate"] > 0
            assert "analytics" in body
            assert "ALL" in body["analytics"]
            assert "BTC" in body["analytics"]
            assert len(body["analytics"]["BTC"]["series"]["daily"]) == 1
            assert len(body["analytics"]["ALL"]["calendar"]["days"]) == 1
    finally:
        state.db.close()
        state.lock.close()


def test_usdt_krw_rate_sources_and_offline_fallback(monkeypatch):
    import web_app

    def reset_cache():
        web_app._fx_cache["payload"] = None
        web_app._fx_cache["expires_at"] = 0.0

    monkeypatch.setenv("PAPER_FX_ENABLED", "true")

    # 1) Primary Upbit KRW-USDT live ticker
    reset_cache()
    monkeypatch.setattr(
        web_app,
        "_fetch_json",
        lambda url, timeout=2.0: [{"market": "KRW-USDT", "trade_price": 1361.5}]
        if "upbit.com" in url
        else {},
    )
    fx = web_app.get_usdt_krw_rate(force_refresh=True)
    assert fx["rate"] == 1361.5
    assert fx["live"] is True
    assert "Upbit" in fx["source"]

    # 2) Fallback to USD/KRW FX API when Upbit fails
    reset_cache()

    def upbit_fail_er_ok(url, timeout=2.0):
        if "upbit.com" in url:
            raise OSError("upbit unreachable")
        return {"rates": {"KRW": 1392.4}}

    monkeypatch.setattr(web_app, "_fetch_json", upbit_fail_er_ok)
    fx2 = web_app.get_usdt_krw_rate(force_refresh=True)
    assert fx2["rate"] == 1392.4
    assert fx2["live"] is True
    assert "USD/KRW" in fx2["source"]

    # 3) Offline fallback when both fail
    reset_cache()
    monkeypatch.setenv("DEFAULT_USDT_KRW_RATE", "1420")
    monkeypatch.setattr(
        web_app,
        "_fetch_json",
        lambda url, timeout=2.0: (_ for _ in ()).throw(OSError("offline")),
    )
    fx3 = web_app.get_usdt_krw_rate(force_refresh=True)
    assert fx3["rate"] == 1420.0
    assert fx3["live"] is False
    reset_cache()
