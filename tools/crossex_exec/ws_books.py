"""五所公有永续盘口。一个 selector 拥有全部行情连接，一个限时拨号工人隔离阻塞握手。"""
from collections import defaultdict, deque
from contextlib import suppress
from dataclasses import dataclass, field, replace
from decimal import Context, Decimal, InvalidOperation, MIN_ETINY, ROUND_HALF_EVEN, getcontext
from fractions import Fraction
from functools import partial
import heapq
import json
import math
import os
import queue
import selectors
import socket
import threading
import time

from tools.fill_sim.core import Book, dec
from ._parse import decimal_context_key, risk_decimal_context
from .policy import Instrument, validate_spec
from .trigger_bus import CandidateBus, fresh_book
from . import ws_wire


URLS = {
    "binance": "wss://fstream.binance.com/public/stream",
    "aster": "wss://fstream.asterdex.com/stream",
    "okx": "wss://ws.okx.com/ws/v5/public",
    "bitget": "wss://ws.bitget.com/v2/ws/public",
    "gate": "wss://fx-ws.gateio.ws/v4/ws/usdt",
    "bybit": "wss://stream.bybit.com/v5/public/linear",
}
DEX_WS_URLS = {
    "hyperliquid": "wss://api.hyperliquid.xyz/ws",
    "lighter": "wss://mainnet.zklighter.elliot.ai/stream",
}
ALL_URLS = {**URLS, **DEX_WS_URLS}
BINANCE_LIKE = ("binance", "aster")
LEASE_EXCHANGES = frozenset(("binance", "okx", "bybit", "gate", "bitget"))
PER_TOPIC_ACK_EXCHANGES = ("okx", "bitget", "hyperliquid", "lighter")
READ, WRITE = selectors.EVENT_READ, selectors.EVENT_WRITE
FRAME_BUDGET = 32
PONG_TIMEOUT = 5.0
DATA_ERRORS = (KeyError, IndexError, TypeError, ValueError, ArithmeticError, AttributeError)
FEED_ERRORS = (OSError, EOFError, RecursionError) + DATA_ERRORS
ID_BARRIER_EXCHANGES = ("binance", "aster", "bybit", "gate")
_JSON_DECODE = json.JSONDecoder(parse_float=Decimal).decode


def _json(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False)


def _topic(ex, raw, *, market_ids=None):
    if ex in BINANCE_LIKE:
        return raw.lower() + "@depth5@100ms"
    if ex == "gate":
        return "ob." + raw + ".50"
    if ex == "bybit":
        return "orderbook.50." + raw
    if ex == "hyperliquid":
        # 实盘验证 HL 默认 l2Book (fast=false) 节流至 ~6-10s/次导致 1s 新鲜度门禁持续判陈旧；
        # 显式开启 fast=True 推送 5 档 ~500ms/次（2Hz），与本系统 5 档盘口与 1s 新鲜度口径精确匹配。
        return {"type": "l2Book", "coin": raw, "fast": True}
    if ex == "lighter":
        mid = (market_ids or {}).get(raw)
        if type(mid) is not int or mid < 0:
            raise ValueError("lighter_market_id_missing")
        return f"order_book/{mid}"
    arg = {"channel": "books5", "instId": raw}
    if ex == "bitget":
        arg["instType"] = "USDT-FUTURES"
    return arg


def _command(ex, op, raws, rid, *, market_ids=None):
    args = [_topic(ex, raw, market_ids=market_ids) for raw in raws]
    if ex in BINANCE_LIKE:
        return {"method": op.upper(), "params": args, "id": rid}
    if ex == "gate":
        return {"time": int(time.time()), "id": rid, "channel": "futures.obu",
                "event": op, "payload": args}
    if ex == "hyperliquid":
        return {"method": op, "subscription": args[0]}
    if ex == "lighter":
        return {"type": op, "channel": args[0]}
    result = {"op": op, "args": args}
    if ex == "bybit":
        result["req_id"] = str(rid)
    if ex == "okx":
        result["id"] = str(rid)
    return result


def _groups(ex, raws, op="subscribe"):
    batch = []
    for raw in raws:
        if ex in ("gate", "hyperliquid", "lighter") and batch:
            yield batch
            batch = []
        if ex == "bitget" and len(_json(_command(ex, op, batch + [raw], 0)).encode()) > 4096:
            if batch:
                yield batch
            batch = []
            if len(_json(_command(ex, op, [raw], 0)).encode()) > 4096:
                raise ValueError("bitget_topic_too_large")
        batch.append(raw)
    if batch:
        yield batch


@dataclass(frozen=True, slots=True)
class BookView:
    bids: tuple
    asks: tuple
    received_at: float
    exchange_at: float
    shard_epoch: int
    slot_epoch: int
    exchange_ms: int = 0
    received_mono: float = 0.0


@dataclass(frozen=True, slots=True)
class LeaseGrant:
    generation: int
    keys: tuple[str, ...]
    created_at: float
    expires_at: float


class _LeaseOnlyInstrument(Instrument):
    # 只传给 bus.compile，保留警卫所需倍率。无显式白名单时也不能生成兼容边。
    trading_blocked = True


@dataclass(frozen=True, slots=True)
class BookToken:
    epochs: tuple  # 按读入顺序的 (market_key, shard_epoch, slot_epoch)
    received_at: tuple
    revisions: tuple  # 同一 recv 中相邻的两次更新也能区分。
    received_mono: tuple = ()


@dataclass(slots=True)
class _Snapshot:
    key: tuple
    context: Context
    raw_bids: tuple
    raw_asks: tuple
    bids: tuple
    asks: tuple


@dataclass(slots=True)
class _Slot:
    inst: Instrument
    epoch: int = 0
    enabled: bool = True
    snapshot: _Snapshot | None = field(default=None, compare=False, repr=False)

    def new_state(self, *, unsub_pending=False):
        self.snapshot = None
        return _State(self.epoch, self.inst, slot=self, unsub_pending=unsub_pending)


@dataclass(eq=False, slots=True)
class _Shard:
    exchange: str
    index: int
    slots: dict
    keys: dict
    epoch: int = 1
    active: object = None
    warming: object = None
    retry: float = 0
    failures: int = 0
    dialing: bool = False


@dataclass(slots=True)
class _State:
    epoch: int
    inst: Instrument
    ack: bool = False
    view: BookView = None
    staged: BookView = None
    bids: dict = None
    asks: dict = None
    last_u: int = -1
    last_seq: int = -1
    stamp: int = 0
    request: int = 0
    sub_sent: bool = False
    sub_after_rx: int = None
    unsub_pending: bool = False
    ack_deadline: float = 0
    revision: int = 0
    factor: object = None
    px_cache: dict = None
    slot: _Slot | None = field(default=None, compare=False, repr=False)
    last_received_mono: float = 0.0

    def __post_init__(self):
        if self.slot is None:
            self.slot = _Slot(self.inst, self.epoch)
        if self.factor is None:
            ex = self.inst.market.exchange
            self.factor = dec(self.inst.spec.contract_size) if ex in ("okx", "gate") else 1

    def discard_staged(self):
        self.staged = self.bids = self.asks = None
        self.slot.snapshot = None
        self.last_u = self.last_seq = -1
        self.stamp = 0
        if self.px_cache is not None:
            self.px_cache.clear()


