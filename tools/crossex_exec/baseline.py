"""Public mid-price history and direction-independent admission state.

No account reads, order calls or network transport. Sampling uses the existing
public queue; SQLite retains one observation per unordered pair / 30s bucket.
"""
from itertools import combinations, islice
from collections import Counter, namedtuple
from contextlib import contextmanager, nullcontext
from bisect import bisect_left, bisect_right
import ctypes
from decimal import Decimal, DivisionByZero, InvalidOperation, Overflow, localcontext
import inspect
import json
import math
import os
import re
from statistics import median
import threading
import time
from zlib import crc32

from tools.fill_sim.core import dec
from tools.fill_sim.exchanges import check_response
from ._parse import (
    method_unhooked,
    stage3_perf_fast_path_enabled,
    stage3c_perf_fast_path_enabled,
    stage3d_perf_fast_path_enabled,
    strict_nonneg_float as _finite_nonneg_float,
)
from .baseline_cache import (WindowCache, WindowMeta, LazySortedValues, _cache_compress_enabled,
                             advance_window, arithmetic_context)

_ORIG_WINDOW_CACHE_GET = WindowCache.get


BATCH_URLS = {
    'binance': 'https://fapi.binance.com/fapi/v1/ticker/bookTicker',
    'bybit': 'https://api.bybit.com/v5/market/tickers?category=linear',
    'okx': 'https://www.okx.com/api/v5/market/tickers?instType=SWAP',
    'gate': 'https://api.gateio.ws/api/v4/futures/usdt/tickers',
    'bitget': 'https://api.bitget.com/api/v3/market/tickers?category=USDT-FUTURES',
    # The current official documentation recommends V3 for new integrations.
    'aster': 'https://fapi.asterdex.com/fapi/v3/ticker/bookTicker',
}
V2_EXCHANGES = frozenset(BATCH_URLS) | frozenset(('hyperliquid', 'lighter'))
V2_QUOTES = frozenset(('USDT', 'USDC'))
SAMPLE_SECONDS = 30
WINDOW_SECONDS = 21600
RETENTION_SECONDS = 86400
BASELINE_SAMPLE_RETENTION_SECONDS = 36000  # 10h 样本留存（相对 6h 窗口多留 4h 余量，较 24h 缩减 58%）；24h 配对冷却仍严格使用 RETENTION_SECONDS。
FRESH_SECONDS = 90
VerifiedBaselineHint = namedtuple(
    'VerifiedBaselineHint',
    'key is_v2 reverse revision context since until no_future stats reversed_stats stamps_bytes baseline store '
    'state_row_data pruned_val cooldowns_map hint_ver_token',
    defaults=(None, None, None, None),
)
BASELINE_HINT_SQL = (
    "SELECT s.key, s.baseline_bps, s.mad_bps, s.count, s.first_at, s.latest_at,"
    " s.ready, s.blocked, s.checked_at, s.at,"
    " coalesce(r.inserted, 0), coalesce(r.edited, 0), r.edited_at,"
    " coalesce((SELECT rev FROM meta_revision WHERE key='pair_cooldowns'), 0),"
    " (SELECT value FROM meta WHERE key='pair_cooldowns'),"
    " (SELECT value FROM meta WHERE key='baseline_samples_pruned_before')"
    " FROM baseline_state s"
    " LEFT JOIN baseline_revision r ON r.pair_key=s.key"
    " WHERE s.key=?"
)
RECHECK_SECONDS = 600
DEFAULT_BASELINE_COLD_SHARDS = 10
MIN_BASELINE_COLD_SHARDS = 10
MAX_BASELINE_COLD_SHARDS = 40


def _baseline_cold_shards() -> int:
    """读取冷基线轮转分片数：默认 10 保持既有测试契约，支持 [10, 40] 严格正整数配置。"""
    raw = os.environ.get('CROSSEX_OPTW_BASELINE_COLD_SHARDS')
    if not isinstance(raw, str):
        return DEFAULT_BASELINE_COLD_SHARDS
    text = raw.strip()
    if not text or not text.isascii() or not text.isdecimal():
        return DEFAULT_BASELINE_COLD_SHARDS
    norm = text.lstrip('0') or '0'
    if len(norm) > 2:
        return DEFAULT_BASELINE_COLD_SHARDS
    val = int(norm)
    if MIN_BASELINE_COLD_SHARDS <= val <= MAX_BASELINE_COLD_SHARDS:
        return val
    return DEFAULT_BASELINE_COLD_SHARDS


def _baseline_due_ready_cap() -> int | None:
    """读取每轮例行 ready=1 到期重算上限：默认 None 不限制；配置 [32, 2048] 可在多轮内平滑打散僵尸惊群（blocked 与新就绪始终不限）。"""
    raw = os.environ.get('CROSSEX_OPTW_BASELINE_DUE_READY_CAP')
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or not text.isascii() or not text.isdecimal():
        return None
    norm = text.lstrip('0') or '0'
    if len(norm) > 4:
        return None
    val = int(norm)
    if 32 <= val <= 2048:
        return val
    return None


def _baseline_revision_clean(revision, entry):
    """确认当前 SQLite baseline_revision 与缓存 Window/Hint 窗口内完全一致：
    允许仅发生在 entry.since 之前的过期行删除（如 10h 样本裁剪递增 edited），
    严禁任何新增行（inserted 变化）、回退（edited 变小）、bool/NaN 伪造或窗口内/之后（edited_at >= entry.since）的删改。"""
    if revision is None or entry is None:
        return False
    prev = entry.revision
    if prev is None:
        return False
    is_tup = isinstance(revision, tuple) and len(revision) == 3
    prev_tup = isinstance(prev, tuple) and len(prev) == 3
    if is_tup and prev_tup:
        r0, r1, r2 = revision
        p0, p1, p2 = prev
        if (type(r0) is not int or type(p0) is not int
                or type(r1) is not int or type(p1) is not int):
            return False
        if r2 is not None and (isinstance(r2, bool) or not isinstance(r2, (int, float)) or not math.isfinite(r2)):
            return False
        if p2 is not None and (isinstance(p2, bool) or not isinstance(p2, (int, float)) or not math.isfinite(p2)):
            return False
        if revision == prev:
            return True
        if os.environ.get('CROSSEX_OPTW_P4B_FAST_PATH', '1') == '0':
            return False
        if r0 == p0 and r1 > p1 and r2 is not None:
            since = getattr(entry, 'since', None)
            return (isinstance(since, (int, float)) and not isinstance(since, bool)
                    and math.isfinite(since) and r2 < since)
        return False
    return type(revision) is type(prev) and not isinstance(revision, bool) and revision == prev

_ROUND_FIELDS = ('baseline_bps', 'mad_bps', 'count', 'first_at', 'latest_at',
                 'ready', 'blocked', 'checked_at')
COOLDOWN_REASONS = frozenset((
    'stop_loss', 'loss_limit', 'adverse_spread', 'max_hold', 'max_age',
    'pre_funding', 'funding_exit', 'funding_unknown', 'stale', 'stale_exit',
    'one_leg', 'unhedged_position', 'repair_failed', 'unknown_order',
))
INSTRUMENT_COOLDOWN_ESCALATION_SECONDS = (3600.0, 14400.0, 43200.0)
INSTRUMENT_COOLDOWN_HARD_CAP_SECONDS = (21600.0, 86400.0)
INSTRUMENT_COOLDOWN_HISTORY_SECONDS = 86400.0
class _MissingInstrumentCooldown:
    def __copy__(self):
        return self

    def __deepcopy__(self, memo):
        return self


INSTRUMENT_COOLDOWN_MISSING = _MissingInstrumentCooldown()
_OPENING_COOLDOWN_ROLES = (None, 'maker_open')
_EXCLUDED_COOLDOWN_ROLES = ('hedge_open',)


def supported_base(base):
    """Keep the existing baseline identity boundary, including ASCII-only keys."""
    return (isinstance(base, str) and bool(base) and base.isascii()
            and base.isalnum() and base == base.upper())


def pair_key(base, a, b):
    if not supported_base(base) or a == b or a not in BATCH_URLS or b not in BATCH_URLS:
        raise ValueError('baseline_identity_invalid')
    return '|'.join((base, *sorted((a, b))))


_V2_RAW_RE = re.compile(r'^[A-Za-z0-9._-]{1,40}$')


def _valid_v2_raw(raw):
    return isinstance(raw, str) and bool(_V2_RAW_RE.fullmatch(raw))


def pair_key_v2(base, buy, sell, buy_raw, sell_raw, buy_quote, sell_quote):
    """V2 有向带合约原名与币种的基线键（独立命名空间，防同名异合约/异 DEX 冲突，绝不覆盖 V1）。"""
    if (not supported_base(base) or buy == sell
            or buy not in V2_EXCHANGES or sell not in V2_EXCHANGES
            or not _valid_v2_raw(buy_raw) or not _valid_v2_raw(sell_raw)
            or buy_quote not in V2_QUOTES or sell_quote not in V2_QUOTES):
        raise ValueError('baseline_identity_invalid')
    return f"v2|{base}|{buy}:{buy_raw}:{buy_quote}>{sell}:{sell_raw}:{sell_quote}"


def validate_baseline_key(key):
    if not isinstance(key, str) or not key:
        raise ValueError('baseline_identity_invalid')
    parts = key.split('|')
    if len(parts) == 3 and parts[0] != 'v2':
        if pair_key(*parts) != key:
            raise ValueError('baseline_identity_invalid')
        return key
    if len(parts) == 3 and parts[0] == 'v2':
        base, legs = parts[1], parts[2]
        if legs.count('>') != 1:
            raise ValueError('baseline_identity_invalid')
        left, right = legs.split('>', 1)
        l_parts = left.split(':')
        r_parts = right.split(':')
        if len(l_parts) != 3 or len(r_parts) != 3:
            raise ValueError('baseline_identity_invalid')
        b_ex, b_raw, b_q = l_parts
        s_ex, s_raw, s_q = r_parts
        if pair_key_v2(base, b_ex, s_ex, b_raw, s_raw, b_q, s_q) != key:
            raise ValueError('baseline_identity_invalid')
        return key
    raise ValueError('baseline_identity_invalid')


def baseline_key_base(key):
    parts = key.split('|')
    if len(parts) == 3 and parts[0] == 'v2':
        return parts[1]
    return parts[0]


def compute_v2_observation_bps(buy_mid, sell_mid, buy_quote, sell_quote, fx_median=None):
    """按采样当时 FX 中位价计算 V2 有向基线观测点（绝不回填今日汇价，同币对共享 FX 相消）。"""
    if buy_quote not in V2_QUOTES or sell_quote not in V2_QUOTES:
        raise ValueError('unsupported_quote_currency')
    bm, sm = dec(buy_mid), dec(sell_mid)
    if bm <= 0 or sm <= 0:
        raise ValueError('invalid_public_mid')
    if buy_quote == sell_quote:
        return (sm / bm - 1) * 10000
    if fx_median is None:
        raise ValueError('fx_unavailable')
    fx = dec(fx_median)
    if fx <= 0:
        raise ValueError('external_fx_price')
    if buy_quote == 'USDC' and sell_quote == 'USDT':
        return (sm / (bm * fx) - 1) * 10000
    if buy_quote == 'USDT' and sell_quote == 'USDC':
        return ((sm * fx) / bm - 1) * 10000
    raise ValueError('unsupported_quote_currency')


def parse_tickers(ex, data, bases, now):
    """Only exact whitelist USDT perpetual symbols; ambiguity invalidates a coin."""
    check_response(ex, data)
    if ex == 'bybit':
        if data['result']['category'] != 'linear':
            raise ValueError('baseline_category_invalid')
        rows = data['result']['list']
    else:
        rows = data if ex in ('binance', 'aster', 'gate') else data['data']
    if not isinstance(rows, list):
        raise ValueError('baseline_batch_required')
    server = data.get('time' if ex == 'bybit' else 'requestTime') if isinstance(data, dict) else None
    if server is not None and not -5 <= dec(now)-dec(server)/1000 <= FRESH_SECONDS:
        raise ValueError('baseline_response_stale')
    names = {(base+'_USDT' if ex == 'gate' else base+'-USDT-SWAP' if ex == 'okx' else base+'USDT'):base
             for base in bases}
    symbol = 'contract' if ex == 'gate' else 'instId' if ex == 'okx' else 'symbol'
    bid, ask = (('highest_bid', 'lowest_ask') if ex == 'gate' else ('bidPx', 'askPx') if ex == 'okx'
                else ('bidPrice', 'askPrice') if ex in ('binance', 'aster') else ('bid1Price', 'ask1Price'))
    result, seen = {}, set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        base = names.get(row.get(symbol))
        if base is None:
            continue
        if base in seen:
            result.pop(base, None)
            continue
        seen.add(base)
        try:
            if ex == 'okx' and row['instType'] != 'SWAP':
                continue
            if ex == 'bitget' and row['category'] != 'USDT-FUTURES':
                continue
            at = row.get('ts' if ex == 'okx' else 'time') if ex in ('okx', 'binance', 'aster') else None
            if at is not None and not -5 <= dec(now)-dec(at)/1000 <= FRESH_SECONDS:
                continue
            low, high = dec(row[bid]), dec(row[ask])
            if 0 < low <= high:
                result[base] = (low+high)/2
        except (ValueError, KeyError, TypeError):
            continue
    return result


