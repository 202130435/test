import json
import sqlite3
from types import SimpleNamespace

import ccxt
import pytest

from futures_paper import (
    FUNDING_INTERVAL_MS,
    PaperState,
    automatic_assessment,
    candle_session_id,
    current_equity,
    paper_step,
    settle_funding,
)
from futures_risk import RiskConfig
from futures_strategy import StrategyConfig
from trade_checklist import ChecklistAssessment


def candles(closes, start=0, volumes=None, interval=900_000):
    volumes = volumes or [1] * len(closes)
    return [
        [start + index * interval, close, close + 1, max(0.01, close - 1), close, volume]
        for index, (close, volume) in enumerate(zip(closes, volumes))
    ]


def rising():
    return candles([100 + index * 0.25 for index in range(220)])


def turn_up(start=0):
    return candles([100] * 21 + [110], start=start, volumes=[1] * 21 + [2])


def turn_down(start=0):
    return candles([100] * 21 + [90], start=start, volumes=[1] * 21 + [2])


class Exchange:
    def __init__(self):
        self.trigger = turn_up(1_700_006_400_000)
        self.has = {"fetchOpenInterest": True}

    def fetch_ohlcv(self, symbol, timeframe, limit):
        interval = {'1d': 86_400_000, '4h': 14_400_000, '15m': 900_000}[timeframe]
        if timeframe in {'1d', '4h'}:
            end = self.milliseconds() // interval * interval
            values = candles([100 + i * .25 for i in range(220)], end - 220 * interval, interval=interval)
        else:
            values = self.trigger
        forming = [values[-1][0] + interval, 0, 0, 0, values[-1][4], 0]
        return values + [forming]

    def milliseconds(self):
        return self.trigger[-1][0] + 900_000

    def amount_to_precision(self, symbol, amount):
        return str(int(amount * 1000) / 1000)

    def price_to_precision(self, symbol, price):
        return f'{price:.2f}'

    def market(self, symbol):
        return {'contractSize': 1, 'limits': {'amount': {'min': .001}, 'cost': {'min': 5}}}

    def fetch_funding_rate_history(self, *unused, **kwargs):
        return []

    def fetch_open_interest(self, symbol):
        return {"openInterestAmount": 1234}


def args():
    return SimpleNamespace(
        symbol="BTC/USDT:USDT",
        leverage=2,
        fee=0.0005,
        slippage=0.0005,
        volume_multiplier=1.2,
    )


def complete_assessment(*unused):
    return ChecklistAssessment(
        signal_reviewed=True,
        location_reviewed=True,
        location_valid=True,
        timeframe_reviewed=True,
        timeframe_aligned=True,
        volume_reviewed=True,
        volume_confirmed=True,
        repeated_signal_risk_reviewed=True,
        structure_reviewed=True,
        structure_confirmed=True,
        oi_reviewed=True,
    )


def test_paper_entry_deduplication_and_exit(tmp_path, capsys):
    exchange = Exchange()
    state = PaperState(tmp_path / "paper.db", ["test"], 1_000)
    strategy = StrategyConfig()
    risk = RiskConfig()

    paper_step(exchange, state, args(), strategy, risk, complete_assessment)
    assert state.data["position"]["side"] == "long"
    assert state.data["balance"] < 1_000
    first_candle = state.data["candle"]

    paper_step(exchange, state, args(), strategy, risk, complete_assessment)
    assert state.data["candle"] == first_candle
    assert "already_processed" in capsys.readouterr().out

    next_candle = [first_candle + 900_000, 90, 91, 89, 90, 2]
    exchange.trigger = exchange.trigger + [next_candle]
    paper_step(exchange, state, args(), strategy, risk, complete_assessment)
    assert state.data["position"] is None
    assert len(state.data["trades"]) == 1
    assert state.data["daily"]["trade_count"] == 1
    assert state.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 2
    assert state.db.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1


def test_equity_marks_long_and_short_positions():
    long_data = {
        "balance": 990,
        "position": {"side": "long", "entry_price": 100, "quantity": 2},
    }
    short_data = {
        "balance": 990,
        "position": {"side": "short", "entry_price": 100, "quantity": 2},
    }
    assert current_equity(long_data, 105) == pytest.approx(1_000)
    assert current_equity(short_data, 95) == pytest.approx(1_000)


def test_automatic_checklist_requires_oi_and_volume_confirmation():
    trigger = candles([100] * 22, volumes=[1] * 22)
    assessment = automatic_assessment(trigger, "long", False, 1.2)
    assert not assessment.oi_reviewed
    assert not assessment.volume_confirmed


