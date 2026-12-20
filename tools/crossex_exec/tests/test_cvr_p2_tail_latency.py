"""CVR 阶段 2（尾段延迟与 S3B/S4/S5/S6 退化清剿）全量等价、8 组合 220 步 Differential Fuzzing 与 9 项安全对抗单测。

覆盖：
- D1 三正交开关默认 '0' 且受 CROSSEX_SEND_LATENCY_TRIM 总闸统辖，并已加入 __main__._apply_optw_env_overrides；
- 2^3 = 8 开关组合 220 步确定性 Differential Fuzzing（0/1 比特级等价，含返回值与异常双对称）；
- 9 项红队对抗单测：
  1. 乱序平仓三态（INTENT 拒 / SENT 放行 / UNSENT 复拒）+ 空 lifecycle 彻底回收 4 处引用（P0-2）；
  2. 事务回滚零污染 + 非 orders 受控回滚恢复触发器水位零重扫 + 嵌套 read_snapshot 边界 + 删除键 ABA 保真（P0-4/P1-3/P1-6）；
  3. 跨连接 data_version 立即感知 + can_commit_orders_delta 单调性（data_ver / rev_epoch / orders_rev）（P1-5）；
  4. 运行期 DROP TRIGGER / CREATE TEMP TRIGGER / CREATE TEMP TABLE 篡改全 fail-closed；
  5. duplicate JSON key 精确抛错 + 1e-400 极小浮点零下溢保真；
  6. max(price) 峰值回退 + override_intents 与 _override_books/price_overrides 共存 + covered 防双计 + P0-1 买腿 S3 判空 + P1-2 拒单审计保全；
  7. USDC 退单回退 + valid/corrupt/UNSENT 双桶清理 + 非 USDC 零分配跳过（P1-5）；
  8. risk_settings fallback=True 绝不缓存、持续发 CONFIG_DEFAULTS_ALERT（P1-6）；
  9. 全矩阵 monkeypatch 安全回落 + S13(ok/err 对称)/S16/S15 1/20 影子熔断 + 882 单 tracemalloc < 2 MiB。
"""
from contextlib import contextmanager
import copy
import gc
import itertools
import json
import os
from pathlib import Path
import random
import sqlite3
import sys
from tempfile import TemporaryDirectory
import tracemalloc
import unittest
from unittest.mock import patch

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from round15_simulator import ProgramWorld
from test_send_latency_trim import NOW, _sample_order, _sample_pair, _sample_snapshot
from tools.crossex_exec import __main__ as main_mod
from tools.crossex_exec import engine as engine_mod
from tools.crossex_exec import limits as limits_mod
from tools.crossex_exec import ownership as ownership_mod
from tools.crossex_exec import program_risk as program_risk_mod
from tools.crossex_exec import settings as settings_mod
from tools.crossex_exec._parse import (
    fast_clean_txn_probes_enabled,
    fast_exposure_override_enabled,
    fast_orders_aux_delta_enabled,
    fast_path_stats_snapshot,
    reset_fast_path_stats,
)
from tools.crossex_exec.limits import (
    HardLimits,
    _reset_s16_process_state,
    _reset_s3b_process_state,
)
from tools.crossex_exec.ownership import (
    _JOURNAL_POS_CACHE,
    _JOURNAL_POS_DELTA_CACHE,
    _reset_s13_process_state,
    journal_positions,
)
from tools.crossex_exec.settings import _RISK_SETTINGS_CACHE, Settings, risk_settings
from tools.crossex_exec.storage import Store, can_commit_orders_delta
from tools.fill_sim.core import Book, dec


P2_FLAGS = (
    'CROSSEX_FAST_CLEAN_TXN_PROBES',
    'CROSSEX_FAST_ORDERS_AUX_DELTA',
    'CROSSEX_FAST_EXPOSURE_OVERRIDE',
)

CVR_P1_ON = {
    'CROSSEX_SEND_LATENCY_TRIM': '1',
    'CROSSEX_FAST_TXN_META_READONLY': '1',
    'CROSSEX_FAST_INCOME_READONLY': '1',
    'CROSSEX_FAST_EXPOSURE_ROWS': '1',
    'CROSSEX_FAST_EXPOSURE_DELTA': '1',
    'CROSSEX_FAST_JOURNAL_FP': '1',
    'CROSSEX_FAST_OWNERSHIP_DELTA': '1',
    'CROSSEX_FAST_PAIR_READ_CTX': '1',
}


def _reset_all_caches():
    reset_fast_path_stats()
    _reset_s3b_process_state()
    _reset_s13_process_state()
    _reset_s16_process_state()
    _JOURNAL_POS_CACHE.clear()
    _JOURNAL_POS_DELTA_CACHE.clear()
    _RISK_SETTINGS_CACHE.clear()
    Settings._cache.clear()
    ownership_mod._ORDER_CONTRACTS_DELTA_CACHE.clear()
    ownership_mod._ORDER_CROSSEX_IDS_DELTA_CACHE.clear()
    ownership_mod._ORDER_CONTRACTS_CACHE.clear()
    ownership_mod._ORDER_CROSSEX_IDS_CACHE.clear()
    ownership_mod._SPLIT_VERIFIED_CACHE.clear()
    ownership_mod._RESERVED_CONTRACTS_CACHE.clear()
    ownership_mod._PROGRAM_CONTRACTS_CACHE.clear()


@contextmanager
def _p2_env(p1='1', p2='1', p3='1', *, trim='1', extra=None):
    env = dict(CVR_P1_ON)
    env['CROSSEX_SEND_LATENCY_TRIM'] = str(trim)
    env['CROSSEX_FAST_CLEAN_TXN_PROBES'] = str(p1)
    env['CROSSEX_FAST_ORDERS_AUX_DELTA'] = str(p2)
    env['CROSSEX_FAST_EXPOSURE_OVERRIDE'] = str(p3)
    if extra:
        env.update({k: str(v) for k, v in extra.items()})
    with patch.dict(os.environ, env):
        yield


def _eval_sym(fn):
    try:
        return ('OK', fn())
    except Exception as exc:
        return ('ERR', type(exc).__name__, str(exc))


def _usdc_order(cid, *, exchange='hyperliquid', state='TERMINAL', filled='1',
                quantity='1', price='100', fill_ms=None, created_at=None,
                fills_detail=None, pair_id='p-usdc', leg=0, reduce_only=False):
    sym = f'{exchange.upper()}_FUTURE_BTC_USDC'
    row = {
        'cid': cid,
        'pair_id': pair_id,
        'leg': leg,
        'side': 'sell' if reduce_only else 'buy',
        'position_side': 'long',
        'reduce_only': reduce_only,
        'role': 'ioc_close' if reduce_only else 'ioc_open',
        'time_in_force': 'IOC',
        'quantity': str(quantity),
        'price': str(price),
        'state': state,
        'filled': str(filled),
        'accounting_pending': state not in ('TERMINAL', 'UNSENT', 'SHADOW'),
        'instrument': {
            'symbol': sym,
            'market': {'exchange': exchange, 'market_type': 'future', 'raw_symbol': 'BTCUSDC'},
            'spec': {'quote': 'USDC', 'base': 'BTC', 'contract_size': '1', 'step': '0.01', 'tick': '0.1'},
        },
    }
    if fill_ms is not None:
        row['fill_ms'] = fill_ms
    if created_at is not None:
        row['created_at'] = created_at
    if fills_detail is not None:
        row['fills_detail'] = fills_detail
    return row


def _empty_snap(ver=1):
    s = _sample_snapshot(ver, positions={}, raw_positions={'crossex': [], 'bitget': []}, upnl_by_position={})
    s['notionals'] = {}
    s['margins'] = ['100', '100']
    s['external_fx'] = {
        'USDC': [
            {'venue': 'okx', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot',
             'symbol': 'USDC-USDT', 'bid': '0.9999', 'ask': '1.0001', 'at': NOW - 1, 'received_at': NOW - 1},
            {'venue': 'bitget', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot',
             'symbol': 'USDCUSDT', 'bid': '0.9999', 'ask': '1.0001', 'at': NOW - 1, 'received_at': NOW - 1},
        ],
    }
    return s


def _maker_pair(pid, qty='5', upper='110'):
    p = _sample_pair(pid, state='OPENING')
    p['entry_mode'] = 'maker_taker'
    p['maker_phase'] = 'RESTING'
    p['instruments'] = [
        {'symbol': 'BINANCE_FUTURE_BTC_USDT', 'market': {'exchange': 'binance', 'market_type': 'future', 'raw_symbol': 'BTCUSDT'}, 'spec': {'quote': 'USDT', 'base': 'BTC'}},
        {'symbol': 'BTCUSDT', 'market': {'exchange': 'bitget', 'market_type': 'future', 'raw_symbol': 'BTCUSDT'}, 'spec': {'quote': 'USDT', 'base': 'BTC'}},
    ]
    p['maker_reservation'] = {
        'reserved_leg_native_qty': [str(qty), str(qty)],
        'reserved_upper_price': [str(upper), str(upper)],
    }
    return p


