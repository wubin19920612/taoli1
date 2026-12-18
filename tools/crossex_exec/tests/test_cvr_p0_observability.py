"""P0 纯观测单测：Wave 7 book_stale 子码拆分与快路径 hit/fallback 内存计数。"""
from types import MappingProxyType, SimpleNamespace
import unittest
from unittest.mock import Mock

from tools.crossex_exec._parse import (
    fast_path_stats_snapshot,
    record_fast_path,
    reset_fast_path_stats,
)
from tools.crossex_exec.admission import AdmissionError
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.fast_io import FastBundle, FastIO, LiteTransport
from tools.crossex_exec.policy import Instrument
from tools.fill_sim.core import Market, Spec


def _inst(ex, sym='BTCUSDT'):
    return Instrument(
        market=Market(ex, 'future', sym),
        symbol=sym,
        spec=Spec(quote='USDT', base='BTC', contract_size='1', qty_step='0.001',
                  min_qty='0.001', min_notional='5', max_qty='100'),
        tick='0.1',
    )


def _empty_bundle(*, cold_ok=True, books=(None, None), errors=None, rate_limited=False):
    return FastBundle(
        books=books,
        recv_wall=(None, None),
        recv_mono=(None, None),
        peer_books=MappingProxyType({}),
        peer_sources=MappingProxyType({}),
        peer_monos=MappingProxyType({}),
        cold_ok=cold_ok,
        elapsed_ms=1.0,
        errors=MappingProxyType(errors or {}),
        rate_limited=rate_limited,
    )


class TestP0Observability(unittest.TestCase):
    def setUp(self):
        reset_fast_path_stats()

    def tearDown(self):
        reset_fast_path_stats()

    def test_fast_path_stats_bounded_and_isolated(self):
        record_fast_path('s1_txn_meta', 'hit')
        record_fast_path('s1_txn_meta', 'hit')
        record_fast_path('s1_txn_meta', 'fallback.meta_dirty')
        snap = Engine.fast_path_stats()
        self.assertEqual(snap['s1_txn_meta'], {'hit': 2, 'fallback.meta_dirty': 1})
        # 返回快照为副本，修改不影响内部计数
        snap['s1_txn_meta']['hit'] = 999
        self.assertEqual(fast_path_stats_snapshot()['s1_txn_meta']['hit'], 2)
        # 超过上限时折入 other，不无限增长
        for idx in range(50):
            record_fast_path('s1_txn_meta', f'fallback.r{idx}')
        bounded = fast_path_stats_snapshot()['s1_txn_meta']
        self.assertLessEqual(len(bounded), 33)
        self.assertIn('other', bounded)

    def test_classify_w7_book_stale_subcodes(self):
        self.assertEqual(Engine._classify_w7_book_stale(None), 'prepare_book_failed')
        self.assertEqual(
            Engine._classify_w7_book_stale(_empty_bundle(cold_ok=False, rate_limited=True)),
            'fastio_rate_limited',
        )
        self.assertEqual(
            Engine._classify_w7_book_stale(_empty_bundle(cold_ok=True, errors={'okx|future|BTCUSDT': 'fastio_rate_limited'})),
            'fastio_rate_limited',
        )
        self.assertEqual(
            Engine._classify_w7_book_stale(_empty_bundle(cold_ok=False, errors={'cold:okx|future|BTCUSDT': 'cold_unavailable'})),
            'prepare_cold_incomplete',
        )
        self.assertEqual(
            Engine._classify_w7_book_stale(_empty_bundle(cold_ok=True, books=(None, None))),
            'prepare_book_failed',
        )
        self.assertEqual(
            Engine._classify_w7_book_stale(_empty_bundle(cold_ok=True, books=(object(), object()))),
            'book_aged',
        )

    def test_w7_review_raises_book_stale_with_subreason(self):
        eng = Engine.__new__(Engine)
        for bundle, exp_sub in (
            (None, 'prepare_book_failed'),
            (_empty_bundle(cold_ok=False, rate_limited=True), 'fastio_rate_limited'),
            (_empty_bundle(cold_ok=False), 'prepare_cold_incomplete'),
        ):
            with self.subTest(sub=exp_sub), self.assertRaises(AdmissionError) as ctx:
                eng._w7_review((), {'values': {}}, bundle, None)
            self.assertEqual(ctx.exception.reason, 'book_stale')
            self.assertEqual(ctx.exception.subreason, exp_sub)

    def test_fastio_local_bucket_drop_tags_bundle_rate_limited(self):
        now = [100.0]
        transport = LiteTransport(transport_fn=Mock(return_value=b'{}'), mono=lambda: now[0])
        self.addCleanup(transport.close)
        # 耗尽 okx 本地令牌桶（6/s）
        for _ in range(6):
            self.assertEqual(transport.get('okx', '/test', deadline_mono=now[0] + 1), b'{}')
        market = SimpleNamespace(clock=lambda: 1000.0)
        io = FastIO(market, transport=transport, mono=lambda: now[0])
        self.addCleanup(io.close)
        legs = (_inst('okx'), _inst('gate'))
        bundle = io.prepare(legs, [], deadline_mono=now[0] + 1)
        self.assertTrue(bundle.rate_limited)
        self.assertEqual(bundle.errors.get(legs[0].market.key), 'fastio_rate_limited')
        self.assertEqual(Engine._classify_w7_book_stale(bundle), 'fastio_rate_limited')
        # _review_sentinel_locked 记录 reject:book_stale 及子码且保持返回契约不变
        eng = Engine.__new__(Engine)
        eng._w7_diag = {}
        eng._w7_gate_gen = 1
        eng._ingest_sentinel = lambda *a, **kw: (_ for _ in ()).throw(
            AdmissionError('book_stale', subreason=Engine._classify_w7_book_stale(bundle))
        )
        res = eng._review_sentinel_locked(None, bundle, 'shadow', 1, io, False, None)
        self.assertEqual(res, dict(status='rejected', reason='book_stale', pair_id=None))
        self.assertEqual(eng._w7_diag['reject:book_stale'], 1)
        self.assertEqual(eng._w7_diag['reject:book_stale:fastio_rate_limited'], 1)


if __name__ == '__main__':
    unittest.main()
