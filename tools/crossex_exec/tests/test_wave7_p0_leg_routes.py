"""Wave 7 Phase 0 逐腿路由谓词（_leg_route / _leg_ws_subscribed / _ws_legs_for）与调用点防漏扫单测。"""
from decimal import Decimal
import ast
import pathlib
import tempfile
import unittest

from tools.crossex_exec.admission import AdmissionError
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.policy import Instrument, Spec
from tools.crossex_exec.ws_books import BookToken
from tools.fill_sim.core import Book, Market, dec


def _mk_inst(exchange: str, symbol: str, base: str = 'AAA') -> Instrument:
    m = Market(exchange, 'future', symbol, price_multiplier='1')
    s = Spec(base, 'USDT', '1', '1', '5', '1', '1', '1000000')
    sym = symbol if exchange == 'bitget' else f'{exchange.upper()}_FUTURE_{base}_USDT'
    return Instrument(m, s, sym, '0.01', category='crypto', canonical_base=base, quantity_multiplier='1')


def _mk_book(px: str, ts: float = 1000.0) -> Book:
    p = dec(px)
    return Book(
        bids=[(p - dec('0.01'), dec('100'))],
        asks=[(p + dec('0.01'), dec('100'))],
        received_at=ts,
        exchange_at=ts,
    )


class _DummyBus:
    def __init__(self):
        self.registered = []
        self.maker_urgent = False

    def register_hedge(self, key, side, **kw):
        self.registered.append((key, side, kw))

    def hedge_fault(self, key):
        return False


class _DummyWsBooks:
    def __init__(self, *, active_leases=None, read_result=(None, 'book_stale')):
        self.bus = _DummyBus()
        self.active_leases = dict(active_leases or {})
        self.read_result = read_result
        self.read_calls = []

    def has_active_lease(self, key, *, generation=None):
        gen = self.active_leases.get(key)
        if gen is None:
            return False
        return generation is None or gen == generation

    def read_books(self, instruments, now, *, max_age=1.0, max_skew_ms=500.0):
        self.read_calls.append([i.market.key for i in instruments])
        if callable(self.read_result):
            return self.read_result(instruments, now)
        return self.read_result

    def hedge_revision_snapshot(self, inst, *, expected_epoch=None):
        return (inst.market.key, 1, 1), 7, 1000.0, 1000.0


class _DummyMarket:
    def __init__(self, books_by_key):
        self.books_by_key = books_by_key
        self.calls = []

    def books(self, instruments):
        self.calls.append([i.market.key for i in instruments])
        return [self.books_by_key[i.market.key] for i in instruments]


