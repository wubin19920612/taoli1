"""Non-overridable ceilings and a single admission check for every opening send."""
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from decimal import localcontext, MAX_EMAX, MIN_EMIN, ROUND_CEILING
from functools import lru_cache
import copy
import json
import logging
import math
import os
import threading
import time
from tools.fill_sim.core import day, dec
from . import external_fx as external_fx_module
from . import ownership as ownership_module
from . import position_values as position_values_module
from . import program_risk as program_risk_module
from . import settings as settings_module
from ._parse import (MISSING, decimal_context_key, fast_clean_txn_probes_enabled,
                     fast_exposure_delta_enabled, fast_exposure_override_enabled,
                     fast_exposure_rows_enabled, fast_orders_aux_delta_enabled,
                     fast_pair_read_ctx_enabled,
                     has_fill_evidence, method_unhooked, record_fast_path,
                     risk_decimal_context, send_latency_trim_enabled,
                     stage1_perf_fast_path_enabled, stage3d_perf_fast_path_enabled,
                     strict_json_eq, validate_pair_books_sides)
from .background import (SnapshotCache, _ORIG_SNAPSHOT_CACHE_READ,
                         _ORIG_SNAPSHOT_CACHE_READ_READONLY, _PublishedSnapshotProof)
from .external_fx import MAX_AGE, NATIVE_USD, require_fresh_fx
from .stops import StopLocks
from .settings import deployment_ceiling_breaches, deployment_ceilings, risk_settings
from .position_values import notional_values, key_currency, usd_value
from .program_risk import (PROGRAM_USDC_LIABILITY_GROUPS, _ORIG_REQUIRE_PROGRAM_PROOF,
                           _ORIG_VALID_ORDER_TIMESTAMP_MS,
                           USDC_LIABILITY_ZERO_KEY, debt_attribution,
                           program_notionals, require_program_proof,
                           valid_order_timestamp_ms)
from .external import ExternalRegistry, _ORIG_EXT_RECORDS, route_symbol
from .ownership import MAKER_RESERVED_PHASES, ProgramOwnership
from .storage import (Store, _EXCLUDED_STATE_INDEXES,
                      _ORIG_STORE_CACHED_EXPOSURE_RAW_ROWS,
                      _ORIG_STORE_CACHED_NON_EXCLUDED_ORDERS,
                      _ORIG_STORE_CACHED_RAW_ORDERS_BY_CIDS,
                      _ORIG_STORE_EXPOSURE_ROWS,
                      _ORIG_STORE_GET_OPEN_SLOT, _ORIG_STORE_ITER_ORDERS,
                      _ORIG_STORE_ITER_ORDERS_READONLY, _ORIG_STORE_ITER_PAIRS,
                      _ORIG_STORE_ORDER, _ORIG_STORE_ORDERS_DELTA_SINCE,
                      _ORIG_STORE_ORDERS_VERSION,
                      _ORIG_STORE_MUTATION_TOKEN, _ORIG_STORE_PAGES, _ORIG_STORE_PAIRS,
                      _ORIG_STORE_READ_SNAPSHOT, _ORIG_STORE_SAVE_ORDER,
                      _ORIG_STORE_CACHED_META, _ORIG_STORE_META,
                      _ORIG_STORE_META_REVISIONS_PROBE,
                      _ORIG_STORE_META_WITH_REVISION, _ORIG_STORE_META_IF_CHANGED,
                      _ORIG_STORE_META_READONLY, _ORIG_STORE_PAIRS_VERSION_FAST,
                      _ORIG_STORE_ACTIVE_PAIRS_RO, _ORIG_STORE_JOURNAL_FP_VERSION,
                      _SUSPECT_DUP_STATE_SQL,
                      can_commit_orders_delta,
                      orders_fast_guard_ok)

_ORIG_PROGRAM_OWNERSHIP_SPLIT = ProgramOwnership.split
_ORIG_JOURNAL_POSITIONS = ownership_module.journal_positions
_ORIG_NOTIONAL_VALUES = notional_values
_ORIG_USD_VALUE = usd_value
_ORIG_PROGRAM_NOTIONALS = program_notionals
_ORIG_DEBT_ATTRIBUTION = debt_attribution
_ORIG_QUOTE_BAND = position_values_module.quote_band
_ORIG_CHECKED_QUOTE = external_fx_module.checked_quote
_ORIG_EXT_RECORDS_BUNDLE = ExternalRegistry._records_bundle
_ORIG_RISK_SETTINGS = risk_settings
_ORIG_REQUIRE_FRESH_FX = require_fresh_fx


_ORIG_KEY_CURRENCY = key_currency
_KEY_CURRENCY_FAST_CACHE = {}
_KEY_CURRENCY_FAST_MAX = 2048


def _fast_key_currency(key):
    coin = _KEY_CURRENCY_FAST_CACHE.get(key)
    if coin is not None:
        return coin
    coin = key_currency(key)
    if len(_KEY_CURRENCY_FAST_CACHE) >= _KEY_CURRENCY_FAST_MAX:
        _KEY_CURRENCY_FAST_CACHE.clear()
    _KEY_CURRENCY_FAST_CACHE[key] = coin
    return coin


_PAIR_READ_CTX_TLS = threading.local()
_PROOF_META_KEYS = (
    'external_income',
    'account_snapshot_version',
    'account_snapshot_error',
    'external_attribution_revision',
    'equity_baseline_revision',
    'program_funding_ownership',
)
_EQUITY_META_KEYS = (
    'account_equity_baseline',
    'account_equity_current',
    'liabilities',
    'liability_attribution',
    'external_income',
    'account_snapshot_version',
    'account_snapshot_error',
    'external_attribution_revision',
    'equity_baseline_revision',
    'program_funding_ownership',
    'external_liability_active',
    'external_liability_allowances',
    'external_contracts',
    'program_crash_claims',
    'usdc_liability_zero_at',
    'runtime_config',
)
_NOTIONALS_META_KEYS = ('program_crash_claims', 'external_contracts')
_CHECK_ORDER_META_KEYS = _EQUITY_META_KEYS + (
    'state',
    'stop_locks',
    'flatten_requested',
    'position_mismatch',
    'stop_reason',
    'open_slot',
    'account_snapshot',
)
_CHECK_ORDER_META_KEYS_SET = frozenset(_CHECK_ORDER_META_KEYS)


def active_pair_read_ctx(store=None):
    """返回当前线程激活的 S6 PairReadCtx（未启用或不匹配 store 时返回 None）。"""
    ctx = getattr(_PAIR_READ_CTX_TLS, 'current', None)
    if ctx is None:
        return None
    if store is not None and ctx.store is not store:
        return None
    if not fast_pair_read_ctx_enabled():
        return None
    return ctx


class PairReadCtx:
    """S6 线程/调用局域只读输入上下文（D4(b)）：只缓存经 µs 版本探针核验的纯只读输入，绝不跳过任何风控谓词。"""
    __slots__ = (
        'store', 'account_cache', 'clock',
        '_snap_key', '_snap_val',
        '_settings_key', '_settings_val',
        '_proof_cache',
        '_notionals_cache',
        '_equity_key', '_equity_res', '_equity_fx_now',
        '_warmed_meta_keys',
    )

    def __init__(self, store, account_cache, clock):
        self.store = store
        self.account_cache = account_cache
        self.clock = clock
        self._snap_key = None
        self._snap_val = None
        self._settings_key = None
        self._settings_val = None
        self._proof_cache = {}
        self._notionals_cache = {}
        self._equity_key = None
        self._equity_res = None
        self._equity_fx_now = None
        self._warmed_meta_keys = False

    def _probe_meta(self, keys):
        store = self.store
        if not (isinstance(store, Store)
                and method_unhooked(store, 'meta_revisions_probe', _ORIG_STORE_META_REVISIONS_PROBE)):
            return None
        if (fast_clean_txn_probes_enabled()
                and not self._warmed_meta_keys
                and all(k in _CHECK_ORDER_META_KEYS_SET for k in keys)):
            warm = store.meta_revisions_probe(_CHECK_ORDER_META_KEYS)
            if warm is not None:
                self._warmed_meta_keys = True
                return store.meta_revisions_probe(keys)
        return store.meta_revisions_probe(keys)

    def _probe_pairs(self):
        store = self.store
        if not (isinstance(store, Store)
                and method_unhooked(store, 'pairs_version_fast', _ORIG_STORE_PAIRS_VERSION_FAST)
                and method_unhooked(store, 'pairs', _ORIG_STORE_PAIRS)
                and method_unhooked(store, 'iter_pairs', _ORIG_STORE_ITER_PAIRS)
                and method_unhooked(store, 'active_pairs_ro', _ORIG_STORE_ACTIVE_PAIRS_RO)):
            return None
        return store.pairs_version_fast()

    def get_snapshot(self, cache):
        """版本核验后复用只读 SnapshotCache 快照；仍实时校验 10s TTL 与 account_snapshot_version 修订。"""
        if (cache is not self.account_cache
                or not isinstance(cache, SnapshotCache)
                or os.environ.get('CROSSEX_OPTW_P2_FAST_REVIEW', '1') == '0'
                or not method_unhooked(cache, 'read', _ORIG_SNAPSHOT_CACHE_READ)
                or not method_unhooked(cache, 'read_readonly', _ORIG_SNAPSHOT_CACHE_READ_READONLY)):
            record_fast_path('s6_pair_read_ctx', 'fallback.snapshot_hooked')
            return None
        mver = self._probe_meta(('account_snapshot_version',)) if cache.store is self.store else None
        if cache.store is not None and mver is None:
            record_fast_path('s6_pair_read_ctx', 'fallback.snapshot_unprobed')
            return None
        with cache.lock:
            tok = cache._publish_token
            ver = cache.version
            val = cache.value
            at = cache.at
            now = cache.clock()
            if (tok is not None and val is not None and at is not None
                    and 0 <= now - at <= 10
                    and cache.is_published(val)):
                skey = (id(cache), tok, ver, mver)
                if self._snap_key == skey and self._snap_val is val:
                    record_fast_path('s6_pair_read_ctx', 'hit')
                    return self._snap_val
        snap = cache.read_readonly()
        with cache.lock:
            if (cache._publish_token is not None and cache.is_published(snap)
                    and (cache.store is None or cache.store is self.store)):
                mver2 = self._probe_meta(('account_snapshot_version',)) if cache.store is self.store else None
                if cache.store is None or mver2 is not None:
                    self._snap_key = (id(cache), cache._publish_token, cache.version, mver2)
                    self._snap_val = snap
        record_fast_path('s6_pair_read_ctx', 'miss')
        return snap

    def get_risk_settings(self, store):
        """版本核验后复用 risk_settings(store) 纯只读配置；pairs 或 runtime_config 变动立即失效。"""
        if (store is not self.store
                or risk_settings is not _ORIG_RISK_SETTINGS
                or settings_module.risk_settings is not _ORIG_RISK_SETTINGS):
            record_fast_path('s6_pair_read_ctx', 'fallback.settings_hooked')
            return risk_settings(store)
        pver = self._probe_pairs()
        mver = self._probe_meta(('runtime_config',))
        if pver is None or mver is None:
            record_fast_path('s6_pair_read_ctx', 'fallback.settings_unprobed')
            return risk_settings(store)
        skey = (pver, mver)
        if self._settings_key == skey and self._settings_val is not None:
            record_fast_path('s6_pair_read_ctx', 'hit')
            return dict(self._settings_val)
        res = risk_settings(store)
        self._settings_key = skey
        self._settings_val = dict(res)
        record_fast_path('s6_pair_read_ctx', 'miss')
        return dict(res)

    def get_program_proof(self, store, snapshot, now, *, readonly=True):
        """版本核验后复用 require_program_proof 只读结果；仍实时校验 captured_at 10s TTL 与 FX 新鲜度。"""
        if (store is not self.store
                or require_program_proof is not _ORIG_REQUIRE_PROGRAM_PROOF
                or program_risk_module.require_program_proof is not _ORIG_REQUIRE_PROGRAM_PROOF
                or require_fresh_fx is not _ORIG_REQUIRE_FRESH_FX
                or external_fx_module.require_fresh_fx is not _ORIG_REQUIRE_FRESH_FX
                or external_fx_module.quote_band is not _ORIG_QUOTE_BAND
                or external_fx_module.checked_quote is not _ORIG_CHECKED_QUOTE
                or program_risk_module.journal_fingerprint is not program_risk_module._ORIG_JOURNAL_FINGERPRINT
                or not orders_fast_guard_ok(store)
                or not method_unhooked(store, 'journal_fp_version', _ORIG_STORE_JOURNAL_FP_VERSION)):
            record_fast_path('s6_pair_read_ctx', 'fallback.proof_hooked')
            return require_program_proof(store, snapshot, now, readonly=readonly)
        mver = self._probe_meta(_PROOF_META_KEYS)
        jfp = store.journal_fp_version()
        if mver is None or jfp is None:
            record_fast_path('s6_pair_read_ctx', 'fallback.proof_unprobed')
            return require_program_proof(store, snapshot, now, readonly=readonly)
        pkey = (id(snapshot), snapshot.get('snapshot_version'), mver, jfp, day(now), decimal_context_key())
        cached = self._proof_cache.get(pkey)
        if cached is not None:
            proof_val, fx_now = cached
            cap_at = proof_val.get('captured_at', _MISSING)
            if (cap_at is not _MISSING and not isinstance(cap_at, bool)
                    and 0 <= now - cap_at <= 10):
                if now != fx_now:
                    require_fresh_fx(proof_val.get('external_fx', {}), now)
                    self._proof_cache[pkey] = (proof_val, now)
                record_fast_path('s6_pair_read_ctx', 'hit')
                return proof_val if readonly else copy.deepcopy(proof_val)
            # 跨过 10s TTL：直接走原函数按标准错误码拒单
            self._proof_cache.pop(pkey, None)
            return require_program_proof(store, snapshot, now, readonly=readonly)
        proof = require_program_proof(store, snapshot, now, readonly=True)
        if len(self._proof_cache) >= 8:
            self._proof_cache.clear()
        self._proof_cache[pkey] = (proof, now)
        record_fast_path('s6_pair_read_ctx', 'miss')
        return proof if readonly else copy.deepcopy(proof)

    def get_program_notionals_and_values(self, store, snapshot, now):
        """版本核验后复用 program_notionals + notional_values（供 _require_external_income 与 limits._exposure 共享）。"""
        if (store is not self.store
                or program_notionals is not _ORIG_PROGRAM_NOTIONALS
                or program_risk_module.program_notionals is not _ORIG_PROGRAM_NOTIONALS
                or notional_values is not _ORIG_NOTIONAL_VALUES
                or position_values_module.notional_values is not _ORIG_NOTIONAL_VALUES
                or ProgramOwnership.split is not _ORIG_PROGRAM_OWNERSHIP_SPLIT
                or ownership_module.journal_positions is not _ORIG_JOURNAL_POSITIONS
                or usd_value is not _ORIG_USD_VALUE
                or position_values_module.usd_value is not _ORIG_USD_VALUE
                or key_currency is not _ORIG_KEY_CURRENCY
                or position_values_module.key_currency is not _ORIG_KEY_CURRENCY
                or require_fresh_fx is not _ORIG_REQUIRE_FRESH_FX
                or not orders_fast_guard_ok(store)):
            record_fast_path('s6_pair_read_ctx', 'fallback.notionals_hooked')
            pn = program_notionals(store, snapshot, now)
            return pn, notional_values(pn, now), None
        ord_ver = store.orders_full_version()
        pver = self._probe_pairs()
        mver = self._probe_meta(_NOTIONALS_META_KEYS)
        if ord_ver is None or pver is None or mver is None:
            record_fast_path('s6_pair_read_ctx', 'fallback.notionals_unprobed')
            pn = program_notionals(store, snapshot, now)
            return pn, notional_values(pn, now), None
        nkey = (id(snapshot), snapshot.get('snapshot_version'), ord_ver, pver, mver, decimal_context_key())
        cached = self._notionals_cache.get(nkey)
        if cached is not None:
            pn, nv, coins, last_now = cached
            if now != last_now:
                fx_map = snapshot.get('external_fx', {})
                for coin in coins:
                    usd_value(dec(1), coin, fx_map, now, upper=True)
                self._notionals_cache[nkey] = (pn, nv, coins, now)
            record_fast_path('s6_pair_read_ctx', 'hit')
            return pn, nv, coins
        pn = program_notionals(store, snapshot, now)
        nv = notional_values(pn, now)
        coins = tuple(sorted({
            _fast_key_currency(k) for k in pn.get('notionals', ())
            if _fast_key_currency(k) not in NATIVE_USD
        }))
        if len(self._notionals_cache) >= 8:
            self._notionals_cache.clear()
        self._notionals_cache[nkey] = (pn, nv, coins, now)
        record_fast_path('s6_pair_read_ctx', 'miss')
        return pn, nv, coins

    def check_program_notionals(self, store, snapshot, now):
        """版本核验后复用 _require_external_income 中的 program_notionals + notional_values 只读校验。"""
        self.get_program_notionals_and_values(store, snapshot, now)

    def equity_check_key(self, limits_obj, snapshot, now):
        """计算 HardLimits._check_equity(persist_unchanged=False, return_details=True) 洁净复用的版本键。"""
        store = self.store
        if (limits_obj.store is not store
                or not method_unhooked(limits_obj, 'equities', _ORIG_HARD_LIMITS_EQUITIES)
                or not method_unhooked(limits_obj, 'liabilities', _ORIG_HARD_LIMITS_LIABILITIES)
                or not method_unhooked(limits_obj, 'check_equity', _ORIG_HARD_LIMITS_CHECK_EQUITY)
                or not method_unhooked(limits_obj, '_check_equity', _ORIG_HARD_LIMITS__CHECK_EQUITY)
                or not method_unhooked(limits_obj, '_record_zero_usdc_liabilities', _ORIG_HARD_LIMITS_RECORD_ZERO_USDC)
                or not method_unhooked(limits_obj, '_handle_external_liability_warning', _ORIG_HARD_LIMITS_HANDLE_EXT_WARN)
                or risk_settings is not _ORIG_RISK_SETTINGS
                or settings_module.risk_settings is not _ORIG_RISK_SETTINGS
                or require_program_proof is not _ORIG_REQUIRE_PROGRAM_PROOF
                or program_risk_module.require_program_proof is not _ORIG_REQUIRE_PROGRAM_PROOF
                or debt_attribution is not _ORIG_DEBT_ATTRIBUTION
                or require_fresh_fx is not _ORIG_REQUIRE_FRESH_FX
                or not orders_fast_guard_ok(store)
                or not method_unhooked(store, 'journal_fp_version', _ORIG_STORE_JOURNAL_FP_VERSION)):
            return None
        mver = self._probe_meta(_EQUITY_META_KEYS)
        ord_ver = store.orders_full_version()
        pver = self._probe_pairs()
        jfp = store.journal_fp_version()
        if mver is None or ord_ver is None or pver is None or jfp is None:
            return None
        return (
            id(limits_obj), limits_obj.program_scope, limits_obj.drop,
            id(snapshot), snapshot.get('snapshot_version'),
            mver, ord_ver, pver, jfp, day(now), decimal_context_key(),
        )

    def lookup_clean_equity(self, ekey, now):
        if ekey is None or self._equity_key != ekey or self._equity_res is None:
            return None
        breached, debts, loss = self._equity_res
        if loss is not None:
            cap_at = loss.get('captured_at', _MISSING)
            if cap_at is _MISSING or isinstance(cap_at, bool) or not (0 <= now - cap_at <= 10):
                self._equity_key = None
                self._equity_res = None
                return None
            if now != self._equity_fx_now:
                try:
                    require_fresh_fx(loss.get('external_fx', {}), now)
                except Exception:
                    self._equity_key = None
                    self._equity_res = None
                    return None
                self._equity_fx_now = now
        record_fast_path('s6_pair_read_ctx', 'hit')
        return (breached, copy.deepcopy(debts), loss)

    def store_clean_equity(self, ekey, res, now):
        if ekey is None:
            return
        self._equity_key = ekey
        self._equity_res = (res[0], copy.deepcopy(res[1]), res[2])
        self._equity_fx_now = now