class TestP2SwitchGating(unittest.TestCase):
    def test_defaults_off_master_gate_and_main_whitelist(self):
        with patch.dict(os.environ, {}, clear=False):
            for k in P2_FLAGS:
                os.environ.pop(k, None)
            os.environ['CROSSEX_SEND_LATENCY_TRIM'] = '1'
            self.assertFalse(fast_clean_txn_probes_enabled())
            self.assertFalse(fast_orders_aux_delta_enabled())
            self.assertFalse(fast_exposure_override_enabled())

        # 总闸 CROSSEX_SEND_LATENCY_TRIM=0 必须统辖关闭全部 3 个开关
        with _p2_env('1', '1', '1', trim='0'):
            self.assertFalse(fast_clean_txn_probes_enabled())
            self.assertFalse(fast_orders_aux_delta_enabled())
            self.assertFalse(fast_exposure_override_enabled())

        # 总闸=1 时各自正交独立生效
        with _p2_env('1', '0', '0', trim='1'):
            self.assertTrue(fast_clean_txn_probes_enabled())
            self.assertFalse(fast_orders_aux_delta_enabled())
            self.assertFalse(fast_exposure_override_enabled())
        with _p2_env('0', '1', '0', trim='1'):
            self.assertFalse(fast_clean_txn_probes_enabled())
            self.assertTrue(fast_orders_aux_delta_enabled())
            self.assertFalse(fast_exposure_override_enabled())
        with _p2_env('0', '0', '1', trim='1'):
            self.assertFalse(fast_clean_txn_probes_enabled())
            self.assertFalse(fast_orders_aux_delta_enabled())
            self.assertTrue(fast_exposure_override_enabled())

        # __main__._apply_optw_env_overrides 白名单覆盖全部 3 个新开关
        with patch.dict(os.environ, {}, clear=False):
            for k in P2_FLAGS:
                os.environ.pop(k, None)
            main_mod._apply_optw_env_overrides({k: '1' for k in P2_FLAGS})
            for k in P2_FLAGS:
                self.assertEqual(os.environ.get(k), '1')


class TestP2DifferentialFuzzing8Combos(unittest.TestCase):
    def setUp(self):
        _reset_all_caches()

    def tearDown(self):
        _reset_all_caches()

    def test_220_step_differential_fuzzing_all_8_switch_combinations(self):
        """2^3=8 种开关组合在 220 步随机状态机变异下 100% 比特级等价（含乱序平仓、USDC、缩量覆写、删键、回滚、只读快照与写前事务）。"""
        n_steps = 220

        def run_combo(combo):
            _reset_all_caches()
            rng = random.Random(20261221)
            p1, p2, p3 = combo
            trace = []
            with _p2_env(p1, p2, p3), Store(':memory:') as store:
                snap = _empty_snap()
                lim = HardLimits(store, lambda: snap, clock=lambda: NOW)
                store.set_meta('state', 'RUNNING')
                store.set_meta('stop_locks', {})
                store.set_meta('runtime_config', {'version': 1, 'values': {'daily_loss_stop_usd': 15}})

                # 维护活跃实体池供随机演化
                order_pool = {}   # cid -> dict
                pair_ids = []
                symbols = [
                    ('binance', 'BINANCE_FUTURE_BTC_USDT', 'USDT'),
                    ('bitget', 'BTCUSDT', 'USDT'),
                    ('binance', 'BINANCE_FUTURE_ETH_USDT', 'USDT'),
                    ('hyperliquid', 'HYPERLIQUID_FUTURE_BTC_USDC', 'USDC'),
                    ('lighter', 'LIGHTER_FUTURE_ETH_USDC', 'USDC'),
                ]

                for step in range(n_steps):
                    op = rng.choices(
                        ['new_order', 'mutate_order', 'ooo_close', 'pair_upsert',
                         'meta_mut', 'rollback_non_orders', 'rollback_orders'],
                        weights=[28, 30, 10, 10, 8, 7, 7],
                        k=1,
                    )[0]

                    if op == 'new_order' or not order_pool:
                        ex, sym, quote = rng.choice(symbols)
                        cid = f'fz-{step}'
                        pid = rng.choice(pair_ids) if (pair_ids and rng.random() < 0.4) else f'fp-{step % 15}'
                        st = rng.choice(['INTENT', 'SENT', 'ACK', 'TERMINAL', 'SHADOW', 'UNSENT'])
                        qty = str(rng.choice([2, 3, 5, 8]))
                        filled = '0' if st in ('INTENT', 'SHADOW', 'UNSENT') else str(rng.choice([0, 1, 2]))
                        px = str(rng.choice([80, 100, 150, 220]))
                        if quote == 'USDC':
                            bad_ts = rng.random() < 0.25
                            row = _usdc_order(
                                cid, exchange=ex, state=st, filled=filled, quantity=qty, price=px,
                                fill_ms=None if bad_ts else int((NOW + step) * 1000),
                                created_at=-1 if bad_ts else (NOW + step - 1),
                                pair_id=pid, leg=rng.choice([0, 1]),
                            )
                        else:
                            row = _sample_order(
                                cid, state=st, filled=filled, pair_id=pid, ex=ex, sym=sym,
                                extra={'quantity': qty, 'price': px, 'leg': rng.choice([0, 1]),
                                       'vwap': px if filled != '0' else None},
                            )
                        store.save_order(row, st)
                        order_pool[cid] = row

                    elif op == 'mutate_order':
                        cid = rng.choice(list(order_pool.keys()))
                        row = dict(order_pool[cid])
                        new_st = rng.choice(['INTENT', 'SENT', 'ACK', 'TERMINAL', 'UNSENT', 'SHADOW'])
                        row['state'] = new_st
                        if new_st in ('UNSENT', 'SHADOW'):
                            row['filled'] = '0'
                        elif new_st == 'TERMINAL':
                            row['filled'] = str(rng.choice([0, 1, 2]))
                            row['vwap'] = row['price']
                        if row['instrument']['spec'].get('quote') == 'USDC':
                            if rng.random() < 0.3:
                                row['fill_ms'] = None
                                row['created_at'] = -5
                            else:
                                row['fill_ms'] = int((NOW + step + 500) * 1000)
                                row['created_at'] = NOW + step
                        store.save_order(row, new_st)
                        order_pool[cid] = row

                    elif op == 'ooo_close':
                        # 制造或修复乱序平仓三态
                        pid = f'fooo-{step % 4}'
                        cid_c = f'oc-{pid}'
                        cid_o = f'oo-{pid}'
                        phase = rng.choice(['reject', 'allow_sent', 'retire_both'])
                        if phase == 'reject':
                            rc = _sample_order(cid_c, state='TERMINAL', filled='4', pair_id=pid,
                                               sym='BINANCE_FUTURE_BTC_USDT',
                                               extra={'leg': 0, 'reduce_only': True, 'quantity': '4', 'price': '100'})
                            ro = _sample_order(cid_o, state='INTENT', filled='0', pair_id=pid,
                                               sym='BINANCE_FUTURE_BTC_USDT',
                                               extra={'leg': 0, 'reduce_only': False, 'quantity': '4', 'price': '100'})
                            store.save_orders([rc, ro], 'INTENT')
                            order_pool[cid_c], order_pool[cid_o] = rc, ro
                        elif phase == 'allow_sent' and cid_o in order_pool:
                            ro = dict(order_pool[cid_o], state='SENT')
                            store.save_order(ro, 'SENT')
                            order_pool[cid_o] = ro
                        else:
                            for cc in (cid_c, cid_o):
                                if cc in order_pool:
                                    ru = dict(order_pool[cc], state='UNSENT', filled='0')
                                    store.save_order(ru, 'UNSENT')
                                    order_pool[cc] = ru

                    elif op == 'pair_upsert':
                        pid = f'fp-{step % 6}'
                        if rng.random() < 0.5:
                            p = _maker_pair(pid, qty=str(rng.choice([4, 6, 8])), upper=str(rng.choice([105, 120])))
                        else:
                            p = _sample_pair(pid, state=rng.choice(['OPENING', 'CLOSED']))
                            p['config_at_open'] = {'values': {'daily_loss_stop_usd': rng.choice([5, 10, 20])}}
                        store.pair(p)
                        if pid not in pair_ids:
                            pair_ids.append(pid)

                    elif op == 'meta_mut':
                        if rng.random() < 0.5:
                            store.set_meta('runtime_config', {
                                'version': step + 2,
                                'values': {'daily_loss_stop_usd': rng.choice([5, 12, 18])},
                            })
                        else:
                            # 制造删除键再重建 ABA 场景
                            store.set_meta('fz_ephemeral', {'s': step})
                            if rng.random() < 0.5:
                                with store.transaction():
                                    with store._trusted_write_locked():
                                        store.db.execute("DELETE FROM main.meta WHERE key='fz_ephemeral'")

                    elif op == 'rollback_non_orders':
                        try:
                            with store.transaction():
                                store.pair(_sample_pair(f'rb-p-{step}', state='OPENING'))
                                raise RuntimeError('controlled_rb_non_orders')
                        except RuntimeError:
                            pass

                    elif op == 'rollback_orders':
                        try:
                            with store.transaction():
                                store.save_order(_sample_order(f'rb-o-{step}', state='INTENT', filled='0', pair_id='p-rb',
                                                               sym='BINANCE_FUTURE_BTC_USDT'), 'INTENT')
                                raise RuntimeError('controlled_rb_orders')
                        except RuntimeError:
                            pass

                    # 每步采集完整状态观测向量（交错在事务外 / read_snapshot / clean prewrite txn 内读取）
                    intent_cands = [
                        r for r in order_pool.values()
                        if r['state'] == 'INTENT' and not r['reduce_only'] and dec(r['quantity']) > 1
                    ]
                    ov_pair_id = None
                    ov_map = None
                    if intent_cands:
                        chosen = rng.choice(intent_cands)
                        ov_pair_id = chosen['pair_id']
                        ov_map = {chosen['cid']: dict(chosen, quantity='1')}
                    px_ov = None
                    active_cands = [r for r in order_pool.values() if r['state'] in ('INTENT', 'SENT', 'ACK')]
                    if active_cands and rng.random() < 0.6:
                        picked = rng.sample(active_cands, k=min(len(active_cands), rng.choice([1, 2])))
                        px_ov = {r['cid']: dec(str(rng.choice([110, 180, 300]))) for r in picked}

                    def probe_once():
                        jp = _eval_sym(lambda: {k: str(v) for k, v in sorted(journal_positions(store).items())})
                        usdc = _eval_sym(lambda: (
                            {k: v for k, v in sorted(lim._usdc_max_order_ms()[0].items())},
                            sorted(lim._usdc_max_order_ms()[1]),
                        ))
                        exp0 = _eval_sym(lambda: str(lim._exposure(snap, None)))
                        exp_px = _eval_sym(lambda: str(lim._exposure(snap, None, price_overrides=px_ov)))
                        if ov_pair_id is not None:
                            with lim.override_intents(ov_pair_id, ov_map):
                                exp_ov = _eval_sym(lambda: str(lim._exposure(snap, None)))
                                exp_both = _eval_sym(lambda: str(lim._exposure(snap, None, price_overrides=px_ov)))
                        else:
                            exp_ov = exp_both = None
                        rs = _eval_sym(lambda: risk_settings(store))
                        mp = _eval_sym(lambda: store.meta_revisions_probe(('runtime_config', 'fz_ephemeral'))[2]
                                       if store.meta_revisions_probe(('runtime_config', 'fz_ephemeral')) else None)
                        return (jp, usdc, exp0, exp_px, exp_ov, exp_both, rs, mp)

                    ctx_mode = step % 3
                    if ctx_mode == 0:
                        vec = probe_once()
                    elif ctx_mode == 1:
                        with store.read_snapshot():
                            vec = probe_once()
                    else:
                        with store.transaction():
                            vec = probe_once()
                    trace.append(vec)
            return trace

        base = run_combo(('0', '0', '0'))
        for combo in itertools.product(('0', '1'), repeat=3):
            if combo == ('0', '0', '0'):
                continue
            with self.subTest(combo=combo):
                got = run_combo(combo)
                self.assertEqual(len(got), len(base))
                for idx, (b_step, g_step) in enumerate(zip(base, got)):
                    self.assertEqual(g_step, b_step, f'mismatch at combo={combo} step={idx}')


