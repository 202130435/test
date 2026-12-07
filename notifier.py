"""Telegram briefing notifier for futures paper-trading scanner.

Uses only the Python standard library (urllib.request) and never places orders.
When TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is unset, notifications are quietly
disabled so local development and automated tests are unaffected.
"""

import argparse
from datetime import datetime, timezone
import json
import os
import sys
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo


KST = ZoneInfo("Asia/Seoul")
TRUTHY = {"1", "true", "yes", "on"}


def _format_price(value):
    number = float(value)
    if abs(number) >= 1_000:
        return f"{number:,.2f}"
    if abs(number) >= 1:
        return f"{number:,.4f}".rstrip("0").rstrip(".")
    return f"{number:.6f}".rstrip("0").rstrip(".")


def _format_money(value, signed=False):
    number = float(value)
    prefix = "+" if signed and number > 0 else ""
    return f"{prefix}{number:,.2f}"


def _format_quantity(value):
    return f"{float(value):.6f}".rstrip("0").rstrip(".")


def _format_kst(timestamp_ms):
    if timestamp_ms is None:
        return None
    instant = datetime.fromtimestamp(float(timestamp_ms) / 1000, tz=timezone.utc)
    return instant.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")


def _side_label(side):
    text = str(side or "").strip().lower()
    if "long" in text:
        return "LONG"
    if "short" in text:
        return "SHORT"
    return text.upper() or "UNKNOWN"


def take_profit_targets(side, entry_price, stop_price):
    """Return (1R, 2R, 3R) partial take-profit reference prices."""
    entry = float(entry_price)
    stop = float(stop_price)
    risk_distance = abs(entry - stop)
    direction = 1.0 if _side_label(side) == "LONG" else -1.0
    return (
        entry + direction * risk_distance,
        entry + direction * risk_distance * 2.0,
        entry + direction * risk_distance * 3.0,
    )


def format_entry_briefing(
    *,
    symbol,
    side,
    entry_price,
    stop_price,
    quantity,
    notional,
    required_margin,
    risk_budget,
    leverage=None,
    open_interest=None,
    reasons=(),
    candle_ts=None,
):
    """Format a mobile-friendly Korean entry briefing for manual chart review."""
    label = _side_label(side)
    entry = float(entry_price)
    stop = float(stop_price)
    stop_distance_pct = (abs(entry - stop) / entry * 100.0) if entry > 0 else 0.0
    tp_1r, tp_2r, tp_3r = take_profit_targets(label, entry, stop)
    stamp = _format_kst(candle_ts)
    leverage_text = f" ({float(leverage):g}x)" if leverage is not None else ""
    oi_text = f"{float(open_interest):,.2f}" if open_interest is not None else "확인 불가"
    reason_lines = [f"- {item}" for item in (reasons or ())] or ["- 조건 충족"]

    lines = [
        f"[진입 브리핑] {symbol} {label}",
    ]
    if stamp:
        lines.append(f"기준 봉: {stamp}")
    lines.extend(
        [
            "",
            f"• 진입 기준가: {_format_price(entry)} USDT",
            f"• 권장 손절가: {_format_price(stop)} USDT (손절 거리 {stop_distance_pct:.2f}%)",
            "",
            "[1R 포지션 가이드]",
            f"• 권장 수량: {_format_quantity(quantity)}",
            f"• 명목가치: {_format_money(notional)} USDT{leverage_text}",
            f"• 필요 증거금: {_format_money(required_margin)} USDT",
            f"• 허용 손실액(1R): {_format_money(risk_budget)} USDT",
            "",
            "[분할 익절 참고가]",
            f"• 1R: {_format_price(tp_1r)} USDT",
            f"• 2R: {_format_price(tp_2r)} USDT",
            f"• 3R: {_format_price(tp_3r)} USDT",
            "",
            f"• 미결제약정(OI): {oi_text}",
            "• 진입 근거:",
            *reason_lines,
            "",
            "⚠️ 자동 주문이 아닌 참고 브리핑입니다. 수동 진입 전 차트·호가·유동성을 직접 확인하세요.",
        ]
    )
    return "\n".join(lines)


