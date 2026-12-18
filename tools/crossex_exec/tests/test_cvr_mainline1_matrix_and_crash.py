"""主线① 7 开关 2^7=128 全组合等价矩阵、深度对抗测试（跨连接/触发器/重复键/1e-400/乱序负持仓）与 kill -9 断电恢复测试。"""
import copy
import itertools
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from round15_simulator import ProgramWorld
from tools.crossex_exec import limits as limits_mod
from tools.crossex_exec import ownership as ownership_mod
from tools.crossex_exec._parse import reset_fast_path_stats
from tools.crossex_exec.external import checked_identity, digest
from tools.crossex_exec.ownership import (
    ExternalUnverifiable,
    ProgramOwnership,
    program_contracts,
    retain_crash_claims,
)
from tools.crossex_exec.storage import Store
from tools.crossex_exec import cash_identity as cash_identity_mod


MAINLINE1_FLAGS = (
    'CROSSEX_FAST_TXN_META_READONLY',
    'CROSSEX_FAST_INCOME_READONLY',
    'CROSSEX_FAST_EXPOSURE_ROWS',
    'CROSSEX_FAST_EXPOSURE_DELTA',
    'CROSSEX_FAST_JOURNAL_FP',
    'CROSSEX_FAST_OWNERSHIP_DELTA',
    'CROSSEX_FAST_PAIR_READ_CTX',
)


def _inst_pair():
    inst_buy = {
        'route': 'crossex',
        'symbol': 'BINANCE_FUTURE_BTC_USDT',
        'market': {'exchange': 'binance', 'market_type': 'future', 'raw_symbol': 'BTCUSDT'},
        'spec': {'quote': 'USDT', 'contract_size': '1', 'step': '0.001', 'tick': '0.1'},
    }
    inst_sell = {
        'route': 'bitget',
        'symbol': 'BTCUSDT',
        'market': {'exchange': 'bitget', 'market_type': 'swap', 'raw_symbol': 'BTCUSDT'},
        'spec': {'quote': 'USDT', 'contract_size': '1', 'step': '0.001', 'tick': '0.1'},
    }
    return inst_buy, inst_sell


def _make_pair_and_intents(now, pair_id='pair-m1', qty='0.05', buy_price='100', sell_price='101'):
    inst_buy, inst_sell = _inst_pair()
    pair = {
        'id': pair_id,
        'base': 'BTC',
        'state': 'OPENING',
        'instruments': [inst_buy, inst_sell],
        'last_books': [
            {'bids': [['99.9', '10']], 'asks': [['100.0', '10']], 'received_at': now},
            {'bids': [['101.0', '10']], 'asks': [['101.1', '10']], 'received_at': now},
        ],
        'config_at_open': {'values': {'order_usd_max': 20, 'max_total_open_usd': 100}},
        'remaining': ['0', '0'],
    }
    intents = [
        {
            'cid': f'{pair_id}-leg0',
            'pair_id': pair_id,
            'leg': 0,
            'role': 'open',
            'reduce_only': False,
            'instrument': inst_buy,
            'side': 'buy',
            'position_side': 'long',
            'quantity': qty,
            'price': buy_price,
            'time_in_force': 'IOC',
        },
        {
            'cid': f'{pair_id}-leg1',
            'pair_id': pair_id,
            'leg': 1,
            'role': 'open',
            'reduce_only': False,
            'instrument': inst_sell,
            'side': 'sell',
            'position_side': 'short',
            'quantity': qty,
            'price': sell_price,
            'time_in_force': 'IOC',
        },
    ]
    return pair, intents


def _eval_case(fn):
    try:
        val = fn()
        return ('OK', val)
    except Exception as exc:
        return ('ERR', type(exc).__name__, str(exc))


