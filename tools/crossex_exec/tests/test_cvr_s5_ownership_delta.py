"""S5 CROSSEX_FAST_OWNERSHIP_DELTA 开关等价性、增量语义、异常原子性与 Hook 回落单测。"""
import copy
import json
import unittest
from decimal import Decimal
from unittest.mock import patch

from crossex_exec import cash_identity as cash_identity_module
from crossex_exec import ownership as ownership_module
from crossex_exec._parse import (
    fast_ownership_delta_enabled,
    fast_path_stats_snapshot,
    reset_fast_path_stats,
)
from crossex_exec.background import SnapshotCache
from crossex_exec.external import checked_identity, digest
from crossex_exec.ownership import (
    ExternalUnverifiable,
    ProgramOwnership,
    _orders_contracts_snapshot,
    _orders_crossex_identities_snapshot,
    program_contracts,
)
from crossex_exec.storage import Store


def _order(cid, instrument, state='INTENT', filled='0', qty='1', side='buy', price='50000', pair_id='p-1'):
    return {
        'cid': cid,
        'pair_id': pair_id,
        'leg': 0,
        'role': 'open',
        'instrument': instrument,
        'side': side,
        'qty': qty,
        'price': price,
        'filled': filled,
        'state': state,
        'created_at': 1000.0,
        'updated_at': 1000.0,
    }


def _bitget_inst(symbol='BTCUSDT'):
    return {
        'route': 'bitget',
        'symbol': symbol,
        'market': {
            'exchange': 'bitget',
            'market_type': 'swap',
            'raw_symbol': symbol,
        },
        'spec': {'quote': 'USDT', 'contract_size': '1'},
    }


def _crossex_inst(symbol='BINANCE_FUTURE_BTC_USDT', exchange='binance', market_type='future', quote='USDT', raw_symbol='BTCUSDT'):
    return {
        'route': 'crossex',
        'symbol': symbol,
        'market': {
            'exchange': exchange,
            'market_type': market_type,
            'raw_symbol': raw_symbol,
        },
        'spec': {'quote': quote, 'contract_size': '1'},
    }


def _make_snapshot(positions=None, at=1000.0):
    return {
        'at': at,
        'positions': dict(positions or {}),
        'balances': [],
        'total_equity_usd': '1000',
        'free_usd': '1000',
    }


