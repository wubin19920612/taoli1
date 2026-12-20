"""按持久化订单和活跃双腿预留认领原生合约。"""
import logging
from operator import itemgetter
import os
import sys
from collections import OrderedDict
from contextlib import nullcontext
from decimal import ROUND_FLOOR
from weakref import WeakKeyDictionary
from tools.fill_sim.core import dec
from . import background as background_module
from . import cash_identity as cash_identity_module
from ._parse import (
    decimal_context_key,
    fast_clean_txn_probes_enabled,
    fast_journal_fp_enabled,
    fast_orders_aux_delta_enabled,
    fast_ownership_delta_enabled,
    method_unhooked,
    record_fast_path,
    risk_decimal_context,
    send_latency_trim_enabled,
    stage1_perf_fast_path_enabled,
    stage15_perf_fast_path_enabled,
    stage3c_perf_fast_path_enabled,
)
from .external import ExternalRegistry, ExternalUnverifiable, _ORIG_EXT_RECORDS, route_symbol
from .accounts import remote_positions
from .position_values import position_identity
from .storage import (
    Store,
    _ORIG_STORE_ACTIVE_PAIRS_RO,
    _ORIG_STORE_CACHED_META,
    _ORIG_STORE_CACHED_NON_EXCLUDED_ORDERS,
    _ORIG_STORE_ITER_ORDERS,
    _ORIG_STORE_ITER_ORDERS_IMPL,
    _ORIG_STORE_ITER_ORDERS_READONLY,
    _ORIG_STORE_ITER_PAIRS,
    _ORIG_STORE_JOURNAL_FILL_FP,
    _ORIG_STORE_META,
    _ORIG_STORE_META_IF_CHANGED,
    _ORIG_STORE_META_READONLY,
    _ORIG_STORE_META_REVISION_ONLY,
    _ORIG_STORE_META_REVISIONS_PROBE,
    _ORIG_STORE_META_WITH_REVISION,
    _ORIG_STORE_ORDERS_DELTA_SINCE,
    _ORIG_STORE_ORDERS_FULL_VERSION,
    _ORIG_STORE_ORDERS_VERSION,
    _ORIG_STORE_PAGES,
    _ORIG_STORE_PAIRS,
    _ORIG_STORE_PAIRS_VERSION_FAST,
    _ORIG_STORE_READ_META_REVISION,
    _ORIG_STORE_SAVE_ORDER,
    _ORIG_STORE_TABLE_CACHE_VERSION_LOCKED,
    can_commit_orders_delta,
    orders_fast_guard_ok,
    readonly_non_excluded_orders,
)


MAKER_RESERVED_PHASES = frozenset(('RESERVED', 'POST_SENT', 'RESTING', 'CANCEL_PENDING', 'HEDGE_PENDING'))
MAKER_ACTIVE_PHASES = MAKER_RESERVED_PHASES | frozenset(('REDUCING', 'SETTLING', 'RECOVERY'))
_JOURNAL_POS_CACHE = WeakKeyDictionary()
_JOURNAL_POS_DELTA_CACHE = WeakKeyDictionary()
_S13_PROCESS_DISABLED = False
_S13_SHADOW_INTERVAL = 20
_S13_CALL_COUNT = 0


def _reset_s13_process_state():
    """重置进程级 S13 自降熔断锁与影子计数（仅用于单元测试隔离）。"""
    global _S13_PROCESS_DISABLED, _S13_CALL_COUNT
    _S13_PROCESS_DISABLED = False
    _S13_CALL_COUNT = 0
    _JOURNAL_POS_DELTA_CACHE.clear()
_ORDER_CONTRACTS_CACHE = WeakKeyDictionary()
_ORDER_CROSSEX_IDS_CACHE = WeakKeyDictionary()
_ORDER_CONTRACTS_DELTA_CACHE = WeakKeyDictionary()
_ORDER_CROSSEX_IDS_DELTA_CACHE = WeakKeyDictionary()
_RESERVED_CONTRACTS_CACHE = WeakKeyDictionary()
_PROGRAM_CONTRACTS_CACHE = WeakKeyDictionary()
_SPLIT_VERIFIED_CACHE = WeakKeyDictionary()

_ORIG_EXT_RECORDS_BUNDLE = ExternalRegistry._records_bundle
_ORIG_REMOTE_POSITIONS = remote_positions
_ORIG_POSITION_IDENTITY = position_identity
_ORIG_PROGRAM_CONTRACT_IDENTITY = cash_identity_module.program_contract_identity
_ORIG_ROUTE_SYMBOL = route_symbol


def _dual_orders_pairs_version(store):
    """阶段 3C P1-6：返回双表强绑定版本 (orders_full_version(), _table_cache_version_locked('pairs'))，任一 None 或被 hook 立即返回 None。"""
    if (not stage3c_perf_fast_path_enabled()
            or not isinstance(store, Store)
            or not method_unhooked(store, 'orders_full_version', _ORIG_STORE_ORDERS_FULL_VERSION)
            or not method_unhooked(store, '_table_cache_version_locked', _ORIG_STORE_TABLE_CACHE_VERSION_LOCKED)
            or not method_unhooked(store, 'iter_orders', _ORIG_STORE_ITER_ORDERS)
            or not method_unhooked(store, '_iter_orders_impl', _ORIG_STORE_ITER_ORDERS_IMPL)
            or not method_unhooked(store, 'iter_orders_readonly', _ORIG_STORE_ITER_ORDERS_READONLY)
            or not method_unhooked(store, '_cached_non_excluded_orders_snapshot', _ORIG_STORE_CACHED_NON_EXCLUDED_ORDERS)
            or not method_unhooked(store, '_pages', _ORIG_STORE_PAGES)
            or not method_unhooked(store, 'save_order', _ORIG_STORE_SAVE_ORDER)
            or not method_unhooked(store, 'orders_version', _ORIG_STORE_ORDERS_VERSION)
            or not method_unhooked(store, 'iter_pairs', _ORIG_STORE_ITER_PAIRS)):
        return None
    with store.lock:
        if getattr(store, '_read_snapshot_depth', 0) > 0:
            return None
        ord_ver = store.orders_full_version()
        if ord_ver is None:
            return None
        pairs_ver = store._table_cache_version_locked('pairs')
        if pairs_ver is None:
            return None
        return (ord_ver, pairs_ver)


def _od_put_by_rowid(od, cid, rowid, payload):
    existing = od.get(cid)
    if existing is not None:
        if existing[0] == rowid:
            od[cid] = (rowid, payload)
            return
        del od[cid]
    if not od or rowid > next(reversed(od.values()))[0]:
        od[cid] = (rowid, payload)
        return
    od[cid] = (rowid, payload)
    items = sorted(od.items(), key=lambda kv: kv[1][0])
    od.clear()
    od.update(items)


