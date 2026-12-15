"""阶段 1.5 尾延迟（P95/P99/max）削峰专项回归与对抗测试。"""
from collections import OrderedDict
from decimal import Decimal, localcontext
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from tools.fill_sim.core import Market, Spec, dec
from tools.crossex_exec._parse import stage15_perf_fast_path_enabled
from tools.crossex_exec.accounts import local_positions
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.execution import Executor
from tools.crossex_exec.external import plain
from tools.crossex_exec.limits import HardLimits
from tools.crossex_exec.ownership import journal_positions
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.program_accounting import (
    ProgramAccounting,
    _program_orders_metadata,
    funding_view,
    program_floating,
)
from tools.crossex_exec.program_risk import journal_fingerprint, journal_pnl
from tools.crossex_exec.storage import Store
from tools.crossex_exec.ws_residency import (
    ResidencyPlanner,
    _PlanQuotes,
    build_pair_baseline_keys,
    collect_baseline_keys,
)


FLAG = 'CROSSEX_STAGE15_PERF_FAST_PATH'


def _make_inst(exchange, base, quote='USDT', *, tick='0.001'):
    raw = f'{base}{quote}' if exchange in ('binance', 'bybit') else f'{base}_{quote}'
    m = Market(exchange=exchange, market_type='future', raw_symbol=raw)
    s = Spec(base=base, quote=quote, contract_size='1', qty_step='1', min_qty='1', min_notional='5')
    sym = f'{base}{quote}' if exchange == 'bitget' else f'{exchange.upper()}_FUTURE_{base}_{quote}'
    return Instrument(market=m, spec=s, symbol=sym, tick=tick)


def _inst_dict(exchange='binance', base='BTC', quote='USDT'):
    return _make_inst(exchange, base, quote).dump()


def _order_row(cid, pair_id, *, state='TERMINAL', filled='1', vwap='100', fee='0.01',
               leg=0, reduce_only=False, position_side='long', exchange='binance',
               base='BTC', quote='USDT', created_at=1797300000.0, fill_ms=1797300001000,
               fill_observed_at=1797300001.5, terminal_ms=1797300001000,
               accounting_pending=False, quantity='1'):
    return {
        'cid': cid,
        'pair_id': pair_id,
        'leg': leg,
        'instrument': _inst_dict(exchange, base, quote),
        'side': 'buy' if (position_side == 'long') != reduce_only else 'sell',
        'position_side': position_side,
        'reduce_only': reduce_only,
        'quantity': quantity,
        'price': vwap,
        'state': state,
        'filled': filled,
        'vwap': vwap,
        'fee': fee,
        'created_at': created_at,
        'fill_ms': fill_ms,
        'fill_observed_at': fill_observed_at,
        'terminal_ms': terminal_ms,
        'accounting_pending': accounting_pending,
    }


def _pair_row(pair_id, *, state='CLOSED', remaining=('0', '0'), base='BTC'):
    return {
        'id': pair_id,
        'state': state,
        'base': base,
        'instruments': [_inst_dict('binance', base), _inst_dict('bitget', base)],
        'remaining': list(remaining),
    }