class TestS5OwnershipDelta(unittest.TestCase):
    def setUp(self):
        reset_fast_path_stats()

    def test_default_flag_off_and_optw_whitelist(self):
        with patch.dict('os.environ', {}, clear=False):
            import os
            os.environ.pop('CROSSEX_FAST_OWNERSHIP_DELTA', None)
            self.assertFalse(fast_ownership_delta_enabled())
        with patch.dict('os.environ', {'CROSSEX_FAST_OWNERSHIP_DELTA': '1'}):
            self.assertTrue(fast_ownership_delta_enabled())

    def test_switch_0_1_equivalence_and_incremental_intent_overlap(self):
        store = Store(':memory:')
        # 初始写入一笔已确认的 ETH 订单
        eth_inst = _crossex_inst('BINANCE_FUTURE_ETH_USDT', raw_symbol='ETHUSDT')
        btc_inst = _crossex_inst('BINANCE_FUTURE_BTC_USDT', raw_symbol='BTCUSDT')
        bg_inst = _bitget_inst('BTCUSDT')
        store.save_order(_order('o-eth-1', eth_inst, state='SENT', filled='0'))
        store.save_order(_order('o-bg-1', bg_inst, state='SENT', filled='0'))
        # 预热 _non_excluded_orders_cache
        store.iter_orders_readonly(exclude_states=('SHADOW', 'UNSENT'))

        with patch.dict('os.environ', {'CROSSEX_FAST_OWNERSHIP_DELTA': '0'}):
            base_c0 = _orders_contracts_snapshot(store)
            base_own0, base_ids0 = _orders_crossex_identities_snapshot(store)

        with patch.dict('os.environ', {'CROSSEX_FAST_OWNERSHIP_DELTA': '1'}):
            s5_c0 = _orders_contracts_snapshot(store)
            s5_own0, s5_ids0 = _orders_crossex_identities_snapshot(store)
            self.assertEqual(s5_c0, base_c0)
            self.assertEqual(s5_own0, base_own0)
            self.assertEqual(s5_ids0, base_ids0)

            # 第二次无变化调用命中 delta cache
            reset_fast_path_stats()
            self.assertEqual(_orders_contracts_snapshot(store), base_c0)
            self.assertEqual(_orders_crossex_identities_snapshot(store), (base_own0, base_ids0))
            stats = fast_path_stats_snapshot().get('s5_ownership_delta', {})
            self.assertGreaterEqual(stats.get('hit', 0), 2)

            # 写入新 BTC INTENT（O(1) 增量更新必须立即可见）
            reset_fast_path_stats()
            store.save_order(_order('o-btc-intent', btc_inst, state='INTENT', filled='0'))
            s5_c1 = _orders_contracts_snapshot(store)
            s5_own1, s5_ids1 = _orders_crossex_identities_snapshot(store)
            stats_after = fast_path_stats_snapshot().get('s5_ownership_delta', {})
            self.assertGreaterEqual(stats_after.get('hit', 0), 2)
            self.assertEqual(stats_after.get('rebuild', 0), 0)

        with patch.dict('os.environ', {'CROSSEX_FAST_OWNERSHIP_DELTA': '0'}):
            base_c1 = _orders_contracts_snapshot(store)
            base_own1, base_ids1 = _orders_crossex_identities_snapshot(store)
        self.assertEqual(s5_c1, base_c1)
        self.assertEqual(s5_own1, base_own1)
        self.assertEqual(s5_ids1, base_ids1)
        self.assertIn(('crossex', 'BINANCE_FUTURE_BTC_USDT'), s5_ids1)

        # 验证外仓重叠禁令对新 INTENT 立即生效：若已登记外仓记录与新 INTENT 合约重叠，split 必须立即抛出 ExternalUnverifiable('program_ownership')
        po = ProgramOwnership(store)
        btc_ext_ident = checked_identity(cash_identity_module.program_contract_identity(btc_inst))
        store.set_meta('external_contracts', {
            digest(btc_ext_ident): {
                'identity': btc_ext_ident,
                'forbidden': True,
                'registered': True,
            }
        })
        snap = _make_snapshot(positions={'crossex|BINANCE_FUTURE_BTC_USDT': '1'})
        with patch.dict('os.environ', {'CROSSEX_FAST_OWNERSHIP_DELTA': '0'}):
            with self.assertRaises(ExternalUnverifiable) as ctx0:
                po.split(snap, pnl=False)
        with patch.dict('os.environ', {'CROSSEX_FAST_OWNERSHIP_DELTA': '1'}):
            with self.assertRaises(ExternalUnverifiable) as ctx1:
                po.split(snap, pnl=False)
        self.assertEqual(str(ctx0.exception), 'program_ownership')
        self.assertEqual(str(ctx1.exception), 'program_ownership')
        store.close()

    def test_remove_to_unsent_and_last_wins_crossex_id_restoration(self):
        """同一 (route, symbol) 多单时，后单转 UNSENT 后必须精确恢复前单的 crossex_ids。"""
        store = Store(':memory:')
        inst1 = _crossex_inst('BINANCE_FUTURE_BTC_USDT', raw_symbol='BTCUSDT')
        inst2 = _crossex_inst('BINANCE_FUTURE_BTC_USDT', raw_symbol='BTCUSDT_ALT')
        store.save_order(_order('o-1', inst1, state='SENT', filled='0'))
        store.save_order(_order('o-2', inst2, state='INTENT', filled='0'))
        store.iter_orders_readonly(exclude_states=('SHADOW', 'UNSENT'))

        with patch.dict('os.environ', {'CROSSEX_FAST_OWNERSHIP_DELTA': '1'}):
            own_both, ids_both = _orders_crossex_identities_snapshot(store)
            self.assertIn(('crossex', 'BINANCE_FUTURE_BTC_USDT'), own_both)
            # o-2 转 UNSENT（移出非排除集合）
            store.save_order(_order('o-2', inst2, state='UNSENT', filled='0'))
            own_after_unsent, ids_after_unsent = _orders_crossex_identities_snapshot(store)
            c_after_unsent = _orders_contracts_snapshot(store)

        with patch.dict('os.environ', {'CROSSEX_FAST_OWNERSHIP_DELTA': '0'}):
            base_own, base_ids = _orders_crossex_identities_snapshot(store)
            base_c = _orders_contracts_snapshot(store)
        self.assertEqual(own_after_unsent, base_own)
        self.assertEqual(ids_after_unsent, base_ids)
        self.assertEqual(c_after_unsent, base_c)

        # 再将 o-1 也转为 UNSENT，合约应从 owned 和 crossex_ids 彻底移除
        with patch.dict('os.environ', {'CROSSEX_FAST_OWNERSHIP_DELTA': '1'}):
            store.save_order(_order('o-1', inst1, state='UNSENT', filled='0'))
            own_empty, ids_empty = _orders_crossex_identities_snapshot(store)
            c_empty = _orders_contracts_snapshot(store)
        self.assertEqual(own_empty, frozenset())
        self.assertEqual(ids_empty, {})
        self.assertEqual(c_empty, frozenset())
        store.close()

    def test_delta_overflow_triggers_safe_rebuild(self):
        """连续提交超过 16 次导致 recent_deltas 溢出时安全回落全量 rebuild 且结果一致。"""
        store = Store(':memory:')
        store.save_order(_order('o-init', _crossex_inst(), state='SENT', filled='0'))
        store.iter_orders_readonly(exclude_states=('SHADOW', 'UNSENT'))

        with patch.dict('os.environ', {'CROSSEX_FAST_OWNERSHIP_DELTA': '1'}):
            _orders_contracts_snapshot(store)
            _orders_crossex_identities_snapshot(store)
            reset_fast_path_stats()
            # 连续 20 次独立提交（超出 maxlen=16）
            for i in range(20):
                sym = f'BINANCE_FUTURE_SYM{i}_USDT'
                store.save_order(_order(f'o-ovf-{i}', _crossex_inst(sym, raw_symbol=f'SYM{i}USDT'), state='INTENT', filled='0'))
            s5_c = _orders_contracts_snapshot(store)
            s5_own, s5_ids = _orders_crossex_identities_snapshot(store)
            stats = fast_path_stats_snapshot().get('s5_ownership_delta', {})
            self.assertGreaterEqual(stats.get('rebuild', 0), 2)

        with patch.dict('os.environ', {'CROSSEX_FAST_OWNERSHIP_DELTA': '0'}):
            base_c = _orders_contracts_snapshot(store)
            base_own, base_ids = _orders_crossex_identities_snapshot(store)
        self.assertEqual(s5_c, base_c)
        self.assertEqual(s5_own, base_own)
        self.assertEqual(s5_ids, base_ids)
        store.close()

    def test_exception_atomicity_on_bad_crossex_identity(self):
        """无效 raw_symbol 导致 program_contract_identity 抛异常时，不损坏既有 delta 状态。"""
        store = Store(':memory:')
        good_inst = _crossex_inst('BINANCE_FUTURE_ETH_USDT', raw_symbol='ETHUSDT')
        bad_inst = _crossex_inst('BINANCE_FUTURE_BAD_USDT', raw_symbol='BAD:COLON')
        store.save_order(_order('o-good', good_inst, state='SENT', filled='0'))
        store.iter_orders_readonly(exclude_states=('SHADOW', 'UNSENT'))

        with patch.dict('os.environ', {'CROSSEX_FAST_OWNERSHIP_DELTA': '1'}):
            own0, ids0 = _orders_crossex_identities_snapshot(store)
            store.save_order(_order('o-bad', bad_inst, state='INTENT', filled='0'))
            with self.assertRaises(ValueError):
                _orders_crossex_identities_snapshot(store)
            # 退回 UNSENT 后状态仍可无缝恢复，且与基线完全一致
            store.save_order(_order('o-bad', bad_inst, state='UNSENT', filled='0'))
            own1, ids1 = _orders_crossex_identities_snapshot(store)
            self.assertEqual(own1, own0)
            self.assertEqual(ids1, ids0)
        store.close()

    def test_transaction_rollback_does_not_poison_delta_cache(self):
        """写事务中修改订单后回滚（及 SAVEPOINT 回滚）不污染全局 delta 缓存。"""
        store = Store(':memory:')
        eth_inst = _crossex_inst('BINANCE_FUTURE_ETH_USDT', raw_symbol='ETHUSDT')
        sol_inst = _crossex_inst('BINANCE_FUTURE_SOL_USDT', raw_symbol='SOLUSDT')
        store.save_order(_order('o-eth', eth_inst, state='SENT', filled='0'))
        store.iter_orders_readonly(exclude_states=('SHADOW', 'UNSENT'))

        with patch.dict('os.environ', {'CROSSEX_FAST_OWNERSHIP_DELTA': '1'}):
            own0, ids0 = _orders_crossex_identities_snapshot(store)
            c0 = _orders_contracts_snapshot(store)
            try:
                with store.transaction():
                    store.save_order(_order('o-sol', sol_inst, state='INTENT', filled='0'))
                    own_in_tx, ids_in_tx = _orders_crossex_identities_snapshot(store)
                    self.assertIn(('crossex', 'BINANCE_FUTURE_SOL_USDT'), own_in_tx)
                    self.assertIn(('crossex', 'BINANCE_FUTURE_SOL_USDT'), ids_in_tx)
                    raise RuntimeError('abort_txn')
            except RuntimeError:
                pass
            own_after, ids_after = _orders_crossex_identities_snapshot(store)
            c_after = _orders_contracts_snapshot(store)
            self.assertEqual(own_after, own0)
            self.assertEqual(ids_after, ids0)
            self.assertEqual(c_after, c0)
        store.close()

    def test_hook_fallbacks(self):
        """hook route_symbol / program_contract_identity / orders_delta_since / iter_orders 均安全回落。"""
        store = Store(':memory:')
        eth_inst = _crossex_inst('BINANCE_FUTURE_ETH_USDT', raw_symbol='ETHUSDT')
        store.save_order(_order('o-eth', eth_inst, state='SENT', filled='0'))
        store.iter_orders_readonly(exclude_states=('SHADOW', 'UNSENT'))

        with patch.dict('os.environ', {'CROSSEX_FAST_OWNERSHIP_DELTA': '1'}):
            # 1) hook orders_delta_since
            reset_fast_path_stats()
            orig_ods = store.orders_delta_since
            store.orders_delta_since = lambda *a, **kw: orig_ods(*a, **kw)
            try:
                c = _orders_contracts_snapshot(store)
                own, ids = _orders_crossex_identities_snapshot(store)
                self.assertIn(('crossex', 'BINANCE_FUTURE_ETH_USDT'), c)
                self.assertIn(('crossex', 'BINANCE_FUTURE_ETH_USDT'), ids)
                self.assertGreaterEqual(fast_path_stats_snapshot().get('s5_ownership_delta', {}).get('fallback.hooked', 0), 2)
            finally:
                del store.orders_delta_since

            # 2) hook route_symbol
            reset_fast_path_stats()
            orig_rs = ownership_module.route_symbol
            called = []
            def _wrapped_rs(inst):
                called.append(inst['symbol'])
                return orig_rs(inst)
            with patch.object(ownership_module, 'route_symbol', _wrapped_rs):
                c = _orders_contracts_snapshot(store)
                self.assertTrue(called)
                self.assertIn(('crossex', 'BINANCE_FUTURE_ETH_USDT'), c)
                self.assertGreaterEqual(fast_path_stats_snapshot().get('s5_ownership_delta', {}).get('fallback.hooked', 0), 1)

            # 3) hook program_contract_identity
            reset_fast_path_stats()
            orig_pci = cash_identity_module.program_contract_identity
            pci_called = []
            def _wrapped_pci(inst):
                pci_called.append(inst['symbol'])
                return orig_pci(inst)
            with patch.object(cash_identity_module, 'program_contract_identity', _wrapped_pci):
                own, ids = _orders_crossex_identities_snapshot(store)
                self.assertTrue(pci_called)
                self.assertIn(('crossex', 'BINANCE_FUTURE_ETH_USDT'), ids)
                self.assertGreaterEqual(fast_path_stats_snapshot().get('s5_ownership_delta', {}).get('fallback.hooked', 0), 1)

            # 4) hook iter_orders
            reset_fast_path_stats()
            orig_io = store.iter_orders
            io_called = []
            def _wrapped_io(*a, **kw):
                io_called.append(True)
                return orig_io(*a, **kw)
            store.iter_orders = _wrapped_io
            try:
                c = _orders_contracts_snapshot(store)
                self.assertTrue(io_called)
                self.assertIn(('crossex', 'BINANCE_FUTURE_ETH_USDT'), c)
                self.assertGreaterEqual(fast_path_stats_snapshot().get('s5_ownership_delta', {}).get('fallback.hooked', 0), 1)
            finally:
                del store.iter_orders
        store.close()

    def test_program_ownership_split_preserves_pointer_binding_and_full_key(self):
        """ProgramOwnership.split 缓存保持 latest_published 指针绑定 + (orders_full_version, pairs_ver, claims_rev, records_rev)。"""
        store = Store(':memory:')
        now = [1000.0]
        cache = SnapshotCache(clock=lambda: now[0], store=store)
        snap = _make_snapshot(positions=[], at=1000.0)
        cache.publish(snap, at=1000.0)
        published_ro = cache.read_readonly()
        cloned_snap = copy.deepcopy(dict(published_ro))

        po = ProgramOwnership(store)
        with patch.dict('os.environ', {'CROSSEX_FAST_OWNERSHIP_DELTA': '1', 'CROSSEX_SEND_LATENCY_TRIM': '1'}):
            res_ro = po.split(published_ro, pnl=False)
            res_clone = po.split(cloned_snap, pnl=False)
            self.assertEqual(res_ro, res_clone)
            # 写入外仓记录与 program_crash_claims 后，split 缓存必须因 claims_rev/records_rev 失效并立刻拦截重叠
            btc_ext_ident = checked_identity(
                cash_identity_module.program_contract_identity(_crossex_inst('BINANCE_FUTURE_BTC_USDT', raw_symbol='BTCUSDT'))
            )
            store.set_meta('external_contracts', {
                digest(btc_ext_ident): {
                    'identity': btc_ext_ident,
                    'forbidden': True,
                    'registered': True,
                }
            })
            store.set_meta('program_crash_claims', [['crossex', 'BINANCE_FUTURE_BTC_USDT']])
            self.assertIn(('crossex', 'BINANCE_FUTURE_BTC_USDT'), program_contracts(store))
            snap_with_btc = _make_snapshot(positions={'crossex|BINANCE_FUTURE_BTC_USDT': '1'}, at=1001.0)
            now[0] = 1001.0
            cache.publish(snap_with_btc, at=1001.0)
            pub_btc = cache.read_readonly()
            with self.assertRaises(ExternalUnverifiable) as ctx:
                po.split(pub_btc, pnl=False)
            self.assertEqual(str(ctx.exception), 'program_ownership')
        store.close()


if __name__ == '__main__':
    unittest.main()