def cooldown_for(pair):
    """Return an idempotent expiry only after loss accounting is known and flat."""
    if (pair.get('state') != 'CLOSED' or pair.get('exit_reason') not in COOLDOWN_REASONS
            or pair.get('accounting_pending') is not False or pair.get('funding_known') is not True
            or pair.get('net_usd') is None or dec(pair['net_usd']) >= 0):
        return None
    legs = pair['instruments']
    exchanges = tuple(i['market']['exchange'] for i in legs)
    quotes = tuple(i.get('spec', {}).get('quote', 'USDT') for i in legs)
    if any(ex not in BATCH_URLS for ex in exchanges) or any(q != 'USDT' for q in quotes):
        key = pair_key_v2(
            pair['base'], exchanges[0], exchanges[1],
            legs[0]['market']['raw_symbol'], legs[1]['market']['raw_symbol'],
            quotes[0], quotes[1],
        )
    else:
        key = pair_key(pair['base'], *exchanges)
    return key, float(dec(pair['closed_at'])+RETENTION_SECONDS)


def _parse_order_filled(order):
    if 'filled' not in order or order['filled'] is None or isinstance(order['filled'], bool):
        return None
    filled = order['filled']
    if not isinstance(filled, (int, float, str, Decimal)):
        return None
    try:
        val = dec(filled)
    except (ValueError, TypeError, ArithmeticError):
        return None
    return val if val >= 0 else None


_VALID_ORDER_STATES = frozenset(('INTENT', 'SENT', 'ACK', 'UNKNOWN', 'UNSENT', 'SHADOW', 'TERMINAL', 'REJECTED'))


def classify_opening_rejection_order(order):
    """三态分类订单：'confirmed_reject'（已确认零成交开仓终态拒单）、'confirmed_excluded'（已确认排除）、'insufficient'（证据不足）。"""
    if not isinstance(order, dict):
        return 'insufficient'
    state = order.get('state')
    if not isinstance(state, str) or state not in _VALID_ORDER_STATES:
        return 'insufficient'
    has_rejected = 'rejected' in order
    if has_rejected and type(order['rejected']) is not bool:
        return 'insufficient'
    rej = order['rejected'] if has_rejected else None
    rej_not_flagged = (not has_rejected) or (rej is False)
    reduce_only = order.get('reduce_only')
    if reduce_only is True:
        return 'confirmed_excluded'
    role = order.get('role')
    if isinstance(role, str) and role in _EXCLUDED_COOLDOWN_ROLES:
        return 'confirmed_excluded'
    filled_val = _parse_order_filled(order)
    if (order.get('post_only_cancelled') is True
            and ((state == 'TERMINAL' and rej is False) or (state == 'REJECTED' and not has_rejected))
            and order.get('time_in_force') in ('POC', 'post_only')
            and filled_val is not None and filled_val == 0):
        return 'confirmed_excluded'
    if state in ('INTENT', 'SENT', 'ACK', 'UNKNOWN', 'UNSENT', 'SHADOW') and rej_not_flagged:
        return 'confirmed_excluded'
    if filled_val is not None and filled_val > 0 and (state != 'TERMINAL' or has_rejected):
        return 'confirmed_excluded'
    if state == 'TERMINAL' and rej is False and filled_val is not None:
        return 'confirmed_excluded'
    if reduce_only is not False:
        return 'insufficient'
    if role is not None and (not isinstance(role, str) or role not in _OPENING_COOLDOWN_ROLES):
        return 'insufficient'
    if state == 'REJECTED':
        pass
    elif state == 'TERMINAL' and rej is True:
        pass
    else:
        return 'insufficient'
    if filled_val is None or filled_val != 0:
        return 'insufficient'
    cid = order.get('cid')
    if not isinstance(cid, str) or not cid.strip():
        return 'insufficient'
    return 'confirmed_reject'


_VALID_MARKET_TYPES = ('spot', 'future')


def _order_market_key_and_exchange(order):
    if not isinstance(order, dict):
        return None, None
    inst = order.get('instrument')
    if not isinstance(inst, dict):
        return None, None
    market = inst.get('market')
    if not isinstance(market, dict):
        return None, None
    ex = market.get('exchange')
    mtype = market.get('market_type')
    raw_symbol = market.get('raw_symbol')
    if (not isinstance(ex, str) or ex not in V2_EXCHANGES
            or not isinstance(mtype, str) or mtype not in _VALID_MARKET_TYPES
            or not _valid_v2_raw(raw_symbol)):
        return None, None
    return f'{ex}|{mtype}|{raw_symbol}', ex


def _valid_market_key(key):
    if not isinstance(key, str):
        return False
    parts = key.split('|')
    if len(parts) != 3:
        return False
    ex, mtype, raw_symbol = parts
    return ex in V2_EXCHANGES and mtype in _VALID_MARKET_TYPES and _valid_v2_raw(raw_symbol)


def order_market_key(order):
    mk, _ = _order_market_key_and_exchange(order)
    return mk


def order_rejection_wall_time(order):
    """严格使用可核实的拒单终态确认时间 terminal_ms；缺失、损坏或早于发送/创建时间均返回 None（fail-closed，绝不回退发送时间）。"""
    val = _finite_nonneg_float(order.get('terminal_ms'))
    if val is None or val <= 0.0:
        return None
    for ref_key in ('sent_ms', 'sent_persisted_ms', 'ack_ms'):
        raw_ref = order.get(ref_key)
        if raw_ref is not None:
            ref_ms = _finite_nonneg_float(raw_ref)
            if ref_ms is None or val < ref_ms:
                return None
    raw_created = order.get('created_at')
    if raw_created is not None:
        created_s = _finite_nonneg_float(raw_created)
        created_ms = _finite_nonneg_float(created_s * 1000.0) if created_s is not None else None
        if created_ms is None or val < created_ms:
            return None
    return val / 1000.0


def normalize_stored_instrument_cooldowns(raw):
    """区分缺失键（允许空表）与显式 JSON null/非 dict/含非法市场键（返回 False 触发整表 fail-closed）。"""
    if raw is INSTRUMENT_COOLDOWN_MISSING:
        return {}
    if isinstance(raw, dict) and all(_valid_market_key(k) for k in raw):
        return raw
    return False


def _entry_until_or_corrupt(entry):
    raw_u = entry.get('until') if isinstance(entry, dict) else entry
    return _finite_nonneg_float(raw_u)


def instrument_cooldown_expiry(cooldowns, market_key, now):
    """共享单合约冷却解析器：未传返回 0.0；非 dict 或损坏条目一律 fail-closed 返回 +inf。"""
    if cooldowns is None or cooldowns is INSTRUMENT_COOLDOWN_MISSING:
        return 0.0
    if not isinstance(cooldowns, dict):
        return float('inf')
    if market_key not in cooldowns:
        return 0.0
    until = _entry_until_or_corrupt(cooldowns[market_key])
    if until is None:
        return float('inf')
    return until


def instrument_cooldown_active(cooldowns, market_key, now):
    """判断单合约开仓冷却是否处于激活态；时间非法或表损坏均 fail-closed 返回 True。"""
    if cooldowns is None or cooldowns is INSTRUMENT_COOLDOWN_MISSING:
        return False
    now_f = _finite_nonneg_float(now)
    if now_f is None:
        return True
    return instrument_cooldown_expiry(cooldowns, market_key, now_f) > now_f


def active_instrument_cooldown_keys(cooldowns, now):
    """返回当前活跃单合约冷却键集合；冷却表或时间非法返回 None（供 WS 刷新判断变化/恢复）。"""
    now_f = _finite_nonneg_float(now)
    if not isinstance(cooldowns, dict) or now_f is None:
        return None
    active = set()
    for key in cooldowns:
        if not _valid_market_key(key):
            return None
        if instrument_cooldown_expiry(cooldowns, key, now_f) > now_f:
            active.add(key)
    return frozenset(active)


def _replay_ladder(timestamps, ladder):
    """对同轨有序时间戳确定性重放 24h 链式升档，严格排列不变。"""
    if not timestamps:
        return 0, 0.0, None
    count = 0
    last_at = None
    until = 0.0
    for ts in sorted(timestamps):
        if last_at is not None and (ts - last_at) <= INSTRUMENT_COOLDOWN_HISTORY_SECONDS:
            count += 1
        else:
            count = 1
        dur = ladder[min(count - 1, len(ladder) - 1)]
        cand = ts + dur
        if cand > until:
            until = cand
        last_at = ts
    return count, last_at, until


def derive_instrument_cooldowns(order_rows, manual_override=INSTRUMENT_COOLDOWN_MISSING):
    """以 orders 终态拒单为单一事实源确定性派生单合约冷却表；任何不可核实/损坏拒单或损坏手动表均 fail-closed 返回 False。"""
    manual = normalize_stored_instrument_cooldowns(manual_override)
    if manual is False:
        return False
    default_tracks = {}
    hard_tracks = {}
    latest_code = {}
    seen_cids = set()
    for row_cid, order in order_rows:
        if not isinstance(row_cid, str) or not row_cid.strip():
            return False
        if not isinstance(order, dict) or order.get('cid') != row_cid:
            return False
        if row_cid in seen_cids:
            return False
        seen_cids.add(row_cid)
        verdict = classify_opening_rejection_order(order)
        if verdict == 'confirmed_excluded':
            continue
        if verdict != 'confirmed_reject':
            return False
        mk, exchange = _order_market_key_and_exchange(order)
        at = order_rejection_wall_time(order)
        if mk is None or at is None:
            return False
        code = order.get('venue_reject_code')
        if isinstance(code, str):
            code_str = code.strip() or None
        elif type(code) is int:
            code_str = str(code)
        else:
            code_str = None
        if exchange == 'aster' and code_str == '-5018':
            hard_tracks.setdefault(mk, []).append(at)
        else:
            default_tracks.setdefault(mk, []).append(at)
        if code_str is not None:
            cand_code = (at, code_str)
            prev = latest_code.get(mk)
            if prev is None or cand_code > prev:
                latest_code[mk] = cand_code

    result = {}
    for mk in set(default_tracks) | set(hard_tracks):
        d_hits, d_last, d_until = _replay_ladder(default_tracks.get(mk, ()), INSTRUMENT_COOLDOWN_ESCALATION_SECONDS)
        h_hits, h_last, h_until = _replay_ladder(hard_tracks.get(mk, ()), INSTRUMENT_COOLDOWN_HARD_CAP_SECONDS)
        until = max(d_until or 0.0, h_until or 0.0)
        last_at = max(d_last, h_last)
        hits = h_hits if h_hits > 0 and (h_until or 0.0) >= (d_until or 0.0) else d_hits
        code_info = latest_code.get(mk)
        result[mk] = dict(
            until=until,
            hits=hits,
            last_at=last_at,
            default_hits=d_hits,
            default_last_at=d_last,
            hard_hits=h_hits,
            hard_last_at=h_last,
            code=code_info[1] if code_info is not None else None,
        )

    for mk, entry in manual.items():
        if not _valid_market_key(mk):
            return False
        u = _entry_until_or_corrupt(entry)
        if u is None:
            # 损坏的手动条目按永久禁开保留，绝不被有限冷却覆写。
            result[mk] = entry
        elif mk not in result:
            result[mk] = entry
        elif u > result[mk]['until']:
            merged = dict(result[mk])
            merged['until'] = u
            result[mk] = merged
    return result


@contextmanager
def active_transaction(store, active, durable=True):
    """Check lifecycle before even BEGIN: close may have closed the connection."""
    with store.lock:
        if not active():
            yield False
        else:
            with store.transaction() if durable else store.lock:
                yield True