class _OrdersContractsDeltaState:
    __slots__ = ('ver', 'cache_gen', 'store_db', 'rs_refcount', 'cid_to_rs', 'frozen_owned')

    def __init__(self, ver, cache_gen, store_db, rs_refcount, cid_to_rs):
        self.ver = ver
        self.cache_gen = cache_gen
        self.store_db = store_db
        self.rs_refcount = rs_refcount
        self.cid_to_rs = cid_to_rs
        self.frozen_owned = frozenset(rs_refcount)

    @classmethod
    def build(cls, ver, cache_gen, store_db, rowid_raw_rows, snap):
        rs_refcount = {}
        cid_to_rs = {}
        for (cid, _rowid, _raw), order in zip(rowid_raw_rows, snap):
            rs = route_symbol(order['instrument'])
            cid_to_rs[cid] = rs
            rs_refcount[rs] = rs_refcount.get(rs, 0) + 1
        return cls(ver, cache_gen, store_db, rs_refcount, cid_to_rs)

    def apply_decoded(self, decoded_changes, new_ver, new_gen):
        keys_changed = False
        for cid, rs in decoded_changes:
            old_rs = self.cid_to_rs.get(cid)
            if rs is None:
                if old_rs is not None:
                    del self.cid_to_rs[cid]
                    cnt = self.rs_refcount[old_rs] - 1
                    if cnt <= 0:
                        del self.rs_refcount[old_rs]
                        keys_changed = True
                    else:
                        self.rs_refcount[old_rs] = cnt
                continue
            if old_rs == rs:
                continue
            if old_rs is not None:
                cnt = self.rs_refcount[old_rs] - 1
                if cnt <= 0:
                    del self.rs_refcount[old_rs]
                    keys_changed = True
                else:
                    self.rs_refcount[old_rs] = cnt
            self.cid_to_rs[cid] = rs
            prev_cnt = self.rs_refcount.get(rs, 0)
            self.rs_refcount[rs] = prev_cnt + 1
            if prev_cnt == 0:
                keys_changed = True
        if keys_changed:
            self.frozen_owned = frozenset(self.rs_refcount)
        self.ver = new_ver
        self.cache_gen = new_gen


class _OrdersCrossexIdsDeltaState:
    __slots__ = (
        'ver', 'cache_gen', 'store_db',
        'rs_refcount', 'cid_to_rs_ident', 'rs_to_cids',
        'frozen_owned', 'crossex_ids',
    )

    def __init__(self, ver, cache_gen, store_db, rs_refcount, cid_to_rs_ident, rs_to_cids, crossex_ids):
        self.ver = ver
        self.cache_gen = cache_gen
        self.store_db = store_db
        self.rs_refcount = rs_refcount
        self.cid_to_rs_ident = cid_to_rs_ident
        self.rs_to_cids = rs_to_cids
        self.frozen_owned = frozenset(rs_refcount)
        self.crossex_ids = crossex_ids

    @classmethod
    def build(cls, ver, cache_gen, store_db, rowid_raw_rows, snap):
        pci = cash_identity_module.program_contract_identity
        rs_refcount = {}
        cid_to_rs_ident = {}
        rs_to_cids = {}
        crossex_ids = {}
        seen_inst = {}
        for (cid, rowid, _raw), order in zip(rowid_raw_rows, snap):
            inst = order['instrument']
            rs = route_symbol(inst)
            ident = None
            if rs[0] == 'crossex':
                mkt = inst.get('market')
                spec = inst.get('spec')
                if isinstance(mkt, dict) and isinstance(spec, dict):
                    raw_sym = mkt.get('raw_symbol', '')
                    sym_v = inst.get('symbol')
                    ex_v = mkt.get('exchange')
                    mt_v = mkt.get('market_type')
                    q_v = spec.get('quote')
                    if (type(raw_sym) is str and type(sym_v) is str
                            and type(ex_v) is str and type(mt_v) is str and type(q_v) is str):
                        sig = (raw_sym, sym_v, ex_v, mt_v, q_v)
                        ident = seen_inst.get(sig)
                        if ident is None:
                            ident = pci(inst)
                            seen_inst[sig] = ident
                if ident is None:
                    ident = pci(inst)
                od = rs_to_cids.get(rs)
                if od is None:
                    od = OrderedDict()
                    rs_to_cids[rs] = od
                od[cid] = (rowid, ident)
                crossex_ids[rs] = ident
            cid_to_rs_ident[cid] = (rs, ident)
            rs_refcount[rs] = rs_refcount.get(rs, 0) + 1
        return cls(ver, cache_gen, store_db, rs_refcount, cid_to_rs_ident, rs_to_cids, crossex_ids)

    def apply_decoded(self, decoded_changes, new_ver, new_gen):
        keys_changed = False
        for cid, rowid, rs, ident in decoded_changes:
            prev = self.cid_to_rs_ident.get(cid)
            if rs is None:
                if prev is not None:
                    old_rs, _ = prev
                    del self.cid_to_rs_ident[cid]
                    cnt = self.rs_refcount[old_rs] - 1
                    if cnt <= 0:
                        del self.rs_refcount[old_rs]
                        keys_changed = True
                    else:
                        self.rs_refcount[old_rs] = cnt
                    if old_rs[0] == 'crossex':
                        od = self.rs_to_cids.get(old_rs)
                        if od is not None:
                            od.pop(cid, None)
                            if not od:
                                del self.rs_to_cids[old_rs]
                                self.crossex_ids.pop(old_rs, None)
                            else:
                                self.crossex_ids[old_rs] = next(reversed(od.values()))[1]
                continue
            if prev is not None and prev[0] != rs:
                old_rs = prev[0]
                cnt = self.rs_refcount[old_rs] - 1
                if cnt <= 0:
                    del self.rs_refcount[old_rs]
                    keys_changed = True
                else:
                    self.rs_refcount[old_rs] = cnt
                if old_rs[0] == 'crossex':
                    od = self.rs_to_cids.get(old_rs)
                    if od is not None:
                        od.pop(cid, None)
                        if not od:
                            del self.rs_to_cids[old_rs]
                            self.crossex_ids.pop(old_rs, None)
                        else:
                            self.crossex_ids[old_rs] = next(reversed(od.values()))[1]
            if prev is None or prev[0] != rs:
                prev_cnt = self.rs_refcount.get(rs, 0)
                self.rs_refcount[rs] = prev_cnt + 1
                if prev_cnt == 0:
                    keys_changed = True
            self.cid_to_rs_ident[cid] = (rs, ident)
            if rs[0] == 'crossex':
                od = self.rs_to_cids.get(rs)
                if od is None:
                    od = OrderedDict()
                    self.rs_to_cids[rs] = od
                _od_put_by_rowid(od, cid, rowid, ident)
                self.crossex_ids[rs] = next(reversed(od.values()))[1]
        if keys_changed:
            self.frozen_owned = frozenset(self.rs_refcount)
        self.ver = new_ver
        self.cache_gen = new_gen


def _can_commit_ownership_delta(store, cur_ver, prev_state):
    return can_commit_orders_delta(
        store,
        cur_ver,
        prev_state.ver if prev_state is not None else None,
        allow_clean_prewrite=True,
    )


