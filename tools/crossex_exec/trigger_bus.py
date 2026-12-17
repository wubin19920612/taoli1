"""候选只是协调器复核的提示。挂单对冲腿告警独立于候选队列。"""
from collections import defaultdict, deque, OrderedDict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import math
import os
import threading
import time

from ._parse import (stage3_perf_fast_path_enabled, stage3c_perf_fast_path_enabled,
                     stage3d_perf_fast_path_enabled)

class WakeHub:
    def __init__(self):
        self._condition = threading.Condition()
        self.wake_seq = 0
        self._last_by_kind = {}

    def notify(self, kind):
        with self._condition:
            self.wake_seq += 1
            self._last_by_kind[kind] = self.wake_seq
            self._condition.notify_all()
            return self.wake_seq

    def wait_next(self, last_seq, timeout=None):
        """每个等待者用自己的游标消费；超时返回同一游标和空集合。"""
        with self._condition:
            self._condition.wait_for(lambda: self.wake_seq != last_seq, timeout)
            return self.wake_seq, frozenset(k for k, seq in self._last_by_kind.items() if seq > last_seq)


@dataclass(frozen=True, slots=True)
class Candidate:
    buy_key: str
    sell_key: str
    first_seen_at: float
    received_at: float
    enqueued_at: float
    bounds: tuple  # 顺序为双 Taker、买 Maker、卖 Maker，单位是比率。
    token: object
    updated_at: float = 0.0
    floor_ver: int = 0


@dataclass(slots=True)
class _Crossing:
    epochs: tuple
    first_seen_at: float
    bounds: tuple
    revisions: tuple = ()
    received_at: tuple = ()


@dataclass(frozen=True, slots=True)
class _Suppression:
    """阶段 3A WP-2 纯 Class A（无盘口/无 10m 短窗依赖）抑制记录。"""
    reason: str
    until_wall: float
    until_mono: float
    epochs: tuple
    token: tuple
    min_wall: float = 0.0
    baseline_key: str | None = None


@dataclass(frozen=True, slots=True)
class _FloorExt:
    """阶段 3D WP-9B 可选扩展地板（挂载于 _pair_floors[pair][10]，100% 向后兼容 10 元组契约）。"""
    e0: float
    e1: float
    e2: float
    hard_blocked: bool = False
    p_lo: float | None = None
    p_hi: float | None = None


_SUPPRESSED_SKIP = object()
_FLOOR_BLOCKED_SKIP = object()
_INVALID_TOP = object()
_MAKER_MOD = None


def _get_maker_mod():
    global _MAKER_MOD
    if _MAKER_MOD is None:
        from . import maker as _m
        _MAKER_MOD = _m
    return _MAKER_MOD


def _compute_coarse_bid_hi(inst, cap):
    """计算固定 tick 合约的保守粗 tick 价格下界（4-ULP 向下舍入，动态格点或非法值返 0.0 fail-open）。"""
    if getattr(inst, 'price_grid_kind', None):
        return 0.0
    try:
        raw_tick = Fraction(inst.tick)
        mult = Fraction(inst.multiplier)
        cap_f = Fraction(cap)
        if raw_tick > 0 and mult > 0 and cap_f > 0:
            thr = float(raw_tick * 10000 / (cap_f * mult))
            if math.isfinite(thr) and thr > 0.0:
                for _ in range(4):
                    thr = math.nextafter(thr, 0.0)
                return thr if thr > 0.0 else 0.0
    except (ArithmeticError, AttributeError, TypeError, ValueError):
        pass
    return 0.0


def _coarse_bid_hi(inst, cap, cache):
    """兼容辅助：带缓存计算固定 tick 合约粗 tick 价格下界。"""
    try:
        key = (inst.market.key, inst.tick, inst.multiplier, getattr(inst, 'price_grid_kind', None))
        val = cache.get(key)
    except (AttributeError, TypeError):
        key = None
        val = None
    if val is not None:
        return val
    val = _compute_coarse_bid_hi(inst, cap)
    if key is not None:
        cache[key] = val
    return val


def _floor_got_looser(prior, after, after_ext):
    """判定新地板相对旧地板是否变宽松（任一腿门槛下降、硬阻断解除、或持续区间移除/缩窄）。"""
    if prior is None:
        return False
    p_ext = prior[10] if len(prior) > 10 else None
    if p_ext is None and after_ext is None:
        return after < prior[0]
    p_e0 = p_ext.e0 if p_ext is not None else prior[0]
    p_e1 = p_ext.e1 if p_ext is not None else prior[0]
    p_e2 = p_ext.e2 if p_ext is not None else prior[0]
    p_hb = p_ext.hard_blocked if p_ext is not None else False
    p_lo = p_ext.p_lo if p_ext is not None else None
    p_hi = p_ext.p_hi if p_ext is not None else None
    a_e0 = after_ext.e0 if after_ext is not None else after
    a_e1 = after_ext.e1 if after_ext is not None else after
    a_e2 = after_ext.e2 if after_ext is not None else after
    a_hb = after_ext.hard_blocked if after_ext is not None else False
    a_lo = after_ext.p_lo if after_ext is not None else None
    a_hi = after_ext.p_hi if after_ext is not None else None
    if a_e0 < p_e0 or a_e1 < p_e1 or a_e2 < p_e2:
        return True
    if p_hb and not a_hb:
        return True
    if p_lo is not None and (a_lo is None or a_lo > p_lo or a_hi < p_hi):
        return True
    return False


def _parse_floor_input(value, legs, enter_default, fx, fx_version, now, s3d_fast):
    """解析 4 元组或阶段 3D 5 元组地板输入，返回 (after, expires, cross, version, ext)。"""
    after = enter_default
    expires = version = None
    cross = False
    ext = None
    if not value:
        return after, expires, cross, version, ext
    if len(value) == 5:
        level, expires, cross, version, raw_ext = value
    else:
        level, expires, cross, version = value
        raw_ext = None
    if (math.isfinite(level) and math.isfinite(expires) and now < expires
            and cross == (legs[0].spec.quote != legs[1].spec.quote)
            and (not cross or version == fx and fx_version in (None, fx))):
        after = max(after, level)
        if s3d_fast and isinstance(raw_ext, _FloorExt):
            e0 = max(after, raw_ext.e0) if math.isfinite(raw_ext.e0) else after
            e1 = max(after, raw_ext.e1) if math.isfinite(raw_ext.e1) else after
            e2 = max(after, raw_ext.e2) if math.isfinite(raw_ext.e2) else after
            hb = bool(raw_ext.hard_blocked)
            p_lo, p_hi = raw_ext.p_lo, raw_ext.p_hi
            if not (not cross and p_lo is not None and p_hi is not None
                    and math.isfinite(p_lo) and math.isfinite(p_hi) and p_lo < p_hi):
                p_lo = p_hi = None
            if hb or p_lo is not None or e0 > after or e1 > after or e2 > after:
                ext = _FloorExt(e0, e1, e2, hb, p_lo, p_hi)
    return after, expires, cross, version, ext


def _hard_edge_invariants(buy, sell):
    """任何白名单都不可豁免的硬边界：异腿异所、同币种、受支持报价、未禁交易、无显式映射冲突。"""
    if buy.mapping_id is not None and sell.mapping_id is not None and buy.mapping_id != sell.mapping_id:
        return False
    return (buy is not sell and buy.market.key != sell.market.key
            and buy.market.exchange != sell.market.exchange and buy.base == sell.base
            and {buy.spec.quote, sell.spec.quote} <= {"USDT", "USDC"}
            and not (buy.trading_blocked or sell.trading_blocked)
            and (buy.spec.base == sell.spec.base or
                 (buy.mapping_id is not None and buy.mapping_id == sell.mapping_id)))


def _compatible(buy, sell):
    # 默认仅接受明确的加密资产身份。人工分类/股票的底层市场由调用方提供配对判定。
    return _hard_edge_invariants(buy, sell) and buy.category == sell.category == "crypto"


def _bounds_blocked_by_floor(bounds, after, ext):
    """判定历史越线 bounds 在新地板 (after, ext) 下是否已处于阻断/未越线区域。"""
    if ext is not None:
        if ext.hard_blocked:
            return True
        if bounds[0] < ext.e0 and bounds[1] < ext.e1 and bounds[2] < ext.e2:
            return True
        if ext.p_lo is not None and bounds[0] < ext.p_hi:
            return True
        return False
    return max(bounds) < after


def _project_maker_common(inst, price, tick, *, upward, native):
    """与 maker._project_common_price 同源的被动挂单价投影：动态格点走 inst.price_grid().project()，异常 fail-open 返 None。"""
    if getattr(inst, 'price_grid_kind', None):
        try:
            p_dec = price if isinstance(price, Decimal) else Decimal(str(price))
            m = inst.multiplier
            native_px = p_dec if native else p_dec * m
            return inst.price_grid().project(native_px, 'up' if upward else 'down') / m
        except (ArithmeticError, AttributeError, TypeError, ValueError):
            return None
    if native and (inst.quantity_multiplier != "1" and inst.multiplier != 1):
        price = Fraction(price) / Fraction(inst.multiplier)
    return _align_tick(price, tick, upward=upward)


def _align_tick(price, tick, *, upward):
    if isinstance(price, Decimal) and price.is_finite():
        p_num, p_den = price.as_integer_ratio()
        count, remainder = divmod(p_num * tick.denominator, p_den * tick.numerator)
    else:
        count, remainder = divmod(Fraction(price), tick)
    if upward and remainder:
        count += 1
    return count * tick


def fresh_book(view, now, max_age):
    return (view is not None and view.exchange_at > 0 and 0 <= now - view.received_at <= max_age
            and 0 <= now - view.exchange_at <= max_age)


