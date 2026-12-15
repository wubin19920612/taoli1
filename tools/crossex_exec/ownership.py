"""按持久化订单和活跃双腿预留认领原生合约。"""
import os
from contextlib import nullcontext
from decimal import ROUND_FLOOR
from weakref import WeakKeyDictionary
from tools.fill_sim.core import dec
from ._parse import decimal_context_key, method_unhooked, risk_decimal_context, stage15_perf_fast_path_enabled
from .external import ExternalRegistry, ExternalUnverifiable, _ORIG_EXT_RECORDS, route_symbol
from .accounts import remote_positions
from .position_values import position_identity
from .storage import (
    Store,
    _ORIG_STORE_CACHED_META,
    _ORIG_STORE_CACHED_NON_EXCLUDED_ORDERS,
    _ORIG_STORE_ITER_ORDERS,
    _ORIG_STORE_ITER_ORDERS_IMPL,
    _ORIG_STORE_ITER_ORDERS_READONLY,
    _ORIG_STORE_META,
    _ORIG_STORE_META_READONLY,
    _ORIG_STORE_META_WITH_REVISION,
    _ORIG_STORE_ORDERS_VERSION,
    _ORIG_STORE_PAGES,
    _ORIG_STORE_SAVE_ORDER,
    readonly_non_excluded_orders,
)


MAKER_RESERVED_PHASES = frozenset(('RESERVED', 'POST_SENT', 'RESTING', 'CANCEL_PENDING', 'HEDGE_PENDING'))
MAKER_ACTIVE_PHASES = MAKER_RESERVED_PHASES | frozenset(('REDUCING', 'SETTLING', 'RECOVERY'))
_JOURNAL_POS_CACHE = WeakKeyDictionary()
_ORDER_CONTRACTS_CACHE = WeakKeyDictionary()
_ORDER_CROSSEX_IDS_CACHE = WeakKeyDictionary()


def _orders_contracts_snapshot(store):
    """在 store.lock 下按 orders_version 缓存订单派生的程序合约集合（不调用 program_contract_identity，兼容历史/关闭订单）。"""
    ro_ok = (not isinstance(store, Store)
             or method_unhooked(store, 'iter_orders_readonly', _ORIG_STORE_ITER_ORDERS_READONLY))
    ver = (store.orders_version()
           if hasattr(store, 'orders_version')
           and method_unhooked(store, 'iter_orders', _ORIG_STORE_ITER_ORDERS)
           and ro_ok
           else None)
    if ver is not None:
        try:
            cached = _ORDER_CONTRACTS_CACHE.get(store)
        except TypeError:
            cached = None
        if cached is not None and cached[0] == ver:
            return cached[1]
    frozen_owned = frozenset(
        route_symbol(order['instrument'])
        for order in readonly_non_excluded_orders(store)
    )
    if ver is not None:
        try:
            if store.orders_version() == ver:
                _ORDER_CONTRACTS_CACHE[store] = (ver, frozen_owned)
        except TypeError:
            pass
    return frozen_owned


def _orders_crossex_identities_snapshot(store):
    """在 store.lock 下按 orders_version 缓存 crossex 订单合约身份，合并 ProgramOwnership.split 重复扫描。"""
    ro_ok = (not isinstance(store, Store)
             or method_unhooked(store, 'iter_orders_readonly', _ORIG_STORE_ITER_ORDERS_READONLY))
    ver = (store.orders_version()
           if hasattr(store, 'orders_version')
           and method_unhooked(store, 'iter_orders', _ORIG_STORE_ITER_ORDERS)
           and ro_ok
           else None)
    if ver is not None:
        try:
            cached = _ORDER_CROSSEX_IDS_CACHE.get(store)
        except TypeError:
            cached = None
        if cached is not None and cached[0] == ver:
            return cached[1], cached[2]
    from .cash_identity import program_contract_identity
    owned_orders = set()
    crossex_ids = {}
    for order in readonly_non_excluded_orders(store):
        rs = route_symbol(order['instrument'])
        owned_orders.add(rs)
        if rs[0] == 'crossex':
            crossex_ids[rs] = program_contract_identity(order['instrument'])
    frozen_owned = frozenset(owned_orders)
    if ver is not None:
        try:
            if store.orders_version() == ver:
                _ORDER_CROSSEX_IDS_CACHE[store] = (ver, frozen_owned, crossex_ids)
                _ORDER_CONTRACTS_CACHE[store] = (ver, frozen_owned)
        except TypeError:
            pass
    return frozen_owned, crossex_ids