def _orders_contracts_snapshot(store):
    """按订单版本缓存订单派生的程序合约集合（TRIM=1 走 orders_full_version + R2/R4 守卫；不调用 program_contract_identity，兼容历史/关闭订单）。"""
    store_db = getattr(store, 'db', None)
    if fast_ownership_delta_enabled():
        if (orders_fast_guard_ok(store)
                and method_unhooked(store, 'orders_delta_since', _ORIG_STORE_ORDERS_DELTA_SINCE)
                and route_symbol is _ORIG_ROUTE_SYMBOL):
            with store.lock:
                try:
                    prev_state = _ORDER_CONTRACTS_DELTA_CACHE.get(store)
                except TypeError:
                    prev_state = None
                if prev_state is not None and prev_state.store_db is not store_db:
                    prev_state = None
                from_ver = prev_state.ver if prev_state is not None else None
                from_gen = prev_state.cache_gen if prev_state is not None else None
                cur_ver, cur_gen, deltas, rowid_raw_rows, snap = store.orders_delta_since(from_ver, from_gen)
                if cur_ver is not None:
                    can_commit = _can_commit_ownership_delta(store, cur_ver, prev_state)
                    if deltas is not None and prev_state is not None:
                        if not deltas:
                            record_fast_path('s5_ownership_delta', 'hit')
                            return prev_state.frozen_owned
                        if can_commit:
                            decoded = [
                                (cid, None if (rowid is None or frozen_row is None) else route_symbol(frozen_row['instrument']))
                                for cid, rowid, _raw, frozen_row in deltas
                            ]
                            prev_state.apply_decoded(decoded, cur_ver, cur_gen)
                            record_fast_path('s5_ownership_delta', 'hit')
                            return prev_state.frozen_owned
                        record_fast_path('s5_ownership_delta', 'fallback.write_txn_delta')
                    elif rowid_raw_rows is not None and snap is not None:
                        new_state = _OrdersContractsDeltaState.build(cur_ver, cur_gen, store_db, rowid_raw_rows, snap)
                        if can_commit:
                            try:
                                _ORDER_CONTRACTS_DELTA_CACHE[store] = new_state
                            except TypeError:
                                pass
                        record_fast_path('s5_ownership_delta', 'rebuild')
                        return new_state.frozen_owned
                else:
                    record_fast_path('s5_ownership_delta', 'fallback.cache_unavailable')
        else:
            record_fast_path('s5_ownership_delta', 'fallback.hooked')
    use_full = (
        send_latency_trim_enabled()
        and stage1_perf_fast_path_enabled()
        and orders_fast_guard_ok(store)
        and route_symbol is _ORIG_ROUTE_SYMBOL
    )
    if use_full:
        ver = store.orders_full_version()
        ver_key = ('full', ver) if ver is not None else None
    else:
        ro_ok = (not isinstance(store, Store)
                 or method_unhooked(store, 'iter_orders_readonly', _ORIG_STORE_ITER_ORDERS_READONLY))
        ver = (store.orders_version()
               if hasattr(store, 'orders_version')
               and method_unhooked(store, 'iter_orders', _ORIG_STORE_ITER_ORDERS)
               and ro_ok
               else None)
        ver_key = ('ord', ver) if ver is not None else None
    if ver_key is not None:
        try:
            cached = _ORDER_CONTRACTS_CACHE.get(store)
        except TypeError:
            cached = None
        if cached is not None and cached[0] == ver_key and cached[1] is store_db:
            return cached[2]
    frozen_owned = frozenset(
        route_symbol(order['instrument'])
        for order in readonly_non_excluded_orders(store)
    )
    if ver_key is not None:
        try:
            if use_full:
                with store.lock:
                    if (getattr(store, '_read_snapshot_depth', 0) == 0
                            and getattr(store, 'db', None) is store_db
                            and store.orders_full_version() == ver):
                        prev = _ORDER_CONTRACTS_CACHE.get(store)
                        should_store = True
                        if (prev is not None and prev[1] is store_db and prev[0][0] == 'full'
                                and prev[0][1][1:] == ver[1:] and prev[0][1][0] > ver[0]):
                            should_store = False
                        if should_store:
                            _ORDER_CONTRACTS_CACHE[store] = (ver_key, store_db, frozen_owned)
            elif getattr(store, 'db', None) is store_db and store.orders_version() == ver:
                _ORDER_CONTRACTS_CACHE[store] = (ver_key, store_db, frozen_owned)
        except TypeError:
            pass
    return frozen_owned