def _deviation_rank_unique(ordered, center, rank):
    """Select from two monotone halves without sorting all deviations again, and check strict uniqueness."""
    # Decimal rounding can put an even-count center outside the middle bracket.
    left = bisect_right(ordered, center)
    right = len(ordered)-left
    low, high = max(0, rank+1-right), min(rank+1, left)
    while low <= high:
        a = (low+high)//2
        b = rank+1-a
        ap = abs(ordered[left-a]-center) if a else None
        an = abs(ordered[left-a-1]-center) if a < left else None
        bp = abs(ordered[left+b-1]-center) if b else None
        bn = abs(ordered[left+b]-center) if b < right else None
        if ap is not None and bn is not None and ap > bn:
            high = a-1
        elif bp is not None and an is not None and bp > an:
            low = a+1
        else:
            if bp is None or (ap is not None and ap > bp):
                ai = abs(ordered[left-a+1]-center) if a > 1 else None
                unique = ((an is None or an > ap) and (ai is None or ai < ap)
                          and (bp is None or bp < ap) and (bn is None or bn > ap))
                return ap, unique
            if ap is None or bp > ap:
                bi = abs(ordered[left+b-2]-center) if b > 1 else None
                unique = ((bn is None or bn > bp) and (bi is None or bi < bp)
                          and (ap is None or ap < bp) and (an is None or an > bp))
                return bp, unique
            return ap, False
    raise AssertionError('baseline_deviation_partition')


def deviation_rank(ordered, center, rank):
    """Select from two monotone halves without sorting all deviations again."""
    return _deviation_rank_unique(ordered, center, rank)[0]


_REV_FLOOR = Decimal('-10000')
_STANDARD_TRAPS = frozenset((InvalidOperation, DivisionByZero, Overflow))
_MALLOC_TRIM = None


def _trim_heap():
    """在 Linux glibc 上释放空闲 arena 页，避免窗口轮转挤压 cgroup 文件页缓存。"""
    global _MALLOC_TRIM
    fn = _MALLOC_TRIM
    if fn is None:
        try:
            fn = ctypes.CDLL('libc.so.6').malloc_trim
            fn.argtypes = [ctypes.c_size_t]
            fn.restype = ctypes.c_int
            _MALLOC_TRIM = fn
        except Exception:
            _MALLOC_TRIM = fn = False
    if fn:
        try:
            fn(0)
        except Exception:
            pass


class _LazyReversedValues:
    """Lazy monotone non-decreasing view of reversed spreads for v > -10000."""
    __slots__ = ('_lazy', '_n', '_cache', '_all')

    def __init__(self, lazy):
        self._lazy = lazy
        self._n = len(lazy)
        self._cache = {}
        self._all = None

    def __len__(self):
        return self._n

    def seq_at(self, i):
        return self._lazy.seq_at(self._n - 1 - i)

    def __getitem__(self, i):
        d = self._cache.get(i)
        if d is None:
            v = self._lazy[self._n - 1 - i]
            d = (1 / (1 + v / 10000) - 1) * 10000
            self._cache[i] = d
        return d

    def all_values(self):
        if self._all is None:
            self._all = [(1 / (1 + v / 10000) - 1) * 10000 for v in self._lazy.all_values()]
        return self._all


def _exact_order_at(seq_view, rank):
    """Select the exact rank element matching stable chronological sort on ties."""
    n = len(seq_view)
    val = seq_view[rank]
    if (rank == 0 or seq_view[rank - 1] < val) and (rank + 1 == n or seq_view[rank + 1] > val):
        return val
    lo = bisect_left(seq_view, val)
    hi = bisect_right(seq_view, val)
    pos = sorted(range(lo, hi), key=seq_view.seq_at)[rank - lo]
    return seq_view[pos]


def _deviation_bounds(ordered, center, left, target):
    """Return exact (l_start, l_end, r_start, r_end) ranges where abs(ordered[i]-center) == target."""
    lo, hi = 0, left
    while lo < hi:
        mid = (lo + hi) // 2
        if abs(ordered[mid] - center) > target:
            lo = mid + 1
        else:
            hi = mid
    l_start = lo
    lo, hi = l_start, left
    while lo < hi:
        mid = (lo + hi) // 2
        if abs(ordered[mid] - center) >= target:
            lo = mid + 1
        else:
            hi = mid
    l_end = lo
    lo, hi = left, len(ordered)
    while lo < hi:
        mid = (lo + hi) // 2
        if abs(ordered[mid] - center) < target:
            lo = mid + 1
        else:
            hi = mid
    r_start = lo
    lo, hi = r_start, len(ordered)
    while lo < hi:
        mid = (lo + hi) // 2
        if abs(ordered[mid] - center) <= target:
            lo = mid + 1
        else:
            hi = mid
    r_end = lo
    return l_start, l_end, r_start, r_end