@contextmanager
def pair_read_context(store, account_cache, clock):
    """S6 上下文管理器：在单次双腿/同门调用栈内启用版本核验的 PairReadCtx；支持嵌套复用，退出自动释放。"""
    if not fast_pair_read_ctx_enabled() or not isinstance(store, Store):
        yield None
        return
    prev = getattr(_PAIR_READ_CTX_TLS, 'current', None)
    if prev is not None and prev.store is store and prev.account_cache is account_cache:
        yield prev
        return
    ctx = PairReadCtx(store, account_cache, clock)
    _PAIR_READ_CTX_TLS.current = ctx
    try:
        yield ctx
    finally:
        _PAIR_READ_CTX_TLS.current = prev


def _read_meta(store, *, fallback=None):
    meta = getattr(store, 'cached_meta', store.meta)
    if os.environ.get('CROSSEX_OPTW_P2_FAST_REVIEW', '1') != '0':
        return getattr(store, 'meta_readonly', meta)
    return meta if fallback is None else fallback


def _exposure_fields(order):
    venue = 'bitget' if order['instrument']['market']['exchange'] == 'bitget' else 'crossex'
    key = '|'.join((venue, order['instrument']['symbol'], order['position_side']))
    filled = dec(order.get('filled', '0'))
    opening = not order['reduce_only']
    pending = opening and order['state'] in ('INTENT', 'SENT', 'ACK', 'UNKNOWN')
    limit = dec(order['price']) if opening else dec(0)
    upper = max(limit, dec(order.get('vwap') or 0)) if opening else dec(0)
    planned = dec(order['quantity']) if pending else filled
    return key, filled if opening else filled.copy_negate(), upper, pending, planned, filled, limit, order.get('pair_id'), order.get('leg'), opening, order.get('cid')