def _orders_crossex_identities_snapshot(store):
    """按订单版本缓存 crossex 订单合约身份（TRIM=1 走 orders_full_version + R2/R4 守卫），合并 ProgramOwnership.split 重复扫描。"""
    store_db = getattr(store, 'db', None)
    if fast_ownership_delta_enabled():
        if (orders_fast_guard_ok(store)
                and method_unhooked(store, 'orders_delta_since', _ORIG_STORE_ORDERS_DELTA_SINCE)
                and route_symbol is _ORIG_ROUTE_SYMBOL
                and cash_identity_module.program_contract_identity is _ORIG_PROGRAM_CONTRACT_IDENTITY):
            with store.lock:
                try:
                    prev_state = _ORDER_CROSSEX_IDS_DELTA_CACHE.get(store)
                except TypeError:
                    prev_state = None
                if prev_state is not None and prev_state.store_db is not store_db:
                    prev_state = None
                from_ver = prev_state.ver if prev_state is not None else None
                from_gen = prev_state.cache_gen if prev_state is not None else None
                cur_ver, cur_gen, deltas, rowid_raw_rows, snap = store.orders_delta_since(from_ver, from_gen)
                if cur_ver is not None:
                    can_commit = _can_commit_ownership_delta(store, cur_ver, prev_state)
                    if deltas is not None and prev_state is not None:
                        if not deltas:
                            record_fast_path('s5_ownership_delta', 'hit')
                            return prev_state.frozen_owned, dict(prev_state.crossex_ids)
                        if can_commit:
                            pci = cash_identity_module.program_contract_identity
                            decoded = []
                            for cid, rowid, _raw, frozen_row in deltas:
                                if rowid is None or frozen_row is None:
                                    decoded.append((cid, None, None, None))
                                else:
                                    inst = frozen_row['instrument']
                                    rs = route_symbol(inst)
                                    ident = pci(inst) if rs[0] == 'crossex' else None
                                    decoded.append((cid, rowid, rs, ident))
                            prev_state.apply_decoded(decoded, cur_ver, cur_gen)
                            record_fast_path('s5_ownership_delta', 'hit')
                            return prev_state.frozen_owned, dict(prev_state.crossex_ids)
                        record_fast_path('s5_ownership_delta', 'fallback.write_txn_delta')
                    elif rowid_raw_rows is not None and snap is not None:
                        new_state = _OrdersCrossexIdsDeltaState.build(cur_ver, cur_gen, store_db, rowid_raw_rows, snap)
                        if can_commit:
                            try:
                                _ORDER_CROSSEX_IDS_DELTA_CACHE[store] = new_state
                            except TypeError:
                                pass
                        record_fast_path('s5_ownership_delta', 'rebuild')
                        return new_state.frozen_owned, dict(new_state.crossex_ids)
                else:
                    record_fast_path('s5_ownership_delta', 'fallback.cache_unavailable')
        else:
            record_fast_path('s5_ownership_delta', 'fallback.hooked')
    use_full = (
        send_latency_trim_enabled()
        and stage1_perf_fast_path_enabled()
        and orders_fast_guard_ok(store)
        and route_symbol is _ORIG_ROUTE_SYMBOL
        and cash_identity_module.program_contract_identity is _ORIG_PROGRAM_CONTRACT_IDENTITY
    )
    if use_full:
        ver = store.orders_full_version()
        ver_key = ('full', ver) if ver is not None else None
    else:
        ro_ok = (not isinstance(store, Store)
                 or method_unhooked(store, 'iter_orders_readonly', _ORIG_STORE_ITER_ORDERS_READONLY))
        ver = (store.orders_version()
               if hasattr(store, 'orders_version')
               and method_unhooked(store, 'iter_orders', _ORIG_STORE_ITER_ORDERS)
               and ro_ok
               else None)
        ver_key = ('ord', ver) if ver is not None else None
    if ver_key is not None:
        try:
            cached = _ORDER_CROSSEX_IDS_CACHE.get(store)
        except TypeError:
            cached = None
        if cached is not None and cached[0] == ver_key and cached[1] is store_db:
            return cached[2], cached[3]
    program_contract_identity = cash_identity_module.program_contract_identity
    owned_orders = set()
    crossex_ids = {}
    seen_inst = {} if use_full else None
    for order in readonly_non_excluded_orders(store):
        inst = order['instrument']
        rs = route_symbol(inst)
        owned_orders.add(rs)
        if rs[0] == 'crossex':
            if seen_inst is not None:
                mkt = inst.get('market')
                spec = inst.get('spec')
                if isinstance(mkt, dict) and isinstance(spec, dict):
                    raw_sym = mkt.get('raw_symbol', '')
                    sym_v = inst.get('symbol')
                    ex_v = mkt.get('exchange')
                    mt_v = mkt.get('market_type')
                    q_v = spec.get('quote')
                    if (type(raw_sym) is str and type(sym_v) is str
                            and type(ex_v) is str and type(mt_v) is str and type(q_v) is str):
                        sig = (raw_sym, sym_v, ex_v, mt_v, q_v)
                        cached_ident = seen_inst.get(sig)
                        if cached_ident is not None:
                            crossex_ids[rs] = cached_ident
                            continue
                        ident = program_contract_identity(inst)
                        seen_inst[sig] = ident
                        crossex_ids[rs] = ident
                        continue
            crossex_ids[rs] = program_contract_identity(inst)
    frozen_owned = frozenset(owned_orders)
    if ver_key is not None:
        try:
            if use_full:
                with store.lock:
                    if (getattr(store, '_read_snapshot_depth', 0) == 0
                            and getattr(store, 'db', None) is store_db
                            and store.orders_full_version() == ver):
                        prev_ids = _ORDER_CROSSEX_IDS_CACHE.get(store)
                        if not (prev_ids is not None and prev_ids[1] is store_db and prev_ids[0][0] == 'full'
                                and prev_ids[0][1][1:] == ver[1:] and prev_ids[0][1][0] > ver[0]):
                            _ORDER_CROSSEX_IDS_CACHE[store] = (ver_key, store_db, frozen_owned, crossex_ids)
                        prev_c = _ORDER_CONTRACTS_CACHE.get(store)
                        if not (prev_c is not None and prev_c[1] is store_db and prev_c[0][0] == 'full'
                                and prev_c[0][1][1:] == ver[1:] and prev_c[0][1][0] > ver[0]):
                            _ORDER_CONTRACTS_CACHE[store] = (ver_key, store_db, frozen_owned)
            elif getattr(store, 'db', None) is store_db and store.orders_version() == ver:
                _ORDER_CROSSEX_IDS_CACHE[store] = (ver_key, store_db, frozen_owned, crossex_ids)
                _ORDER_CONTRACTS_CACHE[store] = (ver_key, store_db, frozen_owned)
        except TypeError:
            pass
    return frozen_owned, crossex_ids


def reserved_contracts(store):
    if (stage3c_perf_fast_path_enabled()
            and isinstance(store, Store)
            and method_unhooked(store, 'iter_pairs', _ORIG_STORE_ITER_PAIRS)
            and method_unhooked(store, '_table_cache_version_locked', _ORIG_STORE_TABLE_CACHE_VERSION_LOCKED)):
        with store.lock:
            if getattr(store, '_read_snapshot_depth', 0) > 0:
                return {route_symbol(inst) for pair in store.active_pairs_ro()
                        if pair.get('entry_mode') == 'maker_taker' and pair.get('maker_phase') in MAKER_ACTIVE_PHASES
                        for inst in pair['instruments']}
            pver = store._table_cache_version_locked('pairs')
            if pver is not None:
                try:
                    cached = _RESERVED_CONTRACTS_CACHE.get(store)
                except TypeError:
                    cached = None
                if cached is not None and cached[0] == pver:
                    return set(cached[1])
                res = frozenset(
                    route_symbol(inst) for pair in store.iter_pairs(active=True)
                    if pair.get('entry_mode') == 'maker_taker' and pair.get('maker_phase') in MAKER_ACTIVE_PHASES
                    for inst in pair['instruments']
                )
                try:
                    if store._table_cache_version_locked('pairs') == pver:
                        _RESERVED_CONTRACTS_CACHE[store] = (pver, res)
                except TypeError:
                    pass
                return set(res)
    return {route_symbol(inst) for pair in store.iter_pairs(active=True)
            if pair.get('entry_mode') == 'maker_taker' and pair.get('maker_phase') in MAKER_ACTIVE_PHASES
            for inst in pair['instruments']}


def program_contracts(store):
    # INTENT publication and every admission read share Store.lock; dual orders+pairs version invalidates on any write.
    with store.lock:
        dual_ver = _dual_orders_pairs_version(store)
        claims_ok = (
            dual_ver is not None
            and method_unhooked(store, 'meta', _ORIG_STORE_META)
            and method_unhooked(store, 'cached_meta', _ORIG_STORE_CACHED_META)
            and method_unhooked(store, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION)
            and method_unhooked(store, 'meta_revision_only', _ORIG_STORE_META_REVISION_ONLY)
            and method_unhooked(store, '_read_meta_revision', _ORIG_STORE_READ_META_REVISION)
        )
        cache_key = None
        if claims_ok:
            claims_rev = store.meta_revision_only('program_crash_claims')
            if claims_rev is not None:
                cache_key = (dual_ver, claims_rev)
                try:
                    cached = _PROGRAM_CONTRACTS_CACHE.get(store)
                except TypeError:
                    cached = None
                if cached is not None and cached[0] == cache_key:
                    return set(cached[1])
        meta = getattr(store, 'cached_meta', store.meta)
        claims = {tuple(k) for k in meta('program_crash_claims', [])}
        owned_orders = _orders_contracts_snapshot(store)
        result = claims | reserved_contracts(store) | set(owned_orders)
        if cache_key is not None:
            try:
                cur_dual = _dual_orders_pairs_version(store)
                cur_claims = store.meta_revision_only('program_crash_claims')
                if cur_dual is not None and (cur_dual, cur_claims) == cache_key:
                    _PROGRAM_CONTRACTS_CACHE[store] = (cache_key, frozenset(result))
            except TypeError:
                pass
        return result