def reserved_contracts(store):
    return {route_symbol(inst) for pair in store.iter_pairs(active=True)
            if pair.get('entry_mode') == 'maker_taker' and pair.get('maker_phase') in MAKER_ACTIVE_PHASES
            for inst in pair['instruments']}


def program_contracts(store):
    # INTENT publication and every admission read share Store.lock; orders_version invalidates on any orders write.
    with store.lock:
        meta = getattr(store, 'cached_meta', store.meta)
        claims={tuple(k) for k in meta('program_crash_claims',[])}
        owned_orders = _orders_contracts_snapshot(store)
        return claims|reserved_contracts(store)|set(owned_orders)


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
    ro_ok = (not isinstance(store, Store)
             or method_unhooked(store, 'iter_orders_readonly', _ORIG_STORE_ITER_ORDERS_READONLY))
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
    if use_full:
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
            if cached is not None and cached[0] == cache_key:
                return dict(cached[1])
        rows = (readonly_non_excluded_orders(store)
                if pair_id is None
                else store.iter_orders(exclude_states=('SHADOW', 'UNSENT'), pair_id=pair_id))
        out = _journal_positions_from_rows(rows)
        if cache_key is not None:
            try:
                cur_ver = store.orders_full_version() if use_full else store.orders_version()
                if cur_ver == ver:
                    prev_cached = _JOURNAL_POS_CACHE.get(store)
                    should_store = True
                    if prev_cached is not None:
                        prev_tag = prev_cached[0][0]
                        if use_full and prev_tag[0] == 'full' and prev_tag[1][1:] == ver[1:] and prev_tag[1][0] > ver[0]:
                            should_store = False
                        elif not use_full and prev_tag[0] == 'ord' and type(prev_tag[1]) is int and type(ver) is int and prev_tag[1] > ver:
                            should_store = False
                    if should_store:
                        _JOURNAL_POS_CACHE[store] = (cache_key, out)
            except TypeError:
                pass
        return dict(out)


class ProgramOwnership(ExternalRegistry):
    def split(self,snapshot,*,pnl=True):
        with self.store.lock:
            meta = getattr(self.store, 'cached_meta', self.store.meta)
            claims = {tuple(k) for k in meta('program_crash_claims', [])}
            owned_orders, crossex_ids = _orders_crossex_identities_snapshot(self.store)
            owned = claims | reserved_contracts(self.store) | set(owned_orders)
            positions = snapshot['positions']
            if method_unhooked(self, 'records', _ORIG_EXT_RECORDS):
                _, ext_rows, _ = self._records_bundle()
            else:
                ext_rows = self.records()
            identities={(r['identity']['route'],r['identity']['symbol']):r['identity']
                        for r in ext_rows.values()}
            identities.update(crossex_ids)
            raw = snapshot.get('raw_positions')
            if raw is not None:
                if remote_positions(raw['crossex'],raw['bitget'])!={k:dec(v) for k,v in positions.items()}:
                    raise ExternalUnverifiable('external_identity_unverifiable')
                for route,rows in raw.items():
                    for row in rows:
                        try:
                            position_identity(route,row['symbol'],row,expected=identities.get((route,row['symbol'])))
                        except ValueError:
                            raise ExternalUnverifiable('external_identity_unverifiable') from None
            # Retain manual tombstones; impossible overlap must never relabel
            # durable program exposure as external.
            for record in ext_rows.values():
                identity = record['identity']
                if (identity['route'],identity['symbol']) in owned:
                    raise ExternalUnverifiable('program_ownership')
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
            return result

    def check_order(self,order):
        super().check_order(order)
        if order.get('reduce_only',False):
            return
        target = route_symbol(order['instrument'])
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