def _no_dup_pairs(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError('duplicate_json_key')
        out[k] = v
    return out


def _journal_exposure_impl(raw):
    order = json.loads(raw, object_pairs_hook=_no_dup_pairs, parse_float=str)
    if order.get('state') in ('SHADOW', 'UNSENT'):
        return None
    return _exposure_fields(order)


_journal_exposure_base = lru_cache(maxsize=512)(_journal_exposure_impl)
_journal_exposure_wide = lru_cache(maxsize=4608)(_journal_exposure_impl)


class _JournalExposureDispatcher:
    """按 CROSSEX_SEND_LATENCY_TRIM 动态切换 512 / 4608 两档 LRU（保持 parse_float=str 与重复键拒绝语义不变）。"""
    __slots__ = ()

    def __call__(self, raw):
        if send_latency_trim_enabled():
            return _journal_exposure_wide(raw)
        return _journal_exposure_base(raw)

    def cache_info(self):
        if send_latency_trim_enabled():
            return _journal_exposure_wide.cache_info()
        return _journal_exposure_base.cache_info()

    def cache_clear(self):
        _journal_exposure_base.cache_clear()
        _journal_exposure_wide.cache_clear()


_journal_exposure = _JournalExposureDispatcher()
_ORIG_JOURNAL_EXPOSURE = _journal_exposure


def _active_journal_exposure():
    """在 702 行循环外一次性解析当前生效的 C 级 LRU 句柄（若 _journal_exposure 被 hook 则原样透传）。"""
    if _journal_exposure is not _ORIG_JOURNAL_EXPOSURE:
        return _journal_exposure
    return _journal_exposure_wide if send_latency_trim_enabled() else _journal_exposure_base


class _ReadSnapshotWriteNeeded(Exception):
    """内部控制哨兵：B1/B4 单次 read_snapshot 只读快路径遇需写库分支时退出快照重跑原路径。"""


_S3B_PROCESS_DISABLED = False
_S3B_SHADOW_INTERVAL = 20
_S16_PROCESS_DISABLED = False
_S16_SHADOW_INTERVAL = 20


def _reset_s3b_process_state():
    """重置进程级 S3B 自降熔断锁（仅用于单元测试隔离）。"""
    global _S3B_PROCESS_DISABLED
    _S3B_PROCESS_DISABLED = False


def _reset_s16_process_state():
    """重置进程级 S16 自降熔断锁（仅用于单元测试隔离）。"""
    global _S16_PROCESS_DISABLED
    _S16_PROCESS_DISABLED = False


def _extract_usdc_order_grp_ts(o):
    """提取白名单 USDC 域订单的 (grp, ts_or_None)；非 USDC 域订单返回 (None, None)。"""
    try:
        grp = (o['instrument']['market']['exchange'].upper(), o['instrument'].get('spec', {}).get('quote'))
    except Exception:
        return None, None
    if grp not in PROGRAM_USDC_LIABILITY_GROUPS:
        return None, None
    return grp, valid_order_timestamp_ms(o)


class _UsdcOrderMsDeltaState:
    """S16 _usdc_max_order_ms O(1) 增量索引：仅收录白名单 USDC 域订单，变更前必先双桶清理。"""
    __slots__ = ('ver', 'cache_gen', 'store_db', 'by_cid', 'ts_by_grp', 'bad_by_grp', 'max_ms', 'frozen_bad')

    def __init__(self, ver, cache_gen, store_db):
        self.ver = ver
        self.cache_gen = cache_gen
        self.store_db = store_db
        self.by_cid = {}
        self.ts_by_grp = {}
        self.bad_by_grp = {}
        self.max_ms = {}
        self.frozen_bad = frozenset()

    def _remove_cid(self, cid, dirty_ts_grps):
        old_grp = self.by_cid.pop(cid, None)
        if old_grp is None:
            return False
        tmap = self.ts_by_grp.get(old_grp)
        if tmap is not None and cid in tmap:
            del tmap[cid]
            if not tmap:
                del self.ts_by_grp[old_grp]
            dirty_ts_grps.add(old_grp)
        bset = self.bad_by_grp.get(old_grp)
        if bset is not None and cid in bset:
            bset.discard(cid)
            if not bset:
                del self.bad_by_grp[old_grp]
        return True

    @classmethod
    def build(cls, ver, cache_gen, store_db, snap):
        state = cls(ver, cache_gen, store_db)
        for o in snap:
            grp, ts = _extract_usdc_order_grp_ts(o)
            if grp is None:
                continue
            cid = o.get('cid')
            if cid is None:
                continue
            state.by_cid[cid] = grp
            if ts is None:
                bset = state.bad_by_grp.get(grp)
                if bset is None:
                    bset = set()
                    state.bad_by_grp[grp] = bset
                bset.add(cid)
            else:
                tmap = state.ts_by_grp.get(grp)
                if tmap is None:
                    tmap = {}
                    state.ts_by_grp[grp] = tmap
                tmap[cid] = ts
                prev_ts = state.max_ms.get(grp)
                if prev_ts is None or ts > prev_ts:
                    state.max_ms[grp] = ts
        state.frozen_bad = frozenset(state.bad_by_grp)
        return state

    def apply_deltas(self, deltas, new_ver, new_gen):
        dirty_ts_grps = set()
        bad_changed = False
        for cid, rowid, _raw, frozen_row in deltas:
            if self._remove_cid(cid, dirty_ts_grps):
                bad_changed = True
            if rowid is None or frozen_row is None:
                continue
            grp, ts = _extract_usdc_order_grp_ts(frozen_row)
            if grp is None:
                continue
            self.by_cid[cid] = grp
            if ts is None:
                bset = self.bad_by_grp.get(grp)
                if bset is None:
                    bset = set()
                    self.bad_by_grp[grp] = bset
                bset.add(cid)
                bad_changed = True
            else:
                tmap = self.ts_by_grp.get(grp)
                if tmap is None:
                    tmap = {}
                    self.ts_by_grp[grp] = tmap
                tmap[cid] = ts
                dirty_ts_grps.add(grp)
        for grp in dirty_ts_grps:
            tmap = self.ts_by_grp.get(grp)
            if not tmap:
                self.max_ms.pop(grp, None)
            else:
                self.max_ms[grp] = max(tmap.values())
        if bad_changed:
            self.frozen_bad = frozenset(self.bad_by_grp)
        self.ver = new_ver
        self.cache_gen = new_gen


def _od_upsert_ordered(od, key, rowid, payload):
    """按 rowid 升序维护 OrderedDict：原地同 rowid O(1) 更新，递增 rowid O(1) 追加，乱序保序重排。"""
    existing = od.get(key)
    if existing is not None:
        if existing[0] == rowid:
            od[key] = (rowid, *payload)
            return
        del od[key]
    if not od or rowid > next(reversed(od.values()))[0]:
        od[key] = (rowid, *payload)
        return
    od[key] = (rowid, *payload)
    items = sorted(od.items(), key=lambda kv: kv[1][0])
    od.clear()
    od.update(items)


class _ExposureIncrementalIndex:
    """S3B 有序增量敞口折叠索引：维护 by_cid / by_pos_key(OrderedDict 按 rowid 升序) / positions / pending_by_cid / opening_by_pair。"""
    __slots__ = (
        'ver', 'cache_gen', 'dec_ctx',
        'by_cid', 'by_pos_key', 'positions', 'pending_by_cid', 'opening_by_pair',
    )

    def __init__(self, ver, cache_gen, dec_ctx):
        self.ver = ver
        self.cache_gen = cache_gen
        self.dec_ctx = dec_ctx
        self.by_cid = {}
        self.by_pos_key = {}
        self.positions = {}
        self.pending_by_cid = OrderedDict()
        self.opening_by_pair = {}

    def _recompute_pos_key(self, pos_key):
        entries = self.by_pos_key.get(pos_key)
        if not entries:
            self.by_pos_key.pop(pos_key, None)
            self.positions.pop(pos_key, None)
            return
        zero = dec(0)
        qty = zero
        price = zero
        for _rowid, delta, upper in entries.values():
            qty = qty + delta
            price = max(price, upper)
        self.positions[pos_key] = (qty, price)

    def _remove_cid(self, cid, dirty_pos_keys):
        prev = self.by_cid.pop(cid, None)
        if prev is None:
            return
        old_pos_key, old_pair_id = prev
        pos_od = self.by_pos_key.get(old_pos_key)
        if pos_od is not None:
            pos_od.pop(cid, None)
            dirty_pos_keys.add(old_pos_key)
        self.pending_by_cid.pop(cid, None)
        if old_pair_id is not None:
            pair_od = self.opening_by_pair.get(old_pair_id)
            if pair_od is not None:
                pair_od.pop(cid, None)
                if not pair_od:
                    del self.opening_by_pair[old_pair_id]

    def _upsert_decoded(self, cid, rowid, fields, dirty_pos_keys):
        if fields is None:
            self._remove_cid(cid, dirty_pos_keys)
            return
        key, delta, upper, is_pending, planned, filled, limit, pair_id, leg, opening, ocid = fields
        prev = self.by_cid.get(cid)
        if prev is not None:
            old_pos_key, old_pair_id = prev
            if old_pos_key != key:
                old_od = self.by_pos_key.get(old_pos_key)
                if old_od is not None:
                    old_od.pop(cid, None)
                dirty_pos_keys.add(old_pos_key)
            if old_pair_id is not None and (not opening or old_pair_id != pair_id):
                old_pod = self.opening_by_pair.get(old_pair_id)
                if old_pod is not None:
                    old_pod.pop(cid, None)
                    if not old_pod:
                        del self.opening_by_pair[old_pair_id]
        pos_od = self.by_pos_key.get(key)
        if pos_od is None:
            pos_od = OrderedDict()
            self.by_pos_key[key] = pos_od
        _od_upsert_ordered(pos_od, cid, rowid, (delta, upper))
        dirty_pos_keys.add(key)
        zero = dec(0)
        if is_pending:
            rem = max(zero, planned - filled) * limit
            if rem:
                _od_upsert_ordered(self.pending_by_cid, cid, rowid, ((ocid, key, rem),))
            else:
                self.pending_by_cid.pop(cid, None)
        else:
            self.pending_by_cid.pop(cid, None)
        if opening and pair_id is not None:
            pod = self.opening_by_pair.get(pair_id)
            if pod is None:
                pod = OrderedDict()
                self.opening_by_pair[pair_id] = pod
            _od_upsert_ordered(pod, cid, rowid, (leg, planned))
            self.by_cid[cid] = (key, pair_id)
        else:
            self.by_cid[cid] = (key, None)

    def apply_decoded_changes(self, decoded_changes, new_ver, new_cache_gen):
        """在全部 delta 完成严格解码后再一次性提交索引变更；异常前置抛错零半写污染。"""
        dirty = set()
        for cid, rowid, fields in decoded_changes:
            if rowid is None or fields is None:
                self._remove_cid(cid, dirty)
            else:
                self._upsert_decoded(cid, rowid, fields, dirty)
        for pos_key in dirty:
            self._recompute_pos_key(pos_key)
        self.ver = new_ver
        self.cache_gen = new_cache_gen

    @classmethod
    def build_from_raw_rows(cls, ver, cache_gen, dec_ctx, rowid_raw_rows, decode_fn):
        """全量解码构建全新索引：若任意行抛 duplicate_json_key 等异常，直接向上传播零状态泄漏。"""
        idx = cls(ver, cache_gen, dec_ctx)
        zero = dec(0)
        for cid, rowid, raw_str in rowid_raw_rows:
            fields = decode_fn(raw_str)
            if fields is None:
                continue
            key, delta, upper, is_pending, planned, filled, limit, pair_id, leg, opening, ocid = fields
            pos_od = idx.by_pos_key.get(key)
            if pos_od is None:
                pos_od = OrderedDict()
                idx.by_pos_key[key] = pos_od
            pos_od[cid] = (rowid, delta, upper)
            qty, price = idx.positions.get(key, (zero, zero))
            idx.positions[key] = (qty + delta, max(price, upper))
            if is_pending:
                rem = max(zero, planned - filled) * limit
                if rem:
                    idx.pending_by_cid[cid] = (rowid, (ocid, key, rem))
            if opening and pair_id is not None:
                pod = idx.opening_by_pair.get(pair_id)
                if pod is None:
                    pod = OrderedDict()
                    idx.opening_by_pair[pair_id] = pod
                pod[cid] = (rowid, leg, planned)
                idx.by_cid[cid] = (key, pair_id)
            else:
                idx.by_cid[cid] = (key, None)
        return idx

    def snapshot_for_reservations(self, reservations, overrides_by_cid=None):
        if not overrides_by_cid:
            positions = dict(self.positions)
            pending_items = [item for _, item in self.pending_by_cid.values()]
            covered = {}
            if reservations:
                zero = dec(0)
                for pid in reservations:
                    pod = self.opening_by_pair.get(pid)
                    if not pod:
                        continue
                    for _rowid, leg, planned in pod.values():
                        alloc = (pid, leg)
                        covered[alloc] = covered.get(alloc, zero) + planned
            return positions, pending_items, covered

        # S15 零内部突变纯读投影（不修改 self 任何字段）
        zero = dec(0)
        positions = dict(self.positions)
        dirty_pos_keys = set()
        ov_by_pos_key = {}
        ov_pending = {}
        ov_opening_by_pair = {}
        for cid, (ov_rowid, fields) in overrides_by_cid.items():
            prev = self.by_cid.get(cid)
            old_pk = prev[0] if prev is not None else None
            if old_pk is not None:
                dirty_pos_keys.add(old_pk)
            if fields is None:
                if old_pk is not None:
                    ov_by_pos_key.setdefault(old_pk, {})[cid] = None
                ov_pending[cid] = None
                continue
            key, delta, upper, is_pending, planned, filled, limit, pair_id, leg, opening, ocid = fields
            dirty_pos_keys.add(key)
            if old_pk is not None and old_pk != key:
                ov_by_pos_key.setdefault(old_pk, {})[cid] = None
            ov_by_pos_key.setdefault(key, {})[cid] = (ov_rowid, delta, upper)
            if is_pending:
                rem = max(zero, planned - filled) * limit
                if rem:
                    ov_pending[cid] = (ov_rowid, (ocid, key, rem))
                else:
                    ov_pending[cid] = None
            else:
                ov_pending[cid] = None
            if opening and pair_id is not None and reservations and pair_id in reservations:
                ov_opening_by_pair.setdefault(pair_id, []).append((cid, ov_rowid, leg, planned))

        # 1) positions：仅对受影响 dirty_pos_keys（通常 <=2）按 rowid 升序精确重算 (sum(delta), max(upper))
        for pk in dirty_pos_keys:
            repl_map = ov_by_pos_key.get(pk, {})
            base_od = self.by_pos_key.get(pk)
            qty = zero
            price = zero
            any_row = False
            added = [
                (r_cid, entry[0], entry[1], entry[2])
                for r_cid, entry in repl_map.items()
                if entry is not None and (base_od is None or r_cid not in base_od)
            ]
            if added:
                added.sort(key=lambda x: x[1])
            add_idx = 0
            n_add = len(added)
            if base_od:
                for b_cid, (b_rowid, b_delta, b_upper) in base_od.items():
                    while add_idx < n_add and added[add_idx][1] < b_rowid:
                        _, _, a_delta, a_upper = added[add_idx]
                        qty = qty + a_delta
                        price = max(price, a_upper)
                        any_row = True
                        add_idx += 1
                    if b_cid in repl_map:
                        ov_e = repl_map[b_cid]
                        if ov_e is not None:
                            qty = qty + ov_e[1]
                            price = max(price, ov_e[2])
                            any_row = True
                    else:
                        qty = qty + b_delta
                        price = max(price, b_upper)
                        any_row = True
            while add_idx < n_add:
                _, _, a_delta, a_upper = added[add_idx]
                qty = qty + a_delta
                price = max(price, a_upper)
                any_row = True
                add_idx += 1
            if any_row:
                positions[pk] = (qty, price)
            else:
                positions.pop(pk, None)

        # 2) pending_items (P1-4)：剥离 pending_by_cid 外层 rowid，单趟有序归并输出纯 3 元组 (ocid, key, rem)
        new_pending = [
            (ov_e[0], ov_e[1])
            for cid, ov_e in ov_pending.items()
            if ov_e is not None and cid not in self.pending_by_cid
        ]
        if new_pending:
            new_pending.sort(key=lambda x: x[0])
        np_idx = 0
        n_np = len(new_pending)
        pending_items = []
        for p_cid, (p_rowid, p_item) in self.pending_by_cid.items():
            while np_idx < n_np and new_pending[np_idx][0] < p_rowid:
                pending_items.append(new_pending[np_idx][1])
                np_idx += 1
            if p_cid in ov_pending:
                ov_e = ov_pending[p_cid]
                if ov_e is not None:
                    pending_items.append(ov_e[1])
            else:
                pending_items.append(p_item)
        while np_idx < n_np:
            pending_items.append(new_pending[np_idx][1])
            np_idx += 1

        # 3) covered (P1-4 / P2-RT3)：跳过 overrides_by_cid 中 cid 的旧值，并与覆写新 planned 按 rowid 升序单趟归并（杜绝双计与 ROUND_CEILING 非结合律 1 ULP 漂移）
        covered = {}
        if reservations:
            for pid in reservations:
                pod = self.opening_by_pair.get(pid)
                ov_list = ov_opening_by_pair.get(pid)
                if ov_list:
                    ov_sorted = sorted(ov_list, key=lambda x: x[1])
                else:
                    ov_sorted = ()
                ov_idx = 0
                n_ov = len(ov_sorted)
                if pod:
                    for c_cid, (c_rowid, leg, planned) in pod.items():
                        while ov_idx < n_ov and ov_sorted[ov_idx][1] < c_rowid:
                            _, _, o_leg, o_planned = ov_sorted[ov_idx]
                            alloc = (pid, o_leg)
                            covered[alloc] = covered.get(alloc, zero) + o_planned
                            ov_idx += 1
                        if c_cid in overrides_by_cid:
                            continue
                        alloc = (pid, leg)
                        covered[alloc] = covered.get(alloc, zero) + planned
                while ov_idx < n_ov:
                    _, _, o_leg, o_planned = ov_sorted[ov_idx]
                    alloc = (pid, o_leg)
                    covered[alloc] = covered.get(alloc, zero) + o_planned
                    ov_idx += 1
        return positions, pending_items, covered


MAX_LEG_USD = dec('150')
MAX_TOTAL_USD = dec('600')
MAX_EQUITY_DROP_USD = dec('150')
DEFAULT_VAR = '/home/ubuntu/wubin/crossex-exec/var'
DEFAULT_ENV = '/home/ubuntu/wubin/crossex-exec/crossex-exec.env'
_MISSING = MISSING
_PROOF_META_KEYS = (
    'account_snapshot_version',
    'external_attribution_revision',
    'equity_baseline_revision',
    'external_income',
    'program_funding_ownership',
)
_CERT_META_KEYS = _PROOF_META_KEYS + (
    'external_liability_allowances',
    'account_equity_baseline',
    'runtime_config',
    'program_crash_claims',
    USDC_LIABILITY_ZERO_KEY,
    'external_contracts',
    'program_funding_baseline',
    'program_verified_history',
    'risk_pnl_baseline',
)


@contextmanager
def _commit_on_error(store, stops=None):
    """确保阻断债锁与止损停机写入先提交再重抛下游异常；若提交自身失败则恢复 stops.dirty。"""
    if not hasattr(store, 'transaction'):
        yield
        return
    refusal = None
    try:
        with store.transaction():
            try:
                yield
            except Exception as error:
                refusal = error
    except BaseException:
        if stops is not None:
            stops.dirty = True
        raise
    if refusal is not None:
        raise refusal


def _external_liability_prior(store):
    """Warning history is optional; corrupt history must never stop risk checks."""
    try:
        meta = _read_meta(store)
        active = meta('external_liability_active', False)
        if type(active) is not bool:
            raise ValueError('invalid_external_liability_active')
        prior = store.meta('external_liability_status', []) if active else []
        if not isinstance(prior,list):
            raise ValueError('invalid_external_liability_status')
        crossed=set()
        for row in prior:
            if (not isinstance(row,list) or len(row) not in (3,5)
                    or not all(isinstance(v,str) and v for v in row[:3])):
                raise ValueError('invalid_external_liability_status')
            if len(row)==5:
                if not isinstance(row[3],str) or dec(row[3])<=0 or type(row[4]) is not bool:
                    raise ValueError('invalid_external_liability_status')
                if row[4]:
                    crossed.add(tuple(row[:4]))
        return active,crossed
    except Exception:
        return False,set()


class HardLimits:
    def __init__(self,store,snapshot,config=None,alert=None,clock=time.time,*,stops=None):
        self.store,self.snapshot=store,snapshot
        self._store_cache_owner = (store, getattr(store, 'db', None))
        self.clock=clock
        self.alert=alert
        self._default_stops = stops is None and not alert
        self.stops=stops if stops is not None else (None if alert else StopLocks(store))
        self.lock=store.lock
        self._last_equity_halt=None
        self._program_scope_cache=None
        self._usdc_order_ms_cache=None
        self._usdc_order_ms_delta=None
        self._s16_call_count=0
        self._exposure_order_cache=None
        self._exposure_full_cache=None
        self._exposure_inc_index=None
        self._s3b_call_count=0
        self._allow_ro_snap_write_abort=False
        self._active_fx_coins=None
        self._last_reserved_proof=None
        self._open_certs={}
        self._orders_clean_ver=None
        self._pairs_clean_ver=None
        self._active_pairs_res_cache=None
        self._override_books=None
        self._override_intents_tls=threading.local()
        self._defer_ext_warn_tls=threading.local()
        self.deploy_ceilings = deployment_ceilings(config)
        config=config or {}
        self.scope=config.get('CROSSEX_RISK_SCOPE','program')
        if self.scope not in ('program','dedicated_account'):
            raise ValueError('risk_scope_invalid')
        def lowered(name,ceiling):
            value=dec(config.get(name,ceiling))
            if not 0<value<=ceiling:
                raise ValueError('hard_limit_config_invalid')
            return value
        self.leg=lowered('CROSSEX_MAX_LEG_USD',MAX_LEG_USD)
        self.total=lowered('CROSSEX_MAX_TOTAL_USD',MAX_TOTAL_USD)
        self.drop=lowered('CROSSEX_MAX_EQUITY_DROP_USD',MAX_EQUITY_DROP_USD)

    def check_deployment_config(self, values) -> None:
        if deployment_ceiling_breaches(values, self.deploy_ceilings):
            raise ValueError('deployment_cap_exceeded')

    def _sync_store_caches(self):
        owner = (self.store, getattr(self.store, 'db', None))
        if owner != self._store_cache_owner:
            self._program_scope_cache = self._usdc_order_ms_cache = None
            self._usdc_order_ms_delta = None
            self._exposure_order_cache = self._exposure_full_cache = None
            self._exposure_inc_index = None
            self._active_pairs_res_cache = None
            self._orders_clean_ver = self._pairs_clean_ver = None
            self._open_certs.clear()
            self._last_reserved_proof = None
            self._last_equity_halt = None
            if self.store is not self._store_cache_owner[0]:
                self.lock = self.store.lock
                if self._default_stops:
                    self.stops = StopLocks(self.store)
            self._store_cache_owner = owner

    @property
    def program_scope(self):
        self._sync_store_caches()
        # Explicit legacy dedicated-account mode is stricter and only applicable
        # without an external registry. It cannot disable shared-account proof.
        if self.scope == 'program':
            return True
        if hasattr(self.store, 'meta_if_changed'):
            cached = self._program_scope_cache
            known_rev = cached[1] if cached is not None and cached[0] is self.store else None
            rev, rows, changed = self.store.meta_if_changed('external_contracts', known_rev, {})
            if rev is not None and not changed:
                return cached[2]
            present = bool(rows)
            if rev is not None:
                self._program_scope_cache = (self.store, rev, present)
            return present
        return bool(_read_meta(self.store)('external_contracts', {}))

    def liabilities(self,snapshot):
        return (debt_attribution(self.store,snapshot,self.clock()) if self.program_scope
                else dict(external=[],blocking=snapshot['liabilities']))

    def equities(self,snapshot):
        return {v:str(dec(snapshot['equity_by_venue'][v])) for v in ('crossex','bitget')}

    def initialize(self,snapshot):
        equities=self.equities(snapshot)
        if self.store.meta('account_equity_baseline') is None:
            if next(self.store.iter_orders(exclude_states=('SHADOW','UNSENT','INTENT')),None) is not None:
                raise ValueError('account_baseline_missing_with_history')
            self.store.set_meta('account_equity_baseline',equities)
        self.store.event('STARTUP_EQUITY',dict(current=equities,baseline=self.store.meta('account_equity_baseline')))
        self.check_equity(snapshot)

    def _usdc_max_order_ms(self):
        """单趟统计各白名单 USDC 域最新非影子订单毫秒戳，按 (exchange, quote) 隔离损坏时间戳，绝不因单市场坏数据阻塞另一市场锚点推进。"""
        if fast_orders_aux_delta_enabled():
            global _S16_PROCESS_DISABLED
            if _S16_PROCESS_DISABLED:
                record_fast_path('s16_usdc_order_ms_delta', 'fallback.process_disabled')
            elif not (orders_fast_guard_ok(self.store)
                      and method_unhooked(self.store, 'orders_delta_since', _ORIG_STORE_ORDERS_DELTA_SINCE)
                      and valid_order_timestamp_ms is _ORIG_VALID_ORDER_TIMESTAMP_MS
                      and program_risk_module.valid_order_timestamp_ms is _ORIG_VALID_ORDER_TIMESTAMP_MS):
                record_fast_path('s16_usdc_order_ms_delta', 'fallback.hooked')
            else:
                # P1-5: 全程在 self.store.lock 下操作增量状态，彻底消除无锁原地突变竞态
                with self.store.lock:
                    self._sync_store_caches()
                    store_db = getattr(self.store, 'db', None)
                    prev = self._usdc_order_ms_delta
                    if prev is not None and prev.store_db is not store_db:
                        prev = None
                    from_ver = prev.ver if prev is not None else None
                    from_gen = prev.cache_gen if prev is not None else None
                    cur_ver, cur_gen, deltas, _rowid_raw_rows, snap = self.store.orders_delta_since(from_ver, from_gen)
                    if cur_ver is None:
                        record_fast_path('s16_usdc_order_ms_delta', 'fallback.cache_unavailable')
                    else:
                        can_commit = can_commit_orders_delta(
                            self.store, cur_ver, prev.ver if prev is not None else None,
                            allow_clean_prewrite=True,
                        )
                        state_used = None
                        was_incremental = False
                        if deltas is not None and prev is not None:
                            if not deltas:
                                state_used = prev
                                was_incremental = True
                            elif can_commit:
                                prev.apply_deltas(deltas, cur_ver, cur_gen)
                                state_used = prev
                                was_incremental = True
                            else:
                                record_fast_path('s16_usdc_order_ms_delta', 'fallback.write_txn_delta')
                        elif snap is not None:
                            new_state = _UsdcOrderMsDeltaState.build(cur_ver, cur_gen, store_db, snap)
                            if can_commit:
                                self._usdc_order_ms_delta = new_state
                            state_used = new_state
                        if state_used is not None:
                            self._s16_call_count += 1
                            if was_incremental:
                                record_fast_path('s16_usdc_order_ms_delta', 'hit')
                            else:
                                record_fast_path('s16_usdc_order_ms_delta', 'rebuild')
                            if was_incremental and self._s16_call_count % _S16_SHADOW_INTERVAL == 0:
                                ref_max = {}
                                ref_bad = set()
                                for o in self.store.iter_orders_readonly(exclude_states=('SHADOW', 'UNSENT')):
                                    r_grp, r_ts = _extract_usdc_order_grp_ts(o)
                                    if r_grp is None:
                                        continue
                                    if r_ts is None:
                                        ref_bad.add(r_grp)
                                        continue
                                    prev_r = ref_max.get(r_grp)
                                    if prev_r is None or r_ts > prev_r:
                                        ref_max[r_grp] = r_ts
                                ref_frozen_bad = frozenset(ref_bad)
                                if state_used.max_ms != ref_max or state_used.frozen_bad != ref_frozen_bad:
                                    _S16_PROCESS_DISABLED = True
                                    self._usdc_order_ms_delta = None
                                    record_fast_path('s16_usdc_order_ms_delta', 'fallback.shadow_mismatch_disabled')
                                    logging.getLogger(__name__).error(
                                        's16_usdc_order_ms_delta_shadow_mismatch_disabled ver=%s', cur_ver,
                                    )
                                    try:
                                        self.store.defer_event(
                                            'USDC_ORDER_MS_DELTA_SHADOW_MISMATCH',
                                            dict(ver=list(cur_ver)),
                                        )
                                    except Exception:
                                        pass
                                    return dict(ref_max), ref_frozen_bad
                            return dict(state_used.max_ms), state_used.frozen_bad
        trim_on = send_latency_trim_enabled()
        if trim_on:
            self._sync_store_caches()
        use_full = (
            trim_on
            and stage1_perf_fast_path_enabled()
            and orders_fast_guard_ok(self.store)
        )
        if use_full:
            ver = self.store.orders_full_version()
            ver_key = ('full', ver) if ver is not None else None
        else:
            ver = (self.store.orders_version()
                   if hasattr(self.store, 'orders_version')
                   and method_unhooked(self.store, 'iter_orders', _ORIG_STORE_ITER_ORDERS)
                   else None)
            ver_key = ('ord', ver) if ver is not None else None
        if ver_key is not None and self._usdc_order_ms_cache is not None and self._usdc_order_ms_cache[0] == ver_key:
            return dict(self._usdc_order_ms_cache[1]), self._usdc_order_ms_cache[2]
        max_ms = {}
        bad_groups = set()
        rows = (self.store.iter_orders_readonly(exclude_states=('SHADOW', 'UNSENT'))
                if use_full
                else self.store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
        for o in rows:
            try:
                grp = (o['instrument']['market']['exchange'].upper(), o['instrument'].get('spec', {}).get('quote'))
            except Exception:
                continue
            if grp not in PROGRAM_USDC_LIABILITY_GROUPS:
                continue
            ts = valid_order_timestamp_ms(o)
            if ts is None:
                bad_groups.add(grp)
                continue
            prev_ts = max_ms.get(grp)
            if prev_ts is None or ts > prev_ts:
                max_ms[grp] = ts
        frozen_bad = frozenset(bad_groups)
        if ver_key is not None:
            if use_full:
                with self.store.lock:
                    if (getattr(self.store, '_read_snapshot_depth', 0) == 0
                            and self.store.orders_full_version() == ver):
                        prev = self._usdc_order_ms_cache
                        should_store = True
                        if (prev is not None and prev[0][0] == 'full'
                                and prev[0][1][1:] == ver[1:] and prev[0][1][0] > ver[0]):
                            should_store = False
                        if should_store:
                            self._usdc_order_ms_cache = (ver_key, dict(max_ms), frozen_bad)
            elif self.store.orders_version() == ver:
                self._usdc_order_ms_cache = (ver_key, dict(max_ms), frozen_bad)
        return max_ms, frozen_bad

    def _record_zero_usdc_liabilities(self, snapshot):
        """当白名单 USDC 域被明确观测到零负债时，按组隔离并在短写事务内单调合并锚点，绝不覆盖另一连接的并发推进。"""
        self._sync_store_caches()
        if not self.program_scope:
            return
        try:
            assets = snapshot.get('raw_accounts', {}).get('crossex', {}).get('assets')
            if not isinstance(assets, list):
                return
            captured = snapshot.get('captured_at')
            stamp = float(captured) if type(captured) in (int, float) and math.isfinite(captured) else float(self.clock())
            liab_groups = {
                (d.get('exchange_type'), d.get('coin'))
                for d in snapshot.get('liabilities', ())
                if d.get('route') == 'crossex'
            }
            meta = _read_meta(self.store)
            anchors = dict(meta(USDC_LIABILITY_ZERO_KEY, {}) or {})
        except Exception:
            return
        max_ms = bad_groups = None
        updates = {}
        for grp in PROGRAM_USDC_LIABILITY_GROUPS:
            if grp in liab_groups:
                continue
            try:
                matched = [a for a in assets if (a.get('exchange_type'), a.get('coin')) == grp]
                if len(matched) == 1 and dec(matched[0].get('liability', 0)) == 0:
                    key = f"{grp[0]}|{grp[1]}"
                    prev = anchors.get(key)
                    if prev is None:
                        updates[key] = stamp
                    elif prev < stamp:
                        if max_ms is None:
                            max_ms, bad_groups = self._usdc_max_order_ms()
                        if grp in bad_groups:
                            updates[key] = stamp
                        else:
                            latest = max_ms.get(grp)
                            if latest is not None and latest > prev * 1000:
                                updates[key] = stamp
            except Exception:
                continue
        if updates:
            if (self._allow_ro_snap_write_abort
                    and isinstance(self.store, Store)
                    and self.store._in_clean_read_snapshot()):
                raise _ReadSnapshotWriteNeeded()
            try:
                tx = self.store.transaction() if hasattr(self.store, 'transaction') else nullcontext()
                with tx:
                    fresh = dict(self.store.meta(USDC_LIABILITY_ZERO_KEY, {}) or {})
                    wrote = False
                    for key, new_stamp in updates.items():
                        cur = fresh.get(key)
                        if cur is None or new_stamp > cur:
                            fresh[key] = new_stamp
                            wrote = True
                    if wrote:
                        self.store.set_meta(USDC_LIABILITY_ZERO_KEY, fresh)
            except Exception:
                pass

    def _stops_owner(self):
        return (self.stops if self.stops is not None
                else getattr(getattr(self.alert, '__self__', None), 'stops', None))

    def check_equity(self,snapshot,*,persist_unchanged=True):
        self._sync_store_caches()
        with self.lock:
            self._sync_store_caches()
            return self._check_equity(snapshot,persist_unchanged=persist_unchanged)

    def check_equity_details(self, snapshot, *, persist_unchanged=True, _readonly_loss=False):
        """Return equity evidence with a token only when the journal stayed unchanged."""
        self._sync_store_caches()
        with self.lock:
            self._sync_store_caches()
            before = None
            try:
                if method_unhooked(self.store, 'mutation_token', _ORIG_STORE_MUTATION_TOKEN):
                    before = self.store.mutation_token()
            except Exception:
                pass
            breached, debts, loss = self._check_equity(
                snapshot, persist_unchanged=persist_unchanged, return_details=True)
            after = None
            if (not breached and before is not None
                    and method_unhooked(self.store, 'mutation_token', _ORIG_STORE_MUTATION_TOKEN)):
                try:
                    after = self.store.mutation_token()
                except Exception:
                    pass
            if after is None or after != before:
                loss = after = None
            return breached, copy.deepcopy(debts), loss if _readonly_loss else copy.deepcopy(loss), after

    def _persist_equity_halt(self, snapshot, breached, *, equities=None, baseline=None, loss=None, persist_unchanged=True):
        meta = getattr(self.store, 'cached_meta', self.store.meta)
        if equities is None:
            equities = self.equities(snapshot)
        if baseline is None:
            baseline = meta('account_equity_baseline')
        tx = _commit_on_error(self.store, self._stops_owner()) if not persist_unchanged else nullcontext()
        new_halt = None
        with tx:
            if self.store.meta('state') != 'HALTED':
                self.store.set_meta('state', 'HALTING')
                self.store.set_meta('halt_reason', 'account_equity_drop')
            values = dict(venues=breached, current=dict(equities), baseline=copy.deepcopy(baseline))
            if loss:
                values.update(scope='program', program_total=loss['program_total'], snapshot_version=loss['snapshot_version'])
            if self.alert:
                self.alert('account_equity_drop', details=values, event_kind='EQUITY_HALT')
            else:
                if values != self._last_equity_halt:
                    new_halt = copy.deepcopy(values)
                    self.store.event('EQUITY_HALT', values)
                self.stops.add('account_equity_drop')
        if new_halt is not None:
            self._last_equity_halt = new_halt

    @contextmanager
    def _defer_external_liability_warnings(self):
        tls = getattr(self, '_defer_ext_warn_tls', None)
        if tls is None:
            tls = threading.local()
            self._defer_ext_warn_tls = tls
        prev = getattr(tls, 'sink', None)
        deferred = []
        tls.sink = deferred
        try:
            yield deferred
        finally:
            tls.sink = prev

    def _handle_external_liability_warning(self, debts):
        try:
            previous,crossed=_external_liability_prior(self.store)
            if debts['external']:
                from .alerts import emit
                try:
                    status=[]
                    for row in debts['external']:
                        state=[row['route'],row['exchange_type'],row['coin']]
                        if 'allowance_cap' in row:
                            cap,amount=dec(row['allowance_cap']),dec(row['liability'])
                            state.append(row['allowance_cap'])
                            # Multiplication by a one-digit integer needs at most
                            # one extra digit, regardless of the ambient context.
                            with localcontext() as context:
                                context.prec=max(len(cap.as_tuple().digits),len(amount.as_tuple().digits))+1
                                context.Emax,context.Emin,context.clamp=MAX_EMAX,MIN_EMIN,0
                                above=amount*5>cap*4
                            # Warn once on the first >80% crossing for this active cap;
                            # small oscillations around the threshold do not re-arm it.
                            state.append(tuple(state) in crossed or above)
                        status.append(state)
                    status.sort()
                    allowance_only=all('allowance_cap' in row for row in debts['external'])
                except Exception:
                    # A failed noise-reduction calculation means warn again, never
                    # skip the blocking, equity or subsequent margin protections.
                    previous,status,allowance_only=False,None,False
                emit(self.store,self.clock,'external_liability',{'assets':copy.deepcopy(debts['external'])},
                     event_kind='EXTERNAL_LIABILITY',status=status,new_incident=not previous,
                     active_key='external_liability_active',
                     repeat_after=None if allowance_only else 3600,status_key='external_liability_status',
                     retry_on_failure=True,
                     sink=getattr(getattr(self.alert,'__self__',None),'alert_sink',None))
            elif previous:
                with self.store.transaction():
                    self.store.set_meta('external_liability_active',False)
                    self.store.set_meta('external_liability_status',[])
                    self.store.event('EXTERNAL_LIABILITY_CLEARED')
        except Exception as error:
            # Warning persistence and delivery are never prerequisites for debt
            # locks, equity halts or the caller's subsequent margin protection.
            try:
                self.store.event('ALERT_INTERNAL_ERROR',dict(reason='external_liability',
                                                           error_kind=type(error).__name__))
            except Exception:
                pass

    def _check_equity(self,snapshot,*,persist_unchanged=True,return_details=False):
        pctx = active_pair_read_ctx(self.store) if (not persist_unchanged and return_details) else None
        ekey = None
        if pctx is not None:
            now0 = self.clock()
            ekey = pctx.equity_check_key(self, snapshot, now0)
            cached_eq = pctx.lookup_clean_equity(ekey, now0)
            if cached_eq is not None:
                return cached_eq
        meta = _read_meta(self.store)
        equities=self.equities(snapshot)
        baseline=meta('account_equity_baseline')
        if baseline is None:
            raise ValueError('account_baseline_missing')
        snap_liabs=snapshot['liabilities']
        snap_ver=snapshot.get('snapshot_version')
        wrote_meta = False
        in_ro_abort = (
            not persist_unchanged
            and self._allow_ro_snap_write_abort
            and isinstance(self.store, Store)
            and self.store._in_clean_read_snapshot()
        )
        if persist_unchanged:
            wrote_meta = True
            self.store.set_meta('account_equity_current',dict(equities))
            self.store.set_meta('liabilities',copy.deepcopy(snap_liabs))
            self._record_zero_usdc_liabilities(snapshot)
            debts=self.liabilities(snapshot)
            self.store.set_meta('liability_attribution',dict(copy.deepcopy(debts),snapshot_version=snap_ver,at=self.clock()))
        else:
            self._record_zero_usdc_liabilities(snapshot)
            cur_eq=meta('account_equity_current',_MISSING)
            cur_liab=meta('liabilities',_MISSING)
            eq_changed=cur_eq!=equities
            liab_changed=cur_liab!=snap_liabs
            try:
                debts=self.liabilities(snapshot)
            except _ReadSnapshotWriteNeeded:
                raise
            except BaseException:
                if eq_changed or liab_changed:
                    if in_ro_abort:
                        raise _ReadSnapshotWriteNeeded()
                    with _commit_on_error(self.store):
                        if eq_changed:
                            self.store.set_meta('account_equity_current',dict(equities))
                        if liab_changed:
                            self.store.set_meta('liabilities',copy.deepcopy(snap_liabs))
                raise
            cur_attr=meta('liability_attribution',_MISSING)
            expected_attr=dict(debts,snapshot_version=snap_ver)
            attr_same=(isinstance(cur_attr,dict)
                       and set(cur_attr.keys())==set(expected_attr.keys())|{'at'}
                       and type(cur_attr.get('at')) in (int,float)
                       and math.isfinite(cur_attr['at'])
                       and all(cur_attr.get(k)==v for k,v in expected_attr.items()))
            if eq_changed or liab_changed or not attr_same:
                if in_ro_abort:
                    raise _ReadSnapshotWriteNeeded()
                wrote_meta = True
                tx=self.store.transaction() if hasattr(self.store,'transaction') else nullcontext()
                with tx:
                    if eq_changed:
                        self.store.set_meta('account_equity_current',dict(equities))
                    if liab_changed:
                        self.store.set_meta('liabilities',copy.deepcopy(snap_liabs))
                    if not attr_same:
                        self.store.set_meta('liability_attribution',dict(copy.deepcopy(expected_attr),at=self.clock()))
        defer_warn = getattr(getattr(self, '_defer_ext_warn_tls', None), 'sink', None)
        if defer_warn is not None:
            need_warn = bool(debts['external'])
            if not need_warn:
                try:
                    need_warn = _read_meta(self.store)('external_liability_active', False) is True
                except Exception:
                    need_warn = True
            if need_warn:
                defer_warn.append(copy.deepcopy(debts))
        else:
            if in_ro_abort:
                if debts['external'] or _external_liability_prior(self.store)[0]:
                    raise _ReadSnapshotWriteNeeded()
            else:
                self._handle_external_liability_warning(debts)
        if debts['blocking']:
            if in_ro_abort:
                raise _ReadSnapshotWriteNeeded()
            tx=_commit_on_error(self.store,self._stops_owner()) if not persist_unchanged else nullcontext()
            with tx:
                if self.alert:
                    self.alert('account_liability',details={'assets':copy.deepcopy(debts['blocking'])},event_kind='ACCOUNT_LIABILITY')
                else:
                    if 'account_liability' not in self.stops.reasons:
                        self.store.event('ACCOUNT_LIABILITY',{'assets':copy.deepcopy(snap_liabs)})
                    self.stops.add('account_liability')
        with risk_decimal_context(rounding=ROUND_CEILING):
            rs = pctx.get_risk_settings(self.store) if pctx is not None else risk_settings(self.store)
            threshold=min(self.drop,MAX_EQUITY_DROP_USD,dec(rs['max_equity_drop_usd']))
            loss=None
            if self.program_scope:
                try:
                    if pctx is not None:
                        loss = pctx.get_program_proof(self.store, snapshot, self.clock(), readonly=True)
                    elif (require_program_proof is _ORIG_REQUIRE_PROGRAM_PROOF
                            and os.environ.get('CROSSEX_OPTW_P2_FAST_REVIEW', '1') != '0'):
                        loss=require_program_proof(self.store,snapshot,self.clock(),readonly=True)
                    else:
                        loss=require_program_proof(self.store,snapshot,self.clock())
                except (KeyError,TypeError,ValueError,ArithmeticError):
                    # Unknown is not zero. Opening checks require the proof; this
                    # observation may still enforce liability and margin protection.
                    return (False, debts, None) if return_details else False
                breached=['program'] if dec(loss['program_total'])<=-threshold else []
            else:
                breached=[v for v in equities if dec(baseline[v])-dec(equities[v])>=threshold]
        if breached:
            if in_ro_abort:
                raise _ReadSnapshotWriteNeeded()
            # The coordinator flattens AFTER concurrent IOC workers join. Never
            # close an in-flight pair recursively from inside a send callback.
            self._persist_equity_halt(snapshot, breached, equities=equities, baseline=baseline,
                                      loss=loss, persist_unchanged=persist_unchanged)
        elif (pctx is not None and ekey is not None and not wrote_meta
                and not debts['blocking'] and not debts['external']
                and defer_warn is None and meta('external_liability_active', False) is not True):
            now_end = self.clock()
            if pctx.equity_check_key(self, snapshot, now_end) == ekey:
                pctx.store_clean_equity(ekey, (False, debts, loss), now_end)
        return (bool(breached), debts, loss) if return_details else bool(breached)

    def exposure(self,snapshot,intent=None):
        # 父单预留与订单覆盖必须属于同一账本时点。
        self._sync_store_caches()
        with self.lock:
            self._sync_store_caches()
            return self._exposure(snapshot, intent)

    def exposure_readonly(self, snapshot, *, _proof=None):
        self._sync_store_caches()
        with self.lock:
            self._sync_store_caches()
            return self._exposure(snapshot, None, _proof=_proof)

    def _ensure_table_states_clean(self, table, excluded_states):
        """按 table_revision 版本缓存 + 精准 SQL 筛选阻断被排除状态行藏匿重复 state 键，同时避免历史 SHADOW 冲刷 512 LRU。"""
        self._sync_store_caches()
        db = getattr(self.store, 'db', None)
        if db is None:
            return
        cur_ver = None
        clean_probes_on = fast_clean_txn_probes_enabled()
        if clean_probes_on and isinstance(self.store, Store):
            cur_ver = self.store.frozen_table_rev(table)
        if cur_ver is None:
            cur_ver = db.execute(
                "SELECT coalesce((SELECT rev FROM table_revision WHERE name=?), 0)", (table,),
            ).fetchone()[0]
        cached_ver = self._orders_clean_ver if table == 'orders' else self._pairs_clean_ver
        # 已提交版本仅在非写事务/只读快照/（模块 1 开启时的洁净写前事务）下写入缓存；写事务内表未改动时 rev 必与已提交版本一致，只读命中严格等价且无回滚污染风险。
        if cached_ver == cur_ver:
            return
        can_cache = (
            (not db.in_transaction)
            or (hasattr(self.store, '_in_clean_read_snapshot') and self.store._in_clean_read_snapshot())
            or (clean_probes_on
                and hasattr(self.store, '_in_clean_prewrite_txn')
                and self.store._in_clean_prewrite_txn())
        )
        idx_spec = _EXCLUDED_STATE_INDEXES.get((table, tuple(excluded_states)))
        if idx_spec is not None:
            idx_name, idx_where = idx_spec
            suspects = db.execute(
                f"SELECT value FROM {table} INDEXED BY {idx_name} WHERE {idx_where}"
            ).fetchall()
        else:
            placeholders = ','.join('?' for _ in excluded_states)
            suspects = db.execute(
                f"SELECT value FROM {table} "
                f"WHERE json_extract(value,'$.state') IN ({placeholders}) "
                f"AND {_SUSPECT_DUP_STATE_SQL}",
                excluded_states,
            ).fetchall()
        for (raw_val,) in suspects:
            json.loads(raw_val, object_pairs_hook=_no_dup_pairs)
        if can_cache:
            if table == 'orders':
                self._orders_clean_ver = cur_ver
            else:
                self._pairs_clean_ver = cur_ver

    @contextmanager
    def override_intents(self, pair_id, mapping):
        tls = getattr(self, '_override_intents_tls', None)
        if tls is None:
            tls = threading.local()
            self._override_intents_tls = tls
        prev = getattr(tls, 'active', None)
        if pair_id is None or not mapping:
            tls.active = None
        else:
            tls.active = (pair_id, dict(mapping))
        try:
            yield
        finally:
            tls.active = prev

    def _exposure(self,snapshot,intent,*,used_fx_coins=None,price_overrides=None,_proof=None):
        self._sync_store_caches()
        intent_ov = getattr(getattr(self, '_override_intents_tls', None), 'active', None)
        def _apply_intent_override(o):
            if intent_ov is None:
                return o
            ov_pair_id, ov_map = intent_ov
            if o.get('state') != 'INTENT' or o.get('pair_id') != ov_pair_id:
                return o
            cand = ov_map.get(o.get('cid'))
            if cand is None:
                return o
            cand_qty_raw = cand.get('quantity') if isinstance(cand, dict) else cand
            if not isinstance(cand_qty_raw, str):
                return o
            try:
                cand_q = dec(cand_qty_raw)
                row_q = dec(o['quantity'])
            except (KeyError, TypeError, ValueError, ArithmeticError):
                return o
            if cand_q.is_finite() and row_q.is_finite() and 0 < cand_q < row_q:
                return dict(o, quantity=cand_qty_raw)
            return o
        # 整条敞口链路（父单预留 + 订单折叠 + intent 覆盖 + program_notionals 归属估值）均置于同一只读 SQLite MVCC 快照
        # 与高安全精度上下文内，既彻底消除跨连接撕裂读与低 prec 向下舍入，又在无 hook 时保持 O(1) 缓存命中。
        unhooked_iter_orders = method_unhooked(self.store, 'iter_orders', _ORIG_STORE_ITER_ORDERS)
        unhooked_exp_rows = method_unhooked(self.store, 'exposure_rows', _ORIG_STORE_EXPOSURE_ROWS)
        unhooked_iter_pairs = method_unhooked(self.store, 'iter_pairs', _ORIG_STORE_ITER_PAIRS)
        unhooked_orders = hasattr(self.store, 'orders_version') and unhooked_exp_rows and unhooked_iter_orders
        use_exposure_rows = hasattr(self.store, 'exposure_rows') and unhooked_iter_orders
        def _check_proof_ttl(sample):
            cap_at = snapshot.get('captured_at')
            try:
                if cap_at is None or isinstance(cap_at, bool):
                    raise ValueError('account_snapshot_stale')
                sample_d = dec(sample)
                if not 0 <= sample_d - dec(cap_at) <= 10:
                    raise ValueError('account_snapshot_stale')
                return sample_d
            except (TypeError, ValueError, ArithmeticError):
                raise ValueError('account_snapshot_stale') from None

        fast_now = _MISSING
        fast_now_d = None
        with risk_decimal_context(rounding=ROUND_CEILING):
            dec_ctx = decimal_context_key()
            cached_fast = self._exposure_full_cache
            # 阶段 3D WP-9A：在 risk_decimal_context(ROUND_CEILING) 内、进入 read_snapshot() 之前执行单条原子 SELECT，
            # 命中热缓存直接返回，彻底消除每候选开关 PRAGMA query_only=ON/OFF 引发的 sqlite3ExpirePreparedStatements 雪崩。
            if (stage3d_perf_fast_path_enabled()
                    and os.environ.get('CROSSEX_OPTW_P2_FAST_REVIEW', '1') != '0'
                    and cached_fast is not None and cached_fast[1] is snapshot
                    and intent is None and price_overrides is None and intent_ov is None and used_fx_coins is None
                    and self._active_fx_coins is None
                    and type(_proof) is _PublishedSnapshotProof
                    and isinstance(self.store, Store)
                    and type(snapshot.get('snapshot_version')) is int
                    and unhooked_iter_orders and unhooked_exp_rows and unhooked_iter_pairs
                    and method_unhooked(self.store, 'read_snapshot', _ORIG_STORE_READ_SNAPSHOT)
                    and method_unhooked(self.store, 'get_open_slot', _ORIG_STORE_GET_OPEN_SLOT)
                    and method_unhooked(self.store, 'iter_orders_readonly', _ORIG_STORE_ITER_ORDERS_READONLY)
                    and method_unhooked(self.store, '_pages', _ORIG_STORE_PAGES)
                    and method_unhooked(self.store, 'pairs', _ORIG_STORE_PAIRS)
                    and method_unhooked(self.store, 'orders_version', _ORIG_STORE_ORDERS_VERSION)
                    and method_unhooked(self.store, 'meta', _ORIG_STORE_META)
                    and method_unhooked(self.store, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION)
                    and method_unhooked(self.store, 'cached_meta', _ORIG_STORE_CACHED_META)
                    and method_unhooked(self.store, 'order', _ORIG_STORE_ORDER)
                    and method_unhooked(self.store, 'meta_if_changed', _ORIG_STORE_META_IF_CHANGED)
                    and method_unhooked(self.store, 'meta_readonly', _ORIG_STORE_META_READONLY)
                    and position_values_module.usd_value is _ORIG_USD_VALUE
                    and position_values_module.notional_values is _ORIG_NOTIONAL_VALUES
                    and position_values_module.quote_band is _ORIG_QUOTE_BAND
                    and external_fx_module.checked_quote is _ORIG_CHECKED_QUOTE
                    and program_risk_module.program_notionals is _ORIG_PROGRAM_NOTIONALS
                    and ExternalRegistry._records_bundle is _ORIG_EXT_RECORDS_BUNDLE
                    and ProgramOwnership._records_bundle is _ORIG_EXT_RECORDS_BUNDLE
                    and notional_values is _ORIG_NOTIONAL_VALUES and usd_value is _ORIG_USD_VALUE
                    and program_notionals is _ORIG_PROGRAM_NOTIONALS
                    and ownership_module.journal_positions is _ORIG_JOURNAL_POSITIONS
                    and ProgramOwnership.split is _ORIG_PROGRAM_OWNERSHIP_SPLIT
                    and ProgramOwnership.records is _ORIG_EXT_RECORDS
                    and ExternalRegistry.records is _ORIG_EXT_RECORDS):
                db_fast = getattr(self.store, 'db', None)
                if db_fast is not None:
                    with self.store.lock:
                        denied_until = getattr(self.store, '_data_version_auth_denied_until', 0.0)
                        if (not self.store.closed and not self.store._rollback_poisoned
                                and self.store._read_snapshot_depth == 0
                                and not self.store._in_store_txn
                                and not db_fast.in_transaction
                                and not self.store._pending_audit_events
                                and (not denied_until or time.monotonic() >= denied_until)
                                and _proof.valid(snapshot, store=self.store)):
                            fast_row = None
                            try:
                                fast_row = db_fast.execute("""
                                    SELECT coalesce((SELECT rev FROM table_revision WHERE name='orders'), 0),
                                           coalesce((SELECT rev FROM table_revision WHERE name='pairs'), 0),
                                           coalesce((SELECT rev FROM meta_revision WHERE key='external_contracts'), 0),
                                           coalesce((SELECT rev FROM meta_revision WHERE key='program_crash_claims'), 0),
                                           coalesce((SELECT rev FROM meta_revision WHERE key='account_snapshot_version'), 0),
                                           data_version,
                                           (SELECT value FROM main.meta WHERE key='account_snapshot_error'),
                                           (SELECT value FROM main.meta WHERE key='account_snapshot_version'),
                                           (SELECT value FROM main.meta WHERE key='open_slot'),
                                           (SELECT 1 FROM main.meta WHERE key='external_contracts')
                                    FROM pragma_data_version
                                """).fetchone()
                            except Exception:
                                fast_row = None
                            if fast_row is not None:
                                fast_key = None
                                try:
                                    err_val = json.loads(fast_row[6]) if fast_row[6] is not None else None
                                    persisted_sv = json.loads(fast_row[7]) if fast_row[7] is not None else None
                                    slot_val = json.loads(fast_row[8]) if fast_row[8] is not None else None
                                    if (not err_val and type(persisted_sv) is int
                                            and persisted_sv == snapshot['snapshot_version']
                                            and (slot_val is None or isinstance(slot_val, dict))):
                                        if self.scope == 'program':
                                            fast_ps = True
                                        else:
                                            psc = self._program_scope_cache
                                            fast_ps = (
                                                psc[2]
                                                if (psc is not None and psc[0] is self.store
                                                    and psc[1] == (fast_row[2], fast_row[9] is not None))
                                                else None
                                            )
                                        if fast_ps is not None:
                                            fast_key = (
                                                self.store, snapshot['snapshot_version'], *fast_row[:6],
                                                (slot_val or {}).get('owner_pair_id'),
                                                (slot_val or {}).get('reserved_usd'),
                                                db_fast.total_changes, bool(fast_ps), dec_ctx,
                                            )
                                except Exception:
                                    fast_key = None
                                cached_now = self._exposure_full_cache
                                if (fast_key is not None and cached_now is not None
                                        and cached_now[0] == fast_key and cached_now[1] is snapshot):
                                    fast_now = self.clock()
                                    fast_now_d = _check_proof_ttl(fast_now)
                                    if (cached_now[2] <= fast_now_d
                                            and all(at <= received <= fast_now_d and 0 <= fast_now_d - at <= MAX_AGE
                                                    for at, received in cached_now[3])):
                                        return cached_now[4]

        snap_ctx = self.store.read_snapshot() if hasattr(self.store, 'read_snapshot') else nullcontext()
        with risk_decimal_context(rounding=ROUND_CEILING), snap_ctx:
            slot = self.store.get_open_slot() if hasattr(self.store, 'get_open_slot') else None
            now = fast_now
            now_d = fast_now_d
            _immutable_snapshot = False
            if type(_proof) is _PublishedSnapshotProof:
                if not _proof.valid(snapshot, store=self.store):
                    raise ValueError('account_snapshot_superseded')
                meta = _read_meta(self.store)
                if meta('account_snapshot_error'):
                    raise ValueError('account_snapshot_superseded')
                persisted_sv = meta('account_snapshot_version')
                snap_sv = snapshot.get('snapshot_version')
                if type(persisted_sv) is not int or type(snap_sv) is not int or persisted_sv != snap_sv:
                    raise ValueError('account_snapshot_superseded')
                _immutable_snapshot = True
            db = getattr(self.store, 'db', None)
            dec_ctx = decimal_context_key()
            full_key = None
            if (_immutable_snapshot is True and os.environ.get('CROSSEX_OPTW_P2_FAST_REVIEW', '1') != '0'
                    and intent is None and price_overrides is None and intent_ov is None and used_fx_coins is None
                    and self._active_fx_coins is None and type(snapshot.get('snapshot_version')) is int
                    and db is not None and (not db.in_transaction or (
                        hasattr(self.store, '_in_clean_read_snapshot') and self.store._in_clean_read_snapshot()))
                    and unhooked_iter_orders and unhooked_exp_rows and unhooked_iter_pairs
                    and method_unhooked(self.store, 'iter_orders_readonly', _ORIG_STORE_ITER_ORDERS_READONLY)
                    and method_unhooked(self.store, '_pages', _ORIG_STORE_PAGES)
                    and method_unhooked(self.store, 'pairs', _ORIG_STORE_PAIRS)
                    and method_unhooked(self.store, 'orders_version', _ORIG_STORE_ORDERS_VERSION)
                    and method_unhooked(self.store, 'meta', _ORIG_STORE_META)
                    and method_unhooked(self.store, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION)
                    and method_unhooked(self.store, 'cached_meta', _ORIG_STORE_CACHED_META)
                    and method_unhooked(self.store, 'order', _ORIG_STORE_ORDER)
                    and method_unhooked(self.store, 'meta_if_changed', _ORIG_STORE_META_IF_CHANGED)
                    and method_unhooked(self.store, 'meta_readonly', _ORIG_STORE_META_READONLY)
                    and position_values_module.usd_value is _ORIG_USD_VALUE
                    and position_values_module.notional_values is _ORIG_NOTIONAL_VALUES
                    and position_values_module.quote_band is _ORIG_QUOTE_BAND
                    and external_fx_module.checked_quote is _ORIG_CHECKED_QUOTE
                    and program_risk_module.program_notionals is _ORIG_PROGRAM_NOTIONALS
                    and ExternalRegistry._records_bundle is _ORIG_EXT_RECORDS_BUNDLE
                    and ProgramOwnership._records_bundle is _ORIG_EXT_RECORDS_BUNDLE
                    and notional_values is _ORIG_NOTIONAL_VALUES and usd_value is _ORIG_USD_VALUE
                    and program_notionals is _ORIG_PROGRAM_NOTIONALS
                    and ownership_module.journal_positions is _ORIG_JOURNAL_POSITIONS
                    and ProgramOwnership.split is _ORIG_PROGRAM_OWNERSHIP_SPLIT
                    and ProgramOwnership.records is _ORIG_EXT_RECORDS
                    and ExternalRegistry.records is _ORIG_EXT_RECORDS):
                try:
                    versions = db.execute("""
                        SELECT coalesce((SELECT rev FROM table_revision WHERE name='orders'), 0),
                               coalesce((SELECT rev FROM table_revision WHERE name='pairs'), 0),
                               coalesce((SELECT rev FROM meta_revision WHERE key='external_contracts'), 0),
                               coalesce((SELECT rev FROM meta_revision WHERE key='program_crash_claims'), 0),
                               coalesce((SELECT rev FROM meta_revision WHERE key='account_snapshot_version'), 0),
                               data_version FROM pragma_data_version
                    """).fetchone()
                except Exception:
                    full_key = None
                else:
                    full_key = (self.store, snapshot['snapshot_version'], *versions,
                                (slot or {}).get('owner_pair_id'), (slot or {}).get('reserved_usd'),
                                db.total_changes, bool(self.program_scope), dec_ctx)
                cached = self._exposure_full_cache
                if full_key is not None and cached is not None and cached[0] == full_key and cached[1] is snapshot:
                    if now is _MISSING:
                        now = self.clock()
                        now_d = _check_proof_ttl(now)
                    if (cached[2] <= now_d
                            and all(at <= received <= now_d and 0 <= now_d - at <= MAX_AGE
                                    for at, received in cached[3])):
                        return cached[4]
            if _immutable_snapshot and full_key is None:
                # Hooks on the slow path may retain or mutate their arguments.
                snapshot = copy.deepcopy(snapshot)
            if unhooked_iter_orders:
                self._ensure_table_states_clean('orders', ('SHADOW', 'UNSENT'))
            if unhooked_iter_pairs:
                self._ensure_table_states_clean('pairs', ('CLOSED', 'SHADOW', 'SKIPPED'))
            zero = dec(0)
            clean_probes_on = fast_clean_txn_probes_enabled()
            if db is not None and unhooked_iter_pairs:
                pairs_ver = self.store.frozen_table_rev('pairs') if (clean_probes_on and isinstance(self.store, Store)) else None
                if pairs_ver is None:
                    pairs_ver = db.execute(
                        "SELECT coalesce((SELECT rev FROM table_revision WHERE name='pairs'), 0)"
                    ).fetchone()[0]
                can_cache_pairs = (
                    (not db.in_transaction)
                    or (hasattr(self.store, '_in_clean_read_snapshot') and self.store._in_clean_read_snapshot())
                    or (clean_probes_on
                        and hasattr(self.store, '_in_clean_prewrite_txn')
                        and self.store._in_clean_prewrite_txn())
                )
                if (self._active_pairs_res_cache is not None
                        and self._active_pairs_res_cache[0] == pairs_ver):
                    reservations = self._active_pairs_res_cache[1]
                else:
                    reservations = {}
                    for (raw_pval,) in db.execute(
                        "SELECT value FROM pairs INDEXED BY pairs_open "
                        "WHERE coalesce(json_extract(value,'$.state'),'') NOT IN ('CLOSED','SHADOW','SKIPPED') "
                        "ORDER BY rowid"
                    ).fetchall():
                        p = json.loads(raw_pval, object_pairs_hook=_no_dup_pairs, parse_float=str)
                        if (p.get('state') not in ('CLOSED', 'SHADOW', 'SKIPPED')
                                and p.get('entry_mode') == 'maker_taker'
                                and p.get('maker_phase') in MAKER_RESERVED_PHASES
                                and p.get('maker_reservation') is not None):
                            reservations[p['id']] = p
                    if can_cache_pairs and (self._active_pairs_res_cache is None
                                            or pairs_ver >= self._active_pairs_res_cache[0]):
                        self._active_pairs_res_cache = (pairs_ver, reservations)
            else:
                reservations = {p['id']: p for p in self.store.iter_pairs(active=True)
                                if p.get('entry_mode') == 'maker_taker' and p.get('maker_phase') in MAKER_RESERVED_PHASES
                                and p.get('maker_reservation') is not None}
            res_ids = tuple(sorted(reservations))
            global _S3B_PROCESS_DISABLED
            exp_override_on = fast_exposure_override_enabled()
            s3b_on = fast_exposure_delta_enabled()
            fast_override = None
            # P1-4: S15 开启且 S3B 可用时旁路旧单条 fast_override，避免多余 store.order(ov_cid) SQL 与双重修补
            bypass_old_fast_override = (
                exp_override_on
                and s3b_on
                and not _S3B_PROCESS_DISABLED
                and isinstance(self.store, Store)
                and db is not None
                and unhooked_orders
                and method_unhooked(self.store, 'cached_raw_orders_by_cids', _ORIG_STORE_CACHED_RAW_ORDERS_BY_CIDS)
            )
            if (not bypass_old_fast_override
                    and price_overrides and len(price_overrides) == 1
                    and unhooked_orders and intent_ov is None):
                ov_cid, ov_px = next(iter(price_overrides.items()))
                cur_ov = self.store.order(ov_cid)
                if cur_ov is None:
                    # 尚未落库的 intent 由下方 exp_intent 分支直接计入，无需绕过缓存。
                    price_overrides = None
                elif (cur_ov.get('cid') == ov_cid and not cur_ov.get('reduce_only')
                        and cur_ov.get('state') in ('INTENT', 'SENT', 'ACK', 'UNKNOWN')
                        and dec(cur_ov.get('filled', '0')) == 0):
                    ov_fields = _exposure_fields(dict(cur_ov, price=str(max(dec(cur_ov['price']), ov_px))))
                    fast_override = (ov_cid, ov_fields[0], ov_fields[2], ov_fields[4] * ov_fields[6])
                    price_overrides = None
            unhooked_orders_ver = method_unhooked(self.store, 'orders_version', _ORIG_STORE_ORDERS_VERSION)
            can_cache_orders = False
            if db is not None and unhooked_orders and unhooked_orders_ver and not price_overrides and intent_ov is None:
                ver = self.store.frozen_table_rev('orders') if (clean_probes_on and isinstance(self.store, Store)) else None
                if ver is None:
                    ver = db.execute(
                        "SELECT coalesce((SELECT rev FROM table_revision WHERE name='orders'), 0)"
                    ).fetchone()[0]
                can_cache_orders = (
                    (not db.in_transaction)
                    or (hasattr(self.store, '_in_clean_read_snapshot') and self.store._in_clean_read_snapshot())
                    or (clean_probes_on
                        and hasattr(self.store, '_in_clean_prewrite_txn')
                        and self.store._in_clean_prewrite_txn())
                )
            elif unhooked_orders and not price_overrides and intent_ov is None:
                ver = self.store.orders_version()
                can_cache_orders = ver is not None
            else:
                ver = None
            cache_key = (ver, res_ids, dec_ctx) if ver is not None else None
            if (cache_key is not None and self._exposure_order_cache is not None
                    and self._exposure_order_cache[0] == cache_key):
                positions = dict(self._exposure_order_cache[1])
                pending_items = list(self._exposure_order_cache[2])
                covered = dict(self._exposure_order_cache[3])
            else:
                s3b_resolved = False
                has_override = bool(price_overrides) or (intent_ov is not None)
                if s3b_on and (not has_override or exp_override_on):
                    target_ov_cids = set()
                    if has_override:
                        if intent_ov is not None:
                            target_ov_cids.update(intent_ov[1].keys())
                        if price_overrides:
                            target_ov_cids.update(price_overrides.keys())
                    if _S3B_PROCESS_DISABLED:
                        record_fast_path('s3b_exposure_delta', 'fallback.process_disabled')
                    elif has_override and len(target_ov_cids) > 64:
                        record_fast_path('s15_exposure_override', 'fallback.too_many_overrides')
                    elif not (isinstance(self.store, Store)
                              and db is not None
                              and unhooked_orders
                              and unhooked_orders_ver
                              and _journal_exposure is _ORIG_JOURNAL_EXPOSURE
                              and method_unhooked(self.store, '_pages', _ORIG_STORE_PAGES)
                              and method_unhooked(self.store, 'save_order', _ORIG_STORE_SAVE_ORDER)
                              and method_unhooked(self.store, '_cached_non_excluded_orders_snapshot',
                                                  _ORIG_STORE_CACHED_NON_EXCLUDED_ORDERS)
                              and method_unhooked(self.store, 'orders_delta_since',
                                                  _ORIG_STORE_ORDERS_DELTA_SINCE)
                              and method_unhooked(self.store, 'cached_exposure_raw_rows',
                                                  _ORIG_STORE_CACHED_EXPOSURE_RAW_ROWS)
                              and (not has_override
                                   or method_unhooked(self.store, 'cached_raw_orders_by_cids',
                                                      _ORIG_STORE_CACHED_RAW_ORDERS_BY_CIDS))):
                        record_fast_path('s3b_exposure_delta', 'fallback.hooked')
                    else:
                        idx_cur = self._exposure_inc_index
                        from_ver = idx_cur.ver if (idx_cur is not None and idx_cur.dec_ctx == dec_ctx) else None
                        from_gen = idx_cur.cache_gen if from_ver is not None else None
                        cur_ver_5, cur_gen, deltas, rowid_raw_rows, _ = self.store.orders_delta_since(from_ver, from_gen)
                        if cur_ver_5 is None:
                            record_fast_path('s3b_exposure_delta', 'fallback.cache_unavailable')
                        else:
                            can_commit_idx = can_commit_orders_delta(
                                self.store,
                                cur_ver_5,
                                idx_cur.ver if idx_cur is not None else None,
                                allow_clean_prewrite=clean_probes_on,
                            )
                            exp_decode_s3b = _active_journal_exposure()
                            idx_used = None
                            was_incremental = False
                            if deltas is not None and from_ver is not None and idx_cur is not None:
                                if not deltas:
                                    idx_used = idx_cur
                                    was_incremental = True
                                elif can_commit_idx:
                                    # 先严格解码全部增量，若任一行抛 duplicate_json_key 等异常则零变更索引
                                    decoded_batch = [
                                        (dcid, drowid, None if (drowid is None or draw is None) else exp_decode_s3b(draw))
                                        for dcid, drowid, draw, _ in deltas
                                    ]
                                    idx_cur.apply_decoded_changes(decoded_batch, cur_ver_5, cur_gen)
                                    idx_used = idx_cur
                                    was_incremental = True
                                else:
                                    record_fast_path('s3b_exposure_delta', 'fallback.write_txn_delta')
                            elif rowid_raw_rows is not None:
                                rebuilt_idx = _ExposureIncrementalIndex.build_from_raw_rows(
                                    cur_ver_5, cur_gen, dec_ctx, rowid_raw_rows, exp_decode_s3b,
                                )
                                if can_commit_idx:
                                    self._exposure_inc_index = rebuilt_idx
                                idx_used = rebuilt_idx
                            if idx_used is not None:
                                overrides_by_cid = None
                                override_ready = True
                                if has_override:
                                    raw_by_cid = self.store.cached_raw_orders_by_cids(cur_ver_5, target_ov_cids)
                                    if raw_by_cid is None:
                                        record_fast_path('s15_exposure_override', 'fallback.raw_by_cid_unavailable')
                                        override_ready = False
                                    else:
                                        overrides_by_cid = {}
                                        for ov_cid, (ov_rowid, raw_val) in raw_by_cid.items():
                                            o = json.loads(raw_val, object_pairs_hook=_no_dup_pairs, parse_float=str)
                                            if o.get('state') in ('SHADOW', 'UNSENT'):
                                                overrides_by_cid[ov_cid] = (ov_rowid, None)
                                                continue
                                            o = _apply_intent_override(o)
                                            if price_overrides:
                                                ov_px = price_overrides.get(ov_cid)
                                                if ov_px is None:
                                                    ov_px = price_overrides.get(o.get('cid'))
                                                if ov_px is not None:
                                                    o = dict(o, price=str(max(dec(o['price']), ov_px)))
                                            overrides_by_cid[ov_cid] = (ov_rowid, _exposure_fields(o))
                                if override_ready:
                                    positions, pending_items, covered = idx_used.snapshot_for_reservations(
                                        reservations, overrides_by_cid=overrides_by_cid,
                                    )
                                    self._s3b_call_count += 1
                                    if was_incremental:
                                        record_fast_path('s3b_exposure_delta', 'hit')
                                    else:
                                        record_fast_path('s3b_exposure_delta', 'rebuild')
                                    if has_override:
                                        record_fast_path('s15_exposure_override', 'hit')
                                    # 1/20 灰度影子全量校验：任一字段不一致立即告警并在本进程内永久自降禁用 S3B
                                    if self._s3b_call_count % _S3B_SHADOW_INTERVAL == 0 and was_incremental:
                                        ref_ver, ref_raw_rows = self.store.cached_exposure_raw_rows()
                                        if ref_ver == cur_ver_5 and ref_raw_rows is not None:
                                            ref_positions, ref_pending, ref_covered = {}, [], {}
                                            for r_row_cid, r_raw in ref_raw_rows:
                                                if has_override and r_row_cid in target_ov_cids:
                                                    r_o = json.loads(r_raw, object_pairs_hook=_no_dup_pairs, parse_float=str)
                                                    if r_o.get('state') in ('SHADOW', 'UNSENT'):
                                                        continue
                                                    r_o = _apply_intent_override(r_o)
                                                    if price_overrides:
                                                        r_ov = price_overrides.get(r_row_cid)
                                                        if r_ov is None:
                                                            r_ov = price_overrides.get(r_o.get('cid'))
                                                        if r_ov is not None:
                                                            r_o = dict(r_o, price=str(max(dec(r_o['price']), r_ov)))
                                                    r_fields = _exposure_fields(r_o)
                                                else:
                                                    r_fields = exp_decode_s3b(r_raw)
                                                if r_fields is None:
                                                    continue
                                                r_k, r_d, r_u, r_p, r_pl, r_f, r_l, r_pid, r_leg, r_op, r_cid = r_fields
                                                rq, rp = ref_positions.get(r_k, (zero, zero))
                                                ref_positions[r_k] = (rq + r_d, max(rp, r_u))
                                                if r_op and r_pid in reservations:
                                                    r_alloc = (r_pid, r_leg)
                                                    ref_covered[r_alloc] = ref_covered.get(r_alloc, zero) + r_pl
                                                if r_p:
                                                    r_rem = max(zero, r_pl - r_f) * r_l
                                                    if r_rem:
                                                        ref_pending.append((r_cid, r_k, r_rem))
                                            if (positions != ref_positions
                                                    or pending_items != ref_pending
                                                    or covered != ref_covered):
                                                _S3B_PROCESS_DISABLED = True
                                                self._exposure_inc_index = None
                                                record_fast_path('s3b_exposure_delta', 'fallback.shadow_mismatch_disabled')
                                                logging.getLogger(__name__).error(
                                                    's3b_exposure_delta_shadow_mismatch_disabled ver=%s', cur_ver_5,
                                                )
                                                try:
                                                    self.store.defer_event(
                                                        'EXPOSURE_DELTA_SHADOW_MISMATCH',
                                                        dict(ver=list(cur_ver_5)),
                                                    )
                                                except Exception:
                                                    pass
                                                positions, pending_items, covered = ref_positions, ref_pending, ref_covered
                                    if (not has_override and can_cache_orders
                                            and cache_key is not None and self.store.orders_version() == ver):
                                        prev = self._exposure_order_cache
                                        if prev is None or ver >= prev[0][0]:
                                            self._exposure_order_cache = (
                                                cache_key, dict(positions), tuple(pending_items), dict(covered),
                                            )
                                    s3b_resolved = True
                if not s3b_resolved:
                    if price_overrides or intent_ov is not None:
                        db = getattr(self.store, 'db', None)
                        def _iter_overridden():
                            if db is not None and unhooked_iter_orders and (intent_ov is None or exp_override_on):
                                if fast_exposure_rows_enabled():
                                    if (isinstance(self.store, Store)
                                            and unhooked_exp_rows
                                            and method_unhooked(self.store, '_pages', _ORIG_STORE_PAGES)
                                            and method_unhooked(self.store, 'save_order', _ORIG_STORE_SAVE_ORDER)
                                            and method_unhooked(self.store, '_cached_non_excluded_orders_snapshot', _ORIG_STORE_CACHED_NON_EXCLUDED_ORDERS)):
                                        ver_s3, raw_rows_s3 = self.store.cached_exposure_raw_rows()
                                        if ver_s3 is not None and raw_rows_s3 is not None:
                                            record_fast_path('s3_exposure_rows', 'hit')
                                            for row_cid, raw_val in raw_rows_s3:
                                                o = json.loads(raw_val, object_pairs_hook=_no_dup_pairs, parse_float=str)
                                                if o.get('state') in ('SHADOW', 'UNSENT'):
                                                    continue
                                                # P0-1: 先执行 _apply_intent_override(o) 再给 price_overrides 判空守卫
                                                o = _apply_intent_override(o)
                                                if price_overrides:
                                                    ov = price_overrides.get(row_cid)
                                                    if ov is None:
                                                        ov = price_overrides.get(o.get('cid'))
                                                    if ov is not None:
                                                        o = dict(o, price=str(max(dec(o['price']), ov)))
                                                yield _exposure_fields(o)
                                            return
                                        record_fast_path('s3_exposure_rows', 'fallback.override_cache_unavailable')
                                    else:
                                        record_fast_path('s3_exposure_rows', 'fallback.override_hooked')
                                rows = db.execute(
                                    "SELECT cid, value FROM orders "
                                    "WHERE coalesce(json_extract(value,'$.state'),'') NOT IN ('SHADOW','UNSENT') "
                                    "ORDER BY rowid"
                                ).fetchall()
                                for row_cid, raw_val in rows:
                                    o = json.loads(raw_val, object_pairs_hook=_no_dup_pairs, parse_float=str)
                                    if o.get('state') in ('SHADOW', 'UNSENT'):
                                        continue
                                    # P0-1: 先执行 _apply_intent_override(o) 再给 price_overrides 判空守卫
                                    o = _apply_intent_override(o)
                                    if price_overrides:
                                        ov = price_overrides.get(row_cid)
                                        if ov is None:
                                            ov = price_overrides.get(o.get('cid'))
                                        if ov is not None:
                                            o = dict(o, price=str(max(dec(o['price']), ov)))
                                    yield _exposure_fields(o)
                            else:
                                for o in self.store.iter_orders(exclude_states=('SHADOW', 'UNSENT')):
                                    o = _apply_intent_override(o)
                                    if price_overrides:
                                        ov = price_overrides.get(o.get('cid'))
                                        if ov is not None:
                                            o = dict(o, price=str(max(dec(o['price']), ov)))
                                    yield _exposure_fields(o)
                        orders = _iter_overridden()
                    else:
                        if use_exposure_rows:
                            exp_decode = _active_journal_exposure()
                            orders = (row for row in self.store.exposure_rows(exp_decode) if row is not None)
                        else:
                            orders = map(_exposure_fields, self.store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
                    positions, pending_items, covered = {}, [], {}
                    for key, delta, upper, is_pending, planned, filled, limit, pair_id, leg, opening, ocid in orders:
                        qty, price = positions.get(key, (zero, zero))
                        positions[key] = (qty + delta, max(price, upper))
                        if opening and pair_id in reservations:
                            allocation = (pair_id, leg)
                            covered[allocation] = covered.get(allocation, zero) + planned
                        if is_pending:
                            rem = max(zero, planned - filled) * limit
                            if rem:
                                pending_items.append((ocid, key, rem))
                    if can_cache_orders and cache_key is not None and self.store.orders_version() == ver:
                        prev = self._exposure_order_cache
                        if prev is None or ver >= prev[0][0]:
                            self._exposure_order_cache = (cache_key, dict(positions), tuple(pending_items), dict(covered))
            if fast_override is not None:
                ov_cid, ov_key, ov_upper, ov_rem = fast_override
                qty_ov, px_ov = positions.get(ov_key, (zero, zero))
                positions[ov_key] = (qty_ov, max(px_ov, ov_upper))
                replaced = False
                for idx, (pcid, pkey, _) in enumerate(pending_items):
                    if pcid == ov_cid:
                        pending_items[idx] = (ov_cid, ov_key, ov_rem)
                        replaced = True
                        break
                if not replaced and ov_rem:
                    pending_items.append((ov_cid, ov_key, ov_rem))
            if intent is not None and self.store.order(intent['cid']) is None:
                key, delta, upper, is_pending, planned, filled, limit, pair_id, leg, opening, ocid = _exposure_fields(
                    dict(intent, state='INTENT', filled='0'))
                qty, price = positions.get(key, (zero, zero))
                positions[key] = (qty + delta, max(price, upper))
                if opening and pair_id in reservations:
                    allocation = (pair_id, leg)
                    covered[allocation] = covered.get(allocation, zero) + planned
                if is_pending:
                    rem = max(zero, planned - filled) * limit
                    if rem:
                        pending_items.append((ocid, key, rem))
            if now is _MISSING:
                now = self.clock()
                if _immutable_snapshot:
                    now_d = _check_proof_ttl(now)
            fx_sink = used_fx_coins if used_fx_coins is not None else self._active_fx_coins
            if full_key is not None:
                fx_sink = set()
            def converted(key, amount):
                coin = key_currency(key)
                if fx_sink is not None and coin not in NATIVE_USD:
                    fx_sink.add(coin)
                return usd_value(amount, coin, snapshot.get('external_fx', {}), now, upper=True)
            pending = dec(0)
            for _, key, amount in pending_items:
                pending += converted(key, amount)
            for pair_id, pair in reservations.items():
                reservation = pair['maker_reservation']
                for leg, side in enumerate(('long', 'short')):
                    quantity = dec(reservation['reserved_leg_native_qty'][leg])
                    upper = dec(reservation['reserved_upper_price'][leg])
                    if min(quantity, upper) <= 0:
                        raise ValueError('invalid_maker_reservation')
                    key = '|'.join((*route_symbol(pair['instruments'][leg]), side))
                    remainder = max(dec(0), quantity - covered.get((pair_id, leg), dec(0)))
                    pending += converted(key, remainder * upper)
            pctx_exp = active_pair_read_ctx(self.store)
            if self.program_scope and pctx_exp is not None:
                view, raw_nv, cached_coins = pctx_exp.get_program_notionals_and_values(self.store, snapshot, now)
                if fx_sink is not None:
                    if cached_coins is not None:
                        fx_sink.update(cached_coins)
                    else:
                        for k in (view.get('notionals') or ()):
                            coin = key_currency(k)
                            if coin not in NATIVE_USD:
                                fx_sink.add(coin)
                notionals = {k: dec(v) for k, v in raw_nv.items()}
            else:
                view = program_notionals(self.store, snapshot, now) if self.program_scope else snapshot
                if fx_sink is not None:
                    for k in (view.get('notionals') or ()):
                        coin = key_currency(k)
                        if coin not in NATIVE_USD:
                            fx_sink.add(coin)
                notionals = {k: dec(v) for k, v in notional_values(view, now).items()}
            if any(v < 0 for v in notionals.values()):
                raise ValueError('negative_notional')
            fast_zero_usd = (
                (fast_exposure_delta_enabled() or pctx_exp is not None)
                and key_currency is _ORIG_KEY_CURRENCY
                and position_values_module.key_currency is _ORIG_KEY_CURRENCY
                and usd_value is _ORIG_USD_VALUE
                and position_values_module.usd_value is _ORIG_USD_VALUE
            )
            if fast_zero_usd:
                for key, (qty, price) in positions.items():
                    coin = _fast_key_currency(key)
                    if qty <= zero and coin in NATIVE_USD:
                        continue
                    if fx_sink is not None and coin not in NATIVE_USD:
                        fx_sink.add(coin)
                    amt = (qty * price) if qty > zero else zero
                    val = amt if coin in NATIVE_USD else usd_value(amt, coin, snapshot.get('external_fx', {}), now, upper=True)
                    prev_v = notionals.get(key)
                    if prev_v is None or val > prev_v:
                        notionals[key] = val
            else:
                for key, (qty, price) in positions.items():
                    notionals[key] = max(notionals.get(key, dec(0)), converted(key, max(qty, dec(0)) * price))
            # A slot is admission capacity only. Credit the owner's journaled
            # notional once, without introducing any position/ownership key.
            if slot and slot['owner_pair_id'] != (intent or {}).get('pair_id'):
                reserved = dec(slot['reserved_usd'])
                if reserved < 0:
                    raise ValueError('invalid_open_slot')
                credit = zero
                for row in self.store.iter_orders(pair_id=slot['owner_pair_id'],
                                                  exclude_states=('SHADOW', 'UNSENT')):
                    row = _apply_intent_override(row)
                    key, delta, upper, active, planned, filled, limit, *_ = _exposure_fields(row)
                    if not row['reduce_only']:
                        credit += converted(key, filled * upper)
                        if active:
                            credit += converted(key, max(zero, planned - filled) * limit)
                    else:
                        credit -= converted(key, filled * positions[key][1])
                pending += max(zero, reserved - max(zero, credit))
            result = sum(notionals.values(), dec(0)) + pending
            if full_key is not None:
                try:
                    now_d = dec(now)
                    fx = snapshot.get('external_fx', {})
                    source_times = tuple((dec(row['at']), dec(row['received_at']))
                                         for coin in fx_sink for row in fx[coin])
                except (KeyError, TypeError, ValueError, ArithmeticError):
                    return result
                self._exposure_full_cache = (full_key, snapshot, now_d, source_times, result)
            return result

    def _check_order_readonly_snap_guards_ok(self):
        from . import maker as maker_module
        return (
            method_unhooked(self, 'check_equity', _ORIG_CHECK_EQUITY)
            and method_unhooked(self, '_check_equity', _ORIG_HARD_LIMITS__CHECK_EQUITY)
            and method_unhooked(self, 'equities', _ORIG_HARD_LIMITS_EQUITIES)
            and method_unhooked(self, 'liabilities', _ORIG_LIABILITIES)
            and method_unhooked(self, 'exposure', _ORIG_EXPOSURE)
            and method_unhooked(self, '_exposure', _ORIG_HARD_LIMITS__EXPOSURE)
            and maker_module.authorize_reserved_hedge is maker_module._ORIG_AUTHORIZE_RESERVED_HEDGE
            and maker_module._verify_reserved_hedge_in_snapshot is maker_module._ORIG_VERIFY_RESERVED_HEDGE_IN_SNAPSHOT
            and debt_attribution is _ORIG_DEBT_ATTRIBUTION
            and program_risk_module.debt_attribution is _ORIG_DEBT_ATTRIBUTION
            and program_notionals is _ORIG_PROGRAM_NOTIONALS
            and program_risk_module.program_notionals is _ORIG_PROGRAM_NOTIONALS
            and require_program_proof is _ORIG_REQUIRE_PROGRAM_PROOF
            and program_risk_module.require_program_proof is _ORIG_REQUIRE_PROGRAM_PROOF
            and ProgramOwnership.split is _ORIG_PROGRAM_OWNERSHIP_SPLIT
        )

    def check_order(self,intent,*,books=None):
        self._sync_store_caches()
        # Closing intents do not require risk-read availability or notional room.
        if intent['reduce_only']:
            return
        with self.lock:
            self._sync_store_caches()
            pctx = active_pair_read_ctx(self.store)
            owner = getattr(self.snapshot, '__self__', None)
            ro_snap_ok = (
                isinstance(owner, SnapshotCache)
                and getattr(self.snapshot, '__func__', None) is _ORIG_SNAPSHOT_CACHE_READ
                and method_unhooked(owner, 'read', _ORIG_SNAPSHOT_CACHE_READ)
                and method_unhooked(owner, 'read_readonly', _ORIG_SNAPSHOT_CACHE_READ_READONLY)
                and self._check_order_readonly_snap_guards_ok()
            )
            snapshot = None
            if pctx is not None and ro_snap_ok:
                snapshot = pctx.get_snapshot(owner)
            if snapshot is None:
                if send_latency_trim_enabled() and ro_snap_ok:
                    snapshot = owner.read_readonly()
                else:
                    snapshot=self.snapshot()  # Engine supplies a <=10s cache; never private I/O here.
            reserved = intent.get('role') == 'hedge_open' and intent.get('reserved_hedge_authorized') is True
            in_ro_abort = (
                self._allow_ro_snap_write_abort
                and isinstance(self.store, Store)
                and self.store._in_clean_read_snapshot()
            )
            if reserved and in_ro_abort:
                raise _ReadSnapshotWriteNeeded()
            pair=self.store.get_pair(intent['pair_id']) or {}
            stops_owner = self._stops_owner()
            if reserved:
                self._last_reserved_proof = None
                from .maker import (authorize_reserved_hedge, _recheck_reserved_hedge_ttl,
                                    _verify_reserved_hedge_in_snapshot)
                # 预检并持久化必要停机/平仓/负债侧效应；最终全部只读判断随后在单次只读快照内复核。
                authorize_reserved_hedge(
                    self.store, self, snapshot, pair, intent, self.clock(),
                    stop_active=(stops_owner is not None and bool(stops_owner)),
                )
            debts = None
            if reserved:
                breached = False
            elif method_unhooked(self, 'check_equity', _ORIG_CHECK_EQUITY):
                breached, debts, _ = self._check_equity(snapshot, persist_unchanged=False, return_details=True)
            else:
                breached = self.check_equity(snapshot)
            venue='bitget' if intent['instrument']['market']['exchange']=='bitget' else 'crossex'
            key='|'.join((venue,intent['instrument']['symbol'],intent['position_side']))
            meta = getattr(self.store, 'cached_meta', self.store.meta)
            margin_low2 = any(m is not None and dec(m) < 2 for m in snapshot['margins'])
            margin_bad = len(snapshot['margins']) != 2 or any(m is None or dec(m) < 3 for m in snapshot['margins'])
            final_equity_breach = None
            final_dedicated_breach = None
            final_loss_breach = False
            need_margin_reject = False
            stop_gate_blocked = False
            used_fx_coins = set()
            snap_ctx = self.store.read_snapshot() if hasattr(self.store, 'read_snapshot') else nullcontext()
            prev_fx_coins = self._active_fx_coins
            self._active_fx_coins = used_fx_coins
            try:
                # 全部最终判定（停机状态、专用账户基线与阈值、预留对冲只读授权、负债、敞口、单腿/总上限、
                # program_scope、资金证明与运行设置）在单次只读 MVCC 快照内完成；
                # 全部账本读完后再统一取时复核日期、TTL、锚点有效期及本单/敞口/包装路径实际使用的全部币种 FX 新鲜度。
                with risk_decimal_context(rounding=ROUND_CEILING), snap_ctx:
                    pair = self.store.get_pair(intent['pair_id']) or {}
                    values = pair.get('config_at_open', {}).get('values', {})
                    if breached or meta('state') in ('HALTING', 'HALTED'):
                        raise ValueError('account_equity_halt')
                    if (debts is None or snapshot.get('liabilities')
                            or not method_unhooked(self, 'liabilities', _ORIG_LIABILITIES)):
                        debts = self.liabilities(snapshot)
                    if debts['blocking']:
                        raise ValueError('account_liability')
                    is_program_scope = self.program_scope
                    settings = None
                    if not is_program_scope:
                        # 专用账户（含预留对冲）在最终快照内一律重读基线与生效阈值并重判权益跌幅，退出快照后持久化停机。
                        baseline = meta('account_equity_baseline')
                        if baseline is None:
                            if method_unhooked(self, 'check_equity', _ORIG_CHECK_EQUITY):
                                raise ValueError('account_baseline_missing')
                        else:
                            equities = self.equities(snapshot)
                            settings = pctx.get_risk_settings(self.store) if pctx is not None else risk_settings(self.store)
                            threshold = min(self.drop, MAX_EQUITY_DROP_USD, dec(settings['max_equity_drop_usd']))
                            breached_venues = [v for v in equities if dec(baseline[v]) - dec(equities[v]) >= threshold]
                            if breached_venues:
                                final_dedicated_breach = (breached_venues, equities, baseline)
                    reserved_check = None
                    certified_meta = None
                    certified_ledger = None
                    cert_leg_cap = None
                    cert_hard_leg_cap = None
                    cert_intent_coin = None
                    if reserved and final_dedicated_breach is None:
                        reserved_check = _verify_reserved_hedge_in_snapshot(
                            self.store, self, snapshot, pair, intent, self.clock(),
                            stop_active=(stops_owner is not None and bool(stops_owner)),
                            debts=debts, used_fx_coins=used_fx_coins,
                        )
                        res_sl = meta('stop_locks', {})
                        if (not isinstance(res_sl, dict) or bool(res_sl) or bool(meta('stop_reason'))
                                or (stops_owner is not None and bool(stops_owner))):
                            raise ValueError('reserved_hedge_stopped')
                        raw_own = meta('program_funding_ownership', _MISSING)
                        if raw_own is _MISSING:
                            cert_own_rev = 0
                        elif isinstance(raw_own, dict):
                            cert_own_rev = raw_own['revision'] if 'revision' in raw_own else (0 if not raw_own else None)
                        else:
                            raise ValueError('reserved_hedge_funding_unverifiable')
                        certified_meta = (
                            meta('account_snapshot_version'),
                            meta('external_attribution_revision', 0),
                            meta('equity_baseline_revision', 0),
                            meta('external_income'),
                            cert_own_rev,
                            self._snapshot_raw_meta(),
                        )
                        self_id_fields = (
                            'cid', 'pair_id', 'leg', 'instrument', 'side', 'position_side',
                            'quantity', 'price', 'role', 'reduce_only', 'time_in_force',
                        )
                        raw_other_orders, raw_active_pairs, raw_cur_pair = self._snapshot_raw_ledger(
                            intent['cid'], pair.get('id'), pair,
                        )
                        certified_ledger = (
                            pair.get('id'),
                            raw_other_orders,
                            raw_active_pairs,
                            raw_cur_pair,
                            tuple((k, intent.get(k)) for k in self_id_fields),
                            dict(intent),
                            min(self.total, MAX_TOTAL_USD, dec(values.get('max_total_open_usd', MAX_TOTAL_USD))),
                        )
                    if final_dedicated_breach is None:
                        store_snap_ver = meta('account_snapshot_version')
                        snap_ver = snapshot.get('snapshot_version')
                        from_snap_cache = hasattr(getattr(self.snapshot, '__self__', None), 'publish')
                        require_snap_ver = (
                            from_snap_cache
                            or 'snapshot_version' in snapshot
                            or store_snap_ver is not None
                        )
                        if not is_program_scope and not reserved:
                            if meta('account_snapshot_error'):
                                raise ValueError('account_snapshot_stale')
                            if require_snap_ver and (
                                    type(store_snap_ver) is not int
                                    or type(snap_ver) is not int
                                    or snap_ver != store_snap_ver):
                                raise ValueError('account_snapshot_superseded')
                        intent_coin = key_currency(key)
                        if intent_coin not in NATIVE_USD:
                            used_fx_coins.add(intent_coin)
                        maker = pair.get('entry_mode') == 'maker_taker' or intent.get('role') in ('maker_open', 'hedge_open')
                        intent_qty = dec(intent['quantity'])
                        intent_px = dec(intent['price'])
                        exec_native_notional = intent_qty * intent_px
                        taker_price_override = None
                        if books is not None:
                            eff_books = books
                        elif self._override_books is not None and self._override_books[0] == intent.get('pair_id'):
                            eff_books = self._override_books[1]
                        else:
                            eff_books = pair.get('last_books', _MISSING)
                        if not reserved and not maker and eff_books is not _MISSING:
                            parsed_books = validate_pair_books_sides(eff_books)
                            if intent.get('leg') == 1:
                                raw_mult1 = intent['instrument'].get(
                                    'quantity_multiplier', intent['instrument'].get('multiplier', '1'),
                                )
                                if isinstance(raw_mult1, bool) or raw_mult1 is None:
                                    raise ValueError('leg_notional_limit')
                                mult1 = dec(raw_mult1)
                                if not mult1.is_finite() or mult1 <= 0:
                                    raise ValueError('leg_notional_limit')
                                common_qty1 = intent_qty * mult1
                                limit_common_px = intent_px / mult1
                                bids1 = sorted(parsed_books[1]['bids'], reverse=True)
                                rem1 = common_qty1
                                walk_notional1 = dec(0)
                                for p_lvl, q_lvl in bids1:
                                    if rem1 <= 0 or p_lvl < limit_common_px:
                                        break
                                    take1 = min(rem1, q_lvl)
                                    walk_notional1 += take1 * p_lvl
                                    rem1 -= take1
                                exec_cand1 = walk_notional1 + rem1 * limit_common_px
                                if exec_cand1 > exec_native_notional:
                                    exec_native_notional = exec_cand1
                                    taker_price_override = {intent['cid']: exec_native_notional / intent_qty}
                        notional = usd_value(exec_native_notional, intent_coin,
                                             snapshot.get('external_fx', {}), self.clock(), upper=True)
                        exp_intent = (dict(intent, price=str(taker_price_override[intent['cid']]))
                                      if taker_price_override else intent)
                        if method_unhooked(self, 'exposure', _ORIG_EXPOSURE):
                            total = self._exposure(
                                snapshot, exp_intent, used_fx_coins=used_fx_coins,
                                price_overrides=taker_price_override,
                            )
                        else:
                            total = self.exposure(snapshot, exp_intent)
                            if taker_price_override:
                                exact_total = self._exposure(
                                    snapshot, exp_intent, used_fx_coins=used_fx_coins,
                                    price_overrides=taker_price_override,
                                )
                                if exact_total > total:
                                    total = exact_total
                        cap = min(self.leg, MAX_LEG_USD, dec(values.get('order_usd_max', MAX_LEG_USD)))
                        cert_hard_leg_cap = cap
                        if intent.get('role') == 'hedge_open':
                            res = pair.get('maker_reservation') or {}
                            res_cap = dec(res.get('hedge_max_usd', 0))
                            if 'hedge_max_native_notional' not in res and intent_coin not in NATIVE_USD:
                                # 兼容历史旧预留：缺少 hedge_max_native_notional 时，hedge_max_usd 存的是原生币名义额。
                                res_cap = usd_value(res_cap, intent_coin, snapshot.get('external_fx', {}),
                                                    self.clock(), upper=True)
                            exec_res_cap = dec(res['hedge_exec_max_usd']) if 'hedge_exec_max_usd' in res else res_cap
                            cert_hard_leg_cap = min(cert_hard_leg_cap, exec_res_cap)
                            cap = min(cap, res_cap)
                        elif maker:
                            cap = min(cap, dec(values.get('maker_order_usd_max', 15)))
                        total_cap = min(self.total, MAX_TOTAL_USD, dec(values.get('max_total_open_usd', MAX_TOTAL_USD)))
                        # 仅对已核验冻结预留的对冲腿（reserved）与已在入口提前放行的 reduce_only 减仓/平仓单豁免部署硬顶。
                        if self.deploy_ceilings and not reserved:
                            caps = self.deploy_ceilings
                            cap = min(cap, dec(caps.get('order_usd_max', cap)))
                            if maker:
                                cap = min(cap, dec(caps.get('maker_order_usd_max', cap)))
                            total_cap = min(total_cap, dec(caps.get('max_total_open_usd', total_cap)))
                            self.check_deployment_config(values)
                        cert_leg_cap = cap
                        cert_intent_coin = intent_coin
                        if notional > cap:
                            raise ValueError('leg_notional_limit')
                        if total > total_cap:
                            raise ValueError('total_notional_limit')
                        if margin_bad:
                            need_margin_reject = True
                        else:
                            proof = None
                            if (is_program_scope or maker) and not reserved:
                                if pctx is not None:
                                    proof = pctx.get_program_proof(self.store, snapshot, self.clock(), readonly=True)
                                    settings = pctx.get_risk_settings(self.store) if settings is None else settings
                                else:
                                    proof = require_program_proof(self.store, snapshot, self.clock())
                                    settings = risk_settings(self.store) if settings is None else settings
                            # 所有账本读取结束后再统一取时，复核账户快照 10s TTL、证明/锚点/资费窗口与全部使用币种 FX 新鲜度。
                            now_after = self.clock()
                            for coin in used_fx_coins:
                                usd_value(dec(1), coin, snapshot.get('external_fx', {}), now_after, upper=True)
                            if reserved_check is not None:
                                _recheck_reserved_hedge_ttl(reserved_check, snapshot, now_after)
                            else:
                                captured_at = snapshot.get('captured_at')
                                if require_snap_ver or 'captured_at' in snapshot:
                                    if (captured_at is None or isinstance(captured_at, bool)
                                            or not (0 <= dec(now_after) - dec(captured_at) <= 10)):
                                        raise ValueError('account_snapshot_stale')
                            if proof is not None:
                                if proof.get('day') != day(now_after) or not 0 <= now_after - proof.get('captured_at', 0) <= 10:
                                    raise ValueError('external_income_unverifiable')
                                require_fresh_fx(proof.get('external_fx', {}), now_after)
                                if is_program_scope:
                                    threshold = min(self.drop, MAX_EQUITY_DROP_USD, dec(settings['max_equity_drop_usd']))
                                    if dec(proof['program_total']) <= -threshold:
                                        final_equity_breach = proof
                                if final_equity_breach is None and (
                                        dec(proof['program_daily']) <= -dec(settings['daily_loss_stop_usd'])
                                        or dec(proof['program_total']) <= -dec(settings['total_loss_stop_usd'])):
                                    final_loss_breach = True
                            if not reserved and final_equity_breach is None and not final_loss_breach:
                                sl = meta('stop_locks', {})
                                if (meta('flatten_requested') or meta('position_mismatch')
                                        or not isinstance(sl, dict) or bool(sl) or bool(meta('stop_reason'))
                                        or (stops_owner is not None and bool(stops_owner))):
                                    stop_gate_blocked = True
            finally:
                self._active_fx_coins = prev_fx_coins
            if final_dedicated_breach is not None:
                if in_ro_abort:
                    raise _ReadSnapshotWriteNeeded()
                breached_venues, eq_snap, base_snap = final_dedicated_breach
                self._persist_equity_halt(snapshot, breached_venues, equities=eq_snap, baseline=base_snap, persist_unchanged=False)
                raise ValueError('account_equity_halt')
            if need_margin_reject:
                if margin_low2 and in_ro_abort:
                    raise _ReadSnapshotWriteNeeded()
                if margin_low2:
                    self.store.set_meta('flatten_requested', True)
                raise ValueError('margin_open_limit')
            if final_equity_breach is not None:
                if in_ro_abort:
                    raise _ReadSnapshotWriteNeeded()
                self._persist_equity_halt(snapshot, ['program'], loss=final_equity_breach, persist_unchanged=False)
                raise ValueError('account_equity_halt')
            if final_loss_breach:
                raise ValueError('runtime_loss_limit')
            if stop_gate_blocked:
                raise ValueError('open_gate_changed')
            if reserved and reserved_check is not None:
                self._last_reserved_proof = (
                    intent['cid'], reserved_check, frozenset(used_fx_coins), snapshot, certified_meta,
                    (*certified_ledger, cert_leg_cap, cert_hard_leg_cap, cert_intent_coin),
                )
            elif not reserved:
                if len(self._open_certs) >= 16:
                    self._open_certs.pop(next(iter(self._open_certs)))
                self._open_certs[intent['cid']] = (
                    snapshot, proof, frozenset(used_fx_coins),
                    bool(require_snap_ver or 'captured_at' in snapshot),
                )

    def _snapshot_raw_meta(self):
        """在当前只读快照内读取关键证明 meta 的 SQLite 原文（杜绝 true == 1 或子 ULP 浮点折叠绕过）。"""
        db = getattr(self.store, 'db', None)
        if db is None:
            return None
        placeholders = ','.join('?' for _ in _CERT_META_KEYS)
        rows = dict(db.execute(
            f"SELECT key, value FROM meta WHERE key IN ({placeholders})", _CERT_META_KEYS,
        ).fetchall())
        default_zero = {'external_attribution_revision', 'equity_baseline_revision'}
        # Only reserved hedges use this proof. Their risk policy is frozen in
        # the certified pair, so a broken opening config must not strand a fill.
        return tuple(
            (k, rows.get(k, '0') if k in default_zero else rows.get(k))
            for k in _CERT_META_KEYS
            if k != 'runtime_config' or not self.deploy_ceilings
        )

    def _snapshot_raw_ledger(self, exclude_cid, pair_id, pair_obj=None):
        """在当前只读快照内采集非排除订单与活跃父单的字节级原文，并按版本精准筛查被排除行的重复 state 键（零 LRU 冲刷）。"""
        db = getattr(self.store, 'db', None)
        if (db is not None
                and method_unhooked(self.store, 'iter_orders', _ORIG_STORE_ITER_ORDERS)
                and method_unhooked(self.store, 'iter_pairs', _ORIG_STORE_ITER_PAIRS)):
            self._ensure_table_states_clean('orders', ('SHADOW', 'UNSENT'))
            self._ensure_table_states_clean('pairs', ('CLOSED', 'SHADOW', 'SKIPPED'))
            other_orders = []
            exp_decode = _active_journal_exposure()
            for row_cid, raw_val in db.execute(
                "SELECT cid, value FROM orders "
                "WHERE coalesce(json_extract(value,'$.state'),'') NOT IN ('SHADOW','UNSENT') AND cid != ? "
                "ORDER BY cid",
                (exclude_cid,),
            ).fetchall():
                if exp_decode(raw_val) is None:
                    continue
                other_orders.append((row_cid, raw_val))
            active_pairs = []
            for row_pid, raw_pval in db.execute(
                "SELECT id, value FROM pairs "
                "WHERE coalesce(json_extract(value,'$.state'),'') NOT IN ('CLOSED','SHADOW','SKIPPED') "
                "ORDER BY id"
            ).fetchall():
                json.loads(raw_pval, object_pairs_hook=_no_dup_pairs)
                active_pairs.append((row_pid, raw_pval))
            row = db.execute("SELECT value FROM pairs WHERE id=?", (pair_id,)).fetchone()
            cur_pair_raw = row[0] if row is not None else None
            return tuple(other_orders), tuple(active_pairs), cur_pair_raw
        other_orders = tuple(sorted(
            (o['cid'], json.dumps(o, sort_keys=True, separators=(',', ':')))
            for o in self.store.iter_orders(exclude_states=('SHADOW', 'UNSENT'))
            if o['cid'] != exclude_cid
        ))
        active_pairs = tuple(sorted(
            (p['id'], json.dumps(p, sort_keys=True, separators=(',', ':')))
            for p in self.store.iter_pairs(active=True)
        ))
        cur_pair = self.store.get_pair(pair_id) if pair_obj is None else pair_obj
        cur_pair_raw = json.dumps(cur_pair, sort_keys=True, separators=(',', ':')) if cur_pair is not None else None
        return other_orders, active_pairs, cur_pair_raw

    def recheck_open_ttl(self, cid, now_after):
        """在退出 SQLite 快照后，按最终时钟 now_after 纯内存复核账户快照 10s TTL、证明及已用 FX 新鲜度。"""
        self._sync_store_caches()
        with self.lock:
            self._sync_store_caches()
            rec = self._open_certs.get(cid)
            if rec is None:
                if not method_unhooked(self, 'check_order', _ORIG_CHECK_ORDER):
                    return
                raise ValueError('account_snapshot_stale')
            snap, proof, fx_coins, check_cap = rec
            with risk_decimal_context(rounding=ROUND_CEILING):
                if check_cap:
                    cap_at = snap.get('captured_at')
                    if cap_at is None or isinstance(cap_at, bool) or not (0 <= dec(now_after) - dec(cap_at) <= 10):
                        raise ValueError('account_snapshot_stale')
                if proof is not None:
                    if proof.get('day') != day(now_after) or not 0 <= now_after - proof.get('captured_at', 0) <= 10:
                        raise ValueError('external_income_unverifiable')
                    require_fresh_fx(proof.get('external_fx', {}), now_after)
                for coin in fx_coins:
                    usd_value(dec(1), coin, snap.get('external_fx', {}), now_after, upper=True)

    def recheck_reserved_release(self, cid, live_snapshot, *, hedge_exec_price=None, funding_ttl=None, pair_funding=None):
        """在 SENT 落盘后、发单上链前，在单次只读快照内复核全部停机锁、版本/归属原文、父单原文、本单与他单原文、可执行敞口，最后统一取时复核 TTL、FX 与避让窗口。"""
        with self.lock:
            proof_rec = self._last_reserved_proof
            if proof_rec is None:
                if not method_unhooked(self, 'check_order', _ORIG_CHECK_ORDER):
                    return
                raise ValueError('reserved_hedge_unverifiable')
            proof_cid, reserved_check, used_fx_coins, certified_snap, certified_meta, certified_ledger = proof_rec
            if proof_cid != cid:
                raise ValueError('reserved_hedge_unverifiable')
            permit, path, proof, min_next_funding = reserved_check
            cert_ver, cert_attr_rev, cert_eq_rev, cert_ext_inc, cert_fund_rev, cert_meta_raw = certified_meta
            (cert_pair_id, cert_others, cert_active_pairs, cert_pair_raw,
             cert_self_spec, cert_intent, cert_total_cap, cert_leg_cap, cert_hard_leg_cap, cert_intent_coin) = certified_ledger
            from .maker import _active_pairs_min_next_funding, _recheck_reserved_hedge_ttl
            snap_ctx = self.store.read_snapshot() if hasattr(self.store, 'read_snapshot') else nullcontext()
            meta = getattr(self.store, 'cached_meta', self.store.meta)
            stops_owner = self._stops_owner()
            with risk_decimal_context(rounding=ROUND_CEILING), snap_ctx:
                stop_locks = meta('stop_locks', {})
                if (meta('state') in ('HALTING', 'HALTED') or meta('flatten_requested')
                        or meta('account_snapshot_error') or meta('position_mismatch')
                        or not isinstance(stop_locks, dict) or bool(stop_locks)
                        or bool(meta('stop_reason'))
                        or (stops_owner is not None and bool(stops_owner))):
                    raise ValueError('reserved_hedge_stopped')
                store_ver = meta('account_snapshot_version')
                if type(store_ver) is not int or store_ver != cert_ver:
                    raise ValueError('account_snapshot_stale')
                if live_snapshot is not None:
                    live_ver = live_snapshot.get('snapshot_version')
                    if type(live_ver) is not int or live_ver != cert_ver:
                        raise ValueError('account_snapshot_stale')
                cur_meta_raw = self._snapshot_raw_meta()
                cur_own = meta('program_funding_ownership', _MISSING)
                if cur_own is _MISSING:
                    cur_own_rev = 0
                elif isinstance(cur_own, dict):
                    cur_own_rev = cur_own['revision'] if 'revision' in cur_own else (0 if not cur_own else None)
                else:
                    cur_own_rev = _MISSING
                cur_attr_rev = meta('external_attribution_revision', 0)
                cur_eq_rev = meta('equity_baseline_revision', 0)
                if (type(cur_attr_rev) is not int or cur_attr_rev != cert_attr_rev
                        or type(cur_eq_rev) is not int or cur_eq_rev != cert_eq_rev
                        or not strict_json_eq(meta('external_income'), cert_ext_inc)
                        or type(cur_own_rev) is not int or cur_own_rev != cert_fund_rev):
                    raise ValueError('external_income_unverifiable' if path == 'current' else 'reserved_hedge_anchor_invalid')
                if cert_meta_raw is not None and cur_meta_raw != cert_meta_raw:
                    cert_map = dict(cert_meta_raw)
                    cur_map = dict(cur_meta_raw)
                    if (cur_map.get('external_liability_allowances') != cert_map.get('external_liability_allowances')
                            or cur_map.get('program_crash_claims') != cert_map.get('program_crash_claims')
                            or cur_map.get(USDC_LIABILITY_ZERO_KEY) != cert_map.get(USDC_LIABILITY_ZERO_KEY)):
                        raise ValueError('account_liability')
                    if cur_map.get('account_equity_baseline') != cert_map.get('account_equity_baseline'):
                        raise ValueError('account_equity_halt')
                    if cur_map.get('runtime_config') != cert_map.get('runtime_config'):
                        raise ValueError('open_gate_changed')
                    raise ValueError('external_income_unverifiable' if path == 'current' else 'reserved_hedge_anchor_invalid')
                cur_pair = self.store.get_pair(cert_pair_id)
                if (not cur_pair or cur_pair['state'] in ('CLOSED', 'SKIPPED', 'SHADOW')
                        or cur_pair.get('entry_mode') != 'maker_taker'
                        or cur_pair.get('maker_phase') != 'HEDGE_PENDING'):
                    raise ValueError('reserved_hedge_inactive')
                cur_others, cur_active_pairs, cur_pair_raw = self._snapshot_raw_ledger(cid, cert_pair_id, cur_pair)
                if cur_pair_raw != cert_pair_raw:
                    raise ValueError('reserved_hedge_inactive')
                db = getattr(self.store, 'db', None)
                if db is not None and method_unhooked(self.store, 'order', _ORIG_STORE_ORDER):
                    raw_self_row = db.execute(
                        "SELECT value, json_extract(value,'$.state') FROM orders WHERE cid=?", (cid,),
                    ).fetchone()
                    if raw_self_row is None or raw_self_row[1] != 'SENT':
                        raise ValueError('reserved_hedge_cid_conflict')
                    try:
                        cur_self = json.loads(raw_self_row[0], object_pairs_hook=_no_dup_pairs)
                        cur_self_exact = json.loads(
                            raw_self_row[0], object_pairs_hook=_no_dup_pairs, parse_float=str,
                        )
                    except (TypeError, ValueError):
                        raise ValueError('reserved_hedge_cid_conflict') from None
                else:
                    cur_self = self.store.order(cid)
                    cur_self_exact = cur_self
                if (not isinstance(cur_self, dict) or not isinstance(cur_self_exact, dict)
                        or cur_self.get('state') != 'SENT'
                        or 'filled' not in cur_self_exact or cur_self_exact['filled'] is None
                        or isinstance(cur_self_exact['filled'], bool)
                        or any((k in cur_self) != (k in cert_intent) or not strict_json_eq(cur_self.get(k), v)
                               for k, v in cert_self_spec)):
                    raise ValueError('reserved_hedge_cid_conflict')
                try:
                    if (dec(cur_self_exact['filled']) != 0
                            or dec(cur_self_exact['quantity']) != dec(cert_intent['quantity'])
                            or dec(cur_self_exact['price']) != dec(cert_intent['price'])):
                        raise ValueError('reserved_hedge_cid_conflict')
                except (KeyError, TypeError, ValueError, ArithmeticError):
                    raise ValueError('reserved_hedge_cid_conflict') from None
                if has_fill_evidence(cur_self_exact):
                    raise ValueError('reserved_hedge_cid_conflict')
                if cur_others != cert_others or cur_active_pairs != cert_active_pairs:
                    raise ValueError('reserved_hedge_unverifiable')
                # 同步复核单腿可执行上限（含 CROSSEX_MAX_LEG_USD）与总敞口（含卖出对冲盘口跳升价与活跃预留）不破硬顶。
                rel_fx_coins = set(used_fx_coins)
                if cert_intent_coin not in NATIVE_USD:
                    rel_fx_coins.add(cert_intent_coin)
                limit_px = dec(cert_intent['price'])
                eff_px = limit_px
                if hedge_exec_price is not None:
                    if isinstance(hedge_exec_price, bool):
                        raise ValueError('leg_notional_limit')
                    try:
                        cand_px = dec(hedge_exec_price)
                    except (TypeError, ValueError, ArithmeticError):
                        raise ValueError('leg_notional_limit') from None
                    if not cand_px.is_finite() or cand_px <= 0:
                        raise ValueError('leg_notional_limit')
                    if cand_px > eff_px:
                        eff_px = cand_px
                limit_notional_usd = usd_value(
                    dec(cert_intent['quantity']) * limit_px, cert_intent_coin,
                    certified_snap.get('external_fx', {}), self.clock(), upper=True,
                )
                if limit_notional_usd > cert_leg_cap:
                    raise ValueError('leg_notional_limit')
                eff_notional_usd = usd_value(
                    dec(cert_intent['quantity']) * eff_px, cert_intent_coin,
                    certified_snap.get('external_fx', {}), self.clock(), upper=True,
                )
                if eff_notional_usd > cert_hard_leg_cap:
                    raise ValueError('leg_notional_limit')
                price_overrides = {cid: eff_px} if eff_px > limit_px else None
                prev_fx = self._active_fx_coins
                self._active_fx_coins = rel_fx_coins
                try:
                    if method_unhooked(self, 'exposure', _ORIG_EXPOSURE):
                        cur_total = self._exposure(
                            certified_snap, cert_intent, used_fx_coins=rel_fx_coins,
                            price_overrides=price_overrides,
                        )
                    else:
                        cur_total = self.exposure(certified_snap, cert_intent)
                        if price_overrides:
                            exact_cur_total = self._exposure(
                                certified_snap, cert_intent, used_fx_coins=rel_fx_coins,
                                price_overrides=price_overrides,
                            )
                            if exact_cur_total > cur_total:
                                cur_total = exact_cur_total
                finally:
                    self._active_fx_coins = prev_fx
                if cur_total > cert_total_cap:
                    raise ValueError('total_notional_limit')
                fresh_min_next = _active_pairs_min_next_funding(self.store, certified_snap['captured_at'])
                if min_next_funding is None or (fresh_min_next is not None and fresh_min_next < min_next_funding):
                    eff_min_next = fresh_min_next
                else:
                    eff_min_next = min_next_funding
                # 所有数据库读取全部完成后再强制采样最终时钟（绝不接受调用方传入旧时间戳）。
                final_now = self.clock()
                eff_pair_funding = pair_funding if pair_funding is not None else cur_pair.get('funding')
                _recheck_reserved_hedge_ttl(
                    (permit, path, proof, eff_min_next), certified_snap, final_now,
                    pair_funding=eff_pair_funding, funding_ttl=funding_ttl,
                )
                for coin in rel_fx_coins:
                    usd_value(dec(1), coin, certified_snap.get('external_fx', {}), final_now, upper=True)
                return (permit, path, proof, eff_min_next), certified_snap, frozenset(rel_fx_coins)


_ORIG_HARD_LIMITS_CHECK_EQUITY = _ORIG_CHECK_EQUITY = HardLimits.check_equity
_ORIG_HARD_LIMITS_EQUITIES = HardLimits.equities
_ORIG_HARD_LIMITS_CHECK_EQUITY_DETAILS = HardLimits.check_equity_details
_ORIG_HARD_LIMITS__CHECK_EQUITY = HardLimits._check_equity
_ORIG_HARD_LIMITS_EXPOSURE_READONLY = HardLimits.exposure_readonly
_ORIG_HARD_LIMITS__EXPOSURE = HardLimits._exposure
_ORIG_HARD_LIMITS_LIABILITIES = _ORIG_LIABILITIES = HardLimits.liabilities
_ORIG_HARD_LIMITS_EXPOSURE = _ORIG_EXPOSURE = HardLimits.exposure
_ORIG_HARD_LIMITS_RECORD_ZERO_USDC = HardLimits._record_zero_usdc_liabilities
_ORIG_HARD_LIMITS_HANDLE_EXT_WARN = HardLimits._handle_external_liability_warning
_ORIG_CHECK_ORDER = HardLimits.check_order