def retain_crash_claims(store):
    # Recovery correctly retires pre-send intents as UNSENT. Preserve the
    # ownership evidence that existed at the crash without changing that path.
    with store.transaction():
        old=store.meta('program_crash_claims',[])
        claims={tuple(k) for k in old}
        claims|={route_symbol(r['instrument']) for r in store.iter_orders(states=('INTENT',))}
        claims.update(reserved_contracts(store))
        value=[list(k) for k in sorted(claims)]
        if value!=old:
            store.set_meta('program_crash_claims',value)
            store.event('PROGRAM_CRASH_CLAIMS',dict(contracts=value))


_ZERO_DEC = dec(0)
_ITEM0 = itemgetter(0)


def _extract_journal_row_entry(row):
    """提取单笔订单对 journal_positions 生命周期的增量贡献 (lc, key, qty, unres)。"""
    key = sys.intern('|'.join((*route_symbol(row['instrument']), row['position_side'])))
    lc = (row['pair_id'], row.get('leg'), key)
    reduce_only = row['reduce_only']
    qty = dec(row.get('filled', 0)) * (-1 if reduce_only else 1)
    unres = _ZERO_DEC
    if not reduce_only and row['state'] in ('SENT', 'ACK', 'UNKNOWN'):
        unres = max(_ZERO_DEC, dec(row['quantity']) - qty)
    return lc, key, qty, unres


class _JournalPositionsDeltaState:
    """S13 journal_positions O(1) 有序增量索引：直接消费 frozen_row/snap，空 lifecycle 彻底回收 4 处引用。"""
    __slots__ = (
        'ver', 'cache_gen', 'store_db', 'dec_ctx',
        'by_cid', 'by_lifecycle', 'lc_state', 'by_key', 'bad_lifecycles', 'positions',
    )

    def __init__(self, ver, cache_gen, store_db, dec_ctx):
        self.ver = ver
        self.cache_gen = cache_gen
        self.store_db = store_db
        self.dec_ctx = dec_ctx
        self.by_cid = {}
        self.by_lifecycle = {}
        self.lc_state = {}
        self.by_key = {}
        self.bad_lifecycles = set()
        self.positions = {}

    def _drop_lc_from_key(self, lc, key, dirty_keys):
        key_lcs = self.by_key.get(key)
        if key_lcs is not None:
            key_lcs.discard(lc)
            if not key_lcs:
                del self.by_key[key]
                self.positions.pop(key, None)
            else:
                dirty_keys.add(key)
        else:
            self.positions.pop(key, None)

    def _recompute_lifecycle(self, lc, dirty_keys):
        od = self.by_lifecycle.get(lc)
        key = lc[2]
        if not od:
            # P0-2: 空 od 立即彻底弹出 4 处引用，零 StopIteration / UUID 泄漏
            self.by_lifecycle.pop(lc, None)
            self.lc_state.pop(lc, None)
            self.bad_lifecycles.discard(lc)
            self._drop_lc_from_key(lc, key, dirty_keys)
            return
        if len(od) == 1:
            _rowid, q, u = next(iter(od.values()))
            total_qty = _ZERO_DEC + q
            total_unres = _ZERO_DEC + u
        else:
            total_qty = _ZERO_DEC
            total_unres = _ZERO_DEC
            for _rowid, q, u in sorted(od.values(), key=_ITEM0):
                total_qty = total_qty + q
                total_unres = total_unres + u
        if total_qty > _ZERO_DEC:
            self.bad_lifecycles.discard(lc)
            self.lc_state[lc] = total_qty
            key_lcs = self.by_key.get(key)
            if key_lcs is None:
                key_lcs = set()
                self.by_key[key] = key_lcs
            key_lcs.add(lc)
            dirty_keys.add(key)
        else:
            if total_qty < _ZERO_DEC and -total_qty > total_unres:
                self.bad_lifecycles.add(lc)
            else:
                self.bad_lifecycles.discard(lc)
            if self.lc_state.pop(lc, None) is not None:
                self._drop_lc_from_key(lc, key, dirty_keys)

    def _recompute_key(self, key):
        key_lcs = self.by_key.get(key)
        if not key_lcs:
            self.by_key.pop(key, None)
            self.positions.pop(key, None)
            return
        if len(key_lcs) == 1:
            total = _ZERO_DEC + self.lc_state[next(iter(key_lcs))]
        else:
            ordered = sorted(key_lcs, key=lambda lc: min(v[0] for v in self.by_lifecycle[lc].values()))
            total = _ZERO_DEC
            for lc in ordered:
                total = total + self.lc_state[lc]
        if total:
            self.positions[key] = total
        else:
            self.positions.pop(key, None)

    @classmethod
    def build(cls, ver, cache_gen, store_db, dec_ctx, rowid_raw_rows, snap):
        state = cls(ver, cache_gen, store_db, dec_ctx)
        dirty_lcs = set()
        for (cid, rowid, _raw), row in zip(rowid_raw_rows, snap):
            lc, _key, qty, unres = _extract_journal_row_entry(row)
            od = state.by_lifecycle.get(lc)
            if od is None:
                od = {}
                state.by_lifecycle[lc] = od
            od[cid] = (rowid, qty, unres)
            state.by_cid[cid] = lc
            dirty_lcs.add(lc)
        dirty_keys = set()
        for lc in dirty_lcs:
            state._recompute_lifecycle(lc, dirty_keys)
        for key in dirty_keys:
            state._recompute_key(key)
        return state

    def apply_decoded(self, decoded_changes, new_ver, new_gen):
        dirty_lcs = set()
        for cid, rowid, entry in decoded_changes:
            prev_lc = self.by_cid.get(cid)
            if rowid is None or entry is None:
                if prev_lc is not None:
                    del self.by_cid[cid]
                    old_od = self.by_lifecycle.get(prev_lc)
                    if old_od is not None:
                        old_od.pop(cid, None)
                    dirty_lcs.add(prev_lc)
                continue
            lc, _key, qty, unres = entry
            if prev_lc is not None and prev_lc != lc:
                old_od = self.by_lifecycle.get(prev_lc)
                if old_od is not None:
                    old_od.pop(cid, None)
                dirty_lcs.add(prev_lc)
            od = self.by_lifecycle.get(lc)
            if od is None:
                od = {}
                self.by_lifecycle[lc] = od
            od[cid] = (rowid, qty, unres)
            self.by_cid[cid] = lc
            dirty_lcs.add(lc)
        dirty_keys = set()
        for lc in dirty_lcs:
            self._recompute_lifecycle(lc, dirty_keys)
        for key in dirty_keys:
            self._recompute_key(key)
        self.ver = new_ver
        self.cache_gen = new_gen


def _journal_positions_from_rows(rows):
    lifecycles, unresolved = {}, {}
    for row in rows:
        key = '|'.join((*route_symbol(row['instrument']),row['position_side']))
        lifecycle = (row['pair_id'],row.get('leg'),key)
        qty = dec(row.get('filled',0)) * (-1 if row['reduce_only'] else 1)
        lifecycles[lifecycle] = lifecycles.get(lifecycle,dec(0))+qty
        if not row['reduce_only'] and row['state'] in ('SENT','ACK','UNKNOWN'):
            unresolved[lifecycle] = unresolved.get(lifecycle,dec(0))+max(dec(0),dec(row['quantity'])-qty)
    result = {}
    for lifecycle,qty in lifecycles.items():
        if qty<0:
            if -qty>unresolved.get(lifecycle,dec(0)):
                raise ValueError('negative_local_position')
            # A confirmed close can arrive before its opening fill. Keep querying
            # that lifecycle, but assign it ZERO reduction authority meanwhile.
            qty=dec(0)
        key=lifecycle[2]
        result[key]=result.get(key,dec(0))+qty
    return {k:q for k,q in result.items() if q}