class CandidateBus:
    def __init__(self, *, hub=None, capacity=256, enter_bps=0.5, exit_bps=0,
                 max_skew_ms=500, debounce_bps=0.5, compatible=None):
        if not 1 <= capacity <= 256 or not exit_bps <= enter_bps or not debounce_bps >= 0:
            raise ValueError("invalid_candidate_limits")
        self.hub = hub or WakeHub()
        self.capacity = capacity
        self.enter = float(enter_bps) / 10000
        self.exit = float(exit_bps) / 10000
        self.debounce = float(debounce_bps) / 10000
        self._enter_guard_cache = self._build_enter_guard(self.enter)
        self.max_skew_ms = max_skew_ms
        self.compatible = compatible or _compatible
        self._lock = threading.Lock()
        self._allowed_edges = None
        self._allowed_edges_version = 0
        self._published_compile_version = (0, 0)
        self._versioned_mode = False
        self._pending = OrderedDict()
        self._crossings = {}
        self._active_by_key = {}
        self._active_ver = 0
        self._edges = {}
        self._peers = {}
        self._align_cache = {}
        self._top_cache = {}
        self._top_bytes_cache = {}
        self._bounds_cache = {}
        self._fx_bounds = {}
        self._fx_bounds_ro = {}
        self._fx_version = 0
        self._fx_expiry_seq = 0
        self._pair_floors = {}
        self._hard_blocked_pairs = frozenset()
        self._floor_seq = 0
        self._key_floor_meta = {}
        self._stale_floors = deque()
        self._invalidated_floors = {}
        self._coarse_tick_env = None
        self._coarse_tick_cap = None
        self._coarse_tick_map = None
        self._pair_activity_gen = {}
        self._key_relax_gen = {}
        self._global_relax_gen = 0
        self._unsuppressed_pending = set()
        self._suppressed = OrderedDict()
        self._suppressed_by_key = {}
        self._suppression_cap = 512
        self._suppression_active_fn = None
        self._suppression_validator_fn = None
        self._suppression_owner = None
        self.drain_floor_changes = None
        self.floor_source_key = None
        self._instruments = {}
        self._reader = None
        self._checker = None
        self._hedge_limit = self._hedge_quantity = None
        self._hedge_key = None
        self._hedge_side = None
        self._hedge_view = None
        self._hedge_valid = False
        self._hedge_fault = False
        self._hedge_integrity_fault = False
        self._hedge_adverse_fault = False
        self._hedge_max_age = 1.0
        self._urgent = False
        self._on_hedge_change = None

    def set_hedge_listener(self, callback):
        with self._lock:
            self._on_hedge_change = callback
            cur = self._hedge_key
        if callback is not None and cur is not None:
            callback(cur)

    def set_fx_bounds(self, coin, lower_bid, upper_ask, expires_at):
        """更新异币候选检测使用的交易级 FX 边界 (L=min bid, H=max ask, expires_at)。"""
        lo, hi, exp = float(lower_bid), float(upper_ask), float(expires_at)
        if not (math.isfinite(lo) and math.isfinite(hi) and math.isfinite(exp) and 0 < lo <= hi):
            raise ValueError("invalid_fx_bounds")
        with self._lock:
            prev = self._fx_bounds.get(coin)
            self._fx_bounds[coin] = (lo, hi, exp)
            self._fx_bounds_ro = dict(self._fx_bounds)
            if prev is not None and prev[0] == lo and prev[1] == hi and exp >= prev[2]:
                if exp > prev[2]:
                    self._fx_expiry_seq += 1
                return self._fx_version
            self._fx_version += 1
            self._bounds_cache = {}
            return self._fx_version

    def floor_edges(self):
        with self._lock:
            return tuple((pair, legs) for key, adj in self._edges.items()
                         for pair, legs, _, _ in adj if pair[0] == key)

    def floor_metrics(self, now=None):
        """只读快照：先排空待失效队列再报告当前有效地板覆盖率与 FX 版本号，热路径零额外开销。"""
        now = time.time() if now is None else now
        with self._lock:
            self._drain_stale_locked()
            fx = self._fx_version
            edges = sum(1 for key, adj in self._edges.items() for pair, *_ in adj if pair[0] == key)
            active = len(self._pair_floors)
            valid = sum(1 for row in self._pair_floors.values() if self._valid_floor(row, now, fx))
            return dict(edges=edges, active=active, valid=valid, fx_version=fx)

    def next_floor_wait(self, now=None):
        """返回当前有效地板中最早到期（取墙钟与单调钟较小余量）的剩余秒数。"""
        now = time.time() if now is None else now
        mono_now = time.monotonic()
        with self._lock:
            fx = self._fx_version
            rem = math.inf
            for row in self._pair_floors.values():
                if self._valid_floor(row, now, fx):
                    r = min(row[2] - now, row[8] - mono_now)
                    if r < rem:
                        rem = r
            return None if rem == math.inf else max(0.0, rem)

    @staticmethod
    def _valid_floor(row, now, fx_ver):
        return (row and row[9] <= now < row[2] and time.monotonic() < row[8]
                and (not row[4] or row[5] == fx_ver))

    @staticmethod
    def _valid_floor_at(row, now, fx_ver, mono_now):
        return (row and row[9] <= now < row[2] and mono_now < row[8]
                and (not row[4] or row[5] == fx_ver))

    def enqueue_floor_invalidation(self, keys):
        self._stale_floors.append(keys)

    def _index_floors_locked(self):
        meta = {}
        for pair, row in self._pair_floors.items():
            for key in pair:
                wall_hi, mono, fx, wall_lo = meta.get(key, (math.inf, math.inf, None, -math.inf))
                meta[key] = (min(wall_hi, row[2]), min(mono, row[8]),
                             row[5] if row[4] else fx, max(wall_lo, row[9]))
        self._key_floor_meta = meta

    def _index_floors_for_keys_locked(self, keys):
        if not keys:
            return
        meta = self._key_floor_meta
        floors = self._pair_floors
        edges = self._edges
        for key in keys:
            wall_hi = math.inf
            mono = math.inf
            fx = None
            wall_lo = -math.inf
            found = False
            for pair, *_ in edges.get(key, ()):
                row = floors.get(pair)
                if row is not None:
                    found = True
                    if row[2] < wall_hi:
                        wall_hi = row[2]
                    if row[8] < mono:
                        mono = row[8]
                    if row[4]:
                        fx = row[5]
                    if row[9] > wall_lo:
                        wall_lo = row[9]
            if found:
                meta[key] = (wall_hi, mono, fx, wall_lo)
            else:
                meta.pop(key, None)

    def _bump_key_relax_locked(self, pair):
        rg = self._key_relax_gen
        rg[pair[0]] = rg.get(pair[0], 0) + 1
        rg[pair[1]] = rg.get(pair[1], 0) + 1

    def _remove_floors_locked(self, pairs):
        if pairs:
            self._pair_floors = self._pair_floors.copy()
            for pair in pairs:
                del self._pair_floors[pair]
                self._bounds_cache.pop(pair, None)
                self._bump_key_relax_locked(pair)
            self._floor_seq += 1
            self._hard_blocked_pairs = frozenset(
                p for p, r in self._pair_floors.items() if len(r) > 10 and r[10].hard_blocked
            )
            self._index_floors_locked()

    def set_suppression_hooks(self, *, active_fn=None, validator_fn=None, owner=None):
        with self._lock:
            self._suppression_active_fn = active_fn
            self._suppression_validator_fn = validator_fn
            self._suppression_owner = owner
            self._global_relax_gen += 1

    def _track_suppressed_locked(self, pair):
        for k in pair:
            bucket = self._suppressed_by_key.get(k)
            if bucket is None:
                self._suppressed_by_key[k] = {pair}
            else:
                bucket.add(pair)

    def _untrack_suppressed_locked(self, pair):
        for k in pair:
            bucket = self._suppressed_by_key.get(k)
            if bucket is not None:
                bucket.discard(pair)
                if not bucket:
                    del self._suppressed_by_key[k]

    def _pop_suppressed_locked(self, pair):
        removed = self._suppressed.pop(pair, None)
        if removed is not None:
            self._untrack_suppressed_locked(pair)
            self._bump_key_relax_locked(pair)
            self._unsuppressed_pending.discard(pair)
        return removed

    def _expire_suppressions_locked(self, key, now, mono_now=None):
        bucket = self._suppressed_by_key.get(key)
        if not bucket:
            return False
        if mono_now is None:
            mono_now = time.monotonic()
        expired = []
        for pair in bucket:
            sup = self._suppressed.get(pair)
            if sup is None or not (sup.min_wall <= now < sup.until_wall) or mono_now >= sup.until_mono:
                expired.append(pair)
        if not expired:
            return False
        for pair in expired:
            self._pop_suppressed_locked(pair)
            self._touch_pair_locked(pair)
        return True

    def suppress_pair(self, pair, suppression: _Suppression, *, check_fn=None) -> bool:
        """原子写入纯 Class A 抑制并清除 _crossings/_pending；可选 check_fn 在 bus._lock 内二次防 TOCTOU 复核。"""
        with self._lock:
            self._drain_stale_locked()
            if pair[0] not in self._instruments or pair[1] not in self._instruments:
                return False
            if not any(p == pair for p, *_ in self._edges.get(pair[0], ())):
                return False
            if check_fn is not None and not check_fn():
                return False
            self._suppressed[pair] = suppression
            self._suppressed.move_to_end(pair)
            self._track_suppressed_locked(pair)
            self._unsuppressed_pending.discard(pair)
            while len(self._suppressed) > self._suppression_cap:
                evicted, _ = self._suppressed.popitem(last=False)
                self._untrack_suppressed_locked(evicted)
                self._bump_key_relax_locked(evicted)
            # P0-3：写入抑制时原子清除 _pending 与 _crossings，绝不留残留 _crossings。
            self._pending.pop(pair, None)
            self._crossings.pop(pair, None)
            self._untrack_pair_locked(pair)
            self._touch_pair_locked(pair)
            return True

    def get_suppression(self, pair, now=None):
        with self._lock:
            self._drain_stale_locked()
            sup = self._suppressed.get(pair)
            if sup is None:
                return None
            if now is not None and (not (sup.min_wall <= now < sup.until_wall) or time.monotonic() >= sup.until_mono):
                self._pop_suppressed_locked(pair)
                self._touch_pair_locked(pair)
                return None
            return sup

    def suppression_count(self) -> int:
        with self._lock:
            return len(self._suppressed)

    def clear_suppressions(self, *, pairs=None, keys=None, reasons=None, now=None, read_books=None, reevaluate=True) -> int:
        """事件驱动清除抑制，并在锁外对仍新鲜的盘口执行 _relaxed 级即时重评（<1ms 唤醒）。"""
        relaxed = []
        with self._lock:
            self._drain_stale_locked()
            if not self._suppressed:
                return 0
            if pairs is None and keys is None:
                candidates = tuple(self._suppressed)
            else:
                cand_set = set()
                if pairs is not None:
                    for p in pairs:
                        if p in self._suppressed:
                            cand_set.add(p)
                if keys is not None:
                    for k in keys:
                        bucket = self._suppressed_by_key.get(k)
                        if bucket:
                            cand_set.update(bucket)
                candidates = tuple(cand_set)
            if pairs is None and keys is None and reasons is None:
                self._unsuppressed_pending.clear()
                self._global_relax_gen += 1
            for pair in candidates:
                sup = self._suppressed.get(pair)
                if sup is None:
                    continue
                if reasons is not None and sup.reason not in reasons:
                    continue
                self._pop_suppressed_locked(pair)
                self._touch_pair_locked(pair)
                relaxed.append((pair, self._crossings.get(pair), self._pair_activity_gen.get(pair, 0)))
            graph = self._edges
            fx = self._fx_version
            published = self._pair_floors if os.environ.get('CROSSEX_OPTW_P4B_FAST_PATH', '1') != '0' else None
            reader = read_books or self._reader
        if reevaluate and relaxed and reader:
            now_at = time.time() if now is None else now
            for pair, crossing, generation in relaxed:
                self.update(pair[0], now_at, reader, now_at, _relaxed=(pair, graph, fx, published, crossing, generation))
        return len(relaxed)

    def clear_suppressions_for_keys(self, keys, *, reasons=None, now=None, read_books=None, reevaluate=True) -> int:
        return self.clear_suppressions(keys=keys, reasons=reasons, now=now, read_books=read_books, reevaluate=reevaluate)

    def _drain_stale_locked(self, unsuppressed_out=None):
        if not self._stale_floors:
            return False
        keys = set()
        global_change = False
        while self._stale_floors:
            item = self._stale_floors.popleft()
            if item is None:
                global_change = True
            else:
                keys.update(item)
        removed = {}
        for pair, row in self._pair_floors.items():
            legs = tuple(self._instruments[k] for k in pair)
            if global_change or pair in keys or self.floor_source_key is None or self.floor_source_key(legs)[0] in keys:
                removed[pair] = row
        self._invalidated_floors.update(removed)
        self._remove_floors_locked(removed)
        if self._suppressed:
            s3c_fast = stage3c_perf_fast_path_enabled()
            removed_sups = []
            for pair, sup in list(self._suppressed.items()):
                bkey = sup.baseline_key
                if (global_change or pair in keys or (bkey is not None and bkey in keys)
                        or self.floor_source_key is None):
                    removed_sups.append(pair)
                elif (not s3c_fast or bkey is not None) and pair[0] in self._instruments and pair[1] in self._instruments:
                    legs = (self._instruments[pair[0]], self._instruments[pair[1]])
                    if self.floor_source_key(legs)[0] in keys:
                        removed_sups.append(pair)
            for pair in removed_sups:
                self._pop_suppressed_locked(pair)
                self._touch_pair_locked(pair)
                if unsuppressed_out is not None:
                    unsuppressed_out.append(pair)
                elif len(self._unsuppressed_pending) < 4096:
                    self._unsuppressed_pending.add(pair)
        return True

    def _resolve_coarse_tick_locked(self):
        if not stage3d_perf_fast_path_enabled():
            return None
        m = _get_maker_mod()
        if (m.check_open_tick_bps is not m._ORIG_CHECK_OPEN_TICK_BPS
                or m.max_open_tick_bps is not m._ORIG_MAX_OPEN_TICK_BPS):
            return None
        raw_env = os.environ.get('CROSSEX_MAX_OPEN_TICK_BPS', '')
        if raw_env != self._coarse_tick_env:
            try:
                parsed = m.max_open_tick_bps()
            except Exception:
                parsed = None
            new_cap = parsed if (parsed is not None and parsed > 0) else None
            old_cap = self._coarse_tick_cap
            if old_cap is not None and (new_cap is None or new_cap > old_cap):
                self._global_relax_gen += 1
            self._coarse_tick_env = raw_env
            self._coarse_tick_cap = new_cap
            self._coarse_tick_map = None
        cap = self._coarse_tick_cap
        if cap is None:
            return None
        cmap = self._coarse_tick_map
        if cmap is None:
            # 阶段 3D.1：按 market_key 预计算平铺 dict[str, float]（仅含正阈值），热路径彻底零 4-tuple/getattr。
            cmap = {}
            for mk, inst in self._instruments.items():
                thr = _compute_coarse_bid_hi(inst, cap)
                if thr > 0.0:
                    cmap[mk] = thr
            self._coarse_tick_map = cmap
        return cmap

    def _expire_floors_locked(self, key, now):
        meta = self._key_floor_meta.get(key)
        if meta is None:
            return False
        wall_hi, mono, fx, wall_lo = meta
        if wall_lo <= now < wall_hi and time.monotonic() < mono and (fx is None or fx == self._fx_version):
            return False
        expired = [pair for pair, *_ in self._edges.get(key, ())
                   if pair in self._pair_floors and not self._valid_floor(self._pair_floors[pair], now, self._fx_version)]
        if expired and stage3d_perf_fast_path_enabled():
            for pair in expired:
                row = self._pair_floors.get(pair)
                if row is not None and len(row) > 10:
                    self._invalidated_floors.setdefault(pair, row)
        self._remove_floors_locked(expired)
        return bool(expired)

    @staticmethod
    def _resolve_batch_validator(sup_validator_fn, sup_owner):
        if (stage3c_perf_fast_path_enabled() and sup_owner is not None
                and getattr(sup_validator_fn, '__self__', None) is sup_owner
                and getattr(sup_validator_fn, '__func__', None)
                is getattr(type(sup_owner), '_stage3_suppression_validator', None)
                and '_stage3_suppression_validator' not in vars(sup_owner)):
            maker = getattr(sup_owner, '_make_stage3_batch_validator', None)
            if maker is not None:
                return maker()
        return sup_validator_fn

    def has_expired_floor(self, key, now):
        s3c_fast = stage3c_perf_fast_path_enabled()
        with self._lock:
            drained = self._drain_stale_locked()
            expired = self._expire_floors_locked(key, now)
            s3_fast = stage3_perf_fast_path_enabled()
            sup_expired = self._expire_suppressions_locked(key, now) if s3_fast else False
            if drained or expired or sup_expired or not s3c_fast:
                return drained or expired or sup_expired
            sup_pairs = self._suppressed_by_key.get(key)
            if not sup_pairs:
                return False
            sup_snap = [(p, self._suppressed[p]) for p in sup_pairs if p in self._suppressed]
            sup_active_fn = self._suppression_active_fn
            sup_validator_fn = self._suppression_validator_fn
            sup_owner = self._suppression_owner
        if sup_active_fn is not None and not sup_active_fn():
            return True
        if sup_validator_fn is None:
            return False
        val_fn = self._resolve_batch_validator(sup_validator_fn, sup_owner)
        failed = []
        for pair, sup in sup_snap:
            if not val_fn(pair, sup, now):
                failed.append((pair, sup))
        if not failed:
            return False
        with self._lock:
            for pair, old_sup in failed:
                if self._suppressed.get(pair) is old_sup:
                    self._pop_suppressed_locked(pair)
                    self._touch_pair_locked(pair)
        return True

    def filter_skippable_keys(self, skip_checks, now):
        """阶段 3C WP-6 批量跳过预检：单次锁判地板/活跃/抑制过期，含活跃抑制键强制跑零锁校验（P0-2）。"""
        if not skip_checks:
            return set()
        must_eval = set()
        sup_to_validate = {}
        with self._lock:
            drained = self._drain_stale_locked()
            if drained:
                return {k for k, _ in skip_checks}
            s3_fast = stage3_perf_fast_path_enabled()
            mono_now = time.monotonic() if (s3_fast and self._suppressed) else None
            for key, require_no_active in skip_checks:
                if require_no_active and self._active_by_key.get(key):
                    must_eval.add(key)
                    continue
                expired = self._expire_floors_locked(key, now)
                sup_expired = self._expire_suppressions_locked(key, now, mono_now) if s3_fast else False
                if expired or sup_expired:
                    must_eval.add(key)
                    continue
                if s3_fast:
                    sup_pairs = self._suppressed_by_key.get(key)
                    if sup_pairs:
                        sup_to_validate[key] = [
                            (p, self._suppressed[p]) for p in sup_pairs if p in self._suppressed
                        ]
            if not sup_to_validate:
                return must_eval
            sup_active_fn = self._suppression_active_fn
            sup_validator_fn = self._suppression_validator_fn
            sup_owner = self._suppression_owner
        if sup_active_fn is not None and not sup_active_fn():
            must_eval.update(sup_to_validate)
            return must_eval
        if sup_validator_fn is None:
            return must_eval
        val_fn = self._resolve_batch_validator(sup_validator_fn, sup_owner)
        failed = []
        for key, pair_list in sup_to_validate.items():
            for pair, sup in pair_list:
                if not val_fn(pair, sup, now):
                    must_eval.add(key)
                    failed.append((pair, sup))
        if failed:
            with self._lock:
                for pair, old_sup in failed:
                    if self._suppressed.get(pair) is old_sup:
                        self._pop_suppressed_locked(pair)
                        self._touch_pair_locked(pair)
        return must_eval

    def _touch_pair_locked(self, pair):
        self._pair_activity_gen[pair] = self._pair_activity_gen.get(pair, 0) + 1

    def floor_edges_with_ref(self):
        with self._lock:
            return self._edges, [
                (pair, legs) for key, adj in self._edges.items()
                for pair, legs, _, _ in adj if pair[0] == key
            ]

    def set_pair_floors(self, floors, *, read_books=None, now=None, fx_version=None, current=None):
        return self._replace_floors(floors, None, read_books, now, fx_version, current)

    def floor_delta_probe(self, now, mono_now, horizon=2.5, expected_pairs=None):
        """阶段 3C WP-8A 只读探针：检测待失效、已过期或临期地板，不消费 _stale_floors。"""
        with self._lock:
            global_dirty = False
            stale_keys = set()
            for item in self._stale_floors:
                if item is None:
                    global_dirty = True
                else:
                    stale_keys.update(item)
            dirty_pairs = set(self._invalidated_floors)
            fx = self._fx_version
            wall_cut = now + horizon
            mono_cut = mono_now + horizon
            floors = self._pair_floors
            for pair, row in floors.items():
                if (not self._valid_floor_at(row, now, fx, mono_now)
                        or row[2] <= wall_cut or row[8] <= mono_cut):
                    dirty_pairs.add(pair)
            if expected_pairs:
                missing = expected_pairs - floors.keys()
                if missing:
                    dirty_pairs.update(missing)
            return global_dirty, stale_keys, dirty_pairs, self._edges, fx, self._floor_seq

    def patch_pair_floors(self, updates, *, pairs=None, read_books=None, now=None, fx_version=None, current=None):
        """阶段 3C WP-8A 差量更新地板：仅重算目标边及其关联键的 _key_floor_meta，绝不干扰其余无关边。"""
        now = time.time() if now is None else now
        enabled = os.environ.get('CROSSEX_OPTW_P4B_FAST_PATH', '1') != '0'
        target_pairs = set(updates) if pairs is None else set(pairs)
        relaxed = []
        drained_sups = []
        with self._lock:
            self._drain_stale_locked(unsuppressed_out=drained_sups)
            if self._unsuppressed_pending:
                for p_pend in self._unsuppressed_pending:
                    if (p_pend not in self._suppressed
                            and p_pend[0] in self._instruments and p_pend[1] in self._instruments):
                        drained_sups.append(p_pend)
                self._unsuppressed_pending.clear()
            if current is not None and not current():
                return False
            graph, fx = self._edges, self._fx_version
            if not enabled:
                if self._pair_floors:
                    self._pair_floors = {}
                    self._hard_blocked_pairs = frozenset()
                    self._key_floor_meta = {}
                    self._bounds_cache.clear()
                    self._floor_seq += 1
                    self._global_relax_gen += 1
            else:
                old = self._pair_floors
                updated = None
                touched_keys = set()
                mono_now = time.monotonic()
                for pair in target_pairs:
                    legs = None
                    for epair, elegs, _, _ in graph.get(pair[0], ()):
                        if epair == pair:
                            legs = elegs
                            break
                    if legs is None:
                        continue
                    prior = old.get(pair)
                    invalidated = self._invalidated_floors.pop(pair, None)
                    prior = prior or invalidated
                    prior_valid = self._valid_floor_at(prior, now, fx, mono_now)
                    before = prior[0] if prior_valid else self.enter
                    before_ext = (prior[10] if len(prior) > 10 else None) if prior_valid else None
                    s3d_fast = stage3d_perf_fast_path_enabled()
                    after, expires, cross, version, ext = _parse_floor_input(
                        updates.get(pair), legs, self.enter, fx, fx_version, now, s3d_fast,
                    )
                    if after != before or ext != before_ext or (prior and after == self.enter and ext is None):
                        self._floor_seq += 1
                    new_row = None
                    if after > self.enter or ext is not None:
                        ver = prior[3] if (prior and before == after and before_ext == ext) else self._floor_seq
                        if ver == self._floor_seq:
                            self._floor_seq += 1
                        # 阶段 3D.1：保持 row[0]=after 的 10 元组契约不变，将 fast_guard (row[6]/row[7]) 安全抬升至 min(ext.e0, ext.e1, ext.e2)。
                        guard_enter = min(ext.e0, ext.e1, ext.e2) if (s3d_fast and ext is not None and not ext.hard_blocked) else after
                        _, guard, safe = self._build_enter_guard(guard_enter)
                        mono_expires = mono_now + (expires - now)
                        if prior and expires <= prior[2]:
                            mono_expires = min(prior[8], mono_expires)
                        if ext is not None:
                            new_row = (after, after - (self.enter - self.exit), expires,
                                       ver, cross, version, guard, safe, mono_expires, now, ext)
                        else:
                            new_row = (after, after - (self.enter - self.exit), expires,
                                       ver, cross, version, guard, safe, mono_expires, now)
                    if new_row != old.get(pair):
                        if updated is None:
                            updated = old.copy()
                        if new_row is not None:
                            updated[pair] = new_row
                        else:
                            updated.pop(pair, None)
                        touched_keys.add(pair[0])
                        touched_keys.add(pair[1])
                    if s3d_fast and (after > self.enter or ext is not None):
                        self._prune_tightened_floor_locked(pair, after, ext)
                    if _floor_got_looser(prior, after, ext):
                        self._bounds_cache.pop(pair, None)
                        self._bump_key_relax_locked(pair)
                        relaxed.append((pair, self._crossings.get(pair), self._pair_activity_gen.get(pair, 0)))
                if updated is not None:
                    self._pair_floors = updated
                    self._hard_blocked_pairs = frozenset(
                        p for p, r in updated.items() if len(r) > 10 and r[10].hard_blocked
                    )
                    self._index_floors_for_keys_locked(touched_keys)
            if drained_sups:
                relaxed_pairs = {p for p, _, _ in relaxed}
                for pair in drained_sups:
                    if pair not in relaxed_pairs:
                        relaxed_pairs.add(pair)
                        relaxed.append((pair, self._crossings.get(pair), self._pair_activity_gen.get(pair, 0)))
            published = self._pair_floors if enabled else None
            reader = read_books or self._reader
        if reader and (enabled or drained_sups):
            for pair, crossing, generation in relaxed:
                self.update(pair[0], now, reader, now, _relaxed=(pair, graph, fx, published, crossing, generation))
        return True

    def clear_pair_floors(self, pairs=None, *, read_books=None, now=None):
        return self._replace_floors({}, None if pairs is None else set(pairs), read_books, now, None)

    def _replace_floors(self, floors, remove, reader, now, fx_version, current=None):
        now = time.time() if now is None else now
        enabled = os.environ.get('CROSSEX_OPTW_P4B_FAST_PATH', '1') != '0'
        relaxed = []
        drained_sups = []
        with self._lock:
            self._drain_stale_locked(unsuppressed_out=drained_sups)
            if self._unsuppressed_pending:
                for p_pend in self._unsuppressed_pending:
                    if (p_pend not in self._suppressed
                            and p_pend[0] in self._instruments and p_pend[1] in self._instruments):
                        drained_sups.append(p_pend)
                self._unsuppressed_pending.clear()
            if current is not None and not current():
                return False
            graph, fx = self._edges, self._fx_version
            old = self._pair_floors
            updated = {}
            for key, adj in graph.items():
                for pair, legs, _, _ in adj:
                    if pair[0] != key:
                        continue
                    prior = old.get(pair)
                    if remove is not None and pair not in remove and enabled:
                        if prior and self._valid_floor(prior, now, fx):
                            updated[pair] = prior
                        elif prior:
                            self._floor_seq += 1
                            self._bounds_cache.pop(pair, None)
                            self._bump_key_relax_locked(pair)
                            relaxed.append((pair, self._crossings.get(pair), self._pair_activity_gen.get(pair, 0)))
                        continue
                    invalidated = self._invalidated_floors.pop(pair, None)
                    prior = prior or invalidated
                    prior_valid = self._valid_floor(prior, now, fx)
                    before = prior[0] if prior_valid else self.enter
                    before_ext = (prior[10] if len(prior) > 10 else None) if prior_valid else None
                    s3d_fast = stage3d_perf_fast_path_enabled()
                    after, expires, cross, version, ext = _parse_floor_input(
                        floors.get(pair) if enabled else None, legs, self.enter, fx, fx_version, now, s3d_fast,
                    )
                    if after != before or ext != before_ext or (prior and after == self.enter and ext is None):
                        self._floor_seq += 1
                    if after > self.enter or ext is not None:
                        ver = prior[3] if (prior and before == after and before_ext == ext) else self._floor_seq
                        if ver == self._floor_seq:
                            # Reserve a distinct fallback version for expiry or FX invalidation.
                            self._floor_seq += 1
                        guard_enter = min(ext.e0, ext.e1, ext.e2) if (s3d_fast and ext is not None and not ext.hard_blocked) else after
                        _, guard, safe = self._build_enter_guard(guard_enter)
                        mono_expires = time.monotonic() + (expires - now)
                        if prior and expires <= prior[2]:
                            mono_expires = min(prior[8], mono_expires)
                        if ext is not None:
                            updated[pair] = (after, after - (self.enter - self.exit), expires,
                                             ver, cross, version, guard, safe, mono_expires, now, ext)
                        else:
                            updated[pair] = (after, after - (self.enter - self.exit), expires,
                                             ver, cross, version, guard, safe, mono_expires, now)
                    if s3d_fast and (after > self.enter or ext is not None):
                        self._prune_tightened_floor_locked(pair, after, ext)
                    if _floor_got_looser(prior, after, ext):
                        self._bounds_cache.pop(pair, None)
                        self._bump_key_relax_locked(pair)
                        relaxed.append((pair, self._crossings.get(pair), self._pair_activity_gen.get(pair, 0)))
            if old != updated:
                self._pair_floors = updated
                self._hard_blocked_pairs = frozenset(
                    p for p, r in updated.items() if len(r) > 10 and r[10].hard_blocked
                )
                self._index_floors_locked()
            if drained_sups:
                relaxed_pairs = {p for p, _, _ in relaxed}
                for pair in drained_sups:
                    if pair not in relaxed_pairs:
                        relaxed_pairs.add(pair)
                        relaxed.append((pair, self._crossings.get(pair), self._pair_activity_gen.get(pair, 0)))
            published = self._pair_floors if enabled else None
            reader = reader or self._reader
        if reader and (enabled or drained_sups):
            for pair, crossing, generation in relaxed:
                self.update(pair[0], now, reader, now, _relaxed=(pair, graph, fx, published, crossing, generation))
        return True

    def _prune_tightened_floor_locked(self, pair, after, ext):
        """地板变严（hard_blocked、分腿门槛上调或持续区间扩大）时清理残留 _crossings/_pending，防 debounce 误吞新突破及吐出被禁旧候选。"""
        if ext is not None and ext.hard_blocked:
            had_p = self._pending.pop(pair, None) is not None
            had_c = self._crossings.pop(pair, None) is not None
            if had_p or had_c:
                self._untrack_pair_locked(pair)
            return
        removed = False
        old_c = self._crossings.get(pair)
        if old_c is not None and _bounds_blocked_by_floor(old_c.bounds, after, ext):
            self._crossings.pop(pair, None)
            removed = True
        old_p = self._pending.get(pair)
        if old_p is not None and _bounds_blocked_by_floor(old_p.bounds, after, ext):
            self._pending.pop(pair, None)
            removed = True
        if removed and pair not in self._crossings and pair not in self._pending:
            self._untrack_pair_locked(pair)

    def _pair_uses_fx_coin(self, pair, coin=None):
        buy_inst = self._instruments.get(pair[0])
        sell_inst = self._instruments.get(pair[1])
        if buy_inst is None or sell_inst is None:
            return False
        bq, sq = buy_inst.spec.quote, sell_inst.spec.quote
        if bq == sq:
            return False
        if coin is None:
            return True
        return bq == coin or sq == coin

    def clear_fx_bounds(self, coin=None):
        with self._lock:
            if coin is None:
                self._fx_bounds.clear()
            else:
                self._fx_bounds.pop(coin, None)
            self._fx_bounds_ro = dict(self._fx_bounds)
            self._fx_version += 1
            self._bounds_cache = {}
            for pair in self._pair_activity_gen:
                if self._pair_uses_fx_coin(pair, coin):
                    self._touch_pair_locked(pair)
            stale_pairs = [
                pair for pair in (self._pending.keys() | self._crossings.keys())
                if self._pair_uses_fx_coin(pair, coin)
            ]
            for pair in stale_pairs:
                self._pending.pop(pair, None)
                self._crossings.pop(pair, None)
                self._untrack_pair_locked(pair)

    def _fx_multiplier(self, buy_inst, sell_inst, now, fx_snap):
        """返回异币价差系数 (L_sell / H_buy)；同币对（含 USDC↔USDC）返回 1.0，缺失或过期返回 None。"""
        bq, sq = buy_inst.spec.quote, sell_inst.spec.quote
        if bq == sq:
            return 1.0
        if bq == "USDT" and sq == "USDC":
            entry = fx_snap.get("USDC")
            if entry is None or now > entry[2]:
                return None
            return math.nextafter(entry[0], math.inf)
        if bq == "USDC" and sq == "USDT":
            entry = fx_snap.get("USDC")
            if entry is None or now > entry[2]:
                return None
            return math.nextafter(1.0 / entry[1], math.inf)
        return None

    def allowed_edges_snapshot(self):
        with self._lock:
            return self._allowed_edges, self._allowed_edges_version

    def allows(self, buy, sell):
        """统一边准入判定：始终强制硬边界不变量，白名单存在时再校验边集合。"""
        if not _hard_edge_invariants(buy, sell):
            return False
        with self._lock:
            allowed = self._allowed_edges
        if allowed is not None:
            return (buy.market.key, sell.market.key) in allowed
        return bool(self.compatible(buy, sell))

    def set_allowed_edges(self, edges):
        """原子更新带版本的允许边集合；非法更新 fail-closed 切为空白名单防旧边残留，传 None 恢复 compatible 回调。"""
        if edges is None:
            normalized = None
        else:
            items = []
            try:
                for entry in edges:
                    if not isinstance(entry, (tuple, list)) or len(entry) != 2:
                        raise ValueError("invalid_allowed_edges")
                    a, b = entry
                    if not isinstance(a, str) or not isinstance(b, str):
                        raise ValueError("invalid_allowed_edges")
                    if a != b and a.split("|", 1)[0] != b.split("|", 1)[0]:
                        items.append((a, b))
            except Exception:
                with self._lock:
                    self._allowed_edges = frozenset()
                    self._allowed_edges_version += 1
                raise ValueError("invalid_allowed_edges") from None
            normalized = frozenset(items)
        with self._lock:
            if normalized == self._allowed_edges:
                return self._allowed_edges_version, False
            self._allowed_edges = normalized
            self._allowed_edges_version += 1
            return self._allowed_edges_version, True

    def compile(self, instruments, read_books=None, *, hedge_view=None, check_books=None, topology_version=None):
        """在接收循环外编译有向邻接表。仅允许当前最新版本发布，防并发乱序回写旧边。"""
        with self._lock:
            allowed_edges = self._allowed_edges
            edge_ver = self._allowed_edges_version
        groups, edges = defaultdict(list), defaultdict(list)
        pairs = set()
        for inst in instruments:
            groups[inst.base].append(inst)
        for members in groups.values():
            ticks = {i.market.key: Fraction(i.tick) / Fraction(i.multiplier) for i in members}
            for buy in members:
                for sell in members:
                    if buy is not sell:
                        bk, sk = buy.market.key, sell.market.key
                        if allowed_edges is not None:
                            ok = _hard_edge_invariants(buy, sell) and (bk, sk) in allowed_edges
                        else:
                            ok = _hard_edge_invariants(buy, sell) and bool(self.compatible(buy, sell))
                        if ok:
                            edge = ((bk, sk), (buy, sell), ticks[bk], ticks[sk])
                            pairs.add((bk, sk))
                            edges[bk].append(edge)
                            edges[sk].append(edge)
        peers = {k: frozenset({k, *(p[0] if p[1] == k else p[1] for p, _, _, _ in adj)})
                 for k, adj in edges.items()}
        with self._lock:
            if edge_ver != self._allowed_edges_version:
                return False
            if topology_version is not None:
                candidate_ver = (edge_ver, topology_version)
                if candidate_ver < self._published_compile_version:
                    return False
                self._published_compile_version = candidate_ver
                self._versioned_mode = True
            else:
                if self._versioned_mode:
                    return False
                self._published_compile_version = (edge_ver, self._published_compile_version[1])
            self._pair_activity_gen = {pair: self._pair_activity_gen.get(pair, 0) + 1 for pair in pairs}
            self._remove_floors_locked(self._pair_floors.keys() - pairs)
            self._invalidated_floors = {p: row for p, row in self._invalidated_floors.items() if p in pairs}
            self._unsuppressed_pending.intersection_update(pairs)
            self._global_relax_gen += 1
            self._edges = edges
            self._peers = peers
            old_instruments = self._instruments
            new_instruments = {i.market.key: i for group in groups.values() for i in group}
            self._align_cache = {}
            self._top_cache = {}
            self._top_bytes_cache = {}
            self._bounds_cache = {}
            self._coarse_tick_map = None
            self._instruments = new_instruments
            self._reader = read_books
            self._checker = check_books
            self._hedge_view = hedge_view
            compile_relaxed = []
            if self._suppressed:
                changed_keys = {
                    k for k in (old_instruments.keys() | new_instruments.keys())
                    if old_instruments.get(k) != new_instruments.get(k)
                }
                for pair in tuple(self._suppressed):
                    if pair not in pairs:
                        self._pop_suppressed_locked(pair)
                    elif pair[0] in changed_keys or pair[1] in changed_keys:
                        self._pop_suppressed_locked(pair)
                        compile_relaxed.append((pair, self._crossings.get(pair), self._pair_activity_gen.get(pair, 0)))
            # 修改某个合约的规格时，其余有向边保留首次越线时间和队列位置。
            for table in (self._crossings, self._pending):
                for pair in table.keys() - pairs:
                    del table[pair]
            active_by_key = {}
            for pair in self._crossings.keys() | self._pending.keys():
                active_by_key.setdefault(pair[0], set()).add(pair)
                active_by_key.setdefault(pair[1], set()).add(pair)
            self._active_by_key = active_by_key
            self._active_ver += 1
            compile_graph = self._edges
            compile_fx = self._fx_version
            compile_floors = self._pair_floors
            compile_reader = self._reader
        if compile_relaxed and compile_reader and stage3_perf_fast_path_enabled():
            now_at = time.time()
            for pair, crossing, generation in compile_relaxed:
                self.update(pair[0], now_at, compile_reader, now_at,
                            _relaxed=(pair, compile_graph, compile_fx, compile_floors, crossing, generation))

    def _track_pair_locked(self, pair):
        for k in pair:
            bucket = self._active_by_key.get(k)
            if bucket is None:
                self._active_by_key[k] = {pair}
            else:
                bucket.add(pair)
        self._active_ver += 1

    def _untrack_pair_locked(self, pair):
        for k in pair:
            bucket = self._active_by_key.get(k)
            if bucket is not None:
                bucket.discard(pair)
                if not bucket:
                    del self._active_by_key[k]

    def has_active(self, key):
        with self._lock:
            return bool(self._active_by_key.get(key))

    def has_market(self, key) -> bool:
        with self._lock:
            return key in self._instruments

    def peer_keys(self, key):
        return self._peers.get(key, ())

    def peer_snapshot(self, key):
        with self._lock:
            return self._edges, self._peers.get(key, ()), self.max_skew_ms

    def peer_snapshots(self, keys):
        """单次持锁批量读取多键邻接 peer 与图版本，消除每键重复抢 bus._lock。"""
        with self._lock:
            edges = self._edges
            peers_tbl = self._peers
            skew = self.max_skew_ms
            peers_by_key = {}
            for k in keys:
                p = peers_tbl.get(k)
                if p:
                    peers_by_key[k] = p
            return edges, skew, peers_by_key

    def clear_key(self, key):
        with self._lock:
            for pair, _, _, _ in self._edges.get(key, ()):
                self._touch_pair_locked(pair)
                self._pending.pop(pair, None)
                self._crossings.pop(pair, None)
                self._untrack_pair_locked(pair)
            bucket = self._suppressed_by_key.get(key)
            if bucket:
                for pair in tuple(bucket):
                    self._pop_suppressed_locked(pair)
                    self._touch_pair_locked(pair)

    def register_hedge(self, market_key, side=None, *, max_age=1.0, limit_price=None, remaining_qty=None):
        """side 为对冲方向；省略时买卖两侧均受监控。传 None 注销。"""
        if side not in (None, "buy", "sell"):
            raise ValueError("invalid_hedge_side")
        if not (math.isfinite(max_age) and max_age > 0):
            raise ValueError("invalid_hedge_age")
        with self._lock:
            prev_key = self._hedge_key
            if market_key != self._hedge_key:
                self._hedge_fault = False
                self._hedge_integrity_fault = False
                self._hedge_adverse_fault = False
            self._hedge_key, self._hedge_side = market_key, side
            if limit_price is None and remaining_qty is None:
                self._hedge_limit = self._hedge_quantity = None
            else:
                multiplier = Fraction(self._instruments[market_key].multiplier)
                self._hedge_limit = Fraction(limit_price) * multiplier
                self._hedge_quantity = Fraction(remaining_qty) / multiplier
            self._hedge_max_age = max_age
            view = self._hedge_view(market_key) if market_key is not None and self._hedge_view else None
            now_at = time.time()
            fresh = fresh_book(view, now_at, self._hedge_max_age)
            adverse = fresh and not self._hedge_depth_ok(view)
            self._hedge_valid = fresh and not adverse
            invalid = market_key is not None and self._hedge_limit is not None and not self._hedge_valid
            if invalid:
                self._urgent = True
                if adverse:
                    self._hedge_adverse_fault = True
                    self._hedge_fault = True
            hedge_cb = self._on_hedge_change if market_key != prev_key else None
        if hedge_cb is not None:
            try:
                hedge_cb(market_key)
            except Exception:
                pass
        if invalid:
            self.hub.notify("maker_urgent")

    def _hedge_depth_ok(self, view):
        if self._hedge_limit is None:
            return True
        buy = self._hedge_side == 'buy'
        levels = view.asks if buy else view.bids
        return sum(q for p, q in levels if (p <= self._hedge_limit if buy else p >= self._hedge_limit)) >= self._hedge_quantity

    def _hedge_available(self, view, now):
        if not fresh_book(view, now, self._hedge_max_age):
            return False
        return self._hedge_depth_ok(view)

    def _lost_freshness(self, view, now):
        previous = self._hedge_valid
        fresh = fresh_book(view, now, self._hedge_max_age)
        adverse = fresh and not self._hedge_depth_ok(view)
        self._hedge_valid = fresh and not adverse
        lost = (previous and not self._hedge_valid) or adverse
        if adverse:
            self._hedge_adverse_fault = True
            self._hedge_fault = True
        return lost

    def hedge_timestamp_fault(self, key, exchange_at):
        with self._lock:
            return key == self._hedge_key and not 0 <= time.time() - exchange_at <= self._hedge_max_age

    def check_hedge(self, now):
        if self._hedge_key is None or self._hedge_view is None:
            return
        with self._lock:
            if self._hedge_key is None or self._hedge_view is None:
                return
            if not self._lost_freshness(self._hedge_view(self._hedge_key), now):
                return
            self._urgent = True
        self.hub.notify("maker_urgent")

    @property
    def maker_urgent(self):
        with self._lock:
            return self._urgent

    def hedge_fault(self, key):
        with self._lock:
            return self._hedge_key == key and self._hedge_fault

    def hedge_fault_flags(self, key) -> tuple[bool, bool]:
        """返回 (integrity_fault, adverse_fault)，仅对当前注册的对冲腿为真。"""
        with self._lock:
            if self._hedge_key != key:
                return False, False
            integrity = self._hedge_integrity_fault or (self._hedge_fault and not self._hedge_adverse_fault)
            return integrity, self._hedge_adverse_fault

    def unregister_hedge_snapshot(self, key) -> tuple[bool, bool]:
        """单锁原子读取指定对冲腿故障标志并仅在 key 匹配时注销监控；key 不匹配时绝不触碰当前注册并按完整性故障 fail-closed 返回。"""
        with self._lock:
            if self._hedge_key is None:
                return False, False
            if self._hedge_key != key:
                return True, False
            integrity = self._hedge_integrity_fault or (self._hedge_fault and not self._hedge_adverse_fault)
            adverse = self._hedge_adverse_fault
            self._hedge_key = None
            self._hedge_side = None
            self._hedge_limit = self._hedge_quantity = None
            self._hedge_valid = False
            self._hedge_fault = False
            self._hedge_integrity_fault = False
            self._hedge_adverse_fault = False
            hedge_cb = self._on_hedge_change
        if hedge_cb is not None:
            try:
                hedge_cb(None)
            except Exception:
                pass
        return integrity, adverse

    def take_maker_urgent(self):
        with self._lock:
            urgent, self._urgent = self._urgent, False
            return urgent

    def invalidate(self, keys):
        """keys 支持 O(1) 成员查询，包括整个分片的市场字典。"""
        with self._lock:
            for key in keys:
                for pair, *_ in self._edges.get(key, ()):
                    self._touch_pair_locked(pair)
                bucket = self._suppressed_by_key.get(key)
                if bucket:
                    for pair in tuple(bucket):
                        self._pop_suppressed_locked(pair)
                        self._touch_pair_locked(pair)
            if self._hedge_key is None or self._hedge_key not in keys:
                return
            self._hedge_valid = False
            self._hedge_integrity_fault = True
            self._hedge_fault = self._urgent = True
        self.hub.notify("maker_urgent")

    def check_top(self, key, old, new, now):
        hedge_key = self._hedge_key
        if hedge_key is None or key != hedge_key:
            return
        with self._lock:
            if key != self._hedge_key:
                return
            # The previous view was in use until publication, even when both
            # updates have the same top and no periodic check ran in between.
            # 仅陈旧间隔触发 urgent 唤醒复核，不锁死 adverse fault；真实价格/深度击穿由 _lost_freshness 锁死。
            lost = self._hedge_valid and not fresh_book(old, now, self._hedge_max_age)
            lost |= self._lost_freshness(new, now)
            if old is not None:
                old_bid, old_ask = old.bids[0], old.asks[0]
                bid, ask = new.bids[0], new.asks[0]
                worse_bid = bid[0] < old_bid[0] or (bid[0] == old_bid[0] and bid[1] < old_bid[1])
                worse_ask = ask[0] > old_ask[0] or (ask[0] == old_ask[0] and ask[1] < old_ask[1])
                lost |= (self._hedge_side != "buy" and worse_bid) or (self._hedge_side != "sell" and worse_ask)
            if not lost:
                return
            self._urgent = True
        self.hub.notify("maker_urgent")

    @staticmethod
    def _build_enter_guard(enter):
        if math.isfinite(enter) and enter >= 0.0:
            enter_safe = 1.0 + enter
            for _ in range(4):
                enter_safe = math.nextafter(enter_safe, -math.inf)
            return (enter, True, enter_safe)
        return (enter, False, -math.inf)

    @staticmethod
    def _compute_market_top(inst, raw_bid, raw_ask, qm, tick):
        if qm == "1" or inst.multiplier == 1:
            c_bid, c_ask = raw_bid, raw_ask
        else:
            m = Fraction(inst.multiplier)
            c_bid = Fraction(raw_bid) / m
            c_ask = Fraction(raw_ask) / m
        if getattr(inst, 'price_grid_kind', None):
            maker_bid = _project_maker_common(inst, raw_bid, tick, upward=False, native=True)
            if maker_bid is None:
                mb_pos, mb_lo = True, 0.0
            else:
                mb_pos = maker_bid > 0
                if mb_pos:
                    try:
                        mb_f = float(maker_bid)
                    except OverflowError:
                        mb_lo = None
                    else:
                        mb_lo = math.nextafter(mb_f, 0.0) if math.isfinite(mb_f) else None
                else:
                    mb_lo = 0.0
            maker_ask = _project_maker_common(inst, raw_ask, tick, upward=True, native=True)
            if maker_ask is None:
                ma_hi = math.inf
            else:
                try:
                    ma_f = float(maker_ask)
                except OverflowError:
                    ma_hi = None
                else:
                    ma_hi = math.nextafter(ma_f, math.inf) if math.isfinite(ma_f) else None
        else:
            maker_bid = _align_tick(c_bid, tick, upward=False)
            mb_pos = maker_bid > 0
            if mb_pos:
                try:
                    mb_f = float(maker_bid)
                except OverflowError:
                    mb_lo = None
                else:
                    mb_lo = math.nextafter(mb_f, 0.0) if math.isfinite(mb_f) else None
            else:
                mb_lo = 0.0
            maker_ask = _align_tick(c_ask, tick, upward=True)
            try:
                ma_f = float(maker_ask)
            except OverflowError:
                ma_hi = None
            else:
                ma_hi = math.nextafter(ma_f, math.inf) if math.isfinite(ma_f) else None
        try:
            bf = float(c_bid)
        except OverflowError:
            bid_hi = bid_lo = None
        else:
            if math.isfinite(bf):
                bid_hi = math.nextafter(bf, math.inf)
                bid_lo = math.nextafter(bf, 0.0)
            else:
                bid_hi = bid_lo = None
        try:
            af = float(c_ask)
        except OverflowError:
            ask_lo = ask_hi = None
        else:
            if math.isfinite(af):
                ask_lo = math.nextafter(af, 0.0)
                ask_hi = math.nextafter(af, math.inf)
            else:
                ask_lo = ask_hi = None
        return (raw_bid, raw_ask, qm, tick, bid_hi, ask_lo, mb_pos, mb_lo, ma_hi, bid_lo, ask_hi)

    @classmethod
    def _compute_market_top_from_bytes(cls, inst, raw_bid_b, raw_ask_b, tick):
        """按顶档原始 ASCII 字节解析并严格校验有限正值，保留原 Decimal.as_integer_ratio() 精确 _align_tick。"""
        try:
            raw_bid = Decimal(raw_bid_b.decode('ascii'))
            raw_ask = Decimal(raw_ask_b.decode('ascii'))
        except (InvalidOperation, UnicodeDecodeError, ValueError, AttributeError):
            return None
        if not (raw_bid.is_finite() and raw_bid > 0 and raw_ask.is_finite() and raw_ask > 0):
            return None
        res = cls._compute_market_top(inst, raw_bid, raw_ask, inst.quantity_multiplier, tick)
        return (inst, raw_bid_b, raw_ask_b, tick, res[4], res[5], res[6], res[7], res[8], res[9], res[10])

    def update_batch(self, items, read_books, fast_snap, token_factory):
        """阶段 3C WP-6 批量评估：单批进/出锁 + 单次批级 env_fp/sup_active_fn + 零锁抑制校验。

        返回 (had_active_by_key, fx_ver, fx_exp_seq, saw_missing_fx_keys, relax_map)；若图并发变更返回 (None, 0, 0, set(), {})。
        """
        if not items:
            return {}, self._fx_version, self._fx_expiry_seq, set(), {}
        if fast_snap is None or token_factory is None:
            raise ValueError("fast_snap_and_token_factory_required")
        _inf = math.inf
        _isfinite = math.isfinite
        _nextafter = math.nextafter
        max_skew_ms = self.max_skew_ms
        enter_default = self.enter
        guard = self._enter_guard_cache
        if guard[0] != enter_default:
            guard = self._build_enter_guard(enter_default)
            self._enter_guard_cache = guard
        enabled = os.environ.get('CROSSEX_OPTW_P4B_FAST_PATH', '1') != '0'
        s3_fast = stage3_perf_fast_path_enabled()
        s3d_fast = stage3d_perf_fast_path_enabled()
        sup_active_fn = self._suppression_active_fn
        sup_validator_fn = self._suppression_validator_fn
        sup_owner = self._suppression_owner

        # 批入口单次持锁：排空待失效队列、处理地板过期、标记 pair 活跃代际并一次快照图/地板/FX/抑制/松弛代号。
        with self._lock:
            self._drain_stale_locked()
            coarse_map = self._resolve_coarse_tick_locked() if s3d_fast else None
            graph = self._edges
            floors = self._pair_floors if enabled else None
            hard_blocked_pairs = self._hard_blocked_pairs if (s3d_fast and enabled) else ()
            floor_seq = self._floor_seq if enabled else 0
            top_cache = self._top_cache
            top_bytes_cache = self._top_bytes_cache
            bounds_cache = self._bounds_cache
            fx_snap = self._fx_bounds_ro if s3_fast else (dict(self._fx_bounds) if self._fx_bounds else {})
            fx_ver = self._fx_version
            fx_exp_seq = self._fx_expiry_seq
            start_ver = self._active_ver
            start_g_relax = self._global_relax_gen
            relax_dict = self._key_relax_gen
            has_any_sup = False
            any_active = False
            all_active = True
            key_meta = []
            for key, received_at, now, depth_changed, changed in items:
                self._expire_floors_locked(key, now)
                adj = graph.get(key, ())
                for pair, *_ in adj:
                    self._touch_pair_locked(pair)
                if not adj:
                    continue
                active_for_key = bool(self._active_by_key.get(key))
                if active_for_key:
                    any_active = True
                else:
                    all_active = False
                sup_pairs = self._suppressed_by_key.get(key) if s3_fast else None
                if sup_pairs:
                    sup_snap = {p: self._suppressed[p] for p in sup_pairs if p in self._suppressed}
                    if sup_snap:
                        has_any_sup = True
                    else:
                        sup_snap = None
                else:
                    sup_snap = None
                key_meta.append((
                    key, received_at, now, depth_changed, changed, adj, active_for_key, sup_snap,
                    relax_dict.get(key, 0),
                ))

        if not key_meta:
            return {}, fx_ver, fx_exp_seq, set(), {}

        # 仅当本批存在活跃抑制键时才调用 1 次 sup_active_fn 与构造 1 次批级校验器（绝不跨批永久缓存）。
        sup_active = False
        batch_val_fn = None
        if has_any_sup:
            sup_active = (sup_active_fn is None or bool(sup_active_fn()))
            if sup_active and sup_validator_fn is not None:
                batch_val_fn = self._resolve_batch_validator(sup_validator_fn, sup_owner)

        skew_valid = _isfinite(max_skew_ms) and max_skew_ms > 0
        mono_now = time.monotonic()
        local_top = {}
        _compute_top = self._compute_market_top
        _compute_top_bytes = self._compute_market_top_from_bytes
        _valid_floor_at = self._valid_floor_at
        snap_get = fast_snap.get
        local_get = local_top.get
        top_get = top_cache.get
        top_b_get = top_bytes_cache.get
        bounds_get = bounds_cache.get
        coarse_get = coarse_map.get if coarse_map else None

        batch_outcomes = []  # (key, received_at, now, depth_changed, changed, outcomes)
        sup_expired = {}
        saw_missing_fx = False
        saw_missing_fx_keys = set()
        has_any_outcome = False

        for key, received_at, now, depth_changed, changed, adj, active_for_key, sup_snap, _start_kr in key_meta:
            eff_sup_snap = sup_snap if sup_active else None
            outcomes = []
            for pair, legs, buy_tick, sell_tick in adj:
                row = floors.get(pair) if floors else None
                floor_valid = bool(_valid_floor_at(row, now, fx_ver, mono_now))
                if floor_valid:
                    enter, use_fast_guard, enter_safe = row[0], row[6], row[7]
                else:
                    enter, use_fast_guard, enter_safe = guard
                bk, sk = pair
                if not skew_valid:
                    if active_for_key:
                        outcomes.append((pair, None, None, None))
                    continue
                sa = snap_get(bk)
                sb = snap_get(sk)
                if sa is None or sb is None:
                    if active_for_key:
                        outcomes.append((pair, None, None, None))
                    continue
                a_inst, b_inst = legs
                if ((sa[0] is not a_inst and sa[0] != a_inst)
                        or (sb[0] is not b_inst and sb[0] != b_inst)
                        or abs(sa[4] - sb[4]) > max_skew_ms):
                    if active_for_key:
                        outcomes.append((pair, None, None, None))
                    continue
                if eff_sup_snap is not None and pair in eff_sup_snap:
                    sup = eff_sup_snap[pair]
                    if (sup.epochs == (sa[2], sb[2])
                            and sup.min_wall <= now < sup.until_wall
                            and mono_now < sup.until_mono
                            and (batch_val_fn is None or batch_val_fn(pair, sup, now))):
                        if active_for_key:
                            outcomes.append((pair, _SUPPRESSED_SKIP, None, None))
                        continue
                    sup_expired[pair] = sup
                if hard_blocked_pairs and floor_valid and pair in hard_blocked_pairs:
                    if active_for_key:
                        outcomes.append((pair, _FLOOR_BLOCKED_SKIP, None, None))
                    continue
                bt = local_get(bk)
                if bt is None:
                    b_inst_s, b_view = sa[0], sa[1]
                    rb_b = getattr(b_view, 'raw_top_bid_px', None) if s3_fast else None
                    ra_b = getattr(b_view, 'raw_top_ask_px', None) if s3_fast else None
                    if rb_b is not None and ra_b is not None:
                        tc = top_b_get(bk)
                        if (tc is not None and tc[0] is b_inst_s
                                and tc[1] == rb_b and tc[2] == ra_b and tc[3] is buy_tick):
                            bt = tc
                        else:
                            bt = _compute_top_bytes(b_inst_s, rb_b, ra_b, buy_tick)
                            if bt is None:
                                bt = _INVALID_TOP
                            else:
                                top_bytes_cache[bk] = bt
                    else:
                        raw_bid, raw_ask = b_view.bids[0][0], b_view.asks[0][0]
                        qm = b_inst_s.quantity_multiplier
                        tc = top_get(bk)
                        if (tc is not None
                                and (tc[0] is raw_bid or tc[0] == raw_bid)
                                and (tc[1] is raw_ask or tc[1] == raw_ask)
                                and tc[2] == qm and tc[3] is buy_tick):
                            bt = tc
                        else:
                            bt = _compute_top(b_inst_s, raw_bid, raw_ask, qm, buy_tick)
                            top_cache[bk] = bt
                    local_top[bk] = bt
                if bt is _INVALID_TOP:
                    if active_for_key:
                        outcomes.append((pair, None, None, None))
                    continue
                st = local_get(sk)
                if st is None:
                    s_inst_s, s_view = sb[0], sb[1]
                    rb_b = getattr(s_view, 'raw_top_bid_px', None) if s3_fast else None
                    ra_b = getattr(s_view, 'raw_top_ask_px', None) if s3_fast else None
                    if rb_b is not None and ra_b is not None:
                        tc = top_b_get(sk)
                        if (tc is not None and tc[0] is s_inst_s
                                and tc[1] == rb_b and tc[2] == ra_b and tc[3] is sell_tick):
                            st = tc
                        else:
                            st = _compute_top_bytes(s_inst_s, rb_b, ra_b, sell_tick)
                            if st is None:
                                st = _INVALID_TOP
                            else:
                                top_bytes_cache[sk] = st
                    else:
                        raw_bid, raw_ask = s_view.bids[0][0], s_view.asks[0][0]
                        qm = s_inst_s.quantity_multiplier
                        tc = top_get(sk)
                        if (tc is not None
                                and (tc[0] is raw_bid or tc[0] == raw_bid)
                                and (tc[1] is raw_ask or tc[1] == raw_ask)
                                and tc[2] == qm and tc[3] is sell_tick):
                            st = tc
                        else:
                            st = _compute_top(s_inst_s, raw_bid, raw_ask, qm, sell_tick)
                            top_cache[sk] = st
                    local_top[sk] = st
                if st is _INVALID_TOP:
                    if active_for_key:
                        outcomes.append((pair, None, None, None))
                    continue
                if s3_fast and a_inst.spec.quote == b_inst.spec.quote:
                    fx_mult = 1.0
                else:
                    fx_mult = self._fx_multiplier(a_inst, b_inst, now, fx_snap)
                    if fx_mult is None:
                        saw_missing_fx = True
                        saw_missing_fx_keys.add(key)
                        if active_for_key:
                            outcomes.append((pair, None, None, None))
                        continue
                bc = bounds_get(pair)
                if bc is not None and bc[0] is bt and bc[1] is st and bc[4] == fx_mult:
                    if not active_for_key and (bc[3] < enter or (use_fast_guard and 1.0 + bc[3] < enter_safe)):
                        continue
                    bounds = bc[2]
                    b0_lo = bc[5]
                else:
                    mb_pos, mb_lo, buy_ask_lo = bt[6], bt[7], bt[5]
                    sell_bid_hi, ma_hi = st[4], st[8]
                    if (mb_pos and mb_lo is None) or ma_hi is None or sell_bid_hi is None or buy_ask_lo is None:
                        raise OverflowError("float_overflow")
                    if fx_mult != 1.0:
                        sell_bid_hi = _nextafter(sell_bid_hi * fx_mult, _inf)
                        ma_hi = _nextafter(ma_hi * fx_mult, _inf)
                    if (not active_for_key and use_fast_guard
                            and buy_ask_lo > 0.0 and (not mb_pos or mb_lo > 0.0)):
                        if (sell_bid_hi / buy_ask_lo < enter_safe
                                and (not mb_pos or sell_bid_hi / mb_lo < enter_safe)
                                and ma_hi / buy_ask_lo < enter_safe):
                            continue
                    b0 = _inf if buy_ask_lo <= 0.0 else _nextafter(sell_bid_hi / buy_ask_lo, _inf) - 1.0
                    b1 = (-_inf if not mb_pos else (_inf if mb_lo <= 0.0 else _nextafter(sell_bid_hi / mb_lo, _inf) - 1.0))
                    b2 = _inf if buy_ask_lo <= 0.0 else _nextafter(ma_hi / buy_ask_lo, _inf) - 1.0
                    if fx_mult == 1.0:
                        s_bid_lo, b_ask_hi = st[9], bt[10]
                        b0_lo = (-_inf if (s_bid_lo is None or b_ask_hi is None or b_ask_hi <= 0.0)
                                 else _nextafter(s_bid_lo / b_ask_hi, -_inf) - 1.0)
                    else:
                        b0_lo = None
                    best = b0 if b0 >= b1 else b1
                    if b2 > best:
                        best = b2
                    bounds = (b0, b1, b2)
                    bounds_cache[pair] = (bt, st, bounds, best, fx_mult, b0_lo)
                    if not active_for_key and (best < enter or (use_fast_guard and 1.0 + best < enter_safe)):
                        continue
                if coarse_get is not None:
                    c_buy = coarse_get(bk)
                    if c_buy is not None and bt[4] is not None and bt[4] < c_buy:
                        if active_for_key:
                            outcomes.append((pair, _FLOOR_BLOCKED_SKIP, None, None))
                        continue
                    c_sell = coarse_get(sk)
                    if c_sell is not None and st[4] is not None and st[4] < c_sell:
                        if active_for_key:
                            outcomes.append((pair, _FLOOR_BLOCKED_SKIP, None, None))
                        continue
                ext = row[10] if (s3d_fast and floor_valid and len(row) > 10) else None
                if ext is not None:
                    if (ext.p_lo is not None and fx_mult == 1.0 and b0_lo is not None
                            and ext.p_lo < b0_lo and bounds[0] < ext.p_hi):
                        if active_for_key:
                            outcomes.append((pair, _FLOOR_BLOCKED_SKIP, None, None))
                        continue
                    if not active_for_key and bounds[0] < ext.e0 and bounds[1] < ext.e1 and bounds[2] < ext.e2:
                        continue
                outcomes.append((pair, bounds, (sa, sb),
                                 sa[1].received_at if sa[1].received_at >= sb[1].received_at else sb[1].received_at))
            if outcomes:
                has_any_outcome = True
                batch_outcomes.append((key, received_at, now, depth_changed, changed, outcomes))

        # 无任何候选越线、无活跃对、无过期抑制时，免二次加锁零开销退出（并校验地板/抑制松弛代号未发生并发变更）。
        if not has_any_outcome and not any_active and not sup_expired:
            if graph is not self._edges:
                return None, 0, 0, saw_missing_fx_keys, {}
            relax_unchanged = (
                self._global_relax_gen == start_g_relax
                and all(relax_dict.get(km[0], 0) == km[8] for km in key_meta)
            )
            if (self._active_ver == start_ver
                    and relax_unchanged
                    and not (saw_missing_fx and fx_exp_seq != self._fx_expiry_seq)
                    and (not enabled or floors is self._pair_floors and fx_ver == self._fx_version)):
                return (
                    {km[0]: False for km in key_meta},
                    fx_ver,
                    fx_exp_seq,
                    saw_missing_fx_keys,
                    {km[0]: (start_g_relax, km[8]) for km in key_meta},
                )
            # 发生并发地板/活跃/FX/松弛变更：退回逐 key 完整重评保 100% 语义等价，且不缓存 _eval_state。
            for key, received_at, now, depth_changed, changed, *_ in key_meta:
                self.update(
                    key, received_at, read_books, now,
                    depth_changed=depth_changed, changed=changed,
                    fast_snap=None if (enabled and floors is not self._pair_floors) else fast_snap,
                    token_factory=token_factory,
                )
            with self._lock:
                if graph is not self._edges:
                    return None, 0, 0, saw_missing_fx_keys, {}
                return (
                    {km[0]: bool(self._active_by_key.get(km[0])) for km in key_meta},
                    self._fx_version,
                    self._fx_expiry_seq,
                    saw_missing_fx_keys,
                    {},
                )

        # 批出口单次持锁提交全部 outcomes 与过期抑制。
        notified = False
        need_fallback = False
        floors_changed_race = False
        commit_relax_map = {}
        with self._lock:
            self._drain_stale_locked()
            for km in key_meta:
                self._expire_floors_locked(km[0], km[2])
            if graph is not self._edges:
                return None, 0, 0, saw_missing_fx_keys, {}
            ext_relax_changed = (
                self._global_relax_gen != start_g_relax
                or any(relax_dict.get(km[0], 0) != km[8] for km in key_meta)
            )
            if sup_expired:
                for p_exp, old_sup in sup_expired.items():
                    if self._suppressed.get(p_exp) is old_sup:
                        self._pop_suppressed_locked(p_exp)
            if (ext_relax_changed
                    or (enabled and floors is not self._pair_floors)
                    or (saw_missing_fx and fx_exp_seq != self._fx_expiry_seq)
                    or (not all_active and self._active_ver != start_ver)):
                need_fallback = True
                floors_changed_race = enabled and floors is not self._pair_floors
            else:
                fx_changed = self._fx_version != fx_ver
                mono_commit = time.monotonic()
                for key, received_at, now, depth_changed, changed, outcomes in batch_outcomes:
                    for pair, bounds, tok_or_snap, pair_first in outcomes:
                        if bounds is _SUPPRESSED_SKIP or bounds is _FLOOR_BLOCKED_SKIP:
                            had_p = self._pending.pop(pair, None) is not None
                            if self._crossings.pop(pair, None) is not None or had_p:
                                self._untrack_pair_locked(pair)
                            continue
                        is_cross_quote = self._pair_uses_fx_coin(pair)
                        if is_cross_quote:
                            buy_i = self._instruments.get(pair[0])
                            sell_i = self._instruments.get(pair[1])
                            if (fx_changed or buy_i is None or sell_i is None
                                    or self._fx_multiplier(buy_i, sell_i, now, self._fx_bounds) is None):
                                if self._pending.pop(pair, None) is not None or self._crossings.pop(pair, None) is not None:
                                    self._untrack_pair_locked(pair)
                                continue
                        if bounds is None:
                            had_p = self._pending.pop(pair, None) is not None
                            if self._crossings.pop(pair, None) is not None or had_p:
                                self._untrack_pair_locked(pair)
                            continue
                        b0, b1, b2 = bounds
                        best = b0 if b0 >= b1 else b1
                        if b2 > best:
                            best = b2
                        previous = self._crossings.get(pair)
                        sa, sb = tok_or_snap
                        epochs = (sa[2], sb[2])
                        if sup_active and pair in self._suppressed:
                            cur_sup = self._suppressed[pair]
                            if (cur_sup.epochs == epochs
                                    and cur_sup.min_wall <= now < cur_sup.until_wall
                                    and mono_commit < cur_sup.until_mono):
                                had_p = self._pending.pop(pair, None) is not None
                                if self._crossings.pop(pair, None) is not None or had_p:
                                    self._untrack_pair_locked(pair)
                                continue
                            self._pop_suppressed_locked(pair)
                        row = floors.get(pair) if floors else None
                        if _valid_floor_at(row, now, fx_ver, mono_commit):
                            enter_lvl, exit_level, version = row[0], row[1], row[3]
                            ext_c = row[10] if (s3d_fast and len(row) > 10) else None
                        else:
                            enter_lvl, exit_level, version = self.enter, self.exit, floor_seq
                            ext_c = None
                        if ext_c is not None:
                            if ext_c.hard_blocked:
                                had_p = self._pending.pop(pair, None) is not None
                                if self._crossings.pop(pair, None) is not None or had_p:
                                    self._untrack_pair_locked(pair)
                                continue
                            hyst = self.enter - self.exit
                            if previous and (previous.epochs != epochs or (
                                    b0 < ext_c.e0 - hyst and b1 < ext_c.e1 - hyst and b2 < ext_c.e2 - hyst)):
                                self._crossings.pop(pair)
                                self._pending.pop(pair, None)
                                self._untrack_pair_locked(pair)
                                previous = None
                            if b0 < ext_c.e0 and b1 < ext_c.e1 and b2 < ext_c.e2:
                                if self._pending.pop(pair, None) is not None and pair not in self._crossings:
                                    self._untrack_pair_locked(pair)
                                continue
                        else:
                            if previous and (previous.epochs != epochs or best < exit_level):
                                self._crossings.pop(pair)
                                self._pending.pop(pair, None)
                                self._untrack_pair_locked(pair)
                                previous = None
                            if best < enter_lvl:
                                if self._pending.pop(pair, None) is not None and pair not in self._crossings:
                                    self._untrack_pair_locked(pair)
                                continue
                        if previous and not changed:
                            continue
                        if previous and pair not in self._pending and not depth_changed:
                            pb = previous.bounds
                            if max(abs(pb[0] - b0), abs(pb[1] - b1), abs(pb[2] - b2)) < self.debounce:
                                continue
                        first = previous.first_seen_at if previous else pair_first
                        queued = self._pending.get(pair)
                        pushed_at = time.time()
                        enqueued_at = queued.enqueued_at if queued else pushed_at
                        token = token_factory(epochs, (sa[1].received_at, sb[1].received_at), (sa[3], sb[3]))
                        candidate = Candidate(*pair, first, received_at, enqueued_at, bounds, token, pushed_at, version)
                        self._crossings[pair] = _Crossing(epochs, first, bounds, token.revisions, token.received_at)
                        if queued is None and len(self._pending) == self.capacity:
                            evicted, _ = self._pending.popitem(last=False)
                            if evicted not in self._crossings:
                                self._untrack_pair_locked(evicted)
                        self._pending[pair] = candidate
                        if previous is None and queued is None:
                            self._track_pair_locked(pair)
                        notified = True
                had_active_map = {km[0]: bool(self._active_by_key.get(km[0])) for km in key_meta}
                commit_fx_ver = self._fx_version
                commit_fx_exp_seq = self._fx_expiry_seq
                end_g_relax = self._global_relax_gen
                commit_relax_map = {km[0]: (end_g_relax, relax_dict.get(km[0], 0)) for km in key_meta}

        if need_fallback:
            for key, received_at, now, depth_changed, changed, *_ in key_meta:
                self.update(
                    key, received_at, read_books, now,
                    depth_changed=depth_changed, changed=changed,
                    fast_snap=None if floors_changed_race else fast_snap,
                    token_factory=token_factory,
                )
            with self._lock:
                if graph is not self._edges:
                    return None, 0, 0, saw_missing_fx_keys, {}
                return (
                    {km[0]: bool(self._active_by_key.get(km[0])) for km in key_meta},
                    self._fx_version,
                    self._fx_expiry_seq,
                    saw_missing_fx_keys,
                    {},
                )
        if notified:
            self.hub.notify("candidate")
        return had_active_map, commit_fx_ver, commit_fx_exp_seq, saw_missing_fx_keys, commit_relax_map

    def update(self, key, received_at, read_books, now, *, depth_changed=True, changed=True,
               fast_snap=None, token_factory=None, _relaxed=None):
        """相邻边逐对取同一读锁快照；绝不持总线锁调用盘口读接口。"""
        if fast_snap is not None and token_factory is None:
            raise ValueError("token_factory_required")
        _inf = math.inf
        _isfinite = math.isfinite
        _nextafter = math.nextafter
        max_skew_ms = self.max_skew_ms
        enter = self.enter
        guard = self._enter_guard_cache
        if guard[0] != enter:
            guard = self._build_enter_guard(enter)
            self._enter_guard_cache = guard
        enabled = os.environ.get('CROSSEX_OPTW_P4B_FAST_PATH', '1') != '0'
        s3_fast = stage3_perf_fast_path_enabled()
        s3d_fast = stage3d_perf_fast_path_enabled()
        sup_active_fn = self._suppression_active_fn
        sup_validator_fn = self._suppression_validator_fn
        sup_active = s3_fast and (sup_active_fn is None or bool(sup_active_fn()))
        initial_graph = None
        force_full = False
        while True:
            with self._lock:
                self._drain_stale_locked()
                self._expire_floors_locked(key, now)
                coarse_map = self._resolve_coarse_tick_locked() if s3d_fast else None
                if sup_active:
                    self._expire_suppressions_locked(key, now)
                if initial_graph is None:
                    if not _relaxed:
                        for pair, *_ in self._edges.get(key, ()):
                            self._touch_pair_locked(pair)
                    initial_graph = self._edges
                elif self._edges is not initial_graph:
                    return
                graph = initial_graph
                floors = self._pair_floors if enabled else None
                hard_blocked_pairs = self._hard_blocked_pairs if (s3d_fast and enabled) else ()
                floor_seq = self._floor_seq if enabled else 0
                if _relaxed and (graph is not _relaxed[1] or self._fx_version != _relaxed[2]
                                 or floors is not _relaxed[3]):
                    return
                align_cache = self._align_cache
                top_cache = self._top_cache
                top_bytes_cache = self._top_bytes_cache
                bounds_cache = self._bounds_cache
                fx_snap = self._fx_bounds_ro if s3_fast else (dict(self._fx_bounds) if self._fx_bounds else {})
                fx_ver = self._fx_version
                fx_exp_seq = self._fx_expiry_seq
                active_for_key = True if force_full else bool(self._active_by_key.get(key))
                start_ver = self._active_ver
                sup_pairs = self._suppressed_by_key.get(key) if sup_active else None
                sup_snap = ({p: self._suppressed[p] for p in sup_pairs if p in self._suppressed}
                            if sup_pairs else None)
            adj = graph.get(key, ())
            if not adj:
                return
            outcomes = []
            saw_missing_fx = False
            sup_skipped = {}
            sup_expired = {}
            mono_now = time.monotonic() if sup_snap else 0.0
            coarse_get = coarse_map.get if coarse_map else None
            if fast_snap is not None:
                skew_valid = _isfinite(max_skew_ms) and max_skew_ms > 0
                local_top = {}
                _compute_top = self._compute_market_top
                _compute_top_bytes = self._compute_market_top_from_bytes
                snap_get = fast_snap.get
                local_get = local_top.get
                top_get = top_cache.get
                top_b_get = top_bytes_cache.get
                bounds_get = bounds_cache.get
                for pair, legs, buy_tick, sell_tick in adj:
                    row = floors.get(pair) if floors else None
                    floor_valid = bool(self._valid_floor(row, now, fx_ver))
                    if floor_valid:
                        enter, use_fast_guard, enter_safe = row[0], row[6], row[7]
                    else:
                        enter, use_fast_guard, enter_safe = guard
                    bk, sk = pair
                    if not skew_valid:
                        if active_for_key:
                            outcomes.append((pair, None, None, None))
                        continue
                    sa = snap_get(bk)
                    sb = snap_get(sk)
                    if sa is None or sb is None:
                        if active_for_key:
                            outcomes.append((pair, None, None, None))
                        continue
                    a_inst, b_inst = legs
                    if ((sa[0] is not a_inst and sa[0] != a_inst)
                            or (sb[0] is not b_inst and sb[0] != b_inst)
                            or abs(sa[4] - sb[4]) > max_skew_ms):
                        if active_for_key:
                            outcomes.append((pair, None, None, None))
                        continue
                    if sup_snap is not None and pair in sup_snap:
                        sup = sup_snap[pair]
                        if (sup.epochs == (sa[2], sb[2])
                                and sup.min_wall <= now < sup.until_wall
                                and mono_now < sup.until_mono
                                and (sup_validator_fn is None or sup_validator_fn(pair, sup, now))):
                            sup_skipped[pair] = sup
                            if active_for_key:
                                outcomes.append((pair, _SUPPRESSED_SKIP, None, None))
                            continue
                        sup_expired[pair] = sup
                    if hard_blocked_pairs and floor_valid and pair in hard_blocked_pairs:
                        if active_for_key:
                            outcomes.append((pair, _FLOOR_BLOCKED_SKIP, None, None))
                        continue
                    bt = local_get(bk)
                    if bt is None:
                        b_inst_s, b_view = sa[0], sa[1]
                        rb_b = getattr(b_view, 'raw_top_bid_px', None) if s3_fast else None
                        ra_b = getattr(b_view, 'raw_top_ask_px', None) if s3_fast else None
                        if rb_b is not None and ra_b is not None:
                            tc = top_b_get(bk)
                            if (tc is not None and tc[0] is b_inst_s
                                    and tc[1] == rb_b and tc[2] == ra_b and tc[3] is buy_tick):
                                bt = tc
                            else:
                                bt = _compute_top_bytes(b_inst_s, rb_b, ra_b, buy_tick)
                                if bt is None:
                                    bt = _INVALID_TOP
                                else:
                                    top_bytes_cache[bk] = bt
                        else:
                            raw_bid, raw_ask = b_view.bids[0][0], b_view.asks[0][0]
                            qm = b_inst_s.quantity_multiplier
                            tc = top_get(bk)
                            if (tc is not None
                                    and (tc[0] is raw_bid or tc[0] == raw_bid)
                                    and (tc[1] is raw_ask or tc[1] == raw_ask)
                                    and tc[2] == qm and tc[3] is buy_tick):
                                bt = tc
                            else:
                                bt = _compute_top(b_inst_s, raw_bid, raw_ask, qm, buy_tick)
                                top_cache[bk] = bt
                        local_top[bk] = bt
                    if bt is _INVALID_TOP:
                        if active_for_key:
                            outcomes.append((pair, None, None, None))
                        continue
                    st = local_get(sk)
                    if st is None:
                        s_inst_s, s_view = sb[0], sb[1]
                        rb_b = getattr(s_view, 'raw_top_bid_px', None) if s3_fast else None
                        ra_b = getattr(s_view, 'raw_top_ask_px', None) if s3_fast else None
                        if rb_b is not None and ra_b is not None:
                            tc = top_b_get(sk)
                            if (tc is not None and tc[0] is s_inst_s
                                    and tc[1] == rb_b and tc[2] == ra_b and tc[3] is sell_tick):
                                st = tc
                            else:
                                st = _compute_top_bytes(s_inst_s, rb_b, ra_b, sell_tick)
                                if st is None:
                                    st = _INVALID_TOP
                                else:
                                    top_bytes_cache[sk] = st
                        else:
                            raw_bid, raw_ask = s_view.bids[0][0], s_view.asks[0][0]
                            qm = s_inst_s.quantity_multiplier
                            tc = top_get(sk)
                            if (tc is not None
                                    and (tc[0] is raw_bid or tc[0] == raw_bid)
                                    and (tc[1] is raw_ask or tc[1] == raw_ask)
                                    and tc[2] == qm and tc[3] is sell_tick):
                                st = tc
                            else:
                                st = _compute_top(s_inst_s, raw_bid, raw_ask, qm, sell_tick)
                                top_cache[sk] = st
                        local_top[sk] = st
                    if st is _INVALID_TOP:
                        if active_for_key:
                            outcomes.append((pair, None, None, None))
                        continue
                    if s3_fast and a_inst.spec.quote == b_inst.spec.quote:
                        fx_mult = 1.0
                    else:
                        fx_mult = self._fx_multiplier(a_inst, b_inst, now, fx_snap)
                        if fx_mult is None:
                            saw_missing_fx = True
                            if active_for_key:
                                outcomes.append((pair, None, None, None))
                            continue
                    bc = bounds_get(pair)
                    if bc is not None and bc[0] is bt and bc[1] is st and bc[4] == fx_mult:
                        if not active_for_key and (bc[3] < enter or (use_fast_guard and 1.0 + bc[3] < enter_safe)):
                            continue
                        bounds = bc[2]
                        b0_lo = bc[5]
                    else:
                        mb_pos, mb_lo, buy_ask_lo = bt[6], bt[7], bt[5]
                        sell_bid_hi, ma_hi = st[4], st[8]
                        if (mb_pos and mb_lo is None) or ma_hi is None or sell_bid_hi is None or buy_ask_lo is None:
                            raise OverflowError("float_overflow")
                        if fx_mult != 1.0:
                            sell_bid_hi = _nextafter(sell_bid_hi * fx_mult, _inf)
                            ma_hi = _nextafter(ma_hi * fx_mult, _inf)
                        if (not active_for_key and use_fast_guard
                                and buy_ask_lo > 0.0 and (not mb_pos or mb_lo > 0.0)):
                            if (sell_bid_hi / buy_ask_lo < enter_safe
                                    and (not mb_pos or sell_bid_hi / mb_lo < enter_safe)
                                    and ma_hi / buy_ask_lo < enter_safe):
                                continue
                        b0 = _inf if buy_ask_lo <= 0.0 else _nextafter(sell_bid_hi / buy_ask_lo, _inf) - 1.0
                        b1 = (-_inf if not mb_pos else (_inf if mb_lo <= 0.0 else _nextafter(sell_bid_hi / mb_lo, _inf) - 1.0))
                        b2 = _inf if buy_ask_lo <= 0.0 else _nextafter(ma_hi / buy_ask_lo, _inf) - 1.0
                        if fx_mult == 1.0:
                            s_bid_lo, b_ask_hi = st[9], bt[10]
                            b0_lo = (-_inf if (s_bid_lo is None or b_ask_hi is None or b_ask_hi <= 0.0)
                                     else _nextafter(s_bid_lo / b_ask_hi, -_inf) - 1.0)
                        else:
                            b0_lo = None
                        best = b0 if b0 >= b1 else b1
                        if b2 > best:
                            best = b2
                        bounds = (b0, b1, b2)
                        bounds_cache[pair] = (bt, st, bounds, best, fx_mult, b0_lo)
                        if not active_for_key and (best < enter or (use_fast_guard and 1.0 + best < enter_safe)):
                            continue
                    if coarse_get is not None:
                        c_buy = coarse_get(bk)
                        if c_buy is not None and bt[4] is not None and bt[4] < c_buy:
                            if active_for_key:
                                outcomes.append((pair, _FLOOR_BLOCKED_SKIP, None, None))
                            continue
                        c_sell = coarse_get(sk)
                        if c_sell is not None and st[4] is not None and st[4] < c_sell:
                            if active_for_key:
                                outcomes.append((pair, _FLOOR_BLOCKED_SKIP, None, None))
                            continue
                    ext = row[10] if (s3d_fast and floor_valid and len(row) > 10) else None
                    if ext is not None:
                        if (ext.p_lo is not None and fx_mult == 1.0 and b0_lo is not None
                                and ext.p_lo < b0_lo and bounds[0] < ext.p_hi):
                            if active_for_key:
                                outcomes.append((pair, _FLOOR_BLOCKED_SKIP, None, None))
                            continue
                        if not active_for_key and bounds[0] < ext.e0 and bounds[1] < ext.e1 and bounds[2] < ext.e2:
                            continue
                    outcomes.append((pair, bounds, (sa, sb),
                                     sa[1].received_at if sa[1].received_at >= sb[1].received_at else sb[1].received_at))
                if not outcomes and not active_for_key and not sup_expired:
                    if graph is not self._edges or (
                            self._active_ver == start_ver
                            and not (saw_missing_fx and fx_exp_seq != self._fx_expiry_seq)
                            and (not enabled or floors is self._pair_floors and fx_ver == self._fx_version)):
                        return
                    force_full = True
                    if enabled and floors is not self._pair_floors:
                        fast_snap, read_books = None, self._reader or read_books
                    continue
            else:
                for pair, legs, buy_tick, sell_tick in adj:
                    if _relaxed and pair != _relaxed[0]:
                        continue
                    row = floors.get(pair) if floors else None
                    ext = (row[10] if (s3d_fast and len(row) > 10) else None) if self._valid_floor(row, now, fx_ver) else None
                    if ext is not None and ext.hard_blocked:
                        outcomes.append((pair, _FLOOR_BLOCKED_SKIP, None, None))
                        continue
                    fx_mult = self._fx_multiplier(legs[0], legs[1], now, fx_snap)
                    if fx_mult is None:
                        saw_missing_fx = True
                        outcomes.append((pair, None, None, None))
                        continue
                    books, token = read_books(legs, now, max_skew_ms=max_skew_ms)
                    if books is None:
                        outcomes.append((pair, None, None, None))
                        continue
                    if sup_snap is not None and pair in sup_snap:
                        sup = sup_snap[pair]
                        if (sup.epochs == token.epochs
                                and sup.min_wall <= now < sup.until_wall
                                and mono_now < sup.until_mono
                                and (sup_validator_fn is None or sup_validator_fn(pair, sup, now))):
                            sup_skipped[pair] = sup
                            outcomes.append((pair, _SUPPRESSED_SKIP, None, None))
                            continue
                        sup_expired[pair] = sup
                    buy, sell = books
                    buy_bid_px = buy.bids[0][0]
                    b_pg = getattr(legs[0], 'price_grid_kind', None)
                    bk_key = (pair[0], False, (b_pg, getattr(legs[0], 'sz_decimals', None), legs[0].multiplier)) if b_pg else (pair[0], False)
                    cached = align_cache.get(bk_key)
                    if cached is not None and (cached[0] is buy_bid_px or cached[0] == buy_bid_px) and cached[1] is buy_tick:
                        mb_pos, mb_lo = cached[2], cached[3]
                    else:
                        if b_pg:
                            maker_bid = _project_maker_common(legs[0], buy_bid_px, buy_tick, upward=False, native=False)
                            if maker_bid is None:
                                mb_pos, mb_lo = True, 0.0
                            else:
                                mb_pos = maker_bid > 0
                                if mb_pos:
                                    mb_f = float(maker_bid)
                                    if not _isfinite(mb_f):
                                        raise OverflowError("float_overflow")
                                    mb_lo = _nextafter(mb_f, 0.0)
                                else:
                                    mb_lo = 0.0
                        else:
                            maker_bid = _align_tick(buy_bid_px, buy_tick, upward=False)
                            mb_pos = maker_bid > 0
                            if mb_pos:
                                mb_f = float(maker_bid)
                                if not _isfinite(mb_f):
                                    raise OverflowError("float_overflow")
                                mb_lo = _nextafter(mb_f, 0.0)
                            else:
                                mb_lo = 0.0
                        align_cache[bk_key] = (buy_bid_px, buy_tick, mb_pos, mb_lo)
                    sell_ask_px = sell.asks[0][0]
                    s_pg = getattr(legs[1], 'price_grid_kind', None)
                    sk_key = (pair[1], True, (s_pg, getattr(legs[1], 'sz_decimals', None), legs[1].multiplier)) if s_pg else (pair[1], True)
                    cached = align_cache.get(sk_key)
                    if cached is not None and (cached[0] is sell_ask_px or cached[0] == sell_ask_px) and cached[1] is sell_tick:
                        ma_hi = cached[2]
                    else:
                        if s_pg:
                            maker_ask = _project_maker_common(legs[1], sell_ask_px, sell_tick, upward=True, native=False)
                            if maker_ask is None:
                                ma_hi = _inf
                            else:
                                ma_f = float(maker_ask)
                                if not _isfinite(ma_f):
                                    raise OverflowError("float_overflow")
                                ma_hi = _nextafter(ma_f, _inf)
                        else:
                            maker_ask = _align_tick(sell_ask_px, sell_tick, upward=True)
                            ma_f = float(maker_ask)
                            if not _isfinite(ma_f):
                                raise OverflowError("float_overflow")
                            ma_hi = _nextafter(ma_f, _inf)
                        align_cache[sk_key] = (sell_ask_px, sell_tick, ma_hi)
                    sf = float(sell.bids[0][0])
                    bf = float(buy.asks[0][0])
                    if not (_isfinite(sf) and _isfinite(bf)):
                        raise OverflowError("float_overflow")
                    if coarse_get is not None:
                        c_buy = coarse_get(pair[0])
                        c_sell = coarse_get(pair[1])
                        if c_buy is not None or c_sell is not None:
                            buy_bid_f = float(buy_bid_px)
                            if _isfinite(buy_bid_f):
                                if ((c_buy is not None and _nextafter(buy_bid_f, _inf) < c_buy)
                                        or (c_sell is not None and _nextafter(sf, _inf) < c_sell)):
                                    outcomes.append((pair, _FLOOR_BLOCKED_SKIP, None, None))
                                    continue
                    sell_bid_hi = _nextafter(sf, _inf)
                    buy_ask_lo = _nextafter(bf, 0.0)
                    if fx_mult != 1.0:
                        sell_bid_hi = _nextafter(sell_bid_hi * fx_mult, _inf)
                        ma_hi = _nextafter(ma_hi * fx_mult, _inf)
                    b0 = _inf if buy_ask_lo <= 0.0 else _nextafter(sell_bid_hi / buy_ask_lo, _inf) - 1.0
                    b1 = (-_inf if not mb_pos else (_inf if mb_lo <= 0.0 else _nextafter(sell_bid_hi / mb_lo, _inf) - 1.0))
                    b2 = _inf if buy_ask_lo <= 0.0 else _nextafter(ma_hi / buy_ask_lo, _inf) - 1.0
                    if ext is not None and ext.p_lo is not None and fx_mult == 1.0:
                        sell_bid_lo = _nextafter(sf, 0.0)
                        buy_ask_hi = _nextafter(bf, _inf)
                        b0_lo = -_inf if buy_ask_hi <= 0.0 else _nextafter(sell_bid_lo / buy_ask_hi, -_inf) - 1.0
                        if ext.p_lo < b0_lo and b0 < ext.p_hi:
                            outcomes.append((pair, _FLOOR_BLOCKED_SKIP, None, None))
                            continue
                    outcomes.append((pair, (b0, b1, b2), token, max(buy.received_at, sell.received_at)))
            notified = False
            with self._lock:
                self._drain_stale_locked()
                self._expire_floors_locked(key, now)
                if sup_expired:
                    for p_exp, old_sup in sup_expired.items():
                        if self._suppressed.get(p_exp) is old_sup:
                            self._pop_suppressed_locked(p_exp)
                if graph is not self._edges:
                    return
                if enabled and floors is not self._pair_floors:
                    if _relaxed:
                        return
                    force_full = True
                    fast_snap, read_books = None, self._reader or read_books
                    continue
                if _relaxed and fx_ver != self._fx_version:
                    return
                if saw_missing_fx and fx_exp_seq != self._fx_expiry_seq:
                    force_full = True
                    continue
                if fast_snap is not None and not active_for_key and self._active_ver != start_ver:
                    force_full = True
                    continue
                fx_changed = self._fx_version != fx_ver
                mono_commit = time.monotonic() if (sup_active and self._suppressed) else 0.0
                for pair, bounds, tok_or_snap, pair_first in outcomes:
                    if bounds is _SUPPRESSED_SKIP or bounds is _FLOOR_BLOCKED_SKIP:
                        had_p = self._pending.pop(pair, None) is not None
                        if self._crossings.pop(pair, None) is not None or had_p:
                            self._untrack_pair_locked(pair)
                        continue
                    if _relaxed:
                        crossing = self._crossings.get(pair)
                        if crossing is not _relaxed[4] or self._pair_activity_gen.get(pair, 0) != _relaxed[5]:
                            continue
                        queued = self._pending.get(pair)
                        if tok_or_snap is not None and any(
                            self._newer_book(existing, tok_or_snap)
                            for existing in (crossing, queued.token if queued else None) if existing is not None
                        ):
                            continue
                    is_cross_quote = self._pair_uses_fx_coin(pair)
                    if is_cross_quote:
                        buy_i = self._instruments.get(pair[0])
                        sell_i = self._instruments.get(pair[1])
                        if (fx_changed or buy_i is None or sell_i is None
                                or self._fx_multiplier(buy_i, sell_i, now, self._fx_bounds) is None):
                            if self._pending.pop(pair, None) is not None or self._crossings.pop(pair, None) is not None:
                                self._untrack_pair_locked(pair)
                            continue
                    if bounds is None:
                        had_p = self._pending.pop(pair, None) is not None
                        if self._crossings.pop(pair, None) is not None or had_p:
                            self._untrack_pair_locked(pair)
                        continue
                    b0, b1, b2 = bounds
                    best = b0 if b0 >= b1 else b1
                    if b2 > best:
                        best = b2
                    previous = self._crossings.get(pair)
                    if fast_snap is not None:
                        sa, sb = tok_or_snap
                        epochs = (sa[2], sb[2])
                    else:
                        epochs = tok_or_snap.epochs
                    if sup_active and pair in self._suppressed:
                        cur_sup = self._suppressed[pair]
                        if (cur_sup.epochs == epochs
                                and cur_sup.min_wall <= now < cur_sup.until_wall
                                and mono_commit < cur_sup.until_mono):
                            had_p = self._pending.pop(pair, None) is not None
                            if self._crossings.pop(pair, None) is not None or had_p:
                                self._untrack_pair_locked(pair)
                            continue
                        self._pop_suppressed_locked(pair)
                    row = floors.get(pair) if floors else None
                    if self._valid_floor(row, now, fx_ver):
                        enter, exit_level, version = row[0], row[1], row[3]
                        ext_c = row[10] if (s3d_fast and len(row) > 10) else None
                    else:
                        enter, exit_level, version = self.enter, self.exit, floor_seq
                        ext_c = None
                    if ext_c is not None:
                        if ext_c.hard_blocked:
                            had_p = self._pending.pop(pair, None) is not None
                            if self._crossings.pop(pair, None) is not None or had_p:
                                self._untrack_pair_locked(pair)
                            continue
                        hyst = self.enter - self.exit
                        if previous and (previous.epochs != epochs or (
                                b0 < ext_c.e0 - hyst and b1 < ext_c.e1 - hyst and b2 < ext_c.e2 - hyst)):
                            self._crossings.pop(pair)
                            self._pending.pop(pair, None)
                            self._untrack_pair_locked(pair)
                            previous = None
                        if b0 < ext_c.e0 and b1 < ext_c.e1 and b2 < ext_c.e2:
                            if self._pending.pop(pair, None) is not None and pair not in self._crossings:
                                self._untrack_pair_locked(pair)
                            continue
                    else:
                        if previous and (previous.epochs != epochs or best < exit_level):
                            self._crossings.pop(pair)
                            self._pending.pop(pair, None)
                            self._untrack_pair_locked(pair)
                            previous = None
                        if best < enter:
                            if self._pending.pop(pair, None) is not None and pair not in self._crossings:
                                self._untrack_pair_locked(pair)
                            continue
                    if previous and not changed:
                        continue
                    if previous and pair not in self._pending and not depth_changed:
                        pb = previous.bounds
                        if max(abs(pb[0] - b0), abs(pb[1] - b1), abs(pb[2] - b2)) < self.debounce:
                            continue
                    first = previous.first_seen_at if previous else pair_first
                    queued = self._pending.get(pair)
                    pushed_at = time.time()
                    enqueued_at = queued.enqueued_at if queued else pushed_at
                    token = (token_factory(epochs, (sa[1].received_at, sb[1].received_at), (sa[3], sb[3]))
                             if fast_snap is not None else tok_or_snap)
                    candidate = Candidate(*pair, first, received_at, enqueued_at, bounds, token, pushed_at, version)
                    self._crossings[pair] = _Crossing(epochs, first, bounds, token.revisions, token.received_at)
                    if queued is None and len(self._pending) == self.capacity:
                        evicted, _ = self._pending.popitem(last=False)
                        if evicted not in self._crossings:
                            self._untrack_pair_locked(evicted)
                    self._pending[pair] = candidate
                    if previous is None and queued is None:
                        self._track_pair_locked(pair)
                    notified = True
            if notified:
                self.hub.notify("candidate")
            return

    @staticmethod
    def _newer_book(current, incoming):
        return any(old_epoch > epoch or old_epoch == epoch and old_rev > rev or old_at > at
                   for old_epoch, epoch, old_rev, rev, old_at, at in zip(
                       current.epochs, incoming.epochs, current.revisions, incoming.revisions,
                       current.received_at, incoming.received_at))

    def pop(self, now=None):
        """FIFO 取提示，惰性丢弃已经失效的代次及 FX 已撤销/过期的异币候选。实际成交成本由消费者复核。"""
        while True:
            check_at = time.time() if now is None else now
            with self._lock:
                if not self._pending:
                    return None
                pair, item = self._pending.popitem(last=False)
                if pair not in self._crossings:
                    self._untrack_pair_locked(pair)
                if stage3d_perf_fast_path_enabled():
                    frow = self._pair_floors.get(pair)
                    if (frow is not None and len(frow) > 10 and frow[10].hard_blocked
                            and self._valid_floor(frow, check_at, self._fx_version)):
                        if self._crossings.pop(pair, None) is not None:
                            self._untrack_pair_locked(pair)
                        continue
                checker = self._checker or self._reader
                legs = tuple(self._instruments[key] for key in pair)
                if (legs[0].spec.quote != legs[1].spec.quote
                        and self._fx_multiplier(legs[0], legs[1], check_at, self._fx_bounds) is None):
                    if self._crossings.pop(pair, None) is not None:
                        self._untrack_pair_locked(pair)
                    continue
            if checker is None:
                return item
            books, token = checker(legs, check_at, max_skew_ms=self.max_skew_ms)
            if books is not None and token.epochs == item.token.epochs:
                return item


_ORIG_BUS_SET_PAIR_FLOORS = CandidateBus.set_pair_floors
_ORIG_BUS_CHECK_TOP = CandidateBus.check_top
