"""WS 热依赖。公有请求单线程逐次准入，私有只读和温连接维护独立运行。"""
from collections import defaultdict, deque
import math
import os
import statistics
import threading
import time

from tools.fill_sim.core import dec
from tools.fill_sim.funding import parse_funding
from ._parse import (
    bitget_batch_oi_mode,
    prewarm_binance_gap_seconds,
    prewarm_per_venue_concurrency_enabled,
    record_fast_path,
    stage3c_perf_fast_path_enabled,
)
from .hl_public import (hl_current_funding_snapshot, hl_funding_history_payload,
                        hl_meta_and_ctxs_payload, hl_open_interest_record,
                        parse_hl_funding_history, parse_hl_meta_and_ctxs)
from .lighter_public import (LIGHTER_FUNDING_RATES_URL, LIGHTER_ORDER_BOOK_DETAILS_URL,
                             parse_lighter_current_funding,
                             parse_lighter_funding_history, parse_lighter_order_book_details)
from .market import (LIVE_FUNDING_TTL, OI_DATA_ERRORS, _parse_instrument_oi, funding_window,
                     history_url, lighter_funding_history_url, settled_history,
                     strict_no_dup_json_context)
from .open_interest import (
    BATCH_OI_URLS,
    BITGET_BATCH_OI_URL,
    is_oi_routed,
    oi_urls,
    parse_bitget_batch_oi_payload,
    split_public_batch,
)


FUNDING_URLS = {
    'binance': 'https://fapi.binance.com/fapi/v1/premiumIndex',
    'aster': 'https://fapi.asterdex.com/fapi/v3/premiumIndex',
    'bybit': BATCH_OI_URLS['bybit'],
    'gate': 'https://api.gateio.ws/api/v4/futures/usdt/contracts',
    'okx': 'https://www.okx.com/api/v5/public/funding-rate?instId=ANY',
    'bitget': 'https://api.bitget.com/api/v2/mix/market/current-fund-rate?productType=USDT-FUTURES',
}
INFO_URLS = {
    'binance': 'https://fapi.binance.com/fapi/v1/fundingInfo',
    'aster': 'https://fapi.asterdex.com/fapi/v3/fundingInfo',
}


def _oi_timestamp(parsed, at):
    stamp = min(float(at), float(parsed['at']))
    mark_at = (parsed.get('evidence') or {}).get('mark_at')
    if mark_at is not None:
        stamp = min(stamp, float(mark_at))
    return stamp


_OI_TTL_SECONDS = 300.0


def _funding_snap_semantic(snap):
    """提取资金费当前快照的语义值元组（忽略 captured_at 抖动）；异常返回唯一对象强制视为变更。"""
    if snap is None:
        return None
    try:
        rate = dec(snap['rate'])
        nxt = dec(snap['next'])
        raw_iv = snap.get('interval')
        iv = dec(raw_iv) if raw_iv is not None and not isinstance(raw_iv, bool) else raw_iv
        if not rate.is_finite() or not nxt.is_finite():
            return object()
        if isinstance(iv, type(rate)) and not iv.is_finite():
            return object()
        return (rate, nxt, iv, snap.get('market_id'))
    except Exception:
        return object()


def _funding_snap_valid_until(snap):
    if snap is None:
        return None
    try:
        cap = float(snap['captured_at'])
        nxt = float(snap['next'])
        if not (math.isfinite(cap) and math.isfinite(nxt)):
            return None
        return min(cap + LIVE_FUNDING_TTL, nxt - 5.0)
    except Exception:
        return None


