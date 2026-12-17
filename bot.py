"""Binance spot SMA bot. Defaults to local paper execution."""
import argparse
import hashlib
import json
import math
import os
import signal
import sqlite3
import time
import portalocker

import ccxt
from connectivity import SpotExchange, RegionRestricted, public_read
from state_resources import cleanup_on_error


def signal_from_candles(candles, fast, slow):
    if len(candles) < slow + 1:
        return None
    closes = [float(c[4]) for c in candles]
    def difference(end):
        values = closes[:end] if end else closes
        return sum(values[-fast:]) / fast - sum(values[-slow:]) / slow
    previous, current = difference(-1), difference(0)
    return 'buy' if previous <= 0 < current else 'sell' if previous >= 0 > current else None


# Keep public name `signal` for backwards compatibility with callers/tests.
_sig_module = signal
signal = signal_from_candles


def _timeframe_ms(exchange, timeframe):
    parser = getattr(exchange, 'parse_timeframe', None)
    if callable(parser):
        seconds = parser(timeframe)
    else:
        seconds = ccxt.Exchange.parse_timeframe(timeframe)
    return int(seconds * 1000)


def closed_candles(exchange, symbol, timeframe, limit):
    candles = public_read(exchange, exchange.fetch_ohlcv, symbol, timeframe, limit=limit)
    tf_ms = _timeframe_ms(exchange, timeframe)
    now_ms = exchange.milliseconds() if hasattr(exchange, 'milliseconds') else int(time.time() * 1000)
    closed = [c for c in candles if int(c[0]) + tf_ms <= now_ms]
    if not closed:
        raise ValueError('Insufficient closed candles')
    if now_ms - (int(closed[-1][0]) + tf_ms) >= tf_ms:
        raise ccxt.NetworkError(f'Stale {timeframe} candles; skipping cycle')
    if any(int(b[0]) - int(a[0]) != tf_ms for a, b in zip(closed, closed[1:])):
        raise ccxt.NetworkError(f'Non-contiguous {timeframe} candles')
    return closed


def tradable_position(exchange, symbol, quantity, price):
    amount = float(exchange.amount_to_precision(symbol, max(0, quantity)))
    limits = exchange.market(symbol).get('limits', {})
    return (amount > 0 and amount >= ((limits.get('amount') or {}).get('min') or 0)
            and amount * price >= ((limits.get('cost') or {}).get('min') or 0))


def collect_dust(exchange, data, symbol, price):
    data['position'] = max(0.0, data['position'])
    if not tradable_position(exchange, symbol, data['position'], price):
        data['dust'] = data.get('dust', 0.0) + data['position']
        data['position'] = 0.0


def order_amount(exchange, symbol, budget, price):
    if not math.isfinite(budget) or budget <= 0 or not math.isfinite(price) or price <= 0:
        raise ValueError('Invalid order budget or price')
    market = exchange.market(symbol)
    amount = float(exchange.amount_to_precision(symbol, budget / price))
    limits = market.get('limits', {})
    for kind, value in [('amount', amount), ('cost', amount * price)]:
        bounds = limits.get(kind) or {}
        if bounds.get('min') is not None and value < bounds['min']:
            raise ValueError(f'Order below minimum {kind}')
        if bounds.get('max') is not None and value > bounds['max']:
            raise ValueError(f'Order above maximum {kind}')
    if amount <= 0 or amount * price > budget * 1.000001:
        raise ValueError('Invalid order amount')
    return amount


class State:
    @cleanup_on_error
    def __init__(self, path, identity, cash):
        self.lock = open(str(path) + '.lock', 'a')
        try:
            portalocker.lock(self.lock, portalocker.LOCK_EX | portalocker.LOCK_NB)
        except portalocker.exceptions.LockException:
            self.lock.close()
            raise RuntimeError('Another bot uses this state database')
        self.db = sqlite3.connect(path)
        self.db.execute('PRAGMA busy_timeout=5000')
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, data TEXT)')
        row = self.db.execute('SELECT data FROM state WHERE id=1').fetchone()
        self.data = (
            json.loads(row[0])
            if row
            else dict(
                identity=identity,
                cash=cash,
                position=0.0,
                candle=0,
                pending=None,
                third_party_fees={},
            )
        )
        self.data.setdefault('third_party_fees', {})
        if self.data['identity'] != identity:
            self.close()
            raise ValueError('State belongs to another mode/symbol/strategy; use another database')
        if self.data['pending']:
            self.close()
            raise RuntimeError('Unresolved order: reconcile it with Binance before resuming; do not blindly retry')
        self.save()

    def save(self):
        self.db.execute('INSERT OR REPLACE INTO state VALUES (1,?)', (json.dumps(self.data),))
        self.db.commit()

    def close(self):
        if getattr(self, 'db', None) is not None:
            try:
                self.db.close()
            except sqlite3.Error:
                pass
        if getattr(self, 'lock', None) is not None:
            try:
                self.lock.close()
            except OSError:
                pass