def journal_positions(store, *, pair_id=None):
    store_db = getattr(store, 'db', None)
    if pair_id is None and fast_orders_aux_delta_enabled():
        global _S13_PROCESS_DISABLED, _S13_CALL_COUNT
        if _S13_PROCESS_DISABLED:
            record_fast_path('s13_journal_pos_delta', 'fallback.process_disabled')
        elif not (orders_fast_guard_ok(store)
                  and method_unhooked(store, 'orders_delta_since', _ORIG_STORE_ORDERS_DELTA_SINCE)
                  and route_symbol is _ORIG_ROUTE_SYMBOL):
            record_fast_path('s13_journal_pos_delta', 'fallback.hooked')
        else:
            with risk_decimal_context(rounding=ROUND_FLOOR), store.lock:
                dec_ctx = decimal_context_key()
                try:
                    prev_state = _JOURNAL_POS_DELTA_CACHE.get(store)
                except TypeError:
                    prev_state = None
                if prev_state is not None and (prev_state.store_db is not store_db or prev_state.dec_ctx != dec_ctx):
                    prev_state = None
                from_ver = prev_state.ver if prev_state is not None else None
                from_gen = prev_state.cache_gen if prev_state is not None else None
                cur_ver, cur_gen, deltas, rowid_raw_rows, snap = store.orders_delta_since(from_ver, from_gen)
                if cur_ver is None:
                    record_fast_path('s13_journal_pos_delta', 'fallback.cache_unavailable')
                else:
                    can_commit = can_commit_orders_delta(
                        store, cur_ver, prev_state.ver if prev_state is not None else None,
                        allow_clean_prewrite=True,
                    )
                    state_used = None
                    was_incremental = False
                    if deltas is not None and prev_state is not None:
                        if not deltas:
                            state_used = prev_state
                            was_incremental = True
                        elif can_commit:
                            # 先完成全部 delta 严格提取再提交变更，异常零污染原索引
                            decoded = [
                                (cid, None, None) if (rowid is None or frozen_row is None)
                                else (cid, rowid, _extract_journal_row_entry(frozen_row))
                                for cid, rowid, _raw, frozen_row in deltas
                            ]
                            prev_state.apply_decoded(decoded, cur_ver, cur_gen)
                            state_used = prev_state
                            was_incremental = True
                        else:
                            record_fast_path('s13_journal_pos_delta', 'fallback.write_txn_delta')
                    elif rowid_raw_rows is not None and snap is not None:
                        new_state = _JournalPositionsDeltaState.build(
                            cur_ver, cur_gen, store_db, dec_ctx, rowid_raw_rows, snap,
                        )
                        if can_commit:
                            try:
                                _JOURNAL_POS_DELTA_CACHE[store] = new_state
                            except TypeError:
                                pass
                        state_used = new_state
                    if state_used is not None:
                        _S13_CALL_COUNT += 1
                        if was_incremental:
                            record_fast_path('s13_journal_pos_delta', 'hit')
                        else:
                            record_fast_path('s13_journal_pos_delta', 'rebuild')
                        # P1-1: 1/20 影子全量自检前置至 bad_lifecycles 抛错之前，对称比对 ('ok', val)/('err', type, str)
                        if was_incremental and _S13_CALL_COUNT % _S13_SHADOW_INTERVAL == 0:
                            if state_used.bad_lifecycles:
                                s13_outcome = ('err', 'ValueError', 'negative_local_position')
                            else:
                                s13_outcome = ('ok', dict(state_used.positions))
                            ref_exc_obj = None
                            try:
                                ref_val = _journal_positions_from_rows(readonly_non_excluded_orders(store))
                                ref_outcome = ('ok', ref_val)
                            except Exception as ref_exc:
                                ref_outcome = ('err', type(ref_exc).__name__, str(ref_exc))
                                ref_exc_obj = ref_exc
                            if s13_outcome != ref_outcome:
                                _S13_PROCESS_DISABLED = True
                                _JOURNAL_POS_DELTA_CACHE.clear()
                                record_fast_path('s13_journal_pos_delta', 'fallback.shadow_mismatch_disabled')
                                logging.getLogger(__name__).error(
                                    's13_journal_pos_delta_shadow_mismatch_disabled ver=%s', cur_ver,
                                )
                                try:
                                    store.defer_event(
                                        'JOURNAL_POS_DELTA_SHADOW_MISMATCH',
                                        dict(ver=list(cur_ver)),
                                    )
                                except Exception:
                                    pass
                                if ref_exc_obj is not None:
                                    raise ref_exc_obj
                                return dict(ref_outcome[1])
                        if state_used.bad_lifecycles:
                            raise ValueError('negative_local_position')
                        return dict(state_used.positions)
    ro_ok = (not isinstance(store, Store)
             or method_unhooked(store, 'iter_orders_readonly', _ORIG_STORE_ITER_ORDERS_READONLY))
    trim = send_latency_trim_enabled() and stage1_perf_fast_path_enabled()
    if trim:
        use_full = (
            pair_id is None
            and stage15_perf_fast_path_enabled()
            and orders_fast_guard_ok(store)
            and route_symbol is _ORIG_ROUTE_SYMBOL
        )
    else:
        use_full = (
            pair_id is None
            and stage15_perf_fast_path_enabled()
            and isinstance(store, Store)
            and method_unhooked(store, 'iter_orders', _ORIG_STORE_ITER_ORDERS)
            and method_unhooked(store, '_iter_orders_impl', _ORIG_STORE_ITER_ORDERS_IMPL)
            and ro_ok
            and method_unhooked(store, '_cached_non_excluded_orders_snapshot', _ORIG_STORE_CACHED_NON_EXCLUDED_ORDERS)
            and method_unhooked(store, '_pages', _ORIG_STORE_PAGES)
            and method_unhooked(store, 'save_order', _ORIG_STORE_SAVE_ORDER)
            and method_unhooked(store, 'orders_version', _ORIG_STORE_ORDERS_VERSION)
        )
    s4_on = pair_id is None and fast_journal_fp_enabled()
    use_fill_fp = False
    if s4_on:
        if (orders_fast_guard_ok(store)
                and method_unhooked(store, 'journal_fill_fp', _ORIG_STORE_JOURNAL_FILL_FP)
                and route_symbol is _ORIG_ROUTE_SYMBOL):
            use_fill_fp = True
        else:
            record_fast_path('s4_journal_fp', 'fallback.hooked')
    if use_fill_fp:
        ver = store.journal_fill_fp()
        if ver is not None:
            ver_tag = ('fill_fp', ver)
        else:
            record_fast_path('s4_journal_fp', 'fallback.fp_unavailable')
            ver_tag = None
    elif trim and use_full:
        ver = store.orders_full_version()
        ver_tag = ('full', ver) if ver is not None else None
    else:
        s3c_dual = pair_id is None and stage3c_perf_fast_path_enabled() and isinstance(store, Store)
        dual_ver = _dual_orders_pairs_version(store) if s3c_dual else None
        if dual_ver is not None:
            ver = dual_ver
            ver_tag = ('dual', dual_ver)
        elif use_full:
            ver = store.orders_full_version()
            ver_tag = ('full', ver) if ver is not None else None
        else:
            ver = (store.orders_version()
                   if pair_id is None and hasattr(store, 'orders_version')
                   and method_unhooked(store, 'iter_orders', _ORIG_STORE_ITER_ORDERS)
                   and ro_ok
                   else None)
            ver_tag = ('ord', ver) if ver is not None else None
    with risk_decimal_context(rounding=ROUND_FLOOR):
        cache_key = (ver_tag, decimal_context_key()) if ver_tag is not None else None
        if cache_key is not None:
            try:
                cached = _JOURNAL_POS_CACHE.get(store)
            except TypeError:
                cached = None
            if cached is not None and cached[0] == cache_key and cached[1] is store_db:
                if ver_tag[0] == 'fill_fp':
                    record_fast_path('s4_journal_fp', 'hit')
                return dict(cached[2])
        rows = (readonly_non_excluded_orders(store)
                if pair_id is None
                else store.iter_orders(exclude_states=('SHADOW', 'UNSENT'), pair_id=pair_id))
        out = _journal_positions_from_rows(rows)
        if cache_key is not None:
            try:
                ver_kind = ver_tag[0]
                lock_ctx = store.lock if ((trim or ver_kind == 'fill_fp') and isinstance(store, Store)) else nullcontext()
                with lock_ctx:
                    if not ((trim or ver_kind == 'fill_fp') and getattr(store, '_read_snapshot_depth', 0) > 0) and getattr(store, 'db', None) is store_db:
                        cur_ver = (
                            store.journal_fill_fp() if ver_kind == 'fill_fp'
                            else _dual_orders_pairs_version(store) if ver_kind == 'dual'
                            else (store.orders_full_version() if ver_kind == 'full' else store.orders_version())
                        )
                        if cur_ver == ver:
                            prev_cached = _JOURNAL_POS_CACHE.get(store)
                            should_store = True
                            if prev_cached is not None and prev_cached[1] is store_db:
                                prev_tag = prev_cached[0][0]
                                if ver_kind == 'fill_fp' and prev_tag[0] == 'fill_fp' and prev_tag[1][1:] == ver[1:] and prev_tag[1][0] > ver[0]:
                                    should_store = False
                                elif ver_kind == 'dual' and prev_tag[0] == 'dual' and prev_tag[1][0][1:] == ver[0][1:] and prev_tag[1][0][0] > ver[0][0]:
                                    should_store = False
                                elif ver_kind == 'full' and prev_tag[0] == 'full' and prev_tag[1][1:] == ver[1:] and prev_tag[1][0] > ver[0]:
                                    should_store = False
                                elif ver_kind == 'ord' and prev_tag[0] == 'ord' and type(prev_tag[1]) is int and type(ver) is int and prev_tag[1] > ver:
                                    should_store = False
                            if should_store:
                                _JOURNAL_POS_CACHE[store] = (cache_key, store_db, out)
            except TypeError:
                pass
        return dict(out)