def test_candle_session_id_works_without_tzdata(monkeypatch):
    import zoneinfo

    def _no_tzdata(_key):
        raise zoneinfo.ZoneInfoNotFoundError("no tzdata")

    monkeypatch.setattr(zoneinfo, "ZoneInfo", _no_tzdata)
    # 2026-01-01 14:59:59 UTC == 2026-01-01 23:59:59 KST
    assert candle_session_id(1_767_279_599_000) == "2026-01-01"
    # 2026-01-01 15:00:00 UTC == 2026-01-02 00:00:00 KST
    assert candle_session_id(1_767_279_600_000) == "2026-01-02"


def test_lightweight_probe_skips_heavy_fetches_when_already_processed(tmp_path):
    calls = []

    class TrackingExchange(Exchange):
        def fetch_ohlcv(self, symbol, timeframe, limit):
            calls.append((timeframe, limit))
            return super().fetch_ohlcv(symbol, timeframe, limit)

    exchange = TrackingExchange()
    state = PaperState(tmp_path / "probe.db", ["test"], 1_000)
    try:
        paper_step(exchange, state, args(), StrategyConfig(), RiskConfig(), complete_assessment)
        calls.clear()
        paper_step(exchange, state, args(), StrategyConfig(), RiskConfig(), complete_assessment)
        assert calls == [("15m", 5)]
    finally:
        state.db.close()
        state.lock.close()


def test_historical_4h_gap_outside_window_and_flat_over_1000_gap_recovery(tmp_path):
    class Historical4hGapExchange(Exchange):
        def fetch_ohlcv(self, symbol, timeframe, limit):
            values = super().fetch_ohlcv(symbol, timeframe, limit)
            if timeframe == "4h":
                # Drop 1 old 4h candle far before the required 201-candle window.
                return values[:5] + values[6:]
            return values

    exchange = Historical4hGapExchange()
    state = PaperState(tmp_path / "gap4h.db", ["test"], 1_000)
    try:
        paper_step(exchange, state, args(), StrategyConfig(), RiskConfig(), complete_assessment)
        assert state.data["position"]["side"] == "long"

        # Close position so account is flat, then jump >1000 candles forward.
        state.data["position"] = None
        state.save()
        for candle in exchange.trigger:
            candle[0] += 1_500 * 900_000

        # Flat account recovers cleanly from safe index (required - 1) without infinite loop.
        paper_step(exchange, state, args(), StrategyConfig(), RiskConfig(), complete_assessment)
        assert state.data["recovery_halt"] is True
        assert state.data["candle"] == exchange.trigger[-1][0]
        assert state.data["position"] is None
        assert (
            state.db.execute(
                "SELECT COUNT(*) FROM events WHERE event='gap_warning'"
            ).fetchone()[0]
            == 1
        )
    finally:
        state.db.close()
        state.lock.close()