class Stage15WP1PairsAndOrdersCacheTests(unittest.TestCase):
    def setUp(self):
        self._old_flag = os.environ.get(FLAG)
        os.environ[FLAG] = '1'
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, 'stage15.db')
        self.store = Store(self.db_path)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()
        if self._old_flag is None:
            os.environ.pop(FLAG, None)
        else:
            os.environ[FLAG] = self._old_flag

    def test_closed_nonzero_remaining_pairs_cache_and_malformed_parity(self):
        for i in range(40):
            self.store.pair(_pair_row(f'closed-{i}', state='CLOSED', remaining=('0', '0')))
        # 正常全平库二次调用必须命中 _ro_cache，底层 0 次 JSON 解码
        self.assertEqual(self.store.closed_nonzero_remaining_pairs(), [])
        import tools.crossex_exec.storage as storage_mod
        with patch.object(storage_mod, '_safe_json_loads', wraps=storage_mod._safe_json_loads) as dec_spy:
            with patch.object(self.store, 'closed_nonzero_remaining_pairs',
                              wraps=self.store.closed_nonzero_remaining_pairs) as spy:
                self.assertEqual(self.store.closed_nonzero_remaining_pairs(), [])
                self.assertEqual(spy.call_count, 1)
                self.assertEqual(dec_spy.call_count, 0)

        # 注入 4 类极端异常 CLOSED 记录：非零 remaining / 缺 instruments 且 remaining=[] / NaN / 重复 JSON 键
        with self.store.transaction():
            self.store.db.execute(
                'INSERT INTO pairs VALUES (?, ?)',
                ('bad-nonzero', json.dumps(_pair_row('bad-nonzero', state='CLOSED', remaining=('0.5', '0')))),
            )
            self.store.db.execute(
                'INSERT INTO pairs VALUES (?, ?)',
                ('bad-no-inst', json.dumps({'id': 'bad-no-inst', 'state': 'CLOSED', 'remaining': []})),
            )
            self.store.db.execute(
                'INSERT INTO pairs VALUES (?, ?)',
                ('bad-nan', json.dumps(_pair_row('bad-nan', state='CLOSED', remaining=('NaN', '0')))),
            )
            dup_json = ('{"state":"CLOSED","id":"bad-dup","state":"OPEN",'
                        f'"instruments":{json.dumps([_inst_dict("binance", "ETH"), _inst_dict("bitget", "ETH")])},'
                        '"remaining":["0","0"]}')
            self.store.db.execute('INSERT INTO pairs VALUES (?, ?)', ('bad-dup', dup_json))

        kept = self.store.closed_nonzero_remaining_pairs()
        kept_ids = {p['id'] for p in kept}
        self.assertEqual(kept_ids, {'bad-nonzero', 'bad-no-inst', 'bad-nan', 'bad-dup'})
        # 返回深拷贝，外部原地篡改绝不污染缓存
        kept[0]['state'] = 'MUTATED'
        kept2 = self.store.closed_nonzero_remaining_pairs()
        self.assertTrue(all(p['state'] != 'MUTATED' for p in kept2))

        # 缺 instruments 时 local_positions 必须与基线一样抛 KeyError('instruments')
        no_inst_only = [p for p in kept2 if p['id'] == 'bad-no-inst']
        with self.assertRaises(KeyError):
            local_positions(no_inst_only)

    def test_external_connection_same_rev_aba_invalidates_pairs_caches(self):
        self.store.pair(_pair_row('p1', state='CLOSED', remaining=('0', '0')))
        self.assertEqual(self.store.pairs(active=True), [])
        self.assertEqual(self.store.closed_nonzero_remaining_pairs(), [])
        cur_rev = self.store.db.execute("SELECT rev FROM table_revision WHERE name='pairs'").fetchone()[0]

        # 外部独立连接篡改 pairs 并强制回写同 rev（制造 ABA），必须靠 PRAGMA data_version 立即失效
        ext = sqlite3.connect(self.db_path)
        try:
            ext.execute(
                'INSERT INTO pairs VALUES (?, ?)',
                ('ext-open', json.dumps(_pair_row('ext-open', state='OPEN', remaining=('1', '1')))),
            )
            ext.execute(
                'INSERT INTO pairs VALUES (?, ?)',
                ('ext-closed-nz', json.dumps(_pair_row('ext-closed-nz', state='CLOSED', remaining=('2', '0')))),
            )
            ext.execute("UPDATE table_revision SET rev=? WHERE name='pairs'", (cur_rev,))
            ext.commit()
        finally:
            ext.close()

        active_after = self.store.pairs(active=True)
        self.assertEqual([p['id'] for p in active_after], ['ext-open'])
        closed_nz_after = self.store.closed_nonzero_remaining_pairs()
        self.assertEqual([p['id'] for p in closed_nz_after], ['ext-closed-nz'])

    def test_latest_fill_observation_cache_invalidation_and_pending_writes(self):
        self.store.save_order(_order_row('c1', 'p1', fill_observed_at=100.5, fill_ms=100000, terminal_ms=100000))
        self.assertEqual(self.store.latest_fill_observation(), 100.5)
        # 再次调用命中缓存
        self.assertEqual(self.store.latest_fill_observation(), 100.5)

        # 写入更高观测时间戳（即便是 UNSENT 异常行）也必须靠完整 orders_rev 立即失效
        self.store.save_order(_order_row('c2', 'p2', state='UNSENT', filled='0.1',
                                         fill_observed_at=250.25, fill_ms=200000, terminal_ms=200000))
        self.assertEqual(self.store.latest_fill_observation(), 250.25)

        # 外部连接直写并回滚 table_revision 触发 data_version 失效
        cur_rev = self.store.db.execute("SELECT rev FROM table_revision WHERE name='orders'").fetchone()[0]
        ext = sqlite3.connect(self.db_path)
        try:
            ext.execute(
                'INSERT INTO orders VALUES (?, ?)',
                ('c3', json.dumps(_order_row('c3', 'p3', fill_observed_at=999.75, fill_ms=500000, terminal_ms=500000))),
            )
            ext.execute("UPDATE table_revision SET rev=? WHERE name='orders'", (cur_rev,))
            ext.commit()
        finally:
            ext.close()
        self.assertEqual(self.store.latest_fill_observation(), 999.75)

        # Engine._latest_fill_observation 遇到 pending_writes 非空时必须走原路径合入内存未落盘写入
        eng = Engine.__new__(Engine)
        eng.store = self.store
        eng.executor = Executor(self.store, {})
        self.assertEqual(eng._latest_fill_observation(), 999.75)
        eng.executor.pending_writes['c4'] = (
            _order_row('c4', 'p4', fill_observed_at=1500.5, fill_ms=500000, terminal_ms=500000),
            'ORDER',
        )
        self.assertEqual(eng._latest_fill_observation(), 1500.5)

    def test_reconcile_positions_parity_and_id_none_not_deduped(self):
        # 验证 id=None 两条畸形记录不会被 seen_ids 互相吞掉
        with self.store.transaction():
            self.store.db.execute(
                'INSERT INTO pairs VALUES (?, ?)',
                ('k-null-1', json.dumps({'id': None, 'state': 'CLOSED',
                                         'instruments': [_inst_dict('binance', 'BTC'), _inst_dict('bitget', 'BTC')],
                                         'remaining': ['1', '0']})),
            )
            self.store.db.execute(
                'INSERT INTO pairs VALUES (?, ?)',
                ('k-null-2', json.dumps({'id': None, 'state': 'CLOSED',
                                         'instruments': [_inst_dict('binance', 'BTC'), _inst_dict('bitget', 'BTC')],
                                         'remaining': ['2', '0']})),
            )
        kept = self.store.closed_nonzero_remaining_pairs()
        self.assertEqual(len(kept), 2)
        pos = local_positions(kept)
        self.assertEqual(pos['crossex|BINANCE_FUTURE_BTC_USDT|long'], dec('3'))