class Wave7P0LegRouteTest(unittest.TestCase):
    def setUp(self):
        self.buy = _mk_inst('binance', 'AAAUSDT')
        self.sell = _mk_inst('okx', 'AAA-USDT-SWAP')
        self.insts = [self.buy, self.sell]
        self.buy_key = self.buy.market.key
        self.sell_key = self.sell.market.key

    def _bare_engine(self, *, ws_markets=None, ws_books=None, market=None, phase3_mode=3):
        eng = Engine.__new__(Engine)
        eng.phase3_mode = phase3_mode
        eng.phase3_version = 3
        eng.phase3_env = None
        eng.ws_session = 'sess-1'
        eng.ws_markets = dict(ws_markets or {})
        eng.ws_books = ws_books
        eng.market = market
        eng.clock = lambda: 1000.0
        eng.opening_limits = type('Lim', (), {
            'book_age_seconds': 1.0,
            'book_skew_ms': 500.0,
            'restricted': lambda self_, _v: self_,
        })()
        eng._runtime_current = lambda: True
        return eng

    def _base_pair(self, **extra):
        p = {
            'id': 'pair-1',
            'instruments': [i.dump() for i in self.insts],
            'maker_reservation': {
                'maker_leg': 0,
                'hedge_leg': 1,
                'quantity': '10',
                'hedge_limit_price': '10.02',
            },
            'config_at_open': {'values': {'max_book_age_seconds': 1}},
            'last_books': [_mk_book('10.00').to_dict(), _mk_book('10.02').to_dict()],
            'funding': [],
            'maker_phase': 'HEDGE_PENDING',
            'hedge_attempts': 1,
        }
        p.update(extra)
        return p

    def test_frozen_rest_leg_ignores_ws_markets_flip_across_predicates(self):
        """Wave 7 冻结 leg_routes='rest' 的对冲腿即使已进入 ws_markets，也不得翻转走 WS。"""
        ws = _DummyWsBooks(read_result=(None, 'book_stale'))
        eng = self._bare_engine(ws_markets={self.buy_key: self.buy, self.sell_key: self.sell}, ws_books=ws)
        pair = self._base_pair(leg_routes={self.buy_key: 'rest', self.sell_key: 'rest'})

        self.assertEqual(eng._leg_route(pair, self.buy), 'rest')
        self.assertEqual(eng._leg_route(pair, self.sell), 'rest')
        self.assertEqual(eng._ws_legs_for(pair, self.insts), [])

        # _ws_pair_books_with_token 对纯 REST 冻结腿返回 (None, None)，绝不读半就绪 WS 报 book_stale
        books, token = eng._ws_pair_books_with_token(pair, self.insts, eng.opening_limits, hedge_leg=1)
        self.assertIsNone(books)
        self.assertIsNone(token)
        self.assertEqual(ws.read_calls, [])

        # _bind_hedge_retry_watermark 不给纯 REST 冻结腿虚构 WS 水位
        eng._bind_hedge_retry_watermark(pair, 'cid-1', '1000.0')
        self.assertNotIn('hedge_retry_watermark', pair)
        active, wm = eng._active_hedge_retry_watermark(pair, self.sell)
        self.assertFalse(active)
        self.assertIsNone(wm)

        # _register_resting 不向 bus 注册半就绪 WS 警卫
        eng._register_resting(pair)
        self.assertEqual(ws.bus.registered, [])

        # _check_live_hedge_ws_integrity / _validate_live_rest_meta 均按非 WS 路由拒判
        ok_int, _, reason_int = eng._check_live_hedge_ws_integrity(pair, self.sell, 1000.0, 1.0, causal_retry=True)
        self.assertFalse(ok_int)
        self.assertEqual(reason_int, 'book_epoch')

    def test_legacy_rest_retry_never_installs_anchor_or_records_mono(self):
        for mode in (0, 1, 3):
            engine = self._bare_engine(phase3_mode=mode)
            pair = self._base_pair(rest_hedge_retry_anchor={'cid': 'old'}, hedge_retry_watermark={})
            engine._bind_hedge_retry_watermark(pair, 'ioc1', '999.9')
            self.assertNotIn('hedge_retry_watermark', pair)
            self.assertNotIn('rest_hedge_retry_anchor', pair)
            self.assertIsNone(engine._get_hedge_retry_confirm_mono(pair['id'], 'ioc1'))
            self.assertEqual(engine._active_hedge_retry_watermark(pair, self.sell), (False, None))

    def test_rest_anchor_requires_confirmed_request_and_strict_exchange_advance(self):
        for mode in (1, 3):
            eng = self._bare_engine(phase3_mode=mode)
            p = self._base_pair(leg_routes=dict.fromkeys((self.buy_key, self.sell_key), 'rest'))
            eng._bind_hedge_retry_watermark(p, 'ioc1', '999.9')
            anchor = p['rest_hedge_retry_anchor']
            self.assertNotIn('hedge_retry_watermark', p)
            mono = eng._get_hedge_retry_confirm_mono(p['id'], 'ioc1')
            def valid(ts, start):
                book = Book([['10','10']], [['11','10']], 1000., ts)
                return eng._rest_book_satisfies_retry_watermark(
                    p, self.sell, book, anchor, req_start_mono=start)[0]
            for ts in (None, 999.89, 999.9):
                self.assertFalse(valid(ts, mono))
            self.assertFalse(valid(1000., mono - .01))
            self.assertTrue(valid(1000., mono))
            eng._hedge_retry_confirm_monos.clear()
            self.assertFalse(valid(1000., mono))
            eng._clear_hedge_retry_state(p)
            self.assertNotIn('rest_hedge_retry_anchor', p)

    def test_mixed_leg_routes_isolates_ws_and_rest_in_reduction_and_ws_legs_for(self):
        """混合 leg_routes={buy:'ws', sell:'rest'}：WS 腿走隐藏租约，REST 腿直走 market.books 不碰 WS。"""
        b_ws = _mk_book('10.00')
        b_rest = _mk_book('10.05')
        ws = _DummyWsBooks(
            active_leases={self.buy_key: 42},
            read_result=lambda insts, _now: ([b_ws], BookToken(((self.buy_key, 1, 1),), (1000.0,), (1,))),
        )
        mkt = _DummyMarket({self.buy_key: _mk_book('9.99'), self.sell_key: b_rest})
        # buy 不在全局 ws_markets（模拟 _lease_hidden），sell 在全局 ws_markets（模拟干扰）
        eng = self._bare_engine(ws_markets={self.sell_key: self.sell}, ws_books=ws, market=mkt)
        pair = self._base_pair(
            leg_routes={self.buy_key: 'ws', self.sell_key: 'rest'},
            lease_generation=42,
        )

        self.assertEqual(eng._leg_route(pair, self.buy), 'ws')
        self.assertEqual(eng._leg_route(pair, self.sell), 'rest')
        self.assertTrue(eng._leg_ws_subscribed(pair, self.buy))
        self.assertEqual(eng._ws_legs_for(pair, self.insts), [self.buy])

        books = eng._reduction_books(pair, self.insts)
        self.assertEqual(ws.read_calls, [[self.buy_key]])
        self.assertEqual(mkt.calls, [[self.sell_key]])
        self.assertIs(books[0], b_ws)
        self.assertEqual(dec(books[1].bids[0][0]), b_rest.bids[0][0])

    def test_hidden_lease_dropped_fails_closed_for_adopted_ws_leg(self):
        """已晋升为 leg_routes='ws' 的隐藏租约若退订/失效，_ws_pair_books_with_token 与 integrity 严格 fail-closed。"""
        ws = _DummyWsBooks(active_leases={})  # 租约已失效，且不在 ws_markets
        eng = self._bare_engine(ws_markets={}, ws_books=ws)
        eng._release_funding = lambda *a, **kw: []
        pair = self._base_pair(
            leg_routes={self.buy_key: 'rest', self.sell_key: 'ws'},
            lease_generation=99,
        )
        self.assertFalse(eng._leg_ws_subscribed(pair, self.sell))
        with self.assertRaises(AdmissionError) as ctx:
            eng._ws_pair_books_with_token(pair, self.insts, eng.opening_limits, hedge_leg=1)
        self.assertEqual(ctx.exception.reason, 'book_epoch')

        ok_int, _, reason_int = eng._check_live_hedge_ws_integrity(pair, self.sell, 1000.0, 1.0, causal_retry=True)
        self.assertFalse(ok_int)
        self.assertEqual(reason_int, 'book_epoch')

    def test_legacy_pair_without_leg_routes_preserves_exact_semantics(self):
        """存量无 leg_routes 订单在 ws_markets 存在/退订时逐字节保持既有行为。"""
        ws = _DummyWsBooks(read_result=(None, 'book_stale'))
        eng = self._bare_engine(ws_markets={self.sell_key: self.sell}, ws_books=ws)
        pair = self._base_pair()  # 无 leg_routes

        self.assertEqual(eng._leg_route(pair, self.buy), 'rest')
        self.assertEqual(eng._leg_route(pair, self.sell), 'ws')
        self.assertEqual(eng._ws_legs_for(pair, self.insts), [self.sell])

        # 模拟 Wave 6.10 单测：已绑 hedge_ws_epoch 后从 ws_markets 退订 -> 必须触发 book_epoch
        pair['hedge_ws_epoch'] = (self.sell_key, 1, 1)
        pair['hedge_ws_session'] = 'sess-1'
        eng.ws_markets.pop(self.sell_key)
        eng._release_funding = lambda *a, **kw: []
        self.assertEqual(eng._leg_route(pair, self.sell), 'ws')
        self.assertFalse(eng._leg_ws_subscribed(pair, self.sell))
        self.assertEqual(eng._ws_legs_for(pair, self.insts), [])
        with self.assertRaises(AdmissionError) as ctx:
            eng._ws_pair_books_with_token(pair, self.insts, eng.opening_limits, hedge_leg=1)
        self.assertEqual(ctx.exception.reason, 'book_epoch')

    def test_static_guard_no_raw_ws_markets_in_order_lifecycle_methods(self):
        """静态防漏扫断言：订单全生命周期方法内禁止绕过 _leg_route/_leg_ws_subscribed 直接查 self.ws_markets 或 _ws_legs。"""
        engine_path = pathlib.Path(__file__).resolve().parents[1] / 'engine.py'
        tree = ast.parse(engine_path.read_text(encoding='utf-8'))
        guarded_methods = {
            '_ws_pair_books_with_token',
            'check_pair',
            'check_release',
            '_bind_hedge_retry_watermark',
            '_active_hedge_retry_watermark',
            '_check_live_hedge_ws_integrity',
            '_validate_live_rest_meta',
            '_register_resting',
            '_step_maker',
            '_reduction_books',
            'track',
        }
        offenders = []
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name in guarded_methods:
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Attribute) and sub.attr == 'ws_markets':
                        offenders.append(f'{node.name}:{sub.lineno} uses .ws_markets')
                    elif isinstance(sub, ast.Call):
                        if (isinstance(sub.func, ast.Attribute) and sub.func.attr == '_ws_legs'):
                            offenders.append(f'{node.name}:{sub.lineno} calls ._ws_legs()')
                        elif (isinstance(sub.func, ast.Name) and sub.func.id == 'getattr'
                              and len(sub.args) >= 2 and isinstance(sub.args[1], ast.Constant)
                              and sub.args[1].value == 'ws_markets'):
                            offenders.append(f'{node.name}:{sub.lineno} uses getattr(..., "ws_markets")')
        self.assertEqual(offenders, [], f'订单生命周期方法漏改直接访问 ws_markets/_ws_legs: {offenders}')

    def test_track_respects_frozen_leg_routes(self):
        """track() 在冻结 leg_routes='rest' 时即使该键在全局 ws_markets 中也绝不读取半就绪 WS。"""
        b_rest_buy = _mk_book('10.00')
        b_rest_sell = _mk_book('10.01')
        ws = _DummyWsBooks(read_result=(None, 'book_stale'))
        mkt = _DummyMarket({self.buy_key: b_rest_buy, self.sell_key: b_rest_sell})
        eng = self._bare_engine(ws_markets={self.buy_key: self.buy, self.sell_key: self.sell}, ws_books=ws, market=mkt)
        eng.roll_daily_upnl = lambda *a, **kw: None
        eng.refresh_pair = lambda p: None
        eng.save_tracking_upnl = lambda *a, **kw: None
        eng.close_pair = lambda *a, **kw: None
        eng.store = type('St', (), {'pair': lambda self_, p: None, 'meta': lambda self_, k, d=None: d})()
        eng.executor = type('Ex', (), {'orders': lambda self_, **kw: []})()
        eng.fees_for = lambda insts, now=None: [dec('0.0005'), dec('0.0005')]
        pair = self._base_pair(
            state='OPEN',
            opened_at=995.0,
            last_good=[999.0, 999.0],
            leg_routes={self.buy_key: 'rest', self.sell_key: 'rest'},
        )
        eng.track(pair, cache_only=True)
        self.assertEqual(ws.read_calls, [])
        self.assertEqual(mkt.calls, [])

        eng.track(pair, cache_only=False)
        self.assertEqual(ws.read_calls, [])
        self.assertEqual(mkt.calls, [[self.buy_key, self.sell_key]])


if __name__ == '__main__':
    unittest.main()
