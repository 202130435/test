from types import SimpleNamespace
import ccxt
import pytest
from bot import State, signal, order_amount, step

TF_1M = 60_000
BASE_TS = 1_700_000_040_000


class Exchange:
    def __init__(self, fail=False, order_response=None, now_offset_ms=30_000):
        self.urls = {'api': {'public': 'https://api.binance.com/api/v3'}}
        self.orders = []
        self.buy_cost_orders = []
        self.fail = fail
        self.order_response = order_response
        self.now_offset_ms = now_offset_ms

    def milliseconds(self):
        # 4 closed candles at BASE_TS + 0..3*TF_1M; 5th candle at +4*TF_1M is still forming.
        return BASE_TS + 4 * TF_1M + self.now_offset_ms

    def market(self, symbol):
        return {'base': 'BTC', 'quote': 'USDT', 'limits': {'amount': {'min': 0.001}, 'cost': {'min': 5}}}

    def amount_to_precision(self, symbol, amount):
        return str(int(amount * 1000) / 1000)

    def fetch_ohlcv(self, *args, **kwargs):
        return [
            [BASE_TS + i * TF_1M, 0, 0, 0, price, 0]
            for i, price in enumerate([10, 9, 8, 20, 999])
        ]

    def fetch_balance(self):
        return {'free': {'USDT': 100, 'BTC': 10}}

    def create_market_buy_order_with_cost(self, symbol, cost, params=None):
        self.buy_cost_orders.append((symbol, cost, params))
        if self.fail:
            raise TimeoutError('uncertain submission')
        if self.order_response is not None:
            return self.order_response
        return {'status': 'closed', 'filled': 0.5, 'cost': 10, 'fees': []}

    def create_order(self, *args):
        self.orders.append(args)
        if self.fail:
            raise TimeoutError('uncertain submission')
        if self.order_response is not None:
            return self.order_response
        return {'status': 'closed', 'filled': 0.5, 'cost': 10, 'fees': []}


def args(live=False):
    return SimpleNamespace(symbol='BTC/USDT', timeframe='1m', fast=2, slow=3, quote_amount=10, fee=0.001, live=live)


def test_crossovers():
    candles = lambda values: [[0, 0, 0, 0, v] for v in values]
    assert signal(candles([10, 9, 8, 20]), 2, 3) == 'buy'
    assert signal(candles([8, 9, 10, 1]), 2, 3) == 'sell'
    assert signal(candles([1, 2, 3, 4]), 2, 3) is None


def test_minimum_and_rounding():
    e = Exchange()
    assert order_amount(e, 'BTC/USDT', 10, 20) == 0.5
    with pytest.raises(ValueError):
        order_amount(e, 'BTC/USDT', 1, 20)


def test_paper_and_restart_deduplication(tmp_path):
    path = tmp_path / 'state.db'
    state = State(path, ['paper'], 100)
    assert state.db.execute('PRAGMA journal_mode').fetchone()[0].lower() == 'wal'
    assert state.db.execute('PRAGMA busy_timeout').fetchone()[0] == 5000
    e = Exchange()
    step(e, state, args())
    assert state.data['position'] == 0.5
    assert state.data['cash'] == pytest.approx(89.99)
    assert e.orders == []
    assert e.buy_cost_orders == []
    state.close()
    state = State(path, ['paper'], 100)
    try:
        step(e, state, args())
        assert state.data['position'] == 0.5
        assert state.data['candle'] == BASE_TS + 3 * TF_1M
    finally:
        state.close()


def test_uncertain_order_blocks_restart(tmp_path):
    path = tmp_path / 'state.db'
    state = State(path, ['live'], 100)
    e = Exchange(fail=True)
    with pytest.raises(TimeoutError):
        step(e, state, args(True))
    assert len(e.buy_cost_orders) == 1
    state.close()
    with pytest.raises(RuntimeError, match='Unresolved'):
        State(path, ['live'], 100)


def test_successful_live_bookkeeping_and_third_party_bnb_fee(tmp_path):
    state = State(tmp_path / 'state.db', ['live'], 100)
    try:
        e = Exchange(
            order_response={
                'status': 'closed',
                'filled': 0.5,
                'cost': 10.0,
                'fees': [
                    {'currency': 'BNB', 'cost': 0.0025},
                ],
            }
        )
        step(e, state, args(True))
        assert len(e.buy_cost_orders) == 1
        assert e.buy_cost_orders[0][0] == 'BTC/USDT'
        assert e.buy_cost_orders[0][1] == pytest.approx(10.0)
        assert e.orders == []
        assert state.data['pending'] is None
        assert state.data['position'] == pytest.approx(0.5)
        assert state.data['cash'] == pytest.approx(90.0)
        assert state.data['third_party_fees'] == {'BNB': pytest.approx(0.0025)}
    finally:
        state.close()


def test_cash_never_goes_negative_on_live_overfill(tmp_path):
    state = State(tmp_path / 'state.db', ['live'], 10.5)
    try:
        e = Exchange(
            order_response={
                'status': 'closed',
                'filled': 0.5,
                'cost': 11.0,
                'fees': [{'currency': 'USDT', 'cost': 0.5}],
            }
        )
        step(e, state, args(True))
        assert state.data['cash'] == 0.0
    finally:
        state.close()