class Stage15WP2AccountingAndReconcileTests(unittest.TestCase):
    def setUp(self):
        self._old_flag = os.environ.get(FLAG)
        os.environ[FLAG] = '1'
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, 'stage15_wp2.db')
        self.store = Store(self.db_path)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()
        if self._old_flag is None:
            os.environ.pop(FLAG, None)
        else:
            os.environ[FLAG] = self._old_flag

    def _seed_closed_pair(self, pair_id='p1', *, quote='USDT', base='BTC',
                          entry='100', exit_px='101', qty='1', fill_ms=1797300001000):
        self.store.save_order(_order_row(
            f'{pair_id}-open', pair_id, state='TERMINAL', filled=qty, vwap=entry, fee='0.05',
            leg=0, reduce_only=False, position_side='long', base=base, quote=quote,
            fill_ms=fill_ms, terminal_ms=fill_ms,
        ))
        self.store.save_order(_order_row(
            f'{pair_id}-close', pair_id, state='TERMINAL', filled=qty, vwap=exit_px, fee='0.05',
            leg=0, reduce_only=True, position_side='long', base=base, quote=quote,
            fill_ms=fill_ms + 1000, terminal_ms=fill_ms + 1000,
        ))

    def test_p0_1_intent_or_sent_order_must_invalidate_journal_pnl_cache(self):
        """P0-1 核心回归：零成交 INTENT/SENT 单令 journal_fp_version 不变，但 journal_pnl 绝不可吞掉 program_accounting_pending！"""
        self._seed_closed_pair('p1')
        now = 1797300010.0
        fp_before = journal_fingerprint(self.store)
        fp_ver_before = self.store.journal_fp_version()
        full_ver_before = self.store.orders_full_version()

        # 第一次调用写入 _JOURNAL_PNL_CACHE
        d1, t1 = journal_pnl(self.store, now, fx={})
        # 第二次命中缓存结果完全一致
        self.assertEqual(journal_pnl(self.store, now, fx={}), (d1, t1))

        # 写入一笔零成交 SENT 在途单
        self.store.save_order(_order_row(
            'c-sent-0', 'p2', state='SENT', filled='0', vwap=None, fee=None,
            fill_ms=None, terminal_ms=None,
        ))
        # 验证前置条件：journal_fp_version 确实未变，而 orders_full_version 立即递增！
        self.assertEqual(self.store.journal_fp_version(), fp_ver_before)
        self.assertEqual(journal_fingerprint(self.store), fp_before)
        self.assertNotEqual(self.store.orders_full_version(), full_ver_before)

        # 关键断言：必须立即抛 program_accounting_pending，绝不可命中旧缓存！
        with self.assertRaisesRegex(ValueError, 'program_accounting_pending'):
            journal_pnl(self.store, now, fx={})

    def test_journal_pnl_zero_non_usd_skips_fx_and_bilateral_fx_parity(self):
        """验证非 USD 零流水不误抛 FX 异常、非 USD 正负双边汇率与 risk_pnl_baseline / 跨日 / Decimal 精度 100% 等价。"""
        now = 1797300010.0
        # 1. 非 USD 零成交零手续费 REJECTED 单（value == 0）：即便 fx={} 也不可报错
        self.store.save_order(_order_row(
            'c-rej-eur', 'p-rej', state='REJECTED', filled='0', vwap=None, fee='0',
            quote='EUR', fill_ms=1797300001000, terminal_ms=1797300001000,
        ))
        # 2. 正现金流 + 负现金流非 USD（验证双边汇率 lower/upper 绝不预合并抵消）
        self._seed_closed_pair('p-eur-win', quote='EUR', entry='100', exit_px='110', qty='1', fill_ms=1797300001000)
        self._seed_closed_pair('p-eur-lose', quote='EUR', entry='100', exit_px='90', qty='1', fill_ms=1797300003000)
        # 3. USD 订单
        self._seed_closed_pair('p-usd', quote='USDT', entry='100', exit_px='102', qty='1', fill_ms=1797300005000)

        fx = {'EUR': [
            {'venue': 'bitget', 'base': 'EUR', 'quote': 'USDT', 'market_type': 'spot',
             'symbol': 'EURUSDT', 'bid': '1.080', 'ask': '1.081', 'at': now, 'received_at': now},
            {'venue': 'okx', 'base': 'EUR', 'quote': 'USDT', 'market_type': 'spot',
             'symbol': 'EUR-USDT', 'bid': '1.082', 'ask': '1.083', 'at': now, 'received_at': now},
        ]}
        fx_next = {'EUR': [
            {'venue': 'bitget', 'base': 'EUR', 'quote': 'USDT', 'market_type': 'spot',
             'symbol': 'EURUSDT', 'bid': '1.080', 'ask': '1.081', 'at': now + 86400, 'received_at': now + 86400},
            {'venue': 'okx', 'base': 'EUR', 'quote': 'USDT', 'market_type': 'spot',
             'symbol': 'EUR-USDT', 'bid': '1.082', 'ask': '1.083', 'at': now + 86400, 'received_at': now + 86400},
        ]}
        # 对比 ON（冷+热）与 OFF 100% 精确一致
        os.environ[FLAG] = '0'
        off_fx = journal_pnl(self.store, now, fx=fx)
        off_none = journal_pnl(self.store, now, fx=None)
        off_next_day = journal_pnl(self.store, now + 86400, fx=fx_next)

        os.environ[FLAG] = '1'
        on_fx_cold = journal_pnl(self.store, now, fx=fx)
        on_fx_warm = journal_pnl(self.store, now, fx=fx)
        on_none_cold = journal_pnl(self.store, now, fx=None)
        on_none_warm = journal_pnl(self.store, now, fx=None)
        on_next_day = journal_pnl(self.store, now + 86400, fx=fx_next)

        self.assertEqual(on_fx_cold, off_fx)
        self.assertEqual(on_fx_warm, off_fx)
        self.assertEqual(on_none_cold, off_none)
        self.assertEqual(on_none_warm, off_none)
        self.assertEqual(on_next_day, off_next_day)

        # 变更 risk_pnl_baseline 实时生效
        self.store.set_meta('risk_pnl_baseline', {'day': '2026-12-15', 'daily': '0.5', 'total': '1.5'})
        os.environ[FLAG] = '0'
        off_base = journal_pnl(self.store, now, fx=fx)
        os.environ[FLAG] = '1'
        on_base = journal_pnl(self.store, now, fx=fx)
        self.assertEqual(on_base, off_base)

        # 切换 Decimal 上下文精度也必须等价
        with localcontext() as ctx:
            ctx.prec = 16
            os.environ[FLAG] = '0'
            off_p16 = journal_pnl(self.store, now, fx=fx)
            os.environ[FLAG] = '1'
            on_p16 = journal_pnl(self.store, now, fx=fx)
            self.assertEqual(on_p16, off_p16)

    def test_journal_positions_in_clean_meta_txn_and_sent_invalidation(self):
        self.store.save_order(_order_row('o1', 'p1', filled='2', vwap='100', leg=0, reduce_only=False))
        self.assertEqual(journal_positions(self.store), {'crossex|BINANCE_FUTURE_BTC_USDT|long': dec('2')})
        # 仅写 meta 的事务内安全命中 orders_full_version 缓存且返回副本不污染缓存
        with self.store.transaction():
            self.store.set_meta('unrelated_meta', {'k': 1})
            pos = journal_positions(self.store)
            self.assertEqual(pos, {'crossex|BINANCE_FUTURE_BTC_USDT|long': dec('2')})
            pos['crossex|BINANCE_FUTURE_BTC_USDT|long'] = dec('999')
        self.assertEqual(journal_positions(self.store), {'crossex|BINANCE_FUTURE_BTC_USDT|long': dec('2')})

    def test_program_floating_multi_pair_same_contract_decimal_parity(self):
        """验证多 pair 同合约不按 key 预合并，Decimal 舍入与 OFF 100% 一致。"""
        self.store.save_order(_order_row('o-a', 'pa', filled='3', vwap='100.1234567', leg=0, reduce_only=False))
        self.store.save_order(_order_row('o-b', 'pb', filled='7', vwap='101.7654321', leg=0, reduce_only=False))
        key = 'crossex|BINANCE_FUTURE_BTC_USDT|long'
        snap = {'positions': {key: '10'}, 'notionals': {key: '1033.3333333'}}

        os.environ[FLAG] = '0'
        off_val = program_floating(self.store, snap)
        os.environ[FLAG] = '1'
        on_cold = program_floating(self.store, snap)
        on_warm = program_floating(self.store, snap)
        self.assertEqual(on_cold, off_val)
        self.assertEqual(on_warm, off_val)

    def test_program_orders_metadata_exception_order_preserved(self):
        """畸形订单不得在 activity.complete=False 前抢先抛异常掩盖 program_funding_incomplete。"""
        self.store.save_order({
            'cid': 'bad-inst',
            'pair_id': 'p-bad',
            'leg': 0,
            'instrument': {
                'market': {'exchange': 'binance', 'market_type': 'future', 'raw_symbol': 'BAD'},
                'symbol': 'BINANCE_BAD_NO_FUTURE',
                'spec': {'base': 'BAD', 'quote': 'USDT'},
            },
            'side': 'buy',
            'position_side': 'long',
            'reduce_only': False,
            'quantity': '1',
            'price': '1',
            'state': 'TERMINAL',
            'filled': '0',
            'vwap': '1',
            'fee': '0',
            'created_at': 1797300000.0,
        })
        pa = ProgramAccounting(self.store, None, lambda: 1797300005.0)
        snap = {
            'captured_at': 1797300004.0,
            'accounting_at': 1797300004.0,
            'program_origin': 1797300000.0,
            'program_contracts': [['crossex', 'BINANCE_BAD_NO_FUTURE']],
            'raw_positions': {'crossex': [], 'bitget': []},
            'activity': {
                'complete': False,
                'from_ms': 1797300000000,
                'to_ms': 1797300004000,
                'crossex_book': [],
                'bitget_book': [],
                'crossex_position_history': [],
                'bitget_position_history': [],
            },
        }
        with self.assertRaises(Exception) as ctx:
            pa.evaluate(snap, {'positions': {}}, persist=False)
        self.assertEqual(ctx.exception.diagnostic['condition'], 'program_funding_incomplete')

    def test_roll_daily_upnl_skips_identical_write(self):
        eng = Engine.__new__(Engine)
        eng.store = self.store
        eng.clock = lambda: 1797300010.0
        import threading
        eng._lifecycle_lock = threading.RLock()
        snap = {'upnl': '0', 'upnl_by_position': {}}
        eng.roll_daily_upnl(snap, 1797300010.0)
        with patch.object(self.store, 'set_meta', wraps=self.store.set_meta) as spy:
            eng.roll_daily_upnl(snap, 1797300010.0)
            self.assertEqual(spy.call_count, 0)
            # 数值变化时立即写入
            eng.roll_daily_upnl({'upnl': '1.25', 'upnl_by_position': {}}, 1797300010.0)
            self.assertEqual(spy.call_count, 1)

    def test_account_risk_snapshot_skip_write_parity_and_external_tamper(self):
        """P0-2 核心回归：真实驱动 Engine.reconcile() 验证同版本跳过 39KB account_risk_snapshot 重写盘、外部篡改后立即补写。"""
        import threading
        from types import SimpleNamespace
        from tools.crossex_exec.background import SnapshotCache
        now = 1797300010.0
        cache = SnapshotCache(clock=lambda: now, store=self.store)
        raw_snap = {
            'positions': {}, 'notionals': {}, 'margins': ['1E+30', '1E+30'],
            'liabilities': [], 'equity': '500', 'equity_by_venue': {'crossex': '500', 'bitget': '300'},
            'raw_positions': {'crossex': [], 'bitget': []}, 'raw_accounts': {},
        }
        self.store.set_meta('account_equity_baseline', {'crossex': '500', 'bitget': '300'})
        self.store.set_meta('equity_baseline', '500')
        self.store.set_meta('daily_upnl', {'day': '2026-12-15', 'upnl': '0', 'positions': {}, 'captured_at': now})
        self.store.set_meta('last_upnl', {'upnl': '0', 'positions': {}, 'captured_at': now})

        def on_publish():
            next_ver = self.store.meta('account_snapshot_version', 0) + 1
            self.store.set_meta(
                'account_risk_snapshot',
                plain(dict(raw_snap, captured_at=now, snapshot_version=next_ver)),
            )

        cache.publish(raw_snap, now, on_publish=on_publish)

        eng = Engine.__new__(Engine)
        eng.store = self.store
        eng.clock = lambda: now
        eng.workers = False
        eng._lifecycle_lock = threading.RLock()
        eng.account_cache = cache
        eng.external = SimpleNamespace(records=lambda: {'ext1': {}}, split=lambda s, pnl=True: s)
        eng.limits = HardLimits(self.store, lambda: cache.read(),
                                config={'CROSSEX_RISK_SCOPE': 'dedicated_account'}, clock=lambda: now)
        eng.stops = eng.limits.stops
        eng.executor = Executor(self.store, {})
        eng.risk = 'RUN'
        eng.last_reconcile = 0
        eng._account_fresh_streak = 0
        eng._liability_clear_streak = 0
        eng.alert_sink = None
        eng.alert = lambda *a, **kw: None
        eng.observe_account_snapshot = lambda *a, **kw: None
        eng.observe_margin_modes = lambda *a, **kw: None
        eng.reconcile_positions = lambda s: True
        eng.totals = lambda **kw: (dec('0'), dec('0'))
        eng.flatten_all = lambda *a, **kw: None
        eng.enforce_account_protection = lambda *a, **kw: None
        eng.preserve_account_failure = lambda *a, **kw: None

        # 1. 同版本且内容一致：真实 Engine.reconcile 必须跳过 set_meta('account_risk_snapshot', ...)
        risk_writes = []
        orig_set_meta = self.store.set_meta
        def spy_set_meta(k, v, *a, **kw):
            if k == 'account_risk_snapshot':
                risk_writes.append(v)
            return orig_set_meta(k, v, *a, **kw)

        with patch.object(self.store, 'set_meta', side_effect=spy_set_meta):
            eng.reconcile(use_cached_snapshot=True)
        self.assertEqual(len(risk_writes), 0)

        # 2. 外部篡改 account_risk_snapshot（即使保持同 snapshot_version）：必须自动补写覆盖回真实快照
        published = cache.read()
        self.store.set_meta('account_risk_snapshot', dict(plain(published), equity='999'))
        with patch.object(self.store, 'set_meta', side_effect=spy_set_meta):
            eng.reconcile(use_cached_snapshot=True)
        self.assertEqual(len(risk_writes), 1)
        self.assertEqual(self.store.meta('account_risk_snapshot'), plain(published))


