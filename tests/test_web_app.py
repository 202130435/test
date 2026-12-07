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

    result = read_dashboard_database(path, now_seconds=1_700_000_600)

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
        path, now_seconds=state.data["candle"] / 1000.0 + 120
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

    result = read_dashboard_database(
        path, now_seconds=1_700_000_300 + 2_000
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
