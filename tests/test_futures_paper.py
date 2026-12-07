from types import SimpleNamespace

import pytest

from futures_paper import (
    PaperState,
    automatic_assessment,
    current_equity,
    paper_step,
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


def test_paper_step_notifies_once_on_entry_and_exit_and_survives_failure(tmp_path):
    class RecordingNotifier:
        def __init__(self, notify_blocked=False, fail=False):
            self.notify_blocked = notify_blocked
            self.fail = fail
            self.messages = []

        def send(self, text):
            self.messages.append(text)
            if self.fail:
                raise RuntimeError("telegram unreachable")
            return True

    exchange = Exchange()
    state = PaperState(tmp_path / "paper.db", ["test"], 1_000)
    notifier = RecordingNotifier(fail=True)

    paper_step(
        exchange,
        state,
        args(),
        StrategyConfig(),
        RiskConfig(),
        complete_assessment,
        notifier=notifier,
    )
    assert len(notifier.messages) == 1
    assert "[진입 브리핑]" in notifier.messages[0]
    assert state.data["position"]["side"] == "long"
    assert state.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1

    # Duplicate candle does not resend notification.
    paper_step(
        exchange,
        state,
        args(),
        StrategyConfig(),
        RiskConfig(),
        complete_assessment,
        notifier=notifier,
    )
    assert len(notifier.messages) == 1

    # Exit triggers exactly one exit briefing and DB commit still succeeds despite failure.
    first_candle = state.data["candle"]
    exchange.trigger = exchange.trigger + [[first_candle + 900_000, 90, 91, 89, 90, 2]]
    paper_step(
        exchange,
        state,
        args(),
        StrategyConfig(),
        RiskConfig(),
        complete_assessment,
        notifier=notifier,
    )
    assert len(notifier.messages) == 2
    assert "[청산 브리핑]" in notifier.messages[1]
    assert state.data["position"] is None
    assert state.db.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1
    state.db.close()
    state.lock.close()


def test_paper_step_blocked_notification_respects_flag(tmp_path):
    class RecordingNotifier:
        def __init__(self, notify_blocked):
            self.notify_blocked = notify_blocked
            self.messages = []

        def send(self, text):
            self.messages.append(text)
            return True

    def failing_assessment(*unused):
        return ChecklistAssessment(
            signal_reviewed=True,
            location_reviewed=True,
            location_valid=False,
            timeframe_reviewed=True,
            timeframe_aligned=True,
            volume_reviewed=True,
            volume_confirmed=True,
            repeated_signal_risk_reviewed=True,
            structure_reviewed=True,
            structure_confirmed=True,
            oi_reviewed=True,
        )

    for notify_blocked, expected_count in ((False, 0), (True, 1)):
        exchange = Exchange()
        state = PaperState(tmp_path / f"blocked-{notify_blocked}.db", ["test"], 1_000)
        notifier = RecordingNotifier(notify_blocked=notify_blocked)
        paper_step(
            exchange,
            state,
            args(),
            StrategyConfig(),
            RiskConfig(),
            failing_assessment,
            notifier=notifier,
        )
        assert len(notifier.messages) == expected_count
        if expected_count:
            assert "[진입 차단]" in notifier.messages[0]
        state.db.close()
        state.lock.close()