class Stage15WP3ResidencyAndSelectTests(unittest.TestCase):
    def setUp(self):
        self._old_flag = os.environ.get(FLAG)
        os.environ[FLAG] = '1'

    def tearDown(self):
        if self._old_flag is None:
            os.environ.pop(FLAG, None)
        else:
            os.environ[FLAG] = self._old_flag

    def test_pair_baseline_keys_immune_to_3_leg_subset_collision(self):
        """P1-4 核心回归：3 腿组同长度不同子集 (Binance,Bitget) vs (Binance,Aster) 严禁串键。"""
        i_bn = _make_inst('binance', 'BTC')
        i_bg = _make_inst('bitget', 'BTC')
        i_as = _make_inst('aster', 'BTC')
        eligible_groups = ((('BTC', 'USDT', 'crypto', 'crypto', None), (i_bn, i_bg, i_as)),)
        pmap = build_pair_baseline_keys(eligible_groups)

        sub1 = ((('BTC', 'USDT', 'crypto', 'crypto', None), (i_bn, i_bg)),)
        sub2 = ((('BTC', 'USDT', 'crypto', 'crypto', None), (i_bn, i_as)),)
        k1_fast = collect_baseline_keys(sub1, pair_bkeys_map=pmap)
        k2_fast = collect_baseline_keys(sub2, pair_bkeys_map=pmap)
        k1_ref = collect_baseline_keys(sub1)
        k2_ref = collect_baseline_keys(sub2)

        self.assertEqual(k1_fast, k1_ref)
        self.assertEqual(k2_fast, k2_ref)
        self.assertNotEqual(k1_fast, k2_fast)

    def test_planner_plan_generator_input_and_plan_quotes_parity(self):
        groups = []
        quotes = {}
        bs = {}
        for idx in range(25):
            base = f'COIN{idx}'
            legs = tuple(_make_inst(ex, base) for ex in ('binance', 'bitget', 'okx', 'bybit'))
            groups.append(((base, 'USDT', 'crypto', 'crypto', None), legs))
            for ex_i, inst in enumerate(legs):
                quotes[inst.market.key] = {
                    'mid': str(10.0 + idx + ex_i * 0.015),
                    'volume': str(2_000_000 + idx * 50_000 + ex_i * 10_000),
                }
        # 加入 lighter 键校验 _PlanQuotes mids=0.0 & raw_mids 缺失语义一致
        quotes['lighter|future|COIN0'] = {'mid': '12.34', 'volume': '5000000'}
        quotes['binance|future|LASTPX'] = {'mid': '99.9', 'volume': '1000000', 'price_basis': 'last_trade_price'}

        for k in collect_baseline_keys(groups):
            bs[k] = {'ready': True, 'blocked': False, 'baseline_bps': '1.0', 'mad_bps': '2.0'}

        os.environ[FLAG] = '0'
        pq_off = _PlanQuotes(quotes, {'default': 1_000_000.0})
        p_off = ResidencyPlanner(capacity=32)
        res_off = p_off.plan(
            (g for g in groups), quotes, now=1000.0,
            volume_floors={'default': 1_000_000.0},
            baseline_states=bs, baseline_limits=(50.0, 50.0),
            unknown_baseline_ineligible=True, max_open_tick_bps=15.0,
        )

        os.environ[FLAG] = '1'
        pq_on = _PlanQuotes(quotes, {'default': 1_000_000.0})
        self.assertEqual(pq_on.volumes, pq_off.volumes)
        self.assertEqual(pq_on.mids, pq_off.mids)
        self.assertEqual(pq_on.raw_mids, pq_off.raw_mids)
        self.assertEqual(pq_on.mids['lighter|future|COIN0'], 0.0)
        self.assertEqual(pq_on.mids['binance|future|LASTPX'], 0.0)
        self.assertNotIn('lighter|future|COIN0', pq_on.raw_mids)

        p_on = ResidencyPlanner(capacity=32)
        # 传入一次性 generator + 预构造 _PlanQuotes
        res_on = p_on.plan(
            (g for g in groups), pq_on, now=1000.0,
            volume_floors={'default': 1_000_000.0},
            baseline_states=bs, baseline_limits=(50.0, 50.0),
            unknown_baseline_ineligible=True, max_open_tick_bps=15.0,
        )
        self.assertEqual(set(res_on.markets), set(res_off.markets))
        self.assertEqual(res_on.classes, res_off.classes)
        self.assertEqual(res_on.allowed_edges, res_off.allowed_edges)
        self.assertEqual(res_on.buckets, res_off.buckets)

    def test_baseline_states_for_planner_literal_decode_parity(self):
        tmp = tempfile.TemporaryDirectory()
        store = Store(os.path.join(tmp.name, 'bs.db'))
        try:
            with store.transaction():
                store.db.execute(
                    'INSERT INTO baseline_state(key, baseline_bps, mad_bps, count, first_at, latest_at, ready, blocked, checked_at, at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    ('BTC|binance|bitget', '1.2', '0.5', 10, 1.0, 2.0, 1, 0, 2.0, 2.0),
                )
                store.db.execute(
                    'INSERT INTO baseline_state(key, baseline_bps, mad_bps, count, first_at, latest_at, ready, blocked, checked_at, at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    ('ETH|binance|bitget', None, None, 0, None, None, 0, 1, 2.0, 2.0),
                )
            rows = store.baseline_states_for_planner(['BTC|binance|bitget', 'ETH|binance|bitget'])
            self.assertEqual(rows['BTC|binance|bitget'],
                             {'ready': True, 'blocked': False, 'baseline_bps': '1.2', 'mad_bps': '0.5'})
            self.assertEqual(rows['ETH|binance|bitget'],
                             {'ready': False, 'blocked': True, 'baseline_bps': None, 'mad_bps': None})
        finally:
            store.close()
            tmp.cleanup()

    def test_select_cold_baseline_states_isolated_from_private_ordered_dict(self):
        """P1-3 核心回归：私有 _last_baseline_states 更新绝不原地修改已发布给 engine._cold_baseline_states 的旧字典。"""
        from tools.crossex_exec.__main__ import Phase3Coordinator
        tmp = tempfile.TemporaryDirectory()
        store = Store(os.path.join(tmp.name, 'sel.db'))
        try:
            from dataclasses import replace
            i_bn = replace(_make_inst('binance', 'BTC'), category='crypto')
            i_bg = replace(_make_inst('bitget', 'BTC'), category='crypto')
            with store.transaction():
                store.db.execute(
                    'INSERT INTO baseline_state(key, baseline_bps, mad_bps, count, first_at, latest_at, ready, blocked, checked_at, at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    ('BTC|binance|bitget', '1.0', '0.5', 10, 1.0, 2.0, 1, 0, 2.0, 2.0),
                )
                store.db.execute(
                    'INSERT INTO market_tickers(market_key, mid, volume, at, received_at, volume_basis) VALUES (?, ?, ?, ?, ?, ?)',
                    (i_bn.market.key, '100', '5000000', 2.0, 2.0, 'quote_volume'),
                )
                store.db.execute(
                    'INSERT INTO market_tickers(market_key, mid, volume, at, received_at, volume_basis) VALUES (?, ?, ?, ?, ?, ?)',
                    (i_bg.market.key, '100.1', '5000000', 2.0, 2.0, 'quote_volume'),
                )
            coord = Phase3Coordinator.__new__(Phase3Coordinator)
            coord.store = store
            coord.planner = ResidencyPlanner(capacity=16)
            coord._select_cache = None
            coord._catalog_stamp = None
            coord._last_baseline_states = None
            coord._last_cooldowns = None
            coord._last_instrument_cooldown_active = frozenset()
            coord._known_pinned_keys = frozenset()
            coord._last_plan = None
            coord._w7 = {'sentinel_mode': 'off'}
            coord._round_plan_vals = {
                'max_baseline_bps': 50,
                'max_baseline_mad_bps': 50,
                'min_quote_volume_usd': 1_000_000,
                'aster_min_quote_volume_usd': 500_000,
            }
            coord._round_allow_cd_replay = True
            coord._settings_read_failed = False
            coord._inst_cooldown_degraded = False
            coord._pinned_read_failed_alerted = False
            coord._last_ws_cfg_alert = None
            coord._last_ws_quota_alert = None
            coord._last_freeze_evictions = False
            coord.markets = {}
            coord.classes = {}
            coord.ws = None
            coord.fast_io = None
            coord.lease_table = None
            coord._pinned_instruments = lambda: ({}, True)
            coord._read_instrument_cooldowns = lambda now, **kw: ({}, frozenset(), False)
            coord._current_fx_rates = lambda now: {}
            coord._safe_alert = lambda *a, **kw: True

            from types import SimpleNamespace
            eng = SimpleNamespace(
                market=SimpleNamespace(mapping={i_bn.market.key: i_bn, i_bg.market.key: i_bg}),
                universe=SimpleNamespace(eligibility_details=lambda inst, **kw: {'category': 'crypto', 'underlying_market': 'crypto'}),
                bases=None,
                clock=lambda: 1000.0,
                _cold_baseline_states={},
            )
            coord.engine = eng

            coord._select()
            snap1 = eng._cold_baseline_states
            self.assertIsInstance(snap1, dict)
            self.assertIsNot(snap1, coord._last_baseline_states)
            self.assertEqual(snap1['BTC|binance|bitget']['ready'], True)

            # 更新数据库中的 baseline_state 并再跑一轮 _select()，确认旧快照 snap1 未被原地改动
            with store.transaction():
                store.db.execute(
                    "UPDATE baseline_state SET ready=0, blocked=1 WHERE key='BTC|binance|bitget'"
                )
            coord._select()
            snap2 = eng._cold_baseline_states
            self.assertIsNot(snap2, snap1)
            self.assertEqual(snap1['BTC|binance|bitget']['ready'], True)
            self.assertEqual(snap2['BTC|binance|bitget']['ready'], False)
            self.assertEqual(snap2['BTC|binance|bitget']['blocked'], True)
        finally:
            store.close()
            tmp.cleanup()


if __name__ == '__main__':
    unittest.main()
