"""Single coordinator owns pair state; parallel workers only own individual orders."""
import inspect
import json
import math
import os
import sys
import time
import threading
import uuid
from bisect import bisect_left
from time import perf_counter
from collections import Counter, OrderedDict, deque, namedtuple
from collections.abc import Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from copy import copy, deepcopy
from functools import lru_cache
from itertools import chain, combinations, count
from decimal import Decimal, Inexact, Rounded, getcontext, ROUND_FLOOR, ROUND_CEILING, ROUND_HALF_EVEN, localcontext
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from tools.fill_sim.network import PublicClient
from tools.fill_sim.core import Book, Market, common_step, dec, walk, closing, track_interval, day, timestamp
from .accounts import (Accounts, BitgetLeverageSkipped, LeverageMismatch, isolated_margin_coverage,
                       local_positions, position_attributes, record_leverage_outcome, remote_positions)
from .policy import Instrument, close_net_bps, review, exit_reason, risk_decision, reduction_limit_price, send_review, _review_funding_cost
from .adapters import Bitget, CrossEx, validate_intent
from .execution import Executor, NONTERMINAL
from . import maker, manual_open_policy, settings as exec_settings
from .manual_open import _catalog, _digest as catalog_digest
from .manual_open_policy import fmt_decimal
from .inventory import leg_inventory, replay_pair_cashflows
from . import limits as limits_module
from .limits import (HardLimits, DEFAULT_VAR, MAX_TOTAL_USD, _ORIG_CHECK_EQUITY,
                     _ORIG_CHECK_ORDER as _ORIG_HARD_LIMITS_CHECK_ORDER,
                     _ORIG_HARD_LIMITS_CHECK_EQUITY, _ORIG_HARD_LIMITS_EQUITIES,
                     _ORIG_HARD_LIMITS_LIABILITIES, _ORIG_HARD_LIMITS_EXPOSURE,
                     _ORIG_HARD_LIMITS_CHECK_EQUITY_DETAILS, _ORIG_HARD_LIMITS__CHECK_EQUITY,
                     _ORIG_HARD_LIMITS_EXPOSURE_READONLY, _ORIG_HARD_LIMITS__EXPOSURE,
                     active_pair_read_ctx, pair_read_context)
from ._parse import (
    FrozenDict,
    book_skew_diag_enabled,
    check_funding_blacklist_row,
    decimal_context_key,
    fast_clean_txn_probes_enabled,
    fast_income_readonly_enabled,
    fast_pair_read_ctx_enabled,
    fast_path_stats_snapshot,
    gate_lag_max_skew_ms,
    ioc_send_shrink_enabled,
    ioc_shrink_max_frac,
    maker_prewal_release_enabled,
    method_unhooked,
    reconcile_batch_enabled,
    record_fast_path,
    risk_decimal_context,
    send_latency_trim_enabled,
    shadow_replay_diag_enabled,
    stage1_perf_fast_path_enabled,
    stage15_perf_fast_path_enabled,
    stage3_perf_fast_path_enabled,
    stage3c_perf_fast_path_enabled,
    stage3d_perf_fast_path_enabled,
    validate_pair_books_sides,
    ws_fifth_leg_enabled,
)
from .background import (SnapshotCache, PeriodicWorker, ACCOUNT_FAILURE_REASONS,
                         account_failure_details, exception_details, _ORIG_SNAPSHOT_CACHE_READ,
                         _ORIG_SNAPSHOT_CACHE_READ_READONLY, _ORIG_SNAPSHOT_CACHE_READ_READONLY_PROOF)
from .stops import StopLocks
from .storage import (BaselineReader, Store, _ORIG_STORE_BASELINE_REVISION, _ORIG_STORE_CACHED_META,
                      _ORIG_STORE_CACHED_NON_EXCLUDED_ORDERS, _ORIG_STORE_INST_COOLDOWNS,
                      _ORIG_STORE_ITER_ORDERS, _ORIG_STORE_ITER_ORDERS_IMPL, _ORIG_STORE_ITER_ORDERS_READONLY,
                      _ORIG_STORE_ITER_PAIRS,
                      _ORIG_STORE_META, _ORIG_STORE_META_IF_CHANGED, _ORIG_STORE_META_READONLY,
                      _ORIG_STORE_META_REVISION_ONLY, _ORIG_STORE_META_WITH_REVISION,
                      _ORIG_STORE_MUTATION_TOKEN, _ORIG_STORE_ORDERS_VERSION,
                      _ORIG_STORE_PAGES as _ORIG_STORE__PAGES, _ORIG_STORE_PAIR,
                      _ORIG_STORE_GET_PAIR, _ORIG_STORE_PAIRS,
                      _ORIG_STORE_READ_META_REVISION, _ORIG_STORE_READ_SNAPSHOT,
                      _ORIG_STORE_SAVE_ORDER, _ORIG_STORE_SET_META, _clone_json_tree)
from .public_store import (PublicStore, _ORIGINAL_BASELINE_STATE_ROW, _ORIGINAL_SAVE_BASELINE_STATES,
                           _ORIG_STORE_BASELINE_STATE, state_row)
from .baseline_cache import WindowCache, arithmetic_context
from .baseline import (BATCH_URLS, FRESH_SECONDS, RECHECK_SECONDS, WINDOW_SECONDS, INSTRUMENT_COOLDOWN_MISSING, Baseline,
                       BASELINE_HINT_SQL, VerifiedBaselineHint, _ORIG_BASELINE_REQUIRE, _ORIG_BASELINE_REQUIRE_V2,
                       _ORIG_BASELINE_SHORT_WINDOW_ASSESSMENT, _ORIGINAL_WINDOW_TRUNCATED, _baseline_revision_clean,
                       _round_ready, instrument_cooldown_active, normalize_stored_instrument_cooldowns, pair_key,
                       pair_key_v2, supported_base)
from .admission import (OpeningLimits, AdmissionError, BOOK_RETRIES, MAX_FUNDING_DIFF_BPS_H, book_skew_ms,
                        book_time, SKIP_REASONS, REVIEW_SKIP_REASONS, check_open_excluded_exchanges,
                        exec_trigger_reason, open_excluded_exchanges)
from .optw3_policy import (
    RATIO_GUARD_HIGH,
    RATIO_GUARD_LOW,
    check_favorable_reverse_liquidity,
    classify_outlier_failure,
    evaluate_missing_leg_3v,
    evaluate_peer_consensus_5v,
    evaluate_ws_synchronized_outlier,
    evidence_uses_optw3_rescue,
    favorable_settlement_horizon_ok,
    funding_decision,
    is_optw3_cex_usdt_crypto_instruments,
    optw3_funding_fingerprint,
    optw3_mode,
    optw3_modes,
    optw3_policy_fingerprint,
    try_ws_peer_refresh_snapshot,
)
from .settings import ENTRY_MODES, Settings, aster_volume_bucket, check_dex_open_switches, risk_settings, volume_floor
from .settlement_policy import (earliest_exit_deadline, is_funding_near_exit,
                                is_funding_near_open, merge_refreshed_funding,
                                min_next_funding_seconds, open_buffer_seconds)
from .sizing import size_plan
from .market import (REST_FUNDING_TTL, MarketData, OI_DATA_ERRORS, _TrackedCatalogDict,
                     _parse_instrument_oi, value_open_interests)
from .prewarm import LIVE_FUNDING_TTL, Prewarmer
from .sentinel import OpenGateSnapshot
from .ws_books import BookToken, WsBooks
from .open_interest import check_gate_send_oi, is_oi_routed, record_oi_failure
from .universe import COMMODITY_BASES, PRE_IPO_BASES, Universe, alias, check_mapping_ratio, validate_resolved_market

_ORIG_UNIVERSE_MAPPINGS = Universe.mappings
_ORIG_UNIVERSE_DECISIONS_RO = Universe._decisions_ro
_ORIG_UNIVERSE_MAPPING_LEG_ALLOWED = Universe._mapping_leg_allowed
_ORIG_STORE_MAPPING_SNAPSHOT = Store.mapping_snapshot
_ORIG_STORE_SYMBOL_MAPPINGS_SNAPSHOT = Store.symbol_mappings_snapshot
_ORIG_WINDOW_CACHE_GET = WindowCache.get
_ORIG_ACCOUNTS_FEE_SNAPSHOT_BUNDLE = Accounts.fee_snapshot_bundle
_RELEASE_STABLE_EPS_S = 0.010


def _w7_max_book_age_s(base_cap_s):
    """解析只收紧不放宽的 CROSSEX_W7_MAX_BOOK_AGE_MS（合法域 [50, 1000]；非法或越界回退 base_cap_s）。"""
    raw = os.environ.get('CROSSEX_W7_MAX_BOOK_AGE_MS')
    if raw is None or not raw.strip():
        return base_cap_s
    try:
        val = float(raw.strip())
    except (ValueError, TypeError, OverflowError):
        return base_cap_s
    if not math.isfinite(val) or val < 50.0 or val > 1000.0:
        return base_cap_s
    return min(base_cap_s, val / 1000.0)


def _is_program_snapshot_superseded_value_error(exc):
    return type(exc) is ValueError and exc.args == ('program_snapshot_superseded',)


def _is_program_snapshot_superseded_unverifiable(exc):
    return (
        isinstance(exc, ExternalUnverifiable)
        and exc.args == ('program_income_unverifiable',)
        and getattr(exc, 'diagnostic', None) == {
            'stage': 'program_income_verification',
            'condition': 'program_snapshot_superseded',
        }
    )


# 对应 ProgramAccounting.evaluate() 已知只读核验失败条件（显式排除未知错误包装 program_evidence_invalid）。
_PRESERVABLE_PROGRAM_INCOME_CONDITIONS = frozenset((
    'funding_utc_boundary_unproven',
    'funding_daily_ledger_mismatch',
    'funding_counter_ledger_mismatch',
    'funding_lifetime_missing',
    'program_funding_lifetime_missing',
    'funding_collection_counter_conflict',
    'funding_late_checkpoint_history',
    'program_funding_incomplete',
    'program_history_revised_or_missing',
    'program_snapshot_superseded',
    'program_position_mismatch',
    'program_funding_attribution_unverifiable',
    'program_accounting_pending',
    'program_position_mark_unknown',
    'program_baseline_unverifiable',
))


def _is_preservable_program_income_unverifiable(exc):
    diag = getattr(exc, 'diagnostic', None)
    return (
        isinstance(exc, ExternalUnverifiable)
        and exc.args == ('program_income_unverifiable',)
        and isinstance(diag, dict)
        and set(diag) == {'stage', 'condition'}
        and diag.get('stage') == 'program_income_verification'
        and diag.get('condition') in _PRESERVABLE_PROGRAM_INCOME_CONDITIONS
    )
_ORIG_STORE_UNIVERSE_DECISIONS_SNAPSHOT = Store.universe_decisions_snapshot
_ORIG_ACCOUNTS_CHECK_INSTRUMENTS = Accounts.check_instruments
from .external import ExternalRegistry, ExternalAdmin, ExternalUnverifiable, _ORIG_EXT_CHECK_ORDER, plain
from .external_accounting import ExternalAccounting
from .ownership import (ProgramOwnership, _ORIG_PROG_CHECK_ORDER, bounded_pair_positions, retain_crash_claims,
                        journal_positions, program_contracts, require_program_observation)
from .program_accounting import ProgramAccounting, read_program_snapshot
from .program_funding import flush_funding_ownership
from .flatness import flat_projection, FINAL_FLAT_LOCKS
from . import external_fx as external_fx_module
from .external_fx import MAX_AGE, NATIVE_USD, require_fresh_fx
from .quote_pricing import (DEFAULT_FX_DRIFT_BUFFER_BPS, entry_fx_buffer_bps,
                            entry_gross_bps, quote_usdt_bounds, require_trading_fx, trading_fx_band)
from . import position_values as position_values_module
from .position_values import key_currency, notional_values, value_snapshot, usd_value
from . import program_risk as program_risk_module
from .program_risk import (require_program_proof, program_notionals, _ORIG_REQUIRE_PROGRAM_PROOF,
                           _ORIG_REQUIRE_FRESH_FX, _ORIG_JOURNAL_FINGERPRINT)
from .watch import MAX_WATCH_CANDIDATES, WATCH_OFFSETS, RECOVERABLE, WatchCandidate
from .trigger_bus import Candidate, CandidateBus, _FloorExt, _ORIG_BUS_SET_PAIR_FLOORS, _Suppression
from .management import phase3_runtime
from .history import ALLOWED_FILTER_KINDS, HistoryStatsCollector, collect_history_stats
from .transport import AdmitWaitCollector, collect_admit_wait


_inc_bounded = maker._inc_bounded
_PREFETCH_SUBMITTING = object()


def _p4b_enabled():
    return os.environ.get('CROSSEX_OPTW_P4B_FAST_PATH', '1') != '0'


def bus_floor_f1_mode() -> str:
    mode = os.environ.get('CROSSEX_OPTW2_BUS_FLOOR_F1_MODE', 'shadow')
    if mode not in ('off', 'shadow', 'live'):
        raise ValueError('invalid_bus_floor_f1_mode')
    return mode


_STALE_PREFETCH_LIVE_TRIGGER_FRAC = 0.35
_STALE_PREFETCH_LIVE_COOLDOWN_FRAC = 0.20
_STALE_PREFETCH_LIVE_COOLDOWN_CAP = 0.25
_STALE_PREFETCH_LIVE_CONTINUOUS_CAP = 6.0
_STALE_PREFETCH_LIVE_CUMULATIVE_CAP = 8.0
_STALE_PREFETCH_LIVE_HEDGE_CACHE_FRAC = 0.50
_STALE_PREFETCH_LIVE_SYNC_GRACE_CAP = 0.35
_STALE_PREFETCH_LIVE_SYNC_MIN_GAP = 0.08
_STALE_PREFETCH_LIVE_SYNC_MAX_PER_GEN = 3
_STALE_PREFETCH_BRIDGEABLE_STATUSES = frozenset(('exchange_ts_lag', 'contract_quiet'))

_WS_PEER_PREFETCH_MAX_INFLIGHT = 2
_WS_PEER_PREFETCH_COOLDOWN_S = 2.5
_WS_PEER_PREFETCH_EX_GAP_S = 0.5
_WS_PEER_PREFETCH_TIMEOUT_S = 1.2
_WS_PEER_PREFETCH_CACHE_MAX = 256
_WS_PEER_PREFETCH_COOLDOWN_MAX = 512
_WS_PEER_PREFETCH_CLOCK_DRIFT_S = 0.5
_WS_PEER_SHADOW_QUIET_MAX_AGE_S = 5.0
_OPTW3_BLOCKED_BASES = PRE_IPO_BASES | COMMODITY_BASES
_DEC_ONE = dec(1)


def _ws_sync_peer_prefetch_mode() -> str:
    raw = os.environ.get('CROSSEX_OPTW3_WS_SYNC_PEER_PREFETCH')
    mode = raw.strip().lower() if isinstance(raw, str) else 'off'
    return mode if mode in ('off', 'live') else 'off'


def _ws_peer_prefetch_cooldown_seconds(environ=None) -> float:
    """解析旁观 REST 预取同币同所冷却秒数（默认 2.5s，安全闭区间 [0.5, 30.0]）。"""
    env = os.environ if environ is None else environ
    raw = env.get('CROSSEX_OPTW3_PEER_PREFETCH_COOLDOWN_S', '')
    if raw is None:
        return _WS_PEER_PREFETCH_COOLDOWN_S
    if isinstance(raw, bool) or not isinstance(raw, str):
        raise ValueError('invalid_peer_prefetch_cooldown')
    text = raw.strip()
    if not text:
        return _WS_PEER_PREFETCH_COOLDOWN_S
    if '_' in text:
        raise ValueError('invalid_peer_prefetch_cooldown')
    try:
        val_d = dec(text)
    except Exception:
        raise ValueError('invalid_peer_prefetch_cooldown') from None
    if not val_d.is_finite() or not (dec('0.5') <= val_d <= dec('30')):
        raise ValueError('invalid_peer_prefetch_cooldown')
    val_f = float(val_d)
    if not math.isfinite(val_f) or not (0.5 <= val_f <= 30.0):
        raise ValueError('invalid_peer_prefetch_cooldown')
    return val_f


def excluded_ref_prune_enabled(environ=None) -> bool:
    """是否允许原生单所偏离校验失败后剔除已排除且相对清洁锚异常的旁观参考所（默认 '1'；仅接受 '0'/'1'）。"""
    env = os.environ if environ is None else environ
    raw = env.get('CROSSEX_EXCLUDED_REF_PRUNE')
    if raw is None:
        return True
    if raw == '1':
        return True
    if raw == '0':
        return False
    raise ValueError('invalid_excluded_ref_prune')


def _evidence_uses_outlier_rescue(ev) -> bool:
    return bool(
        evidence_uses_optw3_rescue(ev)
        or (isinstance(ev, dict) and ev.get('excluded_ref_pruned'))
    )


def _ws_reject_limits_key(opening_limits, optw3_ff, excluded_ex, excluded_ref_prune=None):
    """构造 WS 独立拒绝/post-gate 缓存的约束指纹（默认开启 excluded_ref_prune 时保持原 2/3/4 元组向后兼容）。"""
    base = (opening_limits.funding_rate_8h, opening_limits.funding_diff_bps_h)
    prune_on = excluded_ref_prune_enabled() if excluded_ref_prune is None else bool(excluded_ref_prune)
    if not prune_on:
        return (*base, optw3_ff, ('open_excluded_exchanges', tuple(sorted(excluded_ex))),
                ('excluded_ref_prune', False))
    if excluded_ex:
        return (*base, optw3_ff, ('open_excluded_exchanges', tuple(sorted(excluded_ex))))
    if optw3_ff[1] != 'off':
        return (*base, optw3_ff)
    return base


def _ws_sync_3v_mode() -> str:
    raw = os.environ.get('CROSSEX_OPTW3_WS_SYNC_3V')
    mode = raw.strip().lower() if isinstance(raw, str) else 'off'
    return mode if mode in ('off', 'shadow', 'live') else 'off'


def stale_prefetch_mode() -> str:
    mode = os.environ.get('CROSSEX_OPTW2_STALE_PREFETCH_MODE', 'off')
    if mode not in ('off', 'shadow', 'live'):
        raise ValueError('invalid_stale_prefetch_mode')
    return mode


def _safe_stale_prefetch_mode() -> str:
    try:
        return stale_prefetch_mode()
    except ValueError:
        return 'off'


def _safe_f1_mode():
    try:
        return bus_floor_f1_mode()
    except ValueError:
        return 'off'


def _certified_fee_floor_bps(legs, values, now, bps, req_f0, taker_snaps, maker_snaps) -> tuple[Decimal, float] | None:
    def read(snaps, leg, minimum):
        snap = snaps[leg.market.key]
        rate = dec(snap.rate)
        if not (0 <= now - snap.captured_at < 3600 and minimum <= rate < dec('.02')):
            raise ValueError('invalid_floor_fee')
        return max(dec(0), rate), snap.captured_at + 3600.0

    try:
        if legs[0].spec.quote != 'USDT' or legs[1].spec.quote != 'USDT':
            return None
        bps, req_f0 = dec(bps), dec(req_f0)
        if not bps.is_finite() or not req_f0.is_finite():
            return None
        (t0, e0), (t1, e1) = (read(taker_snaps, leg, dec(0)) for leg in legs)
        expiry = min(e0, e1)
        fee = 2 * (t0 + t1) * 10000
        if values.get('maker_enabled') == 1:
            (m0, me0), (m1, me1) = (read(maker_snaps, leg, dec('-.005')) for leg in legs)
            expiry = min(expiry, me0, me1)
            # Any qualifying fill already meets F0. Sell-side fees scale with sell / buy.
            r_min = min(dec(1), max(dec(0), 1 + (bps + req_f0) / 10000))
            fee = min(fee, (m0 + t0 + r_min * 2 * t1) * 10000,
                      (2 * t0 + r_min * (m1 + t1)) * 10000)
        if fee.is_finite() and fee > 0:
            return fee, expiry
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        return None
    return None


def _floor_level(legs, values, now, bps, snapshots):
    minimum, target = dec(values['min_excess_bps']), dec(values['min_target_net_bps'])
    frac = dec(values['convergence_fraction'])
    fx = entry_fx_buffer_bps(legs[0].spec.quote, legs[1].spec.quote,
                             values.get('fx_drift_buffer_bps', DEFAULT_FX_DRIFT_BUFFER_BPS))
    required = max(minimum + fx, (target + fx) / frac)
    expiry = None
    if snapshots is not None:
        certified = _certified_fee_floor_bps(legs, values, now, bps, required, *snapshots)
        if certified is not None:
            fee, expiry = certified
            required = max(minimum + fee, (target + fee) / frac)
    return math.nextafter(float((bps + required - 1) / 10000), -math.inf), expiry


def _nextafter_4ulp_down(x: float) -> float:
    for _ in range(4):
        x = math.nextafter(x, -math.inf)
    return x


def _nextafter_4ulp_up(x: float) -> float:
    for _ in range(4):
        x = math.nextafter(x, math.inf)
    return x


def _floor_levels_split(legs, values, now, bps, snapshots) -> tuple[float, float, float, float | None] | None:
    """阶段 3D WP-9B 零假阴性分腿地板 (e0_taker, e1_m0, e2_m1, fee_expiry)：精确反解 maker_hedge_buffer_bps，绝不放大 1/frac 倍。"""
    def _read_fee(snaps, leg, minimum):
        snap = snaps[leg.market.key]
        rate = dec(snap.rate)
        if not (0 <= now - snap.captured_at < 3600 and minimum <= rate < dec('.02')):
            raise ValueError('invalid_floor_fee')
        return max(dec(0), rate), snap.captured_at + 3600.0

    try:
        bps_d = dec(bps)
        minimum = dec(values['min_excess_bps'])
        target = dec(values.get('min_target_net_bps', 5))
        frac = dec(values['convergence_fraction'])
        if not (bps_d.is_finite() and minimum.is_finite() and target.is_finite()
                and frac.is_finite() and dec('0.5') <= frac <= dec('0.9')):
            return None
        bq, sq = legs[0].spec.quote, legs[1].spec.quote
        fx = entry_fx_buffer_bps(bq, sq, values.get('fx_drift_buffer_bps', DEFAULT_FX_DRIFT_BUFFER_BPS))
        req_f0 = max(minimum + fx, (target + fx) / frac)
        expiry = None
        f_taker = f_m0 = f_m1 = dec(0)
        maker_on = values.get('maker_enabled') == 1
        if snapshots is not None and bq == 'USDT' and sq == 'USDT':
            taker_snaps, maker_snaps = snapshots
            try:
                (t0, te0), (t1, te1) = (_read_fee(taker_snaps, leg, dec(0)) for leg in legs)
            except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
                pass
            else:
                expiry = min(te0, te1)
                f_taker = 2 * (t0 + t1) * 10000
                if maker_on:
                    r_min = min(dec(1), max(dec(0), 1 + (bps_d + req_f0) / 10000))
                    try:
                        m0, me0 = _read_fee(maker_snaps, legs[0], dec('-.005'))
                        expiry = min(expiry, me0)
                    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
                        m0 = dec(0)
                    try:
                        m1, me1 = _read_fee(maker_snaps, legs[1], dec('-.005'))
                        expiry = min(expiry, me1)
                    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
                        m1 = dec(0)
                    f_m0 = (m0 + t0 + r_min * 2 * t1) * 10000
                    f_m1 = (2 * t0 + r_min * (m1 + t1)) * 10000
        req_taker = max(minimum + f_taker + fx, (target + f_taker + fx) / frac)
        eps_bps = dec('1e-6')
        e_taker = (bps_d + req_taker - eps_bps) / 10000
        if maker_on:
            req_m0 = max(minimum + f_m0 + fx, (target + f_m0 + fx) / frac)
            req_m1 = max(minimum + f_m1 + fx, (target + f_m1 + fx) / frac)
            buf = dec(0)
            if (maker.quote_maker is maker._ORIG_QUOTE_MAKER
                    and maker._candidate is maker._ORIG_CANDIDATE):
                raw_buf = dec(values.get('maker_hedge_buffer_bps', 3))
                if raw_buf.is_finite() and dec(1) <= raw_buf <= dec(15):
                    buf = raw_buf
            e_m0 = (bps_d + req_m0 - eps_bps + buf) / (dec(10000) - buf)
            e_m1 = (dec(1) + (bps_d + req_m1 - eps_bps) / dec(10000)) * (dec(1) + buf / dec(10000)) - dec(1)
        else:
            e_m0 = e_m1 = e_taker
        vals = (float(e_taker), float(e_m0), float(e_m1))
        if not all(math.isfinite(v) for v in vals):
            return None
        return (_nextafter_4ulp_down(vals[0]), _nextafter_4ulp_down(vals[1]),
                _nextafter_4ulp_down(vals[2]), expiry)
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


def _maker_leg_preference_key(cand, evidence, instruments, books, turnovers):
    m = cand['maker_leg']
    bid, ask = dec(books[m].bids[0][0]), dec(books[m].asks[0][0])
    spread = (ask - bid) / ((ask + bid) / 2) * 10000
    top_p, top_q = (books[m].asks if m else books[m].bids)[0]
    mult = dec(cand['hedge_depth_mult'])
    return (int(mult >= 6), int(instruments[m].market.exchange != evidence.get('outlier_exchange')),
            -spread, dec(cand['hedge_depth_usd']), -dec(top_p) * dec(top_q), dec(turnovers[m]),
            dec(cand['target_net_bps']), mult)


def _p4a_enabled():
    return os.environ.get('CROSSEX_OPTW_P4A_FAST_PATH', '1') != '0'


_ORIG_RISK_SETTINGS = limits_module.risk_settings
_ORIG_DEBT_ATTRIBUTION = limits_module.debt_attribution
_ORIG_FX_QUOTE_BAND = external_fx_module.quote_band
_ORIG_FX_CHECKED_QUOTE = external_fx_module.checked_quote
_ORIG_PREWARMER_FUNDING = Prewarmer.funding
_ORIG_PREWARMER_INTERESTS = Prewarmer.interests
_ORIG_PREWARMER_PREFLIGHT_VERSIONS = Prewarmer.preflight_versions
_ORIG_ACCOUNTS_FEE_PRESENCE_VERSIONS = Accounts.fee_presence_versions
_ORIG_OPENING_LIMITS_FUNDING = OpeningLimits.funding
_ORIG_OPENING_LIMITS_FLAT = OpeningLimits.flat
_ORIG_OPENING_LIMITS_RESTRICTED = OpeningLimits.restricted
_EMPTY_DECISIONS_SENTINEL = object()
_OPTW3_SHARED_SYNC_KEYS = ('sync_ctx', 'pruned_sync_ctx', 'expected_cex_venues')


def _mutation_sample(store):
    try:
        return store.mutation_token()
    except Exception:
        return None


def _funding_unavailable_permanent(warmer, instruments, now):
    permanent = False
    try:
        routing = (warmer.market.lighter_routing() if any(i.market.exchange == 'lighter' for i in instruments)
                   else {})
        with warmer.lock:
            for inst in instruments:
                snap = warmer.current.get(inst.market.key)
                history = warmer.history.get(inst.market.key)
                if snap and now < snap['captured_at'] or history and now < history[0]:
                    return False
                if inst.market.exchange == 'lighter':
                    mid = routing.get(inst.market.raw_symbol)
                    if (type(mid) is not int or (snap and snap.get('market_id') != mid)
                            or (history and (len(history) < 4 or history[3] != mid))):
                        return False
                if not snap or not history:
                    permanent = True
                    continue
                cap, nxt, end = snap['captured_at'], snap['next'], history[1]
                if all(type(t) in (int, float) and math.isfinite(t) for t in (cap, nxt, end)):
                    permanent |= now - cap >= LIVE_FUNDING_TTL or now >= min(end, nxt - 5)
        return permanent
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, ArithmeticError):
        return False


def _oi_missing_permanent(warmer, instruments, now):
    try:
        if not method_unhooked(warmer, 'interests', _ORIG_PREWARMER_INTERESTS):
            return False
        routed = [inst for inst in instruments if is_oi_routed(inst.market)]
        if not routed:
            return False
        lighter_routing = (
            warmer.market.lighter_routing()
            if any(inst.market.exchange == 'lighter' for inst in routed)
            and hasattr(warmer.market, 'lighter_routing')
            else {}
        )
        permanent = False
        with warmer.lock:
            for inst in routed:
                key = inst.market.key
                raw = warmer.oi.get(key)
                oi_at = warmer.oi_at.get(key)
                if oi_at is not None and now < oi_at:
                    return False
                if inst.market.exchange == 'lighter':
                    mid = lighter_routing.get(inst.market.raw_symbol)
                    if type(mid) is not int or mid < 0:
                        return False
                if not raw:
                    permanent = True
                    continue
                if type(oi_at) in (int, float) and math.isfinite(oi_at) and now - oi_at >= 300:
                    permanent = True
                    continue
                try:
                    if inst.market.exchange == 'lighter':
                        _parse_instrument_oi(inst, raw, None, now, expected_market_id=lighter_routing[inst.market.raw_symbol])
                    else:
                        _parse_instrument_oi(inst, raw, None, now)
                except Exception:
                    if isinstance(raw, dict):
                        for ts_k in ('mark_at', 'time', 'ts'):
                            mt = raw.get(ts_k)
                            if type(mt) in (int, float) and (mt > now or mt / 1000.0 > now):
                                return False
                    permanent = True
        return permanent
    except Exception:
        return False


def _actual_fee_missing_permanent(accounts, instruments, now):
    try:
        if not isinstance(accounts, Accounts):
            return False
        with accounts._fee_lock:
            snaps = accounts.fee_snapshots
            missing_or_expired = False
            for inst in instruments:
                snap = snaps.get(inst.market.key)
                if snap is None:
                    missing_or_expired = True
                elif now < snap.captured_at:
                    return False
                elif now - snap.captured_at > 3600:
                    missing_or_expired = True
            return missing_or_expired
    except Exception:
        return False


def _funding_near_flip_at(funding, now):
    if not isinstance(funding, (list, tuple)) or len(funding) != 2:
        return None
    try:
        now_d = dec(now)
        near = []
        for row in funding:
            if (not isinstance(row, dict) or not row.get('history_ok')
                    or any(isinstance(row[k], bool) or not dec(row[k]).is_finite() for k in ('captured_at', 'next'))
                    or not 0 <= now_d - dec(row['captured_at']) <= 300):
                return None
            nxt = dec(row['next'])
            if nxt - now_d < open_buffer_seconds(row):
                near.append(nxt)
        return min(near) if near and now_d < min(near) else None
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None


def _funding_diff_real_breach(funding, opening_limits, *, now=None, stress_seconds=None, mode=None):
    if not isinstance(funding, (list, tuple)) or len(funding) != 2:
        return False
    try:
        dec_result = funding_decision(
            funding, opening_limits, mode=mode, now=now, stress_seconds=stress_seconds,
            hard_max_diff_bps_h=MAX_FUNDING_DIFF_BPS_H,
        )
        if dec_result.subreason == 'invalid_funding_rows':
            return False
        return not dec_result.allowed
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return False


def _funding_evidence_until(warmer, instruments, funding, *, oi_rows=None):
    def valid(value):
        return type(value) is int or type(value) is float and math.isfinite(value)

    bounds = []
    try:
        with risk_decimal_context():
            with warmer.lock:
                for inst in instruments:
                    key = inst.market.key
                    snap, history = warmer.current.get(key), warmer.history.get(key)
                    if not snap or not history:
                        return None
                    cap, nxt, end = snap['captured_at'], snap['next'], history[1]
                    if not all(valid(t) for t in (cap, nxt, end)):
                        return None
                    bounds.extend((dec(cap) + dec(LIVE_FUNDING_TTL), dec(end), dec(nxt) - dec(5)))
            for row in funding:
                cap = row['captured_at']
                if not valid(cap):
                    return None
                bounds.append(dec(cap) + dec(300))
            if oi_rows is not None:
                if (any(inst.market.exchange == 'lighter' for inst in instruments)
                        or not method_unhooked(warmer, 'interests', _ORIG_PREWARMER_INTERESTS)):
                    return None
                for n, inst in enumerate(instruments):
                    if is_oi_routed(inst.market):
                        row = oi_rows[n]
                        at = row['at']
                        if not valid(at):
                            return None
                        bounds.append(dec(at) + dec(300))
                        mark_at = (row.get('evidence') or {}).get('mark_at')
                        if mark_at is not None:
                            if isinstance(mark_at, bool):
                                return None
                            mark_d = dec(mark_at)
                            if not mark_d.is_finite():
                                return None
                            bounds.append(mark_d + dec(300))
            return min(bounds, default=None)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, ArithmeticError):
        return None


def _zero_usdc_anchors_synced(limits_obj, snapshot):
    assets = ((snapshot.get('raw_accounts') or {}).get('crossex') or {}).get('assets')
    if not isinstance(assets, list):
        return True
    stamp = snapshot.get('captured_at')
    if type(stamp) not in (int, float) or not math.isfinite(stamp):
        return True
    liab_groups = {(d.get('exchange_type'), d.get('coin'))
                   for d in (snapshot.get('liabilities') or ()) if isinstance(d, dict)}
    anchors = limits_obj.store.meta_readonly(limits_module.USDC_LIABILITY_ZERO_KEY, {}) or {}
    if not isinstance(anchors, dict):
        return False
    max_ms = bad_groups = None
    with limits_obj.lock:
        for grp in limits_module.PROGRAM_USDC_LIABILITY_GROUPS:
            if grp in liab_groups:
                continue
            try:
                matched = [a for a in assets if (a.get('exchange_type'), a.get('coin')) == grp]
                if len(matched) == 1 and dec(matched[0].get('liability', 0)) == 0:
                    prev = anchors.get(f"{grp[0]}|{grp[1]}")
                    if prev is None:
                        return False
                    if prev < stamp:
                        if max_ms is None:
                            max_ms, bad_groups = limits_obj._usdc_max_order_ms()
                        if grp in bad_groups:
                            return False
                        latest = max_ms.get(grp)
                        if latest is not None and latest > prev * 1000:
                            return False
            except Exception:
                continue
    return True


_FundingReject = namedtuple('_FundingReject', 'warmer ws epochs versions config limits stop token ctx min_now until reason')
_HedgeShadowPrefetch = namedtuple(
    '_HedgeShadowPrefetch',
    'pair instrument reservation quantity max_age mode gen expected_epoch ws_session phase3_version values instruments bypass_cooldown sync_token fault_ver',
    defaults=(False, None, None),
)
_StalePrefetchRecord = namedtuple(
    '_StalePrefetchRecord',
    'gen pair_id maker_cid market_key ws_session phase3_version expected_epoch book fetched_mono adverse remaining_qty sync_token',
    defaults=(None,),
)


def _reject_matches(rec, warmer, ws, epochs, versions, config, stop, token, ctx, now):
    if (token is None or rec.warmer is not warmer or rec.ws is not ws or rec.epochs != epochs
            or rec.versions != versions or rec.config != config or rec.stop != stop or rec.token != token
            or rec.ctx != ctx or not method_unhooked(warmer, 'interests', _ORIG_PREWARMER_INTERESTS)):
        return False
    try:
        at = dec(now)
        return at >= rec.min_now and (rec.until is None or at < rec.until)
    except (TypeError, ValueError, ArithmeticError):
        return False


_ORIG_KEY_TOKEN = Store.indep_reject_key_token
_ORIG_TIME = time.time
_NATIVE_BASELINE = Baseline
_BASELINE_WRITERS = {name: getattr(Baseline, name) for name in (
    'record', 'record_v2', '_record', '_clear_quotes', '_record_round', '_record_states',
    '_record_v2_states', '_record_key_states', '_v1_round_keys', '_retain_bases', '_v1_samples',
    '_v2_samples', '_publishable_round_states', '_unverified_window', '_prepare_round_rows',
    '_round_row', '_save_round_states', '_calculate', '_is_window_truncated', '_state', 'status',
    'status_v2', '_calculate_and_save_v2', 'inflight_round', '_inflight_round_at')}
_BASELINE_STORE_METHODS = {name: getattr(Store, name) for name in (
    '_baseline_state_row', 'save_baseline_states', 'save_baseline_state', 'add_baseline_samples',
    'prune_baseline_states', 'prune_expired_baseline_samples', 'set_meta', 'write_public',
    'replace_public_rows', 'transaction', 'meta',
    'cached_meta', 'baseline_samples', 'baseline_window', '_baseline_window_snapshot', 'baseline_reader',
    'baseline_revision', 'baseline_revisions', 'baseline_state', 'baseline_states', 'checkpoint_wal')}
_PUBLIC_BASELINE_METHODS = {name: getattr(PublicStore, name) for name in (
    'save_baseline_state', 'prune_baseline_states', 'write_public', 'replace_public_rows')}
_BASELINE_READER_METHODS = {name: getattr(BaselineReader, name) for name in (
    'iter_baseline_windows', '_incremental_samples', 'baseline_samples', 'baseline_window',
    '_baseline_window_snapshot', 'baseline_revision', 'baseline_revisions', 'snapshot')}
ACCOUNT_RECOVERY_SNAPSHOTS = 3
ALLOWED_HISTORY_ENDPOINTS = frozenset((
    '/api/v4/crossex/account_book',
    '/api/v4/crossex/history_positions',
    '/api/v4/crossex/history_trades',
    '/api/v3/account/financial-records',
    '/api/v3/position/history-position',
))
ALLOWED_ADMIT_KEYS = frozenset(
    f'{venue}:{group}'
    for venue in ('gate', 'bitget')
    for group in ('account', 'position', 'query', 'write', 'fee')
)
ALLOWED_REFRESH_FAILURE_REASONS = ACCOUNT_FAILURE_REASONS | frozenset((
    'account_refresh_unavailable',
    'account_request_failed',
    'unknown',
))


class DailyBaselinePending(ValueError):
    """The UTC date changed while processing the previous day's snapshot."""


import re as _re


def book_timing_details(instruments,books,started,fetched,now,attempt,checkpoint,timings=()):
    """Diagnostics only (book_skew/book_stale): per-leg ages in ms, never book contents."""
    def ms(value):
        try:
            return round(float(value)*1000,1)
        except (TypeError,ValueError,ArithmeticError):
            return None
    legs=[]
    for n,(i,book) in enumerate(zip(instruments,books)):
        timing=timings[n] if n<len(timings) else {}
        leg=dict(exchange=i.market.exchange,fetched=False,receipt_age_ms=None,exchange_age_ms=None,
                 queue_wait_ms=timing.get('queue_wait_ms'),wire_ms=timing.get('wire_ms'),
                 limiter_blocked=timing.get('limiter_blocked'))
        try:
            row=None if book is None else (book if isinstance(book,dict) else book.to_dict())
            exchange_at=row.get('exchange_at') if row else None
            leg.update(fetched=row is not None,
                receipt_age_ms=ms(now-float(row['received_at'])) if row else None,
                exchange_age_ms=ms(now-float(exchange_at)) if exchange_at is not None else None)
        except Exception:
            pass
        legs.append(leg)
    skew=book_skew_ms(books) if all(b is not None for b in books) else None
    return dict(attempt=attempt,checkpoint=checkpoint,fetch_ms=ms(fetched-started),
                review_ms=ms(now-started),skew_ms=None if skew is None else float(skew),legs=legs)


def review_failure_details(error):
    """Type, innermost module:line and a snake_case local reason code only."""
    details=exception_details(error)
    if (type(error) in (ValueError,KeyError) and len(error.args)==1 and type(error.args[0]) is str
            and _re.fullmatch(r'[a-z][a-z0-9_]{0,63}',error.args[0])):
        details['cause']=error.args[0]
    return details


def oi_missing_error(instruments, legs, stage, kind, failures=(), *, unmatched=(), error=None):
    if error is None:
        error=AdmissionError('oi_missing')
    try:
        observed={row['leg']:row for row in failures if row['stage']==stage}
        rows=[]
        legs=list(legs)
        cause='missing OI value' if stage=='value' else None
        if not legs and unmatched:
            # Extra responses or a missing unrouted slot cannot be attributed to one venue.
            legs,kind,cause=unmatched,'parse_invalid','payload_count_mismatch'
        for n in legs:
            if n in observed:
                rows.append(observed[n])
            else:
                record_oi_failure(rows,n,instruments[n].market,stage,kind,cause)
        error.details={'oi_failures':rows}
        if stage in ('send', 'release'):
            error.gate_oi_details = {'oi_failures': bounded_oi_failures(rows)}
    except Exception:
        pass  # Diagnostics never change the rejection.
    return error


def bounded_oi_failures(failures):
    """Copy only bounded, serializable fields into the durable SKIP event."""
    if type(failures) not in (list, tuple):
        raise TypeError('invalid OI failures')
    rows = []
    for source in failures[:4]:
        leg = source['leg']
        if type(leg) is not int or not 0 <= leg <= sys.maxsize:
            raise ValueError('invalid OI leg index')
        row = {'leg': leg}
        for key, limit in (('exchange', 16), ('raw_symbol', 40), ('stage', 16), ('kind', 24), ('error', 80)):
            if key == 'error' and key not in source:
                continue
            value = source[key]
            if type(value) is not str:
                raise TypeError('invalid OI text field')
            row[key] = value.encode('ascii', errors='replace')[:limit].decode('ascii')
        if 'age_s' in source:
            age = float(source['age_s'])
            if not math.isfinite(age):
                raise ValueError('nonfinite OI age')
            row['age_s'] = age
        rows.append(row)
    while rows and len(json.dumps(rows).encode('utf-8')) > 1024:
        rows.pop()
    return rows


def _supported_options(func, **options):
    target = func.side_effect if callable(getattr(func, 'side_effect', None)) else func
    try:
        params = inspect.signature(target).parameters
    except (TypeError, ValueError):
        return {}
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return options
    return {k: v for k, v in options.items() if k in params and params[k].kind != inspect.Parameter.POSITIONAL_ONLY}


def _call_size_plan(common, books, interests, values, available, now, hard_leg_usd, *, edge_check=None,
                    depth_band_bps=3, allow_step_down=True):
    options = {'hard_leg_usd': hard_leg_usd, 'depth_band_bps': depth_band_bps}
    if not allow_step_down:
        options['allow_step_down'] = False
    if edge_check is not None:
        options['edge_check'] = edge_check
    if size_plan is not _ORIG_SIZE_PLAN:
        options = _supported_options(size_plan, **options)
    return size_plan(common, books, interests, values, available, now, **options)


def _taker_top_below_floor(books, bq, sq, fees, effective, min_net, min_target, frac, fx_band, fx_buf, now):
    ctx = getcontext()
    if ctx.prec < 28 or ctx.traps[Inexact] or ctx.traps[Rounded]:
        return False

    def below_floor():
        cost = 2 * sum(map(dec, fees)) * 10000 + fx_buf
        minimum = max(min_net + cost, (min_target + cost) / frac)
        gross = entry_gross_bps(bq, sq, books[0].asks[0][0], books[1].bids[0][0], fx_band=fx_band, now=now)
        return gross - effective + dec('1e-6') < minimum

    try:
        with localcontext():
            if not below_floor():
                return False
        with risk_decimal_context(rounding=ROUND_HALF_EVEN):
            return below_floor()
    except (ArithmeticError, IndexError, TypeError, ValueError):
        return False


def _taker_top_prices(books):
    ask = min((dec(p) for p, q in books[0].asks if dec(q) > 0), default=None)
    bid = max((dec(p) for p, q in books[1].bids if dec(q) > 0), default=None)
    if ask is None or bid is None or ask <= 0:
        raise AdmissionError('review_rejected')
    return ask, bid


def _taker_depth_band(top_prices, top_excess, fee_bps, funding, values, now, *, fx_buf=dec(0), pricing_bounds=None):
    """扣除首档手续费、资金费（含异币折汇边界）及异币入场缓冲，按剩余价差确定允许计入预算的深度。"""
    cost = fee_bps + dec(fx_buf) + _review_funding_cost(funding, now, values.get('funding_stress_seconds', -1),
                                                        [dict(notional=p) for p in top_prices],
                                                        pricing_bounds=pricing_bounds)
    required = max(dec(values['min_excess_bps']) + cost,
                   (dec(values.get('min_target_net_bps', 5)) + cost) / dec(values.get('convergence_fraction', .5)))
    gap = required - top_excess
    return min(dec(25), max(dec(3), -gap)), gap


def _spec_feasible(instruments, books, values, hard_leg_usd, maker_rates=()):
    """判断静态合约最小单量/最小名义额是否在当前价格下至少存在一条合法上限内的开仓路径。"""
    from tools.fill_sim.core import common_step
    common = [i.common() for i in instruments]
    step = common_step(*(c.spec.qty_step for c in common))
    native_caps = [dec(c.spec.max_qty) for c in common if c.spec.max_qty is not None]
    max_cap_qty = min(native_caps) if native_caps else None
    cap = min(dec(values['order_usd_max']), dec(hard_leg_usd), dec(150))
    try:
        ask, bid = _taker_top_prices(books)
        t_prices = [dec(maker.ceil_tick(ask * dec('1.0003'), common[0].tick)),
                    max(bid, dec(maker.floor_tick(bid * dec('0.9997'), common[1].tick)))]
        q_taker = max(maker.ceil_step(max(dec(c.spec.min_qty), dec(c.spec.min_notional) / p), step)
                      for c, p in zip(common, t_prices))
        if (max_cap_qty is None or q_taker <= max_cap_qty) and all(q_taker * p <= cap for p in t_prices):
            return True
    except Exception:
        pass
    if values.get('maker_enabled') == 1:
        maker_cap = min(cap, dec(values.get('maker_order_usd_max', 15)))
        buffer = dec(values.get('maker_hedge_buffer_bps', 3))
        steps = [c.spec.qty_step for c in common]
        for m_leg, inst in enumerate(instruments):
            if inst.market.key not in maker_rates:
                continue
            try:
                h_leg = 1 - m_leg
                p_m = (maker.ceil_tick(books[1].asks[0][0], common[1].tick) if m_leg
                       else maker.floor_tick(books[0].bids[0][0], common[0].tick))
                ref_h = dec(books[h_leg].bids[0][0] if h_leg else books[h_leg].asks[0][0])
                p_h = (maker.floor_tick(ref_h * (1 - buffer / 10000), common[h_leg].tick) if h_leg
                       else maker.ceil_tick(ref_h * (1 + buffer / 10000), common[h_leg].tick))
                if p_m <= 0 or p_h <= 0:
                    continue
                min_m = maker.ceil_step(max(dec(common[m_leg].spec.min_qty), dec(common[m_leg].spec.min_notional) / p_m), steps[m_leg])
                min_h = maker.ceil_step(max(dec(common[h_leg].spec.min_qty), dec(common[h_leg].spec.min_notional) / p_h), step)
                q_m = maker.ceil_step(max(min_m, min_h), step)
                if q_m <= max_cap_qty and q_m * p_m <= maker_cap and q_m * p_h <= cap:
                    return True
            except Exception:
                continue
    return False


def _refresh_account_fees(accounts, instruments, *, max_age_seconds=None):
    options = {'prune': True}
    if max_age_seconds is not None:
        options['max_age_seconds'] = max_age_seconds
    return accounts.fees(instruments, **_supported_options(accounts.fees, **options))


def _native_baseline_store(store):
    return (type(store) is Store
            and PublicStore._baseline_state_row is _ORIGINAL_BASELINE_STATE_ROW
            and PublicStore.save_baseline_states is _ORIGINAL_SAVE_BASELINE_STATES
            and all(getattr(PublicStore, name, None) is original for name, original in _PUBLIC_BASELINE_METHODS.items())
            and all(getattr(BaselineReader, name, None) is original for name, original in _BASELINE_READER_METHODS.items())
            and all(method_unhooked(store, name, original) for name, original in _BASELINE_STORE_METHODS.items()))


def _shutdown_pool(pool, deadline, *, cancel):
    pool.shutdown(wait=False, cancel_futures=cancel)
    # ThreadPoolExecutor has no timed join. shutdown() prevents new threads.
    threads = tuple(pool._threads)
    for thread in threads:
        thread.join(max(0., deadline - time.monotonic()))
    return not any(thread.is_alive() for thread in threads)


class _ColdPrefetchBudget:
    """Serialize cold reads per venue, independently of periodic prewarming."""

    def __init__(self):
        self.condition = threading.Condition()
        self.in_flight = set()
        self.retry_at = {}

    def acquire(self, exchange, remaining, mono):
        with self.condition:
            while exchange in self.in_flight:
                if not self.condition.wait(remaining()):
                    return False
            remaining()
            if mono() < self.retry_at.get(exchange, -math.inf):
                return False
            self.in_flight.add(exchange)
            return True

    def finish(self, exchange, retry_at):
        with self.condition:
            self.in_flight.remove(exchange)
            if retry_at is None:
                self.retry_at.pop(exchange, None)
            else:
                self.retry_at[exchange] = retry_at
            self.condition.notify_all()


class _ColdFeeReads(Accounts):
    """Stage one leg's native fee refresh, including a possible revocation."""
    def __init__(self, accounts, remaining):
        def bounded(http):
            def request(*args, **kwargs):
                return http.request(*args, **kwargs, deadline=time.monotonic() + remaining())
            return SimpleNamespace(request=request)

        super().__init__(CrossEx(bounded(accounts.cross.http)), Bitget(bounded(accounts.bitget.http)),
                         clock=accounts.clock)


class _ColdMarketReads:
    """Run native funding parsers against private snapshots for a single leg."""
    current_funding = MarketData.current_funding
    _fetch_funding = MarketData._fetch_funding
    phase3_funding = MarketData.phase3_funding
    open_interest_payloads = MarketData.open_interest_payloads
    _fetch_dex_funding_leg = MarketData._fetch_dex_funding_leg
    _publish_settlements = MarketData._publish_settlements
    _store_binance_funding_info = MarketData._store_binance_funding_info
    _store_funding_info = MarketData._store_funding_info

    def __init__(self, market, remaining, key):
        self.market, self.remaining = market, remaining
        self.client = PublicClient(market.client.limiter, self._read)
        with market._funding_lock:
            self.version = market._funding_versions.get(key, 0)
            self._funding_versions = {key: self.version}
            self._current_rates = {key: market._current_rates[key]} if key in market._current_rates else {}
            self._settlements = {key: market._settlements[key]} if key in market._settlements else {}
        self._funding_info_cache = {}

    def publish(self, key):
        # Caller holds the market lock. A foreground refresh takes precedence.
        market = self.market
        if market._funding_versions.get(key, 0) != self.version:
            return
        if self._funding_versions[key] != self.version:
            market._current_rates[key] = self._current_rates[key]
            market._settlements[key] = self._settlements[key]
            market._funding_versions[key] = self._funding_versions[key]
        for ex, entry in self._funding_info_cache.items():
            if entry['at'] >= market._funding_info_cache.get(ex, {}).get('at', 0):
                market._funding_info_cache[ex] = entry

    def __getattr__(self, name):
        return getattr(self.market, name)

    def _read(self, url):
        timeout = self.remaining()
        return self.market.client.transport(url, timeout=timeout, total_timeout=timeout)

    def fetch(self, ex, url, priority=1):
        self.remaining()
        return self.client.fetch(ex, url)

    def batch(self, items, **options):
        rows = []
        for ex, url, convert in items:
            data = self.fetch(ex, url)
            rows.append(convert(data) if convert else data)
        return rows

    def fetch_hl_info(self, payload, **options):
        return MarketData.fetch_hl_info(self, payload, timeout=self.remaining())

    def _dex_data_enabled(self):
        left = self.remaining()
        lock = getattr(self.market.store, 'lock', None)
        if lock is None:
            return self.market._dex_data_enabled()
        if not lock.acquire(timeout=left):
            raise TimeoutError('cold_prefetch_cancelled')
        try:
            self.remaining()
            return self.market._dex_data_enabled()
        finally:
            lock.release()

    def _dex_post(self, url, payload, timeout):
        return self.market._dex_post(url, payload, min(timeout, self.remaining()))

    def fetch_lighter(self, url, **options):
        return MarketData.fetch_lighter(self, url, timeout=self.remaining())

    def _dex_get(self, url, timeout):
        return self.market._dex_get(url, min(timeout, self.remaining()))

    @property
    def _lighter_fail_gen(self):
        return self.market._lighter_fail_gen

    @_lighter_fail_gen.setter
    def _lighter_fail_gen(self, value):
        self.market._lighter_fail_gen = value


MANUAL_CLOSE_REFUSALS = frozenset((
    'live_required', 'engine_halted', 'engine_shutting_down', 'pair_not_active', 'pair_unowned',
))


class Engine:
    def __init__(self,store,market,accounts,*,live=False,stop_file=DEFAULT_VAR+'/STOP',clock=time.time,alert_sink=None,config=None):
        self.store,self.market,self.accounts,self.live,self.clock=store,market,accounts,live,clock
        self.stop_file=Path(stop_file)
        self._manual_config = config
        self.manual_prewarm = None
        self.request_account_refresh = None
        self.risk='STOP'
        self.shutdown_requested = False
        self.last_reconcile=0
        self.last_ingest_yielded=False
        self.phase3_mode = self.phase3_version = 0
        self.phase3_env = (config or {}).get('CROSSEX_PHASE3_MODE')
        self.ws_books = self._prewarmer = None
        self.ws_session = None
        self.ws_markets = {}
        self._recent_ws_baseline_keys = OrderedDict()
        self._ws_baseline_key_lock = threading.Lock()
        self.ws_counts = Counter()
        self._w7_gate_gen = 1
        self._w7_live_mode = self._w7_adopt_mode = None
        self._w7_runtime_checker = self._w7_runtime_sig = None
        self._w7_diag = Counter()
        self._w7_opening_bundles = {}
        self.ws_diag_counts = Counter(stale_dropped=0, dedup_skipped=0, refresh_certify_dropped=0)
        self._ws_review_ms = deque(maxlen=256)
        self._ws_review_by_reason = {}
        self._ws_review_stages = {k: deque(maxlen=256) for k in
                                  ('pre_baseline', 'preflight', 'baseline', 'post_baseline')}
        self._ws_preflight_sql = Counter()
        self._ws_post_diag = Counter()
        self._ws_funnel = Counter()
        self._ws_maker_leg_rejects = Counter()
        self._ws_stale_subreasons = Counter()
        self._optw3_index_lock = threading.Lock()
        self._optw3_unique_peers_cache = None
        self._optw3_expected_cex_cache = None
        self._ws_maker_cancel_reasons = Counter()
        self._ws_maker_adverse_subreasons = Counter()
        self._ws_maker_unsent_reasons = Counter()
        self._ws_maker_dwell_ms = deque(maxlen=64)
        self._ws_maker_send_stages_ms = {
            k: deque(maxlen=128) for k in (
                'lock_wait', 'prewrite_checks', 'intent_commit',
                'authorize', 'release', 'total_execute',
            )
        }
        self._ws_stale_prefetch = Counter()
        self._ws_stale_prefetch_err_sub = Counter()
        self._ws_stale_prefetch_ms = deque(maxlen=64)
        self._stale_prefetch_lock = threading.Lock()
        self._stale_prefetch_inflight = {}
        self._stale_prefetch_last_at = {}
        self._stale_prefetch_gen_seq = 0
        self._hedge_retry_confirm_monos = {}
        self._stale_fault_ver = 0
        self._stale_prefetch_active_gen = {}
        self._stale_banned_orders = set()
        self._stale_prefetch_cache = {}
        self._stale_adverse_cache = {}
        self._stale_bridge_state = {}
        self._stale_order_faults = {}
        self._stale_sync_pending = {}
        self._stale_sync_count = {}
        self._maker_resting_at = None
        self._ws_bus_shadow = Counter()
        self._ws_f1_shadow = Counter()
        self._ws_optw3_diag = Counter()
        self._optw3_confirmed_cache = None
        self._ws_peer_prefetch_lock = threading.Lock()
        self._ws_peer_prefetch_closed = False
        self._ws_peer_prefetch_gen = 0
        self._ws_peer_prefetch_seq = 0
        self._ws_peer_prefetch_inflight = {}
        self._ws_peer_prefetch_futures = set()
        self._ws_peer_prefetch_last_at = OrderedDict()
        self._ws_peer_prefetch_ex_last_at = {}
        self._ws_peer_rest_cache = OrderedDict()
        self._ws_peer_prefetch_diag = Counter()
        self._tick_slots = [0., 0., 0., 0.]
        self._active_tick_slots = None
        self._recovery_backoff_logged = {}
        self._maker_recovery_backoff = {}
        self._dispatching_close_pair_id = None
        self.aster_volume_buckets = Counter()
        self.ws_latency = {key: deque(maxlen=256) for key in (
            'local_receipt_to_review', 'local_receipt_to_write', 'rx_to_enqueue', 'enqueue_to_review', 'first_enqueue_to_review')}
        self._ws_recent = {}
        self._ws_preflight_retry = OrderedDict()
        self._ws_bitget_settings_retry = OrderedDict()
        self._ws_retry_ready = set()
        self._ws_indep_reject = OrderedDict()
        self._ws_post_gate_funding_reject = OrderedDict()
        self._bus_fx_alignment = None
        self._floor_sync_lock = threading.RLock()
        self._last_floor_publish_mono = 0.0
        self._last_floor_sync_meta = None
        self._transient_floor_cache = {}
        self._hot_bkeys_cache = None
        self._last_persisted_risk_snap_key = None
        self._last_persisted_risk_snap_obj = None
        if isinstance(store, Store):
            store.register_floor_invalidator(
                self._invalidate_bus_floors,
                self._mark_bus_floors_stale,
                self._bus_compiled_hot_bkeys,
            )
        self._risk_pass_cache = None
        self._ws_retry_lock = threading.Lock()
        self._ws_pair_cooldowns = (None, {})
        self._hot_baseline_hint_cache = OrderedDict()
        self._sup_ingest_baseline_meta = OrderedDict()
        self._watch = {}
        self._watch_prefetch = {}
        self._watch_recent_until: dict[tuple[str, str], float] = {}
        self._stop_epoch = 0
        self._last_stop_mtime_ns = None
        self.snapshot=None
        self.last_accounting_retry=0
        self._last_history_prune=0.0
        self._alert_sink=alert_sink
        self._reconcile_batch_tls=threading.local()
        self._book_skew_diag = Counter()
        self._book_skew_diag_lock = threading.Lock()
        self._last_alert_reason=None
        self._last_alert_values=None
        self._halt_alerts={}
        # Lock order: coordinator (when needed) -> Executor -> Store. All
        # account/alert/stop state uses the SAME Store RLock, never an AB/BA pair.
        self._alert_lock=self._lifecycle_lock=store.lock
        self._coordinator_lock=threading.RLock()
        self._maker_step_lock=threading.Lock()
        self._open_inflight_lock=threading.Lock()
        self._open_in_flight=0
        self._review_cache_lock = threading.Lock()
        self._cold_books_cache = OrderedDict()
        self._funding_review_cache = {}
        self._funding_request_seq = count(1)
        self._oi_payload_cache = {}
        self._account_fresh_streak=self._liability_clear_streak=0
        self._account_fresh_at=None
        self._account_refresh_seq=self._account_published_seq=0
        self._account_read_durations=deque(maxlen=16)
        self.on_account_publish=None
        self._refresh_timing_lock=threading.Lock()
        self._refresh_timing_local=threading.local()
        self._refresh_timing_last=None
        self._refresh_total_ms=deque(maxlen=64)
        self._publish_to_certify_ms=deque(maxlen=64)
        self._refresh_pending_publish=None
        self._refresh_fail_counts=Counter()
        self._ws_fail_diag_count=0
        self._ws_fail_diag_at=0.0
        self._pending_ownership=threading.local()
        self._equity_admin_active=False
        self._cold_lock = threading.Lock()
        self._cold_budget = _ColdPrefetchBudget()
        self.cold_generation = 0
        self._cold_invalidate_epoch = 0
        self._cold_requests = {}
        self._cold_active_bases = None
        self._cold_baseline_states = {}
        self._closed=False
        self.close_complete=True
        self._startup_order_lists = set()
        self.workers=[]
        self._untimed_closes = {}
        self.bases=None
        self.baseline = Baseline(store, clock)
        self.opening_limits=OpeningLimits(config)
        self.settings=Settings(store,clock,config=config)
        self._last_deployment_alert = None
        self.universe=Universe(store,clock)
        self.external=ExternalRegistry(store,clock)
        self.external_accounting=ExternalAccounting(store,self.external,clock)
        self.requested_markets=set()
        self.next_catalog=self.next_fees=0
        self._last_dex_data_flags = None
        self.fee_keys=set()
        self.next_halt=0
        self.halt_attempts=0
        self._repairing=set()
        self.account_cache=SnapshotCache(clock,store)
        self.stops=StopLocks(store)
        self.limits=HardLimits(store,self.account_cache.read,config,alert=self.alert,clock=clock,stops=self.stops)
        if self.limits.program_scope:
            self.external=ProgramOwnership(store,clock)
            self.external_accounting=ProgramAccounting(store,self.external,clock)
        self._ioc_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='ioc')
        self._cold_prefetch_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='cold-prefetch')
        self._ws_peer_prefetch_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='ws-peer-prefetch')
        self.executor=Executor(store,{'crossex':accounts.cross,'bitget':accounts.bitget},live=live,
                               can_open=self.can_open,check_order=self.check_order,check_pair=self.check_pair,
                               check_release=self.check_release,alert=self.alert,clock=clock)

        self.executor.batch_sent = lambda: self.phase3_mode >= 2
        self.executor.batch_can_open = lambda intents: self.executor.can_open(
            ignore_cids={i['cid'] for i in intents})
        self.executor.checked_order_gate = self.check_order
        self.executor.checked_pair_gate = self.check_pair
        self.executor.checked_release_gate = self.check_release
        self.executor.pair_pool = self._ioc_pool
        self.executor.pair_risk_journal = lambda: self._risk_journal(False)
        self.executor.pair_read_ctx = self._pair_read_context
        if hasattr(accounts, 'register_fee_change_callback'):
            accounts.register_fee_change_callback(self._on_fee_change)
        if hasattr(accounts, 'register_fee_delta_callback'):
            accounts.register_fee_delta_callback(self._on_fee_delta)
        if hasattr(accounts, 'register_bitget_settings_callback'):
            accounts.register_bitget_settings_callback(self._on_bitget_settings_ready)

    def _alert_batch_tls(self):
        tls = getattr(self, '_reconcile_batch_tls', None)
        if tls is None:
            tls = threading.local()
            self._reconcile_batch_tls = tls
        return tls

    def _current_alert_buffer(self):
        tls = getattr(self, '_reconcile_batch_tls', None)
        return getattr(tls, 'alert_buf', None) if tls is not None else None

    @property
    def alert_sink(self):
        sink = getattr(self, '_alert_sink', None)
        if sink is None:
            return None
        buf = self._current_alert_buffer()
        if buf is not None:
            def _buffered_sink(reason):
                buf.append(('sink', (reason,), {}))
            return _buffered_sink
        return sink

    @alert_sink.setter
    def alert_sink(self, value):
        self._alert_sink = value

    def _flush_alert_buffer(self, items, *, suppress_errors=False):
        for kind, args, kwargs in items:
            try:
                if kind == 'alert':
                    self.alert(*args, **kwargs)
                elif kind == 'sink':
                    sink = getattr(self, '_alert_sink', None)
                    if sink is not None:
                        try:
                            sink(*args, **kwargs)
                        except Exception:
                            try:
                                self.store.event('ALERT_SINK_FAILED', {'reason': args[0] if args else 'unknown'})
                            except Exception:
                                pass
            except Exception:
                if not suppress_errors:
                    raise

    @staticmethod
    def _classify_book_skew(instruments, books):
        """分类开仓盘口时间差：(direction, bucket, skew_ms)；纯只读零 DB 写。"""
        try:
            if len(instruments) != 2 or len(books) != 2 or any(b is None for b in books):
                return None, None, None
            bt0 = book_time(books[0])
            bt1 = book_time(books[1])
            skew_ms = abs(bt0 - bt1) * 1000
            if not skew_ms.is_finite():
                return None, None, None
            def _ex(inst):
                if isinstance(inst, dict):
                    mkt = inst.get('market')
                    return mkt.get('exchange') if isinstance(mkt, dict) else inst.get('exchange')
                return getattr(getattr(inst, 'market', None), 'exchange', None)
            ex0, ex1 = _ex(instruments[0]), _ex(instruments[1])
            if ex0 == 'gate' and ex1 != 'gate':
                direction = 'gate_lag' if (bt1 - bt0) * 1000 > 5 else 'gate_lead_or_sync'
            elif ex1 == 'gate' and ex0 != 'gate':
                direction = 'gate_lag' if (bt0 - bt1) * 1000 > 5 else 'gate_lead_or_sync'
            else:
                direction = 'non_gate'
            if skew_ms < 20:
                bucket = '<20'
            elif skew_ms < 50:
                bucket = '20-50'
            elif skew_ms < 100:
                bucket = '50-100'
            else:
                bucket = '>=100'
            return direction, bucket, skew_ms
        except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
            return None, None, None

    def _record_book_skew_diag(self, mode, instruments, books, outcome):
        if not book_skew_diag_enabled():
            return
        if mode not in ('taker', 'maker') or outcome not in ('review_pass', 'adverse_or_limit_reject', 'dispatched_ok'):
            return
        direction, bucket, _ = self._classify_book_skew(instruments, books)
        if direction is None or bucket is None:
            return
        lock = getattr(self, '_book_skew_diag_lock', None)
        counts = getattr(self, '_book_skew_diag', None)
        if counts is None:
            counts = Counter()
            self._book_skew_diag = counts
        key = (mode, direction, bucket, outcome)
        if lock is not None:
            with lock:
                counts[key] += 1
        else:
            counts[key] += 1

    def book_skew_diag_snapshot(self):
        lock = getattr(self, '_book_skew_diag_lock', None)
        counts = getattr(self, '_book_skew_diag', None)
        if counts is None:
            return {}
        if lock is not None:
            with lock:
                return dict(counts)
        return dict(counts)

    def _check_gate_lag_skew(self, instruments, books, *, send=False):
        limit_ms = gate_lag_max_skew_ms()
        if limit_ms is None:
            return
        direction, _, skew_ms = self._classify_book_skew(instruments, books)
        if direction == 'gate_lag' and skew_ms is not None and skew_ms > limit_ms:
            err = AdmissionError('book_skew', send=send)
            err.skew_direction = 'gate_lag'
            raise err

    def _assert_not_in_reconcile_batch_txn(self):
        if not reconcile_batch_enabled():
            return
        db = getattr(self.store, 'db', None)
        if not getattr(db, 'in_transaction', False):
            return
        lock = getattr(self.store, 'lock', None)
        if lock is not None:
            with lock:
                if getattr(db, 'in_transaction', False):
                    raise RuntimeError('io_inside_reconcile_batch')
        else:
            raise RuntimeError('io_inside_reconcile_batch')

    def alert(self,reason,*,details=None,event_kind=None):
        tls = getattr(self, '_reconcile_batch_tls', None)
        in_batch = tls is not None and getattr(tls, 'in_batch', False)
        buf = getattr(tls, 'alert_buf', None) if tls is not None else None
        if (reconcile_batch_enabled()
                and in_batch and buf is None
                and getattr(getattr(self.store, 'db', None), 'in_transaction', False)):
            raise RuntimeError('io_inside_reconcile_batch')
        rb_log = getattr(tls, 'rollback_alerts', None) if tls is not None else None
        if rb_log is not None:
            rb_log.append((reason, deepcopy(details), event_kind))
        with self._alert_lock:
            values=details or {}
            if reason in ('deployment_cap_exceeded', 'wave68_config_invalid'):
                # This incident blocks entries only. A StopLock would also
                # prevent a filled maker from using its reserved hedge.
                emit_event = getattr(self.store, 'defer_event', self.store.event)
                emit_event('ALERT', dict(reason=reason, **values))
                if self.alert_sink:
                    try:
                        self.alert_sink(reason)
                    except Exception:
                        emit_event('ALERT_SINK_FAILED', dict(reason=reason))
                return
            if self.limits.program_scope or 'account_failure' in values:
                from .alerts import emit
                owner=values.get('pair_id','global') if reason in ('unhedged_position','repair_stopped') else 'global'
                incident=owner not in self.stops.reasons.get(reason,())
                self.stops.add(reason,owner)
                emit(self.store,self.clock,reason,values,event_kind=event_kind,
                     sink=self.alert_sink,new_incident=incident,
                     cause=values.get('account_failure',{}).get('reason'),
                     status={name:{k:v for k,v in values[name].items() if k in
                         ('stage','route','endpoint','page','condition','error_kind','http_status','api_code')}
                         for name in ('activity_failure','income_failure') if name in values} or None)
                return
            if self.store.meta('state')=='HALTING':
                changed=reason not in self._halt_alerts or self._halt_alerts[reason]!=values
                self._halt_alerts[reason]=values
            else:
                self._halt_alerts.clear()
                changed=(self._last_alert_reason!=reason or self._last_alert_values!=values
                         or self.store.meta('stop_reason')!=reason)
            owner=values.get('pair_id','global') if reason in ('unhedged_position','repair_stopped') else 'global'
            self.stops.add(reason,owner)
            if changed:
                if event_kind:
                    self.store.event(event_kind,values)
                self.store.event('ALERT',dict(reason=reason,**values))
                self._last_alert_reason=reason
                self._last_alert_values=values
                if self.alert_sink:
                    try:
                        self.alert_sink(reason)
                    except Exception:
                        self.store.event('ALERT_SINK_FAILED',{'reason':reason})

    def fees_for(self,instruments,now=None):
        snapshots=self.accounts.fee_snapshots
        now=self.clock() if now is None else now
        rates=[]
        for i in instruments:
            version=snapshots.get(i.market.key)
            if version is None or not 0<=now-version.captured_at<=3600:
                raise ValueError('actual_fee_missing_or_stale')
            rates.append(version.rate)
        return rates

    def maker_fees_for(self, instruments, now=None, *, snapshots=None):
        now = self.clock() if now is None else now
        if snapshots is None:
            snapshots = getattr(self.accounts, 'maker_fee_snapshots', {})
        if not isinstance(snapshots, dict):
            return {}
        return {i.market.key: snap.rate for i in instruments if (snap := snapshots.get(i.market.key))
                and 0 <= now-snap.captured_at <= 3600}

    @contextmanager
    def _risk_journal(self, batch):
        """同一门内合并权益、债务和告警写入。拒单产生的停止锁也必须提交。"""
        tls = getattr(self, '_risk_journal_depth', None)
        if tls is None:
            tls = self._risk_journal_depth = threading.local()
        depth = getattr(tls, 'depth', 0)
        if not batch:
            with self.store.lock:
                tls.depth = depth + 1
                try:
                    yield
                finally:
                    tls.depth = depth
            return
        refusal = None
        with self.store.transaction():
            tls.depth = depth + 1
            try:
                yield
            except Exception as error:
                refusal = error
            finally:
                tls.depth = depth
        if refusal is not None:
            raise refusal

    def _record_ws_fifth_leg_priority(self, base):
        """S12 轻量记录近期命中 ws_sync 缺腿的 base（纯内存有界 256，TTL 1800s，零判决影响）。"""
        if not ws_fifth_leg_enabled() or not isinstance(base, str) or not base:
            return
        try:
            tbl = getattr(self, '_ws_fifth_leg_prio', None)
            if tbl is None:
                tbl = self._ws_fifth_leg_prio = OrderedDict()
            now = self.clock()
            tbl[base] = now
            tbl.move_to_end(base)
            while len(tbl) > 256:
                tbl.popitem(last=False)
        except Exception:
            pass

    def ws_fifth_leg_priority_ids(self, now=None):
        """返回 S12 近期命中 ws_sync_unrefreshed_outlier_peer / ws_sync_incomplete 的优先补腿组集合。"""
        tbl = getattr(self, '_ws_fifth_leg_prio', None)
        if not tbl:
            return frozenset()
        cur = self.clock() if now is None else float(now)
        cutoff = cur - 1800.0
        out = [b for b, ts in list(tbl.items()) if ts >= cutoff]
        return frozenset(out)

    def _pair_read_context(self):
        """S6 双腿/同门调用栈只读输入复用上下文（默认关闭时零开销返回 nullcontext）。"""
        if not fast_pair_read_ctx_enabled():
            return nullcontext()
        return pair_read_context(
            getattr(self, 'store', None),
            getattr(self, 'account_cache', None),
            getattr(self, 'clock', time.time),
        )

    def check_order(self,intent):
        if 'close_position_api' in intent and type(intent['close_position_api']) is not bool:
            raise ValueError('invalid_close_position_intent')
        if intent.get('close_position_api') is True:
            self._verify_close_position_before_send(intent)
        with self._risk_journal(False):
            self.external.check_order(intent)
            if not intent['reduce_only'] and self.limits.program_scope:
                self.require_external_income()
                pctx = active_pair_read_ctx(self.store)
                ro_split_ok = (
                    isinstance(self.account_cache, SnapshotCache)
                    and method_unhooked(self.account_cache, 'read', _ORIG_SNAPSHOT_CACHE_READ)
                    and method_unhooked(self.account_cache, 'read_readonly', _ORIG_SNAPSHOT_CACHE_READ_READONLY)
                    and isinstance(self.external, ProgramOwnership)
                    and method_unhooked(self.external, 'split', limits_module._ORIG_PROGRAM_OWNERSHIP_SPLIT)
                )
                split_snap = None
                if pctx is not None and ro_split_ok:
                    split_snap = pctx.get_snapshot(self.account_cache)
                if split_snap is not None:
                    self.external.split(split_snap)
                elif send_latency_trim_enabled() and ro_split_ok:
                    self.external.split(self.account_cache.read_readonly())
                else:
                    self.external.split(self.account_cache.read())
            self.limits.check_order(intent)

    def _check_orders_in_ro_snapshot(self, intents, *, post_check=None):
        """B1/B4 洁净单快照复用：无写热路径全段共享 1 次 read_snapshot（命中 _frozen_probe_memo），需写库时立刻退回原路径。"""
        store = getattr(self, 'store', None)
        lim = getattr(self, 'limits', None)
        can_ro = (
            fast_clean_txn_probes_enabled()
            and isinstance(store, Store)
            and not store.db.in_transaction
            and method_unhooked(store, 'read_snapshot', _ORIG_STORE_READ_SNAPSHOT)
            and method_unhooked(self, 'check_order', _ORIG_ENGINE_CHECK_ORDER)
            and isinstance(lim, HardLimits)
            and method_unhooked(lim, 'check_order', _ORIG_HARD_LIMITS_CHECK_ORDER)
            and method_unhooked(lim, 'check_equity', limits_module._ORIG_CHECK_EQUITY)
            and method_unhooked(lim, '_check_equity', limits_module._ORIG_HARD_LIMITS__CHECK_EQUITY)
            and method_unhooked(lim, '_record_zero_usdc_liabilities', limits_module._ORIG_HARD_LIMITS_RECORD_ZERO_USDC)
            and method_unhooked(lim, '_handle_external_liability_warning', limits_module._ORIG_HARD_LIMITS_HANDLE_EXT_WARN)
            and not any(
                i.get('role') == 'hedge_open' and i.get('reserved_hedge_authorized') is True
                for i in intents
            )
        )
        if can_ro:
            prev_abort = lim._allow_ro_snap_write_abort
            try:
                lim._allow_ro_snap_write_abort = True
                with store.read_snapshot():
                    for intent in intents:
                        self.check_order(intent)
                    if post_check is not None:
                        return post_check()
                    return None
            except limits_module._ReadSnapshotWriteNeeded:
                pass
            finally:
                lim._allow_ro_snap_write_abort = prev_abort
        for intent in intents:
            self.check_order(intent)
        if post_check is not None:
            return post_check()
        return None

    def _runtime_current(self):
        row = phase3_runtime(self.store, self.phase3_env)
        return (row.get('source') != 'invalid' and row['version'] == self.phase3_version
                and row['mode'] == self.phase3_mode)

    def _ws_legs(self, instruments):
        return [i for i in instruments if i.market.key in self.ws_markets]

    def _hedge_key(self, pair):
        reservation = pair.get('maker_reservation')
        if not isinstance(reservation, dict):
            return None
        h_leg = reservation.get('hedge_leg')
        insts_raw = pair.get('instruments') or ()
        if type(h_leg) is int and 0 <= h_leg < len(insts_raw):
            try:
                return Instrument.load(insts_raw[h_leg]).market.key
            except Exception:
                return None
        return None

    def _leg_route(self, pair, inst) -> str:
        """订单级逐腿数据源谓词（'ws' | 'rest'）。
        - 已绑定 ws_epochs 或 hedge_ws_epoch 的腿始终为 'ws'；
        - 携带 pair['leg_routes'] 的 Wave 7 订单严格按冻结路由判定，不随全局 ws_markets 翻转；
        - 存量无 leg_routes 订单逐字节保持原全局语义（phase3_mode >= 2 and key in ws_markets）。
        """
        k = inst.market.key
        if any(e[0] == k for e in pair.get('ws_epochs', ())):
            return 'ws'
        if 'hedge_ws_epoch' in pair and k == self._hedge_key(pair):
            return 'ws'
        routes = pair.get('leg_routes')
        if isinstance(routes, dict):
            return 'ws' if routes.get(k) == 'ws' else 'rest'
        return 'ws' if (self.phase3_mode >= 2 and k in getattr(self, 'ws_markets', {})) else 'rest'

    def _leg_ws_subscribed(self, pair, inst) -> bool:
        """判断 WS 路由腿当前是否在 WsBooks 中处于有效订阅（含 Wave 7 隐藏租约）。"""
        k = inst.market.key
        if k in getattr(self, 'ws_markets', {}):
            return True
        routes = pair.get('leg_routes')
        if isinstance(routes, dict) and routes.get(k) == 'ws' and self.ws_books is not None:
            has_lease = getattr(self.ws_books, 'has_active_lease', None)
            if has_lease is not None:
                return bool(has_lease(k, generation=pair.get('lease_generation')))
        return False

    def _ws_legs_for(self, pair, instruments):
        """返回该订单实际走 WS 且当前已订阅的腿列表（存量无 leg_routes 订单等价 _ws_legs）。"""
        if not isinstance(pair.get('leg_routes'), dict):
            return self._ws_legs(instruments)
        return [
            i for i in instruments
            if self._leg_route(pair, i) == 'ws' and self._leg_ws_subscribed(pair, i)
        ]

    def ws_covered(self, instruments):
        if (self.ws_books is None or len(instruments) != 2
                or not all(self.ws_markets.get(i.market.key) == i for i in instruments)):
            return False
        bus = self.ws_books.bus
        if hasattr(bus, 'allows'):
            return bool(bus.allows(*instruments))
        return bool(bus.compatible(*instruments))

    def _ws_snapshot(self, instruments, limits, epochs=None, *, build_books=True):
        if self.ws_books is None:
            raise AdmissionError('book_epoch')
        reader = (
            self.ws_books.check_books
            if (not build_books
                and isinstance(self.ws_books, WsBooks)
                and hasattr(self.ws_books, 'check_books')
                and method_unhooked(self.ws_books, 'read_books', _ORIG_WS_BOOKS_READ_BOOKS))
            else self.ws_books.read_books
        )
        books, token = reader(instruments, self.clock(), max_age=float(limits.book_age_seconds),
                              max_skew_ms=float(limits.book_skew_ms))
        if books is None:
            raise AdmissionError(token if token in ('book_epoch', 'book_skew') else 'book_stale')
        if epochs is not None and tuple(map(tuple, epochs)) != token.epochs:
            raise AdmissionError('book_epoch')
        return books, token

    def _ws_pair_books(self, pair, instruments, limits, *, hedge_leg=None, allow_favorable=True):
        books, _ = self._ws_pair_books_with_token(
            pair, instruments, limits, hedge_leg=hedge_leg, allow_favorable=allow_favorable)
        return books

    def _ws_pair_books_with_token(self, pair, instruments, limits, *, hedge_leg=None, allow_favorable=True, token_validator=None):
        if not self._runtime_current():
            raise AdmissionError('open_gate_changed')
        epochs = pair.get('ws_epochs')
        legs = self._ws_legs_for(pair, instruments)
        if hedge_leg is not None:
            legs = [i for i in legs if i == instruments[hedge_leg]]
        hedge_epoch = pair.get('hedge_ws_epoch')
        if hedge_epoch is not None and pair.get('hedge_ws_session') != self.ws_session:
            raise AdmissionError('book_epoch')
        has_frozen = isinstance(pair.get('leg_routes'), dict)
        ws_routed_here = (
            self._leg_route(pair, instruments[hedge_leg]) == 'ws'
            if hedge_leg is not None
            else any(self._leg_route(pair, i) == 'ws' for i in instruments)
        )
        if hedge_epoch is None and epochs is None and not (self.phase3_mode >= 2 and (legs or (has_frozen and ws_routed_here))):
            if token_validator is not None:
                raise AdmissionError('book_epoch')
            return None, None
        if epochs is not None and (pair.get('ws_session') != self.ws_session
                or pair.get('phase3_version') != self.phase3_version):
            raise AdmissionError('book_epoch')
        funding = self._release_funding(pair, instruments, limits, allow_grant=(hedge_leg is not None),
                                        allow_favorable=allow_favorable)
        if hedge_leg is not None:
            if not legs:
                leg_key_chk = instruments[hedge_leg].market.key
                has_bound_ws = (
                    hedge_epoch is not None
                    or (epochs is not None and any(e[0] == leg_key_chk for e in epochs))
                    or (has_frozen and ws_routed_here)
                    or token_validator is not None
                )
                if has_bound_ws:
                    raise AdmissionError('book_epoch')
                pair['funding'] = self._release_funding(pair, instruments, limits, expected=funding,
                                                        allow_grant=True, allow_favorable=allow_favorable)
                return None, None
            leg_key = instruments[hedge_leg].market.key
            expected_epochs = ([tuple(e) for e in epochs if e[0] == leg_key] if epochs is not None
                               else ([tuple(hedge_epoch)] if hedge_epoch is not None else None))
            fresh, token = self._ws_snapshot(legs, limits, expected_epochs or None)
        else:
            if has_frozen and ws_routed_here and not legs:
                raise AdmissionError('book_epoch')
            fresh, token = self._ws_snapshot(legs, limits, epochs)
        if hedge_epoch is not None and tuple(hedge_epoch) not in token.epochs:
            raise AdmissionError('book_epoch')
        if token_validator is not None and not token_validator(fresh[0], token):
            raise AdmissionError('book_stale')
        pair['funding'] = self._release_funding(pair, instruments, limits, expected=funding,
                                                allow_grant=(hedge_leg is not None), allow_favorable=allow_favorable)
        by_key = {i.market.key: book for i, book in zip(legs, fresh)}
        books = [by_key[i.market.key] if i.market.key in by_key else Book(**old)
                 for i, old in zip(instruments, pair['last_books'])]
        update = dict(last_books=[b.to_dict() for b in books],
                      phase3_version=self.phase3_version, ws_session=self.ws_session)
        if hedge_leg is None:
            update['ws_epochs'] = token.epochs
        pair.update(**update)
        return books, token

    def _release_funding(self, pair, instruments, limits, *, expected=None, allow_grant=False, allow_favorable=True):
        try:
            if pair.get('w7_source') == 'sentinel':
                rows = self._w7_funding(instruments)
            elif self.phase3_mode >= 2:
                rows = self._phase3_funding(instruments, cache_only=True, fallback=pair['funding'])
            elif isinstance(self.market, MarketData):
                rows = self.market.phase3_funding(instruments, self.clock(), cache_only=True,
                                                  current_ttl=self._funding_ttl)
            else:
                rows = pair['funding']
        except ValueError as error:
            if str(error) == 'funding_unavailable':
                raise AdmissionError('funding_unknown_or_near') from None
            raise
        now = self.clock()
        values = (pair.get('config_at_open') or {}).get('values') if isinstance(pair, dict) else None
        grant = pair.get('optw3_funding_grant') if (allow_grant and isinstance(pair, dict)) else None
        self._check_funding(limits, rows, values=values, now=now, grant=grant, instruments=instruments,
                            allow_favorable=allow_favorable, record_diag=False)
        try:
            with risk_decimal_context(rounding=ROUND_CEILING):
                valid = all(
                    isinstance(row, dict)
                    and row.get('captured_at') is not None
                    and not isinstance(row['captured_at'], bool)
                    and row.get('next') is not None
                    and not isinstance(row['next'], bool)
                    and dec(row['captured_at']).is_finite()
                    and dec(row['next']).is_finite()
                    and 0 <= dec(now) - dec(row['captured_at']) < dec(self._funding_ttl)
                    and dec(row['next']) - dec(now) >= open_buffer_seconds(row)
                    for row in rows
                )
        except (KeyError, TypeError, ValueError, ArithmeticError):
            valid = False
        if not valid:
            raise AdmissionError('funding_unknown_or_near')
        for row in rows:
            if row.get('history_ok') is not True:
                raise AdmissionError('funding_blacklist')
            try:
                check_funding_blacklist_row(row)
            except ValueError:
                raise AdmissionError('funding_blacklist') from None
        # Both cache owners stamp current and settlement publications, including
        # replacement with an identical value. Reject a change during pricing.
        if expected is not None and rows != expected:
            raise AdmissionError('funding_unavailable')
        return rows

    def check_pair(self,intents):
        # The API writer shares this path-scoped lock. One version/decision set
        # is observed at the shared admission linearization point for BOTH legs.
        with self.executor.lock, self._risk_journal(False), self._pair_read_context():
            prev_refreshed = getattr(self, '_refreshed_check_pair', None)
            self._refreshed_check_pair = None
            try:
                return self._check_pair(intents)
            except ValueError as error:
                raw_reason=error.reason if isinstance(error,AdmissionError) else str(error)
                reason=raw_reason
                if reason == 'opening_pair_missing':
                    raise
                refreshed = getattr(self, '_refreshed_check_pair', None)
                using_refreshed = isinstance(refreshed, dict) and refreshed.get('id') == intents[0]['pair_id']
                pair = refreshed if using_refreshed else (self.store.get_pair(intents[0]['pair_id']) or {})
                wrote_pair = False
                if pair.get('w7_source') == 'sentinel':
                    pair['send_rejection'] = reason
                    self.store.pair(pair)
                    wrote_pair = True
                if 'ws_epochs' in pair:
                    reason = self._ws_gate_reason(reason)
                    pair['send_rejection'] = reason
                    if raw_reason != reason:
                        pair['send_raw_rejection'] = self._sanitize_reject_reason(error)
                    self.store.pair(pair)
                    wrote_pair = True
                if using_refreshed and not wrote_pair:
                    self.store.pair(pair)
                if reason in SKIP_REASONS or 'watch_pause_epoch' in pair or 'ws_epochs' in pair:
                    extra = dict(getattr(error,'gate_oi_details',{}))
                    if raw_reason != reason:
                        extra['raw_reason'] = self._sanitize_reject_reason(error)
                    self.store.skip(pair.get('trigger_id','pair:'+str(pair.get('id'))),reason,
                                    stage='send',pair_id=pair.get('id'),**extra)
                raise
            finally:
                self._refreshed_check_pair = prev_refreshed

    def _check_pair(self,intents):
        if len(intents)!=2 or {i['leg'] for i in intents}!={0,1} or len({i['pair_id'] for i in intents})!=1:
            raise ValueError('opening_pair_missing')
        pair=self.store.get_pair(intents[0]['pair_id'])
        if pair is None or pair['state'] in ('CLOSED','SHADOW','SKIPPED'):
            raise ValueError('opening_pair_missing')
        orders=sorted(intents,key=lambda o:o['leg'])
        instruments=[Instrument.load(i) for i in pair['instruments']]
        config=pair.get('config_at_open')
        limits=self.opening_limits.restricted(config['values']) if config else self.opening_limits
        self.check_send_config(pair,instruments)
        self._check_instrument_cooldowns(instruments)
        if pair.get('origin') == 'manual':
            return self._manual_gate(pair, orders, instruments)
        self._check_watch_epoch(pair)
        sentinel = pair.get('w7_source') == 'sentinel'
        if sentinel:
            self._w7_final_gate(pair, pair['last_books'], config['values'])
        if config:
            if sentinel or 'watch_pause_epoch' in pair or 'ws_epochs' in pair or pair.get('nonblocking_shadow'):
                self.check_cached_volumes(instruments,config['values'])
            else:
                self.check_volumes(instruments,config['values'])
        venues=tuple(i.market.exchange for i in instruments)
        hot_pair = 'ws_epochs' in pair or (self.phase3_mode >= 2 and bool(self._ws_legs_for(pair, instruments)))
        for attempt in range(BOOK_RETRIES+1):
            try:
                check_open_excluded_exchanges(instruments)
                state = self._require_pair_baseline(pair['base'], instruments,
                                                    persist_unchanged=not (sentinel or hot_pair or pair.get('nonblocking_shadow')),
                                                    **({'read_only': True} if sentinel else {}))
                limits.flat(state)
                if self.phase3_mode >= 2 and not self._ws_legs_for(pair, instruments):
                    pair['funding'] = (self._w7_funding(instruments) if sentinel else
                                       self._phase3_funding(instruments, cache_only=True, fallback=pair['funding']))
                self._ws_pair_books(pair, instruments, limits,
                                    allow_favorable=(pair.get('optw3_funding_grant') is not None))
                skew=limits.books(pair['last_books'],self.clock(),send=True)
                if pair.get('origin') != 'manual':
                    self._check_gate_lag_skew(instruments, pair['last_books'], send=True)
                maker.check_open_tick_bps(instruments, pair['last_books'])
                if config:
                    books = [Book(**book) for book in pair['last_books']]
                    now_top = self.clock()
                    fx_top = self._trading_fx_band(instruments, now_top)
                    effective, _, _ = self._top_pricing(instruments, books, state, config['values'], limits, now_top,
                                                        fx_band=fx_top)
                    if effective > dec(pair['baseline_at_open']):
                        pair['baseline_at_open'] = str(effective)
                limits.flat(dict(state,baseline_bps=pair['baseline_at_open']))
                now = self.clock()
                fees = self.fees_for(instruments, now)
                t_vals = (config or pair.get('config_at_open') or {}).get('values')
                has_t_grant = pair.get('optw3_funding_grant') is not None
                f_send_dec = self._check_funding(limits, pair['funding'], values=t_vals, now=now,
                                                 instruments=instruments, allow_favorable=has_t_grant, record_diag=False)
                _exec_shrink = getattr(self.executor, '_active_pair_shrink', None)
                shrink_on = ioc_send_shrink_enabled() if _exec_shrink is None else bool(_exec_shrink)
                can_shrink = (
                    shrink_on
                    and bool(self.executor.batch_sent())
                    and bool(config)
                    and pair.get('origin') != 'manual'
                    and not (pair.get('sizing') or {}).get('send_resized_from')
                    and not any('intent_quantity' in o for o in orders)
                    and method_unhooked(self, 'check_send_size', _ORIG_ENGINE_CHECK_SEND_SIZE)
                )
                shrink_meta = None
                active_orders = orders
                try:
                    if can_shrink:
                        available = self._send_room(config, orders)
                        raw_books = pair.get('last_books')
                        validate_pair_books_sides(raw_books)
                        common_books = [Book(**b) for b in raw_books]
                        plan = self._send_plan(pair, instruments, common_books, available, now,
                                               stage='send', fees=fees)
                        with risk_decimal_context(rounding=ROUND_HALF_EVEN):
                            q0_common = dec(orders[0]['quantity']) * instruments[0].multiplier
                            q1_common = dec(orders[1]['quantity']) * instruments[1].multiplier
                            plan_qty = dec(plan['quantity'])
                            if q0_common > plan_qty or q1_common > plan_qty:
                                if q0_common != q1_common:
                                    raise ValueError('send_size_changed')
                                q_orig = q0_common
                                common_insts = [i.common() for i in instruments]
                                c_step = common_step(*(c.spec.qty_step for c in common_insts))
                                q_new = (plan_qty / c_step).to_integral_value(rounding=ROUND_FLOOR) * c_step
                                max_frac = ioc_shrink_max_frac()
                                if (q_new <= 0 or q_new >= q_orig or q_new > plan_qty
                                        or q_new < q_orig * (dec(1) - max_frac)):
                                    raise ValueError('send_size_changed')
                                native_qty_strs = []
                                for o, inst in zip(orders, instruments):
                                    m = inst.multiplier
                                    q_n = q_new / m
                                    native_step = dec(inst.spec.qty_step)
                                    if (q_n <= 0 or q_n >= dec(o['quantity'])
                                            or q_n * m != q_new
                                            or native_step <= 0
                                            or q_n % native_step != 0
                                            or ((q_n / native_step).to_integral_value(rounding=ROUND_FLOOR) * native_step) != q_n
                                            or q_n < dec(inst.spec.min_qty)
                                            or (inst.spec.max_qty is not None and q_n > dec(inst.spec.max_qty))
                                            or q_n * dec(o['price']) < dec(inst.spec.min_notional)):
                                        raise ValueError('send_size_changed')
                                    q_str = fmt_decimal(q_n)
                                    if dec(q_str) != q_n or dec(q_str) * m != q_new:
                                        raise ValueError('send_size_changed')
                                    native_qty_strs.append(q_str)
                                if (dec(native_qty_strs[0]) * instruments[0].multiplier
                                        != dec(native_qty_strs[1]) * instruments[1].multiplier):
                                    raise ValueError('send_size_changed')
                                cand_orders = [
                                    dict(o, quantity=q_str, intent_quantity=o['quantity'])
                                    for o, q_str in zip(orders, native_qty_strs)
                                ]
                                for c in cand_orders:
                                    validate_intent(c)
                                active_orders = cand_orders
                                shrink_meta = dict(orig_qty=str(q_orig), new_qty=str(q_new))
                        self.check_send_size(pair, active_orders, instruments, fees=fees, now=now,
                                             available=available, _precomputed_plan=plan)
                    else:
                        self.check_send_size(pair, orders, instruments, fees=fees, now=now)
                except ValueError as size_err:
                    if str(size_err) in ('send_size_changed', 'size_too_small', 'send_spread_or_limit_changed', 'review_rejected'):
                        self._record_book_skew_diag('taker', instruments, pair['last_books'], 'adverse_or_limit_reject')
                    raise
                if has_t_grant or (f_send_dec is not None and f_send_dec.used_favorable):
                    active_qty = shrink_meta['new_qty'] if shrink_meta is not None else pair['fill']['quantity']
                    if not check_favorable_reverse_liquidity(pair['last_books'], active_qty):
                        self._record_optw3_diag('funding:favorable_6_to_8_reverse_depth_fail')
                        raise AdmissionError('funding_diff', subreason='favorable_6_to_8_reverse_depth_fail')
                    if not favorable_settlement_horizon_ok(
                            pair['funding'], now,
                            t_vals.get('funding_stress_seconds') if isinstance(t_vals, dict) else None):
                        raise ValueError('open_gate_changed')
                fx_band = self._trading_fx_band(instruments, now)
                sr_opts = _supported_options(
                    send_review, funding_ttl=self._funding_ttl, max_leg_usd=self.limits.leg,
                )
                if fx_band is not None:
                    sr_opts['fx_band'] = fx_band
                try:
                    pricing = send_review(pair, active_orders, fees, now, **sr_opts)
                except ValueError as sr_err:
                    if str(sr_err) in ('send_spread_or_limit_changed', 'send_size_changed', 'review_rejected', 'size_too_small'):
                        self._record_book_skew_diag('taker', instruments, pair['last_books'], 'adverse_or_limit_reject')
                    raise
                evidence = self._check_outlier(limits, instruments, pair['last_books'],
                                               self.reference_snapshot(instruments),
                                               pricing['excess_bps'], self.clock(), fx_band=fx_band,
                                               allow_optw3_rescue=not (has_t_grant or (f_send_dec and f_send_dec.used_favorable)),
                                               **self._outlier_release_opts(pair),
                                               **self._w7_peer_options(pair))
                if isinstance(evidence, dict):
                    self._check_outlier_release_binding(pair, evidence)
                    prior_ev = pair.get('outlier_at_open')
                    prior_rule = prior_ev.get('optw3_rule') if isinstance(prior_ev, dict) else None
                    prior_outlier = pair.get('ws_sync_3v_bound_outlier') or (
                        prior_ev.get('outlier_exchange') if isinstance(prior_ev, dict) else None
                    )
                    uses_3v = (
                        bool(pair.get('ws_sync_3v_bound_outlier'))
                        or prior_rule == 'ws_sync_3v'
                        or evidence.get('optw3_rule') == 'ws_sync_3v'
                    )
                    if uses_3v:
                        if (not isinstance(prior_outlier, str) or not prior_outlier
                                or evidence.get('outlier_exchange') != prior_outlier):
                            raise AdmissionError('not_single_venue_outlier')
                        pair['ws_sync_3v_bound_outlier'] = prior_outlier
                if shrink_meta is not None:
                    resized_pair = deepcopy(pair)
                    resized_pair.update(open_book_skew_ms=float(skew), outlier_at_open=evidence,
                                        excess_at_open=pricing['excess_bps'])
                    resized_pair['fill'].update(pricing, quantity=shrink_meta['new_qty'],
                                                baseline_bps=str(resized_pair['baseline_at_open']))
                    resized_pair['last_good'] = [b['received_at'] for b in resized_pair['last_books']]
                    sizing_copy = dict(resized_pair.get('sizing') or {})
                    sizing_copy['send_resized_from'] = shrink_meta['orig_qty']
                    sizing_copy['quantity'] = shrink_meta['new_qty']
                    resized_pair['sizing'] = sizing_copy
                    # 缩量不提前写 store.pair：由 execution.authorize 与 SENT 在同一事务内原子提交。
                    has_ov_books = hasattr(self.limits, '_override_books')
                    prev_ov_books = getattr(self.limits, '_override_books', None) if has_ov_books else None
                    if has_ov_books:
                        self.limits._override_books = (resized_pair['id'], resized_pair['last_books'])
                    ov_ctx = (
                        self.limits.override_intents(resized_pair['id'], {c['cid']: c for c in active_orders})
                        if hasattr(self.limits, 'override_intents') else nullcontext()
                    )
                    try:
                        with ov_ctx, self._pair_read_context():
                            for order in active_orders:
                                self.check_order(order)
                    finally:
                        if has_ov_books:
                            self.limits._override_books = prev_ov_books
                    limits.books(resized_pair['last_books'], self.clock(), send=True)
                    self._check_open_config(config)
                    self._check_watch_epoch(resized_pair)
                    self.executor._pending_pair_resize = dict(
                        pair_id=resized_pair['id'],
                        pair=resized_pair,
                        qty={c['cid']: c['quantity'] for c in active_orders},
                        orig_qty=shrink_meta['orig_qty'],
                        new_qty=shrink_meta['new_qty'],
                    )
                    return
                pair.update(open_book_skew_ms=float(skew),outlier_at_open=evidence,
                            excess_at_open=pricing['excess_bps'])
                pair['fill'].update(pricing, baseline_bps=str(pair['baseline_at_open']))
                pair['last_good']=[b['received_at'] for b in pair['last_books']]
                defer_clean_pair = (
                    fast_clean_txn_probes_enabled()
                    and isinstance(self.store, Store)
                    and method_unhooked(self.store, 'pair', _ORIG_STORE_PAIR)
                    and method_unhooked(self.store, 'get_pair', _ORIG_STORE_GET_PAIR)
                    and method_unhooked(self, 'check_order', _ORIG_ENGINE_CHECK_ORDER)
                    and isinstance(self.limits, HardLimits)
                    and method_unhooked(self.limits, 'check_order', _ORIG_HARD_LIMITS_CHECK_ORDER)
                    and hasattr(self.limits, '_override_books')
                    and not any(
                        o.get('role') == 'hedge_open' and o.get('reserved_hedge_authorized') is True
                        for o in orders
                    )
                )
                if defer_clean_pair:
                    self._refreshed_check_pair = pair
                    prev_ov_books = self.limits._override_books
                    self.limits._override_books = (pair['id'], pair['last_books'])
                    try:
                        # 零写入洁净态下完成双腿 check_order 与最终门禁；若处于 authorize 批处理则交由 batch_can_open 后与 SENT 同事务落库。
                        with self._pair_read_context():
                            for order in orders:
                                self.check_order(order)
                    finally:
                        self.limits._override_books = prev_ov_books
                    limits.books(pair['last_books'], self.clock(), send=True)
                    self._check_open_config(config)
                    self._check_watch_epoch(pair)
                    if getattr(self.executor, '_defer_pair_write', False):
                        self.executor._pending_pair_update = pair
                    else:
                        self.store.pair(pair)
                    return
                self.store.pair(pair)
                # A retry may spend time waiting on the public limiter. Recheck
                # original hard limits and final book age before releasing BOTH senders.
                with self._pair_read_context():
                    for order in orders:
                        self.check_order(order)
                limits.books(pair['last_books'],self.clock(),send=True)
                self._check_open_config(config)
                self._check_watch_epoch(pair)
                return
            except AdmissionError as error:
                if (not sentinel and not pair.get('nonblocking_shadow') and 'ws_epochs' not in pair
                        and not (self.phase3_mode >= 2 and self._ws_legs_for(pair, instruments))
                        and error.reason in ('book_skew','book_stale') and attempt<BOOK_RETRIES):
                    options = {'timeout_seconds': 0.75} if 'watch_expires_at' in pair else {}
                    pair['last_books']=[b.to_dict() if b else None for b in self.fetch_opening_books(instruments, **options)]
                    continue
                if error.reason == 'book_skew':
                    self._record_book_skew_diag('taker', instruments, pair['last_books'], 'adverse_or_limit_reject')
                if error.reason != 'oi_missing':  # check_pair journals both kinds of OI rejection with leg details.
                    self.store.skip(pair.get('trigger_id','pair:'+pair['id']),error.reason,
                                    stage='send',pair_id=pair['id'])
                raise

    def check_release(self,intents):
        """Final shared decision AFTER durable SENT; never fetch/refresh here."""
        with self.executor.lock, self.store.lock, self._pair_read_context():
            pair=self.store.get_pair(intents[0]['pair_id'])
            if pair is None or pair['state'] in ('CLOSED','SHADOW','SKIPPED'):
                raise ValueError('opening_pair_missing')
            try:
                instruments=[Instrument.load(i) for i in pair['instruments']]
                self.check_send_config(pair,instruments)
                self._check_instrument_cooldowns(instruments)
                ordered = sorted(intents, key=lambda o: o['leg'])
                if pair.get('origin') == 'manual':
                    return self._manual_gate(pair, ordered, instruments)
                check_open_excluded_exchanges(instruments)
                config = pair.get('config_at_open')
                limits = self.opening_limits.restricted(config['values']) if config else self.opening_limits
                hot = 'ws_epochs' in pair or (self.phase3_mode >= 2 and bool(self._ws_legs_for(pair, instruments)))
                available = None if hot else self.check_send_size(pair, ordered, instruments, stage='release')
                if not self.can_open(ignore_cids={i['cid'] for i in intents}):
                    raise ValueError('open_gate_changed')
                if config:
                    self.check_cached_volumes(instruments,config['values'])
                with self._risk_journal(False):
                    if hot:
                        def _post_hot_release():
                            self._check_watch_epoch(pair)
                            return self._send_room(config, ordered)
                        available = self._check_orders_in_ro_snapshot(intents, post_check=_post_hot_release)
                    else:
                        self._check_orders_in_ro_snapshot(intents)
                        # 在前置检查结束后取时，让最终定仓和收益复核共用同一时点和费率。
                        self._check_watch_epoch(pair)
                if hot:
                    references = self.reference_snapshot(instruments)
                    prev_books = pair.get('last_books')
                    prev_sell_raw = json.dumps(prev_books[1], sort_keys=True) if isinstance(prev_books, list) and len(prev_books) == 2 else None
                    self._ws_pair_books(pair, instruments, limits)
                    cur_books = pair.get('last_books')
                    maker.check_open_tick_bps(instruments, cur_books)
                    cur_sell_raw = json.dumps(cur_books[1], sort_keys=True) if isinstance(cur_books, list) and len(cur_books) == 2 else None
                    if (cur_sell_raw is None or cur_sell_raw != prev_sell_raw) and hasattr(self.limits, 'check_order'):
                        # WS 盘口更新后卖腿可成交价抬升可能同步拉高已有同向持仓估值，须由 HardLimits 重算总敞口；
                        # 无论 limits.check_order 被单参还是 (*a, **kw) 剥离参数的观测包装包裹，均统一通过 _override_books 注入实时盘口。
                        with self._risk_journal(False):
                            co_opts = _supported_options(self.limits.check_order, books=cur_books)
                            has_ov = hasattr(self.limits, '_override_books')
                            prev_ov = getattr(self.limits, '_override_books', None) if has_ov else None
                            if has_ov:
                                self.limits._override_books = (ordered[1]['pair_id'], cur_books)
                            try:
                                if 'books' in co_opts:
                                    self.limits.check_order(ordered[1], **co_opts)
                                else:
                                    self.limits.check_order(ordered[1])
                            finally:
                                if has_ov:
                                    self.limits._override_books = prev_ov
                    now = self.clock()
                    if now >= pair.get('watch_expires_at', math.inf):
                        raise ValueError('open_gate_changed')
                    fees = self.fees_for(instruments, now)
                    self.check_send_size(pair, ordered, instruments, stage='release', fees=fees, now=now,
                                         available=available)
                    fx_band = self._trading_fx_band(instruments, now)
                    sr_opts = _supported_options(
                        send_review, funding_ttl=self._funding_ttl, max_leg_usd=self.limits.leg,
                    )
                    if fx_band is not None:
                        sr_opts['fx_band'] = fx_band
                    pricing = send_review(pair, ordered, fees, now, **sr_opts)
                    t_rel_vals = (config or pair.get('config_at_open') or {}).get('values')
                    has_rel_grant = pair.get('optw3_funding_grant') is not None
                    f_rel_dec = self._check_funding(limits, pair['funding'], values=t_rel_vals, now=now,
                                                    instruments=instruments, allow_favorable=has_rel_grant,
                                                    record_diag=False)
                    if has_rel_grant or (f_rel_dec is not None and f_rel_dec.used_favorable):
                        if not check_favorable_reverse_liquidity(pair['last_books'], pair['fill']['quantity']):
                            self._record_optw3_diag('funding:favorable_6_to_8_reverse_depth_fail')
                            raise AdmissionError('funding_diff', subreason='favorable_6_to_8_reverse_depth_fail')
                        if not favorable_settlement_horizon_ok(
                                pair['funding'], now,
                                t_rel_vals.get('funding_stress_seconds') if isinstance(t_rel_vals, dict) else None):
                            raise ValueError('open_gate_changed')
                    rel_ev = self._check_outlier(limits, instruments, pair['last_books'],
                                                 references, pricing['excess_bps'], self.clock(), fx_band=fx_band,
                                                 allow_optw3_rescue=not (has_rel_grant or (f_rel_dec and f_rel_dec.used_favorable)),
                                                 allow_shadow_diag=False,
                                                 **self._outlier_release_opts(pair))
                    if isinstance(rel_ev, dict):
                        self._check_outlier_release_binding(pair, rel_ev)
                        open_ev = pair.get('outlier_at_open')
                        open_rule = open_ev.get('optw3_rule') if isinstance(open_ev, dict) else None
                        bound_outlier = pair.get('ws_sync_3v_bound_outlier') or (
                            open_ev.get('outlier_exchange') if isinstance(open_ev, dict) else None
                        )
                        if (bool(pair.get('ws_sync_3v_bound_outlier'))
                                or open_rule == 'ws_sync_3v'
                                or rel_ev.get('optw3_rule') == 'ws_sync_3v'):
                            if (not isinstance(bound_outlier, str) or not bound_outlier
                                    or rel_ev.get('outlier_exchange') != bound_outlier):
                                raise AdmissionError('not_single_venue_outlier')
                        pair['outlier_at_release'] = rel_ev
                        if ((bool(pair.get('ws_sync_3v_bound_outlier'))
                                or bool(rel_ev.get('excluded_ref_pruned'))
                                or rel_ev.get('optw3_rule') is not None
                                or rel_ev.get('optw3_rule') != open_rule)
                                and hasattr(self.store, 'pair')):
                            self.store.pair(pair)
                    self._release_funding(pair, instruments, limits, expected=pair['funding'],
                                          allow_favorable=has_rel_grant)
                    if getattr(getattr(self, 'settings', None), 'ceilings', None):
                        self._check_open_config(config)
                    prepared = None
                    if pair.get('w7_source') == 'sentinel':
                        prepared = self._w7_final_gate_prepare(pair, pair['last_books'], config['values'])
                    final_now = self.clock()
                    if final_now >= pair.get('watch_expires_at', math.inf):
                        raise ValueError('open_gate_changed')
                    limits.books(pair['last_books'], final_now, send=True)
                    with risk_decimal_context(rounding=ROUND_CEILING):
                        if (not isinstance(pair.get('funding'), list) or len(pair['funding']) != 2
                                or any(not isinstance(row, dict) or row.get('history_ok') is not True
                                       or any(row.get(k) is None or isinstance(row.get(k), bool)
                                              for k in ('captured_at', 'next', 'rate', 'interval', 'max_abs_24h'))
                                       or not (dec(row['rate']).is_finite() and dec(row['max_abs_24h']).is_finite()
                                               and dec(row['max_abs_24h']) >= 0
                                               and max(abs(dec(row['rate'])), dec(row['max_abs_24h'])) <= dec('.005')
                                               and dec(row['interval']).is_finite() and dec(row['interval']) > 0)
                                       or not (0 <= dec(final_now) - dec(row['captured_at']) < dec(self._funding_ttl))
                                       or dec(row['next']) - dec(final_now) < open_buffer_seconds(row)
                                       for row in pair['funding'])):
                            raise ValueError('open_gate_changed')
                    if has_rel_grant and not favorable_settlement_horizon_ok(
                            pair['funding'], final_now,
                            t_rel_vals.get('funding_stress_seconds') if isinstance(t_rel_vals, dict) else None):
                        raise ValueError('open_gate_changed')
                    if hasattr(self.limits, 'recheck_open_ttl'):
                        for intent in intents:
                            self.limits.recheck_open_ttl(intent['cid'], final_now)
                    if prepared is not None:
                        self._w7_final_gate_memory(pair, pair['last_books'], config['values'], *prepared, final_now)
                    return
                has_cold_grant = pair.get('optw3_funding_grant') is not None
                if self.phase3_mode >= 1:
                    pair['funding'] = self._release_funding(pair, instruments, limits, allow_favorable=has_cold_grant)
                release_passes = 0
                for attempt in range(4):
                    release_passes += 1
                    now = self.clock()
                    if 'watch_expires_at' in pair and now >= pair['watch_expires_at']:
                        raise ValueError('open_gate_changed')
                    limits.books(pair['last_books'], now, send=True)
                    maker.check_open_tick_bps(instruments, pair['last_books'])
                    if config:
                        fees = self.fees_for(instruments, now)
                        self.check_send_size(pair, ordered, instruments, stage='release', fees=fees, now=now,
                                             available=available)
                        fx_band = self._trading_fx_band(instruments, now)
                        sr_opts = _supported_options(
                            send_review, funding_ttl=self._funding_ttl, max_leg_usd=self.limits.leg,
                        )
                        if fx_band is not None:
                            sr_opts['fx_band'] = fx_band
                        send_review(pair, ordered, fees, now, **sr_opts)
                    else:
                        self.check_send_size(pair, ordered, instruments, stage='release', now=now,
                                             available=available)
                    now_after_pass = self.clock()
                    if (now_after_pass == now or attempt == 3
                            or (send_latency_trim_enabled()
                                and attempt >= 1
                                and 0 <= now_after_pass - now <= _RELEASE_STABLE_EPS_S)):
                        break
                if send_latency_trim_enabled():
                    self._last_release_passes = release_passes
                    active_timing = getattr(getattr(self, 'executor', None), '_active_pair_timing', None)
                    if isinstance(active_timing, dict):
                        active_timing['release_passes'] = release_passes
                if self.phase3_mode >= 1:
                    self._release_funding(pair, instruments, limits, expected=pair['funding'],
                                          allow_favorable=has_cold_grant)
                if getattr(getattr(self, 'settings', None), 'ceilings', None):
                    self._check_open_config(config)
                prepared = None
                if pair.get('w7_source') == 'sentinel':
                    prepared = self._w7_final_gate_prepare(pair, pair['last_books'], config['values'])
                final_now = self.clock()
                if 'watch_expires_at' in pair and final_now >= pair['watch_expires_at']:
                    raise ValueError('open_gate_changed')
                limits.books(pair['last_books'], final_now, send=True)
                funding_rows = pair.get('funding')
                with risk_decimal_context(rounding=ROUND_CEILING):
                    try:
                        funding_bad = (
                            not isinstance(funding_rows, list) or len(funding_rows) != 2
                            or any(not isinstance(row, dict) or row.get('history_ok') is not True
                                   or any(row.get(k) is None or isinstance(row.get(k), bool)
                                          for k in ('captured_at', 'next', 'rate', 'interval'))
                                   or not (dec(row['rate']).is_finite()
                                           and dec(row['interval']).is_finite() and dec(row['interval']) > 0
                                           and dec(row['captured_at']).is_finite() and dec(row['next']).is_finite())
                                   or not (0 <= dec(final_now) - dec(row['captured_at']) < dec(self._funding_ttl))
                                   or dec(row['next']) - dec(final_now) < open_buffer_seconds(row)
                                   for row in funding_rows)
                        )
                    except (KeyError, TypeError, ValueError, ArithmeticError):
                        funding_bad = True
                    if funding_bad:
                        raise ValueError('send_funding_stale')
                    cold_vals = (config or pair.get('config_at_open') or {}).get('values')
                    f_cold_dec = None
                    if prepared is None:
                        f_cold_dec = self._check_funding(
                            limits, funding_rows, values=cold_vals, now=final_now,
                            instruments=instruments, allow_favorable=has_cold_grant, record_diag=False,
                        )
                    if has_cold_grant or (f_cold_dec is not None and f_cold_dec.used_favorable):
                        if _evidence_uses_outlier_rescue(pair.get('outlier_at_open')):
                            raise AdmissionError('not_single_venue_outlier', subreason='optw3_stacking_forbidden')
                        if not check_favorable_reverse_liquidity(pair['last_books'], pair['fill']['quantity']):
                            self._record_optw3_diag('funding:favorable_6_to_8_reverse_depth_fail')
                            raise AdmissionError('funding_diff', subreason='favorable_6_to_8_reverse_depth_fail')
                        if not favorable_settlement_horizon_ok(
                                funding_rows, final_now,
                                cold_vals.get('funding_stress_seconds') if isinstance(cold_vals, dict) else None):
                            raise ValueError('open_gate_changed')
                    for row in funding_rows:
                        raw_m24 = row.get('max_abs_24h')
                        if raw_m24 is None or isinstance(raw_m24, bool):
                            raise ValueError('funding_blacklist')
                        try:
                            max24 = dec(raw_m24)
                            cur_rate = abs(dec(row['rate']))
                        except (TypeError, ValueError, ArithmeticError):
                            raise ValueError('funding_blacklist') from None
                        if not (max24.is_finite() and cur_rate.is_finite()) or max24 < 0 or max(cur_rate, max24) > dec('.005'):
                            raise ValueError('funding_blacklist')
                if hasattr(self.limits, 'recheck_open_ttl'):
                    for intent in intents:
                        self.limits.recheck_open_ttl(intent['cid'], final_now)
                if prepared is not None:
                    self._w7_final_gate_memory(pair, pair['last_books'], config['values'], *prepared, final_now)
            except ValueError as error:
                raw_reason=error.reason if isinstance(error,AdmissionError) else str(error)
                reason=raw_reason
                if 'ws_epochs' in pair:
                    reason = self._ws_gate_reason(reason)
                if 'watch_pause_epoch' in pair or 'ws_epochs' in pair or pair.get('w7_source') == 'sentinel':
                    # Both orders still carry the write-ahead SENT state. Keep
                    # the gate decision until the executor journals both UNSENTs.
                    pair['release_rejection'] = reason
                    if raw_reason != reason:
                        pair['release_raw_rejection'] = self._sanitize_reject_reason(error)
                    if getattr(error, 'gate_oi_details', None):
                        pair['release_oi_details'] = error.gate_oi_details
                    self.store.pair(pair)
                if reason in SKIP_REASONS:
                    extra = dict(getattr(error,'gate_oi_details',{}))
                    if raw_reason != reason:
                        extra['raw_reason'] = self._sanitize_reject_reason(error)
                    self.store.skip(pair.get('trigger_id','pair:'+pair['id']),reason,
                                    stage='release',pair_id=pair['id'],**extra)
                raise

    @staticmethod
    def _sanitize_reject_reason(error):
        if isinstance(error, AdmissionError):
            return error.reason
        if isinstance(error, ValueError) and len(error.args) == 1 and type(error.args[0]) is str:
            text = error.args[0]
            if 1 <= len(text) <= 64 and text.isascii() and all(c.isalnum() or c == '_' for c in text):
                return text
        return type(error).__name__

    @staticmethod
    def _ws_gate_reason(reason):
        if reason in ('send_size_changed', 'send_spread_or_limit_changed', 'too_thin', 'size_too_small'):
            return 'review_rejected'
        return reason

    @contextmanager
    def _opening_inflight(self):
        """在途开仓礼让信号（仅短锁计数，绝不跨 I/O/SQLite/sleep 持锁）。"""
        lock = getattr(self, '_open_inflight_lock', None)
        if lock is None:
            yield
            return
        with lock:
            self._open_in_flight += 1
        try:
            yield
        finally:
            with lock:
                self._open_in_flight -= 1

    def _has_inflight_open(self):
        with self._open_inflight_lock:
            in_flight = self._open_in_flight > 0
        return in_flight or bool(self.executor.owned)

    def _check_instrument_cooldowns(self, instruments, now=None, *, allow_replay=True):
        """新开仓单合约拒单冷却闸门（表损坏/不可核实拒单/读取异常/持锁未命中缓存一律 fail-closed；绝不用于减仓/平仓/已成交对冲）。"""
        at = self.clock() if now is None else now
        if (isinstance(self.store, Store)
                and method_unhooked(self.store, 'instrument_cooldowns', _ORIG_STORE_INST_COOLDOWNS)):
            try:
                blocked = self.store.is_instrument_cooldown_blocked(
                    tuple(inst.market.key for inst in instruments), at, allow_replay=allow_replay,
                )
            except Exception:
                raise ValueError('instrument_cooldown')
            if blocked:
                raise ValueError('instrument_cooldown')
            return
        if isinstance(self.store, Store):
            try:
                raw = self.store.instrument_cooldowns()
            except Exception:
                raise ValueError('instrument_cooldown')
        else:
            try:
                raw = self.store.meta('instrument_cooldowns', INSTRUMENT_COOLDOWN_MISSING)
            except Exception:
                raise ValueError('instrument_cooldown')
        cooldowns = normalize_stored_instrument_cooldowns(raw)
        if cooldowns is False:
            raise ValueError('instrument_cooldown')
        for inst in instruments:
            if instrument_cooldown_active(cooldowns, inst.market.key, at):
                raise ValueError('instrument_cooldown')

    def _check_open_config(self, config):
        settings = getattr(self, 'settings', None)
        capped = getattr(settings, 'ceilings', None)
        if not config and not capped:
            return
        current = settings.read()
        if capped:
            self.limits.check_deployment_config(current['values'])
            if current.get('fallback'):
                raise ValueError('config_unreadable')
            if config:
                self.limits.check_deployment_config(config['values'])
        if config and current != config:
            raise ValueError('config_version_changed')
        return current

    def check_send_config(self,pair,instruments):
        if not self._runtime_current():
            raise ValueError('open_gate_changed')
        for i in instruments:
            self._check_external_instrument(i)
        if pair.get('origin') != 'manual':
            check_open_excluded_exchanges(instruments)
        config=pair.get('config_at_open')
        current = self._check_open_config(config)
        if any(i.market.key not in self.market.mapping for i in instruments):
            raise ValueError('send_catalog_unavailable')
        entry_mode = pair.get('entry_mode')
        if entry_mode is not None and entry_mode not in ENTRY_MODES:
            raise ValueError('open_gate_changed')
        active_cfg = config if config is not None else current or self.settings.read()
        check_dex_open_switches(
            instruments, active_cfg['values'],
            maker_open=(entry_mode == 'maker_taker' or bool(pair.get('maker_reservation'))),
        )
        if config:
            current=self.universe.resolve([self.market.mapping[i.market.key] for i in instruments])
            if [i.dump() for i in current]!=[i.dump() for i in instruments]:
                raise ValueError('send_catalog_changed')

    def _check_external_instrument(self, inst):
        """阶段 3C WP-8C（P2-2）零 dump 合约隔离校验：ExternalRegistry 直调 forbidden()，ProgramOwnership 走 check_instrument()。"""
        if stage3c_perf_fast_path_enabled():
            ext = self.external
            ext_type = type(ext)
            if ext_type is ExternalRegistry and method_unhooked(ext, 'check_order', _ORIG_EXT_CHECK_ORDER):
                route = 'bitget' if inst.market.exchange == 'bitget' else 'crossex'
                if ext.forbidden(route, inst.symbol):
                    raise ValueError('external_contract_forbidden')
                return
            if ext_type is ProgramOwnership and method_unhooked(ext, 'check_order', _ORIG_PROG_CHECK_ORDER):
                ext.check_instrument(inst)
                return
        self.external.check_order(dict(instrument=inst.dump()))

    def _bus_shadow_diag_enabled(self) -> bool:
        """阶段 3C WP-8C（D3）：F1 live 模式默认关闭 bus_shadow / f1_shadow 纯影子计数，可经 CROSSEX_BUS_SHADOW_DIAG=1 随时恢复。"""
        raw = os.environ.get('CROSSEX_BUS_SHADOW_DIAG')
        if raw is not None and raw.strip() != '':
            return raw.strip() != '0'
        if stage3c_perf_fast_path_enabled() and _safe_f1_mode() == 'live':
            if method_unhooked(self, '_bus_shadow_reject', _ORIG_ENGINE_BUS_SHADOW_REJECT):
                return False
        return True

    def _send_room(self, config, orders):
        if (send_latency_trim_enabled()
                and isinstance(self.account_cache, SnapshotCache)
                and method_unhooked(self.account_cache, 'read', _ORIG_SNAPSHOT_CACHE_READ)
                and method_unhooked(self.account_cache, 'read_readonly', _ORIG_SNAPSHOT_CACHE_READ_READONLY)
                and method_unhooked(self.limits, 'exposure', _ORIG_HARD_LIMITS_EXPOSURE)
                and method_unhooked(self.limits, '_exposure', _ORIG_HARD_LIMITS__EXPOSURE)):
            snapshot = self.account_cache.read_readonly()
        else:
            snapshot = self.account_cache.read()
        now = self.clock()
        fx = snapshot.get('external_fx', {})
        snap_ctx = self.store.read_snapshot() if hasattr(self.store, 'read_snapshot') else nullcontext()
        with risk_decimal_context(rounding=ROUND_FLOOR), snap_ctx:
            own = dec(0)
            for o in orders:
                saved = self.store.order(o['cid'])
                if (saved is None or saved.get('reduce_only')
                        or saved.get('state') not in ('INTENT', 'SENT', 'ACK', 'UNKNOWN')):
                    continue
                rem = max(dec(0), dec(saved['quantity']) - dec(saved.get('filled', '0')))
                if not rem:
                    continue
                venue = 'bitget' if saved['instrument']['market']['exchange'] == 'bitget' else 'crossex'
                coin = key_currency('|'.join((venue, saved['instrument']['symbol'], saved['position_side'])))
                own += usd_value(rem * dec(saved['price']), coin, fx, now, upper=True)
            cfg_total = dec(config['values']['max_total_open_usd']) if config else MAX_TOTAL_USD
            cap = min(self.limits.total, MAX_TOTAL_USD, cfg_total)
            room = cap - self.limits.exposure(snapshot) + own
        return max(dec(0), room)

    def _send_plan(self, pair, instruments, common_books, available, now, *, stage='send', fees=None):
        config = pair.get('config_at_open')
        with risk_decimal_context(rounding=ROUND_HALF_EVEN):
            # Journal books use common units; ratio validation expects native prices.
            check_mapping_ratio(instruments, [Book([[str(dec(b.bids[0][0]) * i.multiplier), '1']],
                [[str(dec(b.asks[0][0]) * i.multiplier), '1']], b.received_at, b.exchange_at)
                for i, b in zip(instruments, common_books)])
            common = [i.common() for i in instruments]
            interests = pair['open_interests']
            for idx, inst in enumerate(instruments):
                if inst.market.exchange == 'lighter':
                    expected_mid = self._expected_oi_market_id(inst)
                    rec_ev = (interests[idx] or {}).get('evidence') if idx < len(interests) and isinstance(interests[idx], dict) else None
                    if expected_mid < 0 or not isinstance(rec_ev, dict) or rec_ev.get('market_id') != expected_mid:
                        raise oi_missing_error(instruments, [idx], stage, 'lighter_oi_routing_changed')
            check_gate_send_oi(instruments, interests, now, stage, bounded_oi_failures)
            # 旧计划使用原有的 3 bp。新计划在发送和放行时按当前成本及盘口复算，且不得扩大原预算带宽。
            band = dec(pair.get('sizing', {}).get('depth_band_bps', 3))
            if band > 3:
                prices = _taker_top_prices(common_books)
                fx_band = self._trading_fx_band(instruments, now)
                fx_buf = entry_fx_buffer_bps(
                    instruments[0].spec.quote, instruments[1].spec.quote,
                    config['values'].get('fx_drift_buffer_bps', DEFAULT_FX_DRIFT_BUFFER_BPS),
                )
                excess = entry_gross_bps(
                    instruments[0].spec.quote, instruments[1].spec.quote,
                    prices[0], prices[1], fx_band=fx_band, now=now,
                ) - dec(pair['baseline_at_open'])
                if fees is None:
                    fees = self.fees_for(instruments, now)
                fee_bps = 2 * sum(map(dec, fees)) * 10000
                bq, sq = instruments[0].spec.quote, instruments[1].spec.quote
                cross_bounds = (
                    (quote_usdt_bounds(bq, fx_band, now=now), quote_usdt_bounds(sq, fx_band, now=now))
                    if bq != sq else None
                )
                current_band, _ = _taker_depth_band(prices, excess, fee_bps, pair['funding'], config['values'], now,
                                                    fx_buf=fx_buf, pricing_bounds=cross_bounds)
                band = min(band, current_band)
            plan = _call_size_plan(common, common_books, interests, config['values'], available, now, self.limits.leg,
                                   depth_band_bps=band)
            missing = [n for n, i in enumerate(instruments) if is_oi_routed(i.market) and n not in plan['oi_legs_used']]
            if missing:
                raise oi_missing_error(instruments, missing, stage, 'not_used_by_sizing')
            return plan

    def check_send_size(self, pair, orders, instruments, *, stage='send', fees=None, now=None, available=None,
                        _precomputed_plan=None):
        config=pair.get('config_at_open')
        if pair.get('origin') == 'manual':
            return self._manual_guard(pair, orders, instruments)
        if not config and stage == 'send':
            # stage='send' 无 config_at_open 的旧父单紧随 _check_outlier 后由 check_order 完成盘口与硬限额复核。
            return
        if now is None:
            now = self.clock()
        if available is None:
            available = self._send_room(config, orders)
        raw_books = pair.get('last_books')
        validate_pair_books_sides(raw_books)
        common_books=[Book(**b) for b in raw_books]
        with risk_decimal_context(rounding=ROUND_HALF_EVEN):
            if config:
                plan = (_precomputed_plan if _precomputed_plan is not None
                        else self._send_plan(pair, instruments, common_books, available, now,
                                             stage=stage, fees=fees))
                if any(dec(o['quantity'])*i.multiplier>dec(plan['quantity']) for o,i in zip(orders,instruments)):
                    raise ValueError('send_size_changed')
            # 无论是否存在 config_at_open，均在高安全精度下按卖盘买档可执行名义额复核 150/600 USD 硬上限。
            if len(orders) == 2 and len(common_books) == 2:
                if not isinstance(common_books[1].bids, (list, tuple)) or not common_books[1].bids:
                    raise ValueError('invalid_book')
                bq, sq = instruments[0].spec.quote, instruments[1].spec.quote
                need_fx = bq not in NATIVE_USD or sq not in NATIVE_USD
                fx_cap = self._trading_fx_band(instruments, now) if need_fx else None
                with risk_decimal_context(rounding=ROUND_CEILING):
                    def _cap_u(coin):
                        if coin in NATIVE_USD:
                            return dec(1)
                        vfx = require_trading_fx(fx_cap, now, coin=coin)
                        return max(dec(vfx['ask_max']), dec(vfx['upper']))
                    bu, su = _cap_u(bq), _cap_u(sq)
                    sell_common_qty = dec(orders[1]['quantity']) * instruments[1].multiplier
                    sell_walk = walk(common_books[1].bids, quantity=sell_common_qty)
                    if dec(sell_walk['qty']) != sell_common_qty:
                        raise ValueError('send_size_changed')
                    buy_native = dec(orders[0]['quantity']) * dec(orders[0]['price'])
                    sell_native = max(dec(sell_walk['notional']), dec(orders[1]['quantity']) * dec(orders[1]['price']))
                    cfg_leg = dec(config['values'].get('order_usd_max', 150)) if config else dec(150)
                    leg_cap = min(dec(150), self.limits.leg, cfg_leg)
                    buy_usd = buy_native * bu
                    sell_usd = sell_native * su
                    if buy_usd > leg_cap or sell_usd > leg_cap:
                        raise ValueError('leg_notional_limit')
                    if buy_usd + sell_usd > dec(available):
                        raise ValueError('total_notional_limit')
            return available

    def fetch_opening_books(self,instruments,*,timings=None,timeout_seconds=None,errors=None,error_types=None):
        # Both legs are refreshed together under the shared public limiter.
        try:
            fetch=getattr(self.market,'opening_books',None)
            if fetch:
                options = {'timings': timings}
                if timeout_seconds is not None:
                    options['deadline'] = time.monotonic() + float(timeout_seconds)
                if errors is not None:
                    options['errors'] = errors
                if error_types is not None:
                    options['error_types'] = error_types
                books = fetch(instruments, **_supported_options(fetch, **options))
            else:
                books = self.market.books(instruments)
            return [i.common_book(b) for i,b in zip(instruments,books)]
        except Exception:
            return [None,None]

    def _review_cache_enabled(self):
        methods = {'funding', 'open_interest_payloads', 'opening_books', 'books', 'batch', 'turnovers', 'cached_turnovers'}
        return isinstance(self.market, MarketData) and methods.isdisjoint(vars(self.market))

    @property
    def _funding_ttl(self):
        return LIVE_FUNDING_TTL if self.phase3_mode >= 1 else REST_FUNDING_TTL

    def _funding_cacheable(self, row, now):
        try:
            return (isinstance(row, dict) and row.get('history_ok') is True
                    and row.get('captured_at') is not None and 0 <= now - float(row['captured_at']) < self._funding_ttl
                    and row.get('next') is not None and dec(row['next']) - dec(now) >= 1860)
        except (ValueError, TypeError, ArithmeticError):
            return False

    def _phase3_funding(self, instruments, *, cache_only, fallback=None):
        rates = []
        if len(self._ws_legs(instruments)) == len(instruments):
            return self.prewarmer.funding(instruments, self.clock())
        for n, inst in enumerate(instruments):
            if inst.market.key in self.ws_markets:
                row, = self.prewarmer.funding([inst], self.clock())
            elif hasattr(self.market, 'phase3_funding'):
                row, = self.market.phase3_funding([inst], self.clock(), cache_only=cache_only)
            elif fallback is not None:
                row = fallback[n]
            else:
                row, = self._cached_or_fetch_funding([inst], cache_only=cache_only)
            rates.append(row)
        return rates

    def _funding_row(self, key):
        entry = self._funding_review_cache.get(key)
        return entry[2] if isinstance(entry, tuple) else entry

    def _publish_funding(self, key, seq, row, now):
        # Called under _review_cache_lock. Even a revocation keeps the request
        # watermark so an older, still-running read cannot resurrect evidence.
        current = self._funding_review_cache.get(key)
        if isinstance(current, tuple) and seq <= current[0]:
            return current[2] if self._funding_cacheable(current[2], now) else None
        try:
            stamp = float(row['captured_at'])
            if not math.isfinite(stamp):
                stamp = now
        except (KeyError, ValueError, OverflowError, TypeError):
            stamp = now
        valid = self._funding_cacheable(row, now)
        if isinstance(current, tuple) and stamp < current[1]:
            self._funding_review_cache[key] = (seq, current[1], current[2])
            return current[2] if self._funding_cacheable(current[2], now) else None
        else:
            self._funding_review_cache[key] = (seq, stamp, deepcopy(row) if valid else None)
        return row  # The current request can report its own negative evidence.

    def _cached_or_fetch_funding(self, instruments, *, watch_enabled=False, cache_only=False, fetch=None,
                                 before_publish=None):
        if not (watch_enabled or cache_only or self._review_cache_enabled()):
            return self.market.funding(instruments)
        with self._review_cache_lock:
            now = self.clock()
            rows = [self._funding_row(i.market.key) for i in instruments]
            missing = [idx for idx, row in enumerate(rows) if not self._funding_cacheable(row, now)]
            if not missing:
                return deepcopy(rows)
            if cache_only:
                raise AdmissionError('funding_unavailable')
            seq = next(self._funding_request_seq)

        indices = missing
        published_seq = {}
        own_negative = set()
        while True:
            fetched = (fetch or self.market.funding)([instruments[idx] for idx in indices])
            if (not isinstance(fetched, (list, tuple)) or len(fetched) != len(indices)
                    or any(not isinstance(row, dict) or not row for row in fetched)):
                raise ValueError('funding_unavailable')
            with self._review_cache_lock:
                if before_publish is not None:
                    before_publish()
                now = self.clock()
                unavailable = False
                for idx, row in zip(indices, fetched):
                    key = instruments[idx].market.key
                    rows[idx] = self._publish_funding(key, seq, row, now)
                    published_seq[idx] = self._funding_review_cache[key][0]
                    if rows[idx] is row and not self._funding_cacheable(row, now):
                        own_negative.add(idx)
                    unavailable |= rows[idx] is None
                if unavailable:
                    raise ValueError('funding_unavailable')

                expired = []
                for idx, inst in enumerate(instruments):
                    if idx in indices:
                        continue
                    current = self._funding_review_cache.get(inst.market.key)
                    if idx not in published_seq:
                        rows[idx] = self._funding_row(inst.market.key)
                        published_seq[idx] = current[0] if isinstance(current, tuple) else 0
                        if not self._funding_cacheable(rows[idx], now):
                            expired.append(idx)
                    elif isinstance(current, tuple) and current[0] > published_seq[idx]:
                        if not self._funding_cacheable(current[2], now):
                            raise ValueError('funding_unavailable')
                        rows[idx] = current[2]
                    elif idx not in own_negative and not self._funding_cacheable(rows[idx], now):
                        raise ValueError('funding_unavailable')
                if not expired:
                    return deepcopy(rows)
                indices = expired
                seq = next(self._funding_request_seq)

    def _expected_oi_market_id(self, inst):
        if inst.market.exchange != 'lighter':
            return None
        routing = self.market.lighter_routing() if hasattr(self.market, 'lighter_routing') else {}
        mid = routing.get(inst.market.raw_symbol)
        # Lighter 缺当前路由时返回 -1 触发 _parse_instrument_oi 强拒绝（fail-closed）。
        return mid if type(mid) is int and mid >= 0 else -1

    def _cached_oi_raw(self, inst, now):
        """在缓存锁内校验接收时间、交易所原始时间戳与 Lighter 最新动态路由 ID。"""
        entry = self._oi_payload_cache.get(inst.market.key)
        if entry is not None and 0 <= now - entry['at'] < 120:
            try:
                expected_mid = self._expected_oi_market_id(inst)
                _parse_instrument_oi(inst, entry['raw'], None, now, expected_market_id=expected_mid)
            except OI_DATA_ERRORS:
                return None
            return entry['raw']
        return None

    def _publish_review_oi(self, inst, raw, *, before_publish=None):
        if not isinstance(raw, list) or not raw:
            return
        now = self.clock()
        try:
            parsed = _parse_instrument_oi(inst, raw, None, now, expected_market_id=self._expected_oi_market_id(inst))
        except OI_DATA_ERRORS:
            return
        with self._review_cache_lock:
            # A slow prefetch must not overwrite a newer foreground observation.
            current = self._oi_payload_cache.get(inst.market.key)
            if current and current['source_at'] > parsed['at'] and self._cached_oi_raw(inst, self.clock()) is not None:
                return
            if before_publish is not None:
                before_publish()
            self._oi_payload_cache[inst.market.key] = {'at': now, 'source_at': parsed['at'], 'raw': deepcopy(raw)}

    def _has_cold_review_dependency(self, instruments, *, for_prefetch=False):
        if for_prefetch:
            try:
                self.fees_for(instruments)
                self._cold_prefetch_funding(instruments, cache_only=True)
            except ValueError:
                return True
        with self._review_cache_lock:
            now = self.clock()
            return any((not for_prefetch and not self._funding_cacheable(self._funding_row(i.market.key), now))
                       or (is_oi_routed(i.market) and self._cached_oi_raw(i, now) is None)
                       for i in instruments)

    def _resolve_cold_instruments(self, instruments):
        mapping = self.market.mapping
        raw = [mapping.get(i.market.key) for i in instruments]
        if any(r is None for r in raw):
            return None, None
        resolved = self.universe.resolve(raw)
        return raw, resolved

    def _cold_book_attempt(self, cold_legs, now, mono_now, *, consume, pair_key=None):
        leg_keys = tuple(i.market.key for i in cold_legs)
        cache_key = pair_key if pair_key is not None else leg_keys
        with self._review_cache_lock:
            cache = self._cold_books_cache
            entry = cache.pop(cache_key, None) if consume else cache.get(cache_key)
            if entry is None:
                return None
            version, snapshots, fetched_mono, attempt = entry
            generation, inv_epoch = version
            resolved_snaps, raw_snaps = snapshots
            mapping = self.market.mapping
            if mono_now is None:
                mono_now = time.monotonic()
            if (generation != self.cold_generation or inv_epoch != self._cold_invalidate_epoch
                    or not 0 <= now - attempt[3] <= 1.
                    or not 0 <= mono_now - fetched_mono <= 1.
                    or resolved_snaps != [i.dump() for i in cold_legs]
                    or any(k not in mapping or mapping[k].dump() != raw_snap
                           for k, raw_snap in zip(leg_keys, raw_snaps))):
                return None
            if not consume:
                cache.move_to_end(cache_key)
            return attempt

    def _has_fresh_cold_books(self, cold_legs, now, mono_now=None, *, pair_key=None):
        return self._cold_book_attempt(cold_legs, now, mono_now, consume=False, pair_key=pair_key) is not None

    def _take_cold_books(self, cold_legs, now, mono_now=None, *, pair_key=None):
        return self._cold_book_attempt(cold_legs, now, mono_now, consume=True, pair_key=pair_key)

    def cold_shadow_prefetch_spec(self, payload, *, include_books=False):
        """Describe cacheable reads only. The coordinator still claims and reviews the original payload."""
        now = self.clock()
        if self.phase3_mode != 3 or self._closed or exec_trigger_reason(payload, now) is not None:
            return None
        identity = payload.get('id')
        if not isinstance(identity, str) or not 0 < len(identity) <= 128:
            return None
        try:
            key = tuple(Market.from_payload(payload[k]).key for k in ('buy_market_key', 'sell_market_key'))
            raw = [self.market.mapping[k] for k in key]
            check_open_excluded_exchanges(raw)
            instruments = self.universe.resolve(raw) if include_books else raw
            if include_books:
                check_open_excluded_exchanges(instruments)
            base = instruments[0].base
            if (self.bases and base not in self.bases) or self.ws_covered(instruments):
                return None
            # Read only published local state. A miss is decided by normal ingest.
            with self.store.lock:
                cooldown = self.store._inst_cd_active_cache
                if cooldown and cooldown[1] <= now < cooldown[2] and not cooldown[4].isdisjoint(key):
                    return None
            active = self._cold_active_bases
            if active is None:
                active = {p.get('base') for p in self.store.iter_pairs(active=True)}
            if base in active:
                return None
            baseline_key = (self._v2_baseline_key(base, instruments) if self._uses_v2_baseline(instruments)
                            else pair_key(base, *(i.market.exchange for i in instruments)))
            state = self._cold_baseline_states.get(baseline_key)
            if state:
                if include_books:
                    checked = state.get('checked_at')
                    if (state.get('blocked') is True and type(checked) in (int, float)
                            and math.isfinite(checked) and 0 <= now - checked < RECHECK_SECONDS):
                        return None
                elif state.get('blocked') or not state.get('ready'):
                    return None
            if self._has_cold_review_dependency(instruments, for_prefetch=True):
                return key, instruments
            if include_books:
                cold_legs = [i for i in instruments if not self._ws_legs([i])]
                if cold_legs and not self._has_fresh_cold_books(cold_legs, now, pair_key=key):
                    return key, instruments
        except Exception:
            pass
        return None

    def _cold_prefetch_funding(self, instruments, *, cache_only):
        if self.phase3_mode >= 2 and (hasattr(self.market, 'phase3_funding') or self._ws_legs(instruments)):
            return self._phase3_funding(instruments, cache_only=cache_only)
        return self._cached_or_fetch_funding(instruments, watch_enabled=True, cache_only=cache_only)

    def invalidate_cold_prefetch(self, deadline=None):
        self._cold_invalidate_epoch += 1

        def acquire(lock):
            return lock.acquire() if deadline is None else lock.acquire(timeout=max(0., deadline-time.monotonic()))

        if not acquire(self._cold_lock):
            return False
        try:
            if not acquire(self._review_cache_lock):
                return False
            try:
                self.cold_generation += 1
                self._cold_books_cache.clear()
            finally:
                self._review_cache_lock.release()
            for future in self._cold_requests.values():
                future.cancel()
            self._cold_requests.clear()
            for _, future in getattr(self, '_watch_prefetch', {}).values():
                future.cancel()
            if hasattr(self, '_watch_prefetch'):
                self._watch_prefetch.clear()
            if not acquire(self._cold_budget.condition):
                return False
            try:
                self._cold_budget.condition.notify_all()
            finally:
                self._cold_budget.condition.release()
            return True
        finally:
            self._cold_lock.release()

    def _prefetch_fee(self, leg, remaining):
        accounts, key = self.accounts, leg[0].market.key
        if type(accounts) is Accounts:
            staged = _ColdFeeReads(accounts, remaining)
            staged.fees(leg, refresh_leverage=False)
            callbacks = ()
            with accounts._fee_lock, self._review_cache_lock:
                remaining()
                at = staged._fee_refresh_times[key]
                if accounts._fee_refresh_times.get(key, -math.inf) <= at:
                    accounts._fee_refresh_times[key] = at
                    taker = dict(accounts.fee_snapshots)
                    maker = dict(accounts.maker_fee_snapshots)
                    accounts._update_fee_snapshot(taker, key, staged.fee_snapshots.get(key), at)
                    accounts._update_fee_snapshot(maker, key, staged.maker_fee_snapshots.get(key), at)
                    callbacks = accounts._publish_fee_snapshots_locked(taker, maker)
            accounts._notify_fee_change(callbacks)
        else:
            staged = copy(accounts)
            names = [n for n in ('fee_snapshots', 'maker_fee_snapshots', '_fee_refresh_times') if hasattr(accounts, n)]
            original = {n: getattr(accounts, n).get(key) for n in names}
            for name in names:
                setattr(staged, name, dict(getattr(accounts, name)))
            staged.fees(leg, refresh_leverage=False, timeout=remaining())
            with self._review_cache_lock:
                remaining()
                for name in names:
                    shared, local = getattr(accounts, name), getattr(staged, name)
                    if shared.get(key) is original[name]:
                        if key in local:
                            shared[key] = local[key]
                        else:
                            shared.pop(key, None)

    def _prefetch_cold_leg(self, instrument, deadline, generation, mono, inv_epoch=None):
        if inv_epoch is None:
            inv_epoch = self._cold_invalidate_epoch

        def remaining():
            left = deadline - mono()
            if (left <= 0 or self._closed or generation != self.cold_generation
                    or inv_epoch != self._cold_invalidate_epoch or self.phase3_mode != 3
                    or self.shutdown_requested or self.risk == 'STOP' or self.stop_file.exists()):
                raise TimeoutError('cold_prefetch_cancelled')
            return left

        remaining()
        leg = [instrument]
        ex = instrument.market.exchange
        if not self._cold_budget.acquire(ex, remaining, mono):
            return False
        success = False
        try:
            try:
                self.fees_for(leg)
            except ValueError:
                self._prefetch_fee(leg, remaining)
                self.fees_for(leg)
            key = instrument.market.key
            market = (_ColdMarketReads(self.market, remaining, key)
                      if type(self.market) is MarketData else self.market)
            remaining()
            if self._ws_legs(leg):
                success = True  # handed to WS coverage, no venue failure
                return False
            if hasattr(market, 'phase3_funding'):
                if isinstance(market, _ColdMarketReads):
                    market.phase3_funding(leg, self.clock(), cache_only=False)
                    with self.market._funding_lock, self._review_cache_lock:
                        remaining()
                        market.publish(key)
                else:
                    market.phase3_funding(leg, self.clock(), cache_only=False, timeout=remaining())
            else:
                self._cached_or_fetch_funding(leg, watch_enabled=True,
                                              fetch=lambda legs: market.funding(legs, timeout=remaining()),
                                              before_publish=remaining)
            remaining()
            if is_oi_routed(instrument.market):
                with self._review_cache_lock:
                    missing = self._cached_oi_raw(instrument, self.clock()) is None
                if missing:
                    raw, = market.open_interest_payloads(leg, timeout=remaining())
                    remaining()
                    self._publish_review_oi(instrument, raw, before_publish=remaining)
            remaining()
            success = True
        finally:
            retry = not success and generation == self.cold_generation and not self._closed
            self._cold_budget.finish(ex, mono() + .25 if retry else None)
        remaining()
        self.market.cached_turnovers(leg)
        remaining()
        ready = not self._has_cold_review_dependency(leg, for_prefetch=True)
        remaining()
        return ready

    def _prefetch_cold_books(self, instruments, deadline, generation, mono, inv_epoch):
        def active():
            return (not self._closed and not self.shutdown_requested and self.risk not in ('STOP', 'HALTED', 'FLATTEN')
                    and self.phase3_mode == 3 and self.cold_generation == generation
                    and self._cold_invalidate_epoch == inv_epoch
                    and not self.stop_file.exists())

        try:
            raw, resolved = self._resolve_cold_instruments(instruments)
        except Exception:
            return False
        if raw is None or any(i != r and i.dump() != res.dump() for i, r, res in zip(instruments, raw, resolved)):
            return False
        cold_pairs = [(r, res) for r, res in zip(raw, resolved) if not self._ws_legs([res])]
        if not cold_pairs or not active():
            return False
        cold_legs = [res for _, res in cold_pairs]
        leg_keys = tuple(i.market.key for i in cold_legs)
        cache_key = tuple(i.market.key for i in resolved)
        resolved_snaps = [i.dump() for i in cold_legs]
        raw_snaps = [r.dump() for r, _ in cold_pairs]
        timings, started = [], self.clock()
        remaining = deadline - mono()
        if remaining <= 0:
            return False
        books = self.fetch_opening_books(cold_legs, timings=timings, timeout_seconds=remaining)
        fetched_wall, fetched_mono = self.clock(), mono()
        if len(books) != len(cold_legs) or any(b is None for b in books):
            return False
        with self._review_cache_lock:
            mapping = self.market.mapping
            if (not active() or any(k not in mapping or mapping[k].dump() != s for k, s in zip(leg_keys, raw_snaps))
                    or mono() >= deadline):
                return False
            attempt = books, timings, started, fetched_wall
            self._cold_books_cache[cache_key] = (generation, inv_epoch), (resolved_snaps, raw_snaps), fetched_mono, attempt
            self._cold_books_cache.move_to_end(cache_key)
            if len(self._cold_books_cache) > 64:
                self._cold_books_cache.popitem(last=False)
        return True

    def prefetch_cold_instruments(self, instruments, *, deadline=None, generation=None,
                                  monotonic=None, timeout_seconds=.75, include_books=False):
        mono = monotonic or time.monotonic
        if deadline is None:
            deadline = mono() + float(timeout_seconds)
        if generation is None:
            generation = self.cold_generation
        inv_epoch = self._cold_invalidate_epoch
        if not math.isfinite(deadline) or len(instruments) != 2 or self.ws_covered(instruments):
            return False
        if include_books:
            try:
                raw, resolved = self._resolve_cold_instruments(instruments)
            except Exception:
                return False
            if raw is None or any(i != r and i.dump() != res.dump() for i, r, res in zip(instruments, raw, resolved)):
                return False
            target_legs = resolved
        else:
            if any(self.market.mapping.get(i.market.key) != i for i in instruments):
                return False
            target_legs = instruments
        try:
            check_open_excluded_exchanges(target_legs)
        except (AdmissionError, ValueError):
            return False
        submitted = []
        try:
            with self._cold_lock:
                if (self._closed or self.phase3_mode != 3 or generation != self.cold_generation
                        or inv_epoch != self._cold_invalidate_epoch or mono() >= deadline):
                    return False
                self._cold_requests = {k: f for k, f in self._cold_requests.items() if not f.done()}
                futures = []
                for inst in target_legs:
                    if self._ws_legs([inst]):
                        continue
                    key = inst.market.key
                    future = self._cold_requests.get(key)
                    if future is None:
                        future = self._cold_prefetch_pool.submit(
                            self._prefetch_cold_leg, inst, deadline, generation, mono, inv_epoch)
                        self._cold_requests[key] = future
                        submitted.append(future)
                    futures.append(future)
            # Keep running futures indexed through timeout, including shared legs.
            complete = bool(futures)
            for future in futures:
                try:
                    complete = future.result(timeout=max(0., deadline - mono())) and complete
                except Exception:
                    complete = False
            if complete and include_books:
                return self._prefetch_cold_books(target_legs, deadline, generation, mono, inv_epoch)
            return complete
        except Exception:
            return False
        finally:
            for future in submitted:
                future.cancel()

    def _cached_or_fetch_oi_payloads(self, instruments, *, failures=None, watch_enabled=False, cache_only=False):
        if not (watch_enabled or cache_only or self._review_cache_enabled()):
            return self.market.open_interest_payloads(instruments, failures=failures)
        rows = [[] for _ in instruments]
        missing = []
        with self._review_cache_lock:
            now = self.clock()
            for idx, inst in enumerate(instruments):
                if not is_oi_routed(inst.market):
                    continue
                raw = self._cached_oi_raw(inst, now)
                if raw is None:
                    self._oi_payload_cache.pop(inst.market.key, None)
                    missing.append((idx, inst))
                else:
                    rows[idx] = deepcopy(raw)
        if not missing:
            return rows
        if cache_only:
            raise AdmissionError('oi_missing')
        missing_indices = {idx for idx, _ in missing}
        sub_failures = [] if failures is not None else None
        fetched = self.market.open_interest_payloads([inst for _, inst in missing], failures=sub_failures)
        if sub_failures:
            failures.extend(dict(row, leg=missing[row['leg']][0]) for row in sub_failures)
        for (idx, inst), raw in zip(missing, fetched):
            rows[idx] = raw
            self._publish_review_oi(inst, raw)
        expired_cached = []
        now_after = self.clock()
        for idx, inst in enumerate(instruments):
            if idx not in missing_indices and is_oi_routed(inst.market):
                try:
                    _parse_instrument_oi(
                        inst, rows[idx], None, now_after,
                        expected_market_id=self._expected_oi_market_id(inst),
                    )
                except OI_DATA_ERRORS:
                    with self._review_cache_lock:
                        if self._cached_oi_raw(inst, self.clock()) is None:
                            self._oi_payload_cache.pop(inst.market.key, None)
                    rows[idx] = []
                    expired_cached.append((idx, inst))
        if expired_cached:
            retry_failures = [] if failures is not None else None
            refetched = self.market.open_interest_payloads([inst for _, inst in expired_cached], failures=retry_failures)
            if retry_failures:
                failures.extend(dict(row, leg=expired_cached[row['leg']][0]) for row in retry_failures)
                failures.sort(key=lambda item: item['leg'])
            for (idx, inst), raw in zip(expired_cached, refetched):
                rows[idx] = raw
                self._publish_review_oi(inst, raw)
        return rows

    @staticmethod
    def _uses_v2_baseline(instruments):
        return any(i.spec.quote != 'USDT' or i.market.exchange not in BATCH_URLS for i in instruments)

    @staticmethod
    def _v2_baseline_key(base, instruments):
        return pair_key_v2(
            base,
            instruments[0].market.exchange,
            instruments[1].market.exchange,
            instruments[0].market.raw_symbol,
            instruments[1].market.raw_symbol,
            instruments[0].spec.quote,
            instruments[1].spec.quote,
        )

    def _require_pair_baseline(self, base, instruments, *, persist_unchanged=True, baseline_hint=None,
                               read_only=False):
        """纯 USDT 交易对走 V1 基线；含 USDC 或 DEX 腿严格走 V2 有向基线（绝不回退 V1）。"""
        v2 = self._uses_v2_baseline(instruments)
        if not persist_unchanged and not read_only:
            key = (self._v2_baseline_key(base, instruments) if v2 else
                   pair_key(base, *(i.market.exchange for i in instruments)))
            with self._ws_baseline_key_lock:
                recent = self._recent_ws_baseline_keys
                recent[key] = self.clock()
                recent.move_to_end(key)
                if len(recent) > 1024:
                    recent.popitem(last=False)
        hint_options = {'read_only': True} if read_only else {}
        if not read_only and not persist_unchanged and baseline_hint is not None and _p4a_enabled():
            name, original = (('require_v2', _ORIG_BASELINE_REQUIRE_V2) if v2 else ('require', _ORIG_BASELINE_REQUIRE))
            if method_unhooked(self.baseline, name, original):
                hint_options['_hint'] = baseline_hint
        if v2:
            return self.baseline.require_v2(
                base,
                instruments[0].market.exchange,
                instruments[1].market.exchange,
                instruments[0].market.raw_symbol,
                instruments[1].market.raw_symbol,
                instruments[0].spec.quote,
                instruments[1].spec.quote,
                persist_unchanged=persist_unchanged, **hint_options,
            )
        if persist_unchanged and not read_only:
            return self.baseline.require(base, *(i.market.exchange for i in instruments))
        return self.baseline.require(
            base, *(i.market.exchange for i in instruments), persist_unchanged=persist_unchanged, **hint_options
        )

    def _trading_fx_band(self, instruments, now, *, snapshot=None):
        """纯 USDT 返回 None；含 USDC 腿时强校验新鲜未脱锚的交易级 FX 证明，缺失/陈旧/脱锚立即 fail-closed。"""
        quotes = {i.spec.quote for i in instruments} - NATIVE_USD
        if not quotes:
            return None
        if quotes != {'USDC'}:
            raise ValueError('unsupported_quote_currency')
        snap = snapshot
        if snap is None:
            snap = self.account_cache.value if self.account_cache.value is not None else self.snapshot
        if not isinstance(snap, dict):
            raise ValueError('fx_unavailable')
        raw_fx = deepcopy((snap.get('external_fx') or {}).get('USDC'))
        if isinstance(raw_fx, list):
            return trading_fx_band('USDC', raw_fx, now)
        if isinstance(raw_fx, dict):
            return require_trading_fx(raw_fx, now, coin='USDC')
        raise ValueError('fx_unavailable')

    def _record_optw3_diag(self, key):
        counter = getattr(self, '_ws_optw3_diag', None)
        if counter is not None:
            _inc_bounded(counter, key, limit=64)

    def _optw3_cex_crypto_eligible(self, instruments):
        universe = getattr(self, 'universe', None)
        elig_fn = getattr(universe, 'eligibility', None)
        verified_crypto = False
        if callable(elig_fn):
            try:
                if not isinstance(instruments, (list, tuple)) or len(instruments) != 2:
                    return False
                for inst in instruments:
                    if elig_fn(inst)[0] != 'crypto':
                        return False
                verified_crypto = True
            except Exception:
                return False
        return is_optw3_cex_usdt_crypto_instruments(instruments, verified_crypto=verified_crypto)

    def _check_funding(self, limits, rows, values=None, *, now=None, grant=None, instruments=None,
                       allow_favorable=True, record_diag=False):
        f_mode_env = optw3_mode('favorable_funding')
        # 开关全关且无对冲授权时零额外开销、零诊断计数，保持与原路径完全一致。
        if f_mode_env == 'off' and grant is None:
            limits.funding(rows)
            return None
        if isinstance(limits, OpeningLimits) and method_unhooked(limits, 'funding', _ORIG_OPENING_LIMITS_FUNDING):
            stress = values.get('funding_stress_seconds') if isinstance(values, dict) else None
            # 缺失双腿资产身份证明时一律 fail-closed，绝不默认放行 F 级申请或授权重放。
            crypto_ok = False if instruments is None else self._optw3_cex_crypto_eligible(instruments)
            eff_grant = grant if crypto_ok else None
            eff_mode = f_mode_env if (crypto_ok and allow_favorable) else 'off'
            try:
                decision = limits.funding(
                    rows, mode=eff_mode, now=now, stress_seconds=stress, grant=eff_grant, return_decision=True,
                )
            except AdmissionError as error:
                if record_diag and error.subreason:
                    self._record_optw3_diag(f'funding:{error.subreason}')
                    if error.subreason == 'favorable_6_to_8_ok' and eff_mode == 'shadow':
                        self._record_optw3_diag('shadow_rescued:favorable_funding')
                raise
            if record_diag and decision is not None and decision.used_favorable and eff_grant is None:
                self._record_optw3_diag('funding:favorable_qualified')
            return decision
        limits.funding(rows)
        return None

    def _optw3_confirmed_map(self):
        universe = getattr(self, 'universe', None)
        mappings_fn = getattr(universe, 'mappings', None)
        if not callable(mappings_fn):
            return {}
        store = getattr(self, 'store', None)
        cache_key = None
        if (isinstance(universe, Universe)
                and getattr(universe, 'store', None) is store
                and method_unhooked(universe, 'mappings', _ORIG_UNIVERSE_MAPPINGS)
                and method_unhooked(universe, '_decisions_ro', _ORIG_UNIVERSE_DECISIONS_RO)
                and method_unhooked(universe, '_mapping_leg_allowed', _ORIG_UNIVERSE_MAPPING_LEG_ALLOWED)
                and isinstance(store, Store)
                and method_unhooked(store, 'meta', _ORIG_STORE_META)
                and method_unhooked(store, 'mapping_snapshot', _ORIG_STORE_MAPPING_SNAPSHOT)
                and method_unhooked(store, 'symbol_mappings_snapshot', _ORIG_STORE_SYMBOL_MAPPINGS_SNAPSHOT)
                and method_unhooked(store, 'universe_decisions_snapshot', _ORIG_STORE_UNIVERSE_DECISIONS_SNAPSHOT)):
            try:
                with store.lock:
                    if not store.db.in_transaction or store._in_clean_read_snapshot() or store._in_clean_prewrite_txn():
                        sv_row = store.db.execute("PRAGMA main.schema_version").fetchone()
                        tsv_row = store.db.execute("PRAGMA temp.schema_version").fetchone()
                        if (sv_row is not None and len(sv_row) == 1 and type(sv_row[0]) is int
                                and tsv_row is not None and len(tsv_row) == 1 and type(tsv_row[0]) is int
                                and store._orders_triggers_intact_locked(sv_row[0], tsv_row[0])):
                            rows = store.db.execute(
                                "SELECT key, rev FROM main.meta_revision "
                                "WHERE key IN ('mapping', 'universe_decisions', 'symbol_mappings')"
                            ).fetchall()
                            rev_map = {r[0]: r[1] for r in rows}
                            cache_key = (
                                id(universe), id(store), id(store.db),
                                sv_row[0], tsv_row[0],
                                rev_map.get('mapping', 0),
                                rev_map.get('universe_decisions', 0),
                                rev_map.get('symbol_mappings', 0),
                            )
                            cached = getattr(self, '_optw3_confirmed_cache', None)
                            if cached is not None and cached[0] == cache_key:
                                return cached[1]
                        else:
                            self._optw3_confirmed_cache = None
            except Exception:
                cache_key = None
                self._optw3_confirmed_cache = None
        if cache_key is None:
            self._optw3_confirmed_cache = None
        confirmed = {}
        try:
            for mapping in mappings_fn():
                if not isinstance(mapping, dict):
                    return None
                if mapping.get('status') == 'confirmed':
                    base = mapping.get('base')
                    if not isinstance(base, str) or not base.strip():
                        return None
                    legs = mapping.get('legs')
                    if legs is None:
                        continue
                    if not isinstance(legs, (list, tuple)):
                        return None
                    for leg in legs:
                        if not isinstance(leg, dict):
                            return None
                        mk = leg.get('market_key')
                        qm = leg.get('quantity_multiplier')
                        if not isinstance(mk, str) or not mk.strip() or qm is None or isinstance(qm, bool):
                            return None
                        qm_d = dec(qm)
                        if not qm_d.is_finite() or qm_d <= 0:
                            return None
                        confirmed[mk] = (base, qm_d)
        except Exception:
            return None
        if cache_key is not None:
            frozen = MappingProxyType(confirmed)
            self._optw3_confirmed_cache = (cache_key, frozen)
            return frozen
        return confirmed

    def _optw3_leg_ref_factor(self, inst, base, confirmed):
        key = inst.market.key
        if key in confirmed:
            ref_base, k_i = confirmed[key]
            if ref_base != base or k_i <= 0:
                return None
            return k_i / inst.multiplier
        if inst.spec.base == base and inst.multiplier == dec(1):
            return dec(1)
        return None

    @staticmethod
    def _optw3_book_exch_ts(book, now, max_age):
        try:
            row = maker.book_dict(book)
            recv_f = float(row['received_at'])
            ex_raw = row.get('exchange_at')
            ex_f = recv_f if ex_raw is None else float(ex_raw)
            now_f = float(now)
            max_age_f = float(max_age)
            if not all(math.isfinite(v) for v in (recv_f, ex_f, now_f, max_age_f)):
                return None
            if not (0.0 <= now_f - recv_f <= max_age_f and 0.0 <= now_f - ex_f <= max_age_f):
                return None
            return ex_f
        except Exception:
            return None

    @staticmethod
    def _optw3_valid_mapping_entry(mk, inst, confirmed, *, require_mk_match=True):
        """严格校验单条目录/WS 合约条目与 confirmed 映射项；任何字段缺失、空白、键失配或非有限/非正倍率均 fail-closed 返回 None。"""
        if inst is None or not isinstance(confirmed, (dict, MappingProxyType)):
            return None
        market = getattr(inst, 'market', None)
        spec = getattr(inst, 'spec', None)
        if market is None or spec is None:
            return None
        ex = getattr(market, 'exchange', None)
        mkey = getattr(market, 'key', None)
        raw_sym = getattr(market, 'raw_symbol', None)
        spec_base = getattr(spec, 'base', None)
        spec_quote = getattr(spec, 'quote', None)
        if (not isinstance(ex, str) or not ex.strip()
                or not isinstance(mkey, str) or not mkey.strip()
                or not isinstance(raw_sym, str) or not raw_sym.strip()
                or not isinstance(spec_base, str) or not spec_base.strip()
                or not isinstance(spec_quote, str) or not spec_quote.strip()):
            return None
        if require_mk_match and mk != mkey:
            return None
        try:
            raw_mult = getattr(inst, 'multiplier', None)
            if type(raw_mult) is Decimal:
                mult_d = raw_mult
            else:
                if raw_mult is None or isinstance(raw_mult, bool):
                    return None
                mult_d = dec(raw_mult)
            if not mult_d.is_finite() or mult_d <= 0:
                return None
        except (TypeError, ValueError, ArithmeticError):
            return None
        conf = confirmed.get(mkey)
        if conf is not None:
            if (not isinstance(conf, (tuple, list)) or len(conf) != 2
                    or not isinstance(conf[0], str) or not conf[0].strip()
                    or isinstance(conf[1], bool)):
                return None
            if type(conf[1]) is Decimal:
                k_i = conf[1]
            else:
                try:
                    k_i = dec(conf[1])
                except (TypeError, ValueError, ArithmeticError):
                    return None
            if not k_i.is_finite() or k_i <= 0:
                return None
            ref_base = conf[0]
        else:
            ref_base, k_i = spec_base, _DEC_ONE
        return ex, mkey, raw_sym, spec_base, spec_quote, ref_base, k_i, mult_d

    def _optw3_unique_peers_index(self, market_mapping, m_gen, confirmed):
        """阶段 3D WP-9C：按 (mapping_ref, _gen, confirmed_ref) 强引用单槽缓存全表校验与按 base 分组索引。"""
        lock = getattr(self, '_optw3_index_lock', None)
        if lock is not None:
            with lock:
                cached = getattr(self, '_optw3_unique_peers_cache', None)
        else:
            cached = getattr(self, '_optw3_unique_peers_cache', None)
        if cached is not None and cached[0] is market_mapping and cached[1] == m_gen and cached[2] is confirmed:
            return cached[3], cached[4]
        by_base = {}
        valid = True
        for mk, inst in list(market_mapping.items()):
            parsed = self._optw3_valid_mapping_entry(mk, inst, confirmed, require_mk_match=True)
            if parsed is None:
                valid = False
                by_base = None
                break
            ex, _mkey, _raw_sym, spec_base, _spec_quote, ref_base, _k_i, _mult_d = parsed
            if inst.trading_blocked or inst.category in ('pre_ipo', 'commodity'):
                continue
            if alias(spec_base)[0] in _OPTW3_BLOCKED_BASES:
                continue
            by_base.setdefault(ref_base, {}).setdefault(ex, []).append((mk, inst))
        if market_mapping._gen != m_gen:
            return None, None
        slot = (market_mapping, m_gen, confirmed, valid, by_base)
        if lock is not None:
            with lock:
                self._optw3_unique_peers_cache = slot
        else:
            self._optw3_unique_peers_cache = slot
        return valid, by_base

    def _optw3_unique_peers_for_base(self, base, target_exchanges, confirmed, market_mapping, *,
                                     require_usdt=True, include_identity=False):
        """单遍扫描 market_mapping 收集目标交易所集合的唯一活跃非黑名单合约；
        在按 base 提前跳过 alias 之前严格校验每条记录及 confirmed 映射合法性，任何损坏条目一律 fail-closed 返回 None。"""
        if not isinstance(market_mapping, (dict, MappingProxyType)) or not isinstance(confirmed, (dict, MappingProxyType)):
            return None
        target_set = set(target_exchanges)
        if not target_set:
            return {}
        if (stage3d_perf_fast_path_enabled() and type(market_mapping) is _TrackedCatalogDict
                and type(confirmed) is MappingProxyType):
            m_gen = market_mapping._gen
            valid, by_base = self._optw3_unique_peers_index(market_mapping, m_gen, confirmed)
            if valid is False:
                return None
            if valid is True and market_mapping._gen == m_gen:
                ex_map = by_base.get(base)
                if not ex_map:
                    return {}
                result = {}
                tampered = False
                for ex in target_set:
                    items = ex_map.get(ex)
                    if not items:
                        continue
                    matched = []
                    for mk, inst in items:
                        parsed = self._optw3_valid_mapping_entry(mk, inst, confirmed, require_mk_match=True)
                        if parsed is None:
                            return None
                        p_ex, mkey, raw_sym, spec_base, spec_quote, ref_base, k_i, mult_d = parsed
                        if p_ex != ex or ref_base != base:
                            tampered = True
                            break
                        if inst.trading_blocked or inst.category in ('pre_ipo', 'commodity'):
                            tampered = True
                            break
                        if alias(spec_base)[0] in _OPTW3_BLOCKED_BASES:
                            tampered = True
                            break
                        matched.append((inst, k_i, (mkey, raw_sym, spec_base, spec_quote, mult_d, k_i)))
                    if tampered:
                        break
                    if len(matched) != 1:
                        continue
                    inst, k_i, ident = matched[0]
                    if k_i <= 0:
                        continue
                    if require_usdt and (ex not in BATCH_URLS or ident[3] != 'USDT'):
                        continue
                    result[ex] = (inst, k_i, ident) if include_identity else (inst, k_i)
                if not tampered and market_mapping._gen == m_gen:
                    return result
        matched_by_ex = {}
        for mk, inst in market_mapping.items():
            parsed = self._optw3_valid_mapping_entry(mk, inst, confirmed, require_mk_match=True)
            if parsed is None:
                return None
            ex, mkey, raw_sym, spec_base, spec_quote, ref_base, k_i, mult_d = parsed
            if ex not in target_set or inst.trading_blocked or inst.category in ('pre_ipo', 'commodity'):
                continue
            if ref_base != base:
                continue
            if alias(spec_base)[0] in _OPTW3_BLOCKED_BASES:
                continue
            matched_by_ex.setdefault(ex, []).append((inst, k_i, (mkey, raw_sym, spec_base, spec_quote, mult_d, k_i)))
        result = {}
        for ex, matched in matched_by_ex.items():
            if len(matched) != 1:
                continue
            inst, k_i, ident = matched[0]
            if k_i <= 0:
                continue
            if require_usdt and (ex not in BATCH_URLS or ident[3] != 'USDT'):
                continue
            result[ex] = (inst, k_i, ident) if include_identity else (inst, k_i)
        return result

    def _optw3_ws_peer_identities(self, base, target_set, confirmed, ws_markets):
        """单遍扫描 ws_markets 并冻结每所唯一活跃 USDT 旁观合约的完整身份快照（含键匹配与原始 base）；任何损坏条目均 fail-closed 返回 None。"""
        if not isinstance(ws_markets, (dict, MappingProxyType)) or not ws_markets:
            return None
        ws_by_ex = {}
        for mk_w, inst in ws_markets.items():
            parsed_w = self._optw3_valid_mapping_entry(mk_w, inst, confirmed, require_mk_match=True)
            if parsed_w is None:
                return None
            ex_w, mkey_w, raw_sym_w, spec_base_w, spec_quote_w, ref_base, k_i, mult_w = parsed_w
            if (ex_w not in target_set or spec_quote_w != 'USDT'
                    or inst.trading_blocked or inst.category in ('pre_ipo', 'commodity')):
                continue
            if ref_base != base or k_i <= 0:
                continue
            if alias(spec_base_w)[0] in _OPTW3_BLOCKED_BASES:
                continue
            ws_by_ex.setdefault(ex_w, []).append((inst, k_i, (mkey_w, raw_sym_w, spec_base_w, spec_quote_w, mult_w, k_i)))
        return {
            ex: matched[0] for ex, matched in ws_by_ex.items() if len(matched) == 1
        }

    def _optw3_unique_peer_inst(self, base, ex, confirmed, market_mapping, *, require_usdt=True):
        """校验目标交易所在 base 下存在唯一活跃、非黑名单合约（跨报价全集防歧义），可选要求 USDT 与 BATCH_URLS。"""
        found = self._optw3_unique_peers_for_base(
            base, (ex,), confirmed, market_mapping, require_usdt=require_usdt,
        )
        if not found:
            return None, None
        return found.get(ex, (None, None))

    def _count_ws_peer_prefetch_diag(self, key):
        lock = getattr(self, '_ws_peer_prefetch_lock', None)
        diag = getattr(self, '_ws_peer_prefetch_diag', None)
        if lock is None or diag is None:
            return
        with lock:
            _inc_bounded(diag, key, limit=64)

    def _invalidate_ws_peer_prefetch_cache(self):
        lock = getattr(self, '_ws_peer_prefetch_lock', None)
        if lock is None:
            return
        with lock:
            self._ws_peer_prefetch_gen = getattr(self, '_ws_peer_prefetch_gen', 0) + 1
            cache = getattr(self, '_ws_peer_rest_cache', None)
            if cache is not None:
                cache.clear()

    def _read_ws_peer_rest_cache(self, base, ex, peer_inst, k_peer, ref_mids, now, max_age):
        """读取已验证的非阻塞 REST 旁观缓存：锁内后采单调钟，强校验市场身份/倍率/代次/双钟防跳变与比例守卫。"""
        lock = getattr(self, '_ws_peer_prefetch_lock', None)
        cache = getattr(self, '_ws_peer_rest_cache', None)
        if lock is None or cache is None:
            return None
        try:
            exp_mk = peer_inst.market.key
            exp_raw_sym = peer_inst.market.raw_symbol
            exp_mult = peer_inst.multiplier
            exp_k = k_peer
        except Exception:
            return None
        key = (base, ex)
        with lock:
            if getattr(self, '_ws_peer_prefetch_closed', False):
                return None
            cur_gen = getattr(self, '_ws_peer_prefetch_gen', 0)
            rec = cache.get(key)
            if rec is None:
                return None
            if (rec['gen'] != cur_gen
                    or rec['market_key'] != exp_mk
                    or rec['raw_symbol'] != exp_raw_sym
                    or rec['multiplier'] != exp_mult
                    or rec['k_peer'] != exp_k):
                if cache.get(key) is rec:
                    cache.pop(key, None)
                return None
            # 取得记录后再采样当前单调钟，避免并发刚发布记录被误判为单调钟回拨。
            mono_now = time.monotonic()
            recv_mono = rec['recv_mono']
            recv_at = rec['received_at']
            exch_at = rec['exchange_at']
            mid_val = rec['mid']
            now_f = float(now)
            mono_age = mono_now - recv_mono
            wall_recv_age = now_f - recv_at
            wall_exch_age = now_f - exch_at
            if not all(math.isfinite(v) for v in (now_f, mono_age, wall_recv_age, wall_exch_age)):
                if cache.get(key) is rec:
                    cache.pop(key, None)
                return None
            # 决策时点早于新落盘缓存时仅返回未命中，不误删对后续决策有效的缓存。
            if wall_recv_age < 0.0 or wall_exch_age < 0.0:
                if mono_age < 0.0:
                    if cache.get(key) is rec:
                        cache.pop(key, None)
                    _inc_bounded(self._ws_peer_prefetch_diag, 'rest_clock_jump', limit=64)
                return None
            # 以响应接收入口成对采集的 (recv_at, recv_mono) 校验完整龄期与墙钟漂移。
            if mono_age < 0.0 or abs(wall_recv_age - mono_age) > _WS_PEER_PREFETCH_CLOCK_DRIFT_S:
                if cache.get(key) is rec:
                    cache.pop(key, None)
                _inc_bounded(self._ws_peer_prefetch_diag, 'rest_clock_jump', limit=64)
                return None
            if mono_age > max_age or wall_recv_age > max_age or wall_exch_age > max_age:
                if cache.get(key) is rec:
                    cache.pop(key, None)
                return None
            cache.move_to_end(key)
        if isinstance(ref_mids, dict) and ex in ref_mids:
            orig_mid = ref_mids[ex]
            if orig_mid <= 0 or not (RATIO_GUARD_LOW <= mid_val / orig_mid <= RATIO_GUARD_HIGH):
                return None
        self._count_ws_peer_prefetch_diag('cache_hit')
        return mid_val, exch_at

    def _run_ws_peer_prefetch(self, base, ex, peer_inst, k_peer, req_gen, token, max_age):
        key = (base, ex)
        try:
            market = getattr(self, 'market', None)
            fetch_fn = getattr(market, 'peer_reference_books', None)
            if not callable(fetch_fn) or getattr(self, '_closed', False):
                self._count_ws_peer_prefetch_diag('rest_fail')
                return
            errs = []
            mono_out = []
            deadline = time.monotonic() + _WS_PEER_PREFETCH_TIMEOUT_S
            call_kw = dict(deadline=deadline, errors=errs)
            call_kw.update(_supported_options(fetch_fn, mono_out=mono_out))
            pre_mono = time.monotonic()
            rows = fetch_fn([peer_inst], **call_kw)
            book = rows[0] if isinstance(rows, list) and len(rows) == 1 else None
            if book is None:
                err_tag = errs[0] if errs else None
                self._count_ws_peer_prefetch_diag('rest_timeout' if err_tag == 'timeout' else 'rest_fail')
                return
            if 'mono_out' in call_kw:
                recv_mono = mono_out[0] if len(mono_out) == 1 else None
            else:
                # 兼容未实现 mono_out 的测试替身：保守采用请求发起前单调钟作为接收时刻下界。
                recv_mono = pre_mono
            if recv_mono is None or isinstance(recv_mono, bool) or not math.isfinite(float(recv_mono)):
                self._count_ws_peer_prefetch_diag('rest_bad_ts')
                return
            recv_mono = float(recv_mono)
            bdict = maker.book_dict(book)
            bid, ask = dec(bdict['bids'][0][0]), dec(bdict['asks'][0][0])
            if not 0 < bid <= ask:
                self._count_ws_peer_prefetch_diag('rest_fail')
                return
            recv_at = float(bdict['received_at'])
            exch_raw = bdict.get('exchange_at')
            if exch_raw is None:
                self._count_ws_peer_prefetch_diag('rest_bad_ts')
                return
            exch_at = float(exch_raw)
            now_f = float(self.clock())
            post_mono = time.monotonic()
            if not all(math.isfinite(v) for v in (recv_at, exch_at, now_f, post_mono)):
                self._count_ws_peer_prefetch_diag('rest_bad_ts')
                return
            if not (0.0 <= now_f - recv_at <= max_age and 0.0 <= now_f - exch_at <= max_age
                    and 0.0 <= post_mono - recv_mono <= max_age):
                self._count_ws_peer_prefetch_diag('rest_bad_ts')
                return
            # parse_execution_book 返回原始合约价，仅按 k_peer 归算至 baseline_quotes 单位（严禁重复乘 multiplier）。
            mid_val = ((bid + ask) / 2) / k_peer
            if mid_val <= 0:
                self._count_ws_peer_prefetch_diag('rest_fail')
                return
            with self._ws_peer_prefetch_lock:
                if (getattr(self, '_ws_peer_prefetch_closed', False)
                        or getattr(self, '_closed', False)
                        or self._ws_peer_prefetch_gen != req_gen):
                    _inc_bounded(self._ws_peer_prefetch_diag, 'rest_gen_stale', limit=64)
                    return
                cache = self._ws_peer_rest_cache
                cache[key] = dict(
                    gen=req_gen,
                    market_key=peer_inst.market.key,
                    raw_symbol=peer_inst.market.raw_symbol,
                    multiplier=peer_inst.multiplier,
                    k_peer=k_peer,
                    mid=mid_val,
                    exchange_at=exch_at,
                    received_at=recv_at,
                    recv_mono=recv_mono,
                )
                cache.move_to_end(key)
                while len(cache) > _WS_PEER_PREFETCH_CACHE_MAX:
                    cache.popitem(last=False)
                _inc_bounded(self._ws_peer_prefetch_diag, 'rest_ok', limit=64)
        except Exception:
            self._count_ws_peer_prefetch_diag('rest_fail')
        finally:
            lock = getattr(self, '_ws_peer_prefetch_lock', None)
            if lock is not None:
                with lock:
                    inflight = getattr(self, '_ws_peer_prefetch_inflight', None)
                    if inflight is not None and inflight.get(key) == token:
                        inflight.pop(key, None)

    def _maybe_prefetch_ws_sync_peers(self, base, venues, mids, covered_peers, limits, confirmed):
        """非阻塞后台补采未订阅旧异常旁观所或静默失鲜旁观所的实时 REST 盘口，主复核线程 0ms 阻塞。"""
        if _ws_sync_peer_prefetch_mode() != 'live':
            return 0
        try:
            cooldown_s = _ws_peer_prefetch_cooldown_seconds()
        except ValueError:
            return 0
        lock = getattr(self, '_ws_peer_prefetch_lock', None)
        pool = getattr(self, '_ws_peer_prefetch_pool', None)
        market = getattr(self, 'market', None)
        if (lock is None or pool is None or market is None
                or not callable(getattr(market, 'peer_reference_books', None))
                or getattr(self, '_closed', False) or getattr(self, 'shutdown_requested', False)):
            return 0
        # 先捕获代次再快照目录，确保后续预留复核与写回代次严格一致（防止目录刷新穿插）。
        with lock:
            if (getattr(self, '_ws_peer_prefetch_closed', False)
                    or getattr(self, '_closed', False)
                    or getattr(self, 'shutdown_requested', False)):
                return 0
            snap_gen = getattr(self, '_ws_peer_prefetch_gen', 0)
        mapping_lock = getattr(market, '_mapping_lock', None)
        with (mapping_lock if mapping_lock is not None else nullcontext()):
            raw_mapping = getattr(market, 'mapping', None)
            if not isinstance(raw_mapping, dict):
                return 0
            if stage3d_perf_fast_path_enabled() and type(raw_mapping) is _TrackedCatalogDict:
                market_mapping = raw_mapping
            else:
                market_mapping = dict(raw_mapping)
        try:
            max_age = float(limits.book_age_seconds)
            threshold = dec(limits.normal_deviation_bps)
            from statistics import median as _median
            cex_mids = {ex: dec(v) for ex, v in mids.items() if ex in BATCH_URLS and dec(v) > 0}
            if not cex_mids:
                return 0
            old_anchor = _median(cex_mids.values())
        except Exception:
            return 0
        if not (math.isfinite(max_age) and max_age > 0.0):
            return 0
        covered = set(covered_peers or ())
        old_outliers = [
            ex for ex, val in sorted(cex_mids.items())
            if ex not in venues and abs(val - old_anchor) / old_anchor * 10000 > threshold
        ]
        missing_old = [ex for ex in old_outliers if ex not in covered]
        if len(missing_old) > 2:
            return 0
        # 先单遍筛选合格可请求合约，再按旧异常所优先、实际提交限额补位，避免前排歧义合约挡住合格所。
        optional_ex = (
            [ex for ex in sorted(cex_mids) if ex not in venues and ex not in covered and ex not in missing_old]
            if len(covered) + len(missing_old) < 2 else []
        )
        probe_ex = tuple(missing_old) + tuple(optional_ex)
        found_peers = (
            self._optw3_unique_peers_for_base(base, probe_ex, confirmed, market_mapping, require_usdt=True)
            if probe_ex else {}
        )
        if not found_peers:
            return 0
        eligible_required = [
            (ex, found_peers[ex][0], found_peers[ex][1]) for ex in missing_old if ex in found_peers
        ]
        eligible_optional = [
            (ex, found_peers[ex][0], found_peers[ex][1]) for ex in optional_ex if ex in found_peers
        ]
        ordered_candidates = eligible_required + eligible_optional
        if not ordered_candidates:
            return 0
        submitted = 0
        for ex, peer_inst, k_peer in ordered_candidates:
            if submitted >= 2:
                break
            key = (base, ex)
            token = None
            with lock:
                if (getattr(self, '_ws_peer_prefetch_closed', False)
                        or getattr(self, '_closed', False)
                        or getattr(self, 'shutdown_requested', False)
                        or self._ws_peer_prefetch_gen != snap_gen):
                    break
                # 临界区内采样单调钟，杜绝并发加锁倒挂导致的负时间差绕过限流。
                mono_now = time.monotonic()
                last_at = self._ws_peer_prefetch_last_at
                if len(last_at) > _WS_PEER_PREFETCH_COOLDOWN_MAX:
                    cutoff = mono_now - cooldown_s * 4.0
                    for old_k in list(last_at):
                        if last_at[old_k] < cutoff or len(last_at) > _WS_PEER_PREFETCH_COOLDOWN_MAX:
                            last_at.pop(old_k, None)
                        else:
                            break
                if key in self._ws_peer_prefetch_inflight:
                    _inc_bounded(self._ws_peer_prefetch_diag, 'skipped_inflight', limit=64)
                    continue
                prev_key_at = last_at.get(key)
                if prev_key_at is not None and 0.0 <= mono_now - prev_key_at < cooldown_s:
                    _inc_bounded(self._ws_peer_prefetch_diag, 'skipped_cooldown', limit=64)
                    continue
                prev_ex_at = self._ws_peer_prefetch_ex_last_at.get(ex)
                if prev_ex_at is not None and 0.0 <= mono_now - prev_ex_at < _WS_PEER_PREFETCH_EX_GAP_S:
                    _inc_bounded(self._ws_peer_prefetch_diag, 'skipped_ex_rate', limit=64)
                    continue
                if len(self._ws_peer_prefetch_inflight) >= _WS_PEER_PREFETCH_MAX_INFLIGHT:
                    _inc_bounded(self._ws_peer_prefetch_diag, 'skipped_cap', limit=64)
                    continue
                self._ws_peer_prefetch_seq = getattr(self, '_ws_peer_prefetch_seq', 0) + 1
                token = self._ws_peer_prefetch_seq
                self._ws_peer_prefetch_inflight[key] = token
                last_at[key] = mono_now
                last_at.move_to_end(key)
                self._ws_peer_prefetch_ex_last_at[ex] = mono_now
                _inc_bounded(self._ws_peer_prefetch_diag, 'triggered', limit=64)
            try:
                fut = pool.submit(
                    self._run_ws_peer_prefetch, base, ex, peer_inst, k_peer, snap_gen, token, max_age
                )
            except Exception:
                with lock:
                    if self._ws_peer_prefetch_inflight.get(key) == token:
                        self._ws_peer_prefetch_inflight.pop(key, None)
                    _inc_bounded(self._ws_peer_prefetch_diag, 'rest_fail', limit=64)
                continue
            with lock:
                self._ws_peer_prefetch_futures.add(fut)
            def _forget_future(done_f, _lock=lock):
                with _lock:
                    self._ws_peer_prefetch_futures.discard(done_f)
            fut.add_done_callback(_forget_future)
            submitted += 1
        return submitted

    def _optw3_collect_ws_peers(self, base, venues, target_exchanges, limits, now, confirmed, *,
                                books=None, required_exchanges=frozenset(), ref_mids=None,
                                allow_rest_cache=False, quiet_ws_max_age=None, recheck_confirmed=False,
                                sentinel_bundle=None, ws_only=False):
        ws_books = getattr(self, 'ws_books', None)
        ws_markets = getattr(self, 'ws_markets', None)
        market_mapping = getattr(getattr(self, 'market', None), 'mapping', None)
        if sentinel_bundle is None and (ws_books is None or not isinstance(ws_markets, (dict, MappingProxyType))
                or not ws_markets or not hasattr(ws_books, 'read_books')):
            return {}, None, None, None, {}, {}
        if not isinstance(market_mapping, (dict, MappingProxyType)) or not market_mapping:
            return {}, None, None, None, {}, {}
        try:
            max_age = float(limits.book_age_seconds)
            max_skew = float(limits.book_skew_ms)
        except (TypeError, ValueError, ArithmeticError):
            return {}, None, None, None, {}, {}
        if not (math.isfinite(max_age) and max_age > 0.0 and math.isfinite(max_skew) and max_skew >= 0.0):
            return {}, None, None, None, {}, {}
        eff_peer_age = max_age
        eff_peer_skew = max_skew
        if quiet_ws_max_age is not None:
            q_age = float(quiet_ws_max_age)
            if not (math.isfinite(q_age) and q_age >= max_age):
                return {}, None, None, None, {}, {}
            eff_peer_age = q_age
            eff_peer_skew = max(max_skew, q_age * 1000.0)
        leg_ts = None
        if books is not None:
            if not isinstance(books, (list, tuple)) or len(books) != 2:
                return {}, None, None, None, {}, {}
            t0 = self._optw3_book_exch_ts(books[0], now, max_age)
            t1 = self._optw3_book_exch_ts(books[1], now, max_age)
            if t0 is None or t1 is None or abs(t0 - t1) * 1000.0 > max_skew:
                return {}, None, None, None, {}, {}
            leg_ts = (t0, t1)
        non_venue_targets = [ex for ex in target_exchanges if ex not in venues]
        if not non_venue_targets:
            return {}, None, None, leg_ts, {}, {}
        # 每次基于实时目录做单遍无状态扫描（避免跨阶段复用缓存被原地修改绕过），读盘前即冻结目录与 WS 双方完整身份与倍率快照。
        unique_by_ex = self._optw3_unique_peers_for_base(
            base, non_venue_targets, confirmed, market_mapping, require_usdt=False, include_identity=True,
        )
        if not unique_by_ex:
            return {}, None, None, leg_ts, {}, {}
        eligible_targets = [ex for ex in non_venue_targets if ex in unique_by_ex]
        if not eligible_targets:
            return {}, None, None, leg_ts, {}, {}
        eligible_set = set(eligible_targets)
        ws_by_ex = ({} if sentinel_bundle is not None and not ws_markets else
                    self._optw3_ws_peer_identities(base, eligible_set, confirmed, ws_markets))
        if ws_by_ex is None:
            return {}, None, None, leg_ts, {}, {}
        candidates = []
        cand_identities = {}
        ws_cand_identities = {}
        ws_covered = set()
        read_quiet = getattr(ws_books, 'read_quiet_peer_book', None) if quiet_ws_max_age is not None else None
        for ex in eligible_targets:
            unique_inst, unique_k, unique_id = unique_by_ex[ex]
            ws_entry = ws_by_ex.get(ex)
            got_ws = False
            if ws_entry is not None and sentinel_bundle is None:
                peer_inst, k_peer, ws_id = ws_entry
                # 仅比较读盘前冻结的完整身份元组（key/raw_symbol/spec.base/spec.quote/multiplier/k_i），绝不在读盘后再直接访问易变属性。
                ws_identity_ok = (ws_id == unique_id)
                if ws_identity_ok:
                    try:
                        p_book = None
                        if quiet_ws_max_age is not None and callable(read_quiet):
                            p_book = read_quiet(peer_inst, float(now), max_book_age=eff_peer_age, max_feed_silence=max_age)
                        else:
                            peer_books, _ = ws_books.read_books([peer_inst], float(now), max_age=max_age, max_skew_ms=max_skew)
                            if peer_books and len(peer_books) == 1:
                                p_book = peer_books[0]
                        if p_book is not None:
                            bid, ask = dec(p_book.bids[0][0]), dec(p_book.asks[0][0])
                            if 0 < bid <= ask:
                                p_ts = self._optw3_book_exch_ts(p_book, now, eff_peer_age)
                                ts_ok = True
                                if leg_ts is not None:
                                    if p_ts is None:
                                        ts_ok = False
                                    elif (max(leg_ts[0], leg_ts[1], p_ts) - min(leg_ts[0], leg_ts[1], p_ts)) * 1000.0 > eff_peer_skew:
                                        ts_ok = False
                                if ts_ok:
                                    # ws_books.read_books 已按 peer_inst.multiplier 转为 common_book，再乘冻结倍率 mult/k 归算至 baseline_quotes 单位。
                                    mid_val = ((bid + ask) / 2) * ws_id[4] / k_peer
                                    ratio_ok = True
                                    if isinstance(ref_mids, dict) and ex in ref_mids:
                                        orig_mid = ref_mids[ex]
                                        if orig_mid <= 0 or not (RATIO_GUARD_LOW <= mid_val / orig_mid <= RATIO_GUARD_HIGH):
                                            ratio_ok = False
                                    if ratio_ok:
                                        candidates.append((ex, mid_val, p_ts, 'ws'))
                                        cand_identities[ex] = unique_id
                                        ws_cand_identities[ex] = ws_id
                                        ws_covered.add(ex)
                                        got_ws = True
                    except Exception:
                        pass
            if sentinel_bundle is not None:
                frozen_peer = sentinel_bundle.peer_instruments.get(ex)
                stamp = sentinel_bundle.peer_monos.get(ex)
                if (frozen_peer is None or frozen_peer != unique_inst
                        or type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp <= 0
                        or not 0 <= time.monotonic() - stamp <= max_age):
                    continue
                peer = sentinel_bundle.peer_books.get(ex)
                source = sentinel_bundle.peer_sources.get(ex)
                if (got_ws or peer is None or unique_id[3] != 'USDT' or ex not in BATCH_URLS
                        or source not in ('ws', 'rest') or (ws_only and source != 'ws')):
                    continue
                if source == 'ws' and not self._w7_peer_current(sentinel_bundle, ex, now, max_age):
                    continue
                p_ts = self._optw3_book_exch_ts(peer, now, max_age)
                if p_ts is None:
                    continue
                try:
                    bid, ask = dec(peer.bids[0][0]), dec(peer.asks[0][0])
                    mid = (bid + ask) / 2 * unique_id[4] / unique_k
                    if not 0 < bid < ask or not RATIO_GUARD_LOW <= mid / ref_mids[ex] <= RATIO_GUARD_HIGH:
                        continue
                except (AttributeError, IndexError, KeyError, TypeError, ValueError, ArithmeticError):
                    continue
                candidates.append((ex, mid, p_ts, source))
                cand_identities[ex] = unique_id
                continue
            # WS 始终优先；仅当 WS 未覆盖该所且启用非阻塞 REST 旁观预取时，读取严格校验的 USDT/CEX REST 实时缓存（使用冻结身份避免读盘后二次访问实时属性）。
            if (not got_ws and allow_rest_cache and ex in BATCH_URLS and unique_id[3] == 'USDT'):
                frozen_peer = SimpleNamespace(
                    market=SimpleNamespace(exchange=ex, key=unique_id[0], raw_symbol=unique_id[1]),
                    spec=SimpleNamespace(base=unique_id[2], quote=unique_id[3]),
                    multiplier=unique_id[4],
                )
                try:
                    cached = self._read_ws_peer_rest_cache(
                        base, ex, frozen_peer, unique_k, ref_mids, now, max_age,
                    )
                except Exception:
                    cached = None
                if cached is not None:
                    mid_val, p_ts = cached
                    if (leg_ts is None
                            or (max(leg_ts[0], leg_ts[1], p_ts) - min(leg_ts[0], leg_ts[1], p_ts)) * 1000.0 <= eff_peer_skew):
                        candidates.append((ex, mid_val, p_ts, 'rest'))
                        cand_identities[ex] = unique_id
        if not candidates:
            return {}, None, None, leg_ts, {}, {}
        # 采集后同时复核最新 confirmed 映射、实时目录与实时 WS 订阅的唯一性与完整身份（含 spec.base/spec.quote/multiplier）。
        try:
            live_confirmed = confirmed
            if recheck_confirmed and getattr(self, 'universe', None) is not None:
                live_confirmed = self._optw3_confirmed_map()
                if live_confirmed is None or live_confirmed != confirmed:
                    return {}, None, None, leg_ts, {}, {}
            live_mapping = getattr(getattr(self, 'market', None), 'mapping', None)
            unique_after = self._optw3_unique_peers_for_base(
                base, [item[0] for item in candidates], live_confirmed, live_mapping,
                require_usdt=False, include_identity=True,
            )
            if not unique_after:
                return {}, None, None, leg_ts, {}, {}
            verified_candidates = []
            for item in candidates:
                ex_c = item[0]
                after_entry = unique_after.get(ex_c)
                if after_entry is None or after_entry[2] != cand_identities.get(ex_c):
                    continue
                if (sentinel_bundle is not None
                        and sentinel_bundle.peer_instruments.get(ex_c) != after_entry[0]):
                    continue
                verified_candidates.append(item)
            candidates = verified_candidates
            if not candidates:
                return {}, None, None, leg_ts, {}, {}
            ws_sources = {item[0] for item in candidates if item[0] in ws_cand_identities}
            if ws_sources:
                live_ws = getattr(self, 'ws_markets', None)
                ws_after = self._optw3_ws_peer_identities(base, ws_sources, live_confirmed, live_ws)
                if not ws_after:
                    return {}, None, None, leg_ts, {}, {}
                verified_ws = []
                for item in candidates:
                    if item[0] in ws_sources:
                        ex_c = item[0]
                        after_ws = ws_after.get(ex_c)
                        if after_ws is None or after_ws[2] != ws_cand_identities.get(ex_c):
                            continue
                    verified_ws.append(item)
                candidates = verified_ws
                if not candidates:
                    return {}, None, None, leg_ts, {}, {}
        except Exception:
            return {}, None, None, leg_ts, {}, {}
        # 整组最优时间窗枚举（CEX 旁观所 <=4）：优先完整覆盖旧异常旁观所，再最大化合格旁观数并最小化跨度。
        if leg_ts is not None:
            leg_min, leg_max = min(leg_ts), max(leg_ts)
            max_skew_sec = eff_peer_skew / 1000.0
            req = frozenset(required_exchanges)
            anchors = [leg_min] + [item[2] for item in candidates if item[2] < leg_min]
            best_kept = None
            best_score = None
            for lo in anchors:
                hi = lo + max_skew_sec
                if leg_max > hi + 1e-12:
                    continue
                subset = [item for item in candidates if lo - 1e-12 <= item[2] <= hi + 1e-12]
                if not subset:
                    continue
                all_ts = [leg_ts[0], leg_ts[1]] + [item[2] for item in subset]
                span_ms = (max(all_ts) - min(all_ts)) * 1000.0
                if span_ms > eff_peer_skew + 1e-9:
                    continue
                covers_req = 1 if req.issubset(item[0] for item in subset) else 0
                ws_cnt = sum(1 for item in subset if item[3] == 'ws')
                score = (covers_req, len(subset), ws_cnt, -span_ms)
                if best_score is None or score > best_score:
                    best_score = score
                    best_kept = subset
            if not best_kept:
                return {}, None, None, leg_ts, {}, {}
            all_ts = [leg_ts[0], leg_ts[1]] + [item[2] for item in best_kept]
            ref_at = min(all_ts)
            skew_ms = (max(all_ts) - min(all_ts)) * 1000.0
            return (
                {ex: val for ex, val, _, _ in best_kept},
                ref_at,
                skew_ms,
                leg_ts,
                {ex: ts for ex, _, ts, _ in best_kept},
                {ex: src for ex, _, _, src in best_kept},
            )
        return (
            {ex: val for ex, val, _, _ in candidates},
            None,
            None,
            None,
            {},
            {ex: src for ex, _, _, src in candidates},
        )

    def _optw3_ws_peer_mids(self, base, venues, mids, limits, now, confirmed, *, books=None, sentinel_bundle=None):
        try:
            from statistics import median as _median
            anchor = _median(mids.values())
            threshold = dec(limits.normal_deviation_bps)
        except Exception:
            return {}
        outlier_peers = [
            ex for ex, mid in mids.items()
            if ex not in venues and abs(mid - anchor) / anchor * 10000 > threshold
        ]
        if not outlier_peers:
            return {}
        # A1 严格保持原 WS 窗口语义，绝不混入 REST 缓存或静默窗口。
        peers, _, _, _, _, _ = self._optw3_collect_ws_peers(
            base, venues, outlier_peers, limits, now, confirmed, books=books,
            required_exchanges=outlier_peers, allow_rest_cache=False, recheck_confirmed=True,
            **(dict(sentinel_bundle=sentinel_bundle, ws_only=True, ref_mids=mids) if sentinel_bundle is not None else {}),
        )
        return peers

    def _optw3_ws_sync_peer_snapshot(self, base, instruments, books, mids, limits, now, confirmed, *,
                                     quiet_ws_max_age=None, sentinel_bundle=None, allow_rest_cache=None):
        f0 = self._optw3_leg_ref_factor(instruments[0], base, confirmed)
        f1 = self._optw3_leg_ref_factor(instruments[1], base, confirmed)
        if f0 != _DEC_ONE or f1 != _DEC_ONE:
            return None
        venues = tuple(i.market.exchange for i in instruments)
        target_peers = [ex for ex in mids if ex not in venues]
        if not target_peers:
            return None
        try:
            from statistics import median as _median
            old_anchor = _median(mids.values())
            threshold = dec(limits.normal_deviation_bps)
            old_outliers = [
                ex for ex, val in mids.items()
                if ex not in venues and abs(val - old_anchor) / old_anchor * 10000 > threshold
            ]
        except Exception:
            old_outliers = ()
        allow_rest = (
            (quiet_ws_max_age is None and _ws_sync_peer_prefetch_mode() == 'live')
            if allow_rest_cache is None else bool(allow_rest_cache)
        )
        peer_mids, ref_at, skew_ms, leg_ts, peer_ts, peer_sources = self._optw3_collect_ws_peers(
            base, venues, target_peers, limits, now, confirmed, books=books,
            required_exchanges=old_outliers, ref_mids=mids,
            allow_rest_cache=allow_rest, quiet_ws_max_age=quiet_ws_max_age, recheck_confirmed=True,
            **(dict(sentinel_bundle=sentinel_bundle) if sentinel_bundle is not None else {}),
        )
        if not peer_mids or ref_at is None or leg_ts is None:
            return None
        return dict(
            peer_mids=peer_mids, ref_at=ref_at, skew_ms=skew_ms,
            assembled_at=now, leg_ts=leg_ts, peer_ts=peer_ts,
            peer_sources=peer_sources,
        )

    def _optw3_expected_cex_index(self, market_mapping, m_gen, confirmed, decisions, dec_ref):
        """阶段 3D WP-9C：强引用绑定 (mapping, _gen, confirmed, decisions) 的权威 CEX 目录索引，彻底杜绝动态拉黑漏检与 id() ABA。"""
        lock = getattr(self, '_optw3_index_lock', None)
        if lock is not None:
            with lock:
                cached = getattr(self, '_optw3_expected_cex_cache', None)
        else:
            cached = getattr(self, '_optw3_expected_cex_cache', None)
        if (cached is not None and cached[0] is market_mapping and cached[1] == m_gen
                and cached[2] is confirmed and cached[3] is dec_ref):
            return cached[4], cached[5], cached[6]
        all_mapping_cex = set()
        by_alias = {}
        valid = True
        try:
            for mk, inst in list(market_mapping.items()):
                if inst is None:
                    valid = False
                    break
                mkt = getattr(inst, 'market', None)
                spec = getattr(inst, 'spec', None)
                if mkt is None or spec is None:
                    valid = False
                    break
                ex = getattr(mkt, 'exchange', None)
                if ex not in BATCH_URLS or getattr(mkt, 'market_type', None) != 'future' or getattr(spec, 'quote', None) != 'USDT':
                    continue
                dec_row = decisions.get(spec.base)
                if dec_row is not None and not isinstance(dec_row, (dict, MappingProxyType)):
                    valid = False
                    break
                if (inst.trading_blocked or inst.category in ('pre_ipo', 'commodity')
                        or alias(spec.base)[0] in _OPTW3_BLOCKED_BASES
                        or (dec_row and dec_row.get('category') in ('pre_ipo', 'commodity'))):
                    continue
                all_mapping_cex.add(ex)
                conf_entry = confirmed.get(mk, (spec.base, _DEC_ONE))
                if not isinstance(conf_entry, (tuple, list)) or len(conf_entry) != 2:
                    valid = False
                    break
                ref_base, k_raw = conf_entry
                if not isinstance(ref_base, str) or not ref_base:
                    valid = False
                    break
                k_i = dec(k_raw)
                if not k_i.is_finite():
                    valid = False
                    break
                ref_alias = alias(ref_base)[0]
                cur = by_alias.get(ref_alias)
                if cur is None and ref_alias in by_alias:
                    continue
                if k_i <= 0:
                    by_alias[ref_alias] = None
                    continue
                if cur is None:
                    by_alias[ref_alias] = {ex: (mk, inst)}
                elif ex in cur:
                    by_alias[ref_alias] = None
                else:
                    cur[ex] = (mk, inst)
        except Exception:
            valid = False
        if market_mapping._gen != m_gen:
            return None, None, None
        frozen_cex = frozenset(all_mapping_cex) if valid else frozenset()
        frozen_alias = (
            {ak: (None if val is None else tuple((ex, mk, inst) for ex, (mk, inst) in val.items()))
             for ak, val in by_alias.items()}
            if valid else None
        )
        slot = (market_mapping, m_gen, confirmed, dec_ref, valid, frozen_cex, frozen_alias)
        if lock is not None:
            with lock:
                self._optw3_expected_cex_cache = slot
        else:
            self._optw3_expected_cex_cache = slot
        return valid, frozen_cex, frozen_alias

    def _optw3_expected_cex_venues(self, base, instruments, confirmed):
        """基于同轮完整合约目录、零目录错误、确认映射与全量 6 所批量采集覆盖构造权威 CEX 交易所集合。
        任一所目录失败/缺失、批量采集不完整、存在同所多合约歧义、异常对象、或近期基线快照出现目录外第 4 所，均 fail-closed 返回 None。
        """
        try:
            market = getattr(self, 'market', None)
            if market is None:
                return None
            mapping_lock = getattr(market, '_mapping_lock', None)
            s3d_fast = stage3d_perf_fast_path_enabled()
            mapping_gen = None
            with (mapping_lock if mapping_lock is not None else nullcontext()):
                raw_mapping = getattr(market, 'mapping', None)
                if s3d_fast and type(raw_mapping) is _TrackedCatalogDict:
                    market_mapping = raw_mapping
                    mapping_gen = raw_mapping._gen
                else:
                    market_mapping = dict(raw_mapping) if isinstance(raw_mapping, dict) else None
                raw_cat_errs = getattr(market, 'catalog_errors', None)
                catalog_errors = dict(raw_cat_errs) if isinstance(raw_cat_errs, dict) else None
                quote_exchanges = getattr(market, '_last_quote_exchanges', None)
                raw_obs = getattr(market, '_last_quote_observations', None)
                quote_obs = dict(raw_obs) if isinstance(raw_obs, dict) else {}
            if not market_mapping or catalog_errors is None or not isinstance(quote_exchanges, (set, frozenset)):
                return None
            if any(ex in catalog_errors for ex in BATCH_URLS):
                return None
            if not set(BATCH_URLS).issubset(quote_exchanges):
                return None
            if any(f'__batch_invalid__:{ex}' in quote_obs for ex in BATCH_URLS):
                return None
            decisions = {}
            dec_ref = _EMPTY_DECISIONS_SENTINEL
            dec_immutable = True
            universe = getattr(self, 'universe', None)
            if universe is not None:
                dec_fn = getattr(universe, '_decisions_ro', None) or getattr(universe, '_decisions', None)
                if callable(dec_fn):
                    raw_dec = dec_fn()
                    if raw_dec is not None and not isinstance(raw_dec, (dict, MappingProxyType)):
                        return None
                    decisions = raw_dec or {}
                    dec_immutable = (
                        isinstance(universe, Universe)
                        and method_unhooked(universe, '_decisions_ro', _ORIG_UNIVERSE_DECISIONS_RO)
                        and (raw_dec is None or type(raw_dec) in (FrozenDict, MappingProxyType))
                    )
                    dec_ref = _EMPTY_DECISIONS_SENTINEL if raw_dec is None else raw_dec
            target_alias = alias(base)[0]
            seen_ex = None
            if (mapping_gen is not None and type(confirmed) is MappingProxyType and dec_immutable):
                idx_valid, all_mapping_cex, by_alias = self._optw3_expected_cex_index(
                    market_mapping, mapping_gen, confirmed, decisions, dec_ref,
                )
                if idx_valid is False:
                    return None
                if idx_valid is True and market_mapping._gen == mapping_gen:
                    if not set(BATCH_URLS).issubset(all_mapping_cex):
                        return None
                    if target_alias in by_alias:
                        matched_rows = by_alias[target_alias]
                        if matched_rows is None:
                            return None
                        spot_ok = True
                        tmp_seen = set()
                        for ex, _mk, inst in matched_rows:
                            mkt = getattr(inst, 'market', None)
                            spec = getattr(inst, 'spec', None)
                            if (mkt is None or spec is None or getattr(mkt, 'exchange', None) != ex
                                    or getattr(mkt, 'market_type', None) != 'future'
                                    or getattr(spec, 'quote', None) != 'USDT'
                                    or inst.trading_blocked or inst.category in ('pre_ipo', 'commodity')):
                                spot_ok = False
                                break
                            tmp_seen.add(ex)
                        if spot_ok and market_mapping._gen == mapping_gen:
                            seen_ex = tmp_seen
                    elif market_mapping._gen == mapping_gen:
                        seen_ex = set()
            if seen_ex is None:
                all_mapping_cex = set()
                seen_ex = set()
                for mk, inst in list(market_mapping.items()):
                    if inst is None:
                        return None
                    mkt = getattr(inst, 'market', None)
                    spec = getattr(inst, 'spec', None)
                    if mkt is None or spec is None:
                        return None
                    ex = getattr(mkt, 'exchange', None)
                    if ex not in BATCH_URLS or getattr(mkt, 'market_type', None) != 'future' or getattr(spec, 'quote', None) != 'USDT':
                        continue
                    dec_row = decisions.get(spec.base)
                    if dec_row is not None and not isinstance(dec_row, (dict, MappingProxyType)):
                        return None
                    if (inst.trading_blocked or inst.category in ('pre_ipo', 'commodity')
                            or alias(spec.base)[0] in _OPTW3_BLOCKED_BASES
                            or (dec_row and dec_row.get('category') in ('pre_ipo', 'commodity'))):
                        continue
                    # 仅在通过活跃与黑名单过滤后才计入该所活跃目录证明，防止仅剩禁交易合约的所误算为目录健康。
                    all_mapping_cex.add(ex)
                    conf_entry = confirmed.get(mk, (spec.base, _DEC_ONE)) if isinstance(confirmed, (dict, MappingProxyType)) else (spec.base, _DEC_ONE)
                    if not isinstance(conf_entry, (tuple, list)) or len(conf_entry) != 2:
                        return None
                    ref_base, k_raw = conf_entry
                    if not isinstance(ref_base, str) or not ref_base:
                        return None
                    k_i = dec(k_raw)
                    if not k_i.is_finite():
                        return None
                    if ref_base != base and alias(ref_base)[0] != target_alias:
                        continue
                    if k_i <= 0 or ex in seen_ex:
                        return None
                    seen_ex.add(ex)
                # 全部 6 个 CEX 交易所必须在有效目录中均有活跃 USDT 合约，彻底杜绝单所目录失败被清空致第 4 所消失。
                if not set(BATCH_URLS).issubset(all_mapping_cex):
                    return None
            baseline = getattr(self, 'baseline', None)
            latest_fn = getattr(baseline, 'latest', None)
            if callable(latest_fn):
                snap = latest_fn(base)
                if isinstance(snap, dict) and isinstance(snap.get('mids'), dict):
                    snap_cex = {ex for ex in snap['mids'] if ex in BATCH_URLS}
                    if not snap_cex.issubset(seen_ex):
                        return None
            venues = tuple(i.market.exchange for i in instruments)
            if len(seen_ex) != 3 or not all(v in seen_ex for v in venues):
                return None
            return frozenset(seen_ex)
        except Exception:
            return None

    def _optw3_missing_leg_proof(self, base, instruments, mids, now, confirmed):
        missing = [i for i, inst in enumerate(instruments) if inst.market.exchange not in mids]
        if len(missing) != 1:
            return None
        m_idx = missing[0]
        n_idx = 1 - m_idx
        m_inst = instruments[m_idx]
        n_inst = instruments[n_idx]
        if (m_inst.trading_blocked or m_inst.category in ('pre_ipo', 'commodity')
                or alias(m_inst.spec.base)[0] in PRE_IPO_BASES | COMMODITY_BASES):
            return None
        ref_factor = self._optw3_leg_ref_factor(m_inst, base, confirmed)
        norm_factor = self._optw3_leg_ref_factor(n_inst, base, confirmed)
        if ref_factor is None or norm_factor is None:
            return None
        market = getattr(self, 'market', None)
        market_mapping = getattr(market, 'mapping', None)
        last_tickers = getattr(market, '_last_ticker_rows', None)
        if not isinstance(market_mapping, dict) or not isinstance(last_tickers, dict):
            return None
        # 校验该交易所在本 base 下仅此唯一活跃合约，先校验条目身份/quote/base/confirmed 合法性，杜绝损坏条目被跳过。
        if not isinstance(confirmed, (dict, MappingProxyType)):
            return None
        same_ex_keys = []
        for mk, inst in market_mapping.items():
            parsed_m = self._optw3_valid_mapping_entry(mk, inst, confirmed, require_mk_match=True)
            if parsed_m is None:
                return None
            ex_m, _, _, spec_base_m, _, ref_base, _, _ = parsed_m
            if (ex_m != m_inst.market.exchange or inst.trading_blocked
                    or inst.category in ('pre_ipo', 'commodity')):
                continue
            if ref_base != base:
                continue
            if alias(spec_base_m)[0] in _OPTW3_BLOCKED_BASES:
                continue
            same_ex_keys.append(mk)
        if same_ex_keys != [m_inst.market.key]:
            return None
        quote_obs = getattr(market, '_last_quote_observations', None)
        quote_exchanges = getattr(market, '_last_quote_exchanges', None)
        if isinstance(quote_obs, dict) and f'__batch_invalid__:{m_inst.market.exchange}' in quote_obs:
            return None
        if isinstance(quote_obs, dict) and m_inst.market.key in quote_obs:
            obs = quote_obs[m_inst.market.key]
            if not isinstance(obs, dict):
                return None
            status = obs.get('status')
            if status == 'stale_quote':
                q_at = obs.get('quote_at')
                if q_at is None or isinstance(q_at, bool):
                    return None
                try:
                    q_at_d, now_d = dec(q_at), dec(now)
                    if not (q_at_d.is_finite() and now_d.is_finite()) or q_at_d <= 0 or q_at_d > now_d:
                        return None
                    if now_d - q_at_d <= dec(FRESH_SECONDS):
                        return None
                except (TypeError, ValueError, ArithmeticError):
                    return None
            elif status == 'missing_quote':
                if not (isinstance(quote_exchanges, (set, frozenset)) and m_inst.market.exchange in quote_exchanges):
                    return None
            else:
                # fresh_quote / invalid / 未知状态一律 fail-closed，绝不把被过滤或畸形行误判为静默。
                return None
        else:
            t_row = last_tickers.get(m_inst.market.key)
            if t_row is not None:
                if not isinstance(t_row, dict) or 'quote_at' not in t_row:
                    # 仅采信独立报价时间 quote_at，严禁回退使用混入成交额时间的综合 at。
                    return None
                q_at = t_row['quote_at']
                if q_at is None or isinstance(q_at, bool):
                    return None
                try:
                    q_at_d = dec(q_at)
                    now_d = dec(now)
                    if not (q_at_d.is_finite() and now_d.is_finite()) or q_at_d <= 0 or q_at_d > now_d:
                        return None
                    if now_d - q_at_d <= dec(FRESH_SECONDS):
                        return None
                except (TypeError, ValueError, ArithmeticError):
                    return None
            else:
                # 无行情行时必须有该交易所本轮批量采集成功的明确证据，严禁把超时/畸形批次当成静默。
                if not (isinstance(quote_exchanges, (set, frozenset)) and m_inst.market.exchange in quote_exchanges):
                    return None
        return dict(
            silent_confirmed=True,
            ref_factor=ref_factor,
            norm_ref_factor=norm_factor,
            missing_exchange=m_inst.market.exchange,
        )

    def _optw3_peer_history_fn(self, base, now):
        baseline = getattr(self, 'baseline', None)
        assess = getattr(baseline, 'short_window_assessment', None)
        if not callable(assess):
            return None

        def lookup(peer_ex, normal_ex):
            # short_window_assessment(base, buy=normal_ex, sell=peer_ex) 返回 (mid_peer/mid_normal - 1)*10000 的 10m 中位数。
            return assess(base, normal_ex, peer_ex, dec(0), now=now, baseline_6h_bps=dec(0))

        return lookup

    @staticmethod
    def _outlier_release_opts(pair) -> dict:
        """放行/复核阶段绑定开仓时的参考变体：开仓走全量参考时禁止放行期临时切换为剔除排除所。"""
        open_ev = pair.get('outlier_at_open') if isinstance(pair, dict) else None
        if isinstance(open_ev, dict):
            pruned = open_ev.get('excluded_ref_pruned')
            if isinstance(pruned, (list, tuple)) and pruned:
                return dict(allow_excluded_ref_prune=True,
                            bound_excluded_ref_pruned=tuple(pruned))
            return dict(allow_excluded_ref_prune=False, bound_excluded_ref_pruned=None)
        return dict(allow_excluded_ref_prune=True, bound_excluded_ref_pruned=None)

    @staticmethod
    def _check_outlier_release_binding(pair, ev):
        """校验开仓→放行间异常腿与排除所参考变体一致，绝不允许跨阶段切锚或换异常腿。"""
        open_ev = pair.get('outlier_at_open') if isinstance(pair, dict) else None
        if not isinstance(open_ev, dict) or not isinstance(ev, dict):
            return
        open_pruned = open_ev.get('excluded_ref_pruned')
        rel_pruned = ev.get('excluded_ref_pruned')
        if isinstance(open_pruned, (list, tuple)) and open_pruned:
            open_ex = open_ev.get('outlier_exchange')
            if not isinstance(open_ex, str) or not open_ex or ev.get('outlier_exchange') != open_ex:
                raise AdmissionError('not_single_venue_outlier')
            if isinstance(rel_pruned, (list, tuple)) and rel_pruned and tuple(rel_pruned) != tuple(open_pruned):
                raise AdmissionError('not_single_venue_outlier')
        elif isinstance(rel_pruned, (list, tuple)) and rel_pruned:
            raise AdmissionError('not_single_venue_outlier')

    @staticmethod
    def _build_excluded_ref_prune_candidate(venues, mids, limits, excluded, *, is_dex=False):
        """构造清洁参考集：仅剔除非交易腿且相对清洁锚偏离 > normal_deviation_bps 的已排除旁观所，
        且要求剔除后剩余非排除 CEX 所数严格 >= max(4, min_venues)（杜绝 4->3 所 2-vs-2 假阳性与 3 所币退化）。"""
        if not excluded or not mids:
            return None
        try:
            with risk_decimal_context():
                min_clean = max(4, int(dec(limits.min_venues)))
                threshold = dec(limits.normal_deviation_bps)
                if threshold < 0:
                    return None
                non_excluded = {ex: val for ex, val in mids.items() if ex in venues or ex not in excluded}
                cex_legs = tuple(v for v in venues if v in BATCH_URLS) if is_dex else tuple(venues)
                if (len(non_excluded) < min_clean
                        or not all(v in non_excluded for v in cex_legs)
                        or not (set(non_excluded) - set(venues))):
                    return None
                from statistics import median as _median
                clean_anchor = _median(non_excluded.values())
                if clean_anchor <= 0:
                    return None
                dropped = tuple(sorted(
                    ex for ex, val in mids.items()
                    if ex in excluded and ex not in venues
                    and abs(val - clean_anchor) / clean_anchor * 10000 > threshold
                ))
                if not dropped:
                    return None
                clean_mids = {ex: val for ex, val in mids.items() if ex not in dropped}
                if len(clean_mids) < min_clean:
                    return None
                return clean_mids, dropped
        except Exception:
            return None

    def _check_outlier(self, limits, instruments, books, references, excess_bps, now, *, fx_band=None,
                       allow_optw3_rescue=True, record_diag=True, _sync_cache=None, allow_shadow_diag=True,
                       sentinel_bundle=None, allow_excluded_ref_prune=True, bound_excluded_ref_pruned=None):
        venues = tuple(i.market.exchange for i in instruments)
        needs_dex_fx = any(i.spec.quote != 'USDT' or i.market.exchange not in BATCH_URLS for i in instruments)
        # 严格校验配置：非法 CROSSEX_EXCLUDED_REF_PRUNE 立即 fail-closed；关闭时 100% 回归基线，不额外解析排除列表。
        prune_on = excluded_ref_prune_enabled()
        excluded_ex = open_excluded_exchanges() if prune_on else frozenset()
        cache_dict = _sync_cache if isinstance(_sync_cache, dict) else None
        bound_variant = cache_dict.get('reference_variant') if cache_dict is not None else None
        bound_path = cache_dict.get('chosen_path') if cache_dict is not None else None
        bound_outlier = cache_dict.get('outlier_exchange') if cache_dict is not None else None

        def _parse_valid_cex_mids():
            if not isinstance(references, dict) or not 0 <= dec(now) - dec(references['at']) <= limits.reference_age_seconds:
                return None, 'reference_stale'
            parsed = {}
            for ex, val in (references.get('mids') or {}).items():
                try:
                    dval = dec(val)
                    if ex in BATCH_URLS and dval > 0:
                        parsed[ex] = dval
                except (TypeError, ValueError, ArithmeticError):
                    continue
            return parsed, None

        def _resolve_pruned_candidate(mids_map, *, is_dex):
            if not (prune_on and excluded_ex and allow_excluded_ref_prune and bound_variant != 'full'):
                return None
            if bound_variant == 'excluded_ref_pruned':
                c_mids = cache_dict.get('pruned_clean_mids') if cache_dict is not None else None
                c_drop = cache_dict.get('pruned_dropped') if cache_dict is not None else None
                if not isinstance(c_mids, dict) or not isinstance(c_drop, tuple) or not c_drop:
                    return None
                if bound_excluded_ref_pruned is not None and c_drop != tuple(bound_excluded_ref_pruned):
                    return None
                return c_mids, c_drop
            cand = self._build_excluded_ref_prune_candidate(venues, mids_map, limits, excluded_ex, is_dex=is_dex)
            if cand is None:
                return None
            if bound_excluded_ref_pruned is not None and cand[1] != tuple(bound_excluded_ref_pruned):
                return None
            return cand

        if not needs_dex_fx:
            orig_err = None
            if bound_variant != 'excluded_ref_pruned':
                try:
                    native_ev = limits.outlier(venues, books, references, excess_bps, now)
                    if cache_dict is not None:
                        if bound_path is not None and bound_path != 'native':
                            raise AdmissionError('not_single_venue_outlier')
                        if bound_variant is not None and bound_variant != 'full':
                            raise AdmissionError('not_single_venue_outlier')
                        if bound_outlier is not None and native_ev.get('outlier_exchange') != bound_outlier:
                            raise AdmissionError('not_single_venue_outlier')
                        cache_dict.setdefault('chosen_path', 'native')
                        cache_dict.setdefault('reference_variant', 'full')
                        cache_dict.setdefault('outlier_exchange', native_ev.get('outlier_exchange'))
                    return native_ev
                except AdmissionError as err:
                    orig_err = err
            else:
                orig_err = AdmissionError('not_single_venue_outlier')

            if orig_err.reason not in ('not_single_venue_outlier', 'too_few_venues'):
                raise orig_err

            # 独立于 OptW.3 开关的已排除异常旁观所参考去毒（仅在 not_single_venue_outlier 后、清洁集 >=4 所时触发）。
            mids = None
            if orig_err.reason == 'not_single_venue_outlier' and (
                    bound_variant == 'excluded_ref_pruned'
                    or (prune_on and excluded_ex and allow_excluded_ref_prune and bound_variant != 'full')):
                try:
                    mids_try, ref_err = _parse_valid_cex_mids()
                except Exception:
                    mids_try, ref_err = None, 'invalid_reference'
                if mids_try is not None:
                    mids = mids_try
                    pruned_cand = _resolve_pruned_candidate(mids, is_dex=False)
                    if pruned_cand is not None:
                        clean_mids, dropped = pruned_cand
                        if not allow_optw3_rescue:
                            if record_diag:
                                self._record_optw3_diag('optw3_stacking_blocked:excluded_ref_prune')
                            if bound_variant == 'excluded_ref_pruned':
                                raise orig_err
                        else:
                            if bound_path in (None, 'excluded_ref_prune_native'):
                                clean_refs = dict(references, mids={ex: str(v) for ex, v in clean_mids.items()})
                                try:
                                    p_ev = limits.outlier(venues, books, clean_refs, excess_bps, now)
                                except AdmissionError:
                                    p_ev = None
                                if p_ev is not None:
                                    if bound_outlier is not None and p_ev.get('outlier_exchange') != bound_outlier:
                                        raise orig_err
                                    if cache_dict is not None:
                                        cache_dict.setdefault('chosen_path', 'excluded_ref_prune_native')
                                        cache_dict.setdefault('reference_variant', 'excluded_ref_pruned')
                                        cache_dict.setdefault('outlier_exchange', p_ev.get('outlier_exchange'))
                                        cache_dict.setdefault('pruned_clean_mids', dict(clean_mids))
                                        cache_dict.setdefault('pruned_dropped', dropped)
                                    p_ev['optw3_rule'] = 'excluded_ref_prune'
                                    p_ev['optw3_subreason'] = 'excluded_ref_pruned_native'
                                    p_ev['excluded_ref_pruned'] = list(dropped)
                                    if record_diag:
                                        self._record_optw3_diag('live_rescued:excluded_ref_prune')
                                    return p_ev
                            # 若清洁静态 REST 快照因主流所时钟错配未过，仅允许严格全覆盖 WS-only 同步证明（绝不回退 A1/B）。
                            if (optw3_mode('ws_peer_refresh') == 'live'
                                    and sentinel_bundle is None
                                    and bound_path in (None, 'excluded_ref_prune_ws_sync')
                                    and self._optw3_cex_crypto_eligible(instruments)):
                                confirmed_p = self._optw3_confirmed_map()
                                if confirmed_p is not None:
                                    if cache_dict is not None and 'pruned_sync_ctx' in cache_dict:
                                        clean_sync_ctx = cache_dict['pruned_sync_ctx']
                                    else:
                                        clean_sync_ctx = self._optw3_ws_sync_peer_snapshot(
                                            instruments[0].base, instruments, books, clean_mids, limits, now,
                                            confirmed_p, allow_rest_cache=False,
                                        )
                                        if cache_dict is not None:
                                            cache_dict['pruned_sync_ctx'] = clean_sync_ctx
                                    expected_clean_peers = set(clean_mids) - set(venues)
                                    if clean_sync_ctx is not None:
                                        c_peer_mids = clean_sync_ctx.get('peer_mids') or {}
                                        c_peer_sources = clean_sync_ctx.get('peer_sources') or {}
                                        if (len(expected_clean_peers) >= 2
                                                and set(c_peer_mids) == expected_clean_peers
                                                and len(c_peer_sources) == len(expected_clean_peers)
                                                and all(c_peer_sources.get(ex) == 'ws' for ex in expected_clean_peers)):
                                            c_ev, c_sub, c_valid_mids = evaluate_ws_synchronized_outlier(
                                                venues, books, clean_mids, c_peer_mids, excess_bps, limits,
                                                now=now, ref_at=clean_sync_ctx['ref_at'],
                                                assembled_at=clean_sync_ctx['assembled_at'],
                                                sync_skew_ms=clean_sync_ctx['skew_ms'],
                                                min_live_peers=len(expected_clean_peers),
                                                leg_ts=clean_sync_ctx.get('leg_ts'),
                                                peer_ts=clean_sync_ctx.get('peer_ts'),
                                                peer_sources=c_peer_sources,
                                                require_ws_only=True,
                                            )
                                            if c_ev is not None:
                                                if bound_outlier is not None and c_ev.get('outlier_exchange') != bound_outlier:
                                                    raise orig_err
                                                if cache_dict is not None:
                                                    cache_dict.setdefault('chosen_path', 'excluded_ref_prune_ws_sync')
                                                    cache_dict.setdefault('reference_variant', 'excluded_ref_pruned')
                                                    cache_dict.setdefault('outlier_exchange', c_ev.get('outlier_exchange'))
                                                    cache_dict.setdefault('pruned_clean_mids', dict(clean_mids))
                                                    cache_dict.setdefault('pruned_dropped', dropped)
                                                c_ev['optw3_rule'] = 'excluded_ref_prune_ws_sync'
                                                c_ev['optw3_subreason'] = 'excluded_ref_pruned_ws_sync'
                                                c_ev['excluded_ref_pruned'] = list(dropped)
                                                if record_diag:
                                                    self._record_optw3_diag('live_rescued:excluded_ref_prune_ws_sync')
                                                return c_ev
                                            if c_valid_mids is not None:
                                                if record_diag:
                                                    self._record_optw3_diag(f'excluded_ref_prune:{c_sub}')
                                                raise orig_err
                                        elif record_diag:
                                            self._record_optw3_diag('excluded_ref_prune:ws_sync_incomplete')
                                            self._record_ws_fifth_leg_priority(instruments[0].base)
                                    elif record_diag:
                                        self._record_optw3_diag('excluded_ref_prune:ws_sync_incomplete')
                                        self._record_ws_fifth_leg_priority(instruments[0].base)
                if bound_variant == 'excluded_ref_pruned':
                    raise orig_err

            mode_a = optw3_mode('ws_peer_refresh')
            mode_b = optw3_mode('peer_consensus')
            mode_c = optw3_mode('missing_leg_ref')
            # 三项异常开关全关时直接按原异常路径返回，零额外查询与诊断漂移。
            if mode_a == 'off' and mode_b == 'off' and mode_c == 'off':
                if record_diag and shadow_replay_diag_enabled():
                    self._record_shadow_replay_diag(
                        'outlier_reject',
                        instruments[0].base,
                        {'reason': orig_err.reason, 'subreason': orig_err.subreason,
                         'venues': list(venues), 'excess_bps': str(excess_bps)},
                    )
                raise orig_err
            if not self._optw3_cex_crypto_eligible(instruments):
                if record_diag:
                    self._record_optw3_diag(f'outlier:{orig_err.reason}_non_crypto')
                raise orig_err
            if mids is None:
                try:
                    mids, ref_err = _parse_valid_cex_mids()
                    if mids is None:
                        if record_diag and ref_err == 'reference_stale':
                            self._record_optw3_diag('outlier:reference_stale')
                        raise orig_err
                except AdmissionError:
                    raise
                except Exception:
                    raise orig_err from None

            sub = classify_outlier_failure(venues, books, mids, excess_bps, limits, reason=orig_err.reason)
            if orig_err.subreason is None:
                orig_err.subreason = sub
            if record_diag:
                self._record_optw3_diag(f'outlier:{sub}')
                if shadow_replay_diag_enabled():
                    self._record_shadow_replay_diag(
                        'outlier_reject',
                        instruments[0].base,
                        {'reason': orig_err.reason, 'subreason': sub,
                         'venues': list(venues), 'excess_bps': str(excess_bps)},
                    )

            base = instruments[0].base
            confirmed = self._optw3_confirmed_map()
            if confirmed is None:
                raise orig_err
            b_mids = mids

            # A 级（Wave 3B + 原单旁观纠偏）：当存在 >=2 个实时旁观所时以全同步快照 A2 为准，严防旧单旁观路径绕过 A2 拒绝。
            def _accept_and_bind(path_name, ev_obj):
                if cache_dict is not None:
                    if bound_variant is not None and bound_variant != 'full':
                        return False
                    if bound_outlier is not None and ev_obj.get('outlier_exchange') != bound_outlier:
                        return False
                    cache_dict.setdefault('chosen_path', path_name)
                    cache_dict.setdefault('reference_variant', 'full')
                    cache_dict.setdefault('outlier_exchange', ev_obj.get('outlier_exchange'))
                return True

            if orig_err.reason == 'not_single_venue_outlier' and mode_a in ('shadow', 'live'):
                a2_authoritative_reject = False
                mode_3v = _ws_sync_3v_mode()
                if bound_path in (None, 'a2_sync', 'a2_sync_3v'):
                    if isinstance(_sync_cache, dict) and 'sync_ctx' in _sync_cache:
                        sync_ctx = _sync_cache['sync_ctx']
                    else:
                        sync_ctx = self._optw3_ws_sync_peer_snapshot(
                            base, instruments, books, mids, limits, now, confirmed,
                            **(dict(sentinel_bundle=sentinel_bundle) if sentinel_bundle is not None else {}),
                        )
                        if isinstance(_sync_cache, dict):
                            _sync_cache['sync_ctx'] = sync_ctx
                    if sync_ctx is not None:
                        peer_sources = sync_ctx.get('peer_sources') or None
                        sync_ev = None
                        sync_sub = 'ws_sync_too_few_live_peers'
                        valid_sync_mids = None
                        if bound_path != 'a2_sync_3v':
                            sync_ev, sync_sub, valid_sync_mids = evaluate_ws_synchronized_outlier(
                                venues, books, mids, sync_ctx['peer_mids'], excess_bps, limits,
                                now=now, ref_at=sync_ctx['ref_at'],
                                assembled_at=sync_ctx['assembled_at'],
                                sync_skew_ms=sync_ctx['skew_ms'],
                                min_live_peers=2,
                                leg_ts=sync_ctx.get('leg_ts'),
                                peer_ts=sync_ctx.get('peer_ts'),
                                peer_sources=peer_sources,
                            )
                            if sync_ev is not None:
                                used_rest_peer = any(
                                    src == 'rest'
                                    for src in (sync_ev.get('optw3_sync_peer_sources') or {}).values()
                                )
                                if record_diag:
                                    self._record_optw3_diag('outlier:ws_sync_clock_skew_only')
                                    self._record_optw3_diag(f'{mode_a}_rescued:ws_sync_snapshot')
                                    if used_rest_peer:
                                        self._record_optw3_diag(f'{mode_a}_rescued:ws_sync_snapshot_with_rest')
                                if mode_a == 'live':
                                    if not _accept_and_bind('a2_sync', sync_ev):
                                        raise orig_err
                                    return sync_ev
                            else:
                                if record_diag:
                                    self._record_optw3_diag(f'ws_sync:{sync_sub}')
                                if valid_sync_mids is not None and mode_a == 'live':
                                    # 有效 4+ 所实时同步快照被严格门禁拒绝后，禁止旧 A1 或 B 级回退旧混拼快照绕过。
                                    a2_authoritative_reject = True
                                    b_mids = valid_sync_mids
                        # 严格全覆盖 3 所实时同步（WS-only，脱离 record_diag 控制以支持 raw_excess_bps 二次复核）。
                        if (sync_sub == 'ws_sync_too_few_live_peers'
                                and len(sync_ctx['peer_mids']) == 1
                                and not a2_authoritative_reject):
                            if mode_a == 'live' and mode_3v == 'live' and bound_path in (None, 'a2_sync_3v'):
                                if isinstance(_sync_cache, dict) and 'expected_cex_venues' in _sync_cache:
                                    exp_venues = _sync_cache['expected_cex_venues']
                                else:
                                    exp_venues = self._optw3_expected_cex_venues(base, instruments, confirmed)
                                    if isinstance(_sync_cache, dict):
                                        _sync_cache['expected_cex_venues'] = exp_venues
                                ev3, sub3, valid_3v_mids = evaluate_ws_synchronized_outlier(
                                    venues, books, mids, sync_ctx['peer_mids'], excess_bps, limits,
                                    now=now, ref_at=sync_ctx['ref_at'],
                                    assembled_at=sync_ctx['assembled_at'],
                                    sync_skew_ms=sync_ctx['skew_ms'],
                                    min_live_peers=1,
                                    leg_ts=sync_ctx.get('leg_ts'),
                                    peer_ts=sync_ctx.get('peer_ts'),
                                    peer_sources=peer_sources,
                                    require_full_coverage=True,
                                    expected_venues=exp_venues,
                                    require_ws_only=True,
                                )
                                if ev3 is not None:
                                    if not allow_optw3_rescue:
                                        # 顺向资金费互斥阻断堆叠，并直接拒绝禁止 A1/B 回退抢跑。
                                        if record_diag:
                                            self._record_optw3_diag('optw3_stacking_blocked:ws_sync_3v')
                                        raise orig_err
                                    if record_diag:
                                        self._record_optw3_diag('outlier:ws_sync_clock_skew_only')
                                        self._record_optw3_diag('live_rescued:ws_sync_snapshot_3v')
                                    if not _accept_and_bind('a2_sync_3v', ev3):
                                        raise orig_err
                                    return ev3
                                if valid_3v_mids is not None:
                                    # 无论 allow_optw3_rescue 为何，全覆盖 3 所权威同步快照被严格门禁拒绝后一律直接拒绝，封堵 A1/B 绕过。
                                    if record_diag:
                                        self._record_optw3_diag(f'ws_sync:{sub3}')
                                    raise orig_err
                                if bound_path == 'a2_sync_3v':
                                    raise orig_err
                                if record_diag:
                                    self._record_optw3_diag(f'ws_sync:{sub3}')
                                    if allow_shadow_diag and sub3 == 'ws_sync_3v_rest_only':
                                        # 严格全覆盖 REST-only 独立只读影子统计，绝不放行。
                                        ev3_rest, _, _ = evaluate_ws_synchronized_outlier(
                                            venues, books, mids, sync_ctx['peer_mids'], excess_bps, limits,
                                            now=now, ref_at=sync_ctx['ref_at'],
                                            assembled_at=sync_ctx['assembled_at'],
                                            sync_skew_ms=sync_ctx['skew_ms'],
                                            min_live_peers=1,
                                            leg_ts=sync_ctx.get('leg_ts'),
                                            peer_ts=sync_ctx.get('peer_ts'),
                                            peer_sources=peer_sources,
                                            require_full_coverage=True,
                                            expected_venues=exp_venues,
                                            require_ws_only=False,
                                        )
                                        if ev3_rest is not None:
                                            self._record_optw3_diag('shadow_rescued:ws_sync_snapshot_3v_rest')
                            elif record_diag and allow_shadow_diag and bound_path != 'a2_sync_3v':
                                if mode_3v == 'shadow':
                                    # 显式 shadow 模式严格执行与 live 一致的目录全覆盖证明，消除假阳性。
                                    exp_s = self._optw3_expected_cex_venues(base, instruments, confirmed)
                                    ev3, sub3, _ = evaluate_ws_synchronized_outlier(
                                        venues, books, mids, sync_ctx['peer_mids'], excess_bps, limits,
                                        now=now, ref_at=sync_ctx['ref_at'],
                                        assembled_at=sync_ctx['assembled_at'],
                                        sync_skew_ms=sync_ctx['skew_ms'],
                                        min_live_peers=1,
                                        leg_ts=sync_ctx.get('leg_ts'),
                                        peer_ts=sync_ctx.get('peer_ts'),
                                        peer_sources=peer_sources,
                                        require_full_coverage=True,
                                        expected_venues=exp_s,
                                        require_ws_only=True,
                                    )
                                    if ev3 is not None:
                                        self._record_optw3_diag('shadow_rescued:ws_sync_snapshot_3v')
                                    else:
                                        self._record_optw3_diag(f'ws_sync:{sub3}')
                                else:
                                    # 未启用 3V（默认 off）时保持既有 shadow 诊断语义向后兼容。
                                    ev3, _, _ = evaluate_ws_synchronized_outlier(
                                        venues, books, mids, sync_ctx['peer_mids'], excess_bps, limits,
                                        now=now, ref_at=sync_ctx['ref_at'],
                                        assembled_at=sync_ctx['assembled_at'],
                                        sync_skew_ms=sync_ctx['skew_ms'],
                                        min_live_peers=1,
                                        leg_ts=sync_ctx.get('leg_ts'),
                                        peer_ts=sync_ctx.get('peer_ts'),
                                        peer_sources=peer_sources,
                                    )
                                    if ev3 is not None:
                                        self._record_optw3_diag('shadow_rescued:ws_sync_snapshot_3v')
                        elif bound_path == 'a2_sync_3v':
                            raise orig_err
                        if (sentinel_bundle is None and record_diag and mode_a == 'live' and not a2_authoritative_reject
                                and bound_path != 'a2_sync_3v'
                                and sync_sub in ('ws_sync_unrefreshed_outlier_peer', 'ws_sync_too_few_live_peers')):
                            if sync_sub == 'ws_sync_unrefreshed_outlier_peer':
                                self._record_ws_fifth_leg_priority(base)
                            self._maybe_prefetch_ws_sync_peers(
                                base, venues, mids, sync_ctx['peer_mids'], limits, confirmed,
                            )
                    else:
                        if bound_path == 'a2_sync_3v':
                            raise orig_err
                        if record_diag:
                            self._record_optw3_diag('ws_sync:sync_ctx_none')
                            if sentinel_bundle is None and mode_a == 'live' and _ws_sync_peer_prefetch_mode() == 'live':
                                try:
                                    f0 = self._optw3_leg_ref_factor(instruments[0], base, confirmed)
                                    f1 = self._optw3_leg_ref_factor(instruments[1], base, confirmed)
                                    max_age_l = float(limits.book_age_seconds)
                                    max_skew_l = float(limits.book_skew_ms)
                                    if (f0 == dec(1) and f1 == dec(1)
                                            and math.isfinite(max_age_l) and max_age_l > 0.0
                                            and math.isfinite(max_skew_l) and max_skew_l >= 0.0):
                                        lt0 = self._optw3_book_exch_ts(books[0], now, max_age_l)
                                        lt1 = self._optw3_book_exch_ts(books[1], now, max_age_l)
                                        if (lt0 is not None and lt1 is not None
                                                and abs(lt0 - lt1) * 1000.0 <= max_skew_l):
                                            self._maybe_prefetch_ws_sync_peers(
                                                base, venues, mids, (), limits, confirmed,
                                            )
                                except (TypeError, ValueError, ArithmeticError):
                                    pass
                    # 只读 shadow 5s 静默旁观诊断（仅观测，绝不参与 live 放行；持放行锁时跳过）。
                    if (record_diag and allow_shadow_diag and not a2_authoritative_reject and bound_path != 'a2_sync_3v'
                            and hasattr(getattr(self, 'ws_books', None), 'read_quiet_peer_book')):
                        q_ctx = self._optw3_ws_sync_peer_snapshot(
                            base, instruments, books, mids, limits, now, confirmed,
                            quiet_ws_max_age=_WS_PEER_SHADOW_QUIET_MAX_AGE_S,
                        )
                        if q_ctx is not None:
                            q_ev, _, _ = evaluate_ws_synchronized_outlier(
                                venues, books, mids, q_ctx['peer_mids'], excess_bps, limits,
                                now=now, ref_at=q_ctx['ref_at'],
                                assembled_at=q_ctx['assembled_at'],
                                sync_skew_ms=q_ctx['skew_ms'],
                                min_live_peers=2,
                                leg_ts=q_ctx.get('leg_ts'),
                                peer_ts=q_ctx.get('peer_ts'),
                                max_peer_skew_ms=max(float(limits.book_skew_ms), _WS_PEER_SHADOW_QUIET_MAX_AGE_S * 1000.0),
                            )
                            if q_ev is not None:
                                self._record_optw3_diag('shadow_rescued:ws_sync_quiet_peer_5s')

                if not a2_authoritative_reject and bound_path in (None, 'a1_peer'):
                    if isinstance(_sync_cache, dict) and 'peer_ws_mids' in _sync_cache:
                        peer_ws_mids = _sync_cache['peer_ws_mids']
                    else:
                        peer_ws_mids = self._optw3_ws_peer_mids(
                            base, venues, mids, limits, now, confirmed, books=books,
                            **(dict(sentinel_bundle=sentinel_bundle) if sentinel_bundle is not None else {}),
                        )
                        if isinstance(_sync_cache, dict):
                            _sync_cache['peer_ws_mids'] = peer_ws_mids
                    if peer_ws_mids:
                        updated_mids, refreshed = try_ws_peer_refresh_snapshot(
                            venues, mids, peer_ws_mids, limits.normal_deviation_bps,
                        )
                        if refreshed:
                            refreshed_snap = dict(references, mids={ex: str(v) for ex, v in updated_mids.items()})
                            try:
                                a_ev = limits.outlier(venues, books, refreshed_snap, excess_bps, now)
                            except AdmissionError:
                                a_ev = None
                            if a_ev is not None:
                                if record_diag:
                                    self._record_optw3_diag('outlier:peer_stale_only')
                                    self._record_optw3_diag(f'{mode_a}_rescued:ws_peer_refresh')
                                if mode_a == 'live':
                                    if not _accept_and_bind('a1_peer', a_ev):
                                        raise orig_err
                                    a_ev['optw3_rule'] = 'ws_peer_refresh'
                                    a_ev['optw3_refreshed_peers'] = list(refreshed)
                                    return a_ev
                            elif mode_a == 'live':
                                # A 级 live 已拿到更鲜的实时旁观价却被严格门禁拒绝，后续 B 级绝不可退回已被否定的旧快照。
                                b_mids = updated_mids

            # B 级：5 所旁观多数共识容错（与 F 级严格互斥；持放行锁时跳过纯 shadow SQLite 历史评估）。
            if orig_err.reason == 'not_single_venue_outlier' and (
                    (mode_b == 'live' and bound_path in (None, 'native', 'b_peer'))
                    or (mode_b == 'shadow' and allow_shadow_diag and bound_path in (None, 'native', 'b_peer'))):
                if bound_path == 'b_peer':
                    cached_b_mids = _sync_cache.get('b_mids') if isinstance(_sync_cache, dict) else None
                    if not isinstance(cached_b_mids, dict):
                        raise orig_err
                    b_mids = cached_b_mids
                f0 = self._optw3_leg_ref_factor(instruments[0], base, confirmed)
                f1 = self._optw3_leg_ref_factor(instruments[1], base, confirmed)
                if f0 is not None and f1 is not None:
                    b_ev, b_sub = evaluate_peer_consensus_5v(
                        venues, books, b_mids, excess_bps, limits,
                        ref_at=references['at'],
                        peer_history_fn=self._optw3_peer_history_fn(base, now),
                        leg_ref_factors=(f0, f1),
                    )
                    if record_diag:
                        self._record_optw3_diag(f'peer_consensus:{b_sub}')
                    if b_ev is not None:
                        if not allow_optw3_rescue:
                            if record_diag:
                                self._record_optw3_diag('optw3_stacking_blocked:peer_consensus_5v')
                        elif mode_b == 'shadow':
                            if record_diag:
                                self._record_optw3_diag('shadow_rescued:peer_consensus_5v')
                        elif bound_path in (None, 'native', 'b_peer') and _accept_and_bind('b_peer', b_ev):
                            if isinstance(_sync_cache, dict) and 'b_mids' not in _sync_cache:
                                _sync_cache['b_mids'] = dict(b_mids)
                            if record_diag:
                                self._record_optw3_diag('live_rescued:peer_consensus_5v')
                            return b_ev

            # C 级：3 所主所共识下的单缺失交易腿恢复（与 F 级严格互斥；持放行锁时跳过纯 shadow 诊断）。
            if orig_err.reason == 'too_few_venues' and (
                    mode_c == 'live' or (mode_c == 'shadow' and allow_shadow_diag)):
                proof = self._optw3_missing_leg_proof(base, instruments, mids, now, confirmed)
                if record_diag:
                    if proof is None:
                        self._record_optw3_diag('missing_leg:unproven')
                    elif proof.get('missing_exchange') == 'aster':
                        self._record_optw3_diag('missing_leg:aster_silent')
                    else:
                        self._record_optw3_diag('missing_leg:other_silent')
                c_ev, c_sub = evaluate_missing_leg_3v(
                    venues, books, mids, excess_bps, limits,
                    ref_at=references['at'], missing_leg_proof=proof,
                )
                if record_diag:
                    self._record_optw3_diag(f'missing_leg:{c_sub}')
                if c_ev is not None:
                    if not allow_optw3_rescue:
                        if record_diag:
                            self._record_optw3_diag('optw3_stacking_blocked:missing_leg_3v')
                    elif mode_c == 'shadow':
                        if record_diag:
                            self._record_optw3_diag('shadow_rescued:missing_leg_3v')
                    else:
                        if record_diag:
                            self._record_optw3_diag('live_rescued:missing_leg_3v')
                        return c_ev

            raise orig_err
        band = fx_band
        if band is None:
            try:
                band = self._trading_fx_band(instruments, now)
            except Exception:
                band = None
        dex_quotes = tuple(i.spec.quote for i in instruments)
        dex_keys = tuple(i.market.key for i in instruments)
        dex_err = None
        if bound_variant != 'excluded_ref_pruned':
            try:
                dex_ev = limits.outlier(
                    venues, books, references, excess_bps, now,
                    quotes=dex_quotes, fx_band=band, expected_keys=dex_keys,
                )
                if cache_dict is not None and prune_on and excluded_ex:
                    if bound_path is not None and bound_path != 'native':
                        raise AdmissionError('not_single_venue_outlier')
                    if bound_variant is not None and bound_variant != 'full':
                        raise AdmissionError('not_single_venue_outlier')
                    if bound_outlier is not None and dex_ev.get('outlier_exchange') != bound_outlier:
                        raise AdmissionError('not_single_venue_outlier')
                    cache_dict.setdefault('chosen_path', 'native')
                    cache_dict.setdefault('reference_variant', 'full')
                    cache_dict.setdefault('outlier_exchange', dex_ev.get('outlier_exchange'))
                return dex_ev
            except AdmissionError as err:
                dex_err = err
        else:
            dex_err = AdmissionError('not_single_venue_outlier')

        if dex_err.reason != 'not_single_venue_outlier':
            raise dex_err
        if bound_variant == 'excluded_ref_pruned' or (
                prune_on and excluded_ex and allow_excluded_ref_prune and bound_variant != 'full'):
            try:
                mids_dex, _ = _parse_valid_cex_mids()
            except Exception:
                mids_dex = None
            if mids_dex is not None:
                pruned_cand = _resolve_pruned_candidate(mids_dex, is_dex=True)
                if pruned_cand is not None:
                    clean_mids, dropped = pruned_cand
                    if not allow_optw3_rescue:
                        if record_diag:
                            self._record_optw3_diag('optw3_stacking_blocked:excluded_ref_prune')
                    elif bound_path in (None, 'excluded_ref_prune_native'):
                        clean_refs = dict(references, mids={ex: str(v) for ex, v in clean_mids.items()})
                        try:
                            p_ev = limits.outlier(
                                venues, books, clean_refs, excess_bps, now,
                                quotes=dex_quotes, fx_band=band, expected_keys=dex_keys,
                            )
                        except AdmissionError:
                            p_ev = None
                        if p_ev is not None:
                            if bound_outlier is not None and p_ev.get('outlier_exchange') != bound_outlier:
                                raise dex_err
                            if cache_dict is not None:
                                cache_dict.setdefault('chosen_path', 'excluded_ref_prune_native')
                                cache_dict.setdefault('reference_variant', 'excluded_ref_pruned')
                                cache_dict.setdefault('outlier_exchange', p_ev.get('outlier_exchange'))
                                cache_dict.setdefault('pruned_clean_mids', dict(clean_mids))
                                cache_dict.setdefault('pruned_dropped', dropped)
                            p_ev['optw3_rule'] = 'excluded_ref_prune'
                            p_ev['optw3_subreason'] = 'excluded_ref_pruned_native'
                            p_ev['excluded_ref_pruned'] = list(dropped)
                            if record_diag:
                                self._record_optw3_diag('live_rescued:excluded_ref_prune')
                            return p_ev
        raise dex_err

    def _floor_edge_key(self, legs):
        if self._uses_v2_baseline(legs):
            return self._v2_baseline_key(legs[0].base, legs), False
        a, b = (i.market.exchange for i in legs)
        return pair_key(legs[0].base, a, b), a > b

    def _bus_compiled_hot_bkeys(self):
        """零锁返回 bus 当前已编译边的热基线键集合，供 Store._queue_floor_changes_locked 过滤冷键通知（P0-5）。"""
        bus = getattr(getattr(self, 'ws_books', None), 'bus', None)
        if bus is None:
            return None
        edges_obj = getattr(bus, '_edges', None)
        if edges_obj is None:
            return None
        if not edges_obj:
            return frozenset()
        cache = self._hot_bkeys_cache
        if cache is not None and cache[0] is edges_obj:
            return cache[1]
        hot = set()
        for adj in edges_obj.values():
            for pair, legs, _, _ in adj:
                hot.add(pair)
                hot.add(self._floor_edge_key(legs)[0])
        hot_frozen = frozenset(hot)
        self._hot_bkeys_cache = (edges_obj, hot_frozen)
        return hot_frozen

    def _mark_bus_floors_stale(self, keys):
        bus = getattr(getattr(self, 'ws_books', None), 'bus', None)
        if hasattr(bus, 'enqueue_floor_invalidation'):
            bus.drain_floor_changes = self.store._drain_floor_changes
            bus.floor_source_key = self._floor_edge_key
            bus.enqueue_floor_invalidation(keys)

    def _invalidate_bus_floors(self, keys):
        with self._floor_sync_lock:
            bus = getattr(self.ws_books, 'bus', None)
            if hasattr(bus, 'clear_pair_floors'):
                pairs = None if keys is None else [
                    pair for pair, legs in bus.floor_edges() if self._floor_edge_key(legs)[0] in keys]
                bus.clear_pair_floors(pairs=pairs, now=self.clock())
                if _p4b_enabled():
                    bus.hub.notify('runtime_config')

    def _on_fee_change(self):
        if stage3_perf_fast_path_enabled() and hasattr(self.accounts, 'register_fee_delta_callback'):
            return
        if _safe_f1_mode() == 'live':
            bus = getattr(getattr(self, 'ws_books', None), 'bus', None)
            if hasattr(bus, 'clear_pair_floors'):
                # Publication checks the version under the same bus lock as clear.
                bus.clear_pair_floors(now=self.clock())
                hub = getattr(bus, 'hub', None)
                if hub is not None and hasattr(hub, 'notify'):
                    hub.notify('floor_refresh')

    def _on_fee_delta(self, rate_changed_or_revoked, newly_valid):
        if not stage3_perf_fast_path_enabled():
            return
        bus = getattr(getattr(self, 'ws_books', None), 'bus', None)
        if bus is None or not hasattr(bus, 'floor_edges'):
            return
        edges = bus.floor_edges()
        if not edges:
            return
        now = self.clock()
        affected_rate_pairs = None
        if rate_changed_or_revoked:
            affected_rate_pairs = [
                pair for pair, _ in edges
                if pair[0] in rate_changed_or_revoked or pair[1] in rate_changed_or_revoked
            ]
        newly_valid_pairs = None
        if newly_valid:
            newly_valid_pairs = [
                pair for pair, _ in edges
                if pair[0] in newly_valid or pair[1] in newly_valid
            ]
        should_notify = False
        if affected_rate_pairs:
            if _safe_f1_mode() == 'live' and hasattr(bus, 'clear_pair_floors'):
                bus.clear_pair_floors(pairs=affected_rate_pairs, now=now)
                should_notify = True
            if hasattr(bus, 'clear_suppressions'):
                bus.clear_suppressions(pairs=affected_rate_pairs, now=now)
        if newly_valid_pairs:
            if hasattr(bus, 'clear_suppressions'):
                bus.clear_suppressions(
                    pairs=newly_valid_pairs,
                    reasons=frozenset(('actual_fee_missing_or_stale',)),
                    now=now,
                )
            if _safe_f1_mode() == 'live':
                should_notify = True
        if should_notify:
            hub = getattr(bus, 'hub', None)
            if hub is not None and hasattr(hub, 'notify'):
                hub.notify('floor_refresh')

    def refresh_pair_floors(self):
        return self.sync_bus_floors()

    def sync_bus_floors(self, *, slide_budget_seconds=None, should_yield=None):
        bus = getattr(getattr(self, 'ws_books', None), 'bus', None)
        if not hasattr(bus, 'floor_edges'):
            return False
        self._ensure_bus_suppression_hooks(bus)
        s3_fast = stage3_perf_fast_path_enabled()
        s3c_fast = stage3c_perf_fast_path_enabled()
        s3d_fast = stage3d_perf_fast_path_enabled()
        now = self.clock()
        more_slides = False
        if not s3_fast:
            self._floor_delta_ctx = None
            deadline = time.monotonic() + slide_budget_seconds if slide_budget_seconds is not None else None
            if _p4b_enabled() and hasattr(self.baseline, 'slide_cached_for_floors'):
                raw_edges = bus.floor_edges()
                if raw_edges:
                    more_slides = self._prepare_bus_floor_cache(
                        raw_edges, now, deadline=deadline, should_yield=should_yield)
            with self._floor_sync_lock:
                self._sync_bus_floors(bus=bus, now=now)
            return more_slides

        transient_out = {}
        transient_cache = getattr(self, '_transient_floor_cache', None)
        if transient_cache is None:
            transient_cache = {}
            self._transient_floor_cache = transient_cache
        round_fn = getattr(self.baseline, '_inflight_round_at', None)
        with self._floor_sync_lock:
            round_at = round_fn() if (_p4b_enabled() and callable(round_fn)) else None
            inflight_now = round_at is not None and now >= round_at
            if not inflight_now:
                transient_cache.clear()
                existing_transient = None
            else:
                existing_transient = dict(transient_cache)

        p4b_on = _p4b_enabled()
        cache_obj = getattr(self.baseline, '_cache', None)
        delta_capable = (
            s3c_fast and p4b_on
            and isinstance(bus, CandidateBus)
            and method_unhooked(bus, 'set_pair_floors', _ORIG_BUS_SET_PAIR_FLOORS)
            and isinstance(cache_obj, WindowCache)
            and method_unhooked(cache_obj, 'get', _ORIG_WINDOW_CACHE_GET)
            and hasattr(cache_obj, 'peek_meta')
            and hasattr(bus, 'floor_delta_probe')
            and hasattr(bus, 'patch_pair_floors')
            and hasattr(bus, 'floor_edges_with_ref')
        )
        if not delta_capable:
            self._floor_delta_ctx = None

        dctx = getattr(self, '_floor_delta_ctx', None) if (delta_capable and (s3d_fast or not inflight_now)) else None
        if dctx is not None:
            try:
                global_dirty, stale_keys, dirty_pairs, edges_obj, fx_ver, _ = bus.floor_delta_probe(
                    now, time.monotonic(), horizon=2.5, expected_pairs=dctx['published_pairs']
                )
                cfg = self.settings.read()
                disable_now = bool(cfg.get('fallback') or self.baseline._is_window_truncated(now - WINDOW_SECONDS))
                f1_mode = _safe_f1_mode()
                ctx = arithmetic_context()
                fee_global_ver = getattr(self.accounts, 'fee_version', None) if f1_mode == 'live' else None
                g_clear = self.store._floor_state.global_clear_epoch
                unacc = self.store.unaccounted_changes() if hasattr(self.store, 'unaccounted_changes') else 0
                global_sig = (
                    bus, edges_obj, cfg.get('values'), self._bus_fx_alignment,
                    f1_mode, ctx, bus.enter, bus.exit, fee_global_ver, g_clear, fx_ver, unacc,
                    s3d_fast, getattr(self.opening_limits, 'baseline_bps', None),
                )
                if not global_dirty and not disable_now and not dctx['disabled'] and dctx['global_sig'] == global_sig:
                    edges_by_bkey = dctx['edges_by_bkey']
                    bkey_epochs = dctx['bkey_epochs']
                    bkey_meta_sig = dctx['bkey_meta_sig']
                    transient_bkeys = dctx['transient_bkeys']
                    bkey_by_pair = dctx['bkey_by_pair']
                    bkey_need_rev = dctx.get('bkey_need_rev')
                    store_ref = self.store
                    dirty_bkeys = set()
                    for bk in edges_by_bkey:
                        cur_ep = store_ref.baseline_floor_key_epoch(bk)
                        meta = cache_obj.peek_meta(bk)
                        cur_msig = (True, meta.token, meta.revision) if meta is not None else (False, None, None)
                        left_exp = False
                        if meta is not None:
                            f_at = meta.stats.get('first_at')
                            if isinstance(f_at, (int, float)) and math.isfinite(f_at) and f_at + WINDOW_SECONDS <= now:
                                left_exp = True
                        if s3d_fast and inflight_now:
                            # 阶段 3D.1：采样在途期间复用仍有效的 existing_transient，避免全量回退与重复临时滑窗。
                            transient_ok = False
                            if existing_transient is not None and meta is not None:
                                tr = existing_transient.get(bk)
                                if (tr is not None and tr.revision == meta.revision and tr.context == ctx
                                        and tr.token is meta.token and tr.since <= now - WINDOW_SECONDS):
                                    tr_first = tr.stats.get('first_at')
                                    need_rev_bk = bkey_need_rev.get(bk, True) if bkey_need_rev is not None else True
                                    if (isinstance(tr_first, (int, float)) and math.isfinite(tr_first)
                                            and tr_first + WINDOW_SECONDS > now
                                            and not (need_rev_bk and tr.reversed_stats is None and tr.stats.get('count'))):
                                        transient_ok = True
                            if (cur_ep != bkey_epochs.get(bk) or cur_msig != bkey_meta_sig.get(bk)
                                    or bk in stale_keys
                                    or (left_exp and not (bk in transient_bkeys and transient_ok))
                                    or (bk in transient_bkeys and not transient_ok)):
                                dirty_bkeys.add(bk)
                        else:
                            if (cur_ep != bkey_epochs.get(bk) or cur_msig != bkey_meta_sig.get(bk)
                                    or bk in stale_keys or bk in transient_bkeys or left_exp):
                                dirty_bkeys.add(bk)
                    for pair in dirty_pairs:
                        bk = bkey_by_pair.get(pair)
                        if bk is not None:
                            dirty_bkeys.add(bk)
                    if not dirty_bkeys and not stale_keys and not dirty_pairs:
                        if not inflight_now:
                            self._last_floor_sync_meta = (True, bool(edges_by_bkey), False)
                            return False
                        if s3d_fast:
                            round_at_chk = round_fn() if callable(round_fn) else None
                            if round_at_chk is not None and self.clock() >= round_at_chk:
                                self._last_floor_sync_meta = (True, bool(edges_by_bkey), False)
                                return False
                    delta_raw_edges = [
                        (pair, legs) for bk in dirty_bkeys for pair, legs in edges_by_bkey[bk]
                    ]
                    if delta_raw_edges and len(delta_raw_edges) <= max(16, dctx['all_pairs_count'] // 3):
                        if hasattr(self.baseline, 'slide_cached_for_floors'):
                            more_slides = self._prepare_bus_floor_cache(
                                delta_raw_edges, now, budget_seconds=slide_budget_seconds,
                                should_yield=should_yield, transient_out=transient_out,
                                existing_transient=existing_transient,
                            )
                        with self._floor_sync_lock:
                            round_at2 = round_fn() if callable(round_fn) else None
                            still_inflight = round_at2 is not None and self.clock() >= round_at2
                            transition_transient = (
                                s3d_fast and inflight_now and not still_inflight and bool(existing_transient)
                            )
                            if not still_inflight:
                                transient_cache.clear()
                                if transition_transient or (s3d_fast and (transient_bkeys - dirty_bkeys)):
                                    more_slides = True
                            elif transient_out:
                                transient_cache.update(transient_out)
                            mono_now = time.monotonic()
                            last_pub = getattr(self, '_last_floor_publish_mono', 0.0)
                            publish_now = (not more_slides) or (mono_now - last_pub >= 0.05)
                            if publish_now:
                                transient_snap = (
                                    dict(transient_cache) if transient_cache
                                    else (dict(existing_transient) if transition_transient else None)
                                )
                                committed, delta_floors, pre_ep, pre_meta = self._sync_bus_floors_delta(
                                    bus=bus, now=now, delta_raw_edges=delta_raw_edges,
                                    dirty_bkeys=dirty_bkeys,
                                    expected_values=cfg.get('values'),
                                    expected_fee_ver=fee_global_ver,
                                    expected_f1_mode=f1_mode,
                                    has_any_edges=bool(edges_by_bkey),
                                    transient_stats=transient_snap,
                                )
                                if committed:
                                    pub_pairs = dctx['published_pairs']
                                    for bk in dirty_bkeys:
                                        bkey_epochs[bk] = pre_ep[bk]
                                        bkey_meta_sig[bk] = pre_meta[bk]
                                        if transient_snap is not None and bk in transient_snap:
                                            transient_bkeys.add(bk)
                                        else:
                                            transient_bkeys.discard(bk)
                                        for pair, _ in edges_by_bkey[bk]:
                                            if pair in delta_floors:
                                                pub_pairs.add(pair)
                                            else:
                                                pub_pairs.discard(pair)
                                    self._last_floor_publish_mono = time.monotonic()
                                    return more_slides
                                # 差量期间全局配置/费率并发变更，立即失效上下文并退回全量同步。
                                self._floor_delta_ctx = None
                            else:
                                return more_slides
            except Exception:
                self._floor_delta_ctx = None

        if p4b_on and hasattr(self.baseline, 'slide_cached_for_floors'):
            raw_edges = bus.floor_edges()
            if raw_edges:
                more_slides = self._prepare_bus_floor_cache(
                    raw_edges, now, budget_seconds=slide_budget_seconds,
                    should_yield=should_yield, transient_out=transient_out,
                    existing_transient=existing_transient)
        with self._floor_sync_lock:
            round_at2 = round_fn() if (p4b_on and callable(round_fn)) else None
            still_inflight = round_at2 is not None and self.clock() >= round_at2
            transition_transient = (
                s3d_fast and inflight_now and not still_inflight and bool(existing_transient)
            )
            if not still_inflight:
                transient_cache.clear()
                if transition_transient:
                    more_slides = True
            elif transient_out:
                transient_cache.update(transient_out)
            mono_now = time.monotonic()
            last_pub = getattr(self, '_last_floor_publish_mono', 0.0)
            publish_now = (not more_slides) or (mono_now - last_pub >= 0.05)
            if publish_now:
                transient_snap = (
                    dict(transient_cache) if transient_cache
                    else (dict(existing_transient) if transition_transient else None)
                )
                self._sync_bus_floors(bus=bus, now=now, transient_stats=transient_snap,
                                      record_delta_ctx=delta_capable)
                self._last_floor_publish_mono = time.monotonic()
        return more_slides

    def _sync_bus_floors_delta(self, *, bus, now, delta_raw_edges, dirty_bkeys, expected_values,
                               expected_fee_ver, expected_f1_mode, has_any_edges, transient_stats=None):
        """阶段 3C WP-8A 差量地板快照与 patch_pair_floors 提交：在计算 _floor_snapshot 的同一 store.lock 内预采样版本防 TOCTOU。"""
        key_fee_vers_box = []
        cache_obj = self.baseline._cache
        with self.store._floor_delivery(), self.store.lock:
            floor_epoch = self.store._floor_state.epoch
            config = self.settings.read()
            disable = config.get('fallback') or self.baseline._is_window_truncated(now - WINDOW_SECONDS)
            if disable or config.get('values') != expected_values:
                return False, {}, {}, {}
            cur_f1 = _safe_f1_mode()
            if cur_f1 != expected_f1_mode:
                return False, {}, {}, {}
            if cur_f1 == 'live' and getattr(self.accounts, 'fee_version', None) != expected_fee_ver:
                return False, {}, {}, {}
            pre_bkey_epochs = {bk: self.store.baseline_floor_key_epoch(bk) for bk in dirty_bkeys}
            pre_bkey_meta = {}
            for bk in dirty_bkeys:
                meta = cache_obj.peek_meta(bk)
                pre_bkey_meta[bk] = (True, meta.token, meta.revision) if meta is not None else (False, None, None)
            floors, fx_ver, fee_ver = self._floor_snapshot(
                bus, now, config, delta_raw_edges,
                transient_stats=transient_stats,
                out_key_fee_vers=key_fee_vers_box,
            )
        key_fee_vers = key_fee_vers_box[0] if key_fee_vers_box else None
        if key_fee_vers is not None:
            current_fn = lambda: (
                self.store._floor_state.epoch == floor_epoch
                and self.accounts.fee_rate_versions(key_fee_vers) == key_fee_vers
            )
        else:
            current_fn = lambda: (
                self.store._floor_state.epoch == floor_epoch
                and (fee_ver is None or getattr(self.accounts, 'fee_version', None) == fee_ver)
            )
        dirty_pairs = {pair for pair, _ in delta_raw_edges}
        res = bus.patch_pair_floors(floors, pairs=dirty_pairs, now=now, fx_version=fx_ver, current=current_fn)
        committed = (res is not False)
        self._last_floor_sync_meta = (committed, has_any_edges, False)
        return committed, floors, pre_bkey_epochs, pre_bkey_meta

    def _sync_bus_floors(self, *, bus=None, now=None, transient_stats=None, record_delta_ctx=False):
        bus = bus if bus is not None else getattr(getattr(self, 'ws_books', None), 'bus', None)
        if not hasattr(bus, 'floor_edges'):
            return True
        now = self.clock() if now is None else now
        if not _p4b_enabled():
            self._floor_delta_ctx = None
            if bus._pair_floors:
                bus.clear_pair_floors(now=now)
            self._last_floor_sync_meta = (True, False, True)
            return True
        s3_fast = stage3_perf_fast_path_enabled()
        if record_delta_ctx and hasattr(bus, 'floor_edges_with_ref'):
            edges_obj, raw_edges = bus.floor_edges_with_ref()
        else:
            edges_obj, raw_edges = None, bus.floor_edges()
        edges_by_bkey = None
        bkey_by_pair = None
        bkey_need_rev = None
        if record_delta_ctx and edges_obj is not None:
            edges_by_bkey = {}
            bkey_by_pair = {}
            bkey_need_rev = {}
            for pair, legs in raw_edges:
                bk, rev_flag = self._floor_edge_key(legs)
                edges_by_bkey.setdefault(bk, []).append((pair, legs))
                bkey_by_pair[pair] = bk
                if rev_flag:
                    bkey_need_rev[bk] = True
                elif bk not in bkey_need_rev:
                    bkey_need_rev[bk] = False
        key_fee_vers_box = []
        pre_bkey_epochs = None
        pre_bkey_meta = None
        pre_f1_mode = None
        pre_fee_global_ver = None
        pre_unacc = 0
        pre_bus_fx_ver = None
        with self.store._floor_delivery(), self.store.lock:
            floor_epoch = self.store._floor_state.epoch
            g_clear = self.store._floor_state.global_clear_epoch
            config = self.settings.read()
            disable = config.get('fallback') or self.baseline._is_window_truncated(now - WINDOW_SECONDS)
            if disable:
                floors, fx_ver, fee_ver = {}, None, None
            else:
                if edges_by_bkey is not None:
                    cache_obj = self.baseline._cache
                    pre_bkey_epochs = {bk: self.store.baseline_floor_key_epoch(bk) for bk in edges_by_bkey}
                    pre_bkey_meta = {}
                    for bk in edges_by_bkey:
                        meta = cache_obj.peek_meta(bk)
                        pre_bkey_meta[bk] = (
                            (True, meta.token, meta.revision) if meta is not None else (False, None, None)
                        )
                    pre_f1_mode = _safe_f1_mode()
                    pre_fee_global_ver = getattr(self.accounts, 'fee_version', None) if pre_f1_mode == 'live' else None
                    pre_unacc = self.store.unaccounted_changes() if hasattr(self.store, 'unaccounted_changes') else 0
                    pre_bus_fx_ver = getattr(bus, '_fx_version', None)
                floors, fx_ver, fee_ver = self._floor_snapshot(
                    bus, now, config, raw_edges,
                    transient_stats=transient_stats if s3_fast else None,
                    out_key_fee_vers=key_fee_vers_box if s3_fast else None,
                )
        key_fee_vers = key_fee_vers_box[0] if key_fee_vers_box else None
        if s3_fast and key_fee_vers is not None:
            current_fn = lambda: (
                self.store._floor_state.epoch == floor_epoch
                and self.accounts.fee_rate_versions(key_fee_vers) == key_fee_vers
            )
        else:
            current_fn = lambda: (
                self.store._floor_state.epoch == floor_epoch
                and (fee_ver is None or getattr(self.accounts, 'fee_version', None) == fee_ver)
            )
        res = bus.set_pair_floors(floors, now=now, fx_version=fx_ver, current=current_fn)
        committed = (res is not False)
        self._last_floor_sync_meta = (committed, bool(raw_edges), bool(disable))
        if (record_delta_ctx and committed and not disable and edges_obj is not None
                and edges_by_bkey is not None and pre_bkey_epochs is not None):
            snap_fx_ver = fx_ver if fx_ver is not None else pre_bus_fx_ver
            self._floor_delta_ctx = dict(
                global_sig=(
                    bus, edges_obj, deepcopy(config.get('values')), self._bus_fx_alignment,
                    pre_f1_mode, arithmetic_context(), bus.enter, bus.exit,
                    pre_fee_global_ver, g_clear, snap_fx_ver, pre_unacc,
                    stage3d_perf_fast_path_enabled(), getattr(self.opening_limits, 'baseline_bps', None),
                ),
                edges_by_bkey=edges_by_bkey,
                bkey_by_pair=bkey_by_pair,
                bkey_need_rev=bkey_need_rev,
                all_pairs_count=len(raw_edges),
                bkey_epochs=pre_bkey_epochs,
                bkey_meta_sig=pre_bkey_meta,
                published_pairs=set(floors),
                transient_bkeys=(set(transient_stats) & edges_by_bkey.keys()) if transient_stats else set(),
                disabled=False,
            )
        elif not committed or disable or not record_delta_ctx:
            self._floor_delta_ctx = None
        return committed

    def _prepare_bus_floor_cache(self, raw_edges, now, *, deadline=None, budget_seconds=None,
                                 should_yield=None, transient_out=None, existing_transient=None):
        s3_fast = stage3_perf_fast_path_enabled()
        if not s3_fast:
            if ((should_yield is not None and should_yield())
                    or (deadline is not None and time.monotonic() >= deadline)):
                return True
            ctx = arithmetic_context()
            need = {}
            for _, legs in raw_edges:
                key, reverse = self._floor_edge_key(legs)
                entry = self.baseline._cache.get(key)
                if (entry is None or not getattr(entry, 'stamps_bytes', None)
                        or not getattr(entry, 'no_future', False) or entry.context != ctx):
                    continue
                first = entry.stats.get('first_at')
                left_expired = (isinstance(first, (int, float)) and math.isfinite(first)
                                and first + WINDOW_SECONDS <= now)
                missing_rev = bool(reverse and entry.reversed_stats is None and entry.stats.get('count'))
                if left_expired or missing_rev:
                    need[key] = need.get(key, False) or reverse
            if need:
                _, more = self.baseline.slide_cached_for_floors(
                    need, now, deadline=deadline, should_yield=should_yield)
                return bool(more)
            return False

        if should_yield is not None and should_yield():
            return True
        ctx = arithmetic_context()
        # 先按 baseline_key 去重（408 边 -> ~204 键），并用零解压 peek_meta 检查，耗时 <0.2ms。
        key_rev_map = {}
        for _, legs in raw_edges:
            key, reverse = self._floor_edge_key(legs)
            if reverse:
                key_rev_map[key] = True
            elif key not in key_rev_map:
                key_rev_map[key] = False
        cache = self.baseline._cache
        use_peek = (
            isinstance(cache, WindowCache)
            and method_unhooked(cache, 'get', _ORIG_WINDOW_CACHE_GET)
            and hasattr(cache, 'peek_meta')
        )
        need = {}
        for key, reverse in key_rev_map.items():
            meta = cache.peek_meta(key) if use_peek else cache.get(key)
            if meta is None:
                continue
            has_stamps = meta.has_stamps if use_peek else bool(getattr(meta, 'stamps_bytes', None))
            if not has_stamps or not getattr(meta, 'no_future', False) or meta.context != ctx:
                continue
            first = meta.stats.get('first_at')
            left_expired = (isinstance(first, (int, float)) and math.isfinite(first)
                            and first + WINDOW_SECONDS <= now)
            missing_rev = bool(reverse and meta.reversed_stats is None and meta.stats.get('count'))
            if left_expired or missing_rev:
                if existing_transient is not None:
                    tr = existing_transient.get(key)
                    if (tr is not None and tr.revision == meta.revision and tr.context == ctx
                            and tr.token is meta.token and tr.since <= now - WINDOW_SECONDS):
                        tr_first = tr.stats.get('first_at')
                        if (isinstance(tr_first, (int, float)) and math.isfinite(tr_first)
                                and tr_first + WINDOW_SECONDS > now
                                and not (reverse and tr.reversed_stats is None and tr.stats.get('count'))):
                            continue
                need[key] = reverse
        if need:
            _, more = self.baseline.slide_cached_for_floors(
                need, now, budget_seconds=budget_seconds, deadline=deadline,
                should_yield=should_yield, transient_out=transient_out)
            return bool(more)
        return False

    def _floor_snapshot(self, bus, now, config, raw_edges, *, transient_stats=None, out_key_fee_vers=None):
        s3_fast = stage3_perf_fast_path_enabled()
        values = config['values']
        snapshots = fee_ver = None
        edges = {}
        ws_keys = set()
        for pair, legs in raw_edges:
            key, reverse = self._floor_edge_key(legs)
            edges[pair] = (legs, key, reverse)
            ws_keys.add(pair[0])
            ws_keys.add(pair[1])
        if _safe_f1_mode() == 'live':
            use_key_vers = (
                s3_fast and out_key_fee_vers is not None
                and isinstance(self.accounts, Accounts)
                and method_unhooked(self.accounts, 'fee_snapshot_bundle', _ORIG_ACCOUNTS_FEE_SNAPSHOT_BUNDLE)
                and hasattr(self.accounts, 'fee_snapshot_bundle_with_vers')
            )
            if use_key_vers:
                try:
                    taker, maker_rates, version, key_vers = self.accounts.fee_snapshot_bundle_with_vers(ws_keys)
                    if version is not None:
                        snapshots, fee_ver = (taker, maker_rates), version
                        out_key_fee_vers.append(key_vers)
                except Exception:
                    pass
            else:
                bundle = getattr(self.accounts, 'fee_snapshot_bundle', None)
                if callable(bundle):
                    try:
                        taker, maker_rates, version = bundle()
                        if version is not None and hasattr(self.accounts, 'fee_version'):
                            snapshots, fee_ver = (taker, maker_rates), version
                    except Exception:
                        pass  # Missing fee evidence leaves F0 intact.
        keys = {key for _, key, _ in edges.values()}
        cache = self.baseline._cache
        use_peek = (
            s3_fast and isinstance(cache, WindowCache)
            and method_unhooked(cache, 'get', _ORIG_WINDOW_CACHE_GET)
            and hasattr(cache, 'peek_meta')
        )
        entries = {key: (cache.peek_meta(key) if use_peek else cache.get(key)) for key in keys}
        query_keys = [
            key for key in keys
            if entries[key] is not None or (transient_stats is not None and key in transient_stats)
        ]
        revisions = self.store.baseline_revisions(query_keys)
        states = self.store.baseline_states_for_planner(query_keys)
        aligned = self._bus_fx_alignment
        fx_ver = aligned[1] if aligned and aligned[0] is bus and aligned[2] is self.account_cache.value else None
        ctx = arithmetic_context()
        s3d_fast = stage3d_perf_fast_path_enabled()
        can_10m = False
        baseline_bps_lim = None
        if (s3d_fast and isinstance(cache, WindowCache)
                and method_unhooked(cache, 'get', _ORIG_WINDOW_CACHE_GET)
                and hasattr(cache, 'hot_short_window')
                and method_unhooked(self.baseline, 'short_window_assessment', _ORIG_BASELINE_SHORT_WINDOW_ASSESSMENT)
                and isinstance(self.opening_limits, OpeningLimits)
                and method_unhooked(self.opening_limits, 'restricted', _ORIG_OPENING_LIMITS_RESTRICTED)
                and not self.baseline._is_window_truncated(now - 600.0)):
            try:
                baseline_bps_lim = self.opening_limits.restricted(values).baseline_bps
                can_10m = True
            except Exception:
                can_10m = False
        floors = {}
        for pair, (legs, key, reverse) in edges.items():
            rev = revisions.get(key)
            entry = entries[key]
            used_transient = False
            # 优先使用已通过校验的常驻缓存元数据；若因在途 exec-baseline 左端过期或缺反向统计，回落合并 transient_stats。
            def _entry_usable(cand):
                if (not cand or not _baseline_revision_clean(rev, cand)
                        or cand.context != ctx or cand.since > now - WINDOW_SECONDS
                        or (not cand.no_future and now > cand.until)
                        or (reverse and not cand.reversed_stats)):
                    return False
                try:
                    f_at = float(cand.stats['first_at'])
                    return math.isfinite(f_at) and f_at + WINDOW_SECONDS > now
                except (TypeError, KeyError, ValueError):
                    return False

            if not _entry_usable(entry):
                tr = transient_stats.get(key) if transient_stats is not None else None
                if tr is not None and _entry_usable(tr):
                    entry = tr
                    used_transient = True
                else:
                    continue
            stats = entry.stats
            state = states.get(key) or {}
            if (stats.get('ready', state.get('ready')) is not True
                    or stats.get('blocked', state.get('blocked')) is not False):
                continue
            try:
                first = float(stats['first_at'])
                valid = min(first + WINDOW_SECONDS, now + 15.)
                if not entry.no_future:
                    valid = min(valid, entry.until)
                bps = dec((entry.reversed_stats if reverse else stats)['baseline_bps'])
                if (not math.isfinite(first) or not bps.is_finite() or valid <= now
                        or not first <= stats['latest_at'] <= now):
                    continue
                bq, sq = (i.spec.quote for i in legs)
                if bq != sq and fx_ver is None:
                    continue
                level, fee_expiry = _floor_level(legs, values, now, bps, snapshots)
                if fee_expiry is not None:
                    valid = min(valid, fee_expiry)
                    if valid <= now:
                        continue
                base_enter = max(bus.enter, level)
                if not s3d_fast:
                    floors[pair] = (base_enter, valid, bq != sq, fx_ver if bq != sq else None)
                    continue
                eff_bps = bps
                hard_blocked = False
                p_lo = p_hi = None
                if (can_10m and not used_transient and not getattr(entry, 'compressed', False)
                        and entry.no_future and entry.since <= now - 600.0 and entry.until <= now):
                    if hasattr(cache, 'hot_short_window_bounded'):
                        short_info = cache.hot_short_window_bounded(
                            key, reverse, now, context=ctx, extend_horizon=valid,
                            expected_token=getattr(entry, 'token', None),
                        )
                    else:
                        raw_short = cache.hot_short_window(
                            key, reverse, now, context=ctx, expected_token=getattr(entry, 'token', None),
                        )
                        short_info = (raw_short[0], raw_short[0], raw_short[1], raw_short[2], raw_short[3]) if raw_short is not None else None
                    if short_info is not None:
                        b10m_lo, b10m_hi, v_16, valid_10m, s_rev = short_info
                        # 阶段 3D.1：临期余量不足 4s 且会截短 6h 有效地板时 fail-open 跳过 10m，杜绝批量临期过期打穿跳帧；
                        # 且仅当 10m 真正收紧了地板（hard_blocked / eff_bps 抬升 / 持续区间）时才约束 valid。
                        if s_rev == entry.revision and valid_10m > now and not (valid_10m < valid and valid_10m - now < 4.0):
                            eff_lo = max(bps, b10m_lo)
                            eff_hi = max(bps, b10m_hi)
                            used_10m = False
                            if abs(eff_lo) > baseline_bps_lim and abs(eff_hi) > baseline_bps_lim:
                                hard_blocked = True
                                used_10m = True
                            else:
                                if eff_lo > bps:
                                    eff_bps = eff_lo
                                    used_10m = True
                                if bq == sq:
                                    b0_ref = max(dec(0), bps)
                                    if v_16 > b0_ref:
                                        raw_lo = float(b0_ref / dec(10000)) + 1e-7
                                        raw_hi = float((dec(2) * v_16 - b0_ref) / dec(10000)) - 1e-7
                                        if math.isfinite(raw_lo) and math.isfinite(raw_hi):
                                            lo_safe = _nextafter_4ulp_up(raw_lo)
                                            hi_safe = _nextafter_4ulp_down(raw_hi)
                                            if lo_safe < hi_safe:
                                                p_lo, p_hi = lo_safe, hi_safe
                                                used_10m = True
                            if used_10m:
                                valid = min(valid, valid_10m)
                split = None if hard_blocked else _floor_levels_split(legs, values, now, eff_bps, snapshots)
                if split is not None and split[3] is not None:
                    valid = min(valid, split[3])
                if valid <= now:
                    continue
                if hard_blocked:
                    ext = _FloorExt(base_enter, base_enter, base_enter, True, None, None)
                elif split is not None:
                    e0 = max(base_enter, split[0])
                    e1 = max(base_enter, split[1])
                    e2 = max(base_enter, split[2])
                    ext = (_FloorExt(e0, e1, e2, False, p_lo, p_hi)
                           if (p_lo is not None or e0 > base_enter or e1 > base_enter or e2 > base_enter)
                           else None)
                elif p_lo is not None:
                    ext = _FloorExt(base_enter, base_enter, base_enter, False, p_lo, p_hi)
                else:
                    ext = None
                if ext is not None:
                    floors[pair] = (base_enter, valid, bq != sq, fx_ver if bq != sq else None, ext)
                else:
                    floors[pair] = (base_enter, valid, bq != sq, fx_ver if bq != sq else None)
            except (TypeError, KeyError, ValueError, ArithmeticError):
                continue
        return floors, fx_ver, fee_ver

    def sync_bus_fx(self, bus=None, now=None, *, snapshot=None, notify=True):
        target = bus if bus is not None else getattr(getattr(self, 'ws_books', None), 'bus', None)
        if target is None:
            return
        if _p4b_enabled():
            with self.store.lock:
                prev_align = self._bus_fx_alignment
                self._sync_committed_fx(target, now)
                changed = self._bus_fx_alignment != prev_align
            # 若调用方外层仍持有 store.lock（如 refresh_accounts 的 _lifecycle_lock，发布后已有 on_account_publish 合并唤醒），
            # 严禁持锁调用 hub.notify；仅在外层彻底解锁后的独立 FX 更新路径通知 floor_refresh。
            is_owned = getattr(getattr(self.store, '_lock', None), '_is_owned', None)
            if notify and changed and not (callable(is_owned) and is_owned()):
                hub = getattr(target, 'hub', None)
                if hub is not None and hasattr(hub, 'notify'):
                    hub.notify('floor_refresh')
            return
        snap = snapshot
        if snap is None:
            snap = self.account_cache.value if self.account_cache.value is not None else self.snapshot
        self._publish_bus_fx(target, now, snap)

    def _sync_committed_fx(self, target, now):
        committed = False
        has_error = False
        snap = None
        if not self.store.closed and not self.store.db.in_transaction:
            try:
                if self.account_cache.store is not self.store:
                    raise ValueError('account_snapshot_unavailable')
                if self.store.meta('account_snapshot_error') is not None:
                    has_error = True
                    raise ValueError('account_snapshot_unavailable')
                snap = self.account_cache.read_readonly()
                committed = True
            except ValueError:
                snap = None
        if (not committed and not has_error and self.account_cache.value is None
                and self.account_cache.version == 0 and self.snapshot is not None):
            snap = self.snapshot
        version = self._publish_bus_fx(target, now, snap)
        self._bus_fx_alignment = (target, version, self.account_cache.value) if (committed and version is not None) else None

    def _publish_bus_fx(self, target, now, snap):
        raw_usdc = ((snap or {}).get('external_fx') or {}).get('USDC') if isinstance(snap, dict) else None
        if raw_usdc:
            try:
                at = self.clock() if now is None else now
                band = trading_fx_band('USDC', raw_usdc, at) if isinstance(raw_usdc, list) else require_trading_fx(raw_usdc, at, coin='USDC')
                return target.set_fx_bounds('USDC', band['bid_min'], band['ask_max'], band['expires_at'])
            except Exception:
                pass
        target.clear_fx_bounds('USDC')

    def _top_pricing(self, instruments, books, baseline, values, limits, now, *, fx_band=None):
        # 开仓通道已将两腿归一到共同单位。最优档给出任意可成交数量的毛价差上界。
        min_ask, max_bid = _taker_top_prices(books)
        gross = entry_gross_bps(
            instruments[0].spec.quote, instruments[1].spec.quote,
            min_ask, max_bid, fx_band=fx_band, now=now,
        )
        v2_key = self._v2_baseline_key(instruments[0].base, instruments) if self._uses_v2_baseline(instruments) else None
        assessment = self.baseline.short_window_assessment(
            instruments[0].base, *(i.market.exchange for i in instruments), gross, now,
            baseline_6h_bps=baseline['baseline_bps'], key=v2_key)
        if assessment['persistent']:
            raise AdmissionError('structural_spread')
        effective = dec(assessment['effective_baseline_bps'])
        if abs(effective) > limits.baseline_bps:
            raise AdmissionError('baseline_not_flat')
        return effective, gross - effective, (min_ask, max_bid)

    def _prefetch_review_books(self, instruments, fees, baseline, values, limits):
        timings = []
        started = self.clock()
        books = self.fetch_opening_books(instruments, timings=timings)
        attempt = (books, timings, started, self.clock())
        try:
            limits.books(books, self.clock())
        except AdmissionError as error:
            if error.reason in ('book_stale', 'book_skew'):
                return attempt
            raise
        check_mapping_ratio([i.common() for i in instruments], books)
        self.universe.check_identity_prices(instruments, books)
        now = self.clock()
        fx_band = self._trading_fx_band(instruments, now)
        fx_buf = entry_fx_buffer_bps(
            instruments[0].spec.quote, instruments[1].spec.quote,
            values.get('fx_drift_buffer_bps', DEFAULT_FX_DRIFT_BUFFER_BPS),
        )
        effective, top_excess, _ = self._top_pricing(instruments, books, baseline, values, limits, now, fx_band=fx_band)
        # 给逐档成交均价的 Decimal 舍入预留余量。
        top_excess += dec('1e-9')
        fee_bps = 2 * sum(map(dec, fees)) * 10000
        if values.get('maker_enabled') == 1:
            rates = self.maker_fees_for(instruments)
            for leg, inst in enumerate(instruments):
                if inst.market.key in rates:
                    cost = sum(map(dec, fees)) + dec(fees[1-leg]) + max(dec(0), dec(rates[inst.market.key]))
                    fee_bps = min(fee_bps, cost * 10000)
                    sides = [book.asks if leg else book.bids for book in books]
                    top_excess = max(
                        top_excess,
                        entry_gross_bps(instruments[0].spec.quote, instruments[1].spec.quote,
                                        sides[0][0][0], sides[1][0][0], fx_band=fx_band, now=now) - effective + dec('1e-9'),
                    )
        frac = dec(values.get('convergence_fraction', 0.5))
        if (top_excess - fee_bps - fx_buf < dec(values['min_excess_bps'])
                or top_excess * frac - fee_bps - fx_buf < dec(values.get('min_target_net_bps', 5))):
            # 近门槛信号继续核验资费、成交量及实际成本，只有正式复核才可入队。
            required = max(dec(values['min_excess_bps']) + fee_bps + fx_buf,
                           (dec(values.get('min_target_net_bps', 5)) + fee_bps + fx_buf) / frac)
            max_gap = dec(values.get('watch_max_gap_bps', 10))
            if values.get('watch_window_seconds', 0) > 0 and required - top_excess <= max_gap:
                return attempt
            raise AdmissionError('review_rejected')
        return attempt

    @staticmethod
    def _w7_limits(limits):
        strict = copy(limits)
        strict.book_age_seconds = min(dec(limits.book_age_seconds), dec(1))
        strict.book_skew_ms = min(dec(limits.book_skew_ms), dec(500))
        return strict

    def opening_review(self,instruments,fees,funding,turnovers,baseline,config=None,*,prefetched_book_attempt=None,
                       timeout_seconds=None, ws_epochs=None, nonblocking_shadow=False, prefetched_cold_books=None,
                       ws_fast_reject=False, allow_snapshot_retry=False, sentinel_bundle=None, fast_io=None):
        check_open_excluded_exchanges(instruments)
        config=config or self.settings.read()
        values=config['values']
        limits=self.opening_limits.restricted(values)
        common=[i.common() for i in instruments]
        routed_legs=[n for n,i in enumerate(instruments) if is_oi_routed(i.market)]
        failures=[]
        if sentinel_bundle is not None:
            books = sentinel_bundle.books
            if not books or len(books) != 2 or any(b is None for b in books):
                raise AdmissionError('book_stale')
            limits = self._w7_limits(limits)
            self._w7_check_bundle(sentinel_bundle, instruments, limits)
            limits.books(books, self.clock())
            sides = validate_pair_books_sides(books)
            if any(side['bids'][0][0] >= side['asks'][0][0] for side in sides):
                raise ValueError('invalid_book')
            self.limits.check_deployment_config(values)
        try:
            if sentinel_bundle is not None:
                payloads = ([fast_io.cached_oi(inst) for inst in instruments] if fast_io is not None else
                            self._cached_or_fetch_oi_payloads(instruments, failures=failures, cache_only=True))
            elif ws_epochs is not None and not self.ws_covered(instruments):
                ws_legs = self._ws_legs(instruments)
                cold_cache_only = nonblocking_shadow or timeout_seconds is not None
                payloads = []
                for inst in instruments:
                    if inst in ws_legs and is_oi_routed(inst.market):
                        payloads.extend(self.prewarmer.interests([inst], self.clock()))
                    else:
                        payloads.extend(self._cached_or_fetch_oi_payloads(
                            [inst], failures=failures,
                            watch_enabled=values.get('watch_window_seconds', 0) > 0,
                            cache_only=cold_cache_only))
            elif ws_epochs is not None and self.ws_covered(instruments):
                payloads = self.prewarmer.interests(instruments, self.clock())
            else:
                payloads = self._cached_or_fetch_oi_payloads(instruments, failures=failures,
                            watch_enabled=values.get('watch_window_seconds', 0) > 0,
                            cache_only=nonblocking_shadow or timeout_seconds is not None)
        except Exception:
            raise oi_missing_error(instruments,routed_legs,'payload','request_failed',failures) from None
        payload_count=len(payloads or ())
        if payload_count!=len(instruments) or any(not payloads[n] for n in routed_legs):
            missing=(n for n in routed_legs if n>=payload_count or not payloads[n])
            raise oi_missing_error(instruments,missing,'payload','request_failed',failures,unmatched=routed_legs)
        first_book_timing=None
        fee_bps = 2 * sum(map(dec, fees)) * 10000
        frac = dec(values.get('convergence_fraction', 0.5))
        stress = values.get('funding_stress_seconds', -1)
        min_net = dec(values['min_excess_bps'])
        min_target = dec(values.get('min_target_net_bps', 5))
        retries = (BOOK_RETRIES if sentinel_bundle is None and not nonblocking_shadow
                   and timeout_seconds is None and ws_epochs is None else 0)
        for attempt in range(retries+1):
            top_gap = None
            if sentinel_bundle is not None:
                timings = []
                started = fetched = self.clock()
            elif nonblocking_shadow:
                ws_legs = self._ws_legs(instruments)
                cold_legs = [i for i in instruments if i not in ws_legs]
                timings, started = [], self.clock()
                by_key = {}
                if cold_legs:
                    if prefetched_cold_books is None or prefetched_cold_books[0] != cold_legs:
                        raise AdmissionError('book_stale')
                    cold_books, timings, started, fetched = prefetched_cold_books[1]
                    by_key.update((i.market.key, b) for i, b in zip(cold_legs, cold_books))
                if ws_legs:
                    fresh, _ = self._ws_snapshot(ws_legs, limits, ws_epochs)
                    by_key.update((i.market.key, b) for i, b in zip(ws_legs, fresh))
                    fetched = self.clock()
                books = [by_key.get(i.market.key) for i in instruments]
            elif attempt == 0 and prefetched_book_attempt is not None:
                books, timings, started, fetched = prefetched_book_attempt
            else:
                started=self.clock()
                timings=[]
                options = {} if timeout_seconds is None else {'timeout_seconds': timeout_seconds}
                if ws_epochs is None:
                    books = self.fetch_opening_books(instruments, timings=timings, **options)
                else:
                    legs = self._ws_legs(instruments)
                    other = [i for i in instruments if i not in legs]
                    fallback = self.fetch_opening_books(other, timings=timings, **options) if other else []
                    fresh, _ = self._ws_snapshot(legs, limits, ws_epochs)
                    by_key = {i.market.key: b for i, b in zip(other + legs, fallback + fresh)}
                    books = [by_key[i.market.key] for i in instruments]
                fetched=self.clock()
            checkpoint='after_fetch'
            try:
                limits.books(books,self.clock())
                self._check_gate_lag_skew(instruments, books, send=False)
                check_mapping_ratio(common,books)
                self.universe.check_identity_prices(instruments,books)
                maker.check_open_tick_bps(instruments, books)
                if sentinel_bundle is not None:
                    maker.check_open_tick_bps(instruments, books, max_bps=15)
                interests=value_open_interests(instruments,books,payloads,self.clock(),
                                               failures=failures,routed_legs=routed_legs)
                if any(interests[n] is None for n in routed_legs):
                    missing=(n for n in routed_legs if interests[n] is None)
                    raise oi_missing_error(instruments,missing,'value','parse_invalid',failures)
                checkpoint='after_open_interest'
                limits.books(books,self.clock())
                cap = min(self.limits.total, dec(values['max_total_open_usd']))
                if (isinstance(self.account_cache, SnapshotCache) and self.account_cache.store is not None
                        and self.account_cache.store is not self.store):
                    raise ValueError('account_snapshot_superseded')
                use_fast_exposure = (
                        os.environ.get('CROSSEX_OPTW_P2_FAST_REVIEW', '1') != '0'
                        and isinstance(self.account_cache, SnapshotCache)
                        and self.account_cache.store is self.store
                        and method_unhooked(self.account_cache, 'read', _ORIG_SNAPSHOT_CACHE_READ)
                        and method_unhooked(self.account_cache, 'read_readonly_proof', _ORIG_SNAPSHOT_CACHE_READ_READONLY_PROOF)
                        and method_unhooked(self.account_cache, 'read_readonly', _ORIG_SNAPSHOT_CACHE_READ_READONLY)
                        and isinstance(self.limits, HardLimits)
                        and self.limits.store is self.store
                        and method_unhooked(self.limits, 'exposure_readonly', _ORIG_HARD_LIMITS_EXPOSURE_READONLY)
                        and method_unhooked(self.limits, '_exposure', _ORIG_HARD_LIMITS__EXPOSURE)
                        and method_unhooked(self.limits, 'exposure', _ORIG_HARD_LIMITS_EXPOSURE))
                if use_fast_exposure:
                    snap, proof = self.account_cache.read_readonly_proof()
                    if proof is None:
                        exposure = self.limits.exposure(snap)
                    else:
                        try:
                            exposure = self.limits.exposure_readonly(snap, _proof=proof)
                        except ValueError as err:
                            prev_sv = snap.get('snapshot_version')
                            if (type(err) is not ValueError or err.args != ('account_snapshot_superseded',)
                                    or not allow_snapshot_retry or ws_epochs is None or not _p4b_enabled()
                                    or self.account_cache.store is not self.store or type(prev_sv) is not int
                                    or self.store.meta('account_snapshot_error') is not None):
                                raise
                            snap2, proof2 = self.account_cache.read_readonly_proof()
                            if (not isinstance(snap2, dict) or type(snap2.get('snapshot_version')) is not int
                                    or snap2['snapshot_version'] <= prev_sv or proof2 is None):
                                raise
                            self._check_review_risk(values)
                            limits.books(books, self.clock())
                            try:
                                exposure = self.limits.exposure_readonly(snap2, _proof=proof2)
                            except ValueError as second:
                                if (type(second) is ValueError and second.args == err.args
                                        and self.account_cache.store is self.store
                                        and self.store.meta('account_snapshot_error') is None):
                                    raise AdmissionError('open_gate_changed') from second
                                raise
                else:
                    exposure = self.limits.exposure(self.account_cache.read())
                available = max(dec(0), cap - exposure)
                now = self.clock()
                fx_band = self._trading_fx_band(instruments, now)
                fx_buf_raw = values.get('fx_drift_buffer_bps', DEFAULT_FX_DRIFT_BUFFER_BPS)
                fx_buf = entry_fx_buffer_bps(instruments[0].spec.quote, instruments[1].spec.quote, fx_buf_raw)
                effective, top_excess, top_prices = self._top_pricing(instruments, books, baseline, values, limits, now,
                                                                      fx_band=fx_band)
                bq, sq = instruments[0].spec.quote, instruments[1].spec.quote
                cross_bounds = (
                    (quote_usdt_bounds(bq, fx_band, now=now), quote_usdt_bounds(sq, fx_band, now=now))
                    if bq != sq else None
                )
                depth_band_bps, top_gap = _taker_depth_band(top_prices, top_excess, fee_bps, funding, values, now,
                                                            fx_buf=fx_buf, pricing_bounds=cross_bounds)

                def edge_check(q, fills_q, limits_q):
                    gross_q = entry_gross_bps(
                        bq, sq,
                        fills_q[0]['vwap'], fills_q[1]['vwap'], fx_band=fx_band, now=now,
                    )
                    excess = gross_q - effective
                    funding_cost = _review_funding_cost(funding, now, stress, fills_q, pricing_bounds=cross_bounds)
                    return (excess - fee_bps - funding_cost - fx_buf >= min_net
                            and excess * frac - fee_bps - funding_cost - fx_buf >= min_target)

                diagnose = ws_fast_reject and _p4a_enabled()
                skip = (diagnose and size_plan is _ORIG_SIZE_PLAN and review is _ORIG_POLICY_REVIEW
                        and _call_size_plan is _ORIG_CALL_SIZE_PLAN
                        and top_prices == (dec(books[0].asks[0][0]), dec(books[1].bids[0][0]))
                        and _taker_top_below_floor(books, bq, sq, fees, effective, min_net, min_target,
                                                   frac, fx_band, fx_buf, now))
                if diagnose:
                    self._ws_post_diag['taker_top_skip' if skip else 'taker_full'] += 1
                try:
                    sizing = _call_size_plan(common, books, interests, values, available, now, self.limits.leg,
                                             edge_check=None if skip else edge_check, depth_band_bps=depth_band_bps,
                                             **({'allow_step_down': False} if skip else {}))
                except ValueError as error:
                    # With no usable legs size_plan raises before it can return oi_legs_used.
                    try:
                        if str(error)=='oi_missing':
                            oi_missing_error(instruments,routed_legs,'sizing','not_used_by_sizing',error=error)
                    except Exception:
                        pass
                    raise
                if any(n not in sizing['oi_legs_used'] for n in routed_legs):
                    missing=(n for n in routed_legs if n not in sizing['oi_legs_used'])
                    raise oi_missing_error(instruments,missing,'sizing','not_used_by_sizing')
                if depth_band_bps > 3:
                    sizing['depth_band_bps'] = str(depth_band_bps)
                fx_kwargs = {} if fx_band is None else dict(fx_band=fx_band, fx_drift_buffer_bps=fx_buf_raw)
                pad_cap_kwargs = _supported_options(
                    review,
                    max_leg_usd=min(dec(150), self.limits.leg, dec(values['order_usd_max'])),
                    max_total_usd=available,
                )
                fill=review(common,books,fees,funding,turnovers,now,baseline_bps=effective,
                            quantity=sizing['quantity'],
                            min_turnover=tuple(volume_floor(i.market.exchange, values) for i in instruments),
                            min_excess_bps=min_net,min_target_net_bps=min_target,
                            convergence_fraction=frac,funding_stress_seconds=stress,**fx_kwargs,**pad_cap_kwargs)
                if fill.get('limit_guard_shadow_reject'):
                    _inc_bounded(getattr(self, '_ws_funnel', None), 'taker_limit_guard_shadow_reject')
                fill.update(sizing=sizing,open_interests=interests)
                f_taker_dec = self._check_funding(limits, funding, values=values, now=now,
                                                  instruments=instruments, record_diag=False)
                used_favorable = bool(f_taker_dec and f_taker_dec.used_favorable)
                if used_favorable:
                    if not check_favorable_reverse_liquidity(books, sizing['quantity']):
                        self._record_optw3_diag('funding:favorable_6_to_8_reverse_depth_fail')
                        raise AdmissionError('funding_diff', subreason='favorable_6_to_8_reverse_depth_fail')
                    fill['optw3_funding_grant'] = f_taker_dec.grant
                evidence = self._check_outlier(limits, instruments, books,
                                               self.reference_snapshot(instruments),
                                               fill['excess_bps'], self.clock(), fx_band=fx_band,
                                               allow_optw3_rescue=not used_favorable,
                                               **(dict(sentinel_bundle=sentinel_bundle) if sentinel_bundle is not None else {}))
                checkpoint='final'
                limits.books(books,self.clock())
                self._check_gate_lag_skew(instruments, books, send=False)
                if first_book_timing is not None:
                    try:
                        self.store.event('BOOK_RETRY',{'book_timing':first_book_timing})
                    except Exception:
                        pass  # Diagnostic writes cannot change the review result.
                return books,fill,evidence
            except AdmissionError as error:
                if error.reason in ('book_skew','book_stale'):
                    try:
                        error.details=book_timing_details(instruments,books,started,fetched,self.clock(),attempt,checkpoint,timings)
                        if attempt==0:
                            first_book_timing=error.details
                    except Exception:
                        pass  # Diagnostics never change the rejection.
                if error.reason not in ('book_skew','book_stale') or attempt==retries:
                    raise
            except ValueError as error:
                plain_reason = error.args[0] if len(error.args) == 1 and type(error.args[0]) is str else None
                if top_gap is not None and plain_reason in ('review_rejected', 'size_too_small'):
                    if plain_reason == 'review_rejected' and getattr(error, 'limit_guard_rejected', False):
                        _inc_bounded(getattr(self, '_ws_funnel', None), 'taker_limit_guard_live_reject')
                    if values.get('maker_enabled') == 1:
                        error.maker_context = books, effective, interests, available
                    if values.get('watch_window_seconds', 0) > 0:
                        error.top_gap_bps = top_gap
                        if plain_reason == 'size_too_small':
                            error.spec_feasible = _spec_feasible(
                                instruments, books, values, self.limits.leg, self.maker_fees_for(instruments))
                raise

    def reference_snapshot(self,instruments):
        snapshot=self.baseline.latest(instruments[0].base)
        # Equity references must track the selected underlying too. An unselected
        # ADR/other exchange cannot be the third venue that admits an equity pair.
        if self.universe.eligibility(instruments[0])[0]=='listed_equity':
            allowed={i.market.exchange for i in self.universe.compatible_markets(instruments)}
            snapshot=dict(snapshot,mids={ex:mid for ex,mid in snapshot['mids'].items() if ex in allowed})
        return snapshot

    def _yield_budget_for_publish(self, started):
        """计算 publish 前有界礼让上限（秒）：同时严守旧缓存 10s TTL 与新快照下一轮 10s TTL，从不跳过 publish。"""
        now = self.clock()
        elapsed = max(0.0, now - started)
        samples = sorted(self._account_read_durations)
        r_est = max(0.5, samples[min(len(samples) - 1, int(len(samples) * 0.95))] if samples else 1.0)
        new_budget = 10.0 - elapsed - (5.0 + r_est) - 1.0
        cache_at = self.account_cache.at
        old_budget = (9.0 - max(0.0, now - cache_at)) if (self.account_cache.value is not None and cache_at is not None) else 0.0
        return max(0.0, min(0.5, new_budget, old_budget))

    @staticmethod
    def _latency_summary(samples):
        values = sorted(samples)
        if not values:
            return {}
        n = len(values)
        return dict(
            count=n,
            p50_ms=values[(n - 1) // 2],
            p95_ms=values[(95 * n + 99) // 100 - 1],
            p99_ms=values[(99 * n + 99) // 100 - 1],
            max_ms=values[-1],
        )

    @staticmethod
    def _summarize_history_stats(stats):
        if not isinstance(stats, dict):
            return dict(endpoints=[], filtered_rows={})
        grouped = {}
        for row in stats.get('reads') or ():
            if not isinstance(row, dict):
                continue
            route = row.get('route')
            endpoint = row.get('endpoint')
            if route not in ('crossex', 'bitget') or endpoint not in ALLOWED_HISTORY_ENDPOINTS:
                continue
            filter_kind = row.get('filter_kind')
            if filter_kind is not None and filter_kind not in ALLOWED_FILTER_KINDS:
                filter_kind = None
            symbol_filtered = bool(row.get('symbol_filtered'))
            key = (route, endpoint, filter_kind, symbol_filtered)
            bucket = grouped.get(key)
            if bucket is None:
                bucket = dict(
                    route=route,
                    endpoint=endpoint,
                    filter_kind=filter_kind,
                    symbol_filtered=symbol_filtered,
                    calls=0,
                    windows=0,
                    raw_pages=0,
                    raw_rows=0,
                    duration_ms=0.0,
                    failed_calls=0,
                )
                grouped[key] = bucket
            bucket['calls'] += 1
            bucket['windows'] += max(0, int(row.get('windows') or 0))
            bucket['raw_pages'] += max(0, int(row.get('raw_pages') or 0))
            bucket['raw_rows'] += max(0, int(row.get('raw_rows') or 0))
            dur = float(row.get('duration_ms') or 0.0)
            if math.isfinite(dur) and dur >= 0:
                bucket['duration_ms'] = round(bucket['duration_ms'] + dur, 1)
            if not row.get('ok'):
                bucket['failed_calls'] += 1
        endpoints = [grouped[k] for k in sorted(grouped, key=lambda item: (item[0], item[1], item[2] or '', item[3]))]
        allowed_streams = ('crossex_book', 'crossex_position_history', 'bitget_book', 'bitget_position_history')
        raw_filtered = stats.get('filtered_rows') if isinstance(stats.get('filtered_rows'), dict) else {}
        filtered = {
            k: int(raw_filtered[k]) for k in allowed_streams
            if k in raw_filtered and type(raw_filtered[k]) is int and raw_filtered[k] >= 0
        }
        return dict(endpoints=endpoints, filtered_rows=filtered)

    @classmethod
    def _sanitized_refresh_timing(cls, raw):
        out = {}
        int_keys = ('refresh_seq', 'snapshot_version', 'contracts_count', 'crossex_contracts',
                    'bitget_contracts', 'earliest_from_ms')
        float_keys = ('first_snapshot_ms', 'first_ownership_ms', 'history_ms', 'second_snapshot_ms',
                      'second_ownership_ms', 'fx_ms', 'value_snapshot_ms', 'read_ms', 'yield_wait_ms',
                      'publish_ms', 'publish_to_certify_ms', 'total_ms', 'window_days', 'days_remaining_to_90d')
        for key in int_keys:
            value = raw.get(key)
            if type(value) is int:
                out[key] = value
        for key in float_keys:
            value = raw.get(key)
            if type(value) in (int, float) and math.isfinite(value):
                out[key] = round(float(value), 2 if key in ('window_days', 'days_remaining_to_90d') else 1)
        if raw.get('retention_90d_exceeded') is True:
            out['retention_90d_exceeded'] = True
        outcome = raw.get('outcome')
        if outcome in ('ok', 'failed', 'superseded', 'unknown'):
            out['outcome'] = outcome
        if 'failure_reason' in raw or outcome == 'failed':
            reason = raw.get('failure_reason')
            out['failure_reason'] = reason if reason in ALLOWED_REFRESH_FAILURE_REASONS else 'unknown'
        raw_waits = raw.get('admit_wait_ms')
        if isinstance(raw_waits, dict):
            waits = {}
            for key, value in raw_waits.items():
                if (key in ALLOWED_ADMIT_KEYS
                        and type(value) in (int, float) and math.isfinite(value) and value >= 0):
                    waits[key] = round(float(value), 1)
            out['admit_wait_ms'] = waits
        if 'history' in raw:
            out['history'] = cls._summarize_history_stats(raw['history'])
        return out

    def _record_refresh_timing(self, raw_timing, *, published_version=None, published_mono=None):
        sanitized = self._sanitized_refresh_timing(raw_timing)
        with self._refresh_timing_lock:
            self._refresh_timing_last = sanitized
            total_ms = sanitized.get('total_ms')
            if type(total_ms) in (int, float) and math.isfinite(total_ms) and total_ms >= 0:
                self._refresh_total_ms.append(float(total_ms))
            if sanitized.get('outcome') == 'failed':
                self._refresh_fail_counts[sanitized.get('failure_reason', 'unknown')] += 1
            if type(published_version) is int and published_mono is not None:
                self._refresh_pending_publish = (published_version, float(published_mono))
        return sanitized

    def _record_publish_to_certify(self, snapshot_version):
        try:
            if type(snapshot_version) is not int:
                return
            with self._refresh_timing_lock:
                pending = self._refresh_pending_publish
                if pending is None or pending[0] != snapshot_version:
                    return
                latency_ms = round(max(0.0, time.monotonic() - pending[1]) * 1000, 1)
                self._publish_to_certify_ms.append(latency_ms)
                self._refresh_pending_publish = None
                if (self._refresh_timing_last is not None
                        and self._refresh_timing_last.get('snapshot_version') == snapshot_version):
                    self._refresh_timing_last = dict(self._refresh_timing_last, publish_to_certify_ms=latency_ms)
        except Exception:
            pass  # 脱敏观测异常不得影响补证结果或对账主流程。

    def account_refresh_metrics(self):
        try:
            with self._refresh_timing_lock:
                result = {}
                if self._refresh_timing_last is not None:
                    result['latest'] = deepcopy(self._refresh_timing_last)
                if self._refresh_total_ms:
                    result['total_ms'] = self._latency_summary(self._refresh_total_ms)
                if self._publish_to_certify_ms:
                    result['publish_to_certify_ms'] = self._latency_summary(self._publish_to_certify_ms)
                if self._refresh_fail_counts:
                    result['failures'] = dict(self._refresh_fail_counts)
                return result
        except Exception:
            return {}

    def refresh_accounts(self):
        with self._lifecycle_lock:
            self._account_refresh_seq += 1
            seq = self._account_refresh_seq
        started=self.clock()
        total_t0 = time.monotonic()
        revision=self.store.meta('equity_baseline_revision',0)
        pending=[]
        prev_pending=getattr(self._pending_ownership,'items',None)
        prev_timing=getattr(self._refresh_timing_local,'timing',None)
        timing=dict(refresh_seq=seq, outcome='unknown')
        history_collector=HistoryStatsCollector()
        admit_collector=AdmitWaitCollector()
        self._pending_ownership.items=pending
        self._refresh_timing_local.timing=timing
        published = False
        try:
            read_t0 = time.monotonic()
            with collect_history_stats(history_collector), collect_admit_wait(admit_collector):
                snapshot=self.read_account_snapshot()
            read_s = max(0.0, time.monotonic() - read_t0)
            self._account_read_durations.append(read_s)
            timing['read_ms'] = round(read_s * 1000, 1)
            if self.limits.program_scope and self.risk == 'RUN' and self._has_inflight_open():
                budget = self._yield_budget_for_publish(started)
                if budget > 0:
                    t_wait = time.monotonic()
                    deadline = t_wait + budget
                    while self._has_inflight_open() and not self._closed and time.monotonic() < deadline:
                        time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
                    waited_ms = round((time.monotonic() - t_wait) * 1000, 1)
                    timing['yield_wait_ms'] = waited_ms
                    with self._lifecycle_lock:
                        if not self._closed:
                            self.store.event('ACCOUNT_PUBLISH_YIELDED', dict(
                                waited_ms=waited_ms, budget_ms=round(budget * 1000, 1),
                                cleared=not self._has_inflight_open()))
            publish_t0 = time.monotonic()
            with self._lifecycle_lock:
                if not self._closed:
                    prior = self.store.meta('account_snapshot') or {}
                    if (seq < self._account_published_seq or started < prior.get('captured_at', 0)
                            or self._equity_admin_active or revision!=self.store.meta('equity_baseline_revision',0)):
                        self.store.event('ACCOUNT_REFRESH_SUPERSEDED',dict(started_at=started,revision=revision))
                        return
                    self._account_published_seq = seq
                    ext_reg = getattr(self, 'external', None)
                    has_ext_risk = bool(
                        self.limits.program_scope
                        or (stage15_perf_fast_path_enabled() and ext_reg is not None and ext_reg.records())
                    )
                    def on_publish():
                        if pending:
                            flush_funding_ownership(self.store, pending, clear=False)
                        if has_ext_risk:
                            if stage15_perf_fast_path_enabled():
                                next_ver = self.store.meta('account_snapshot_version', 0) + 1
                                self.store.set_meta(
                                    'account_risk_snapshot',
                                    plain(dict(snapshot, captured_at=started, snapshot_version=next_ver)),
                                )
                            else:
                                self.store.set_meta('account_risk_snapshot', plain(dict(snapshot, captured_at=started)))
                    if self.limits.program_scope:
                        # A certificate belongs to one account observation. The
                        # coordinator must recompute PnL before this new cache
                        # can admit either leg, even within the 10-second TTL.
                        # A healthy refresh invalidates new entry, but the reserved
                        # hedge has its own checks against the new observation.
                        if self.risk == 'RUN':
                            self.risk = 'REFRESH_PENDING'
                        self.last_reconcile=0
                    # SnapshotCache.publish owns the outermost SQLite transaction so
                    # in-memory cache values are never exposed before COMMIT succeeds.
                    self.account_cache.publish(
                        snapshot, started,
                        on_publish=on_publish if (pending or has_ext_risk) else None)
                    if _p4b_enabled():
                        self.sync_bus_fx()
                    pending.clear()
                    # 权益停机与阻断债锁必须先独立提交，绝不可被下游日切/观测异常连带回滚；
                    # 再将 roll_daily_upnl + observe_account_snapshot + 脱敏耗时观测合并为单次事务提交。
                    unhooked_eq = method_unhooked(self.limits, 'check_equity', _ORIG_CHECK_EQUITY)
                    if unhooked_eq:
                        _, debts, _ = self.limits._check_equity(
                            snapshot, persist_unchanged=False, return_details=True)
                        blocking_liab = bool(debts['blocking'])
                    else:
                        self.limits.check_equity(snapshot)
                        blocking_liab = None
                    tx = self.store.transaction() if hasattr(self.store, 'transaction') else nullcontext()
                    stop_actions = []
                    with tx:
                        self.roll_daily_upnl(snapshot,started)
                        self.observe_account_snapshot(
                            snapshot, started, blocking_liabilities=blocking_liab, defer_stops=stop_actions)
                        try:
                            now_mono = time.monotonic()
                            published_version = self.account_cache.version
                            timing['publish_ms'] = round(max(0.0, now_mono - publish_t0) * 1000, 1)
                            timing['total_ms'] = round(max(0.0, now_mono - total_t0) * 1000, 1)
                            timing['snapshot_version'] = published_version
                            timing['outcome'] = 'ok'
                            timing['history'] = history_collector.snapshot()
                            timing['admit_wait_ms'] = admit_collector.snapshot()
                            sanitized = self._record_refresh_timing(
                                timing, published_version=published_version, published_mono=now_mono)
                            self.store.set_meta('account_refresh_timing', sanitized)
                        except Exception:
                            pass  # 脱敏观测写入不得影响账户刷新发布与风控状态。
                    # 停止锁解锁与恢复事件在外层事务提交后独立提交，绝不因外层 COMMIT 回滚导致内存与落盘失步。
                    for action in stop_actions:
                        action()
                    published = True
        except Exception as error:
            with self._lifecycle_lock:
                if not self._closed:
                    if seq < self._account_published_seq:
                        self.store.event('ACCOUNT_REFRESH_SUPERSEDED',dict(started_at=started,revision=revision))
                        return
                    self._account_fresh_streak=self._liability_clear_streak=0
                    self.risk='STOP'
                    self.last_reconcile=0
                    self.account_cache.invalidate()
                    if _p4b_enabled():
                        self.sync_bus_fx()
                    self.preserve_account_failure(error)
                    diagnostic=account_failure_details(error)
                    try:
                        timing['outcome'] = 'failed'
                        timing['failure_reason'] = diagnostic.get('reason', 'unknown')
                        timing['total_ms'] = round(max(0.0, time.monotonic() - total_t0) * 1000, 1)
                        timing['history'] = history_collector.snapshot()
                        timing['admit_wait_ms'] = admit_collector.snapshot()
                        sanitized = self._record_refresh_timing(timing)
                        self.store.set_meta('account_refresh_timing', sanitized)
                    except Exception:
                        pass
                    self.store.event('ACCOUNT_REFRESH_FAILED',diagnostic)
                    self.alert('account_snapshot_unavailable',details=dict(account_failure=diagnostic))
        finally:
            self._pending_ownership.items=prev_pending
            self._refresh_timing_local.timing=prev_timing
            if pending:
                with self._lifecycle_lock:
                    if not self._closed and not getattr(self.store,'closed',False):
                        try:
                            flush_funding_ownership(self.store,pending)
                        except (ValueError,KeyError,TypeError,ArithmeticError):
                            pass
            if published and not self._closed:
                notify = self.on_account_publish
                if notify is not None:
                    try:
                        notify()
                    except Exception:
                        pass

    def preserve_account_failure(self,error):
        evidence=getattr(error,'account_snapshot',None)
        if evidence is not None:
            self.store.set_meta('account_risk_snapshot',plain(evidence))
            if self.limits.program_scope:
                self.risk='STOP'
                self.store.set_meta('external_failed_snapshot',plain(evidence))
                self.store.set_meta('external_income',dict(verified=False,reason='external_identity_unverifiable',at=self.clock()))
                self.alert('external_identity_unverifiable')

    def observe_account_snapshot(self,snapshot,captured_at,*,blocking_liabilities=None,defer_stops=None):
        """Only distinct, consecutive, fully fresh reads recover their own lock."""
        with self.store.lock:
            now=self.clock()
            age=now-captured_at
            fresh=0<=age<=10
            refresh=self.store.meta('account_refresh')
            if not refresh or captured_at>refresh['captured_at']:
                self.store.set_meta('account_refresh',dict(captured_at=captured_at,completed_at=now,
                                    age_seconds=age,fresh=fresh))
            if not fresh:
                self._account_fresh_streak=self._liability_clear_streak=0
                if defer_stops is not None:
                    defer_stops.append(lambda: self.alert('account_snapshot_unavailable'))
                else:
                    self.alert('account_snapshot_unavailable')
                return
            previous=self._account_fresh_at
            if previous is not None and captured_at<=previous:
                return
            if previous is not None and captured_at-previous>10:
                self._account_fresh_streak=self._liability_clear_streak=0
            self._account_fresh_at=captured_at
            self._account_fresh_streak+=1
            has_blocking = (bool(blocking_liabilities) if blocking_liabilities is not None
                            else bool(self.limits.liabilities(snapshot)['blocking']))
            self._liability_clear_streak=0 if has_blocking else self._liability_clear_streak+1
            if self._account_fresh_streak>=ACCOUNT_RECOVERY_SNAPSHOTS:
                fresh_details = dict(consecutive=self._account_fresh_streak,captured_at=captured_at,age_seconds=age)
                if defer_stops is not None:
                    defer_stops.append(lambda d=fresh_details: self.stops.recovered(
                        'account_snapshot_unavailable','ACCOUNT_SNAPSHOT_RECOVERED',d))
                else:
                    self.stops.recovered('account_snapshot_unavailable','ACCOUNT_SNAPSHOT_RECOVERED',fresh_details)
            if self._liability_clear_streak>=ACCOUNT_RECOVERY_SNAPSHOTS:
                liab_details = dict(consecutive=self._liability_clear_streak,captured_at=captured_at)
                if defer_stops is not None:
                    defer_stops.append(lambda d=liab_details: self.stops.recovered(
                        'account_liability','ACCOUNT_LIABILITY_RECOVERED',d))
                else:
                    self.stops.recovered('account_liability','ACCOUNT_LIABILITY_RECOVERED',liab_details)

    def rebaseline(self,*,confirm,reason,source,release_halt=False):
        from .equity import EquityAdmin
        with self._coordinator_lock:
            if self.limits.program_scope:
                self.invalidate_external_income('external_admin_pending')
            return EquityAdmin(self.store,self.accounts,engine=self,clock=self.clock).apply(
                confirm=confirm,reason=reason,source=source,release_halt=release_halt)

    def external_admin(self,**kwargs):
        with self._coordinator_lock:
            with self.executor.lock,self.store.lock:
                self._equity_admin_active=True
            try:
                self.invalidate_external_income('external_admin_pending')
                result=ExternalAdmin(self.store,self.accounts,engine=self,clock=self.clock).apply(**kwargs)
                if self.limits.program_scope and not isinstance(self.external,ProgramOwnership):
                    self.external=ProgramOwnership(self.store,self.clock)
                    self.external_accounting=ProgramAccounting(self.store,self.external,self.clock)
                return result
            finally:
                with self.store.lock:
                    self._equity_admin_active=False

    def manual_close_admin(self, pair_id, *, confirm, reason, source='admin_api', lock_timeout=0.15,
                           allow_close_position_api=False):
        """管理接口受理单对仓位手动平仓：统一截止时间有界持锁，原子落盘请求与审计，由协调器安全执行平仓。"""
        import sqlite3
        if (confirm is not True or type(allow_close_position_api) is not bool
                or not isinstance(pair_id, str) or not (1 <= len(pair_id) <= 64)
                or not isinstance(reason, str)):
            raise ValueError('invalid_body')
        cleaned_reason = reason.strip()
        if (not cleaned_reason or len(cleaned_reason) > 200
                or not cleaned_reason.isprintable() or any(ord(c) < 32 for c in cleaned_reason)):
            raise ValueError('invalid_body')
        deadline = time.monotonic() + max(0.0, float(lock_timeout))
        if not self._coordinator_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise TimeoutError('coordinator_busy')
        try:
            if not self.live:
                raise ValueError('live_required')
            if self.shutdown_requested:
                raise ValueError('engine_shutting_down')
            budget = (self.store.bounded_write_budget(deadline)
                      if hasattr(self.store, 'bounded_write_budget') else nullcontext())
            try:
                with budget, self.store.transaction():
                    if self.store.meta('state') == 'HALTED':
                        raise ValueError('engine_halted')
                    pair = self.store.get_pair(pair_id)
                    if pair is None:
                        raise KeyError('pair_not_found')
                    if pair.get('state') in ('CLOSED', 'SHADOW', 'SKIPPED'):
                        raise ValueError('pair_not_active')
                    instruments = pair.get('instruments')
                    if not isinstance(instruments, list) or len(instruments) != 2:
                        raise ValueError('pair_unowned')
                    try:
                        for raw in instruments:
                            Instrument.load(raw)
                    except Exception as error:
                        raise ValueError('pair_unowned') from error
                    if pair.get('manual_close_requested'):
                        if allow_close_position_api and not pair.get('manual_close_allow_close_position_api'):
                            now = self.clock()
                            pair['manual_close_allow_close_position_api'] = True
                            pair['next_close'] = 0
                            self.store.pair(pair)
                            self.store.event('MANUAL_CLOSE_REQUESTED', dict(
                                pair_id=pair['id'], request_id=pair.get('manual_close_request_id'),
                                reason=cleaned_reason, source=source, at=now, state=pair['state'],
                                maker_phase=pair.get('maker_phase'), exit_reason=pair.get('exit_reason'),
                                allow_close_position_api=True, upgraded=True))
                            self._recovery_backoff_logged.pop(pair['id'], None)
                            return dict(
                                pair_id=pair['id'],
                                request_id=pair.get('manual_close_request_id'),
                                accepted=True,
                                idempotent=False,
                                state=pair['state'],
                                exit_reason=pair.get('exit_reason'),
                                execution_status='pending',
                                allow_close_position_api=True,
                            )
                        return dict(
                            pair_id=pair['id'],
                            request_id=pair.get('manual_close_request_id'),
                            accepted=True,
                            idempotent=True,
                            state=pair['state'],
                            exit_reason=pair.get('exit_reason'),
                            execution_status='pending',
                            allow_close_position_api=bool(pair.get('manual_close_allow_close_position_api')),
                        )
                    now = self.clock()
                    request_id = uuid.uuid4().hex
                    pair['manual_close_requested'] = True
                    pair['manual_close_request_id'] = request_id
                    pair['manual_close_requested_at'] = now
                    pair['manual_close_reason'] = cleaned_reason
                    pair['manual_close_allow_close_position_api'] = bool(allow_close_position_api)
                    if not pair.get('exit_reason') or pair.get('exit_reason') == 'converged':
                        pair['exit_reason'] = 'manual_close'
                    pair['next_close'] = 0
                    self.store.pair(pair)
                    self.store.event('MANUAL_CLOSE_REQUESTED', dict(
                        pair_id=pair['id'], request_id=request_id, reason=cleaned_reason,
                        source=source, at=now, state=pair['state'],
                        maker_phase=pair.get('maker_phase'), exit_reason=pair.get('exit_reason'),
                        allow_close_position_api=bool(allow_close_position_api)))
                    self._recovery_backoff_logged.pop(pair['id'], None)
                    return dict(
                        pair_id=pair['id'],
                        request_id=request_id,
                        accepted=True,
                        idempotent=False,
                        state=pair['state'],
                        exit_reason=pair.get('exit_reason'),
                        execution_status='pending',
                        allow_close_position_api=bool(allow_close_position_api),
                    )
            except sqlite3.OperationalError as error:
                if 'locked' in str(error).lower() or 'busy' in str(error).lower():
                    raise TimeoutError('coordinator_busy') from error
                raise
        finally:
            self._coordinator_lock.release()

    def invalidate_external_income(self,reason):
        # A failed new administrative observation cannot leave a prior proof
        # authorizing sends. Reconciliation must certify a new observation.
        with self.store.lock:
            self.risk='STOP'
            self.last_reconcile=0
            self.store.set_meta('external_income',dict(verified=False,reason=reason,at=self.clock()))

    def read_account_snapshot(self):
        pending=getattr(self._pending_ownership,'items',None)
        timing=getattr(self._refresh_timing_local,'timing',None)
        snapshot=(read_program_snapshot(self.accounts,self.store,self.clock,pending_ownership=pending,timing=timing)
                  if self.limits.program_scope else self.accounts.snapshot())
        currencies={r['identity']['quote'] for r in self.external.records().values()}-NATIVE_USD
        if self.limits.program_scope:
            from .external import route_symbol
            currencies|={key_currency('|'.join((*route_symbol(r['instrument']),r['position_side'])))
                for r in self.store.iter_orders(exclude_states=('SHADOW','UNSENT'))}-NATIVE_USD
        # 二期首单 FX 保活：涵盖已映射非 USDT 候选合约、资产余额与负债币种，杜绝 0 持仓首单缺 USDC 汇率。
        try:
            mapping = getattr(self.market, 'mapping', None) or {}
            currencies |= {inst.spec.quote for inst in mapping.values()
                           if getattr(inst, 'spec', None) is not None and inst.spec.quote} - NATIVE_USD
        except Exception:
            pass
        try:
            raw_cx = (snapshot.get('raw_accounts') or {}).get('crossex') or {}
            for row in raw_cx.get('assets') or ():
                coin = row.get('coin')
                if coin and coin not in NATIVE_USD and (dec(row.get('balance', 0)) != 0 or dec(row.get('liability', 0)) != 0):
                    currencies.add(coin)
        except Exception:
            pass
        try:
            currencies|={key_currency(k) for k in snapshot['notionals']}-NATIVE_USD
        except (KeyError,ValueError,TypeError):
            pass  # value_snapshot and final risk checks will refuse unknown units.
        snapshot['external_fx']={}
        if currencies:
            t_fx = time.monotonic()
            try:
                snapshot['external_fx']=self.market.spot_fx(currencies)
            except Exception:
                # Missing public prices must not hide accounts or hard exits.
                snapshot['external_fx_error']='external_fx_unavailable'
            finally:
                if timing is not None:
                    timing['fx_ms'] = round(max(0.0, time.monotonic() - t_fx) * 1000, 1)
        elif timing is not None:
            timing['fx_ms'] = 0.0
        if not _p4b_enabled():
            self.sync_bus_fx(snapshot=snapshot)
        t_val = time.monotonic()
        try:
            return value_snapshot(snapshot,self.clock())
        finally:
            if timing is not None:
                timing['value_snapshot_ms'] = round(max(0.0, time.monotonic() - t_val) * 1000, 1)

    def require_external_income(self):
        with self.store.lock:
            return self._require_external_income()

    def _fast_income_readonly_guard_ok(self, *, ignore_flag=False):
        """S2/S6 守卫：校验 account_cache 与外部收入证明函数链均未被 hook，返回 (ok, reason)。"""
        if not ignore_flag and not fast_income_readonly_enabled():
            return False, 'disabled'
        cache = getattr(self, 'account_cache', None)
        if not (isinstance(cache, SnapshotCache)
                and method_unhooked(cache, 'read', _ORIG_SNAPSHOT_CACHE_READ)
                and method_unhooked(cache, 'read_readonly', _ORIG_SNAPSHOT_CACHE_READ_READONLY)):
            return False, 'cache_hooked'
        if not (require_program_proof is _ORIG_REQUIRE_PROGRAM_PROOF
                and program_risk_module.require_program_proof is _ORIG_REQUIRE_PROGRAM_PROOF
                and program_notionals is limits_module._ORIG_PROGRAM_NOTIONALS
                and program_risk_module.program_notionals is limits_module._ORIG_PROGRAM_NOTIONALS
                and ProgramOwnership.split is limits_module._ORIG_PROGRAM_OWNERSHIP_SPLIT
                and require_fresh_fx is _ORIG_REQUIRE_FRESH_FX
                and external_fx_module.require_fresh_fx is _ORIG_REQUIRE_FRESH_FX
                and notional_values is limits_module._ORIG_NOTIONAL_VALUES
                and position_values_module.notional_values is limits_module._ORIG_NOTIONAL_VALUES):
            return False, 'func_hooked'
        return True, None

    def _require_external_income(self):
        pctx = active_pair_read_ctx(self.store)
        if pctx is not None and self.limits.program_scope:
            ctx_ok, ctx_reason = self._fast_income_readonly_guard_ok(ignore_flag=True)
            if ctx_ok:
                try:
                    snapshot = pctx.get_snapshot(self.account_cache)
                    if snapshot is None:
                        snapshot = self.account_cache.read_readonly()
                    now = self.clock()
                    pctx.get_program_proof(self.store, snapshot, now, readonly=True)
                    pctx.check_program_notionals(self.store, snapshot, now)
                    return
                except (KeyError,TypeError,ValueError,ArithmeticError):
                    raise ExternalUnverifiable('external_income_unverifiable') from None
            record_fast_path('s6_pair_read_ctx', f'fallback.income_{ctx_reason}')
        use_fast_ro = False
        if fast_income_readonly_enabled():
            use_fast_ro, fb_reason = self._fast_income_readonly_guard_ok()
            if use_fast_ro:
                record_fast_path('s2_income_ro', 'hit')
            else:
                record_fast_path('s2_income_ro', f'fallback.{fb_reason}')
        if self.limits.program_scope:
            try:
                if use_fast_ro:
                    snapshot = self.account_cache.read_readonly()
                    require_program_proof(self.store, snapshot, self.clock(), readonly=True)
                    notional_values(program_notionals(self.store, snapshot, self.clock()), self.clock())
                    return
                snapshot=self.account_cache.read()
                require_program_proof(self.store,snapshot,self.clock())
                notional_values(program_notionals(self.store,snapshot,self.clock()),self.clock())
                return
            except (KeyError,TypeError,ValueError,ArithmeticError):
                raise ExternalUnverifiable('external_income_unverifiable') from None
        if use_fast_ro:
            meta_ro = (
                self.store.meta_readonly
                if (isinstance(self.store, Store)
                    and method_unhooked(self.store, 'meta', _ORIG_STORE_META)
                    and method_unhooked(self.store, 'meta_readonly', _ORIG_STORE_META_READONLY))
                else self.store.meta
            )
            value = meta_ro('external_income', {})
            snapshot = self.account_cache.read_readonly()
            if (value.get('verified') is not True or value.get('revision') != meta_ro('external_attribution_revision', 0)
                    or value.get('snapshot_version') != snapshot['snapshot_version']
                    or value.get('equity_revision') != meta_ro('equity_baseline_revision', 0)
                    or value.get('day') != day(self.clock()) or not 0 <= self.clock() - value.get('captured_at', 0) <= 10):
                raise ExternalUnverifiable('external_income_unverifiable')
            try:
                require_fresh_fx(value.get('external_fx', {}), self.clock())
                notional_values(snapshot, self.clock())
            except (ValueError, KeyError, TypeError, ArithmeticError):
                raise ExternalUnverifiable('external_income_unverifiable') from None
            return
        value=self.store.meta('external_income',{})
        snapshot=self.account_cache.read()
        if (value.get('verified') is not True or value.get('revision')!=self.store.meta('external_attribution_revision',0)
                or value.get('snapshot_version')!=snapshot['snapshot_version']
                or value.get('equity_revision')!=self.store.meta('equity_baseline_revision',0)
                or value.get('day')!=day(self.clock()) or not 0<=self.clock()-value.get('captured_at',0)<=10):
            raise ExternalUnverifiable('external_income_unverifiable')
        try:
            require_fresh_fx(value.get('external_fx',{}),self.clock())
            notional_values(snapshot,self.clock())
        except (ValueError,KeyError,TypeError,ArithmeticError):
            raise ExternalUnverifiable('external_income_unverifiable') from None

    def refresh_reference(self):
        now=self.clock()
        try:
            vals = self.settings.read()['values']
            dex_flags = (vals.get('hl_data_enabled', 0) == 1, vals.get('lighter_data_enabled', 0) == 1)
        except Exception:
            dex_flags = (False, False)
        if self._last_dex_data_flags is not None and dex_flags != self._last_dex_data_flags:
            self.next_catalog = 0
        self._last_dex_data_flags = dex_flags
        if now>=self.next_catalog:
            try:
                self.market.bootstrap(self.bases)
                self._invalidate_ws_peer_prefetch_cache()
                failed=getattr(self.market,'catalog_errors',{})
                self.next_catalog=now+(30 if failed else 21600)
            except Exception:
                self.next_catalog=now+30
                with self._lifecycle_lock:
                    if not self._closed:
                        self.store.event('CATALOG_REFRESH_FAILED')
        # Empty whitelist means no opening reference reads, never every contract.
        warm_keys = self.ws_markets
        instruments=tuple(i for i in self.market.mapping.values() if i.spec.base in (self.bases or ())
                          or i.market.key in self.requested_markets or i.market.key in warm_keys)
        keys={i.market.key for i in instruments}
        if now>=self.next_fees or keys!=self.fee_keys:
            incremental = None if now >= self.next_fees else 2700
            bundle = getattr(self.accounts, 'fee_snapshot_bundle', None)
            try:
                if warm_keys:
                    cold = [i for i in instruments if i.market.key not in warm_keys]
                    if cold:
                        self.accounts.fees(cold, max_age_seconds=incremental, bulk_bitget=True)
                    rates = self.accounts.fees_by_market
                elif instruments:
                    rates=_refresh_account_fees(self.accounts,instruments,max_age_seconds=incremental)
                else:
                    rates={}
                    if callable(bundle):
                        self.accounts.fees((), prune=True, refresh_leverage=False)
                    else:
                        self.accounts.fee_snapshots={}
            except Exception:
                rates={}
            with self._lifecycle_lock:
                published_at = self.clock()
                if callable(bundle):
                    versions, maker_versions, _ = bundle()
                    maker_rates = self.maker_fees_for(instruments, published_at, snapshots=maker_versions)
                else:
                    versions = self.accounts.fee_snapshots
                    maker_rates = self.maker_fees_for(instruments, published_at)
                if not self._closed:
                    self.store.set_meta('actual_fees',dict(at=published_at,rates={k:v.rate for k,v in versions.items()},
                        maker_rates=maker_rates,
                        times={k:v.captured_at for k,v in versions.items()}))
                    if keys-set(rates):
                        self.store.event('FEES_UNAVAILABLE',{'markets':sorted(keys-set(rates))})
            oldest = min((v.captured_at for k, v in versions.items() if k in keys), default=now)
            retry = keys - set(rates) or (not warm_keys and keys - maker_rates.keys())
            self.next_fees = now + 30 if retry else min(now + 3600, max(now + 30, oldest + 3300))
            self.fee_keys=keys

    def _native_baseline_writer(self):
        return (Baseline is _NATIVE_BASELINE and type(self.baseline) is Baseline
                and self.clock is _ORIG_TIME and time.time is _ORIG_TIME
                and self.store is self.baseline.store and _native_baseline_store(self.store)
                and all(method_unhooked(self.baseline, name, original) for name, original in _BASELINE_WRITERS.items()))

    def _sync_baseline_hot_keys(self, now):
        with self._ws_baseline_key_lock:
            recent = self._recent_ws_baseline_keys
            for key, stamp in list(recent.items()):
                if stamp <= now - 3600:
                    del recent[key]
            ws_markets = self.ws_markets
            active_first = _p4a_enabled() and len(ws_markets) <= 192
            recent_keys = tuple(reversed(recent)) if active_first else ()
            pinned = set() if active_first else set(recent)
        by_base = {}
        for inst in ws_markets.values():
            if supported_base(inst.base):
                by_base.setdefault(inst.base, []).append(inst)
        for base, legs in by_base.items():
            for left, right in combinations(legs, 2):
                if left.market.exchange == right.market.exchange:
                    continue
                try:
                    if self._uses_v2_baseline((left, right)):
                        for ordered in ((left, right), (right, left)):
                            if len(pinned) < 2048:
                                pinned.add(self._v2_baseline_key(base, ordered))
                    else:
                        pinned.add(pair_key(base, left.market.exchange, right.market.exchange))
                except ValueError:
                    continue
                if len(pinned) >= 2048:
                    break
            if len(pinned) >= 2048:
                break
        for key in recent_keys:
            if len(pinned) >= 2048:
                break
            pinned.add(key)
        self.baseline._cache.pin_hot_keys(pinned)
        return pinned

    def _baseline_write_active(self):
        return not self._closed and not self.store.closed

    def _record_baseline(self, mids, bases, started, quotes_deadline):
        active = self._baseline_write_active
        if quotes_deadline is None and not mids:
            self.baseline.record(mids, bases, at=started, active=active)
        else:
            self.baseline.record(mids, bases, at=started, active=active, quotes_valid=lambda:
                                 quotes_deadline is not None and started <= self.clock() <= quotes_deadline)

    def _baseline_v2_error(self, error):
        details = exception_details(error)
        self.background_error('exec-baseline-v2', details['error_type'], details['location'])

    def _persist_baseline_round(self, mids, bases, started, observations, sample_now, *, on_published=None):
        if self._native_baseline_writer():
            pinned = self._sync_baseline_hot_keys(started)
            kw = dict(active=self._baseline_write_active,
                      quotes_valid=lambda: started <= self.clock() <= started + 20,
                      on_v2_error=self._baseline_v2_error)
            if on_published is not None:
                kw.update(_supported_options(self.baseline.record_pipeline, on_published=on_published))
            self.baseline.record_pipeline(
                mids, bases, started, observations, sample_now, pinned, **kw)
            return
        try:
            self._record_baseline(mids, bases, started, started + 20 if mids else None)
        finally:
            if observations is not None:
                try:
                    self._persist_v2_observations(observations, sample_now)
                except Exception as error:
                    self._baseline_v2_error(error)

    def refresh_baselines(self):
        try:
            return self._refresh_baseline_round()
        finally:
            if _p4b_enabled():
                self.refresh_pair_floors()

    def _refresh_baseline_round(self):
        bases=self.bases or ()
        started=self.clock()
        acquire = getattr(self.baseline, 'acquire_inflight_round', None)
        use_token = callable(acquire)
        prune_outside = _p4a_enabled()
        if use_token:
            release_outer = acquire(started)
            def _on_published():
                release_outer()
                if _p4b_enabled():
                    bus = getattr(getattr(self, 'ws_books', None), 'bus', None)
                    hub = getattr(bus, 'hub', None)
                    if hub is not None and hasattr(hub, 'notify'):
                        try:
                            hub.notify('floor_refresh')
                        except Exception:
                            pass
            try:
                try:
                    mids,bases=self.market.sample_quotes(self.settings.read()['values']['sampling_min_quote_volume_usd'])
                except Exception:
                    # Even a whole-round failure invalidates the old reference set.
                    self._persist_baseline_round({}, bases, started, None, started)
                    raise
                if not 0<=self.clock()-started<=20:
                    mids={}
                try:
                    observations, sample_now = self._capture_v2_observations(started)
                except Exception as error:
                    observations, sample_now = (), started
                    self._baseline_v2_error(error)
                persist_kw = _supported_options(self._persist_baseline_round, on_published=_on_published)
                self._persist_baseline_round(mids, bases, started, observations, sample_now, **persist_kw)
                if not prune_outside:
                    self._prune_history_if_due()
            finally:
                release_outer()
            if prune_outside:
                self._prune_history_if_due()
            return
        inflight = getattr(self.baseline, 'inflight_round', None)
        guard = inflight(started) if callable(inflight) else nullcontext()
        if not (hasattr(guard, '__enter__') and hasattr(guard, '__exit__')):
            guard = nullcontext()
        with guard:
            try:
                mids,bases=self.market.sample_quotes(self.settings.read()['values']['sampling_min_quote_volume_usd'])
            except Exception:
                # Even a whole-round failure invalidates the old reference set.
                self._persist_baseline_round({}, bases, started, None, started)
                raise
            # Computation never owns the account/admission lock. Every bounded write
            # checks _closed under that same lock, including final quote publication.
            if not 0<=self.clock()-started<=20:
                mids={}
            try:
                observations, sample_now = self._capture_v2_observations(started)
            except Exception as error:
                observations, sample_now = (), started
                self._baseline_v2_error(error)
            self._persist_baseline_round(mids, bases, started, observations, sample_now)
            if not prune_outside:
                self._prune_history_if_due()
        if prune_outside:
            self._prune_history_if_due()

    def _prune_history_if_due(self):
        prune_fn = getattr(self.store, 'prune_old_history', None)
        prune_now = self.clock()
        if callable(prune_fn) and not self._closed and prune_now - self._last_history_prune >= 300:
            self._last_history_prune = prune_now
            try:
                prune_fn(prune_now, active=lambda: not self._closed)
            except Exception as error:
                details = exception_details(error)
                self.background_error('exec-history-prune', details['error_type'], details['location'])

    def _capture_v2_observations(self, started):
        """二期 V2 有向基线采样：HL 使用实时盘口 midPx，Lighter 仅使用新鲜 WS L2 盘口中价（绝不用陈旧成交价）。"""
        sample_now = self.clock()
        if self._closed or not 0 <= sample_now - started <= 20:
            return (), sample_now
        try:
            vals = self.settings.read()['values']
            hl_on = vals.get('hl_data_enabled', 0) == 1
            lighter_on = vals.get('lighter_data_enabled', 0) == 1
            min_vol = dec(vals['sampling_min_quote_volume_usd'])
        except Exception:
            return (), sample_now
        if not (hl_on or lighter_on):
            return (), sample_now
        # 1. 获取采样时点新鲜未脱锚 USDC FX 证明（统一使用 sample_now，防止真实推进时钟下误判为未来时间）
        band = None
        snap = self.account_cache.value if self.account_cache.value is not None else self.snapshot
        ext_fx = snap.get('external_fx') if isinstance(snap, dict) else None
        raw_usdc = ext_fx.get('USDC') if isinstance(ext_fx, dict) else None
        if raw_usdc:
            try:
                band = (trading_fx_band('USDC', raw_usdc, sample_now) if isinstance(raw_usdc, list)
                        else require_trading_fx(raw_usdc, sample_now, coin='USDC'))
            except Exception:
                band = None
        if band is None and type(self.market) is MarketData and self.market._fx_lock.acquire(blocking=False):
            try:
                cached = self.market._fx_cache.get('USDC')
                if cached and 0 <= sample_now - cached['at'] < 30:
                    band = trading_fx_band('USDC', cached['rows'], sample_now)
            except Exception:
                band = None
            finally:
                self.market._fx_lock.release()
        if band is None or not 0 <= sample_now - started <= 20:
            return (), sample_now
        fx_median = (dec(band['bid_min']) + dec(band['ask_max'])) / 2
        if fx_median <= 0:
            return (), sample_now
        if hasattr(self.market, 'ticker_snapshot'):
            ticker_rows, quote_obs, quote_exchanges, mapping = self.market.ticker_snapshot()
        else:
            ticker_rows = self.market.last_ticker_rows() if hasattr(self.market, 'last_ticker_rows') else {}
            if hasattr(self.market, 'last_quote_observations'):
                quote_obs, quote_exchanges = self.market.last_quote_observations()
            else:
                quote_obs, quote_exchanges = {}, frozenset()
            mapping = dict(getattr(self.market, 'mapping', None) or {})
        if not mapping:
            return (), sample_now
        # 复用与协调器一致的歧义映射剔除规则：同一 market_key 命中多条确认映射时标为 None 并整条跳过。
        confirmed = {}
        for item in self.universe.mappings():
            if item.get('available', True) and item['status'] == 'confirmed':
                for leg in item['legs']:
                    mk = leg['market_key']
                    confirmed[mk] = None if mk in confirmed else (item['base'], dec(leg['quantity_multiplier']))
        decisions = self.universe._decisions()
        ws_markets = getattr(self, 'ws_markets', None) or {}
        by_base = {}
        for key, inst in mapping.items():
            if key in confirmed and confirmed[key] is None:
                continue
            ex = inst.market.exchange
            if ex == 'hyperliquid' and not hl_on:
                continue
            if ex == 'lighter' and not lighter_on:
                continue
            if ex not in BATCH_URLS and ex not in ('hyperliquid', 'lighter'):
                continue
            if (inst.trading_blocked or inst.category in ('pre_ipo', 'commodity')
                    or alias(inst.spec.base)[0] in PRE_IPO_BASES | COMMODITY_BASES
                    or decisions.get(inst.spec.base, {}).get('category') in ('pre_ipo', 'commodity')):
                continue
            base, mult = confirmed.get(key, (inst.spec.base, dec(1)))
            if not supported_base(base):
                continue
            trow = ticker_rows.get(key)
            vol = dec(0)
            vol_eligible = False
            if trow is not None:
                t_at = trow.get('at')
                if (not isinstance(t_at, bool) and isinstance(t_at, (int, float))
                        and math.isfinite(t_at) and 0 <= sample_now - t_at <= FRESH_SECONDS):
                    try:
                        vol = dec(trow['volume'])
                        vol_eligible = True
                    except Exception:
                        vol = dec(0)
                        vol_eligible = False
            if ex == 'lighter':
                # 严格禁止 Lighter 用 last_trade_price 采样基线；仅采信新鲜 WS L2 盘口中价，并兼容确认映射避免双重除乘数。
                ws = self.ws_books
                if ws is None or not hasattr(ws, 'read_books'):
                    continue
                ws_inst = ws_markets.get(key) or inst
                books_res, _ = ws.read_books([ws_inst], sample_now, max_age=30.0)
                if not books_res or len(books_res) != 1:
                    continue
                try:
                    b = books_res[0]
                    bid, ask = dec(b.bids[0][0]), dec(b.asks[0][0])
                    if not 0 < bid <= ask:
                        continue
                    # read_books 已按 ws_inst.multiplier 折算为共同单位，还原原生价后再按 confirmed mult 归一化。
                    mid = (bid + ask) / 2 * ws_inst.multiplier / mult
                except Exception:
                    continue
            else:
                raw_mid = None
                if trow is not None and trow.get('price_basis') != 'last_trade_price':
                    q_at = trow.get('quote_at', trow.get('at', -1e20))
                    if (not isinstance(q_at, bool) and isinstance(q_at, (int, float))
                            and math.isfinite(q_at) and 0 <= sample_now - q_at <= FRESH_SECONDS):
                        raw_mid = trow.get('mid')
                if raw_mid is None and ex in ('binance', 'aster') and ex in quote_exchanges:
                    obs = quote_obs.get(key)
                    if isinstance(obs, dict) and obs.get('status') == 'fresh_quote':
                        oq_at = obs.get('quote_at')
                        if (not isinstance(oq_at, bool) and isinstance(oq_at, (int, float))
                                and math.isfinite(oq_at) and 0 <= sample_now - oq_at <= FRESH_SECONDS):
                            raw_mid = obs.get('mid')
                            vol = dec(0)
                            vol_eligible = False
                if raw_mid is None:
                    continue
                try:
                    mid = dec(raw_mid) / mult
                    if mid <= 0:
                        continue
                except Exception:
                    continue
            by_base.setdefault(base, []).append((ex, inst.market.raw_symbol, inst.spec.quote, mid, vol, vol_eligible))
        observations = []
        for base, legs in by_base.items():
            if not any(v_ok and vol >= min_vol for _, _, _, _, vol, v_ok in legs):
                continue
            # 同币同所若存在多合约歧义则整所剔除，与 V1 sample_quotes 口径一致。
            unique = {}
            ambiguous = set()
            for leg in legs:
                ex = leg[0]
                if ex in unique or ex in ambiguous:
                    ambiguous.add(ex)
                    unique.pop(ex, None)
                else:
                    unique[ex] = leg
            clean_legs = list(unique.values())
            if len(clean_legs) < 2:
                continue
            for buy_leg in clean_legs:
                for sell_leg in clean_legs:
                    if buy_leg[0] == sell_leg[0]:
                        continue
                    if (buy_leg[0] in BATCH_URLS and sell_leg[0] in BATCH_URLS
                            and buy_leg[2] == 'USDT' and sell_leg[2] == 'USDT'):
                        continue
                    observations.append((
                        base, buy_leg[0], sell_leg[0],
                        buy_leg[1], sell_leg[1], buy_leg[2], sell_leg[2],
                        str(buy_leg[3]), str(sell_leg[3]), str(fx_median),
                    ))
        return observations, sample_now

    def _persist_v2_observations(self, observations, sample_now):
        if observations and not self._closed:
            self.baseline.record_v2(observations, now=sample_now, active=self._baseline_write_active)

    def start_background(self,bases):
        self.bases=tuple(bases)
        if not self.workers:
            self.workers=[PeriodicWorker(self.refresh_accounts,5,'exec-accounts',self.background_error),
                          PeriodicWorker(self.refresh_reference,5,'exec-reference',self.background_error),
                          PeriodicWorker(self.refresh_baselines,30,'exec-baseline',self.background_error)]

    def background_error(self,worker,kind,location):
        with self._lifecycle_lock:
            if not self._closed:
                self.store.event('BACKGROUND_FAILED',dict(worker=worker,error_type=kind,location=location))

    def _close_untimed(self, owner, close, deadline):
        # Older adapters only provide a blocking close(). A retry must wait for
        # the same call, even after the caller's first deadline expired.
        pending = Future()
        existing = self._untimed_closes.setdefault(id(owner), pending)
        if existing is pending:
            def finish():
                try:
                    pending.set_result(close())
                except Exception as error:
                    pending.set_exception(error)
            threading.Thread(target=finish, name='exec-close', daemon=True).start()
        try:
            return existing.result(timeout=max(0., deadline - time.monotonic())) is not False
        except TimeoutError:
            return False

    def close(self, *, worker_timeout=10.0):
        deadline = time.monotonic() + max(0.0, float(worker_timeout))
        self._closed = True
        for worker in self.workers:
            stopped_ev = getattr(worker, 'stopped', None)
            if stopped_ev is not None:
                stopped_ev.set()
        all_stopped = self.invalidate_cold_prefetch(deadline)
        mark_closing = getattr(self.accounts, 'mark_closing', None)
        if isinstance(self.accounts, Accounts):
            if self.accounts.mark_closing(deadline=deadline) is False:
                all_stopped = False
        elif callable(mark_closing):
            mark_closing()
        with ExitStack() as held:
            for lock in (self._coordinator_lock, self._lifecycle_lock):
                if not lock.acquire(timeout=max(0., deadline - time.monotonic())):
                    all_stopped = False
                    break
                held.callback(lock.release)
            else:
                if self._watch and not self.store.closed:
                    self._abandon_watches()
        for worker in self.workers:
            remaining = max(0.0, deadline - time.monotonic())
            if _supported_options(worker.close, timeout=remaining):
                stopped_ok = worker.close(timeout=remaining)
            else:
                stopped_ok = self._close_untimed(worker, worker.close, deadline)
            if stopped_ok is False:
                all_stopped = False
        ws_peer_lock = getattr(self, '_ws_peer_prefetch_lock', None)
        ws_peer_futures = ()
        if ws_peer_lock is not None:
            with ws_peer_lock:
                self._ws_peer_prefetch_closed = True
                self._ws_peer_prefetch_gen = getattr(self, '_ws_peer_prefetch_gen', 0) + 1
                self._ws_peer_rest_cache.clear()
                self._ws_peer_prefetch_inflight.clear()
                ws_peer_futures = tuple(self._ws_peer_prefetch_futures)
                self._ws_peer_prefetch_futures.clear()
        for fut in ws_peer_futures:
            fut.cancel()
        ws_peer_pool = getattr(self, '_ws_peer_prefetch_pool', None)
        if ws_peer_pool is not None:
            all_stopped = _shutdown_pool(ws_peer_pool, deadline, cancel=True) and all_stopped
        all_stopped = _shutdown_pool(self._cold_prefetch_pool, deadline, cancel=True) and all_stopped
        all_stopped = _shutdown_pool(self._ioc_pool, deadline, cancel=False) and all_stopped
        close_accounts = getattr(self.accounts, 'close', None)
        if isinstance(self.accounts, Accounts):
            if close_accounts(wait=True, deadline=deadline) is False:
                all_stopped = False
        elif callable(close_accounts):
            options = _supported_options(close_accounts, wait=True)
            all_stopped = self._close_untimed(self.accounts, lambda: close_accounts(**options), deadline) and all_stopped
        self.close_complete = all_stopped
        return all_stopped

    def _observe_stop_file(self):
        with self.store.lock:
            try:
                mtime = self.stop_file.stat().st_mtime_ns
            except FileNotFoundError:
                mtime = None
            if mtime != self._last_stop_mtime_ns:
                self._stop_epoch += 1
                self._last_stop_mtime_ns = mtime
                # 严禁在 store.lock 内获取 bus._lock，仅走无锁 deque 投递失效信号。
                self._mark_bus_floors_stale(None)
            return mtime is not None

    def _current_pause_epoch(self):
        with self.store.lock:
            self._observe_stop_file()
            return self.store.watch_pause_epoch(), self._stop_epoch

    def _check_watch_epoch(self, pair):
        if 'watch_pause_epoch' in pair and self._current_pause_epoch() != tuple(pair['watch_pause_epoch']):
            raise ValueError('open_gate_changed')

    @staticmethod
    def _manual_revision(store):
        return catalog_digest([store.meta('mapping', {}).get('at'), store.meta('universe_decisions', {}),
                               store.meta('symbol_mappings', {})])

    def _manual_actual_leverage(self, inst):
        if inst.market.exchange == 'bitget':
            row = (getattr(self.accounts, 'bitget_symbol_configs', None) or {}).get(inst.symbol) or {}
            value = row.get('leverage') if row.get('marginMode') == 'crossed' else None
        else:
            value = (getattr(self.accounts, 'leverages', None) or {}).get(inst.symbol)
        try:
            actual = dec(value) if value is not None else None
        except (ValueError, TypeError, ArithmeticError):
            return None
        return actual if actual is not None and 1 <= actual <= 3 else None

    def _manual_leverage(self, inst):
        return 'verified' if self._manual_actual_leverage(inst) is not None else 'needs_setup'

    def _manual_ws(self, inst):
        if self.ws_books is not None:
            books, token = self.ws_books.read_books([inst], self.clock(), max_age=1., max_skew_ms=300.)
            if books and books[0]:
                epoch, = token.epochs
                if epoch[0] != inst.market.key:
                    raise ValueError('release_rejected')
                return books[0], [self.ws_session, *epoch]
        return None, None

    def manual_open_catalog(self, store, query):
        def items():
            cache = {}
            for item in _catalog(store, self.clock):
                for leg in (item['buy_leg'], item['sell_leg']):
                    key = leg['market_key']
                    if key not in cache:
                        inst = self.market.mapping.get(key)
                        if not inst:
                            break
                        ready = self._manual_ws(inst)[0] is not None
                        source = 'ws' if ready or leg['exchange'] in ('lighter', 'hyperliquid') else 'rest'
                        cache[key] = dict(ws_ready=ready, book_source=source,
                                          leverage_status=self._manual_leverage(inst))
                    leg.update(cache[key])
                else:
                    yield item
        return dict(items=items(), catalog_revision=self._manual_revision(store))

    def _manual_resolve(self, ref, config):
        left, right, mapping = manual_open_policy.parse_pair_ref(ref)
        try:
            instruments = self.universe.resolve([self.market.mapping[k] for k in (left, right)])
        except KeyError:
            raise ValueError('market_unavailable') from None
        for inst in instruments:
            validate_resolved_market(inst.market, inst, self.store)
            if (inst.mapping_id or '') != mapping:
                raise ValueError('mapping_unconfirmed')
            self._check_external_instrument(inst)
        try:
            check_dex_open_switches(instruments, config['values'], maker_open=False)
        except ValueError:
            raise ValueError('dex_disabled') from None
        self._check_instrument_cooldowns(instruments)
        return instruments

    def _manual_books(self, instruments, *, frozen=None):
        books, epochs, missing = [], [], []
        for n, inst in enumerate(instruments):
            book, epoch = self._manual_ws(inst)
            epochs.append(epoch)
            if book:
                books.append(dict(book.to_dict(), book_source='ws', market_key=inst.market.key))
            elif inst.market.exchange in ('lighter', 'hyperliquid'):
                if frozen is None and self.manual_prewarm:
                    self.manual_prewarm(instruments)
                raise ValueError('lighter_ws_unavailable' if inst.market.exchange == 'lighter' else 'book_stale')
            elif frozen is not None:
                books.append(frozen[n])
            else:
                missing.append(n)
                books.append(None)
        if missing:
            fresh = self.fetch_opening_books([instruments[n] for n in missing])
            for n, book in zip(missing, fresh):
                if not book:
                    raise ValueError('book_stale')
                books[n] = dict(book.to_dict(), book_source='rest', market_key=instruments[n].market.key)
        return books, epochs

    @staticmethod
    def _manual_margin(snapshot):
        result = dict(snapshot.get('accounts_margin', {}))
        for route, row in snapshot.get('raw_accounts', {}).items():
            if route in result:
                continue
            cross = route == 'crossex'
            eq = row.get('margin_balance' if cross else 'effEquity')
            free = row.get('available_margin' if cross else 'available')
            if free is None:
                free = row.get('available_balance' if cross else 'availableBalance')
            if free is None and eq is not None and row.get('initial_margin' if cross else 'imr') is not None:
                free = dec(eq) - dec(row['initial_margin' if cross else 'imr'])
            result[route] = dict(available_margin_usd=free, equity_usd=eq,
                                 maintenance_margin_usd=row.get('maintenance_margin' if cross else 'mmr'),
                                 captured_at=snapshot['captured_at'])
        if 'crossex' in result:
            row = result['crossex']
            raw = snapshot.get('raw_accounts', {}).get('crossex', {})
            proof = snapshot.get('margin_coverage') or {}
            if not proof and snapshot.get('raw_positions', {}).get('crossex'):
                try:
                    proof = isolated_margin_coverage(snapshot, snapshot['captured_at']).get('margin_coverage', {})
                except (KeyError, ValueError, TypeError, ArithmeticError):
                    raise ValueError('margin_unverified') from None
            if proof.get('method') == 'isolated_reserve_unknown':
                raise ValueError('margin_unverified')
            # The coverage proof already deducts isolated collateral and positive PnL.
            bounds = [src['cross_balance_lower_usd'] for src in (proof, raw, row, snapshot)
                      if src.get('cross_balance_lower_usd') is not None]
            if bounds:
                try:
                    equity = min(map(dec, bounds))
                    if row.get('equity_usd') is not None:
                        equity = min(equity, dec(row['equity_usd']))
                    free = row.get('available_margin_usd')
                    if raw.get('initial_margin') is not None:
                        with risk_decimal_context(rounding=ROUND_FLOOR):
                            cap = equity - max(dec(0), dec(raw['initial_margin']))
                        free = cap if free is None else min(cap, dec(free))
                    mm = row.get('maintenance_margin_usd')
                    result['crossex'] = dict(row, equity_usd=equity, available_margin_usd=min(equity, dec(free)),
                        maintenance_margin_usd=mm if mm is not None else proof.get('maintenance_usd'))
                except (ValueError, TypeError, ArithmeticError):
                    raise ValueError('margin_unverified') from None
        return result

    def _manual_caps(self, config, base, owner=None):
        caps = exec_settings.effective_caps(config['values'], self._manual_config, self.limits)
        pairs = [p for p in self.store.pairs(active=True) if p['id'] != owner]
        if any(p['base'] == base for p in pairs):
            raise ValueError('base_occupied')
        caps.update(open_pairs=len(pairs), manual_open_pairs=sum(p.get('origin') == 'manual' for p in pairs))
        if len(pairs) >= caps['effective_max_pairs']:
            raise ValueError('position_limit')
        if caps['manual_open_pairs'] >= caps['manual_max_open_pairs']:
            raise ValueError('manual_position_limit')
        return caps

    def _manual_funding(self, instruments, fallback=None):
        if hasattr(self.market, 'phase3_funding'):
            return self.market.phase3_funding(instruments, self.clock(), cache_only=fallback is not None,
                                              current_ttl=self._funding_ttl)
        return fallback if fallback is not None else self.market.funding(instruments)

    def compute_manual_preflight(self, payload):
        if payload['catalog_revision'] != self._manual_revision(self.store):
            raise ValueError('catalog_changed')
        config = self.settings.read()
        insts = self._manual_resolve(payload['pair_ref'], config)
        pause, stop = self._current_pause_epoch()
        if self._last_stop_mtime_ns is not None:
            raise ValueError('opening_paused')
        try:
            funding = self._manual_funding(insts)
        except (ValueError, OSError):
            raise ValueError('funding_unknown_or_near') from None
        try:
            turnovers = self.market.turnovers(insts)
        except (ValueError, OSError):
            turnovers = [None, None]
        # 全部慢网络预取（费率与 OI 原始载荷）前置到抓取盘口之前，避免把新鲜盘口拖过 1s 红线
        try:
            fees = self.fees_for(insts, self.clock())
        except ValueError:
            if hasattr(self.accounts, 'fees'):
                try:
                    self.accounts.fees(insts, prune=False, max_age_seconds=3600, refresh_leverage=False)
                except (ValueError, OSError):
                    pass
            try:
                fees = self.fees_for(insts, self.clock())
            except ValueError:
                raise ValueError('fees_unavailable') from None
        oi_payloads = None
        has_payload_api = hasattr(self.market, 'open_interest_payloads')
        if has_payload_api:
            try:
                oi_payloads = self.market.open_interest_payloads(insts, timeout=4)
            except (ValueError, OSError, TimeoutError):
                oi_payloads = None
        books, epochs = self._manual_books(insts)
        common = [Book(b['bids'], b['asks'], b['received_at'], b.get('exchange_at')) for b in books]
        if oi_payloads is not None:
            try:
                oi = value_open_interests(insts, common, oi_payloads, self.clock())
            except (ValueError, OSError):
                oi = [None, None]
        elif not has_payload_api:
            try:
                oi = self.market.open_interests(insts, common)
            except (ValueError, OSError):
                oi = [None, None]
        else:
            oi = [None, None]
        native = []
        with risk_decimal_context():
            for i, book in zip(insts, books):
                raw = dict(book)
                for side in ('bids', 'asks'):
                    raw[side] = [[str(dec(p)*i.multiplier), str(dec(q)/i.multiplier)] for p, q in book[side]]
                native.append(raw)
        snapshot = self.account_cache.read()
        caps = self._manual_caps(config, insts[0].base)
        caps['current_open_usd'] = self.limits.exposure(snapshot)
        now = self.clock()
        try:
            fx_band = self._trading_fx_band(insts, now)
        except ValueError:
            raise ValueError('fx_unavailable') from None
        result = manual_open_policy.build_manual_open_plan(
            insts, native, fees, funding, fx_band,
            self._manual_margin(snapshot), caps, payload['size'], payload['max_slippage_bps'],
            payload['min_net_spread_bps'], oi, turnovers, False, now,
            [self._manual_leverage(i) for i in insts], pause, stop, epochs, values=config['values'],
            funding_ttl=self._funding_ttl, floor=exec_settings.manual_min_net_spread_floor_bps(self._manual_config))
        legs = result['preview']['legs']
        result['plan'].update(mode=exec_settings.manual_open_mode(self._manual_config, self.store), config_at_open=config, base=insts[0].base, legs=legs,
                              reserved_usd=fmt_decimal(sum(dec(l['notional_usd']) for l in legs)))
        return result

    def _manual_guard(self, pair, orders, instruments):
        pause, stop = self._current_pause_epoch()
        if self._last_stop_mtime_ns is not None:
            raise ValueError('opening_paused')
        books, epochs = self._manual_books(instruments, frozen=pair['last_books'])
        pair['last_books'] = books
        pair['funding'] = self._manual_funding(instruments, pair['funding'])
        now = self.clock()
        fees = self.fees_for(instruments, now)
        fx = self._trading_fx_band(instruments, now)
        pricing = manual_open_policy.evaluate_manual_send_guard(
            pair, orders, fees, now, fx_band=fx, funding_ttl=self._funding_ttl, max_leg_usd=self.limits.leg,
            current_pause_epoch=pause, current_stop_epoch=stop, ws_epochs=epochs)
        legs = []
        with risk_decimal_context(rounding=ROUND_CEILING):
            for n, (i, order, book, leg) in enumerate(zip(instruments, orders, books, pair['legs'])):
                px = dec(order['price'])
                if n:
                    px = max(px, dec(book['bids'][0][0])*i.multiplier)
                usd = dec(order['quantity'])*px*manual_open_policy._upper(i, fx, now)
                if leg['oi_usd'] is not None and usd > dec(leg['oi_usd'])*dec(pair['config_at_open']['values']['oi_fraction']):
                    raise ValueError('oi_fraction_exceeded')
                lev = dec(leg['leverage'])
                actual = self._manual_actual_leverage(i)
                if actual is None and pair['mode'] == 'live':
                    raise ValueError('leverage_setup_failed')
                if actual is not None:
                    lev = min(lev, actual)
                legs.append(dict(leg, est_initial_margin_usd=usd/lev + usd*dec(fees[n])*2))
        snapshot = self.account_cache.read()
        if pair.setdefault('manual_snapshot_version', snapshot['snapshot_version']) != snapshot['snapshot_version']:
            raise ValueError('release_rejected')
        manual_open_policy._accounts(legs, self._manual_margin(snapshot), now)
        return pricing

    def _require_manual_opening(self, pair):
        latest = self.store.get_pair(pair['id'])
        if (latest is None or latest.get('state') != 'OPENING'
                or latest.get('manual_close_requested') or latest.get('exit_reason')):
            raise ValueError('release_rejected')

    def _manual_gate(self, pair, orders, instruments):
        self._require_manual_opening(pair)
        slot = self.store.get_open_slot() or {}
        if (slot.get('owner_pair_id') != pair['id'] or slot.get('generation') != pair['admission_generation']
                or slot.get('request_id') != pair['manual_request_id'] or not self.live or pair.get('mode') != 'live'
                or exec_settings.manual_open_mode(self._manual_config, self.store) != 'live'
                or self.store.meta('live_mode') is not True or (self.limits.program_scope and self._refresh_pending())):
            raise ValueError('release_rejected')
        request = self.store.get_manual_open_request(pair['manual_request_id'])
        if not request or request['state'] != 'EXECUTING' or request['pair_id'] != pair['id']:
            raise ValueError('release_rejected')
        deadline = min(request['start_deadline_ms'], slot['expires_ms'])
        if self.clock()*1000 >= deadline:
            raise ValueError('start_deadline_exceeded')
        self._manual_caps(pair['config_at_open'], pair['base'], pair['id'])
        if not self.can_open({o['cid'] for o in orders}):
            raise ValueError('open_gate_changed')
        pricing = self.check_send_size(pair, orders, instruments)
        pair['fill'].update(pricing)
        pair['funding_exit_deadline'] = float(earliest_exit_deadline(pair['funding']))
        with self.store.transaction():
            self._require_manual_opening(pair)
            self.store.pair(pair)
        for order in orders:
            self.check_order(order)
        previous = pair['last_books']
        pricing = self._manual_guard(pair, orders, instruments)
        if previous != pair['last_books']:
            raise ValueError('release_rejected')
        self._require_manual_opening(pair)
        now = self.clock()
        if now*1000 >= deadline:
            raise ValueError('start_deadline_exceeded')
        manual_open_policy._check_books(instruments, pair['last_books'], pair['config_at_open']['values'], now)
        manual_open_policy._funding(pair['funding'], now, self._funding_ttl)
        for order in orders:
            self.limits.recheck_open_ttl(order['cid'], now)
        pause, stop = self._current_pause_epoch()
        if (self._last_stop_mtime_ns is not None
                or pause != pair['manual_guard']['pause_epoch']
                or stop != pair['manual_guard']['stop_epoch']):
            raise ValueError('opening_paused')
        return pricing

    def _manual_transition(self, row, state, error=None, result=None):
        if not self.store.cas_manual_open_request(row['request_id'], row['revision'], state=state,
                updated_ms=int(self.clock()*1000), error_code=error, result=result):
            raise ValueError('manual_revision_changed')
        if state in ('OPENED', 'RECOVERED_FLAT', 'NO_FILL', 'REJECTED', 'EXPIRED'):
            self.store.release_open_slot(row['pair_id'])

    def _manual_admission(self, row, *, dispatch=False):
        plan = row['plan']
        mode = exec_settings.manual_open_mode(self._manual_config, self.store)
        if mode == 'off' or mode != plan['mode']:
            raise ValueError('manual_open_disabled')
        if mode == 'live' and (not self.live or self.store.meta('live_mode') is not True):
            raise ValueError('live_required')
        if self.shutdown_requested:
            raise ValueError('engine_shutting_down')
        if self.store.meta('state') in ('HALTED', 'HALTING'):
            raise ValueError('engine_halted')
        if self.store.meta('flatten_requested'):
            raise ValueError('flatten_pending')
        if self._observe_stop_file():
            raise ValueError('opening_paused')
        guard = plan['manual_guard']
        if (guard['pause_epoch'], guard['stop_epoch']) != self._current_pause_epoch():
            raise ValueError('release_rejected')
        if self.risk != 'RUN':
            raise ValueError('risk_stopped')
        if self.store.meta('position_mismatch'):
            raise ValueError('position_mismatch')
        if self.stops or self.store.meta('stop_locks'):
            raise ValueError('stop_locked')
        slot = self.store.get_open_slot()
        if ((not dispatch and slot) or (dispatch and (not slot or slot['owner_pair_id'] != row['pair_id']))
                or self.executor.pending_writes or self.active_maker_pair()
                or next(self.executor.iter_orders(states=(*NONTERMINAL, 'INTENT')), None)
                or next(self.executor.iter_orders(accounting_pending=True), None)):
            raise ValueError('opening_in_progress')
        self._check_open_config(plan['config_at_open'])
        caps = self._manual_caps(plan['config_at_open'], plan['base'])
        try:
            snapshot = self.account_cache.read()
            if self.limits.program_scope:
                if self._refresh_pending():
                    raise ValueError
                require_program_proof(self.store, snapshot, self.clock())
                if not program_contracts(self.store).issubset(map(tuple, snapshot.get('program_contracts', []))):
                    raise ValueError
        except (KeyError, TypeError, ValueError, ExternalUnverifiable):
            raise ValueError('snapshot_pending') from None
        if dispatch and not self._can_open(opening_pair=row['pair_id']):
            raise ValueError('release_rejected')
        used = self.limits.exposure(snapshot)
        if not dispatch:
            used += dec(plan['reserved_usd'])
        if used > caps['effective_total_cap_usd']:
            raise ValueError('total_notional_limit')

    def _manual_claim(self):
        with self._coordinator_lock, self.executor.lock, self.store.transaction():
            row = next(iter(self.store.active_manual_open_requests(('ACCEPTED',))), None)
            if not row:
                return
            ms = int(self.clock()*1000)
            maker = self.active_maker_pair()
            if ms >= row['start_deadline_ms']:
                if row['error_code'] == 'snapshot_pending':
                    self._manual_transition(row, 'REJECTED', 'snapshot_pending')
                else:
                    self._manual_transition(row, 'EXPIRED', 'maker_busy_timeout' if maker or
                        row['error_code'] == 'maker_busy_timeout' else 'start_deadline_exceeded')
                return
            if maker and maker.get('maker_phase') == 'RESTING':
                if row['error_code'] != 'maker_busy_timeout':
                    self._manual_transition(row, 'ACCEPTED', 'maker_busy_timeout')
                return
            try:
                self._manual_admission(row)
            except ValueError as exc:
                code = self._sanitize_reject_reason(exc)
                if code == 'snapshot_pending':
                    if row['error_code'] != code:
                        self._manual_transition(row, 'ACCEPTED', code)
                    return 'refresh'
                self._manual_transition(row, 'REJECTED', code)
                return
            plan = row['plan']
            generation = self.store.next_open_generation()
            self.store.set_open_slot(dict(owner_pair_id=row['pair_id'], origin='manual', request_id=row['request_id'],
                base=plan['base'], contracts=[[l['route'], l['execution_symbol']] for l in plan['legs']],
                reserved_usd=plan['reserved_usd'], generation=generation, acquired_ms=ms, expires_ms=row['start_deadline_ms']))
            self._manual_transition(row, 'DISPATCHING')
            return self.store.get_manual_open_request(row['request_id']), generation

    def _manual_prepare(self, row, generation):
        plan = row['plan']
        insts = self._manual_resolve(plan['pair_ref'], plan['config_at_open'])
        if [i.dump() for i in insts] != plan['instruments']:
            raise ValueError('catalog_changed')
        if plan['mode'] == 'live':
            def allowed():
                with self.executor.lock, self.store.lock:
                    try:
                        self._manual_admission(row, dispatch=True)
                        return self.clock()*1000 < row['start_deadline_ms']
                    except ValueError:
                        return False
            try:
                contracts = [(l['route'], l['execution_symbol']) for l in plan['legs']]
                self.accounts.ensure_opening_leverage(contracts, self.store, allowed, instruments=insts)
                if isinstance(self.accounts, Accounts):
                    self.accounts.check_instruments(insts)
            except Exception:
                raise ValueError('leverage_setup_failed') from None
        funding = self._manual_funding(insts)
        books, epochs = self._manual_books(insts)
        if epochs != plan['manual_guard']['ws_epochs']:
            raise ValueError('release_rejected')
        now = self.clock()
        q = dec(plan['common_qty'])
        fill = dict(quantity=str(q), buy=walk(books[0]['asks'], quantity=q), sell=walk(books[1]['bids'], quantity=q))
        pair = dict(plan, id=row['pair_id'], state='OPENING', trigger_id='manual:'+row['request_id'],
                    manual_request_id=row['request_id'], manual_reason=row['reason'], admission_generation=generation,
                    baseline_at_open=None, excess_at_open=None, last_books=books, funding=funding,
                    funding_exit_deadline=float(earliest_exit_deadline(funding)), opened_at=now, fill=fill,
                    last_good=[b['received_at'] for b in books], remaining=['0','0'], next_track=now+3,
                    single_failure=False, repair_attempts=0, round=0, turnovers=[l['turnover_24h_usd'] for l in plan['legs']])
        intents = []
        for n, order in enumerate(pair.pop('orders')):
            intent = self.new_intent(pair, n, q, dec(order['price'])/insts[n].multiplier, False)
            intent.update(order)
            intents.append(intent)
        fill.update(self._manual_guard(pair, intents, insts))
        return pair, intents, insts

    def _has_manual_store(self):
        return hasattr(self.store, 'active_manual_open_requests') and hasattr(self.store, 'get_open_slot')

    def run_manual_open(self):
        if not self._has_manual_store() or not self.store.active_manual_open_requests(('ACCEPTED',)):
            return
        claim = self._manual_claim()
        if not claim:
            return
        if claim == 'refresh':
            if self.request_account_refresh:
                self.request_account_refresh()
            return
        row, generation = claim
        try:
            pair, intents, insts = self._manual_prepare(row, generation)
            with self._coordinator_lock, self.executor.lock, self.store.transaction():
                self._manual_admission(row, dispatch=True)
                if (self.clock()*1000 >= row['start_deadline_ms']
                        or self.store.get_open_slot()['generation'] != generation):
                    raise ValueError('start_deadline_exceeded')
                self.check_send_config(pair, insts)
                self._check_instrument_cooldowns(insts)
                pricing = self._manual_guard(pair, intents, insts)
                if pair['mode'] == 'shadow':
                    pair['state'] = 'SHADOW'
                    self.store.pair(pair)
                    self.store.save_orders([dict(i, state='SHADOW', reason='manual_shadow', filled='0',
                                                  accounting_pending=False) for i in intents], 'SHADOW')
                    self._manual_transition(row, 'NO_FILL', result=dict(shadow=True, pricing=pricing))
                    return pair
                self.store.pair(pair)
                for intent in intents:
                    self.executor.prepare(intent)
                self._manual_transition(row, 'EXECUTING')
        except Exception as exc:
            with self._coordinator_lock, self.executor.lock, self.store.transaction():
                self._manual_transition(row, 'REJECTED', self._sanitize_reject_reason(exc))
            return
        try:
            with self._coordinator_lock:
                self.executor.execute_pair(intents)
                pair = self.store.get_pair(pair['id'])
                self.refresh_pair(pair)
                if pair['state'] == 'OPEN' and len(set(map(dec, pair['remaining']))) > 1:
                    self.balance(pair)
                self.reconcile_manual_open_requests()
                return pair
        finally:
            if self.request_account_refresh:
                self.request_account_refresh()

    def _manual_projection(self, store, row, now):
        state, result = row['state'], row.get('result') or {}
        pid = row['pair_id']
        if state not in ('EXECUTING', 'RECOVERING', 'VERIFYING', 'ATTENTION'):
            return state, result
        if isinstance(store, Store):
            pair, orders = store.get_pair(pid), list(store.iter_orders(pair_id=pid))
        else:
            raw = store.conn.execute('SELECT value FROM pairs WHERE id=?', (pid,)).fetchone()
            pair = store.budget.decode_exact(raw[0]) if raw else None
            orders = [store.budget.decode_exact(r[0]) for r in store.conn.execute(
                "SELECT value FROM orders WHERE json_extract(value,'$.pair_id')=?", (pid,))]
        entries = sorted((o for o in orders if not o['reduce_only']), key=lambda o:o['leg'])
        if not pair or [o['leg'] for o in entries] != [0, 1]:
            return 'ATTENTION', result
        mult = [Instrument.load(i).multiplier for i in pair['instruments']]
        net = [dec(0), dec(0)]
        for o in orders:
            n = o['leg']
            net[n] += dec(o.get('filled', 0))*mult[n]*(-1 if o['reduce_only'] else 1)
        legs = [dict(leg=n, order_state=o['state'], requested_common_qty=fmt_decimal(dec(o['quantity'])*mult[n]),
                     filled_common_qty=fmt_decimal(dec(o.get('filled',0))*mult[n]),
                     average_fill_price=o.get('vwap'),
                     fee_usd=o.get('fee') if not o.get('accounting_pending') and o['instrument']['spec']['quote']=='USDT' else None,
                     accounting_pending=bool(o.get('accounting_pending'))) for n,o in enumerate(entries)]
        result = dict(legs=legs, unhedged_common_qty=fmt_decimal(abs(net[0]-net[1])),
                      filled_ratio=fmt_decimal(min(net)/dec(row['plan']['common_qty'])))
        if (pair.get('repair_stopped') or pair.get('position_mismatch') or store.meta('position_mismatch')
                or min(net) < 0):
            return 'ATTENTION', result
        if any(o['state'] in (*NONTERMINAL, 'INTENT') for o in orders) or net[0] != net[1]:
            return 'RECOVERING', result
        if self.executor.pending_writes or pair.get('accounting_pending') or any(o.get('accounting_pending') for o in orders):
            return 'VERIFYING', result
        if not any(dec(o.get('filled',0)) for o in entries):
            return ('REJECTED' if all(o['state']=='UNSENT' for o in entries) else 'NO_FILL'), result
        if net[0] and any(o['state'] != 'TERMINAL' for o in entries):
            return 'RECOVERING', result
        snapshot = store.meta('account_snapshot') or {}
        at = snapshot.get('captured_at', 0)
        latest = max(max(float(o.get('fill_observed_at',0)), float(o.get('terminal_ms') or 0)/1000,
                         float(o.get('fill_ms') or 0)/1000) for o in orders)
        waiting = pair.get('maker_position_wait')
        if waiting and (pair['state'] != 'CLOSED' or any(net)):
            return 'VERIFYING', result
        if waiting:
            latest = max(latest, float(pair.get('remote_captured_at') or 0))
        if (not 0 <= now-at <= 10 or at <= latest or pair.get('remote_pending')
                or store.meta('account_snapshot_error') or type(snapshot.get('snapshot_version')) is not int
                or snapshot.get('snapshot_version') != store.meta('account_snapshot_version')
                or not isinstance(snapshot.get('positions'), dict)):
            return 'VERIFYING', result
        for n in (0, 1):
            key = self.position_key(pair, n)
            if self.limits.program_scope and key.split('|')[:2] not in snapshot.get('program_contracts', []):
                return 'VERIFYING', result
            observed = dec(snapshot['positions'].get(key, 0))*mult[n]
            if waiting and observed:
                if now >= float(pair.get('maker_position_deadline') or 0):
                    return 'ATTENTION', result
                return 'VERIFYING', result
            if observed > net[n]:
                return 'ATTENTION', result
            if observed < net[n]:
                return 'VERIFYING', result
        return ('OPENED' if net[0] else 'RECOVERED_FLAT'), result

    def project_manual_open_status(self, store, row, now):
        state, result = self._manual_projection(store, row, now)
        terminal = state in ('EXPIRED', 'REJECTED', 'OPENED', 'NO_FILL', 'RECOVERED_FLAT')
        return dict(client_request_id=row['request_id'], pair_id=row['pair_id'], state=state,
                    state_revision=row['revision'], terminal=terminal, server_time_ms=int(now*1000),
                    boot_id=row['boot_id'], expires_at_ms=row['start_deadline_ms'], error_code=row['error_code'],
                    warning_codes=[], required_acks=[], preview=None, legs=result.get('legs', []),
                    unhedged_common_qty=result.get('unhedged_common_qty'), filled_ratio=result.get('filled_ratio'),
                    recovery_state=state if state in ('RECOVERING','ATTENTION') else None,
                    requires_attention=state=='ATTENTION', exit_profile='manual_v1', poll_after_ms=0 if terminal else 300,
                    shadow=result.get('shadow', False))

    def reconcile_manual_open_requests(self):
        if not self._has_manual_store():
            return
        with self._coordinator_lock, self.executor.lock, self.store.lock:
            for row in self.store.active_manual_open_requests(('EXECUTING','VERIFYING','RECOVERING','ATTENTION')):
                if self._pair_owned(row['pair_id']):
                    continue
                with self.store.transaction():
                    state, result = self._manual_projection(self.store, row, self.clock())
                    if state == 'RECOVERED_FLAT':
                        pair = self.store.get_pair(row['pair_id'])
                        if pair.pop('maker_position_wait', False):
                            pair.pop('maker_position_deadline', None)
                            pair['maker_observed_remaining'] = ['0', '0']
                            self.store.pair(pair)
                    if state != row['state'] or result != row['result']:
                        self._manual_transition(row, state, 'release_rejected' if state=='REJECTED' else None, result)

    def recover_manual_open_on_startup(self):
        if not self._has_manual_store():
            return
        with self._coordinator_lock, self.executor.lock, self.store.transaction():
            for row in self.store.active_manual_open_requests():
                pid = row['pair_id']
                pair = self.store.get_pair(pid)
                if row['state'] in ('ACCEPTED','DISPATCHING'):
                    if not next(self.store.iter_orders(pair_id=pid), None):
                        self._manual_transition(row, 'EXPIRED', 'restart_before_send')
                        continue
                    self._manual_transition(row, 'EXECUTING')
                if pair:
                    if not self.store.get_open_slot():
                        plan = row['plan']
                        self.store.set_open_slot(dict(owner_pair_id=pid, origin='manual', request_id=row['request_id'],
                            base=pair['base'], contracts=[[l['route'], l['execution_symbol']] for l in plan['legs']],
                            reserved_usd=plan['reserved_usd'], generation=self.store.next_open_generation(),
                            acquired_ms=int(self.clock()*1000), expires_ms=row['start_deadline_ms']))
                    self.refresh_pair(pair)
        self.reconcile_manual_open_requests()

    def active_maker_pair(self):
        return next((p for p in self.store.iter_pairs(active=True) if p.get('entry_mode') == 'maker_taker'
                     and p.get('maker_phase') not in (None, 'DONE')), None)

    def can_open(self,ignore_cids=()):
        return self._can_open(ignore_cids)

    def _opening_block(self, pair_id=None, *, ignore_cids=()):
        manual = self._has_manual_store()
        slot = self.store.get_open_slot() if manual else None
        if slot and pair_id is None and ignore_cids:
            ids = {(self.executor.order(cid) or {}).get('pair_id') for cid in ignore_cids}
            if len(ids) == 1:
                pair_id = ids.pop()
        if slot and slot['owner_pair_id'] == pair_id and slot.get('origin') == 'manual':
            owner = self.store.get_pair(pair_id)
            if owner is None or owner.get('origin') == 'manual':
                return None
        if self.store.meta('auto_opening_paused', False):
            return 'auto_opening_paused'
        if (manual and self.store.cached_meta('manual_open_active', False)
                and self.store.active_manual_open_requests(('ACCEPTED', 'DISPATCHING', 'EXECUTING'))):
            return 'manual_open_pending'
        if slot and slot['owner_pair_id'] != pair_id:
            return 'opening_in_progress'

    def _is_trusted_manual_open(self, pair_id=None, *, ignore_cids=()):
        if pair_id is None and not ignore_cids:
            return False
        if getattr(self, 'store', None) is None or not self._has_manual_store():
            return False
        slot = self.store.get_open_slot()
        if not slot or slot.get('origin') != 'manual':
            return False
        if pair_id is None and ignore_cids:
            executor = getattr(self, 'executor', None)
            if executor is None or not hasattr(executor, 'order'):
                return False
            ids = {(executor.order(cid) or {}).get('pair_id') for cid in ignore_cids}
            if len(ids) == 1:
                pair_id = ids.pop()
        if not pair_id or slot.get('owner_pair_id') != pair_id:
            return False
        owner = self.store.get_pair(pair_id)
        return owner is None or owner.get('origin') == 'manual'

    def _alert_wave68_config_invalid(self, detail):
        now = self.clock()
        alert_lock = getattr(self, '_alert_lock', None)
        should_emit = False
        with (alert_lock if alert_lock is not None else nullcontext()):
            last = getattr(self, '_last_wave68_cfg_alert', None)
            if last is None or last[0] != detail or not 0 <= now - last[1] < 60:
                self._last_wave68_cfg_alert = (detail, now)
                should_emit = True
        if should_emit:
            try:
                self.alert('wave68_config_invalid', details={'config_error': detail})
            except Exception:
                pass

    def _can_open(self, ignore_cids=(), *, reserved_pair=None, opening_pair=None):
        if self.shutdown_requested or not self._runtime_current():
            return False
        if not self._is_trusted_manual_open(opening_pair or reserved_pair, ignore_cids=ignore_cids):
            try:
                open_excluded_exchanges()
                _ws_peer_prefetch_cooldown_seconds()
            except ValueError as cfg_err:
                self._alert_wave68_config_invalid(str(cfg_err))
                return False
            else:
                self._last_wave68_cfg_alert = None
        if getattr(getattr(self, 'settings', None), 'ceilings', None):
            alert_lock = getattr(self, '_alert_lock', None)
            with (alert_lock if alert_lock is not None else nullcontext()):
                cfg = self.settings.read()
                breaches = self.settings.ceiling_breaches(cfg['values'])
                if breaches:
                    now = self.clock()
                    last = getattr(self, '_last_deployment_alert', None)
                    if last is None or last[0] != breaches or not 0 <= now - last[1] < 60:
                        self._last_deployment_alert = (breaches, now)
                        try:
                            self.alert('deployment_cap_exceeded', details=breaches)
                        except Exception:
                            # Alert storage can fail along with runtime_config.
                            # Keep entries blocked and position management running.
                            pass
                    return False
                self._last_deployment_alert = None
                if cfg.get('fallback'):
                    return False
        if self.executor.pending_writes:
            return False
        active = self.store.pairs(active=True)
        self._cold_active_bases = frozenset(p.get('base') for p in active)
        if any(p.get('entry_mode') == 'maker_taker' and p.get('maker_phase') not in (None, 'DONE')
               and p['id'] != reserved_pair for p in active):
            return False
        if self._observe_stop_file():
            return False
        try:
            if self.limits.program_scope:
                self.require_external_income()
            elif self.account_cache.value is not None:
                notional_values(self.account_cache.read(),self.clock())
        except (ValueError,TypeError,KeyError):
            return False
        exposed=any(p.get('remote_pending') or len(set(map(dec,p.get(field,['0','0']))))>1
                    for p in active
                    for field in ('remaining','remote_remaining'))
        since = self.clock() * 1000 - 3600000
        if hasattr(self.store, 'recent_rejections'):
            recent, rejected = self.store.recent_rejections(since, ignore_cids)
        else:
            recent = rejected = 0
            for order in self.executor.iter_orders(sent_since=since):
                if order['cid'] not in ignore_cids and order.get('post_only_cancelled') is not True:
                    recent += 1
                    rejected += order['state'] == 'REJECTED' or order.get('rejected', False)
        if (exposed or self.risk != 'RUN' or self._equity_admin_active or self.stops
                or self.executor.pending_writes or (recent and dec(rejected)/recent > dec('.3'))
                or any(o['cid'] not in ignore_cids and not (o['state'] == 'INTENT' and o['cid'] in self.executor.owned)
                       for o in self.executor.iter_orders(states=(*NONTERMINAL, 'INTENT')))):
            return False
        store = self.store
        if (type(store) is Store
                and method_unhooked(store, 'meta', _ORIG_STORE_META)
                and method_unhooked(store, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION)
                and method_unhooked(store, 'cached_meta', _ORIG_STORE_CACHED_META)):
            # Include manual admission in the existing gate read. Only a busy
            # gate needs the detailed owner/request checks below.
            with store.lock:
                flags = {key: json.loads(value) for key, value in store.db.execute(
                    "SELECT key,value FROM meta WHERE key IN "
                    "('single_failures','position_mismatch','daily_loss_day','flatten_requested','state',"
                    "'manual_open_active','open_slot','auto_opening_paused')")}
            meta = flags.get
            check_block = meta('manual_open_active') or meta('open_slot') or meta('auto_opening_paused')
        else:
            meta = getattr(store, 'cached_meta', store.meta)
            check_block = True
        if check_block and self._opening_block(opening_pair or reserved_pair, ignore_cids=ignore_cids):
            return False
        return (meta('single_failures', 0) < 3 and not meta('position_mismatch')
                and meta('daily_loss_day') != day(self.clock()) and not meta('flatten_requested')
                and meta('state') not in ('HALTED', 'HALTING') and 0 <= self.clock()-self.last_reconcile < 60)

    def startup(self,bases=()):
        maker.max_open_tick_bps()
        recover_watches = getattr(self.store, 'recover_watches', None)
        if recover_watches is not None:
            recover_watches()
        self.store.assert_startable()
        previous=self.store.meta('live_mode')
        if previous is not None and previous!=self.live and self.store.pairs(active=True):
            raise ValueError('mode_change_with_live_positions')
        self.store.set_meta('live_mode',self.live)
        known={o['cid'] for o in self.executor.iter_orders(states=NONTERMINAL)
               if o['instrument']['market']['exchange']=='bitget'}
        known_cross={o['cid'] for o in self.executor.iter_orders(states=NONTERMINAL)
                     if o['instrument']['market']['exchange']!='bitget'}
        known_cross_oids={(o['instrument']['symbol'], str(o['oid']))
                          for o in self.executor.iter_orders(states=NONTERMINAL)
                          if o['instrument']['market']['exchange']!='bitget'
                          and o.get('close_position_api') is True and o.get('oid')}
        # Even a failed account/mode check cannot strand a durable INTENT or SENT.
        if self.limits.program_scope:
            retain_crash_claims(self.store)
        self.executor.recover()
        self.recover_manual_open_on_startup()
        # RESTING must be checked before the existing crash path moves it to RECOVERY.
        self.recover_wave7_routes_on_startup()
        for pair in self.store.pairs(active=True):
            if pair.get('maker_phase') not in (None,'DONE'):
                if pair.get('maker_phase') == 'HEDGE_PENDING':
                    self._clear_hedge_retry_state(pair)
                pair['maker_phase']='RECOVERY'
                self.store.pair(pair)
                continue
            self.refresh_pair(pair)
            if self.needs_recovery(pair):
                self.recover_pair(pair)
        # 存量订单与仓位恢复之后再做 Wave 6.8 环境配置告警，绝不阻断恢复、对冲与紧急平仓；非法时由 _can_open / ingest_ws 严禁新增自动开仓。
        try:
            open_excluded_exchanges()
            _ws_peer_prefetch_cooldown_seconds()
        except ValueError as cfg_err:
            self._alert_wave68_config_invalid(str(cfg_err))
        # 合并订单与 pair 恢复后新确认的可信 OID 及恢复单，避免刚绑定的自有挂单被误判为外单。
        known |= {o['cid'] for o in self.executor.iter_orders(states=NONTERMINAL)
                  if o['instrument']['market']['exchange']=='bitget'}
        known_cross |= {o['cid'] for o in self.executor.iter_orders(states=NONTERMINAL)
                        if o['instrument']['market']['exchange']!='bitget'}
        known_cross_oids |= {(o['instrument']['symbol'], str(o['oid']))
                             for o in self.executor.iter_orders(states=NONTERMINAL)
                             if o['instrument']['market']['exchange']!='bitget'
                             and o.get('close_position_api') is True and o.get('oid')}
        started=self.clock()
        try:
            validate = self.accounts.validate_startup
            self.snapshot=validate(**_supported_options(validate, include_crossex_orders=True))
        except Exception:
            if self.store.meta('state')!='HALTING':
                raise
            self.alert('halting_startup_account_unavailable')
            self.start_background(bases)
            self.flatten_all('startup_halt_recovery')
            return
        self.account_cache.publish(self.snapshot,started)
        self._startup_order_lists = {'open_orders','crossex_open_orders'}.intersection(self.snapshot)
        if any(o['clientOid'] not in known for o in self.snapshot.get('open_orders',[])):
            if self.store.meta('state')!='HALTING':
                raise ValueError('foreign_bitget_unfilled_orders')
            self.alert('foreign_bitget_unfilled_orders')
        if self._unknown_cross_orders(self.snapshot.get('crossex_open_orders',()), known_cross, known_cross_oids):
            if self.store.meta('state')!='HALTING':
                raise ValueError('foreign_crossex_unfilled_orders')
            self.alert('foreign_crossex_unfilled_orders')
        self.limits.initialize(self.snapshot)
        recovering = self.active_maker_pair()
        if recovering and self.store.meta('state') != 'HALTING':
            for _ in range(7):
                self.step_maker()
                after = self.active_maker_pair()
                if not after or after == recovering:
                    break
                recovering = after
        # Rebuild from the immutable journal, including crash after terminal before pair save.
        for pair in self.store.pairs(active=True):
            self.refresh_pair(pair)
        if self.store.meta('state')=='HALTING':
            # Refreshers are independent of the coordinator's reduction retry.
            # Expired catalogs/accounts must recover even while openings stay locked.
            self.start_background(bases)
            # A known equity breach must not wait for catalog/fee bootstrap.
            self.flatten_all('startup_equity_drop')
            # Residual exposure stays in-process; tick owns bounded backoff retries.
            return
        self.reconcile()
        if self.store.meta('state')!='HALTED':
            self.start_background(bases)

    def _unknown_cross_orders(self, orders, known, known_oids=frozenset()):
        registered = {r['identity']['symbol'] for r in self.external.records().values() if r['registered']}
        return any(
            o.get('text') not in known
            and (o.get('symbol'), str(o.get('order_id'))) not in known_oids
            and o.get('symbol') not in registered
            for o in orders
        )

    def totals(self,*,program=True):
        if program and self.limits.program_scope:
            value=require_program_proof(self.store,self.snapshot,self.clock())
            return dec(value['program_daily']),dec(value['program_total'])
        total=daily=dec(0)
        today=day(self.clock())
        @lru_cache(maxsize=64)
        def cashflows(pair_id):
            rows = list(self.executor.iter_orders(pair_id=pair_id, exclude_states=('SHADOW','UNSENT')))
            result = {}
            for leg in (0, 1):
                accounted = [o for o in rows if o.get('leg') == leg and not o.get('accounting_pending')]
                try:
                    for row, at, value in replay_pair_cashflows(accounted):
                        sums = result.setdefault(row['cid'], [dec(0),dec(0)])
                        sums[0] += value
                        if day(int(at // 1000)) == today:
                            sums[1] += value
                except (ValueError, KeyError, TypeError):
                    self.alert('entry_accounting_unknown')
            return result
        for row in self.executor.iter_orders(exclude_states=('SHADOW','UNSENT')):
            if row.get('accounting_pending'):
                self.alert('accounting_pending')
            elif not dec(row.get('filled',0)):
                fee = dec(row.get('fee') or 0)
                total -= fee
                if fee and day((row.get('fill_ms') or row['created_at']*1000)/1000)==today:
                    daily -= fee
            else:
                realized, today_cash = cashflows(row['pair_id']).get(row['cid'], (0,0))
                total += realized
                daily += today_cash
        floating=dec(self.snapshot['upnl']) if self.snapshot else dec(0)
        program_floating=floating
        external=bool(self.external.records()) and program
        if external:
            projection=self.external.split(self.snapshot)
            program_floating=dec(projection['upnl'])
            daily+=dec(self.store.meta('external_income',{})['program_funding'])
        offset=self.store.meta('risk_pnl_baseline',{})
        total-=dec(offset.get('total',0))
        if offset.get('day')==today:
            daily-=dec(offset.get('daily',0))
        baseline=self.roll_daily_upnl(self.snapshot or {},(self.snapshot or {}).get('captured_at',self.clock()))
        if external:
            baseline=self.roll_program_upnl(projection,self.snapshot['captured_at'])
        if not baseline or baseline['day']!=today:
            raise DailyBaselinePending('daily_baseline_pending')
        return daily+program_floating-dec(baseline['upnl']),total+floating

    def roll_program_upnl(self,projection,captured):
        today=day(self.clock())
        baseline=self.store.meta('program_daily_upnl')
        last=self.store.meta('program_last_upnl')
        require_program_observation(self.store,baseline)
        require_program_observation(self.store,last)
        observation=dict(upnl=projection['upnl'],positions=projection['upnl_by_position'],captured_at=captured)
        if not baseline or baseline['day']!=today:
            if not last:
                raise ExternalUnverifiable('external_baseline_unverifiable')
            baseline=dict(last,day=today)
            self.store.set_meta('program_daily_upnl',baseline)
        if (not last or captured>=last['captured_at']) and (not stage15_perf_fast_path_enabled() or last != observation):
            self.store.set_meta('program_last_upnl',observation)
        return baseline

    def roll_daily_upnl(self,snapshot,captured_at):
        with self._lifecycle_lock:
            today=day(self.clock())
            baseline=self.store.meta('daily_upnl')
            last=self.store.meta('last_upnl')
            observation=None
            if 'upnl' in snapshot:
                observation=dict(upnl=str(snapshot['upnl']),positions=snapshot.get('upnl_by_position',{}),
                                 captured_at=captured_at)
            if not baseline or baseline['day']!=today:
                source=last if last and day(last['captured_at'])<today else observation
                if source and (source is last or day(captured_at)==today):
                    # Freeze the last PRE-midnight observation before recording any
                    # new-day observation (the position may already be closed).
                    baseline=dict(source,day=today)
                    self.store.set_meta('daily_upnl',baseline)
            if observation and (not last or captured_at>=last['captured_at']) and (not stage15_perf_fast_path_enabled() or last != observation):
                self.store.set_meta('last_upnl',observation)
            return baseline

    def _entry_prices(self, pair, rows, *, fallback=False):
        filled = [o for o in rows if dec(o.get('filled',0)) > 0]
        if fallback:
            filled = [dict(o, vwap=o.get('vwap') or o.get('average_price') or o['price']) for o in filled]
        prices = []
        for leg, raw in enumerate(pair['instruments']):
            price = leg_inventory(filled, leg)['avg_entry_native']
            if price is None and fallback and not filled:
                legacy = [o for o in rows if o['leg'] == leg and not o['reduce_only']]
                if len(legacy) == 1:
                    price = dec(legacy[0].get('vwap') or legacy[0].get('average_price') or legacy[0]['price'])
            prices.append(price / Instrument.load(raw).multiplier if price else None)
        return prices

    def save_tracking_upnl(self,pair,books,now):
        """Persist a per-position exit-price estimate before any tracking close."""
        if not all(books):
            return
        if self.limits.program_scope:
            self.save_program_tracking_upnl(pair,books,now)
            return
        positions=dict((self.store.meta('last_upnl') or {}).get('positions',{}))
        try:
            rows=self.executor.orders(pair_id=pair['id'],exclude_states=('SHADOW','UNSENT'))
            prices=self._entry_prices(pair, rows, fallback=True)
            for n,q in enumerate(self.quantities(pair)):
                key=self.position_key(pair,n)
                if not q:
                    positions.pop(key,None)
                    continue
                price=prices[n]
                mark=dec(walk(books[n].bids if n==0 else books[n].asks,quantity=q)['vwap'])
                positions[key]=str(q*(mark-price)*(1 if n==0 else -1))
        except (KeyError,ValueError,TypeError):
            return
        self.roll_daily_upnl(dict(upnl=str(sum(map(dec,positions.values()),dec(0))),upnl_by_position=positions),now)

    def save_program_tracking_upnl(self,pair,books,now):
        with self.store.lock:
            try:
                # Never seed a program observation from whole-account last_upnl.
                # Project exact contracts, then use only their confirmed fills.
                owned=self.external.split(dict(positions=journal_positions(self.store)),pnl=False)['positions']
                prior=self.store.meta('program_last_upnl') or {}
                positions={k:v for k,v in prior.get('positions',{}).items() if k in owned}
                quantities=journal_positions(self.store,pair_id=pair['id'])
                prices=self._entry_prices(pair,self.executor.orders(pair_id=pair['id'],exclude_states=('SHADOW','UNSENT')))
                fx=(self.store.meta('account_snapshot') or {}).get('external_fx',{})
                for n in (0,1):
                    key=self.position_key(pair,n)
                    native=quantities.get(key,dec(0))
                    if not native:
                        positions.pop(key,None)
                        continue
                    multiplier=Instrument.load(pair['instruments'][n]).multiplier
                    price=prices[n]
                    quantity=native*multiplier
                    mark=dec(walk(books[n].bids if n==0 else books[n].asks,quantity=quantity)['vwap'])
                    value=quantity*(mark-price)*(1 if n==0 else -1)
                    positions[key]=str(usd_value(value,key_currency(key),fx,now,upper=False))
                if set(positions)!=set(owned):
                    raise ValueError('program_position_mark_unknown')
                self.roll_program_upnl(dict(upnl=str(sum(map(dec,positions.values()),dec(0))),
                    upnl_by_position=positions),now)
            except (KeyError,ValueError,TypeError,ArithmeticError):
                # Missing program observations stop openings, never recovery.
                self.alert('program_income_unverifiable')

    def _latest_fill_observation(self):
        if (stage15_perf_fast_path_enabled()
                and isinstance(self.store, Store)
                and getattr(self.executor, 'store', None) is self.store
                and method_unhooked(self.executor, 'iter_orders', _ORIG_EXECUTOR_ITER_ORDERS)
                and method_unhooked(self.store, 'iter_orders', _ORIG_STORE_ITER_ORDERS)
                and method_unhooked(self.store, '_iter_orders_impl', _ORIG_STORE_ITER_ORDERS_IMPL)
                and method_unhooked(self.store, '_pages', _ORIG_STORE__PAGES)
                and method_unhooked(self.store, 'save_order', _ORIG_STORE_SAVE_ORDER)):
            with self.executor.lock:
                has_pending = bool(self.executor.pending_writes)
            if not has_pending:
                return self.store.latest_fill_observation()
        return max((max(float(o.get('fill_observed_at',0)),float(o.get('fill_ms') or 0)/1000,
                        float(o.get('terminal_ms') or 0)/1000)
                    for o in self.executor.iter_orders() if dec(o.get('filled',0))>0),default=0)

    def reconcile_positions(self,snapshot):
        if self.limits.program_scope or self.external.records():
            snapshot=self.external.split(snapshot,pnl=False)
        captured=snapshot['captured_at']
        if (self.executor.pending_writes or next(self.executor.iter_orders(states=NONTERMINAL),None) is not None
                or next(self.executor.iter_orders(accounting_pending=True),None) is not None):
            self.store.set_meta('position_match_streak',0)
            return None
        if captured<=self._latest_fill_observation():
            # The snapshot may have started before an IOC completed. It says
            # nothing about the new position; wait for a later background read.
            return None
        use_fast_pairs = (
            stage15_perf_fast_path_enabled()
            and isinstance(self.store, Store)
            and method_unhooked(self.store, 'iter_pairs', _ORIG_STORE_ITER_PAIRS)
            and method_unhooked(self.store, 'pairs', _ORIG_STORE_PAIRS)
            and method_unhooked(self.store, '_pages', _ORIG_STORE__PAGES)
        )
        def reconciled_pairs():
            if use_fast_pairs:
                seen_ids = set()
                for pair in self.store.pairs(active=True):
                    if isinstance(pair, dict) and pair.get('id') is not None:
                        seen_ids.add(pair['id'])
                    if pair['state']!='CLOSED':
                        self.refresh_pair(pair)
                        self.save_remote(pair,snapshot)
                        self.clear_repair_locks(pair)
                    yield pair
                for pair in self.store.closed_nonzero_remaining_pairs():
                    if isinstance(pair, dict) and pair.get('id') is not None and pair['id'] in seen_ids:
                        continue
                    if isinstance(pair, dict) and pair.get('state')!='CLOSED':
                        self.refresh_pair(pair)
                        self.save_remote(pair,snapshot)
                        self.clear_repair_locks(pair)
                    yield pair
                return
            for pair in self.store.iter_pairs(exclude_states=('SHADOW','SKIPPED')):
                if pair['state']!='CLOSED':
                    self.refresh_pair(pair)
                    self.save_remote(pair,snapshot)
                    self.clear_repair_locks(pair)
                yield pair
        expected=local_positions(reconciled_pairs())
        observed=snapshot['positions']
        if self.limits.program_scope:
            conflicts={k:dict(expected=str(expected.get(k,0)),observed=str(q),
                reason='该合约远端仓位超出程序账本，禁止混仓；仅按程序数量减仓')
                for k,q in snapshot['positions'].items() if dec(q)>expected.get(k,dec(0))}
            if conflicts!=self.store.meta('program_contract_conflicts',{}):
                self.store.set_meta('program_contract_conflicts',conflicts)
                if conflicts:
                    from .alerts import emit
                    emit(self.store,self.clock,'program_contract_mixed',dict(contracts=conflicts),
                         event_kind='PROGRAM_CONTRACT_MIXED',sink=self.alert_sink,status=conflicts)
        same=(all(dec(observed.get(k,0))>=q for k,q in expected.items())
              if self.limits.program_scope else observed==expected)
        previous=self.store.meta('position_snapshot_at',0)
        if captured>previous:
            self.store.set_meta('position_snapshot_at',captured)
            if not same:
                self.store.set_meta('position_mismatch',True)
                self.store.set_meta('position_match_streak',0)
                self.alert('position_mismatch')
            elif self.store.meta('position_mismatch') or 'position_mismatch' in self.stops.reasons:
                # The flag may already be clear after a crash. The durable lock
                # still needs recovery even when another reason owns the UI.
                streak=self.store.meta('position_match_streak',0)+1
                self.store.set_meta('position_match_streak',streak)
                if streak>=3:
                    self.store.set_meta('position_mismatch',False)
                    self.stops.recovered('position_mismatch','POSITION_MATCH_RECOVERED',
                        dict(consecutive=streak,captured_at=captured))
        if same:
            for reason in ('unknown_order','unknown_close','accounting_pending','fills_pending','entry_accounting_unknown'):
                self.stops.discard(reason)
        return same

    def observe_margin_modes(self,snapshot):
        # Parsing is observational. Only verified registered contracts may be
        # isolated; program and unregistered exposure retain an opening lock.
        try:
            projection=self.external.split(snapshot,pnl=False)
        except ExternalUnverifiable:
            projection=snapshot
        isolated=any(v['margin_mode']=='ISOLATED' and k in projection['positions']
                     for k,v in position_attributes(snapshot).items())
        if isolated:
            self.alert('isolated_position')
        else:
            self.stops.recovered('isolated_position','POSITION_MARGIN_MODE_RECOVERED',
                                 dict(captured_at=snapshot['captured_at']))

    def _account_cache_fresh(self):
        fresh = getattr(self.account_cache, 'fresh', None)
        if callable(fresh):
            return bool(fresh())
        try:
            self.account_cache.read()
            return True
        except Exception:
            return False

    def reconcile_if_refresh_pending(self):
        with self._coordinator_lock:
            return self._reconcile_if_refresh_pending()

    def _refresh_pending(self):
        return (self.store.meta('external_income') or {}).get('reason') == 'external_refresh_pending'

    def _refresh_pending_error(self, error):
        return (str(error) == 'external_income_unverifiable' and getattr(error, 'refresh_pending', True)
                and self._refresh_pending())

    def _certify_refresh_pending_locally(self):
        """Admission only. Caller owns the coordinator lock; publication and journal reads are atomic."""
        try:
            snapshot = self.account_cache.read()
        except (ValueError, KeyError, TypeError, ArithmeticError):
            return False
        with self.executor.lock, self.store.lock:
            today = day(self.clock())
            if (not self.limits.program_scope or not self._refresh_pending() or self.active_maker_pair()
                    or self._equity_admin_active or self.stops or self._observe_stop_file()
                    or self.store.meta('state') in ('HALTING', 'HALTED') or self.store.meta('flatten_requested')
                    or self.store.meta('position_mismatch') or self.store.meta('daily_loss_day') == today
                    or not self._account_cache_fresh() or self.executor.pending_writes
                    or next(self.executor.iter_orders(states=NONTERMINAL), None) is not None
                    or next(self.executor.iter_orders(accounting_pending=True), None) is not None):
                return False
            self.risk = 'STOP'
            self.last_reconcile = 0
            try:
                if (snapshot.get('snapshot_version') != getattr(self.store, 'cached_meta', self.store.meta)('account_snapshot_version')
                        or day(snapshot['captured_at']) != today
                        or day(snapshot.get('accounting_at', snapshot['captured_at'])) != today
                        or (self.store.meta('program_daily_upnl') or {}).get('day') != today
                        or snapshot['captured_at'] <= self._latest_fill_observation()
                        or snapshot.get('program_contracts') != [list(k) for k in sorted(program_contracts(self.store))]
                        or len(snapshot['margins']) != 2 or any(m is None or dec(m) < 3 for m in snapshot['margins'])
                        or self.limits.liabilities(snapshot)['blocking']):
                    return False
                projection = self.external.split(snapshot)
                positions = projection['positions']
                expected = journal_positions(self.store)
                pairs = [p for p in self.store.iter_pairs(active=True) if p['state'] != 'SHADOW']
                if (any(v['margin_mode'] == 'ISOLATED' and k in positions for k,v in position_attributes(snapshot).items())
                        or any(dec(positions.get(k, 0)) < q for k,q in expected.items())
                        or local_positions(pairs) != expected or any(self.needs_recovery(p) for p in pairs)):
                    return False
                # Publish the proof only together with a valid risk decision. A failed
                # check leaves the pending snapshot for the regular reconciliation loop.
                preserve_ctx = (
                    self.store.preserve_proofs_on_empty_abort(_is_preservable_program_income_unverifiable)
                    if hasattr(self.store, 'preserve_proofs_on_empty_abort') else nullcontext()
                )
                with preserve_ctx, self.store.transaction():
                    proof = self._evaluate_program_snapshot(snapshot, projection)
                    daily, total = dec(proof['program_daily']), dec(proof['program_total'])
                    settings = self.risk_settings()
                    if (self._reconciled_risk(snapshot, daily, total, True, settings) != 'RUN'
                            or total <= -min(self.limits.drop, dec(settings['max_equity_drop_usd']))):
                        raise ValueError('open_gate_changed')
                    self._record_account_loss(snapshot, daily, total)
                    require_program_proof(self.store, snapshot, self.clock())
                self.snapshot = snapshot
                self.last_reconcile = self.clock()
                self.risk = 'RUN'
                self._record_publish_to_certify(snapshot.get('snapshot_version'))
                return True
            except (ValueError, KeyError, TypeError, ArithmeticError):
                # The coordinator's next full reconcile owns diagnostics, recovery and hard exits.
                return False

    def _check_review_risk(self, values, *, return_snapshot=True):
        options = (dict(return_snapshot=False) if not return_snapshot
                   and method_unhooked(self, 'check_new_risk', _ORIG_ENGINE_CHECK_NEW_RISK) else {})
        try:
            snapshot = self.check_new_risk(values, **options)
            return snapshot if return_snapshot else None
        except ValueError as error:
            if not self._refresh_pending_error(error) or not self._certify_refresh_pending_locally():
                raise
            try:
                snapshot = self.check_new_risk(values, **options)
            except ValueError as retry:
                if self._refresh_pending_error(retry):
                    raise AdmissionError('open_gate_changed') from retry
                raise
            if not self.can_open():
                raise AdmissionError('open_gate_changed')
            return snapshot if return_snapshot else None

    def _open_gate_block_reason(self, watch_current, now, *, check_can_open=True, initial_stop_epoch=None):
        def stop_seen():
            return (self._observe_stop_file()
                    or (initial_stop_epoch is not None and self._stop_epoch != initial_stop_epoch))

        with self.store.lock:
            if stop_seen():
                return 'stop_file'
            if self.store.meta('state') in ('HALTING', 'HALTED') or not self.live:
                return 'open_gate_changed'
            if not watch_current():
                return 'stop_file' if stop_seen() else 'open_gate_changed'
            if stop_seen():
                return 'stop_file'
            if self.clock()-now > 120:
                return 'open_gate_changed'
            if not check_can_open:
                return None
            blocked = self._opening_block()
            if blocked:
                return blocked
            opened = self.can_open()
            if stop_seen():
                return 'stop_file'
            if self.store.meta('state') in ('HALTING', 'HALTED') or not self.live or not watch_current() or self.clock()-now > 120:
                return 'stop_file' if stop_seen() else 'open_gate_changed'
            if stop_seen():
                return 'stop_file'
            if opened:
                return None
            if self.store.meta('flatten_requested'):
                return 'flatten_requested'
            if self.store.meta('position_mismatch'):
                return 'position_mismatch'
            if self.store.meta('daily_loss_day') == day(self.clock()):
                return 'daily_loss'
            if self.stops:
                return next(iter(sorted(self.stops.reasons)), 'open_gate_changed')
            return 'open_gate_changed'

    def _reconcile_if_refresh_pending(self):
        """Main-loop reconciliation may also recover observed stops or enforce hard exits."""
        if (not self.limits.program_scope or self.active_maker_pair()
                or self._equity_admin_active
                or self.store.meta('state') in ('HALTING', 'HALTED')
                or not self._refresh_pending()
                or not self._account_cache_fresh()
                or self.executor.pending_writes
                or next(self.executor.iter_orders(states=NONTERMINAL), None) is not None
                or next(self.executor.iter_orders(accounting_pending=True), None) is not None):
            return False
        self.reconcile(use_cached_snapshot=True)
        return True

    def reconcile(self, *, use_cached_snapshot=False):
        if not reconcile_batch_enabled():
            try:
                # On startup/tests a direct read seeds the cache. Once running, account
                # I/O belongs to its own worker; risk reads cannot block position tracking.
                if self.workers or use_cached_snapshot:
                    self.snapshot=self.account_cache.read()
                else:
                    started=self.clock()
                    self.snapshot=self.read_account_snapshot()
                    self.account_cache.publish(self.snapshot,started)
                    if _p4b_enabled():
                        self.sync_bus_fx()
                    self.snapshot=self.account_cache.read()
                snap_id_obj = self.snapshot
                if (stage3c_perf_fast_path_enabled()
                        and isinstance(self.account_cache, SnapshotCache)
                        and method_unhooked(self.account_cache, 'read', _ORIG_SNAPSHOT_CACHE_READ)):
                    with self.account_cache.lock:
                        pub_val = self.account_cache._published_value
                        pub_tok = self.account_cache._publish_token
                        if (pub_val is not None and pub_tok is not None
                                and self.account_cache.is_published(pub_val)
                                and pub_val.get('snapshot_version') == self.snapshot.get('snapshot_version')
                                and pub_val.get('captured_at') == self.snapshot.get('captured_at')):
                            snap_id_obj = pub_tok
                if self.external.records():
                    with self.store.lock:
                        if self.snapshot['snapshot_version']==self.store.meta('account_snapshot_version'):
                            meta_unhooked = (
                                isinstance(self.store, Store)
                                and method_unhooked(self.store, 'meta', _ORIG_STORE_META)
                                and method_unhooked(self.store, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION)
                                and method_unhooked(self.store, 'meta_readonly', _ORIG_STORE_META_READONLY)
                            )
                            s3c_snap_ok = (
                                stage3c_perf_fast_path_enabled()
                                and meta_unhooked
                                and method_unhooked(self.store, 'set_meta', _ORIG_STORE_SET_META)
                                and method_unhooked(self.store, 'meta_revision_only', _ORIG_STORE_META_REVISION_ONLY)
                                and method_unhooked(self.store, '_read_meta_revision', _ORIG_STORE_READ_META_REVISION)
                                and not self.store.db.in_transaction
                            )
                            skip_write = False
                            if s3c_snap_ok:
                                mrev = self.store.meta_revision_only('account_risk_snapshot')
                                if mrev is not None and mrev[1]:
                                    snap_key = (
                                        id(self.store),
                                        mrev,
                                        id(snap_id_obj),
                                        self.snapshot['snapshot_version'],
                                        self.snapshot.get('captured_at'),
                                    )
                                    if (self._last_persisted_risk_snap_obj is snap_id_obj
                                            and self._last_persisted_risk_snap_key == snap_key):
                                        skip_write = True
                            if not skip_write:
                                plain_snap = plain(self.snapshot)
                                if stage15_perf_fast_path_enabled() and meta_unhooked:
                                    existing = self.store.meta_readonly('account_risk_snapshot')
                                    if (isinstance(existing, Mapping)
                                            and existing.get('snapshot_version') == self.snapshot['snapshot_version']
                                            and existing.get('captured_at') == self.snapshot.get('captured_at')
                                            and existing == plain_snap):
                                        skip_write = True
                                if not skip_write:
                                    self.store.set_meta('account_risk_snapshot', plain_snap)
                                if s3c_snap_ok:
                                    mrev_after = self.store.meta_revision_only('account_risk_snapshot')
                                    if mrev_after is not None and mrev_after[1]:
                                        self._last_persisted_risk_snap_key = (
                                            id(self.store),
                                            mrev_after,
                                            id(snap_id_obj),
                                            self.snapshot['snapshot_version'],
                                            self.snapshot.get('captured_at'),
                                        )
                                        self._last_persisted_risk_snap_obj = snap_id_obj
                                    else:
                                        self._last_persisted_risk_snap_key = None
                                        self._last_persisted_risk_snap_obj = None
                fast_eq = (
                    stage15_perf_fast_path_enabled()
                    and isinstance(self.limits, HardLimits)
                    and method_unhooked(self.limits, 'check_equity', _ORIG_CHECK_EQUITY)
                )
                equity_halt = (
                    self.limits.check_equity(self.snapshot, persist_unchanged=False)
                    if fast_eq else self.limits.check_equity(self.snapshot)
                )
                self.roll_daily_upnl(self.snapshot,self.snapshot['captured_at'])
                self.observe_account_snapshot(self.snapshot,self.snapshot['captured_at'])
                self.observe_margin_modes(self.snapshot)
                if day(self.snapshot['captured_at'])!=day(self.clock()):
                    self.risk='STOP'
                    if equity_halt:
                        self.flatten_all('circuit_breaker')
                    return
                if (self.limits.program_scope and self.snapshot.get('program_contracts') !=
                        [list(k) for k in sorted(program_contracts(self.store))]):
                    self.risk = 'STOP'
                    self.store.set_meta('external_income', dict(verified=False, reason='external_refresh_pending', at=self.clock()))
                    self.enforce_account_protection()
                    return
                same=self.reconcile_positions(self.snapshot)
                self.last_reconcile=self.clock()
                income=None
                if self.limits.program_scope:
                    projection=self.external.split(self.snapshot)
                    income=self._evaluate_program_snapshot(self.snapshot,projection)
                    equity_halt = (
                        self.limits.check_equity(self.snapshot, persist_unchanged=False)
                        if fast_eq else self.limits.check_equity(self.snapshot)
                    )
                    self.stops.recovered('external_identity_unverifiable','EXTERNAL_IDENTITY_RECOVERED',
                        dict(captured_at=self.snapshot['captured_at']))
                    self.stops.recovered('external_income_unverifiable','EXTERNAL_INCOME_RECOVERED',
                        dict(captured_at=self.snapshot['captured_at']))
                    for reason in ('external_baseline_unverifiable','history_coverage','program_income_unverifiable'):
                        self.stops.recovered(reason,'PROGRAM_ACCOUNTING_RECOVERED',
                            dict(captured_at=self.snapshot['captured_at']))
                daily,total=self.totals()
                if same is True:
                    from .recovery import recover_observed_stops
                    recover_observed_stops(self,self.snapshot,income)
                    if self.limits.program_scope:
                        self.require_external_income()  # read-only retries can expire the original proof
                current_day=day(self.clock())
                if self.store.meta('daily_loss_day') not in (None,current_day):
                    self.store.set_meta('daily_loss_day',None)
                    self.stops.discard('daily_loss')
                # Legacy dedicated-account mode retains account equity deltas.
                # Program mode uses only the certified journal/funding/mark values.
                equity=self.snapshot.get('equity')
                if equity is not None:
                    baseline=self.store.meta('equity_baseline')
                    if baseline is None:
                        if next(self.store.iter_orders(),None) is not None:
                            raise ValueError('equity_baseline_missing_with_history')
                        baseline=str(equity)
                        self.store.set_meta('equity_baseline',baseline)
                    current_day=day(self.clock())
                    daily_base=self.store.meta('daily_equity')
                    if not daily_base or daily_base['day']!=current_day:
                        daily_base=dict(day=current_day,equity=str(equity))
                        self.store.set_meta('daily_equity',daily_base)
                    if not self.limits.program_scope:
                        total=min(total,dec(equity)-dec(baseline))
                        daily=min(daily,dec(equity)-dec(daily_base['equity']))
                settings=self.risk_settings()
                self._record_account_loss(self.snapshot,daily,total)
                self.risk=self._reconciled_risk(self.snapshot,daily,total,same,settings)
                if daily<=-dec(settings['daily_loss_stop_usd']):
                    self.store.set_meta('daily_loss_day',current_day)
                    self.alert('daily_loss')
                if self.store.meta('daily_loss_day')==current_day and self.risk=='RUN':
                    self.risk='STOP'
                if self.limits.program_scope and income is not None:
                    self._record_publish_to_certify(self.snapshot.get('snapshot_version'))
                self.store.event('RECONCILE',dict(matched=same,margins=self.snapshot['margins'],daily=str(daily),total=str(total),risk=self.risk))
                if (total<=-dec(settings['total_loss_stop_usd']) or equity_halt) and self.store.meta('state')!='HALTED':
                    self.store.set_meta('state','HALTING')
                    if not equity_halt:
                        self.store.set_meta('halt_reason','total_loss')
                if self.risk in ('HALTED','FLATTEN') or self.store.meta('state')=='HALTING':
                    self.flatten_all('circuit_breaker')
            except DailyBaselinePending:
                self.risk='STOP'
            except ExternalUnverifiable as error:
                self.risk='STOP'
                reason=('program_income_unverifiable' if isinstance(self.external_accounting,ProgramAccounting)
                        else 'external_identity_unverifiable' if str(error) in ('external_identity_unverifiable','external_catalog_unavailable')
                        else 'external_income_unverifiable')
                details={}
                if self.snapshot.get('activity',{}).get('failure'):
                    details['activity_failure']=self.snapshot['activity']['failure']
                if getattr(error,'diagnostic',None):
                    details['income_failure']=error.diagnostic
                self.store.set_meta('external_income',dict(verified=False,reason=str(error),at=self.clock(),**details))
                self.store.set_meta('external_failed_snapshot',plain(self.snapshot))
                self.alert(reason,details=details)
                self.enforce_account_protection()
            except Exception as error:
                self.risk='STOP'
                self._account_fresh_streak=self._liability_clear_streak=0
                self.preserve_account_failure(error)
                self.alert('account_snapshot_unavailable')
                self.enforce_account_protection()
            return
        # CROSSEX_RECONCILE_BATCH='1': 稳态三段合批（段 A + evaluate() 原事务 + 段 B），线程隔离告警缓冲 + 事务内 I/O Tripwire。
        try:
            if self.workers or use_cached_snapshot:
                self.snapshot = self.account_cache.read()
            else:
                started = self.clock()
                self.snapshot = self.read_account_snapshot()
                self.account_cache.publish(self.snapshot, started)
                if _p4b_enabled():
                    self.sync_bus_fx()
                self.snapshot = self.account_cache.read()
            snap_id_obj = self.snapshot
            if (stage3c_perf_fast_path_enabled()
                    and isinstance(self.account_cache, SnapshotCache)
                    and method_unhooked(self.account_cache, 'read', _ORIG_SNAPSHOT_CACHE_READ)):
                with self.account_cache.lock:
                    pub_val = self.account_cache._published_value
                    pub_tok = self.account_cache._publish_token
                    if (pub_val is not None and pub_tok is not None
                            and self.account_cache.is_published(pub_val)
                            and pub_val.get('snapshot_version') == self.snapshot.get('snapshot_version')
                            and pub_val.get('captured_at') == self.snapshot.get('captured_at')):
                        snap_id_obj = pub_tok
            meta_unhooked = (
                isinstance(self.store, Store)
                and method_unhooked(self.store, 'meta', _ORIG_STORE_META)
                and method_unhooked(self.store, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION)
                and method_unhooked(self.store, 'meta_readonly', _ORIG_STORE_META_READONLY)
            )
            s3c_snap_ok = (
                stage3c_perf_fast_path_enabled()
                and meta_unhooked
                and method_unhooked(self.store, 'set_meta', _ORIG_STORE_SET_META)
                and method_unhooked(self.store, 'meta_revision_only', _ORIG_STORE_META_REVISION_ONLY)
                and method_unhooked(self.store, '_read_meta_revision', _ORIG_STORE_READ_META_REVISION)
                and not getattr(getattr(self.store, 'db', None), 'in_transaction', False)
            )
            fast_eq = (
                stage15_perf_fast_path_enabled()
                and isinstance(self.limits, HardLimits)
                and method_unhooked(self.limits, 'check_equity', _ORIG_CHECK_EQUITY)
            )
            _missing_attr = object()
            saved_streaks = (
                getattr(self, '_account_fresh_at', _missing_attr),
                getattr(self, '_account_fresh_streak', _missing_attr),
                getattr(self, '_liability_clear_streak', _missing_attr),
                getattr(self, 'last_reconcile', _missing_attr),
            )
            saved_alert_dedup = (
                deepcopy(getattr(self, '_halt_alerts', _missing_attr)),
                getattr(self, '_last_alert_reason', _missing_attr),
                deepcopy(getattr(self, '_last_alert_values', _missing_attr)),
            )
            tls = self._alert_batch_tls()
            buf_a = []
            seg_a_alerts = []
            prev_buf = getattr(tls, 'alert_buf', None)
            prev_in_batch = getattr(tls, 'in_batch', False)
            prev_rb_alerts = getattr(tls, 'rollback_alerts', None)
            deferred_ext_warns = []
            action_a = None
            skip_rest = False
            same = None
            equity_halt = False
            seg_a_err = False
            t_a0 = time.monotonic()
            try:
                # 严守 executor.lock -> store.lock 锁序（reconcile_positions 会访问 executor.iter_orders/_latest_fill_observation）
                with self.executor.lock, self.store.lock:
                    has_ext_records = bool(self.external.records())
                    risk_snap_skip = False
                    if s3c_snap_ok and has_ext_records:
                        mrev_before = self.store.meta_revision_only('account_risk_snapshot')
                        if mrev_before is not None and mrev_before[1]:
                            snap_key = (
                                id(self.store),
                                mrev_before,
                                id(snap_id_obj),
                                self.snapshot['snapshot_version'],
                                self.snapshot.get('captured_at'),
                            )
                            if (self._last_persisted_risk_snap_obj is snap_id_obj
                                    and self._last_persisted_risk_snap_key == snap_key):
                                risk_snap_skip = True
                    tls.alert_buf = buf_a
                    tls.in_batch = True
                    tls.rollback_alerts = seg_a_alerts
                    defer_warn_ctx = (
                        self.limits._defer_external_liability_warnings()
                        if hasattr(self.limits, '_defer_external_liability_warnings')
                        else nullcontext(None)
                    )
                    try:
                        with defer_warn_ctx as _ext_warns, self.store.transaction():
                            if _ext_warns is not None:
                                deferred_ext_warns = _ext_warns
                            if has_ext_records:
                                if self.snapshot['snapshot_version'] == self.store.meta('account_snapshot_version'):
                                    skip_write = risk_snap_skip
                                    if not skip_write:
                                        plain_snap = plain(self.snapshot)
                                        if stage15_perf_fast_path_enabled() and meta_unhooked:
                                            existing = self.store.meta_readonly('account_risk_snapshot')
                                            if (isinstance(existing, Mapping)
                                                    and existing.get('snapshot_version') == self.snapshot['snapshot_version']
                                                    and existing.get('captured_at') == self.snapshot.get('captured_at')
                                                    and existing == plain_snap):
                                                skip_write = True
                                        if not skip_write:
                                            self.store.set_meta('account_risk_snapshot', plain_snap)
                                        if s3c_snap_ok:
                                            snap_ver = self.snapshot['snapshot_version']
                                            snap_cap = self.snapshot.get('captured_at')
                                            def _on_risk_snap_commit(_obj=snap_id_obj, _ver=snap_ver, _cap=snap_cap):
                                                mrev_after = self.store.meta_revision_only('account_risk_snapshot')
                                                if mrev_after is not None and mrev_after[1]:
                                                    self._last_persisted_risk_snap_key = (
                                                        id(self.store),
                                                        mrev_after,
                                                        id(_obj),
                                                        _ver,
                                                        _cap,
                                                    )
                                                    self._last_persisted_risk_snap_obj = _obj
                                                else:
                                                    self._last_persisted_risk_snap_key = None
                                                    self._last_persisted_risk_snap_obj = None
                                            def _on_risk_snap_rollback():
                                                self._last_persisted_risk_snap_key = None
                                                self._last_persisted_risk_snap_obj = None
                                            self.store.register_commit_hook(_on_risk_snap_commit)
                                            self.store.register_rollback_hook(_on_risk_snap_rollback)
                            equity_halt = (
                                self.limits.check_equity(self.snapshot, persist_unchanged=False)
                                if fast_eq else self.limits.check_equity(self.snapshot)
                            )
                            self.roll_daily_upnl(self.snapshot, self.snapshot['captured_at'])
                            self.observe_account_snapshot(self.snapshot, self.snapshot['captured_at'])
                            self.observe_margin_modes(self.snapshot)
                            if day(self.snapshot['captured_at']) != day(self.clock()):
                                self.risk = 'STOP'
                                if equity_halt:
                                    action_a = 'flatten'
                                skip_rest = True
                            elif (self.limits.program_scope and self.snapshot.get('program_contracts') !=
                                    [list(k) for k in sorted(program_contracts(self.store))]):
                                self.risk = 'STOP'
                                self.store.set_meta(
                                    'external_income',
                                    dict(verified=False, reason='external_refresh_pending', at=self.clock()),
                                )
                                action_a = 'protect'
                                skip_rest = True
                            else:
                                same = self.reconcile_positions(self.snapshot)
                                self.last_reconcile = self.clock()
                    except Exception:
                        seg_a_err = True
                        for _attr, _val in zip(
                            ('_account_fresh_at', '_account_fresh_streak', '_liability_clear_streak', 'last_reconcile'),
                            saved_streaks,
                        ):
                            if _val is not _missing_attr:
                                setattr(self, _attr, _val)
                        for _attr, _val in zip(
                            ('_halt_alerts', '_last_alert_reason', '_last_alert_values'),
                            saved_alert_dedup,
                        ):
                            if _val is not _missing_attr:
                                setattr(self, _attr, _val)
                        if hasattr(self, 'stops') and hasattr(self.stops, 'dirty'):
                            self.stops.dirty = True
                        # 事务回滚后、仍在 executor.lock + store.lock 保护内补回已判定的权益熔断 HALTING 与 StopLocks，
                        # 绝不允许后续步骤抛错压住主循环平仓或让等待锁的开仓线程抢跑。
                        buf_a.clear()
                        tls.rollback_alerts = None
                        if equity_halt or seg_a_alerts:
                            try:
                                with self.store.transaction():
                                    if equity_halt and self.store.meta('state') != 'HALTED':
                                        self.store.set_meta('state', 'HALTING')
                                        self.store.set_meta('halt_reason', 'account_equity_drop')
                                    for _r, _d, _ek in seg_a_alerts:
                                        self.alert(_r, details=_d, event_kind=_ek)
                                    if equity_halt and hasattr(self, 'stops') and 'account_equity_drop' not in self.stops.reasons:
                                        self.stops.add('account_equity_drop')
                            except Exception as restore_err:
                                try:
                                    self.store.event(
                                        'SEG_A_HALT_RESTORE_FAILED',
                                        dict(error_kind=type(restore_err).__name__),
                                    )
                                except Exception:
                                    pass
                        raise
            finally:
                tls.alert_buf = prev_buf
                tls.in_batch = prev_in_batch
                tls.rollback_alerts = prev_rb_alerts
                batch_a_ms = round((time.monotonic() - t_a0) * 1000.0, 2)
                self._flush_alert_buffer(buf_a, suppress_errors=seg_a_err)
                if deferred_ext_warns:
                    for _debts in deferred_ext_warns:
                        if seg_a_err:
                            try:
                                self.limits._handle_external_liability_warning(_debts)
                            except Exception as warn_err:
                                try:
                                    self.store.event(
                                        'EXT_WARN_DEFER_FAILED',
                                        dict(error_kind=type(warn_err).__name__),
                                    )
                                except Exception:
                                    pass
                        else:
                            self.limits._handle_external_liability_warning(_debts)
            if action_a == 'flatten':
                self.flatten_all('circuit_breaker')
            elif action_a == 'protect':
                self.enforce_account_protection()
            if skip_rest:
                return
            income = None
            deferred_proj = None
            if self.limits.program_scope:
                projection = self.external.split(self.snapshot)
                if method_unhooked(self, '_evaluate_program_snapshot', _ORIG_ENGINE_EVALUATE_PROGRAM_SNAPSHOT):
                    income, deferred_proj = self._evaluate_program_snapshot(
                        self.snapshot, projection, defer_projection=True,
                    )
                else:
                    income = self._evaluate_program_snapshot(self.snapshot, projection)
                equity_halt = (
                    self.limits.check_equity(self.snapshot, persist_unchanged=False)
                    if fast_eq else self.limits.check_equity(self.snapshot)
                )
                self.stops.recovered('external_identity_unverifiable', 'EXTERNAL_IDENTITY_RECOVERED',
                    dict(captured_at=self.snapshot['captured_at']))
                self.stops.recovered('external_income_unverifiable', 'EXTERNAL_INCOME_RECOVERED',
                    dict(captured_at=self.snapshot['captured_at']))
                for reason in ('external_baseline_unverifiable', 'history_coverage', 'program_income_unverifiable'):
                    self.stops.recovered(reason, 'PROGRAM_ACCOUNTING_RECOVERED',
                        dict(captured_at=self.snapshot['captured_at']))
            daily, total = self.totals()
            if same is True:
                self._assert_not_in_reconcile_batch_txn()
                from .recovery import recover_observed_stops
                recover_observed_stops(self, self.snapshot, income)
                if self.limits.program_scope:
                    self.require_external_income()  # read-only retries can expire the original proof
            buf_b = []
            need_flatten = False
            seg_b_err = False
            t_b0 = time.monotonic()
            try:
                tls.alert_buf = buf_b
                tls.in_batch = True
                with self.store.transaction():
                    if deferred_proj is not None:
                        self.store.set_meta('program_projection', deferred_proj)
                    current_day = day(self.clock())
                    if self.store.meta('daily_loss_day') not in (None, current_day):
                        self.store.set_meta('daily_loss_day', None)
                        self.stops.discard('daily_loss')
                    equity = self.snapshot.get('equity')
                    if equity is not None:
                        baseline = self.store.meta('equity_baseline')
                        if baseline is None:
                            if next(self.store.iter_orders(), None) is not None:
                                raise ValueError('equity_baseline_missing_with_history')
                            baseline = str(equity)
                            self.store.set_meta('equity_baseline', baseline)
                        current_day = day(self.clock())
                        daily_base = self.store.meta('daily_equity')
                        if not daily_base or daily_base['day'] != current_day:
                            daily_base = dict(day=current_day, equity=str(equity))
                            self.store.set_meta('daily_equity', daily_base)
                        if not self.limits.program_scope:
                            total = min(total, dec(equity) - dec(baseline))
                            daily = min(daily, dec(equity) - dec(daily_base['equity']))
                    settings = self.risk_settings()
                    self._record_account_loss(self.snapshot, daily, total)
                    self.risk = self._reconciled_risk(self.snapshot, daily, total, same, settings)
                    if daily <= -dec(settings['daily_loss_stop_usd']):
                        self.store.set_meta('daily_loss_day', current_day)
                        self.alert('daily_loss')
                    if self.store.meta('daily_loss_day') == current_day and self.risk == 'RUN':
                        self.risk = 'STOP'
                    if self.limits.program_scope and income is not None:
                        self._record_publish_to_certify(self.snapshot.get('snapshot_version'))
                    batch_b_ms = round((time.monotonic() - t_b0) * 1000.0, 2)
                    self.store.event(
                        'RECONCILE',
                        dict(matched=same, margins=self.snapshot['margins'], daily=str(daily),
                             total=str(total), risk=self.risk,
                             batch_ms={'a': batch_a_ms, 'b': batch_b_ms}),
                    )
                    if (total <= -dec(settings['total_loss_stop_usd']) or equity_halt) and self.store.meta('state') != 'HALTED':
                        self.store.set_meta('state', 'HALTING')
                        if not equity_halt:
                            self.store.set_meta('halt_reason', 'total_loss')
                    need_flatten = self.risk in ('HALTED', 'FLATTEN') or self.store.meta('state') == 'HALTING'
            except Exception:
                seg_b_err = True
                raise
            finally:
                tls.alert_buf = prev_buf
                tls.in_batch = prev_in_batch
                self._flush_alert_buffer(buf_b, suppress_errors=seg_b_err)
            if need_flatten:
                self.flatten_all('circuit_breaker')
        except DailyBaselinePending:
            self.risk = 'STOP'
        except ExternalUnverifiable as error:
            self.risk = 'STOP'
            reason = ('program_income_unverifiable' if isinstance(self.external_accounting, ProgramAccounting)
                      else 'external_identity_unverifiable' if str(error) in ('external_identity_unverifiable', 'external_catalog_unavailable')
                      else 'external_income_unverifiable')
            details = {}
            if self.snapshot.get('activity', {}).get('failure'):
                details['activity_failure'] = self.snapshot['activity']['failure']
            if getattr(error, 'diagnostic', None):
                details['income_failure'] = error.diagnostic
            self.store.set_meta('external_income', dict(verified=False, reason=str(error), at=self.clock(), **details))
            self.store.set_meta('external_failed_snapshot', plain(self.snapshot))
            self.alert(reason, details=details)
            self.enforce_account_protection()
        except Exception as error:
            self.risk = 'STOP'
            self._account_fresh_streak = self._liability_clear_streak = 0
            self.preserve_account_failure(error)
            self.alert('account_snapshot_unavailable')
            self.enforce_account_protection()

    def enforce_account_protection(self):
        """Attribution/read failure must never suppress full-account hard exits."""
        self._assert_not_in_reconcile_batch_txn()
        snapshot=self.snapshot or {}
        if not snapshot:
            return
        equity_halt=self.limits.check_equity(snapshot)
        if self.limits.program_scope:
            # A failed ledger may not turn outside PnL/capital into program loss.
            # Already latched program halts and whole-account margin exits survive.
            margin=any(m is not None and dec(m)<2 for m in snapshot.get('margins',()))
            if equity_halt or margin:
                self.flatten_all('circuit_breaker')
            return
        baseline=self.store.meta('equity_baseline')
        loss=dec(snapshot['equity'])-dec(baseline) if baseline is not None and snapshot.get('equity') is not None else dec(0)
        try:
            _,total=self.totals(program=False)
            loss=min(loss,total)
        except (ValueError,KeyError,TypeError):
            pass
        total_halt=loss<=-dec(self.risk_settings()['total_loss_stop_usd'])
        margin=any(m is not None and dec(m)<2 for m in snapshot.get('margins',()))
        if total_halt and self.store.meta('state') not in ('HALTING','HALTED'):
            self.store.set_meta('state','HALTING')
            self.store.set_meta('halt_reason','total_loss')
        if equity_halt or total_halt or margin:
            self.flatten_all('circuit_breaker')

    def risk_settings(self):
        return risk_settings(self.store)

    def _reconciled_risk(self, snapshot, daily, total, same, settings):
        recent=rejected=0
        for order in self.store.iter_orders(sent_since=self.clock()*1000-3600000):
            if order.get('post_only_cancelled') is not True:
                recent+=1
                rejected+=order['state']=='REJECTED' or order.get('rejected',False)
        return risk_decision(daily=daily,total=total,margins=snapshot['margins'],
            single_failures=self.store.meta('single_failures',0),rejected=rejected,attempted=recent,reconciled=same,
            daily_limit=settings['daily_loss_stop_usd'],total_limit=settings['total_loss_stop_usd'])

    def _evaluate_program_snapshot(self, snapshot, projection, *, defer_projection=False):
        preserve_ctx = (
            self.store.preserve_proofs_on_empty_abort(_is_program_snapshot_superseded_value_error)
            if hasattr(self.store, 'preserve_proofs_on_empty_abort') else nullcontext()
        )
        with preserve_ctx:
            proof = self.external_accounting.evaluate(snapshot, projection)
        proj_val = plain({k: projection[k] for k in
            ('positions', 'upnl', 'upnl_by_position', 'external_positions', 'captured_at')})
        if defer_projection:
            return proof, proj_val
        self.store.set_meta('program_projection', proj_val)
        return proof

    def _record_account_loss(self, snapshot, daily, total):
        self.store.set_meta('account_loss_current', dict(daily=str(daily), total=str(total), at=self.clock(),
            scope='program' if self.limits.program_scope else 'dedicated_account',
            snapshot_version=snapshot['snapshot_version']))

    def _review_program_proof(self, snapshot, loss, token):
        def token_matches():
            try:
                return (method_unhooked(self.store, 'mutation_token', _ORIG_STORE_MUTATION_TOKEN)
                        and self.store.mutation_token() == token)
            except Exception:
                return False

        reusable = loss is not None and token is not None and token_matches()
        now = self.clock()
        if reusable:
            try:
                if (loss.get('day') == day(now) and 0 <= now - loss['captured_at'] <= 10
                        and loss.get('snapshot_version') == snapshot.get('snapshot_version')
                        and not self.store.meta_readonly('account_snapshot_error')):
                    require_fresh_fx(loss.get('external_fx', {}), now)
                    dec(loss['program_daily'])
                    dec(loss['program_total'])
                    if token_matches():
                        return loss
            except (KeyError, ValueError, TypeError, ArithmeticError):
                pass
        try:
            return require_program_proof(self.store, snapshot, now)
        except ValueError as error:
            error.refresh_pending = self._refresh_pending()
            raise

    def check_new_risk(self, values, *, return_snapshot=True):
        # A tighter NEW version can deny entry without liquidating older positions.
        breached = False
        with self.store.lock:
            if (isinstance(self.account_cache, SnapshotCache) and self.account_cache.store is not None
                    and self.account_cache.store is not self.store):
                raise ValueError('account_snapshot_superseded')
            native_reader = (isinstance(self.account_cache, SnapshotCache)
                             and method_unhooked(self.account_cache, 'read', _ORIG_SNAPSHOT_CACHE_READ))
            fast_review = (os.environ.get('CROSSEX_OPTW_P2_FAST_REVIEW', '1') != '0'
                           and native_reader
                           and self.account_cache.store is self.store
                           and method_unhooked(self.account_cache, 'read_readonly', _ORIG_SNAPSHOT_CACHE_READ_READONLY)
                           and isinstance(self.limits, HardLimits)
                           and method_unhooked(self.limits, 'check_equity_details', _ORIG_HARD_LIMITS_CHECK_EQUITY_DETAILS)
                           and method_unhooked(self.limits, '_check_equity', _ORIG_HARD_LIMITS__CHECK_EQUITY)
                           and method_unhooked(self.limits, 'check_equity', _ORIG_HARD_LIMITS_CHECK_EQUITY)
                           and method_unhooked(self.limits, 'equities', _ORIG_HARD_LIMITS_EQUITIES)
                           and method_unhooked(self.limits, 'liabilities', _ORIG_HARD_LIMITS_LIABILITIES)
                           and require_program_proof is _ORIG_REQUIRE_PROGRAM_PROOF
                           and limits_module.require_program_proof is _ORIG_REQUIRE_PROGRAM_PROOF
                           and program_risk_module.require_fresh_fx is _ORIG_REQUIRE_FRESH_FX
                           and program_risk_module.journal_fingerprint is _ORIG_JOURNAL_FINGERPRINT
                           and isinstance(self.store, Store)
                           and self.limits.store is self.store
                           and method_unhooked(self.store, 'mutation_token', _ORIG_STORE_MUTATION_TOKEN)
                           and method_unhooked(self.store, 'iter_orders', _ORIG_STORE_ITER_ORDERS)
                           and method_unhooked(self.store, '_iter_orders_impl', _ORIG_STORE_ITER_ORDERS_IMPL)
                           and method_unhooked(self.store, 'iter_orders_readonly', _ORIG_STORE_ITER_ORDERS_READONLY)
                           and method_unhooked(self.store, '_cached_non_excluded_orders_snapshot', _ORIG_STORE_CACHED_NON_EXCLUDED_ORDERS)
                           and method_unhooked(self.store, 'orders_version', _ORIG_STORE_ORDERS_VERSION)
                           and method_unhooked(self.store, 'meta_if_changed', _ORIG_STORE_META_IF_CHANGED)
                           and method_unhooked(self.store, 'meta_readonly', _ORIG_STORE_META_READONLY)
                           and method_unhooked(self.store, 'meta', _ORIG_STORE_META)
                           and method_unhooked(self.store, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION)
                           and method_unhooked(self.store, 'cached_meta', _ORIG_STORE_CACHED_META))
            borrow = (fast_review and not return_snapshot
                      and ProgramOwnership.split is limits_module._ORIG_PROGRAM_OWNERSHIP_SPLIT)
            use_risk_cache = (borrow and self.phase3_mode >= 2 and os.environ.get('CROSSEX_OPTW_P3_FAST_PATH', '1') != '0'
                              and method_unhooked(self.account_cache, 'read_readonly_proof', _ORIG_SNAPSHOT_CACHE_READ_READONLY_PROOF)
                              and method_unhooked(self.store, 'pairs', _ORIG_STORE_PAIRS)
                              and method_unhooked(self.store, 'iter_pairs', _ORIG_STORE_ITER_PAIRS)
                              and method_unhooked(self.store, '_pages', _ORIG_STORE__PAGES)
                              and method_unhooked(self, '_review_program_proof', _ORIG_ENGINE_REVIEW_PROGRAM_PROOF)
                              and limits_module.risk_settings is _ORIG_RISK_SETTINGS
                              and limits_module.debt_attribution is _ORIG_DEBT_ATTRIBUTION
                              and program_risk_module.debt_attribution is _ORIG_DEBT_ATTRIBUTION
                              and require_fresh_fx is _ORIG_REQUIRE_FRESH_FX
                              and external_fx_module.require_fresh_fx is _ORIG_REQUIRE_FRESH_FX
                              and external_fx_module.quote_band is _ORIG_FX_QUOTE_BAND
                              and external_fx_module.checked_quote is _ORIG_FX_CHECKED_QUOTE
                              and method_unhooked(self.store, 'read_snapshot', _ORIG_STORE_READ_SNAPSHOT)
                              and self.account_cache.clock is self.limits.clock is self.clock)
            risk_prefix = None
            if use_risk_cache:
                snapshot, proof = self.account_cache.read_readonly_proof()
                if proof is not None and proof.valid(snapshot, store=self.store):
                    try:
                        thresholds = (dec(values['daily_loss_stop_usd']), dec(values['total_loss_stop_usd']),
                                      dec(values['max_equity_drop_usd']), self.limits.drop)
                        risk_prefix = (self.store, snapshot.get('snapshot_version'), bool(self.limits.program_scope),
                                       thresholds, decimal_context_key())
                    except (KeyError, TypeError, ValueError, ArithmeticError):
                        pass
                rec = getattr(self, '_risk_pass_cache', None)
                if risk_prefix is not None and rec is not None and rec[1] is snapshot and rec[0] == risk_prefix:
                    _, _, cached_tok, program, cap, loss_day, fx_times = rec
                    sv = self.store.meta_readonly('account_snapshot_version')
                    if (type(sv) is int and sv == snapshot.get('snapshot_version')
                            and not self.store.meta_readonly('account_snapshot_error')):
                        now = self.clock()
                        try:
                            fresh = type(snapshot['captured_at']) is not bool and 0 <= now - snapshot['captured_at'] <= 10
                            if fresh and program:
                                now_d = dec(now)
                                fresh = (type(cap) is not bool and 0 <= now - cap <= 10 and day(now) == loss_day
                                         and all(at <= recv <= now_d and 0 <= now_d - at <= MAX_AGE
                                                 for at, recv in fx_times))
                        except (KeyError, TypeError, ValueError, ArithmeticError):
                            fresh = False
                        if fresh and _mutation_sample(self.store) == cached_tok:
                            return None
            else:
                snapshot = self.account_cache.read_readonly() if borrow else self.account_cache.read()
            self._risk_pass_cache = None
            equity_loss = loss = token = None
            if self.phase3_mode >= 2 and fast_review:
                breached, debts, equity_loss, token = self.limits.check_equity_details(
                    snapshot, persist_unchanged=False, _readonly_loss=True)
            elif self.phase3_mode >= 2:
                breached = self.limits.check_equity(snapshot, persist_unchanged=False)
            else:
                with self._risk_journal(False):
                    breached = self.limits.check_equity(snapshot)
            if not breached:
                if self.limits.liabilities(snapshot)['blocking']:
                    raise ValueError('account_liability')
                if self.limits.program_scope:
                    # A later publication must not reclassify a bad journal as a refresh race.
                    loss = self._review_program_proof(snapshot, equity_loss, token)
                    if (dec(loss['program_daily'])<=-dec(values['daily_loss_stop_usd'])
                            or dec(loss['program_total'])<=-dec(values['total_loss_stop_usd'])):
                        raise ValueError('runtime_loss_limit')
                    if dec(loss['program_total'])<=-min(self.limits.drop,dec(values['max_equity_drop_usd'])):
                        raise ValueError('runtime_equity_limit')
                else:
                    loss=self.store.meta('account_loss_current',{})
                    if (dec(loss.get('daily',0))<=-dec(values['daily_loss_stop_usd'])
                            or dec(loss.get('total',0))<=-dec(values['total_loss_stop_usd'])):
                        raise ValueError('runtime_loss_limit')
                    baseline=self.store.meta('account_equity_baseline')
                    if any(dec(baseline[v])-dec(q)>=min(self.limits.drop,dec(values['max_equity_drop_usd']))
                           for v,q in self.limits.equities(snapshot).items()):
                        raise ValueError('runtime_equity_limit')
                if (risk_prefix is not None and token is not None and debts == {'external': [], 'blocking': []}
                        and not self.store.meta_readonly('external_liability_active', False)
                        and (not self.limits.program_scope or (equity_loss is not None and loss is not None))
                        and _zero_usdc_anchors_synced(self.limits, snapshot)
                        and _mutation_sample(self.store) == token):
                    try:
                        program = bool(self.limits.program_scope)
                        cap, loss_day, fx_times = None, None, ()
                        if program:
                            cap, loss_day = loss['captured_at'], loss['day']
                            fx_times = tuple((dec(r['at']), dec(r['received_at']))
                                             for p in (loss.get('external_fx') or {}).values() for r in p['sources'])
                        self._risk_pass_cache = (risk_prefix, snapshot, token, program, cap, loss_day, fx_times)
                    except (KeyError, TypeError, ValueError, ArithmeticError):
                        pass
                return snapshot if return_snapshot else None
        self.flatten_all('account_equity_drop')
        raise ValueError('account_equity_halt')

    @staticmethod
    def _aster_bucket(instruments, turnovers):
        try:
            for inst, turnover in zip(instruments, turnovers):
                if inst.market.exchange == 'aster':
                    return aster_volume_bucket(turnover)
        except Exception:
            return None
        return None

    def aster_volume_metrics(self):
        """独立只读指标通道：输出 Aster 成交额分桶统计，不改动既有状态/API schema。"""
        return dict(self.aster_volume_buckets)

    def check_volumes(self,instruments,values):
        return self.validate_volumes(instruments,values,self.market.turnovers(instruments))

    def check_cached_volumes(self,instruments,values):
        return self.validate_volumes(instruments,values,self.market.cached_turnovers(instruments))

    def validate_volumes(self,instruments,values,turnovers):
        try:
            if len(instruments)!=2 or len(turnovers)!=2 or any(isinstance(v, bool) or dec(v)<0 for v in turnovers):
                raise ValueError('volume_unknown')
            floors = [volume_floor(inst.market.exchange, values) for inst in instruments]
        except (ValueError,TypeError,KeyError,ArithmeticError):
            raise ValueError('volume_unknown') from None
        if any(dec(v)<floor for v, floor in zip(turnovers, floors)):
            raise ValueError('volume_too_low')
        if values['min_venues_with_volume']>2:
            if len(self.universe.volume_venues(instruments,values))<values['min_venues_with_volume']:
                raise ValueError('volume_too_low')
        return turnovers

    def ingest(self, payload, *, nonblocking_shadow=False):
        with self._coordinator_lock:
            return self._ingest(payload, nonblocking_shadow=nonblocking_shadow)

    @property
    def prewarmer(self):
        return self._prewarmer

    @prewarmer.setter
    def prewarmer(self, warmer):
        with self._ws_retry_lock:
            if warmer is self._prewarmer:
                return
            old = getattr(self._prewarmer, 'set_update_callback', None)
            if old is not None:
                old(None)
            self._ws_preflight_retry.clear()
            self._ws_bitget_settings_retry.clear()
            self._ws_indep_reject.clear()
            self._ws_post_gate_funding_reject.clear()
            self._ws_retry_ready.clear()
            self._prewarmer = warmer
            register = getattr(warmer, 'set_update_callback', None)
            if register is not None:
                register(lambda keys: self._ws_prewarm_updated(warmer, keys))
        bus = getattr(getattr(self, 'ws_books', None), 'bus', None)
        if bus is not None and hasattr(bus, 'clear_suppressions'):
            bus.clear_suppressions(now=self.clock(), reevaluate=False)

    def _stage3_suppression_active(self):
        if (not stage3_perf_fast_path_enabled()
                or os.environ.get('CROSSEX_OPTW_REJECT_PREFLIGHT') == '0'
                or os.environ.get('CROSSEX_OPTW_P3_FAST_PATH', '1') == '0'
                or self.phase3_mode != 3):
            return False
        pre_warmer = self._prewarmer
        ol = self.opening_limits
        return (
            isinstance(self.store, Store)
            and method_unhooked(self.store, 'mutation_token', _ORIG_STORE_MUTATION_TOKEN)
            and isinstance(pre_warmer, Prewarmer)
            and method_unhooked(pre_warmer, 'funding', _ORIG_PREWARMER_FUNDING)
            and method_unhooked(pre_warmer, 'interests', _ORIG_PREWARMER_INTERESTS)
            and method_unhooked(pre_warmer, 'preflight_versions', _ORIG_PREWARMER_PREFLIGHT_VERSIONS)
            and isinstance(ol, OpeningLimits)
            and method_unhooked(ol, 'funding', _ORIG_OPENING_LIMITS_FUNDING)
            and method_unhooked(ol, 'flat', _ORIG_OPENING_LIMITS_FLAT)
            and method_unhooked(self, '_phase3_funding', _ORIG_ENGINE_PHASE3_FUNDING)
            and method_unhooked(self, '_check_ws_preflight', _ORIG_ENGINE_CHECK_WS_PREFLIGHT)
            and method_unhooked(self, '_require_pair_baseline', _ORIG_ENGINE_REQUIRE_PAIR_BASELINE)
            and method_unhooked(self, '_ws_baseline_ready', _ORIG_ENGINE_WS_BASELINE_READY)
            and method_unhooked(self, 'fees_for', _ORIG_ENGINE_FEES_FOR)
            and method_unhooked(self.baseline, 'require', _ORIG_BASELINE_REQUIRE)
            and method_unhooked(self.baseline, 'require_v2', _ORIG_BASELINE_REQUIRE_V2)
        )

    def _stage3_env_limits_fp(self):
        try:
            excluded_ex = tuple(sorted(open_excluded_exchanges()))
            prune_on = excluded_ref_prune_enabled()
        except ValueError:
            return None
        ol = self.opening_limits
        base_fp = (
            optw3_funding_fingerprint(),
            excluded_ex,
            prune_on,
            str(getattr(ol, 'funding_diff_bps_h', '')),
            str(getattr(ol, 'funding_min_diff_bps_h', '')),
            str(getattr(ol, 'baseline_bps', '')),
            str(getattr(ol, 'baseline_mad_bps', '')),
        )
        if stage3c_perf_fast_path_enabled():
            ud_rev = (self.store.universe_decisions_rev_hint()
                      if hasattr(self.store, 'universe_decisions_rev_hint') else None)
            return base_fp + (str(getattr(ol, 'funding_rate_8h', '')), ud_rev)
        return base_fp

    def _stage3_suppression_validator(self, pair, sup, now):
        """在 bus._lock 之外执行的轻量版本令牌核验（零 store.lock；阶段 3C 零 prewarmer/accounts 锁）。"""
        try:
            pre_ver, b_rev_tok, fee_ver, _cfg_ver, stop_ep, limits_fp, ctx_key, _acct_ver, _cd_rev = sup.token
            if self._stop_epoch != stop_ep:
                return False
            if hasattr(self.store, 'baseline_floor_key_epoch'):
                st_ep_exp = (b_rev_tok[1] if isinstance(b_rev_tok, tuple) and len(b_rev_tok) == 2 else None)
                if st_ep_exp is not None and self.store.baseline_floor_key_epoch(sup.baseline_key) != st_ep_exp:
                    return False
            s3c_fast = stage3c_perf_fast_path_enabled()
            pre_warmer = self._prewarmer
            if pre_warmer is None:
                return False
            if (s3c_fast and isinstance(pre_warmer, Prewarmer)
                    and method_unhooked(pre_warmer, 'preflight_versions', _ORIG_PREWARMER_PREFLIGHT_VERSIONS)):
                floor, f_vers, o_vers, a_gens = pre_warmer._preflight_ver_snap
                k0, k1 = pair
                if (
                    (f_vers.get(k0, floor), o_vers.get(k0, floor), a_gens.get(k0, 0)),
                    (f_vers.get(k1, floor), o_vers.get(k1, floor), a_gens.get(k1, 0)),
                ) != pre_ver:
                    return False
            elif pre_warmer.preflight_versions(pair) != pre_ver:
                return False
            if hasattr(self.accounts, 'fee_presence_versions'):
                if (s3c_fast and isinstance(self.accounts, Accounts)
                        and method_unhooked(self.accounts, 'fee_presence_versions', _ORIG_ACCOUNTS_FEE_PRESENCE_VERSIONS)):
                    fsnap = self.accounts._fee_presence_ver_snap
                    k0, k1 = pair
                    if (fsnap.get(k0, 0), fsnap.get(k1, 0)) != fee_ver:
                        return False
                elif self.accounts.fee_presence_versions(pair) != fee_ver:
                    return False
            if decimal_context_key() != ctx_key:
                return False
            env_fp = self._stage3_env_limits_fp()
            if env_fp is None or env_fp != limits_fp[1]:
                return False
            return True
        except Exception:
            return False

    def _make_stage3_batch_validator(self):
        """阶段 3C WP-6 批级抑制校验器：单批仅算 1 次 env_fp/decimal_context_key 并走原子快照零锁校验。"""
        if not stage3c_perf_fast_path_enabled() or not method_unhooked(
            self, '_stage3_suppression_validator', _ORIG_ENGINE_STAGE3_SUPPRESSION_VALIDATOR
        ):
            return self._stage3_suppression_validator
        env_fp = self._stage3_env_limits_fp()
        if env_fp is None:
            return lambda _pair, _sup, _now: False
        ctx_key = decimal_context_key()
        store = self.store
        floor_ep_fn = store.baseline_floor_key_epoch if hasattr(store, 'baseline_floor_key_epoch') else None
        pre_warmer = self._prewarmer
        use_pre_snap = (
            isinstance(pre_warmer, Prewarmer)
            and method_unhooked(pre_warmer, 'preflight_versions', _ORIG_PREWARMER_PREFLIGHT_VERSIONS)
        )
        accounts = self.accounts
        has_fee_pres = hasattr(accounts, 'fee_presence_versions')
        use_fee_snap = (
            has_fee_pres and isinstance(accounts, Accounts)
            and method_unhooked(accounts, 'fee_presence_versions', _ORIG_ACCOUNTS_FEE_PRESENCE_VERSIONS)
        )

        def _validate_in_batch(pair, sup, now):
            try:
                pre_ver, b_rev_tok, fee_ver, _cfg_ver, stop_ep, limits_fp, sup_ctx, _acct_ver, _cd_rev = sup.token
                if self._stop_epoch != stop_ep:
                    return False
                if ctx_key != sup_ctx:
                    return False
                if env_fp != limits_fp[1]:
                    return False
                if floor_ep_fn is not None:
                    st_ep_exp = (b_rev_tok[1] if isinstance(b_rev_tok, tuple) and len(b_rev_tok) == 2 else None)
                    if st_ep_exp is not None and floor_ep_fn(sup.baseline_key) != st_ep_exp:
                        return False
                if pre_warmer is None:
                    return False
                if use_pre_snap:
                    floor, f_vers, o_vers, a_gens = pre_warmer._preflight_ver_snap
                    k0, k1 = pair
                    if (
                        (f_vers.get(k0, floor), o_vers.get(k0, floor), a_gens.get(k0, 0)),
                        (f_vers.get(k1, floor), o_vers.get(k1, floor), a_gens.get(k1, 0)),
                    ) != pre_ver:
                        return False
                elif pre_warmer.preflight_versions(pair) != pre_ver:
                    return False
                if has_fee_pres:
                    if use_fee_snap:
                        fsnap = accounts._fee_presence_ver_snap
                        k0, k1 = pair
                        if (fsnap.get(k0, 0), fsnap.get(k1, 0)) != fee_ver:
                            return False
                    elif accounts.fee_presence_versions(pair) != fee_ver:
                        return False
                return True
            except Exception:
                return False

        return _validate_in_batch

    def _ensure_bus_suppression_hooks(self, bus):
        if bus is None or not hasattr(bus, 'set_suppression_hooks'):
            return
        if getattr(bus, '_suppression_owner', None) is not self:
            bus.set_suppression_hooks(
                active_fn=self._stage3_suppression_active,
                validator_fn=self._stage3_suppression_validator,
                owner=self,
            )

    def _expire_ws_retries(self, now):
        bus = getattr(getattr(self, 'ws_books', None), 'bus', None)
        s3_fast = stage3_perf_fast_path_enabled() and bus is not None and hasattr(bus, 'get_suppression')
        for key, (candidate, _) in list(self._ws_preflight_retry.items()):
            if not 0 <= now - candidate.received_at <= 1:
                del self._ws_preflight_retry[key]
                self._ws_indep_reject.pop(key, None)
                if key not in self._ws_bitget_settings_retry:
                    self._ws_retry_ready.discard(key)
                # WP-2：已由 CandidateBus._suppressed 接管长生命周期唤醒的对不误计 stale_dropped。
                if not (s3_fast and bus.get_suppression(key, now) is not None):
                    self.ws_diag_counts['stale_dropped'] += 1
        bg_retry = getattr(self, '_ws_bitget_settings_retry', None)
        if bg_retry:
            for key, (candidate, _) in list(bg_retry.items()):
                if not 0 <= now - candidate.received_at <= 1:
                    del bg_retry[key]
                    if key not in self._ws_preflight_retry:
                        self._ws_retry_ready.discard(key)
                    self.ws_diag_counts['stale_dropped'] += 1

    def _ws_prewarm_updated(self, source, keys):
        with self._ws_retry_lock:
            if source is not self._prewarmer:
                return
            if self._ws_preflight_retry and os.environ.get('CROSSEX_OPTW_REJECT_PREFLIGHT') != '0':
                self._expire_ws_retries(self.clock())
                for key, (candidate, legs) in list(self._ws_preflight_retry.items()):
                    if key[0] in keys or key[1] in keys:
                        self._requeue_ws_preflight(key, candidate, legs)
        if stage3_perf_fast_path_enabled():
            bus = getattr(getattr(self, 'ws_books', None), 'bus', None)
            if bus is not None and hasattr(bus, 'clear_suppressions_for_keys'):
                bus.clear_suppressions_for_keys(keys, now=self.clock())

    def _drain_ws_preflight_retries(self):
        with self._ws_retry_lock:
            if not self._ws_retry_ready or os.environ.get('CROSSEX_OPTW_REJECT_PREFLIGHT') == '0':
                return
            self._expire_ws_retries(self.clock())
            bg_retry = getattr(self, '_ws_bitget_settings_retry', None)
            for key in list(self._ws_retry_ready):
                entry = self._ws_preflight_retry.get(key)
                if entry is None and bg_retry is not None:
                    entry = bg_retry.get(key)
                if entry is None:
                    self._ws_retry_ready.discard(key)
                    continue
                if not self._requeue_ws_preflight(key, entry[0], entry[1]):
                    break

    def _requeue_ws_preflight(self, key, candidate, legs):
        self._ws_indep_reject.pop(key, None)
        bg_retry = getattr(self, '_ws_bitget_settings_retry', None)
        # CandidateBus.pop still checks epochs and live FX. Insert only while
        # this exact crossing is active, and never overwrite a newer WS hint.
        bus = self.ws_books.bus if self.ws_books is not None else None
        if bus is None:
            self._ws_preflight_retry.pop(key, None)
            if bg_retry is not None:
                bg_retry.pop(key, None)
            self._ws_retry_ready.discard(key)
            return True
        with bus._lock:
            crossing = bus._crossings.get(key)
            sup = (bus._suppressed.get(key)
                   if stage3_perf_fast_path_enabled() and hasattr(bus, '_suppressed') else None)
            crossing_ok = (crossing is not None and crossing.epochs == candidate.token.epochs
                           and crossing.first_seen_at == candidate.first_seen_at)
            sup_ok = sup is not None and sup.epochs == candidate.token.epochs
            if ((not crossing_ok and not sup_ok)
                    or any(bus._instruments.get(i.market.key) != i for i in legs)):
                self._ws_preflight_retry.pop(key, None)
                if bg_retry is not None:
                    bg_retry.pop(key, None)
                self._ws_retry_ready.discard(key)
                return True
            if not 0 <= self.clock() - candidate.received_at <= 1:
                self._ws_preflight_retry.pop(key, None)
                if bg_retry is not None:
                    bg_retry.pop(key, None)
                self._ws_retry_ready.discard(key)
                self.ws_diag_counts['stale_dropped'] += 1
                return True
            if sup_ok:
                bus._pop_suppressed_locked(key)
            # Topology reconciliation owns deletion of keys from _ws_recent.
            # Invalidate the value in place so its concurrent cleanup stays safe.
            self._ws_recent[key] = None
            if key in bus._pending:
                self._ws_preflight_retry.pop(key, None)
                if bg_retry is not None:
                    bg_retry.pop(key, None)
                self._ws_retry_ready.discard(key)
                return True
            if len(bus._pending) >= bus.capacity:
                # Keep bounded retry item until a bus slot opens or 1s expires.
                self._ws_retry_ready.add(key)
                return False
            bus._pending[key] = candidate
            if sup_ok and crossing is None:
                bus._track_pair_locked(key)
            self._ws_preflight_retry.pop(key, None)
            if bg_retry is not None:
                bg_retry.pop(key, None)
            self._ws_retry_ready.discard(key)
        bus.hub.notify('candidate')
        return True

    def _remember_ws_preflight(self, candidate, legs):
        key = (candidate.buy_key, candidate.sell_key)
        with self._ws_retry_lock:
            now = self.clock()
            self._expire_ws_retries(now)
            if not 0 <= now - candidate.received_at <= 1:
                self.ws_diag_counts['stale_dropped'] += 1
                return
            retry = self._ws_preflight_retry
            retry[key] = (candidate, tuple(legs))
            self._ws_retry_ready.discard(key)
            retry.move_to_end(key)
            if len(retry) > 64:
                evicted_key, _ = retry.popitem(last=False)
                self._ws_indep_reject.pop(evicted_key, None)
                self._ws_retry_ready.discard(evicted_key)
            # A publication between screening and registration already sent
            # its notification. Close that race with the original version.
            versions = getattr(self.prewarmer, 'preflight_versions', None)
            revision = self._ws_recent.get(key)
            if versions and revision and len(revision) > 2 and versions(key) != revision[2]:
                self._requeue_ws_preflight(key, candidate, legs)

    def _remember_bitget_settings_retry(self, candidate, legs, seen_ver):
        retry = getattr(self, '_ws_bitget_settings_retry', None)
        if retry is None:
            return
        # 锁外读取停止状态，避免在 _ws_retry_lock 内嵌套获取 store.lock。
        stops_active = bool(getattr(self, 'stops', None))
        key = (candidate.buy_key, candidate.sell_key)
        with self._ws_retry_lock:
            now = self.clock()
            self._expire_ws_retries(now)
            if not 0 <= now - candidate.received_at <= 1:
                return
            retry[key] = (candidate, tuple(legs))
            retry.move_to_end(key)
            if len(retry) > 32:
                evicted_key, _ = retry.popitem(last=False)
                if evicted_key not in self._ws_preflight_retry:
                    self._ws_retry_ready.discard(evicted_key)
            if (getattr(self.accounts, '_bitget_settings_version', 0) != seen_ver
                    and getattr(self.accounts, '_bitget_settings_cache', None) is not None
                    and getattr(self.accounts, '_bitget_leverage_writes_inflight', 0) == 0
                    and not getattr(self, 'shutdown_requested', False)
                    and not stops_active):
                self._requeue_ws_preflight(key, candidate, tuple(legs))

    def _on_bitget_settings_ready(self):
        retry = getattr(self, '_ws_bitget_settings_retry', None)
        if retry is None or getattr(self, 'shutdown_requested', False) or getattr(self, 'stops', None):
            return
        with self._ws_retry_lock:
            if not retry:
                return
            now = self.clock()
            self._expire_ws_retries(now)
            bus_full = False
            for key, (candidate, legs) in list(retry.items()):
                if bus_full:
                    # 总线已满时继续为剩余等待候选标记 ready，确保空出槽位后按顺序全部恢复。
                    self._ws_retry_ready.add(key)
                elif not self._requeue_ws_preflight(key, candidate, legs):
                    bus_full = True

    def _ws_baseline_ready(self, base, instruments, now, limits=None, *, out_hint=None, sample_times=None, out_rev=None):
        is_v2 = self._uses_v2_baseline(instruments)
        key = (self._v2_baseline_key(base, instruments) if is_v2
               else pair_key(base, *(i.market.exchange for i in instruments)))
        reverse = not is_v2 and len(instruments) == 2 and instruments[0].market.exchange > instruments[1].market.exchange
        since = now - WINDOW_SECONDS
        fast = (isinstance(self.store, Store)
                and method_unhooked(self.store, 'baseline_state', _ORIG_STORE_BASELINE_STATE)
                and method_unhooked(self.store, 'baseline_revision', _ORIG_STORE_BASELINE_REVISION)
                and method_unhooked(self.store, 'meta', _ORIG_STORE_META)
                and method_unhooked(self.store, 'meta_if_changed', _ORIG_STORE_META_IF_CHANGED)
                and method_unhooked(self.store, 'cached_meta', _ORIG_STORE_CACHED_META)
                and (_ORIG_STORE_READ_META_REVISION is None
                     or method_unhooked(self.store, '_read_meta_revision', _ORIG_STORE_READ_META_REVISION))
                and method_unhooked(self.baseline, '_is_window_truncated', _ORIGINAL_WINDOW_TRUNCATED))
        hint_state_row = None
        hint_pruned_val = None
        hint_cooldowns = None
        hint_ver_tok = None
        s3c_fast = stage3c_perf_fast_path_enabled()
        with getattr(self.store, 'lock', nullcontext()):
            in_txn = bool(getattr(getattr(self.store, 'db', None), 'in_transaction', False))
            if fast and not in_txn:
                use_hot_lru = s3c_fast and hasattr(self.store, 'baseline_hint_version_locked')
                cur_hint_ver = self.store.baseline_hint_version_locked(key) if use_hot_lru else None
                hot_cache = getattr(self, '_hot_baseline_hint_cache', None) if cur_hint_ver is not None else None
                cached_hit_row = None
                if hot_cache is not None:
                    c_entry = hot_cache.get(key)
                    if c_entry is not None and c_entry[0] == cur_hint_ver:
                        hot_cache.move_to_end(key)
                        cached_hit_row = c_entry
                if cached_hit_row is not None:
                    _, candidate_state, revision, cooldowns, pruned_val = cached_hit_row
                else:
                    self._ws_preflight_sql['baseline_state'] += 1
                    self._ws_preflight_sql['baseline_revision'] += 1
                    row = self.store.db.execute(
                        BASELINE_HINT_SQL,
                        (key,),
                    ).fetchone()
                    if row is None:
                        return False
                    candidate_state = state_row(row[:10])
                    cd_key = (self.store, self.store.db, row[13], row[14] is not None)
                    known_cd_key, cooldowns = self._ws_pair_cooldowns
                    if cd_key != known_cd_key:
                        cooldowns = json.loads(row[14]) if row[14] is not None else {}
                        self._ws_pair_cooldowns = cd_key, cooldowns
                    pruned_val = json.loads(row[15]) if row[15] is not None else None
                    revision = (row[10], row[11], row[12])
                    if hot_cache is not None:
                        hot_cache[key] = (cur_hint_ver, candidate_state, revision, cooldowns, pruned_val)
                        hot_cache.move_to_end(key)
                        while len(hot_cache) > 256:
                            hot_cache.popitem(last=False)
                checked = candidate_state.get('checked_at')
                if (candidate_state.get('ready') is not True or candidate_state.get('blocked') is not False
                        or type(checked) not in (int, float) or not math.isfinite(checked)
                        or not 0 <= now - checked < RECHECK_SECONDS):
                    return False
                if cooldowns.get(key, 0) > now:
                    return False
                if pruned_val is not None:
                    if type(pruned_val) in (int, float) and math.isfinite(pruned_val) and since < pruned_val:
                        return False
                state = candidate_state
                if cur_hint_ver is not None:
                    hint_state_row = candidate_state
                    hint_pruned_val = pruned_val
                    hint_cooldowns = cooldowns
                    hint_ver_tok = cur_hint_ver
            else:
                snap_fn = getattr(self.store, 'read_snapshot', None)
                with snap_fn() if callable(snap_fn) and not in_txn else nullcontext():
                    _, cooldowns, _ = self.store.meta_if_changed('pair_cooldowns', None, {})
                    if cooldowns.get(key, 0) > now:
                        return False
                    self._ws_preflight_sql['baseline_state'] += 1
                    state = self.store.baseline_state(key)
                    checked = state.get('checked_at')
                    if (state.get('ready') is not True or state.get('blocked') is not False
                            or type(checked) not in (int, float) or not math.isfinite(checked)
                            or not 0 <= now - checked < RECHECK_SECONDS):
                        return False
                    if self.baseline._is_window_truncated(since):
                        return False
                    # Prove enough *surviving* samples in the same snapshot as state/cooldowns.
                    self._ws_preflight_sql['baseline_revision'] += 1
                    revision = self.store.baseline_revision(key)
        entry = self.baseline._cache.get(key)
        cached_hit = entry is not None and _baseline_revision_clean(revision, entry) and bool(entry.stamps_bytes)
        if cached_hit:
            stamps = memoryview(entry.stamps_bytes).cast('d')
            first = bisect_left(stamps, since)
            ready = first < len(stamps) and _round_ready(
                dict(count=len(stamps) - first, first_at=stamps[first], latest_at=stamps[-1]), now)
        else:
            first = state.get('first_at')
            latest = state.get('latest_at')
            count_val = state.get('count')
            ready = (type(first) in (int, float) and math.isfinite(first)
                     and type(latest) in (int, float) and math.isfinite(latest)
                     and type(count_val) in (int, float) and math.isfinite(count_val)
                     and first >= since
                     and revision[0] >= count_val and (revision[2] is None or revision[2] < first)
                     and _round_ready(state, now))
        if not ready:
            return False
        if limits is not None:
            exact_cache = (
                cached_hit and entry.context == arithmetic_context()
                and entry.since <= since <= now
                and (entry.no_future or now <= entry.until)
                and (entry.stats.get('first_at') is None or entry.stats['first_at'] >= since)
                and (entry.stats.get('latest_at') is None or entry.stats['latest_at'] <= now)
            )
            if exact_cache:
                if reverse:
                    if not entry.reversed_stats:
                        return False
                    flat_state = dict(entry.stats, **entry.reversed_stats)
                else:
                    flat_state = entry.stats
            else:
                if reverse:
                    return False
                first = state.get('first_at')
                latest = state.get('latest_at')
                count_val = state.get('count')
                # Persisted median/MAD is exact only when no sample entered, slid out, or lies in the future.
                if (type(first) not in (int, float) or not math.isfinite(first) or first < since
                        or type(latest) not in (int, float) or not math.isfinite(latest) or latest > now
                        or type(count_val) not in (int, float) or revision[0] != count_val
                        or (revision[2] is not None and revision[2] >= first)):
                    return False
                flat_state = state
            try:
                limits.flat(flat_state)
            except Exception:
                return False
            if sample_times is not None:
                sample_times.extend((flat_state.get('first_at'), flat_state.get('latest_at')))
            if out_rev is not None:
                out_rev.append(revision)
            if (out_hint is not None and exact_cache and (not reverse or entry.reversed_stats is not None)
                    and isinstance(self.store, Store) and _p4a_enabled()):
                if s3c_fast and hint_ver_tok is not None and hint_state_row is not None:
                    out_hint.append(VerifiedBaselineHint(
                        key, is_v2, reverse, revision, entry.context, entry.since, entry.until, entry.no_future,
                        MappingProxyType(dict(entry.stats)), MappingProxyType(dict(entry.reversed_stats)) if reverse else None,
                        entry.stamps_bytes, self.baseline, self.store,
                        hint_state_row, hint_pruned_val, hint_cooldowns, hint_ver_tok))
                else:
                    out_hint.append(VerifiedBaselineHint(
                        key, is_v2, reverse, revision, entry.context, entry.since, entry.until, entry.no_future,
                        MappingProxyType(dict(entry.stats)), MappingProxyType(dict(entry.reversed_stats)) if reverse else None,
                        entry.stamps_bytes, self.baseline, self.store))
        return True

    def _check_ws_preflight(self, instruments, limits, values=None, *, mark_reject=None, mark_class_a=None):
        try:
            funding = self._phase3_funding(instruments, cache_only=True)
            if (not isinstance(funding, (list, tuple)) or len(funding) != 2
                    or any(not isinstance(row, dict) or not row for row in funding)):
                raise ValueError
        except Exception:
            if mark_reject:
                mark_reject('funding_unavailable')
            raise AdmissionError('funding_unavailable') from None
        try:
            self._check_funding(limits, funding, values=values, now=self.clock(),
                                instruments=instruments, record_diag=True)
        except AdmissionError as error:
            if mark_reject and error.reason == 'funding_diff':
                mark_reject(error.reason, funding, subreason=error.subreason)
            raise
        watch_on = bool(values and values.get('watch_window_seconds', 0) > 0)
        oi_rows = ()

        def check_funding_details():
            now = dec(self.clock())
            for row in funding:
                if (not row.get('history_ok') or any(row.get(k) is None or isinstance(row[k], bool)
                                                    for k in ('captured_at', 'next'))
                        or not 0 <= now - dec(row['captured_at']) <= 300
                        or dec(row['next']) - now < open_buffer_seconds(row)):
                    if mark_reject:
                        mark_reject('funding_unknown_or_near', funding, now, oi_rows=oi_rows if not watch_on else None)
                    raise AdmissionError('funding_unknown_or_near')
            for row in funding:
                try:
                    check_funding_blacklist_row(row)
                except ValueError:
                    if mark_class_a:
                        mark_class_a('funding_blacklist', funding, now)
                    raise AdmissionError('funding_blacklist') from None

        def check_oi():
            routed = [n for n, inst in enumerate(instruments) if is_oi_routed(inst.market)]
            if routed:
                try:
                    rows = self.prewarmer.interests(instruments, self.clock())
                    if len(rows or ()) != len(instruments) or any(not rows[n] for n in routed):
                        raise ValueError
                    return rows
                except Exception:
                    if mark_class_a:
                        mark_class_a('oi_missing')
                    raise AdmissionError('oi_missing') from None
            return ()

        if watch_on:
            check_funding_details()
            check_oi()
        else:
            oi_rows = check_oi()
            check_funding_details()

    def ws_diag_metrics(self):
        def summary(samples):
            row = self._latency_summary(samples.copy())
            return dict(count=row.get('count', 0), p50_ms=row.get('p50_ms'),
                        p95_ms=row.get('p95_ms'), max_ms=row.get('max_ms'))

        stages = {}
        try:
            stages['bus_floor_f1_mode'] = bus_floor_f1_mode()
        except ValueError as error:
            stages.update(bus_floor_f1_mode='off', bus_floor_f1_error=str(error))
        f1_shadow = getattr(self, '_ws_f1_shadow', None)
        if f1_shadow:
            stages['bus_floor_f1_shadow'] = dict(f1_shadow)
        stage_map = getattr(self, '_ws_review_stages', None)
        if stage_map and (stage_map['preflight'] or stage_map['baseline']):
            stages['review_stages_ms'] = {k: summary(v) for k, v in stage_map.items()}
            stages['preflight_sql_counts'] = dict(getattr(self, '_ws_preflight_sql', {}))
        if _p4a_enabled():
            baseline_diag = self.baseline.diag_metrics() if hasattr(self.baseline, 'diag_metrics') else {}
            for name, counters in (('baseline_diag', baseline_diag), ('post_fast_reject', self._ws_post_diag),
                                   ('bus_shadow', self._ws_bus_shadow)):
                samples = dict(counters)
                if any(samples.values()):
                    stages[name] = samples
        for name, counter in (('funnel', getattr(self, '_ws_funnel', None)),
                              ('maker_leg_rejects', getattr(self, '_ws_maker_leg_rejects', None)),
                              ('stale_subreasons', getattr(self, '_ws_stale_subreasons', None))):
            if counter:
                stages[name] = dict(counter)
        lifecycle = {}
        for name, counter in (('cancel_reasons', getattr(self, '_ws_maker_cancel_reasons', None)),
                              ('adverse_subreasons', getattr(self, '_ws_maker_adverse_subreasons', None)),
                              ('unsent_reasons', getattr(self, '_ws_maker_unsent_reasons', None))):
            if counter:
                lifecycle[name] = dict(counter)
        dwell_samples = getattr(self, '_ws_maker_dwell_ms', None)
        if dwell_samples:
            lifecycle['resting_dwell_ms'] = summary(dwell_samples)
        send_stages = getattr(self, '_ws_maker_send_stages_ms', None)
        if send_stages and any(send_stages.values()):
            lifecycle['send_stages_ms'] = {k: summary(v) for k, v in send_stages.items() if v}
        if lifecycle:
            stages['maker_lifecycle'] = lifecycle
        prefetch_lock = getattr(self, '_stale_prefetch_lock', None)
        if prefetch_lock is not None:
            ws_ts_gaps = getattr(getattr(self, 'ws_books', None), '_hedge_ts_fault_gaps', 0)
            with prefetch_lock:
                counts = getattr(self, '_ws_stale_prefetch', None)
                latency = getattr(self, '_ws_stale_prefetch_ms', None)
                err_sub = getattr(self, '_ws_stale_prefetch_err_sub', None)
                if counts or latency or ws_ts_gaps:
                    out_counts = dict(counts or {})
                    if ws_ts_gaps:
                        out_counts['ws_ts_fault_gaps'] = int(ws_ts_gaps)
                    pf_out = dict(counts=out_counts, latency_ms=summary(latency or deque()))
                    if err_sub:
                        pf_out['rest_error_subreasons'] = dict(err_sub)
                    stages['stale_prefetch'] = pf_out
        try:
            ws_markets = getattr(self, 'ws_markets', {})
            if ws_markets and hasattr(self.accounts, 'fee_coverage_for'):
                stages['fee_coverage'] = self.accounts.fee_coverage_for(ws_markets.values())
        except Exception:
            pass
        try:
            if hasattr(self.accounts, 'bitget_settings_diag'):
                bg_diag = self.accounts.bitget_settings_diag()
                if any(v for k, v in bg_diag.items()
                       if k not in ('cache_present', 'writes_inflight', 'version', 'snapshot_skip_hook')):
                    stages['bitget_settings'] = bg_diag
        except Exception:
            pass
        optw3_diag = getattr(self, '_ws_optw3_diag', None)
        optw3_cfg = optw3_modes()
        peer_pf_diag = {}
        peer_pf_lock = getattr(self, '_ws_peer_prefetch_lock', None)
        if peer_pf_lock is not None:
            with peer_pf_lock:
                peer_pf_diag = dict(getattr(self, '_ws_peer_prefetch_diag', None) or {})
        ws_sync_3v = _ws_sync_3v_mode()
        if optw3_diag or peer_pf_diag or ws_sync_3v != 'off' or any(m != 'off' for m in optw3_cfg.values()):
            optw3_out = dict(modes=optw3_cfg, diag=dict(optw3_diag or {}))
            if ws_sync_3v != 'off':
                optw3_out['ws_sync_3v'] = ws_sync_3v
            if peer_pf_diag or _ws_sync_peer_prefetch_mode() != 'off':
                pf_block = dict(mode=_ws_sync_peer_prefetch_mode(), counts=peer_pf_diag)
                try:
                    pf_cd = _ws_peer_prefetch_cooldown_seconds()
                    if pf_cd != _WS_PEER_PREFETCH_COOLDOWN_S:
                        pf_block['cooldown_s'] = pf_cd
                except ValueError:
                    pf_block['cooldown_s'] = 'invalid'
                optw3_out['peer_prefetch'] = pf_block
            stages['optw3'] = optw3_out
        return dict(**stages, counts=dict(self.ws_diag_counts), review_ms=summary(self._ws_review_ms),
                    first_enqueue_to_review_ms=summary(self.ws_latency['first_enqueue_to_review']),
                    review_by_reason={k: summary(v) for k, v in self._ws_review_by_reason.copy().items()})

    def ingest_ws(self, candidate: Candidate, now=None):
        with self._coordinator_lock, ExitStack() as screening:
            self.last_ingest_yielded = False
            if not isinstance(candidate, Candidate) or self.phase3_mode not in (1, 3):
                self.ws_diag_counts['inactive_or_invalid'] += 1
                return
            now = self.clock() if now is None else now
            self.ws_counts['received'] += 1
            legs = [self.ws_markets.get(k) for k in (candidate.buy_key, candidate.sell_key)]
            if None in legs or not self.ws_covered(legs):
                self.ws_diag_counts['coverage_dropped'] += 1
                return
            try:
                excluded_ex = open_excluded_exchanges()
                prune_on = excluded_ref_prune_enabled()
                _ws_peer_prefetch_cooldown_seconds()
            except ValueError:
                self.ws_diag_counts['config_invalid_dropped'] += 1
                return
            if excluded_ex and any(leg.market.exchange.lower() in excluded_ex for leg in legs):
                self.ws_diag_counts['exchange_open_excluded_dropped'] += 1
                return
            self.prewarmer.prioritize(legs)
            try:
                self._ws_snapshot(legs, self.opening_limits, candidate.token.epochs, build_books=False)
            except AdmissionError:
                self.ws_diag_counts['snapshot_dropped'] += 1
                return
            self.ws_counts['valid'] += 1
            if not 0 <= now - candidate.received_at <= 1:
                self.ws_diag_counts['stale_dropped'] += 1
                return
            review_reads = getattr(self.store, 'review_read_cache', nullcontext)
            if hasattr(self.stops, 'flush'):
                self.stops.flush()
            screening.enter_context(review_reads())
            if self.phase3_mode == 3 and self.limits.program_scope and self._refresh_pending():
                screening.close()
                if not self._certify_refresh_pending_locally():
                    self.ws_diag_counts['refresh_certify_dropped'] += 1
                    return
                if hasattr(self.stops, 'flush'):
                    self.stops.flush()
                screening.enter_context(review_reads())
                now = self.clock()
                try:
                    self._ws_snapshot(legs, self.opening_limits, candidate.token.epochs, build_books=False)
                except AdmissionError:
                    self.ws_diag_counts['refresh_snapshot_dropped'] += 1
                    return
            has_uncommitted = getattr(self.stops, 'has_uncommitted', None)
            if callable(has_uncommitted) and has_uncommitted():
                screening.close()
                self.stops.flush()
                screening.enter_context(review_reads())
                now = self.clock()
            if not 0 <= now - candidate.received_at <= 1:
                self.ws_diag_counts['stale_dropped'] += 1
                return
            if not self.can_open():
                self.ws_diag_counts['open_gate_dropped'] += 1
                if self.active_maker_pair() is not None:
                    self.ws_counts['maker_exclusive_dropped'] += 1
                return
            key = (candidate.buy_key, candidate.sell_key)
            bus = getattr(getattr(self, 'ws_books', None), 'bus', None)
            self._ensure_bus_suppression_hooks(bus)
            # WP-2 顶层 O(1) 抑制兜底（在 pre_baseline / universe.resolve / store.pairs 之前拦截已入队旧候选）。
            if (stage3_perf_fast_path_enabled() and bus is not None and hasattr(bus, 'get_suppression')
                    and self._stage3_suppression_active()):
                if hasattr(self.store, '_drain_floor_changes'):
                    self.store._drain_floor_changes(blocking=False)
                sup = bus.get_suppression(key, now)
                if sup is not None:
                    sup_ok = False
                    try:
                        with self.store.lock:
                            self._observe_stop_file()
                        if (sup.epochs == candidate.token.epochs
                                and self._stage3_suppression_validator(key, sup, now)):
                            _pre_v, b_rev_tok, _fee_v, sup_cfg_ver, _stop_ep, _lfp, _ctx, sup_acct_ver, sup_cd_rev = sup.token
                            b_rev = b_rev_tok[0] if (isinstance(b_rev_tok, tuple) and len(b_rev_tok) == 2) else b_rev_tok
                            b_st_ep = b_rev_tok[1] if (isinstance(b_rev_tok, tuple) and len(b_rev_tok) == 2) else None
                            cur_cfg = self.settings.read()
                            cur_acct_ver = getattr(self.account_cache, 'version', None)
                            if (cur_cfg.get('fallback') is not True
                                    and cur_cfg.get('version') == sup_cfg_ver
                                    and cur_acct_ver == sup_acct_ver):
                                cur_cd_rev = (self.store.meta_revision_only('pair_cooldowns')
                                              if hasattr(self.store, 'meta_revision_only') else None)
                                if cur_cd_rev == sup_cd_rev:
                                    b_ep_ok = (
                                        b_st_ep is None
                                        or not hasattr(self.store, 'baseline_floor_key_epoch')
                                        or self.store.baseline_floor_key_epoch(sup.baseline_key) == b_st_ep
                                    )
                                    if b_ep_ok and (sup.baseline_key is None or self.store.baseline_revision(sup.baseline_key) == b_rev):
                                        ingest_base_ok = True
                                        if sup.baseline_key is None and stage3c_perf_fast_path_enabled():
                                            bmeta_map = getattr(self, '_sup_ingest_baseline_meta', None)
                                            bmeta = bmeta_map.get(key) if bmeta_map is not None else None
                                            if bmeta is not None and bmeta[0] is sup:
                                                _, bm_key, bm_rev, bm_ep, bm_unacc, bm_until = bmeta
                                                if (bm_until is not None and now >= bm_until):
                                                    ingest_base_ok = False
                                                elif (hasattr(self.store, 'unaccounted_changes')
                                                      and self.store.unaccounted_changes() != bm_unacc):
                                                    ingest_base_ok = False
                                                elif (bm_ep is not None and hasattr(self.store, 'baseline_floor_key_epoch')
                                                      and self.store.baseline_floor_key_epoch(bm_key) != bm_ep):
                                                    ingest_base_ok = False
                                                elif self.store.baseline_revision(bm_key) != bm_rev:
                                                    ingest_base_ok = False
                                        vol_ok = ingest_base_ok
                                        if (vol_ok and sup.reason in ('funding_diff', 'funding_unavailable',
                                                                      'funding_unknown_or_near', 'funding_blacklist', 'oi_missing')
                                                and callable(getattr(self.market, 'cached_turnovers', None))):
                                            try:
                                                self.check_cached_volumes(legs, cur_cfg['values'])
                                            except ValueError as vol_err:
                                                if str(vol_err) == 'volume_too_low':
                                                    vol_ok = False
                                        if vol_ok:
                                            sup_ok = True
                    except Exception:
                        sup_ok = False
                    if sup_ok:
                        if sup.reason in ('funding_diff', 'funding_unavailable', 'funding_unknown_or_near'):
                            with self._ws_retry_lock:
                                rec = self._ws_indep_reject.get(key)
                            if rec is not None and _mutation_sample(self.store) == rec.token:
                                with self._ws_retry_lock:
                                    if key in self._ws_preflight_retry and 0 <= now - candidate.received_at <= 1:
                                        self._ws_preflight_retry[key] = candidate, tuple(legs)
                                        self._ws_preflight_retry.move_to_end(key)
                                        self._ws_indep_reject.move_to_end(key)
                                self.ws_diag_counts['dedup_skipped'] += 1
                                self._ws_review_reason = 'dedup_skipped'
                                return
                            if rec is not None:
                                self.ws_counts[sup.reason] += 1
                                self._ws_review_reason = sup.reason
                                return
                        self.ws_diag_counts['suppressed_skipped'] += 1
                        self._ws_review_reason = 'suppressed_skipped'
                        return
                    bus.clear_suppressions(pairs=(key,), now=now, reevaluate=False)
            revision = (candidate.token.epochs, candidate.token.revisions)
            probe_reject = False
            cur_tok = cur_ctx = None
            if os.environ.get('CROSSEX_OPTW_REJECT_PREFLIGHT') != '0':
                versions = getattr(self.prewarmer, 'preflight_versions', None)
                try:
                    cfg_ver = self.settings.read()['version']
                except Exception:
                    cfg_ver = object()
                pre_versions_now = versions(key) if versions else None
                revision += (pre_versions_now, cfg_ver)
                indep_reject = getattr(self, '_ws_indep_reject', None)
                probe_reject = indep_reject is not None and os.environ.get('CROSSEX_OPTW_P3_FAST_PATH', '1') != '0'
                if not probe_reject and indep_reject:
                    with self._ws_retry_lock:
                        indep_reject.clear()
                elif probe_reject and indep_reject:
                    with self._ws_retry_lock:
                        has_reject = key in indep_reject
                    if (has_reject and isinstance(self.store, Store)
                            and method_unhooked(self.store, 'mutation_token', _ORIG_STORE_MUTATION_TOKEN)):
                        cur_tok = _mutation_sample(self.store)
                        cur_ctx = decimal_context_key()
            if _p4b_enabled() and (floor_ver := getattr(candidate, 'floor_ver', 0)) != 0:
                revision += (floor_ver,)
            optw3_fp = optw3_policy_fingerprint()
            if any(m != 'off' for _, m in optw3_fp):
                revision += (optw3_fp,)
            if (os.environ.get('CROSSEX_OPTW_REJECT_PREFLIGHT') != '0'
                    and any(leg.market.exchange == 'bitget' for leg in legs)):
                bg_ver = getattr(self.accounts, '_bitget_settings_version', 0)
                if type(bg_ver) is int and bg_ver > 0:
                    revision += (('bitget_settings', bg_ver),)
            try:
                tick_cap = maker.max_open_tick_bps()
            except ValueError:
                self.ws_diag_counts['config_invalid_dropped'] += 1
                return
            if tick_cap > 0:
                revision += (('max_open_tick_bps', str(tick_cap)),)
            if excluded_ex:
                revision += (('open_excluded_exchanges', tuple(sorted(excluded_ex))),)
            if excluded_ex or not prune_on:
                revision += (('excluded_ref_prune', prune_on),)
            m3v = _ws_sync_3v_mode()
            if m3v != 'off':
                revision += (('ws_sync_3v', m3v),)
            optw3_ff_now = optw3_funding_fingerprint()
            excluded_fp_now = ('open_excluded_exchanges', tuple(sorted(excluded_ex)))
            prune_fp_now = ('excluded_ref_prune', prune_on)
            with self._ws_retry_lock:
                duplicate = self._ws_recent.get(key) == revision
                rec = indep_reject.get(key) if probe_reject else None
                rec_ff = (rec.limits[2] if (rec is not None and len(rec.limits) > 2)
                          else ('favorable_funding', 'off'))
                rec_ex = (rec.limits[3] if (rec is not None and len(rec.limits) > 3)
                          else ('open_excluded_exchanges', ()))
                rec_prune = (rec.limits[4] if (rec is not None and len(rec.limits) > 4)
                             else ('excluded_ref_prune', True))
                if rec is not None and not (
                        key in self._ws_preflight_retry and key not in self._ws_retry_ready
                        and rec_ff == optw3_ff_now and rec_ex == excluded_fp_now
                        and rec_prune == prune_fp_now
                        and _reject_matches(rec, self.prewarmer, self.ws_books, candidate.token.epochs,
                                            pre_versions_now, cfg_ver, self._stop_epoch, cur_tok, cur_ctx, now)):
                    indep_reject.pop(key)
                    duplicate = False
                    rec = None
                if not duplicate:
                    self._ws_recent[key] = revision
                    if rec is None:
                        self._ws_preflight_retry.pop(key, None)
                        self._ws_retry_ready.discard(key)
            if duplicate:
                self.ws_diag_counts['dedup_skipped'] += 1
                return
            total_ms = (now - candidate.received_at) * 1000
            pushed_at = candidate.updated_at or candidate.enqueued_at
            rx_ms = min(total_ms, max(0.0, (pushed_at - candidate.received_at) * 1000))
            self.ws_latency['local_receipt_to_review'].append(total_ms)
            self.ws_latency['rx_to_enqueue'].append(rx_ms)
            self.ws_latency['enqueue_to_review'].append(total_ms - rx_ms)
            self.ws_latency['first_enqueue_to_review'].append(max(0., (now - candidate.enqueued_at) * 1000))
            # Only the coordinator owns this call and its reason, including None-returning rejections.
            self._ws_review_reason = 'reviewed'
            reason = 'review_error'
            started = time.monotonic()
            try:
                pair = self._review_claimed(None, now, candidate=candidate, screening=screening)
                reason = self._ws_review_reason
                if isinstance(pair, dict):
                    reason = (pair.get('release_rejection') or pair.get('send_rejection') or
                              pair.get('exit_reason') or pair.get('state') or reason)
                return pair
            finally:
                elapsed = (time.monotonic() - started) * 1000
                self._ws_review_ms.append(elapsed)
                samples = self._ws_review_by_reason.get(reason)
                if samples is None and len(self._ws_review_by_reason) < 16:
                    self._ws_review_by_reason[reason] = samples = deque(maxlen=64)
                if samples is not None:
                    samples.append(elapsed)

    def _finish_watch(self, item, reason, stage, **details):
        self.store.skip(item.trigger_id, reason, stage=stage, watch_attempts=item.attempts, **details)
        self._watch.pop(item.key)
        wp = getattr(self, '_watch_prefetch', None)
        if wp is not None:
            prev = wp.pop(item.key, None)
            if prev is not None:
                prev[1].cancel()

    def _abandon_watches(self):
        for item in list(self._watch.values()):
            self._finish_watch(item, 'open_gate_changed', 'watch_abandoned')

    def step_watch(self):
        """先清理终态，再按绝对到期时间最多复核一个候选。"""
        with self._coordinator_lock:
            if not self._watch:
                return False
            epoch = self._current_pause_epoch()
            if self._last_stop_mtime_ns is not None or self.store.meta('state') in ('HALTING', 'HALTED'):
                self._abandon_watches()
                return False
            now = self.clock()
            for item in list(self._watch.values()):
                if item.pause_epoch != epoch:
                    self._finish_watch(item, 'open_gate_changed', 'watch_abandoned')
                elif now >= item.expires_at or item.attempts > len(WATCH_OFFSETS):
                    self._finish_watch(item, item.last_reason, 'watch_expired')
            item = min(self._watch.values(), key=lambda candidate: candidate.next_at, default=None)
            if item is None or item.next_at > now or not self.can_open():
                return False
            try:
                excluded_ex = open_excluded_exchanges()
            except ValueError:
                return False
            if excluded_ex:
                mapping = getattr(getattr(self, 'market', None), 'mapping', None)
                if isinstance(mapping, dict):
                    raw_watch = [mapping.get(k) for k in item.key]
                    if all(inst is not None for inst in raw_watch):
                        try:
                            check_open_excluded_exchanges(raw_watch, excluded=excluded_ex)
                        except AdmissionError:
                            self._finish_watch(item, 'exchange_open_excluded', 'review')
                            return False
            nonblocking = self.phase3_mode == 3
            if nonblocking:
                wp = self._watch_prefetch
                pending_job = wp.get(item.key)
                mono_now = time.monotonic()
                if pending_job is not None:
                    deadline, future = pending_job
                    if not future.done() and mono_now < deadline:
                        return False
                    wp.pop(item.key, None)
                    if not future.done():
                        future.cancel()
                else:
                    try:
                        raw = [self.market.mapping[k] for k in item.key]
                        resolved = self.universe.resolve(raw)
                        check_open_excluded_exchanges(resolved, excluded=excluded_ex)
                        cold_legs = [inst for inst in resolved if not self._ws_legs([inst])]
                    except AdmissionError as err:
                        if err.reason == 'exchange_open_excluded':
                            self._finish_watch(item, 'exchange_open_excluded', 'review')
                            return False
                        cold_legs = []
                        resolved = None
                    except Exception:
                        cold_legs = []
                        resolved = None
                    if cold_legs and not self._has_fresh_cold_books(cold_legs, now, mono_now, pair_key=item.key):
                        deadline = mono_now + .75
                        gen = self.cold_generation
                        future = self._cold_prefetch_pool.submit(
                            self.prefetch_cold_instruments, resolved,
                            deadline=deadline, generation=gen, include_books=True)
                        wp[item.key] = (deadline, future)
                        return False
            item.attempts += 1
            self.last_ingest_yielded = False
            self._review_claimed(item.payload, item.claimed_at, item=item, nonblocking_shadow=nonblocking)
            return self.last_ingest_yielded

    def _watch_rejection(self, payload, key, claimed_at, config, reason, item, pause_epoch):
        now = self.clock()
        if item is None:
            expires_at = min(claimed_at + float(config['values']['watch_window_seconds']),
                             timestamp(payload['opened_at']) + 120)
            item = WatchCandidate(payload['id'], key, deepcopy(payload), claimed_at, expires_at,
                                  config['version'], pause_epoch, reason)
            if now >= expires_at:
                self.store.skip(item.trigger_id, reason, stage='watch_expired', watch_attempts=1)
                return
            if (len(self._watch) >= MAX_WATCH_CANDIDATES
                    or (key not in self._watch_recent_until and len(self._watch_recent_until) >= 256)):
                self.store.skip(item.trigger_id, reason, stage='watch_full')
                return
            self.store.mark_watching(item.trigger_id)
            self._watch[key] = item
            self._watch_recent_until[key] = max(self._watch_recent_until.get(key, 0.0), expires_at)
        else:
            item.last_reason = reason
            if now >= item.expires_at or item.attempts > len(WATCH_OFFSETS):
                self._finish_watch(item, reason, 'watch_expired')

    def _ingest(self, payload, *, nonblocking_shadow=False):
        self.last_ingest_yielded=False
        now=self.clock()
        identity=payload.get('id')
        if not isinstance(identity,str) or not identity or len(identity)>128:
            return
        if not self.store.claim(identity,{'received_at':now, 'source':'shadow'}):
            return
        self.store.event('TRIGGER',{'id':identity, 'source':'shadow'})
        reason=exec_trigger_reason(payload,now)
        if reason is None and not self.can_open():
            self._certify_refresh_pending_locally()
        if reason is not None or not self.can_open():
            self.store.skip(identity,'filter_or_open_gate')
            return
        return self._review_claimed(payload, now, nonblocking_shadow=nonblocking_shadow)

    def _f1_shadow_reject(self, candidate, instruments, baseline, values, *, out=None):
        counters = getattr(self, '_ws_f1_shadow', None)
        if counters is None or _safe_f1_mode() != 'shadow':
            return False
        try:
            bounds = candidate.bounds
            if (type(bounds) is not tuple or len(bounds) != 3
                    or any(type(x) not in (int, float) or math.isnan(x) or x == math.inf for x in bounds)
                    or max(bounds) == -math.inf):
                return False
            # 发布方整体不可变替换快照字典，影子热路径仅 O(1) 查两腿键，避免每次 WS 复核复制全表。
            fee_ver = getattr(self.accounts, 'fee_version', None)
            taker = getattr(self.accounts, 'fee_snapshots', None)
            maker_rates = getattr(self.accounts, 'maker_fee_snapshots', None)
            if not isinstance(taker, dict) or not isinstance(maker_rates, dict):
                taker, maker_rates, fee_ver = self.accounts.fee_snapshot_bundle()
            now = self.clock()
            level, expiry = _floor_level(instruments, values, now, dec(baseline['baseline_bps']),
                                         (taker, maker_rates))
            if expiry is None or expiry <= now:
                return False
            rejected = max(bounds) < level
            counters['total'] += 1
            counters['would_reject'] += int(rejected)
            counters.setdefault('false_reject', 0)
            if rejected and out is not None:
                out[:] = [level, fee_ver]
            return rejected
        except Exception:
            return False

    def _bus_shadow_reject(self, candidate, instruments, baseline, values):
        try:
            bounds = candidate.bounds
            if type(bounds) is not tuple or len(bounds) != 3:
                return None
            if any(type(x) not in (int, float) or math.isnan(x) or x == math.inf for x in bounds):
                return None
            best = max(bounds)
            if best == -math.inf:
                return None
            fx = entry_fx_buffer_bps(instruments[0].spec.quote, instruments[1].spec.quote,
                                     values.get('fx_drift_buffer_bps', DEFAULT_FX_DRIFT_BUFFER_BPS))
            frac = dec(values.get('convergence_fraction', .5))
            threshold = dec(baseline['baseline_bps']) + max(dec(values['min_excess_bps']) + fx,
                                                            (dec(values.get('min_target_net_bps', 5)) + fx) / frac)
            rejected = dec(best) * 10000 + dec('1e-6') < threshold
            self._ws_bus_shadow['total'] += 1
            if rejected:
                self._ws_bus_shadow['would_reject'] += 1
            return rejected
        except Exception:
            return None

    def _review_entry(self, instruments, fees, funding, turnovers, baseline, config, *, ws_fast_reject=False,
                      allow_snapshot_retry=False, **review_options):
        values = config['values']
        check_dex_open_switches(instruments, values, maker_open=False)
        if allow_snapshot_retry and method_unhooked(self, 'opening_review', _ORIG_ENGINE_OPENING_REVIEW):
            review_options['allow_snapshot_retry'] = True
        ws_fast_reject = ws_fast_reject and _p4a_enabled()
        if ws_fast_reject and method_unhooked(self, 'opening_review', _ORIG_ENGINE_OPENING_REVIEW):
            review_options['ws_fast_reject'] = True
        try:
            books,fill,evidence=self.opening_review(instruments,fees,funding,turnovers,baseline,config,**review_options)
            return books, fill, evidence, False
        except ValueError as taker_error:
            plain_taker_reason = (taker_error.args[0] if len(taker_error.args) == 1
                                  and type(taker_error.args[0]) is str else None)
            if (values.get('maker_enabled') != 1 or plain_taker_reason not in ('review_rejected', 'size_too_small')
                    or not hasattr(taker_error, 'maker_context')):
                raise
            _inc_bounded(getattr(self, '_ws_funnel', None), 'maker_fallback_entered')
            rates = self.maker_fees_for(instruments)
            if not rates:
                _inc_bounded(getattr(self, '_ws_funnel', None), 'maker_fee_missing')
                raise
            books, effective, interests, available = taker_error.maker_context
            now_maker = self.clock()
            fx_band = self._trading_fx_band(instruments, now_maker)
            try:
                fx_kwargs = dict(fx_band=fx_band) if fx_band is not None else {}
                if maker.quote_maker is maker._ORIG_QUOTE_MAKER:
                    leg_diag = getattr(self, '_ws_maker_leg_rejects', None)
                    if leg_diag is not None:
                        fx_kwargs['_leg_diag'] = leg_diag
                    if ws_fast_reject:
                        fx_kwargs['_diag'] = self._ws_post_diag
                args = (instruments, books, fees, rates, funding, turnovers, effective,
                        values, available, self.limits.leg, interests, now_maker)
                if (maker.quote_maker is maker._ORIG_QUOTE_MAKER
                        and getattr(maker, 'quote_maker_candidates', None)
                        is getattr(maker, '_ORIG_QUOTE_MAKER_CANDIDATES', None)):
                    candidates = maker.quote_maker_candidates(*args, **fx_kwargs)
                else:
                    candidates = (maker.quote_maker(*args, **fx_kwargs),)
            except ValueError as error:
                if str(error) == 'review_rejected':
                    maker_gap = error.top_gap_bps
                    error.top_gap_bps = min(maker_gap, getattr(taker_error, 'top_gap_bps', dec('1e20')))
                    if plain_taker_reason == 'size_too_small' and maker_gap <= 0:
                        taker_error.top_gap_bps = error.top_gap_bps
                        raise taker_error from error
                raise
            _inc_bounded(getattr(self, '_ws_funnel', None), 'maker_quoted')
            routed_legs = [n for n, inst in enumerate(instruments) if is_oi_routed(inst.market)]
            limits = self.opening_limits.restricted(values)
            peer_opts = {}
            if review_options.get('sentinel_bundle') is not None:
                limits = self._w7_limits(limits)
                peer_opts['sentinel_bundle'] = review_options['sentinel_bundle']
            f_maker_dec = self._check_funding(limits, funding, values=values, now=now_maker,
                                              instruments=instruments, record_diag=False)
            used_favorable = bool(f_maker_dec and f_maker_dec.used_favorable)
            reference = self.reference_snapshot(instruments)
            outlier_now = self.clock()
            last_outlier_error = None
            last_depth_error = None
            pref_mode, tolerance = maker.leg_pref_config()
            qualified = []
            funnel = getattr(self, '_ws_funnel', None)
            s3d_share_peer_ctx = stage3d_perf_fast_path_enabled()
            shared_peer_ctx = {}
            for cand in candidates:
                missing = [n for n in routed_legs if n not in cand['sizing']['oi_legs_used']]
                if missing:
                    raise oi_missing_error(instruments, missing, 'sizing', 'not_used_by_sizing')
                if used_favorable and not check_favorable_reverse_liquidity(books, cand['quantity']):
                    self._record_optw3_diag('funding:favorable_6_to_8_reverse_depth_fail')
                    last_depth_error = AdmissionError('funding_diff', subreason='favorable_6_to_8_reverse_depth_fail')
                    continue
                outlier_sync_cache = (
                    {k: shared_peer_ctx[k] for k in _OPTW3_SHARED_SYNC_KEYS if k in shared_peer_ctx}
                    if s3d_share_peer_ctx else {}
                )
                try:
                    evidence = self._check_outlier(limits, instruments, books, reference,
                                                   cand['excess_bps'], outlier_now, fx_band=fx_band,
                                                   allow_optw3_rescue=not used_favorable,
                                                   _sync_cache=outlier_sync_cache, **peer_opts)
                    # 对冲缓冲不能降低单所异常贡献要求；与上一步绑定同一份实时同步参考快照。
                    if 'raw_excess_bps' in cand and dec(cand['raw_excess_bps']) > dec(cand['excess_bps']):
                        raw_ev = self._check_outlier(limits, instruments, books, reference,
                                                     cand['raw_excess_bps'], outlier_now, fx_band=fx_band,
                                                     allow_optw3_rescue=not used_favorable, record_diag=False,
                                                     _sync_cache=outlier_sync_cache, **peer_opts)
                        if _evidence_uses_outlier_rescue(raw_ev) and not _evidence_uses_outlier_rescue(evidence):
                            evidence = dict(evidence, optw3_rule=raw_ev['optw3_rule'],
                                            optw3_subreason=raw_ev.get('optw3_subreason'))
                            if raw_ev.get('excluded_ref_pruned'):
                                evidence['excluded_ref_pruned'] = list(raw_ev['excluded_ref_pruned'])
                except Exception as error:
                    if isinstance(error, AdmissionError) and error.reason == 'not_single_venue_outlier':
                        last_outlier_error = error
                        continue
                    _inc_bounded(getattr(self, '_ws_funnel', None), 'maker_outlier_rejected')
                    raise
                finally:
                    if s3d_share_peer_ctx:
                        for _rk in _OPTW3_SHARED_SYNC_KEYS:
                            if _rk in outlier_sync_cache and _rk not in shared_peer_ctx:
                                shared_peer_ctx[_rk] = outlier_sync_cache[_rk]
                qualified.append((cand, evidence))
                if pref_mode == 'off' and not (isinstance(evidence, dict) and evidence.get('optw3_rule')):
                    break
            if not qualified:
                if last_outlier_error is not None:
                    _inc_bounded(funnel, 'maker_outlier_rejected')
                    raise last_outlier_error
                raise last_depth_error
            # 显式三档排序：原策略原生 > A1/A2 4+所同步 > 3V 及其他 OptW.3 恢复规则。
            def _outlier_tier(ev):
                rule = ev.get('optw3_rule') if isinstance(ev, dict) else None
                if not rule:
                    return 0
                if rule == 'ws_peer_refresh':
                    return 1
                return 2

            best_tier = min(_outlier_tier(ev) for _, ev in qualified)
            active_pool = [pair for pair in qualified if _outlier_tier(pair[1]) == best_tier]
            quote, evidence = active_pool[0]
            if quote is not candidates[0]:
                _inc_bounded(funnel, 'maker_outlier_alt_leg_rescued')
            if len(active_pool) == 2:
                primary, alt = active_pool
                net_gap = dec(quote['target_net_bps']) - dec(alt[0]['target_net_bps'])
                if net_gap <= tolerance:
                    preferred = max(active_pool, key=lambda pair: _maker_leg_preference_key(
                        *pair, instruments, books, turnovers))
                    if preferred is alt:
                        _inc_bounded(funnel, f'leg_pref_{pref_mode}_flipped')
                        if pref_mode == 'live':
                            quote, evidence = alt
            limits.books(books, self.clock())
            for flag, metric in (('dynamic_hedge_widened', 'dynamic_hedge_live_widened'),
                                 ('dynamic_hedge_shadow_price', 'dynamic_hedge_shadow_widened'),
                                 ('inside_tick_applied', 'inside_tick_live_applied'),
                                 ('inside_tick_shadow_eligible', 'inside_tick_shadow_eligible')):
                if quote.get(flag):
                    _inc_bounded(funnel, metric)
            quote.update(taker_fees=fees)
            if used_favorable and f_maker_dec.grant is not None:
                quote['optw3_funding_grant'] = deepcopy(f_maker_dec.grant)
            if fx_band is not None and instruments[0].spec.quote != instruments[1].spec.quote:
                quote['fx_band'] = deepcopy(fx_band)
            return books, quote, evidence, True

    def bump_w7_generation(self) -> int:
        self._w7_gate_gen += 1
        return self._w7_gate_gen

    def publish_open_gate(self) -> OpenGateSnapshot:
        """Only the coordinator evaluates the SQLite-backed gate."""
        try:
            allowed = bool(self.can_open())
        except Exception:
            allowed = False
            _inc_bounded(self._w7_diag, 'gate_error')
        return OpenGateSnapshot(allowed=allowed, gen=self._w7_gate_gen, ts=self.clock())

    def w7_diag_snapshot(self) -> dict:
        return dict(self._w7_diag)

    @staticmethod
    def fast_path_stats() -> dict:
        return fast_path_stats_snapshot()

    def _record_shadow_replay_diag(self, category: str, base: str, detail: dict | None = None):
        """主线③ 有界只读影子诊断（CROSSEX_SHADOW_REPLAY_DIAG='1' 时记录纯内存样本，绝不影响 live 判决）。"""
        if not shadow_replay_diag_enabled():
            return
        try:
            lock = getattr(self, '_shadow_replay_lock', None)
            if lock is None:
                lock = self._shadow_replay_lock = threading.Lock()
            with lock:
                counts = getattr(self, '_shadow_replay_counts', None)
                if counts is None:
                    counts = self._shadow_replay_counts = {}
                ring = getattr(self, '_shadow_replay_samples', None)
                if ring is None:
                    ring = self._shadow_replay_samples = deque(maxlen=512)
                if category in counts:
                    counts[category] += 1
                elif len(counts) < 64:
                    counts[category] = 1
                else:
                    counts['other'] = counts.get('other', 0) + 1
                entry = {'at': round(float(self.clock()), 3), 'category': str(category), 'base': str(base)}
                if isinstance(detail, dict):
                    entry['detail'] = {k: detail[k] for k in list(detail)[:8]}
                ring.append(entry)
        except Exception:
            pass

    def shadow_replay_diag_snapshot(self) -> dict:
        """只读返回主线③ 影子诊断计数与近期有界样本。"""
        lock = getattr(self, '_shadow_replay_lock', None)
        if lock is None:
            return {'enabled': shadow_replay_diag_enabled(), 'counts': {}, 'samples': []}
        with lock:
            counts = dict(getattr(self, '_shadow_replay_counts', {}) or {})
            samples = list(getattr(self, '_shadow_replay_samples', ()) or ())
        return {'enabled': shadow_replay_diag_enabled(), 'counts': counts, 'samples': samples}

    def bitget_batch_shadow_summary(self) -> dict | None:
        """只读返回 S10 Bitget 批量 OI 24h shadow 比对汇总（供运维验收 passed_24h）；未挂 prewarmer 时返回 None。"""
        pw = getattr(self, 'prewarmer', None)
        fn = getattr(pw, 'bitget_batch_shadow_summary', None) if pw is not None else None
        if callable(fn):
            try:
                return fn()
            except Exception:
                return None
        return None

    def cvr_observability_snapshot(self) -> dict:
        """聚合只读运维观测快照：快路径命中率 + 主线③影子诊断 + S10 Bitget shadow 24h 汇总。"""
        return {
            'fast_path_stats': self.fast_path_stats(),
            'shadow_replay_diag': self.shadow_replay_diag_snapshot(),
            'bitget_batch_oi_shadow': self.bitget_batch_shadow_summary(),
        }

    def _w7_adopt_eligible(self, pair):
        if (not pair or not isinstance(pair.get('leg_routes'), dict)
                or pair.get('state') in ('CLOSED', 'SKIPPED', 'FAILED', 'SHADOW')):
            return False
        if pair.get('state') == 'OPEN':
            return not any(o.get('reduce_only') and o['state'] in NONTERMINAL
                           for o in self.store.iter_orders(pair_id=pair['id']))
        if pair.get('maker_phase') in ('RESTING', 'HEDGE_PENDING'):
            try:
                attempts = int(pair.get('hedge_attempts') or 0)
            except (TypeError, ValueError, OverflowError):
                return False
            return (attempts == 0
                    and not pair.get('pending_hedge_cid') and not pair.get('hedge_track_frozen')
                    and 'hedge_retry_watermark' not in pair and 'rest_hedge_retry_anchor' not in pair)
        return False

    def recover_wave7_routes_on_startup(self) -> int:
        repaired = 0
        with getattr(self.store, 'lock', nullcontext()):
            for pair in self.store.pairs(active=True):
                if not self._w7_adopt_eligible(pair) or 'ws' not in pair['leg_routes'].values():
                    continue
                if (self.ws_session and pair.get('ws_session') == self.ws_session
                        and ('hedge_ws_epoch' not in pair and 'hedge_ws_session' not in pair
                             or pair.get('hedge_ws_session') == self.ws_session)):
                    continue
                for key, route in pair['leg_routes'].items():
                    if route == 'ws':
                        pair['leg_routes'][key] = 'rest'
                # Bound epochs take precedence over leg_routes in _leg_route.
                for name in ('ws_epochs', 'hedge_ws_epoch', 'hedge_ws_session', 'lease_generation'):
                    pair.pop(name, None)
                self.store.pair(pair)
                repaired += 1
        return repaired

    def adopt_emergency_lease(self, pair_id, lease, *, mode='live', w7_gen=None) -> dict:
        """Coordinator only. WS reads bracket the store CAS, never nest the two locks."""
        if w7_gen is None:
            w7_gen = self._w7_gate_gen
        if not self._w7_adopt_allowed(mode, w7_gen):
            return dict(status='mode_off', adopted=())
        pair = self.store.get_pair(pair_id)
        if not self._w7_adopt_eligible(pair):
            return dict(status='noop', adopted=())
        insts = [Instrument.load(raw) for raw in pair['instruments']]
        adopt_insts = [i for i in insts if i.market.key in lease.ready_keys
                       and pair['leg_routes'].get(i.market.key) == 'rest']
        if not adopt_insts:
            return dict(status='noop', adopted=())
        keys = tuple(i.market.key for i in adopt_insts)
        cid, seen = pair.get('maker_cid'), pair.get('M_seen')
        qty = (pair.get('maker_reservation') or {}).get('quantity')
        session, version = self.ws_session, self.phase3_version
        ws = self.ws_books
        if ws is None:
            return dict(status='not_ready', adopted=())
        values = (pair.get('config_at_open') or {}).get('values')
        limits = self.opening_limits if values is None else self.opening_limits.restricted(values)
        now = self.clock()
        options = dict(max_age=float(limits.book_age_seconds), max_skew_ms=float(limits.book_skew_ms))
        if len(keys) == 1:
            token = ws.lease_ready(adopt_insts[0], now, **options)
        else:
            books, token = ws.read_books(adopt_insts, now, **options)
            if books is None:
                return dict(status='not_ready', adopted=())
        if (not isinstance(token, BookToken) or any(len(ep) != 3 for ep in token.epochs)
                or tuple(ep[0] for ep in token.epochs) != keys
                or not all(ws.has_active_lease(k, generation=lease.generation) for k in keys)):
            return dict(status='not_ready', adopted=())
        if mode == 'shadow':
            self._w7_diag['adopt_shadow_eligible'] += 1
            return dict(status='shadow_eligible', adopted=keys)
        if mode != 'live':
            return dict(status='mode_off', adopted=())

        epochs = {ep[0]: ep for ep in token.epochs}
        with self.store.lock:
            cur = self.store.get_pair(pair_id)
            if (not self._w7_adopt_allowed(mode, w7_gen)
                    or not self._w7_adopt_eligible(cur) or cur.get('maker_cid') != cid or cur.get('M_seen') != seen
                    or (cur.get('maker_reservation') or {}).get('quantity') != qty
                    or self.ws_session != session or self.phase3_version != version or self.ws_books is not ws
                    or any(cur['leg_routes'].get(k) != 'rest' for k in keys)):
                return dict(status='cas_conflict', adopted=())
            hedge_key = self._hedge_key(cur)
            updates = dict(leg_routes={**cur['leg_routes'], **dict.fromkeys(keys, 'ws')},
                           lease_generation=lease.generation, ws_session=session, phase3_version=version)
            if hedge_key in epochs:
                updates.update(hedge_ws_epoch=list(epochs[hedge_key]), hedge_ws_session=session)
            previous = {k: cur[k] for k in updates if k in cur}
            if lease.is_expired(self.clock(), time.monotonic()):
                return dict(status='skipped', reason='lease_expired')
            prev = (previous, updates)
            cur.update(updates)
            self.store.pair(cur)

        invalid = self.ws_books is not ws or self.ws_session != session
        try:
            self._ws_snapshot(adopt_insts, limits, [epochs[k] for k in keys])
        except AdmissionError as error:
            invalid |= error.reason in ('book_epoch', 'inactive_book', 'unknown_market')
        now = self.clock()
        for inst in adopt_insts:
            key = inst.market.key
            status = ws.hedge_stale_status(inst, now, options['max_age'], expected_epoch=epochs[key])[0]
            invalid |= (status in ('book_epoch', 'inactive_book', 'unknown_market')
                        or not ws.has_active_lease(key, generation=lease.generation))
        if invalid or self.ws_books is not ws or self.ws_session != session:
            if not self.revert_emergency_lease(pair_id, lease, prev=prev):
                return dict(status='cas_conflict', adopted=())
            self._w7_diag['adopt_rolled_back_epoch'] += 1
            return dict(status='rolled_back_epoch', adopted=())
        return dict(status='adopted', adopted=keys, prev=prev)

    def emergency_lease_bound(self, pair_id, lease, adopted):
        # Do not install a bus watch until the coordinator has committed the binding.
        self._w7_diag['adopt_live_ok'] += 1
        cur = self.store.get_pair(pair_id)
        if (not cur or cur.get('lease_generation') != lease.generation
                or cur.get('maker_phase') != 'RESTING' or cur.get('state') != 'OPENING'):
            return
        hedge_key = self._hedge_key(cur)
        if hedge_key in adopted and self.ws_books is not None and self.ws_books.bus.has_market(hedge_key):
            self._register_resting(cur, initial=False)

    def revert_emergency_lease(self, pair_id, lease, *, prev=None) -> bool:
        if prev is None:
            return False
        previous, updates = prev
        with self.store.lock:
            latest = self.store.get_pair(pair_id)
            if (not latest or latest.get('state') in ('CLOSED', 'SKIPPED', 'FAILED', 'SHADOW')
                    or latest.get('lease_generation') != lease.generation
                    or any(latest.get(k) != v for k, v in updates.items())):
                return False
            for k in updates:
                latest.pop(k, None)
            latest.update(previous)
            self.store.pair(latest)
        return True

    def set_w7_runtime(self, *, sentinel_mode, adopt_mode, runtime_sig=None):
        self._w7_live_mode = sentinel_mode
        self._w7_adopt_mode = adopt_mode
        self._w7_runtime_sig = runtime_sig

    def set_w7_runtime_checker(self, checker):
        self._w7_runtime_checker = checker

    def _w7_modes(self):
        if self._w7_runtime_checker is not None:
            try:
                return self._w7_runtime_checker()
            except Exception:
                return 'off', 'off', None
        return ('live' if self._w7_live_mode is None else self._w7_live_mode,
                'live' if self._w7_adopt_mode is None else self._w7_adopt_mode, self._w7_gate_gen)

    def _w7_live_allowed(self, w7_mode, w7_gen):
        sentinel, _, gen = self._w7_modes()
        return (w7_mode == sentinel == 'live' and self.phase3_mode == 3
                and w7_gen == gen == self._w7_gate_gen and self._runtime_current())

    def _w7_adopt_allowed(self, mode, w7_gen):
        _, adopt, gen = self._w7_modes()
        return ((mode == 'shadow' or mode == adopt == 'live') and self.phase3_mode >= 2
                and w7_gen == gen == self._w7_gate_gen and self._runtime_current())

    @staticmethod
    def _w7_funding_fresh(row, now, ttl=60):
        try:
            return (isinstance(row, dict) and row.get('history_ok') is True and all(
                not isinstance(row[k], bool) and 0 <= dec(now) - dec(row[k]) < ttl
                for k in ('captured_at', 'history_captured_at')))
        except (KeyError, TypeError, ValueError, ArithmeticError):
            return False

    def _w7_funding_cache_stamp(self, keys):
        def _row_stamp(obj):
            if isinstance(obj, dict):
                return tuple(sorted((k, str(v)) for k, v in obj.items()))
            if isinstance(obj, (tuple, list)):
                return len(obj), tuple(_row_stamp(v) for v in obj)
            return None if obj is None else str(obj)

        def sample(owner, versions, names):
            counters = getattr(owner, versions, None)
            caches = [getattr(owner, name, None) for name in names]
            return tuple((counters.get(key, 0) if counters is not None else None,
                          *(_row_stamp(cache.get(key)) if isinstance(cache, dict) else None
                            for cache in caches)) for key in keys)

        warmer = self.prewarmer
        lock = getattr(warmer, 'lock', None)
        with lock if hasattr(lock, '__enter__') else nullcontext():
            hot = (getattr(warmer, '_version_epoch', 0),
                   sample(warmer, 'funding_versions', ('current', 'history', '_current', '_funding')))
        lock = getattr(self.market, '_funding_lock', None)
        with lock if hasattr(lock, '__enter__') else nullcontext():
            cold = sample(self.market, '_funding_versions', ('_current_rates', '_settlements'))
        return hot, cold

    def _w7_funding(self, instruments, now=None):
        now = self.clock() if now is None else now
        instruments = tuple(instruments)
        keys = tuple(i.market.key for i in instruments)
        for _ in range(2):
            before = self._w7_funding_cache_stamp(keys)
            try:
                rows = self._w7_funding_rows(instruments, now)
            except AdmissionError:
                if before == self._w7_funding_cache_stamp(keys):
                    raise
                continue
            after = self._w7_funding_cache_stamp(keys)
            if before == after:
                return rows
        raise AdmissionError('funding_unavailable')

    def _w7_funding_rows(self, instruments, now):
        rows = []
        warmer = self.prewarmer
        for inst in instruments:
            try:
                hot, = warmer.funding([inst], now)
            except Exception:
                hot = None
            try:
                cold, = self.market.phase3_funding([inst], now, cache_only=True)
            except Exception:
                cold = None
            # A current publication can exist without a usable history window.
            # Sample each cache under its own lock, never nest the two locks.
            key = inst.market.key
            snapshots = [hot, cold]
            for owner, names, lock_name in (
                    (warmer, ('current', '_current', '_funding'), 'lock'),
                    (self.market, ('_current_rates',), '_funding_lock')):
                for name in names:
                    cache = getattr(owner, name, None)
                    if isinstance(cache, dict):
                        lock = getattr(owner, lock_name, None)
                        with lock if hasattr(lock, '__enter__') else nullcontext():
                            snapshots.append(cache.get(key))
            try:
                valid = [row for row in (hot, cold) if self._w7_funding_fresh(row, now)]
                selected = max(valid, key=lambda row: dec(row['captured_at']), default=None)
                if selected is None or any(dec(row['captured_at']) > dec(selected['captured_at'])
                                           for row in snapshots if row is not None):
                    raise AdmissionError('funding_unavailable')
            except (TypeError, KeyError, ValueError, ArithmeticError):
                raise AdmissionError('funding_unavailable') from None
            rows.append(dict(selected))
        return rows

    @staticmethod
    def _w7_funding_equivalent(fresh_rows, expected_rows):
        fields = ('rate', 'interval', 'next', 'max_abs_24h', 'captured_at', 'history_captured_at')
        try:
            return (len(fresh_rows) == len(expected_rows) == 2
                    and all(bool(fresh['history_ok']) == bool(expected['history_ok'])
                            and all(dec(fresh[k]) == dec(expected[k]) for k in fields)
                            for fresh, expected in zip(fresh_rows, expected_rows)))
        except (KeyError, TypeError, ValueError, ArithmeticError):
            return False

    def _require_w7_release_funding(self, rows, now):
        if not rows or len(rows) != 2 or not all(self._w7_funding_fresh(row, now) for row in rows):
            raise AdmissionError('funding_unavailable')
        if any(dec(row['next']) - dec(now) < open_buffer_seconds(row) for row in rows):
            raise AdmissionError('funding_unknown_or_near')

    def _w7_peer_current(self, bundle, ex, now, max_age):
        try:
            meta = bundle.peer_tokens[ex]
            inst = meta['inst']
            stamp = meta['received_mono']
            return (type(stamp) in (int, float) and stamp > 0 and 0 <= time.monotonic() - stamp <= max_age
                    and self.ws_session is not None and meta['session'] == self.ws_session
                    and inst == bundle.peer_instruments.get(ex)
                    and meta['received_mono'] == bundle.peer_monos[ex]
                    and inst.market.exchange == ex and self.ws_markets.get(inst.market.key) == inst
                    and meta['received_at'] == bundle.peer_books[ex].received_at
                    and meta['epoch'] is not None and self.ws_books.hedge_stale_status(
                        inst, now, max_age, expected_epoch=meta['epoch'],
                        **_supported_options(self.ws_books.hedge_stale_status, require_mono=True))[0] == 'fresh')
        except (KeyError, IndexError, AttributeError, TypeError, ValueError):
            return False

    @staticmethod
    def _classify_w7_book_stale(bundle):
        """P0 纯观测：将 Wave 7 book_stale 归因拆分为 fastio_rate_limited / prepare_cold_incomplete / prepare_book_failed / book_aged。"""
        if bundle is None:
            return 'prepare_book_failed'
        if getattr(bundle, 'rate_limited', False):
            return 'fastio_rate_limited'
        errs = getattr(bundle, 'errors', None)
        if isinstance(errs, Mapping) and any(v in ('fastio_rate_limited', 'rate_limited') for v in errs.values()):
            return 'fastio_rate_limited'
        if not getattr(bundle, 'cold_ok', True):
            return 'prepare_cold_incomplete'
        books = getattr(bundle, 'books', ())
        if len(books) != 2 or any(b is None for b in books):
            return 'prepare_book_failed'
        return 'book_aged'

    def _w7_check_bundle(self, bundle, instruments, limits):
        if bundle is None:
            raise AdmissionError('book_stale', subreason='prepare_book_failed')
        if (bundle.leg_instruments != tuple(instruments)
                or bundle.mapping_at is not None and bundle.mapping_at != self.store.meta_at('mapping')):
            raise AdmissionError('mapping_changed')
        rev = getattr(bundle, 'mapping_rev', None)
        if rev is not None:
            with self.store.lock:
                if (stage1_perf_fast_path_enabled() and isinstance(self.store, Store)
                        and method_unhooked(self.store, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION)
                        and method_unhooked(self.store, '_read_meta_revision', _ORIG_STORE_READ_META_REVISION)
                        and method_unhooked(self.store, 'meta', _ORIG_STORE_META)):
                    current_rev = self.store.meta_revision_only('mapping')
                else:
                    current_rev, _ = self.store.meta_with_revision('mapping')
                if current_rev is None and isinstance(self.store, Store):
                    # meta_with_revision / meta_revision_only bypasses the cache inside a claim transaction.
                    row = self.store.db.execute(
                        "SELECT coalesce((SELECT rev FROM main.meta_revision WHERE key='mapping'), 0),"
                        " (SELECT 1 FROM main.meta WHERE key='mapping')").fetchone()
                    current_rev = (row[0], row[1] is not None) if row else (0, False)
                if rev != current_rev:
                    raise AdmissionError('mapping_changed')
        now, mono = self.clock(), time.monotonic()
        age = min(float(limits.book_age_seconds), 1.)
        self._w7_check_book_times(bundle, age, now, mono)
        if bundle.peer_books:
            unique = self._optw3_unique_peers_for_base(
                instruments[0].base, bundle.peer_books, self._optw3_confirmed_map(), self.market.mapping)
            for ex in bundle.peer_books:
                if not unique or ex not in unique or unique[ex][0] != bundle.peer_instruments.get(ex):
                    raise AdmissionError('mapping_changed')
                if bundle.peer_sources.get(ex) == 'ws' and not self._w7_peer_current(bundle, ex, now, age):
                    raise AdmissionError('book_stale')

    def _w7_check_book_times(self, bundle, age, now, mono):
        def fresh(stamp):
            return (type(stamp) in (float, int) and math.isfinite(stamp) and stamp > 0
                    and 0 <= mono - stamp <= age)
        if (len(bundle.books) != 2 or len(bundle.recv_mono or ()) != 2 or len(bundle.recv_wall or ()) != 2
                or not all(fresh(t) for t in bundle.recv_mono)
                or any(b is None or b.received_at != wall or self._optw3_book_exch_ts(b, now, age) is None
                       for b, wall in zip(bundle.books, bundle.recv_wall))):
            raise AdmissionError('book_stale', subreason=self._classify_w7_book_stale(bundle))
        for ex, book in bundle.peer_books.items():
            if not fresh(bundle.peer_monos.get(ex)) or self._optw3_book_exch_ts(book, now, age) is None:
                raise AdmissionError('book_stale')

    def _w7_release_guard(self, pair, instruments, values, limits, final_now, *, posting=False, hedge=False):
        fresh_funding = self._w7_funding(instruments, final_now)
        grant = pair.get('optw3_funding_grant')
        self._require_w7_release_funding(fresh_funding, final_now)
        self._check_funding(limits, fresh_funding, values=values, now=final_now, instruments=instruments,
                            grant=grant if hedge else None,
                            allow_favorable=hedge or grant is not None)
        for row in fresh_funding:
            check_funding_blacklist_row(row)
        final_now = self.clock()
        self._w7_release_guard_memory(pair, fresh_funding, values, final_now, posting=posting)
        return fresh_funding, final_now

    def _w7_release_guard_memory(self, pair, fresh_funding, values, final_now, *, posting=False):
        grant = pair.get('optw3_funding_grant')
        self._require_w7_release_funding(fresh_funding, final_now)
        if grant is not None and not favorable_settlement_horizon_ok(
                fresh_funding, final_now, values.get('funding_stress_seconds')):
            raise AdmissionError('open_gate_changed')
        if posting and (pair.get('expires_at') is None or not final_now < pair['expires_at']):
            raise AdmissionError('open_gate_changed')

    def _w7_final_gate(self, context, books, values, *, bundle=None, funding=None, posting=False):
        prepared = self._w7_final_gate_prepare(context, books, values, bundle=bundle,
                                               funding=funding, posting=posting)
        self._w7_final_gate_memory(context, books, values, *prepared, self.clock(),
                                   posting=posting, funding=funding)

    def _w7_final_gate_prepare(self, context, books, values, *, bundle=None, funding=None, posting=False):
        if not self._w7_live_allowed(context.get('w7_mode'), context.get('w7_gen')):
            raise AdmissionError('open_gate_changed')
        if bundle is None:
            bundle = self._w7_peer_options(context)['sentinel_bundle']
        if funding is None:
            funding = context.get('funding')
        limits = self._w7_limits(self.opening_limits.restricted(values))
        raw = [self.market.mapping.get(i.market.key) for i in bundle.leg_instruments]
        if len(raw) != 2 or None in raw:
            raise AdmissionError('mapping_changed')
        current = self.universe.resolve(raw)
        if 'instruments' in context and [i.dump() for i in current] != context['instruments']:
            raise AdmissionError('mapping_changed')
        self._w7_check_bundle(bundle, current, limits)
        # _w7_live_allowed calls _runtime_current, which reads SQLite. Capture
        # the mode/version it validates before the final funding read.
        limits._w7_runtime = (self.phase3_mode, self.phase3_version)
        if not self._w7_live_allowed(context.get('w7_mode'), context.get('w7_gen')):
            raise AdmissionError('open_gate_changed')
        fresh, _ = self._w7_release_guard(context, current, values, limits, self.clock(), posting=posting)
        if funding is not None and not self._w7_funding_equivalent(fresh, funding):
            raise AdmissionError('funding_unavailable')
        return bundle, limits, fresh

    def _w7_final_gate_memory(self, context, books, values, bundle, limits, fresh_funding, final_now,
                              *, posting=False, funding=None):
        if (context.get('w7_gen') != self._w7_gate_gen or self.phase3_mode != 3
                or limits._w7_runtime != (self.phase3_mode, self.phase3_version)):
            raise AdmissionError('open_gate_changed')
        self._w7_release_guard_memory(context, fresh_funding, values, final_now, posting=posting)
        if funding is None:
            funding = context.get('funding')
        if funding is not None:
            if not self._w7_funding_equivalent(fresh_funding, funding):
                raise AdmissionError('funding_unavailable')
            self._require_w7_release_funding(funding, final_now)
        base_age = min(float(limits.book_age_seconds), 1.)
        trim_w7 = send_latency_trim_enabled()
        max_age = _w7_max_book_age_s(base_age) if trim_w7 else base_age
        mono_now = time.monotonic()
        self._w7_check_book_times(bundle, max_age, final_now, mono_now)
        if trim_w7:
            age_s = max(
                (mono_now - t for t in (bundle.recv_mono or ())
                 if type(t) in (int, float) and math.isfinite(t) and t > 0),
                default=0.0,
            )
            age_ms = max(0, int(round(age_s * 1000.0)))
            self._last_w7_book_age_ms = age_ms
            active_timing = getattr(getattr(self, 'executor', None), '_active_pair_timing', None)
            if isinstance(active_timing, dict):
                active_timing['w7_book_age_ms'] = age_ms
        limits.books(books, final_now, send=True)

    def _check_w7_shadow_risk_readonly(self, values):
        with self.store.lock:
            if (self.risk != 'RUN' or self.stops.reasons or self.store.meta('state') in ('HALTING', 'HALTED')
                    or self.store.meta('account_snapshot_error')):
                raise AdmissionError('open_gate_changed')
            snapshot = self.account_cache.read()
            now = self.clock()
            if not 0 <= dec(now) - dec(snapshot['captured_at']) <= 10:
                raise AdmissionError('account_snapshot_stale')
            drop = min(self.limits.drop, dec(values['max_equity_drop_usd']))
            if self.limits.program_scope:
                loss = require_program_proof(self.store, snapshot, now, readonly=True)
                daily, total = dec(loss['program_daily']), dec(loss['program_total'])
                breached = total <= -drop
            else:
                loss = self.store.meta('account_loss_current', {})
                daily, total = dec(loss.get('daily', 0)), dec(loss.get('total', 0))
                baseline = self.store.meta('account_equity_baseline')
                breached = any(dec(baseline[v]) - dec(q) >= drop
                               for v, q in self.limits.equities(snapshot).items())
            if breached or daily <= -dec(values['daily_loss_stop_usd']) or total <= -dec(values['total_loss_stop_usd']):
                raise AdmissionError('runtime_loss_limit')
            return snapshot

    def _w7_peer_options(self, pair):
        if pair.get('w7_source') != 'sentinel':
            return {}
        bundle = self._w7_opening_bundles.get(pair['trigger_id'])
        if bundle is None:
            raise AdmissionError('open_gate_changed')
        return dict(sentinel_bundle=bundle)

    def _w7_check_capacity(self, base, values):
        active = self.store.pairs(active=True)
        if len(active) >= min(3, values['max_open_pairs']) or any(p['base'] == base for p in active):
            raise AdmissionError('position_limit')

    def _w7_review(self, instruments, config, bundle, fast_io):
        if bundle is None or not getattr(bundle, 'cold_ok', True):
            raise AdmissionError('book_stale', subreason=self._classify_w7_book_stale(bundle))
        values = config['values']
        limits = self._w7_limits(self.opening_limits.restricted(values))
        base = instruments[0].base
        self._require_current_mapping(self.clock())
        if self.ws_covered(instruments):
            raise AdmissionError('ws_covered')
        self._check_instrument_cooldowns(instruments)
        self._w7_check_capacity(base, values)
        self._check_w7_shadow_risk_readonly(values)
        baseline = self._require_pair_baseline(base, instruments, persist_unchanged=False,
                                               read_only=True)
        limits.flat(baseline)
        fees = self.fees_for(instruments)
        turnovers = self.check_cached_volumes(instruments, values)
        funding = self._w7_funding(instruments)
        now = self.clock()
        self._check_funding(limits, funding, values=values, now=now, instruments=instruments, record_diag=False)
        for row in funding:
            if (not self._w7_funding_fresh(row, now)
                    or dec(row['next']) - dec(now) < open_buffer_seconds(row)):
                raise AdmissionError('funding_unknown_or_near')
            check_funding_blacklist_row(row)
        review = self._review_entry(instruments, fees, funding, turnovers, baseline, config,
                                    sentinel_bundle=bundle, fast_io=fast_io)
        return (*review, funding, turnovers)

    def ingest_sentinel(self, hint, bundle, *, w7_mode='shadow', w7_gen=None, fast_io=None,
                        post_leverage=False, expected_stop_epoch=None) -> dict:
        with self._coordinator_lock:
            return self._review_sentinel_locked(hint, bundle, w7_mode, w7_gen, fast_io,
                                                post_leverage, expected_stop_epoch)

    def _review_sentinel_locked(self, hint, bundle, w7_mode, w7_gen, fast_io, post_leverage, expected_stop_epoch):
        subreason = None
        try:
            if w7_mode not in ('shadow', 'live') or (w7_gen is not None and w7_gen != self._w7_gate_gen):
                raise AdmissionError('w7_mode_or_gen_invalid')
            # Pin an omitted generation as well, so a mid-review switch invalidates this call.
            gen = self._w7_gate_gen if w7_gen is None else w7_gen
            return self._ingest_sentinel(hint, bundle, w7_mode, gen, fast_io,
                                         post_leverage, expected_stop_epoch)
        except AdmissionError as error:
            reason = error.reason
            subreason = getattr(error, 'subreason', None)
        except ValueError as error:
            reason = self._sanitize_reject_reason(error)
        except Exception:
            reason = 'review_failed_closed'
        _inc_bounded(self._w7_diag, f'reject:{reason}')
        if reason == 'book_stale':
            sub = subreason or self._classify_w7_book_stale(bundle)
            _inc_bounded(self._w7_diag, f'reject:book_stale:{sub}')
        return dict(status='rejected', reason=reason, pair_id=None)

    def _ingest_sentinel(self, hint, bundle, mode, gen, fast_io, post_leverage, expected_stop_epoch):
        initial_stop_epoch = self._stop_epoch
        live_eligible = self._w7_live_allowed(mode, gen)
        if gen != self._w7_gate_gen:
            raise AdmissionError('w7_mode_or_gen_invalid')
        if post_leverage and (not live_eligible or expected_stop_epoch != initial_stop_epoch):
            raise AdmissionError('open_gate_changed')
        keys = (hint.buy_key, hint.sell_key)
        mapping = self.market.mapping
        if any(k not in mapping for k in keys):
            raise AdmissionError('market_unmapped')
        raw = [mapping[k] for k in keys]
        venues = {i.market.exchange for i in raw}
        if len(venues) != 2 or not venues <= {'binance', 'bybit', 'okx', 'gate', 'bitget'}:
            raise AdmissionError('unsupported_exchange')
        check_open_excluded_exchanges(raw)
        config = self.settings.read()
        if config.get('fallback'):
            raise ValueError('config_unreadable')
        values = config['values']
        instruments = self.universe.resolve(raw)
        self._w7_check_bundle(bundle, instruments, self.opening_limits.restricted(values))
        for key, original, inst in zip(keys, raw, instruments):
            if inst.market.key != key or inst.market.market_type != 'future':
                raise AdmissionError('market_unmapped')
            validate_resolved_market(original.market, inst, store=self.store)
            self._check_external_instrument(inst)
        check_open_excluded_exchanges(instruments)
        check_dex_open_switches(instruments, values, maker_open=False)
        base = instruments[0].base
        if hint.base != base or instruments[1].base != base:
            raise ValueError('trigger_base_mismatch')
        if self.bases and base not in self.bases:
            raise ValueError('base_not_whitelisted')
        started = self.clock()
        pending_leverage = None
        check = self.accounts.check_instruments
        opts = _supported_options(check, use_cached_settings=True, cache_only=True)
        if post_leverage:
            opts['allow_snapshot_cache'] = False
        try:
            check(instruments, **opts)
        except LeverageMismatch as mismatch:
            if post_leverage:
                raise AdmissionError('open_gate_changed') from None
            pending_leverage = mismatch

        books, fill, evidence, maker_entry, funding, turnovers = self._w7_review(
            instruments, config, bundle, fast_io)
        if not live_eligible or not self._w7_live_allowed(mode, gen):
            _inc_bounded(self._w7_diag, 'shadow_qualified_maker' if maker_entry else 'shadow_qualified_taker')
            return dict(status='shadow_qualified', reason=None, pair_id=None,
                        maker_entry=maker_entry, instruments=instruments)

        context = dict(source='sentinel', w7_source='sentinel', w7_gen=gen, w7_mode=mode,
                       leg_routes={i.market.key: 'rest' for i in instruments})
        if fill.get('optw3_funding_grant') is not None:
            context['optw3_funding_grant'] = fill['optw3_funding_grant']
        if pending_leverage is not None and (self.live or self.executor.live):
            def leverage_can_open():
                try:
                    if not self._w7_live_allowed(mode, gen):
                        return False
                    snapshot = self._check_w7_shadow_risk_readonly(values)
                    with self.executor.lock, self.store.lock:
                        if (isinstance(snapshot, dict) and snapshot.get('snapshot_version') is not None
                                and self.store.meta('account_snapshot_version') != snapshot['snapshot_version']):
                            return False
                        if self.limits.program_scope:
                            require_program_proof(self.store, snapshot, self.clock(), readonly=True)
                        self._check_open_config(config)
                        for inst in instruments:
                            self._check_external_instrument(inst)
                        self._w7_check_capacity(base, values)
                        block = self._open_gate_block_reason(
                            lambda: self._w7_live_allowed(mode, gen), started, initial_stop_epoch=initial_stop_epoch)
                        if block is not None:
                            return False
                        prepared = self._w7_final_gate_prepare(context, books, values, bundle=bundle, funding=funding)
                        final_now = self.clock()
                        if (not isinstance(snapshot, dict) or 'captured_at' not in snapshot
                                or not 0 <= dec(final_now) - dec(snapshot['captured_at']) <= 10):
                            return False
                        quotes = {inst.spec.quote for inst in instruments}
                        if quotes - NATIVE_USD:
                            self._trading_fx_band(instruments, final_now, snapshot=snapshot)
                        fx = snapshot.get('external_fx', {})
                        for coin in fx.keys() - quotes:
                            usd_value(dec(1), coin, fx, final_now, upper=True)
                        self._w7_final_gate_memory(context, books, values, *prepared, final_now, funding=funding)
                        return True
                except Exception:
                    return False

            if not self.can_open() or not self._w7_live_allowed(mode, gen):
                raise AdmissionError('open_gate_changed')
            self.accounts.ensure_opening_leverage(pending_leverage.contracts, self.store, leverage_can_open,
                                                  instruments=instruments)
            if not self._w7_live_allowed(mode, gen) or not self.can_open():
                raise AdmissionError('open_gate_changed')
            if self._stop_epoch != initial_stop_epoch:
                raise AdmissionError('open_gate_changed')
            return dict(status='needs_reprepare', reason='post_leverage_reprepare', pair_id=None,
                        instruments=instruments, hint=hint, w7_gen=gen, stop_epoch=initial_stop_epoch)

        if not self.can_open() or self._stop_epoch != initial_stop_epoch or self.ws_covered(instruments):
            raise AdmissionError('open_gate_changed')
        self._w7_final_gate(context, books, values, bundle=bundle, funding=funding)
        identity = 'sentinel-' + uuid.uuid4().hex
        # The synchronous send/release gates revalidate peers without persisting their depth.
        self._w7_opening_bundles[identity] = bundle
        try:
            args = identity, base, instruments, books, fill, funding, turnovers, evidence, config
            if maker_entry:
                pair = self._open_maker_pair(*args, context=context, claim_ws=(identity, context))
            else:
                with ExitStack() as stack:
                    stack.enter_context(self._opening_inflight())
                    pair = self._new_taker_pair(*args, context)
                    pair = self._execute_taker_open(pair, context, stack, claim=True)
        finally:
            self._w7_opening_bundles.pop(identity, None)
        if pair and pair.get('state') == 'SHADOW':
            return dict(status='shadow_opened', reason=None, pair_id=pair['id'],
                        maker_entry=maker_entry, instruments=instruments)
        if (pair is None or pair.get('state') in ('CLOSED', 'SKIPPED', 'FAILED')
                or pair.get('w7_double_rejected')):
            rejected = pair or {}
            reason = (rejected.get('release_rejection') or rejected.get('send_rejection')
                      or rejected.get('cancel_reason') or rejected.get('exit_reason')
                      or ('maker_rejected' if maker_entry else 'taker_rejected'))
            _inc_bounded(self._w7_diag, f'reject:{reason}')
            return dict(status='rejected', reason=reason, pair_id=rejected.get('id'))
        _inc_bounded(self._w7_diag, 'opened_maker' if maker_entry else 'opened_taker')
        return dict(status='opened', reason=None, pair_id=pair['id'], maker_entry=maker_entry, instruments=instruments)

    def _review_claimed(self, payload, claimed_at, *, item=None, candidate=None, screening=None, nonblocking_shadow=False):
        with ExitStack() as open_stack:
            return self._review_claimed_with_stack(
                payload, claimed_at, item=item, candidate=candidate, open_stack=open_stack, screening=screening,
                nonblocking_shadow=nonblocking_shadow)

    def _require_current_mapping(self, now):
        mapping_at = (self.store.meta_at('mapping') if hasattr(self.store, 'meta_at')
                      else self.store.meta('mapping')['at'])
        if isinstance(mapping_at, bool) or now - mapping_at > 21600:
            raise ValueError('reference_data_stale')

    def _review_claimed_with_stack(self, payload, claimed_at, *, item=None, candidate=None, open_stack, screening=None,
                                   nonblocking_shadow=False):
        nonblocking_shadow = nonblocking_shadow and candidate is None
        if candidate is not None:
            _inc_bounded(getattr(self, '_ws_funnel', None), 'reviewed')
        preflight = candidate is not None and os.environ.get('CROSSEX_OPTW_REJECT_PREFLIGHT') != '0'
        ws_legs = ()
        preflight_registered = False
        p3_indep_ok = False
        cacheable_indep_reject = None
        class_a_suppression = None
        s3_pre_v_gate = None
        s3_fee_v_gate = None
        post_token = post_route = None
        post_route_ok = False
        post_token_deferred = False
        baseline_key = None
        sample_times = []
        post_until = None

        def mark_class_a(reason_name, funding_rows=None, at_val=None):
            nonlocal class_a_suppression
            if not stage3_perf_fast_path_enabled() or candidate is None:
                return
            try:
                at_now = float(self.clock() if at_val is None else at_val)
                warmer_cur = self.prewarmer
                if reason_name == 'funding_blacklist':
                    ev_until = _funding_evidence_until(warmer_cur, instruments, funding_rows)
                    if ev_until is None or not dec(at_now) < ev_until:
                        return
                    if stage3c_perf_fast_path_enabled():
                        with risk_decimal_context(rounding=ROUND_CEILING):
                            cur_breach = False
                            for frow in (funding_rows or ()):
                                if isinstance(frow, dict) and frow.get('rate') is not None and not isinstance(frow.get('rate'), bool):
                                    if abs(dec(frow['rate'])) > dec('.005'):
                                        cur_breach = True
                                        break
                        if not cur_breach:
                            # P0-4：当前 |rate|<=0.005 时，必须并入 24h 历史尖峰精确滚出时刻 max(t_spike)+86400。
                            at_d = dec(at_now)
                            win_lo = at_d - dec(86400)
                            spike_ts = []
                            with warmer_cur.lock:
                                for inst in instruments:
                                    hist = warmer_cur.history.get(inst.market.key)
                                    if not hist or len(hist) < 3:
                                        return
                                    for ts_v, r_v in hist[2]:
                                        td, rd = dec(ts_v), dec(r_v)
                                        if win_lo <= td <= at_d and abs(rd) > dec('.005'):
                                            spike_ts.append(td)
                            if not spike_ts:
                                return
                            rollout_d = max(spike_ts) + dec(86400)
                            if rollout_d < ev_until:
                                ev_until = rollout_d
                            if not at_d < ev_until:
                                return
                    ev_f = float(ev_until)
                    if stage3c_perf_fast_path_enabled() and math.isfinite(ev_f) and dec(ev_f) > ev_until:
                        ev_f = math.nextafter(ev_f, -math.inf)
                    if not (math.isfinite(ev_f) and at_now < ev_f):
                        return
                    class_a_suppression = ('funding_blacklist', ev_f, at_now, None, None)
                elif reason_name == 'oi_missing':
                    if not _oi_missing_permanent(warmer_cur, instruments, at_now):
                        return
                    class_a_suppression = ('oi_missing', at_now + 30.0, at_now, None, None)
                elif reason_name == 'actual_fee_missing_or_stale':
                    if not _actual_fee_missing_permanent(self.accounts, instruments, at_now):
                        return
                    class_a_suppression = ('actual_fee_missing_or_stale', at_now + 30.0, at_now, None, None)
            except Exception:
                pass

        def review_entry(*args, **kwargs):
            if candidate is not None:
                _inc_bounded(getattr(self, '_ws_funnel', None), 'taker_evaluated')
            result = self._review_entry(*args, **kwargs)
            if candidate is not None:
                try:
                    _inc_bounded(getattr(self, '_ws_funnel', None), 'maker_qualified' if result[3] else 'taker_qualified')
                except Exception:
                    pass
            return result

        def mark_reject(reason, funding=None, at=None, *, oi_rows=None, subreason=None):
            nonlocal cacheable_indep_reject
            try:
                at = self.clock() if at is None else at
                until = None
                if reason == 'funding_unavailable' and not _funding_unavailable_permanent(pre_warmer, instruments, at):
                    return
                if reason == 'funding_diff':
                    f_env = optw3_mode('favorable_funding')
                    # live 模式下 24h 滚动峰值/结算窗临近拒绝可能随时滚出窗口，禁止长缓存。
                    if f_env == 'live' and subreason in ('favorable_meta_fail', 'favorable_6_to_8_near_settlement'):
                        return
                    stress_s = values.get('funding_stress_seconds') if isinstance(values, dict) else None
                    # 开关为 off 时直接走原判定，绝不触发额外 eligibility 查询。
                    f_mode = 'off' if f_env == 'off' else (None if self._optw3_cex_crypto_eligible(instruments) else 'off')
                    if not _funding_diff_real_breach(funding, opening_limits, now=at, stress_seconds=stress_s,
                                                     mode=f_mode):
                        return
                    until = _funding_evidence_until(pre_warmer, instruments, funding)
                    if until is None or not dec(at) < until:
                        return
                elif reason == 'funding_unknown_or_near':
                    flip_at = _funding_near_flip_at(funding, at)
                    if oi_rows is not None:
                        if (any(inst.market.exchange == 'lighter' for inst in instruments)
                                or not method_unhooked(pre_warmer, 'interests', _ORIG_PREWARMER_INTERESTS)):
                            return
                        # Prewarmer.interests returns raw payloads. Use the validated venue timestamp.
                        oi_rows = [_parse_instrument_oi(inst, oi_rows[n], None, at)
                                   if is_oi_routed(inst.market) else None
                                   for n, inst in enumerate(instruments)]
                    ev_until = _funding_evidence_until(pre_warmer, instruments, funding, oi_rows=oi_rows)
                    if flip_at is None or ev_until is None:
                        return
                    until = min(flip_at, ev_until)
                    if not dec(at) < until:
                        return
                cacheable_indep_reject = reason, until, dec(at)
                if stage3_perf_fast_path_enabled() and candidate is not None:
                    nonlocal class_a_suppression
                    at_f = float(at)
                    u_f = (at_f + 30.0) if until is None else float(until)
                    if math.isfinite(at_f) and math.isfinite(u_f) and at_f < u_f:
                        class_a_suppression = (reason, u_f, at_f, None, None)
            except Exception:
                # Sampling optional evidence must preserve the original rejection.
                pass
        if candidate is not None:
            stage, stage_start = 'pre_baseline', perf_counter()
            review_stages = getattr(self, '_ws_review_stages', None)

            def next_stage(name):
                nonlocal stage, stage_start
                end = perf_counter()
                if stage is not None and review_stages is not None:
                    review_stages[stage].append((end - stage_start) * 1000)
                stage, stage_start = name, end

            open_stack.callback(next_stage, None)
        identity = payload['id'] if candidate is None else 'ws-' + uuid.uuid4().hex
        observed = candidate is not None and self.phase3_mode == 1
        claimed = False
        context = dict(source='shadow' if candidate is None else 'ws')
        if nonblocking_shadow:
            context['nonblocking_shadow'] = True
        hot = False
        now = self.clock()
        watch_eligible = False
        post_write_review = False
        leverage_wrote = False
        with self.store.lock:
            self._observe_stop_file()
            initial_stop_epoch = self._stop_epoch
        try:
            # The initial WS gate and both ownership checks share one read pass.
            # Unwind it before settings diagnostics, risk certification or error audits.
            try:
                markets=([Market.from_payload(payload[k]) for k in ('buy_market_key','sell_market_key')]
                         if candidate is None else [self.ws_markets[k].market for k in (candidate.buy_key, candidate.sell_key)])
                key = tuple(m.key for m in markets)
                if item is None:
                    # A queued trigger remains admissible for 120s after opened_at.
                    self._watch_recent_until = {k: end for k, end in self._watch_recent_until.items()
                                                if end + 120 > now}
                    opened = timestamp(payload['opened_at']) if candidate is None else candidate.first_seen_at
                    if key in self._watch or opened < self._watch_recent_until.get(key, 0.0):
                        if candidate is not None:
                            self._ws_review_reason = 'watch_duplicate'
                            return
                        self.store.skip(identity, 'filter_or_open_gate', stage='watch_duplicate')
                        return
                mapping=self.market.mapping
                unmapped=[str(m.key) for m in markets if m.key not in mapping]
                if unmapped:
                    if candidate is not None:
                        self._ws_review_reason = 'market_unmapped'
                    if screening is not None:
                        screening.close()
                    self.store.skip(identity,'market_unmapped',stage='review',markets=unmapped)
                    self._watch.pop(key, None)
                    return
                instruments=[mapping[m.key] for m in markets]
                for i in instruments:
                    self._check_external_instrument(i)
                if not observed:
                    check_open_excluded_exchanges(instruments)
            finally:
                if screening is not None:
                    screening.close()
            config=self.settings.read()
            if config.get('fallback') is True:
                raise ValueError('config_unreadable')
            if item is not None and config['version'] != item.config_version:
                self._finish_watch(item, 'config_version_changed', 'watch_abandoned')
                return
            values=config['values']
            if values.get('watch_window_seconds', 0) > 0:
                pause_epoch = item.pause_epoch if item is not None else self._current_pause_epoch()
            opening_limits=self.opening_limits.restricted(values)
            if not observed:
                if method_unhooked(self, '_check_review_risk', _ORIG_ENGINE_CHECK_REVIEW_RISK):
                    self._check_review_risk(values, return_snapshot=False)
                else:
                    self._check_review_risk(values)
            review_reads = getattr(self.store, 'review_read_cache', nullcontext) if candidate is not None else nullcontext
            instruments=self.universe.resolve(instruments)
            if not observed:
                check_open_excluded_exchanges(instruments)
                check_dex_open_switches(instruments, values, maker_open=False)
                self._check_instrument_cooldowns(instruments, now)
            covered = self.phase3_mode > 0 and self.ws_covered(instruments)
            if candidate is None and covered and self.phase3_mode == 3:
                if item:
                    self._finish_watch(item, 'filter_or_open_gate', 'watch_duplicate')
                else:
                    self.store.skip(identity, 'ws_covered', stage='review')
                return
            hot = covered and (candidate is not None or self.phase3_mode >= 2)
            if candidate is not None and not hot:
                raise AdmissionError('book_epoch')
            for m,i in zip(markets,instruments):
                validate_resolved_market(m,i,store=self.store)
            base=instruments[0].base
            if self.bases and base not in self.bases:
                raise ValueError('base_not_whitelisted')
            # 兼容共同基础货币与原生 1000x 合约命名（如 PEPEUSDT 与 1000PEPEUSDT）
            allowed_symbols=({base,base+instruments[0].spec.quote}
                             |{i.spec.base for i in instruments}
                             |{i.spec.base+i.spec.quote for i in instruments})
            if candidate is None and payload['symbol'] not in allowed_symbols:
                raise ValueError('trigger_base_mismatch')
            if (stage3c_perf_fast_path_enabled() and isinstance(self.store, Store)
                    and method_unhooked(self.store, 'pairs', _ORIG_STORE_PAIRS)
                    and hasattr(self.store, 'active_pairs_ro')):
                active = self.store.active_pairs_ro()
            else:
                active = self.store.pairs(active=True)
            if len(active)>=min(3,values['max_open_pairs']) or any(p['base']==base for p in active):
                raise AdmissionError('position_limit')
            if candidate is None:
                self._require_current_mapping(now)
            baseline_hints = None
            if preflight:
                next_stage('preflight')
                ws_legs = self._ws_legs(instruments)
                self.prewarmer.prioritize(ws_legs)
                self.requested_markets.update(i.market.key for i in instruments)
                pre_warmer, pre_ws = self.prewarmer, self.ws_books
                p3_indep_ok = (
                    os.environ.get('CROSSEX_OPTW_P3_FAST_PATH', '1') != '0' and not observed and self.phase3_mode == 3
                    and isinstance(self.store, Store) and method_unhooked(self.store, 'mutation_token', _ORIG_STORE_MUTATION_TOKEN)
                    and isinstance(pre_warmer, Prewarmer)
                    and method_unhooked(pre_warmer, 'funding', _ORIG_PREWARMER_FUNDING)
                    and method_unhooked(pre_warmer, 'preflight_versions', _ORIG_PREWARMER_PREFLIGHT_VERSIONS)
                    and isinstance(opening_limits, OpeningLimits)
                    and method_unhooked(opening_limits, 'funding', _ORIG_OPENING_LIMITS_FUNDING)
                    and method_unhooked(self, '_phase3_funding', _ORIG_ENGINE_PHASE3_FUNDING)
                    and method_unhooked(self, '_check_ws_preflight', _ORIG_ENGINE_CHECK_WS_PREFLIGHT)
                    and len(ws_legs) == len(instruments))
                if p3_indep_ok:
                    pre_versions = pre_warmer.preflight_versions(key)
                    pre_tok = _mutation_sample(self.store)
                    pre_cfg_ver = config['version']
                    optw3_ff = optw3_funding_fingerprint()
                    pre_limits = _ws_reject_limits_key(
                        opening_limits, optw3_ff, open_excluded_exchanges(), excluded_ref_prune_enabled(),
                    )
                    if pre_tok is not None:
                        hit_now = self.clock()
                        pre_ctx = decimal_context_key()
                        with self._ws_retry_lock:
                            rec = self._ws_indep_reject.get(key)
                            if (rec is not None and rec.limits == pre_limits and key in self._ws_preflight_retry
                                    and key not in self._ws_retry_ready
                                    and _reject_matches(rec, pre_warmer, pre_ws, candidate.token.epochs, pre_versions,
                                                        pre_cfg_ver, initial_stop_epoch, pre_tok, pre_ctx, hit_now)
                                    and pre_warmer.preflight_versions(key) == pre_versions):
                                if 0 <= hit_now - candidate.received_at <= 1:
                                    self._ws_preflight_retry[key] = candidate, tuple(ws_legs)
                                    self._ws_preflight_retry.move_to_end(key)
                                    self._ws_indep_reject.move_to_end(key)
                                self.ws_diag_counts['dedup_skipped'] += 1
                                self._ws_review_reason = 'dedup_skipped'
                                return
                indep_reject = getattr(self, '_ws_indep_reject', None)
                if indep_reject is not None and indep_reject:
                    with self._ws_retry_lock:
                        indep_reject.pop(key, None)
                if (p3_indep_ok and _p4b_enabled() and pre_tok is not None and not claimed and ws_legs
                        and method_unhooked(self.store, 'indep_reject_key_token', _ORIG_KEY_TOKEN)
                        and method_unhooked(self.baseline, 'require', _ORIG_BASELINE_REQUIRE)
                        and method_unhooked(self.baseline, 'require_v2', _ORIG_BASELINE_REQUIRE_V2)
                        and method_unhooked(self.store, 'meta', _ORIG_STORE_META)
                        and method_unhooked(self, '_require_pair_baseline', _ORIG_ENGINE_REQUIRE_PAIR_BASELINE)
                        and method_unhooked(self.store, 'baseline_state', _ORIG_STORE_BASELINE_STATE)
                        and method_unhooked(self.store, 'baseline_revision', _ORIG_STORE_BASELINE_REVISION)):
                    baseline_key = (self._v2_baseline_key(base, instruments) if self._uses_v2_baseline(instruments)
                                    else pair_key(base, *(i.market.exchange for i in instruments)))
                    lighter = [i.market.raw_symbol for i in instruments if i.market.exchange == 'lighter']
                    post_route_ok = True
                    if lighter:
                        routes = pre_warmer.market.lighter_routing()
                        post_route = tuple(routes.get(symbol) for symbol in lighter)
                        if any(type(mid) is not int for mid in post_route):
                            post_route_ok = False
                    with self._ws_retry_lock:
                        post = self._ws_post_gate_funding_reject.get(key)
                    # 阶段 3D WP-9A（吸收 Carbon [P1-1]）：仅在 post 未命中且 P4A 开启且非 observed 时延迟 10 列 SQL；
                    # 异常写回时经 pre_tok(10522) -> sample_times(10587) -> post_token(11007) -> pre_tok 三明治复核闭合 TOCTOU。
                    if (stage3d_perf_fast_path_enabled() and post is None and _p4a_enabled() and not observed):
                        post_token_deferred = True
                    else:
                        post_token = self.store.indep_reject_key_token(baseline_key)
                        if not post_route_ok:
                            post_token = None
                    if (post_token is not None and post and post.limits == pre_limits
                            and callable(getattr(self.market, 'cached_turnovers', None))
                            and _reject_matches(post, pre_warmer, pre_ws, candidate.token.epochs, pre_versions,
                                                pre_cfg_ver, initial_stop_epoch, (post_token, post_route),
                                                pre_ctx, self.clock())):
                        try:
                            self.check_cached_volumes(instruments, values)
                        except ValueError as volume_error:
                            if str(volume_error) == 'volume_too_low':
                                raise
                        else:
                            post_until = post.until
                            cacheable_indep_reject = post.reason, post.until, post.min_now
                            raise AdmissionError(post.reason)
                ready = False
                observed_bkey_rev = []
                if len(ws_legs) == len(instruments):
                    if (not observed and _p4a_enabled()
                            and method_unhooked(self, '_ws_baseline_ready', _ORIG_ENGINE_WS_BASELINE_READY)):
                        baseline_hints = []
                        ready = self._ws_baseline_ready(base, instruments, self.clock(), opening_limits,
                                                        out_hint=baseline_hints, sample_times=sample_times,
                                                        out_rev=observed_bkey_rev)
                    elif post_token is not None and method_unhooked(self, '_ws_baseline_ready', _ORIG_ENGINE_WS_BASELINE_READY):
                        ready = self._ws_baseline_ready(base, instruments, self.clock(), opening_limits,
                                                        sample_times=sample_times, out_rev=observed_bkey_rev)
                    else:
                        ready = self._ws_baseline_ready(base, instruments, self.clock(), opening_limits)
                if ready:
                    cached_turnovers = getattr(self.market, 'cached_turnovers', None)
                    if cached_turnovers is not None:
                        try:
                            self.validate_volumes(instruments, values, cached_turnovers(instruments))
                        except ValueError as vol_error:
                            if str(vol_error) == 'volume_too_low':
                                raise
                    try:
                        options = {'mark_reject': mark_reject} if p3_indep_ok else {}
                        if p3_indep_ok and stage3_perf_fast_path_enabled():
                            s3_pre_v_gate = pre_warmer.preflight_versions(key)
                            options['mark_class_a'] = mark_class_a
                        self._check_ws_preflight(instruments, opening_limits, values, **options)
                    except AdmissionError:
                        self.ws_diag_counts['preflight_rejected'] += 1
                        self._remember_ws_preflight(candidate, ws_legs)
                        preflight_registered = True
                        raise
            if candidate is not None:
                next_stage('baseline')
            baseline_options = dict(persist_unchanged=candidate is None and not nonblocking_shadow)
            if baseline_hints and method_unhooked(self, '_require_pair_baseline', _ORIG_ENGINE_REQUIRE_PAIR_BASELINE):
                baseline_options['baseline_hint'] = baseline_hints[0]
            try:
                baseline = self._require_pair_baseline(base, instruments, **baseline_options)
            except Exception as base_err:
                # WP-2 P0-1：仅捕获 6h 基线阶段抛出的 structural_spread（state['blocked']==True），绝不捕获 10m 短窗脉冲！
                if (candidate is not None and stage3_perf_fast_path_enabled()
                        and ((isinstance(base_err, AdmissionError) and base_err.reason == 'structural_spread')
                             or (isinstance(base_err, ValueError) and str(base_err) == 'structural_spread'))):
                    try:
                        bkey_6h = (self._v2_baseline_key(base, instruments) if self._uses_v2_baseline(instruments)
                                   else pair_key(base, *(i.market.exchange for i in instruments)))
                        with self.store.lock:
                            st_6h = self.store.baseline_state(bkey_6h)
                            rev_6h = self.store.baseline_revision(bkey_6h)
                            ep_6h = (self.store.baseline_floor_key_epoch(bkey_6h)
                                     if hasattr(self.store, 'baseline_floor_key_epoch') else None)
                        if st_6h.get('blocked') is True:
                            at_6h = float(self.clock())
                            f_at, l_at = st_6h.get('first_at'), st_6h.get('latest_at')
                            age_lim = float(values.get('max_reference_age_seconds', 90))
                            if (type(f_at) in (int, float) and type(l_at) in (int, float)
                                    and math.isfinite(f_at) and math.isfinite(l_at) and math.isfinite(age_lim)):
                                u_6h = min(f_at + WINDOW_SECONDS, l_at + age_lim)
                                if math.isfinite(u_6h) and at_6h < u_6h:
                                    class_a_suppression = ('structural_spread', u_6h, at_6h, bkey_6h, (rev_6h, ep_6h))
                    except Exception:
                        pass
                raise
            if candidate is not None:
                next_stage('post_baseline')
            # Baseline maintenance above can write. The WS book review below is
            # cache-only and ends before claims, leverage changes or order gates.
            with ExitStack() as book_screening:
                book_screening.enter_context(review_reads())
                try:
                    opening_limits.flat(baseline)
                except AdmissionError as flat_err:
                    # WP-2 P0-1：仅捕获 6h 基线级 limits.flat(baseline) 失败，绝不捕获 _top_pricing 10m 短窗！
                    if candidate is not None and stage3_perf_fast_path_enabled() and flat_err.reason == 'baseline_not_flat':
                        try:
                            bkey_6h = (self._v2_baseline_key(base, instruments) if self._uses_v2_baseline(instruments)
                                       else pair_key(base, *(i.market.exchange for i in instruments)))
                            with self.store.lock:
                                cur_st_6h = self.store.baseline_state(bkey_6h)
                                rev_6h = self.store.baseline_revision(bkey_6h)
                                ep_6h = (self.store.baseline_floor_key_epoch(bkey_6h)
                                         if hasattr(self.store, 'baseline_floor_key_epoch') else None)
                            still_not_flat = False
                            if cur_st_6h.get('ready') is True:
                                try:
                                    opening_limits.flat(cur_st_6h)
                                except AdmissionError as chk_err:
                                    still_not_flat = (chk_err.reason == 'baseline_not_flat')
                            if still_not_flat:
                                at_6h = float(self.clock())
                                f_at, l_at = cur_st_6h.get('first_at'), cur_st_6h.get('latest_at')
                                age_lim = float(values.get('max_reference_age_seconds', 90))
                                if (type(f_at) in (int, float) and type(l_at) in (int, float)
                                        and math.isfinite(f_at) and math.isfinite(l_at) and math.isfinite(age_lim)):
                                    u_6h = min(f_at + WINDOW_SECONDS, l_at + age_lim)
                                    if math.isfinite(u_6h) and at_6h < u_6h:
                                        class_a_suppression = ('baseline_not_flat', u_6h, at_6h, bkey_6h, (rev_6h, ep_6h))
                        except Exception:
                            pass
                    raise
                if not preflight:
                    ws_legs = self._ws_legs(instruments) if self.phase3_mode >= 2 or hot else []
                if ws_legs:
                    if not preflight:
                        self.prewarmer.prioritize(ws_legs)
                    _, token = self._ws_snapshot(ws_legs, opening_limits, candidate.token.epochs if candidate else None,
                                                 build_books=False)
                    context.update(ws_epochs=token.epochs, phase3_version=self.phase3_version, ws_session=self.ws_session)
                if candidate is not None:
                    context.update(first_seen_at=candidate.first_seen_at, received_at=candidate.received_at)
                cached_turnovers=getattr(self.market,'cached_turnovers',None)
                if cached_turnovers is not None:
                    try:
                        self.validate_volumes(instruments,values,cached_turnovers(instruments))
                    except ValueError as vol_error:
                        if str(vol_error)=='volume_too_low':
                            raise
                # 越过全部纯本地门禁，进入可能触发公私网络 I/O 或下单执行的重度阶段
                self.last_ingest_yielded=True
                if not preflight:
                    self.requested_markets.update(i.market.key for i in instruments)
                if candidate is not None and stage3_perf_fast_path_enabled() and hasattr(self.accounts, 'fee_presence_versions'):
                    s3_fee_v_gate = self.accounts.fee_presence_versions(key)
                try:
                    fees=self.fees_for(instruments)
                except ValueError:
                    if item is not None or hot or nonblocking_shadow:
                        if candidate is not None:
                            mark_class_a('actual_fee_missing_or_stale')
                        raise AdmissionError('actual_fee_missing_or_stale') from None
                    self.accounts.fees(instruments)
                    fees=self.fees_for(instruments)
                if candidate is not None:
                    _inc_bounded(getattr(self, '_ws_funnel', None), 'fee_ready')
                ws_fast = candidate is not None and _p4a_enabled()
                shadow_diag_on = self._bus_shadow_diag_enabled()
                try:
                    shadow_reject = (ws_fast and shadow_diag_on
                                     and self._bus_shadow_reject(candidate, instruments, baseline, values))
                except Exception:
                    shadow_reject = None
                f1_ctx = []
                f1_reject = (candidate is not None and shadow_diag_on
                             and self._f1_shadow_reject(candidate, instruments, baseline, values, out=f1_ctx))
                pending_leverage = None
                bg_ver_before = getattr(self.accounts, '_bitget_settings_version', 0)
                try:
                    if (item is not None or hot or nonblocking_shadow) and isinstance(self.accounts, Accounts):
                        self.accounts.check_instruments(instruments, use_cached_settings=True, cache_only=True)
                    elif (not self.live and not self.executor.live and isinstance(self.accounts, Accounts)
                            and 'check_instruments' not in vars(self.accounts)):
                        self.accounts.check_instruments(instruments, use_cached_settings=True)
                    else:
                        self.accounts.check_instruments(instruments)
                except LeverageMismatch as mismatch:
                    pending_leverage = mismatch
                except BitgetLeverageSkipped as error:
                    book_screening.close()  # record_leverage_outcome writes its audit
                    if error.cause == 'settings_cache_miss' and candidate is not None and not claimed and ws_legs:
                        self._remember_bitget_settings_retry(candidate, ws_legs, bg_ver_before)
                    outcome = 'leverage_set_skipped'
                    record_leverage_outcome(self.store, error, exchange='bitget', symbol=error.symbol,
                                            step='check_instruments', outcome=outcome)
                    raise AdmissionError(outcome) from None
                review_options = {}
                if ws_fast and method_unhooked(self, '_review_entry', _ORIG_ENGINE_REVIEW_ENTRY):
                    review_options['ws_fast_reject'] = True
                if ws_legs:
                    review_options['ws_epochs'] = context['ws_epochs']
                if item is not None and not hot:
                    if not ws_legs and self.phase3_mode < 2 and self._has_cold_review_dependency(instruments):
                        self._finish_watch(item, 'open_gate_changed', 'watch_abandoned')
                        return
                    review_options['timeout_seconds'] = 0.75
                elif (not nonblocking_shadow and not ws_legs and self._review_cache_enabled()
                      and self._has_cold_review_dependency(instruments)):
                    review_options['prefetched_book_attempt'] = self._prefetch_review_books(
                        instruments, fees, baseline, values, opening_limits)
                try:
                    if candidate is not None and stage3_perf_fast_path_enabled() and self.prewarmer is not None and hasattr(self.prewarmer, 'preflight_versions'):
                        s3_pre_v_gate = self.prewarmer.preflight_versions(key)
                    cached_funding = nonblocking_shadow or item is not None
                    funding=(self._phase3_funding(instruments, cache_only=cached_funding) if self.phase3_mode >= 2 or hot else
                             self._cached_or_fetch_funding(instruments, watch_enabled=values.get('watch_window_seconds', 0) > 0,
                                                           cache_only=cached_funding))
                    if (not isinstance(funding,(list,tuple)) or len(funding)!=2
                            or any(not isinstance(row,dict) or not row for row in funding)):
                        raise ValueError('funding_unavailable')
                except Exception:
                    if p3_indep_ok and not claimed:
                        mark_reject('funding_unavailable')
                    raise AdmissionError('funding_unavailable') from None
                try:
                    self._check_funding(opening_limits, funding, values=values, now=self.clock(),
                                        instruments=instruments, record_diag=(candidate is not None))
                except AdmissionError as error:
                    if p3_indep_ok and not claimed and error.reason == 'funding_diff':
                        mark_reject(error.reason, funding, subreason=error.subreason)
                    raise
                turnovers=(self.check_cached_volumes(instruments,values) if item is not None or hot or nonblocking_shadow
                           else self.check_volumes(instruments,values))
                aster_bucket = self._aster_bucket(instruments, turnovers)
                if aster_bucket is not None:
                    self.aster_volume_buckets['evaluated:' + aster_bucket] += 1
                if values.get('watch_window_seconds', 0) > 0:
                    # 过期/临近结算的资费与无效费率都不能被瞬时盘口失败掩盖。
                    at = self.clock()
                    if any(not row.get('history_ok') or not 0 <= at-row['captured_at'] <= 300
                           or dec(row['next'])-dec(at) < open_buffer_seconds(row) for row in funding):
                        if p3_indep_ok and not claimed:
                            mark_reject('funding_unknown_or_near', funding, at)
                        raise AdmissionError('funding_unknown_or_near')
                    if any(max(abs(dec(row['rate'])), dec(row['max_abs_24h'])) > dec('.005') for row in funding):
                        if p3_indep_ok and not claimed:
                            mark_class_a('funding_blacklist', funding, at)
                        raise AdmissionError('funding_blacklist')
                    if len(fees) != 2 or any(not 0 <= dec(fee) < dec('.02') for fee in fees):
                        raise AdmissionError('fee_or_market_invalid')
                    watch_eligible = candidate is None
                if nonblocking_shadow:
                    review_options['nonblocking_shadow'] = True
                    cold_legs = [inst for inst in instruments if inst not in ws_legs]
                    if cold_legs:
                        cold_attempt = self._take_cold_books(
                            cold_legs, self.clock(), pair_key=tuple(i.market.key for i in instruments))
                        if cold_attempt is None:
                            if item is None:
                                watch_eligible = False
                            raise AdmissionError('book_stale')
                        review_options['prefetched_cold_books'] = cold_legs, cold_attempt
                if (candidate is not None and not claimed and not leverage_wrote and not post_write_review
                        and method_unhooked(self, '_review_entry', _ORIG_ENGINE_REVIEW_ENTRY)):
                    review_options['allow_snapshot_retry'] = True
                review_args = instruments, fees, funding, turnovers, baseline, config
                books, fill, evidence, maker_entry = review_entry(*review_args, **review_options)
                try:
                    f1_shadow = getattr(self, '_ws_f1_shadow', None)
                    if f1_reject and f1_shadow is not None:
                        f1_level, f1_fee_ver = f1_ctx if len(f1_ctx) == 2 else (None, None)
                        if f1_fee_ver is not None and getattr(self.accounts, 'fee_version', None) != f1_fee_ver:
                            f1_shadow['stale_bounds_skip'] += 1
                        elif f1_level is not None and isinstance(books, (list, tuple)) and len(books) == 2:
                            b0, b1 = maker.book_dict(books[0]), maker.book_dict(books[1])
                            b0_bid, b0_ask = float(b0['bids'][0][0]), float(b0['asks'][0][0])
                            b1_bid, b1_ask = float(b1['bids'][0][0]), float(b1['asks'][0][0])
                            live_max = max(b1_bid / b0_ask - 1.0, b1_ask / b0_ask - 1.0, b1_bid / b0_bid - 1.0)
                            if live_max < f1_level:
                                f1_shadow['false_reject'] += 1
                            else:
                                f1_shadow['stale_bounds_skip'] += 1
                        else:
                            f1_shadow['false_reject'] += 1
                    if shadow_reject is True:
                        self._ws_bus_shadow['false_reject'] += 1
                except Exception:
                    pass
                if candidate is not None:
                    # Rejected WS books need no catalog read. Verify the live
                    # timestamp before qualification, a claim or a leverage change.
                    self._require_current_mapping(self.clock())
                    next_stage(None)
            if observed:
                self.ws_counts['qualified'] += 1
                self._ws_review_reason = 'qualified'
                return
            if candidate is not None and pending_leverage is not None:
                self._claim_ws(identity, context)
                claimed = True
            if pending_leverage is not None and (self.live or self.executor.live):
                def watch_current():
                    return item is None or (self._current_pause_epoch() == item.pause_epoch
                                            and self.clock() < item.expires_at)

                def leverage_can_open():
                    leverage_can_open.last_error = None
                    pre_block = self._open_gate_block_reason(
                        watch_current, now, check_can_open=False, initial_stop_epoch=initial_stop_epoch)
                    if pre_block is not None:
                        block = ValueError(pre_block)
                        block.gate_audit_only = True
                        leverage_can_open.last_error = block
                        return False
                    try:
                        if ws_legs:
                            fresh_funding = self._phase3_funding(instruments, cache_only=True, fallback=funding)
                            self._check_funding(opening_limits, fresh_funding, values=values, now=self.clock(),
                                                instruments=instruments, record_diag=False)
                            gate_opts = {'ws_epochs': context['ws_epochs']}
                            if nonblocking_shadow and 'prefetched_cold_books' in review_options:
                                gate_opts['nonblocking_shadow'] = True
                                gate_opts['prefetched_cold_books'] = review_options['prefetched_cold_books']
                            self._review_entry(instruments, self.fees_for(instruments), fresh_funding,
                                               self.check_cached_volumes(instruments, values), baseline, config,
                                               **gate_opts)
                        for attempt_idx in range(2):
                            snapshot = self._check_review_risk(values)
                            outer_version = snapshot.get('snapshot_version') if isinstance(snapshot, dict) else None
                            retry_refresh = False
                            with self.executor.lock, self.store.lock:
                                if not self._runtime_current():
                                    raise AdmissionError('open_gate_changed')
                                if (outer_version is not None
                                        and self.store.meta('account_snapshot_version') != outer_version):
                                    if attempt_idx == 0:
                                        retry_refresh = True
                                    else:
                                        raise AdmissionError('open_gate_changed')
                                if not retry_refresh:
                                    if self.limits.program_scope:
                                        require_program_proof(self.store, snapshot, self.clock())
                                    for inst in instruments:
                                        self._check_external_instrument(inst)
                                    if self.settings.read() != config:
                                        raise ValueError('config_version_changed')
                                    block_reason = self._open_gate_block_reason(
                                        watch_current, now, initial_stop_epoch=initial_stop_epoch)
                                    if block_reason is not None:
                                        block = ValueError(block_reason)
                                        block.gate_audit_only = True
                                        leverage_can_open.last_error = block
                                        return False
                                    return True
                        raise AdmissionError('open_gate_changed')
                    except Exception as exc:
                        leverage_can_open.last_error = exc
                        return False

                leverage_can_open.last_error = None
                try:
                    self.accounts.ensure_opening_leverage(
                        pending_leverage.contracts, self.store, leverage_can_open, instruments=instruments)
                except ValueError as exc:
                    last_err = getattr(leverage_can_open, 'last_error', None)
                    if last_err is not None:
                        if str(exc) == 'leverage_set_skipped' and not getattr(last_err, 'gate_audit_only', False):
                            raise last_err from exc
                        details = review_failure_details(last_err)
                        if isinstance(last_err, AdmissionError) and 'cause' not in details:
                            details['cause'] = last_err.reason
                        if 'cause' in details:
                            details['gate_cause'] = details['cause']
                        exc.leverage_gate_details = details
                    raise
                finally:
                    leverage_wrote = leverage_wrote or bool(getattr(self.accounts, 'last_ensure_wrote', False))
                post_write_review = leverage_wrote
                if not watch_current() or self.clock()-now > 120:
                    raise AdmissionError('open_gate_changed')
                self._check_review_risk(values)
                if not self.can_open():
                    raise AdmissionError('open_gate_changed')
                post_check_opts = dict(use_cached_settings=True, cache_only=(item is not None))
                if (isinstance(self.accounts, Accounts)
                        and method_unhooked(self.accounts, 'check_instruments', _ORIG_ACCOUNTS_CHECK_INSTRUMENTS)):
                    # 杠杆写后复核严禁消费普通后台 snapshot 缓存，只认显式确认的 leverage 源。
                    post_check_opts['allow_snapshot_cache'] = False
                self.accounts.check_instruments(instruments, **post_check_opts)
                review_options.pop('allow_snapshot_retry', None)
                review_options.pop('prefetched_book_attempt', None)
                review_options.pop('prefetched_cold_books', None)
                review_options.pop('nonblocking_shadow', None)
                if self.phase3_mode >= 2 or hot:
                    funding = self._phase3_funding(instruments, cache_only=True, fallback=funding)
                    self._check_funding(opening_limits, funding, values=values, now=self.clock(),
                                        instruments=instruments, record_diag=False)
                    review_args = instruments, self.fees_for(instruments), funding, turnovers, baseline, config
                books, fill, evidence, maker_entry = review_entry(*review_args, **review_options)
            if maker_entry:
                if self.clock()-now > 120:
                    raise AdmissionError('open_gate_changed')
                claim_ws = (identity, context) if (candidate is not None and not claimed) else None
                maker_hint = baseline_hints[0] if baseline_hints else None
                maker_opts = dict(item=item, context=context, claim_ws=claim_ws)
                if (maker_hint is not None
                        and 'baseline_hint' in inspect.signature(self._open_maker_pair).parameters):
                    maker_opts['baseline_hint'] = maker_hint
                return self._open_maker_pair(identity, base, instruments, books, fill, funding, turnovers,
                                             evidence, config, **maker_opts)
            open_stack.enter_context(self._opening_inflight())
            allowed = self.can_open()
            if not allowed and self._certify_refresh_pending_locally() and self.can_open():
                self._check_review_risk(values)
                allowed = self.can_open()
            if self.clock()-now>120 or not allowed:
                raise ValueError('open_gate_changed')
            pair = self._new_taker_pair(identity, base, instruments, books, fill, funding, turnovers,
                                        evidence, config, context)
            if item is not None:
                pair['watch_expires_at'] = item.expires_at
                pair['watch_pause_epoch'] = item.pause_epoch
                self._commit_watch_open(item, pair, instruments, fees)
        except Exception as error:
            err_text = None
            if isinstance(error, ValueError) and not isinstance(error, AdmissionError):
                raw_text = str(error)
                err_text = 'book_stale' if raw_text == 'stale_book' else raw_text
            reason=(error.reason if isinstance(error,AdmissionError) else err_text
                    if err_text in REVIEW_SKIP_REASONS + (
                        'review_rejected', 'size_too_small', 'config_unreadable') else 'review_failed_closed')
            if candidate is not None:
                self.ws_counts[reason] += 1
                self._ws_review_reason = reason
                if (reason == 'baseline_warming' and any(i.market.exchange == 'aster' for i in instruments)
                        and any(m != 'off' for m in optw3_modes().values())):
                    self._record_optw3_diag('aster_baseline_not_ready')
                if reason == 'book_stale' and ws_legs:
                    try:
                        diag_now = self.clock()
                        max_age = float(opening_limits.book_age_seconds)
                        for inst in ws_legs:
                            sub = self.ws_books.diagnose_book_stale(inst, diag_now, max_age)
                            if sub != 'fresh':
                                _inc_bounded(getattr(self, '_ws_stale_subreasons', None), f'review:{sub}')
                                break
                    except Exception:
                        pass
                if (preflight and not preflight_registered and ws_legs
                        and reason in ('funding_unavailable', 'funding_diff', 'funding_unknown_or_near',
                                       'funding_blacklist', 'oi_missing')):
                    self._remember_ws_preflight(candidate, ws_legs)
                reject_key = candidate.buy_key, candidate.sell_key
                indep_reject = getattr(self, '_ws_indep_reject', None)
                save = (indep_reject is not None and not claimed and p3_indep_ok and pre_tok is not None
                        and cacheable_indep_reject is not None and cacheable_indep_reject[0] == reason
                        and ws_legs and _mutation_sample(self.store) == pre_tok)
                if save and post_token_deferred and post_route_ok and sample_times and baseline_key is not None:
                    post_token = self.store.indep_reject_key_token(baseline_key)
                    save_post = (
                        post_token is not None
                        and bool(observed_bkey_rev)
                        and post_token[1:4] == observed_bkey_rev[0]
                        and _mutation_sample(self.store) == pre_tok
                    )
                else:
                    save_post = save and post_token is not None and self.store.indep_reject_key_token(baseline_key) == post_token
                if save_post and sample_times:
                    try:
                        first, latest = map(dec, sample_times)
                        age = dec(values.get('max_reference_age_seconds', 90))
                        if all(x.is_finite() for x in (first, latest, age)):
                            post_until = min(first + dec(WINDOW_SECONDS), latest + age)
                    except (TypeError, ValueError, ArithmeticError):
                        post_until = None
                if indep_reject is not None and (save or indep_reject):
                    with self._ws_retry_lock:
                        if (save and reject_key in self._ws_preflight_retry and reject_key not in self._ws_retry_ready
                                and self.prewarmer is pre_warmer and self.ws_books is pre_ws
                                and pre_warmer.preflight_versions(reject_key) == pre_versions):
                            _, until, min_now = cacheable_indep_reject
                            if post_until is not None:
                                until = post_until if until is None else min(post_until, until)
                            post = self._ws_post_gate_funding_reject
                            if until is not None and dec(self.clock()) >= until:
                                indep_reject.pop(reject_key, None)
                                post.pop(reject_key, None)
                                self._ws_recent.pop(reject_key, None)
                            else:
                                record = _FundingReject(
                                    pre_warmer, pre_ws, candidate.token.epochs, pre_versions, pre_cfg_ver,
                                    pre_limits, initial_stop_epoch, pre_tok, pre_ctx, min_now, until, reason)
                                indep_reject[reject_key] = record
                                indep_reject.move_to_end(reject_key)
                                if len(indep_reject) > 64:
                                    indep_reject.popitem(last=False)
                                if save_post and post_until is not None:
                                    post[reject_key] = record._replace(token=(post_token, post_route))
                                    post.move_to_end(reject_key)
                                    if len(post) > 64:
                                        post.popitem(last=False)
                        else:
                            indep_reject.pop(reject_key, None)
                if (stage3_perf_fast_path_enabled() and not claimed
                        and class_a_suppression is not None and class_a_suppression[0] == reason
                        and ws_legs and self._stage3_suppression_active()):
                    try:
                        sup_bus = getattr(self.ws_books, 'bus', None)
                        if sup_bus is not None and hasattr(sup_bus, 'suppress_pair'):
                            self._ensure_bus_suppression_hooks(sup_bus)
                            sup_reason, sup_u_wall, sup_min_wall, sup_bkey, sup_brev_pair = class_a_suppression
                            s3c_fast = stage3c_perf_fast_path_enabled()
                            if sup_bkey is None:
                                if s3c_fast:
                                    # WP-8B（P1-1）：非基线类 Class A 抑制解耦单键基线，仅保留全局清理 epoch。
                                    sup_brev = None
                                    sup_st_ep = (self.store.baseline_floor_key_epoch(None)
                                                 if hasattr(self.store, 'baseline_floor_key_epoch') else None)
                                else:
                                    sup_bkey = (self._v2_baseline_key(base, instruments)
                                                if self._uses_v2_baseline(instruments)
                                                else pair_key(base, *(i.market.exchange for i in instruments)))
                                    with self.store.lock:
                                        sup_brev = self.store.baseline_revision(sup_bkey)
                                        sup_st_ep = (self.store.baseline_floor_key_epoch(sup_bkey)
                                                     if hasattr(self.store, 'baseline_floor_key_epoch') else None)
                            elif isinstance(sup_brev_pair, tuple) and len(sup_brev_pair) == 2:
                                sup_brev, sup_st_ep = sup_brev_pair
                            else:
                                sup_brev, sup_st_ep = sup_brev_pair, (
                                    self.store.baseline_floor_key_epoch(sup_bkey)
                                    if hasattr(self.store, 'baseline_floor_key_epoch') else None
                                )
                            now_sup = float(self.clock())
                            # P0-4：缺数据类保持 30s 上限，仅确定性阈值超标类在 3C 下放宽至 120s。
                            if s3c_fast and sup_reason in ('funding_diff', 'funding_unknown_or_near', 'funding_blacklist'):
                                ttl_cap = 120.0
                            else:
                                ttl_cap = 30.0
                            u_wall = min(sup_u_wall, now_sup + ttl_cap)
                            # 若本轮已采集 6h 基线样本起止时间，仅旧路径收紧至基线有效上界（3C 下非基线抑制已解耦）。
                            if (not s3c_fast
                                    and sup_reason in ('funding_diff', 'funding_unavailable', 'funding_unknown_or_near',
                                                       'funding_blacklist', 'oi_missing')
                                    and len(sample_times) >= 2):
                                try:
                                    s_first, s_latest = float(sample_times[0]), float(sample_times[1])
                                    s_age = float(values.get('max_reference_age_seconds', 90))
                                    if all(math.isfinite(x) for x in (s_first, s_latest, s_age)):
                                        u_wall = min(u_wall, s_first + WINDOW_SECONDS, s_latest + s_age)
                                except (TypeError, ValueError):
                                    pass
                            if math.isfinite(u_wall) and now_sup < u_wall:
                                u_mono = time.monotonic() + min(ttl_cap, max(0.0, u_wall - now_sup))
                                has_fee_pres = hasattr(self.accounts, 'fee_presence_versions')
                                pre_v_sup = (
                                    s3_pre_v_gate if s3_pre_v_gate is not None
                                    else self.prewarmer.preflight_versions(reject_key)
                                )
                                fee_v_sup = (
                                    s3_fee_v_gate if s3_fee_v_gate is not None
                                    else (self.accounts.fee_presence_versions(reject_key) if has_fee_pres else (0, 0))
                                )
                                env_fp_sup = self._stage3_env_limits_fp()
                                if env_fp_sup is not None and self._stop_epoch == initial_stop_epoch:
                                    cd_rev_sup = (self.store.meta_revision_only('pair_cooldowns')
                                                  if hasattr(self.store, 'meta_revision_only') else None)
                                    acct_ver_sup = getattr(self.account_cache, 'version', None)
                                    sup_tok_b = (sup_brev, sup_st_ep) if sup_st_ep is not None else sup_brev
                                    sup_obj = _Suppression(
                                        reason=sup_reason,
                                        until_wall=u_wall,
                                        until_mono=u_mono,
                                        epochs=candidate.token.epochs,
                                        token=(
                                            pre_v_sup,
                                            sup_tok_b,
                                            fee_v_sup,
                                            config['version'],
                                            initial_stop_epoch,
                                            (None, env_fp_sup),
                                            decimal_context_key(),
                                            acct_ver_sup,
                                            cd_rev_sup,
                                        ),
                                        min_wall=sup_min_wall,
                                        baseline_key=sup_bkey,
                                    )
                                    # 再次确认写入前 prewarm/fee/stop/baseline 版本与状态均未发生并发跳变。
                                    base_ok = (
                                        (sup_bkey is None or self.store.baseline_revision(sup_bkey) == sup_brev)
                                        and (sup_st_ep is None
                                             or not hasattr(self.store, 'baseline_floor_key_epoch')
                                             or self.store.baseline_floor_key_epoch(sup_bkey) == sup_st_ep)
                                    )
                                    if (base_ok
                                            and self.prewarmer.preflight_versions(reject_key) == pre_v_sup
                                            and (not has_fee_pres or self.accounts.fee_presence_versions(reject_key) == fee_v_sup)):
                                        def _sup_current_fn():
                                            return (
                                                self._stop_epoch == initial_stop_epoch
                                                and self.prewarmer.preflight_versions(reject_key) == pre_v_sup
                                                and (not has_fee_pres or self.accounts.fee_presence_versions(reject_key) == fee_v_sup)
                                                and (sup_st_ep is None
                                                     or not hasattr(self.store, 'baseline_floor_key_epoch')
                                                     or self.store.baseline_floor_key_epoch(sup_bkey) == sup_st_ep)
                                            )
                                        try:
                                            installed_sup = sup_bus.suppress_pair(reject_key, sup_obj, check_fn=_sup_current_fn)
                                        except TypeError:
                                            installed_sup = False
                                            if _sup_current_fn():
                                                installed_sup = sup_bus.suppress_pair(reject_key, sup_obj)
                                        if installed_sup and s3c_fast and sup_bkey is None:
                                            try:
                                                bm_key = (self._v2_baseline_key(base, instruments)
                                                          if self._uses_v2_baseline(instruments)
                                                          else pair_key(base, *(i.market.exchange for i in instruments)))
                                                bm_until = None
                                                if len(sample_times) >= 2:
                                                    s_first, s_latest = float(sample_times[0]), float(sample_times[1])
                                                    s_age = float(values.get('max_reference_age_seconds', 90))
                                                    if all(math.isfinite(x) for x in (s_first, s_latest, s_age)):
                                                        bm_until = min(s_first + WINDOW_SECONDS, s_latest + s_age)
                                                with self.store.lock:
                                                    bm_rev = self.store.baseline_revision(bm_key)
                                                    bm_ep = (self.store.baseline_floor_key_epoch(bm_key)
                                                             if hasattr(self.store, 'baseline_floor_key_epoch') else None)
                                                    bm_unacc = (self.store.unaccounted_changes()
                                                                if hasattr(self.store, 'unaccounted_changes') else 0)
                                                bmeta_map = getattr(self, '_sup_ingest_baseline_meta', None)
                                                if bmeta_map is None:
                                                    bmeta_map = self._sup_ingest_baseline_meta = OrderedDict()
                                                bmeta_map[reject_key] = (sup_obj, bm_key, bm_rev, bm_ep, bm_unacc, bm_until)
                                                bmeta_map.move_to_end(reject_key)
                                                while len(bmeta_map) > 512:
                                                    bmeta_map.popitem(last=False)
                                            except Exception:
                                                pass
                    except Exception:
                        pass
                if reason == 'review_failed_closed':
                    self._record_ws_review_failure(candidate, error)
                if not claimed:
                    return
            pause_changed = watch_eligible and (
                self._current_pause_epoch() != pause_epoch or self._last_stop_mtime_ns is not None
                or self.store.meta('state') in ('HALTING', 'HALTED'))
            if item is not None and leverage_wrote and self.clock() >= item.expires_at:
                extra = dict(post_write_reason=reason, post_write_stage='post_write_review',
                             **getattr(error, 'leverage_gate_details', {}))
                if isinstance(error, BitgetLeverageSkipped):
                    extra['cause'] = error.cause
                elif reason == 'review_failed_closed':
                    extra.update(review_failure_details(error))
                self._finish_watch(item, reason if reason in RECOVERABLE else item.last_reason, 'watch_expired', **extra)
                if pause_changed:
                    self._abandon_watches()
                return
            if reason == 'leverage_set_failed':
                extra = dict(getattr(error, 'leverage_gate_details', {}))
                if item is not None and post_write_review:
                    extra.setdefault('post_write_stage', 'post_write_review')
                    extra.setdefault('post_write_reason', reason)
                if item is not None:
                    self._finish_watch(item, reason, 'watch_abandoned', **extra)
                else:
                    self.store.skip(identity, reason, stage='review', **extra)
                if pause_changed:
                    self._abandon_watches()
                return
            if item is not None and not post_write_review and reason == 'leverage_set_skipped':
                self._finish_watch(item, reason, 'watch_abandoned', **getattr(error, 'leverage_gate_details', {}))
                if pause_changed:
                    self._abandon_watches()
                return
            if pause_changed:
                self._abandon_watches()
                if item is None:
                    self.store.skip(identity, 'open_gate_changed', stage='watch_abandoned')
                return
            if item is not None and self.clock() >= item.expires_at:
                self._finish_watch(item, reason if reason in RECOVERABLE else item.last_reason, 'watch_expired')
                return
            max_gap = dec(config['values'].get('watch_max_gap_bps', 10)) if watch_eligible else dec(10)
            if (watch_eligible and reason in RECOVERABLE
                    and (item is not None or (getattr(error, 'top_gap_bps', 0) <= max_gap
                                              and (reason != 'size_too_small' or getattr(error, 'spec_feasible', False))))):
                self._watch_rejection(payload, key, claimed_at, config, reason, item, pause_epoch)
                return
            diagnostics={}
            if isinstance(error, BitgetLeverageSkipped):
                diagnostics['cause'] = error.cause
            if hasattr(error, 'leverage_gate_details'):
                diagnostics.update(error.leverage_gate_details)
            try:
                details=getattr(error,'details',None) if isinstance(error,AdmissionError) or reason=='oi_missing' else None
                if isinstance(details,dict):
                    if 'oi_failures' in details:
                        rows=bounded_oi_failures(details['oi_failures'])
                        if rows:
                            diagnostics['oi_failures']=rows
                    elif isinstance(error,AdmissionError):
                        diagnostics['book_timing']=details
            except Exception:
                pass
            self.store.skip(identity,reason,stage='review' if item is None else 'watch_abandoned',
                            **(review_failure_details(error) if reason=='review_failed_closed' else {}),
                            **diagnostics)
            if item is not None:
                self._watch.pop(item.key)
            return
        return self._execute_taker_open(pair, context, open_stack, item=item, ws_legs=ws_legs,
                                        claim=candidate is not None and not claimed)

    def _new_taker_pair(self, identity, base, instruments, books, fill, funding, turnovers, evidence, config, context):
        if isinstance(fill, dict) and fill.get('optw3_funding_grant') is not None:
            self._record_optw3_diag('live_rescued:favorable_funding')
        pair=dict(id=uuid.uuid4().hex,trigger_id=identity,base=base,state='OPENING',opened_at=self.clock(),
                  baseline_at_open=fill['baseline_bps'],excess_at_open=fill['excess_bps'],
                  open_book_skew_ms=float(book_skew_ms(books)),close_book_skew_ms=None,outlier_at_open=evidence,
                  instruments=[i.dump() for i in instruments],fill=fill,funding=funding,
                  funding_exit_deadline=float(earliest_exit_deadline(funding)),turnovers=turnovers,
                  config_at_open=config,sizing=fill['sizing'],open_interests=fill['open_interests'],
                  remaining=['0','0'],last_books=[b.to_dict() for b in books],last_good=[b.received_at for b in books],
                  next_track=self.clock()+3,single_failure=False,repair_attempts=0,round=0, **context)
        if isinstance(fill, dict) and fill.get('optw3_funding_grant') is not None:
            pair['optw3_funding_grant'] = deepcopy(fill['optw3_funding_grant'])
        open_aster_bucket = self._aster_bucket(instruments, turnovers)
        if open_aster_bucket is not None:
            self.aster_volume_buckets['attempted:' + open_aster_bucket] += 1
        self._record_book_skew_diag('taker', instruments, books, 'review_pass')
        return pair

    def _execute_taker_open(self, pair, context, open_stack, *, item=None, ws_legs=(), claim=False):
        identity, fill = pair['trigger_id'], pair['fill']
        funding, turnovers = pair['funding'], pair['turnovers']
        sentinel = pair.get('w7_source') == 'sentinel'
        intents=[self.new_intent(pair,n,fill['quantity'],fill['limits'][n],False) for n in (0,1)]
        audit = dict(pair_id=pair['id'], fill_sim_estimate=fill, funding=funding, turnovers=turnovers)
        prewrite_err = None
        early_return = False
        with self.executor.lock, self.store.transaction():
            txn_start = getattr(getattr(self.store, 'db', None), 'total_changes', None)
            blocked = self._opening_block()
            if blocked:
                if sentinel:
                    if (txn_start is not None and self.store.db.total_changes == txn_start
                            and not getattr(self.store, '_txn_baseline_dirty', False)):
                        prewrite_err = AdmissionError(blocked)
                    else:
                        raise AdmissionError(blocked)
                else:
                    if item is not None:
                        self._watch.pop(item.key, None)
                        pair['state'] = 'SKIPPED'
                        self.store.pair(pair)
                    self.store.skip(identity, blocked, stage='send')
                    early_return = True
            if prewrite_err is None and not early_return:
                try:
                    if sentinel:
                        values = pair['config_at_open']['values']
                        self._check_open_config(pair['config_at_open'])
                        self._w7_check_capacity(pair['base'], values)
                        if not self.can_open():
                            raise AdmissionError('open_gate_changed')
                        self._w7_final_gate(pair, pair['last_books'], values)
                    if claim:
                        self._claim_ws(identity, context)
                except (AdmissionError, ValueError) as exc:
                    # 仅在零 SQL 写入且未触及基线脏标记时避免空事务回滚清空 _no_future_after 证明。
                    if (txn_start is not None and self.store.db.total_changes == txn_start
                            and not getattr(self.store, '_txn_baseline_dirty', False)):
                        prewrite_err = exc
                    else:
                        raise
            if prewrite_err is None and not early_return:
                if item is None:
                    self.store.pair(pair)
                else:
                    self._watch.pop(item.key)
                self.store.event('REVIEW', audit)
                for order in intents:
                    self.executor.prepare(order)
        if early_return:
            return
        if prewrite_err is not None:
            raise prewrite_err
        results=self.executor.execute_pair(intents)
        open_stack.close()
        self._record_ws_write(pair, results)
        # The shared gate may have refreshed and committed the opening snapshot.
        pair=self.store.get_pair(pair['id'])
        if any(o['state'] not in ('UNSENT', 'SHADOW') for o in results):
            self._record_book_skew_diag('taker', pair['instruments'], pair['last_books'], 'dispatched_ok')
        if (item is not None or ws_legs or sentinel) and len(results) == 2 and all(o['state'] == 'UNSENT' for o in results):
            self.store.skip(identity, pair.get('release_rejection', pair.get('send_rejection', 'open_gate_changed')),
                            stage='release' if 'release_rejection' in pair else 'send', pair_id=pair['id'],
                            **pair.get('release_oi_details', {}))
            pair=self.store.get_pair(pair['id'])
            if (ws_legs or sentinel) and pair['state'] == 'OPENING':
                pair['state'] = 'SKIPPED'
                self.store.pair(pair)
        double_rejected = (sentinel and len(results) == 2 and all(
            o['state'] == 'REJECTED' and dec(o.get('filled', '0')) == 0 for o in results))
        if double_rejected and not self.live and pair.get('remaining') == ['0', '0']:
            pair.update(state='CLOSED', closed_at=self.clock())
            self.store.pair(pair)
            return pair
        if not self.live and pair['state'] != 'SKIPPED':
            pair['state']='SHADOW'
            self.store.pair(pair)
            return pair
        if pair['state'] != 'SKIPPED':
            self.refresh_pair(pair)
        if self.store.meta('state')=='HALTING':
            self.flatten_all('account_equity_drop')
            return pair
        if self.store.meta('flatten_requested'):
            self.flatten_all('margin_ratio')
            return pair
        if pair['state'] == 'SKIPPED':
            return pair
        if any(o['state']=='UNKNOWN' for o in results):
            self.alert('unknown_order')
        else:
            self.balance(pair)
        if double_rejected and pair.get('remaining') == ['0', '0']:
            return dict(pair, w7_double_rejected=True)
        return pair

    def _commit_watch_open(self, item, pair, instruments, fees):
        """行情请求结束后再核验账户与本地快照；仓位和触发关联一起提交。"""
        values = pair['config_at_open']['values']
        account_version = self.account_cache.version
        self.check_new_risk(values)
        if not self.can_open():
            raise ValueError('open_gate_changed')
        prewrite_err = None
        with self.store.transaction():
            txn_start = getattr(getattr(self.store, 'db', None), 'total_changes', None)
            try:
                if self.account_cache.version != account_version:
                    raise ValueError('open_gate_changed')
                self.check_send_config(pair, instruments)
                active = self.store.pairs(active=True)
                if len(active) >= min(3, values['max_open_pairs']) or any(p['base'] == pair['base'] for p in active):
                    raise ValueError('position_limit')
                self.check_cached_volumes(instruments, values)
                if self.fees_for(instruments) != fees:
                    raise ValueError('fees_changed')
                limits = self.opening_limits.restricted(values)
                self._check_funding(limits, pair['funding'], values=values, now=self.clock(),
                                    instruments=instruments,
                                    allow_favorable=(pair.get('optw3_funding_grant') is not None), record_diag=False)
                exposure = self.limits.exposure(self.account_cache.read())
                planned = dec(pair['fill']['quantity']) * sum(map(dec, pair['fill']['limits']))
                if exposure + planned > min(self.limits.total, dec(values['max_total_open_usd'])):
                    raise ValueError('total_notional_limit')
                now = self.clock()
                for leg in pair['sizing']['oi_legs_used']:
                    if not 0 <= dec(now) - dec(pair['open_interests'][leg]['at']) <= 300:
                        raise AdmissionError('oi_missing')
                if any(not 0 <= now-row['captured_at'] <= 300
                       or dec(row['next'])-dec(now) < open_buffer_seconds(row) for row in pair['funding']):
                    raise AdmissionError('funding_unknown_or_near')
                limits.books(pair['last_books'], now)
                if (self._current_pause_epoch() != item.pause_epoch or self._last_stop_mtime_ns is not None
                        or self.store.meta('state') in ('HALTING', 'HALTED') or self.clock() >= item.expires_at):
                    raise ValueError('open_gate_changed')
            except Exception as exc:
                if txn_start is not None and self.store.db.total_changes == txn_start:
                    prewrite_err = exc
                else:
                    raise
            if prewrite_err is None:
                self.store.pair(pair)
                self.store.complete_watch_open(item.trigger_id, pair['id'])
        if prewrite_err is not None:
            raise prewrite_err

    def new_intent(self,pair,leg,quantity,price,reduce,estimate=None):
        i=Instrument.load(pair['instruments'][leg])
        side=('sell' if leg==0 else 'buy') if reduce else ('buy' if leg==0 else 'sell')
        return dict(cid='ce-'+uuid.uuid4().hex[:29],pair_id=pair['id'],leg=leg,instrument=i.dump(),
                    side=side,position_side='long' if leg==0 else 'short',quantity=str(dec(quantity)/i.multiplier),price=str(dec(price)*i.multiplier),
                    reduce_only=reduce,created_at=self.clock(),estimate=(str(dec(estimate)*i.multiplier) if estimate is not None else None)
                    if reduce else str(dec(pair['fill']['buy' if leg==0 else 'sell']['vwap'])*i.multiplier))

    def _record_ws_write(self, pair, orders):
        if pair.get('source') == 'ws':
            stamps = [o['sent_ms'] for o in orders if o.get('sent_ms') is not None]
            if stamps:
                self.ws_latency['local_receipt_to_write'].append(max(stamps) - pair['received_at'] * 1000)

    def _claim_ws(self, identity, context):
        duplicate = False
        with self.store.transaction():
            if not self.store.claim(identity, context):
                duplicate = True
            else:
                self.store.event('TRIGGER', dict(id=identity, **context))
        if duplicate:
            raise AdmissionError('duplicate_trigger')

    def _open_maker_pair(self, identity, base, instruments, books, quote, funding, turnovers, evidence, config, *,
                         item=None, context=None, claim_ws=None, baseline_hint=None):
        values, reservation = config['values'], dict(quote['reservation'])
        if quote.get('optw3_funding_grant') is not None:
            reservation['optw3_funding_grant'] = deepcopy(quote['optw3_funding_grant'])
        leg = reservation['maker_leg']
        fees = quote['taker_fees']
        fill = dict(quote, buy=dict(vwap=quote['limits'][0]), sell=dict(vwap=quote['limits'][1]),
                    fee_a=fees[0], fee_b=fees[1], convergence_fraction=values['convergence_fraction'])
        send_stages = getattr(self, '_ws_maker_send_stages_ms', None)
        with self._opening_inflight():
            # 在持有 executor.lock 与写事务之前预热并先验单合约冷却，确保事务内复查命中 O(1) 缓存且锁外完成潜在重放。
            self._check_instrument_cooldowns(instruments)
            prewrite_err = None
            t_enter = time.monotonic()
            t_locked = t_checked = None
            with self.executor.lock, self.store.transaction(), self._pair_read_context():
                t_locked = time.monotonic()
                txn_start = getattr(getattr(self.store, 'db', None), 'total_changes', None)
                try:
                    now = self.clock()
                    active = self.store.pairs(active=True)
                    if (not self.can_open() or self.settings.read() != config or len(active) >= min(3, values['max_open_pairs'])
                            or any(p['base'] == base for p in active)):
                        raise ValueError('open_gate_changed')
                    self._check_instrument_cooldowns(instruments, now, allow_replay=False)
                    epoch = self._current_pause_epoch()
                    if item and (epoch != item.pause_epoch or now >= item.expires_at):
                        raise ValueError('open_gate_changed')
                    used_fast_anchor = False
                    if self.live:
                        pctx_mk = active_pair_read_ctx(self.store)
                        if pctx_mk is not None and self._fast_income_readonly_guard_ok(ignore_flag=True)[0]:
                            snap_mk = pctx_mk.get_snapshot(self.account_cache)
                            if snap_mk is None:
                                snap_mk = self.account_cache.read_readonly()
                            anchor = pctx_mk.get_program_proof(self.store, snap_mk, now, readonly=True)
                            used_fast_anchor = True
                        elif fast_income_readonly_enabled():
                            s2_ok, s2_reason = self._fast_income_readonly_guard_ok()
                            if s2_ok:
                                record_fast_path('s2_income_ro', 'hit')
                                anchor = require_program_proof(self.store, self.account_cache.read_readonly(), now, readonly=True)
                                used_fast_anchor = True
                            else:
                                record_fast_path('s2_income_ro', f'fallback.{s2_reason}')
                                anchor = require_program_proof(self.store, self.account_cache.read(), now)
                        else:
                            anchor = require_program_proof(self.store, self.account_cache.read(), now)
                    else:
                        anchor = self.store.meta('external_income')
                    if instruments[0].spec.quote != instruments[1].spec.quote:
                        # 跨币种 maker 入场必原子持久化已核验的交易级 FX 证据，便于 /positions 与 /trades 重建入场价差。
                        if fill.get('fx_band') is not None:
                            fill['fx_band'] = deepcopy(require_trading_fx(fill['fx_band'], now, coin='USDC'))
                        else:
                            fill['fx_band'] = deepcopy(self._trading_fx_band(instruments, now))
                    ttl = float(values['maker_ttl_seconds'])
                    if context and context.get('w7_source') == 'sentinel':
                        ttl = min(ttl, 12)
                    expires_at = now + ttl
                    if quote.get('optw3_funding_grant') is not None:
                        stress_raw = values.get('funding_stress_seconds')
                        stress_eff = max(600, stress_raw if type(stress_raw) is int else 0)
                        f_deadline = min(float(row['next']) for row in funding) - 7200.0 - float(stress_eff)
                        expires_at = min(expires_at, f_deadline)
                        if expires_at <= now:
                            raise ValueError('open_gate_changed')
                    if context and context.get('w7_source') == 'sentinel':
                        self._w7_final_gate(context, books, values, bundle=self._w7_opening_bundles.get(identity), funding=funding)
                    if claim_ws is not None:
                        self._claim_ws(*claim_ws)
                except Exception as exc:
                    if txn_start is not None and self.store.db.total_changes == txn_start:
                        prewrite_err = exc
                    else:
                        raise
                t_checked = time.monotonic()
                if prewrite_err is None:
                    pair = dict(id=uuid.uuid4().hex, trigger_id=identity, base=base, state='OPENING', opened_at=now,
                                entry_mode='maker_taker', maker_phase='POST_SENT', maker_reservation=reservation,
                                certified_proof_anchor=(_clone_json_tree(anchor)
                                                        if (used_fast_anchor and isinstance(anchor, (dict, FrozenDict)))
                                                        else deepcopy(anchor)), expires_at=expires_at,
                                watch_pause_epoch=epoch, baseline_at_open=quote['baseline_bps'], excess_at_open=quote['excess_bps'],
                                open_book_skew_ms=float(book_skew_ms(books)), close_book_skew_ms=None, outlier_at_open=evidence,
                                instruments=[i.dump() for i in instruments], fill=fill, funding=funding,
                                funding_exit_deadline=float(earliest_exit_deadline(funding)), turnovers=turnovers,
                                config_at_open=config, sizing=quote['sizing'], open_interests=quote['open_interests'],
                                remaining=['0','0'], last_books=[b.to_dict() for b in books], last_good=[b.received_at for b in books],
                                next_track=now+3, single_failure=False, repair_attempts=0, round=0, H_filled='0', hedge_attempts=0,
                                **(context or {}))
                    if quote.get('optw3_funding_grant') is not None:
                        pair['optw3_funding_grant'] = deepcopy(quote['optw3_funding_grant'])
                        self._record_optw3_diag('live_rescued:favorable_funding')
                    maker_aster_bucket = self._aster_bucket(instruments, turnovers)
                    if maker_aster_bucket is not None:
                        self.aster_volume_buckets['attempted:' + maker_aster_bucket] += 1
                    self._record_book_skew_diag('maker', instruments, books, 'review_pass')
                    intent = dict(self.new_intent(pair, leg, quote['quantity'], quote['maker_price'], False),
                                  role='maker_open', time_in_force='POC')
                    pair['maker_cid'] = intent['cid']
                    self.store.pair(pair)
                    self.executor.prepare(intent)
                    if item:
                        self.store.complete_watch_open(identity, pair['id'])
            t_committed = time.monotonic()
            if send_stages is not None and t_locked is not None and t_checked is not None:
                send_stages['lock_wait'].append((t_locked - t_enter) * 1000.0)
                send_stages['prewrite_checks'].append((t_checked - t_locked) * 1000.0)
                if prewrite_err is None:
                    send_stages['intent_commit'].append((t_committed - t_checked) * 1000.0)
            if prewrite_err is not None:
                raise prewrite_err
            if item:
                self._watch.pop(item.key, None)
            maker_reject = {}
            _reject_reason = self._sanitize_reject_reason
            def authorize(order):
                t_auth = time.monotonic()
                prewal_on = maker_prewal_release_enabled()
                try:
                    current = self.store.get_pair(pair['id']) or {}
                    if (current.get('maker_phase') != 'POST_SENT' or current.get('state') != 'OPENING'
                            or current.get('maker_cid') != order['cid'] or current.get('maker_reservation') != reservation):
                        raise ValueError('open_gate_changed')
                    self._check_watch_epoch(pair)
                    self.check_send_config(pair, instruments)
                    self._check_instrument_cooldowns(instruments, allow_replay=False)
                    self.check_cached_volumes(instruments, values)
                    cache = getattr(self, 'account_cache', None)
                    ver0 = (cache.version
                            if prewal_on and isinstance(cache, SnapshotCache)
                            else None)
                    with self._pair_read_context():
                        self.check_order(order)
                        now_oi = self.clock()
                        check_gate_send_oi(instruments, pair['open_interests'], now_oi, 'send', bounded_oi_failures)
                        stale_oi = [n for n in {idx for idx, inst in enumerate(instruments) if is_oi_routed(inst.market)}
                                    | set(pair['sizing']['oi_legs_used'])
                                    if not 0 <= dec(now_oi) - dec(pair['open_interests'][n]['at']) <= 300]
                        if stale_oi:
                            raise oi_missing_error(instruments, sorted(stale_oi), 'send', 'not_used_by_sizing')
                        if not self._can_open({order['cid']}, reserved_pair=pair['id']):
                            raise ValueError('open_gate_changed')
                    sentinel = pair.get('w7_source') == 'sentinel'
                    run_prewal = (
                        prewal_on
                        and method_unhooked(self, '_maker_release', _ORIG_ENGINE_MAKER_RELEASE)
                    )
                    pre_used_books = None
                    pre_prepared = None
                    pre_token = None
                    pre_ws_session = None
                    pre_phase3_version = None
                    if run_prewal:
                        try:
                            if self.clock() >= pair['expires_at'] or item and self.clock() >= item.expires_at:
                                raise ValueError('open_gate_changed')
                            rel_opts = {'baseline_hint': baseline_hint} if baseline_hint is not None else {}
                            tok_box = []
                            pre_used_books = self._maker_release(
                                pair, order, instruments, books, _token_out=tok_box, **rel_opts
                            )
                            if tok_box:
                                pre_token = tok_box[0]
                                pre_ws_session = getattr(self, 'ws_session', None)
                                pre_phase3_version = getattr(self, 'phase3_version', None)
                            if sentinel:
                                pre_prepared = self._w7_final_gate_prepare(pair, pre_used_books, values, posting=True)
                        except Exception as error:
                            maker_reject['stage'] = 'release'
                            maker_reject['reason'] = _reject_reason(error)
                            maker_reject['prewal'] = True
                            raise
                    def release():
                        t_rel = time.monotonic()
                        try:
                            if not prewal_on:
                                self.check_order(order)
                                if self.clock() >= pair['expires_at'] or item and self.clock() >= item.expires_at:
                                    raise ValueError('open_gate_changed')
                                rel_opts = ({'baseline_hint': baseline_hint}
                                            if baseline_hint is not None
                                            and 'baseline_hint' in inspect.signature(self._maker_release).parameters
                                            else {})
                                used_books = self._maker_release(pair, order, instruments, books, **rel_opts)
                                # _maker_release 读盘/费率后复核账户快照 10s TTL、停机状态、订单限额，并在退出 SQLite 快照后纯内存复核最终时钟下的所有截止线。
                                snap_post = self.account_cache.read()
                                if self.store.meta('account_snapshot_error') or self.stops or self._maker_stopped(pair):
                                    raise ValueError('open_gate_changed')
                                self.limits.check_order(order)
                                sentinel_off = pair.get('w7_source') == 'sentinel'
                                if sentinel_off or getattr(getattr(self, 'settings', None), 'ceilings', None):
                                    self._check_open_config(config)
                                prepared = None
                                if sentinel_off:
                                    prepared = self._w7_final_gate_prepare(pair, used_books, values, posting=True)
                                final_now = self.clock()
                                if final_now >= pair['expires_at'] or item and final_now >= item.expires_at:
                                    raise ValueError('open_gate_changed')
                                if sentinel_off and (not isinstance(snap_post, dict) or 'captured_at' not in snap_post):
                                    raise ValueError('account_snapshot_stale')
                                if isinstance(snap_post, dict) and 'captured_at' in snap_post:
                                    cap_at = snap_post.get('captured_at')
                                    if cap_at is None or isinstance(cap_at, bool) or not (0 <= dec(final_now) - dec(cap_at) <= 10):
                                        raise ValueError('account_snapshot_stale')
                                if hasattr(self.limits, 'recheck_open_ttl'):
                                    self.limits.recheck_open_ttl(order['cid'], final_now)
                                if any(row.get('history_ok') is not True
                                       or not (0 <= dec(final_now) - dec(row['captured_at']) < dec(self._funding_ttl))
                                       or dec(row['next']) - dec(final_now) < open_buffer_seconds(row)
                                       for row in pair['funding']):
                                    raise ValueError('open_gate_changed')
                                if pair.get('optw3_funding_grant') is not None and not favorable_settlement_horizon_ok(
                                        pair['funding'], final_now, values.get('funding_stress_seconds')):
                                    raise ValueError('open_gate_changed')
                                self.opening_limits.restricted(pair['config_at_open']['values']).books(
                                    used_books, final_now, send=True
                                )
                                if prepared is not None:
                                    self._w7_final_gate_memory(pair, used_books, values, *prepared, final_now, posting=True)
                                return
                            cache = getattr(self, 'account_cache', None)
                            limits_obj = getattr(self, 'limits', None)
                            use_ro_snap = (
                                isinstance(cache, SnapshotCache)
                                and method_unhooked(cache, 'read', _ORIG_SNAPSHOT_CACHE_READ)
                                and method_unhooked(cache, 'read_readonly', _ORIG_SNAPSHOT_CACHE_READ_READONLY)
                            )
                            if run_prewal:
                                if use_ro_snap:
                                    with cache.lock:
                                        snap_post = cache.read_readonly()
                                        cap_at_post = (
                                            snap_post['captured_at']
                                            if isinstance(snap_post, Mapping) and 'captured_at' in snap_post
                                            else cache.at
                                        )
                                else:
                                    snap_post = self.account_cache.read()
                                if self.store.meta('account_snapshot_error') or self.stops or self._maker_stopped(pair):
                                    raise ValueError('open_gate_changed')
                                if self.clock() >= pair['expires_at'] or item and self.clock() >= item.expires_at:
                                    raise ValueError('open_gate_changed')
                                self._check_watch_epoch(pair)
                                if sentinel or getattr(getattr(self, 'settings', None), 'ceilings', None):
                                    self._check_open_config(config)
                                used_books = pre_used_books
                                prepared = pre_prepared
                                ws_legs_post = self._ws_legs_for(pair, instruments)
                                token_same = False
                                if (pre_token is not None
                                        and len(ws_legs_post) == len(instruments)
                                        and self._runtime_current()
                                        and getattr(self, 'ws_session', None) == pre_ws_session
                                        and getattr(self, 'phase3_version', None) == pre_phase3_version
                                        and pair.get('ws_epochs') is not None):
                                    lim_post = self.opening_limits.restricted(values)
                                    allow_fav = pair.get('optw3_funding_grant') is not None
                                    pre_read_funding = self._release_funding(
                                        pair, instruments, lim_post, allow_favorable=allow_fav,
                                    )
                                    if pre_read_funding == pair['funding']:
                                        _, post_token = self._ws_snapshot(
                                            ws_legs_post,
                                            lim_post,
                                            pair.get('ws_epochs'),
                                            build_books=False,
                                        )
                                        if post_token == pre_token:
                                            # 读盘口期间若 funding 发生刷新/恶化，必须立即 fail-closed 撤单。
                                            self._release_funding(
                                                pair, instruments, lim_post,
                                                expected=pair['funding'], allow_favorable=allow_fav,
                                            )
                                            token_same = True
                                if not token_same:
                                    if self.clock() >= pair['expires_at'] or item and self.clock() >= item.expires_at:
                                        raise ValueError('open_gate_changed')
                                    rel_opts = {'baseline_hint': baseline_hint} if baseline_hint is not None else {}
                                    used_books = self._maker_release(pair, order, instruments, books, **rel_opts)
                                    if sentinel:
                                        prepared = self._w7_final_gate_prepare(pair, used_books, values, posting=True)
                                dedup_check_order = (
                                    ver0 is not None
                                    and method_unhooked(self, 'check_order', _ORIG_ENGINE_CHECK_ORDER)
                                    and isinstance(limits_obj, HardLimits)
                                    and method_unhooked(limits_obj, 'check_order', _ORIG_HARD_LIMITS_CHECK_ORDER)
                                    and isinstance(cache, SnapshotCache)
                                    and method_unhooked(cache, 'read', _ORIG_SNAPSHOT_CACHE_READ)
                                    and getattr(limits_obj.snapshot, '__self__', None) is cache
                                    and cache.version == ver0
                                )
                                if not dedup_check_order:
                                    self.check_order(order)
                                    self.limits.check_order(order)
                            else:
                                dedup_check_order = (
                                    ver0 is not None
                                    and method_unhooked(self, 'check_order', _ORIG_ENGINE_CHECK_ORDER)
                                    and isinstance(limits_obj, HardLimits)
                                    and method_unhooked(limits_obj, 'check_order', _ORIG_HARD_LIMITS_CHECK_ORDER)
                                    and isinstance(cache, SnapshotCache)
                                    and method_unhooked(cache, 'read', _ORIG_SNAPSHOT_CACHE_READ)
                                    and getattr(limits_obj.snapshot, '__self__', None) is cache
                                    and cache.version == ver0
                                )
                                if not dedup_check_order:
                                    self.check_order(order)
                                if self.clock() >= pair['expires_at'] or item and self.clock() >= item.expires_at:
                                    raise ValueError('open_gate_changed')
                                rel_opts = ({'baseline_hint': baseline_hint}
                                            if baseline_hint is not None
                                            and 'baseline_hint' in inspect.signature(self._maker_release).parameters
                                            else {})
                                used_books = self._maker_release(pair, order, instruments, books, **rel_opts)
                                if use_ro_snap:
                                    with cache.lock:
                                        snap_post = cache.read_readonly()
                                        cap_at_post = (
                                            snap_post['captured_at']
                                            if isinstance(snap_post, Mapping) and 'captured_at' in snap_post
                                            else cache.at
                                        )
                                else:
                                    snap_post = self.account_cache.read()
                                if self.store.meta('account_snapshot_error') or self.stops or self._maker_stopped(pair):
                                    raise ValueError('open_gate_changed')
                                if not dedup_check_order:
                                    self.limits.check_order(order)
                                elif cache.version != ver0:
                                    self.check_order(order)
                                if sentinel or getattr(getattr(self, 'settings', None), 'ceilings', None):
                                    self._check_open_config(config)
                                prepared = None
                                if sentinel:
                                    prepared = self._w7_final_gate_prepare(pair, used_books, values, posting=True)
                            final_now = self.clock()
                            if final_now >= pair['expires_at'] or item and final_now >= item.expires_at:
                                raise ValueError('open_gate_changed')
                            if use_ro_snap:
                                if cap_at_post is None or isinstance(cap_at_post, bool) or not (0 <= dec(final_now) - dec(cap_at_post) <= 10):
                                    raise ValueError('account_snapshot_stale')
                            else:
                                if sentinel and (not isinstance(snap_post, dict) or 'captured_at' not in snap_post):
                                    raise ValueError('account_snapshot_stale')
                                if isinstance(snap_post, dict) and 'captured_at' in snap_post:
                                    cap_at = snap_post.get('captured_at')
                                    if cap_at is None or isinstance(cap_at, bool) or not (0 <= dec(final_now) - dec(cap_at) <= 10):
                                        raise ValueError('account_snapshot_stale')
                            if hasattr(self.limits, 'recheck_open_ttl'):
                                self.limits.recheck_open_ttl(order['cid'], final_now)
                            if any(row.get('history_ok') is not True
                                   or not (0 <= dec(final_now) - dec(row['captured_at']) < dec(self._funding_ttl))
                                   or dec(row['next']) - dec(final_now) < open_buffer_seconds(row)
                                   for row in pair['funding']):
                                raise ValueError('open_gate_changed')
                            if pair.get('optw3_funding_grant') is not None and not favorable_settlement_horizon_ok(
                                    pair['funding'], final_now, values.get('funding_stress_seconds')):
                                raise ValueError('open_gate_changed')
                            self.opening_limits.restricted(pair['config_at_open']['values']).books(
                                used_books, final_now, send=True
                            )
                            if prepared is not None:
                                self._w7_final_gate_memory(pair, used_books, values, *prepared, final_now, posting=True)
                        except Exception as error:
                            maker_reject['stage'] = 'release'
                            maker_reject['reason'] = _reject_reason(error)
                            raise
                        finally:
                            if send_stages is not None:
                                send_stages['release'].append((time.monotonic() - t_rel) * 1000.0)
                    return release
                except Exception as error:
                    if 'reason' not in maker_reject:
                        maker_reject['stage'] = 'send'
                        maker_reject['reason'] = _reject_reason(error)
                    raise
                finally:
                    if send_stages is not None:
                        send_stages['authorize'].append((time.monotonic() - t_auth) * 1000.0)
            t_exec = time.monotonic()
            order = self.executor.execute_maker_open(intent, authorize_send=authorize)
            if send_stages is not None:
                send_stages['total_execute'].append((time.monotonic() - t_exec) * 1000.0)
        self._record_ws_write(pair, [order])
        if order['state'] in ('UNSENT','REJECTED','SHADOW'):
            if order['state'] == 'UNSENT':
                stage = maker_reject.get('stage', 'send')
                _inc_bounded(getattr(self, '_ws_funnel', None), 'maker_release_rejected' if stage == 'release' else 'maker_send_rejected')
                if maker_reject.get('prewal'):
                    _inc_bounded(getattr(self, '_ws_funnel', None), 'maker_release_prewal_rejected')
                try:
                    reason = maker_reject.get('reason', order.get('reason', 'unknown'))
                    _inc_bounded(getattr(self, '_ws_maker_unsent_reasons', None), f'{stage}:{reason}')
                    if reason in ('maker_adverse_book', 'maker_would_cross', 'book_skew', 'maker_hedge_depth'):
                        self._record_book_skew_diag('maker', instruments, pair['last_books'], 'adverse_or_limit_reject')
                except Exception:
                    pass
            elif order['state'] == 'REJECTED':
                _inc_bounded(getattr(self, '_ws_funnel', None), 'maker_post_only_rejected' if order.get('post_only_cancelled')
                             else 'maker_exchange_rejected')
            pair.update(maker_phase='DONE', state={'UNSENT':'SKIPPED','REJECTED':'CLOSED','SHADOW':'SHADOW'}[order['state']])
            if order['state'] == 'UNSENT' and 'reason' in maker_reject:
                pair['release_rejection' if maker_reject['stage'] == 'release' else 'send_rejection'] = maker_reject['reason']
            if order['state'] == 'REJECTED':
                pair.update(exit_reason='post_only_rejected' if order.get('post_only_cancelled') else 'maker_rejected',
                            closed_at=self.clock())
        elif order['state'] == 'ACK':
            self._record_book_skew_diag('maker', instruments, pair['last_books'], 'dispatched_ok')
            pair.update(maker_phase='RESTING', last_hedge_book_at=self.clock())
            _inc_bounded(getattr(self, '_ws_funnel', None), 'maker_resting')
            self._maker_resting_at = (pair['id'], pair['last_hedge_book_at'])
            self._reset_stale_order_gen(pair)
            self._register_resting(pair, initial=True)
        else:
            if order['state'] in ('TERMINAL', 'UNKNOWN'):
                self._record_book_skew_diag('maker', instruments, pair['last_books'], 'dispatched_ok')
            pair['maker_phase'] = 'RECOVERY'
            self.alert('unknown_order')
        with self.store.lock:
            current = self.store.get_pair(pair['id']) or {}
            for name in ('manual_close_requested', 'manual_close_request_id', 'manual_close_requested_at',
                         'manual_close_allow_close_position_api', 'exit_reason'):
                if name in current:
                    pair[name] = current[name]
            self.store.pair(pair)
        if order['state'] == 'REJECTED':
            self._reconcile_maker_done(pair)
        return pair

    @staticmethod
    def _clamp_favorable_maker_expiry(pair, values, now):
        if pair.get('optw3_funding_grant') is None:
            return False
        stress_raw = values.get('funding_stress_seconds') if isinstance(values, dict) else None
        stress_eff = max(600, stress_raw if type(stress_raw) is int else 0)
        try:
            f_deadline = min(float(row['next']) for row in pair['funding']) - 7200.0 - float(stress_eff)
        except (KeyError, TypeError, ValueError):
            raise ValueError('open_gate_changed') from None
        tightened = False
        if f_deadline < pair['expires_at']:
            pair['expires_at'] = f_deadline
            tightened = True
        if pair['expires_at'] <= now:
            raise ValueError('open_gate_changed')
        return tightened

    def _maker_release(self, pair, order, instruments, books, *, live_rest_meta=None, baseline_hint=None, _token_out=None):
        if self._maker_stopped(pair):
            raise ValueError('open_gate_changed')
        reservation = pair['maker_reservation']
        posting = order['role'] == 'maker_open'
        values = pair['config_at_open']['values']
        limits = self.opening_limits.restricted(values)
        baseline = dec(pair['baseline_at_open'])
        if posting:
            check_open_excluded_exchanges(instruments)
            self._check_instrument_cooldowns(instruments, allow_replay=False)
            req_opts = dict(persist_unchanged=False)
            if pair.get('w7_source') == 'sentinel':
                req_opts['read_only'] = True
            if (baseline_hint is not None
                    and method_unhooked(self, '_require_pair_baseline', _ORIG_ENGINE_REQUIRE_PAIR_BASELINE)):
                req_opts['baseline_hint'] = baseline_hint
            state = self._require_pair_baseline(pair['base'], instruments, **req_opts)
            limits.flat(state)
        has_f_grant = pair.get('optw3_funding_grant') is not None
        crypto_rel_ok = self._optw3_cex_crypto_eligible(instruments)
        allow_fav_release = (has_f_grant and crypto_rel_ok) if posting else True
        used_live_rest_hedge = False
        causal_retry_active = False
        causal_wm = None
        if not posting:
            causal_retry_active, causal_wm = self._active_hedge_retry_watermark(
                pair, instruments[reservation['hedge_leg']])
        if posting:
            if (_token_out is not None
                    and method_unhooked(self, '_ws_pair_books', _ORIG_ENGINE_WS_PAIR_BOOKS)
                    and method_unhooked(self, '_ws_pair_books_with_token', _ORIG_ENGINE_WS_PAIR_BOOKS_WITH_TOKEN)):
                latest, tok = self._ws_pair_books_with_token(
                    pair, instruments, limits,
                    hedge_leg=None, allow_favorable=allow_fav_release)
                if tok is not None and len(tok.epochs) == len(instruments):
                    _token_out.append(tok)
            else:
                latest = self._ws_pair_books(pair, instruments, limits,
                                             hedge_leg=None, allow_favorable=allow_fav_release)
        else:
            h_leg = reservation['hedge_leg']
            ws_release_err = None
            latest = None
            try:
                if causal_retry_active:
                    latest, _ = self._ws_pair_books_with_token(
                        pair, instruments, limits,
                        hedge_leg=h_leg, allow_favorable=allow_fav_release,
                        token_validator=lambda bk, tok: self._ws_token_satisfies_retry_watermark(
                            pair, instruments[h_leg], bk, tok, causal_wm))
                else:
                    latest = self._ws_pair_books(pair, instruments, limits,
                                                 hedge_leg=h_leg,
                                                 allow_favorable=allow_fav_release)
            except AdmissionError as ws_err:
                ws_release_err = ws_err
            if ws_release_err is not None:
                is_causal_meta = (
                    causal_retry_active
                    and isinstance(live_rest_meta, dict)
                    and live_rest_meta.get('causal_retry') is True
                )
                if (ws_release_err.reason != 'book_stale'
                        or (not is_causal_meta and _safe_stale_prefetch_mode() != 'live')
                        or books[h_leg] is None
                        or live_rest_meta is None):
                    raise ws_release_err
                ok_ws, _, ws_r = self._validate_live_rest_meta(
                    pair, instruments[h_leg], books[h_leg], live_rest_meta,
                    self.clock(), limits.book_age_seconds,
                    allow_ws_fresh=is_causal_meta, causal_retry=is_causal_meta)
                if not ok_ws:
                    if ws_r == 'fault_ver_changed':
                        raise ValueError('maker_adverse_book') from None
                    if ws_r in ('book_epoch', 'ws_session_or_phase3_mismatch', 'integrity_fault', 'provenance_mismatch'):
                        raise AdmissionError('book_epoch') from None
                    raise ws_release_err
                funding = self._release_funding(pair, instruments, limits,
                                                allow_grant=True, allow_favorable=allow_fav_release)
                pair['funding'] = self._release_funding(pair, instruments, limits, expected=funding,
                                                        allow_grant=True, allow_favorable=allow_fav_release)
                latest = None
                used_live_rest_hedge = True
        if latest is not None:
            if posting:
                books = latest
            else:
                # 对冲放行仅替换对冲腿 WS 盘口，绝不用陈旧 pair['last_books'] 覆盖已显式置空的 Maker 盘口。
                h_leg = reservation['hedge_leg']
                merged_books = list(books)
                merged_books[h_leg] = latest[h_leg]
                books = merged_books
        elif not used_live_rest_hedge:
            pair['funding'] = self._release_funding(pair, instruments, limits,
                                                    allow_grant=not posting, allow_favorable=allow_fav_release)
        now = self.clock()
        expiry_tightened = False
        if posting and has_f_grant:
            expiry_tightened = self._clamp_favorable_maker_expiry(pair, values, now)
        fx_band = self._trading_fx_band(instruments, now)
        if posting:
            maker.check_open_tick_bps(instruments, books)
            effective, _, _ = self._top_pricing(instruments, books, state, values, limits, now, fx_band=fx_band)
            if effective > baseline:
                raise ValueError('baseline_changed')
        m = reservation['maker_leg']
        fees = self.fees_for(instruments, now)
        rates = self.maker_fees_for(instruments, now)
        if instruments[m].market.key not in rates:
            raise ValueError('send_fees_missing')
        rate = max(dec(0), dec(rates[instruments[m].market.key]))
        if (posting and (fees != pair['fill']['taker_fees'] or rate != dec(reservation['maker_fee_rate']))
                or not posting and dec(fees[1-m]) > dec(reservation['hedge_fee_rate'])):
            raise ValueError('open_gate_changed')
        extra_kwargs = {}
        if fx_band is not None:
            extra_kwargs['fx_band'] = fx_band
        is_emergency_hedge = False
        if not posting:
            order_px_common = dec(order['price']) / instruments[order['leg']].multiplier
            if order_px_common != dec(reservation['hedge_limit_price']):
                is_emergency_hedge = True
                maker_row = self.executor.order(pair['maker_cid']) or {}
                raw_fill_px = maker_row.get('vwap') or maker_row.get('average_price')
                if raw_fill_px is not None and not isinstance(raw_fill_px, bool):
                    try:
                        extra_kwargs['maker_fill_price'] = dec(raw_fill_px) / instruments[m].multiplier
                    except (TypeError, ValueError, ArithmeticError):
                        pass
        # 费率与盘口读取之后重新取时，防止读费率耗时让盘口/FX 跨过 1 秒年龄红线。
        edge_now = self.clock()
        leg_limit = getattr(getattr(self, 'limits', None), 'leg', None)
        funding_ttl_val = getattr(self, '_funding_ttl', None)
        if leg_limit is not None:
            extra_kwargs.update(_supported_options(maker.release_edge, max_leg_usd=leg_limit))
        if funding_ttl_val is not None:
            extra_kwargs.update(_supported_options(maker.release_edge, funding_ttl=funding_ttl_val))
        if not posting and pair.get('optw3_funding_grant') is not None:
            extra_kwargs.update(_supported_options(maker.release_edge, funding_grant=pair.get('optw3_funding_grant')))
        extra_kwargs.update(_supported_options(maker.release_edge, verified_crypto=crypto_rel_ok))
        if posting:
            extra_kwargs.update(_supported_options(maker.release_edge, allow_favorable=allow_fav_release))
        excess = maker.release_edge(reservation, books, order, instruments, fees, rate, pair['funding'],
                                    baseline, values, limits, edge_now, **extra_kwargs)
        if posting:
            ref_snap = self.reference_snapshot(instruments)
            out_now = self.clock()
            allow_rescue = not has_f_grant
            release_sync_cache = {}
            peer_opts = self._w7_peer_options(pair)
            rel_opts = self._outlier_release_opts(pair)
            release_ev = self._check_outlier(limits, instruments, books, ref_snap, excess, out_now, fx_band=fx_band,
                                             allow_optw3_rescue=allow_rescue, _sync_cache=release_sync_cache,
                                             allow_shadow_diag=False, **rel_opts, **peer_opts)
            # 放行时刻按最新盘口重算未扣缓冲的原始价差超额，同步双检单所异常贡献，绑定同一份实时参考快照。
            h_leg = reservation['hedge_leg']
            h_qty = dec(order['quantity']) * instruments[m].multiplier
            h_book = maker.book_dict(books[h_leg])
            h_levels = maker._levels(h_book['bids' if h_leg else 'asks'], bids=bool(h_leg))
            deepest_raw = dec(walk(h_levels, quantity=h_qty)['deepest'])
            _, pricing_bounds, _, _ = maker._maker_fx_factors(instruments, fx_band, edge_now, values)
            (l_0, h_0), (l_1, _) = pricing_bounds
            maker_px = dec(reservation['maker_price'])
            buy_raw, sell_raw = (deepest_raw, maker_px) if m else (maker_px, deepest_raw)
            raw_excess = (sell_raw * l_1 / (buy_raw * h_0) - 1) * 10000 - baseline
            if raw_excess > excess:
                raw_rel_ev = self._check_outlier(limits, instruments, books, ref_snap, raw_excess, out_now, fx_band=fx_band,
                                                 allow_optw3_rescue=allow_rescue, record_diag=False,
                                                 _sync_cache=release_sync_cache, allow_shadow_diag=False,
                                                 **rel_opts, **peer_opts)
                if _evidence_uses_outlier_rescue(raw_rel_ev) and not _evidence_uses_outlier_rescue(release_ev):
                    release_ev = dict(release_ev, optw3_rule=raw_rel_ev['optw3_rule'],
                                      optw3_subreason=raw_rel_ev.get('optw3_subreason'))
                    if raw_rel_ev.get('excluded_ref_pruned'):
                        release_ev['excluded_ref_pruned'] = list(raw_rel_ev['excluded_ref_pruned'])
            if isinstance(release_ev, dict):
                self._check_outlier_release_binding(pair, release_ev)
                open_ev = pair.get('outlier_at_open')
                open_rule = open_ev.get('optw3_rule') if isinstance(open_ev, dict) else None
                bound_outlier = pair.get('ws_sync_3v_bound_outlier') or (
                    open_ev.get('outlier_exchange') if isinstance(open_ev, dict) else None
                )
                if (bool(pair.get('ws_sync_3v_bound_outlier'))
                        or open_rule == 'ws_sync_3v'
                        or release_ev.get('optw3_rule') == 'ws_sync_3v'):
                    if (not isinstance(bound_outlier, str) or not bound_outlier
                            or release_ev.get('outlier_exchange') != bound_outlier):
                        raise AdmissionError('not_single_venue_outlier')
                pair['outlier_at_release'] = release_ev
            limits.books(books, self.clock(), send=True)
            self._check_gate_lag_skew(instruments, books, send=True)
        if self._maker_stopped(pair):
            raise ValueError('open_gate_changed')
        self._release_funding(pair, instruments, limits, expected=pair['funding'],
                              allow_grant=not posting, allow_favorable=allow_fav_release)
        if posting and has_f_grant:
            if self._clamp_favorable_maker_expiry(pair, values, self.clock()) or expiry_tightened:
                store = getattr(self, 'store', None)
                if store is not None and hasattr(store, 'pair'):
                    store.pair(pair)
        if not posting:
            # _release_funding 之后复核对冲与紧急减仓盘口年龄仍在红线内。
            h_leg = reservation['hedge_leg']
            h_qty = dec(order['quantity']) * instruments[h_leg].multiplier
            h_res = dict(reservation, hedge_limit_price=str(dec(order['price']) / instruments[h_leg].multiplier))
            if used_live_rest_hedge:
                # 先完成所有可能触及 DB/runtime 的完整性核验，再采样 final_book_now 做最终纯内存时间戳与版本复核。
                is_causal_final = (
                    causal_retry_active
                    and isinstance(live_rest_meta, dict)
                    and live_rest_meta.get('causal_retry') is True
                )
                ok_final_ws, final_epoch, final_ws_reason = self._validate_live_rest_meta(
                    pair, instruments[h_leg], books[h_leg], live_rest_meta,
                    self.clock(), limits.book_age_seconds,
                    allow_ws_fresh=True, causal_retry=is_causal_final)
                if not ok_final_ws:
                    if final_ws_reason == 'fault_ver_changed':
                        raise ValueError('maker_adverse_book')
                    raise AdmissionError(
                        'book_epoch'
                        if final_ws_reason in (
                            'book_epoch', 'ws_session_or_phase3_mismatch', 'integrity_fault', 'provenance_mismatch')
                        else 'book_stale'
                    )
                switched_to_ws_final = False
                if final_ws_reason == 'fresh':
                    ws_upgraded = self._try_causal_ws_upgrade(
                        pair, instruments[h_leg], limits, final_epoch,
                        causal_wm if is_causal_final else None,
                        require_causal=is_causal_final)
                    if ws_upgraded is not None:
                        books = list(books)
                        books[h_leg] = ws_upgraded
                        switched_to_ws_final = True
            else:
                switched_to_ws_final = False
            final_book_now = self.clock()
            if used_live_rest_hedge and not switched_to_ws_final:
                if not self._recheck_live_rest_meta_memory(pair, live_rest_meta, limits.book_age_seconds):
                    raise ValueError('maker_adverse_book')
            nu_final_kw = {}
            if h_leg == 1 and instruments[h_leg].spec.quote != 'USDT' and 'hedge_exec_max_usd' in reservation:
                _, _, nu_final_all, _ = maker._maker_fx_factors(instruments, fx_band, final_book_now, values)
                nu_final_kw = _supported_options(maker.require_reserved_book, notional_upper_h=nu_final_all[h_leg])
            maker.require_reserved_book(h_res, books[h_leg], h_qty, final_book_now, limits.book_age_seconds,
                                        **nu_final_kw)
            if is_emergency_hedge:
                m_book = books[m]
                if m_book is None:
                    raise ValueError('review_rejected')
                mb_dict = m_book if isinstance(m_book, dict) else m_book.to_dict()
                m_recv = dec(mb_dict['received_at'])
                m_bt = m_recv if mb_dict.get('exchange_at') is None else dec(mb_dict['exchange_at'])
                if not (0 <= dec(final_book_now) - m_recv <= limits.book_age_seconds
                        and 0 <= dec(final_book_now) - m_bt <= limits.book_age_seconds):
                    raise ValueError('review_rejected')
        if self.shutdown_requested or self.risk not in ('RUN', 'REFRESH_PENDING') or (posting and self.risk != 'RUN'):
            raise ValueError('open_gate_changed')
        if posting and pair.get('w7_source') == 'sentinel':
            self._w7_final_gate(pair, books, values, posting=True)
        elif pair.get('w7_source') == 'sentinel':
            fresh_funding, final_now = self._w7_release_guard(pair, instruments, values, limits, self.clock(), hedge=True)
            if not self._w7_funding_equivalent(fresh_funding, pair['funding']):
                raise AdmissionError('funding_unavailable')
            self._require_w7_release_funding(pair['funding'], final_now)
        return books

    def _maker_stopped(self, pair):
        return (self.risk not in ('RUN', 'REFRESH_PENDING') or self.shutdown_requested or not self._runtime_current()
                or self._observe_stop_file() or self.store.meta('state') in ('HALTING','HALTED')
                or self.store.meta('flatten_requested') or self._current_pause_epoch() != tuple(pair['watch_pause_epoch'])
                or bool(pair.get('manual_close_requested')))

    def _maker_risk_breached(self, pair):
        try:
            snap = self.account_cache.read()
            margins = snap['margins']
            if any(m is not None and dec(m) < 2 for m in margins):
                self.store.set_meta('flatten_requested', True)
            return (self.limits.check_equity(snap) or self.limits.liabilities(snap)['blocking']
                    or len(margins) != 2 or any(m is None or dec(m) < 3 for m in margins)
                    or self.store.meta('account_snapshot_error') or self.store.meta('position_mismatch')
                    or self.store.meta('daily_loss_day') == day(self.clock()) or bool(self.stops)
                    or any(o['cid'] != pair['maker_cid'] for o in self.executor.iter_orders(states=('UNKNOWN',))))
        except (ValueError, KeyError, TypeError, ArithmeticError):
            return True

    def _record_maker_dwell(self, pair, now):
        try:
            stamp = getattr(self, '_maker_resting_at', None)
            dwell = getattr(self, '_ws_maker_dwell_ms', None)
            if stamp is not None and stamp[0] == pair['id']:
                self._maker_resting_at = None
                if dwell is not None:
                    dwell.append(max(0.0, (now - stamp[1]) * 1000))
        except Exception:
            pass

    def _record_maker_transition(self, pair, previous):
        try:
            phase = pair['maker_phase']
            if previous != 'REDUCING' and phase == 'REDUCING':
                _inc_bounded(getattr(self, '_ws_funnel', None), 'maker_reduced')
            elif previous == 'HEDGE_PENDING' and phase == 'SETTLING':
                with risk_decimal_context(rounding=ROUND_FLOOR):
                    hedged = dec(pair['H_filled'])
                    if hedged > 0 and dec(pair['M_final']) - hedged == 0:
                        _inc_bounded(getattr(self, '_ws_funnel', None), 'maker_hedged')
        except Exception:
            pass

    def _cancel_maker(self, pair, row, reason):
        first_cancel = pair.get('cancel_count', 0) == 0
        if reason == 'maker_adverse_book':
            self._record_stale_order_fault(pair, False, True)
        pair.update(maker_phase='CANCEL_PENDING', cancel_reason=reason,
                    cancel_started_at=pair.get('cancel_started_at', self.clock()), cancel_count=pair.get('cancel_count',0)+1)
        self.store.pair(pair)
        if first_cancel:
            _inc_bounded(getattr(self, '_ws_maker_cancel_reasons', None), reason)
            self._record_maker_dwell(pair, pair['cancel_started_at'])
        try:
            self.executor.adapter(row).cancel(row)
        except Exception as error:
            self.executor.record_cancel_unknown(row['cid'], error, throttle_seconds=0.0)

    @staticmethod
    def _stale_order_key(pair):
        return pair['id'], str(pair.get('maker_cid') or '')

    def _effective_book_age_seconds(self, pair) -> float:
        return float(self.opening_limits.restricted(pair['config_at_open']['values']).book_age_seconds)

    def _ensure_stale_order_gen_locked(self, order_key, *, create=True):
        active = getattr(self, '_stale_prefetch_active_gen', None)
        if active is None:
            return None
        banned = getattr(self, '_stale_banned_orders', None)
        if banned is not None and order_key in banned:
            return None
        gen = active.get(order_key)
        if gen is not None or not create:
            return gen
        # 绝不淘汰活跃订单的风控状态；容量满时持久标记该订单禁止 REST 续命直至生命周期结束（fail-closed）。
        if len(active) >= 64:
            if banned is not None:
                banned.add(order_key)
            return None
        self._stale_prefetch_gen_seq = getattr(self, '_stale_prefetch_gen_seq', 0) + 1
        gen = self._stale_prefetch_gen_seq
        active[order_key] = gen
        return gen

    def _reset_stale_order_gen(self, pair):
        lock = getattr(self, '_stale_prefetch_lock', None)
        if lock is None:
            return None
        order_key = self._stale_order_key(pair)
        with lock:
            active = getattr(self, '_stale_prefetch_active_gen', None)
            if active is None:
                return None
            banned = getattr(self, '_stale_banned_orders', None)
            if banned is not None:
                banned.discard(order_key)
            old_gen = active.pop(order_key, None)
            if old_gen is not None:
                self._stale_prefetch_cache.pop(old_gen, None)
                self._stale_adverse_cache.pop(old_gen, None)
                self._stale_bridge_state.pop(old_gen, None)
                self._stale_order_faults.pop(old_gen, None)
                pending = getattr(self, '_stale_sync_pending', None)
                if pending is not None:
                    pending.pop(old_gen, None)
                sync_cnt = getattr(self, '_stale_sync_count', None)
                if sync_cnt is not None:
                    sync_cnt.pop(old_gen, None)
            if len(active) >= 64:
                if banned is not None:
                    banned.add(order_key)
                return None
            self._stale_prefetch_gen_seq = getattr(self, '_stale_prefetch_gen_seq', 0) + 1
            gen = self._stale_prefetch_gen_seq
            active[order_key] = gen
            return gen

    def _ensure_stale_order_gen(self, pair, *, create=True):
        lock = getattr(self, '_stale_prefetch_lock', None)
        if lock is None:
            return None
        order_key = self._stale_order_key(pair)
        with lock:
            return self._ensure_stale_order_gen_locked(order_key, create=create)

    def _record_stale_order_fault(self, pair, integrity_fault, adverse_fault, *, mono_now=None, expected_gen=None):
        if not (integrity_fault or adverse_fault):
            return
        lock = getattr(self, '_stale_prefetch_lock', None)
        if lock is None:
            return
        order_key = self._stale_order_key(pair)
        stamp = time.monotonic() if mono_now is None else mono_now
        with lock:
            gen = self._ensure_stale_order_gen_locked(order_key, create=True)
            if gen is None:
                banned = getattr(self, '_stale_banned_orders', None)
                if banned is not None:
                    banned.add(order_key)
                self._stale_fault_ver = getattr(self, '_stale_fault_ver', 0) + 1
                return
            if expected_gen is not None and gen != expected_gen:
                return
            slot = self._stale_order_faults.setdefault(gen, [False, False, None])
            slot[0] = slot[0] or bool(integrity_fault)
            slot[1] = slot[1] or bool(adverse_fault)
            slot[2] = stamp
            self._stale_fault_ver = getattr(self, '_stale_fault_ver', 0) + 1
            rec = self._stale_prefetch_cache.get(gen)
            if rec is not None and not rec.adverse:
                del self._stale_prefetch_cache[gen]
            pending = getattr(self, '_stale_sync_pending', None)
            if pending is not None:
                pending.pop(gen, None)

    def _clear_stale_order_state(self, pair_id, maker_cid=None):
        lock = getattr(self, '_stale_prefetch_lock', None)
        if lock is None:
            return
        with lock:
            banned = getattr(self, '_stale_banned_orders', None)
            if banned:
                for bk in [k for k in banned if k[0] == pair_id and (maker_cid is None or k[1] == str(maker_cid))]:
                    banned.discard(bk)
            monos = getattr(self, '_hedge_retry_confirm_monos', None)
            if monos:
                for mk in [k for k in monos if k[0] == pair_id]:
                    monos.pop(mk, None)
            active = getattr(self, '_stale_prefetch_active_gen', None)
            if not active:
                return
            to_remove = [
                k for k in active
                if k[0] == pair_id and (maker_cid is None or k[1] == str(maker_cid))
            ]
            for k in to_remove:
                gen = active.pop(k, None)
                if gen is not None:
                    self._stale_prefetch_cache.pop(gen, None)
                    self._stale_adverse_cache.pop(gen, None)
                    self._stale_bridge_state.pop(gen, None)
                    self._stale_order_faults.pop(gen, None)
                    pending = getattr(self, '_stale_sync_pending', None)
                    if pending is not None:
                        pending.pop(gen, None)
                    sync_cnt = getattr(self, '_stale_sync_count', None)
                    if sync_cnt is not None:
                        sync_cnt.pop(gen, None)

    def _inc_causal_retry_diag(self, key):
        lock = getattr(self, '_stale_prefetch_lock', None)
        counts = getattr(self, '_ws_stale_prefetch', None)
        if lock is not None and counts is not None:
            with lock:
                counts[key] += 1

    def _set_hedge_retry_confirm_mono(self, pair_id, cid, mono_val):
        lock = getattr(self, '_stale_prefetch_lock', None)
        monos = getattr(self, '_hedge_retry_confirm_monos', None)
        if monos is None:
            monos = {}
            self._hedge_retry_confirm_monos = monos
        if lock is not None:
            with lock:
                monos[(pair_id, str(cid))] = float(mono_val)
                while len(monos) > 128:
                    monos.pop(next(iter(monos)))
        else:
            monos[(pair_id, str(cid))] = float(mono_val)

    def _get_hedge_retry_confirm_mono(self, pair_id, cid):
        if cid is None:
            return None
        lock = getattr(self, '_stale_prefetch_lock', None)
        monos = getattr(self, '_hedge_retry_confirm_monos', None)
        if not monos:
            return None
        if lock is not None:
            with lock:
                return monos.get((pair_id, str(cid)))
        return monos.get((pair_id, str(cid)))

    def _bind_hedge_retry_watermark(self, pair, cid, prev_book_exch):
        """IOC 终态仍有剩余缺口时，仅对实际绑定 WS 的对冲腿绑定当前 WS session/epoch/revision 因果水位。"""
        confirm_clock = self.clock()
        confirm_mono = time.monotonic()
        cur_ep = cur_rev = cur_ex = None
        is_ws_bound = False
        try:
            reservation = pair.get('maker_reservation') or {}
            h_leg = reservation.get('hedge_leg')
            insts_raw = pair.get('instruments') or ()
            if h_leg is not None and 0 <= h_leg < len(insts_raw):
                h_inst = Instrument.load(insts_raw[h_leg])
                h_key = h_inst.market.key
                is_ws_bound = bool(self._leg_route(pair, h_inst) == 'ws')
                if is_ws_bound and self.ws_books is not None:
                    expected = self._expected_hedge_epoch(pair, h_key)
                    snap_fn = getattr(self.ws_books, 'hedge_revision_snapshot', None)
                    if snap_fn is not None:
                        cur_ep, cur_rev, _, cur_ex = snap_fn(h_inst, expected_epoch=expected)
        except Exception:
            cur_ep = cur_rev = cur_ex = None
        if not is_ws_bound:
            pair.pop('hedge_retry_watermark', None)
            if not isinstance(pair.get('leg_routes'), dict):
                pair.pop('rest_hedge_retry_anchor', None)
                return
            pair['rest_hedge_retry_anchor'] = dict(
                cid=str(cid), attempt=int(pair.get('hedge_attempts') or 0), confirm_clock=str(dec(confirm_clock)),
                ioc_book_exchange_at=str(prev_book_exch) if prev_book_exch is not None else None)
            self._set_hedge_retry_confirm_mono(pair['id'], cid, confirm_mono)
            return
        pair.pop('rest_hedge_retry_anchor', None)
        pair['hedge_retry_watermark'] = dict(
            cid=str(cid),
            attempt=int(pair.get('hedge_attempts') or 0),
            ws_bound=True,
            ws_session=self.ws_session,
            phase3_version=self.phase3_version,
            epoch=list(cur_ep) if cur_ep is not None else None,
            ws_revision=cur_rev if isinstance(cur_rev, int) else None,
            confirm_clock=str(dec(confirm_clock)),
            ioc_book_exchange_at=str(prev_book_exch) if prev_book_exch is not None else None,
            confirm_ws_exchange_at=str(dec(cur_ex)) if cur_ex is not None else None,
        )
        self._set_hedge_retry_confirm_mono(pair['id'], cid, confirm_mono)

    def _active_hedge_retry_watermark(self, pair, hedge_inst):
        """判断是否处于 WS 对冲腿的 IOC 重试窗口（hedge_attempts >= 1）；若水位缺失则 fail-closed 要求刷新。"""
        if pair.get('maker_phase') != 'HEDGE_PENDING' or int(pair.get('hedge_attempts') or 0) < 1:
            return False, None
        wm = pair.get('hedge_retry_watermark')
        wm_dict = wm if isinstance(wm, dict) else None
        has_wm_ws = bool(wm_dict and (wm_dict.get('ws_bound') is True or wm_dict.get('epoch') is not None))
        is_ws_hedge = (self._leg_route(pair, hedge_inst) == 'ws') or has_wm_ws
        if not is_ws_hedge:
            return False, None
        return True, wm_dict

    def _ws_token_satisfies_retry_watermark(self, pair, hedge_inst, ws_book, token, wm) -> bool:
        """统一 WS 因果判定：同 session/phase3/epoch 下 BookToken.revisions 严格递增，且必具 confirm_clock 且时间不倒退。"""
        if not isinstance(wm, dict) or ws_book is None or token is None:
            return False
        if wm.get('attempt') != int(pair.get('hedge_attempts') or 0):
            return False
        if wm.get('ws_session') != self.ws_session or wm.get('phase3_version') != self.phase3_version:
            return False
        wm_cid = wm.get('cid')
        if not isinstance(wm_cid, str) or not wm_cid:
            return False
        if wm.get('confirm_clock') is None:
            return False
        if self._get_hedge_retry_confirm_mono(pair['id'], wm_cid) is None:
            return False
        wm_epoch = wm.get('epoch')
        wm_rev = wm.get('ws_revision')
        if wm_epoch is None or not isinstance(wm_rev, int):
            return False
        epochs = getattr(token, 'epochs', ())
        revs = getattr(token, 'revisions', ())
        if len(epochs) != 1 or len(revs) != 1:
            return False
        if tuple(epochs[0]) != tuple(wm_epoch):
            return False
        if int(revs[0]) <= wm_rev:
            return False
        try:
            bdict = maker.book_dict(ws_book)
            recv_t = dec(bdict['received_at'])
            raw_ex = bdict.get('exchange_at')
            if raw_ex is None or isinstance(raw_ex, bool):
                return False
            bt = dec(raw_ex)
            if recv_t < dec(wm['confirm_clock']):
                return False
            for floor_key in ('ioc_book_exchange_at', 'confirm_ws_exchange_at'):
                if wm.get(floor_key) is not None and bt < dec(wm[floor_key]):
                    return False
        except Exception:
            return False
        return True

    def _clear_hedge_retry_state(self, pair):
        """在所有离开 HEDGE_PENDING 的路径上统一清理持久化因果水位、盘口时间锚与进程内单调时钟锚。"""
        if not isinstance(pair, dict):
            return
        pair.pop('hedge_retry_watermark', None)
        pair.pop('rest_hedge_retry_anchor', None)
        pair.pop('pending_hedge_book_exch_at', None)
        pair.pop('hedge_track_frozen', None)
        pid = pair.get('id')
        if pid is None:
            return
        lock = getattr(self, '_stale_prefetch_lock', None)
        monos = getattr(self, '_hedge_retry_confirm_monos', None)
        if monos:
            if lock is not None:
                with lock:
                    for mk in [k for k in monos if k[0] == pid]:
                        monos.pop(mk, None)
            else:
                for mk in [k for k in monos if k[0] == pid]:
                    monos.pop(mk, None)

    def _rest_book_satisfies_retry_watermark(self, pair, hedge_inst, rest_book, wm, *, req_start_mono) -> tuple[bool, str]:
        """统一 REST 因果判定：必须具备完整同会话/同代次水位与进程内确认锚，请求在确认后发起且 exchange_at 严格大于 IOC 与确认时 WS 的最大值。"""
        if rest_book is None:
            return False, 'missing_book'
        if req_start_mono is None:
            return False, 'missing_req_mono'
        if not isinstance(wm, dict):
            return False, 'missing_watermark'
        if wm.get('attempt') != int(pair.get('hedge_attempts') or 0):
            return False, 'attempt_mismatch'
        pure_rest = (isinstance(pair.get('leg_routes'), dict) and wm == pair.get('rest_hedge_retry_anchor')
                     and self._leg_route(pair, hedge_inst) == 'rest'
                     and 'hedge_retry_watermark' not in pair)
        if pure_rest:
            if wm.get('ioc_book_exchange_at') is None:
                return False, 'missing_exchange_anchor'
        else:
            if wm.get('ws_session') != self.ws_session or wm.get('phase3_version') != self.phase3_version:
                return False, 'session_or_version_mismatch'
            expected_ep = self._expected_hedge_epoch(pair, hedge_inst.market.key)
            wm_ep = wm.get('epoch')
            if expected_ep is None or wm_ep is None or tuple(wm_ep) != tuple(expected_ep):
                return False, 'epoch_mismatch'
        wm_cid = wm.get('cid')
        if not isinstance(wm_cid, str) or not wm_cid:
            return False, 'missing_cid'
        if wm.get('confirm_clock') is None:
            return False, 'missing_confirm_clock'
        confirm_mono = self._get_hedge_retry_confirm_mono(pair['id'], wm_cid)
        if (confirm_mono is None or not math.isfinite(confirm_mono)
                or not math.isfinite(req_start_mono) or req_start_mono < confirm_mono):
            return False, 'pre_confirm_rest'
        try:
            bdict = maker.book_dict(rest_book)
            recv_t = dec(bdict['received_at'])
            raw_ex = bdict.get('exchange_at')
            if raw_ex is None or isinstance(raw_ex, bool):
                return False, 'missing_exchange_at'
            bt = dec(raw_ex)
            if recv_t < dec(wm['confirm_clock']):
                return False, 'pre_confirm_recv'
            anchors = [
                dec(wm[k]) for k in ('ioc_book_exchange_at', 'confirm_ws_exchange_at')
                if wm.get(k) is not None
            ]
            if not anchors:
                return False, 'missing_exchange_anchor'
            if bt <= max(anchors):
                return False, 'rest_exchange_ts_not_advanced'
        except Exception:
            return False, 'watermark_or_book_invalid'
        return True, 'ok'

    def _try_causal_ws_upgrade(self, pair, hedge_inst, limits, expected_epoch, wm, *, require_causal=False):
        """三处统一 WS 升级/初读判定：仅忽略可桥接的 book_stale；若二次核验为 fresh 则立即重读并校验（失败抛 book_epoch），杜绝竞态回退旧 REST。"""
        exp = [expected_epoch] if expected_epoch is not None else None
        try:
            ws_books, ws_tok = self._ws_snapshot([hedge_inst], limits, exp)
        except AdmissionError as err:
            if err.reason != 'book_stale':
                raise
            st_after, _, _, ep_after = self._live_hedge_ws_status(
                pair, hedge_inst, self.clock(), limits.book_age_seconds)
            if expected_epoch is not None and ep_after != tuple(expected_epoch):
                raise AdmissionError('book_epoch') from None
            if st_after == 'fresh':
                try:
                    ws_books, ws_tok = self._ws_snapshot([hedge_inst], limits, exp)
                except AdmissionError:
                    raise AdmissionError('book_epoch') from None
            elif st_after not in _STALE_PREFETCH_BRIDGEABLE_STATUSES:
                raise AdmissionError('book_epoch') from None
            else:
                return None
        if not ws_books or ws_books[0] is None:
            return None
        if require_causal and not self._ws_token_satisfies_retry_watermark(pair, hedge_inst, ws_books[0], ws_tok, wm):
            return None
        return ws_books[0]

    def _bus_hedge_fault_flags(self, hedge_key):
        bus = getattr(getattr(self, 'ws_books', None), 'bus', None)
        if bus is None:
            return False, False
        if hasattr(bus, 'hedge_fault_flags'):
            return bus.hedge_fault_flags(hedge_key)
        fault = bool(bus.hedge_fault(hedge_key))
        return fault, False

    def _snapshot_hedge_faults(self, pair):
        if not self.ws_books:
            return
        try:
            leg = pair['maker_reservation']['hedge_leg']
            hedge_key = Instrument.load(pair['instruments'][leg]).market.key
            integrity_fault, adverse_fault = self._bus_hedge_fault_flags(hedge_key)
            self._record_stale_order_fault(pair, integrity_fault, adverse_fault)
        except Exception:
            self._record_stale_order_fault(pair, True, False)

    def _snapshot_and_unregister_hedge(self, pair):
        if not self.ws_books:
            return
        try:
            leg = pair['maker_reservation']['hedge_leg']
            hedge_key = Instrument.load(pair['instruments'][leg]).market.key
            bus = self.ws_books.bus
            if hasattr(bus, 'unregister_hedge_snapshot'):
                integrity_fault, adverse_fault = bus.unregister_hedge_snapshot(hedge_key)
            else:
                integrity_fault, adverse_fault = self._bus_hedge_fault_flags(hedge_key)
                bus.register_hedge(None)
            self._record_stale_order_fault(pair, integrity_fault, adverse_fault)
        except Exception:
            # 异常按完整性故障 fail-closed 处理，且不无条件清空 bus（防止误清已切换的新订单监控）。
            self._record_stale_order_fault(pair, True, False)

    @staticmethod
    def _expected_hedge_epoch(pair, hedge_key):
        epochs = {e[0]: tuple(e) for e in pair.get('ws_epochs', ())}
        ep_ws = epochs.get(hedge_key)
        raw_h = pair.get('hedge_ws_epoch')
        ep_h = tuple(raw_h) if raw_h is not None else None
        if ep_ws is not None and ep_h is not None and ep_ws != ep_h:
            return ('__epoch_mismatch__', -1, -1)
        return ep_h if ep_h is not None else ep_ws

    def _live_hedge_ws_status(self, pair, hedge_inst, now, max_age):
        if self.ws_books is None or not hasattr(self.ws_books, 'hedge_stale_status'):
            return 'inactive_book', None, None, None
        if 'hedge_ws_epoch' in pair and self.ws_session != pair.get('hedge_ws_session'):
            return 'ws_session_or_phase3_mismatch', None, None, None
        if pair.get('ws_epochs') and (
                self.ws_session != pair.get('ws_session')
                or self.phase3_version != pair.get('phase3_version')
                or phase3_runtime(self.store, self.phase3_env)['version'] != pair.get('phase3_version')):
            return 'ws_session_or_phase3_mismatch', None, None, None
        expected = self._expected_hedge_epoch(pair, hedge_inst.market.key)
        # 在潜在阻塞的 phase3_runtime 之后统一采样当前时间，避免计时基准落后。
        sample_now = self.clock() if now is None else now
        return self.ws_books.hedge_stale_status(hedge_inst, sample_now, float(max_age), expected_epoch=expected)

    def _reset_live_bridge_continuous(self, pair):
        lock = getattr(self, '_stale_prefetch_lock', None)
        if lock is None:
            return
        mono_now = time.monotonic()
        order_key = self._stale_order_key(pair)
        with lock:
            gen = self._stale_prefetch_active_gen.get(order_key)
            if gen is not None and gen in self._stale_bridge_state:
                st = self._stale_bridge_state[gen]
                if st[0] is not None and st[2] is not None:
                    st[1] += max(0.0, mono_now - st[2])
                st[0] = None
                st[2] = None
            pending = getattr(self, '_stale_sync_pending', None)
            if gen is not None and pending is not None:
                pending.pop(gen, None)
            if gen is not None:
                cached_rec = self._stale_prefetch_cache.get(gen)
                if cached_rec is not None and getattr(cached_rec, 'sync_token', None) is not None:
                    # WS 恢复清除同步宽限窗时同步清理绑定旧令牌的预取缓存，杜绝跨窗口复用。
                    del self._stale_prefetch_cache[gen]

    def _try_live_rest_bridge(self, pair, hedge_inst, now, max_age, *, fault=False):
        """统一 RESTING 续命门禁：每次原子重读 WS 状态，严守零故障、代次/epoch 匹配、无截断连续/累计上限与纯叶锁隔离。"""
        if _safe_stale_prefetch_mode() != 'live':
            return None, None
        lock = getattr(self, '_stale_prefetch_lock', None)
        counts = getattr(self, '_ws_stale_prefetch', None)
        if lock is None or counts is None:
            return None, None
        key = hedge_inst.market.key
        bus_integrity, bus_adverse = self._bus_hedge_fault_flags(key)
        if fault or bus_integrity or bus_adverse:
            self._record_stale_order_fault(pair, bus_integrity or (fault and not bus_adverse), bus_adverse)
            with lock:
                counts['live_rejected_fault'] += 1
            return None, 'fault'
        reason, local_age, exch_age, current_epoch = self._live_hedge_ws_status(pair, hedge_inst, None, max_age)
        check_now = self.clock()
        if reason not in _STALE_PREFETCH_BRIDGEABLE_STATUSES:
            with lock:
                if reason in ('book_epoch', 'ws_session_or_phase3_mismatch'):
                    counts['live_rejected_epoch'] += 1
                elif reason == 'feed_quiet_or_local_stall':
                    counts['live_rejected_feed_stall'] += 1
            return None, reason
        max_age_f = float(max_age)
        ws_overshoot = max(0.0, max(local_age, exch_age) - max_age_f)
        mono_now = time.monotonic()
        order_key = self._stale_order_key(pair)
        candidate_book = None
        candidate_rec = None
        candidate_gen = None
        candidate_ver = None
        with lock:
            gen = self._stale_prefetch_active_gen.get(order_key)
            if gen is None:
                return None, None
            faults = self._stale_order_faults.get(gen)
            if faults is not None and (faults[0] or faults[1]):
                counts['live_rejected_fault'] += 1
                return None, 'fault'
            adv_rec = self._stale_adverse_cache.get(gen)
            if (adv_rec is not None
                    and adv_rec.gen == gen
                    and adv_rec.market_key == key
                    and adv_rec.ws_session == self.ws_session
                    and adv_rec.phase3_version == self.phase3_version
                    and adv_rec.expected_epoch == current_epoch):
                if 0 <= mono_now - adv_rec.fetched_mono <= max_age_f:
                    return adv_rec.book, 'rest_adverse'
                del self._stale_adverse_cache[gen]
            st = self._stale_bridge_state.setdefault(gen, [None, 0.0, None])
            if st[0] is None:
                actual_start = mono_now - ws_overshoot
                st[0] = actual_start
                st[1] += max(0.0, mono_now - actual_start)
                st[2] = mono_now
            else:
                st[1] += max(0.0, mono_now - st[2])
                st[2] = mono_now
            if (mono_now - st[0] > _STALE_PREFETCH_LIVE_CONTINUOUS_CAP
                    or st[1] > _STALE_PREFETCH_LIVE_CUMULATIVE_CAP):
                counts['live_bridge_capped'] += 1
                return None, 'live_bridge_capped'
            rec = self._stale_prefetch_cache.get(gen)
            if (rec is None
                    or rec.adverse
                    or rec.gen != gen
                    or rec.pair_id != pair['id']
                    or rec.maker_cid != order_key[1]
                    or rec.market_key != key
                    or rec.ws_session != self.ws_session
                    or rec.phase3_version != self.phase3_version
                    or rec.expected_epoch != current_epoch):
                return None, 'cache_miss'
            if mono_now < rec.fetched_mono or mono_now - rec.fetched_mono > max_age_f:
                return None, 'cache_miss'
            candidate_book = rec.book
            candidate_rec = rec
            candidate_gen = gen
            candidate_ver = getattr(self, '_stale_fault_ver', 0)
        # 叶锁外校验盘口时间戳（纯内存，不扩锁范围），回锁复核 gen/记录引用/fault_ver 防并发 adverse 穿透。
        try:
            bdict = maker.book_dict(candidate_book)
            if not all(0 <= dec(check_now) - t <= dec(max_age)
                       for t in (dec(bdict['received_at']), maker.book_time(bdict))):
                return None, 'cache_miss'
        except Exception:
            return None, 'cache_miss'
        with lock:
            if (self._stale_prefetch_active_gen.get(order_key) != candidate_gen
                    or getattr(self, '_stale_fault_ver', 0) != candidate_ver
                    or candidate_gen in self._stale_adverse_cache):
                return None, 'fault'
            if self._stale_prefetch_cache.get(candidate_gen) is not candidate_rec:
                return None, 'cache_miss'
            pending = getattr(self, '_stale_sync_pending', None)
            pend_entry = pending.get(candidate_gen) if pending is not None else None
            rec_sync_tok = getattr(candidate_rec, 'sync_token', None)
            if rec_sync_tok is not None and (pend_entry is None or rec_sync_tok is not pend_entry.get('token')):
                # 绑定旧宽限窗令牌的预取结果禁止在窗口清除或切换后跨窗口救援。
                return None, 'cache_miss'
            if pend_entry is not None:
                if time.monotonic() >= pend_entry['deadline_mono']:
                    # 宽限窗已逾期：即使迟到 REST 刚落盘也不得再续住挂单（fail-closed）。
                    pending.pop(candidate_gen, None)
                    counts['live_sync_timeout'] += 1
                    return None, 'sync_expired'
                pending.pop(candidate_gen, None)
                counts['live_sync_rescued'] += 1
            counts['live_resting_rescued'] += 1
        return candidate_book, 'live_rest'

    def _try_arm_or_check_sync_grace(self, pair, hedge_inst, eff_max_age, now):
        """非阻塞事件驱动的每代次同步宽限窗：单次失鲜严守 1-shot，整代次封顶 _STALE_PREFETCH_LIVE_SYNC_MAX_PER_GEN。"""
        if _safe_stale_prefetch_mode() != 'live':
            return False, False, None, None, None, None
        lock = getattr(self, '_stale_prefetch_lock', None)
        counts = getattr(self, '_ws_stale_prefetch', None)
        pending = getattr(self, '_stale_sync_pending', None)
        if lock is None or counts is None or pending is None:
            return False, False, None, None, None, None
        key = hedge_inst.market.key
        bus_integrity, bus_adverse = self._bus_hedge_fault_flags(key)
        if bus_integrity or bus_adverse:
            self._record_stale_order_fault(pair, bus_integrity, bus_adverse)
            return False, False, None, None, None, None
        reason, _, _, current_epoch = self._live_hedge_ws_status(pair, hedge_inst, None, eff_max_age)
        if reason not in _STALE_PREFETCH_BRIDGEABLE_STATUSES:
            return False, False, None, None, None, None
        order_key = self._stale_order_key(pair)
        mono_now = time.monotonic()
        rem_ttl = float(pair['expires_at']) - float(now)
        with lock:
            gen = self._stale_prefetch_active_gen.get(order_key)
            if gen is None:
                return False, False, None, None, None, None
            faults = self._stale_order_faults.get(gen)
            if faults is not None and (faults[0] or faults[1]):
                pending.pop(gen, None)
                return False, False, None, None, None, None
            if gen in self._stale_adverse_cache:
                pending.pop(gen, None)
                return False, False, None, None, None, None
            fault_ver = getattr(self, '_stale_fault_ver', 0)
            st = self._stale_bridge_state.get(gen)
            rem_cont = (_STALE_PREFETCH_LIVE_CONTINUOUS_CAP - (mono_now - st[0])
                        if st is not None and st[0] is not None else _STALE_PREFETCH_LIVE_CONTINUOUS_CAP)
            rem_cum = (_STALE_PREFETCH_LIVE_CUMULATIVE_CAP - st[1]
                       if st is not None else _STALE_PREFETCH_LIVE_CUMULATIVE_CAP)
            cur = pending.get(gen)
            if cur is not None:
                identity_ok = (
                    cur['pair_id'] == pair['id']
                    and cur['maker_cid'] == order_key[1]
                    and cur['market_key'] == key
                    and cur['ws_session'] == self.ws_session
                    and cur['phase3_version'] == self.phase3_version
                    and cur['expected_epoch'] == current_epoch
                    and cur['fault_ver'] == fault_ver
                )
                expired = mono_now >= cur['deadline_mono']
                if (not identity_ok or cur['completed'] or cur['submit_failed']
                        or expired or rem_cont <= 0.0 or rem_cum <= 0.0 or rem_ttl <= 0.0):
                    pending.pop(gen, None)
                    if identity_ok and expired and not cur['completed'] and not cur['submit_failed']:
                        counts['live_sync_timeout'] += 1
                    return False, False, None, None, None, None
                return True, False, gen, current_epoch, cur['token'], fault_ver
            sync_cnt = getattr(self, '_stale_sync_count', None)
            if sync_cnt is not None and sync_cnt.get(gen, 0) >= _STALE_PREFETCH_LIVE_SYNC_MAX_PER_GEN:
                return False, False, None, None, None, None
            max_grace = min(
                _STALE_PREFETCH_LIVE_SYNC_GRACE_CAP,
                max(0.0, float(eff_max_age) * 0.35),
                rem_cont,
                rem_cum,
                rem_ttl,
            )
            if max_grace <= 0.02:
                return False, False, None, None, None, None
            sync_token = object()
            pending[gen] = dict(
                token=sync_token,
                deadline_mono=mono_now + max_grace,
                pair_id=pair['id'],
                maker_cid=order_key[1],
                market_key=key,
                ws_session=self.ws_session,
                phase3_version=self.phase3_version,
                expected_epoch=current_epoch,
                fault_ver=fault_ver,
                completed=False,
                submit_failed=False,
            )
            if sync_cnt is not None:
                sync_cnt[gen] = sync_cnt.get(gen, 0) + 1
            counts['live_sync_armed'] += 1
            return True, True, gen, current_epoch, sync_token, fault_ver

    def _check_live_hedge_ws_integrity(self, pair, hedge_inst, now, max_age, *, allow_ws_fresh=False, causal_retry=False):
        """HEDGE_PENDING 专用完整性门禁：拦截完整性故障/代次变更/连接静默；因果重试与普通预取模式解耦，但仅限已失败待重试且仍在 WS 订阅中的 HEDGE_PENDING。"""
        if causal_retry:
            if pair.get('maker_phase') != 'HEDGE_PENDING' or int(pair.get('hedge_attempts') or 0) < 1:
                return False, None, 'mode_off'
            if (self.phase3_mode < 2
                    or self._leg_route(pair, hedge_inst) != 'ws'
                    or not self._leg_ws_subscribed(pair, hedge_inst)):
                return False, None, 'book_epoch'
        elif _safe_stale_prefetch_mode() != 'live':
            return False, None, 'mode_off'
        if not self._runtime_current():
            return False, None, 'open_gate_changed'
        key = hedge_inst.market.key
        bus_integrity, bus_adverse = self._bus_hedge_fault_flags(key)
        if bus_integrity or bus_adverse:
            self._record_stale_order_fault(pair, bus_integrity, bus_adverse)
        if bus_integrity:
            return False, None, 'integrity_fault'
        lock = getattr(self, '_stale_prefetch_lock', None)
        if lock is not None:
            order_key = self._stale_order_key(pair)
            with lock:
                gen = self._stale_prefetch_active_gen.get(order_key)
                if gen is not None:
                    faults = self._stale_order_faults.get(gen)
                    if faults is not None and faults[0]:
                        return False, None, 'integrity_fault'
        reason, _, _, current_epoch = self._live_hedge_ws_status(pair, hedge_inst, now, max_age)
        allowed = _STALE_PREFETCH_BRIDGEABLE_STATUSES | ({'fresh'} if (allow_ws_fresh or causal_retry) else set())
        if reason not in allowed:
            return False, current_epoch, reason
        return True, current_epoch, reason

    def _validate_live_rest_meta(self, pair, hedge_inst, book, meta, now, max_age, *, allow_ws_fresh=False, causal_retry=False):
        """核验 HEDGE_PENDING 放行盘口确系已验证的同代次 REST 桥接来源，且期间无 epoch/完整性/adverse/模式变化。"""
        if (not isinstance(meta, dict)
                or book is None
                or meta.get('book') is not book
                or meta.get('gen') is None
                or meta.get('epoch') is None
                or meta.get('fault_ver') is None
                or meta.get('fetched_mono') is None):
            return False, None, 'provenance_mismatch'
        if causal_retry:
            if (meta.get('causal_retry') is not True
                    or meta.get('retry_attempt') != int(pair.get('hedge_attempts') or 0)):
                return False, None, 'provenance_mismatch'
            wm = pair.get('hedge_retry_watermark')
            exp_cid = wm.get('cid') if isinstance(wm, dict) else None
            if meta.get('retry_cid') != exp_cid:
                return False, None, 'provenance_mismatch'
            ok_causal, _ = self._rest_book_satisfies_retry_watermark(
                pair, hedge_inst, book, wm, req_start_mono=meta.get('req_start_mono'))
            if not ok_causal:
                return False, None, 'book_stale'
        if (self.phase3_mode < 2
                or self._leg_route(pair, hedge_inst) != 'ws'
                or not self._leg_ws_subscribed(pair, hedge_inst)):
            return False, None, 'provenance_mismatch'
        ok_ws, cur_epoch, ws_reason = self._check_live_hedge_ws_integrity(
            pair, hedge_inst, now, max_age, allow_ws_fresh=allow_ws_fresh, causal_retry=causal_retry)
        if not ok_ws:
            return False, cur_epoch, ws_reason
        if cur_epoch != meta['epoch']:
            return False, cur_epoch, 'book_epoch'
        lock = getattr(self, '_stale_prefetch_lock', None)
        if lock is None:
            return False, cur_epoch, 'provenance_mismatch'
        order_key = self._stale_order_key(pair)
        with lock:
            active_gen = self._stale_prefetch_active_gen.get(order_key)
            cur_fault_ver = getattr(self, '_stale_fault_ver', 0)
            faults = self._stale_order_faults.get(active_gen) if active_gen is not None else None
        if active_gen != meta['gen'] or (faults is not None and faults[0]):
            return False, cur_epoch, 'integrity_fault' if (faults is not None and faults[0]) else 'provenance_mismatch'
        if cur_fault_ver != meta['fault_ver']:
            return False, cur_epoch, 'fault_ver_changed'
        mono_now = time.monotonic()
        fetched_mono = meta['fetched_mono']
        if mono_now < fetched_mono or mono_now - fetched_mono > float(max_age):
            return False, cur_epoch, 'book_stale'
        return True, cur_epoch, ws_reason

    def _recheck_live_rest_meta_memory(self, pair, meta, max_age, *, blocking=True) -> bool:
        """最终采时后仅允许尝试取锁，竞争时拒发，避免等待使 TTL 失准。"""
        if not isinstance(meta, dict) or meta.get('gen') is None or meta.get('fault_ver') is None:
            return False
        lock = getattr(self, '_stale_prefetch_lock', None)
        if lock is None:
            return False
        order_key = self._stale_order_key(pair)
        if not lock.acquire(blocking=blocking):
            return False
        try:
            active_gen = self._stale_prefetch_active_gen.get(order_key)
            cur_fault_ver = getattr(self, '_stale_fault_ver', 0)
            faults = self._stale_order_faults.get(active_gen) if active_gen is not None else None
        finally:
            lock.release()
        if active_gen != meta['gen'] or cur_fault_ver != meta['fault_ver'] or (faults is not None and faults[0]):
            return False
        fetched_mono = meta.get('fetched_mono')
        if fetched_mono is None:
            return False
        mono_now = time.monotonic()
        return fetched_mono <= mono_now and mono_now - fetched_mono <= float(max_age)

    def _get_live_hedge_cached_book(self, pair, hedge_inst, now, max_age, expected_epoch):
        """HEDGE_PENDING 仅复用同代次、零历史故障、非 adverse 且剩余有效期 >= 50% 的新鲜 REST 缓存，并返回 provenance。"""
        lock = getattr(self, '_stale_prefetch_lock', None)
        if lock is None:
            return None
        max_cache_age = float(max_age) * _STALE_PREFETCH_LIVE_HEDGE_CACHE_FRAC
        mono_now = time.monotonic()
        order_key = self._stale_order_key(pair)
        key = hedge_inst.market.key
        with lock:
            gen = self._stale_prefetch_active_gen.get(order_key)
            if gen is None:
                return None
            faults = self._stale_order_faults.get(gen)
            if faults is not None and (faults[0] or faults[1]):
                return None
            rec = self._stale_prefetch_cache.get(gen)
            if (rec is None
                    or rec.adverse
                    or rec.gen != gen
                    or rec.pair_id != pair['id']
                    or rec.maker_cid != order_key[1]
                    or rec.market_key != key
                    or rec.ws_session != self.ws_session
                    or rec.phase3_version != self.phase3_version
                    or rec.expected_epoch != expected_epoch):
                return None
            if mono_now < rec.fetched_mono or mono_now - rec.fetched_mono > max_cache_age:
                return None
            book = rec.book
            fetched_mono = rec.fetched_mono
            fault_ver = getattr(self, '_stale_fault_ver', 0)
        try:
            bdict = maker.book_dict(book)
            if not all(0 <= dec(now) - t <= dec(str(max_cache_age))
                       for t in (dec(bdict['received_at']), maker.book_time(bdict))):
                return None
        except Exception:
            return None
        return dict(book=book, gen=gen, epoch=expected_epoch, fetched_mono=fetched_mono, fault_ver=fault_ver)

    def _register_resting(self, pair, *, initial=True):
        if self.ws_books is not None and self.phase3_mode >= 2:
            leg = pair['maker_reservation']['hedge_leg']
            hedge_inst = Instrument.load(pair['instruments'][leg])
            key = hedge_inst.market.key
            if self._leg_route(pair, hedge_inst) == 'ws' and self._leg_ws_subscribed(pair, hedge_inst):
                limits = self.opening_limits.restricted(pair['config_at_open']['values'])
                if limits.book_age_seconds > 0:
                    reservation = pair['maker_reservation']
                    remaining = dec(reservation['quantity']) - dec(pair.get('M_seen', 0))
                    self.ws_books.bus.register_hedge(key, ('buy', 'sell')[leg], max_age=float(limits.book_age_seconds),
                                                     limit_price=reservation['hedge_limit_price'], remaining_qty=remaining)
                    try:
                        expected = next((e for e in pair.get('ws_epochs', ()) if e[0] == key), None)
                        reg_insts = [Instrument.load(raw) for raw in pair['instruments']]
                        def _reg_fx_kw(at_now):
                            if (leg == 1 and reg_insts[leg].spec.quote != 'USDT'
                                    and 'hedge_exec_max_usd' in reservation):
                                fx_reg = self._trading_fx_band(reg_insts, at_now)
                                _, _, nu_reg_all, _ = maker._maker_fx_factors(
                                    reg_insts, fx_reg, at_now, pair['config_at_open']['values'])
                                return _supported_options(
                                    maker.require_reserved_book, notional_upper_h=nu_reg_all[leg])
                            return {}
                        try:
                            books, token = self._ws_snapshot([reg_insts[leg]], limits,
                                                             [expected] if expected else None)
                        except AdmissionError as ws_err:
                            if (initial
                                    or ws_err.reason != 'book_stale'
                                    or _safe_stale_prefetch_mode() != 'live'):
                                raise
                            reg_now = self.clock()
                            rest_book, bridge_tag = self._try_live_rest_bridge(
                                pair, reg_insts[leg], reg_now, limits.book_age_seconds,
                                fault=self.ws_books.bus.hedge_fault(key))
                            if rest_book is None or bridge_tag != 'live_rest':
                                raise
                            maker.require_reserved_book(pair['maker_reservation'], rest_book,
                                                        remaining, reg_now,
                                                        limits.book_age_seconds, **_reg_fx_kw(reg_now))
                            return
                        if 'hedge_ws_epoch' in pair and (tuple(pair['hedge_ws_epoch']) != token.epochs[0]
                                or pair.get('hedge_ws_session') != self.ws_session):
                            raise AdmissionError('book_epoch')
                        pair.update(hedge_ws_epoch=token.epochs[0], hedge_ws_session=self.ws_session)
                        self._reset_live_bridge_continuous(pair)
                        reg_now = self.clock()
                        maker.require_reserved_book(pair['maker_reservation'], books[0],
                                                    remaining, reg_now,
                                                    limits.book_age_seconds, **_reg_fx_kw(reg_now))
                    except ValueError:
                        self.ws_books.bus.invalidate((key,))

    def _notify_maker_step(self):
        bus = getattr(self.ws_books, 'bus', None)
        hub = getattr(bus, 'hub', None)
        if hub is not None and hasattr(hub, 'notify'):
            hub.notify('maker_step')

    def step_maker(self, *, urgent=False):
        if not self._maker_step_lock.acquire(blocking=False):
            return False
        try:
            notify_next = False
            shadow_prefetch = None
            with self._coordinator_lock:
                pair = self.active_maker_pair()
                if pair is None:
                    return False
                previous = pair.copy()
                self._maker_reduce_progressed = False
                self._maker_reduce_failed = False
                if getattr(self, '_stale_prefetch_lock', None) is not None:
                    work = self._step_maker(pair, urgent=urgent, defer_shadow_prefetch=True, allow_live_sync=True)
                else:
                    work = self._step_maker(pair, urgent=True) if urgent else self._step_maker(pair)
                if isinstance(work, _HedgeShadowPrefetch):
                    shadow_prefetch, work = work, None
                monitor_phases = ('RESTING', 'CANCEL_PENDING') if _safe_stale_prefetch_mode() == 'live' else ('RESTING',)
                if previous['maker_phase'] in monitor_phases and pair['maker_phase'] not in monitor_phases and self.ws_books:
                    self._snapshot_and_unregister_hedge(pair)
                elif previous['maker_phase'] == 'RESTING' and pair['maker_phase'] == 'CANCEL_PENDING' and self.ws_books:
                    self._snapshot_hedge_faults(pair)
                if pair['maker_phase'] not in ('RESTING', 'CANCEL_PENDING', 'HEDGE_PENDING'):
                    self._clear_stale_order_state(pair['id'])
                if pair['maker_phase'] != 'RECOVERY':
                    self._maker_recovery_backoff.pop(pair['id'], None)
                if pair != previous:
                    self.store.pair(pair)
                    progressed = (
                        pair.get('maker_phase') != previous.get('maker_phase')
                        or (previous.get('pending_hedge_cid') and not pair.get('pending_hedge_cid'))
                        or (previous.get('pending_reduce_cid') and not pair.get('pending_reduce_cid'))
                        or self._maker_reduce_progressed
                    )
                    if (progressed
                            and not self._maker_reduce_failed
                            and work is None
                            and pair.get('maker_phase') in ('HEDGE_PENDING', 'REDUCING')
                            and not pair.get('pending_hedge_cid')
                            and not pair.get('pending_reduce_cid')
                            and not pair.get('maker_position_deadline')
                            and not pair.get('repair_stopped')
                            and not pair.get('maker_position_wait')):
                        notify_next = True
                if pair['maker_phase'] == 'DONE' and not (pair.get('repair_stopped') or pair.get('maker_position_wait')):
                    self._reconcile_maker_done(pair)
            if shadow_prefetch is not None:
                self._maybe_submit_hedge_shadow_prefetch(*shadow_prefetch)
            if work is not None:
                self._poll_maker_work(pair, work)
            elif notify_next:
                self._notify_maker_step()
            return True
        finally:
            self._maker_step_lock.release()

    def _reconcile_maker_done(self, pair):
        if self.limits.program_scope:
            contracts = [list(k) for k in sorted(program_contracts(self.store))]
            def matches():
                cached = self.store.meta('account_snapshot') or {}
                return (cached.get('program_contracts') == contracts
                        and cached.get('captured_at', 0) >= pair.get('remote_captured_at', 0))
            if not matches():
                self.refresh_accounts()
                if not matches():
                    return
        if not self._reconcile_if_refresh_pending():
            self.reconcile()

    def _poll_maker_work(self, pair, rows):
        """锁外补账或单次查单，回锁后仅推进仍属于该阶段的委托。"""
        if pair['maker_phase'] == 'SETTLING':
            for row in rows:
                self.executor.account(row)
            return
        recovery = pair['maker_phase'] == 'RECOVERY'
        before_recovery = (
            {r['cid']: (r.get('state'), r.get('oid'), str(r.get('filled', '0'))) for r in rows}
            if recovery else None
        )
        for row in rows:
            if recovery and self.live and row['state'] in NONTERMINAL:
                cancel = self.executor.adapter(row).cancel
                try:
                    cancel(row, **_supported_options(cancel, deadline=time.monotonic() + .8))
                except Exception as error:
                    self.executor.record_cancel_unknown(row['cid'], error)
            try:
                self.executor.poll_order_once(row, deadline_seconds=.8)
            except Exception:
                pass
        notify_next = False
        with self._coordinator_lock, risk_decimal_context(rounding=ROUND_FLOOR):
            current = self.store.get_pair(pair['id'])
            if not current or current['maker_phase'] != pair['maker_phase']:
                return
            if recovery:
                orders = self.executor.orders(pair_id=current['id'])
                unresolved = [o for o in orders if o['state'] in (*NONTERMINAL, 'INTENT')]
                if unresolved:
                    after_recovery = {
                        o['cid']: (o.get('state'), o.get('oid'), str(o.get('filled', '0')))
                        for o in unresolved
                    }
                    progressed = (
                        before_recovery is not None
                        and any(
                            after_recovery.get(cid) != snap
                            for cid, snap in before_recovery.items()
                        )
                    )
                    if progressed:
                        self._maker_recovery_backoff.pop(current['id'], None)
                    else:
                        cids = tuple(sorted(o['cid'] for o in unresolved if o['state'] in NONTERMINAL))
                        if not cids:
                            self._maker_recovery_backoff.pop(current['id'], None)
                        else:
                            prev_rec = self._maker_recovery_backoff.get(current['id'])
                            attempts = (prev_rec['attempts'] + 1) if (prev_rec is not None and prev_rec['cids'] == cids) else 1
                            delay = min(60.0, float(2 ** min(attempts - 1, 6)))
                            now_rec = self.clock()
                            if current['id'] not in self._maker_recovery_backoff and len(self._maker_recovery_backoff) >= 64:
                                self._maker_recovery_backoff.pop(next(iter(self._maker_recovery_backoff)), None)
                            self._maker_recovery_backoff[current['id']] = dict(
                                cids=cids, attempts=attempts, last_at=now_rec, next_poll_at=now_rec + delay,
                            )
                    self.alert('unknown_order')
                    return
                self._maker_recovery_backoff.pop(current['id'], None)
                for o in orders:
                    self.executor.clear_cancel_unknown(o['cid'])
                leg = current['maker_reservation']['maker_leg']
                qty = sum(dec(o['filled']) for o in orders if not o['reduce_only'] and o['leg'] == leg)
                current.update(M_final=str(qty * Instrument.load(current['instruments'][leg]).multiplier),
                               maker_phase='REDUCING' if qty else 'SETTLING')
                current.pop('pending_hedge_cid', None)
                current.pop('pending_hedge_deadline', None)
                current.pop('pending_reduce_cid', None)
                current.pop('pending_reduce_deadline', None)
                notify_next = current['maker_phase'] == 'REDUCING'
            elif current.get('pending_reduce_cid') == rows[0]['cid']:
                row = self.executor.order(rows[0]['cid'])
                if row['state'] not in NONTERMINAL:
                    current.pop('pending_reduce_cid')
                    current.pop('pending_reduce_deadline')
                    notify_next = (
                        current['maker_phase'] == 'REDUCING'
                        and row['state'] == 'TERMINAL'
                        and dec(row.get('filled', 0)) > 0
                    )
                elif self.clock() >= current['pending_reduce_deadline']:
                    current['maker_phase'] = 'RECOVERY'
                    self.alert('unknown_order')
            elif current.get('pending_hedge_cid') == rows[0]['cid']:
                row = self.executor.order(rows[0]['cid'])
                if row['state'] == 'TERMINAL':
                    filled = dec(row['filled']) * Instrument.load(row['instrument']).multiplier
                    current.update(H_filled=str(dec(current['H_filled']) + filled),
                                   hedge_attempts=current['hedge_attempts'] + 1)
                    gap = dec(current['M_final']) - dec(current['H_filled'])
                    prev_book_exch = current.pop('pending_hedge_book_exch_at', None)
                    if not gap:
                        current['maker_phase'] = 'SETTLING'
                        self._clear_hedge_retry_state(current)
                    elif current.get('manual_close_requested') or gap < dec(current['fill']['min_hedgeable_qty']) or current['hedge_attempts'] >= 2:
                        current['maker_phase'] = 'REDUCING'
                        self._clear_hedge_retry_state(current)
                    else:
                        # IOC 终态零成交或部分成交且仍需重试：绑定当前 WS session/epoch/revision 因果水位，防止重试复读发送前旧盘口。
                        self._bind_hedge_retry_watermark(current, row['cid'], prev_book_exch)
                    current.pop('pending_hedge_cid')
                    current.pop('pending_hedge_deadline')
                    notify_next = current['maker_phase'] in ('HEDGE_PENDING', 'REDUCING')
                elif self.clock() >= current['pending_hedge_deadline'] or row['state'] == 'UNKNOWN':
                    current['maker_phase'] = 'RECOVERY'
                    self._clear_hedge_retry_state(current)
                    self.alert('unknown_order')
            self.store.pair(current)
            self._record_maker_transition(current, pair['maker_phase'])
        if notify_next:
            self._notify_maker_step()

    def _maybe_submit_hedge_shadow_prefetch(self, pair, hedge_inst, reservation, remaining_qty, max_age,
                                            mode='shadow', gen=None, expected_epoch=None,
                                            ws_session=None, phase3_version=None, values=None, instruments=None,
                                            bypass_cooldown=False, sync_token=None, fault_ver=None):
        lock = getattr(self, '_stale_prefetch_lock', None)
        inflight = getattr(self, '_stale_prefetch_inflight', None)
        last_at = getattr(self, '_stale_prefetch_last_at', None)
        counts = getattr(self, '_ws_stale_prefetch', None)
        pool = getattr(self, '_cold_prefetch_pool', None)
        if any(part is None for part in (lock, inflight, last_at, counts, pool)):
            return

        pair_id = pair['id']
        maker_cid = str(pair.get('maker_cid') or '')
        market_key = hedge_inst.market.key
        timeout = 0.5
        is_live = mode == 'live'
        cooldown = (min(float(max_age) * _STALE_PREFETCH_LIVE_COOLDOWN_FRAC, _STALE_PREFETCH_LIVE_COOLDOWN_CAP)
                    if is_live else 1.0)
        eff_cooldown = _STALE_PREFETCH_LIVE_SYNC_MIN_GAP if (is_live and bypass_cooldown) else cooldown
        token = object()
        wake_failed = False

        def _mark_sync_failed_locked():
            nonlocal wake_failed
            if not (is_live and bypass_cooldown and gen is not None):
                return
            pending = getattr(self, '_stale_sync_pending', None)
            pend = pending.get(gen) if pending is not None else None
            if pend is not None and (sync_token is None or pend.get('token') is sync_token):
                pend['submit_failed'] = True
                wake_failed = True

        # 先在锁外检查已完结 future，确保叶锁内零外部对象调用。
        with lock:
            if getattr(self, 'shutdown_requested', False) or getattr(self, '_closed', False):
                return
            pending_snapshot = tuple(inflight.items())
        done_ids = [
            (pid, entry[1]) for pid, entry in pending_snapshot
            if entry[8] is not _PREFETCH_SUBMITTING and entry[8] is not None and entry[8].done()
        ]
        # 锁内仅校验与唯一 token 原子占位，绝不在持锁时调用 pool.submit 或 future.done()，消除 AB-BA 死锁。
        task_fault_ver = fault_ver
        with lock:
            if getattr(self, 'shutdown_requested', False) or getattr(self, '_closed', False):
                return
            for pid, entry_token in done_ids:
                cur = inflight.get(pid)
                if cur is not None and cur[1] is entry_token:
                    del inflight[pid]
            now = time.monotonic()
            if task_fault_ver is None:
                task_fault_ver = getattr(self, '_stale_fault_ver', 0)
            if is_live and bypass_cooldown and gen is not None:
                pending_map = getattr(self, '_stale_sync_pending', None)
                pend = pending_map.get(gen) if pending_map is not None else None
                if (pend is None or pend['completed'] or pend['submit_failed']
                        or now >= pend['deadline_mono']
                        or (sync_token is not None and pend.get('token') is not sync_token)):
                    return
                # 同步宽限提交的 HTTP 超时同步收紧至剩余宽限窗口，确保无外层 ticker 时也能按期唤醒收敛。
                timeout = min(timeout, max(0.05, pend['deadline_mono'] - now))
            if is_live:
                existing = inflight.get(pair_id)
                if existing is not None:
                    counts['skipped_inflight'] += 1
                    existing_sync_tok = existing[9] if len(existing) > 9 else None
                    same_owner = (
                        existing[2] == gen
                        and existing[3] == market_key
                        and existing[4] == ws_session
                        and existing[5] == phase3_version
                        and existing[6] == expected_epoch
                        and existing[7] == task_fault_ver
                        and (existing_sync_tok is None or existing_sync_tok is sync_token)
                    )
                    if bypass_cooldown and not same_owner:
                        _mark_sync_failed_locked()
                    elif bypass_cooldown:
                        counts['live_sync_wait'] += 1
                    else:
                        return
                    if not wake_failed:
                        return
                elif len(inflight) >= 2:
                    counts['skipped_capacity'] += 1
                    _mark_sync_failed_locked()
                    if not wake_failed:
                        return
            elif inflight:
                counts['skipped_inflight'] += 1
                return
            if not wake_failed:
                last = last_at.get(pair_id)
                if last is not None and now - last < eff_cooldown:
                    counts['skipped_cooldown'] += 1
                    _mark_sync_failed_locked()
                    if not wake_failed:
                        return
                elif last is None and len(last_at) >= 32:
                    oldest = next(iter(last_at))
                    if now - last_at[oldest] < cooldown:
                        counts['skipped_capacity'] += 1
                        _mark_sync_failed_locked()
                        if not wake_failed:
                            return
                    if not wake_failed:
                        del last_at[oldest]
                if not wake_failed:
                    last_at.pop(pair_id, None)
                    last_at[pair_id] = now
                    inflight[pair_id] = (
                        now + timeout, token, gen, market_key, ws_session,
                        phase3_version, expected_epoch, task_fault_ver, _PREFETCH_SUBMITTING, sync_token,
                    )
                    if is_live and bypass_cooldown:
                        counts['live_sync_submit'] += 1
        if wake_failed:
            self._notify_maker_step()
            return

        try:
            if is_live:
                live_ctx = (mode, pair_id, maker_cid, gen, expected_epoch,
                            ws_session, phase3_version, values, instruments, task_fault_ver, sync_token)
                future = pool.submit(self._run_hedge_shadow_prefetch, hedge_inst, dict(reservation),
                                     remaining_qty, max_age, timeout, live_ctx)
            else:
                future = pool.submit(self._run_hedge_shadow_prefetch, hedge_inst, dict(reservation),
                                     remaining_qty, max_age, timeout)
        except Exception:
            with lock:
                current = inflight.get(pair_id)
                if current is not None and current[1] is token:
                    del inflight[pair_id]
                counts['submit_error'] += 1
                _mark_sync_failed_locked()
            if wake_failed:
                self._notify_maker_step()
            return

        # 锁外读取 future.done()，严守叶锁零外部对象调用边界。
        already_done = future.done()
        with lock:
            current = inflight.get(pair_id)
            if current is not None and current[1] is token:
                if already_done:
                    del inflight[pair_id]
                else:
                    inflight[pair_id] = (
                        now + timeout, token, gen, market_key, ws_session,
                        phase3_version, expected_epoch, task_fault_ver, future, sync_token,
                    )
            counts['triggered'] += 1

        def clear_done(done_fut):
            cancelled = done_fut.cancelled()
            should_notify = False
            with lock:
                current = inflight.get(pair_id)
                if current is not None and current[1] is token:
                    del inflight[pair_id]
                if cancelled and is_live and gen is not None:
                    pending = getattr(self, '_stale_sync_pending', None)
                    pend = pending.get(gen) if pending is not None else None
                    if (pend is not None
                            and pend['pair_id'] == pair_id
                            and pend['market_key'] == market_key
                            and pend['ws_session'] == ws_session
                            and pend['phase3_version'] == phase3_version
                            and pend['expected_epoch'] == expected_epoch
                            and pend['fault_ver'] == task_fault_ver
                            and (sync_token is None or pend.get('token') is sync_token)):
                        pend['submit_failed'] = True
                        should_notify = True
            if should_notify:
                self._notify_maker_step()

        # A callback also runs when the pool cancels a queued future on shutdown.
        future.add_done_callback(clear_done)

    def _run_hedge_shadow_prefetch(self, hedge_inst, reservation, remaining_qty, max_age, timeout,
                                   live_ctx=None):
        sync_token = None
        if live_ctx is not None:
            if len(live_ctx) >= 11:
                (mode, pair_id, maker_cid, gen, expected_epoch,
                 ws_session, phase3_version, values, instruments, task_fault_ver, sync_token) = live_ctx[:11]
            elif len(live_ctx) >= 10:
                (mode, pair_id, maker_cid, gen, expected_epoch,
                 ws_session, phase3_version, values, instruments, task_fault_ver) = live_ctx[:10]
            else:
                (mode, pair_id, maker_cid, gen, expected_epoch,
                 ws_session, phase3_version, values, instruments) = live_ctx
                task_fault_ver = None
        else:
            mode = 'shadow'
            pair_id = gen = expected_epoch = ws_session = phase3_version = values = instruments = task_fault_ver = None
            maker_cid = ''
        lock = getattr(self, '_stale_prefetch_lock', None)
        counts = getattr(self, '_ws_stale_prefetch', None)
        latency = getattr(self, '_ws_stale_prefetch_ms', None)
        err_sub = getattr(self, '_ws_stale_prefetch_err_sub', None)
        if lock is None or counts is None or latency is None:
            return
        started = time.monotonic()
        elapsed_ms = None
        outcome = 'rest_error'
        rest_err_kind = None
        rest_book = None
        fetched_mono = None
        should_wake = False
        timings_out = []
        error_types_out = []
        try:
            if method_unhooked(self, 'fetch_opening_books', _ORIG_ENGINE_FETCH_OPENING_BOOKS):
                rest_book = self.fetch_opening_books(
                    [hedge_inst], timings=timings_out, timeout_seconds=timeout, error_types=error_types_out
                )[0]
            else:
                rest_book = self.fetch_opening_books([hedge_inst], timeout_seconds=timeout)[0]
            fetched_mono = time.monotonic()
            if rest_book is None:
                raise ValueError('rest_book_none')
            elapsed_ms = (fetched_mono - started) * 1000
            nu_kw = {}
            if mode == 'live' and hedge_inst.spec.quote != 'USDT' and 'hedge_exec_max_usd' in reservation:
                if reservation.get('hedge_leg') != 1 or instruments is None or values is None:
                    raise ValueError('fx_unavailable')
                check_now = self.clock()
                fx_band = self._trading_fx_band(instruments, check_now)
                _, _, nu_all, _ = maker._maker_fx_factors(instruments, fx_band, check_now, values)
                nu_kw = _supported_options(maker.check_resting_hedge_book, notional_upper_h=nu_all[1])
                if 'notional_upper_h' not in nu_kw:
                    raise ValueError('fx_unavailable')
            with risk_decimal_context(rounding=ROUND_FLOOR):
                ok, reason = maker.check_resting_hedge_book(reservation, rest_book, remaining_qty,
                                                           self.clock(), max_age, **nu_kw)
            if ok:
                outcome = 'rest_fresh_ok'
            elif reason == 'maker_hedge_book_stale':
                outcome = 'rest_stale'
            else:
                outcome = 'rest_fresh_adverse'
        except Exception as exc:
            t_row = timings_out[0] if timings_out and isinstance(timings_out[0], dict) else None
            raw_et = error_types_out[0] if error_types_out else None
            if isinstance(raw_et, tuple) and len(raw_et) == 2 and isinstance(raw_et[0], type):
                err_cls, err_msg = raw_et[0], str(raw_et[1] or '')
            elif isinstance(raw_et, type):
                err_cls, err_msg = raw_et, ''
            else:
                err_cls, err_msg = None, ''
            if ((err_cls is not None and err_cls.__name__ == 'RateLimited')
                    or type(exc).__name__ == 'RateLimited'
                    or (err_cls is ValueError and err_msg in ('rate_limited', 'dex_rate_limited'))
                    or (t_row and t_row.get('limiter_blocked') and t_row.get('queue_wait_ms') is None)):
                rest_err_kind = 'rest_err_limiter'
            elif (err_cls is not None and issubclass(err_cls, TimeoutError)) or isinstance(exc, TimeoutError):
                rest_err_kind = 'rest_err_timeout'
            elif ((err_cls is not None and issubclass(err_cls, OSError))
                  or isinstance(exc, OSError)
                  or (err_cls is ValueError and (err_msg == 'network_error' or err_msg.startswith('http_')))):
                rest_err_kind = 'rest_err_http'
            elif ((err_cls is not None and issubclass(err_cls, (ValueError, KeyError, TypeError, IndexError, ArithmeticError)))
                  or (isinstance(exc, (ValueError, KeyError, TypeError, IndexError, ArithmeticError))
                      and str(exc) != 'rest_book_none')):
                rest_err_kind = 'rest_err_parse'
            else:
                rest_err_kind = 'rest_err_other'
        finally:
            with lock:
                counts[outcome] += 1
                if outcome == 'rest_error' and rest_err_kind is not None and err_sub is not None:
                    err_sub[rest_err_kind] += 1
                if elapsed_ms is not None:
                    latency.append(elapsed_ms)
                pending_map = getattr(self, '_stale_sync_pending', None)
                pend = pending_map.get(gen) if (pending_map is not None and gen is not None) else None
                sync_token_current = (
                    sync_token is None
                    or (pend is not None
                        and pend.get('token') is sync_token
                        and not pend.get('completed')
                        and not pend.get('submit_failed')
                        and fetched_mono is not None
                        and fetched_mono < pend['deadline_mono'])
                )
                if (mode == 'live'
                        and gen is not None
                        and pair_id is not None
                        and rest_book is not None
                        and fetched_mono is not None
                        and outcome in ('rest_fresh_ok', 'rest_fresh_adverse')):
                    active_gen = self._stale_prefetch_active_gen.get((pair_id, maker_cid))
                    faults = self._stale_order_faults.get(gen)
                    pre_fault = (faults is not None and (
                        faults[0] or (faults[2] is not None and started < faults[2])
                    ))
                    if active_gen == gen and not pre_fault:
                        if outcome == 'rest_fresh_adverse':
                            # adverse 独立存储，绝不与正常 4 条缓存竞争淘汰。
                            self._stale_adverse_cache[gen] = _StalePrefetchRecord(
                                gen, pair_id, maker_cid, hedge_inst.market.key,
                                ws_session, phase3_version, expected_epoch,
                                rest_book, fetched_mono, True, remaining_qty, sync_token,
                            )
                            self._stale_prefetch_cache.pop(gen, None)
                            self._stale_fault_ver = getattr(self, '_stale_fault_ver', 0) + 1
                            counts['live_adverse_wake'] += 1
                            should_wake = True
                        elif gen not in self._stale_adverse_cache and sync_token_current:
                            prev = self._stale_prefetch_cache.get(gen)
                            if prev is None or fetched_mono >= prev.fetched_mono:
                                if gen not in self._stale_prefetch_cache and len(self._stale_prefetch_cache) >= 4:
                                    oldest_gen = next(iter(self._stale_prefetch_cache))
                                    del self._stale_prefetch_cache[oldest_gen]
                                self._stale_prefetch_cache[gen] = _StalePrefetchRecord(
                                    gen, pair_id, maker_cid, hedge_inst.market.key,
                                    ws_session, phase3_version, expected_epoch,
                                    rest_book, fetched_mono, False, remaining_qty, sync_token,
                                )
                if mode == 'live' and gen is not None:
                    if (pend is not None
                            and pend['pair_id'] == pair_id
                            and pend['maker_cid'] == maker_cid
                            and pend['market_key'] == hedge_inst.market.key
                            and pend['ws_session'] == ws_session
                            and pend['phase3_version'] == phase3_version
                            and pend['expected_epoch'] == expected_epoch
                            and (task_fault_ver is None or pend['fault_ver'] == task_fault_ver)
                            and (sync_token is None or pend.get('token') is sync_token)):
                        # 仅同身份/同水位/同令牌且未超时的任务标记完成；已过截止线的迟到返回仍唤醒主循环以便即刻计 live_sync_timeout 并撤单。
                        if (fetched_mono is None or fetched_mono < pend['deadline_mono']) and time.monotonic() < pend['deadline_mono']:
                            pend['completed'] = True
                        should_wake = True
        if should_wake:
            self._notify_maker_step()

    def _step_maker(self, pair, *, urgent=False, defer_shadow_prefetch=False, allow_live_sync=False):
        with risk_decimal_context(rounding=ROUND_FLOOR):
            result = self._step_maker_impl(pair, urgent=urgent, allow_live_sync=allow_live_sync)
        if pair['maker_phase'] != 'HEDGE_PENDING':
            self._clear_hedge_retry_state(pair)
        if pair['maker_phase'] not in ('RESTING', 'CANCEL_PENDING', 'HEDGE_PENDING'):
            self._clear_stale_order_state(pair['id'])
        if isinstance(result, _HedgeShadowPrefetch) and not defer_shadow_prefetch:
            self._maybe_submit_hedge_shadow_prefetch(*result)
            return None
        return result

    def _step_maker_impl(self, pair, *, urgent=False, allow_live_sync=False):
        phase = pair['maker_phase']
        result = self._advance_maker(pair, urgent=urgent, allow_live_sync=allow_live_sync)
        self._record_maker_transition(pair, phase)
        return result

    def _w7_resting_funding_breach(self, pair, instruments, now):
        try:
            values = pair['config_at_open']['values']
            rows, now = self._w7_release_guard(pair, instruments, values, self.opening_limits.restricted(values), now)
            pair['funding'] = rows
            return is_funding_near_open(rows, now)
        except Exception:
            return True

    def _advance_maker(self, pair, *, urgent=False, allow_live_sync=False):
        phase, now = pair['maker_phase'], self.clock()
        reservation = pair['maker_reservation']
        maker_leg, hedge_leg = reservation['maker_leg'], reservation['hedge_leg']
        instruments = [Instrument.load(raw) for raw in pair['instruments']]
        minimum = dec(pair['fill']['min_hedgeable_qty'])
        fetch_stale_hint = None
        fetch_bridge_tag = None

        def fetch_book(*, allow_rest_bridge=False, bridge_fault=False):
            nonlocal fetch_stale_hint, fetch_bridge_tag
            fetch_stale_hint = None
            fetch_bridge_tag = None
            key = instruments[hedge_leg].market.key
            epochs = {e[0]: e for e in pair.get('ws_epochs', ())}
            if self._leg_route(pair, instruments[hedge_leg]) == 'ws':
                try:
                    if 'hedge_ws_epoch' in pair and self.ws_session != pair.get('hedge_ws_session'):
                        fetch_stale_hint = 'ws_session_or_phase3_mismatch'
                        return None
                    if epochs and (self.ws_session != pair.get('ws_session')
                            or phase3_runtime(self.store, self.phase3_env)['version'] != pair.get('phase3_version')):
                        fetch_stale_hint = 'ws_session_or_phase3_mismatch'
                        return None
                    limits = self.opening_limits.restricted(pair['config_at_open']['values'])
                    expected = epochs.get(key, pair.get('hedge_ws_epoch'))
                    ws_book = self._ws_snapshot([instruments[hedge_leg]], limits, [expected] if expected else None)[0][0]
                    self._reset_live_bridge_continuous(pair)
                    return ws_book
                except AdmissionError as error:
                    try:
                        if error.reason in ('book_epoch', 'book_skew'):
                            fetch_stale_hint = error.reason
                        elif error.reason == 'book_stale':
                            eff_max_age = self._effective_book_age_seconds(pair)
                            fetch_stale_hint = self.ws_books.diagnose_book_stale(
                                instruments[hedge_leg], self.clock(), eff_max_age)
                            if allow_rest_bridge:
                                bridged, fetch_bridge_tag = self._try_live_rest_bridge(
                                    pair, instruments[hedge_leg], self.clock(), eff_max_age,
                                    fault=bridge_fault)
                                if bridged is not None:
                                    return bridged
                    except Exception:
                        pass
                    return None
            return self.fetch_opening_books([instruments[hedge_leg]], timeout_seconds=.6)[0]

        def record_stale(book, checked_at, max_age):
            sub = fetch_stale_hint
            if sub is None or sub == 'fresh':
                sub = 'book_invalid'
                try:
                    with risk_decimal_context(rounding=ROUND_FLOOR):
                        data = maker.book_dict(book)
                        local = dec(checked_at) - dec(data['received_at'])
                        exchange = dec(checked_at) - maker.book_time(data)
                        if local < 0 or exchange < 0:
                            sub = 'future_ts'
                        elif local <= dec(max_age) < exchange:
                            sub = 'exchange_ts_lag'
                        elif local > dec(max_age):
                            sub = 'feed_quiet_or_local_stall'
                            hint = self.ws_books.diagnose_book_stale(
                                instruments[hedge_leg], checked_at, float(max_age))
                            if hint in ('contract_quiet', 'feed_quiet_or_local_stall'):
                                sub = hint
                except Exception:
                    pass
            _inc_bounded(getattr(self, '_ws_stale_subreasons', None), f'maker_hedge:{sub}')

        def hedge_book(book, quantity):
            checked_at = self.clock()
            max_age = pair['config_at_open']['values'].get('max_book_age_seconds', 1)
            nu_kw = {}
            if hedge_leg == 1 and instruments[hedge_leg].spec.quote != 'USDT' and 'hedge_exec_max_usd' in reservation:
                try:
                    fx_band = self._trading_fx_band(instruments, checked_at)
                    _, _, nu_all, _ = maker._maker_fx_factors(
                        instruments, fx_band, checked_at, pair['config_at_open']['values'])
                    nu_kw = _supported_options(maker.check_resting_hedge_book, notional_upper_h=nu_all[hedge_leg])
                except Exception:
                    try:
                        _inc_bounded(getattr(self, '_ws_maker_adverse_subreasons', None), 'fx_unavailable')
                    except Exception:
                        pass
                    return False, 'maker_adverse_book'
            ok, reason = maker.check_resting_hedge_book(reservation, book, quantity, checked_at, max_age, **nu_kw)
            try:
                if not ok and reason == 'maker_hedge_book_stale':
                    record_stale(book, checked_at, max_age)
                elif not ok and reason == 'maker_adverse_book':
                    sub = maker.diagnose_resting_hedge_adverse(reservation, book, quantity, **nu_kw)
                    _inc_bounded(getattr(self, '_ws_maker_adverse_subreasons', None), sub)
            except Exception:
                pass
            return ok, reason
        if phase in ('RESTING','CANCEL_PENDING'):
            row = self.executor.order(pair['maker_cid'])
            deferred_urgent_cache_miss = False
            sentinel = pair.get('w7_source') == 'sentinel'
            if phase == 'RESTING':
                if sentinel and self._w7_resting_funding_breach(pair, instruments, self.clock()):
                    self._cancel_maker(pair, row, 'funding_near')
                    return
                fault = self.ws_books and self.ws_books.bus.hedge_fault(instruments[hedge_leg].market.key)
                if fault:
                    self._snapshot_hedge_faults(pair)
                if urgent or fault:
                    seen = dec(row['filled']) * instruments[maker_leg].multiplier
                    fetched_book = fetch_book(allow_rest_bridge=(not fault), bridge_fault=bool(fault))
                    if (not fault and allow_live_sync and fetched_book is None
                            and fetch_bridge_tag == 'cache_miss'
                            and _safe_stale_prefetch_mode() == 'live'):
                        # 仅纯 cache_miss 延迟至风险/停机/TTL/funding 与 poll_order_once 之后走非阻塞同步宽限。
                        deferred_urgent_cache_miss = True
                    else:
                        ok, reason = hedge_book(fetched_book, dec(reservation['quantity']) - seen)
                        if ok and fault:
                            _inc_bounded(getattr(self, '_ws_maker_adverse_subreasons', None), 'hedge_fault_recovered')
                            ok, reason = False, 'maker_adverse_book'
                        if not ok:
                            self._cancel_maker(pair, row, reason)
                            return
                has_f_grant = pair.get('optw3_funding_grant') is not None
                funding_near = (self._w7_resting_funding_breach(pair, instruments, self.clock()) if sentinel
                                else is_funding_near_open(pair['funding'], now))
                if sentinel:
                    now = self.clock()
                elif not funding_near and (
                        has_f_grant or any(dec(s['next']) - dec(now) < 1800 for s in pair['funding'])):
                    try:
                        live_funding = self._phase3_funding(instruments, cache_only=True)
                    except Exception:
                        live_funding = None
                    if live_funding is not None:
                        pair['funding'] = live_funding
                    if (is_funding_near_open(pair['funding'], now)
                            or (not has_f_grant and any(not 0 <= now - s.get('captured_at', -1e9) <= 60 for s in pair['funding']))):
                        funding_near = True
                    if has_f_grant:
                        f_stress = (pair.get('config_at_open') or {}).get('values', {}).get('funding_stress_seconds')
                        if (not live_funding
                                or not favorable_settlement_horizon_ok(pair['funding'], now, f_stress)
                                or any(not 0 <= now - s.get('captured_at', -1e9) < self._funding_ttl for s in pair['funding'])):
                            funding_near = True
                reason = ('maker_risk_gate' if self._maker_risk_breached(pair) else
                          'manual_close' if pair.get('manual_close_requested') else
                          'maker_stopped' if self._maker_stopped(pair) else 'maker_ttl' if now >= pair['expires_at'] else
                          'funding_near' if funding_near else None)
                if reason:
                    self._cancel_maker(pair, row, reason)
                    return
            if now-pair.get('last_poll_at',-1) >= .25:
                pair['last_poll_at'] = now
                try:
                    row = self.executor.poll_order_once(row)
                except Exception:
                    row = self.executor.order(row['cid'])
                    if phase == 'RESTING' and row['state'] != 'UNKNOWN':
                        self._cancel_maker(pair, row, 'maker_status_unavailable')
                        return
                # 订单轮询可能经历网络阻塞，后续成交停留与微量超时判定须使用最新时钟。
                now = self.clock()
            if row['state'] == 'UNKNOWN':
                pair['maker_phase'] = 'RECOVERY'
                self.alert('unknown_order')
                return
            seen = dec(row['filled']) * instruments[maker_leg].multiplier
            if phase == 'RESTING' and row['state'] != 'TERMINAL' and seen != dec(pair.get('M_seen', 0)) and seen < dec(reservation['quantity']):
                pair['M_seen'] = str(seen)
                # 部分成交缩小剩余量：在重注册前先按新剩余量复核可能已过时的大数量 adverse 缓存，避免误升为完整性故障。
                if _safe_stale_prefetch_mode() == 'live':
                    cur_rem_pf = dec(reservation['quantity']) - seen
                    lock_pf = getattr(self, '_stale_prefetch_lock', None)
                    adv_pf = None
                    if lock_pf is not None:
                        with lock_pf:
                            g_pf = self._stale_prefetch_active_gen.get(self._stale_order_key(pair))
                            adv_pf = self._stale_adverse_cache.get(g_pf) if g_pf is not None else None
                    if adv_pf is not None and cur_rem_pf < adv_pf.remaining_qty:
                        ok_pf, _ = hedge_book(adv_pf.book, cur_rem_pf)
                        if ok_pf:
                            with lock_pf:
                                if self._stale_adverse_cache.get(adv_pf.gen) is adv_pf:
                                    del self._stale_adverse_cache[adv_pf.gen]
                self._register_resting(pair, initial=False)
            pair['M_seen'] = str(seen)
            if row['state'] == 'TERMINAL':
                if seen > 0:
                    _inc_bounded(getattr(self, '_ws_funnel', None), 'maker_filled')
                self._record_maker_dwell(pair, now)
                if not seen and not pair.get('cancel_reason') and (row.get('post_only_cancelled') or row.get('rejected')):
                    pair['cancel_reason'] = 'post_only_rejected' if row.get('post_only_cancelled') else 'maker_rejected'
                pair.update(M_final=str(seen), maker_phase='SETTLING' if not seen else
                            'REDUCING' if self._maker_stopped(pair) or pair.get('cancel_reason') == 'maker_risk_gate'
                            else 'HEDGE_PENDING')
            elif phase == 'CANCEL_PENDING':
                age = self.clock()-pair['cancel_started_at']
                if age >= self.executor.confirm_timeout:
                    pair['maker_phase'] = 'RECOVERY'
                    self.alert('unknown_order')
                elif age >= 1.5 and pair['cancel_count'] == 1:
                    self._cancel_maker(pair,row,pair['cancel_reason'])
            elif seen >= minimum:
                self._cancel_maker(pair,row,'fill_lock_cancel')
            elif seen and now-pair.setdefault('oldest_unhedged_at', now) >= 1:
                self._cancel_maker(pair,row,'dust_timeout')
            elif sentinel and self._w7_resting_funding_breach(pair, instruments, self.clock()):
                self._cancel_maker(pair, row, 'funding_near')
            elif phase == 'RESTING' and now >= pair['expires_at']:
                self._cancel_maker(pair,row,'maker_ttl')
            else:
                mode = _safe_stale_prefetch_mode()
                hedge_inst = instruments[hedge_leg]
                hedge_key = hedge_inst.market.key
                is_ws_hedge = self._leg_route(pair, hedge_inst) == 'ws'
                eff_max_age = self._effective_book_age_seconds(pair)
                check_now = self.clock()
                live_ws_status = None
                near_or_bridged = False
                adverse_rec = None
                if mode == 'live' and is_ws_hedge and self.ws_books is not None:
                    live_ws_status = self._live_hedge_ws_status(pair, hedge_inst, check_now, eff_max_age)
                    st_reason, st_local, st_exch, current_epoch = live_ws_status
                    if st_reason != 'fresh' or max(st_local, st_exch) >= _STALE_PREFETCH_LIVE_TRIGGER_FRAC * eff_max_age:
                        near_or_bridged = True
                    lock = getattr(self, '_stale_prefetch_lock', None)
                    if lock is not None:
                        mono_chk = time.monotonic()
                        with lock:
                            g_chk = self._stale_prefetch_active_gen.get(self._stale_order_key(pair))
                            if g_chk is not None:
                                r_adv = self._stale_adverse_cache.get(g_chk)
                                b_chk = self._stale_bridge_state.get(g_chk)
                                if b_chk is not None and b_chk[0] is not None:
                                    near_or_bridged = True
                                pend_map = getattr(self, '_stale_sync_pending', None)
                                if pend_map is not None and g_chk in pend_map:
                                    near_or_bridged = True
                                if (r_adv is not None
                                        and r_adv.gen == g_chk
                                        and r_adv.market_key == hedge_key
                                        and r_adv.ws_session == self.ws_session
                                        and r_adv.phase3_version == self.phase3_version
                                        and (current_epoch is None or r_adv.expected_epoch == current_epoch)):
                                    if 0 <= mono_chk - r_adv.fetched_mono <= eff_max_age:
                                        near_or_bridged = True
                                        adverse_rec = r_adv
                                    else:
                                        del self._stale_adverse_cache[g_chk]
                if adverse_rec is not None:
                    cur_rem = dec(reservation['quantity']) - seen
                    ok_adv, _ = hedge_book(adverse_rec.book, cur_rem)
                    if not ok_adv or adverse_rec.remaining_qty <= cur_rem:
                        self._cancel_maker(pair, row, 'maker_adverse_book')
                        return
                    # 部分成交缩小剩余量且原 adverse 盘口按最新剩余量与 FX 已安全：原子清除旧记录恢复续取。
                    lock = getattr(self, '_stale_prefetch_lock', None)
                    if lock is not None:
                        with lock:
                            if self._stale_adverse_cache.get(adverse_rec.gen) is adverse_rec:
                                del self._stale_adverse_cache[adverse_rec.gen]
                periodic_due = now - pair.get('last_hedge_book_at', -1) >= .60
                if deferred_urgent_cache_miss or periodic_due or near_or_bridged:
                    cur_fault = bool(self.ws_books and self.ws_books.bus.hedge_fault(hedge_key))
                    if cur_fault:
                        self._snapshot_hedge_faults(pair)
                    fetched_book = fetch_book(allow_rest_bridge=(mode == 'live' and is_ws_hedge and not cur_fault),
                                              bridge_fault=cur_fault)
                    if sentinel and self._w7_resting_funding_breach(pair, instruments, self.clock()):
                        self._cancel_maker(pair, row, 'funding_near')
                        return
                    if (not cur_fault and allow_live_sync and mode == 'live' and is_ws_hedge
                            and fetched_book is None and fetch_bridge_tag == 'cache_miss'):
                        grace_ok, need_sync_submit, sync_gen, sync_epoch, sync_tok, sync_fver = (
                            self._try_arm_or_check_sync_grace(pair, hedge_inst, eff_max_age, self.clock())
                        )
                        if grace_ok:
                            if need_sync_submit:
                                return _HedgeShadowPrefetch(
                                    pair, hedge_inst, reservation,
                                    dec(reservation['quantity']) - seen, eff_max_age,
                                    'live', sync_gen, sync_epoch, self.ws_session, self.phase3_version,
                                    dict(pair['config_at_open']['values']), tuple(instruments),
                                    True, sync_tok, sync_fver,
                                )
                            return None
                    ok, reason = hedge_book(fetched_book, dec(reservation['quantity'])-seen)
                    if ok and cur_fault:
                        _inc_bounded(getattr(self, '_ws_maker_adverse_subreasons', None), 'hedge_fault_recovered')
                        ok, reason = False, 'maker_adverse_book'
                    if not ok:
                        self._cancel_maker(pair,row,reason)
                        return
                    if periodic_due:
                        pair['last_hedge_book_at'] = now
                cur_fault = bool(self.ws_books and self.ws_books.bus.hedge_fault(hedge_key))
                if not cur_fault and is_ws_hedge:
                    try:
                        if mode == 'shadow' and not urgent and hasattr(self.ws_books, 'book_age_snapshot'):
                            ages = self.ws_books.book_age_snapshot(hedge_inst, now)
                            shadow_max_age = float(pair['config_at_open']['values'].get('max_book_age_seconds', 1))
                            if ages is not None and 0.60 * shadow_max_age <= max(ages) < shadow_max_age:
                                return _HedgeShadowPrefetch(
                                    pair, hedge_inst, reservation,
                                    dec(reservation['quantity']) - seen, shadow_max_age,
                                    'shadow', None, None, self.ws_session, self.phase3_version,
                                    None, None,
                                )
                        elif mode == 'live' and self.ws_books is not None:
                            sched_now = self.clock()
                            st_reason, st_local, st_exch, current_epoch = self._live_hedge_ws_status(
                                pair, hedge_inst, sched_now, eff_max_age)
                            should_prefetch = False
                            if st_reason == 'fresh':
                                should_prefetch = max(st_local, st_exch) >= _STALE_PREFETCH_LIVE_TRIGGER_FRAC * eff_max_age
                            elif st_reason in _STALE_PREFETCH_BRIDGEABLE_STATUSES:
                                eff_age = None
                                lock = getattr(self, '_stale_prefetch_lock', None)
                                rec_cur = None
                                if lock is not None:
                                    with lock:
                                        g_cur = self._stale_prefetch_active_gen.get(self._stale_order_key(pair))
                                        rec_cur = self._stale_prefetch_cache.get(g_cur) if g_cur is not None else None
                                if rec_cur is not None and not rec_cur.adverse and rec_cur.expected_epoch == current_epoch:
                                    bdict_cur = maker.book_dict(rec_cur.book)
                                    sched_f = float(sched_now)
                                    recv_f = float(bdict_cur['received_at'])
                                    exch_f = float(maker.book_time(bdict_cur))
                                    mono_age_cur = time.monotonic() - rec_cur.fetched_mono
                                    if all(math.isfinite(v) for v in (sched_f, recv_f, exch_f, mono_age_cur)):
                                        eff_age = max(sched_f - recv_f, sched_f - exch_f, mono_age_cur)
                                should_prefetch = eff_age is None or eff_age >= _STALE_PREFETCH_LIVE_TRIGGER_FRAC * eff_max_age
                            if should_prefetch:
                                gen = self._ensure_stale_order_gen(pair, create=True)
                                if gen is not None:
                                    return _HedgeShadowPrefetch(
                                        pair, hedge_inst, reservation,
                                        dec(reservation['quantity']) - seen, eff_max_age,
                                        'live', gen, current_epoch, self.ws_session, self.phase3_version,
                                        dict(pair['config_at_open']['values']), tuple(instruments),
                                    )
                    except Exception:
                        lock = getattr(self, '_stale_prefetch_lock', None)
                        if lock is not None and mode == 'live':
                            with lock:
                                self._ws_stale_prefetch['live_schedule_error'] += 1
            return
        if phase == 'HEDGE_PENDING':
            if pair.get('pending_hedge_cid'):
                return [self.executor.order(pair['pending_hedge_cid'])]
            gap = dec(pair['M_final'])-dec(pair['H_filled'])
            quantity = maker.floor_step(gap, instruments[hedge_leg].common().spec.qty_step) if gap > 0 else dec(0)
            if gap <= 0:
                pair['maker_phase'] = 'SETTLING'
            elif self._maker_stopped(pair) or quantity < minimum or pair['hedge_attempts'] >= 2:
                pair['maker_phase'] = 'REDUCING'
            else:
                if (isinstance(pair.get('leg_routes'), dict) and not pair['hedge_attempts']
                        and not pair.get('hedge_track_frozen')):
                    pair['hedge_track_frozen'] = True
                    self.store.pair(pair)
                live_rest_meta_box = [None]
                causal_retry_active, causal_wm = self._active_hedge_retry_watermark(pair, instruments[hedge_leg])
                causal_sync_budget = dict(
                    fetches=0, other_fetches=0, deadline_mono=time.monotonic() + 0.6,
                    last_meta=None, other_books={},
                )
                rest_anchor = pair.get('rest_hedge_retry_anchor')
                rest_retry = (pair['hedge_attempts'] >= 1 and not causal_retry_active
                              and isinstance(pair.get('leg_routes'), dict))

                def rest_retry_valid(book):
                    return (book is causal_sync_budget.get('rest_book')
                            and self._rest_book_satisfies_retry_watermark(
                                pair, instruments[hedge_leg], book, rest_anchor,
                                req_start_mono=causal_sync_budget.get('req_start_mono'))[0])

                def _load_release_books():
                    live_rest_meta_box[0] = None
                    loaded = [None, None]
                    ws_legs = self._ws_legs_for(pair, instruments) if self.phase3_mode >= 2 else []
                    if rest_retry:
                        # One REST request budget across both legs and any UNSENT reprice.
                        if 'rest_book' not in causal_sync_budget:
                            indices = [hedge_leg]
                            if self._leg_route(pair, instruments[maker_leg]) == 'rest':
                                indices.append(maker_leg)
                            targets = [instruments[n] for n in indices]
                            req_start_mono = time.monotonic()
                            remaining = causal_sync_budget['deadline_mono'] - req_start_mono
                            if remaining < .05:
                                return loaded
                            fetched = self.fetch_opening_books(targets, timeout_seconds=min(.6, remaining))
                            if time.monotonic() > causal_sync_budget['deadline_mono']:
                                return loaded
                            causal_sync_budget['other_books'].update(zip(indices, fetched))
                            causal_sync_budget.update(req_start_mono=req_start_mono,
                                rest_book=causal_sync_budget['other_books'].get(hedge_leg))
                        if not rest_retry_valid(causal_sync_budget['rest_book']):
                            return loaded
                        for n, book in causal_sync_budget['other_books'].items():
                            loaded[n] = book
                            if book is not None:
                                pair['last_books'][n] = book.to_dict()
                        if instruments[maker_leg] in ws_legs:
                            try:
                                m_books, _ = self._ws_snapshot([instruments[maker_leg]],
                                    self.opening_limits.restricted(pair['config_at_open']['values']))
                                loaded[maker_leg] = m_books[0]
                            except AdmissionError:
                                pass
                        return loaded
                    if self.phase3_mode >= 2:
                        # 已绑定 WS 因果水位的对冲腿退订 ws_markets 后绝不可降级走普通 other REST 绕过校验。
                        if causal_retry_active and instruments[hedge_leg] not in ws_legs:
                            self._inc_causal_retry_diag('causal_retry_ws_unsubscribed')
                            return loaded
                        other = [
                            n for n, i in enumerate(instruments)
                            if i not in ws_legs and not (
                                isinstance(pair.get('leg_routes'), dict) and self._leg_route(pair, i) == 'ws'
                            )
                        ]
                        if other:
                            if causal_retry_active:
                                max_age_o = float(self._effective_book_age_seconds(pair))
                                need_other = []
                                now_o = self.clock()
                                for n in other:
                                    cached_o = causal_sync_budget['other_books'].get(n)
                                    ok_o = False
                                    if cached_o is not None:
                                        try:
                                            od = maker.book_dict(cached_o)
                                            ok_o = (0 <= dec(now_o) - dec(od['received_at']) <= dec(str(max_age_o))
                                                    and 0 <= dec(now_o) - maker.book_time(od) <= dec(str(max_age_o)))
                                        except Exception:
                                            ok_o = False
                                    if ok_o:
                                        loaded[n] = cached_o
                                    else:
                                        need_other.append(n)
                                if need_other and causal_sync_budget['other_fetches'] < 1:
                                    rem_o = causal_sync_budget['deadline_mono'] - time.monotonic()
                                    if rem_o >= 0.05:
                                        causal_sync_budget['other_fetches'] += 1
                                        fallback = self.fetch_opening_books(
                                            [instruments[n] for n in need_other], timeout_seconds=min(0.6, rem_o))
                                        if time.monotonic() <= causal_sync_budget['deadline_mono']:
                                            for n, book in zip(need_other, fallback):
                                                loaded[n] = book
                                                if book is not None:
                                                    causal_sync_budget['other_books'][n] = book
                                                    pair['last_books'][n] = book.to_dict()
                            else:
                                fallback = self.fetch_opening_books([instruments[n] for n in other], timeout_seconds=.6)
                                for n, book in zip(other, fallback):
                                    loaded[n] = book
                                    if book is not None:
                                        pair['last_books'][n] = book.to_dict()
                        if instruments[hedge_leg] in ws_legs:
                            loaded[hedge_leg] = None
                            if causal_retry_active:
                                lim_c = self.opening_limits.restricted(pair['config_at_open']['values'])
                                exp_c = self._expected_hedge_epoch(pair, instruments[hedge_leg].market.key)
                                try:
                                    ws_adv = self._try_causal_ws_upgrade(
                                        pair, instruments[hedge_leg], lim_c, exp_c, causal_wm, require_causal=True)
                                except AdmissionError:
                                    # 代次/完整性故障直接 fail-closed，绝不降级走 REST。
                                    self._inc_causal_retry_diag('causal_retry_ws_integrity_abort')
                                    return loaded
                                if ws_adv is not None:
                                    self._inc_causal_retry_diag('causal_retry_ws_advanced')
                                    loaded[hedge_leg] = ws_adv
                                    pair['last_books'][hedge_leg] = ws_adv.to_dict()
                                else:
                                    self._inc_causal_retry_diag('causal_retry_ws_rejected')
                                    max_age_h = self._effective_book_age_seconds(pair)
                                    # IOC 重试严禁复用发送前旧预取缓存；若本轮 UNSENT 重定价前已拉取过因果合格的新 REST 则先复用防重复阻塞锁。
                                    reused_meta = causal_sync_budget.get('last_meta')
                                    if reused_meta is not None:
                                        ok_re, _, _ = self._validate_live_rest_meta(
                                            pair, instruments[hedge_leg], reused_meta['book'], reused_meta,
                                            self.clock(), max_age_h, allow_ws_fresh=True, causal_retry=True)
                                        if ok_re:
                                            loaded[hedge_leg] = reused_meta['book']
                                            live_rest_meta_box[0] = reused_meta
                                            pair['last_books'][hedge_leg] = reused_meta['book'].to_dict()
                                    if loaded[hedge_leg] is None and causal_sync_budget['fetches'] < 1:
                                        ok_h, ep_h, _ = self._check_live_hedge_ws_integrity(
                                            pair, instruments[hedge_leg], self.clock(), max_age_h,
                                            allow_ws_fresh=True, causal_retry=True)
                                        # 实际请求前重算剩余预算，并与对冲前其它 REST 共享同一绝对截止时间。
                                        rem_budget = causal_sync_budget['deadline_mono'] - time.monotonic()
                                        if rem_budget >= 0.05 and ok_h and ep_h is not None:
                                            lock = getattr(self, '_stale_prefetch_lock', None)
                                            active_gen_h = self._ensure_stale_order_gen(pair, create=True)
                                            if active_gen_h is not None and lock is not None:
                                                with lock:
                                                    pre_fault_ver = getattr(self, '_stale_fault_ver', 0)
                                                req_start_mono = time.monotonic()
                                                rem_now = causal_sync_budget['deadline_mono'] - req_start_mono
                                                if rem_now >= 0.05:
                                                    causal_sync_budget['fetches'] += 1
                                                    fallback_h = self.fetch_opening_books(
                                                        [instruments[hedge_leg]], timeout_seconds=min(0.6, rem_now))
                                                    sync_mono = time.monotonic()
                                                    rest_h = fallback_h[0] if fallback_h else None
                                                    try:
                                                        ws_after_adv = self._try_causal_ws_upgrade(
                                                            pair, instruments[hedge_leg], lim_c, exp_c, causal_wm, require_causal=True)
                                                    except AdmissionError:
                                                        self._inc_causal_retry_diag('causal_retry_ws_integrity_abort')
                                                        return loaded
                                                    if ws_after_adv is not None:
                                                        self._inc_causal_retry_diag('causal_retry_ws_advanced')
                                                        loaded[hedge_leg] = ws_after_adv
                                                        pair['last_books'][hedge_leg] = ws_after_adv.to_dict()
                                                    elif rest_h is not None and sync_mono <= causal_sync_budget['deadline_mono']:
                                                        ok_causal_r, _ = self._rest_book_satisfies_retry_watermark(
                                                            pair, instruments[hedge_leg], rest_h, causal_wm, req_start_mono=req_start_mono)
                                                        ok_after, ep_after, _ = self._check_live_hedge_ws_integrity(
                                                            pair, instruments[hedge_leg], self.clock(), max_age_h,
                                                            allow_ws_fresh=True, causal_retry=True)
                                                        with lock:
                                                            fault_ver_ok = (
                                                                self._stale_prefetch_active_gen.get(self._stale_order_key(pair)) == active_gen_h
                                                                and getattr(self, '_stale_fault_ver', 0) == pre_fault_ver
                                                            )
                                                        if ok_causal_r and ok_after and ep_after == ep_h and fault_ver_ok:
                                                            self._inc_causal_retry_diag('causal_retry_rest_ok')
                                                            meta_r = dict(
                                                                book=rest_h, gen=active_gen_h, epoch=ep_after,
                                                                fetched_mono=sync_mono, fault_ver=pre_fault_ver,
                                                                causal_retry=True,
                                                                retry_attempt=int(pair.get('hedge_attempts') or 0),
                                                                retry_cid=(causal_wm.get('cid') if isinstance(causal_wm, dict) else None),
                                                                req_start_mono=req_start_mono,
                                                            )
                                                            loaded[hedge_leg] = rest_h
                                                            live_rest_meta_box[0] = meta_r
                                                            causal_sync_budget['last_meta'] = meta_r
                                                            pair['last_books'][hedge_leg] = rest_h.to_dict()
                                                        else:
                                                            self._inc_causal_retry_diag('causal_retry_rest_rejected')
                                                    elif rest_h is not None:
                                                        self._inc_causal_retry_diag('causal_retry_rest_budget_exceeded')
                            else:
                                ws_hedge = fetch_book()
                                if ws_hedge is not None:
                                    loaded[hedge_leg] = ws_hedge
                                    pair['last_books'][hedge_leg] = ws_hedge.to_dict()
                                elif _safe_stale_prefetch_mode() == 'live':
                                    max_age_h = self._effective_book_age_seconds(pair)
                                    ok_h, ep_h, _ = self._check_live_hedge_ws_integrity(
                                        pair, instruments[hedge_leg], self.clock(), max_age_h)
                                    if ok_h:
                                        cached_meta = self._get_live_hedge_cached_book(
                                            pair, instruments[hedge_leg], self.clock(), max_age_h, ep_h)
                                        if cached_meta is not None:
                                            lock = getattr(self, '_stale_prefetch_lock', None)
                                            if lock is not None:
                                                with lock:
                                                    self._ws_stale_prefetch['live_hedge_cache_rescued'] += 1
                                            loaded[hedge_leg] = cached_meta['book']
                                            live_rest_meta_box[0] = cached_meta
                                            pair['last_books'][hedge_leg] = cached_meta['book'].to_dict()
                                        else:
                                            lock = getattr(self, '_stale_prefetch_lock', None)
                                            pre_fault_ver = None
                                            active_gen_h = self._ensure_stale_order_gen(pair, create=True)
                                            if active_gen_h is not None and lock is not None:
                                                with lock:
                                                    pre_fault_ver = getattr(self, '_stale_fault_ver', 0)
                                                fallback_h = self.fetch_opening_books([instruments[hedge_leg]], timeout_seconds=.6)
                                                sync_mono = time.monotonic()
                                                rest_h = fallback_h[0] if fallback_h else None
                                                # 同步补取返回后立即重验 WS：若 WS 已恢复新鲜优先取 WS，否则复核完整性与故障版本阻断 TOCTOU。
                                                ws_after = fetch_book()
                                                if ws_after is not None:
                                                    loaded[hedge_leg] = ws_after
                                                    pair['last_books'][hedge_leg] = ws_after.to_dict()
                                                elif rest_h is not None:
                                                    ok_after, ep_after, _ = self._check_live_hedge_ws_integrity(
                                                        pair, instruments[hedge_leg], self.clock(), max_age_h)
                                                    with lock:
                                                        fault_ver_ok = (
                                                            self._stale_prefetch_active_gen.get(self._stale_order_key(pair)) == active_gen_h
                                                            and getattr(self, '_stale_fault_ver', 0) == pre_fault_ver
                                                        )
                                                    if ok_after and ep_h is not None and ep_after == ep_h and fault_ver_ok:
                                                        with lock:
                                                            self._ws_stale_prefetch['live_hedge_sync_rescued'] += 1
                                                        loaded[hedge_leg] = rest_h
                                                        live_rest_meta_box[0] = dict(
                                                            book=rest_h, gen=active_gen_h, epoch=ep_after,
                                                            fetched_mono=sync_mono, fault_ver=pre_fault_ver,
                                                        )
                                                        pair['last_books'][hedge_leg] = rest_h.to_dict()
                        if instruments[maker_leg] in ws_legs and self.ws_books is not None:
                            try:
                                lim_m = self.opening_limits.restricted(pair['config_at_open']['values'])
                                m_books, _ = self.ws_books.read_books(
                                    [instruments[maker_leg]], self.clock(),
                                    max_age=float(lim_m.book_age_seconds), max_skew_ms=float(lim_m.book_skew_ms))
                                if m_books and m_books[0] is not None:
                                    loaded[maker_leg] = m_books[0]
                                    pair['last_books'][maker_leg] = m_books[0].to_dict()
                            except Exception:
                                loaded[maker_leg] = None
                    else:
                        if causal_retry_active:
                            # 已绑定 WS 因果水位的对冲腿在 phase3_mode 降级 <2 后绝不可降级走普通 REST 绕过校验。
                            self._inc_causal_retry_diag('causal_retry_ws_unsubscribed')
                            return loaded
                        loaded[hedge_leg] = fetch_book()
                        if loaded[hedge_leg] is not None:
                            pair['last_books'][hedge_leg] = loaded[hedge_leg].to_dict()
                        try:
                            m_fresh = self.fetch_opening_books([instruments[maker_leg]], timeout_seconds=.6)
                            loaded[maker_leg] = m_fresh[0] if m_fresh else None
                            if loaded[maker_leg] is not None:
                                pair['last_books'][maker_leg] = loaded[maker_leg].to_dict()
                        except Exception:
                            loaded[maker_leg] = None
                    return loaded

                def _claim_reprice_after_release_reject(sent_cid, hedge_reject):
                    if (hedge_reject != {'stage': 'release', 'reason': 'maker_adverse_book'}
                            or 'hedge_emergency_limit_price' not in reservation):
                        return None
                    with self.executor.lock, self.store.transaction():
                        persisted = self.executor.order(sent_cid)
                        if (persisted is None or persisted.get('state') != 'UNSENT'
                                or persisted.get('oid') is not None
                                or 'filled' not in persisted or persisted['filled'] is None
                                or isinstance(persisted['filled'], bool)):
                            return None
                        try:
                            if dec(persisted['filled']) != 0:
                                return None
                        except (ValueError, TypeError, ArithmeticError):
                            return None
                        current = self.store.get_pair(pair['id'])
                        if (not current or current.get('maker_phase') != 'HEDGE_PENDING'
                                or current.get('pending_hedge_cid')
                                or current.get('hedge_release_repriced')
                                or current.get('hedge_attempts', 0) >= 2
                                or self._maker_stopped(current)):
                            return None
                        orders = self.executor.orders(pair_id=pair['id'], exclude_states=('SHADOW', 'UNSENT'))
                        if any(o['state'] in (*NONTERMINAL, 'INTENT') for o in orders):
                            return None
                        cur_gap = dec(current['M_final']) - dec(current['H_filled'])
                        cur_qty = maker.floor_step(cur_gap, instruments[hedge_leg].common().spec.qty_step) if cur_gap > 0 else dec(0)
                        if cur_gap <= 0 or cur_qty < minimum:
                            return None
                        current['hedge_release_repriced'] = True
                        self.store.pair(current)
                        self.store.event('HEDGE_REJECTED', dict(
                            pair_id=pair['id'], cid=sent_cid, retry=True, **hedge_reject))
                        pair.clear()
                        pair.update(current)
                        return cur_qty

                cur_quantity = quantity
                for attempt_idx in range(2):
                    release_books = _load_release_books()
                    if rest_retry and release_books[hedge_leg] is None:
                        pair['hedge_rejection'] = dict(stage='select', reason='maker_hedge_book_stale')
                        self.store.event('HEDGE_REJECTED', dict(pair_id=pair['id'], **pair['hedge_rejection']))
                        pair['maker_phase'] = 'REDUCING'
                        return
                    hedge_price = reservation['hedge_limit_price']
                    select_note = None
                    if 'hedge_emergency_limit_price' in reservation:
                        if release_books[hedge_leg] is None:
                            pair['hedge_rejection'] = dict(stage='select', reason='maker_hedge_book_stale')
                            self.store.event('HEDGE_REJECTED', dict(pair_id=pair['id'], stage='select',
                                                                    reason='maker_hedge_book_stale'))
                            pair['maker_phase'] = 'REDUCING'
                            return
                        try:
                            maker_row = self.executor.order(pair['maker_cid']) or {}
                            raw_fill_px = maker_row.get('vwap') or maker_row.get('average_price')
                            maker_fill_px = None
                            if raw_fill_px is not None and not isinstance(raw_fill_px, bool):
                                try:
                                    maker_fill_px = dec(raw_fill_px) / instruments[maker_leg].multiplier
                                except (TypeError, ValueError, ArithmeticError):
                                    maker_fill_px = None
                            hedge_fees = self.fees_for(instruments, self.clock())
                            select_now = self.clock()
                            select_fx = self._trading_fx_band(instruments, select_now)
                            leg_limit_sel = getattr(getattr(self, 'limits', None), 'leg', None)
                            sel_opts = (
                                _supported_options(maker.select_hedge_price, max_leg_usd=leg_limit_sel)
                                if leg_limit_sel is not None else {}
                            )
                            chosen, select_note = maker.select_hedge_price(
                                reservation, pair, release_books[hedge_leg], release_books[maker_leg],
                                cur_quantity, instruments, hedge_fees, select_now,
                                pair['config_at_open']['values'].get('max_book_age_seconds', 1),
                                maker_fill_price=maker_fill_px, fx_band=select_fx,
                                **sel_opts)
                        except Exception as error:
                            chosen, select_note = None, self._sanitize_reject_reason(error)
                        if chosen is None:
                            pair['hedge_rejection'] = dict(stage='select', reason=select_note or 'maker_adverse_book')
                            self.store.event('HEDGE_REJECTED', dict(pair_id=pair['id'], stage='select',
                                                                    reason=select_note or 'maker_adverse_book'))
                            pair['maker_phase'] = 'REDUCING'
                            return
                        hedge_price = str(chosen)
                        if select_note == 'emergency_hedge':
                            self.store.event('HEDGE_EMERGENCY_PRICED', dict(
                                pair_id=pair['id'], limit=reservation['hedge_limit_price'],
                                selected=hedge_price, emergency_cap=reservation['hedge_emergency_limit_price']))
                    intent = dict(self.new_intent(pair, hedge_leg, cur_quantity, hedge_price, False),
                                  role='hedge_open', time_in_force='IOC', reserved_hedge_authorized=True)
                    hedge_reject = {}
                    sent_hedge_book_exch_box = [None]
                    def authorize(order):
                        try:
                            if self._maker_stopped(pair):
                                raise ValueError('reserved_hedge_stopped')
                            self.external.check_order(order)
                            self.limits.check_order(order)
                            def release():
                                try:
                                    if release_books[hedge_leg] is None:
                                        raise ValueError('maker_hedge_book_stale')
                                    used_books = self._maker_release(
                                        pair, order, instruments, release_books,
                                        live_rest_meta=live_rest_meta_box[0],
                                    )
                                    # The SENT commit and release checks can exhaust the
                                    # ten seconds or funding/FX/book deadlines certified by authorize_reserved_hedge.
                                    snap_rel = self.account_cache.read()
                                    if self.store.meta('account_snapshot_error') or self.stops or self._maker_stopped(pair):
                                        raise ValueError('reserved_hedge_stopped')
                                    with risk_decimal_context(rounding=ROUND_CEILING):
                                        h_qty_rel = dec(order['quantity']) * instruments[hedge_leg].multiplier
                                        h_px_rel = dec(order['price']) / instruments[hedge_leg].multiplier
                                        hedge_exec_native_px = None
                                        if hedge_leg == 1:
                                            h_bk_rel = used_books[hedge_leg] if isinstance(used_books[hedge_leg], dict) else used_books[hedge_leg].to_dict()
                                            h_lv_rel = sorted(((dec(p), dec(q)) for p, q in h_bk_rel['bids'] if dec(p) > 0 and dec(q) > 0), reverse=True)
                                            h_fl_rel = walk(h_lv_rel, quantity=h_qty_rel)
                                            if dec(h_fl_rel['qty']) != h_qty_rel:
                                                raise ValueError('maker_adverse_book')
                                            exec_notional = max(dec(h_fl_rel['notional']), h_qty_rel * h_px_rel)
                                            hedge_exec_native_px = max(dec(order['price']), exec_notional / dec(order['quantity']))
                                    rel_cert = None
                                    if hasattr(self.limits, 'recheck_reserved_release'):
                                        rel_cert = self.limits.recheck_reserved_release(
                                            order['cid'], snap_rel,
                                            **_supported_options(
                                                self.limits.recheck_reserved_release,
                                                hedge_exec_price=hedge_exec_native_px,
                                                funding_ttl=self._funding_ttl,
                                                pair_funding=pair['funding'],
                                            ),
                                        )
                                    # 最终纯内存复核：若采纳了 REST 桥接盘口，先按实际来源强制复核完整性（模式/归属变更直接拒单），
                                    # 所有可能触及 DB/runtime 的检查完成后再取最终时钟验证双时间戳与版本。
                                    lim_rel = self.opening_limits.restricted(pair['config_at_open']['values'])
                                    h_res_rel = dict(reservation, hedge_limit_price=str(h_px_rel))
                                    final_hedge_book = used_books[hedge_leg]
                                    if rest_retry and not rest_retry_valid(final_hedge_book):
                                        raise AdmissionError('book_stale')
                                    used_rest_post_db = (
                                        live_rest_meta_box[0] is not None
                                        and final_hedge_book is live_rest_meta_box[0]['book']
                                    )
                                    is_causal_post_db = (
                                        used_rest_post_db
                                        and causal_retry_active
                                        and live_rest_meta_box[0].get('causal_retry') is True
                                    )
                                    r_post_db = None
                                    switched_to_ws_post_db = False
                                    if used_rest_post_db:
                                        ok_post_db, ep_post_db, r_post_db = self._validate_live_rest_meta(
                                            pair, instruments[hedge_leg], final_hedge_book,
                                            live_rest_meta_box[0], self.clock(), lim_rel.book_age_seconds,
                                            allow_ws_fresh=True, causal_retry=is_causal_post_db)
                                        if not ok_post_db:
                                            if r_post_db == 'fault_ver_changed':
                                                raise ValueError('maker_adverse_book')
                                            raise AdmissionError(
                                                'book_epoch'
                                                if r_post_db in (
                                                    'book_epoch', 'ws_session_or_phase3_mismatch',
                                                    'integrity_fault', 'provenance_mismatch')
                                                else 'book_stale'
                                            )
                                        if r_post_db == 'fresh':
                                            ws_post_up = self._try_causal_ws_upgrade(
                                                pair, instruments[hedge_leg], lim_rel, ep_post_db,
                                                causal_wm if is_causal_post_db else None,
                                                require_causal=is_causal_post_db)
                                            if ws_post_up is not None:
                                                final_hedge_book = ws_post_up
                                                switched_to_ws_post_db = True
                                    elif causal_retry_active:
                                        # DB 复核前已采用 WS 来源：DB 复核后同样必须复核 WS session/epoch/因果水位，杜绝 DB 期间换代漏检。
                                        ok_ws_db, ep_ws_db, r_ws_db = self._check_live_hedge_ws_integrity(
                                            pair, instruments[hedge_leg], self.clock(), lim_rel.book_age_seconds,
                                            allow_ws_fresh=True, causal_retry=True)
                                        if not ok_ws_db or r_ws_db != 'fresh':
                                            raise AdmissionError(
                                                'book_epoch'
                                                if r_ws_db in (
                                                    'book_epoch', 'ws_session_or_phase3_mismatch',
                                                    'integrity_fault', 'provenance_mismatch')
                                                else 'book_stale'
                                            )
                                        ws_post_cur = self._try_causal_ws_upgrade(
                                            pair, instruments[hedge_leg], lim_rel, ep_ws_db,
                                            causal_wm, require_causal=True)
                                        if ws_post_cur is None:
                                            raise AdmissionError('book_stale')
                                        if ws_post_cur is not final_hedge_book:
                                            final_hedge_book = ws_post_cur
                                            switched_to_ws_post_db = True
                                    if switched_to_ws_post_db and hedge_leg == 1 and hedge_exec_native_px is not None:
                                        # DB 敞口复核后切回 WS：若卖腿实际成交名义额高于已认证值或深度不足，fail-closed 拒发防敞口证明失配。
                                        with risk_decimal_context(rounding=ROUND_CEILING):
                                            sw_bk = final_hedge_book if isinstance(final_hedge_book, dict) else final_hedge_book.to_dict()
                                            sw_lv = sorted(((dec(p), dec(q)) for p, q in sw_bk['bids'] if dec(p) > 0 and dec(q) > 0), reverse=True)
                                            sw_fl = walk(sw_lv, quantity=h_qty_rel)
                                            if dec(sw_fl['qty']) != h_qty_rel:
                                                self._inc_causal_retry_diag('causal_retry_post_db_sell_reject')
                                                raise ValueError('maker_adverse_book')
                                            sw_notional = max(dec(sw_fl['notional']), h_qty_rel * h_px_rel)
                                            sw_exec_px = max(dec(order['price']), sw_notional / dec(order['quantity']))
                                            if sw_exec_px > hedge_exec_native_px:
                                                self._inc_causal_retry_diag('causal_retry_post_db_sell_reject')
                                                raise ValueError('maker_adverse_book')
                                    check_rest = used_rest_post_db and not switched_to_ws_post_db
                                    if check_rest and not self._recheck_live_rest_meta_memory(
                                            pair, live_rest_meta_box[0], lim_rel.book_age_seconds):
                                        raise ValueError('maker_adverse_book')
                                    w7_fresh_funding = None
                                    if pair.get('w7_source') == 'sentinel':
                                        w7_values = pair['config_at_open']['values']
                                        w7_fresh_funding, _ = self._w7_release_guard(
                                            pair, instruments, w7_values, lim_rel, self.clock(), hedge=True)
                                        if not self._w7_funding_equivalent(w7_fresh_funding, pair['funding']):
                                            raise AdmissionError('funding_unavailable')
                                    final_now = self.clock()
                                    if check_rest and not self._recheck_live_rest_meta_memory(
                                            pair, live_rest_meta_box[0], lim_rel.book_age_seconds, blocking=False):
                                        raise ValueError('maker_adverse_book')
                                    nu_rel_kw = {}
                                    if (hedge_leg == 1 and instruments[hedge_leg].spec.quote != 'USDT'
                                            and 'hedge_exec_max_usd' in reservation):
                                        fx_rel = self._trading_fx_band(instruments, final_now)
                                        _, _, nu_rel_all, _ = maker._maker_fx_factors(
                                            instruments, fx_rel, final_now, pair['config_at_open']['values'])
                                        nu_rel_kw = _supported_options(
                                            maker.require_reserved_book, notional_upper_h=nu_rel_all[hedge_leg])
                                    maker.require_reserved_book(
                                        h_res_rel, final_hedge_book, h_qty_rel, final_now, lim_rel.book_age_seconds,
                                        **nu_rel_kw,
                                    )
                                    try:
                                        sent_hedge_book_exch_box[0] = str(maker.book_time(maker.book_dict(final_hedge_book)))
                                    except Exception:
                                        sent_hedge_book_exch_box[0] = None
                                    if h_px_rel != dec(reservation['hedge_limit_price']):
                                        m_bk = used_books[maker_leg]
                                        if m_bk is None:
                                            raise ValueError('review_rejected')
                                        mb_d = m_bk if isinstance(m_bk, dict) else m_bk.to_dict()
                                        m_r = dec(mb_d['received_at'])
                                        m_b = m_r if mb_d.get('exchange_at') is None else dec(mb_d['exchange_at'])
                                        if not (0 <= dec(final_now) - m_r <= lim_rel.book_age_seconds
                                                and 0 <= dec(final_now) - m_b <= lim_rel.book_age_seconds):
                                            raise ValueError('review_rejected')
                                    if rel_cert is not None:
                                        chk_res, cert_sn, cert_fx_coins = rel_cert
                                        maker._recheck_reserved_hedge_ttl(
                                            chk_res, cert_sn, final_now,
                                            pair_funding=pair['funding'], funding_ttl=self._funding_ttl,
                                        )
                                        for coin in cert_fx_coins:
                                            usd_value(dec(1), coin, cert_sn.get('external_fx', {}), final_now, upper=True)
                                    elif any(row.get('history_ok') is not True
                                             or not (0 <= dec(final_now) - dec(row['captured_at']) < dec(self._funding_ttl))
                                             or dec(row['next']) - dec(final_now) < open_buffer_seconds(row)
                                             for row in pair['funding']):
                                        raise ValueError('open_gate_changed')
                                    if w7_fresh_funding is not None:
                                        self._w7_release_guard_memory(pair, w7_fresh_funding, w7_values, final_now)
                                        self._require_w7_release_funding(pair['funding'], final_now)
                                except Exception as error:
                                    hedge_reject['stage'] = 'release'
                                    hedge_reject['reason'] = self._sanitize_reject_reason(error)
                                    raise
                            return release
                        except Exception as error:
                            if 'reason' not in hedge_reject:
                                hedge_reject['stage'] = 'send'
                                hedge_reject['reason'] = self._sanitize_reject_reason(error)
                            raise
                    exec_failed = False
                    try:
                        row = self.executor.execute_reserved_hedge(intent, authorize_send=authorize)
                    except Exception as error:
                        exec_failed = True
                        if 'reason' not in hedge_reject:
                            hedge_reject['stage'] = 'execute'
                            hedge_reject['reason'] = self._sanitize_reject_reason(error)
                        row = self.executor.order(intent['cid'])
                    if row is None or (exec_failed and row.get('state') not in ('UNSENT', 'REJECTED')):
                        if hedge_reject:
                            pair['hedge_rejection'] = dict(hedge_reject)
                            self.store.event('HEDGE_REJECTED', dict(pair_id=pair['id'], cid=intent['cid'], **hedge_reject))
                        pair['maker_phase'] = 'RECOVERY'
                        self.alert('unknown_order')
                        return
                    if row['state'] in ('UNSENT', 'REJECTED'):
                        if attempt_idx == 0:
                            retry_qty = _claim_reprice_after_release_reject(intent['cid'], hedge_reject)
                            if retry_qty is not None:
                                cur_quantity = retry_qty
                                continue
                        if hedge_reject:
                            pair['hedge_rejection'] = dict(hedge_reject)
                            self.store.event('HEDGE_REJECTED', dict(pair_id=pair['id'], cid=intent['cid'], **hedge_reject))
                        pair['maker_phase'] = 'REDUCING'
                        return
                    if row['state'] == 'UNKNOWN':
                        pair['maker_phase'] = 'RECOVERY'
                        self.alert('unknown_order')
                        return
                    pair.update(pending_hedge_cid=row['cid'], pending_hedge_deadline=self.clock()+self.executor.confirm_timeout)
                    if sent_hedge_book_exch_box[0] is not None:
                        pair['pending_hedge_book_exch_at'] = sent_hedge_book_exch_box[0]
                    else:
                        pair.pop('pending_hedge_book_exch_at', None)
                    pair.pop('hedge_retry_watermark', None)
                    pair.pop('rest_hedge_retry_anchor', None)
                    return [row]
            return
        if phase in ('RESERVED','POST_SENT','RECOVERY'):
            pair['maker_phase'] = 'RECOVERY'
            self.executor.flush()
            with self.executor.lock:
                for row in self.executor.iter_orders(pair_id=pair['id'], states=('INTENT',)):
                    if row['cid'] not in self.executor.owned:
                        self.executor.save(dict(row, state='UNSENT', reason='orphan_before_send',
                                                accounting_pending=False), 'UNSENT')
            rows = self.executor.orders(pair_id=pair['id'], states=NONTERMINAL)
            if not rows:
                self._maker_recovery_backoff.pop(pair['id'], None)
                return rows
            cids = tuple(sorted(r['cid'] for r in rows))
            rec = self._maker_recovery_backoff.get(pair['id'])
            now_rec = self.clock()
            if (rec is not None
                    and rec['cids'] == cids
                    and rec['last_at'] <= now_rec < rec['next_poll_at']):
                return None
            return rows
        if phase not in ('REDUCING','SETTLING'):
            raise ValueError('invalid_maker_phase')
        if phase == 'REDUCING' and pair.get('pending_reduce_cid'):
            return [self.executor.order(pair['pending_reduce_cid'])]
        rows = self.executor.orders(pair_id=pair['id'], exclude_states=('SHADOW', 'UNSENT'))
        if any(o['state'] in NONTERMINAL or o['state']=='INTENT' for o in rows):
            pair['maker_phase'] = 'RECOVERY'
            return
        if self.executor.pending_writes:
            self.executor.flush()
            if self.executor.pending_writes:
                return
        with risk_decimal_context(rounding=ROUND_FLOOR):
            self.refresh_pair(pair)
            local_left, local_right = map(dec, pair['remaining'])
            if (dec(pair.get('M_final', 0)) or local_left or local_right) and not self.resolve_exposure(pair):
                return
            left, right = map(dec, pair.get('maker_observed_remaining', self.quantities(pair)))
            local_gap, remote_gap = local_left - local_right, left - right
            if ((not local_gap and (left, right) != (local_left, local_right))
                    or local_gap and local_gap * remote_gap <= 0):
                pair['maker_phase'] = 'SETTLING'
                if now >= pair.setdefault('maker_position_deadline', now + self.executor.confirm_timeout):
                    pair.update(maker_phase='DONE', maker_position_wait=True)
                    self.store.set_meta('position_mismatch', True)
                    self.alert('position_mismatch')
                    self.refresh_pair(pair)
                return
            pair.pop('maker_position_deadline', None)
            if local_gap:
                pair['maker_phase'] = 'REDUCING'
                attempt = pair.get('maker_reductions', 0)
                if attempt < len(maker.REDUCTION_BPS):
                    pair['maker_reductions'] = attempt + 1
                    self.store.pair(pair)
                    try:
                        reduce_qty = min(abs(local_gap), abs(remote_gap))
                        row = self.reduce(pair, int(local_gap < 0), reduce_qty,
                                          maker.REDUCTION_BPS[attempt], defer_confirm=True)
                        if row['state'] in NONTERMINAL:
                            pair.update(pending_reduce_cid=row['cid'],
                                        pending_reduce_deadline=self.clock()+self.executor.confirm_timeout)
                            return [row]
                        if row['state'] == 'TERMINAL' and dec(row.get('filled', 0)) > 0:
                            self._maker_reduce_progressed = True
                        else:
                            self._maker_reduce_failed = True
                        return
                    except Exception as error:
                        self._maker_reduce_failed = True
                        self.store.event('MAKER_REDUCTION_FAILED', dict(pair_id=pair['id'], attempt=attempt+1,
                                                                        **review_failure_details(error)))
                        if attempt + 1 < len(maker.REDUCTION_BPS) and not (
                                str(error).startswith('reduction_below_min') or str(error) == 'invalid_price'):
                            return
                pair.update(repair_stopped=True, maker_phase='DONE', next_close=self.clock()+2)
                self.store.pair(pair)
                self.unhedged(pair)
                return
        if phase == 'REDUCING':
            pair['maker_phase'] = 'SETTLING'
            return
        if not pair.get('settling_account_tried'):
            pending = [o for o in rows if o['state'] == 'TERMINAL' and o.get('accounting_pending')]
            if pending:
                pair['settling_account_tried'] = True
                return pending
        if left:
            buy, sell = self._entry_prices(pair, rows, fallback=True)
            bq, sq = instruments[0].spec.quote, instruments[1].spec.quote
            if bq == sq:
                gross = (sell / buy - 1) * 10000
            else:
                entry_fx = (pair.get('fill') or {}).get('fx_band') or pair.get('fx_band')
                if entry_fx is not None:
                    gross = entry_gross_bps(bq, sq, buy, sell, fx_band=entry_fx, now=pair.get('opened_at'))
                else:
                    # 兼容基线版本升级前已入场且缺少 fill.fx_band 的历史遗留仓位，避免卡死在 SETTLING。
                    try:
                        live_fx = self._trading_fx_band(instruments, self.clock())
                        gross = entry_gross_bps(bq, sq, buy, sell, fx_band=live_fx, now=self.clock())
                    except Exception:
                        gross = (sell / buy - 1) * 10000
            pair['excess_at_open'] = str(gross-dec(pair['baseline_at_open']))
            pair['fill'].update(quantity=str(left), gross_bps=float(gross), excess_bps=pair['excess_at_open'],
                                buy=dict(vwap=str(buy), notional=str(left*buy), qty=str(left)),
                                sell=dict(vwap=str(sell), notional=str(right*sell), qty=str(right)))
        else:
            if pair.get('manual_close_requested'):
                pair.setdefault('exit_reason', 'manual_close')
            elif dec(pair.get('M_final', 0)) > 0:
                pair.setdefault('exit_reason', 'one_leg')
            else:
                pair['exit_reason'] = pair.get('exit_reason') or pair.get('cancel_reason') or 'maker_unfilled'
        pair['maker_phase'] = 'DONE'
        self.refresh_pair(pair)

    def refresh_pair(self,pair):
        orders=self.executor.orders(pair_id=pair['id'], exclude_states=('SHADOW', 'UNSENT'))
        entries=sorted([o for o in orders if not o['reduce_only']],key=lambda o:o['leg'])
        for field,name in (('sent_ms','send_delta_ms'),('fill_ms','fill_delta_ms')):
            values=[o.get(field) for o in entries]
            delta=abs(values[1]-values[0]) if len(values)==2 and all(v is not None for v in values) else None
            if pair.get(name)!=delta:
                self.store.event('PAIR_TIMING',{'pair_id':pair['id'],name:delta})
            pair[name]=delta
        with risk_decimal_context(rounding=ROUND_FLOOR):
            remaining=[dec(0),dec(0)]
            net_by_coin={}
            unknown=pending=False
            for o in orders:
                if o['state'] in ('SENT','ACK','UNKNOWN','INTENT'):
                    unknown=True
                q=dec(o.get('filled',0))
                inst_o=Instrument.load(o['instrument'])
                remaining[o['leg']]+=q*inst_o.multiplier*(-1 if o['reduce_only'] else 1)
                if o.get('accounting_pending') or (q and o.get('fee') is None):
                    pending=True
                if q and o.get('vwap') is not None and o.get('fee') is not None:
                    coin=inst_o.spec.quote
                    flow=q*dec(o['vwap'])*(1 if o['side']=='sell' else -1)-dec(o['fee'])
                    net_by_coin[coin]=net_by_coin.get(coin,dec(0))+flow
            anchor=pair.pop('position_anchor',None)
            if anchor:
                pair.update(remote_remaining=anchor['remaining'],remote_captured_at=anchor['at'])
            if min(remaining)<0:
                pending=True  # Delayed entry accounting can trail a confirmed close.
                if not unknown:
                    self.alert('negative_local_position')
            pair['remaining']=[str(q) for q in remaining]
            pair['accounting_pending']=pending
            if not pending and not any(remaining) and not unknown:
                non_usd_coins=[c for c,v in net_by_coin.items() if c not in NATIVE_USD and v!=0]
                if not non_usd_coins:
                    pair['net_usd']=str(sum(net_by_coin.values(),dec(0)))
                else:
                    fx_map=None
                    now_pnl=self.clock()
                    try:
                        snap_pnl=self.account_cache.read()
                        if isinstance(snap_pnl,dict) and snap_pnl.get('external_fx'):
                            fx_map=snap_pnl['external_fx']
                    except Exception:
                        pass
                    if fx_map is None:
                        stored_snap=self.store.meta('account_snapshot')
                        if isinstance(stored_snap,dict) and stored_snap.get('external_fx'):
                            fx_map=stored_snap['external_fx']
                    if fx_map is None:
                        pair['net_usd']=None
                    else:
                        try:
                            total_usd=dec(0)
                            for c,v in net_by_coin.items():
                                total_usd+=usd_value(v,c,fx_map,now_pnl,upper=False)
                            pair['net_usd']=str(total_usd)
                        except (KeyError,TypeError,ValueError,ArithmeticError):
                            pair['net_usd']=None
            else:
                pair['net_usd']=None
        if pair.get('entry_mode') == 'maker_taker' and pair.get('maker_phase') not in (None,'DONE'):
            pair['state']='OPENING'
        elif unknown:
            pair['state']='UNKNOWN'
        elif not any(remaining) and not any(map(dec,pair.get('remote_remaining',['0','0']))) and not pair.get('remote_pending'):
            pair.update(state='CLOSED',closed_at=pair.get('closed_at',self.clock()))
            pair['funding_known']=all(pair['closed_at']<s['next'] for s in pair['funding'])
            if not pair['funding_known']:
                # This service intentionally avoids funding settlement. An overdue
                # position needs account-bill reconciliation, never invented PnL.
                pair['trading_net_usd']=pair['net_usd']
                pair['net_usd']=None
                self.alert('funding_settlement_accounting_required')
        elif pair.get('exit_reason'):
            pair['state']='CLOSING'
        elif pair.get('state')!='CLOSING':
            pair['state']='OPEN'
        self.store.pair(pair)

    @staticmethod
    def position_key(pair,leg):
        i=Instrument.load(pair['instruments'][leg])
        return '|'.join(('bitget' if i.market.exchange=='bitget' else 'crossex',i.symbol,'long' if leg==0 else 'short'))

    @staticmethod
    def quantities(pair):
        return list(map(dec,pair.get('remote_remaining',pair['remaining'])))

    def save_remote(self,pair,snapshot):
        with risk_decimal_context(rounding=ROUND_FLOOR):
            raw_quantities=[str(dec(snapshot['positions'].get(self.position_key(pair,n),0))*Instrument.load(pair['instruments'][n]).multiplier) for n in (0,1)]
            if self.limits.program_scope:
                snapshot=bounded_pair_positions(self.store,pair,snapshot)
            quantities=[str(dec(snapshot['positions'].get(self.position_key(pair,n),0))*Instrument.load(pair['instruments'][n]).multiplier) for n in (0,1)]
            if any(dec(q)<0 for q in quantities):
                raise ValueError('negative_remote_position')
            pair.update(remote_remaining=quantities,remote_raw_remaining=raw_quantities,
                        remote_captured_at=snapshot.get('captured_at',self.clock()),remote_pending=False)
            self.store.pair(pair)

    def clear_repair_locks(self,pair):
        orders=self.executor.orders(pair_id=pair['id'])
        complete=not self.executor.pending_writes and not any(o['state'] in NONTERMINAL or o.get('accounting_pending') for o in orders)
        if ('remote_remaining' in pair and not pair.get('remote_pending') and complete and pair['id'] not in self._repairing
                and dec(pair['remote_remaining'][0])==dec(pair['remote_remaining'][1])
                and list(map(dec,pair['remaining']))==self.quantities(pair)):
            pair['repair_stopped']=False
            self.store.pair(pair)
            for reason in ('unhedged_position','repair_stopped'):
                self.stops.discard(reason,pair['id'])

    def _pair_owned(self, pid):
        with self.executor.lock:
            return bool(self.executor.owned) and any(
                o['cid'] in self.executor.owned for o in self.executor.iter_orders(pair_id=pid))

    def needs_recovery(self,pair):
        if self._pair_owned(pair['id']):
            return False
        return (next(self.executor.iter_orders(pair_id=pair['id'],states=NONTERMINAL),None) is not None
                or pair['state']=='UNKNOWN' or len(set(self.quantities(pair)))>1
                or pair.get('remote_pending') or (pair.get('exit_reason') and pair['state']!='CLOSED')
                or pair.get('repair_stopped',False))

    def _is_backoff_idle(self, pair, now, *, pending_ids=()):
        """仅当 pair 处于稳定退避且无任何待恢复/待落盘订单时返回 True，避免高频空转刷盘。"""
        if self.store.meta('state') in ('HALTING', 'HALTED'):
            return False
        if pair['state'] == 'UNKNOWN' or pair.get('remote_pending') or pair.get('maker_position_wait'):
            return False
        if not (pair.get('exit_reason') or pair.get('repair_stopped')):
            return False
        next_close = pair.get('next_close', 0)
        if not (now < next_close):
            return False
        if pair['id'] in pending_ids or self.executor.pending_writes:
            return False
        if next(self.executor.iter_orders(pair_id=pair['id'], states=(*NONTERMINAL, 'INTENT')), None) is not None:
            return False
        return True

    def recover_pair(self, pair, *, allow_backoff_throttle=False, pending_ids=()):
        pid = pair['id']
        now = self.clock()
        if allow_backoff_throttle and self._is_backoff_idle(pair, now, pending_ids=pending_ids):
            next_close = pair.get('next_close', 0)
            prev = self._recovery_backoff_logged.get(pid)
            if prev is not None and prev[0] == next_close and 0 <= now - prev[1] < 2.5:
                return
            self.store.event('RECOVERY_ATTEMPT', dict(pair_id=pid))
            self._recovery_backoff_logged[pid] = (next_close, now)
            self.close_pair(pair, pair.get('exit_reason', 'repair_failed' if pair.get('repair_stopped') else 'unknown_order'))
            return
        self._recovery_backoff_logged.pop(pid, None)
        self.store.event('RECOVERY_ATTEMPT', dict(pair_id=pid))
        if (pair.get('exit_reason') or self.store.meta('state')=='HALTING'
                or pair.get('repair_stopped')
                or next(self.executor.iter_orders(pair_id=pid,states=NONTERMINAL),None) is not None):
            self.close_pair(pair,pair.get('exit_reason','repair_failed' if pair.get('repair_stopped') else 'unknown_order'))
        else:
            self.balance(pair)

    def resolve_exposure(self,pair):
        """Query, cancel if unresolved, then read BOTH positions; never rewrite fills."""
        if not self.live:
            return False
        if pair.get('maker_phase') not in ('REDUCING', 'SETTLING'):
            self.executor.recover(startup=False,pair_id=pair['id'],retry_accounting=False)
        try:
            started = self.clock()
            snapshot=self.accounts.position_snapshot()
            if pair.get('maker_phase') in ('REDUCING','SETTLING'):
                latest = max((max(float(o.get('fill_observed_at',0)),float(o.get('fill_ms') or 0)/1000)
                              for o in self.executor.iter_orders(pair_id=pair['id']) if dec(o.get('filled',0))), default=0)
                if latest and snapshot.get('captured_at',started) <= latest:
                    raise ValueError('account_snapshot_stale')
            self.save_remote(pair,snapshot)
            if (pair.get('entry_mode') == 'maker_taker' or pair.get('maker_position_wait')
                    or pair.get('origin') == 'manual'):
                with risk_decimal_context(rounding=ROUND_FLOOR):
                    pair['maker_observed_remaining'] = [
                        str(dec(snapshot['positions'].get(self.position_key(pair, n), 0)) * Instrument.load(raw).multiplier)
                        for n, raw in enumerate(pair['instruments'])]
            self.roll_daily_upnl(snapshot,snapshot.get('captured_at',self.clock()))
        except Exception:
            self.alert('unknown_exposure_unavailable')
            return False
        self.store.event('POSITION_RECOVERY',{'pair_id':pair['id'],'remaining':pair['remote_remaining'],
            'unresolved':[o['cid'] for o in self.executor.iter_orders(pair_id=pair['id'],states=NONTERMINAL)]})
        self.refresh_pair(pair)
        local = list(map(dec, pair['remaining']))
        manual = pair.get('origin') == 'manual' and pair.get('maker_phase') in (None, 'DONE')
        if manual and (self.executor.pending_writes or next(self.executor.iter_orders(
                pair_id=pair['id'], states=(*NONTERMINAL, 'INTENT')), None)):
            return False
        if ((manual and list(map(dec, pair['maker_observed_remaining'])) != local
             or pair.get('maker_phase') == 'DONE' and pair.get('entry_mode') == 'maker_taker'
             and local[0] == local[1] > 0 and self.quantities(pair) != local)
                and not next(self.executor.iter_orders(pair_id=pair['id'], states=(*NONTERMINAL, 'INTENT')), None)):
            pair['maker_position_wait'] = True
        if pair.get('maker_position_wait'):
            if list(map(dec, pair['maker_observed_remaining'])) != local:
                deadline = pair.setdefault('maker_position_deadline', started + self.executor.confirm_timeout)
                self.store.pair(pair)
                if self.clock() >= deadline:
                    self.store.set_meta('position_mismatch', True)
                    self.alert('position_mismatch')
                return False
            pair.pop('maker_position_wait')
            pair.pop('maker_position_deadline', None)
            self.store.pair(pair)
        self.clear_repair_locks(pair)
        self.stops.discard('unknown_exposure_unavailable')
        return True

    def _record_ws_review_failure(self, candidate, error):
        """有界限频记录 WS review_failed_closed 脱敏诊断，避免刷爆 SQLite WAL。"""
        try:
            self._ws_fail_diag_count += 1
            now = time.monotonic()
            if self._ws_fail_diag_count > 5 and now - self._ws_fail_diag_at < 10.0:
                return
            self._ws_fail_diag_at = now
            details = review_failure_details(error)
            self.store.event('WS_REVIEW_FAILED_CLOSED', dict(
                buy_key=candidate.buy_key, sell_key=candidate.sell_key,
                sample_count=self._ws_fail_diag_count, **details))
        except Exception:
            pass

    def _reduction_books(self, pair, instruments):
        books = [None] * len(instruments)
        if self.ws_books:
            config = pair.get('config_at_open')
            limits = self.opening_limits.restricted(config['values']) if config else self.opening_limits
            now = self.clock()
            has_frozen = isinstance(pair.get('leg_routes'), dict)
            ws_indices = [
                n for n, inst in enumerate(instruments)
                if (not has_frozen) or self._leg_route(pair, inst) == 'ws'
            ]
            if len(ws_indices) > 1:
                fresh, _ = self.ws_books.read_books(
                    [instruments[n] for n in ws_indices], now,
                    max_age=float(limits.book_age_seconds),
                    max_skew_ms=float(limits.book_skew_ms))
                if fresh:
                    for n, b in zip(ws_indices, fresh):
                        books[n] = b
            for n in ws_indices:
                if books[n] is None:
                    fresh, _ = self.ws_books.read_books(
                        [instruments[n]], now,
                        max_age=float(limits.book_age_seconds),
                        max_skew_ms=float(limits.book_skew_ms))
                    if fresh:
                        books[n], = fresh
        missing = [n for n, book in enumerate(books) if book is None]
        if missing:
            native = self.market.books([instruments[n] for n in missing])
            for n, book in zip(missing, native):
                books[n] = instruments[n].common_book(book)
        return books

    def _can_use_crossex_close_position(self, pair, leg, native, rem_common, *,
                                        ignore_cid=None, allow_remote_pending=False,
                                        batch_pair_id=None, batch_cids=()):
        """仅当满足以下全部条件时，允许走 POST /crossex/position：
        1) 专属账户模式（非共享 program_scope 且无外部合约记录），或共享账户下由管理接口显式授权本 pair；
        2) CrossEx 全账户该 (symbol, position_side) 100% 独占归属本 pair（远端总量==本地净成交==授权量）；
        3) 快照新鲜（<=10s）、无外部仓位/挂单/其他活跃对/其他未终结单重叠（同批异合约减仓单除外）。"""
        if native.market.exchange == 'bitget' or rem_common <= 0 or (pair.get('remote_pending') and not allow_remote_pending):
            return False
        if self.store.meta('position_mismatch') or self.executor.pending_writes:
            return False
        # P0 共享账户默认禁用无限价全平端点；仅允许专属账户自动使用，或共享账户经管理接口显式授权的单对手动平仓。
        if self.limits.program_scope or self.external.records():
            if not (pair.get('manual_close_requested') is True
                    and pair.get('manual_close_allow_close_position_api') is True):
                return False
        captured = pair.get('remote_captured_at')
        if type(captured) not in (int, float) or not (0 <= self.clock() - captured <= 10):
            return False
        raw_rem = pair.get('remote_raw_remaining')
        local_rem = pair.get('remaining')
        if (not isinstance(raw_rem, list) or len(raw_rem) != 2
                or not isinstance(local_rem, list) or len(local_rem) != 2):
            return False
        # P0 三者严格相等证明：全账户原始远端总量 == 本 pair 本地已确认净持仓 == 授权平仓量
        if dec(raw_rem[leg]) != rem_common or dec(local_rem[leg]) != rem_common:
            return False
        if self.external.forbidden('crossex', native.symbol):
            return False
        pos_side = 'long' if leg == 0 else 'short'
        single_mode = getattr(getattr(self.accounts, 'cross', None), 'mode', 'DUAL') == 'SINGLE'
        # 1) 严禁同合约存在已登记外部仓位记录（external.records 键为 digest，按 identity 核对）
        for rec in (self.external.records() or {}).values():
            if not isinstance(rec, dict) or not rec.get('registered'):
                continue
            ident = rec.get('identity')
            if not isinstance(ident, dict) or ident.get('symbol') != native.symbol:
                continue
            if single_mode or ident.get('position_side') == pos_side:
                return False
        # 2) SINGLE 模式下检查本 pair 另一条腿是否共享同一 symbol
        if single_mode:
            other_inst = Instrument.load(pair['instruments'][1 - leg])
            if other_inst.symbol == native.symbol and dec(raw_rem[1 - leg]) != 0:
                return False
        # 3) 严禁与其他活跃 pair 共享同一 CrossEx 仓位键（或 SINGLE 模式同 symbol）
        for other in self.store.pairs(active=True):
            if other['id'] == pair['id']:
                continue
            for n in (0, 1):
                o_inst = Instrument.load(other['instruments'][n])
                if o_inst.market.exchange == 'bitget':
                    continue
                same_target = (o_inst.symbol == native.symbol and (single_mode or (('long' if n == 0 else 'short') == pos_side)))
                if same_target and (dec(other.get('remaining', ['0', '0'])[n]) != 0
                                    or dec(other.get('remote_remaining', ['0', '0'])[n]) != 0):
                    return False
        # 4) 严禁同合约或本 pair 存在其他任何 NONTERMINAL 或 INTENT 订单
        #    仅豁免当前 CID 自身，以及同一 _close_pair 批次内已核验且目标合约不同的另一条减仓单
        for order in self.executor.iter_orders(states=(*NONTERMINAL, 'INTENT')):
            ocid = order.get('cid')
            if ignore_cid is not None and ocid == ignore_cid:
                continue
            if (batch_pair_id == pair['id'] and ocid in batch_cids
                    and order.get('pair_id') == pair['id'] and order.get('reduce_only') is True
                    and order.get('instrument', {}).get('symbol') != native.symbol):
                continue
            if order.get('pair_id') == pair['id'] or order.get('instrument', {}).get('symbol') == native.symbol:
                return False
        return True

    def _verify_close_position_before_send(self, intent):
        """发单前最后一道独立复核：核对完整合约/路由/方向一致、防 TOCTOU，并实时重读远端仓位/方向与挂单。"""
        if intent.get('reduce_only') is not True or intent.get('close_position_api') is not True:
            raise ValueError('invalid_close_position_intent')
        pair = self.store.get_pair(intent['pair_id'])
        if pair is None or pair.get('state') in ('CLOSED', 'SHADOW', 'SKIPPED'):
            raise ValueError('close_position_precondition_failed')
        leg = intent.get('leg')
        if type(leg) is not int or leg not in (0, 1):
            raise ValueError('invalid_close_position_intent')
        # P1：严格核验 intent 的完整 instrument、交易路由与平仓方向与 pair['instruments'][leg] 完全一致
        if intent.get('instrument') != pair['instruments'][leg]:
            raise ValueError('invalid_close_position_intent')
        native = Instrument.load(pair['instruments'][leg])
        if native.market.exchange == 'bitget':
            raise ValueError('invalid_close_position_intent')
        expected_pos_side = 'long' if leg == 0 else 'short'
        expected_side = 'sell' if leg == 0 else 'buy'
        if intent.get('position_side') != expected_pos_side or intent.get('side') != expected_side:
            raise ValueError('invalid_close_position_intent')
        common = native.common()
        rem = dec(pair['remote_remaining'][leg])
        intent_common = dec(intent['quantity']) * native.multiplier
        if rem <= 0 or intent_common != rem:
            raise ValueError('close_position_precondition_failed')
        # 仅允许真正低于 min_notional、min_qty 或 qty_step（含步长取整后低于 min_qty）的整腿残仓走无限价全平端点
        step = dec(common.spec.qty_step)
        floored_qty = (intent_common / step).to_integral_value(rounding=ROUND_FLOOR) * step
        below_min = (floored_qty <= 0
                     or floored_qty < dec(common.spec.min_qty)
                     or intent_common * (dec(intent['price']) / native.multiplier) < dec(common.spec.min_notional))
        if not below_min:
            raise ValueError('close_position_precondition_failed')
        batch = getattr(self, '_dispatching_close_batch', None)
        in_batch = batch is not None and batch[0] == pair['id'] and intent['cid'] in batch[1]
        if not self._can_use_crossex_close_position(
                pair, leg, native, rem, ignore_cid=intent['cid'],
                allow_remote_pending=in_batch,
                batch_pair_id=batch[0] if in_batch else None,
                batch_cids=batch[1] if in_batch else ()):
            raise ValueError('close_position_precondition_failed')
        # P0 实时重读远端仓位、方向与挂单（仅当当前线程处于 _risk_journal 锁内预检时延后至真正发单前；
        # 绝不因其他后台线程的 store.db.in_transaction 而跳过发单线程的实时重读！）
        tls = getattr(self, '_risk_journal_depth', None)
        in_local_risk_journal = getattr(tls, 'depth', 0) > 0 if tls is not None else False
        if self.live and not in_local_risk_journal:
            cross = getattr(self.accounts, 'cross', None)
            try:
                if cross is not None and hasattr(cross, 'positions'):
                    live_pos = remote_positions(cross.positions(), [])
                elif hasattr(self.accounts, 'position_snapshot'):
                    snap = self.accounts.position_snapshot()
                    live_pos = snap['positions'] if isinstance(snap, dict) and isinstance(snap.get('positions'), dict) else None
                else:
                    live_pos = None
            except Exception as error:
                raise ValueError('close_position_live_check_unavailable') from error
            if live_pos is None:
                raise ValueError('close_position_live_check_unavailable')
            target_key = f'crossex|{native.symbol}|{expected_pos_side}'
            opposite_side = 'short' if expected_pos_side == 'long' else 'long'
            opposite_key = f'crossex|{native.symbol}|{opposite_side}'
            live_native = live_pos.get(target_key)
            if live_native is None or dec(live_native) * native.multiplier != rem:
                raise ValueError('close_position_live_mismatch')
            if getattr(cross, 'mode', 'DUAL') == 'SINGLE' and opposite_key in live_pos:
                raise ValueError('close_position_live_mismatch')
            if cross is None or not hasattr(cross, 'open_orders'):
                raise ValueError('close_position_open_orders_unavailable')
            try:
                open_rows = cross.open_orders()
            except Exception as error:
                raise ValueError('close_position_open_orders_unavailable') from error
            if any(o.get('symbol') == native.symbol for o in open_rows):
                raise ValueError('close_position_open_orders_present')

    def reduction_intent(self,pair,leg,quantity,bps,book=None):
        with risk_decimal_context(rounding=ROUND_FLOOR):
            native=Instrument.load(pair['instruments'][leg])
            i=native.common()
            step=dec(i.spec.qty_step)
            requested = dec(quantity)
            rem = dec(pair['remote_remaining'][leg])
            caps = [requested, rem]
            if i.spec.max_qty is not None:
                caps.append(dec(i.spec.max_qty))
            authorized = min(caps)
            floored_qty = (authorized/step).to_integral_value(rounding=ROUND_FLOOR)*step
            raw_full_close = rem > 0 and requested >= rem and authorized == rem
            full_close = raw_full_close and floored_qty == rem
            below_min_qty = floored_qty <= 0 or floored_qty < dec(i.spec.min_qty)
            can_close_pos = False
            if below_min_qty:
                # 低于 minSize 或 qty_step 时，仅当满足 CrossEx 独占整腿全平条件，用未取整精确仓位走 POST /crossex/position
                if raw_full_close and self._can_use_crossex_close_position(pair, leg, native, rem):
                    can_close_pos = True
                    quantity = rem
                else:
                    raise ValueError('reduction_below_min')
            else:
                quantity = floored_qty
            if book is None:
                book, = self._reduction_books(pair, [native])
            if book:
                pair['last_books'][leg]=book.to_dict()
                pair['last_good'][leg]=book.received_at
            else:
                raw=pair['last_books'][leg]
                book=Book(raw['bids'], raw['asks'], raw['received_at'], raw.get('exchange_at'))
            side='sell' if leg==0 else 'buy'
            levels=book.bids if leg==0 else book.asks
            estimate=None
            try:
                priced=walk(levels,quantity=quantity)
                deepest,estimate=priced['deepest'],priced['vwap']
            except ValueError:
                deepest=levels[-1][0]
            grid = i.price_grid() if getattr(i, 'price_grid_kind', None) else None
            price = reduction_limit_price(deepest, side, i.tick, bps, grid=grid)
            below_min_notional = quantity*dec(price)<dec(i.spec.min_notional)
            if below_min_notional and not (full_close or can_close_pos):
                raise ValueError('reduction_below_min_notional')
            skew=book_skew_ms(pair['last_books'])
            pair['close_book_skew_ms']=float(skew) if skew is not None else None
            intent = self.new_intent(pair,leg,quantity,price,True,estimate)
            native_qty = dec(intent['quantity'])
            if native_qty <= 0 or native_qty * native.multiplier > authorized or native_qty * native.multiplier > rem:
                raise ValueError('reduction_exceeds_authorized')
            if (below_min_notional or below_min_qty) and native_qty * native.multiplier != rem:
                raise ValueError('reduction_below_min' if below_min_qty else 'reduction_below_min_notional')
            if (below_min_notional or below_min_qty) and (
                    can_close_pos or (full_close and self._can_use_crossex_close_position(pair, leg, native, rem))):
                intent['close_position_api'] = True
            return intent

    def reduce(self,pair,leg,quantity,bps,*,defer_confirm=False):
        if not self.live:
            raise ValueError('shadow_position_cannot_reduce')
        with risk_decimal_context(rounding=ROUND_FLOOR):
            intent=self.reduction_intent(pair,leg,quantity,bps)
            self.store.pair(pair)
            return self.executor.execute(intent,defer_confirm=defer_confirm)

    def unhedged(self,pair):
        a,b=self.quantities(pair)
        uncertain=pair.get('remote_pending',False)
        if pair.get('repair_stopped'):
            self.stops.add('repair_stopped',pair['id'])
        self.alert('unhedged_position',event_kind='UNHEDGED',details={'pair_id':pair['id'],
            'quantity':None if uncertain else str(abs(a-b)),
            'remaining':None if uncertain else [str(a),str(b)],
            'excess_leg':None if uncertain else 0 if a>b else 1})

    def repair_intents(self,pair,bps):
        with risk_decimal_context(rounding=ROUND_FLOOR):
            quantities=self.quantities(pair)
            leg=0 if quantities[0]>quantities[1] else 1
            diff=abs(quantities[0]-quantities[1])
            first_error = None
            try:
                return [self.reduction_intent(pair,leg,diff,bps)]
            except ValueError as error:
                first_error = error
            # A coarse step may cross zero only if THIS SINGLE order reduces the
            # absolute exposure. Never rely on a future fill on the opposite venue.
            native = Instrument.load(pair['instruments'][leg])
            common = native.common()
            step=dec(common.spec.qty_step)
            cut=(diff/step).to_integral_value(rounding=ROUND_CEILING)*step
            if cut>diff and cut<=quantities[leg] and abs(diff-cut)<diff:
                try:
                    return [self.reduction_intent(pair,leg,cut,bps)]
                except ValueError:
                    pass
            # 若差额仅因 min_qty / min_notional 被拒，逐档扫描盘口精确求解所有可交易且严格缩小净敞口
            # （abs(diff-cand)<diff）的单腿候选，并按候选量升序尝试（最小 cand 对应最小剩余净敞口）；
            # 若整腿清零本身满足严格缩小净敞口，也纳入排序候选。
            if str(first_error) in ('reduction_below_min', 'reduction_below_min_notional'):
                max_qty = dec(common.spec.max_qty) if common.spec.max_qty is not None else None
                min_qty = dec(common.spec.min_qty)
                min_notional = dec(common.spec.min_notional)
                raw_book = pair['last_books'][leg]
                book = Book(raw_book['bids'], raw_book['asks'], raw_book['received_at'],
                            raw_book.get('exchange_at')) if raw_book else None
                cand_set = set()
                if min_qty > diff:
                    cand_set.add((min_qty / step).to_integral_value(rounding=ROUND_CEILING) * step)
                if book is not None and min_notional > 0:
                    side = 'sell' if leg == 0 else 'buy'
                    levels = book.bids if leg == 0 else book.asks
                    if levels:
                        grid = common.price_grid() if getattr(common, 'price_grid_kind', None) else None
                        cum = dec(0)
                        for lv_price, lv_qty in levels:
                            prev_cum = cum
                            cum += dec(lv_qty)
                            if cum <= diff:
                                continue
                            try:
                                est_price = dec(reduction_limit_price(lv_price, side, common.tick, bps, grid=grid))
                            except ValueError:
                                continue
                            if est_price <= 0:
                                continue
                            min_req = max(diff, min_qty, min_notional / est_price)
                            # 落入该档 (prev_cum, cum] 内的最小合法步长量
                            floor_entry = ((prev_cum / step).to_integral_value(rounding=ROUND_FLOOR) + 1) * step if prev_cum > 0 else step
                            q_lv = (min_req / step).to_integral_value(rounding=ROUND_CEILING) * step
                            cand_lv = max(q_lv, floor_entry)
                            if cand_lv <= cum:
                                cand_set.add(cand_lv)
                        # 深度不足全部档位时，使用最深一档限价兜底
                        try:
                            tail_price = dec(reduction_limit_price(levels[-1][0], side, common.tick, bps, grid=grid))
                        except ValueError:
                            tail_price = dec(0)
                        if tail_price > 0:
                            min_req = max(diff, min_qty, min_notional / tail_price)
                            cand_set.add((min_req / step).to_integral_value(rounding=ROUND_CEILING) * step)
                # 整腿清零（full_close）本身若严格缩小净敞口（如 [29,61] 全平 61 后 29<32），也纳入候选
                full_leg = quantities[leg]
                if full_leg > diff and abs(diff - full_leg) < diff:
                    cand_set.add(full_leg)
                for cand in sorted(cand_set):
                    if (cand > diff and cand <= quantities[leg] and abs(diff - cand) < diff
                            and (max_qty is None or cand <= max_qty)):
                        try:
                            return [self.reduction_intent(pair, leg, cand, bps, book)]
                        except ValueError:
                            continue
            return []

    def balance(self,pair):
        self._repairing.add(pair['id'])
        try:
            self._balance(pair)
        finally:
            self._repairing.discard(pair['id'])
            self.clear_repair_locks(pair)
            if pair.get('repair_stopped') and not pair.get('next_close'):
                # Stop this repair round, not recovery forever. The coordinator
                # will retire the remaining positions after the persisted delay.
                pair['next_close']=self.clock()+2
                self.store.pair(pair)

    def _balance(self,pair):
        self.refresh_pair(pair)
        if pair['state']=='UNKNOWN':
            self.close_pair(pair,'unknown_order')
            return
        if not self.resolve_exposure(pair):
            pair['repair_stopped']=True
            self.store.pair(pair)
            self.unhedged(pair)
            return
        if len(set(self.quantities(pair)))==1:
            self.store.set_meta('single_failures',0)
            return
        if pair.get('repair_stopped'):
            self.unhedged(pair)
            return
        self.unhedged(pair)
        if not pair['single_failure']:
            pair['single_failure']=True
            self.store.set_meta('single_failures',self.store.meta('single_failures',0)+1)
        self.store.pair(pair)
        for attempt in range(pair.get('repair_attempts',0)+1,4):
            a,b=self.quantities(pair)
            if a==b:
                return
            intents=self.repair_intents(pair,3+10*attempt)
            if not intents:
                break
            pair['repair_attempts']=attempt
            self.store.pair(pair)
            result=self.executor.execute(intents[0])
            self.refresh_pair(pair)
            # Confirm/query the one IOC, then reread BOTH venue positions before
            # choosing a new quantity. A zero fill or increased exposure ends repair.
            if not self.resolve_exposure(pair):
                pair['repair_stopped']=True
                self.store.pair(pair)
                self.unhedged(pair)
                return
            exposure=abs(self.quantities(pair)[0]-self.quantities(pair)[1])
            if (result['state']=='UNKNOWN' or exposure > abs(a-b)
                    or (exposure == abs(a-b) and pair.get('origin') != 'manual')):
                break
        if len(set(self.quantities(pair)))>1:
            pair['repair_stopped']=True
            self.store.pair(pair)
            self.unhedged(pair)

    def close_pair(self,pair,reason):
        self.roll_daily_upnl({},self.clock())
        self.refresh_pair(pair)
        if pair['state']=='CLOSED':
            return
        if self.clock()<pair.get('next_close',0):
            # Backoff governs new reductions, never delayed fill confirmation.
            self.executor.recover(startup=False,pair_id=pair['id'],retry_accounting=False)
            self.refresh_pair(pair)
            return
        was_open = pair['state'] == 'OPEN' and not pair.get('exit_reason')
        prev_attempts = pair.get('close_attempts', 0)
        voluntary = (reason == 'converged' and was_open
                     and not pair.get('close_repair') and not pair.get('manual_close_requested'))
        if not voluntary:
            pair.update(exit_reason=pair.get('exit_reason',reason),close_attempts=prev_attempts+1)
            self.store.pair(pair)
        aborted = False
        caught_error = None
        try:
            aborted = self._close_pair(pair,reason,voluntary_open=voluntary) is False
        except Exception as error:
            caught_error = error
            raise
        finally:
            if aborted:
                pass
            elif voluntary and pair['state'] == 'OPEN' and not pair.get('exit_reason'):
                # 自愿 converged 预检阶段抛错（如 REST 读盘口失败）时不得升级为 CLOSING/写入 exit_reason，
                # 避免下轮跳过执行盘口复核退回假收敛；仅设短退避并记录脱敏中止事件。
                pair.pop('fill_sim_close', None)
                pair['next_close'] = self.clock() + 3
                self.store.pair(pair)
                err_reason = type(caught_error).__name__ if caught_error is not None else 'voluntary_precheck_failed'
                self.store.event('CONVERGED_CLOSE_ABORTED', dict(
                    pair_id=pair['id'], reason=err_reason,
                    decision_spread_bps=pair.get('exit_decision_spread_bps')))
            elif pair['state']!='CLOSED':
                pair.setdefault('exit_reason', reason)
                if pair.get('close_attempts', 0) <= prev_attempts:
                    pair['close_attempts'] = prev_attempts + 1
                pair['next_close']=self.clock()+min(60,2**min(pair['close_attempts'],6))
                if pair.get('maker_position_wait') and self.clock() < pair.get('maker_position_deadline', 0):
                    pair['next_close'] = 0
                self.store.pair(pair)
                if not pair.get('maker_position_wait') and (pair.get('remote_pending') or len(set(self.quantities(pair)))>1):
                    self.unhedged(pair)
                self.store.event('CLOSE_RETRY',dict(pair_id=pair['id'],attempt=pair['close_attempts'],
                                                   next_close=pair['next_close']))
            else:
                pair['next_close']=0
                self.store.pair(pair)

    def _converged_books_valid(self, pair, books, now):
        """自愿 converged 平仓要求双腿盘口满足年龄与跨腿 skew 约束；强制退出不经过此守卫。"""
        if not books or len(books) != 2 or any(b is None for b in books):
            return False
        config = pair.get('config_at_open')
        limits = self.opening_limits.restricted(config['values']) if config else self.opening_limits
        try:
            limits.books(books, now)
        except AdmissionError:
            return False
        return True

    def _verify_converged_close(self, pair, instruments, books, quantity):
        """在发出自愿 converged 平仓 IOC 前，基于实际执行盘口复核新鲜度、收敛条件与扣费净正收益。
        若执行盘口已命中强制退出原因（loss_limit/adverse_spread/max_age/funding_exit/stale_exit），
        返回 (True, None, spread, forced_reason) 立即以该强制原因平仓，绝不推迟止损。
        """
        now = self.clock()
        age = now - pair['opened_at']
        stale = max(now - t for t in pair['last_good'])
        if stale >= 60:
            return True, None, None, 'stale_exit'
        if age >= 7200:
            return True, None, None, 'max_age'
        try:
            next_funding = float(min_next_funding_seconds(pair.get('funding'), now))
        except ValueError:
            return True, None, None, 'funding_unknown'
        funding_due = is_funding_near_exit(pair['funding'], now,
                                           persisted_deadline=pair.get('funding_exit_deadline'))
        if funding_due:
            return True, None, None, 'funding_exit'
        if not books or len(books) != 2 or any(b is None for b in books):
            return False, 'close_book_stale_or_skew', None, None
        books_fresh = self._converged_books_valid(pair, books, now)
        try:
            sell = walk(books[0].bids, quantity=quantity)
            buy = walk(books[1].asks, quantity=quantity)
            spread = (dec(buy['vwap']) / dec(sell['vwap']) - 1) * 10000
            rows = self.executor.orders(pair_id=pair['id'], exclude_states=('SHADOW', 'UNSENT'))
            entry = self._entry_prices(pair, rows, fallback=True)
            if not all(entry):
                return False, 'entry_accounting_unknown', spread, None
            opens = [o for o in rows if not o['reduce_only'] and dec(o.get('filled', 0))]
            entry_spread = (entry[1] / entry[0] - 1) * 10000
            notional = quantity * entry[0]
            pnl = quantity * (dec(sell['vwap']) - entry[0] + entry[1] - dec(buy['vwap']))
            recheck = exit_reason(
                age=age, spread=spread, entry_spread=entry_spread, pnl=pnl,
                notional=notional, next_funding=next_funding, stale_age=stale,
                baseline_at_open=pair.get('baseline_at_open'), excess_at_open=pair.get('excess_at_open'),
                convergence_fraction=(pair.get('config_at_open') or {}).get('values', {}).get(
                    'convergence_fraction', pair.get('fill', {}).get('convergence_fraction')),
                funding_exit_due=funding_due)
            if recheck and recheck != 'converged':
                return True, None, spread, recheck
            if not books_fresh:
                return False, 'close_book_stale_or_skew', spread, None
            if recheck != 'converged':
                return False, 'spread_diverged', spread, None
            if not self._converged_net_positive(pair, opens, instruments, books, quantity, now):
                return False, 'net_non_positive', spread, None
            return True, None, spread, None
        except (AttributeError, ValueError, KeyError, TypeError, ArithmeticError):
            return False, ('close_book_stale_or_skew' if not books_fresh else 'exit_pricing_unavailable'), None, None

    def _close_pair(self,pair,reason,*,voluntary_open=False):
        if not self.resolve_exposure(pair):
            return False if voluntary_open else None
        if pair['state']=='CLOSED':
            return
        prefetched = None
        if voluntary_open and reason == 'converged' and not pair.get('close_repair'):
            quantities = self.quantities(pair)
            if quantities[0] == quantities[1] > 0:
                instruments = [Instrument.load(raw) for raw in pair['instruments']]
                prefetched = self._reduction_books(pair, instruments)
                ok, abort_reason, exec_spread, forced_reason = self._verify_converged_close(
                    pair, instruments, prefetched, quantities[0])
                if not ok:
                    pair.pop('fill_sim_close', None)
                    self.store.pair(pair)
                    skew = book_skew_ms(prefetched) if all(prefetched) else None
                    self.store.event('CONVERGED_CLOSE_ABORTED', dict(
                        pair_id=pair['id'], reason=abort_reason,
                        decision_spread_bps=pair.get('exit_decision_spread_bps'),
                        exec_spread_bps=str(exec_spread) if exec_spread is not None else None,
                        close_book_skew_ms=float(skew) if skew is not None else None))
                    return False
                if forced_reason:
                    reason = forced_reason
                    pair['exit_reason'] = forced_reason
        pair.update(state='CLOSING',exit_reason=pair.get('exit_reason',reason))
        if voluntary_open:
            pair['close_attempts'] = pair.get('close_attempts', 0) + 1
        self.store.pair(pair)
        # The first two-leg close may create transient exposure. Subsequent
        # reductions repair that imbalance before another two-leg dispatch.
        for attempt in range(3):
            if any(o.get('reduce_only') for o in self.executor.iter_orders(pair_id=pair['id'], states=NONTERMINAL)):
                self.alert('unknown_close')
                return
            quantities=self.quantities(pair)
            indices=[n for n in (0,1) if quantities[n]>0]
            if not indices:
                return
            bps=3+10*attempt+(10 if reason=='stale_exit' else 0)
            if pair.get('close_repair') and quantities[0]!=quantities[1]:
                intents=self.repair_intents(pair,bps)
            else:
                instruments=[Instrument.load(pair['instruments'][n]) for n in indices]
                if attempt == 0 and prefetched is not None and indices == [0, 1]:
                    books = prefetched
                    prefetched = None
                else:
                    books=self._reduction_books(pair, instruments)
                intents=[]
                for n,i,b in zip(indices,instruments,books):
                    try:
                        intents.append(self.reduction_intent(pair,n,quantities[n],bps,b))
                    except ValueError:
                        self.unhedged(pair)
            if not intents:
                return
            if len(intents)==1:
                after=list(quantities)
                after[intents[0]['leg']]-=dec(intents[0]['quantity'])*Instrument.load(intents[0]['instrument']).multiplier
                if abs(after[0]-after[1])>abs(quantities[0]-quantities[1]):
                    self.unhedged(pair)
                    return
            # A crash or unreadable post-send snapshot must not leave the old
            # balanced snapshot looking like proof that this close is hedged.
            pair.update(remote_pending=True,close_repair=True)
            self.store.pair(pair)
            self._dispatching_close_batch = (pair['id'], frozenset(i['cid'] for i in intents))
            try:
                result=self.executor.execute_pair(intents)
            finally:
                self._dispatching_close_batch = None
            self.refresh_pair(pair)
            if not self.resolve_exposure(pair):
                return
            remaining=self.quantities(pair)
            pair['close_repair']=remaining[0]!=remaining[1]
            self.store.pair(pair)
            if pair['close_repair']:
                self.unhedged(pair)
            if any(o['state']=='UNKNOWN' for o in result):
                self.alert('unknown_close')
                return
            if len(intents)==1 and abs(remaining[0]-remaining[1])>=abs(quantities[0]-quantities[1]):
                return
            if (len(intents)==2 and remaining==quantities
                    and all(o['state']=='REJECTED' or o.get('rejected') for o in result)):
                break
        if any(self.quantities(pair)):
            self.alert('close_incomplete')

    def _converged_net_positive(self, pair, opens, instruments, books, quantity, now):
        """自愿 converged 止盈必须满足扣双边开平手续费与原生汇差后 N_close > 0；强制退出不经过此守卫。"""
        strict = 'config_at_open' in pair
        has_non_usdt = any(i.spec.quote not in NATIVE_USD for i in instruments)
        try:
            fx_band = self._trading_fx_band(instruments, now)
        except (ValueError, KeyError, TypeError, ArithmeticError):
            return False
        try:
            close_fees = self.fees_for(instruments, now=now)
        except ValueError:
            fill = pair.get('fill') or {}
            if fill.get('fee_a') is not None and fill.get('fee_b') is not None:
                close_fees = [fill['fee_a'], fill['fee_b']]
            elif strict:
                return False
            else:
                close_fees = ['0', '0']
        fx_kwargs = {} if fx_band is None else dict(fx_band=fx_band)
        try:
            net = close_net_bps(dict(pair, open_orders=opens), books, close_fees,
                                quantity, now=now, accrued_funding_usd=dec(0), **fx_kwargs)
            return net > 0
        except ValueError as error:
            if (strict or has_non_usdt
                    or str(error) in ('close_funding_unsettled', 'close_funding_unknown',
                                      'close_funding_conflict', 'fx_unavailable')
                    or str(error).startswith('external_fx_')):
                return False
        except (KeyError, TypeError):
            if strict or has_non_usdt:
                return False
        # 兼容仅含简化字段的旧测试夹具，避免误触 exit_pricing_unavailable 告警
        try:
            net = close_net_bps(dict(pair, open_orders=None), books, close_fees,
                                quantity, now=now, accrued_funding_usd=dec(0), **fx_kwargs)
            return net > 0
        except (ValueError, KeyError, TypeError):
            return False if has_non_usdt else True

    def track(self,pair, *, cache_only=None):
        if cache_only is None:
            managed = self.active_maker_pair()
            cache_only = managed and managed['maker_phase'] in ('RESTING', 'HEDGE_PENDING')
        self.roll_daily_upnl({},self.clock())
        self.refresh_pair(pair)
        if pair['state']=='UNKNOWN':
            self.close_pair(pair,pair.get('exit_reason','unknown_order'))
            return
        now=self.clock()
        instruments=[Instrument.load(i) for i in pair['instruments']]
        config = pair.get('config_at_open')
        limits = self.opening_limits.restricted(config['values']) if config else self.opening_limits
        has_frozen = isinstance(pair.get('leg_routes'), dict)
        ws_indices = [
            n for n, inst in enumerate(instruments)
            if (not has_frozen) or self._leg_route(pair, inst) == 'ws'
        ]
        if cache_only:
            books = [None] * len(instruments)
            if self.ws_books and ws_indices:
                fresh, _ = self.ws_books.read_books(
                    [instruments[n] for n in ws_indices], now,
                    max_age=float(limits.book_age_seconds),
                    max_skew_ms=float(limits.book_skew_ms))
                if fresh:
                    for n, b in zip(ws_indices, fresh):
                        books[n] = b
                if self.ws_books.bus.maker_urgent:
                    return
        else:
            books = [None] * len(instruments)
            if self.ws_books and ws_indices:
                fresh, _ = self.ws_books.read_books(
                    [instruments[n] for n in ws_indices], now,
                    max_age=float(limits.book_age_seconds),
                    max_skew_ms=float(limits.book_skew_ms))
                if fresh:
                    for n, b in zip(ws_indices, fresh):
                        books[n] = b
            missing = [n for n, b in enumerate(books) if b is None]
            if missing:
                try:
                    if not has_frozen:
                        books = [i.common_book(b) if b else None for i, b in zip(instruments, self.market.books(instruments))]
                    else:
                        fetched = self.market.books([instruments[n] for n in missing])
                        for n, b in zip(missing, fetched):
                            books[n] = instruments[n].common_book(b) if b else None
                except Exception:
                    if not has_frozen:
                        books = [None, None]
        self.save_tracking_upnl(pair,books,now)
        for n,b in enumerate(books):
            if b:
                pair['last_books'][n]=b.to_dict()
                pair['last_good'][n]=b.received_at
        stale=max(now-t for t in pair['last_good'])
        pair['next_track']=now+track_interval(now-pair['opened_at'])
        self.store.pair(pair)
        if pair['state']=='CLOSING' or self.store.meta('state')=='HALTING':
            self.close_pair(pair,pair.get('exit_reason','circuit_breaker'))
            return
        if stale>=60:
            self.close_pair(pair,'stale_exit')
            return
        age=now-pair['opened_at']
        profile = pair.get('exit_profile') or ('manual_v1' if pair.get('origin') == 'manual' else 'auto')
        if profile == 'auto' and age>=7200:
            self.close_pair(pair,'max_age')
            return
        try:
            next_funding = float(min_next_funding_seconds(pair.get('funding'), now))
        except ValueError:
            self.close_pair(pair,'funding_unknown')
            return
        funding_due=is_funding_near_exit(pair['funding'], now,
                                         persisted_deadline=pair.get('funding_exit_deadline'))
        if funding_due:
            self.close_pair(pair,'funding_exit')
            return
        since_funding_check = now - pair.get('funding_checked_at', pair['opened_at'])
        # 常规每 300s 刷新；若进入严格 300s 临界区前（<=360s）强制提前刷新（间隔 >=30s），防 1h 费率突跳漏强平。
        needs_funding_refresh = since_funding_check >= 300 or (next_funding <= 360 and since_funding_check >= 30)
        if needs_funding_refresh:
            try:
                fresh = (self._phase3_funding(instruments, cache_only=True) if cache_only
                         else self.market.current_funding(instruments))
                # Never roll an already-due settlement forward to hide an overrun; tighten if 1h rate spikes or fields vanish.
                merged, deadline = merge_refreshed_funding(
                    pair['funding'], fresh, persisted_deadline=pair.get('funding_exit_deadline'))
                pair['funding'] = merged
                pair['funding_exit_deadline'] = deadline
                pair['funding_checked_at']=now
                self.store.pair(pair)
            except Exception as error:
                if not (cache_only and isinstance(error, ValueError) and str(error) == 'funding_unavailable'):
                    self.alert('funding_refresh_failed')
                    self.close_pair(pair,'funding_unknown')
                    return
                # A resting maker cannot wait for HTTP. Keep the check due for the next cycle.
            check_now = self.clock()
            try:
                next_funding = float(min_next_funding_seconds(pair.get('funding'), check_now))
            except ValueError:
                self.close_pair(pair,'funding_unknown')
                return
            funding_due = is_funding_near_exit(pair['funding'], check_now,
                                               persisted_deadline=pair.get('funding_exit_deadline'))
            if funding_due:
                self.close_pair(pair,'funding_exit')
                return
        a,b=self.quantities(pair)
        if a!=b:
            self.balance(pair)
            return
        if not a or not all(books):
            return
        try:
            sell=walk(books[0].bids,quantity=a)
            buy=walk(books[1].asks,quantity=b)
            spread=(dec(buy['vwap'])/dec(sell['vwap'])-1)*10000
            rows=self.executor.orders(pair_id=pair['id'],exclude_states=('SHADOW','UNSENT'))
            entry=self._entry_prices(pair,rows,fallback=True)
            if not all(entry):
                self.alert('entry_accounting_unknown')
                return
            opens=[o for o in rows if not o['reduce_only'] and dec(o.get('filled',0))]
            entry_spread=(entry[1]/entry[0]-1)*10000
            notional=a*entry[0]
            pnl=a*(dec(sell['vwap'])-entry[0]+entry[1]-dec(buy['vwap']))
            reason=exit_reason(exit_profile=profile,age=age,spread=spread,entry_spread=entry_spread,pnl=pnl,
                               notional=notional,next_funding=next_funding,stale_age=stale,
                               baseline_at_open=pair.get('baseline_at_open'),excess_at_open=pair.get('excess_at_open'),
                               convergence_fraction=(pair.get('config_at_open') or {}).get('values', {}).get(
                                   'convergence_fraction', pair.get('fill', {}).get('convergence_fraction')),
                               funding_exit_due=funding_due)
            if reason=='converged' and (not self._converged_books_valid(pair,books,now)
                                        or not self._converged_net_positive(pair,opens,instruments,books,a,now)):
                return
            if reason:
                pair['exit_decision_books']=[
                    dict(d, bids=d['bids'][:5], asks=d['asks'][:5]) for d in (b.to_dict() for b in books)]
                pair['exit_decision_at']=now
                pair['exit_decision_spread_bps']=str(spread)
                # Retain fill-sim's estimate, never mislabel it realized accounting.
                try:
                    pair['fill_sim_close']=closing(pair,*books,now,stale=reason=='stale_exit')
                except Exception:
                    pair['fill_sim_close']=None
                    self.store.event('SIMULATION_CLOSE_UNAVAILABLE',{'pair_id':pair['id']})
                self.store.pair(pair)
                self.close_pair(pair,reason)
        except (ValueError,KeyError,TypeError):
            self.alert('exit_pricing_unavailable')

    def flatten_all(self,reason):
        self._assert_not_in_reconcile_batch_txn()
        halting=self.store.meta('state')=='HALTING'
        if (halting and self.clock()<self.next_halt and reason!='shutdown' and
                not any(p.get('maker_position_wait') and not p.get('next_close') for p in self.store.iter_pairs(active=True))):
            existing = self.store.meta('flatten_status')
            if isinstance(existing, dict):
                return existing
            return dict(attempt_id=uuid.uuid4().hex,verified=False,program_flat=False,account_flat=False,
                        external_positions={},started_at=self.clock(),captured_at=None,reason=reason)
        status=dict(attempt_id=uuid.uuid4().hex,verified=False,program_flat=False,account_flat=False,
                    external_positions={},started_at=self.clock(),captured_at=None,reason=reason)
        self.store.set_meta('flatten_status',status)
        if halting:
            self.halt_attempts+=1
        try:
            managed = self.active_maker_pair()
            check_orders = (bool(managed) or self.settings.read()['values'].get('maker_enabled') == 1
                            or isinstance(self.accounts, Accounts))
            # 运行中的挂单由下一拍在协调锁外撤查。关机没有下一拍，必须在退出前确认。
            self.executor.recover(startup=False, managed_pair_id=managed['id'] if managed and reason != 'shutdown' else None,
                                  retry_accounting=False)
            for p in self.store.pairs(active=True):
                try:
                    if p.get('maker_phase') not in (None,'DONE'):
                        if p.get('maker_phase') == 'HEDGE_PENDING':
                            self._clear_hedge_retry_state(p)
                        if next(self.executor.iter_orders(pair_id=p['id'], states=(*NONTERMINAL, 'INTENT')),None):
                            p['maker_phase']='RECOVERY'
                            self.store.pair(p)
                            self.alert('unknown_order')
                            continue
                        if p.get('entry_mode') == 'maker_taker':
                            self.refresh_pair(p)
                            p['maker_position_wait'] = True
                        p.update(maker_phase='DONE', exit_reason=reason)
                        self.store.pair(p)
                    if p.get('origin') == 'manual' and p.get('maker_phase') in (None, 'DONE'):
                        self.refresh_pair(p)
                        p['maker_position_wait'] = True
                        self.store.pair(p)
                    self.close_pair(p,reason)
                except Exception:
                    self.alert('flatten_retry_pending')
            # 全部减仓结束后再补齐平仓证明所需的账单。
            if not self.store.pairs(active=True):
                pending = {o['pair_id'] for o in self.executor.iter_orders(states=('TERMINAL',), accounting_pending=True)}
                for pid in pending:
                    self.executor.recover(startup=False, pair_id=pid)
                    closed = self.store.get_pair(pid)
                    if closed:
                        self.refresh_pair(closed)
            if check_orders or reason=='shutdown' or self.store.meta('state')=='HALTING' or self.external.records():
                # A process must not exit successfully with residual or unknown program exposure.
                try:
                    captured=self.clock()
                    raw=self.accounts.position_snapshot()
                    if ((check_orders or 'open_orders' in self._startup_order_lists) and
                            hasattr(self.accounts.bitget,'open_orders') and self.accounts.bitget.open_orders()):
                        raise ValueError('foreign_bitget_unfilled_orders')
                    cross_orders = (self.accounts.cross.open_orders() if
                                    (check_orders or 'crossex_open_orders' in self._startup_order_lists)
                                    and hasattr(self.accounts.cross,'open_orders') else [])
                    if self._unknown_cross_orders(cross_orders,set()):
                        raise ValueError('foreign_crossex_unfilled_orders')
                    captured=raw.get('captured_at',captured)
                    if not 0<=self.clock()-captured<=10:
                        raise ValueError('flatten_snapshot_stale')
                    with self.executor.lock,self.store.lock:
                        try:
                            projection=flat_projection(self.external,dict(raw,captured_at=captured),program_scope=self.limits.program_scope,
                                executor=self.executor,pnl=False)
                            program_flat=not projection['positions']
                        except ValueError as error:
                            if str(error) not in ('local_positions','local_orders_pending'):
                                raise
                            projection=self.external.split(raw,pnl=False)
                            program_flat=False
                        remote=projection['positions']
                        status=dict(status,verified=True,program_flat=program_flat,
                            account_flat=program_flat and not raw['positions'] and not cross_orders,
                            external_positions=plain(projection['external_positions']),captured_at=captured,
                            remaining_positions=plain(remote),local_active_pairs=len(self.store.pairs(active=True)))
                        self.store.set_meta('flatten_status',status)
                        if program_flat and projection['external_positions']:
                            self.store.event('PROGRAM_FLATTENED_EXTERNAL_REMAINS',status)
                        if program_flat:
                            # HALTING ticks need no PnL certificate to prove a
                            # successful final position read. Never release HALTED.
                            for lock in sorted(FINAL_FLAT_LOCKS):
                                self.stops.recovered(lock,'CLOSE_OBSERVATION_RECOVERED',
                                    dict(status,reason=lock,flatten_reason=reason))
                            if self.store.meta('position_mismatch') or 'position_mismatch' in self.stops.reasons:
                                # Keep collecting distinct observations while
                                # HALTING; exiting now would strand the 3-read latch.
                                self.reconcile_positions(dict(raw,captured_at=captured))
                            if {'unhedged_position','repair_stopped'}.intersection(self.stops.reasons):
                                for pair in self.store.iter_pairs(exclude_states=('SHADOW','SKIPPED')):
                                    self.clear_repair_locks(pair)
                except Exception as error:
                    status=dict(status,verified=False,program_flat=False,account_flat=False)
                    if str(error) in ('foreign_bitget_unfilled_orders','foreign_crossex_unfilled_orders'):
                        self.alert(str(error))
                    self.store.set_meta('flatten_status',status)
                    self.alert('flatten_snapshot_unavailable')
                    return status
                if (program_flat and self.store.meta('state')=='HALTING'
                        and not self.store.meta('position_mismatch') and 'position_mismatch' not in self.stops.reasons):
                    self.store.set_meta('state','HALTED')
            return status
        finally:
            if halting:
                self.next_halt=self.clock()+min(60,2**min(self.halt_attempts,6))

    @property
    def _last_tick_detail(self):
        if self._active_tick_slots is not None:
            return dict(zip(('step_maker_ms', 'recover_ms', 'reconcile_ms', 'track_ms'), self._active_tick_slots))

    def tick(self):
        diagnose = _p4a_enabled()
        elapsed = 0.
        if self.store.meta('state') != 'HALTED':
            if diagnose:
                started = perf_counter()
            self.step_maker()
            if diagnose:
                elapsed = (perf_counter() - started) * 1000
        with self._coordinator_lock:
            detail = self._tick_slots if diagnose else None
            if diagnose:
                detail[0] = elapsed
                detail[1] = detail[3] = detail[2] = 0.
            self._active_tick_slots = detail
            self._tick()
        self.reconcile_manual_open_requests()
        self.run_manual_open()

    def _tick(self):
        if self.store.meta('state')=='HALTED':
            return
        managed = self.active_maker_pair()
        exclusive = managed and self.store.meta('state') != 'HALTING' and not self.store.meta('flatten_requested')
        defer = exclusive and managed['maker_phase'] != 'RECOVERY' and self.clock() < managed['expires_at']+5
        self.stops.flush()
        self.roll_daily_upnl({},self.clock())
        pending={o['pair_id'] for o in self.executor.iter_orders(states=NONTERMINAL)
                 if not self._pair_owned(o['pair_id'])}
        skip = set()
        if exclusive:
            if managed['maker_phase'] in ('POST_SENT','RESTING','CANCEL_PENDING'):
                skip.add(managed['maker_cid'])
            skip.update(o['cid'] for o in self.executor.iter_orders(pair_id=managed['id'],states=('TERMINAL',),accounting_pending=True))
        detail = self._active_tick_slots
        if detail is not None:
            started = perf_counter()
        self.executor.recover(startup=False, managed_pair_id=managed['id'] if managed else None, retry_accounting=False)
        active=self.store.pairs(active=True)
        active_ids={p['id'] for p in active}
        live_ids = active_ids | pending
        for stale_pid in list(self._recovery_backoff_logged):
            if stale_pid not in live_ids:
                self._recovery_backoff_logged.pop(stale_pid, None)
        for p in chain(active,(self.store.get_pair(pid) for pid in pending-active_ids)):
            if p is None or self._pair_owned(p['id']) or p.get('maker_phase') not in (None,'DONE'):
                continue
            self.refresh_pair(p)
            if p['id'] in pending or self.needs_recovery(p):
                if self.store.meta('state')=='HALTING':
                    now_h = self.clock()
                    halting_idle = (
                        now_h < self.next_halt
                        and p['id'] not in pending
                        and not self.executor.pending_writes
                        and not p.get('maker_position_wait')
                        and next(self.executor.iter_orders(pair_id=p['id'], states=(*NONTERMINAL, 'INTENT')), None) is None
                    )
                    if halting_idle:
                        key_h = ('HALTING', self.next_halt)
                        prev_h = self._recovery_backoff_logged.get(p['id'])
                        if prev_h is not None and prev_h[0] == key_h and 0 <= now_h - prev_h[1] < 2.5:
                            continue
                        self.store.event('RECOVERY_ATTEMPT', dict(pair_id=p['id']))
                        self._recovery_backoff_logged[p['id']] = (key_h, now_h)
                    else:
                        self._recovery_backoff_logged.pop(p['id'], None)
                        self.store.event('RECOVERY_ATTEMPT', dict(pair_id=p['id']))
                else:
                    self.recover_pair(p, allow_backoff_throttle=True, pending_ids=pending)
        if detail is not None:
            detail[1] = (perf_counter() - started) * 1000
        if self.store.meta('state')=='HALTING':
            self.flatten_all('circuit_breaker')
            return
        for p in self.store.pairs(active=True):
            if self._pair_owned(p['id']) or p.get('maker_phase') not in (None,'DONE'):
                continue
            if not defer and self.clock()-self.last_reconcile>=60:
                if detail is not None:
                    started = perf_counter()
                self.reconcile()
                if detail is not None:
                    detail[2] += (perf_counter() - started) * 1000
                if self.store.meta('state') in ('HALTING','HALTED'):
                    return
            if self.clock()>=p.get('next_track',0):
                cache_only = bool(managed and managed['maker_phase'] in ('RESTING', 'HEDGE_PENDING'))
                if detail is not None:
                    started = perf_counter()
                self.track(p, cache_only=cache_only)
                if detail is not None:
                    detail[3] += (perf_counter() - started) * 1000
                if cache_only and self.ws_books and self.ws_books.bus.maker_urgent:
                    return
        if self.clock()-self.last_accounting_retry>=60:
            pending_pairs=set()
            for o in self.store.iter_orders(states=('TERMINAL',),accounting_pending=True):
                if o['cid'] in skip or self._pair_owned(o['pair_id']):
                    continue
                self.executor.account(o)
                pending_pairs.add(o['pair_id'])
            for pid in pending_pairs:
                p=self.store.get_pair(pid)
                if p is not None:
                    self.refresh_pair(p)
            self.last_accounting_retry=self.clock()
        if not defer and self.clock()-self.last_reconcile>=60:
            if detail is not None:
                started = perf_counter()
            self.reconcile()
            if detail is not None:
                detail[2] += (perf_counter() - started) * 1000
        if self.store.meta('state')=='HALTING':
            self.flatten_all('circuit_breaker')
        elif self.store.meta('flatten_requested'):
            self.flatten_all('margin_ratio')
            if not self.store.pairs(active=True):
                self.store.set_meta('flatten_requested',False)


_ORIG_EXECUTOR_ITER_ORDERS = Executor.iter_orders
_ORIG_WS_BOOKS_READ_BOOKS = WsBooks.read_books
_ORIG_ENGINE_CHECK_ORDER = Engine.check_order
_ORIG_ENGINE_CHECK_SEND_SIZE = Engine.check_send_size
_ORIG_ENGINE_MAKER_RELEASE = Engine._maker_release
_ORIG_ENGINE_WS_PAIR_BOOKS = Engine._ws_pair_books
_ORIG_ENGINE_WS_PAIR_BOOKS_WITH_TOKEN = Engine._ws_pair_books_with_token
_ORIG_ENGINE_EVALUATE_PROGRAM_SNAPSHOT = Engine._evaluate_program_snapshot
_ORIG_ENGINE_CHECK_NEW_RISK = Engine.check_new_risk
_ORIG_ENGINE_REVIEW_PROGRAM_PROOF = Engine._review_program_proof
_ORIG_ENGINE_PHASE3_FUNDING = Engine._phase3_funding
_ORIG_ENGINE_CHECK_WS_PREFLIGHT = Engine._check_ws_preflight
_ORIG_ENGINE_CHECK_REVIEW_RISK = Engine._check_review_risk

_ORIG_ENGINE_WS_BASELINE_READY = Engine._ws_baseline_ready
_ORIG_ENGINE_REQUIRE_PAIR_BASELINE = Engine._require_pair_baseline
_ORIG_ENGINE_OPENING_REVIEW = Engine.opening_review
_ORIG_ENGINE_REVIEW_ENTRY = Engine._review_entry
_ORIG_ENGINE_FETCH_OPENING_BOOKS = Engine.fetch_opening_books
_ORIG_ENGINE_FEES_FOR = Engine.fees_for
_ORIG_ENGINE_STAGE3_SUPPRESSION_VALIDATOR = Engine._stage3_suppression_validator
_ORIG_ENGINE_BUS_SHADOW_REJECT = Engine._bus_shadow_reject
_ORIG_SIZE_PLAN = size_plan
_ORIG_POLICY_REVIEW = review
_ORIG_CALL_SIZE_PLAN = _call_size_plan