def test_funding_jitter_entry_exclusion_exit_inclusion_and_consecutive_losses(tmp_path):
    slot_8h = 1_700_035_200_000  # Exact 8h UTC boundary (divisible by 28_800_000)
    assert slot_8h % FUNDING_INTERVAL_MS == 0

    # 1) Entry at exact 08:00:00.000 UTC -> fundingTime at 08:00:00.005 (+5ms) MUST be excluded.
    state_entry = PaperState(tmp_path / "f_entry.db", ["test"], 1_000)
    state_entry.data["position"] = {
        "side": "long",
        "entry_price": 100.0,
        "stop_price": 90.0,
        "quantity": 1.0,
        "entry_fee": 0.05,
        "opened_at": slot_8h - 900_000,
        "funding_after": slot_8h,
        "funding_pnl": 0.0,
        "liquidation_price": 50.0,
    }
    state_entry.save()

    funding_calls = []

    class JitterExchange(Exchange):
        def fetch_funding_rate_history(self, symbol, since=None, limit=1000, params=None):
            funding_calls.append((since, params))
            return [
                {
                    "timestamp": slot_8h + 5,
                    "fundingRate": 0.01,
                    "info": {"markPrice": "100"},
                }
            ]

    ex = JitterExchange()
    try:
        # Candle 08:00..08:15 after entry at 08:00 does NOT cross the next 8h boundary -> 0 funding.
        delta_entry = settle_funding(
            ex, state_entry, args(), [slot_8h, 100, 101, 99, 100, 1]
        )
        assert delta_entry == 0.0
        assert funding_calls == []

        # Even if skipping ahead to 16:00, slot_8h + 5 maps to slot_8h == after -> still excluded.
        delta_later = settle_funding(
            ex,
            state_entry,
            args(),
            [slot_8h + FUNDING_INTERVAL_MS - 900_000, 100, 101, 99, 100, 1],
        )
        assert delta_later == 0.0
        assert state_entry.data["position"]["funding_pnl"] == 0.0
    finally:
        state_entry.db.close()
        state_entry.lock.close()

    # 2) Held across 08:00 and closed at 08:00 candle close -> fundingTime = 08:00:00.005 included,
    #    and when funding turns a gross winner into a net loss, consecutive_losses increments!
    ex_exit = JitterExchange()
    # Position opens on trigger[21] closing at slot_8h - 900_000 (07:45 UTC).
    start_ts = slot_8h - 23 * 900_000
    ex_exit.trigger = turn_up(start_ts)
    assert ex_exit.trigger[-1][0] + 900_000 == slot_8h - 900_000

    state_exit = PaperState(tmp_path / "f_exit.db", ["test"], 1_000)
    try:
        paper_step(ex_exit, state_exit, args(), StrategyConfig(), RiskConfig(), complete_assessment)
        assert state_exit.data["position"] is not None
        # Adjust entry/qty so exit at 110.5 is a tiny gross winner, overwhelmed by funding loss.
        state_exit.data["position"]["entry_price"] = 109.5
        state_exit.data["position"]["stop_price"] = 90.0
        state_exit.data["position"]["quantity"] = 2.0
        state_exit.data["position"]["entry_fee"] = 0.05
        state_exit.save()

        # Next candle 07:45..08:00 closes at slot_8h with strategy exit (trend turn down, no stop hit).
        # Trigger a signal exit by dropping close slightly below fast/slow crossover while keeping > entry.
        ex_exit.trigger = ex_exit.trigger + [[slot_8h - 900_000, 110.5, 111.0, 109.8, 109.9, 2]]
        funding_calls.clear()
        # Force an exit decision via strategy_config or exit directly on candle close.
        # Move stop below low so exit_at_open is False and candle crosses 08:00 boundary.
        ex_exit.fetch_funding_rate_history = lambda symbol, since=None, limit=1000, params=None: (
            funding_calls.append((since, params))
            or [{"timestamp": slot_8h + 5, "fundingRate": 0.05, "info": {"markPrice": "110"}}]
        )
        # Make trigger cross bearish right on candle 22 at close 110.0 (> entry 109.0 -> gross profit, funding = -11.0).
        state_exit.data["position"]["entry_price"] = 109.0
        state_exit.save()
        ex_exit.trigger = candles(
            [115.0] * 21 + [116.0, 110.0],
            start=start_ts,
            volumes=[1] * 21 + [2, 2],
        )
        ex_exit.trigger[-1] = [slot_8h - 900_000, 115.0, 116.0, 109.8, 110.0, 2]
        state_exit.data["candle"] = slot_8h - 2 * 900_000
        state_exit.save()

        paper_step(ex_exit, state_exit, args(), StrategyConfig(), RiskConfig(), complete_assessment)
        assert funding_calls, "Expected funding history lookup across 8h boundary"
        assert funding_calls[0][1]["endTime"] == slot_8h + 60_000
        assert state_exit.data["position"] is None
        trade = state_exit.data["trades"][-1]
        assert trade["gross_pnl"] - trade["fees"] > 0
        assert trade["funding_pnl"] == pytest.approx(-11.0)
        assert trade["net_pnl"] < 0
        assert state_exit.data["daily"]["consecutive_losses"] == 1
    finally:
        state_exit.db.close()
        state_exit.lock.close()


def test_isolated_liquidation_cap_keeps_balance_delta_equal_to_net_pnl(tmp_path):
    exchange = Exchange()
    state = PaperState(tmp_path / "liq.db", ["test"], 1_000)
    try:
        balance_before_entry = state.data["balance"]
        paper_step(exchange, state, args(), StrategyConfig(), RiskConfig(), complete_assessment)
        pos = state.data["position"]
        assert pos is not None
        isolated_margin = pos["entry_price"] * pos["quantity"] / args().leverage
        entry_fee = pos["entry_fee"]
        funding_pnl = -15.0
        pos["funding_pnl"] = funding_pnl
        state.data["balance"] += funding_pnl
        state.save()

        # Catastrophic gap below BOTH protective stop AND liquidation price (~55.28).
        next_ts = state.data["candle"] + 900_000
        exchange.trigger = exchange.trigger + [[next_ts, 10.0, 12.0, 5.0, 10.0, 2]]
        paper_step(exchange, state, args(), StrategyConfig(), RiskConfig(), complete_assessment)

        assert state.data["position"] is None
        trade = state.data["trades"][-1]
        assert trade["reason"] == "approximate liquidation crossed"
        expected_net_pnl = -isolated_margin - entry_fee + funding_pnl
        assert trade["funding_pnl"] == pytest.approx(funding_pnl)
        assert trade["net_pnl"] == pytest.approx(expected_net_pnl)
        assert trade["net_pnl"] < -isolated_margin
        assert state.data["balance"] - balance_before_entry == pytest.approx(trade["net_pnl"])
        assert (
            trade["gross_pnl"] - trade["fees"] + trade["funding_pnl"]
            == pytest.approx(trade["net_pnl"])
        )
    finally:
        state.db.close()
        state.lock.close()


