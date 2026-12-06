"""候选只是协调器复核的提示。挂单对冲腿告警独立于候选队列。"""
from collections import defaultdict, OrderedDict
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
import math
import threading
import time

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


@dataclass(slots=True)
class _Crossing:
    epochs: tuple
    first_seen_at: float
    bounds: tuple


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


def _upper(numerator, denominator):
    # 向外包围两次转换和除法的舍入误差；阈值边界留给 Decimal 精审。
    num_f, den_f = float(numerator), float(denominator)
    if not (math.isfinite(num_f) and math.isfinite(den_f)):
        raise OverflowError("float_overflow")
    high = math.nextafter(num_f, math.inf)
    low = math.nextafter(den_f, 0.0)
    if low <= 0:
        return math.inf
    return math.nextafter(high / low, math.inf) - 1.0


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
        self._bounds_cache = {}
        self._fx_bounds = {}
        self._fx_version = 0
        self._instruments = {}
        self._reader = None
        self._checker = None
        self._hedge_limit = self._hedge_quantity = None
        self._hedge_key = None
        self._hedge_side = None
        self._hedge_view = None
        self._hedge_valid = False
        self._hedge_fault = False
        self._hedge_max_age = 1.0
        self._urgent = False

    def set_fx_bounds(self, coin, lower_bid, upper_ask, expires_at):
        """更新异币候选检测使用的交易级 FX 边界 (L=min bid, H=max ask, expires_at)。"""
        lo, hi, exp = float(lower_bid), float(upper_ask), float(expires_at)
        if not (math.isfinite(lo) and math.isfinite(hi) and math.isfinite(exp) and 0 < lo <= hi):
            raise ValueError("invalid_fx_bounds")
        with self._lock:
            self._fx_bounds[coin] = (lo, hi, exp)
            self._fx_version += 1
            self._bounds_cache = {}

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
            self._fx_version += 1
            self._bounds_cache = {}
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
            self._edges = edges
            self._peers = peers
            self._align_cache = {}
            self._top_cache = {}
            self._bounds_cache = {}
            self._instruments = {i.market.key: i for group in groups.values() for i in group}
            self._reader = read_books
            self._checker = check_books
            self._hedge_view = hedge_view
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

    def peer_keys(self, key):
        return self._peers.get(key, ())

    def peer_snapshot(self, key):
        with self._lock:
            return self._edges, self._peers.get(key, ()), self.max_skew_ms

    def clear_key(self, key):
        with self._lock:
            if not self._pending and not self._crossings:
                return
            for pair, _, _, _ in self._edges.get(key, ()):
                self._pending.pop(pair, None)
                self._crossings.pop(pair, None)
                self._untrack_pair_locked(pair)

    def register_hedge(self, market_key, side=None, *, max_age=1.0, limit_price=None, remaining_qty=None):
        """side 为对冲方向；省略时买卖两侧均受监控。传 None 注销。"""
        if side not in (None, "buy", "sell"):
            raise ValueError("invalid_hedge_side")
        if not (math.isfinite(max_age) and max_age > 0):
            raise ValueError("invalid_hedge_age")
        with self._lock:
            if market_key != self._hedge_key:
                self._hedge_fault = False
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
                    self._hedge_fault = True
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

    def take_maker_urgent(self):
        with self._lock:
            urgent, self._urgent = self._urgent, False
            return urgent

    def invalidate(self, keys):
        """keys 支持 O(1) 成员查询，包括整个分片的市场字典。"""
        with self._lock:
            if self._hedge_key is None or self._hedge_key not in keys:
                return
            self._hedge_valid = False
            self._hedge_fault = self._urgent = True
        self.hub.notify("maker_urgent")

    def check_top(self, key, old, new, now):
        if self._hedge_key is None:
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
            bid_hi = None
        else:
            bid_hi = math.nextafter(bf, math.inf) if math.isfinite(bf) else None
        try:
            af = float(c_ask)
        except OverflowError:
            ask_lo = None
        else:
            ask_lo = math.nextafter(af, 0.0) if math.isfinite(af) else None
        return (raw_bid, raw_ask, qm, tick, bid_hi, ask_lo, mb_pos, mb_lo, ma_hi)

    def update(self, key, received_at, read_books, now, *, depth_changed=True, changed=True,
               fast_snap=None, token_factory=None):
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
        use_fast_guard, enter_safe = guard[1], guard[2]
        initial_graph = None
        force_full = False
        while True:
            with self._lock:
                if initial_graph is None:
                    initial_graph = self._edges
                elif self._edges is not initial_graph:
                    return
                graph = initial_graph
                align_cache = self._align_cache
                top_cache = self._top_cache
                bounds_cache = self._bounds_cache
                fx_snap = dict(self._fx_bounds) if self._fx_bounds else {}
                fx_ver = self._fx_version
                active_for_key = True if force_full else bool(self._active_by_key.get(key))
                start_ver = self._active_ver
            adj = graph.get(key, ())
            if not adj:
                return
            outcomes = []
            if fast_snap is not None:
                skew_valid = _isfinite(max_skew_ms) and max_skew_ms > 0
                local_top = {}
                _compute_top = self._compute_market_top
                snap_get = fast_snap.get
                local_get = local_top.get
                top_get = top_cache.get
                bounds_get = bounds_cache.get
                for pair, legs, buy_tick, sell_tick in adj:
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
                    bt = local_get(bk)
                    if bt is None:
                        b_inst_s, b_view = sa[0], sa[1]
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
                    st = local_get(sk)
                    if st is None:
                        s_inst_s, s_view = sb[0], sb[1]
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
                    fx_mult = self._fx_multiplier(legs[0], legs[1], now, fx_snap)
                    if fx_mult is None:
                        if active_for_key:
                            outcomes.append((pair, None, None, None))
                        continue
                    bc = bounds_get(pair)
                    if bc is not None and bc[0] is bt and bc[1] is st and bc[4] == fx_mult:
                        if not active_for_key and bc[3] < enter:
                            continue
                        bounds = bc[2]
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
                        best = b0 if b0 >= b1 else b1
                        if b2 > best:
                            best = b2
                        bounds = (b0, b1, b2)
                        bounds_cache[pair] = (bt, st, bounds, best, fx_mult)
                        if not active_for_key and best < enter:
                            continue
                    outcomes.append((pair, bounds, (sa, sb),
                                     sa[1].received_at if sa[1].received_at >= sb[1].received_at else sb[1].received_at))
                if not outcomes and not active_for_key:
                    if graph is not self._edges or self._active_ver == start_ver:
                        return
                    force_full = True
                    continue
            else:
                for pair, legs, buy_tick, sell_tick in adj:
                    fx_mult = self._fx_multiplier(legs[0], legs[1], now, fx_snap)
                    if fx_mult is None:
                        outcomes.append((pair, None, None, None))
                        continue
                    books, token = read_books(legs, now, max_skew_ms=max_skew_ms)
                    if books is None:
                        outcomes.append((pair, None, None, None))
                        continue
                    buy, sell = books
                    buy_bid_px = buy.bids[0][0]
                    bk_key = (pair[0], False)
                    cached = align_cache.get(bk_key)
                    if cached is not None and (cached[0] is buy_bid_px or cached[0] == buy_bid_px) and cached[1] is buy_tick:
                        mb_pos, mb_lo = cached[2], cached[3]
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
                    sk_key = (pair[1], True)
                    cached = align_cache.get(sk_key)
                    if cached is not None and (cached[0] is sell_ask_px or cached[0] == sell_ask_px) and cached[1] is sell_tick:
                        ma_hi = cached[2]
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
                    sell_bid_hi = _nextafter(sf, _inf)
                    buy_ask_lo = _nextafter(bf, 0.0)
                    if fx_mult != 1.0:
                        sell_bid_hi = _nextafter(sell_bid_hi * fx_mult, _inf)
                        ma_hi = _nextafter(ma_hi * fx_mult, _inf)
                    b0 = _inf if buy_ask_lo <= 0.0 else _nextafter(sell_bid_hi / buy_ask_lo, _inf) - 1.0
                    b1 = (-_inf if not mb_pos else (_inf if mb_lo <= 0.0 else _nextafter(sell_bid_hi / mb_lo, _inf) - 1.0))
                    b2 = _inf if buy_ask_lo <= 0.0 else _nextafter(ma_hi / buy_ask_lo, _inf) - 1.0
                    outcomes.append((pair, (b0, b1, b2), token, max(buy.received_at, sell.received_at)))
            notified = False
            with self._lock:
                if graph is not self._edges:
                    return
                if fast_snap is not None and not active_for_key and self._active_ver != start_ver:
                    force_full = True
                    continue
                fx_changed = self._fx_version != fx_ver
                for pair, bounds, tok_or_snap, pair_first in outcomes:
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
                    if previous and (previous.epochs != epochs or best < self.exit):
                        self._crossings.pop(pair)
                        self._pending.pop(pair, None)
                        self._untrack_pair_locked(pair)
                        previous = None
                    if best < self.enter:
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
                    candidate = Candidate(*pair, first, received_at, enqueued_at, bounds, token, pushed_at)
                    self._crossings[pair] = _Crossing(epochs, first, bounds)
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
