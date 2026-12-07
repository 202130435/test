import io
import json
import urllib.error

import pytest

import notifier
from notifier import (
    TelegramNotifier,
    format_blocked_briefing,
    format_entry_briefing,
    format_exit_briefing,
    take_profit_targets,
)


class DummyResponse:
    def __init__(self, body, status=200):
        self._body = body
        self.status = status

    def read(self):
        return self._body.encode("utf-8")

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_notifier_is_noop_when_unconfigured(monkeypatch):
    called = []
    monkeypatch.setattr(
        notifier.urllib.request, "urlopen", lambda *a, **kw: called.append(1)
    )
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_NOTIFY_BLOCKED", raising=False)

    client = TelegramNotifier.from_env()
    assert not client.enabled
    assert not client.notify_blocked
    assert client.send("hello") is False
    assert called == []


def test_notifier_sends_message_with_timeout_and_payload(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        captured["body"] = json.loads(request.data.decode("utf-8"))
        captured["timeout"] = timeout
        return DummyResponse('{"ok": true, "result": {"message_id": 1}}')

    monkeypatch.setattr(notifier.urllib.request, "urlopen", fake_urlopen)
    client = TelegramNotifier("dummy-token", "123456", timeout=3.5)

    assert client.enabled is True
    assert client.send("테스트 메시지") is True
    assert captured["url"] == "https://api.telegram.org/botdummy-token/sendMessage"
    assert captured["method"] == "POST"
    assert captured["body"]["chat_id"] == "123456"
    assert captured["body"]["text"] == "테스트 메시지"
    assert captured["timeout"] == 3.5


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.URLError("network down"),
        urllib.error.HTTPError(
            "https://api.telegram.org/botsecret-token/sendMessage",
            502,
            "Bad Gateway",
            {},
            io.BytesIO(b"bad gateway"),
        ),
        TimeoutError("timed out"),
    ],
)
def test_notifier_swallows_network_and_http_errors(monkeypatch, capsys, error):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(notifier.urllib.request, "urlopen", fail)
    client = TelegramNotifier("secret-token", "123456")

    assert client.send("hello") is False
    stderr = capsys.readouterr().err
    assert "[notifier]" in stderr
    assert "secret-token" not in stderr


def test_notifier_handles_telegram_ok_false(monkeypatch, capsys):
    monkeypatch.setattr(
        notifier.urllib.request,
        "urlopen",
        lambda *a, **kw: DummyResponse('{"ok": false, "description": "chat not found"}'),
    )
    client = TelegramNotifier("secret-token", "123456")

    assert client.send("hello") is False
    assert "chat not found" in capsys.readouterr().err


def test_take_profit_targets_long_and_short():
    assert take_profit_targets("long", 100.0, 95.0) == pytest.approx((105.0, 110.0, 115.0))
    assert take_profit_targets("short", 100.0, 104.0) == pytest.approx((96.0, 92.0, 88.0))


def test_briefing_formatters_include_required_fields():
    entry = format_entry_briefing(
        symbol="BTC/USDT:USDT",
        side="long",
        entry_price=50_000.0,
        stop_price=49_000.0,
        quantity=0.05,
        notional=2_500.0,
        required_margin=1_250.0,
        risk_budget=50.0,
        leverage=2.0,
        open_interest=12_345.67,
        reasons=("daily and 4h 50/200 bullish alignment", "small bullish cycle turned up"),
        candle_ts=1_700_000_000_000,
    )
    assert "BTC/USDT:USDT LONG" in entry
    assert "50,000.00" in entry
    assert "49,000.00" in entry
    assert "2.00%" in entry
    assert "0.05" in entry
    assert "2,500.00" in entry
    assert "1,250.00" in entry
    assert "50.00" in entry
    assert "51,000.00" in entry
    assert "52,000.00" in entry
    assert "53,000.00" in entry
    assert "12,345.67" in entry
    assert "daily and 4h 50/200 bullish alignment" in entry
    assert "차트" in entry

    exit_msg = format_exit_briefing(
        symbol="BTC/USDT:USDT",
        side="long",
        entry_price=50_000.0,
        exit_price=51_000.0,
        net_pnl=47.5,
        fees=2.5,
        reason="protective stop crossed",
        balance=1_047.5,
        daily_trade_count=2,
        candle_ts=1_700_000_900_000,
    )
    assert "BTC/USDT:USDT LONG" in exit_msg
    assert "50,000.00" in exit_msg
    assert "51,000.00" in exit_msg
    assert "+47.50" in exit_msg
    assert "2.50" in exit_msg
    assert "protective stop crossed" in exit_msg
    assert "1,047.50" in exit_msg
    assert "2회" in exit_msg

    blocked = format_blocked_briefing(
        symbol="ETH/USDT:USDT",
        side="short",
        mark_price=2_500.0,
        reasons=("volume is not confirmed", "oi not reviewed"),
        candle_ts=1_700_000_900_000,
    )
    assert "ETH/USDT:USDT SHORT" in blocked
    assert "2,500.00" in blocked
    assert "volume is not confirmed" in blocked
    assert "oi not reviewed" in blocked


def test_cli_test_flag(monkeypatch, capsys):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.setattr("sys.argv", ["notifier.py", "--test"])
    with pytest.raises(SystemExit) as exc:
        notifier.main()
    assert exc.value.code == 1

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "dummy-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")
    monkeypatch.setenv("TELEGRAM_NOTIFY_BLOCKED", "true")
    sent = []
    monkeypatch.setattr(
        notifier.urllib.request,
        "urlopen",
        lambda req, timeout=None: (sent.append(req), DummyResponse('{"ok": true}'))[1],
    )
    notifier.main()
    assert len(sent) == 1
    assert "sent" in capsys.readouterr().out.lower()
