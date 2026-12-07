import json
import logging

from fastapi.testclient import TestClient
import pytest

from futures_paper import PaperState
import web_app
from web_app import app, build_dashboard, read_dashboard_database


def make_database(path, symbol="BTC/USDT:USDT"):
    state = PaperState(path, [symbol], 1_000)
    state.record_event(1_700_000_000_000, "wait", {"price": 35_000})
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

    result = read_dashboard_database(path)

    assert result["symbol"] == "BTC"
    assert result["closed_net_pnl"] == 9.5
    assert result["total_fees"] == 0.5
    assert result["recent_events"][0]["payload"]["price"] == 35_000
    assert result["recent_trades"][0]["reason"] == "target"
    assert path.read_bytes() == before
    state.db.close()
    state.lock.close()


def test_dashboard_isolates_a_broken_database(tmp_path, caplog):
    state = make_database(tmp_path / "btc-v1.sqlite3")
    (tmp_path / "broken.sqlite3").write_text("not sqlite", encoding="utf-8")

    with caplog.at_level(logging.ERROR, logger="web_app"):
        result = build_dashboard(tmp_path)

    assert [account["symbol"] for account in result["accounts"]] == ["BTC"]
    assert result["errors"] == [
        {"database": "broken.sqlite3", "error": "database_read_error"}
    ]
    assert "not a database" not in json.dumps(result).lower()
    assert any("broken.sqlite3" in record.getMessage() for record in caplog.records)
    state.db.close()
    state.lock.close()


def test_openapi_url_is_disabled():
    assert app.openapi_url is None
    with TestClient(app) as client:
        assert client.get("/openapi.json").status_code == 404


def test_dashboard_extracts_futures_paper_event_prices_and_entry_reasons(tmp_path):
    path = tmp_path / "eth-v1.sqlite3"
    state = PaperState(path, ["ETH/USDT:USDT", 1_000], 1_000)
    state.record_event(
        1_700_000_000_000,
        "wait",
        {"event": "wait", "mark_price": 2_500.5, "reasons": ["mixed"]},
    )
    state.record_event(
        1_700_000_900_000,
        "entry",
        {
            "event": "entry",
            "side": "long",
            "entry_price": 2_510.25,
            "stop_price": 2_450.0,
            "price": None,
        },
    )
    state.record_event(
        1_700_001_800_000,
        "exit",
        {"event": "exit", "exit_price": 2_600.0, "reason": "protective stop crossed"},
    )
    state.save()

    result = read_dashboard_database(path)
    by_event = {item["event"]: item["payload"] for item in result["recent_events"]}

    assert by_event["wait"]["price"] == 2_500.5
    assert by_event["entry"]["price"] == 2_510.25
    assert by_event["entry"]["reason"] == "LONG / SL 2450.0"
    assert by_event["exit"]["price"] == 2_600.0
    state.db.close()
    state.lock.close()


def test_dashboard_calculates_return_win_rate_and_mdd(tmp_path, monkeypatch):
    path = tmp_path / "btc-metrics.sqlite3"
    state = PaperState(path, ["BTC/USDT:USDT", 1_000], 1_000)
    # Chronological order: +100 -> 1100 (peak), -150 -> 950, -50 -> 900 (dd 200 / 1100), +200 -> 1100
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

    monkeypatch.setattr(web_app, "discover_databases", lambda *a: [path])
    with TestClient(app) as client:
        api = client.get("/api/dashboard").json()
        account = api["accounts"][0]
        assert account["return_pct"] == pytest.approx(10.0)
        assert account["winning_trades"] == 2
        assert account["losing_trades"] == 2
        assert account["win_rate"] == pytest.approx(50.0)
        assert account["max_drawdown_amount"] == pytest.approx(200.0)
        assert account["max_drawdown_pct"] == pytest.approx(200.0 / 1_100.0 * 100.0)

        page = client.get("/")
        assert page.status_code == 200
        assert "수익률" in page.text
        assert "승률" in page.text
        assert "최대 낙폭 (MDD)" in page.text

    state.db.close()
    state.lock.close()