_ORIG_JOURNAL_POSITIONS = journal_positions
_ORIG_RESERVED_CONTRACTS = reserved_contracts
_ORIG_ORDERS_CROSSEX_IDS_SNAPSHOT = _orders_crossex_identities_snapshot


def _verify_split_inputs(snapshot, positions, identities, ext_rows, owned):
    """校验远程 raw_positions 与本地持仓/身份及外仓禁止集合无重叠；任何失配抛 ExternalUnverifiable。"""
    raw = snapshot.get('raw_positions')
    if raw is not None:
        if remote_positions(raw['crossex'], raw['bitget']) != {k: dec(v) for k, v in positions.items()}:
            raise ExternalUnverifiable('external_identity_unverifiable')
        for route, rows in raw.items():
            for row in rows:
                try:
                    position_identity(route, row['symbol'], row, expected=identities.get((route, row['symbol'])))
                except ValueError:
                    raise ExternalUnverifiable('external_identity_unverifiable') from None
    # Retain manual tombstones; impossible overlap must never relabel
    # durable program exposure as external.
    for record in ext_rows.values():
        identity = record['identity']
        if (identity['route'], identity['symbol']) in owned:
            raise ExternalUnverifiable('program_ownership')


class ProgramOwnership(ExternalRegistry):
    def _split_memo_guard_ok(self, snapshot):
        store = self.store
        return (
            send_latency_trim_enabled()
            and stage1_perf_fast_path_enabled()
            and background_module.latest_published(store) is snapshot
            and orders_fast_guard_ok(store)
            and method_unhooked(store, 'meta', _ORIG_STORE_META)
            and method_unhooked(store, 'cached_meta', _ORIG_STORE_CACHED_META)
            and method_unhooked(store, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION)
            and method_unhooked(store, 'meta_revision_only', _ORIG_STORE_META_REVISION_ONLY)
            and method_unhooked(store, '_read_meta_revision', _ORIG_STORE_READ_META_REVISION)
            and method_unhooked(store, 'meta_if_changed', _ORIG_STORE_META_IF_CHANGED)
            and method_unhooked(store, 'iter_pairs', _ORIG_STORE_ITER_PAIRS)
            and method_unhooked(store, 'pairs', _ORIG_STORE_PAIRS)
            and method_unhooked(store, 'active_pairs_ro', _ORIG_STORE_ACTIVE_PAIRS_RO)
            and method_unhooked(store, '_table_cache_version_locked', _ORIG_STORE_TABLE_CACHE_VERSION_LOCKED)
            and method_unhooked(self, 'records', _ORIG_EXT_RECORDS)
            and method_unhooked(self, '_records_bundle', _ORIG_EXT_RECORDS_BUNDLE)
            and ExternalRegistry._records_bundle is _ORIG_EXT_RECORDS_BUNDLE
            and remote_positions is _ORIG_REMOTE_POSITIONS
            and position_identity is _ORIG_POSITION_IDENTITY
            and cash_identity_module.program_contract_identity is _ORIG_PROGRAM_CONTRACT_IDENTITY
            and reserved_contracts is _ORIG_RESERVED_CONTRACTS
            and _orders_crossex_identities_snapshot is _ORIG_ORDERS_CROSSEX_IDS_SNAPSHOT
            and route_symbol is _ORIG_ROUTE_SYMBOL
        )

    def split(self,snapshot,*,pnl=True):
        with self.store.lock:
            store_db = getattr(self.store, 'db', None)
            memo_key = None
            memo_hit = False
            ord_ver = None
            owned = None
            positions = snapshot['positions']
            if self._split_memo_guard_ok(snapshot):
                records_rev, ext_rows, _ = self._records_bundle()
                snap_ver = snapshot.get('snapshot_version')
                ord_ver = self.store.orders_full_version()
                clean_probes_on = (
                    fast_clean_txn_probes_enabled()
                    and method_unhooked(self.store, 'pairs_version_fast', _ORIG_STORE_PAIRS_VERSION_FAST)
                    and method_unhooked(self.store, 'meta_revisions_probe', _ORIG_STORE_META_REVISIONS_PROBE)
                )
                if clean_probes_on:
                    pairs_ver = self.store.pairs_version_fast()
                    claims_rev = self.store.meta_revisions_probe(('program_crash_claims',))
                else:
                    pairs_ver = self.store._table_cache_version_locked('pairs')
                    claims_rev = self.store.meta_revision_only('program_crash_claims')
                if (snap_ver is not None and ord_ver is not None and pairs_ver is not None
                        and claims_rev is not None and records_rev is not None):
                    memo_key = (
                        id(snapshot), snap_ver, ord_ver, pairs_ver,
                        claims_rev, records_rev, decimal_context_key(),
                    )
                    try:
                        cached = _SPLIT_VERIFIED_CACHE.get(self.store)
                    except TypeError:
                        cached = None
                    if (cached is not None and cached[0] == memo_key
                            and cached[1] is snapshot and cached[2] is store_db):
                        owned = cached[3]
                        memo_hit = True
            else:
                clean_probes_on = False
                ext_rows = None
            if not memo_hit:
                meta = getattr(self.store, 'cached_meta', self.store.meta)
                claims = {tuple(k) for k in meta('program_crash_claims', [])}
                owned_orders, crossex_ids = _orders_crossex_identities_snapshot(self.store)
                owned = claims | reserved_contracts(self.store) | set(owned_orders)
                if ext_rows is None:
                    if method_unhooked(self, 'records', _ORIG_EXT_RECORDS):
                        _, ext_rows, _ = self._records_bundle()
                    else:
                        ext_rows = self.records()
                identities = {(r['identity']['route'], r['identity']['symbol']): r['identity']
                              for r in ext_rows.values()}
                identities.update(crossex_ids)
                _verify_split_inputs(snapshot, positions, identities, ext_rows, owned)
            external = {k:q for k,q in positions.items() if tuple(k.split('|')[:2]) not in owned}
            result = dict(snapshot,positions={k:q for k,q in positions.items() if k not in external},
                          external_positions=external,ownership_mode='local_order_history')
            if pnl:
                floating = snapshot.get('upnl_by_position',{})
                if not isinstance(floating,dict) or any(k not in floating for k in result['positions']):
                    raise ExternalUnverifiable('program_income_unverifiable')
                program = {k:floating[k] for k in result['positions']}
                try:
                    upnl = str(sum(map(dec,program.values()),dec(0)))
                except (ValueError,TypeError,ArithmeticError):
                    raise ExternalUnverifiable('program_income_unverifiable') from None
                result.update(upnl_by_position=program,upnl=upnl,
                    external_upnl_by_position={k:floating.get(k) for k in external},
                    external_upnl=None)  # observation only; never a risk input
            if (memo_key is not None and not memo_hit
                    and (getattr(self.store, '_read_snapshot_depth', 0) == 0 or clean_probes_on)
                    and getattr(self.store, 'db', None) is store_db
                    and background_module.latest_published(self.store) is snapshot):
                try:
                    prev = _SPLIT_VERIFIED_CACHE.get(self.store)
                    if clean_probes_on:
                        prev_ord = prev[0][2] if (prev is not None and prev[2] is store_db) else None
                        should_store = can_commit_orders_delta(
                            self.store, ord_ver, prev_ord, allow_clean_prewrite=True,
                        )
                    else:
                        should_store = True
                        if (prev is not None and prev[2] is store_db
                                and prev[0][2][1:] == ord_ver[1:] and prev[0][2][0] > ord_ver[0]):
                            should_store = False
                    if should_store:
                        _SPLIT_VERIFIED_CACHE[self.store] = (memo_key, snapshot, store_db, frozenset(owned))
                except TypeError:
                    pass
            return result

    def check_order(self,order):
        super().check_order(order)
        if order.get('reduce_only',False):
            return
        target = route_symbol(order['instrument'])
        self._check_program_target(target)

    def check_instrument(self, inst):
        """阶段 3C WP-8C（P2-2）零 dump 合约隔离校验：等价于 check_order(dict(instrument=inst.dump()))。"""
        route = 'bitget' if inst.market.exchange == 'bitget' else 'crossex'
        target = (route, inst.symbol)
        if self.forbidden(*target):
            raise ValueError('external_contract_forbidden')
        self._check_program_target(target)

    def _check_program_target(self, target):
        with self.store.lock:
            if (os.environ.get('CROSSEX_OPTW_P3_FAST_PATH', '1') != '0'
                    and os.environ.get('CROSSEX_OPTW_P2_FAST_REVIEW', '1') != '0'
                    and isinstance(self.store, Store)
                    and method_unhooked(self.store, 'meta', _ORIG_STORE_META)
                    and method_unhooked(self.store, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION)
                    and method_unhooked(self.store, 'cached_meta', _ORIG_STORE_CACHED_META)
                    and method_unhooked(self.store, 'meta_readonly', _ORIG_STORE_META_READONLY)):
                snapshot = self.store.meta_readonly('account_snapshot', {})
            else:
                snapshot = self.store.meta('account_snapshot', {})
            expected = journal_positions(self.store)
            for key,qty in snapshot.get('positions',{}).items():
                if tuple(key.split('|')[:2])==target and dec(qty)>expected.get(key,dec(0)):
                    # Also runs after fresh INTENT/SENT has claimed this symbol.
                    raise ValueError('external_contract_forbidden')