def _safe_oi_dec(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        d = dec(val)
    except Exception:
        return None
    return d if d.is_finite() else None


def _oi_semantic(raw, inst=None):
    """提取 OI 缓存条目的语义数值与可解析性元组（覆盖实际 OI 数值、mark_price、market_id）；解析异常返回唯一哨兵 object() 强制递增。"""
    if not raw:
        return None
    if inst is None or not isinstance(raw, (list, tuple)):
        return object()
    try:
        ex = inst.market.exchange
        raw_sym = inst.market.raw_symbol
        if ex == 'hyperliquid':
            if len(raw) == 1 and isinstance(raw[0], dict):
                rec = raw[0]
                usd = _safe_oi_dec(rec.get('usd'))
                if (rec.get('unit_verified') is True and rec.get('market_key') == inst.market.key
                        and rec.get('quote') == 'USDC' and usd is not None and usd >= 0):
                    return ('hl', rec['market_key'], usd)
            return object()
        if ex == 'lighter':
            if len(raw) == 1 and isinstance(raw[0], dict):
                rec = raw[0]
                mid = rec.get('market_id')
                usd = _safe_oi_dec(rec.get('oi_usd'))
                if (rec.get('quote') == 'USDC' and type(mid) is int and mid >= 0
                        and rec.get('market_key') == inst.market.key and rec.get('symbol') == raw_sym
                        and usd is not None and usd > 0):
                    return ('lt', mid, usd)
            return object()
        if ex == 'binance':
            if len(raw) == 2 and isinstance(raw[0], dict) and isinstance(raw[1], dict):
                live, mark = raw
                qty = _safe_oi_dec(live.get('openInterest'))
                mp = _safe_oi_dec(mark.get('markPrice'))
                if (live.get('symbol') == raw_sym and mark.get('symbol') == raw_sym
                        and qty is not None and mp is not None and qty > 0 and mp > 0):
                    return ('bn', raw_sym, qty, mp)
            return object()
        if ex == 'bitget':
            if len(raw) == 1:
                item = raw[0]
                is_tup = isinstance(item, tuple) and len(item) == 2
                data = item[0] if is_tup else item
                if isinstance(data, dict) and str(data.get('code')) == '00000':
                    if not is_tup and isinstance(data.get('data'), dict):
                        rows = [r for r in (data['data'].get('openInterestList') or ())
                                if isinstance(r, dict) and r.get('symbol') == raw_sym]
                        if len(rows) == 1:
                            size = _safe_oi_dec(rows[0].get('size'))
                            if size is not None and size >= 0:
                                return ('bg', raw_sym, size, False)
                    elif is_tup and isinstance(data.get('data'), list) and len(data['data']) == 1:
                        row = data['data'][0]
                        if isinstance(row, dict) and row.get('symbol') == raw_sym and type(row.get('holdingAmount')) is str:
                            size = _safe_oi_dec(row.get('holdingAmount'))
                            if size is not None and size >= 0:
                                return ('bg', raw_sym, size, True)
            return object()
        if ex == 'bybit':
            if len(raw) == 1:
                item = raw[0]
                is_tup = isinstance(item, tuple) and len(item) == 2
                data = item[0] if is_tup else item
                if (isinstance(data, dict) and str(data.get('retCode')) == '0'
                        and isinstance(data.get('result'), dict)
                        and data['result'].get('category') == 'linear'):
                    res_list = data['result'].get('list')
                    if isinstance(res_list, list):
                        if is_tup:
                            rows = [r for r in res_list if isinstance(r, dict) and r.get('symbol') == raw_sym and 'timestamp' not in r]
                            if len(rows) == 1:
                                qty = _safe_oi_dec(rows[0].get('openInterest'))
                                if qty is not None and qty >= 0:
                                    return ('bb', raw_sym, qty, True)
                        elif data['result'].get('symbol') == raw_sym and len(res_list) == 1 and isinstance(res_list[0], dict) and 'timestamp' in res_list[0]:
                            qty = _safe_oi_dec(res_list[0].get('openInterest'))
                            if qty is not None and qty >= 0:
                                return ('bb', raw_sym, qty, False)
            return object()
        if ex == 'okx':
            if len(raw) == 1 and isinstance(raw[0], dict):
                data = raw[0]
                if str(data.get('code')) == '0' and isinstance(data.get('data'), list):
                    rows = [r for r in data['data'] if isinstance(r, dict) and r.get('instId') == raw_sym]
                    if len(rows) == 1:
                        usd = _safe_oi_dec(rows[0].get('oiUsd'))
                        if usd is not None and usd >= 0:
                            return ('okx', raw_sym, usd)
            return object()
        if ex == 'gate':
            if len(raw) == 1 and isinstance(raw[0], tuple) and len(raw[0]) == 2:
                tickers = raw[0][0]
                if (isinstance(tickers, list) and len(tickers) == 1 and isinstance(tickers[0], dict)
                        and tickers[0].get('contract') == raw_sym):
                    row = tickers[0]
                    ts = _safe_oi_dec(row.get('total_size'))
                    qm = _safe_oi_dec(row.get('quanto_multiplier'))
                    mp = _safe_oi_dec(row.get('mark_price'))
                    if ts is not None and qm is not None and mp is not None and ts >= 0 and qm > 0 and mp > 0:
                        return ('gate', raw_sym, ts, qm, mp)
            return object()
    except Exception:
        return object()
    return object()


# 跨交易所全局预热间隔：默认保持 0.80s 兼容既有契约；支持经环境变量在 [0.15, 2.0] 内分级灰度（单所 4/3s 限速不变）。
DEFAULT_GLOBAL_GAP_SECONDS = 0.80


def _prewarm_global_gap_seconds() -> float:
    raw = os.environ.get('CROSSEX_PREWARM_GLOBAL_GAP_SECONDS')
    if raw is None or not raw.strip():
        return DEFAULT_GLOBAL_GAP_SECONDS
    try:
        val = float(raw.strip())
    except (TypeError, ValueError):
        return DEFAULT_GLOBAL_GAP_SECONDS
    if not math.isfinite(val) or not 0.15 <= val <= 2.0:
        return DEFAULT_GLOBAL_GAP_SECONDS
    return val


_BINANCE_RL_FALLBACK_LOCK = threading.Lock()
_BINANCE_RL_FALLBACK_UNTIL = 0.0
_BINANCE_RL_FALLBACK_DURATION_S = 1800.0


def notify_binance_rate_limit(now=None, retry_after_s=0.0):
    """S9B 进程级 binance 429/418 退避：任一端观测到后本进程内强制退回 4/3s 持续 30 分钟。"""
    global _BINANCE_RL_FALLBACK_UNTIL
    cur = time.monotonic() if now is None else float(now)
    with _BINANCE_RL_FALLBACK_LOCK:
        target = cur + _BINANCE_RL_FALLBACK_DURATION_S
        if target > _BINANCE_RL_FALLBACK_UNTIL:
            _BINANCE_RL_FALLBACK_UNTIL = target
    record_fast_path('s9b_binance_gap', 'rl_fallback_triggered')
    return target


def reset_binance_rate_limit_fallback():
    """仅用于测试：重置进程级 S9B 退避时间戳。"""
    global _BINANCE_RL_FALLBACK_UNTIL
    with _BINANCE_RL_FALLBACK_LOCK:
        _BINANCE_RL_FALLBACK_UNTIL = 0.0


_BITGET_BATCH_LOCK = threading.Lock()
_BITGET_BATCH_LOCKED_OFF = False


def effective_bitget_batch_oi_mode():
    """返回 S10 生效模式：若进程内触发单位错配熔断，强制锁回 '0'。"""
    with _BITGET_BATCH_LOCK:
        if _BITGET_BATCH_LOCKED_OFF:
            return '0'
    return bitget_batch_oi_mode()


def lock_bitget_batch_oi_off():
    """疑似单位错配时，本进程内永久锁回 '0'（重启前不再启用批量 OI）。"""
    global _BITGET_BATCH_LOCKED_OFF
    with _BITGET_BATCH_LOCK:
        _BITGET_BATCH_LOCKED_OFF = True
    record_fast_path('s10_bitget_batch_oi', 'unit_mismatch_locked_off')


def reset_bitget_batch_oi_state():
    """仅用于测试：重置进程级 S10 单位错配锁回标志。"""
    global _BITGET_BATCH_LOCKED_OFF
    with _BITGET_BATCH_LOCK:
        _BITGET_BATCH_LOCKED_OFF = False


def _extract_bitget_single_oi_size(raw_entry, raw_sym):
    """从单合约 Bitget OI 缓存条目中提取 size Decimal，非单合约格式返回 None。"""
    if not isinstance(raw_entry, (list, tuple)) or len(raw_entry) != 1:
        return None
    data = raw_entry[0]
    if not isinstance(data, dict) or str(data.get('code')) != '00000':
        return None
    inner = data.get('data')
    if not isinstance(inner, dict):
        return None
    rows = [r for r in (inner.get('openInterestList') or ())
            if isinstance(r, dict) and r.get('symbol') == raw_sym]
    if len(rows) != 1:
        return None
    return _safe_oi_dec(rows[0].get('size'))


def _is_rate_limit_exception(exc):
    seen = set()
    cur = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        code = getattr(cur, 'code', None)
        if code in (429, 418):
            return True
        status = getattr(cur, 'status', None)
        if status in (429, 418):
            return True
        msg = str(cur).lower()
        if '429' in msg or '418' in msg or 'rate_limit' in msg or 'too many requests' in msg:
            return True
        cur = getattr(cur, '__cause__', None) or getattr(cur, '__context__', None)
    return False


class PublicBudget:
    def __init__(self, *, global_gap=None, max_concurrency=2):
        self.lock = threading.Lock()
        self.in_flight = False
        self.venue_in_flight = set()
        self.max_concurrency = max(1, int(max_concurrency))
        self.global_due = 0
        self.venue_due = {}
        self._binance_rl_fallback_until = 0.0
        if global_gap is not None and not isinstance(global_gap, bool) and isinstance(global_gap, (int, float)) and math.isfinite(global_gap) and 0.15 <= float(global_gap) <= 2.0:
            self.global_gap = float(global_gap)
        else:
            self.global_gap = _prewarm_global_gap_seconds()

    def _venue_gap_locked(self, ex, now):
        if ex != 'binance':
            return 4 / 3
        cfg_gap = prewarm_binance_gap_seconds()
        if cfg_gap is None:
            return 4 / 3
        with _BINANCE_RL_FALLBACK_LOCK:
            proc_until = _BINANCE_RL_FALLBACK_UNTIL
        if now < max(self._binance_rl_fallback_until, proc_until):
            record_fast_path('s9b_binance_gap', 'fallback.rl_30m')
            return 4 / 3
        record_fast_path('s9b_binance_gap', 'hit')
        return cfg_gap

    def on_venue_rate_limit(self, ex, retry_after_s=0.0, *, now=None, until_mono=None):
        """S9B 三端 429/418 联锁：立即推高 venue_due，若为 binance 同步将本进程退回 4/3s 30 分钟。"""
        if not isinstance(ex, str) or not ex:
            return False
        cur = time.monotonic() if now is None else float(now)
        eff = 0.0
        if retry_after_s is not None and not isinstance(retry_after_s, bool):
            try:
                r = float(retry_after_s)
                if math.isfinite(r) and r > 0:
                    eff = max(eff, min(60.0, r))
            except (TypeError, ValueError):
                pass
        if until_mono is not None and not isinstance(until_mono, bool):
            try:
                u = float(until_mono)
                if math.isfinite(u) and u > cur:
                    eff = max(eff, min(60.0, u - cur))
            except (TypeError, ValueError):
                pass
        with self.lock:
            self.venue_due[ex] = max(self.venue_due.get(ex, 0), cur + max(4 / 3, eff))
            if ex == 'binance':
                self._binance_rl_fallback_until = max(
                    self._binance_rl_fallback_until, cur + _BINANCE_RL_FALLBACK_DURATION_S
                )
        if ex == 'binance':
            notify_binance_rate_limit(now=cur, retry_after_s=eff)
        return True

    def due(self, ex):
        with self.lock:
            return max(self.global_due, self.venue_due.get(ex, 0))

    def try_start(self, ex, now):
        with self.lock:
            if prewarm_per_venue_concurrency_enabled():
                if (ex in self.venue_in_flight
                        or len(self.venue_in_flight) >= self.max_concurrency
                        or now < max(self.global_due, self.venue_due.get(ex, 0))):
                    return False
                self.venue_in_flight.add(ex)
                self.in_flight = True
                # S8: global_gap 作为启动间隔 [0.15, 2.0]，在 try_start 时推进
                self.global_due = now + self.global_gap
                record_fast_path('s8_prewarm_conc', 'start')
                return True
            if self.in_flight or now < max(self.global_due, self.venue_due.get(ex, 0)):
                return False
            self.in_flight = True
            return True

    def finish(self, ex, now, backoff=0):
        with self.lock:
            base_gap = self._venue_gap_locked(ex, now)
            if prewarm_per_venue_concurrency_enabled() or self.venue_in_flight:
                self.venue_in_flight.discard(ex)
                self.venue_due[ex] = max(self.venue_due.get(ex, 0), now + max(base_gap, backoff))
                self.in_flight = bool(self.venue_in_flight)
                return
            self.global_due = now + self.global_gap
            self.venue_due[ex] = max(self.venue_due.get(ex, 0), now + max(base_gap, backoff))
            self.in_flight = False


class _TrackedVersionDict(defaultdict):
    """兼容 defaultdict(int) 的版本表，写操作自动刷新宿主原子只读快照（批更新内可延迟合并刷新）。"""
    __slots__ = ('_owner',)

    def __init__(self, owner):
        super().__init__(int)
        self._owner = owner

    def _notify(self):
        owner = self._owner
        if owner._snap_defer == 0:
            owner._publish_preflight_ver_snap_locked()

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self._notify()

    def __delitem__(self, key):
        super().__delitem__(key)
        self._notify()

    def pop(self, key, *args):
        existed = key in self
        res = super().pop(key, *args)
        if existed:
            self._notify()
        return res

    def clear(self):
        if self:
            super().clear()
            self._notify()

    def update(self, *args, **kwargs):
        super().update(*args, **kwargs)
        self._notify()


class Prewarmer:
    def __init__(self, market, accounts, instruments, *, budget=None):
        self.market, self.accounts = market, accounts
        self.instruments = tuple(instruments)
        self.groups = defaultdict(dict)
        for inst in self.instruments:
            self.groups[inst.market.exchange][inst.market.raw_symbol] = inst
        self.budget = budget or PublicBudget()
        self.lock = threading.Lock()
        self.current, self.history, self.oi, self.oi_at, self.marks = {}, {}, {}, {}, {}
        self._funding_valid_until = {}
        self._oi_valid_until = {}
        self._snap_defer = 1
        self.funding_versions = _TrackedVersionDict(self)
        self.oi_versions = _TrackedVersionDict(self)
        self._version_epoch = 0
        self._update_callback = None
        self._residency_seq = defaultdict(int)
        self._active_gen = {}
        self._active_insts = {}
        for inst in self.instruments:
            k = inst.market.key
            self._residency_seq[k] = 1
            self._active_gen[k] = 1
            self._active_insts[k] = inst
        self._snap_defer = 0
        self._preflight_ver_snap = (0, {}, {}, dict(self._active_gen))
        self.hot = {}
        self.due, self.errors = {}, {}
        self._active_jobs = set()
        self._bitget_batch_blacklist = set()
        self._bitget_sentinel_due = set()
        self._bitget_batch_cache = {}
        self._bitget_batch_rounds = 0
        self._bitget_sentinel_cursor = 0
        self._bitget_shadow_started_at = None
        self._bitget_shadow_samples = 0
        self._bitget_shadow_within_3pct = 0
        self._bitget_shadow_ratios = deque(maxlen=2048)
        self._private_gen = 0
        self._fee_diag = dict(total=0, taker_covered=0, maker_covered=0,
                              taker_missing=0, maker_missing=0, maker_retry_streak=0)
        self.stop_event = threading.Event()
        self.threads = []

    def _publish_preflight_ver_snap_locked(self):
        """在持有 self.lock 时原子替换 4 元组只读版本快照，供 exec-md-ipc 零锁/零撕裂读取。"""
        self._preflight_ver_snap = (
            self._version_epoch,
            dict(self.funding_versions),
            dict(self.oi_versions),
            dict(self._active_gen),
        )

    def set_update_callback(self, cb):
        with self.lock:
            self._update_callback = cb

    def preflight_versions(self, keys):
        with self.lock:
            floor = self._version_epoch
            return tuple((self.funding_versions.get(k, floor), self.oi_versions.get(k, floor),
                          self._active_gen.get(k, 0)) for k in keys)

    def _notify_updated(self, keys):
        with self.lock:
            callback = self._update_callback
        if keys and callback is not None:
            try:
                callback(keys)
            except Exception:
                pass  # An advisory wake must never interrupt the public worker.

    def _replace_current_locked(self, key, current, *, at=None):
        if not stage3c_perf_fast_path_enabled():
            self.funding_versions[key] += 1
            if key in current:
                self.current[key] = current[key]
                self._funding_valid_until[key] = _funding_snap_valid_until(current[key])
                return True
            self.current.pop(key, None)
            self._funding_valid_until.pop(key, None)
            return False
        prev = self.current.get(key)
        nxt = current.get(key)
        if prev is None and nxt is None:
            self._funding_valid_until.pop(key, None)
            return False
        if nxt is None:
            self.current.pop(key, None)
            self._funding_valid_until.pop(key, None)
            self.funding_versions[key] += 1
            return True
        nxt_until = _funding_snap_valid_until(nxt)
        if prev is None:
            self.current[key] = nxt
            self._funding_valid_until[key] = nxt_until
            self.funding_versions[key] += 1
            return True
        prev_until = self._funding_valid_until.get(key)
        if prev_until is None:
            prev_until = _funding_snap_valid_until(prev)
        try:
            now_at = float(nxt['captured_at']) if at is None else float(at)
            prev_cap = float(prev['captured_at'])
            stale_transition = (prev_until is None or not math.isfinite(now_at)
                                or now_at >= prev_until or now_at < prev_cap)
        except Exception:
            stale_transition = True
        sem_changed = _funding_snap_semantic(prev) != _funding_snap_semantic(nxt)
        self.current[key] = nxt
        self._funding_valid_until[key] = nxt_until
        if sem_changed or stale_transition:
            self.funding_versions[key] += 1
            return True
        return False

    def _replace_history_locked(self, key, new_hist, *, at, next_ts):
        if not stage3c_perf_fast_path_enabled():
            self.history[key] = new_hist
            self.funding_versions[key] += 1
            return True
        prev = self.history.get(key)
        self.history[key] = new_hist
        if prev is None:
            self.funding_versions[key] += 1
            return True
        try:
            prev_until = min(float(prev[1]), float(next_ts) - 5.0)
            prev_start = float(prev[0])
            now_at = float(at)
            stale_transition = (not math.isfinite(prev_until) or not math.isfinite(now_at)
                                or now_at >= prev_until or now_at < prev_start)
        except Exception:
            stale_transition = True
        prev_mid = prev[3] if len(prev) >= 4 else None
        new_mid = new_hist[3] if len(new_hist) >= 4 else None
        sem_changed = (prev_mid != new_mid or tuple(prev[2]) != tuple(new_hist[2]))
        if sem_changed or stale_transition:
            self.funding_versions[key] += 1
            return True
        return False

    def _replace_oi_locked(self, key, interests, stamps, *, at=None):
        if not stage3c_perf_fast_path_enabled():
            self.oi_versions[key] += 1
            if key in interests:
                self.oi[key] = interests[key]
                self.oi_at[key] = stamps[key]
                self._oi_valid_until[key] = float(stamps[key]) + _OI_TTL_SECONDS
                return True
            self.oi.pop(key, None)
            self.oi_at.pop(key, None)
            self._oi_valid_until.pop(key, None)
            return False
        prev_raw = self.oi.get(key)
        nxt_raw = interests.get(key)
        if prev_raw is None and nxt_raw is None:
            self._oi_valid_until.pop(key, None)
            return False
        if nxt_raw is None:
            self.oi.pop(key, None)
            self.oi_at.pop(key, None)
            self._oi_valid_until.pop(key, None)
            self.oi_versions[key] += 1
            return True
        nxt_stamp = stamps[key]
        nxt_until = float(nxt_stamp) + _OI_TTL_SECONDS
        if prev_raw is None:
            self.oi[key] = nxt_raw
            self.oi_at[key] = nxt_stamp
            self._oi_valid_until[key] = nxt_until
            self.oi_versions[key] += 1
            return True
        prev_stamp = self.oi_at.get(key)
        prev_until = self._oi_valid_until.get(key)
        if prev_until is None and prev_stamp is not None:
            prev_until = float(prev_stamp) + _OI_TTL_SECONDS
        try:
            now_at = float(nxt_stamp) if at is None else float(at)
            stale_transition = (prev_until is None or prev_stamp is None
                                or not math.isfinite(now_at)
                                or now_at >= prev_until or now_at < float(prev_stamp))
        except Exception:
            stale_transition = True
        inst = self._active_insts.get(key)
        sem_changed = _oi_semantic(prev_raw, inst) != _oi_semantic(nxt_raw, inst)
        self.oi[key] = nxt_raw
        self.oi_at[key] = nxt_stamp
        self._oi_valid_until[key] = nxt_until
        if sem_changed or stale_transition:
            self.oi_versions[key] += 1
            return True
        return False

    def reconcile(self, instruments):
        """差量更新预热集合：保留未变规格市场缓存与驻留代号，新进/重进/规格变更均递增代号并清理旧缓存。"""
        new_instruments = tuple(instruments)
        new_groups = defaultdict(dict)
        new_insts = {}
        for inst in new_instruments:
            new_groups[inst.market.exchange][inst.market.raw_symbol] = inst
            new_insts[inst.market.key] = inst
        allowed_keys = set(new_insts)
        with self.lock:
            self._snap_defer += 1
            try:
                old_active = self._active_gen
                old_insts = self._active_insts
                new_active = {}
                reset_keys = set()
                evicted = old_active.keys() - allowed_keys
                if evicted:
                    peak = self._version_epoch
                    for key in evicted:
                        peak = max(peak, self.funding_versions.pop(key, 0), self.oi_versions.pop(key, 0),
                                   self._residency_seq.pop(key, 0))
                    self._version_epoch = peak + 1
                for key, inst in new_insts.items():
                    if key in old_active and old_insts.get(key) == inst:
                        new_active[key] = old_active[key]
                    else:
                        self._residency_seq[key] = max(self._residency_seq.get(key, 0), self._version_epoch) + 1
                        new_active[key] = self._residency_seq[key]
                        reset_keys.add(key)
                self._active_gen = new_active
                self._active_insts = new_insts
                self.instruments = new_instruments
                self.groups = new_groups
                if reset_keys:
                    self._private_gen += 1
                for key in reset_keys:
                    self.funding_versions[key] = max(self.funding_versions.get(key, 0), self._version_epoch) + 1
                    self.oi_versions[key] = max(self.oi_versions.get(key, 0), self._version_epoch) + 1
                for cache in (self.current, self.history, self.oi, self.oi_at, self.hot,
                              self._funding_valid_until, self._oi_valid_until):
                    for key in list(cache):
                        if key not in allowed_keys or key in reset_keys:
                            del cache[key]
                reset_binance_raws = {
                    inst.market.raw_symbol for key, inst in new_insts.items()
                    if key in reset_keys and inst.market.exchange == 'binance'
                }
                for raw in list(self.marks):
                    if raw not in new_groups.get('binance', {}) or raw in reset_binance_raws:
                        del self.marks[raw]
                cur_bg = new_groups.get('bitget', {})
                for raw in list(self._bitget_batch_cache):
                    if raw not in cur_bg:
                        del self._bitget_batch_cache[raw]
                self._bitget_sentinel_due.intersection_update(cur_bg)
                for job in list(self.due):
                    ex, kind, sym = job
                    if ex not in new_groups:
                        del self.due[job]
                    elif sym:
                        cur_inst = new_groups[ex].get(sym)
                        if cur_inst is None or cur_inst.market.key in reset_keys:
                            del self.due[job]
            finally:
                self._snap_defer -= 1
                if self._snap_defer == 0:
                    self._publish_preflight_ver_snap_locked()

    def prioritize(self, instruments):
        with self.lock:
            for inst in instruments:
                if inst.market.raw_symbol in self.groups.get(inst.market.exchange, {}):
                    self.hot[inst.market.key] = self.market.clock()

    def funding(self, instruments, now):
        lighter_routing = (self.market.lighter_routing()
                           if any(i.market.exchange == 'lighter' for i in instruments)
                           and hasattr(self.market, 'lighter_routing') else {})
        result = []
        with self.lock:
            for inst in instruments:
                key = inst.market.key
                snap = self.current.get(key)
                history = self.history.get(key)
                if (not snap or not history or not 0 <= now - snap['captured_at'] < LIVE_FUNDING_TTL
                        or not history[0] <= now < min(history[1], snap['next'] - 5)):
                    raise ValueError('funding_unavailable')
                if inst.market.exchange == 'lighter':
                    cur_mid = lighter_routing.get(inst.market.raw_symbol)
                    hist_mid = history[3] if len(history) >= 4 else None
                    if type(cur_mid) is not int or snap.get('market_id') != cur_mid or hist_mid != cur_mid:
                        raise ValueError('funding_unavailable')
                result.append(dict(funding_window(history[2], snap, now, history[0]),
                                   funding_generation=self.funding_versions[key]))
        return result

    def interests(self, instruments, now):
        with self.lock:
            rows = [self.oi.get(i.market.key) for i in instruments]
        lighter_routing = (self.market.lighter_routing()
                           if any(i.market.exchange == 'lighter' for i in instruments)
                           and hasattr(self.market, 'lighter_routing') else {})
        routed = 0
        result = []
        for inst, raw in zip(instruments, rows):
            if not is_oi_routed(inst.market):
                result.append(None)
                continue
            routed += 1
            if not raw:
                raise ValueError('oi_missing')
            if inst.market.exchange == 'lighter':
                expected_mid = lighter_routing.get(inst.market.raw_symbol)
                if type(expected_mid) is not int or expected_mid < 0:
                    raise ValueError('oi_missing')
                _parse_instrument_oi(inst, raw, None, now, expected_market_id=expected_mid)
            else:
                _parse_instrument_oi(inst, raw, None, now)
            result.append(raw)
        if not routed:
            raise ValueError('oi_missing')
        return result

    def bitget_batch_shadow_summary(self, now=None):
        """返回 S10 shadow 24h 比对汇总统计（只读快照）。"""
        cur = self.market.clock() if now is None else float(now)
        with self.lock:
            ratios = list(self._bitget_shadow_ratios)
            started = self._bitget_shadow_started_at
            samples = self._bitget_shadow_samples
            within = self._bitget_shadow_within_3pct
            blacklist = sorted(self._bitget_batch_blacklist)
        med = statistics.median(ratios) if ratios else None
        within_rate = (within / samples) if samples > 0 else 0.0
        elapsed_s = (cur - started) if started is not None else 0.0
        with _BITGET_BATCH_LOCK:
            locked_off = _BITGET_BATCH_LOCKED_OFF
        passed_24h = (
            not locked_off
            and started is not None
            and elapsed_s >= 86400.0
            and samples >= 1
            and med is not None
            and 0.98 <= med <= 1.02
            and within_rate >= 0.95
        )
        return {
            'mode': effective_bitget_batch_oi_mode(),
            'locked_off': locked_off,
            'samples': samples,
            'within_3pct': within,
            'within_3pct_rate': round(within_rate, 6),
            'median_ratio': None if med is None else round(med, 6),
            'elapsed_s': round(max(0.0, elapsed_s), 2),
            'passed_24h': passed_24h,
            'blacklist': blacklist,
        }

    def _record_bitget_shadow_compare_locked(self, batch_qty, single_qty, now):
        if self._bitget_shadow_started_at is None:
            self._bitget_shadow_started_at = now
        if batch_qty == 0 and single_qty == 0:
            self._bitget_shadow_samples += 1
            self._bitget_shadow_within_3pct += 1
            self._bitget_shadow_ratios.append(1.0)
            return None
        if single_qty <= 0 or batch_qty <= 0:
            self._bitget_shadow_samples += 1
            return None
        ratio = float(batch_qty / single_qty)
        rel_diff = abs(batch_qty - single_qty) / max(batch_qty, single_qty)
        self._bitget_shadow_samples += 1
        if rel_diff <= dec('0.03'):
            self._bitget_shadow_within_3pct += 1
        self._bitget_shadow_ratios.append(ratio)
        return ratio

    def _jobs(self, now):
        bg_mode = effective_bitget_batch_oi_mode()
        with self.lock:
            hot = dict(self.hot)
            groups = {ex: dict(members) for ex, members in self.groups.items()}
            current_keys = set(self.current)
            history_keys = {k for k, h in self.history.items()
                            if k in self.current and h[0] <= now < min(h[1], self.current[k]['next'] - 5)}
            oi_keys = {k for k in self.oi
                       if k not in self.oi_at or 0 <= now - self.oi_at[k] < 240}
            bg_blacklist = set(self._bitget_batch_blacklist)
            bg_sentinel = set(self._bitget_sentinel_due)
        lighter_breaker = getattr(self.market, 'lighter_breaker', None)
        lighter_open = bool(lighter_breaker is not None and lighter_breaker.is_open(now))
        for ex, members in groups.items():
            if ex == 'lighter' and lighter_open:
                continue
            if ex in INFO_URLS:
                yield (ex, 'info', ''), -2
            yield (ex, 'funding', ''), -1
            if (ex in BATCH_OI_URLS and ex != 'bybit') or ex == 'lighter':
                yield (ex, 'oi', ''), 0
            elif ex == 'bitget' and bg_mode in ('shadow', 'live'):
                yield ('bitget', 'oi', ''), 0
            interleave = (
                prewarm_per_venue_concurrency_enabled()
                and (ex == 'binance' or (ex == 'bitget' and bg_mode != 'live'))
            )
            for idx, (raw, inst) in enumerate(members.items()):
                key = inst.market.key
                is_hot = now - hot.get(key, -1e20) < 120
                missing_hist = key not in history_keys
                missing_oi = key not in oi_keys
                if key in current_keys:
                    if interleave and missing_hist:
                        hist_rank = (1.0 if is_hot else 2.0) + idx * 1e-4
                    else:
                        # 缺失资金费历史优先于周期性 OI 刷新（热点缺失 1 / 冷门缺失 2 / 热点刷新 3 / 冷门刷新 4）。
                        hist_rank = (1 if is_hot else 2) if missing_hist else (3 if is_hot else 4)
                    yield (ex, 'history', raw), hist_rank
                if ex == 'binance':
                    if interleave and missing_oi:
                        # S8 成对交错：紧跟同合约缺失 history 后立拉 oi，首个合约就绪由 ~68s 降至 ~3s。
                        oi_rank = (1.0 if is_hot else 2.0) + idx * 1e-4 + 0.5e-4
                    else:
                        # 热点缺失或临期 OI 保持 rank=1（高于冷门历史 2）；冷门常规 OI 降至 rank=5，为资金费历史腾出预算。
                        oi_rank = (1 if is_hot else 3) if missing_oi else (3 if is_hot else 5)
                    yield (ex, 'oi', raw), oi_rank
                elif ex == 'bitget':
                    if bg_mode == 'live':
                        # live 模式下仅对缺失、黑名单或哨兵抽检合约派发逐合约 OI
                        if missing_oi or raw in bg_blacklist or raw in bg_sentinel:
                            oi_rank = 1 if (is_hot or raw in bg_sentinel) else (3 if missing_oi else 5)
                            yield ('bitget', 'oi', raw), oi_rank
                    else:
                        if interleave and missing_oi:
                            oi_rank = (1.0 if is_hot else 2.0) + idx * 1e-4 + 0.5e-4
                        else:
                            oi_rank = (1 if is_hot else 3) if missing_oi else (3 if is_hot else 5)
                        yield ('bitget', 'oi', raw), oi_rank

    def _fetch(self, job):
        ex, kind, symbol = job
        with self.lock:
            members = dict(self.groups.get(ex, {}))
            inst = members.get(symbol)
            expected_gens = {i.market.key: self._active_gen.get(i.market.key) for i in members.values()}
            expected_sym_gen = expected_gens.get(inst.market.key) if inst is not None else None
        if not members or (symbol and inst is None):
            return 5
        clock = self.market.clock
        if ex == 'hyperliquid':
            return self._fetch_hl(kind, symbol, inst, members, expected_gens, expected_sym_gen, clock)
        if ex == 'lighter':
            return self._fetch_lighter(kind, symbol, inst, members, expected_gens, expected_sym_gen, clock)
        if ex == 'bitget' and kind == 'oi' and not symbol:
            return self._fetch_bitget_batch_oi(members, expected_gens, clock)
        if kind == 'history':
            url = history_url(inst.market, clock())
        elif kind == 'info':
            url = INFO_URLS[ex]
        elif kind == 'funding':
            url = FUNDING_URLS[ex]
        else:
            url = oi_urls(inst.market)[0] if symbol else BATCH_OI_URLS[ex]
        # 每次恰好一次 GET，共享既有交易所 limiter，保留开仓盘口的预留额度。
        # Synchronous on the prewarm worker. Completion includes the actual
        # wire send, even across retirement. Never claim an opening-book slot.
        data = self.market.client.fetch(ex, url)
        at = clock()
        if kind == 'info':
            store_info = getattr(self.market, '_store_funding_info', None)
            if callable(store_info):
                store_info(ex, data, at)
            elif ex == 'binance':
                self.market._store_binance_funding_info(data, at)
            else:
                raise ValueError('funding_info_cache_unavailable')
            return 40
        if kind == 'history':
            with self.lock:
                if self._active_gen.get(inst.market.key) != expected_sym_gen:
                    return 5
            series = settled_history(inst.market, data, at)[-128:]
            with self.lock:
                cur = self.current.get(inst.market.key)
                if cur is None or self._active_gen.get(inst.market.key) != expected_sym_gen:
                    return 5
                ttl = max(0, min(1800, cur['next'] - at - 5))
                changed = self._replace_history_locked(
                    inst.market.key, (at, at + ttl, series), at=at, next_ts=cur['next'])
            if changed:
                self._notify_updated({inst.market.key})
            return max(5, ttl)
        if symbol:
            with self.lock:
                if self._active_gen.get(inst.market.key) != expected_sym_gen:
                    return 5
                mark = self.marks.get(symbol) if ex == 'binance' else None
            raw = [data, mark] if ex == 'binance' else [data]
            parsed = _parse_instrument_oi(inst, raw, None, at)
            oi_stamp = _oi_timestamp(parsed, at)
            with self.lock:
                if self._active_gen.get(inst.market.key) != expected_sym_gen:
                    return 5
                changed = self._replace_oi_locked(
                    inst.market.key, {inst.market.key: raw}, {inst.market.key: oi_stamp}, at=at)
                is_hot = at - self.hot.get(inst.market.key, -1e20) < 120
                # S10 单合约完成时：如属 live 哨兵或 shadow 模式，与批量缓存比对校验
                if ex == 'bitget':
                    single_qty = _extract_bitget_single_oi_size(raw, symbol)
                    batch_qty = self._bitget_batch_cache.get(symbol)
                    if symbol in self._bitget_sentinel_due:
                        self._bitget_sentinel_due.discard(symbol)
                        if single_qty is not None and batch_qty is not None:
                            if single_qty > 0 and batch_qty > 0:
                                ratio = float(batch_qty / single_qty)
                                if ratio > 10.0 or ratio < 0.1:
                                    lock_bitget_batch_oi_off()
                                    self._purge_bitget_batch_oi_locked()
                                    record_fast_path('s10_bitget_batch_oi', 'live_sentinel_unit_mismatch_locked')
                                elif abs(batch_qty - single_qty) / max(batch_qty, single_qty) > dec('0.03'):
                                    self._bitget_batch_blacklist.add(symbol)
                                    record_fast_path('s10_bitget_batch_oi', 'live_sentinel_blacklisted')
                                else:
                                    record_fast_path('s10_bitget_batch_oi', 'live_sentinel_ok')
                            elif (single_qty == 0) != (batch_qty == 0):
                                self._bitget_batch_blacklist.add(symbol)
                                record_fast_path('s10_bitget_batch_oi', 'live_sentinel_blacklisted')
                            else:
                                record_fast_path('s10_bitget_batch_oi', 'live_sentinel_ok')
                    elif effective_bitget_batch_oi_mode() == 'shadow' and single_qty is not None and batch_qty is not None:
                        ratio = self._record_bitget_shadow_compare_locked(batch_qty, single_qty, at)
                        if ratio is not None and (ratio > 10.0 or ratio < 0.1):
                            lock_bitget_batch_oi_off()
            if changed:
                self._notify_updated({inst.market.key})
            # OI 有效 TTL 为 300s，冷门合约拉长至 180s（热点 120s），为资金费历史腾出公有预算。
            return 120 if is_hot else 180
        field = {'gate': 'contract' if kind == 'oi' else 'name', 'okx':'instId'}.get(ex, 'symbol')
        cached_info = getattr(self.market, '_cached_funding_info', None)
        if ex in INFO_URLS:
            info = cached_info(ex, at) if callable(cached_info) else (
                self.market._cached_binance_funding_info(at) if ex == 'binance' else None)
        else:
            info = None
        with self.lock:
            active_members = {
                raw: inst for raw, inst in members.items()
                if expected_gens.get(inst.market.key) is not None
                and self._active_gen.get(inst.market.key) == expected_gens[inst.market.key]
            }
        if not active_members:
            return 30 if kind == 'funding' else 90
        current, interests, interest_stamps, marks = {}, {}, {}, {}
        for raw, row in split_public_batch(ex, data, field, active_members):
            inst = active_members[raw]
            key = inst.market.key
            if ex == 'binance':
                marks[raw] = row
            if kind == 'funding':
                try:
                    current[key] = parse_funding(inst.market, row, at, info)
                except OI_DATA_ERRORS:
                    pass
            if kind == 'oi' or ex == 'bybit':
                payload = [([row], at)] if ex == 'gate' else [(row, at)] if ex == 'bybit' else [row]
                try:
                    parsed = _parse_instrument_oi(inst, payload, None, at)
                    interests[key] = payload
                    interest_stamps[key] = _oi_timestamp(parsed, at)
                except OI_DATA_ERRORS:
                    pass
        changed_keys = set()
        with self.lock:
            self._snap_defer += 1
            try:
                same_gen_keys = {
                    k for k, gen in expected_gens.items()
                    if gen is not None and self._active_gen.get(k) == gen
                }
                for raw, inst in active_members.items():
                    key = inst.market.key
                    if key not in same_gen_keys:
                        continue
                    if kind == 'funding':
                        if self._replace_current_locked(key, current, at=at):
                            changed_keys.add(key)
                        if ex == 'binance':
                            if raw in marks:
                                self.marks[raw] = marks[raw]
                            else:
                                self.marks.pop(raw, None)
                    if kind == 'oi' or ex == 'bybit':
                        if self._replace_oi_locked(key, interests, interest_stamps, at=at):
                            changed_keys.add(key)
            finally:
                self._snap_defer -= 1
                if self._snap_defer == 0:
                    self._publish_preflight_ver_snap_locked()
        notify_keys = changed_keys if stage3c_perf_fast_path_enabled() else ((current.keys() | interests.keys()) & same_gen_keys)
        self._notify_updated(notify_keys)
        return 30 if kind == 'funding' else 90

    def _purge_bitget_batch_oi_locked(self):
        """S10 live 哨兵检出量级错配锁死时，立即清除所有批量来源的 Bitget OI 条目并置单合约重拉。"""
        purged = False
        self._bitget_batch_cache.clear()
        self._bitget_sentinel_due.clear()
        for inst in self.instruments:
            if inst.market.exchange != 'bitget':
                continue
            key = inst.market.key
            val = self.oi.get(key)
            # 批量来源 OI 存储格式为 [(wrapped_dict, at)]，单合约为 [raw_dict]
            if isinstance(val, list) and len(val) == 1 and isinstance(val[0], tuple):
                self.oi.pop(key, None)
                self.oi_at.pop(key, None)
                self._oi_valid_until.pop(key, None)
                self.oi_versions[key] += 1
                self.due[('bitget', 'oi', inst.market.raw_symbol)] = 0
                purged = True
        if purged:
            self._publish_preflight_ver_snap_locked()

    def _fetch_bitget_batch_oi(self, members, expected_gens, clock):
        """S10 Bitget 批量 OI 抓取（90s 周期）：严格校验、shadow 24h 比对自动熔断、live 供数 + 哨兵抽检。"""
        mode = effective_bitget_batch_oi_mode()
        if mode not in ('shadow', 'live'):
            return 90
        fetch_raw = getattr(self.market.client, 'fetch_raw', None)
        if callable(fetch_raw):
            raw_data = fetch_raw('bitget', BITGET_BATCH_OI_URL)
        else:
            with strict_no_dup_json_context():
                raw_data = self.market.client.fetch('bitget', BITGET_BATCH_OI_URL)
        at = clock()
        with self.lock:
            active_members = {
                raw: inst for raw, inst in members.items()
                if expected_gens.get(inst.market.key) is not None
                and self._active_gen.get(inst.market.key) == expected_gens[inst.market.key]
            }
        if not active_members:
            return 90
        try:
            valid_map, bad_symbols = parse_bitget_batch_oi_payload(raw_data, active_members, at)
        except Exception:
            record_fast_path('s10_bitget_batch_oi', 'fallback.batch_malformed')
            return 90
        if bad_symbols:
            record_fast_path('s10_bitget_batch_oi', 'fallback.partial_symbol_invalid')

        if mode == 'shadow':
            round_ratios = []
            mismatch_detected = False
            with self.lock:
                for raw, (_wrapped, batch_qty, _clamped_at) in valid_map.items():
                    self._bitget_batch_cache[raw] = batch_qty
                    inst = active_members.get(raw)
                    if inst is None:
                        continue
                    single_qty = _extract_bitget_single_oi_size(self.oi.get(inst.market.key), raw)
                    if single_qty is not None:
                        r = self._record_bitget_shadow_compare_locked(batch_qty, single_qty, at)
                        if r is not None:
                            round_ratios.append(r)
                            if r > 10.0 or r < 0.1:
                                mismatch_detected = True
                if len(round_ratios) >= 3:
                    rmed = statistics.median(round_ratios)
                    if rmed > 2.0 or rmed < 0.5:
                        mismatch_detected = True
            if mismatch_detected:
                lock_bitget_batch_oi_off()
            else:
                record_fast_path('s10_bitget_batch_oi', 'shadow_ok')
            return 90

        # mode == 'live'
        interests, interest_stamps = {}, {}
        with self.lock:
            blacklist = set(self._bitget_batch_blacklist)
        for raw, (wrapped, batch_qty, _clamped_at) in valid_map.items():
            if raw in blacklist:
                continue
            inst = active_members[raw]
            payload = [(wrapped, at)]
            try:
                parsed = _parse_instrument_oi(inst, payload, None, at)
                interests[inst.market.key] = payload
                interest_stamps[inst.market.key] = _oi_timestamp(parsed, at)
            except OI_DATA_ERRORS:
                pass
        changed_keys = set()
        with self.lock:
            self._snap_defer += 1
            try:
                same_gen_keys = {
                    k for k, gen in expected_gens.items()
                    if gen is not None and self._active_gen.get(k) == gen
                }
                for raw, (_wrapped, batch_qty, _clamped_at) in valid_map.items():
                    self._bitget_batch_cache[raw] = batch_qty
                for raw, inst in active_members.items():
                    key = inst.market.key
                    if key not in same_gen_keys or raw in self._bitget_batch_blacklist:
                        continue
                    if key in interests:
                        if self._replace_oi_locked(key, interests, interest_stamps, at=at):
                            changed_keys.add(key)
                # 哨兵抽检：首轮 3 个（必含 1000* 合约），后续每轮 1 个
                eligible_syms = sorted(s for s in valid_map if s not in self._bitget_batch_blacklist)
                if eligible_syms:
                    picked = []
                    if self._bitget_batch_rounds == 0:
                        k1000 = [s for s in eligible_syms if s.startswith('1000')]
                        others = [s for s in eligible_syms if not s.startswith('1000')]
                        picked = (k1000 + others)[:3]
                    else:
                        idx = self._bitget_sentinel_cursor % len(eligible_syms)
                        picked = [eligible_syms[idx]]
                        self._bitget_sentinel_cursor += 1
                    for sym in picked:
                        self._bitget_sentinel_due.add(sym)
                        self.due[('bitget', 'oi', sym)] = 0
                self._bitget_batch_rounds += 1
            finally:
                self._snap_defer -= 1
                if self._snap_defer == 0:
                    self._publish_preflight_ver_snap_locked()
        notify_keys = changed_keys if stage3c_perf_fast_path_enabled() else (interests.keys() & same_gen_keys)
        self._notify_updated(notify_keys)
        record_fast_path('s10_bitget_batch_oi', 'live_ok')
        return 90

    def _fetch_hl(self, kind, symbol, inst, members, expected_gens, expected_sym_gen, clock):
        if kind == 'history':
            data = self.market.fetch_hl_info(hl_funding_history_payload(symbol, clock()))
            at = clock()
            with self.lock:
                if self._active_gen.get(inst.market.key) != expected_sym_gen:
                    return 5
            series = parse_hl_funding_history(symbol, data, at)[-128:]
            with self.lock:
                cur = self.current.get(inst.market.key)
                if cur is None or self._active_gen.get(inst.market.key) != expected_sym_gen:
                    return 5
                ttl = max(0, min(1800, cur['next'] - at - 5))
                changed = self._replace_history_locked(
                    inst.market.key, (at, at + ttl, series), at=at, next_ts=cur['next'])
            if changed:
                self._notify_updated({inst.market.key})
            return max(5, ttl)
        if kind != 'funding':
            return 90
        data = self.market.fetch_hl_info(hl_meta_and_ctxs_payload())
        at = clock()
        parsed_meta = parse_hl_meta_and_ctxs(data, at)
        with self.lock:
            active_members = {
                raw: member for raw, member in members.items()
                if expected_gens.get(member.market.key) is not None
                and self._active_gen.get(member.market.key) == expected_gens[member.market.key]
            }
        if not active_members:
            return 30
        current, interests, interest_stamps = {}, {}, {}
        for raw, member in active_members.items():
            key = member.market.key
            ctx = parsed_meta.get(raw)
            if ctx is None:
                continue
            try:
                current[key] = hl_current_funding_snapshot(ctx, at)
            except OI_DATA_ERRORS:
                pass
            try:
                payload = [hl_open_interest_record(member, ctx, at)]
                parsed_oi = _parse_instrument_oi(member, payload, None, at)
                interests[key] = payload
                interest_stamps[key] = _oi_timestamp(parsed_oi, at)
            except OI_DATA_ERRORS:
                pass
        changed_keys = set()
        with self.lock:
            self._snap_defer += 1
            try:
                same_gen_keys = {
                    k for k, gen in expected_gens.items()
                    if gen is not None and self._active_gen.get(k) == gen
                }
                for member in active_members.values():
                    key = member.market.key
                    if key not in same_gen_keys:
                        continue
                    if self._replace_current_locked(key, current, at=at):
                        changed_keys.add(key)
                    if self._replace_oi_locked(key, interests, interest_stamps, at=at):
                        changed_keys.add(key)
            finally:
                self._snap_defer -= 1
                if self._snap_defer == 0:
                    self._publish_preflight_ver_snap_locked()
        notify_keys = changed_keys if stage3c_perf_fast_path_enabled() else ((current.keys() | interests.keys()) & same_gen_keys)
        self._notify_updated(notify_keys)
        return 30

    def _fetch_lighter(self, kind, symbol, inst, members, expected_gens, expected_sym_gen, clock):
        routing = self.market.lighter_routing() if hasattr(self.market, 'lighter_routing') else {}
        if kind == 'history':
            mid = routing.get(symbol)
            if type(mid) is not int or mid < 0:
                with self.lock:
                    if self._active_gen.get(inst.market.key) == expected_sym_gen:
                        self.history.pop(inst.market.key, None)
                        self.funding_versions[inst.market.key] += 1
                return 30
            data = self.market.fetch_lighter(lighter_funding_history_url(mid, clock()))
            at = clock()
            with self.lock:
                if self._active_gen.get(inst.market.key) != expected_sym_gen:
                    return 5
            parsed = parse_lighter_funding_history(data, at)
            if not parsed['history_ok']:
                with self.lock:
                    if self._active_gen.get(inst.market.key) == expected_sym_gen:
                        self.history.pop(inst.market.key, None)
                        self.funding_versions[inst.market.key] += 1
                return 30
            series = tuple((dec(ts), dec(r)) for ts, r in parsed['samples'])[-128:]
            latest_routing = self.market.lighter_routing() if hasattr(self.market, 'lighter_routing') else {}
            with self.lock:
                if self._active_gen.get(inst.market.key) != expected_sym_gen:
                    return 5
                cur = self.current.get(inst.market.key)
                if cur is None or cur.get('market_id') != mid or latest_routing.get(symbol) != mid:
                    self.history.pop(inst.market.key, None)
                    self.funding_versions[inst.market.key] += 1
                    return 5
                ttl = max(0, min(1800, cur['next'] - at - 5))
                changed = self._replace_history_locked(
                    inst.market.key, (at, at + ttl, series, mid), at=at, next_ts=cur['next'])
            if changed:
                self._notify_updated({inst.market.key})
            return max(5, ttl)
        url = LIGHTER_FUNDING_RATES_URL if kind == 'funding' else LIGHTER_ORDER_BOOK_DETAILS_URL
        data = self.market.fetch_lighter(url)
        at = clock()
        with self.lock:
            active_members = {
                raw: member for raw, member in members.items()
                if expected_gens.get(member.market.key) is not None
                and self._active_gen.get(member.market.key) == expected_gens[member.market.key]
            }
        if not active_members:
            return 30 if kind == 'funding' else 90
        current, interests, interest_stamps = {}, {}, {}
        if kind == 'oi':
            # 单次解析整份 orderBookDetails，避免按合约循环 O(N*M) 重复解析，并强绑定 routing market_id。
            parsed_catalog = parse_lighter_order_book_details(data, at)
        else:
            parsed_catalog = None
        for raw, member in active_members.items():
            key = member.market.key
            mid = routing.get(raw)
            if type(mid) is not int or mid < 0:
                continue
            if kind == 'funding':
                try:
                    current[key] = parse_lighter_current_funding(data, raw, at, expected_market_id=mid)
                except OI_DATA_ERRORS:
                    pass
            else:
                info = parsed_catalog.get(raw) if parsed_catalog is not None else None
                if info is None or info.get('market_id') != mid:
                    continue
                try:
                    oi_base = dec(info['open_interest_base'])
                    last_px = dec(info['last_trade_price'])
                    oi_usd = oi_base * last_px
                    if oi_base <= 0 or last_px <= 0 or not oi_usd.is_finite():
                        continue
                    rec = {
                        'market_key': member.market.key,
                        'symbol': raw,
                        'oi_usd': str(oi_usd),
                        'oi_base': str(oi_base),
                        'last_trade_price': str(last_px),
                        'valuation_basis': 'last_trade_price',
                        'received_at': info['received_at'],
                        'quote': 'USDC',
                        'market_id': mid,
                    }
                    payload = [rec]
                    parsed_oi = _parse_instrument_oi(member, payload, None, at)
                    interests[key] = payload
                    interest_stamps[key] = _oi_timestamp(parsed_oi, at)
                except OI_DATA_ERRORS:
                    pass
        latest_routing = self.market.lighter_routing() if hasattr(self.market, 'lighter_routing') else {}
        changed_keys = set()
        with self.lock:
            self._snap_defer += 1
            try:
                same_gen_keys = {
                    k for k, gen in expected_gens.items()
                    if gen is not None and self._active_gen.get(k) == gen
                }
                for raw, member in active_members.items():
                    key = member.market.key
                    if key not in same_gen_keys:
                        continue
                    cur_mid = latest_routing.get(raw)
                    if kind == 'funding':
                        prev = self.current.get(key)
                        nxt = current.get(key)
                        if nxt is not None and nxt.get('market_id') != cur_mid:
                            nxt = None
                            current.pop(key, None)
                        # market_id 变更或缺失时同步失效历史与 OI，严禁跨合约复用旧资金费历史。
                        if nxt is None or (prev is not None and prev.get('market_id') != nxt.get('market_id')):
                            if self.history.pop(key, None) is not None or not stage3c_perf_fast_path_enabled():
                                self.funding_versions[key] += 1
                                changed_keys.add(key)
                            if self._replace_oi_locked(key, {}, {}, at=at):
                                changed_keys.add(key)
                        if self._replace_current_locked(key, current, at=at):
                            changed_keys.add(key)
                    else:
                        if key in interests and interests[key][0].get('market_id') != cur_mid:
                            interests.pop(key, None)
                            interest_stamps.pop(key, None)
                        if self._replace_oi_locked(key, interests, interest_stamps, at=at):
                            changed_keys.add(key)
            finally:
                self._snap_defer -= 1
                if self._snap_defer == 0:
                    self._publish_preflight_ver_snap_locked()
        notify_keys = changed_keys if stage3c_perf_fast_path_enabled() else ((current.keys() | interests.keys()) & same_gen_keys)
        self._notify_updated(notify_keys)
        return 30 if kind == 'funding' else 90
    def _public_loop(self):
        while not self.stop_event.is_set():
            now = time.monotonic()
            with self.lock:
                due_snap = dict(self.due)
                active_snap = set(self._active_jobs)
            ready = [(rank, due_snap.get(job, 0), job) for job, rank in self._jobs(self.market.clock())
                     if job not in active_snap and now >= max(due_snap.get(job, 0), self.budget.due(job[0]))]
            if not ready:
                self.stop_event.wait(.1)
                continue
            chosen = None
            if prewarm_per_venue_concurrency_enabled():
                ready.sort()
                for _, _, cand in ready:
                    with self.lock:
                        if cand in self._active_jobs:
                            continue
                        if not self.budget.try_start(cand[0], time.monotonic()):
                            continue
                        self._active_jobs.add(cand)
                        chosen = cand
                        break
            else:
                _, _, cand = min(ready)
                if self.budget.try_start(cand[0], now):
                    with self.lock:
                        self._active_jobs.add(cand)
                    chosen = cand
            if chosen is None:
                self.stop_event.wait(.05 if prewarm_per_venue_concurrency_enabled() else .1)
                continue
            job = chosen
            ex = job[0]
            backoff = 0
            delay = 5
            try:
                delay = self._fetch(job)
                with self.lock:
                    self.errors[ex] = 0
            except Exception as exc:
                with self.lock:
                    self.errors[ex] = min(6, self.errors.get(ex, 0) + 1)
                    delay = 2 ** self.errors[ex]
                if ex == 'lighter' and getattr(self.market, 'lighter_breaker', None) is not None:
                    rem = self.market.lighter_breaker.status(self.market.clock()).get('remaining_s')
                    if isinstance(rem, (int, float)) and rem > 0:
                        delay = max(delay, float(rem))
                if (ex == 'binance'
                        and (prewarm_binance_gap_seconds() is not None or prewarm_per_venue_concurrency_enabled())
                        and _is_rate_limit_exception(exc)):
                    self.budget.on_venue_rate_limit('binance', retry_after_s=delay, now=time.monotonic())
                backoff = delay
            finally:
                fin_now = time.monotonic()
                self.budget.finish(ex, fin_now, backoff)
                with self.lock:
                    self._active_jobs.discard(job)
                    self.due[job] = fin_now + delay

    def _private_loop(self):
        due = {}
        warmed = set()
        seen_private_gen = -1
        maker_retry_streak = 0
        while not self.stop_event.is_set():
            for venue, count in ((self.accounts.cross, 2), (self.accounts.bitget, 1)):
                try:
                    if venue not in warmed:
                        venue.http.warm_pool(write_slots=count, query_slots=0)
                        warmed.add(venue)
                    else:
                        venue.http.maintain_pool()
                except Exception:
                    continue
            for name, interval in (('fees', 2700), ('cross', 45), ('bitget', 45)):
                if self.stop_event.is_set():
                    break
                with self.lock:
                    cur_gen = self._private_gen
                    cur_instruments = self.instruments
                    cur_bitget = next(iter(self.groups.get('bitget', {}).values()), None)
                if cur_gen != seen_private_gen:
                    seen_private_gen = cur_gen
                    maker_retry_streak = 0
                    due['fees'] = 0
                    if cur_bitget is not None:
                        due['bitget'] = 0
                if (name == 'fees' and not cur_instruments) or (name == 'bitget' and cur_bitget is None):
                    continue
                if time.monotonic() < due.get(name, 0):
                    continue
                delay = interval
                try:
                    if name == 'fees':
                        value = self.accounts.fees(cur_instruments, bulk_bitget=True, refresh_leverage=False)
                        if hasattr(self.accounts, 'fee_coverage_for'):
                            coverage = self.accounts.fee_coverage_for(cur_instruments)
                        else:
                            keys = {i.market.key for i in cur_instruments}
                            taker_covered = len(keys & value.keys()) if isinstance(value, dict) else 0
                            maker = getattr(self.accounts, 'maker_fee_snapshots', {})
                            now = getattr(self.accounts, 'clock', time.time)()
                            maker_covered = sum(0 <= now - maker[k].captured_at <= 3600 for k in keys & maker.keys())
                            coverage = dict(total=len(keys), taker_covered=taker_covered,
                                            maker_covered=maker_covered, taker_missing=len(keys) - taker_covered,
                                            maker_missing=len(keys) - maker_covered)
                        taker_missing, maker_missing = coverage['taker_missing'], coverage['maker_missing']
                        if isinstance(value, dict) and not taker_missing and maker_missing:
                            maker_retry_streak += 1
                        else:
                            maker_retry_streak = 0
                        if not isinstance(value, dict) or taker_missing or maker_missing:
                            delay = min(300, 30 * 2 ** min(4, max(0, maker_retry_streak - 2)))
                        with self.lock:
                            if cur_gen == self._private_gen:
                                self._fee_diag = {
                                    k: coverage[k] for k in
                                    ('total', 'taker_covered', 'maker_covered', 'taker_missing', 'maker_missing')
                                }
                                self._fee_diag['maker_retry_streak'] = maker_retry_streak
                    elif name == 'cross':
                        self.accounts.refresh_cross_leverage(prune=True)
                    else:
                        self.accounts.prewarm_bitget_settings(cur_bitget.symbol)
                except Exception:
                    delay = 30
                    if name == 'fees':
                        maker_retry_streak = 0
                due[name] = time.monotonic() + delay
            with self.lock:
                dirty = self._private_gen != seen_private_gen or (
                    bool(self.instruments) and due.get('fees', 0) == 0
                )
            if not dirty:
                self.stop_event.wait(2)

    def start(self):
        if prewarm_per_venue_concurrency_enabled():
            targets = (
                (self._public_loop, 'exec-prewarm-1'),
                (self._public_loop, 'exec-prewarm-2'),
                (self._private_loop, 'exec-prewarm-private'),
            )
        else:
            targets = (
                (self._public_loop, 'exec-prewarm'),
                (self._private_loop, 'exec-prewarm-private'),
            )
        for target, name in targets:
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self.threads.append(thread)

    def request_stop(self):
        self.stop_event.set()

    def stop(self):
        self.request_stop()
        for thread in self.threads:
            thread.join()
