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


def _compatible(buy, sell):
    # 默认仅接受明确的加密资产身份。人工分类/股票的底层市场由调用方提供配对判定。
    return (buy.market.exchange != sell.market.exchange and buy.base == sell.base
            and buy.spec.quote == sell.spec.quote and buy.category == sell.category == "crypto"
            and not (buy.trading_blocked or sell.trading_blocked)
            and (buy.spec.base == sell.spec.base or
                 (buy.mapping_id is not None and buy.mapping_id == sell.mapping_id)))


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
        self.max_skew_ms = max_skew_ms
        self.compatible = compatible or _compatible
        self._lock = threading.Lock()
        self._pending = OrderedDict()
        self._crossings = {}
        self._edges = {}
        self._peers = {}
        self._align_cache = {}
        self._instruments = {}
        self._reader = None
        self._hedge_limit = self._hedge_quantity = None
        self._hedge_key = None
        self._hedge_side = None
        self._hedge_view = None
        self._hedge_valid = False
        self._hedge_fault = False
        self._hedge_max_age = 1.0
        self._urgent = False

    def compile(self, instruments, read_books=None, *, hedge_view=None):
        """在接收循环外编译有向邻接表。compatible 可注入已批准的配对集合。"""
        groups, edges = defaultdict(list), defaultdict(list)
        pairs = set()
        for inst in instruments:
            groups[inst.base].append(inst)
        for members in groups.values():
            ticks = {i.market.key: Fraction(i.tick) / Fraction(i.multiplier) for i in members}
            for buy in members:
                for sell in members:
                    if buy is not sell and self.compatible(buy, sell):
                        bk, sk = buy.market.key, sell.market.key
                        edge = ((bk, sk), (buy, sell), ticks[bk], ticks[sk])
                        pairs.add((bk, sk))
                        edges[bk].append(edge)
                        edges[sk].append(edge)
        peers = {k: frozenset({k, *(p[0] if p[1] == k else p[1] for p, _, _, _ in adj)})
                 for k, adj in edges.items()}
        with self._lock:
            self._edges = edges
            self._peers = peers
            self._align_cache = {}
            self._instruments = {i.market.key: i for group in groups.values() for i in group}
            self._reader = read_books
            self._hedge_view = hedge_view
            # 修改某个合约的规格时，其余有向边保留首次越线时间和队列位置。
            for table in (self._crossings, self._pending):
                for pair in table.keys() - pairs:
                    del table[pair]

    def peer_keys(self, key):
        return self._peers.get(key, ())

    def clear_key(self, key):
        with self._lock:
            if not self._pending and not self._crossings:
                return
            for pair, _, _, _ in self._edges.get(key, ()):
                self._pending.pop(pair, None)
                self._crossings.pop(pair, None)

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
            self._hedge_valid = self._hedge_available(view, time.time())
            invalid = market_key is not None and self._hedge_limit is not None and not self._hedge_valid
            if invalid:
                self._hedge_fault = self._urgent = True
        if invalid:
            self.hub.notify("maker_urgent")

    def _hedge_available(self, view, now):
        if not fresh_book(view, now, self._hedge_max_age):
            return False
        if self._hedge_limit is None:
            return True
        buy = self._hedge_side == 'buy'
        levels = view.asks if buy else view.bids
        return sum(q for p, q in levels[:5] if (p <= self._hedge_limit if buy else p >= self._hedge_limit)) >= self._hedge_quantity

    def _lost_freshness(self, view, now):
        previous = self._hedge_valid
        self._hedge_valid = self._hedge_available(view, now)
        lost = previous and not self._hedge_valid
        if lost:
            self._hedge_fault = True
        return lost

    def hedge_timestamp_fault(self, key, exchange_at):
        with self._lock:
            return key == self._hedge_key and not 0 <= time.time() - exchange_at <= self._hedge_max_age

    def check_hedge(self, now):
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
            lost = self._hedge_valid and not fresh_book(old, now, self._hedge_max_age)
            if lost:
                self._hedge_fault = True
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

    def update(self, key, received_at, read_books, now, *, depth_changed=True, changed=True):
        """相邻边逐对取同一读锁快照；绝不持总线锁调用盘口读接口。"""
        with self._lock:
            graph = self._edges
            align_cache = self._align_cache
        adj = graph.get(key, ())
        if not adj:
            return
        outcomes = []
        for pair, legs, buy_tick, sell_tick in adj:
            books, token = read_books(legs, now, max_skew_ms=self.max_skew_ms)
            if books is None:
                outcomes.append((pair, None, None, None))
                continue
            buy, sell = books
            buy_bid_px = buy.bids[0][0]
            bk_key = (pair[0], False)
            cached = align_cache.get(bk_key)
            if cached is not None and cached[0] == buy_bid_px and cached[1] is buy_tick:
                maker_bid = cached[2]
            else:
                maker_bid = _align_tick(buy_bid_px, buy_tick, upward=False)
                align_cache[bk_key] = (buy_bid_px, buy_tick, maker_bid)
            sell_ask_px = sell.asks[0][0]
            sk_key = (pair[1], True)
            cached = align_cache.get(sk_key)
            if cached is not None and cached[0] == sell_ask_px and cached[1] is sell_tick:
                maker_ask = cached[2]
            else:
                maker_ask = _align_tick(sell_ask_px, sell_tick, upward=True)
                align_cache[sk_key] = (sell_ask_px, sell_tick, maker_ask)
            sell_bid, buy_ask = sell.bids[0][0], buy.asks[0][0]
            bounds = (_upper(sell_bid, buy_ask),
                      _upper(sell_bid, maker_bid) if maker_bid > 0 else -math.inf,
                      _upper(maker_ask, buy_ask))
            outcomes.append((pair, bounds, token, max(buy.received_at, sell.received_at)))
        notified = False
        with self._lock:
            if graph is not self._edges:
                return
            for pair, bounds, token, pair_first in outcomes:
                if bounds is None:
                    self._pending.pop(pair, None)
                    self._crossings.pop(pair, None)
                    continue
                best = max(bounds)
                previous = self._crossings.get(pair)
                if previous and (previous.epochs != token.epochs or best < self.exit):
                    self._crossings.pop(pair)
                    self._pending.pop(pair, None)
                    previous = None
                if best < self.enter:
                    self._pending.pop(pair, None)
                    continue
                if previous and not changed:
                    continue
                if previous and pair not in self._pending and not depth_changed:
                    if max(abs(x - y) for x, y in zip(previous.bounds, bounds)) < self.debounce:
                        continue
                first = previous.first_seen_at if previous else pair_first
                queued = self._pending.get(pair)
                pushed_at = time.time()
                enqueued_at = queued.enqueued_at if queued else pushed_at
                candidate = Candidate(*pair, first, received_at, enqueued_at, bounds, token, pushed_at)
                self._crossings[pair] = _Crossing(token.epochs, first, bounds)
                if pair not in self._pending and len(self._pending) == self.capacity:
                    self._pending.popitem(last=False)
                self._pending[pair] = candidate
                notified = True
        if notified:
            self.hub.notify("candidate")

    def pop(self, now=None):
        """FIFO 取提示，惰性丢弃已经失效的代次。实际成交成本由消费者复核。"""
        while True:
            with self._lock:
                if not self._pending:
                    return None
                pair, item = self._pending.popitem(last=False)
                reader = self._reader
                legs = tuple(self._instruments[key] for key in pair)
            if reader is None:
                return item
            books, token = reader(legs, time.time() if now is None else now, max_skew_ms=self.max_skew_ms)
            if books is not None and token.epochs == item.token.epochs:
                return item