def format_exit_briefing(
    *,
    symbol,
    side,
    entry_price,
    exit_price,
    net_pnl,
    fees,
    reason,
    balance,
    daily_trade_count,
    funding_pnl=0.0,
    candle_ts=None,
):
    """Format a mobile-friendly Korean exit briefing."""
    label = _side_label(side)
    stamp = _format_kst(candle_ts)
    lines = [
        f"[청산 브리핑] {symbol} {label}",
    ]
    if stamp:
        lines.append(f"기준 봉: {stamp}")
    lines.extend(
        [
            "",
            f"• 진입가: {_format_price(entry_price)} USDT",
            f"• 청산가: {_format_price(exit_price)} USDT",
            f"• 순손익: {_format_money(net_pnl, signed=True)} USDT (수수료 {_format_money(fees)} USDT 포함)",
        ]
    )
    if funding_pnl:
        lines.append(f"• 누적 펀딩비: {_format_money(funding_pnl, signed=True)} USDT")
    lines.extend(
        [
            f"• 청산 사유: {reason}",
            "",
            f"• 가상 잔고: {_format_money(balance)} USDT",
            f"• 당일 거래 횟수: {int(daily_trade_count)}회",
        ]
    )
    return "\n".join(lines)


def format_blocked_briefing(
    *,
    symbol,
    side,
    mark_price,
    reasons=(),
    candle_ts=None,
):
    """Format a mobile-friendly Korean blocked-signal briefing."""
    label = _side_label(side)
    stamp = _format_kst(candle_ts)
    reason_lines = [f"- {item}" for item in (reasons or ())] or ["- 차단 사유 없음"]
    lines = [
        f"[진입 차단] {symbol} {label}",
    ]
    if stamp:
        lines.append(f"기준 봉: {stamp}")
    lines.extend(
        [
            "",
            f"• 기준가: {_format_price(mark_price)} USDT",
            "• 차단 사유:",
            *reason_lines,
        ]
    )
    return "\n".join(lines)


class TelegramNotifier:
    """Send briefings via Telegram Bot API without interrupting the scanner."""

    def __init__(
        self,
        bot_token=None,
        chat_id=None,
        *,
        notify_blocked=False,
        timeout=5.0,
        api_base="https://api.telegram.org",
    ):
        self.bot_token = (bot_token or "").strip()
        self.chat_id = str(chat_id).strip() if chat_id is not None else ""
        self.notify_blocked = bool(notify_blocked)
        self.timeout = float(timeout)
        self.api_base = api_base.rstrip("/")

    @property
    def enabled(self):
        return bool(self.bot_token and self.chat_id)

    @classmethod
    def from_env(cls, timeout=5.0):
        notify_blocked = (
            os.getenv("TELEGRAM_NOTIFY_BLOCKED", "").strip().lower() in TRUTHY
        )
        return cls(
            bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
            chat_id=os.getenv("TELEGRAM_CHAT_ID", ""),
            notify_blocked=notify_blocked,
            timeout=timeout,
        )

    def send(self, text):
        if not self.enabled:
            return False
        url = f"{self.api_base}/bot{self.bot_token}/sendMessage"
        body = json.dumps(
            {
                "chat_id": self.chat_id,
                "text": str(text),
                "disable_web_page_preview": True,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                status = getattr(response, "status", response.getcode())
                raw = response.read().decode("utf-8", errors="replace")
            if not 200 <= status < 300:
                print(
                    f"[notifier] Telegram HTTP {status}; notification skipped",
                    file=sys.stderr,
                    flush=True,
                )
                return False
            parsed = json.loads(raw)
            if not isinstance(parsed, dict) or not parsed.get("ok"):
                description = (
                    parsed.get("description") if isinstance(parsed, dict) else "invalid response"
                )
                print(
                    f"[notifier] Telegram API error: {description}",
                    file=sys.stderr,
                    flush=True,
                )
                return False
            return True
        except urllib.error.HTTPError as error:
            print(
                f"[notifier] Telegram HTTP {error.code}: {error.reason}",
                file=sys.stderr,
                flush=True,
            )
            return False
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
            print(
                f"[notifier] Telegram send failed ({type(error).__name__}): {error}",
                file=sys.stderr,
                flush=True,
            )
            return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--test",
        action="store_true",
        help="Send a one-off Telegram connectivity test message.",
    )
    args = parser.parse_args()
    if not args.test:
        parser.print_help()
        return

    notifier = TelegramNotifier.from_env()
    if not notifier.enabled:
        print(
            "TELEGRAM_BOT_TOKEN 또는 TELEGRAM_CHAT_ID가 설정되어 있지 않습니다.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    now = datetime.now(tz=KST).strftime("%Y-%m-%d %H:%M:%S KST")
    ok = notifier.send(
        f"[CoinPilot Lab] 텔레그램 브리핑 알림 연결 테스트 성공\n시각: {now}"
    )
    if not ok:
        raise SystemExit(1)
    print("Telegram test message sent.")


if __name__ == "__main__":
    main()