def test_funding_delayed_publish_retries_without_advancing_cursor(tmp_path):
    slot_8h = 1_700_035_200_000  # Exact 8h UTC boundary
    assert slot_8h % FUNDING_INTERVAL_MS == 0

    state = PaperState(tmp_path / "f_delay.db", ["test"], 1_000)
    state.data["position"] = {
        "side": "long",
        "entry_price": 100.0,
        "stop_price": 90.0,
        "quantity": 2.0,
        "entry_fee": 0.1,
        "opened_at": slot_8h - 2 * 900_000,
        "funding_after": slot_8h - 900_000,
        "funding_pnl": 0.0,
        "liquidation_price": 50.0,
    }
    state.save()

    class DelayedFundingExchange(Exchange):
        def __init__(self):
            super().__init__()
            self.now_ms = slot_8h + 10_000  # +10s after 8h boundary
            self.published = False

        def milliseconds(self):
            return self.now_ms

        def fetch_funding_rate_history(self, symbol, since=None, limit=1000, params=None):
            if not self.published:
                return []
            return [
                {
                    "timestamp": slot_8h + 5,
                    "fundingRate": 0.01,
                    "info": {"markPrice": "100"},
                }
            ]

    ex = DelayedFundingExchange()
    candle = [slot_8h - 900_000, 100, 101, 99, 100, 1]
    try:
        with pytest.raises(ccxt.NetworkError, match="not yet published"):
            settle_funding(ex, state, args(), candle)
        assert state.data["position"]["funding_after"] == slot_8h - 900_000
        assert state.data["position"]["funding_pnl"] == 0.0

        ex.published = True
        ex.now_ms = slot_8h + 25_000
        delta = settle_funding(ex, state, args(), candle)
        assert delta == pytest.approx(-2.0)
        assert state.data["position"]["funding_after"] == slot_8h
        assert state.data["position"]["funding_pnl"] == pytest.approx(-2.0)
    finally:
        state.db.close()
        state.lock.close()


def test_single_missing_15m_candle_after_last_recovers_when_flat(tmp_path):
    exchange = Exchange()
    state = PaperState(tmp_path / "single_gap.db", ["test"], 1_000)
    try:
        paper_step(exchange, state, args(), StrategyConfig(), RiskConfig(), complete_assessment)
        first_candle = state.data["candle"]
        state.data["position"] = None
        state.save()

        # Omit exactly one 15m candle right after `last` (+900_000 missing).
        gap_candle_1 = [first_candle + 2 * 900_000, 110, 111, 109, 110, 1]
        gap_candle_2 = [first_candle + 3 * 900_000, 110, 111, 109, 110, 1]
        exchange.trigger = exchange.trigger + [gap_candle_1, gap_candle_2]

        paper_step(exchange, state, args(), StrategyConfig(), RiskConfig(), complete_assessment)
        assert state.data["recovery_halt"] is True
        assert state.data["candle"] == gap_candle_2[0]
        assert state.data["position"] is None
    finally:
        state.db.close()
        state.lock.close()


def test_single_missing_15m_candle_with_open_position_halts_with_runtime_error(tmp_path):
    exchange = Exchange()
    state = PaperState(tmp_path / "open_single_gap.db", ["test"], 1_000)
    try:
        paper_step(exchange, state, args(), StrategyConfig(), RiskConfig(), complete_assessment)
        assert state.data["position"] is not None
        first_candle = state.data["candle"]

        # Omit exactly one 15m candle right after `last` while holding an open position.
        gap_candle = [first_candle + 2 * 900_000, 110, 111, 109, 110, 1]
        exchange.trigger = exchange.trigger + [gap_candle]

        with pytest.raises(RuntimeError, match="history"):
            paper_step(exchange, state, args(), StrategyConfig(), RiskConfig(), complete_assessment)
        assert state.data["recovery_halt"] is True
        assert (
            state.db.execute(
                "SELECT COUNT(*) FROM events WHERE event='gap_warning'"
            ).fetchone()[0]
            == 1
        )
    finally:
        state.db.close()
        state.lock.close()