def median_deviation(values, ordered, center):
    n = len(ordered)
    ranks = ((n-1)//2, n//2)
    lower, lo_unique = _deviation_rank_unique(ordered, center, ranks[0])
    if ranks[0] == ranks[1]:
        if lo_unique:
            return median((lower,))
        upper = lower
    else:
        upper, hi_unique = _deviation_rank_unique(ordered, center, ranks[1])
        if lo_unique and hi_unique:
            return median((lower, upper))
    # Decimal equality can hide different scales. The old stable sort selected
    # tied deviations in original bucket order, so recover those exact operands
    # before the even-count average. No float conversion or quantization.
    seq_at = getattr(ordered, 'seq_at', None)
    if seq_at is not None:
        left = bisect_right(ordered, center)
        l_start, l_end, r_start, r_end = _deviation_bounds(ordered, center, left, lower)
        less = r_start - l_end
        tie_pos = sorted((*range(l_start, l_end), *range(r_start, r_end)), key=seq_at)
        first = abs(ordered[tie_pos[ranks[0] - less]] - center)
        if n % 2:
            return median((first,))
        if lower == upper:
            second = abs(ordered[tie_pos[ranks[1] - less]] - center)
        else:
            ul_s, ul_e, ur_s, ur_e = _deviation_bounds(ordered, center, left, upper)
            best_u = min((*range(ul_s, ul_e), *range(ur_s, ur_e)), key=seq_at)
            second = abs(ordered[best_u] - center)
        return median((first, second))
    if callable(values):
        values = values()
    less = 0
    ties = []
    first_upper = None
    for value in values:
        deviation = abs(value-center)
        if deviation < lower:
            less += 1
        elif deviation == lower:
            ties.append(deviation)
        elif first_upper is None and deviation == upper:
            first_upper = deviation
    first = ties[ranks[0]-less]
    if n % 2:
        return first
    second = ties[ranks[1]-less] if lower == upper else first_upper
    return median((first, second))


def _recheck_due(checked, now):
    return checked is None or now < checked or now - checked >= RECHECK_SECONDS


def _round_ready(stats, now):
    latest = stats['latest_at']
    return bool(stats['count'] >= 300 and latest-stats['first_at'] >= 10800
                and 0 <= now-latest <= FRESH_SECONDS)


def _round_latch(stats, previous, now, ready):
    checked = previous.get('checked_at')
    if ready and _recheck_due(checked, now):
        blocked = abs(dec(stats['baseline_bps'])) >= 80 or dec(stats['mad_bps']) >= 40
        return blocked, now
    return previous.get('blocked', False), checked


def _round_number(value):
    if value is None:
        return None
    if type(value) is float and math.isfinite(value):
        return value
    if type(value) is int and -1e300 < value < 1e300:
        return float(value)
    return float(dec(value))


class Baseline:
    def __init__(self, store, clock=time.time, *, cache_budget=None):
        self.store, self.clock = store, clock
        self._cache = WindowCache(budget=cache_budget)
        self._hint_pair_cooldowns = (None, {})
        self._diag = Counter()
        self._diag_lock = threading.Lock()
        self._zero_verified = set()
        self._last_short_verified = None
        # Only sampling rounds serialize here. Admission/status/account reads
        # never wait for this lock, nor does Engine.close().
        self._record_lock = threading.Lock()
        self._round_seq = 0
        self._v2_prune_after = ''
        self._inflight_lock = threading.Lock()
        self._inflight_rounds = []
        self._round_metrics = {}

    def diag_metrics(self) -> dict:
        if os.environ.get('CROSSEX_OPTW_P4A_FAST_PATH', '1') == '0':
            return {}
        from .storage import _proof_diag_snapshot
        proofs = getattr(self.store, '_no_future_after', None)
        proof_diag, proof_keys = _proof_diag_snapshot(proofs) if isinstance(proofs, dict) else ({}, 0)
        with self._diag_lock, self._cache.lock:
            out = dict(self._diag, hot_evicted=getattr(self._cache, 'hot_evictions', 0))
            if self._round_metrics:
                out.update(self._round_metrics)
                if hasattr(self._cache, '_diag_snapshot_locked'):
                    out.update(self._cache._diag_snapshot_locked())
                out['proof_keys'] = proof_keys
            if proof_diag:
                for k, v in proof_diag.items():
                    if v:
                        out['proof_' + k] = v
                if 'proof_keys' not in out:
                    out['proof_keys'] = proof_keys
            return out

    def _count_diag(self, name):
        with self._diag_lock:
            self._diag[name] += 1

    def acquire_inflight_round(self, at):
        """注册独立令牌的在途采样轮次，返回幂等释放函数（防重复时间戳误删与双重释放）。"""
        if at is None:
            return lambda: None
        entry = (object(), at)
        with self._inflight_lock:
            self._inflight_rounds.append(entry)
        released = False

        def release():
            nonlocal released
            with self._inflight_lock:
                if released:
                    return
                released = True
                try:
                    self._inflight_rounds.remove(entry)
                except ValueError:
                    pass

        return release

    @contextmanager
    def inflight_round(self, at):
        """标记在途采样轮次时间戳，避免并发 on-demand 读取提前推高缓存窗口边界。"""
        release = self.acquire_inflight_round(at)
        try:
            yield
        finally:
            release()

    def _inflight_round_at(self):
        with self._inflight_lock:
            return min(at for _, at in self._inflight_rounds) if self._inflight_rounds else None

    def record(self, mids, bases, at=None, *, active=lambda: True, quotes_valid=lambda: True):
        with self._record_lock:
            self._record(mids, bases, at, active, quotes_valid)

    def _record(self, mids, bases, at, active, quotes_valid):
        now = self.clock() if at is None else at
        try:
            with self.inflight_round(now):
                self._record_round(mids, bases, now, active, quotes_valid)
        except BaseException:
            self._clear_quotes(now, active)
            raise

    def _clear_quotes(self, now, active):
        with active_transaction(self.store, active) as accepted:
            if accepted:
                self.store.set_meta('baseline_quotes', dict(at=now, mids={}))

    def _retain_bases(self, bases):
        # Public catalogs can contain identities unsupported by this strategy.
        # Isolate them before quotes, samples AND empty-round status writes;
        # never normalize/rename them or abort valid pairs in the same round.
        bases = tuple(base for base in bases if supported_base(base))
        self._cache.retain(bases, include_v2=False)
        if self._zero_verified:
            base_set = set(bases)
            self._zero_verified = {
                k for k in self._zero_verified
                if k.startswith('v2|') or baseline_key_base(k) in base_set
            }
        return bases

    @staticmethod
    def _v1_samples(mids, bases, now):
        clean = {}
        clean_dec = {}
        for ex in BATCH_URLS:
            for base in bases:
                try:
                    value = dec(mids[ex][base])
                    if value > 0:
                        clean.setdefault(ex, {})[base] = str(value)
                        clean_dec.setdefault(ex, {})[base] = value
                except (KeyError, TypeError, ValueError, ArithmeticError):
                    continue
        def samples():
            bucket = int(now//SAMPLE_SECONDS)
            ex_pairs = tuple(combinations(sorted(BATCH_URLS), 2))
            for base in bases:
                for a, b in ex_pairs:
                    da = clean_dec.get(a)
                    db = clean_dec.get(b)
                    if da is None or db is None or base not in da or base not in db:
                        continue
                    yield (pair_key(base,a,b), bucket, now, str((db[base]/da[base]-1)*10000))
        return clean, samples()

    def _record_round(self, mids, bases, now, active, quotes_valid):
        bases = self._retain_bases(bases)
        self._cache.prune_expired_v2(now - WINDOW_SECONDS)
        mids, samples = self._v1_samples(mids, bases, now)
        initially_valid = bool(mids) and quotes_valid()
        if not initially_valid:
            self._clear_quotes(now, active)
        versioned = hasattr(self.store, 'baseline_window')
        if versioned:
            if not self.store.add_baseline_samples(samples, now, active):
                return
        else:  # The existing in-memory simulator implements the original Store protocol.
            with self.store.lock:
                if not active():
                    return
                self.store.add_baseline_samples(samples, now)
        with self.store.baseline_reader() if versioned else nullcontext(None) as reader:
            self._record_states(bases, now, active, reader, quotes_valid if initially_valid else None)
        if versioned:
            self.store.prune_baseline_states(bases, active, include_v2=False)
        else:
            with self.store.lock:
                if not active():
                    return
                if 'include_v2' in inspect.signature(self.store.prune_baseline_states).parameters:
                    self.store.prune_baseline_states(bases, include_v2=False)
                else:
                    self.store.prune_baseline_states(bases)
        with active_transaction(self.store, active) as accepted:
            if not accepted:
                return
            self.store.set_meta('baseline_quotes', dict(at=now, mids=mids if initially_valid and quotes_valid() else {}))
        self._checkpoint_wal(active)
        _trim_heap()

    def _checkpoint_wal(self, active):
        if not hasattr(self.store, 'checkpoint_wal'):
            return

        from .storage import Store, _ORIG_STORE_CHECKPOINT_WAL

        if (os.environ.get('CROSSEX_OPTW_P3_FAST_PATH', '1') != '0'
                and isinstance(self.store, Store)
                and method_unhooked(self.store, 'checkpoint_wal', _ORIG_STORE_CHECKPOINT_WAL)):
            self.store.checkpoint_wal(active=active, truncate_min_bytes=16 * 1024 * 1024)
        else:
            self.store.checkpoint_wal(active=active)

    @staticmethod
    def _v1_round_keys(bases):
        ex_suffixes = tuple(f'|{a}|{b}' for a, b in combinations(sorted(BATCH_URLS), 2))
        for base in bases:
            if not supported_base(base):
                raise ValueError('baseline_identity_invalid')
            for suffix in ex_suffixes:
                yield f'{base}{suffix}'

    def _record_states(self, bases, now, active, reader, quotes_valid=None):
        revoked = False

        def revoke_if_expired():
            nonlocal revoked
            if quotes_valid is not None and not revoked and not quotes_valid():
                self._clear_quotes(now, active)
                revoked = True

        self._record_key_states(self._v1_round_keys(bases), now, active, reader,
                                before_batch=revoke_if_expired if quotes_valid else None)

    def _record_key_states(self, keys, now, active, reader, *, v2=False, keys_validated=True,
                           before_batch=None, pipeline=False):
        keys = iter(keys)
        save_options = {'keys_validated': keys_validated}
        if pipeline:
            save_options['pipeline'] = True
        while True:
            if before_batch is not None:
                before_batch()
            s3c_fast = stage3c_perf_fast_path_enabled()
            s3d_fast = stage3d_perf_fast_path_enabled()
            # 阶段 3D.1：恢复 batch_sz=256，消除 128 缩批导致的 2x SQLite 事务与轮次耗时回退。
            batch_sz = 256 if (s3c_fast or s3d_fast) else (512 if v2 else 1024)
            batch = list(islice(keys, batch_sz))
            if not batch:
                return
            computed = []
            ctx = arithmetic_context()
            # Bound the WAL snapshot lifetime to one batch, with only one pair
            # decoded at a time. The reader never owns the account Store lock.
            with reader.snapshot() if reader else nullcontext():
                if reader is not None and hasattr(reader, 'iter_baseline_windows'):
                    use_round_snap = (
                        s3d_fast and isinstance(self._cache, WindowCache)
                        and method_unhooked(self._cache, 'get', _ORIG_WINDOW_CACHE_GET)
                        and method_unhooked(self, '_calculate', _ORIG_BASELINE_CALCULATE)
                        and hasattr(self._cache, 'snapshot_entries_for_round')
                    )
                    if use_round_snap:
                        # 单锁批量快照：未压缩热/活跃键零二次查表，压缩冷键保留原始字节零提前解压。
                        entries = self._cache.snapshot_entries_for_round(batch)
                    else:
                        entries = {key: self._cache.get(key) for key in batch}
                    p4b_hot_rev = not v2 and os.environ.get('CROSSEX_OPTW_P4B_FAST_PATH', '1') != '0'
                    fs_diag = {} if os.environ.get('CROSSEX_OPTW_P4A_FAST_PATH', '1') != '0' else None
                    iter_kw = dict(active=active, zero_verified=self._zero_verified)
                    if fs_diag is not None:
                        try:
                            if 'diag_counts' in inspect.signature(reader.iter_baseline_windows).parameters:
                                iter_kw['diag_counts'] = fs_diag
                        except (TypeError, ValueError):
                            pass
                    zero_ver = self._zero_verified
                    since_w = now - WINDOW_SECONDS
                    for key, revision, incremental, added in reader.iter_baseline_windows(
                            batch, since_w, now, entries, **iter_kw):
                        if (s3c_fast and revision == (0, 0, None) and not incremental and not added
                                and key in zero_ver):
                            computed.append((
                                key,
                                {'baseline_bps': None, 'mad_bps': None, 'count': 0, 'first_at': None, 'latest_at': None},
                                revision,
                                None,
                            ))
                            continue
                        want_rev = p4b_hot_rev and self._cache.is_hot(key)
                        if use_round_snap:
                            snap_entry = entries[key]
                            if snap_entry is not None and snap_entry.compressed:
                                # 阶段 3D WP-9F/3D.1：压缩态且窗口首尾与修订号均未变的冷键免 zlib 解压/重压，原地 touch 推进时间边界。
                                if (revision is not None and incremental and not added
                                        and snap_entry.revision == revision and snap_entry.context == ctx
                                        and (snap_entry.stats['first_at'] is None or snap_entry.stats['first_at'] >= since_w)
                                        and (snap_entry.stats['latest_at'] is None or snap_entry.stats['latest_at'] <= now)
                                        and (not want_rev or not snap_entry.stats['count']
                                             or snap_entry.reversed_stats is not None)):
                                    if fs_diag is not None:
                                        self._count_diag('cache_unchanged')
                                    from .storage import _proven_window_since
                                    proven_since = _proven_window_since(reader, key, revision, now)
                                    no_future = proven_since is not None and proven_since <= since_w
                                    if snap_entry.until < now or (no_future and not snap_entry.no_future and snap_entry.until == now):
                                        self._cache.touch(key, since_w, now, revision, payload=b'', stamps_bytes=b'',
                                                          no_future=no_future, token=snap_entry.token)
                                    rev_st = (dict(snap_entry.reversed_stats)
                                              if (want_rev and snap_entry.stats['count'] and snap_entry.reversed_stats is not None)
                                              else None)
                                    computed.append((key, dict(snap_entry.stats), revision, rev_st))
                                    continue
                                if incremental:
                                    # 锁外按需直解当前轮次快照，零二次锁查且与 iter_baseline_windows 精确同源。
                                    full_entry = self._cache.unpack_snapshot(snap_entry)
                                    pref = (full_entry, revision, True, added)
                                else:
                                    # 全量回退路径不读取旧窗口内容，免除无意义的 zlib 解压。
                                    pref = (None, revision, False, added)
                            else:
                                pref = (snap_entry, revision, incremental, added)
                            result = self._calculate(
                                key, now, reverse=want_rev, speculative_reverse=want_rev,
                                active=active, reader=reader, context=ctx,
                                prefetched=pref,
                                allow_cache_write=True)
                        else:
                            result = self._calculate(
                                key, now, reverse=want_rev, speculative_reverse=want_rev,
                                active=active, reader=reader, context=ctx,
                                prefetched=(entries[key], revision, incremental, added),
                                allow_cache_write=True)
                        if result is None:
                            return
                        computed.append((key, *result))
                    if fs_diag:
                        with self._diag_lock:
                            for cause, cnt in fs_diag.items():
                                self._diag[cause] += cnt
                    if len(computed) != len(batch):
                        return
                else:
                    for key in batch:
                        result = self._calculate(key, now, active=active, reader=reader,
                                                 allow_cache_write=True, context=ctx)
                        if result is None:
                            return
                        computed.append((key, *result))
            computed = self._publishable_round_states(computed, reader)
            retry = self._save_round_states(computed, now, active, **save_options)
            if retry is None:
                return
            for key in retry:
                if pipeline:
                    self._retry_pipeline_state(key, now, active)
                elif v2:
                    self._calculate_and_save_v2(
                        key, now, active=active, preserve_newer=True, allow_cache_write=True)
                else:
                    base, a, b = key.split('|')
                    self.status(base, a, b, now, active=active, preserve_newer=True)
            if s3c_fast:
                time.sleep(0)

    def _retry_pipeline_state(self, key, now, active):
        # Re-read a racing bucket and reconcile under the same write watermark.
        for _ in range(3):
            result = self._calculate(key, now, active=active, allow_cache_write=True)
            if result is None:
                return
            fresh = self._publishable_round_states([(key, *result)], None)
            if not self._save_round_states(fresh, now, active, keys_validated=True, pipeline=True):
                return
        raise ValueError('baseline_changed')

    def _publishable_round_states(self, computed, reader):
        source = reader or self.store
        return [row for row in computed if not self._unverified_window(source, row[2])]

    @staticmethod
    def _unverified_window(source, revision):
        if revision is not None or not hasattr(source, 'baseline_window'):
            return False
        # A native writer may publish its own state within its transaction.
        # A mismatching sample hook must never persist its admission latch.
        from .storage import _ORIG_STORE_BASELINE_SAMPLES
        return (getattr(source, '_baseline_snapshot', False)
                or not getattr(getattr(source, 'db', None), 'in_transaction', False)
                or not method_unhooked(source, 'baseline_samples', _ORIG_STORE_BASELINE_SAMPLES))

    def _prepare_round_rows(self, computed, now, *, keys_validated=False):
        # PublicStore imports the baseline identity validators at module load.
        from .public_store import PublicStore, _ORIGINAL_BASELINE_STATE_ROW, _ORIGINAL_SAVE_BASELINE_STATES
        from .storage import Store, _ORIG_STORE_SAVE_BASELINE_STATES
        writer = (_ORIG_STORE_SAVE_BASELINE_STATES if isinstance(self.store, Store)
                  else _ORIGINAL_SAVE_BASELINE_STATES)
        if (PublicStore.save_baseline_states is not _ORIGINAL_SAVE_BASELINE_STATES
                or not method_unhooked(self.store, 'save_baseline_states', writer)
                or not method_unhooked(self.store, '_baseline_state_row', _ORIGINAL_BASELINE_STATE_ROW)
                or not method_unhooked(self, '_state', _ORIGINAL_STATE)):
            return None
        rows = {}
        # A stale revision can discard even malformed input. Keep speculative
        # validation flags local and leave the two latch columns for the writer.
        with localcontext() as context:
            context.clear_flags()
            try:
                now_f = _round_number(now)
                if not math.isfinite(now_f):
                    return None
            except (TypeError, ValueError, ArithmeticError):
                return None
            for key, stats, _, _ in computed:
                try:
                    if not keys_validated:
                        validate_baseline_key(key)
                    count = stats['count']
                    center, mad = stats['baseline_bps'], stats['mad_bps']
                    first, latest = stats['first_at'], stats['latest_at']
                    if (type(count) is int and count == 0 and center is None and mad is None
                            and first is None and latest is None):
                        rows[key] = (key, None, None, 0.0, None, None, 0, 0, None, now_f)
                    else:
                        ready = _round_ready(stats, now)
                        rows[key] = (key, str(dec(center)) if center is not None else None,
                                     str(dec(mad)) if mad is not None else None, _round_number(count),
                                     _round_number(first), _round_number(latest), int(ready), 0, None, now_f)
                except (ValueError, TypeError, KeyError, ArithmeticError):
                    continue
            if any(context.flags.values()):
                # Replay signal-producing validation only for rows the writer accepts.
                return None
        return rows

    @staticmethod
    def _round_row(row, stats, previous, now, truncated):
        if row is None:
            return None
        checked = previous.get('checked_at')
        blocked = previous.get('blocked', False)
        if (type(blocked) is not bool
                or (checked is not None and not (type(checked) is float and math.isfinite(checked)))):
            return None  # Use the ordinary state encoder for noncanonical old fields.
        ready = row[6] and not truncated
        if not ready and not blocked and checked is None:
            return row if not row[6] else (*row[:6], 0, 0, None, row[-1])
        blocked, checked = _round_latch(stats, previous, now, ready)
        return (*row[:6], int(ready), int(blocked), float(checked) if checked is not None else None, row[-1])

    def _save_round_states(self, computed, now, active, *, keys_validated=False, pipeline=False):
        if keys_validated and method_unhooked(self, '_prepare_round_rows', _ORIGINAL_PREPARE_ROUND_ROWS):
            prepared = self._prepare_round_rows(computed, now, keys_validated=True)
        else:
            prepared = self._prepare_round_rows(computed, now)
        retry = []
        with active_transaction(self.store, active) as accepted:
            if not accepted:
                return
            rev_keys = [key for key, _, rev, _ in computed if rev is not None]
            revisions = (self.store.baseline_revisions(rev_keys)
                         if rev_keys and hasattr(self.store, 'baseline_revisions') else None)
            previous_map = (self.store.baseline_states([key for key, _, _, _ in computed])
                            if hasattr(self.store, 'baseline_states') else None)
            to_save = []
            truncated = self._is_window_truncated(now - WINDOW_SECONDS)
            for key, stats, revision, _ in computed:
                current_rev = (revisions[key] if revisions is not None
                               else self.store.baseline_revision(key)) if revision is not None else None
                if revision is not None and current_rev != revision:
                    retry.append(key)
                    continue
                previous = previous_map.get(key, {}) if previous_map is not None else self.store.baseline_state(key)
                # An on-demand check may have already published a newer
                # window. Do not roll its latch back with this slow round.
                previous_at = previous.get('at', now)
                if ((not pipeline or type(previous_at) in (int, float)) and previous_at > now
                        and (pipeline or self.clock() >= previous_at)):
                    continue
                if prepared is None:
                    row = self._state(key, stats, previous, now, truncated=truncated)
                else:
                    row = self._round_row(prepared.get(key), stats, previous, now, truncated)
                    if row is None:
                        state = self._state(key, stats, previous, now, truncated=truncated)
                        row = self.store._baseline_state_row(state)
                if pipeline and not previous and stats['count'] == 0 and key.startswith('v2|'):
                    continue
                if (pipeline and type(previous.get('at')) in (int, float) and now >= previous['at']
                        and type(previous.get('ready')) is bool and type(previous.get('blocked')) is bool):
                    values = row[1:-1] if prepared is not None else (row[name] for name in _ROUND_FIELDS)
                    if all(name in previous and previous[name] == value
                           for name, value in zip(_ROUND_FIELDS, values)):
                        continue
                to_save.append(row)
            if to_save:
                if prepared is not None:
                    self.store.save_baseline_states(to_save, _encoded=True)
                elif hasattr(self.store, 'save_baseline_states'):
                    self.store.save_baseline_states(to_save)
                else:
                    for state in to_save:
                        self.store.save_baseline_state(state)
        return retry

    @staticmethod
    def _verified_current_revision(source, key, entry):
        """Caller holds the source lock. Hooks and uncommitted rows require the exact reader."""
        from .storage import _ORIG_STORE_BASELINE_SAMPLES
        if (source.db.in_transaction
                or not method_unhooked(source, 'baseline_samples', _ORIG_STORE_BASELINE_SAMPLES)):
            return None
        rev = source.baseline_revision(key)
        return rev if _baseline_revision_clean(rev, entry) else None

    @classmethod
    def _verified_revision(cls, source, key, entry):
        return cls._verified_current_revision(source, key, entry) is not None

    def slide_cached_for_floors(self, key_reverse_map, now, *, budget_seconds=None, deadline=None,
                                should_yield=None, transient_out=None):
        """锁外基于已验证修订号做零 SQL 内存左端滑窗与反向统计补齐，支持全流程时间预算/首键前抢占、单键异常隔离与 CAS 防覆写。"""
        if (not key_reverse_map
                or os.environ.get('CROSSEX_OPTW_P4B_FAST_PATH', '1') == '0'
                or not hasattr(self.store, 'baseline_revisions')
                or not hasattr(self.store, '_no_future_after')
                or not hasattr(self.store, 'db')):
            return 0, False
        s3_fast = stage3_perf_fast_path_enabled()
        if not s3_fast:
            if deadline is None and budget_seconds is not None:
                deadline = time.monotonic() + budget_seconds
            if ((should_yield is not None and should_yield())
                    or (deadline is not None and time.monotonic() >= deadline)):
                return 0, True
            round_at = self._inflight_round_at()
            if round_at is not None and now >= round_at:
                return 0, False
            from .storage import _ORIG_STORE_BASELINE_SAMPLES, _remember_window_proof
            ctx = arithmetic_context()
            since = now - WINDOW_SECONDS
            work = []
            with self.store.lock:
                if (self.store.db.in_transaction
                        or not method_unhooked(self.store, 'baseline_samples', _ORIG_STORE_BASELINE_SAMPLES)):
                    return 0, False
                revisions = self.store.baseline_revisions(list(key_reverse_map))
                for key, need_rev in key_reverse_map.items():
                    entry = self._cache.get(key)
                    rev = revisions.get(key)
                    if (entry is None or not getattr(entry, 'stamps_bytes', None)
                            or not entry.no_future or entry.context != ctx
                            or not _baseline_revision_clean(rev, entry)
                            or not entry.since <= since <= now):
                        continue
                    latest = entry.stats.get('latest_at')
                    if latest is not None and not (isinstance(latest, (int, float)) and latest <= now):
                        continue
                    first = entry.stats.get('first_at')
                    left_expired = (isinstance(first, (int, float)) and math.isfinite(first)
                                    and first + WINDOW_SECONDS <= now)
                    missing_rev = bool(need_rev and entry.reversed_stats is None and entry.stats.get('count'))
                    if not left_expired and not missing_rev:
                        continue
                    work.append((key, entry, rev, bool(need_rev)))
            slid = 0
            for key, entry, rev, need_rev in work:
                if ((should_yield is not None and should_yield())
                        or (deadline is not None and time.monotonic() >= deadline)):
                    return slid, True
                round_at = self._inflight_round_at()
                if round_at is not None and now >= round_at:
                    break
                with self._cache.lock:
                    cur_entry = self._cache.entries.get(key)
                if cur_entry is None or cur_entry.token != entry.token:
                    continue
                if now >= entry.until:
                    # 仅在确认未被预算/抢占中断且缓存条目 token 仍未变更时发布滑窗证明，避免预发布污染槽位。
                    _remember_window_proof(self.store._no_future_after, key, rev, entry.since, now)
                try:
                    with localcontext() as slide_ctx:
                        slide_ctx.clear_flags()
                        self._calculate(
                            key, now, reverse=need_rev, speculative_reverse=True, expected_entry=entry,
                            context=ctx, prefetched=(entry, rev, True, ()), allow_cache_write=False)
                except ArithmeticError:
                    continue
                slid += 1
            return slid, False

        # Stage 3A WP-1：store.lock 内零解压（仅 peek_meta），循环起点计时且至少推进 1 键（防 44ms 活锁），
        # 在途 exec-baseline 期间允许纯只读内存临时滑窗写入 transient_out（零缓存污染）。
        if should_yield is not None and should_yield():
            return 0, True
        round_at = self._inflight_round_at()
        if round_at is not None and now >= round_at and transient_out is None:
            return 0, False
        from .storage import _ORIG_STORE_BASELINE_SAMPLES, _remember_window_proof
        ctx = arithmetic_context()
        since = now - WINDOW_SECONDS
        use_peek = (
            isinstance(self._cache, WindowCache)
            and method_unhooked(self._cache, 'get', _ORIG_WINDOW_CACHE_GET)
            and hasattr(self._cache, 'peek_meta')
        )
        work = []
        with self.store.lock:
            if (self.store.db.in_transaction
                    or not method_unhooked(self.store, 'baseline_samples', _ORIG_STORE_BASELINE_SAMPLES)):
                return 0, False
            revisions = self.store.baseline_revisions(list(key_reverse_map))
            for key, need_rev in key_reverse_map.items():
                meta = self._cache.peek_meta(key) if use_peek else self._cache.get(key)
                rev = revisions.get(key)
                has_stamps = meta.has_stamps if (use_peek and meta is not None) else bool(getattr(meta, 'stamps_bytes', None))
                if (meta is None or not has_stamps
                        or not meta.no_future or meta.context != ctx
                        or not _baseline_revision_clean(rev, meta)
                        or not meta.since <= since <= now):
                    continue
                latest = meta.stats.get('latest_at')
                if latest is not None and not (isinstance(latest, (int, float)) and latest <= now):
                    continue
                first = meta.stats.get('first_at')
                left_expired = (isinstance(first, (int, float)) and math.isfinite(first)
                                and first + WINDOW_SECONDS <= now)
                missing_rev = bool(need_rev and meta.reversed_stats is None and meta.stats.get('count'))
                if not left_expired and not missing_rev:
                    continue
                work.append((key, meta.token, rev, bool(need_rev), None if use_peek else meta))
        if not work:
            return 0, False
        if deadline is None and budget_seconds is not None:
            deadline = time.monotonic() + budget_seconds
        slid = 0
        for key, expected_token, rev, need_rev, pre_entry in work:
            if should_yield is not None and should_yield():
                return slid, True
            if slid > 0 and deadline is not None and time.monotonic() >= deadline:
                return slid, True
            round_at = self._inflight_round_at()
            inflight_now = round_at is not None and now >= round_at
            if inflight_now and transient_out is None:
                break
            entry = self._cache.get(key) if pre_entry is None else pre_entry
            if (entry is None or not getattr(entry, 'stamps_bytes', None)
                    or not entry.no_future or entry.context != ctx
                    or not _baseline_revision_clean(rev, entry)
                    or not entry.since <= since <= now):
                continue
            if expected_token is not None and entry.token is not expected_token:
                continue
            if inflight_now:
                # 在途 exec-baseline 窗口：纯只读内存临时滑窗，绝不写 WindowCache、绝不发 _remember_window_proof。
                try:
                    with localcontext() as slide_ctx:
                        slide_ctx.clear_flags()
                        stats, _, rev_stats = self._calculate(
                            key, now, reverse=need_rev, speculative_reverse=True, expected_entry=entry,
                            context=ctx, prefetched=(entry, rev, True, ()),
                            allow_cache_write=False, no_cache_write=True)
                except ArithmeticError:
                    continue
                transient_out[key] = WindowMeta(
                    since=since,
                    until=now,
                    revision=rev,
                    stats=dict(stats),
                    reversed_stats=dict(rev_stats) if rev_stats is not None else None,
                    context=ctx,
                    count=stats.get('count', 0),
                    no_future=True,
                    has_stamps=True,
                    compressed=False,
                    token=entry.token,
                )
                slid += 1
                continue
            with self._cache.lock:
                cur_entry = self._cache.entries.get(key)
            if cur_entry is None or cur_entry.token is not entry.token:
                continue
            if now >= entry.until:
                _remember_window_proof(self.store._no_future_after, key, rev, entry.since, now)
            try:
                with localcontext() as slide_ctx:
                    slide_ctx.clear_flags()
                    self._calculate(
                        key, now, reverse=need_rev, speculative_reverse=True, expected_entry=entry,
                        context=ctx, prefetched=(entry, rev, True, ()), allow_cache_write=False)
            except ArithmeticError:
                continue
            slid += 1
        return slid, False

    def _read_window(self, source, key, since, now, entry, context):
        # The Store certifies both timestamp and bucket bounds in the same snapshot
        # as the rows. Keep that evidence with the Window after the Store's proof LRU expires.
        if (entry is not None and entry.no_future and entry.context == context
                and entry.since <= since <= now):
            rev = self._verified_current_revision(source, key, entry)
            if rev is not None:
                if now > entry.until or (now == entry.until and rev != entry.revision):
                    from .storage import _remember_window_proof
                    _remember_window_proof(source._no_future_after, key, rev, entry.since, now)
                return rev, True, []
        return source.baseline_window(key, since, now, entry)

    def _calculate(self, key, now, reverse=False, active=lambda: True, reader=None, *, evict=False,
                   prefetched=None, allow_cache_write=False, context=None,
                   speculative_reverse=False, expected_entry=None, no_cache_write=False):
        since = now-WINDOW_SECONDS
        source = reader or self.store
        if context is None:
            context = arithmetic_context()
        if prefetched is not None:
            entry, revision, incremental, added = prefetched
        else:
            entry = self._cache.get(key)
            with source.lock:
                if not active():
                    return None
                if hasattr(source, 'baseline_window'):
                    revision, incremental, added = self._read_window(source, key, since, now, entry, context)
                else:
                    revision, incremental = None, False
                    added = source.baseline_samples(key, since, now)
        in_txn = bool(getattr(getattr(source, 'db', None), 'in_transaction', False)) and not getattr(source, '_baseline_snapshot', False)
        round_at = None if allow_cache_write else self._inflight_round_at()
        cacheable = (not no_cache_write) and revision is not None and not in_txn and (round_at is None or now < round_at)
        diagnostics = os.environ.get('CROSSEX_OPTW_P4A_FAST_PATH', '1') != '0'
        if diagnostics and revision is not None and not in_txn and round_at is not None and now >= round_at:
            self._count_diag('inflight_skip_cache')
        if cacheable:
            from .storage import _proven_window_since
            proven_since = _proven_window_since(source, key, revision, now)
        else:
            proven_since = None
        no_future = proven_since is not None and proven_since <= since
        unchanged = (revision is not None and incremental and not added
                     and entry.revision == revision and entry.context == context
                     and (entry.stats['first_at'] is None or entry.stats['first_at'] >= since)
                     and (entry.stats['latest_at'] is None or entry.stats['latest_at'] <= now))
        values = None
        lazy = None
        if unchanged:
            if diagnostics:
                self._count_diag('cache_unchanged')
            stats = dict(entry.stats)
            payload = entry.payload
            if cacheable and (entry.until < now or (no_future and not entry.no_future and entry.until == now)):
                self._cache.touch(key, since, now, revision, payload=payload, stamps_bytes=entry.stamps_bytes,
                                  no_future=no_future, token=entry.token)
        elif incremental:
            if diagnostics:
                self._count_diag('cache_slide')
            advanced = advance_window(entry, since, now, added)
            if advanced is not None:
                stamps, vb, off, ord_, base_off, base_seq, dec_cache = advanced
                n = len(ord_)
                if n:
                    lazy = LazySortedValues(vb, off, ord_, base_seq, base_off, dec_cache)
                    center = median((lazy[n//2],)) if n % 2 else median((lazy[n//2 - 1], lazy[n//2]))
                    mad = median_deviation(lazy.all_values, lazy, center)
                else:
                    center = mad = None
                stats = dict(baseline_bps=str(center) if center is not None else None,
                             mad_bps=str(mad) if mad is not None else None, count=n,
                             first_at=stamps[0] if n else None, latest_at=stamps[-1] if n else None)
                payload = (self._cache.put_indexed(key, since, now, revision, stamps, vb, off, ord_,
                                                   base_off, base_seq, stats, evict=evict, no_future=no_future,
                                                   expected_entry=expected_entry)
                           if cacheable else None)
            else:
                old_stamps, old_values = entry.columns()
                lo = bisect_left(old_stamps, since)
                hi = bisect_right(old_stamps, now)
                stamps = old_stamps[lo:hi]
                val_strs = old_values[lo:hi]
                values = list(map(Decimal, val_strs))
                for at_val, bps_val in added:
                    values.append(dec(bps_val))
                    stamps.append(at_val)
                    val_strs.append(bps_val)
                ordered = sorted(values)
                center = median(ordered[(len(values)-1)//2:len(values)//2+1]) if values else None
                mad = median_deviation(values, ordered, center) if values else None
                stats = dict(baseline_bps=str(center) if center is not None else None,
                             mad_bps=str(mad) if mad is not None else None, count=len(val_strs),
                             first_at=stamps[0] if stamps else None, latest_at=stamps[-1] if stamps else None)
                payload = (self._cache.put_columns(key, since, now, revision, stamps, val_strs, stats,
                                                   evict=evict, values_dec=values, no_future=no_future,
                                                   expected_entry=expected_entry)
                           if cacheable else None)
        else:
            if diagnostics:
                self._count_diag('db_full_scan')
            rows = added
            values = [dec(value) for _, value in rows]
            ordered = sorted(values)
            center = median(ordered[(len(values)-1)//2:len(values)//2+1]) if values else None
            mad = median_deviation(values, ordered, center) if values else None
            stats = dict(baseline_bps=str(center) if center is not None else None,
                         mad_bps=str(mad) if mad is not None else None, count=len(rows),
                         first_at=rows[0][0] if rows else None, latest_at=rows[-1][0] if rows else None)
            payload = (self._cache.put_columns(key, since, now, revision,
                                               [r[0] for r in rows], [r[1] for r in rows], stats,
                                               evict=evict, values_dec=values, no_future=no_future)
                       if cacheable else None)
        reversed_stats = None
        if reverse and stats['count']:
            rev_guard = localcontext() if speculative_reverse else nullcontext()
            try:
                with rev_guard as rev_ctx:
                    if speculative_reverse and rev_ctx is not None:
                        rev_ctx.clear_flags()
                    if unchanged and entry.reversed_stats is not None:
                        reversed_stats = dict(entry.reversed_stats)
                    else:
                        if lazy is None and unchanged and entry.order_bytes:
                            lazy = LazySortedValues(entry.payload, entry.offsets_array(), entry.order_array(),
                                                    entry.base_seq, entry.base_off)
                        if lazy is not None and lazy[0] > _REV_FLOOR and set(context[6]) <= _STANDARD_TRAPS:
                            rev_view = _LazyReversedValues(lazy)
                            n = len(rev_view)
                            # 在当前上下文校验两端极点；若触发 DivisionByZero/Overflow 立即与全量路径一致抛出，非有限值则回退全量路径。
                            if rev_view[n - 1].is_finite() and rev_view[0].is_finite():
                                center = (median((_exact_order_at(rev_view, n // 2),)) if n % 2
                                          else median((_exact_order_at(rev_view, n // 2 - 1), _exact_order_at(rev_view, n // 2))))
                                mad = median_deviation(rev_view.all_values, rev_view, center)
                                reversed_stats = dict(baseline_bps=str(center), mad_bps=str(mad))
                        if reversed_stats is None:
                            if values is None:
                                values = lazy.all_values() if lazy is not None else [dec(v) for _, v in entry.rows()]
                            rev_values = [(1/(1+v/10000)-1)*10000 for v in values]
                            center = median(rev_values)
                            reversed_stats = dict(baseline_bps=str(center), mad_bps=str(median(abs(v-center) for v in rev_values)))
                        if cacheable and payload is not None:
                            self._cache.put_reversed(key, revision, context, reversed_stats, payload=payload,
                                                     token=entry.token if unchanged and entry is not None else None)
            except ArithmeticError:
                if not speculative_reverse:
                    raise
                reversed_stats = None
        return stats, revision, reversed_stats

    def _is_window_truncated(self, since):
        """若 10h 样本裁剪已越过所请求的 6h 窗口起点（例如时钟大幅回拨），返回 True 强制未就绪并保留既有阻断锁存。"""
        meta = getattr(self.store, 'cached_meta', self.store.meta)
        pruned = meta('baseline_samples_pruned_before', None)
        if type(pruned) in (int, float) and math.isfinite(pruned):
            return since < pruned
        return False

    @staticmethod
    def _state(key, stats, previous, now, *, truncated=False):
        ready = not truncated and _round_ready(stats, now)
        blocked, checked = _round_latch(stats, previous, now, ready)
        return dict(stats, key=key, ready=ready, blocked=blocked, checked_at=checked, at=now)

    def latest(self, base):
        return self.store.latest_baseline(base)

    def short_window_assessment(self, base, buy, sell, gross_top_bps, now=None, *, baseline_6h_bps, key=None):
        """读取最近十分钟的有向样本，判断当前价差是否已持续存在。"""
        now = self.clock() if now is None else now
        is_v2 = key is not None
        if is_v2:
            validate_baseline_key(key)
        else:
            key = pair_key(base, buy, sell)
        since = now - 600
        reverse = not is_v2 and buy > sell
        context = arithmetic_context()
        cache_slice = False
        if hasattr(self.store, 'baseline_window'):
            entry = self._cache.get(key)
            if context is not None and entry is not None and entry.no_future:
                stamps = memoryview(entry.stamps_bytes).cast('d')
                lo, hi = bisect_left(stamps, since), bisect_right(stamps, now)
                s3c_fast = stage3c_perf_fast_path_enabled()
                short_at_val = (self._cache.get_short_at(key, entry)
                                if (s3c_fast and hasattr(self._cache, 'get_short_at')) else entry.short_at)
                view = self._cache.short_view(key, entry, reverse, lo, hi, now)
                cache_slice = (entry.context == context and entry.since <= since and entry.until <= now
                               and (short_at_val is None or now >= short_at_val)
                               and hi-lo >= 16 and 0 <= now-stamps[hi-1] <= 60)
                if cache_slice and view is not None:
                    with self.store.lock:
                        lv = getattr(self, '_last_short_verified', None) if s3c_fast else None
                        if (lv is not None and lv[0] == key
                                and _baseline_revision_clean(lv[1], entry)
                                and hasattr(self.store, 'baseline_hint_version_locked')
                                and method_unhooked(self, '_is_window_truncated', _ORIGINAL_WINDOW_TRUNCATED)
                                and self.store.baseline_hint_version_locked(key, expected=lv[2]) == lv[2]):
                            from .storage import Store, _ORIG_STORE_BASELINE_REVISION
                            if (isinstance(self.store, Store)
                                    and method_unhooked(self.store, 'baseline_revision', _ORIG_STORE_BASELINE_REVISION)):
                                pruned_lv = lv[3]
                                trunc_lv = (type(pruned_lv) in (int, float)
                                            and math.isfinite(pruned_lv) and since < pruned_lv)
                                if not trunc_lv:
                                    return self._short_result(dec(baseline_6h_bps), gross_top_bps,
                                                              view.values, view.median, ordered=True)
                        if (self._verified_revision(self.store, key, entry)
                                and not self._is_window_truncated(since)):
                            return self._short_result(dec(baseline_6h_bps), gross_top_bps,
                                                      view.values, view.median, ordered=True)
            revision, incremental, added = self.store.baseline_window(key, since, now, entry)
            cache_slice = cache_slice and incremental and _baseline_revision_clean(revision, entry) and not added
            if incremental and entry is not None:
                stamps = memoryview(entry.stamps_bytes).cast('d')
                lo = bisect_left(stamps, since)
                hi = bisect_right(stamps, now)
                if hi > lo:
                    if entry.offsets_bytes:
                        off = memoryview(entry.offsets_bytes).cast('I')
                        k_start = off[lo] - entry.base_off
                        k_end = off[hi] - entry.base_off - 1
                        kept_vals = entry.payload[k_start:k_end].decode('ascii').split('\n')
                    else:
                        _, all_vals = entry.columns()
                        kept_vals = all_vals[lo:hi]
                    rows = list(zip(stamps[lo:hi], kept_vals))
                else:
                    rows = []
                if added:
                    rows.extend((at_val, bps_val) for at_val, bps_val in added if since <= at_val <= now)
            else:
                rows = added
        else:
            rows = self.store.baseline_samples(key, since, now)
        b6 = dec(baseline_6h_bps)
        truncated = self._is_window_truncated(since)
        if truncated or len(rows) < 16 or not 0 <= now - rows[-1][0] <= 60:
            return dict(active=False, effective_baseline_bps=str(b6), b10m_bps=None,
                        persistent=False, sample_count=0 if truncated else len(rows))
        values = [dec(v) for _, v in rows]
        if reverse:
            values = [(1 / (1 + v / 10000) - 1) * 10000 for v in values]
        if cache_slice and all(v.is_finite() for v in values):
            ordered = tuple(sorted(values))
            n = len(ordered)
            b10m = median(ordered[(n-1)//2:n//2+1])
            self._cache.put_short_view(key, entry, reverse, lo, hi, now, ordered, b10m)
            return self._short_result(b6, gross_top_bps, ordered, b10m, ordered=True)
        return self._short_result(b6, gross_top_bps, values, median(values), ordered=False)

    @staticmethod
    def _short_result(b6, gross_top_bps, values, b10m, *, ordered):
        b0 = max(dec(0), b6)
        effective = max(b6, b10m) if b6 < 0 else max(b0, b10m)
        gross = dec(gross_top_bps)
        cut = b0 + (gross - b0) / 2
        persistent = gross > b0 and (len(values) - bisect_left(values, cut) >= 16 if ordered
                                     else sum(v >= cut for v in values) >= 16)
        return dict(active=True, effective_baseline_bps=str(effective), b10m_bps=str(b10m),
                    persistent=persistent, sample_count=len(values))

    def _read_only_state(self, key, stats, previous, now, revision, *, check_recovery=False, _stamps_bytes=None, truncated=None):
        if not previous or type(previous.get('at')) not in (int, float) or not now >= previous['at']:
            return None
        if type(previous.get('ready')) is not bool or type(previous.get('blocked')) is not bool:
            return None
        checked = previous.get('checked_at')
        if checked is not None and (type(checked) not in (int, float) or not math.isfinite(checked)):
            return None
        if truncated is None:
            truncated = self._is_window_truncated(now - WINDOW_SECONDS)
        state = self._state(key, stats, previous, now, truncated=truncated)
        fields = ('ready', 'blocked', 'checked_at')
        if check_recovery and previous['ready'] and state['ready']:
            # V1 require publishes the first fresh observation after a sampling outage.
            latest = previous.get('latest_at')
            if (type(latest) in (int, float) and stats['first_at'] <= latest
                    and stats['latest_at'] - latest > FRESH_SECONDS):
                entry = self._cache.get(key)
                if entry is not None and entry.revision == revision and entry.stats == stats:
                    preceding = memoryview(entry.stamps_bytes).cast('d')[-2]
                elif _stamps_bytes is not None and len(_stamps_bytes) == 8 * stats['count'] and stats['count'] >= 2:
                    preceding = memoryview(_stamps_bytes).cast('d')[-2]
                else:
                    rows = self.store.baseline_samples(key, latest, now)
                    preceding = rows[-2][0] if len(rows) >= 2 else None
                if preceding == latest:
                    return None
        if all(name in previous and state[name] == previous[name] for name in fields):
            return state
        return None

    def status(self, base, buy, sell, now=None, *, active=lambda: True, preserve_newer=False,
               persist_unchanged=True, _check_recovery=False):
        now = self.clock() if now is None else now
        key = pair_key(base, buy, sell)
        for _ in range(3):
            result = self._calculate(key, now, buy > sell, active, evict=True)
            if result is None:
                return None
            stats, revision, reversed_stats = result
            publish = not self._unverified_window(self.store, revision)
            if not persist_unchanged and revision is not None:
                with self.store.lock:
                    if not active():
                        return None
                    if self.store.baseline_revision(key) != revision:
                        continue
                    previous = self.store.baseline_state(key)
                    state = self._read_only_state(key, stats, previous, now, revision, check_recovery=_check_recovery)
                    if state is not None:
                        return dict(state, **reversed_stats) if reversed_stats else state
            with active_transaction(self.store, active, revision is not None) as accepted:
                if not accepted:
                    return None
                if revision is not None and self.store.baseline_revision(key) != revision:
                    continue
                previous = self.store.baseline_state(key)
                if preserve_newer and previous.get('at', now) > now and self.clock() >= previous['at']:
                    return previous
                state = self._state(key, stats, previous, now,
                                    truncated=self._is_window_truncated(now - WINDOW_SECONDS))
                if publish:
                    self.store.save_baseline_state(state)
            return dict(state, **reversed_stats) if reversed_stats else state
        raise ValueError('baseline_changed')

    def _try_require_from_hint(self, key, is_v2, reverse, now, hint):
        since = now - WINDOW_SECONDS
        if not (isinstance(hint, VerifiedBaselineHint) and hint.baseline is self and hint.store is self.store
                and hint.key == key
                and hint.is_v2 == is_v2 and hint.reverse == reverse
                and hint.context == arithmetic_context() and hint.since <= since <= now
                and (hint.no_future or now <= hint.until)
                and (hint.stats.get('first_at') is None or hint.stats['first_at'] >= since)
                and (hint.stats.get('latest_at') is None or hint.stats['latest_at'] <= now)
                and (not reverse or not hint.stats.get('count') or hint.reversed_stats is not None)):
            self._count_diag('reuse_miss')
            return None

        from .public_store import _ORIG_STORE_BASELINE_STATE, state_row
        from .storage import (Store, _ORIG_STORE_BASELINE_REVISION, _ORIG_STORE_META_WITH_REVISION,
                              _ORIG_STORE_BASELINE_SAMPLES, _ORIG_STORE_META, _ORIG_STORE_CACHED_META,
                              _ORIG_STORE_READ_META_REVISION, _ORIG_STORE_READ_SNAPSHOT)
        store = self.store
        if not (isinstance(store, Store)
                and method_unhooked(store, 'baseline_samples', _ORIG_STORE_BASELINE_SAMPLES)
                and method_unhooked(store, 'baseline_revision', _ORIG_STORE_BASELINE_REVISION)
                and method_unhooked(store, 'baseline_state', _ORIG_STORE_BASELINE_STATE)
                and method_unhooked(store, 'read_snapshot', _ORIG_STORE_READ_SNAPSHOT)
                and method_unhooked(store, 'meta', _ORIG_STORE_META)
                and method_unhooked(store, 'cached_meta', _ORIG_STORE_CACHED_META)
                and method_unhooked(store, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION)
                and (_ORIG_STORE_READ_META_REVISION is None
                     or method_unhooked(store, '_read_meta_revision', _ORIG_STORE_READ_META_REVISION))
                and method_unhooked(self, '_calculate', _ORIG_BASELINE_CALCULATE)
                and method_unhooked(self, '_read_window', _ORIG_BASELINE_READ_WINDOW)
                and method_unhooked(self, '_read_only_state', _ORIG_BASELINE_READ_ONLY_STATE)
                and (method_unhooked(self, 'status_v2', _ORIG_BASELINE_STATUS_V2)
                     and method_unhooked(self, '_calculate_and_save_v2', _ORIG_BASELINE_CALC_AND_SAVE_V2)
                     if is_v2 else method_unhooked(self, 'status', _ORIG_BASELINE_STATUS))
                and method_unhooked(self, '_state', _ORIGINAL_STATE)
                and method_unhooked(self, '_is_window_truncated', _ORIGINAL_WINDOW_TRUNCATED)):
            self._count_diag('reuse_miss')
            return None

        state = None
        s3c_fast = stage3c_perf_fast_path_enabled()
        with store.lock:
            if not store.db.in_transaction:
                reused_hint_row = False
                if (s3c_fast and hint.state_row_data is not None and hint.hint_ver_token is not None
                        and hasattr(store, 'baseline_hint_version_locked')):
                    cur_ver = store.baseline_hint_version_locked(key, expected=hint.hint_ver_token)
                    if cur_ver is not None and cur_ver == hint.hint_ver_token:
                        reused_hint_row = True
                        if hint.cooldowns_map is not None and hint.cooldowns_map.get(key, 0) > now:
                            raise ValueError('pair_cooldown')
                        pruned = hint.pruned_val
                        truncated = type(pruned) in (int, float) and math.isfinite(pruned) and since < pruned
                        state = self._read_only_state(
                            key, hint.stats, hint.state_row_data, now, hint.revision, truncated=truncated,
                            check_recovery=not is_v2, _stamps_bytes=hint.stamps_bytes)
                        if state is not None:
                            self._last_short_verified = (key, hint.revision, cur_ver, pruned)
                if not reused_hint_row:
                    row = store.db.execute(BASELINE_HINT_SQL, (key,)).fetchone()
                    if row is not None:
                        cd_key = (store, store.db, row[13], row[14] is not None)
                        known_cd_key, cooldowns = self._hint_pair_cooldowns
                        if cd_key != known_cd_key:
                            cooldowns = json.loads(row[14]) if row[14] is not None else {}
                            self._hint_pair_cooldowns = cd_key, cooldowns
                        if cooldowns.get(key, 0) > now:
                            raise ValueError('pair_cooldown')
                        cur_rev = row[10:13]
                        if _baseline_revision_clean(cur_rev, hint):
                            pruned = json.loads(row[15]) if row[15] is not None else None
                            truncated = type(pruned) in (int, float) and math.isfinite(pruned) and since < pruned
                            state = self._read_only_state(
                                key, hint.stats, state_row(row[:10]), now, hint.revision, truncated=truncated,
                                check_recovery=not is_v2, _stamps_bytes=hint.stamps_bytes)
                            if (state is not None and s3c_fast and store._review_cache_valid_locked()
                                    and hasattr(store, 'baseline_hint_version_locked')):
                                ver_after = store.baseline_hint_version_locked(key)
                                if ver_after is not None:
                                    self._last_short_verified = (key, cur_rev, ver_after, pruned)
        if state is None:
            self._count_diag('reuse_miss')
            return None
        self._count_diag('reuse_hit')
        if not state['ready']:
            raise ValueError('baseline_warming')
        if state['blocked']:
            raise ValueError('structural_spread')
        return dict(state, **hint.reversed_stats) if hint.reversed_stats else state

    def _evaluate_read_only(self, key, now, *, reverse=False):
        # Unlike persist_unchanged=False, never fall through to a writer on transitions.
        for _ in range(3):
            stats, revision, reversed_stats = self._calculate(key, now, reverse, evict=True)
            with self.store.lock:
                if revision is not None and self.store.baseline_revision(key) != revision:
                    continue
                state = self._state(key, stats, self.store.baseline_state(key), now,
                                    truncated=self._is_window_truncated(now - WINDOW_SECONDS))
            return dict(state, **reversed_stats) if reversed_stats else state
        raise ValueError('baseline_changed')

    def require(self, base, buy, sell, *, persist_unchanged=True, _hint=None, read_only=False):
        now = self.clock()
        key = pair_key(base, buy, sell)
        if (_hint is not None and not persist_unchanged
                and os.environ.get('CROSSEX_OPTW_P4A_FAST_PATH', '1') != '0'):
            state = self._try_require_from_hint(key, False, buy > sell, now, _hint)
            if state is not None:
                return state
        meta = getattr(self.store, 'cached_meta', self.store.meta)
        if meta('pair_cooldowns', {}).get(key, 0) > now:
            raise ValueError('pair_cooldown')
        if read_only:
            state = self._evaluate_read_only(key, now, reverse=buy > sell)
        else:
            state = self.status(base, buy, sell, now, persist_unchanged=persist_unchanged, _check_recovery=True)
        if not state['ready']:
            raise ValueError('baseline_warming')
        if state['blocked']:
            raise ValueError('structural_spread')
        return state

    @staticmethod
    def _v2_samples(observations, now):
        bucket = int(now // SAMPLE_SECONDS)
        rows = []
        keys = set()
        for base, buy, sell, buy_raw, sell_raw, bq, sq, b_mid, s_mid, fx_med in observations:
            key = pair_key_v2(base, buy, sell, buy_raw, sell_raw, bq, sq)
            bps = compute_v2_observation_bps(b_mid, s_mid, bq, sq, fx_median=fx_med)
            rows.append((key, bucket, now, str(bps)))
            keys.add(key)
        return rows, keys

    def record_v2(self, observations, now=None, *, active=lambda: True):
        """Record directed observations using FX captured at sample time."""
        now = self.clock() if now is None else now
        rows, keys = self._v2_samples(observations, now)
        if not rows:
            with self._record_lock:
                self._cache.prune_expired_v2(now - WINDOW_SECONDS)
            return 0
        sorted_keys = sorted(keys)
        versioned = hasattr(self.store, 'baseline_window')
        with self._record_lock, self.inflight_round(now):
            self._cache.prune_expired_v2(now - WINDOW_SECONDS)
            if versioned:
                if not self.store.add_baseline_samples(rows, now, active=active):
                    return 0
            else:
                with self.store.lock:
                    if not active():
                        return 0
                    self.store.add_baseline_samples(rows, now)
            with self.store.baseline_reader() if versioned else nullcontext(None) as reader:
                self._record_v2_states(sorted_keys, now, active, reader, keys_validated=True)
            self._checkpoint_wal(active)
            _trim_heap()
        return len(rows)

    def _record_v2_states(self, keys, now, active, reader, *, keys_validated=False):
        self._record_key_states(keys, now, active, reader, v2=True, keys_validated=keys_validated)

    def _pipeline_keys(self, bases, v2_keys, now, sample_now, reader, active):
        shards = _baseline_cold_shards()
        slot = self._round_seq % shards
        self._round_seq += 1
        groups = (self._v1_round_keys(bases), sorted(v2_keys))
        hot, cold = ([], []), ([], [])
        for index, keys in enumerate(groups):
            for key in keys:
                (hot if self._cache.is_hot(key) else cold)[index].append(key)
        minimum = int(os.environ.get('CROSSEX_OPTW_BASELINE_COLD_MIN_KEYS', '512'))
        rotate = sum(map(len, cold)) > minimum
        due_added = 0
        ready_cap = _baseline_due_ready_cap()
        prio_fn = (reader or self.store).priority_baseline_keys
        supports_ready_cap = 'ready_due_limit' in inspect.signature(prio_fn).parameters
        # 将每轮例行 ready=1 过期重算配额按 V1/V2 候选比例拆分，防止某一类独自吃光另一类配额引发单边积压。
        v1_cold_n, v2_cold_n = len(cold[0]), len(cold[1])
        if ready_cap is not None:
            if v1_cold_n and v2_cold_n:
                v2_share = max(16, min(ready_cap - 16, round(ready_cap * v2_cold_n / (v1_cold_n + v2_cold_n))))
                group_caps = (ready_cap - v2_share, v2_share)
            else:
                group_caps = (ready_cap, ready_cap)
        else:
            group_caps = (None, None)
        for selected, candidates, stamp, g_cap in zip(hot, cold, (now, sample_now), group_caps):
            if not rotate:
                selected.extend(candidates)
                continue
            deferred = []
            for key in candidates:
                (selected if crc32(key.encode('ascii')) % shards == slot else deferred).append(key)
            # New and due rows can run early without turning a cold start into a full scan.
            extra = min(16, max(1, len(candidates) // shards))
            if supports_ready_cap and g_cap is not None:
                priority = prio_fn(deferred, stamp, RECHECK_SECONDS, active, limit=extra, ready_due_limit=g_cap)
            else:
                priority = prio_fn(deferred, stamp, RECHECK_SECONDS, active, limit=extra)
            due_added += len(priority)
            selected.extend(priority)
        with self._diag_lock:
            self._round_metrics['cold_shards'] = shards
            self._round_metrics['last_selected_keys'] = len(hot[0]) + len(hot[1])
            self._round_metrics['last_priority_keys'] = due_added
            self._round_metrics['max_priority_keys'] = max(
                int(self._round_metrics.get('max_priority_keys', 0)), due_added
            )
        return hot

    def record_pipeline(self, mids, bases, now, observations, sample_now, hot_keys, *,
                        active, quotes_valid, on_v2_error, on_published=None):
        """Serialize sampling rounds while leaving admission free to read committed buckets."""
        with self._record_lock:
            release_inflight = self.acquire_inflight_round(now)
            published = [False]
            try:
                self._pipeline_round(mids, bases, now, observations, sample_now, hot_keys,
                                     active, quotes_valid, on_v2_error,
                                     release_inflight=release_inflight, on_published=on_published,
                                     published_flag=published)
            except BaseException:
                # 仅在 baseline_quotes 尚未提交时清盘口；成功提交后的尾部维护/通知异常严禁撤销已发布的有效盘口。
                if not published[0]:
                    self._clear_quotes(now, active)
                raise
            finally:
                release_inflight()

    def _pipeline_round(self, mids, bases, now, observations, sample_now, hot_keys,
                        active, quotes_valid, on_v2_error, *, release_inflight=None, on_published=None,
                        published_flag=None):
        round_mono_start = time.monotonic()
        v2_keys = set()
        v1_ok = False
        v2_ok = True
        inserted = 0

        def _counted(items):
            nonlocal inserted
            for row in items:
                inserted += 1
                yield row

        # 阶段 3D.1：恢复 sample_batch_sz=1024，消除 256 缩批导致的 4x 事务写盘与 quotes_publish_ms 翻倍。
        sample_batch_sz = 1024
        try:
            bases = self._retain_bases(bases)
            mids, rows = self._v1_samples(mids, bases, now)
            valid = bool(mids) and quotes_valid()
            if not valid:
                self._clear_quotes(now, active)
            v1_ok = bool(self.store.add_baseline_samples(_counted(rows), now, active, prune=False, batch_size=sample_batch_sz))
            if not v1_ok:
                return
        finally:
            # Even a failed V1 insert must not discard a captured V2 observation.
            if observations and active():
                try:
                    v2_rows, keys = self._v2_samples(observations, sample_now)
                    v2_ok = self.store.add_baseline_samples(_counted(v2_rows), sample_now, active, prune=False, batch_size=sample_batch_sz)
                    if v2_ok:
                        v2_keys.update(keys)
                except Exception as error:
                    v2_ok = False
                    on_v2_error(error)

        # V1/V2 样本已落库，若抓包与样本写入仍在 20s 鲜活期内则立即发布 baseline_quotes，
        # 避免冷启或高 IO 下后续 states_ms 跨过 20s 误将鲜活参考盘口整表清空；
        # 消费端 admission.outlier() 始终按真实 at=now 强校验 reference_age_seconds。
        if valid:
            with active_transaction(self.store, active) as accepted:
                if not accepted:
                    return
                valid = quotes_valid()
                self.store.set_meta('baseline_quotes', dict(at=now, mids=mids if valid else {}))
        quotes_publish_ms = round((time.monotonic() - round_mono_start) * 1000.0, 1)

        v2_keys.update(key for key in hot_keys if key.startswith('v2|'))
        states_mono_start = time.monotonic()
        with self.store.baseline_reader() as reader:
            v1, v2 = self._pipeline_keys(bases, v2_keys, now, sample_now, reader, active)
            try:
                self._record_key_states(v2, sample_now, active, reader, v2=True, pipeline=True)
            except Exception as error:
                v2_ok = False
                on_v2_error(error)
            self._record_key_states(v1, now, active, reader, pipeline=True)
        states_ms = round((time.monotonic() - states_mono_start) * 1000.0, 1)
        if not active():
            return
        if published_flag is not None:
            published_flag[0] = True
        publish_ms = round((time.monotonic() - round_mono_start) * 1000.0, 1)
        with self._diag_lock:
            self._round_metrics['rounds'] = int(self._round_metrics.get('rounds', 0)) + 1
            if mids and not valid:
                self._round_metrics['quotes_wiped'] = int(self._round_metrics.get('quotes_wiped', 0)) + 1
            self._round_metrics['last_quotes_publish_ms'] = quotes_publish_ms
            self._round_metrics['last_states_ms'] = states_ms
            self._round_metrics['last_publish_ms'] = publish_ms
            self._round_metrics['max_publish_ms'] = max(
                float(self._round_metrics.get('max_publish_ms', 0.0)), publish_ms
            )
        # 本轮样本与状态已发布完成：在进入尾部裁剪/WAL 维护前即刻释放 inflight_round 并投递非阻塞唤醒信号，
        # 彻底避免维护阶段阻塞 slide_cached_for_floors（15s TTL）与 WS 缓存写入；隔离通知异常不影响后续维护。
        if callable(release_inflight):
            release_inflight()
        if callable(on_published):
            try:
                on_published()
            except Exception:
                self._count_diag('on_published_error')
        if len(self._zero_verified) > 16384:
            keep = set(v1) | set(v2) | set(hot_keys)
            self._zero_verified.intersection_update(keep)
        if (v1_ok or v2_ok) and active():
            prune_cap = max(20000, inserted + 4096)
            self.store.prune_expired_baseline_samples(now, active=active, max_rows=prune_cap, batch_size=512)
            if v1_ok:
                self.store.prune_baseline_states(bases, active, include_v2=False)
            self._cache.prune_expired_v2(now - WINDOW_SECONDS)
            if _cache_compress_enabled() and hasattr(self._cache, 'prune_stale_cold'):
                self._cache.prune_stale_cold(now - WINDOW_SECONDS)
            with active_transaction(self.store, active) as accepted:
                if accepted:
                    rows = [
                        r[0] for r in self.store.db.execute(
                            "SELECT key FROM baseline_state WHERE key >= 'v2|' AND key < 'v2}' AND key > ? "
                            "AND count=0 AND ready=0 AND blocked=0 AND at<? ORDER BY key LIMIT 256",
                            (self._v2_prune_after, now - WINDOW_SECONDS),
                        )
                    ]
                    self._v2_prune_after = rows[-1] if len(rows) == 256 else ''
                    stale_v2 = [k for k in rows if k not in hot_keys and k not in v2_keys]
                    if stale_v2:
                        if (stage3c_perf_fast_path_enabled()
                                and hasattr(self.store, 'delete_stale_v2_baseline_states')):
                            self.store.delete_stale_v2_baseline_states(stale_v2)
                        else:
                            self.store.db.executemany(
                                'DELETE FROM baseline_state WHERE key=?', [(k,) for k in stale_v2]
                            )
        if (v1_ok or v2_ok) and active():
            self._checkpoint_wal(active)
            _trim_heap()

    def _calculate_and_save_v2(self, key, now, *, active=lambda: True, persist_unchanged=True,
                               preserve_newer=False, allow_cache_write=False):
        for _ in range(3):
            result = self._calculate(
                key, now, reverse=False, active=active, evict=True,
                allow_cache_write=allow_cache_write)
            if result is None:
                return None
            stats, revision, _ = result
            publish = not self._unverified_window(self.store, revision)
            if not persist_unchanged and revision is not None:
                with self.store.lock:
                    if not active():
                        return None
                    if self.store.baseline_revision(key) != revision:
                        continue
                    previous = self.store.baseline_state(key)
                    state = self._read_only_state(key, stats, previous, now, revision)
                    if state is not None:
                        return state
            with active_transaction(self.store, active, revision is not None) as accepted:
                if not accepted:
                    return None
                if revision is not None and self.store.baseline_revision(key) != revision:
                    continue
                previous = self.store.baseline_state(key)
                if preserve_newer and previous.get('at', now) > now and self.clock() >= previous['at']:
                    return previous
                state = self._state(key, stats, previous, now,
                                    truncated=self._is_window_truncated(now - WINDOW_SECONDS))
                if publish and (persist_unchanged or state != previous or revision is not None):
                    self.store.save_baseline_state(state)
            return state
        raise ValueError('baseline_changed')

    def status_v2(self, base, buy, sell, buy_raw, sell_raw, buy_quote, sell_quote,
                  now=None, *, active=lambda: True, persist_unchanged=True):
        now = self.clock() if now is None else now
        key = pair_key_v2(base, buy, sell, buy_raw, sell_raw, buy_quote, sell_quote)
        return self._calculate_and_save_v2(key, now, active=active, persist_unchanged=persist_unchanged)

    def require_v2(self, base, buy, sell, buy_raw, sell_raw, buy_quote, sell_quote, *, persist_unchanged=True,
                   _hint=None, read_only=False):
        now = self.clock()
        key = pair_key_v2(base, buy, sell, buy_raw, sell_raw, buy_quote, sell_quote)
        if (_hint is not None and not persist_unchanged
                and os.environ.get('CROSSEX_OPTW_P4A_FAST_PATH', '1') != '0'):
            state = self._try_require_from_hint(key, True, False, now, _hint)
            if state is not None:
                return state
        meta = getattr(self.store, 'cached_meta', self.store.meta)
        if meta('pair_cooldowns', {}).get(key, 0) > now:
            raise ValueError('pair_cooldown')
        if read_only:
            state = self._evaluate_read_only(key, now)
        else:
            state = self.status_v2(base, buy, sell, buy_raw, sell_raw, buy_quote, sell_quote,
                                   now, persist_unchanged=persist_unchanged)
        if not state['ready']:
            raise ValueError('baseline_warming')
        if state['blocked']:
            raise ValueError('structural_spread')
        return state


_ORIGINAL_STATE = Baseline._state
_ORIGINAL_WINDOW_TRUNCATED = Baseline._is_window_truncated
_ORIG_BASELINE_REQUIRE = Baseline.require
_ORIG_BASELINE_REQUIRE_V2 = Baseline.require_v2
_ORIGINAL_PREPARE_ROUND_ROWS = Baseline._prepare_round_rows

_ORIG_BASELINE_STATUS = Baseline.status
_ORIG_BASELINE_STATUS_V2 = Baseline.status_v2
_ORIG_BASELINE_CALCULATE = Baseline._calculate
_ORIG_BASELINE_READ_WINDOW = Baseline._read_window
_ORIG_BASELINE_CALC_AND_SAVE_V2 = Baseline._calculate_and_save_v2
_ORIG_BASELINE_READ_ONLY_STATE = Baseline._read_only_state
_ORIG_BASELINE_SHORT_WINDOW_ASSESSMENT = Baseline.short_window_assessment