def test_stale_candles_rejected_by_close_time_validation(tmp_path):
    state = State(tmp_path / 'state.db', ['paper'], 100)
    try:
        # Advance clock well past the latest closed candle -> stale.
        e = Exchange(now_offset_ms=5 * TF_1M)
        with pytest.raises(ccxt.NetworkError, match='Stale'):
            step(e, state, args())
    finally:
        state.close()


def test_offline_ccxt_binance_market_buy_with_cost_payload():
    ex = ccxt.binance({'options': {'defaultType': 'spot'}})
    ex.precisionMode = ccxt.TICK_SIZE
    ex.set_markets(
        [
            {
                'id': 'BTCUSDT',
                'symbol': 'BTC/USDT',
                'base': 'BTC',
                'quote': 'USDT',
                'spot': True,
                'margin': False,
                'swap': False,
                'future': False,
                'option': False,
                'inverse': False,
                'type': 'spot',
                'precision': {'amount': 0.00001, 'price': 0.01, 'cost': 0.01},
                'limits': {'amount': {'min': 0.0001}, 'cost': {'min': 5.0}},
                'info': {'orderTypes': ['LIMIT', 'MARKET']},
            }
        ]
    )
    captured = []

    def fake_request(path, api='public', method='GET', params=None, headers=None, body=None, config=None):
        captured.append((path, api, method, dict(params or {})))
        return {
            'symbol': 'BTCUSDT',
            'orderId': 1,
            'clientOrderId': (params or {}).get('newClientOrderId', ''),
            'status': 'FILLED',
            'executedQty': '0.5',
            'cummulativeQuoteQty': '10',
            'fills': [],
        }

    ex.request = fake_request

    # Actual create_market_buy_order_with_cost method path sends quoteOrderQty (not base quantity).
    order = ex.create_market_buy_order_with_cost(
        'BTC/USDT',
        10.0,
        {'newClientOrderId': 'spotbot-test-buy'},
    )
    assert order['status'] == 'closed'
    assert len(captured) == 1
    path, api, method, buy_req = captured[0]
    assert path == 'order'
    assert api in ('private', ['private'])
    assert method == 'POST'
    assert buy_req['symbol'] == 'BTCUSDT'
    assert buy_req['side'] == 'BUY'
    assert buy_req['type'] == 'MARKET'
    assert buy_req['quoteOrderQty'] == '10'
    assert 'quantity' not in buy_req
    assert buy_req['newClientOrderId'] == 'spotbot-test-buy'

    # Market sell sends base quantity (not quoteOrderQty).
    sell_req = ex.create_order_request(
        'BTC/USDT',
        'market',
        'sell',
        0.001,
        None,
        {'newClientOrderId': 'spotbot-test-sell'},
    )
    assert sell_req['side'] == 'SELL'
    assert sell_req['quantity'] == '0.001'
    assert 'quoteOrderQty' not in sell_req


def test_main_skips_stale_network_error_without_crashing(tmp_path, monkeypatch, capsys):
    import json
    import sys
    import bot

    handlers = {}
    clock = [0.0]

    def fake_signal(signum, handler):
        handlers[signum] = handler

    def fake_monotonic():
        return clock[0]

    def fake_sleep(seconds):
        clock[0] += max(seconds, 1.0)

    class StaleThenFreshSpotExchange(Exchange):
        def __init__(self, _config):
            super().__init__(now_offset_ms=5 * TF_1M)
            self.session = SimpleNamespace(trust_env=False)
            self.timeframes = {'1m': '1m'}
            self.fetch_calls = 0

        def load_markets(self):
            return {}

        def market(self, symbol):
            info = super().market(symbol)
            info.update({'spot': True, 'active': True})
            return info

        def fetch_ohlcv(self, *a, **kw):
            self.fetch_calls += 1
            if self.fetch_calls == 1:
                self.now_offset_ms = 5 * TF_1M  # Stale -> raises NetworkError('Stale ...')
            else:
                self.now_offset_ms = 30_000  # Fresh -> processes buy and requests stop
                handlers[bot._sig_module.SIGINT](bot._sig_module.SIGINT, None)
            return super().fetch_ohlcv(*a, **kw)

        def close(self):
            pass

    state_path = tmp_path / 'main_skip.db'
    monkeypatch.setattr(bot, 'SpotExchange', StaleThenFreshSpotExchange)
    monkeypatch.setattr(bot._sig_module, 'signal', fake_signal)
    monkeypatch.setattr(bot.time, 'monotonic', fake_monotonic)
    monkeypatch.setattr(bot.time, 'sleep', fake_sleep)
    monkeypatch.setattr(
        sys,
        'argv',
        [
            'bot.py',
            '--symbol', 'BTC/USDT',
            '--timeframe', '1m',
            '--fast', '2',
            '--slow', '3',
            '--quote-amount', '10',
            '--capital', '100',
            '--interval', '1',
            '--state', str(state_path),
        ],
    )

    bot.main()
    lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert any(
        item.get('event') == 'network_skip' and item.get('reason') == 'NetworkError'
        for item in lines
    )
    assert any(item.get('side') == 'buy' and item.get('mode') == 'paper' for item in lines)


def test_state_isolation(tmp_path):
    path = tmp_path / 'state.db'
    state = State(path, ['paper'], 100)
    state.close()
    with pytest.raises(ValueError):
        State(path, ['live'], 100)


def test_single_process_lock(tmp_path):
    path = tmp_path / 'state.db'
    state = State(path, ['paper'], 100)
    try:
        with pytest.raises(RuntimeError, match='Another bot'):
            State(path, ['paper'], 100)
    finally:
        state.close()