def test_funding_induced_insolvency_forces_immediate_liquidation(tmp_path):
    slot_8h = 1_700_035_200_000  # Exact 8h UTC boundary
    assert slot_8h % FUNDING_INTERVAL_MS == 0

    exchange = Exchange()
    # Entry closes at slot_8h - 900_000 (07:45 UTC); next candle closes at slot_8h (08:00 UTC).
    exchange.trigger = turn_up(slot_8h - 23 * 900_000)
    state = PaperState(tmp_path / "funding_insolvent.db", ["test"], 1_000)
    try:
        paper_step(exchange, state, args(), StrategyConfig(), RiskConfig(), complete_assessment)
        pos = state.data["position"]
        assert pos is not None
        assert pos["stop_price"] < 109.0
        assert pos["liquidation_price"] < 109.0

        # Next candle stays well above stop & liquidation prices, but huge negative funding drains equity <= 0.
        next_ts = state.data["candle"] + 900_000
        assert next_ts + 900_000 == slot_8h
        exchange.trigger = exchange.trigger + [[next_ts, 110.0, 111.0, 109.5, 110.0, 2]]
        exchange.fetch_funding_rate_history = lambda *a, **kw: [
            {"timestamp": slot_8h + 5, "fundingRate": 50.0, "info": {"markPrice": "110"}}
        ]

        paper_step(exchange, state, args(), StrategyConfig(), RiskConfig(), complete_assessment)
        assert state.data["position"] is None
        assert state.data["bankrupt"] is True
        assert state.data["daily"]["halted"] is True
        assert state.data["daily"]["halt_reason"] == "account insolvent"
        assert state.data["trades"][-1]["reason"] == "approximate liquidation crossed"
    finally:
        state.db.close()
        state.lock.close()


def test_legacy_trades_unique_opened_at_migrates_and_supports_partial_exits(tmp_path):
    db_path = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE state (id INTEGER PRIMARY KEY, data TEXT)")
    conn.execute(
        """
        CREATE TABLE trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            opened_at INTEGER NOT NULL UNIQUE,
            closed_at INTEGER NOT NULL,
            side TEXT NOT NULL,
            entry_price REAL NOT NULL,
            exit_price REAL NOT NULL,
            quantity REAL NOT NULL,
            gross_pnl REAL NOT NULL,
            fees REAL NOT NULL,
            net_pnl REAL NOT NULL,
            reason TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO state VALUES (1, ?)",
        (
            json.dumps(
                {
                    "identity": ["test"],
                    "balance": 1009.5,
                    "position": None,
                    "candle": 1000,
                    "daily": None,
                    "trades": [],
                }
            ),
        ),
    )
    conn.execute(
        """
        INSERT INTO trades (opened_at,closed_at,side,entry_price,exit_price,quantity,gross_pnl,fees,net_pnl,reason)
        VALUES (1000, 2000, 'long', 100.0, 110.0, 1.0, 10.0, 0.5, 9.5, 'partial_1')
        """
    )
    conn.commit()
    conn.close()

    state = PaperState(db_path, ["test"], 1_000)
    try:
        # Index created and schema migrated to composite UNIQUE(opened_at, closed_at).
        indexes = {
            row[0]
            for row in state.db.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='trades'"
            )
        }
        assert "idx_trades_closed_at" in indexes

        # Second partial exit sharing the same opened_at with a different closed_at succeeds.
        state.record_trade(
            {
                "opened_at": 1000,
                "closed_at": 3000,
                "side": "long",
                "entry_price": 100.0,
                "exit_price": 115.0,
                "quantity": 1.0,
                "gross_pnl": 15.0,
                "fees": 0.5,
                "funding_pnl": 0.2,
                "net_pnl": 14.7,
                "reason": "partial_2",
            }
        )
        # Duplicate (opened_at, closed_at) is ignored cleanly.
        state.record_trade(
            {
                "opened_at": 1000,
                "closed_at": 3000,
                "side": "long",
                "entry_price": 100.0,
                "exit_price": 115.0,
                "quantity": 1.0,
                "gross_pnl": 15.0,
                "fees": 0.5,
                "funding_pnl": 0.2,
                "net_pnl": 14.7,
                "reason": "duplicate",
            }
        )
        state.db.commit()
        rows = state.db.execute(
            "SELECT opened_at, closed_at, funding_pnl, reason FROM trades ORDER BY closed_at"
        ).fetchall()
        assert rows == [
            (1000, 2000, 0.0, "partial_1"),
            (1000, 3000, 0.2, "partial_2"),
        ]
    finally:
        state.db.close()
        state.lock.close()
