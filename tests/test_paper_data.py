import csv
from datetime import datetime, timezone
import json

import pytest

from futures_paper import PaperState
from paper_data import (
    backup_all,
    backup_database,
    clear_recovery_halt,
    export_database,
    is_status_stale,
    read_status,
)


def populated_database(path):
    state = PaperState(path, ["BTC/USDT:USDT"], 1_000)
    state.record_event(100, "wait", {"event": "wait", "price": 100})
    state.record_trade(
        {
            "opened_at": 90,
            "closed_at": 100,
            "side": "long",
            "entry_price": 100,
            "exit_price": 110,
            "quantity": 1,
            "gross_pnl": 10,
            "fees": 0.1,
            "funding_pnl": -0.25,
            "net_pnl": 9.65,
            "reason": "target",
        }
    )
    state.data["balance"] = 1_009.65
    state.data["candle"] = 100
    state.save()
    return state


def test_status_and_backup_are_complete(tmp_path):
    source = tmp_path / "paper.sqlite3"
    state = populated_database(source)
    status = read_status(source)
    assert status["events"] == 1
    assert status["closed_trades"] == 1
    assert status["closed_net_pnl"] == pytest.approx(9.65)

    target = tmp_path / "backup.sqlite3"
    result = backup_database(source, target)
    assert result["sha256"]
    assert read_status(target) == {**status, "database": str(target)}
    state.db.close()
    state.lock.close()


def test_export_contains_state_events_trades_funding_pnl_and_manifest(tmp_path):
    source = tmp_path / "paper.sqlite3"
    state = populated_database(source)
    output = tmp_path / "export"
    manifest = export_database(source, output)
    assert set(manifest["files"]) == {
        "snapshot.sqlite3",
        "state.json",
        "events.csv",
        "trades.csv",
        "funding.csv",
    }
    assert json.loads((output / "state.json").read_text())["balance"] == pytest.approx(1_009.65)
    with (output / "trades.csv").open(newline="") as handle:
        trades = list(csv.DictReader(handle))
    assert trades[0]["net_pnl"] == "9.65"
    assert trades[0]["funding_pnl"] == "-0.25"
    state.db.close()
    state.lock.close()


def test_backup_all_snapshots_every_symbol_and_prunes_safely(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    backups = tmp_path / "backups"
    backups.mkdir()

    # Eligible old backup (valid timestamp format + manifest.json) -> MUST be pruned.
    old_valid = backups / "20260101T000000Z"
    old_valid.mkdir()
    (old_valid / "manifest.json").write_text("{}", encoding="utf-8")

    # Old timestamped folder WITHOUT manifest.json -> MUST NOT be pruned.
    old_no_manifest = backups / "20260102T000000Z"
    old_no_manifest.mkdir()

    # Non-timestamp folder WITH manifest.json -> MUST NOT be pruned.
    unrelated = backups / "manual-archive"
    unrelated.mkdir()
    (unrelated / "manifest.json").write_text("{}", encoding="utf-8")

    # Recent backup within keep_days -> MUST NOT be pruned.
    recent_valid = backups / "20260320T000000Z"
    recent_valid.mkdir()
    (recent_valid / "manifest.json").write_text("{}", encoding="utf-8")

    states = [
        populated_database(data / "btc.sqlite3"),
        populated_database(data / "eth.sqlite3"),
    ]
    try:
        now = datetime(2026, 4, 1, 0, 0, 0, tzinfo=timezone.utc)
        target, manifest = backup_all(data, backups, keep_days=30, now=now)
        assert len(manifest["backups"]) == 2
        assert (target / "btc.sqlite3").is_file()
        assert (target / "eth.sqlite3").is_file()
        assert not old_valid.exists()
        assert old_no_manifest.exists()
        assert unrelated.exists()
        assert recent_valid.exists()
        assert manifest.get("pruned") == ["20260101T000000Z"]
    finally:
        for state in states:
            state.db.close()
            state.lock.close()


def test_clear_recovery_halt_and_lock_protection(tmp_path):
    source = tmp_path / "paper.sqlite3"
    state = populated_database(source)
    state.data["recovery_halt"] = True
    state.save()

    # While live bot holds the lock, clear_recovery_halt must refuse.
    with pytest.raises(RuntimeError):
        clear_recovery_halt(source)

    state.db.close()
    state.lock.close()

    result = clear_recovery_halt(source)
    assert result["previous_recovery_halt"] is True
    assert result["recovery_halt"] is False

    # Re-open and verify cleared.
    reopened = PaperState(source, ["BTC/USDT:USDT"], 1_000)
    try:
        assert reopened.data["recovery_halt"] is False
    finally:
        reopened.db.close()
        reopened.lock.close()


def test_status_fifteen_minute_boundary_non_stale():
    candle_open_ms = 1_700_000_000_000
    # At open + 1800s (15m after candle close at open + 900s): age since close is 900s <= 1800s.
    assert is_status_stale(
        candle_open_ms, 1800, now_seconds=1_700_000_000 + 1_800
    ) is False
    # Strictly past close + 1800s (open + 2701s): stale.
    assert is_status_stale(
        candle_open_ms, 1800, now_seconds=1_700_000_000 + 2_701
    ) is True