def step(exchange, state, args):
    closed = closed_candles(exchange, args.symbol, args.timeframe, limit=args.slow + 2)
    if len(closed) < args.slow + 1:
        raise ValueError('Insufficient closed candles')
    stamp, price = int(closed[-1][0]), float(closed[-1][4])
    if stamp <= state.data['candle']:
        return
    side = signal(closed, args.fast, args.slow)
    d = state.data
    market = exchange.market(args.symbol)
    collect_dust(exchange, d, args.symbol, price)
    if (side == 'buy' and d['position'] == 0) or (side == 'sell' and d['position'] > 0):
        if side == 'buy':
            budget = min(args.quote_amount, max(0.0, float(d['cash'])) / (1 + args.fee))
            if args.live:
                balance = exchange.fetch_balance()
                free_quote = max(0.0, float(balance['free'].get(market['quote'], 0)))
                budget = min(budget, free_quote / (1 + args.fee))
            amount = order_amount(exchange, args.symbol, budget, price)
        else:
            amount = float(exchange.amount_to_precision(args.symbol, d['position']))
            order_amount(exchange, args.symbol, amount * price, price)
            if args.live:
                free = float(exchange.fetch_balance()['free'].get(market['base'], 0))
                if free < amount:
                    raise ValueError('Insufficient base balance; reconcile position')
        symbol_tag = hashlib.sha256(args.symbol.encode()).hexdigest()[:8]
        client_id = f'spotbot-{symbol_tag}-{stamp}-{side}'
        other_fees = {}
        if args.live:
            # Durable intent precedes submission. Any uncertain result halts restart.
            d['pending'] = client_id
            state.save()
            if side == 'buy':
                order = exchange.create_market_buy_order_with_cost(
                    args.symbol, budget, {'newClientOrderId': client_id}
                )
            else:
                order = exchange.create_order(
                    args.symbol, 'market', 'sell', amount, None, {'newClientOrderId': client_id}
                )
            if order.get('status') != 'closed' or not order.get('filled') or order.get('cost') is None:
                raise RuntimeError('Order not conclusively filled; reconcile pending order')
            filled, cost = float(order['filled']), float(order['cost'])
            fees = order.get('fees') or ([order['fee']] if order.get('fee') else [])
            base_fee = 0.0
            quote_fee = 0.0
            base_ccy = market['base']
            quote_ccy = market['quote']
            for fee_item in fees:
                if not isinstance(fee_item, dict) or fee_item.get('cost') is None:
                    continue
                currency = fee_item.get('currency')
                fee_cost = float(fee_item['cost'])
                if currency == base_ccy:
                    base_fee += fee_cost
                elif currency == quote_ccy:
                    quote_fee += fee_cost
                elif currency:
                    other_fees[currency] = other_fees.get(currency, 0.0) + fee_cost
        else:
            filled, cost, base_fee, quote_fee = amount, amount * price, 0.0, amount * price * args.fee
        if other_fees:
            tracked = d.setdefault('third_party_fees', {})
            for currency, fee_cost in other_fees.items():
                tracked[currency] = float(tracked.get(currency, 0.0)) + fee_cost
        if side == 'buy':
            d['cash'] = max(0.0, float(d['cash']) - (cost + quote_fee))
            d['position'] = max(0.0, float(d['position']) + filled - base_fee)
        else:
            d['cash'] = max(0.0, float(d['cash']) + cost - quote_fee)
            d['position'] = max(0.0, float(d['position']) - filled - base_fee)
            collect_dust(exchange, d, args.symbol, price)
        d['pending'] = None
        event_log = dict(side=side, amount=filled, cost=cost, mode='live' if args.live else 'paper')
        if other_fees:
            event_log['third_party_fees'] = other_fees
        print(json.dumps(event_log), flush=True)
    d['candle'] = stamp
    state.save()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--symbol', default='BTC/USDT')
    p.add_argument('--timeframe', default='1m')
    p.add_argument('--fast', type=int, default=5)
    p.add_argument('--slow', type=int, default=20)
    p.add_argument('--quote-amount', type=float, default=10)
    p.add_argument('--capital', type=float, default=100)
    p.add_argument('--fee', type=float, default=0.001)
    p.add_argument('--timeout-ms', type=int, default=3500)
    p.add_argument('--interval', type=float, default=15)
    p.add_argument('--state', default='paper.sqlite3')
    p.add_argument('--once', action='store_true')
    p.add_argument('--live', action='store_true')
    p.add_argument('--confirm-live', default='')
    args = p.parse_args()
    if not 100 <= args.timeout_ms <= 60000:
        p.error('Timeout must be between 100 and 60000 milliseconds')
    if not all(math.isfinite(v) for v in [args.quote_amount, args.capital, args.fee, args.interval]):
        p.error('Numeric options must be finite')
    if not 0 < args.fast < args.slow <= 500 or not 0 < args.quote_amount <= args.capital or not 0 <= args.fee < 1 or args.interval < 1:
        p.error('Invalid strategy, capital, fee or interval')
    if args.live and (args.confirm_live != 'BINANCE_SPOT_REAL_ORDERS' or args.state == 'paper.sqlite3'):
        p.error('Live mode requires --confirm-live BINANCE_SPOT_REAL_ORDERS and a separate --state')
    config = {'enableRateLimit': True, 'timeout': args.timeout_ms, 'maxRetriesOnFailure': 0, 'options': {'defaultType': 'spot', 'fetchMarkets': {'types': ['spot']}}}
    if args.live:
        if not all(os.getenv(k) for k in ['BINANCE_API_KEY', 'BINANCE_API_SECRET']):
            p.error('Missing Binance credentials in secure environment variables')
        config.update(apiKey=os.environ['BINANCE_API_KEY'], secret=os.environ['BINANCE_API_SECRET'])
    exchange = SpotExchange(config)
    exchange.session.trust_env = True
    state = None
    stop_requested = False

    def _request_stop(_signum, _frame):
        nonlocal stop_requested
        stop_requested = True

    _sig_module.signal(_sig_module.SIGINT, _request_stop)
    if hasattr(_sig_module, 'SIGTERM'):
        _sig_module.signal(_sig_module.SIGTERM, _request_stop)

    try:
        public_read(exchange, exchange.load_markets)
        market = exchange.market(args.symbol)
        if not market.get('spot') or market.get('active') is False:
            p.error('An active spot market is required')
        if args.timeframe not in exchange.timeframes:
            p.error('Unsupported timeframe')
        identity = [args.live, args.symbol, args.timeframe, args.fast, args.slow, args.capital, args.quote_amount, args.fee]
        state = State(args.state, identity, args.capital)
        while not stop_requested:
            try:
                step(exchange, state, args)
            except (ccxt.NetworkError, ccxt.ExchangeNotAvailable) as error:
                if state.data.get('pending'):
                    raise
                print(
                    json.dumps(
                        {'event': 'network_skip', 'reason': type(error).__name__},
                        ensure_ascii=False,
                        separators=(',', ':'),
                    ),
                    flush=True,
                )
                if args.once:
                    raise
            if args.once or stop_requested:
                break
            deadline = time.monotonic() + args.interval
            while not stop_requested and time.monotonic() < deadline:
                time.sleep(min(0.2, max(0.01, deadline - time.monotonic())))
    finally:
        if state is not None:
            state.close()
        if hasattr(exchange, 'close'):
            try:
                exchange.close()
            except Exception:
                pass


if __name__ == '__main__':
    try:
        main()
    except (RegionRestricted, ccxt.BaseError, RuntimeError) as error:
        if isinstance(error, (RegionRestricted, RuntimeError)):
            print(str(error), file=__import__('sys').stderr)
        else:
            print(f'Binance operation failed ({type(error).__name__}); stopped. Check network/account and reconcile any pending order.', file=__import__('sys').stderr)
        raise SystemExit(1)
