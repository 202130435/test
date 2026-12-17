import json

from futures_paper import PaperState
from web_app import build_dashboard, read_dashboard_database, summarize_performance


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


def test_dashboard_isolates_a_broken_database(tmp_path):
    state = make_database(tmp_path / "btc-v1.sqlite3")
    (tmp_path / "broken.sqlite3").write_text("not sqlite", encoding="utf-8")

    result = build_dashboard(tmp_path)

    assert [account["symbol"] for account in result["accounts"]] == ["BTC"]
    assert result["errors"][0]["database"] == "broken.sqlite3"
    assert result["analytics"]["ALL"]["closed_trades"] == 1
    assert result["analytics"]["BTC"]["return_pct"] == 0.95
    json.dumps(result)
    state.db.close()
    state.lock.close()


def test_summarize_performance_buckets_kst_and_mdd():
    # Two trades on 2026-11-30 KST and one trade on 2026-12-01 KST
    trades = [
        {"closed_at": 1796000400000, "net_pnl": 20.0, "fees": 0.5},   # 2026-11-30 10:00 KST -> equity 1020 (peak 1020)
        {"closed_at": 1796007600000, "net_pnl": -10.2, "fees": 0.5},  # 2026-11-30 12:00 KST -> equity 1009.8 (dd 1.0%)
        {"closed_at": 1796086800000, "net_pnl": 15.0, "fees": 0.5},   # 2026-12-01 10:00 KST -> equity 1024.8
    ]
    perf = summarize_performance(trades, 1000.0)

    assert perf["closed_trades"] == 3
    assert perf["wins"] == 2
    assert perf["losses"] == 1
    assert perf["win_rate_pct"] == 66.7
    assert perf["total_net_pnl"] == 24.8
    assert perf["return_pct"] == 2.48
    assert perf["max_drawdown_pct"] == 1.0
    assert len(perf["series"]["hourly"]) == 3
    assert [p["key"] for p in perf["series"]["daily"]] == ["2026-11-30", "2026-12-01"]
    assert [p["key"] for p in perf["series"]["monthly"]] == ["2026-11", "2026-12"]
    assert perf["calendar"]["months"] == ["2026-11", "2026-12"]
    assert perf["calendar"]["days"]["2026-11-30"]["trades"] == 2
    assert perf["calendar"]["days"]["2026-12-01"]["net_pnl"] == 15.0