def _integer(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("invalid_integer")
    number = int(value)
    if number < 0:
        raise ValueError("negative_integer")
    return number


_ZERO = Decimal(0)


def _apply(table, rows, factor, delta, *, top_limit=None, reverse=False, px_cache=None,
           dict_keys=("p", "s"), max_rows=100):
    if type(rows) is not list and not isinstance(rows, list) or len(rows) > max_rows:
        raise ValueError("invalid_depth")
    unit = factor == 1
    unit_exp = factor.as_tuple().exponent if unit and isinstance(factor, Decimal) else 0
    touched_top = top_limit is None
    _Decimal = Decimal
    zero = _ZERO
    pk, qk = dict_keys
    for row in rows:
        if type(row) is list:
            if len(row) < 2:
                raise ValueError("invalid_level_shape")
            p, q = row[0], row[1]
        elif isinstance(row, dict):
            p, q = row[pk], row[qk]
        elif isinstance(row, list) and len(row) >= 2:
            p, q = row[0], row[1]
        else:
            raise ValueError("invalid_level_shape")
        p_raw = p
        p_cached = False
        try:
            if px_cache is not None and type(p) is str:
                dp = px_cache.get(p)
                if dp is not None:
                    p = dp
                    p_cached = True
                else:
                    p = _Decimal(p)
                    if not p.is_finite():
                        raise ValueError("nonfinite_number")
            else:
                p = _Decimal(p) if type(p) is str else dec(p)
                if not p.is_finite():
                    raise ValueError("nonfinite_number")
            if delta and q == "0":
                if not p_cached:
                    if p <= zero:
                        raise ValueError("invalid_level")
                    if px_cache is not None and type(p_raw) is str:
                        if len(px_cache) >= 256:
                            px_cache.clear()
                        px_cache[p_raw] = p
                table.pop(p, None)
                if not touched_top and (p >= top_limit if reverse else p <= top_limit):
                    touched_top = True
                continue
            q = _Decimal(q) if type(q) is str else dec(q)
            if not q.is_finite():
                raise ValueError("nonfinite_number")
        except InvalidOperation:
            raise ValueError("invalid_number") from None
        if not unit:
            q *= factor
        elif unit_exp:
            # Adding zero at the product's exponent preserves trailing zeros for factors like 1.00.
            exponent = max(MIN_ETINY, q.as_tuple().exponent + unit_exp)
            q += _Decimal((0, (0,), exponent))
        else:
            q = +q  # Multiplication by 1 also rounds to the active Decimal context.
        if (not p_cached and p <= zero) or q < zero:
            raise ValueError("invalid_level")
        if not p_cached and px_cache is not None and type(p_raw) is str:
            if len(px_cache) >= 256:
                px_cache.clear()
            px_cache[p_raw] = p
        if q:
            table[p] = q
        elif delta:
            table.pop(p, None)
        if not touched_top and (p >= top_limit if reverse else p <= top_limit):
            touched_top = True
    return touched_top


def _trim(table, reverse):
    excess = len(table) - 50
    if excess <= 0:
        return
    if excess == 1:
        del table[min(table) if reverse else max(table)]
    elif excess <= 4:
        for price in (heapq.nsmallest(excess, table) if reverse else heapq.nlargest(excess, table)):
            del table[price]
    else:
        for price in sorted(table, reverse=reverse)[50:]:
            del table[price]


def _top(table, reverse):
    size = len(table)
    if size <= 5:
        return tuple(sorted(table.items(), reverse=reverse))
    if size > 50:
        _trim(table, reverse)
    prices = sorted(table, reverse=reverse)[:5]
    return tuple((p, table[p]) for p in prices)


def _exchange_stamp(ex, row, envelope):
    if ex == "bybit":
        return _integer(envelope["cts"])
    if ex == "hyperliquid":
        return _integer(row["time"])
    if ex == "lighter":
        raw_ts = _integer(row["last_updated_at"])
        # Lighter last_updated_at 实测为微秒（16 位），换算为整毫秒供统一盘口新鲜度检查。
        if raw_ts >= 10**14:
            return raw_ts // 1000
        if raw_ts >= 10**11:
            return raw_ts
        raise ValueError("missing_exchange_time")
    return _integer(row[{"gate": "t", "binance": "T", "aster": "T"}.get(ex, "ts")])


def _snapshot_items(rows, limit, ex, dict_keys):
    """Freeze only supported wire shapes, including every raw field and its scale."""
    if type(rows) is not list or len(rows) > limit:
        return None
    items = []
    for row in rows:
        if type(row) is list and len(row) == 2 and ex not in DEX_WS_URLS:
            p, q = row
            if type(p) is not str or type(q) is not str:
                return None
            items.append((p, q))
        elif ex == "okx" and type(row) is list and len(row) == 4 and all(type(v) is str for v in row):
            items.append(tuple(row))
        elif (ex == "hyperliquid" and type(row) is dict and row.keys() == {"px", "sz", "n"}
              and type(row["px"]) is str and type(row["sz"]) is str
              and (type(row["n"]) is str or type(row["n"]) is int)):
            items.append((dict_keys, row["px"], row["sz"], (type(row["n"]), row["n"])))
        elif (type(row) is dict and ex in ("gate", "hyperliquid", "lighter") and len(row) == 2
              and dict_keys[0] in row and dict_keys[1] in row):
            p, q = row[dict_keys[0]], row[dict_keys[1]]
            if type(p) is not str or type(q) is not str:
                return None
            items.append((dict_keys, p, q))
        else:
            return None
    return tuple(items)


def _accept_mono_for_state(feed, state, view) -> bool:
    m = view.received_mono
    floor = state.last_received_mono
    if state.view is not None:
        floor = max(floor, state.view.received_mono)
    # Legacy unsequenced feeds have no receipt clock. Zero is never valid
    # evidence for a dual-clock read, or after a stamped frame in this epoch.
    if type(m) is float and m == 0 and floor == 0 and not hasattr(getattr(feed, 'wire', None), 'rx_seq'):
        key = state.inst.market.key
        return key not in feed.engine._lease_keys and key not in feed.engine._spec_refresh_hidden
    if not (type(m) in (float, int) and math.isfinite(m) and m > 0 and m >= floor):
        return False
    state.last_received_mono = float(m)
    return True


def _fresh_receipt(view, max_age):
    stamp = view.received_mono
    return type(stamp) in (float, int) and stamp > 0 and 0 <= time.monotonic() - stamp <= max_age


def _book(ex, state, row, envelope, received_at, shard_epoch, stamp, *, received_mono=0.0):
    """先校验序列并应用整个消息，确认双边完整后才发布不可变投影。"""
    is_depth = ex in ("gate", "bybit", "lighter")
    slot = state.slot
    previous, slot.snapshot = slot.snapshot, None
    u = seq = -1
    delta = False
    if ex in BINANCE_LIKE:
        u = _integer(row["u"])
        if ex == "aster":
            if _integer(row["U"]) > u:
                raise ValueError("update_range_invalid")
            if _integer(row["pu"]) > u:
                raise ValueError("update_prev_invalid")
        else:
            if "U" in row and _integer(row["U"]) > u:
                raise ValueError("update_range_invalid")
            if "pu" in row and _integer(row["pu"]) > u:
                raise ValueError("update_prev_invalid")
        if u == state.last_u:
            return None
        if u < state.last_u:
            raise ValueError("update_regression")
    elif is_depth:
        built = state.bids is not None
        if ex == "lighter":
            kind = envelope.get("type")
            if kind == "subscribed/order_book":
                if state.ack or built:
                    raise ValueError("lighter_unexpected_snapshot")
                delta = False
                u = _integer(row["nonce"])
                seq = _integer(row["offset"] if "offset" in row else envelope["offset"])
            elif kind == "update/order_book":
                delta = True
                if not built:
                    raise ValueError("lighter_gap")
                begin_nonce = _integer(row["begin_nonce"])
                u = _integer(row["nonce"])
                seq = _integer(row["offset"] if "offset" in row else envelope["offset"])
                if begin_nonce != state.last_u or u < state.last_u or seq < state.last_seq:
                    raise ValueError("lighter_gap")
                if u == state.last_u and seq == state.last_seq:
                    if not row.get("bids") and not row.get("asks"):
                        return None
                    raise ValueError("lighter_gap")
            else:
                raise ValueError("lighter_type")
        elif ex == "gate":
            u = _integer(row["u"])
            delta = row.get("full") is not True
            if delta and (not built or _integer(row["U"]) != state.last_u + 1
                          or u < state.last_u + 1):
                raise ValueError("gate_gap")
        else:
            u = _integer(row["u"])
            seq = _integer(row["seq"])
            kind = envelope["type"]
            if kind not in ("snapshot", "delta"):
                raise ValueError("bybit_type")
            if built and (u < state.last_u or seq < state.last_seq):
                raise ValueError("bybit_regression")
            delta = kind != "snapshot" and u != 1
            if delta and (kind != "delta" or not built
                          or u <= state.last_u or seq < state.last_seq):
                raise ValueError("bybit_gap")
    if not stamp:
        raise ValueError("missing_exchange_time")
    if ex in ("bitget", "okx", "hyperliquid") and stamp < state.stamp:
        return None
    old = state.view
    bids, asks = (state.bids, state.asks) if delta else ({}, {})
    factor = state.factor
    old_bids = old.bids if (delta and old is not None and len(old.bids) == 5) else None
    old_asks = old.asks if (delta and old is not None and len(old.asks) == 5) else None
    if ex == "hyperliquid":
        levels = row["levels"]
        if not isinstance(levels, list) or len(levels) != 2:
            raise ValueError("invalid_depth")
        bid_levels, ask_levels = levels[0], levels[1]
    else:
        b, a = ("bids", "asks") if ex in ("okx", "bitget", "lighter") else ("b", "a")
        bid_levels = row.get(b, []) if delta else row[b]
        ask_levels = row.get(a, []) if delta else row[a]
    px_cache = state.px_cache
    if px_cache is None:
        px_cache = state.px_cache = {}
    level_slice = None if is_depth else (20 if ex == "hyperliquid" else 5)
    dict_keys = ("px", "sz") if ex == "hyperliquid" else (("price", "size") if ex == "lighter" else ("p", "s"))
    max_rows = 2000 if ex == "lighter" else 100
    key = raw_bids = raw_asks = None
    if (not delta
            and type(envelope) is dict and envelope.get("type") != "delta"
            and envelope.get("action", "snapshot") == "snapshot"):
        if os.environ.get("CROSSEX_OPTW_P4A_FAST_PATH", "1") != "0":
            raw_bids = _snapshot_items(bid_levels, level_slice or max_rows, ex, dict_keys)
            if raw_bids is not None:
                raw_asks = _snapshot_items(ask_levels, level_slice or max_rows, ex, dict_keys)
        else:
            raw_bids = _snapshot_items(bid_levels, level_slice or max_rows, ex, dict_keys)
            raw_asks = _snapshot_items(ask_levels, level_slice or max_rows, ex, dict_keys)
        if raw_bids is not None and raw_asks is not None:
            factor_key = factor.as_tuple() if isinstance(factor, Decimal) else factor
            key = (ex, state.inst.spec, state.inst.quantity_multiplier, factor_key,
                   slot.epoch, state.epoch, shard_epoch, decimal_context_key())
    if previous is not None and (previous.key != key or previous.context.flags != getcontext().flags):
        previous = None
    reuse_bids = previous is not None and raw_bids == previous.raw_bids
    reuse_asks = previous is not None and raw_asks == previous.raw_asks
    if not reuse_bids:
        bids_touched = _apply(bids, bid_levels if level_slice is None else bid_levels[:level_slice], factor, delta,
                              top_limit=old_bids[4][0] if old_bids is not None else None, reverse=True,
                              px_cache=px_cache, dict_keys=dict_keys, max_rows=max_rows)
    if not reuse_asks:
        asks_touched = _apply(asks, ask_levels if level_slice is None else ask_levels[:level_slice], factor, delta,
                              top_limit=old_asks[4][0] if old_asks is not None else None, reverse=False,
                              px_cache=px_cache, dict_keys=dict_keys, max_rows=max_rows)
    if reuse_bids:
        top_bids, bids = previous.bids, state.bids
    elif old_bids is not None and not bids_touched:
        if len(bids) > 50:
            _trim(bids, True)
        top_bids = old_bids
    else:
        top_bids = _top(bids, True)
    if reuse_asks:
        top_asks, asks = previous.asks, state.asks
    elif old_asks is not None and not asks_touched:
        if len(asks) > 50:
            _trim(asks, False)
        top_asks = old_asks
    else:
        top_asks = _top(asks, False)
    if not top_bids or not top_asks or top_bids[0][0] >= top_asks[0][0]:
        raise ValueError("empty_or_crossed_book")
    if not delta and u == state.last_u and seq == state.last_seq:
        if is_depth:
            duplicate = state.bids == bids and state.asks == asks
        else:
            duplicate = old and stamp == state.stamp and old.bids == top_bids and old.asks == top_asks
        if duplicate:
            if reuse_bids and reuse_asks:
                slot.snapshot = previous
            return None
    if ex == "bybit" and u == state.last_u:
        raise ValueError("bybit_conflicting_update")
    if is_depth:
        state.bids, state.asks = bids, asks
    if reuse_bids and reuse_asks:
        slot.snapshot = previous
    elif key is not None:
        # A caller that cleared sticky Decimal flags must observe them being raised again.
        slot.snapshot = _Snapshot(key, getcontext().copy(), raw_bids, raw_asks, top_bids, top_asks)
    state.last_u, state.last_seq, state.stamp = u, seq, stamp
    return BookView(top_bids, top_asks, received_at, stamp / 1000, shard_epoch, state.epoch,
                    exchange_ms=stamp, received_mono=received_mono)


class _Feed:
    def __init__(self, engine, shard, wire, epoch):
        self.engine, self.shard, self.wire, self.epoch = engine, shard, wire, epoch
        self.ex = shard.exchange
        self.states = {}
        self.ids = {}
        self.pending_topics = defaultdict(deque)
        self.next_id = 0
        self.started = self.last_rx = self.last_ping = time.monotonic()
        self.ping_due = None
        self.ping_sent_at = None
        self.ping_sent_rx = None
        self.pong_backlog = False
        self.ping_send_due = None
        self.more = True
        self._ack_pending = True
        self.connected_ready = self.ex != "lighter"
        self._lighter_ids = dict(getattr(engine, "_lighter_market_ids", {})) if self.ex == "lighter" else {}
        self._lighter_channels = {}
        for _raw, _mid in self._lighter_ids.items():
            self._lighter_channels[f"order_book:{_mid}"] = _raw
            self._lighter_channels[f"order_book/{_mid}"] = _raw
        self.topics = {str(_topic(self.ex, raw)): raw for raw in shard.slots
                       if self.ex not in PER_TOPIC_ACK_EXCHANGES}

    def _subscribe_sent(self, rid, targets):
        with self.engine._lock:
            for raw, state, epoch in targets:
                if self.states.get(raw) is state and state.epoch == epoch and state.request == rid:
                    state.sub_sent = True
                    state.sub_after_rx = getattr(self.wire, "rx_seq", None)

    def _send(self, op, raws):
        for batch in _groups(self.ex, raws, op):
            self.next_id += 1
            rid = self.next_id
            if self.ex in PER_TOPIC_ACK_EXCHANGES:
                for raw in batch:
                    pending = self.pending_topics[raw]
                    if len(pending) >= 8:
                        raise ws_wire.ProtocolError("ack_backlog")
                    pending.append((op, rid))
            if self.ex in ID_BARRIER_EXCHANGES:
                if len(self.ids) >= 2 * len(self.shard.slots) + 2:
                    raise ws_wire.ProtocolError("ack_backlog")
                self.ids[str(rid)] = op, tuple((raw, self.states[raw].epoch) for raw in batch)
            if op == "subscribe" or self.ex in ID_BARRIER_EXCHANGES:
                self._ack_pending = True
                for raw in batch:
                    state = self.states[raw]
                    state.request = rid
                    state.ack_deadline = time.monotonic() + 25
            on_sent = None
            if op == "subscribe":
                targets = tuple((raw, self.states[raw], self.states[raw].epoch) for raw in batch)
                on_sent = partial(self._subscribe_sent, rid, targets)
            payload = _command(self.ex, op, batch, rid, market_ids=self._lighter_ids)
            self.wire.queue(1, _json(payload), on_sent=on_sent)

    def sync(self, raws=None):
        if self.ex == "lighter" and not self.connected_ready:
            return
        sub, unsub = [], []
        with self.engine._lock:
            if self.ex == "lighter":
                desired = getattr(self.engine, "_lighter_market_ids", {})
                # 任何已绑定/已发订阅的 symbol 若发生 market_id 变更或删除，强制断开重建 Lighter 连接，彻底隔离旧流。
                for bound_raw, bound_mid in self._lighter_ids.items():
                    if bound_raw in self.states and desired.get(bound_raw) != bound_mid:
                        raise EOFError("lighter_routing_changed")
                # 仅增量补充尚未订阅的新 symbol 路由，绝不就地覆盖已订阅连接上的旧 ID 映射。
                for sym, mid in desired.items():
                    if sym not in self._lighter_ids and f"order_book:{mid}" not in self._lighter_channels:
                        self._lighter_ids[sym] = mid
                        self._lighter_channels[f"order_book:{mid}"] = sym
                        self._lighter_channels[f"order_book/{mid}"] = sym
            targets = list(self.shard.slots) if raws is None else list(raws)
            for raw in targets:
                slot = self.shard.slots.get(raw)
                if slot is None:
                    continue
                if self.ex == "lighter" and raw not in self._lighter_ids:
                    continue
                state = self.states.get(raw)
                if state is not None and (state.epoch == slot.epoch or state.unsub_pending):
                    continue
                if state is not None:
                    unsub.append(raw)
                    if self.ex in ID_BARRIER_EXCHANGES or self.ex in ("hyperliquid", "lighter"):
                        self.states[raw] = slot.new_state(unsub_pending=True)
                        self._ack_pending = True
                        continue
                if slot.enabled:
                    self.states[raw] = slot.new_state()
                    self._ack_pending = True
                    sub.append(raw)
                else:
                    self.states.pop(raw, None)
        self._send("unsubscribe", unsub)
        self._send("subscribe", sub)

    def _lighter_raw_from_channel(self, channel):
        if type(channel) is not str:
            return None
        raw = self._lighter_channels.get(channel)
        return raw if raw in self.shard.slots else None

    def _complete_lighter_unsub(self, raw):
        pending = self.pending_topics.get(raw)
        if not pending or pending[0][0] != "unsubscribe":
            return
        pending.popleft()
        if not pending:
            del self.pending_topics[raw]
        subscribe = []
        admitted = []
        with self.engine._lock:
            slot = self.shard.slots.get(raw)
            if slot is not None and slot.enabled and raw in self._lighter_ids:
                self.states[raw] = slot.new_state()
                self._ack_pending = True
                subscribe.append(raw)
            else:
                self.states.pop(raw, None)
                self.engine._dirty.add(self.shard)
                if not pending:
                    self.engine._reap_disabled_locked()
                    admitted = self.engine._admit_pending_locked()
                    if admitted and (self is self.shard.active or self is self.shard.warming):
                        for key in admitted:
                            ad_slot = self.shard.keys.get(key)
                            if ad_slot is not None and ad_slot.enabled:
                                ad_raw = ad_slot.inst.market.raw_symbol
                                if ad_raw in self._lighter_ids and ad_raw not in self.states:
                                    self.states[ad_raw] = ad_slot.new_state()
                                    self._ack_pending = True
                                    subscribe.append(ad_raw)
        if admitted:
            self.engine._compile()
            self.engine._wake()
        self._send("subscribe", subscribe)

    def _arg(self, msg):
        arg = msg.get("arg", {})
        raw = arg.get("instId")
        if raw in self.shard.slots and all(arg.get(k) == v for k, v in _topic(self.ex, raw).items()):
            return raw
        return None

    def _complete_request(self, rid, event=None, payload=None):
        rid = str(rid)
        request = self.ids.get(rid)
        if request is None:
            return
        op, targets = request
        if event is not None and event != op:
            return
        if self.ex == "gate":
            raw = targets[0][0]  # Gate sends one topic per request.
            if payload is not None and payload != [_topic("gate", raw)]:
                return
        del self.ids[rid]
        subscribe = []
        staged_books = []
        admitted_keys = []
        with self.engine._lock:
            unsub_done = False
            for raw, epoch in targets:
                state = self.states.get(raw)
                if state is None or state.epoch != epoch or str(state.request) != rid:
                    continue
                slot = self.shard.slots.get(raw)
                if op == "unsubscribe":
                    # Configuration may have changed again while this barrier was pending.
                    if slot is not None and slot.enabled:
                        self.states[raw] = slot.new_state()
                        self._ack_pending = True
                        subscribe.append(raw)
                    else:
                        del self.states[raw]
                        self.engine._dirty.add(self.shard)
                        unsub_done = True
                elif slot is not None and slot.enabled and slot.epoch == epoch:
                    state.ack = True
                    if state.staged is not None:
                        staged_books.append((raw, state, state.staged))
                        state.staged = None
            if unsub_done:
                self.engine._reap_disabled_locked()
                admitted_keys = self.engine._admit_pending_locked()
                if admitted_keys and (self is self.shard.active or self is self.shard.warming):
                    for key in admitted_keys:
                        ad_slot = self.shard.keys.get(key)
                        if ad_slot is not None and ad_slot.enabled:
                            ad_raw = ad_slot.inst.market.raw_symbol
                            if ad_raw not in self.states:
                                self.states[ad_raw] = ad_slot.new_state()
                                self._ack_pending = True
                                subscribe.append(ad_raw)
        for raw, state, staged in staged_books:
            if fresh_book(staged, time.time(), 1.0):
                self.engine._publish(self, raw, state, staged)
            else:
                with self.engine._lock:
                    slot = self.shard.slots.get(raw)
                    if self.states.get(raw) is not state or slot is None or state.epoch != slot.epoch:
                        continue
                    state.discard_staged()
                self.engine._gap(self, raw, state, notify=False)
        if admitted_keys:
            self.engine._compile()
            self.engine._wake()
        self._send("subscribe", subscribe)

    def _gate_ack(self, msg):
        event, rid = msg.get("event"), msg.get("id")
        result = msg.get("result", {})
        if event not in ("subscribe", "unsubscribe") and (rid is None or "status" not in result):
            return False
        if msg.get("channel", "futures.obu") != "futures.obu" or result.get("status") != "success":
            raise ws_wire.ProtocolError("gate_ack")
        if type(rid) is int:
            self._complete_request(rid, event, msg.get("payload"))
        return True

    def _ack(self, msg):
        ex = self.ex
        if (msg.get("error") or msg.get("event") == "error" or msg.get("success") is False
                or ("code" in msg and ex in BINANCE_LIKE)):
            raise ws_wire.ProtocolError("subscription_rejected")
        if ex == "gate":
            return self._gate_ack(msg)
        if ex in BINANCE_LIKE:
            if "id" not in msg:
                return False
            if "result" in msg and msg["result"] is None:
                self._complete_request(msg["id"])
            return True
        if ex == "bybit":
            if msg.get("op") not in ("subscribe", "unsubscribe"):
                return False
            if msg.get("success") is True:
                self._complete_request(msg.get("req_id"), msg["op"])
            return True
        if ex == "hyperliquid":
            if msg.get("channel") == "error":
                raise ws_wire.ProtocolError("subscription_rejected")
            if msg.get("channel") != "subscriptionResponse":
                return False
            data = msg.get("data", {})
            event = data.get("method")
            sub = data.get("subscription", {})
            if event not in ("subscribe", "unsubscribe") or sub.get("type") != "l2Book":
                return True
            raw = sub.get("coin")
            pending = self.pending_topics.get(raw)
            if pending:
                op, rid = pending[0]
                if op == event:
                    pending.popleft()
                    if not pending:
                        del self.pending_topics[raw]
                    subscribe = []
                    admitted = []
                    with self.engine._lock:
                        state = self.states.get(raw)
                        slot = self.shard.slots.get(raw)
                        if state and op == "subscribe" and state.request == rid and slot and slot.enabled and slot.epoch == state.epoch:
                            state.ack = True
                        elif op == "unsubscribe":
                            if slot is not None and slot.enabled:
                                self.states[raw] = slot.new_state()
                                self._ack_pending = True
                                subscribe.append(raw)
                            else:
                                self.states.pop(raw, None)
                                self.engine._dirty.add(self.shard)
                                if not pending:
                                    self.engine._reap_disabled_locked()
                                    admitted = self.engine._admit_pending_locked()
                                    if admitted and (self is self.shard.active or self is self.shard.warming):
                                        for key in admitted:
                                            ad_slot = self.shard.keys.get(key)
                                            if ad_slot is not None and ad_slot.enabled:
                                                ad_raw = ad_slot.inst.market.raw_symbol
                                                if ad_raw not in self.states:
                                                    self.states[ad_raw] = ad_slot.new_state()
                                                    self._ack_pending = True
                                                    subscribe.append(ad_raw)
                    if admitted:
                        self.engine._compile()
                        self.engine._wake()
                    self._send("subscribe", subscribe)
            return True
        event = msg.get("event")
        if event not in ("subscribe", "unsubscribe"):
            return False
        raw = self._arg(msg)
        pending = self.pending_topics.get(raw)
        if pending:
            # Bitget has no request ID. Per-topic ACK order fences the new subscription.
            op, rid = pending[0]
            if op == event and ("id" not in msg or str(msg["id"]) == str(rid)):
                pending.popleft()
                if not pending:
                    del self.pending_topics[raw]
                state = self.states.get(raw)
                if state and op == "subscribe" and state.request == rid:
                    state.ack = True
                elif op == "unsubscribe":
                    admitted = []
                    with self.engine._lock:
                        self.engine._dirty.add(self.shard)
                        if not pending:
                            self.engine._reap_disabled_locked()
                            admitted = self.engine._admit_pending_locked()
                    if admitted:
                        self.engine._compile()
                        self.engine._wake()
        return True

    def _route(self, msg):
        if self.ex in BINANCE_LIKE:
            raw, row = self.topics.get(msg.get("stream")), msg.get("data", {})
        elif self.ex == "bybit":
            raw, row = self.topics.get(msg.get("topic")), msg.get("data", {})
        elif self.ex == "gate":
            row = msg.get("result", {})
            raw = self.topics.get(row.get("s")) if msg.get("channel") == "futures.obu" else None
        elif self.ex == "hyperliquid":
            row = msg.get("data", {})
            coin = row.get("coin") if msg.get("channel") == "l2Book" and isinstance(row, dict) else None
            raw = coin if coin in self.shard.slots else None
        else:
            raw = self._arg(msg)
            row = msg["data"][0] if raw else None
        return raw, row

    def _pong(self, frame):
        if self.ping_sent_at is None:
            return
        if frame.rx_seq > 0 and self.ping_sent_rx is not None:
            ok = (frame.rx_seq > self.ping_sent_rx
                  and (self.ping_due is None or frame.mono_at <= self.ping_due))
        else:
            ok = self.ping_sent_at <= frame.received_at <= self.ping_sent_at + PONG_TIMEOUT
        if ok:
            self.ping_due = self.ping_sent_at = self.ping_sent_rx = None

    def handle(self, frame, *, batch_updates=None):
        if frame.opcode == 8:
            raise EOFError("peer_close")
        if frame.opcode >= 8 or frame.data is None:
            if frame.opcode == 10 and self.ex in BINANCE_LIKE and frame.data == b"books":
                self._pong(frame)
            return
        if frame.data == "pong" and self.ex in ("okx", "bitget"):
            self._pong(frame)
            return
        msg = _JSON_DECODE(frame.data) if type(frame.data) is str else json.loads(frame.data, parse_float=Decimal)
        ex = self.ex
        if (ex == "bybit" and "topic" in msg and "op" not in msg
                and msg.get("event") != "error" and not msg.get("error") and msg.get("success") is not False):
            raw, row = self.topics.get(msg["topic"]), msg.get("data", {})
        elif (ex == "gate" and msg.get("channel") == "futures.obu" and msg.get("event") == "update"
                and msg.get("id") is None and not msg.get("error") and msg.get("success") is not False):
            row = msg.get("result", {})
            raw = self.topics.get(row.get("s"))
        elif (ex in BINANCE_LIKE and "stream" in msg and "id" not in msg and "code" not in msg
                and msg.get("event") != "error" and not msg.get("error") and msg.get("success") is not False):
            raw, row = self.topics.get(msg["stream"]), msg.get("data", {})
        elif (ex in ("okx", "bitget") and "data" in msg and "event" not in msg
                and not msg.get("error") and msg.get("success") is not False):
            raw = self._arg(msg)
            row = msg["data"][0] if raw else None
        elif ex == "hyperliquid" and msg.get("channel") == "l2Book" and isinstance(msg.get("data"), dict):
            row = msg["data"]
            coin = row.get("coin")
            raw = coin if coin in self.shard.slots else None
        elif ex == "lighter":
            mtype = msg.get("type")
            if mtype == "connected":
                self.connected_ready = True
                self.sync()
                return
            if mtype == "pong":
                self._pong(frame)
                return
            if mtype == "ping":
                self.wire.queue(1, '{"type":"pong"}', priority=True)
                return
            if mtype == "error" or msg.get("error"):
                raise ws_wire.ProtocolError("subscription_rejected")
            if mtype == "unsubscribed/order_book":
                raw = self._lighter_raw_from_channel(msg.get("channel"))
                if raw is not None:
                    self._complete_lighter_unsub(raw)
                return
            if mtype == "subscribed/order_book" and isinstance(msg.get("order_book"), dict):
                raw = self._lighter_raw_from_channel(msg.get("channel"))
                row = msg["order_book"]
                state = self.states.get(raw)
                if state is None or state.unsub_pending or not state.request:
                    return
                if state.ack:
                    # 运行态重复快照不得覆盖既有盘口：立即清盘口并走 _gap 重订！
                    if batch_updates is not None:
                        batch_updates.pop(state.inst.market.key, None)
                    self.engine._gap(self, raw, state)
                    return
                pending = self.pending_topics.get(raw)
                slot = self.shard.slots.get(raw)
                if (not pending or pending[0][0] != "subscribe" or state.request != pending[0][1]
                        or slot is None or not slot.enabled or slot.epoch != state.epoch):
                    return
                # 先校验时间戳、序号、档位并构建候选盘口，全部通过后再一次性提交 ACK 与盘口！
                try:
                    stamp = _exchange_stamp("lighter", row, msg)
                    view = _book("lighter", state, row, msg, frame.received_at, self.epoch, stamp,
                                 received_mono=frame.mono_at)
                except DATA_ERRORS:
                    # 该次 subscribe 响应已消费完毕（绝不置 ack=True），弹出已消费项后立即走 _gap 退订重订。
                    pending.popleft()
                    if not pending:
                        del self.pending_topics[raw]
                    state.discard_staged()
                    if batch_updates is not None:
                        batch_updates.pop(state.inst.market.key, None)
                    self.engine._gap(self, raw, state, notify=False)
                    return
                pending.popleft()
                if not pending:
                    del self.pending_topics[raw]
                with self.engine._lock:
                    cur_slot = self.shard.slots.get(raw)
                    if self.states.get(raw) is not state or cur_slot is None or not cur_slot.enabled or cur_slot.epoch != state.epoch:
                        return
                    state.ack = True
                if view is not None:
                    self.engine._publish(self, raw, state, view, batch_updates=batch_updates)
                return
            if mtype == "update/order_book" and isinstance(msg.get("order_book"), dict):
                raw = self._lighter_raw_from_channel(msg.get("channel"))
                row = msg["order_book"]
            else:
                return
        else:
            if ((ex == "gate" and msg.get("channel") == "futures.pong")
                    or (ex == "hyperliquid" and msg.get("channel") == "pong")
                    or (ex == "bybit" and (msg.get("op") == "pong" or
                        (msg.get("op") == "ping" and msg.get("ret_msg") == "pong" and msg.get("success") is True)))):
                self._pong(frame)
                return
            if self._ack(msg):
                return
            raw, row = self._route(msg)
        state = self.states.get(raw)
        if state is None or state.unsub_pending or not state.request:
            return
        if not state.ack:
            slot = self.shard.slots.get(raw)
            frame_rx = frame.rx_seq if frame.start_rx_seq is None else frame.start_rx_seq
            if (self.ex not in ("gate", "bybit") or slot is None or state.epoch != slot.epoch
                    or not state.sub_sent or (state.sub_after_rx is not None and frame_rx <= state.sub_after_rx)):
                return
            if state.staged is None:
                snapshot = row.get("full") is True if self.ex == "gate" else msg.get("type") == "snapshot"
                if not snapshot:
                    return
        if self.ex in ("binance", "aster", "bybit") and row.get("s") != raw:
            raise ws_wire.ProtocolError("topic_symbol_mismatch")
        try:
            stamp = _exchange_stamp(self.ex, row, msg)
            view = _book(self.ex, state, row, msg, frame.received_at, self.epoch, stamp,
                         received_mono=frame.mono_at)
        except DATA_ERRORS:
            if not state.ack:
                state.discard_staged()
            if batch_updates is not None:
                batch_updates.pop(state.inst.market.key, None)
            self.engine._gap(self, raw, state, notify=state.ack)
            return
        if not state.ack:
            if view is not None:
                if not _accept_mono_for_state(self, state, view):
                    state.discard_staged()
                    state.view = None
                    self.engine._gap(self, raw, state, notify=False)
                    return
                state.staged = view
        elif view is not None:
            self.engine._publish(self, raw, state, view, batch_updates=batch_updates)
        elif state.view and self.engine.bus.hedge_timestamp_fault(state.inst.market.key, stamp / 1000):
            # 即使交易所序列重复，异常交易所时间也使在用的对冲盘口失效。
            self.engine._hedge_ts_fault_gaps += 1
            if batch_updates is not None:
                batch_updates.pop(state.inst.market.key, None)
            self.engine._gap(self, raw, state)

    def heartbeat(self, now):
        self.wire.check_send_timeout(now)
        idle = self.ping_send_due is None and self.ping_due is None and now - self.last_rx > 25
        if (idle or (self.ping_send_due is not None and now > self.ping_send_due)
                or (self.ping_due is not None and now > self.ping_due and not self.pong_backlog)):
            raise TimeoutError("heartbeat_or_ack_timeout")
        if self._ack_pending:
            pending = False
            for s in self.states.values():
                if not s.ack:
                    pending = True
                    if now > s.ack_deadline:
                        raise TimeoutError("heartbeat_or_ack_timeout")
            self._ack_pending = pending
        base = self.last_rx if self.ex in ("okx", "binance", "aster") else self.last_ping
        if self.ping_send_due is not None or self.ping_due is not None or now - base < 20:
            return
        self.last_ping, self.ping_send_due = now, now + ws_wire.SEND_TIMEOUT

        def sent():
            self.ping_send_due = None
            self.ping_sent_at = time.time()
            self.ping_sent_rx = getattr(self.wire, "rx_seq", None)
            self.ping_due = time.monotonic() + PONG_TIMEOUT

        if self.ex in BINANCE_LIKE:
            opcode, payload = 9, b"books"
        elif self.ex == "gate":
            opcode, payload = 1, _json({"time": int(time.time()), "channel": "futures.ping"})
        elif self.ex == "bybit":
            opcode, payload = 1, '{"op":"ping"}'
        elif self.ex == "hyperliquid":
            opcode, payload = 1, '{"method":"ping"}'
        elif self.ex == "lighter":
            opcode, payload = 1, '{"type":"ping"}'
        else:
            opcode, payload = 1, "ping"
        self.wire.queue(opcode, payload, priority=True, on_sent=sent)

    def service(self, mask):
        wire = self.wire
        wire.check_send_timeout(time.monotonic())
        retry_read = wire.want_recv is not None and mask & wire.want_recv
        retry_write = wire.want_send is not None
        write_ready = wire.out_size and mask & (wire.want_send or WRITE)
        if write_ready and retry_write:
            wire.flush()
        can_read = wire.want_send is None and (mask & (wire.want_recv or READ) or wire.buffered_read_ready())
        self.more = False
        self.pong_backlog = False
        batch_updates = {}
        engine = self.engine
        perf_ns = time.perf_counter_ns
        t_parse_start = perf_ns()
        check_top_before = engine._stage_check_top_ns
        frames_handled = 0
        for _ in range(FRAME_BUDGET):
            frame = wire.next_frame()
            if frame is None and (can_read or wire.buffered_read_ready()):
                wire.receive()
                can_read = False
                frame = wire.next_frame()
            if frame is None:
                break
            frames_handled += 1
            self.handle(frame, batch_updates=batch_updates)
        else:
            self.more = True
            if can_read:
                # 生产快于每轮帧预算时显式累计未解析字节，超过上限即重连。
                wire.receive()
            # FIFO: 严格按单调时钟判定尚未解析的队列中是否仍有按时收到的 Pong。
            self.pong_backlog = (bool(wire.buffer) and self.ping_due is not None
                                 and wire.last_rx_at is not None and wire.last_rx_at <= self.ping_due)
        t_parse_end = perf_ns()
        check_top_delta = max(0, engine._stage_check_top_ns - check_top_before)
        parse_ns = max(0, (t_parse_end - t_parse_start) - check_top_delta)
        cand_ns = check_top_delta
        cand_updates = 0
        if batch_updates:
            t_cand_start = perf_ns()
            for key, (view, changed, depth_changed, published_at) in batch_updates.items():
                cand_updates += 1
                engine._update_candidates(key, view, published_at, depth_changed=depth_changed, changed=changed)
            cand_ns += max(0, perf_ns() - t_cand_start)
        if frames_handled or cand_updates:
            engine._record_stage_timing(parse_ns, cand_ns, frames_handled, cand_updates)
        if wire.last_rx_at is not None:
            self.last_rx = max(self.last_rx, wire.last_rx_at)
        if wire.buffered_read_ready():
            self.more = True
        # Finish required TLS retries first. For a new write, timestamp any
        # already-readable Pong before the Ping's on_sent callback runs.
        if write_ready and not retry_write and not retry_read:
            wire.flush()


class WsBooks:
    """用 start/stop 管理守护线程。调用方持有独立的只读 Instrument 快照。"""

    def __init__(self, instruments, *, bus=None, shard_size=80, urls=None, ssl_context=None,
                 capacity=None, priority_keys=(), lighter_market_ids=None):
        budgets = dict.fromkeys(ALL_URLS, 80)
        if isinstance(shard_size, dict):
            budgets.update(shard_size)
        else:
            budgets = dict.fromkeys(ALL_URLS, shard_size)
        if budgets.keys() != ALL_URLS.keys() or any(type(n) is not int or not 1 <= n <= 80 for n in budgets.values()):
            raise ValueError("invalid_shard_size")
        if capacity is not None and (type(capacity) is not int or capacity < 0):
            raise ValueError("invalid_capacity")
        self._budgets = budgets
        self.bus = bus or CandidateBus()
        self._urls = dict(ALL_URLS, **(urls or {}))
        self._context = ssl_context
        self._lock = threading.Lock()
        self._lifecycle = threading.Lock()
        self._shards = []
        self._has_disabled = True
        self._index = {}
        self._dirty = set()
        self._pending_adds = {}
        self._lease_gen = 0
        self._lease_records = {}
        self._lease_keys = {}
        self._lease_hidden = set()
        self._spec_refresh_hidden = set()
        self._regular_targets = {}
        self._deferred_edges = frozenset()
        self._priority_keys = frozenset()
        self._capacity = capacity
        self._key_epoch = {}
        self._topology_ver = 0
        self._eval_state = {}
        self._eval_gen = 0
        self._hedge_ts_fault_gaps = 0
        # D1 校准两段耗时埋点：Stage 1 帧解包/JSON/建簿（迁 Rust）vs Stage 2 check_top+候选评估（留 Python）。
        self._stage_parse_ns = 0
        self._stage_cand_ns = 0
        self._stage_check_top_ns = 0
        self._stage_frames = 0
        self._stage_batches = 0
        self._stage_cand_updates = 0
        self._stage_parse_ms = deque(maxlen=256)
        self._stage_cand_ms = deque(maxlen=256)
        self._lighter_market_ids = self._validate_lighter_market_ids(lighter_market_ids)
        self._stop = threading.Event()
        self._thread = None
        self._signal = None
        self._router = None
        if capacity is not None:
            validated_init = {}
            for inst in instruments:
                self._validate(inst)
                key = inst.market.key
                if key in validated_init:
                    raise ValueError("duplicate_market")
                validated_init[key] = replace(inst)
            with self._lock:
                self._priority_keys = frozenset(k for k in priority_keys if k in validated_init)
                self._regular_targets = validated_init.copy()
                self._pending_adds = validated_init
                self._admit_pending_locked()
        else:
            by_exchange = defaultdict(list)
            for inst in instruments:
                self._validate(inst)
                by_exchange[inst.market.exchange].append(replace(inst))
            for ex, members in by_exchange.items():
                limit = min(budgets[ex], 48 if ex == "bitget" else 80)
                for offset in range(0, len(members), limit):
                    slots = {}
                    keys = {}
                    shard = _Shard(ex, len(self._shards), slots, keys)
                    for inst in members[offset:offset + limit]:
                        key = inst.market.key
                        if key in self._index:
                            raise ValueError("duplicate_market")
                        epoch = self._next_epoch_locked(key)
                        slot = _Slot(inst, epoch=epoch)
                        slots[inst.market.raw_symbol] = keys[key] = slot
                        self._index[key] = (shard, slot)
                    self._shards.append(shard)
            self._priority_keys = frozenset(k for k in priority_keys if k in self._index)
            self._regular_targets = {k: slot.inst for k, (_, slot) in self._index.items()}
        self._compile()

    @staticmethod
    def _validate_lighter_market_ids(mapping):
        if mapping is None:
            return {}
        if not isinstance(mapping, dict):
            raise ValueError("invalid_lighter_market_ids")
        cleaned = {}
        seen_ids = set()
        for sym, mid in mapping.items():
            if not isinstance(sym, str) or not sym or type(mid) is not int or mid < 0 or mid in seen_ids:
                raise ValueError("invalid_lighter_market_ids")
            seen_ids.add(mid)
            cleaned[sym] = mid
        return cleaned

    def set_lighter_market_ids(self, mapping):
        """原子更新 Lighter 动态 raw_symbol -> market_id 路由表：变更或移除时立即撤销旧盘口并触发重连隔离。"""
        cleaned = self._validate_lighter_market_ids(mapping)
        clear_keys = []
        with self._lock:
            old = self._lighter_market_ids
            self._lighter_market_ids = cleaned
            for shard in self._shards:
                if shard.exchange != "lighter":
                    continue
                changed = False
                for raw, slot in shard.slots.items():
                    if old.get(raw) != cleaned.get(raw):
                        changed = True
                        slot.epoch = self._next_epoch_locked(slot.inst.market.key)
                        clear_keys.append(slot.inst.market.key)
                        for feed in (shard.active, shard.warming):
                            if feed is not None:
                                st = feed.states.get(raw)
                                if st is not None:
                                    st.view = None
                                    st.discard_staged()
                if changed or any(raw in cleaned and raw not in old for raw in shard.slots):
                    self._dirty.add(shard)
        for key in clear_keys:
            self.bus.clear_key(key)
        self._wake()

    @staticmethod
    def _validate(inst):
        if inst.market.exchange not in ALL_URLS or inst.market.market_type != "future":
            raise ValueError("unsupported_ws_market")
        is_dex = inst.market.exchange in DEX_WS_URLS
        validate_spec(inst.spec, inst.market, allow_usdc=is_dex, allow_unbounded_max_qty=is_dex)
        if dec(inst.common().tick) <= 0:
            raise ValueError("invalid_tick")
        if inst.market.exchange == "bitget":
            list(_groups("bitget", [inst.market.raw_symbol], "unsubscribe"))

    def _next_epoch_locked(self, key):
        # Every attach, replacement and disable starts a new slot epoch.
        self._has_disabled = True
        epoch = self._key_epoch.get(key, -1) + 1
        self._key_epoch[key] = epoch
        return epoch

    def _attach_router(self, router):
        self._router = router

    def _compile(self):
        if self._router is not None:
            self._router._compile_from_backend()
            return
        with self._lock:
            enabled = [(_LeaseOnlyInstrument(**vars(slot.inst)) if key in self._lease_hidden else slot.inst)
                       for key, (_, slot) in self._index.items() if slot.enabled]
            self._topology_ver += 1
            topo_ver = self._topology_ver
            self._eval_gen += 1
        self.bus.compile(enabled, self.read_books, hedge_view=self._hedge_view,
                         check_books=self.check_books, topology_version=topo_ver)

    def _hedge_view(self, key):
        with self._lock:
            entry = self._index.get(key)
            if entry:
                shard, slot = entry
                state = shard.active.states.get(slot.inst.market.raw_symbol) if shard.active else None
                if slot.enabled and state and state.ack and state.epoch == slot.epoch:
                    return state.view
        return None

    def read_books(self, instruments, now, *, max_age=1.0, max_skew_ms=500, require_mono: bool = False):
        return self._read_books(instruments, now, max_age, max_skew_ms, None, build_books=True,
                                require_mono=require_mono)

    def check_books(self, instruments, now, *, max_age=1.0, max_skew_ms=500, require_mono: bool = False):
        return self._read_books(instruments, now, max_age, max_skew_ms, None, build_books=False,
                                require_mono=require_mono)

    def read_quiet_peer_book(self, inst, now, *, max_book_age=5.0, max_feed_silence=1.0):
        """只读旁观静默盘口诊断辅助（仅限 shadow 评估，绝不用于 live 放行）：需分片连接在 max_feed_silence 内活跃。"""
        try:
            now_f = float(now)
            max_age_f = float(max_book_age)
            silence_f = float(max_feed_silence)
        except (TypeError, ValueError, ArithmeticError):
            return None
        if not (math.isfinite(now_f) and math.isfinite(max_age_f) and max_age_f > 0
                and math.isfinite(silence_f) and silence_f > 0):
            return None
        with self._lock:
            entry = self._index.get(inst.market.key)
            if entry is None:
                return None
            shard, slot = entry
            feed = shard.active
            if not slot.enabled or (slot.inst is not inst and slot.inst != inst) or feed is None:
                return None
            state = feed.states.get(inst.market.raw_symbol)
            view = state.view if state and state.ack else None
            if view is None or (view.shard_epoch, view.slot_epoch) != (shard.epoch, slot.epoch):
                return None
            try:
                rx_f = float(view.received_at)
                ex_f = float(view.exchange_at)
                last_rx_f = float(feed.last_rx)
            except (TypeError, ValueError, ArithmeticError):
                return None
            if not (math.isfinite(rx_f) and math.isfinite(ex_f) and math.isfinite(last_rx_f)):
                return None
            local_age = now_f - rx_f
            exch_age = now_f - ex_f
            if local_age < 0 or exch_age < 0 or local_age > max_age_f or exch_age > max_age_f:
                return None
            # 每次读取都校验分片单调钟活跃度，防止墙钟回拨让失联分片上的旧盘口进入 shadow 诊断。
            mono_age = time.monotonic() - last_rx_f
            if not math.isfinite(mono_age) or mono_age < 0 or mono_age > silence_f:
                return None
            spec_inst = slot.inst
            bids, asks = view.bids, view.asks
            recv_at, exch_at = view.received_at, view.exchange_at
        with risk_decimal_context(rounding=ROUND_HALF_EVEN):
            if spec_inst.quantity_multiplier == "1":
                return Book([[str(p), str(q)] for p, q in bids],
                            [[str(p), str(q)] for p, q in asks], recv_at, exch_at)
            return spec_inst.common_book(Book(bids, asks, recv_at, exch_at))

    def book_age_snapshot(self, inst, now) -> tuple[float, float] | None:
        with self._lock:
            entry = self._index.get(inst.market.key)
            if entry is None:
                return None
            shard, slot = entry
            feed = shard.active
            if not slot.enabled or (slot.inst is not inst and slot.inst != inst) or feed is None:
                return None
            state = feed.states.get(inst.market.raw_symbol)
            view = state.view if state and state.ack else None
            if view is None or view.shard_epoch != shard.epoch or view.slot_epoch != slot.epoch:
                return None
            return float(now - view.received_at), float(now - view.exchange_at)

    def hedge_stale_status(self, inst, now, max_age=1.0, expected_epoch=None, *, require_mono: bool = False):
        """单锁原子读取对冲腿 WS 状态，区分无害单合约陈旧与连接/代次/时间戳故障。"""
        try:
            now_f = float(now)
            max_age_f = float(max_age)
        except (TypeError, ValueError, ArithmeticError):
            return 'invalid_book_limits', None, None, None
        if not (math.isfinite(now_f) and math.isfinite(max_age_f) and max_age_f > 0):
            return 'invalid_book_limits', None, None, None
        exp = None
        if expected_epoch is not None:
            exp = (tuple(expected_epoch[0]) if isinstance(expected_epoch[0], list) else expected_epoch[0],
                   expected_epoch[1], expected_epoch[2])
        with self._lock:
            entry = self._index.get(inst.market.key)
            if entry is None:
                return 'unknown_market', None, None, None
            shard, slot = entry
            feed = shard.active
            if not slot.enabled or (slot.inst is not inst and slot.inst != inst) or feed is None:
                return 'inactive_book', None, None, None
            current_epoch = (inst.market.key, shard.epoch, slot.epoch)
            if exp is not None and exp != current_epoch:
                return 'book_epoch', None, None, current_epoch
            state = feed.states.get(inst.market.raw_symbol)
            view = state.view if state and state.ack else None
            if view is None or (view.shard_epoch, view.slot_epoch) != (shard.epoch, slot.epoch):
                return 'book_epoch', None, None, current_epoch
            try:
                rx_f = float(view.received_at)
                ex_f = float(view.exchange_at)
                last_rx_f = float(feed.last_rx)
            except (TypeError, ValueError, ArithmeticError):
                return 'future_ts', None, None, current_epoch
            if not (math.isfinite(rx_f) and math.isfinite(ex_f) and math.isfinite(last_rx_f)):
                return 'future_ts', None, None, current_epoch
            local_age = now_f - rx_f
            exch_age = now_f - ex_f
            if not (math.isfinite(local_age) and math.isfinite(exch_age)) or local_age < 0 or exch_age < 0:
                return 'future_ts', local_age, exch_age, current_epoch
            if local_age <= max_age_f and exch_age <= max_age_f:
                key = inst.market.key
                mono_required = require_mono or key in self._lease_keys or key in self._spec_refresh_hidden
                if mono_required and not _fresh_receipt(view, max_age_f):
                    return 'feed_quiet_or_local_stall', local_age, exch_age, current_epoch
                return 'fresh', local_age, exch_age, current_epoch
            mono_age = time.monotonic() - last_rx_f
            if not math.isfinite(mono_age) or mono_age < 0 or mono_age > max_age_f:
                return 'feed_quiet_or_local_stall', local_age, exch_age, current_epoch
            if local_age <= max_age_f and exch_age > max_age_f:
                return 'exchange_ts_lag', local_age, exch_age, current_epoch
            return 'contract_quiet', local_age, exch_age, current_epoch

    def hedge_revision_snapshot(self, inst, expected_epoch=None):
        """单锁原子读取对冲腿当前 WS revision 与时间戳快照（不过滤陈旧），供 IOC 重试因果水位绑定。"""
        exp = None
        if expected_epoch is not None:
            exp = (tuple(expected_epoch[0]) if isinstance(expected_epoch[0], list) else expected_epoch[0],
                   expected_epoch[1], expected_epoch[2])
        with self._lock:
            entry = self._index.get(inst.market.key)
            if entry is None:
                return None, None, None, None
            shard, slot = entry
            feed = shard.active
            if not slot.enabled or (slot.inst is not inst and slot.inst != inst) or feed is None:
                return None, None, None, None
            current_epoch = (inst.market.key, shard.epoch, slot.epoch)
            if exp is not None and exp != current_epoch:
                return None, None, None, None
            state = feed.states.get(inst.market.raw_symbol)
            view = state.view if state and state.ack else None
            if view is None or (view.shard_epoch, view.slot_epoch) != (shard.epoch, slot.epoch):
                return current_epoch, None, None, None
            return current_epoch, state.revision, view.received_at, view.exchange_at

    def diagnose_book_stale(self, inst, now, max_age=1.0) -> str:
        """Classify the current view without building a book or changing feed state."""
        with self._lock:
            entry = self._index.get(inst.market.key)
            if entry is None:
                return 'unknown_market'
            shard, slot = entry
            feed = shard.active
            if not slot.enabled or (slot.inst is not inst and slot.inst != inst) or feed is None:
                return 'inactive_book'
            state = feed.states.get(inst.market.raw_symbol)
            view = state.view if state and state.ack else None
            if view is None or (view.shard_epoch, view.slot_epoch) != (shard.epoch, slot.epoch):
                return 'book_epoch'
            local_age = now - view.received_at
            exch_age = now - view.exchange_at
            if local_age < 0 or exch_age < 0:
                return 'future_ts'
            if local_age <= max_age and exch_age > max_age:
                return 'exchange_ts_lag'
            if local_age > max_age:
                return ('contract_quiet' if time.monotonic() - feed.last_rx <= max_age
                        else 'feed_quiet_or_local_stall')
            return 'fresh'

    def _read_books(self, instruments, now, max_age, max_skew_ms, top_cache, *, build_books=True,
                    require_mono: bool = False):
        instruments = tuple(instruments)
        if not (math.isfinite(max_age) and max_age > 0 and math.isfinite(max_skew_ms) and max_skew_ms > 0):
            return None, "invalid_book_limits"
        if not instruments:
            return None, "missing_book"
        views, epochs, specs, revisions = [], [], [], []
        with self._lock:
            for inst in instruments:
                key = inst.market.key
                entry = self._index.get(key)
                if entry is None:
                    return None, "unknown_market"
                shard, slot = entry
                if not slot.enabled or (slot.inst is not inst and slot.inst != inst) or shard.active is None:
                    return None, "inactive_book"
                state = shard.active.states.get(inst.market.raw_symbol)
                view = state.view if state and state.ack else None
                if view is None or (view.shard_epoch, view.slot_epoch) != (shard.epoch, slot.epoch):
                    return None, "book_epoch"
                mono_required = require_mono or key in self._lease_keys or key in self._spec_refresh_hidden
                if not fresh_book(view, now, max_age) or (mono_required and not _fresh_receipt(view, max_age)):
                    return None, "book_stale"
                views.append(view)
                epochs.append((key, shard.epoch, slot.epoch))
                specs.append(slot.inst)
                revisions.append(state.revision)
        if len(views) >= 2:
            # 交易所协议提供整数毫秒，直接使用已校验的毫秒值避免边界浮点误差。
            stamps = [v.exchange_ms or round(v.exchange_at * 1000) for v in views]
            if max(stamps) - min(stamps) > max_skew_ms:
                return None, "book_skew"
        token = BookToken(tuple(epochs), tuple(v.received_at for v in views), tuple(revisions),
                          tuple(v.received_mono for v in views))
        if not build_books:
            return True, token
        books = []
        with risk_decimal_context(rounding=ROUND_HALF_EVEN):
            for inst, view in zip(specs, views):
                if top_cache is None:
                    if inst.quantity_multiplier == "1":
                        books.append(Book([[str(p), str(q)] for p, q in view.bids],
                                          [[str(p), str(q)] for p, q in view.asks],
                                          view.received_at, view.exchange_at))
                    else:
                        books.append(inst.common_book(Book(view.bids, view.asks, view.received_at, view.exchange_at)))
                else:
                    # 同一次行情推送的所有有向边共享顶档换算；缓存生命周期限于本帧。
                    key = id(view)
                    if key not in top_cache:
                        if inst.quantity_multiplier == "1" or inst.multiplier == 1:
                            top_cache[key] = Book((view.bids[0],), (view.asks[0],), view.received_at, view.exchange_at)
                        else:
                            # Preserve exact ratios before tick rounding, including mapped markets.
                            m = Fraction(inst.multiplier)
                            sides = [((Fraction(p) / m, Fraction(q) * m),)
                                     for p, q in (view.bids[0], view.asks[0])]
                            top_cache[key] = Book(*sides, view.received_at, view.exchange_at)
                    books.append(top_cache[key])
        return books, token

    @staticmethod
    def _slot_occupied_locked(shard, raw, slot):
        if slot.enabled:
            return True
        for feed in (shard.active, shard.warming):
            if feed is None:
                continue
            if raw in feed.states or raw in feed.pending_topics:
                return True
        return False

    def _occupied_counts_locked(self):
        enabled = unsub_pending = 0
        for shard in self._shards:
            for raw, slot in shard.slots.items():
                if slot.enabled:
                    enabled += 1
                elif self._slot_occupied_locked(shard, raw, slot):
                    unsub_pending += 1
        return enabled, unsub_pending

    def occupancy(self):
        with self._lock:
            enabled, unsub_pending = self._occupied_counts_locked()
            return dict(
                enabled=enabled,
                unsub_pending=unsub_pending,
                occupied=enabled + unsub_pending,
                pending_adds=len(self._pending_adds),
            )

    def topology_version(self):
        with self._lock:
            return self._topology_ver

    def status_snapshot(self):
        with self._lock:
            return self._topology_ver, len(self._pending_adds)

    def active_markets(self):
        with self._lock:
            return self._active_markets_locked()

    def _active_markets_locked(self):
        return {key: slot.inst for key, (_, slot) in self._index.items()
                if slot.enabled and key not in self._lease_hidden and key not in self._spec_refresh_hidden}

    def active_markets_with_version(self):
        """单把锁下原子返回当前活跃市场与拓扑版本，避免同步窗口漏接 ACK 接纳结果。"""
        with self._lock:
            return self._active_markets_locked(), self._topology_ver

    def snapshot_markets(self):
        """返回当前 WS 锁内已启用及待接纳的全部市场，供读取异常冻结时保底不驱逐。"""
        with self._lock:
            out = {key: slot.inst for key, (_, slot) in self._index.items() if slot.enabled}
            out.update(self._pending_adds)
            return out

    def has_active_lease(self, key, *, generation=None) -> bool:
        with self._lock:
            entry = self._index.get(key)
            return (entry is not None and entry[1].enabled is True and key in self._lease_keys
                    and (generation is None or generation in self._lease_keys[key]))

    def _visible_edges(self, edges, *, restore_deferred=False):
        # 协调线程保存规划意图，最后一代释放后才恢复被隐藏的白名单边。
        with self._lock:
            if restore_deferred:
                edges = edges | self._deferred_edges
            hidden = self._lease_hidden
            self._deferred_edges = (frozenset(edge for edge in edges if not hidden.isdisjoint(edge))
                                    if hidden else frozenset())
            return edges - self._deferred_edges

    def _sync_lease_edges(self):
        if self._router is not None:
            self._router._sync_lease_edges()
            return
        edges, _ = self.bus.allowed_edges_snapshot()
        if edges is not None:
            visible = self._visible_edges(edges, restore_deferred=True)
            if visible != edges:
                self.bus.set_allowed_edges(visible)

    def try_lease(self, insts, *, ttl_s=60.0, capacity_total=None) -> LeaseGrant | None:
        """整组预检后一次性挂载。绝不为应急腿驱逐在位槽或绕过退订屏障。"""
        requested = {}
        try:
            if not math.isfinite(ttl_s) or ttl_s <= 0:
                return None
            ttl_s = float(ttl_s)
            for inst in insts:
                if not isinstance(inst, Instrument) or inst.market.exchange not in LEASE_EXCHANGES:
                    return None
                self._validate(inst)
                key = inst.market.key
                if (key in requested or not isinstance(inst.market.raw_symbol, str)
                        or not inst.market.raw_symbol or not isinstance(inst.base, str) or not inst.base):
                    return None
                requested[key] = replace(inst)
        except DATA_ERRORS:
            return None
        if not requested:
            return None
        with self._lock:
            self._reap_disabled_locked()
            missing = set()
            for key, inst in requested.items():
                entry = self._index.get(key)
                if entry is not None:
                    shard, slot = entry
                    if slot.enabled:
                        if slot.inst != inst:
                            return None
                        continue
                    if self._slot_occupied_locked(shard, slot.inst.market.raw_symbol, slot):
                        return None
                if key in self._pending_adds and self._pending_adds[key] != inst:
                    return None
                missing.add(key)
            enabled, unsub_pending = self._occupied_counts_locked()
            cap = self._capacity if capacity_total is None else capacity_total
            pending_new = sum(k not in missing for k in self._pending_adds)
            needed = enabled + unsub_pending + pending_new + len(missing)
            if cap is not None and (type(cap) is not int or needed > cap):
                return None
            # 常规规划容量可能小于 capacity_total。安全腿已走超额通道时冻结新租约。
            if self._capacity is not None and len(self._priority_keys) > self._capacity:
                pinned = sum(k in self._pending_adds or (k in self._index and self._index[k][1].enabled)
                             for k in self._priority_keys)
                if pinned > self._capacity:
                    return None

            created_at = time.time()
            self._lease_gen += 1
            grant = LeaseGrant(self._lease_gen, tuple(requested), created_at, created_at + ttl_s)
            for key, inst in requested.items():
                if key in missing:
                    self._pending_adds.pop(key, None)
                    self._attach_slot_locked(inst)
                if key in missing or key not in self._regular_targets:
                    self._lease_hidden.add(key)
                self._lease_keys.setdefault(key, set()).add(grant.generation)
            self._priority_keys = self._priority_keys.difference(requested)
            self._lease_records[grant.generation] = dict(
                keys=grant.keys, insts=requested, expires_at=grant.expires_at)
        self._sync_lease_edges()
        self._compile()
        self._wake()
        return grant

    def release_lease(self, generation) -> bool:
        invalidated = []
        with self._lock:
            record = self._lease_records.pop(generation, None)
            if record is None:
                return False
            for key in record["keys"]:
                generations = self._lease_keys[key]
                generations.remove(generation)
                if generations:
                    continue
                del self._lease_keys[key]
                entry = self._index.get(key)
                if key in self._regular_targets:
                    target = self._regular_targets[key]
                    if entry is not None and entry[1].inst != target:
                        shard, slot = entry
                        slot.inst = replace(target)
                        slot.epoch = self._next_epoch_locked(key)
                        self._dirty.add(shard)
                        self._invalidate_eval(key)
                        invalidated.append(key)
                        self._spec_refresh_hidden.add(key)
                    self._lease_hidden.discard(key)
                    self._topology_ver += 1
                    continue
                self._lease_hidden.discard(key)
                if entry is not None and entry[1].enabled:
                    shard, slot = entry
                    slot.enabled = False
                    slot.epoch = self._next_epoch_locked(key)
                    self._dirty.add(shard)
                    self._invalidate_eval(key)
                    invalidated.append(key)
        if invalidated:
            self.bus.invalidate(invalidated)
        self._sync_lease_edges()
        self._compile()
        self._wake()
        return True

    def lease_ready(self, inst, now, *, max_age=1.0, max_skew_ms=500.0) -> BookToken | None:
        ok, token = self.check_books([inst], now, max_age=max_age, max_skew_ms=max_skew_ms, require_mono=True)
        return token if ok else None

    def _reap_disabled_locked(self):
        if not self._has_disabled:
            return False
        reaped = False
        remaining_disabled = False
        for shard in self._shards:
            for raw in list(shard.slots):
                slot = shard.slots[raw]
                if self._slot_occupied_locked(shard, raw, slot):
                    if slot.enabled is not True:
                        remaining_disabled = True
                    continue
                key = slot.inst.market.key
                del shard.slots[raw]
                shard.keys.pop(key, None)
                if self._index.get(key) == (shard, slot):
                    del self._index[key]
                if shard.exchange not in PER_TOPIC_ACK_EXCHANGES:
                    topic = str(_topic(shard.exchange, raw))
                    for feed in (shard.active, shard.warming):
                        if feed is not None:
                            feed.topics.pop(topic, None)
                reaped = True
        self._has_disabled = remaining_disabled
        return reaped

    def _attach_slot_locked(self, inst):
        ex = inst.market.exchange
        raw = inst.market.raw_symbol
        key = inst.market.key
        limit = min(self._budgets[ex], 48 if ex == "bitget" else 80)
        target_shard = None
        for shard in self._shards:
            if shard.exchange == ex and len(shard.slots) < limit:
                target_shard = shard
                break
        if target_shard is None:
            target_shard = _Shard(ex, len(self._shards), {}, {})
            self._shards.append(target_shard)
        slot = _Slot(replace(inst), epoch=self._next_epoch_locked(key))
        target_shard.slots[raw] = target_shard.keys[key] = slot
        self._index[key] = (target_shard, slot)
        if ex not in PER_TOPIC_ACK_EXCHANGES:
            topic = str(_topic(ex, raw))
            for feed in (target_shard.active, target_shard.warming):
                if feed is not None:
                    feed.topics[topic] = raw
        self._dirty.add(target_shard)
        return target_shard

    def _admit_pending_locked(self):
        if not self._pending_adds:
            return []
        enabled, unsub_pending = self._occupied_counts_locked()
        occupied = enabled + unsub_pending
        cap = self._capacity
        admitted = []
        # 固定安全腿优先接纳；仍在退订 ACK 等待中的旧槽不可提前重新启用，须待 ACK 回收后再建新代槽。
        ordered_keys = sorted(
            self._pending_adds,
            key=lambda k: (0 if k in self._priority_keys else 1),
        )
        for key in ordered_keys:
            entry = self._index.get(key)
            if entry is not None:
                shard, slot = entry
                if slot.enabled:
                    del self._pending_adds[key]
                    continue
                if self._slot_occupied_locked(shard, slot.inst.market.raw_symbol, slot):
                    continue
            is_priority = key in self._priority_keys
            # 优先级仅决定下一个空槽归属；只有当当前有效目标/活跃中的 Pinned 自身数量超出总容量时，才允许安全腿超额接纳。
            effective_priority_count = sum(
                1 for pk in self._priority_keys
                if pk in self._pending_adds or (pk in self._index and self._index[pk][1].enabled)
            )
            allow_priority_overflow = is_priority and cap is not None and effective_priority_count > cap
            if cap is not None and occupied >= cap and not allow_priority_overflow:
                continue
            inst = self._pending_adds.pop(key)
            if entry is not None:
                shard, slot = entry
                slot.epoch = self._next_epoch_locked(key)
                slot.enabled = True
                slot.inst = replace(inst)
                self._dirty.add(shard)
            else:
                self._attach_slot_locked(inst)
            occupied += 1
            admitted.append(key)
        return admitted

    def reconcile(self, target_markets, *, capacity=192, allowed_edges=None, priority_keys=(),
                  freeze_evictions=False):
        """差量更新订阅集合：不重连未变更市场，严守 活跃+待ACK+待退订 <= capacity（安全腿优先）。"""
        validated = {}
        for key, inst in target_markets.items():
            self._validate(inst)
            if inst.market.key != key:
                raise ValueError("market_key_mismatch")
            validated[key] = replace(inst)
        if capacity is not None and (type(capacity) is not int or capacity < 0):
            raise ValueError("invalid_capacity")
        requested_priority = frozenset(priority_keys)

        old_edges, _ = self.bus.allowed_edges_snapshot()
        edges_changed = False
        affected_edge_keys = set()
        if allowed_edges is not None:
            new_edges = self._visible_edges(frozenset(allowed_edges))
            _, edges_changed = self.bus.set_allowed_edges(new_edges)
            if edges_changed:
                diff_edges = new_edges if old_edges is None else (old_edges ^ new_edges)
                for a, b in diff_edges:
                    affected_edge_keys.add(a)
                    affected_edge_keys.add(b)

        invalidated = []
        removed = []
        kept = []
        changed_topology = edges_changed
        with self._lock:
            self._capacity = capacity
            self._reap_disabled_locked()
            if not freeze_evictions:
                self._regular_targets = validated
            # 租约只扩展物理目标，不能通过 pinned 超额通道。存续期间固定原规格。
            effective_validated = validated.copy()
            for record in self._lease_records.values():
                effective_validated.update(record["insts"])
            raw_priority = requested_priority.difference(self._lease_keys)
            ordered_targets = sorted(effective_validated, key=lambda k: (0 if k in raw_priority else 1))
            new_pending = dict(self._pending_adds) if freeze_evictions else {}
            if not freeze_evictions:
                for key, (shard, slot) in list(self._index.items()):
                    if slot.enabled and key not in effective_validated:
                        slot.epoch = self._next_epoch_locked(key)
                        slot.enabled = False
                        self._dirty.add(shard)
                        invalidated.append(key)
                        self._spec_refresh_hidden.discard(key)
                        removed.append(key)
                        changed_topology = True
            for key in ordered_targets:
                inst = effective_validated[key]
                entry = self._index.get(key)
                if entry is not None:
                    shard, slot = entry
                    if slot.enabled and slot.inst == inst:
                        kept.append(key)
                        new_pending.pop(key, None)
                    elif slot.enabled:
                        slot.epoch = self._next_epoch_locked(key)
                        slot.inst = inst
                        self._dirty.add(shard)
                        invalidated.append(key)
                        changed_topology = True
                        new_pending.pop(key, None)
                    else:
                        new_pending[key] = inst
                else:
                    new_pending[key] = inst
            self._pending_adds = new_pending
            # 按冻结后的有效已启用与待接纳集合过滤优先级，既防无效旧键误触发溢出，也保冻结态在位安全腿。
            effective_keys = {k for k, (_, s) in self._index.items() if s.enabled} | set(self._pending_adds)
            self._priority_keys = frozenset(k for k in raw_priority if k in effective_keys)
            self._reap_disabled_locked()
            admitted = self._admit_pending_locked()
            if admitted:
                changed_topology = True
            if changed_topology:
                for mk in set(invalidated) | set(admitted) | affected_edge_keys:
                    self._invalidate_eval(mk)
            enabled, unsub_pending = self._occupied_counts_locked()
            pending_count = len(self._pending_adds)
        if invalidated:
            self.bus.invalidate(invalidated)
        if changed_topology:
            self._compile()
        if changed_topology or pending_count:
            self._wake()
        return dict(
            added=admitted,
            removed=removed,
            kept=kept,
            pending_adds=pending_count,
            occupied=enabled + unsub_pending,
        )

    def unsubscribe(self, market_key):
        self._configure(market_key, None)

    def replace_instrument(self, inst):
        """替换已有市场的规格或恢复订阅；旧代在调用返回前失效，复用统一排队/退订屏障与容量守恒。"""
        self._validate(inst)
        self._configure(inst.market.key, replace(inst))

    def _configure(self, key, inst):
        invalidated = False
        changed_topology = False
        with self._lock:
            self._reap_disabled_locked()
            entry = self._index.get(key)
            if inst is None:
                self._regular_targets.pop(key, None)
                self._spec_refresh_hidden.discard(key)
                self._pending_adds.pop(key, None)
                if entry is None:
                    return
                shard, slot = entry
                if slot.enabled:
                    slot.epoch = self._next_epoch_locked(key)
                    slot.enabled = False
                    self._dirty.add(shard)
                    self._invalidate_eval(key)
                    invalidated = True
                    changed_topology = True
                self._reap_disabled_locked()
                admitted = self._admit_pending_locked()
                if admitted:
                    changed_topology = True
                    for mk in admitted:
                        self._invalidate_eval(mk)
            else:
                self._regular_targets[key] = inst
                if entry is not None and entry[1].enabled:
                    shard, slot = entry
                    slot.epoch = self._next_epoch_locked(key)
                    slot.inst = inst
                    self._dirty.add(shard)
                    self._invalidate_eval(key)
                    invalidated = True
                    changed_topology = True
                else:
                    # 已被回收或处于退订屏障中的槽统一进入待接纳队列，绝不绕过退订 ACK 或容量上限。
                    self._pending_adds[key] = inst
                    admitted = self._admit_pending_locked()
                    if admitted:
                        changed_topology = True
                        for mk in admitted:
                            self._invalidate_eval(mk)
                    invalidated = True
        if invalidated:
            self.bus.invalidate((key,))
        if changed_topology:
            self._compile()
        self._wake()

    def _wake(self):
        writer = self._signal
        if writer is not None:
            try:
                writer.send(b"x")
            except OSError:
                pass  # 缓冲已满时 selector 已有唤醒，关闭期间不再需要唤醒。

    def _gap(self, feed, raw, state, notify=True):
        shard = feed.shard
        with self._lock:
            slot = shard.slots[raw]
            if feed is shard.warming:
                raise ws_wire.ProtocolError("warming_book_gap")
            if shard.active is not feed or slot.epoch != state.epoch:
                return
            slot.epoch = self._next_epoch_locked(state.inst.market.key)
            if shard.warming is not None:
                self._dirty.add(shard)
            self._invalidate_eval(state.inst.market.key)
        if notify:
            self.bus.invalidate((state.inst.market.key,))
        if self._router is not None:
            self._router._on_py_gap(state.inst.market.key)
        feed.sync((raw,))

    def _invalidate_eval(self, key):
        self._eval_gen += 1
        eval_state = self._eval_state
        if not eval_state:
            return
        eval_state.pop(key, None)
        for mk in self.bus.peer_keys(key):
            eval_state.pop(mk, None)

    def _can_skip_eval_locked(self, key, view, now, *, top_only=False):
        if not fresh_book(view, now, 1.0):
            return False
        state = self._eval_state.get(key)
        if state is None:
            return False
        graph_obj, saved_skew, my_epoch, eval_now, eval_ex_ms, min_fresh_until, half_margin, had_active = state
        if top_only and had_active:
            return False
        if (graph_obj is not self.bus._edges or saved_skew != self.bus.max_skew_ms
                or my_epoch != (view.shard_epoch, view.slot_epoch)):
            return False
        if not (eval_now <= now < min_fresh_until):
            return False
        ex_ms = view.exchange_ms or round(view.exchange_at * 1000)
        return (abs(ex_ms - eval_ex_ms) < half_margin
                and not self.bus.has_expired_floor(key, now))

    def _reveal_spec_locked(self, key, shard, feed, view, now):
        if (key in self._spec_refresh_hidden
                and (view.shard_epoch, view.slot_epoch) == (shard.epoch, self._index[key][1].epoch)
                and fresh_book(view, now, 1.0) and _fresh_receipt(view, 1.0)):
            self._spec_refresh_hidden.remove(key)
            self._topology_ver += 1

    def _record_stage_timing(self, parse_ns: int, cand_ns: int, frames: int, cand_updates: int):
        self._stage_parse_ns += parse_ns
        self._stage_cand_ns += cand_ns
        self._stage_frames += frames
        self._stage_batches += 1
        self._stage_cand_updates += cand_updates
        self._stage_parse_ms.append(parse_ns / 1_000_000.0)
        self._stage_cand_ms.append(cand_ns / 1_000_000.0)

    def stage_timing_metrics(self) -> dict:
        """返回 exec-ws-books 两段耗时占比与分位统计（D1 口径校准）。"""
        def _summary(samples):
            vals = sorted(samples)
            if not vals:
                return dict(count=0, p50=0.0, p95=0.0, max=0.0)
            n = len(vals)
            return dict(
                count=n,
                p50=round(vals[(n - 1) // 2], 4),
                p95=round(vals[(95 * n - 1) // 100], 4),
                max=round(vals[-1], 4),
            )

        parse_ns = self._stage_parse_ns
        cand_ns = self._stage_cand_ns
        check_top_ns = self._stage_check_top_ns
        total_ns = parse_ns + cand_ns
        return dict(
            parse_book_total_ms=round(parse_ns / 1_000_000.0, 3),
            candidate_eval_total_ms=round(cand_ns / 1_000_000.0, 3),
            check_top_total_ms=round(check_top_ns / 1_000_000.0, 3),
            parse_book_share=round(parse_ns / total_ns, 4) if total_ns > 0 else 0.0,
            candidate_eval_share=round(cand_ns / total_ns, 4) if total_ns > 0 else 0.0,
            frames_handled=self._stage_frames,
            batches=self._stage_batches,
            candidate_updates=self._stage_cand_updates,
            parse_book_ms=_summary(list(self._stage_parse_ms)),
            candidate_eval_ms=_summary(list(self._stage_cand_ms)),
        )

    def _publish(self, feed, raw, state, view, *, batch_updates=None):
        if self.bus.drain_floor_changes is not None:
            self.bus.drain_floor_changes(blocking=False)
        shard = feed.shard
        key = state.inst.market.key
        with self._lock:
            slot = shard.slots.get(raw)
            if (slot is None or not slot.enabled or slot.epoch != state.epoch
                    or (view.shard_epoch, view.slot_epoch) != (feed.epoch, state.epoch)):
                return
            warming = feed is shard.warming
            if not warming and (feed is not shard.active or shard.epoch != feed.epoch):
                return
            old = state.view
            invalid = not _accept_mono_for_state(feed, state, view)
            state.revision += 1
            if invalid:
                state.view = None
                if not warming:
                    self._invalidate_eval(key)
            else:
                state.view = view
            if warming:
                return
            if not invalid:
                now = time.time()
                if state.ack is True:
                    self._reveal_spec_locked(key, shard, feed, view, now)
                if old is not None and old.bids is view.bids and old.asks is view.asks:
                    changed = depth_changed = top_px_changed = False
                else:
                    changed = old is None or old.bids != view.bids or old.asks != view.asks
                    top_px_changed = (changed and (old is None
                                                   or old.bids[0][0] != view.bids[0][0]
                                                   or old.asks[0][0] != view.asks[0][0]))
                    depth_changed = changed and (old is None or old.bids[1:] != view.bids[1:]
                                                 or old.asks[1:] != view.asks[1:]
                                                 or old.bids[0][1] != view.bids[0][1]
                                                 or old.asks[0][1] != view.asks[0][1])
                no_batch_pending = batch_updates is None or key not in batch_updates
                skip_clean = (not changed and not depth_changed and no_batch_pending
                              and self._can_skip_eval_locked(key, view, now, top_only=False))
                skip_top = (changed and not top_px_changed and no_batch_pending
                            and self._can_skip_eval_locked(key, view, now, top_only=True))
                if not skip_clean and not skip_top:
                    self._invalidate_eval(key)
        if invalid:
            if batch_updates is not None:
                batch_updates.pop(key, None)
            self.bus.invalidate((key,))
            return
        shard.failures = 0
        if self._router is not None:
            self._router._on_py_publish(key, view, now)
        ct0 = time.perf_counter_ns()
        self.bus.check_top(key, old, view, now)
        self._stage_check_top_ns += max(0, time.perf_counter_ns() - ct0)
        if skip_clean:
            return
        if skip_top:
            if not self.bus.has_active(key):
                return
            with self._lock:
                self._invalidate_eval(key)
        if batch_updates is not None:
            prev = batch_updates.get(key)
            if prev is None:
                batch_updates[key] = (view, changed, depth_changed, now)
            else:
                batch_updates[key] = (view, prev[1] or changed, prev[2] or depth_changed, now)
            return
        self._update_candidates(key, view, now, depth_changed=depth_changed, changed=changed)

    def _update_candidates(self, key, view, now, **changes):
        if self._router is not None:
            self._router._update_candidates(key, view, now, **changes)
            return
        if not fresh_book(view, now, 1.0):
            with self._lock:
                self._invalidate_eval(key)
            self.bus.clear_key(key)
            return
        graph_obj, peers, max_skew_ms = self.bus.peer_snapshot(key)
        if not peers:
            return
        snap = {}
        has_future_peer = False
        index_get = self._index.get
        with self._lock:
            self._invalidate_eval(key)
            gen = self._eval_gen
            for mk in peers:
                entry = index_get(mk)
                if entry is None:
                    continue
                shard, slot = entry
                active = shard.active
                if not slot.enabled or active is None:
                    continue
                state = active.states.get(slot.inst.market.raw_symbol)
                v = state.view if state and state.ack else None
                if v is None or (v.shard_epoch, v.slot_epoch) != (shard.epoch, slot.epoch):
                    continue
                if not (v.exchange_at > 0 and 0 <= now - v.received_at <= 1.0 and 0 <= now - v.exchange_at <= 1.0):
                    if mk != key and v.exchange_at > 0 and (now < v.received_at or now < v.exchange_at):
                        has_future_peer = True
                    continue
                snap[mk] = (slot.inst, v, (mk, shard.epoch, slot.epoch), state.revision,
                            v.exchange_ms or round(v.exchange_at * 1000))
        if key not in snap:
            self.bus.clear_key(key)
            return
        self.bus.update(key, view.received_at, self.read_books, now,
                        fast_snap=snap, token_factory=BookToken, **changes)
        # 记录本帧精确边界：后续无顶档价格变动且无活跃越线、未逼近时钟偏斜/失鲜边界的增量可等价跳过重算。
        if not has_future_peer and math.isfinite(max_skew_ms) and max_skew_ms > 0:
            had_active = self.bus.has_active(key)
            _nextafter = math.nextafter
            _ninf = -math.inf
            my_entry = snap[key]
            my_ms = my_entry[4]
            min_fresh_until = _nextafter(
                (view.received_at if view.received_at <= view.exchange_at else view.exchange_at) + 1.0,
                _ninf,
            )
            half_margin = max_skew_ms * 0.5
            for mk, entry in snap.items():
                if mk == key:
                    continue
                pv = entry[1]
                peer_exp = _nextafter(
                    (pv.received_at if pv.received_at <= pv.exchange_at else pv.exchange_at) + 1.0,
                    _ninf,
                )
                if peer_exp < min_fresh_until:
                    min_fresh_until = peer_exp
                diff = abs(my_ms - entry[4])
                margin = (max_skew_ms - diff) * 0.5 if diff <= max_skew_ms else (diff - max_skew_ms) * 0.5
                if margin < half_margin:
                    half_margin = margin
            if half_margin > 0:
                with self._lock:
                    if self._eval_gen == gen and graph_obj is self.bus._edges:
                        self._eval_state[key] = (graph_obj, max_skew_ms, (view.shard_epoch, view.slot_epoch),
                                                 now, my_ms, min_fresh_until, half_margin, had_active)

    def _detach(self, feed):
        shard = feed.shard
        with self._lock:
            active = feed is shard.active
            if active:
                shard.epoch += 1
                self._has_disabled = True
                shard.active = None
                for k in shard.keys:
                    self._invalidate_eval(k)
            elif feed is shard.warming:
                shard.warming = None
                self._has_disabled = True
        if active:
            self.bus.invalidate(shard.keys)

    def _rotate(self, shard, now=None):
        """正常轮换等待全部快照追平。旧连接先断时，备用连接逐合约恢复。"""
        feed = shard.warming
        if feed is None:
            return None
        with self._lock:
            if now is None:
                now = time.time()
            ready = []
            for raw, slot in shard.slots.items():
                if not slot.enabled:
                    continue
                state = feed.states.get(raw)
                if not state or not state.ack or state.epoch != slot.epoch or state.view is None:
                    if shard.active is None:
                        continue
                    return None
                v = state.view
                key = slot.inst.market.key
                mono_required = key in self._lease_keys or key in self._spec_refresh_hidden
                if not fresh_book(v, now, 1.0) or (mono_required and not _fresh_receipt(v, 1.0)):
                    if shard.active is None:
                        continue
                    return None
                prior = shard.active.states.get(raw) if shard.active else None
                if prior and prior.view and (prior.last_u > state.last_u or prior.stamp > state.stamp):
                    return None
                ready.append((slot.inst.market.key, prior.view if prior else None, v))
            old = shard.active
            shard.epoch, shard.active, shard.warming = feed.epoch, feed, None
            for key, _, view in ready:
                self._reveal_spec_locked(key, shard, feed, view, now)
            self._has_disabled = True
            for k in shard.keys:
                self._invalidate_eval(k)
        for key, prior, view in ready:
            self.bus.check_top(key, prior, view, now)
            self._update_candidates(key, view, now)
        return old

    def start(self):
        with self._lifecycle:
            if self._thread is not None:
                raise RuntimeError("engine_already_started")
            self._stop.clear()
            reader, self._signal = socket.socketpair()
            reader.setblocking(False)
            self._signal.setblocking(False)
            self._thread = threading.Thread(target=self._run, args=(reader,), name="exec-ws-books", daemon=True)
            self._thread.start()
        return self

    def request_stop(self):
        self._stop.set()
        self._wake()

    def stop(self):
        with self._lifecycle:
            if self._thread is None:
                return
            self._stop.set()
            self._wake()
            self._thread.join()
            self._thread = None

    def _dial(self, jobs, results):
        while not self._stop.is_set():
            shard = jobs.get()
            if shard is None or self._stop.is_set():
                return
            headers = {"X-Gate-Size-Decimal": "1"} if shard.exchange == "gate" else {}
            try:
                wire = ws_wire.connect(self._urls[shard.exchange], headers=headers, ssl_context=self._context)
            except (OSError, ValueError, EOFError):
                wire = None
            results.put((shard, wire))
            self._wake()

    @staticmethod
    def _backoff(shard):
        shard.failures = min(shard.failures + 1, 6)
        shard.retry = time.monotonic() + min(30, 0.5 * 2 ** shard.failures)

    def _run(self, reader):
        jobs, results = queue.Queue(), queue.SimpleQueue()
        dialer = threading.Thread(target=self._dial, args=(jobs, results), name="exec-ws-dial", daemon=True)
        dialer.start()
        feeds, closing, sel_events = set(), {}, {}
        selector = selectors.DefaultSelector()
        selector.register(reader, READ)

        def drop(feed):
            self._detach(feed)
            feeds.remove(feed)
            sel_events.pop(feed, None)
            wire = feed.wire
            selector.unregister(wire.sock)
            if wire.closing and not wire.closed and wire.out_size and not self._stop.is_set():
                closing[wire] = time.monotonic() + 1
                selector.register(wire.sock, wire.want_send or WRITE, wire)
            else:
                wire.close()

        try:
            while not self._stop.is_set():
                now = time.monotonic()
                with self._lock:
                    reaped = self._reap_disabled_locked()
                    admitted = self._admit_pending_locked() if reaped or self._pending_adds else []
                    dirty, self._dirty = self._dirty, set()
                if dirty or reaped or admitted:
                    self._compile()
                while not results.empty():
                    shard, wire = results.get()
                    shard.dialing = False
                    if wire is None:
                        self._backoff(shard)
                        continue
                    epoch = shard.epoch + int(shard.active is not None)
                    feed = _Feed(self, shard, wire, epoch)
                    with self._lock:
                        self._has_disabled = True
                        if shard.active is None:
                            shard.active = feed
                        else:
                            shard.warming = feed
                    feeds.add(feed)
                    ev = wire.events
                    sel_events[feed] = ev
                    selector.register(wire.sock, ev, feed)
                    dirty.add(shard)
                for shard in self._shards:
                    if not shard.slots:
                        if shard.active is not None and not shard.active.states and not shard.active.pending_topics:
                            drop(shard.active)
                        if shard.warming is not None and not shard.warming.states and not shard.warming.pending_topics:
                            drop(shard.warming)
                        continue
                    active = shard.active
                    age = now - active.started if active else 0
                    rotate = shard.exchange in BINANCE_LIKE and age >= 22 * 3600 + shard.index * 137 % 2400
                    if rotate and age >= 23 * 3600 - 1:
                        drop(active)
                        active = None
                    if (active is None or rotate) and not shard.dialing and not shard.warming and now >= shard.retry:
                        shard.dialing = True
                        jobs.put(shard)
                immediate = any(f.more for f in feeds)
                events = {k.data: mask for k, mask in selector.select(0 if immediate or dirty else 0.2)}
                self.bus.check_hedge(time.time())
                if None in events:
                    reader.recv(65536)
                for wire, deadline in list(closing.items()):
                    try:
                        if wire in events:
                            if wire.want_recv == WRITE:
                                wire.receive()
                            if not wire.closed:
                                wire.flush()
                                selector.modify(wire.sock, wire.want_send or WRITE, wire)
                        if not wire.closed and wire.out_size and time.monotonic() < deadline:
                            continue
                    except Exception:
                        pass
                    del closing[wire]
                    with suppress(KeyError, ValueError, OSError):
                        selector.unregister(wire.sock)
                    with suppress(OSError):
                        wire.close()
                for feed in tuple(feeds):
                    if feed not in feeds:
                        continue
                    try:
                        if feed.shard in dirty:
                            feed.sync()
                        feed.service(events.get(feed, 0))
                        feed.heartbeat(time.monotonic())
                        ev = feed.wire.events
                        if ev != sel_events.get(feed):
                            selector.modify(feed.wire.sock, ev, feed)
                            sel_events[feed] = ev
                    except FEED_ERRORS:
                        drop(feed)
                        self._backoff(feed.shard)
                        continue
                    if feed.shard.warming is feed:
                        old = self._rotate(feed.shard)
                        if old:
                            drop(old)
        finally:
            self._stop.set()
            for feed in tuple(feeds):
                drop(feed)
            for wire in closing:
                wire.close()
            selector.close()
            jobs.put(None)
            dialer.join()
            while not results.empty():
                _, wire = results.get()
                if wire:
                    wire.close()
            for shard in self._shards:
                shard.dialing = False
            reader.close()
            self._signal.close()
            self._signal = None