def bounded_pair_positions(store,pair,snapshot):
    """Only confirmed net fills authorize closes; unknown opens only need queries."""
    snap_ctx = store.read_snapshot() if hasattr(store, 'read_snapshot') else nullcontext()
    with risk_decimal_context(rounding=ROUND_FLOOR), snap_ctx:
        # 同一只读快照内仅扫一次订单，并用同一批行计算净成交与待确认减仓余量，杜绝跨提交幽灵减仓额度。
        rows = list(store.iter_orders(pair_id=pair['id'],exclude_states=('SHADOW','UNSENT')))
        owned = _journal_positions_from_rows(rows)
        for row in rows:
            if row['reduce_only'] and row['state'] in ('INTENT','SENT','ACK','UNKNOWN'):
                # An unresolved close may already have consumed this inventory.
                # Reserve its unconfirmed remainder so retries cannot spend it twice.
                key='|'.join((*route_symbol(row['instrument']),row['position_side']))
                pending=max(dec(0),dec(row['quantity'])-dec(row.get('filled',0)))
                owned[key]=max(dec(0),owned.get(key,dec(0))-pending)
        return dict(snapshot,positions={k:min(dec(q),owned.get(k,dec(0)))
                                       for k,q in snapshot['positions'].items()})


def require_program_observation(store,observation):
    """Reject previously persisted outside PnL; never silently rewrite an epoch."""
    if observation is None:
        return
    positions=observation['positions']
    projection=ProgramOwnership(store,lambda:0).split(dict(positions={k:dec(1) for k in positions}),pnl=False)
    if (set(projection['positions'])!=set(positions)
            or sum(map(dec,positions.values()),dec(0))!=dec(observation['upnl'])):
        raise ValueError('program_baseline_unverifiable')


_ORIG_PROG_CHECK_ORDER = ProgramOwnership.check_order