def _clear_process_caches():
    ownership_mod._ORDER_CONTRACTS_DELTA_CACHE.clear()
    ownership_mod._ORDER_CROSSEX_IDS_DELTA_CACHE.clear()
    ownership_mod._ORDER_CONTRACTS_CACHE.clear()
    ownership_mod._ORDER_CROSSEX_IDS_CACHE.clear()
    ownership_mod._JOURNAL_POS_CACHE.clear()
    ownership_mod._SPLIT_VERIFIED_CACHE.clear()
    limits_mod._S3B_PROCESS_DISABLED = False


class TestMainline1MatrixAndAdversarial(unittest.TestCase):
    def setUp(self):
        reset_fast_path_stats()
        _clear_process_caches()

    def tearDown(self):
        reset_fast_path_stats()
        _clear_process_caches()

    def test_mainline1_full_128_combination_equivalence_matrix(self):
        """遍历主线① 7 开关 2^7=128 全部组合，断言合法开仓/拒单/override/写事务/SAVEPOINT/外仓重叠与全 '0' 基线 100% 等价。"""
        with TemporaryDirectory() as tmp:
            # 用单一持久夹具循环测试 128 组合（每次独立重置派生缓存与事务回滚保持起始态完全一致）
            world = ProgramWorld(path=Path(tmp) / 'matrix.db')
            try:
                eng = world.engine
                now = eng.clock()
                pair, intents = _make_pair_and_intents(now, pair_id='pair-mat', qty='0.05', buy_price='100', sell_price='101')
                world.store.pair(pair)
                world.store.save_orders([dict(i, state='INTENT', filled='0') for i in intents], 'INTENT')
                # 预热 orders 只读缓存
                world.store.iter_orders_readonly(exclude_states=('SHADOW', 'UNSENT'))

                def run_probe_vector():
                    _clear_process_caches()
                    eng.limits._exposure_delta_index = None
                    # 1) 正常双腿检查
                    def _normal():
                        with eng._pair_read_context():
                            eng.check_order(intents[0])
                            eng.check_order(intents[1])
                        return True
                    r1 = _eval_case(_normal)

                    # 2) 单腿超限拒单
                    def _over_leg():
                        bad = dict(intents[1], price='500', quantity='1')
                        with eng._pair_read_context():
                            eng.check_order(bad)
                        return True
                    r2 = _eval_case(_over_leg)

                    # 3) 卖腿盘口高于限价触发 taker_price_override 拒单
                    def _override():
                        ov_books = [
                            pair['last_books'][0],
                            {'bids': [['500.0', '10']], 'asks': [['500.1', '10']], 'received_at': now},
                        ]
                        with eng._pair_read_context():
                            eng.limits.check_order(intents[1], books=ov_books)
                        return True
                    r3 = _eval_case(_override)

                    # 4) 写事务先写 pairs 再读 check_order + SAVEPOINT 回滚零污染
                    def _txn_savepoint():
                        with world.store.transaction():
                            world.store.db.execute('SAVEPOINT sp_mat')
                            p2 = dict(pair, open_book_skew_ms=2.5)
                            world.store.pair(p2)
                            with eng._pair_read_context():
                                eng.check_order(intents[0])
                                eng.check_order(intents[1])
                            world.store.db.execute('ROLLBACK TO sp_mat')
                            world.store.db.execute('RELEASE sp_mat')
                        return True
                    r4 = _eval_case(_txn_savepoint)

                    # 5) 敞口精确数值 + ownership 快照
                    snap = eng.account_cache.read_readonly()
                    exp_val = str(eng.limits.exposure(snap, intents[0]))
                    jpos = {k: str(v) for k, v in ownership_mod.journal_positions(world.store).items()}
                    oc = sorted(ownership_mod._orders_contracts_snapshot(world.store))
                    oo, oids = ownership_mod._orders_crossex_identities_snapshot(world.store)
                    return (r1, r2, r3, r4, exp_val, jpos, oc, sorted(oo), sorted(oids.keys()))

                # 先计算全 '0' 基线向量
                baseline_env = {k: '0' for k in MAINLINE1_FLAGS}
                with patch.dict(os.environ, baseline_env):
                    baseline = run_probe_vector()
                self.assertEqual(baseline[0], ('OK', True))
                self.assertEqual(baseline[1], ('ERR', 'ValueError', 'leg_notional_limit'))
                self.assertEqual(baseline[2], ('ERR', 'ValueError', 'leg_notional_limit'))
                self.assertEqual(baseline[3], ('OK', True))

                # 遍历全部 2^7 = 128 组合
                for bits in itertools.product(('0', '1'), repeat=len(MAINLINE1_FLAGS)):
                    env = dict(zip(MAINLINE1_FLAGS, bits))
                    with patch.dict(os.environ, env):
                        got = run_probe_vector()
                    self.assertEqual(got, baseline, f'Mismatch for flags={env}')

                # 额外验证 CROSSEX_SEND_LATENCY_TRIM='0' + S1..S6 全 '1' 仍严格等价
                trim0_env = {k: '1' for k in MAINLINE1_FLAGS}
                trim0_env['CROSSEX_SEND_LATENCY_TRIM'] = '0'
                with patch.dict(os.environ, trim0_env):
                    got_trim0 = run_probe_vector()
                self.assertEqual(got_trim0, baseline)
            finally:
                world.close()

    def test_adversarial_cross_conn_triggers_dup_keys_and_tiny_float(self):
        """对抗测试：跨连接 data_version 撕裂、DROP/TEMP TRIGGER、duplicate_json_key、1e-400、重复 state 键。"""
        all_on = {k: '1' for k in MAINLINE1_FLAGS}
        all_off = {k: '0' for k in MAINLINE1_FLAGS}
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'adv.db'
            world = ProgramWorld(path=db_path)
            try:
                eng = world.engine
                now = eng.clock()
                pair, intents = _make_pair_and_intents(now, pair_id='pair-adv', qty='0.05', buy_price='100', sell_price='101')
                world.store.pair(pair)
                world.store.save_orders([dict(i, state='INTENT', filled='0') for i in intents], 'INTENT')
                world.store.iter_orders_readonly(exclude_states=('SHADOW', 'UNSENT'))

                # 1) 跨连接写 meta('external_income') 制造 data_version 撕裂 -> 全开必须立刻感知并拒单
                with patch.dict(os.environ, all_on):
                    with eng._pair_read_context():
                        eng.check_order(intents[0])
                    orig_income_raw = world.store.db.execute(
                        "SELECT value FROM meta WHERE key='external_income'"
                    ).fetchone()[0]
                    ext_conn = sqlite3.connect(str(db_path))
                    try:
                        ext_conn.execute(
                            "UPDATE meta SET value=? WHERE key='external_income'",
                            (json.dumps({'verified': False}),),
                        )
                        ext_conn.commit()
                    finally:
                        ext_conn.close()
                    with self.assertRaises(ValueError):
                        with eng._pair_read_context():
                            eng.check_order(intents[0])
                    # 恢复原值
                    ext_conn2 = sqlite3.connect(str(db_path))
                    try:
                        ext_conn2.execute(
                            "UPDATE meta SET value=? WHERE key='external_income'",
                            (orig_income_raw,),
                        )
                        ext_conn2.commit()
                    finally:
                        ext_conn2.close()
                    with eng._pair_read_context():
                        eng.check_order(intents[0])

                # 2) duplicate_json_key 与重复 state 键注入订单表 -> 全开与全关同等严格拒单
                inst_buy, _ = _inst_pair()
                dup_state_json = (
                    '{"cid":"dup-st","pair_id":"p-x","leg":0,"role":"open","reduce_only":false,'
                    '"instrument":' + json.dumps(inst_buy) + ','
                    '"side":"buy","position_side":"long","quantity":"0.01","price":"100","filled":"0",'
                    '"state":"SENT","state":"UNSENT"}'
                )
                world.store.db.execute("INSERT INTO orders(cid, value) VALUES (?, ?)", ('dup-st', dup_state_json))
                world.store.db.commit()
                snap = eng.account_cache.read_readonly()
                with patch.dict(os.environ, all_off):
                    res_off = _eval_case(lambda: eng.limits.exposure(snap, intents[0]))
                with patch.dict(os.environ, all_on):
                    res_on = _eval_case(lambda: eng.limits.exposure(snap, intents[0]))
                self.assertEqual(res_off[0], 'ERR')
                self.assertEqual(res_on, res_off)
                world.store.db.execute("DELETE FROM orders WHERE cid='dup-st'")
                world.store.db.commit()

                # 3) 极小正数 '1e-400' 价格/数量注入 -> 全开与全关等价（绝不静默归零或崩溃差异）
                tiny_order = dict(intents[0], cid='tiny-1e400', price='1e-400', quantity='0.01', state='SENT', filled='0')
                world.store.save_order(tiny_order)
                with patch.dict(os.environ, all_off):
                    t_off = _eval_case(lambda: str(eng.limits.exposure(snap, intents[0])))
                with patch.dict(os.environ, all_on):
                    t_on = _eval_case(lambda: str(eng.limits.exposure(snap, intents[0])))
                self.assertEqual(t_on, t_off)
                world.store.db.execute("DELETE FROM orders WHERE cid='tiny-1e400'")
                world.store.db.commit()

                # 4) 运行期 CREATE TEMP TRIGGER 篡改 -> S1/S3/S3B/S6 自动 fail-closed 回落且行为不变
                world.store.db.execute(
                    "CREATE TEMP TRIGGER evil_temp_trig AFTER INSERT ON main.meta BEGIN SELECT 1; END"
                )
                with patch.dict(os.environ, all_on):
                    self.assertIsNone(world.store.meta_revisions_probe(('external_income',)))
                    with eng._pair_read_context():
                        eng.check_order(intents[0])
                world.store.db.execute("DROP TRIGGER temp.evil_temp_trig")

                # 5) 乱序平仓负持仓（INTENT 拒 vs SENT 放）在全开/全关及边界组合下 100% 等价
                oob_close = {
                    'cid': 'oob-close-filled',
                    'pair_id': 'pair-oob',
                    'leg': 0,
                    'role': 'close',
                    'reduce_only': True,
                    'instrument': inst_buy,
                    'side': 'sell',
                    'position_side': 'long',
                    'quantity': '0.5',
                    'price': '100',
                    'filled': '0.5',
                    'state': 'TERMINAL',
                }
                oob_open_intent = {
                    'cid': 'oob-open-leg0',
                    'pair_id': 'pair-oob',
                    'leg': 0,
                    'role': 'open',
                    'reduce_only': False,
                    'instrument': inst_buy,
                    'side': 'buy',
                    'position_side': 'long',
                    'quantity': '0.5',
                    'price': '100',
                    'filled': '0',
                    'state': 'INTENT',
                }
                world.store.save_order(oob_close)
                world.store.save_order(oob_open_intent)
                # 开仓为 INTENT 时：journal_positions 必须拒（negative_local_position）
                with patch.dict(os.environ, all_off):
                    oob_int_off = _eval_case(lambda: ownership_mod.journal_positions(world.store))
                with patch.dict(os.environ, all_on):
                    oob_int_on = _eval_case(lambda: ownership_mod.journal_positions(world.store))
                self.assertEqual(oob_int_off, ('ERR', 'ValueError', 'negative_local_position'))
                self.assertEqual(oob_int_on, oob_int_off)

                # 开仓推进为 SENT 时（S4 必须推进 journal_fill_fp 绝不沿用旧缓存！）：journal_positions 必须放行
                world.store.save_order(dict(oob_open_intent, state='SENT'))
                with patch.dict(os.environ, all_off):
                    oob_sent_off = _eval_case(lambda: ownership_mod.journal_positions(world.store))
                with patch.dict(os.environ, all_on):
                    oob_sent_on = _eval_case(lambda: ownership_mod.journal_positions(world.store))
                self.assertEqual(oob_sent_off[0], 'OK')
                self.assertEqual(oob_sent_on, oob_sent_off)
            finally:
                world.close()

    def test_subprocess_kill9_wal_durability_and_retain_crash_claims(self):
        """子进程 WAL 落盘 INTENT 后硬杀（POSIX SIGKILL / kill -9），重启恢复并校验 retain_crash_claims 完好。"""
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'crash_wal.db'
            ready_file = Path(tmp) / 'ready.flag'
            worker_code = f"""
import os, time
for k in {MAINLINE1_FLAGS!r}:
    os.environ[k] = '1'
from tools.crossex_exec.storage import Store
store = Store({str(db_path)!r})
inst = {{
    'route': 'crossex',
    'symbol': 'BINANCE_FUTURE_SOL_USDT',
    'market': {{'exchange': 'binance', 'market_type': 'future', 'raw_symbol': 'SOLUSDT'}},
    'spec': {{'quote': 'USDT', 'contract_size': '1'}},
}}
store.save_order({{
    'cid': 'crash-intent-sol',
    'pair_id': 'pair-crash-1',
    'leg': 0,
    'role': 'open',
    'reduce_only': False,
    'instrument': inst,
    'side': 'buy',
    'position_side': 'long',
    'quantity': '1',
    'price': '150',
    'filled': '0',
    'state': 'INTENT',
    'created_at': 1000.0,
    'updated_at': 1000.0,
}})
with open({str(ready_file)!r}, 'w') as f:
    f.write('READY')
while True:
    time.sleep(0.5)
"""
            env = dict(os.environ)
            env['PYTHONPATH'] = str(Path(__file__).resolve().parents[3])
            proc = subprocess.Popen([sys.executable, '-c', worker_code], env=env)
            try:
                deadline = 10.0
                waited = 0.0
                while not ready_file.exists() and waited < deadline:
                    if proc.poll() is not None:
                        self.fail(f'worker exited prematurely with code {proc.returncode}')
                    import time
                    time.sleep(0.05)
                    waited += 0.05
                self.assertTrue(ready_file.exists(), 'worker did not signal READY in time')
                # 硬杀（POSIX 上发真实 SIGKILL / kill -9）
                if hasattr(signal, 'SIGKILL'):
                    os.kill(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
                proc.wait(timeout=5.0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)

            # 重启恢复：在 S1..S6 全开下打开 WAL DB，校验 INTENT 完好落盘 + retain_crash_claims 保留认领与外仓禁令
            all_on = {k: '1' for k in MAINLINE1_FLAGS}
            with patch.dict(os.environ, all_on):
                store2 = Store(str(db_path))
                try:
                    row = store2.order('crash-intent-sol')
                    self.assertIsNotNone(row)
                    self.assertEqual(row['state'], 'INTENT')
                    retain_crash_claims(store2)
                    # 模拟恢复将未发送 INTENT 退回 UNSENT
                    row_unsent = dict(row, state='UNSENT')
                    store2.save_order(row_unsent)
                    # 即使已退回 UNSENT，program_crash_claims 与 program_contracts 仍必须牢牢认领该合约！
                    claims = store2.meta('program_crash_claims', [])
                    self.assertIn(['crossex', 'BINANCE_FUTURE_SOL_USDT'], claims)
                    self.assertIn(('crossex', 'BINANCE_FUTURE_SOL_USDT'), program_contracts(store2))
                    # 外仓重叠禁令必须拦截该合约
                    sol_ident = checked_identity(cash_identity_mod.program_contract_identity(row['instrument']))
                    store2.set_meta('external_contracts', {
                        digest(sol_ident): {'identity': sol_ident, 'forbidden': True, 'registered': True}
                    })
                    po = ProgramOwnership(store2)
                    with self.assertRaises(ExternalUnverifiable) as ctx:
                        po.split({'positions': {'crossex|BINANCE_FUTURE_SOL_USDT': '1'}, 'balances': []}, pnl=False)
                    self.assertEqual(str(ctx.exception), 'program_ownership')
                finally:
                    store2.close()


if __name__ == '__main__':
    unittest.main()