class TestP2NineAdversarialGuards(unittest.TestCase):
    def setUp(self):
        _reset_all_caches()

    def tearDown(self):
        _reset_all_caches()

    def test_adv1_ooo_close_three_states_and_empty_lifecycle_reclaim_p0_2(self):
        """对抗 #1（P0-2）：乱序平仓三态 + 空 lifecycle 彻底弹出 by_lifecycle/lc_state/bad_lifecycles/by_key（零 StopIteration/泄漏）。"""
        with _p2_env('1', '1', '1'), Store(':memory:') as store:
            store.save_order(_sample_order('seed', state='TERMINAL', filled='1', pair_id='p-seed',
                                           sym='BINANCE_FUTURE_ETH_USDT'))
            self.assertEqual(journal_positions(store), {'crossex|BINANCE_FUTURE_ETH_USDT|long': dec('1')})

            # 1) 乱序平仓 filled=5 + 未发 INTENT -> 必须拒
            store.save_order(_sample_order('c-ooo', state='TERMINAL', filled='5', pair_id='p-ooo',
                                           sym='BINANCE_FUTURE_BTC_USDT',
                                           extra={'leg': 0, 'reduce_only': True, 'quantity': '5'}))
            store.save_order(_sample_order('o-ooo', state='INTENT', filled='0', pair_id='p-ooo',
                                           sym='BINANCE_FUTURE_BTC_USDT',
                                           extra={'leg': 0, 'reduce_only': False, 'quantity': '5'}))
            with self.assertRaisesRegex(ValueError, 'negative_local_position'):
                journal_positions(store)
            # 再次读同版本必须继续拒
            with self.assertRaisesRegex(ValueError, 'negative_local_position'):
                journal_positions(store)

            # 2) 开仓转 SENT -> unresolved=5 吸收 -5 -> 立即放行！
            store.save_order(_sample_order('o-ooo', state='SENT', filled='0', pair_id='p-ooo',
                                           sym='BINANCE_FUTURE_BTC_USDT',
                                           extra={'leg': 0, 'reduce_only': False, 'quantity': '5'}))
            self.assertEqual(journal_positions(store), {'crossex|BINANCE_FUTURE_ETH_USDT|long': dec('1')})

            # 3) 开仓退 UNSENT -> 复拒
            store.save_order(_sample_order('o-ooo', state='UNSENT', filled='0', pair_id='p-ooo',
                                           sym='BINANCE_FUTURE_BTC_USDT',
                                           extra={'leg': 0, 'reduce_only': False, 'quantity': '5'}))
            with self.assertRaisesRegex(ValueError, 'negative_local_position'):
                journal_positions(store)

            # 4) 平仓也退 UNSENT -> by_lifecycle[lc] 变空，零 StopIteration 且 4 处引用彻底清空！
            store.save_order(_sample_order('c-ooo', state='UNSENT', filled='0', pair_id='p-ooo',
                                           sym='BINANCE_FUTURE_BTC_USDT',
                                           extra={'leg': 0, 'reduce_only': True, 'quantity': '5'}))
            self.assertEqual(journal_positions(store), {'crossex|BINANCE_FUTURE_ETH_USDT|long': dec('1')})
            state = _JOURNAL_POS_DELTA_CACHE.get(store)
            self.assertIsNotNone(state)
            lc = ('p-ooo', 0, 'crossex|BINANCE_FUTURE_BTC_USDT|long')
            self.assertNotIn(lc, state.by_lifecycle)
            self.assertNotIn(lc, state.lc_state)
            self.assertNotIn(lc, state.bad_lifecycles)
            self.assertNotIn('crossex|BINANCE_FUTURE_BTC_USDT|long', state.by_key)
            self.assertNotIn('crossex|BINANCE_FUTURE_BTC_USDT|long', state.positions)

    def test_adv2_rollback_zero_pollution_trigger_rebaseline_nested_snap_and_deleted_meta_aba(self):
        """对抗 #2（P0-4/P1-3/P1-6）：回滚零污染、非 orders 回滚恢复触发器水位零重扫、嵌套快照隔离、删除键 rev 保真防 ABA。"""
        with _p2_env('1', '1', '1'), Store(':memory:') as store:
            store.set_meta('k_aba', {'v': 1})
            p_first = store.meta_revisions_probe(('k_aba',))
            rev_1, ex_1 = p_first[2][0]
            self.assertTrue(ex_1)
            self.assertGreaterEqual(rev_1, 1)
            store.set_meta('k_aba', {'v': 2})
            p_before = store.meta_revisions_probe(('k_aba',))
            rev_before, ex_before = p_before[2][0]
            self.assertTrue(ex_before)
            self.assertGreater(rev_before, rev_1)
            # 删除 main.meta 中的 k_aba：main.meta_revision 仍严格递增，CTE 必须返回 (rev_before+1, False) 绝不归 0！
            with store.transaction():
                with store._trusted_write_locked():
                    store.db.execute("DELETE FROM main.meta WHERE key='k_aba'")
            p_deleted = store.meta_revisions_probe(('k_aba',))
            rev_del, ex_del = p_deleted[2][0]
            self.assertFalse(ex_del)
            self.assertGreater(rev_del, rev_before)
            # 重新写回 k_aba 后 rev 严格大于删除时 rev，彻底防 ABA
            store.set_meta('k_aba', {'v': 1})
            p_re = store.meta_revisions_probe(('k_aba',))
            self.assertTrue(p_re[2][0][1])
            self.assertGreater(p_re[2][0][0], rev_del)

            # 嵌套 read_snapshot 内层退出不误清外层 _frozen_probe_memo，最外层退出才清空
            with store.read_snapshot():
                _ = store.orders_full_version()
                self.assertTrue(bool(store._frozen_probe_memo))
                with store.read_snapshot():
                    _ = store.pairs_version_fast()
                self.assertTrue(bool(store._frozen_probe_memo))
            self.assertFalse(bool(store._frozen_probe_memo))

            # 非 orders 受控事务回滚后：1) 零脏残留；2) 触发器 schema 水位立即恢复，后续 read_snapshot 零 sqlite_master 重扫
            store.save_order(_sample_order('base-1', state='TERMINAL', filled='2', pair_id='p0',
                                           sym='BINANCE_FUTURE_BTC_USDT'))
            _ = journal_positions(store)
            try:
                with store.transaction():
                    store.pair(_sample_pair('p-rb', state='OPENING'))
                    store.set_meta('runtime_config', {'version': 9, 'values': {'daily_loss_stop_usd': 1}})
                    raise RuntimeError('non_orders_rb')
            except RuntimeError:
                pass
            self.assertIsNone(store.get_pair('p-rb'))
            self.assertIsNotNone(store._orders_triggers_schema_ver)
            self.assertIsNotNone(store._orders_triggers_temp_ver)
            sqls = []
            store.db.set_trace_callback(sqls.append)
            try:
                with store.read_snapshot():
                    _ = store.orders_full_version()
                    _ = store.pairs_version_fast()
                    _ = store.meta_revisions_probe(('runtime_config',))
            finally:
                store.db.set_trace_callback(None)
            self.assertFalse(any('sqlite_master' in s.lower() or 'sqlite_temp_master' in s.lower() for s in sqls), sqls)

    def test_adv3_cross_connection_data_version_and_rev_epoch_monotonicity_p1_5(self):
        """对抗 #3（P1-5）：跨连接 data_version 即时穿透 + can_commit_orders_delta 阻断 data_ver/rev_epoch/orders_rev 倒退。"""
        with _p2_env('1', '1', '1'), TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'cross_conn.db'
            with Store(db_path) as s1, Store(db_path) as s2:
                snap = _empty_snap()
                lim1 = HardLimits(s1, lambda: snap, clock=lambda: NOW)
                s1.save_order(_usdc_order('u1', state='TERMINAL', filled='1', fill_ms=1000))
                s1.set_meta('runtime_config', {'version': 1, 'values': {'daily_loss_stop_usd': 10}})
                self.assertEqual(journal_positions(s1), {'crossex|HYPERLIQUID_FUTURE_BTC_USDC|long': dec('1')})
                self.assertEqual(lim1._usdc_max_order_ms()[0], {('HYPERLIQUID', 'USDC'): 1000.0})
                self.assertEqual(risk_settings(s1)['daily_loss_stop_usd'], 10)

                # s2 跨连接写入新单与新配置
                s2.save_order(_usdc_order('u2', state='TERMINAL', filled='2', fill_ms=5000))
                s2.set_meta('runtime_config', {'version': 2, 'values': {'daily_loss_stop_usd': 5}})

                # s1 立即感知，零陈旧缓存
                self.assertEqual(journal_positions(s1), {'crossex|HYPERLIQUID_FUTURE_BTC_USDC|long': dec('3')})
                self.assertEqual(lim1._usdc_max_order_ms()[0], {('HYPERLIQUID', 'USDC'): 5000.0})
                self.assertEqual(risk_settings(s1)['daily_loss_stop_usd'], 5)

                # can_commit_orders_delta 单调性守卫：data_ver / rev_epoch / orders_rev 任一倒退必返 False
                prev = (10, 5, 1, 1, 3)
                self.assertFalse(can_commit_orders_delta(s1, (11, 4, 1, 1, 3), prev))  # data_ver 倒退
                self.assertFalse(can_commit_orders_delta(s1, (11, 5, 1, 1, 2), prev))  # rev_epoch 倒退
                self.assertFalse(can_commit_orders_delta(s1, (9, 5, 1, 1, 3), prev))   # orders_rev 倒退
                self.assertTrue(can_commit_orders_delta(s1, (10, 5, 1, 1, 3), prev))
                self.assertTrue(can_commit_orders_delta(s1, (1, 6, 1, 1, 3), prev))    # 新 data_ver 允许新 rev

    def test_adv4_trigger_and_temp_shadow_tampering_fail_closed(self):
        """对抗 #4：运行期触发器/TEMP 篡改全模块 fail-closed，结果与关闭开关 100% 一致。"""
        for ddl in (
            'DROP TRIGGER orders_update',
            'DROP TRIGGER meta_update',
            "CREATE TEMP TRIGGER evil_t AFTER INSERT ON main.orders BEGIN SELECT 1; END",
            "CREATE TEMP TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        ):
            _reset_all_caches()
            with self.subTest(ddl=ddl), _p2_env('1', '1', '1'), Store(':memory:') as store:
                snap = _empty_snap()
                lim = HardLimits(store, lambda: snap, clock=lambda: NOW)
                store.save_order(_sample_order('o1', state='TERMINAL', filled='2', pair_id='p1',
                                               sym='BINANCE_FUTURE_BTC_USDT'))
                _ = journal_positions(store)
                _ = lim._exposure(snap, None)
                _ = lim._usdc_max_order_ms()
                store.db.execute(ddl)
                if 'TEMP TABLE meta' in ddl:
                    store.db.execute("INSERT INTO temp.meta VALUES ('runtime_config', '{\"version\":1,\"values\":{\"daily_loss_stop_usd\":3}}')")
                self.assertIsNone(store.meta_revisions_probe(('runtime_config',)))
                self.assertIsNone(store.orders_full_version())
                with store.transaction():
                    self.assertIsNone(store._ensure_frozen_header_locked(in_ro_snap=False))
                # S13/S16/S15 自动回落仍返回精确真值
                self.assertEqual(journal_positions(store), {'crossex|BINANCE_FUTURE_BTC_USDT|long': dec('2')})
                self.assertEqual(lim._exposure(snap, None), dec('200'))

    def test_adv5_duplicate_json_key_and_subnormal_tiny_float(self):
        """对抗 #5：duplicate JSON key 精确抛 ValueError('duplicate_json_key')，1e-400 极小浮点零下溢。"""
        # 5a) duplicate JSON key
        with _p2_env('1', '1', '1'), Store(':memory:') as store:
            snap = _empty_snap()
            lim = HardLimits(store, lambda: snap, clock=lambda: NOW)
            base = _sample_order('dup-1', state='INTENT', filled='0', pair_id='p1',
                                 sym='BINANCE_FUTURE_BTC_USDT', extra={'quantity': '5', 'price': '100'})
            raw_dup = json.dumps(base)[:-1] + ',"price":"200"}'
            with store.lock:
                store.db.execute("INSERT INTO main.orders(cid, value) VALUES ('dup-1', ?)", (raw_dup,))
                store._accounted_total_changes = store.db.total_changes
            with lim.override_intents('p1', {'dup-1': dict(base, quantity='2')}):
                with self.assertRaisesRegex(ValueError, 'duplicate_json_key'):
                    lim._exposure(snap, None)
            with self.assertRaisesRegex(ValueError, 'duplicate_json_key'):
                lim._exposure(snap, None, price_overrides={'dup-1': dec('150')})

        # 5b) 1e-400 极小浮点在 S13 中绝不下溢为 0，与 0 态完全等价
        outs = {}
        for flag in ('0', '1'):
            _reset_all_caches()
            with _p2_env(flag, flag, flag), Store(':memory:') as store:
                row = _sample_order('tiny-1', state='TERMINAL', filled='0', pair_id='p-tiny',
                                    sym='BINANCE_FUTURE_BTC_USDT')
                raw_tiny = json.dumps(row).replace('"filled": "0"', '"filled": 1e-400')
                with store.lock:
                    store.db.execute("INSERT INTO main.orders(cid, value) VALUES ('tiny-1', ?)", (raw_tiny,))
                    store._accounted_total_changes = store.db.total_changes
                outs[flag] = journal_positions(store)
        self.assertEqual(outs['1'], outs['0'])
        self.assertEqual(outs['1']['crossex|BINANCE_FUTURE_BTC_USDT|long'], dec('1e-400'))

    def test_adv6_peak_rollback_override_coexistence_covered_no_double_count_p0_1_and_p1_2(self):
        """对抗 #6（P0-1/P1-2/P1-4）：max(price) 峰值回退、override_intents+price_overrides 共存、covered 防双计、S3 买腿判空与拒单审计保全。"""
        # 6a) 峰值回退 + override_intents 与 price_overrides 共存 + covered 防双计 + pending 纯 3 元组
        results = {}
        for mode in ('base', 's3b_s15', 's3_only_s15', 'sql_only_s15'):
            _reset_all_caches()
            env_map = {
                'base': ('0', '0', '0', '0', '0'),
                's3b_s15': ('1', '1', '1', '1', '1'),
                's3_only_s15': ('1', '1', '1', '1', '0'),
                'sql_only_s15': ('1', '1', '1', '0', '0'),
            }[mode]
            p1, p2, p3, s3, s3b = env_map
            with _p2_env(p1, p2, p3, extra={'CROSSEX_FAST_EXPOSURE_ROWS': s3, 'CROSSEX_FAST_EXPOSURE_DELTA': s3b}), \
                    Store(':memory:') as store:
                snap = _empty_snap()
                lim = HardLimits(store, lambda: snap, clock=lambda: NOW)
                store.pair(_maker_pair('p-res', qty='5', upper='110'))
                o0 = _sample_order('c-buy', state='INTENT', filled='0', pair_id='p-res',
                                   sym='BINANCE_FUTURE_BTC_USDT', extra={'leg': 0, 'quantity': '5', 'price': '100'})
                o1 = _sample_order('c-sell', state='INTENT', filled='0', pair_id='p-res', ex='bitget',
                                   sym='BTCUSDT', extra={'leg': 1, 'quantity': '5', 'price': '102'})
                o_peak = _sample_order('c-peak', state='INTENT', filled='0', pair_id='p-other',
                                       sym='BINANCE_FUTURE_BTC_USDT', extra={'leg': 0, 'quantity': '1', 'price': '500'})
                store.save_orders([o0, o1, o_peak], 'INTENT')

                # 预热后撤回峰值单 -> max(price) 回退
                exp_with_peak = lim._exposure(snap, None)
                store.save_order(dict(o_peak, state='UNSENT'), 'UNSENT')
                exp_after_peak_rb = lim._exposure(snap, None)

                # override_intents（将 5 缩量到 3）单独调用（触发 P0-1 price_overrides=None 买腿场景！）
                with lim.override_intents('p-res', {'c-buy': dict(o0, quantity='3'), 'c-sell': dict(o1, quantity='3')}):
                    exp_shrink_only = lim._exposure(snap, None)
                    # 同时叠加 price_overrides（模拟卖腿 _override_books 提价至 120）
                    exp_shrink_and_px = lim._exposure(snap, None, price_overrides={'c-sell': dec('120')})
                    if mode == 's3b_s15':
                        idx = lim._exposure_inc_index
                        self.assertIsNotNone(idx)
                        # 直接校验 snapshot_for_reservations 的 covered 不双计（必须是 3 而非 5+3=8）与 pending 纯 3 元组
                        raw_map = store.cached_raw_orders_by_cids(idx.ver, ('c-buy', 'c-sell'))
                        ov_map = {}
                        for oc, (rid, rstr) in raw_map.items():
                            oo = json.loads(rstr)
                            oo['quantity'] = '3'
                            ov_map[oc] = (rid, limits_mod._exposure_fields(oo))
                        _, pend, cov = idx.snapshot_for_reservations({'p-res': store.get_pair('p-res')}, overrides_by_cid=ov_map)
                        self.assertEqual(cov[('p-res', 0)], dec('3'))
                        self.assertEqual(cov[('p-res', 1)], dec('3'))
                        self.assertTrue(all(isinstance(t, tuple) and len(t) == 3 for t in pend), pend)

                # 退出 override_intents 后原敞口丝毫未被污染
                exp_after_ov = lim._exposure(snap, None)
                results[mode] = (exp_with_peak, exp_after_peak_rb, exp_shrink_only, exp_shrink_and_px, exp_after_ov)

        for mode in ('s3b_s15', 's3_only_s15', 'sql_only_s15'):
            with self.subTest(mode=mode):
                self.assertEqual(results[mode], results['base'])

        # 6b) P1-2: 延迟写路径在 L2115-2119 拒单时必须使用内存中已刷新 pair 落库 send_rejection（零丢失刷新审计字段）
        with _p2_env('1', '1', '1'), TemporaryDirectory() as tmp:
            world = ProgramWorld(path=Path(tmp) / 'p12.db')
            try:
                eng = world.engine
                now = eng.clock()
                inst0 = {
                    'route': 'crossex', 'symbol': 'BINANCE_FUTURE_BTC_USDT',
                    'market': {'exchange': 'binance', 'market_type': 'future', 'raw_symbol': 'BTCUSDT'},
                    'spec': {'quote': 'USDT', 'base': 'BTC', 'contract_size': '1', 'step': '0.01', 'tick': '0.1',
                             'min_qty': '0.01', 'min_notional': '5', 'qty_step': '0.01'},
                }
                inst1 = {
                    'route': 'bitget', 'symbol': 'BTCUSDT',
                    'market': {'exchange': 'bitget', 'market_type': 'future', 'raw_symbol': 'BTCUSDT'},
                    'spec': {'quote': 'USDT', 'base': 'BTC', 'contract_size': '1', 'step': '0.01', 'tick': '0.1',
                             'min_qty': '0.01', 'min_notional': '5', 'qty_step': '0.01'},
                }
                pair = {
                    'id': 'p-p12', 'base': 'BTC', 'state': 'OPENING', 'ws_epochs': [('binance:BTCUSDT', 1)],
                    'instruments': [inst0, inst1],
                    'last_books': [
                        {'bids': [['99.9', '10']], 'asks': [['100.0', '10']], 'received_at': now},
                        {'bids': [['101.0', '10']], 'asks': [['101.1', '10']], 'received_at': now},
                    ],
                    'config_at_open': {'values': {'order_usd_max': 20, 'max_total_open_usd': 100}},
                    'remaining': ['0', '0'], 'fill': {'quantity': '0.05'}, 'baseline_at_open': '0',
                }
                world.store.pair(pair)
                intents = [
                    {'cid': 'p12-0', 'pair_id': 'p-p12', 'leg': 0, 'role': 'open', 'reduce_only': False,
                     'instrument': inst0, 'side': 'buy', 'position_side': 'long', 'quantity': '0.05', 'price': '100.0', 'time_in_force': 'IOC'},
                    {'cid': 'p12-1', 'pair_id': 'p-p12', 'leg': 1, 'role': 'open', 'reduce_only': False,
                     'instrument': inst1, 'side': 'sell', 'position_side': 'short', 'quantity': '0.05', 'price': '101.0', 'time_in_force': 'IOC'},
                ]
                # 模拟 _check_pair 在内存刷新 pair 后于 L2115-2119 抛 ValueError
                def fake_check_pair(its):
                    p = world.store.get_pair('p-p12')
                    p['open_book_skew_ms'] = 42.5
                    p['excess_at_open'] = '18.2'
                    eng._refreshed_check_pair = p
                    raise ValueError('open_gate_changed')

                with patch.object(eng, '_check_pair', side_effect=fake_check_pair):
                    with self.assertRaisesRegex(ValueError, 'open_gate_changed'):
                        eng.check_pair(intents)
                persisted = world.store.get_pair('p-p12')
                self.assertEqual(persisted.get('open_book_skew_ms'), 42.5)
                self.assertEqual(persisted.get('excess_at_open'), '18.2')
                self.assertEqual(persisted.get('send_rejection'), 'open_gate_changed')
            finally:
                world.close()

    def test_adv7_usdc_order_retire_rollback_dual_bucket_cleanup_and_non_usdc_skip(self):
        """对抗 #7（P1-5）：USDC 退单回退、valid/corrupt/UNSENT 双桶清理、非 USDC 零分配跳过。"""
        with _p2_env('1', '1', '1'), Store(':memory:') as store:
            snap = _empty_snap()
            lim = HardLimits(store, lambda: snap, clock=lambda: NOW)
            # 1) 种两笔有效 HL USDC 单 + 一笔非 USDC 单
            store.save_order(_usdc_order('u-low', exchange='hyperliquid', fill_ms=1000))
            store.save_order(_usdc_order('u-hi', exchange='hyperliquid', fill_ms=9000))
            store.save_order(_sample_order('t-usdt', state='INTENT', filled='0', pair_id='p-u',
                                           sym='BINANCE_FUTURE_BTC_USDT'))
            m1, b1 = lim._usdc_max_order_ms()
            self.assertEqual(m1, {('HYPERLIQUID', 'USDC'): 9000.0})
            self.assertEqual(b1, frozenset())

            # 2) 非 USDC 单变迁 O(1) 跳过，不污染 by_cid
            store.save_order(_sample_order('t-usdt', state='SENT', filled='0', pair_id='p-u',
                                           sym='BINANCE_FUTURE_BTC_USDT'))
            m2, b2 = lim._usdc_max_order_ms()
            self.assertEqual(m2, {('HYPERLIQUID', 'USDC'): 9000.0})
            self.assertNotIn('t-usdt', lim._usdc_order_ms_delta.by_cid)

            # 3) 最高时间戳单退 UNSENT -> 精确回落至 1000.0
            store.save_order(_usdc_order('u-hi', exchange='hyperliquid', state='UNSENT', fill_ms=9000))
            m3, b3 = lim._usdc_max_order_ms()
            self.assertEqual(m3, {('HYPERLIQUID', 'USDC'): 1000.0})
            self.assertEqual(b3, frozenset())

            # 4) u-low 从 valid 切换为 corrupt -> 必须清理 ts_by_grp 并迁入 bad_by_grp
            store.save_order(_usdc_order('u-low', exchange='hyperliquid', fill_ms=None, created_at=-1))
            m4, b4 = lim._usdc_max_order_ms()
            self.assertEqual(m4, {})
            self.assertEqual(b4, frozenset({('HYPERLIQUID', 'USDC')}))
            self.assertEqual(lim._usdc_order_ms_delta.ts_by_grp, {})

            # 5) u-low 切回 valid -> 必须清理 bad_by_grp 并迁回 ts_by_grp
            store.save_order(_usdc_order('u-low', exchange='hyperliquid', fill_ms=2500))
            m5, b5 = lim._usdc_max_order_ms()
            self.assertEqual(m5, {('HYPERLIQUID', 'USDC'): 2500.0})
            self.assertEqual(b5, frozenset())
            self.assertEqual(lim._usdc_order_ms_delta.bad_by_grp, {})

    def test_adv8_risk_settings_fallback_never_cached_and_emits_alert_p1_6(self):
        """对抗 #8（P1-6）：runtime_config 损坏返回 fallback=True 时绝不缓存，持续触发 CONFIG_DEFAULTS_ALERT。"""
        with _p2_env('1', '1', '1'), Store(':memory:') as store:
            store.set_meta('runtime_config', {'version': 'corrupt_not_int', 'values': {}})
            r1 = risk_settings(store)
            r2 = risk_settings(store)
            self.assertEqual(r1, r2)
            alerts = [e for e in store.events() if e['kind'] == 'CONFIG_DEFAULTS_ALERT']
            self.assertGreaterEqual(len(alerts), 2)
            self.assertNotIn(store, _RISK_SETTINGS_CACHE)

            # 修复 runtime_config 后正常缓存并命中 risk_settings_hit
            store.set_meta('runtime_config', {'version': 2, 'values': {'daily_loss_stop_usd': 12}})
            reset_fast_path_stats()
            r3 = risk_settings(store)
            r4 = risk_settings(store)
            self.assertEqual(r3['daily_loss_stop_usd'], 12)
            self.assertEqual(r4['daily_loss_stop_usd'], 12)
            self.assertGreaterEqual(fast_path_stats_snapshot()['fast_clean_txn_probes']['risk_settings_hit'], 1)

    def test_adv9_monkeypatch_matrix_1_in_20_symmetric_shadow_breakers_and_tracemalloc_under_2mib(self):
        """对抗 #9：全矩阵 monkeypatch 回落、S13(ok+err 对称)/S16/S15 1/20 影子熔断与 882 单 tracemalloc < 2 MiB。"""
        # 9a) Monkeypatch 回落矩阵
        with _p2_env('1', '1', '1'), Store(':memory:') as store:
            snap = _empty_snap()
            lim = HardLimits(store, lambda: snap, clock=lambda: NOW)
            store.save_order(_usdc_order('m-1', state='TERMINAL', filled='1', fill_ms=1000))
            orig_delta = store.orders_delta_since
            store.orders_delta_since = lambda *a, **kw: orig_delta(*a, **kw)
            reset_fast_path_stats()
            self.assertEqual(journal_positions(store), {'crossex|HYPERLIQUID_FUTURE_BTC_USDC|long': dec('1')})
            self.assertEqual(lim._usdc_max_order_ms()[0], {('HYPERLIQUID', 'USDC'): 1000.0})
            stats = fast_path_stats_snapshot()
            self.assertGreaterEqual(stats['s13_journal_pos_delta'].get('fallback.hooked', 0), 1)
            self.assertGreaterEqual(stats['s16_usdc_order_ms_delta'].get('fallback.hooked', 0), 1)
            del store.orders_delta_since

            # hook valid_order_timestamp_ms -> S16 回落
            reset_fast_path_stats()
            orig_ts = program_risk_mod.valid_order_timestamp_ms
            with patch.object(program_risk_mod, 'valid_order_timestamp_ms', side_effect=lambda o: orig_ts(o)):
                self.assertEqual(lim._usdc_max_order_ms()[0], {('HYPERLIQUID', 'USDC'): 1000.0})
            self.assertGreaterEqual(fast_path_stats_snapshot()['s16_usdc_order_ms_delta'].get('fallback.hooked', 0), 1)

            # hook cached_raw_orders_by_cids -> S15 回落
            orig_by_cids = store.cached_raw_orders_by_cids
            store.cached_raw_orders_by_cids = lambda *a, **kw: orig_by_cids(*a, **kw)
            reset_fast_path_stats()
            _ = lim._exposure(snap, None, price_overrides={'m-1': dec('120')})
            self.assertGreaterEqual(fast_path_stats_snapshot()['s3b_exposure_delta'].get('fallback.hooked', 0), 1)
            del store.cached_raw_orders_by_cids

        # 9b) S13 1/20 对称影子熔断（ok 失配 + err/bad_lifecycles 失配 P1-1）
        for err_mode in (False, True):
            _reset_all_caches()
            with self.subTest(s13_err_mode=err_mode), _p2_env('1', '1', '1'), Store(':memory:') as store:
                store.save_order(_sample_order('s13-1', state='TERMINAL', filled='2', pair_id='p1',
                                               sym='BINANCE_FUTURE_BTC_USDT'))
                for _ in range(19):
                    self.assertEqual(journal_positions(store), {'crossex|BINANCE_FUTURE_BTC_USDT|long': dec('2')})
                st = _JOURNAL_POS_DELTA_CACHE[store]
                if err_mode:
                    # 注入假 bad_lifecycles（真值 ok，S13 拟抛错）-> 影子抽检必须在抛错之前拦截并熔断！
                    st.bad_lifecycles.add(('fake-p', 0, 'crossex|BINANCE_FUTURE_BTC_USDT|long'))
                else:
                    st.positions['crossex|BINANCE_FUTURE_BTC_USDT|long'] = dec('999')
                got = journal_positions(store)
                self.assertEqual(got, {'crossex|BINANCE_FUTURE_BTC_USDT|long': dec('2')})
                self.assertTrue(ownership_mod._S13_PROCESS_DISABLED)
                self.assertTrue(any(e['kind'] == 'JOURNAL_POS_DELTA_SHADOW_MISMATCH' for e in store.events()))

        # 9c) S16 1/20 影子熔断
        _reset_all_caches()
        with _p2_env('1', '1', '1'), Store(':memory:') as store:
            snap = _empty_snap()
            lim = HardLimits(store, lambda: snap, clock=lambda: NOW)
            store.save_order(_usdc_order('s16-1', fill_ms=4200))
            for _ in range(19):
                self.assertEqual(lim._usdc_max_order_ms()[0], {('HYPERLIQUID', 'USDC'): 4200.0})
            lim._usdc_order_ms_delta.max_ms[('HYPERLIQUID', 'USDC')] = 999999.0
            got_m, _ = lim._usdc_max_order_ms()
            self.assertEqual(got_m, {('HYPERLIQUID', 'USDC'): 4200.0})
            self.assertTrue(limits_mod._S16_PROCESS_DISABLED)
            self.assertTrue(any(e['kind'] == 'USDC_ORDER_MS_DELTA_SHADOW_MISMATCH' for e in store.events()))

        # 9d) S15/S3B 覆写 1/20 影子熔断
        _reset_all_caches()
        with _p2_env('1', '1', '1'), Store(':memory:') as store:
            snap = _empty_snap()
            lim = HardLimits(store, lambda: snap, clock=lambda: NOW)
            o_base = _sample_order('s15-1', state='INTENT', filled='0', pair_id='p-s15',
                                   sym='BINANCE_FUTURE_BTC_USDT', extra={'quantity': '5', 'price': '100'})
            o_other = _sample_order('s15-eth', state='TERMINAL', filled='1', pair_id='p-eth',
                                    sym='BINANCE_FUTURE_ETH_USDT', extra={'quantity': '1', 'price': '50'})
            store.save_orders([o_base, o_other], 'INTENT')
            # 第 1 次冷构建 + 第 2..19 次带 override_intents（跳过 _exposure_order_cache 推动 _s3b_call_count 到 19）
            _ = lim._exposure(snap, None)
            with lim.override_intents('p-s15', {'s15-1': dict(o_base, quantity='2')}):
                for _ in range(18):
                    _ = lim._exposure(snap, None)
                self.assertEqual(lim._s3b_call_count, 19)
                # 注入非 dirty_pos_key 内部索引损坏，在第 20 次带 override_intents 的调用触发影子熔断
                lim._exposure_inc_index.positions['crossex|BINANCE_FUTURE_ETH_USDT|long'] = (dec('99'), dec('999'))
                got_exp = lim._exposure(snap, None)
            # 真值：s15-1 缩量 2*100=200 + s15-eth 1*50=50 = 250
            self.assertEqual(got_exp, dec('250'))
            self.assertTrue(limits_mod._S3B_PROCESS_DISABLED)
            self.assertTrue(any(e['kind'] == 'EXPOSURE_DELTA_SHADOW_MISMATCH' for e in store.events()))

        # 9e) 882 单现网规模 tracemalloc 新增常驻内存严格 < 2.0 MiB
        _reset_all_caches()
        with _p2_env('1', '1', '1'), Store(':memory:') as store:
            rows = []
            for i in range(882):
                if i % 20 == 0:
                    r = _usdc_order(f'mem-{i}', state='TERMINAL', filled='1', pair_id=f'mp-{i // 2}',
                                    fill_ms=int((NOW - 1000 + i) * 1000))
                else:
                    r = _sample_order(f'mem-{i}', state='TERMINAL', filled='1', pair_id=f'mp-{i // 2}',
                                      sym='BINANCE_FUTURE_BTC_USDT' if i % 2 == 0 else 'BTCUSDT',
                                      ex='binance' if i % 2 == 0 else 'bitget')
                rows.append((r['cid'], json.dumps(r, separators=(',', ':'))))
            with store.lock:
                store.db.execute('BEGIN IMMEDIATE')
                store.db.executemany('INSERT INTO main.orders(cid, value) VALUES (?, ?)', rows)
                store.db.execute('COMMIT')
                store._accounted_total_changes = store.db.total_changes
            snap = _empty_snap()
            lim = HardLimits(store, lambda: snap, clock=lambda: NOW)
            # 先预热基础缓存（测 CVR 阶段 2 新增结构常驻增量）
            _ = store.iter_orders_readonly()
            gc.collect()
            tracemalloc.start()
            base_cur, _ = tracemalloc.get_traced_memory()
            try:
                _ = journal_positions(store)
                _ = lim._usdc_max_order_ms()
                _ = lim._exposure(snap, None)
                _ = risk_settings(store)
                for k in range(50):
                    o_inc = _sample_order(f'inc-{k}', state='INTENT', filled='0', pair_id=f'pi-{k}',
                                          sym='BINANCE_FUTURE_BTC_USDT', extra={'quantity': '2', 'price': '100'})
                    store.save_order(o_inc, 'INTENT')
                    with store.transaction():
                        _ = journal_positions(store)
                        _ = lim._usdc_max_order_ms()
                        with lim.override_intents(f'pi-{k}', {f'inc-{k}': dict(o_inc, quantity='1')}):
                            _ = lim._exposure(snap, None)
                        _ = risk_settings(store)
                    store.save_order(dict(o_inc, state='UNSENT'), 'UNSENT')
                gc.collect()
                end_cur, _ = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            delta_mib = (end_cur - base_cur) / (1024 * 1024)
            self.assertLess(delta_mib, 2.0, f'resident memory delta too high: {delta_mib:.3f} MiB')

    def test_adv10_ro_snapshot_check_orders_write_abort_preserves_all_writes_and_halts(self):
        """对抗 #10：B1/B4 单次 read_snapshot 复用在需写库分支（eq 变更/margin_low2/权益熔断）必安全退回并完整落库。"""
        with _p2_env('1', '1', '1'), TemporaryDirectory() as tmp:
            world = ProgramWorld(path=Path(tmp) / 'ro_abort.db')
            try:
                eng = world.engine
                store = world.store
                now = eng.clock()
                inst0 = {
                    'route': 'crossex', 'symbol': 'BINANCE_FUTURE_BTC_USDT',
                    'market': {'exchange': 'binance', 'market_type': 'future', 'raw_symbol': 'BTCUSDT'},
                    'spec': {'quote': 'USDT', 'base': 'BTC', 'contract_size': '1', 'step': '0.01', 'tick': '0.1'},
                }
                inst1 = {
                    'route': 'bitget', 'symbol': 'BTCUSDT',
                    'market': {'exchange': 'bitget', 'market_type': 'future', 'raw_symbol': 'BTCUSDT'},
                    'spec': {'quote': 'USDT', 'base': 'BTC', 'contract_size': '1', 'step': '0.01', 'tick': '0.1'},
                }
                pair = {
                    'id': 'p-roa', 'base': 'BTC', 'state': 'OPENING',
                    'instruments': [inst0, inst1],
                    'last_books': [
                        {'bids': [['99.9', '10']], 'asks': [['100.0', '10']], 'received_at': now},
                        {'bids': [['100.5', '10']], 'asks': [['100.6', '10']], 'received_at': now},
                    ],
                    'config_at_open': {'values': {'order_usd_max': 50, 'max_total_open_usd': 200}},
                }
                store.pair(pair)
                intents = [
                    {'cid': 'roa-0', 'pair_id': 'p-roa', 'leg': 0, 'role': 'ioc_open', 'reduce_only': False,
                     'instrument': inst0, 'side': 'buy', 'position_side': 'long', 'quantity': '0.1', 'price': '100.0', 'time_in_force': 'IOC'},
                    {'cid': 'roa-1', 'pair_id': 'p-roa', 'leg': 1, 'role': 'ioc_open', 'reduce_only': False,
                     'instrument': inst1, 'side': 'sell', 'position_side': 'short', 'quantity': '0.1', 'price': '100.5', 'time_in_force': 'IOC'},
                ]
                store.save_orders([dict(i, state='INTENT', filled='0', accounting_pending=True) for i in intents], 'INTENT')

                # 1) 首次 eq/attr 缺失 -> 必须触发 _ReadSnapshotWriteNeeded 退回并完整落库 account_equity_current & liability_attribution
                with store.transaction():
                    with store._trusted_write_locked():
                        store.db.execute("DELETE FROM main.meta WHERE key IN ('account_equity_current','liability_attribution')")
                with eng._risk_journal(False), eng._pair_read_context():
                    eng._check_orders_in_ro_snapshot(intents)
                self.assertIsNotNone(store.meta('account_equity_current'))
                self.assertIsNotNone(store.meta('liability_attribution'))
                self.assertFalse(eng.limits._allow_ro_snap_write_abort)

                # 2) 二次洁净无写 -> 零写库直接走单次 read_snapshot 通过
                with eng._risk_journal(False), eng._pair_read_context():
                    eng._check_orders_in_ro_snapshot(intents)
                self.assertFalse(eng.limits._allow_ro_snap_write_abort)

                # 3) margin_low2 -> 必须退出快照并持久化 flatten_requested=True 且抛 margin_open_limit
                base_inc = copy.deepcopy(store.meta('external_income'))
                bad_snap = copy.deepcopy(eng.account_cache.read())
                bad_snap.pop('snapshot_version', None)
                bad_snap['margins'] = [1.5, 10]
                eng.account_cache.publish(bad_snap, at=now)
                inc_m = copy.deepcopy(base_inc)
                inc_m['snapshot_version'] = eng.account_cache.version
                store.set_meta('external_income', inc_m)
                with eng._risk_journal(False), eng._pair_read_context():
                    with self.assertRaisesRegex(ValueError, 'margin_open_limit'):
                        eng._check_orders_in_ro_snapshot(intents)
                self.assertTrue(store.meta('flatten_requested'))
                self.assertFalse(eng.limits._allow_ro_snap_write_abort)

                # 4) 权益熔断（program_total <= -drop）-> 必须退出快照并持久化 HALTING + EQUITY_HALT 且抛 account_equity_halt
                store.set_meta('flatten_requested', False)
                ok_snap = copy.deepcopy(eng.account_cache.read())
                ok_snap.pop('snapshot_version', None)
                ok_snap['margins'] = [10, 10]
                eng.account_cache.publish(ok_snap, at=now)
                inc = copy.deepcopy(base_inc)
                inc['snapshot_version'] = eng.account_cache.version
                inc['program_total'] = '-999'
                store.set_meta('external_income', inc)
                with eng._risk_journal(False), eng._pair_read_context():
                    with self.assertRaisesRegex(ValueError, 'account_equity_halt'):
                        eng._check_orders_in_ro_snapshot(intents)
                self.assertEqual(store.meta('state'), 'HALTING')
                self.assertTrue(any(e['kind'] == 'EQUITY_HALT' for e in store.events()))
                self.assertFalse(eng.limits._allow_ro_snap_write_abort)
            finally:
                world.close()

    def test_adv11_redteam_r1_open_slot_temp_shadow_cross_conn_aba_and_covered_ulp(self):
        """红队 R1 闭环回归：P1-RT1(get_open_slot+main.meta)、P1-RT2(read_snapshot 跨连接 ABA 禁污缓存)、P2-RT3(covered 按 rowid 归并防 1 ULP 偏差)。"""
        # RT1: TEMP TABLE meta 遮蔽与 DROP TRIGGER meta_update 下，get_open_slot 与 meta_readonly 均严格读 main.meta，绝不误读 temp.meta 或陈旧缓存
        with _p2_env('1', '1', '1'), Store(':memory:') as store:
            slot_real = {'owner_pair_id': 'pair-real', 'reserved_usd': '50'}
            store.set_open_slot(slot_real)
            self.assertEqual(store.get_open_slot(), slot_real)
            self.assertEqual(store.meta_readonly('open_slot'), slot_real)
            # 注入 TEMP TABLE meta 伪造空 open_slot：get_open_slot 在事务外/快照内/写事务内均严格读 main.meta
            store.db.execute("CREATE TEMP TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            store.db.execute("INSERT INTO temp.meta VALUES ('open_slot', 'null')")
            self.assertEqual(store.get_open_slot(), slot_real)
            with store.read_snapshot():
                self.assertEqual(store.get_open_slot(), slot_real)
                self.assertEqual(store.meta_readonly('open_slot'), slot_real)
            with store.transaction():
                self.assertEqual(store.get_open_slot(), slot_real)
            store.db.execute("DROP TABLE temp.meta")
            # 删除 meta_update 触发器并原地改写 main.meta（rev 不动），get_open_slot 与事务外/快照内/事务内 meta_readonly 均须立即看到新值而非陈旧 _ro_frozen_cache
            store.db.execute("DROP TRIGGER meta_update")
            slot_new = {'owner_pair_id': 'pair-new', 'reserved_usd': '88'}
            store.db.execute("UPDATE main.meta SET value=? WHERE key='open_slot'", (json.dumps(slot_new),))
            self.assertEqual(store.get_open_slot(), slot_new)
            self.assertEqual(store.meta_readonly('open_slot'), slot_new)
            with store.read_snapshot():
                self.assertEqual(store.get_open_slot(), slot_new)
                self.assertEqual(store.meta_readonly('open_slot'), slot_new)
            # 触发 _observe_orders_revs_locked 重基线后，_ro_frozen_cache 也必须已同步清空，绝不回吐旧冻结值
            _ = store.orders_full_version()
            self.assertEqual(store.meta_readonly('open_slot'), slot_new)
            with store.transaction():
                self.assertEqual(store.meta_readonly('open_slot'), slot_new)

        # RT2: 跨连接写库且同 rev ABA 场景下，read_snapshot 内 store.meta / meta_readonly 必须读到新值且绝不反向污染 _ro_cache
        with _p2_env('1', '1', '1'), TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'rt2_aba.db'
            with Store(db_path) as s1, Store(db_path) as s2:
                s1.set_meta('k_rt2', {'v': 'old'})
                # 预热 s1 的 _ro_cache 与 _ro_frozen_cache（rev=1）
                self.assertEqual(s1.meta_readonly('k_rt2')['v'], 'old')
                # s2 跨连接写库并模拟同 rev=1 的 ABA 重置（data_version 推进，rev 仍为 1）
                with s2.lock:
                    s2.db.execute('BEGIN IMMEDIATE')
                    s2.db.execute("UPDATE main.meta SET value=? WHERE key='k_rt2'", (json.dumps({'v': 'fresh_from_s2'}),))
                    s2.db.execute("UPDATE main.meta_revision SET rev=1 WHERE key='k_rt2'")
                    s2.db.execute('COMMIT')
                    s2._accounted_total_changes = s2.db.total_changes
                with s1.read_snapshot():
                    # 先触发 header 缓存（此时 hdr[3] != s1._last_data_version）
                    _ = s1.orders_full_version()
                    self.assertEqual(s1.meta('k_rt2'), {'v': 'fresh_from_s2'})
                    self.assertEqual(s1.meta_readonly('k_rt2')['v'], 'fresh_from_s2')

        # RT3: ROUND_CEILING(prec=50) 下同一 (pair_id, leg) 含 3 笔开仓单与 1e-400 极小量，covered 按 rowid 归并与全量参考 0 ULP 偏差
        _reset_all_caches()
        with _p2_env('1', '1', '1'), Store(':memory:') as store:
            snap = _empty_snap()
            lim = HardLimits(store, lambda: snap, clock=lambda: NOW)
            store.pair(_maker_pair('p-ulp', qty='1e45', upper='1'))
            # rowid 顺序：o0=1e-400 (将被覆写为 0.5e-400), o1=1e45, o2=1e-400
            # ROUND_CEILING(prec=50):
            #   顺序 (0.5e-400 + 1e45) + 1e-400 = (1e45 + 1e-4) + 1e-400 = 1e45 + 2e-4
            #   乱序追加 (1e45 + 1e-400) + 0.5e-400 = 1e45 + 2e-4；而若 o0=1e45(覆写为 1e45-1), o1=1e-400, o2=1e-400：
            #   顺序 (o0 + 1e-400) + 1e-400 会连续向上进位 2 ULP；若把 o0 追到末尾则 (1e-400+1e-400)+o0 仅进位 1 ULP！
            o0 = _sample_order('ulp-0', state='INTENT', filled='0', pair_id='p-ulp',
                               sym='BINANCE_FUTURE_BTC_USDT', extra={'leg': 0, 'quantity': '2e45', 'price': '1'})
            o1 = _sample_order('ulp-1', state='TERMINAL', filled='0', pair_id='p-ulp',
                               sym='BINANCE_FUTURE_BTC_USDT', extra={'leg': 0, 'quantity': '1e-400', 'price': '1'})
            o2 = _sample_order('ulp-2', state='TERMINAL', filled='0', pair_id='p-ulp',
                               sym='BINANCE_FUTURE_BTC_USDT', extra={'leg': 0, 'quantity': '1e-400', 'price': '1'})
            store.save_orders([o0, o1, o2], 'INTENT')
            # 预热 S3B 索引
            _ = lim._exposure(snap, None)
            # 覆写 ulp-0（rowid 最早的 1e45 量级单）为 1e45，验证与 0 态基准及 1/20 影子全量自检 100% 比特级一致（0 ULP 偏差、0 熔断）
            ov_map = {'ulp-0': dict(o0, quantity='1e45')}
            with lim.override_intents('p-ulp', ov_map):
                # 跑满 25 次强制触发 1/20 影子全量比对
                vals_p2 = [lim._exposure(snap, None) for _ in range(25)]
            self.assertFalse(limits_mod._S3B_PROCESS_DISABLED)
            self.assertFalse(any(e['kind'] == 'EXPOSURE_DELTA_SHADOW_MISMATCH' for e in store.events()))
            with _p2_env('0', '0', '0', extra={'CROSSEX_FAST_EXPOSURE_DELTA': '0', 'CROSSEX_FAST_EXPOSURE_ROWS': '0'}):
                lim_ref = HardLimits(store, lambda: snap, clock=lambda: NOW)
                with lim_ref.override_intents('p-ulp', ov_map):
                    val_ref = lim_ref._exposure(snap, None)
            self.assertEqual(vals_p2[0], val_ref)


if __name__ == '__main__':
    unittest.main()
