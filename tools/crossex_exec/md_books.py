"""Rust crossex-md WS 盘口桥接（MdBooks）与按所正交路由（HybridWsRouter）。

职责硬边界（严守阶段 2 L3 冻结蓝图）：
- Python MdBooks 保持物理槽账本、slot_epoch、reconcile、LeaseTable 租约接口、
  CandidateBus、aster 旁观保留与 _exact_decimal_tick_le 的唯一同步权威（零同步 RPC）；
- Rust 仅负责 WS 连接/分片/增量建簿/双时钟打戳并经 UDS 推送顶 5 档原始十进制字节；
- okx/gate contract_size 缩放与 Decimal 构造留在 Python 惰性薄镜像完成（0 精度漂移）；
- 全部读路径永久无条件强制单调钟新鲜度校验（三道时钟回拨防线）；
- UDS 断连立即原子 fail-closed（镜像全清返 inactive_book + bus.invalidate + 冻结 unsub_pending）。
"""

from collections import Counter, deque
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation, MIN_ETINY, ROUND_HALF_EVEN
import math
import threading
import time

from tools.fill_sim.core import Book, dec
from ._parse import (
    method_unhooked,
    risk_decimal_context,
    stage3_perf_fast_path_enabled,
    stage3c_perf_fast_path_enabled,
    stage3d_perf_fast_path_enabled,
)
from . import _md_layout as L
from .md_link import MdLink, encode_json_frame
from .md_shadow import WsShadowComparator
from .policy import Instrument, validate_spec
from .trigger_bus import CandidateBus, _ORIG_BUS_CHECK_TOP, fresh_book
from .ws_books import (
    ALL_URLS,
    DATA_ERRORS,
    DEX_WS_URLS,
    LEASE_EXCHANGES,
    BookToken,
    LeaseGrant,
    WsBooks,
    _LeaseOnlyInstrument,
    _groups,
)

_ALL_VENUES = frozenset(ALL_URLS)
_ZERO = Decimal(0)


def _scale_qty(raw_qty: bytes, factor) -> Decimal:
    q = Decimal(raw_qty.decode('ascii'))
    if not q.is_finite():
        raise ValueError('nonfinite_number')
    if factor != 1:
        q = q * factor
    elif isinstance(factor, Decimal):
        unit_exp = factor.as_tuple().exponent
        if unit_exp:
            exponent = max(MIN_ETINY, q.as_tuple().exponent + unit_exp)
            q = q + Decimal((0, (0,), exponent))
        else:
            q = +q
    else:
        q = +q
    return q


def _materialize_levels(raw_levels: tuple[tuple[bytes, bytes], ...], factor) -> tuple[tuple[Decimal, Decimal], ...]:
    out = []
    for raw_px, raw_qty in raw_levels:
        p = Decimal(raw_px.decode('ascii'))
        if not p.is_finite() or p <= _ZERO:
            raise ValueError('invalid_level')
        q = _scale_qty(raw_qty, factor)
        if q < _ZERO:
            raise ValueError('invalid_level')
        out.append((p, q))
    return tuple(out)


def _split_levels_blob(blob: bytes, bid_n: int, ask_n: int):
    """仅在极少数真正访问 .bids/.asks 时才从紧凑 raw_levels_blob 切分顶 5 档原始字节。"""
    pos = 0
    total = len(blob)
    bids = []
    for _ in range(bid_n):
        if pos >= total:
            raise ValueError('invalid_level')
        px_len = blob[pos]
        pos += 1
        if pos + px_len >= total:
            raise ValueError('invalid_level')
        px = blob[pos:pos + px_len]
        pos += px_len
        qty_len = blob[pos]
        pos += 1
        if pos + qty_len > total:
            raise ValueError('invalid_level')
        qty = blob[pos:pos + qty_len]
        pos += qty_len
        bids.append((px, qty))
    asks = []
    for _ in range(ask_n):
        if pos >= total:
            raise ValueError('invalid_level')
        px_len = blob[pos]
        pos += 1
        if pos + px_len >= total:
            raise ValueError('invalid_level')
        px = blob[pos:pos + px_len]
        pos += px_len
        qty_len = blob[pos]
        pos += 1
        if pos + qty_len > total:
            raise ValueError('invalid_level')
        qty = blob[pos:pos + qty_len]
        pos += qty_len
        asks.append((px, qty))
    return tuple(bids), tuple(asks)


class _LazyBookView:
    """惰性 Decimal 薄镜像：IPC 收包零 Decimal 解析，仅在评估/读盘口按需物化并缓存顶 5 档。"""

    __slots__ = (
        '_raw_bids',
        '_raw_asks',
        '_levels_blob',
        '_bid_n',
        '_ask_n',
        'raw_top_bid_px',
        'raw_top_ask_px',
        '_factor',
        '_bids',
        '_asks',
        'received_at',
        'exchange_at',
        'shard_epoch',
        'slot_epoch',
        'exchange_ms',
        'received_mono',
    )

    def __init__(
        self,
        raw_bids: tuple[tuple[bytes, bytes], ...] | None,
        raw_asks: tuple[tuple[bytes, bytes], ...] | None,
        factor,
        *,
        received_at: float,
        exchange_at: float,
        shard_epoch: int,
        slot_epoch: int,
        exchange_ms: int,
        received_mono: float,
        cached_bids: tuple | None = None,
        cached_asks: tuple | None = None,
        levels_blob: bytes | None = None,
        bid_n: int = 0,
        ask_n: int = 0,
        raw_top_bid_px: bytes | None = None,
        raw_top_ask_px: bytes | None = None,
    ):
        self._raw_bids = raw_bids
        self._raw_asks = raw_asks
        self._levels_blob = levels_blob
        self._bid_n = bid_n
        self._ask_n = ask_n
        if raw_top_bid_px is not None:
            self.raw_top_bid_px = raw_top_bid_px
        else:
            self.raw_top_bid_px = raw_bids[0][0] if raw_bids else b''
        if raw_top_ask_px is not None:
            self.raw_top_ask_px = raw_top_ask_px
        else:
            self.raw_top_ask_px = raw_asks[0][0] if raw_asks else b''
        self._factor = factor
        self._bids = cached_bids
        self._asks = cached_asks
        self.received_at = received_at
        self.exchange_at = exchange_at
        self.shard_epoch = shard_epoch
        self.slot_epoch = slot_epoch
        self.exchange_ms = exchange_ms
        self.received_mono = received_mono

    @classmethod
    def from_levels_blob(
        cls,
        raw_levels_blob: bytes,
        bid_n: int,
        ask_n: int,
        raw_top_bid_px: bytes,
        raw_top_ask_px: bytes,
        factor,
        *,
        received_at: float,
        exchange_at: float,
        shard_epoch: int,
        slot_epoch: int,
        exchange_ms: int,
        received_mono: float,
    ) -> '_LazyBookView':
        view = cls.__new__(cls)
        view._raw_bids = None
        view._raw_asks = None
        view._levels_blob = raw_levels_blob
        view._bid_n = bid_n
        view._ask_n = ask_n
        view.raw_top_bid_px = raw_top_bid_px
        view.raw_top_ask_px = raw_top_ask_px
        view._factor = factor
        view._bids = None
        view._asks = None
        view.received_at = received_at
        view.exchange_at = exchange_at
        view.shard_epoch = shard_epoch
        view.slot_epoch = slot_epoch
        view.exchange_ms = exchange_ms
        view.received_mono = received_mono
        return view

    @classmethod
    def _from_levels_blob_pos(
        cls,
        raw_levels_blob: bytes,
        bid_n: int,
        ask_n: int,
        raw_top_bid_px: bytes,
        raw_top_ask_px: bytes,
        factor,
        received_at: float,
        exchange_at: float,
        shard_epoch: int,
        slot_epoch: int,
        exchange_ms: int,
        received_mono: float,
    ) -> '_LazyBookView':
        view = cls.__new__(cls)
        view._raw_bids = None
        view._raw_asks = None
        view._levels_blob = raw_levels_blob
        view._bid_n = bid_n
        view._ask_n = ask_n
        view.raw_top_bid_px = raw_top_bid_px
        view.raw_top_ask_px = raw_top_ask_px
        view._factor = factor
        view._bids = None
        view._asks = None
        view.received_at = received_at
        view.exchange_at = exchange_at
        view.shard_epoch = shard_epoch
        view.slot_epoch = slot_epoch
        view.exchange_ms = exchange_ms
        view.received_mono = received_mono
        return view

    def _ensure_raw_levels(self) -> None:
        if self._raw_bids is None or self._raw_asks is None:
            blob = self._levels_blob
            if blob is None:
                self._raw_bids = ()
                self._raw_asks = ()
            else:
                self._raw_bids, self._raw_asks = _split_levels_blob(blob, self._bid_n, self._ask_n)

    @property
    def bids(self) -> tuple[tuple[Decimal, Decimal], ...]:
        val = self._bids
        if val is None:
            if self._raw_bids is None:
                self._ensure_raw_levels()
            val = _materialize_levels(self._raw_bids, self._factor)
            self._bids = val
        return val

    @property
    def asks(self) -> tuple[tuple[Decimal, Decimal], ...]:
        val = self._asks
        if val is None:
            if self._raw_asks is None:
                self._ensure_raw_levels()
            val = _materialize_levels(self._raw_asks, self._factor)
            self._asks = val
        return val

    def touch_copy(
        self,
        *,
        received_at: float,
        exchange_at: float,
        shard_epoch: int,
        slot_epoch: int,
        exchange_ms: int,
        received_mono: float,
    ) -> '_LazyBookView':
        view = _LazyBookView.__new__(_LazyBookView)
        view._raw_bids = self._raw_bids
        view._raw_asks = self._raw_asks
        view._levels_blob = self._levels_blob
        view._bid_n = self._bid_n
        view._ask_n = self._ask_n
        view.raw_top_bid_px = self.raw_top_bid_px
        view.raw_top_ask_px = self.raw_top_ask_px
        view._factor = self._factor
        view._bids = self._bids
        view._asks = self._asks
        view.received_at = received_at
        view.exchange_at = exchange_at
        view.shard_epoch = shard_epoch
        view.slot_epoch = slot_epoch
        view.exchange_ms = exchange_ms
        view.received_mono = received_mono
        return view

    def _touch_copy_pos(
        self,
        received_at: float,
        exchange_at: float,
        shard_epoch: int,
        slot_epoch: int,
        exchange_ms: int,
        received_mono: float,
    ) -> '_LazyBookView':
        view = _LazyBookView.__new__(_LazyBookView)
        view._raw_bids = self._raw_bids
        view._raw_asks = self._raw_asks
        view._levels_blob = self._levels_blob
        view._bid_n = self._bid_n
        view._ask_n = self._ask_n
        view.raw_top_bid_px = self.raw_top_bid_px
        view.raw_top_ask_px = self.raw_top_ask_px
        view._factor = self._factor
        view._bids = self._bids
        view._asks = self._asks
        view.received_at = received_at
        view.exchange_at = exchange_at
        view.shard_epoch = shard_epoch
        view.slot_epoch = slot_epoch
        view.exchange_ms = exchange_ms
        view.received_mono = received_mono
        return view


@dataclass(slots=True)
class _MdSlot:
    idx: int
    inst: Instrument
    epoch: int = 0
    enabled: bool = True
    ack: bool = False
    unsub_pending: bool = False
    remote_subscribed: bool = False
    shard_index: int | None = None
    rust_shard_epoch: int = 0
    view: _LazyBookView | None = None
    revision: int = 0
    last_received_mono: float = 0.0
    factor: object = None

    def __post_init__(self):
        if self.factor is None:
            ex = self.inst.market.exchange
            self.factor = dec(self.inst.spec.contract_size) if ex in ('okx', 'gate') else 1

    def reset_mirror(self):
        self.ack = False
        self.view = None
        self.rust_shard_epoch = 0
        self.last_received_mono = 0.0


@dataclass(slots=True)
class _ShardFeedInfo:
    shard_index: int
    rust_shard_epoch: int
    venue_id: int
    state: int
    last_rx_mono: float
    last_rx_wall: float


def _composite_shard_epoch(session_gen: int, rust_shard_epoch: int) -> int:
    return ((int(session_gen) & 0xFFFFFFFF) << 32) | (int(rust_shard_epoch) & 0xFFFFFFFF)


class MdBooks:
    """Drop-in 替代 WsBooks：Python 权威槽账本 + Rust crossex-md 盘口流惰性薄镜像。"""

    def __init__(
        self,
        instruments,
        *,
        bus=None,
        shard_size=80,
        urls=None,
        ssl_context=None,
        capacity=None,
        priority_keys=(),
        lighter_market_ids=None,
        link: MdLink | None = None,
        is_shadow: bool = False,
        mono_clock=time.monotonic,
        wall_clock=time.time,
        managed_by_router: bool = False,
        shadow_observer: WsShadowComparator | None = None,
    ):
        budgets = dict.fromkeys(ALL_URLS, 80)
        if isinstance(shard_size, dict):
            budgets.update(shard_size)
        else:
            budgets = dict.fromkeys(ALL_URLS, shard_size)
        if budgets.keys() != ALL_URLS.keys() or any(type(n) is not int or not 1 <= n <= 80 for n in budgets.values()):
            raise ValueError('invalid_shard_size')
        if capacity is not None and (type(capacity) is not int or capacity < 0):
            raise ValueError('invalid_capacity')

        self._budgets = budgets
        self._urls = dict(ALL_URLS, **(urls or {}))
        self._context = ssl_context
        self.bus = bus or CandidateBus()
        self._link = link
        self._is_shadow = bool(is_shadow)
        self._managed_by_router = bool(managed_by_router)
        self._router = None
        self._shadow_observer = shadow_observer
        self._mono = mono_clock
        self._clock = wall_clock

        self._lock = threading.Lock()
        self._lifecycle = threading.Lock()
        self._slots: dict[str, _MdSlot] = {}
        self._idx_to_key: dict[int, str] = {}
        self._idx_to_slot: dict[int, tuple[str, _MdSlot]] = {}
        self._local_idx_seq = 0
        self._pending_adds: dict[str, Instrument] = {}
        self._lease_gen = 0
        self._lease_records: dict[int, dict] = {}
        self._lease_keys: dict[str, set[int]] = {}
        self._lease_hidden: set[str] = set()
        self._spec_refresh_hidden: set[str] = set()
        self._regular_targets: dict[str, Instrument] = {}
        self._deferred_edges = frozenset()
        self._priority_keys = frozenset()
        self._capacity = capacity
        self._key_epoch: dict[str, int] = {}
        self._topology_ver = 0
        self._eval_state: dict[str, tuple] = {}
        self._eval_gen = 0
        self._hedge_ts_fault_gaps = 0
        self._lighter_market_ids = WsBooks._validate_lighter_market_ids(lighter_market_ids)

        self._connected = False
        self._session_gen = 0
        self._feed_states: dict[int, _ShardFeedInfo] = {}
        self._started = False
        self._metrics = Counter()
        self._watch_key: str | None = None

        # 统计两段耗时（IPC 解码/镜像更新 vs check_top+候选评估）
        self._stage_parse_ns = 0
        self._stage_cand_ns = 0
        self._stage_check_top_ns = 0
        self._stage_frames = 0
        self._stage_batches = 0
        self._stage_cand_updates = 0
        self._stage_parse_ms = deque(maxlen=256)
        self._stage_cand_ms = deque(maxlen=256)

        validated_init = {}
        for inst in instruments:
            self._validate(inst)
            key = inst.market.key
            if key in validated_init:
                raise ValueError('duplicate_market')
            validated_init[key] = replace(inst)

        with self._lock:
            self._priority_keys = frozenset(k for k in priority_keys if k in validated_init)
            self._regular_targets = validated_init.copy()
            if capacity is not None:
                self._pending_adds = validated_init
                self._admit_pending_locked()
            else:
                for inst in validated_init.values():
                    self._attach_slot_locked(inst)

        if not self._is_shadow and not self._managed_by_router:
            self._compile()

    def _attach_router(self, router) -> None:
        self._router = router

    def _alloc_idx_locked(self) -> int:
        if self._link is not None:
            return self._link.next_slot_idx()
        self._local_idx_seq += 1
        return self._local_idx_seq

    @staticmethod
    def _validate(inst):
        if inst.market.exchange not in ALL_URLS or inst.market.market_type != 'future':
            raise ValueError('unsupported_ws_market')
        is_dex = inst.market.exchange in DEX_WS_URLS
        validate_spec(inst.spec, inst.market, allow_usdc=is_dex, allow_unbounded_max_qty=is_dex)
        if dec(inst.common().tick) <= 0:
            raise ValueError('invalid_tick')
        if inst.market.exchange == 'bitget':
            list(_groups('bitget', [inst.market.raw_symbol], 'unsubscribe'))

    def _next_epoch_locked(self, key: str) -> int:
        epoch = self._key_epoch.get(key, -1) + 1
        self._key_epoch[key] = epoch
        return epoch

    def _attach_slot_locked(self, inst: Instrument) -> _MdSlot:
        key = inst.market.key
        idx = self._alloc_idx_locked()
        epoch = self._next_epoch_locked(key)
        slot = _MdSlot(idx=idx, inst=replace(inst), epoch=epoch, enabled=True)
        self._slots[key] = slot
        self._idx_to_key[idx] = key
        self._idx_to_slot[idx] = (key, slot)
        return slot

    def _slot_occupied_locked(self, slot: _MdSlot) -> bool:
        return bool(slot.enabled or slot.unsub_pending)

    def _occupied_counts_locked(self) -> tuple[int, int]:
        enabled = unsub_pending = 0
        for slot in self._slots.values():
            if slot.enabled:
                enabled += 1
            elif slot.unsub_pending:
                unsub_pending += 1
        return enabled, unsub_pending

    def _reap_disabled_locked(self) -> bool:
        reaped = False
        for key in list(self._slots):
            slot = self._slots[key]
            if self._slot_occupied_locked(slot):
                continue
            del self._slots[key]
            self._idx_to_key.pop(slot.idx, None)
            self._idx_to_slot.pop(slot.idx, None)
            reaped = True
        return reaped

    def _admit_pending_locked(self) -> list[str]:
        if not self._pending_adds:
            return []
        # 断连期间若有冻结中的 unsub_pending，绝不超容接纳新槽。
        enabled, unsub_pending = self._occupied_counts_locked()
        occupied = enabled + unsub_pending
        cap = self._capacity
        admitted = []
        ordered_keys = sorted(
            self._pending_adds,
            key=lambda k: (0 if k in self._priority_keys else 1),
        )
        for key in ordered_keys:
            slot = self._slots.get(key)
            if slot is not None:
                if slot.enabled:
                    del self._pending_adds[key]
                    continue
                if slot.unsub_pending:
                    continue
            is_priority = key in self._priority_keys
            effective_priority_count = sum(
                1 for pk in self._priority_keys
                if pk in self._pending_adds or (pk in self._slots and self._slots[pk].enabled)
            )
            allow_priority_overflow = is_priority and cap is not None and effective_priority_count > cap
            if cap is not None and occupied >= cap and not allow_priority_overflow:
                continue
            inst = self._pending_adds.pop(key)
            if slot is not None:
                slot.epoch = self._next_epoch_locked(key)
                slot.enabled = True
                slot.inst = replace(inst)
                slot.factor = dec(slot.inst.spec.contract_size) if slot.inst.market.exchange in ('okx', 'gate') else 1
                slot.reset_mirror()
            else:
                self._attach_slot_locked(inst)
            occupied += 1
            admitted.append(key)
        return admitted

    def _set_capacity_and_admit(self, new_cap: int | None) -> list[str]:
        """由 HybridWsRouter 在跨后端释放空位时回拨配额并接纳待排队槽。"""
        send_msgs = []
        with self._lock:
            self._capacity = new_cap
            self._reap_disabled_locked()
            admitted = self._admit_pending_locked()
            if admitted and self._connected:
                cat_entries = []
                for mk in admitted:
                    self._invalidate_eval(mk)
                    s = self._slots.get(mk)
                    if s is not None and s.enabled:
                        cat_entries.append(self._catalog_wire(s))
                        s.remote_subscribed = True
                        send_msgs.append((L.MSG_SUBSCRIBE, dict(idx=s.idx, slot_epoch=s.epoch)))
                if cat_entries:
                    send_msgs.insert(0, (L.MSG_CATALOG_UPSERT, dict(reset=False, entries=cat_entries)))
                self._maybe_append_watch_locked(admitted, send_msgs)
        self._send_control_batch(send_msgs)
        if admitted:
            self._compile()
        return admitted

    def _compile(self):
        if self._is_shadow:
            return
        if self._router is not None:
            self._router._compile_from_backend()
            return
        with self._lock:
            enabled = [
                (_LeaseOnlyInstrument(**vars(slot.inst)) if key in self._lease_hidden else slot.inst)
                for key, slot in self._slots.items() if slot.enabled
            ]
            self._topology_ver += 1
            topo_ver = self._topology_ver
            self._eval_gen += 1
        self.bus.compile(
            enabled,
            self.read_books,
            hedge_view=self._hedge_view,
            check_books=self.check_books,
            topology_version=topo_ver,
        )

    def _enabled_for_bus_locked(self) -> list[Instrument]:
        return [
            (_LeaseOnlyInstrument(**vars(slot.inst)) if key in self._lease_hidden else slot.inst)
            for key, slot in self._slots.items() if slot.enabled
        ]

    def _peek_view(self, key):
        with self._lock:
            if not self._connected:
                return None
            slot = self._slots.get(key)
            if slot and slot.enabled and slot.ack and slot.view is not None:
                expected_se = _composite_shard_epoch(self._session_gen, slot.rust_shard_epoch)
                if (slot.view.shard_epoch, slot.view.slot_epoch) == (expected_se, slot.epoch):
                    return slot.view
        return None

    def _hedge_view(self, key):
        view = self._peek_view(key)
        if view is None:
            return None
        # 强制单调钟新鲜度校验：即使系统墙钟被冻结或回拨，单调钟陈旧也立即令
        # register_hedge / check_hedge 判定失鲜并触发 maker_urgent。
        max_age = getattr(self.bus, '_hedge_max_age', 1.0)
        if not (isinstance(max_age, (int, float)) and math.isfinite(max_age) and max_age > 0):
            max_age = 1.0
        if not self._fresh_mono_receipt(view, max_age):
            return None
        return view

    def _fresh_mono_receipt(self, view: _LazyBookView, max_age: float) -> bool:
        stamp = view.received_mono
        if type(stamp) not in (float, int) or not math.isfinite(stamp) or stamp <= 0:
            return False
        age = self._mono() - stamp
        return math.isfinite(age) and 0.0 <= age <= max_age

    def _shard_last_rx_mono_locked(self, slot: _MdSlot) -> float | None:
        if slot.shard_index is not None:
            fs = self._feed_states.get(slot.shard_index)
            if fs is not None and fs.last_rx_mono > 0:
                return fs.last_rx_mono
        if slot.view is not None and slot.view.received_mono > 0:
            return slot.view.received_mono
        return None

    def set_lighter_market_ids(self, mapping):
        cleaned = WsBooks._validate_lighter_market_ids(mapping)
        clear_keys = []
        send_frames = []
        with self._lock:
            old = self._lighter_market_ids
            self._lighter_market_ids = cleaned
            for key, slot in self._slots.items():
                if slot.inst.market.exchange != 'lighter':
                    continue
                raw = slot.inst.market.raw_symbol
                if old.get(raw) != cleaned.get(raw):
                    slot.epoch = self._next_epoch_locked(key)
                    slot.reset_mirror()
                    self._invalidate_eval(key)
                    clear_keys.append(key)
                    if self._connected and slot.enabled:
                        send_frames.append((L.MSG_SUBSCRIBE, dict(idx=slot.idx, slot_epoch=slot.epoch)))
            connected = self._connected
        if clear_keys and not self._is_shadow:
            for key in clear_keys:
                self.bus.clear_key(key)
        if connected and self._link is not None:
            self._send_control_batch([
                (L.MSG_SET_LIGHTER_ROUTING, dict(market_ids=dict(cleaned))),
                *send_frames,
            ])

    def read_books(self, instruments, now, *, max_age=1.0, max_skew_ms=500, require_mono: bool = False):
        return self._read_books(instruments, now, max_age, max_skew_ms, build_books=True, require_mono=require_mono)

    def check_books(self, instruments, now, *, max_age=1.0, max_skew_ms=500, require_mono: bool = False):
        return self._read_books(instruments, now, max_age, max_skew_ms, build_books=False, require_mono=require_mono)

    def _read_single_locked(self, inst: Instrument, now: float, max_age: float):
        key = inst.market.key
        slot = self._slots.get(key)
        if slot is None:
            return None, 'unknown_market'
        if not self._connected or not slot.enabled or (slot.inst is not inst and slot.inst != inst):
            return None, 'inactive_book'
        view = slot.view if slot.ack else None
        cur_se = _composite_shard_epoch(self._session_gen, slot.rust_shard_epoch) if slot.rust_shard_epoch else 0
        if view is None or cur_se == 0 or (view.shard_epoch, view.slot_epoch) != (cur_se, slot.epoch):
            return None, 'book_epoch'
        # 三道回拨防线 #3：MdBooks 全部读路径永久无条件强制单调钟新鲜度！
        if not fresh_book(view, now, max_age) or not self._fresh_mono_receipt(view, max_age):
            return None, 'book_stale'
        return (view, (key, cur_se, slot.epoch), slot.inst, slot.revision), None

    def _read_books(self, instruments, now, max_age, max_skew_ms, *, build_books=True, require_mono: bool = False):
        instruments = tuple(instruments)
        if not (math.isfinite(max_age) and max_age > 0 and math.isfinite(max_skew_ms) and max_skew_ms > 0):
            return None, 'invalid_book_limits'
        if not instruments:
            return None, 'missing_book'
        views, epochs, specs, revisions = [], [], [], []
        with self._lock:
            for inst in instruments:
                item, err = self._read_single_locked(inst, now, max_age)
                if err is not None:
                    return None, err
                v, ep, sp, rev = item
                views.append(v)
                epochs.append(ep)
                specs.append(sp)
                revisions.append(rev)
        if len(views) >= 2:
            stamps = [v.exchange_ms or round(v.exchange_at * 1000) for v in views]
            if max(stamps) - min(stamps) > max_skew_ms:
                return None, 'book_skew'
        token = BookToken(
            tuple(epochs),
            tuple(v.received_at for v in views),
            tuple(revisions),
            tuple(v.received_mono for v in views),
        )
        if not build_books:
            return True, token
        books = []
        with risk_decimal_context(rounding=ROUND_HALF_EVEN):
            for inst, view in zip(specs, views):
                if inst.quantity_multiplier == '1':
                    books.append(Book(
                        [[str(p), str(q)] for p, q in view.bids],
                        [[str(p), str(q)] for p, q in view.asks],
                        view.received_at,
                        view.exchange_at,
                    ))
                else:
                    books.append(inst.common_book(Book(view.bids, view.asks, view.received_at, view.exchange_at)))
        return books, token

    def read_quiet_peer_book(self, inst, now, *, max_book_age=5.0, max_feed_silence=1.0):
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
            slot = self._slots.get(inst.market.key)
            if slot is None or not self._connected or not slot.enabled:
                return None
            if slot.inst is not inst and slot.inst != inst:
                return None
            view = slot.view if slot.ack else None
            cur_se = _composite_shard_epoch(self._session_gen, slot.rust_shard_epoch) if slot.rust_shard_epoch else 0
            if view is None or cur_se == 0 or (view.shard_epoch, view.slot_epoch) != (cur_se, slot.epoch):
                return None
            last_rx_f = self._shard_last_rx_mono_locked(slot)
            if last_rx_f is None:
                return None
            try:
                rx_f = float(view.received_at)
                ex_f = float(view.exchange_at)
                last_rx_f = float(last_rx_f)
            except (TypeError, ValueError, ArithmeticError):
                return None
            if not (math.isfinite(rx_f) and math.isfinite(ex_f) and math.isfinite(last_rx_f)):
                return None
            local_age = now_f - rx_f
            exch_age = now_f - ex_f
            if local_age < 0 or exch_age < 0 or local_age > max_age_f or exch_age > max_age_f:
                return None
            if not self._fresh_mono_receipt(view, max_age_f):
                return None
            mono_age = self._mono() - last_rx_f
            if not math.isfinite(mono_age) or mono_age < 0 or mono_age > silence_f:
                return None
            spec_inst = slot.inst
            bids, asks = view.bids, view.asks
            recv_at, exch_at = view.received_at, view.exchange_at
        with risk_decimal_context(rounding=ROUND_HALF_EVEN):
            if spec_inst.quantity_multiplier == '1':
                return Book(
                    [[str(p), str(q)] for p, q in bids],
                    [[str(p), str(q)] for p, q in asks],
                    recv_at,
                    exch_at,
                )
            return spec_inst.common_book(Book(bids, asks, recv_at, exch_at))

    def book_age_snapshot(self, inst, now) -> tuple[float, float] | None:
        with self._lock:
            slot = self._slots.get(inst.market.key)
            if slot is None or not self._connected or not slot.enabled:
                return None
            if slot.inst is not inst and slot.inst != inst:
                return None
            view = slot.view if slot.ack else None
            cur_se = _composite_shard_epoch(self._session_gen, slot.rust_shard_epoch) if slot.rust_shard_epoch else 0
            if view is None or cur_se == 0 or (view.shard_epoch, view.slot_epoch) != (cur_se, slot.epoch):
                return None
            return float(now - view.received_at), float(now - view.exchange_at)

    def hedge_stale_status(self, inst, now, max_age=1.0, expected_epoch=None, *, require_mono: bool = False):
        try:
            now_f = float(now)
            max_age_f = float(max_age)
        except (TypeError, ValueError, ArithmeticError):
            return 'invalid_book_limits', None, None, None
        if not (math.isfinite(now_f) and math.isfinite(max_age_f) and max_age_f > 0):
            return 'invalid_book_limits', None, None, None
        exp = None
        if expected_epoch is not None:
            exp = (
                tuple(expected_epoch[0]) if isinstance(expected_epoch[0], list) else expected_epoch[0],
                expected_epoch[1],
                expected_epoch[2],
            )
        with self._lock:
            slot = self._slots.get(inst.market.key)
            if slot is None:
                return 'unknown_market', None, None, None
            if not self._connected or not slot.enabled or (slot.inst is not inst and slot.inst != inst):
                return 'inactive_book', None, None, None
            cur_se = _composite_shard_epoch(self._session_gen, slot.rust_shard_epoch) if slot.rust_shard_epoch else 0
            if cur_se == 0:
                if slot.shard_index is not None:
                    fs = self._feed_states.get(slot.shard_index)
                    if fs is not None and fs.state == L.FEED_STATE_DOWN:
                        return 'inactive_book', None, None, None
                return 'book_epoch', None, None, (inst.market.key, 0, slot.epoch)
            current_epoch = (inst.market.key, cur_se, slot.epoch)
            if exp is not None and exp != current_epoch:
                return 'book_epoch', None, None, current_epoch
            view = slot.view if slot.ack else None
            if view is None or (view.shard_epoch, view.slot_epoch) != (cur_se, slot.epoch):
                return 'book_epoch', None, None, current_epoch
            last_rx_f = self._shard_last_rx_mono_locked(slot)
            if last_rx_f is None:
                return 'future_ts', None, None, current_epoch
            try:
                rx_f = float(view.received_at)
                ex_f = float(view.exchange_at)
                last_rx_f = float(last_rx_f)
            except (TypeError, ValueError, ArithmeticError):
                return 'future_ts', None, None, current_epoch
            if not (math.isfinite(rx_f) and math.isfinite(ex_f) and math.isfinite(last_rx_f)):
                return 'future_ts', None, None, current_epoch
            local_age = now_f - rx_f
            exch_age = now_f - ex_f
            if not (math.isfinite(local_age) and math.isfinite(exch_age)) or local_age < 0 or exch_age < 0:
                return 'future_ts', local_age, exch_age, current_epoch
            if local_age <= max_age_f and exch_age <= max_age_f:
                if not self._fresh_mono_receipt(view, max_age_f):
                    return 'feed_quiet_or_local_stall', local_age, exch_age, current_epoch
                return 'fresh', local_age, exch_age, current_epoch
            mono_age = self._mono() - last_rx_f
            if not math.isfinite(mono_age) or mono_age < 0 or mono_age > max_age_f:
                return 'feed_quiet_or_local_stall', local_age, exch_age, current_epoch
            if local_age <= max_age_f and exch_age > max_age_f:
                return 'exchange_ts_lag', local_age, exch_age, current_epoch
            return 'contract_quiet', local_age, exch_age, current_epoch

    def hedge_revision_snapshot(self, inst, expected_epoch=None):
        exp = None
        if expected_epoch is not None:
            exp = (
                tuple(expected_epoch[0]) if isinstance(expected_epoch[0], list) else expected_epoch[0],
                expected_epoch[1],
                expected_epoch[2],
            )
        with self._lock:
            slot = self._slots.get(inst.market.key)
            if slot is None or not self._connected or not slot.enabled:
                return None, None, None, None
            if slot.inst is not inst and slot.inst != inst:
                return None, None, None, None
            cur_se = _composite_shard_epoch(self._session_gen, slot.rust_shard_epoch) if slot.rust_shard_epoch else 0
            if cur_se == 0:
                return None, None, None, None
            current_epoch = (inst.market.key, cur_se, slot.epoch)
            if exp is not None and exp != current_epoch:
                return None, None, None, None
            view = slot.view if slot.ack else None
            if view is None or (view.shard_epoch, view.slot_epoch) != (cur_se, slot.epoch):
                return current_epoch, None, None, None
            return current_epoch, slot.revision, view.received_at, view.exchange_at

    def diagnose_book_stale(self, inst, now, max_age=1.0) -> str:
        with self._lock:
            slot = self._slots.get(inst.market.key)
            if slot is None:
                return 'unknown_market'
            if not self._connected or not slot.enabled or (slot.inst is not inst and slot.inst != inst):
                return 'inactive_book'
            cur_se = _composite_shard_epoch(self._session_gen, slot.rust_shard_epoch) if slot.rust_shard_epoch else 0
            view = slot.view if slot.ack else None
            if view is None or cur_se == 0 or (view.shard_epoch, view.slot_epoch) != (cur_se, slot.epoch):
                return 'book_epoch'
            local_age = now - view.received_at
            exch_age = now - view.exchange_at
            if local_age < 0 or exch_age < 0:
                return 'future_ts'
            if local_age <= max_age and exch_age > max_age:
                return 'exchange_ts_lag'
            last_rx = self._shard_last_rx_mono_locked(slot)
            if local_age > max_age or not self._fresh_mono_receipt(view, max_age):
                if last_rx is not None and 0.0 <= self._mono() - last_rx <= max_age:
                    return 'contract_quiet'
                return 'feed_quiet_or_local_stall'
            return 'fresh'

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

    def _active_markets_locked(self):
        return {
            key: slot.inst
            for key, slot in self._slots.items()
            if slot.enabled and key not in self._lease_hidden and key not in self._spec_refresh_hidden
        }

    def active_markets(self):
        with self._lock:
            return self._active_markets_locked()

    def active_markets_with_version(self):
        with self._lock:
            return self._active_markets_locked(), self._topology_ver

    def snapshot_markets(self):
        with self._lock:
            out = {key: slot.inst for key, slot in self._slots.items() if slot.enabled}
            out.update(self._pending_adds)
            return out

    def has_active_lease(self, key, *, generation=None) -> bool:
        with self._lock:
            slot = self._slots.get(key)
            return (
                slot is not None
                and slot.enabled is True
                and key in self._lease_keys
                and (generation is None or generation in self._lease_keys[key])
            )

    def _visible_edges(self, edges, *, restore_deferred=False):
        with self._lock:
            if restore_deferred:
                edges = edges | self._deferred_edges
            hidden = self._lease_hidden
            self._deferred_edges = (
                frozenset(edge for edge in edges if not hidden.isdisjoint(edge))
                if hidden else frozenset()
            )
            return edges - self._deferred_edges

    def _sync_lease_edges(self):
        if self._is_shadow:
            return
        if self._router is not None:
            self._router._sync_lease_edges()
            return
        edges, _ = self.bus.allowed_edges_snapshot()
        if edges is not None:
            visible = self._visible_edges(edges, restore_deferred=True)
            if visible != edges:
                self.bus.set_allowed_edges(visible)

    def try_lease(self, insts, *, ttl_s=60.0, capacity_total=None) -> LeaseGrant | None:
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

        send_msgs = []
        with self._lock:
            self._reap_disabled_locked()
            missing = set()
            for key, inst in requested.items():
                slot = self._slots.get(key)
                if slot is not None:
                    if slot.enabled:
                        if slot.inst != inst:
                            return None
                        continue
                    if slot.unsub_pending:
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
            if self._capacity is not None and len(self._priority_keys) > self._capacity:
                pinned = sum(
                    k in self._pending_adds or (k in self._slots and self._slots[k].enabled)
                    for k in self._priority_keys
                )
                if pinned > self._capacity:
                    return None

            created_at = self._clock()
            self._lease_gen += 1
            grant = LeaseGrant(self._lease_gen, tuple(requested), created_at, created_at + ttl_s)
            new_cat = []
            for key, inst in requested.items():
                if key in missing:
                    self._pending_adds.pop(key, None)
                    slot = self._attach_slot_locked(inst)
                    if self._connected:
                        new_cat.append(self._catalog_wire(slot))
                        slot.remote_subscribed = True
                        send_msgs.append((L.MSG_SUBSCRIBE, dict(idx=slot.idx, slot_epoch=slot.epoch)))
                if key in missing or key not in self._regular_targets:
                    self._lease_hidden.add(key)
                self._lease_keys.setdefault(key, set()).add(grant.generation)
            if new_cat:
                send_msgs.insert(0, (L.MSG_CATALOG_UPSERT, dict(reset=False, entries=new_cat)))
            self._maybe_append_watch_locked(missing, send_msgs)
            self._priority_keys = self._priority_keys.difference(requested)
            self._lease_records[grant.generation] = dict(
                keys=grant.keys, insts=requested, expires_at=grant.expires_at,
            )

        self._send_control_batch(send_msgs)
        self._sync_lease_edges()
        self._compile()
        return grant

    def release_lease(self, generation) -> bool:
        invalidated = []
        send_msgs = []
        with self._lock:
            record = self._lease_records.pop(generation, None)
            if record is None:
                return False
            for key in record['keys']:
                generations = self._lease_keys[key]
                generations.remove(generation)
                if generations:
                    continue
                del self._lease_keys[key]
                slot = self._slots.get(key)
                if key in self._regular_targets:
                    target = self._regular_targets[key]
                    if slot is not None and slot.inst != target:
                        slot.inst = replace(target)
                        slot.factor = dec(slot.inst.spec.contract_size) if slot.inst.market.exchange in ('okx', 'gate') else 1
                        slot.epoch = self._next_epoch_locked(key)
                        slot.reset_mirror()
                        self._invalidate_eval(key)
                        invalidated.append(key)
                        self._spec_refresh_hidden.add(key)
                        if self._connected:
                            slot.remote_subscribed = True
                            send_msgs.append((L.MSG_SUBSCRIBE, dict(idx=slot.idx, slot_epoch=slot.epoch)))
                    self._lease_hidden.discard(key)
                    self._topology_ver += 1
                    continue
                self._lease_hidden.discard(key)
                if slot is not None and slot.enabled:
                    slot.enabled = False
                    slot.epoch = self._next_epoch_locked(key)
                    slot.reset_mirror()
                    self._invalidate_eval(key)
                    invalidated.append(key)
                    if slot.remote_subscribed:
                        slot.unsub_pending = True
                        if self._connected:
                            send_msgs.append((L.MSG_UNSUBSCRIBE, dict(idx=slot.idx, slot_epoch=slot.epoch)))
            self._reap_disabled_locked()

        self._send_control_batch(send_msgs)
        if invalidated and not self._is_shadow:
            self.bus.invalidate(invalidated)
        self._sync_lease_edges()
        self._compile()
        return True

    def lease_ready(self, inst, now, *, max_age=1.0, max_skew_ms=500.0) -> BookToken | None:
        ok, token = self.check_books([inst], now, max_age=max_age, max_skew_ms=max_skew_ms, require_mono=True)
        return token if ok else None

    def reconcile(self, target_markets, *, capacity=192, allowed_edges=None, priority_keys=(),
                  freeze_evictions=False):
        validated = {}
        for key, inst in target_markets.items():
            self._validate(inst)
            if inst.market.key != key:
                raise ValueError('market_key_mismatch')
            validated[key] = replace(inst)
        if capacity is not None and (type(capacity) is not int or capacity < 0):
            raise ValueError('invalid_capacity')
        requested_priority = frozenset(priority_keys)

        edges_changed = False
        affected_edge_keys = set()
        if allowed_edges is not None and not self._is_shadow and self._router is None:
            old_edges, _ = self.bus.allowed_edges_snapshot()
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
        send_msgs = []
        with self._lock:
            self._capacity = capacity
            self._reap_disabled_locked()
            if not freeze_evictions:
                self._regular_targets = validated
            effective_validated = validated.copy()
            for record in self._lease_records.values():
                effective_validated.update(record['insts'])
            raw_priority = requested_priority.difference(self._lease_keys)
            ordered_targets = sorted(effective_validated, key=lambda k: (0 if k in raw_priority else 1))
            new_pending = dict(self._pending_adds) if freeze_evictions else {}
            if not freeze_evictions:
                for key, slot in list(self._slots.items()):
                    if slot.enabled and key not in effective_validated:
                        slot.epoch = self._next_epoch_locked(key)
                        slot.enabled = False
                        slot.reset_mirror()
                        if slot.remote_subscribed:
                            slot.unsub_pending = True
                            if self._connected:
                                send_msgs.append((L.MSG_UNSUBSCRIBE, dict(idx=slot.idx, slot_epoch=slot.epoch)))
                        invalidated.append(key)
                        self._spec_refresh_hidden.discard(key)
                        removed.append(key)
                        changed_topology = True
            for key in ordered_targets:
                inst = effective_validated[key]
                slot = self._slots.get(key)
                if slot is not None:
                    if slot.enabled and slot.inst == inst:
                        kept.append(key)
                        new_pending.pop(key, None)
                    elif slot.enabled:
                        slot.epoch = self._next_epoch_locked(key)
                        slot.inst = inst
                        slot.factor = dec(inst.spec.contract_size) if inst.market.exchange in ('okx', 'gate') else 1
                        slot.reset_mirror()
                        if self._connected:
                            slot.remote_subscribed = True
                            send_msgs.append((L.MSG_SUBSCRIBE, dict(idx=slot.idx, slot_epoch=slot.epoch)))
                        invalidated.append(key)
                        changed_topology = True
                        new_pending.pop(key, None)
                    else:
                        new_pending[key] = inst
                else:
                    new_pending[key] = inst
            self._pending_adds = new_pending
            effective_keys = {k for k, s in self._slots.items() if s.enabled} | set(self._pending_adds)
            self._priority_keys = frozenset(k for k in raw_priority if k in effective_keys)
            self._reap_disabled_locked()
            admitted = self._admit_pending_locked()
            if admitted:
                changed_topology = True
                if self._connected:
                    cat_entries = []
                    sub_msgs = []
                    for key in admitted:
                        s = self._slots.get(key)
                        if s is not None and s.enabled:
                            cat_entries.append(self._catalog_wire(s))
                            s.remote_subscribed = True
                            sub_msgs.append((L.MSG_SUBSCRIBE, dict(idx=s.idx, slot_epoch=s.epoch)))
                    if cat_entries:
                        send_msgs.append((L.MSG_CATALOG_UPSERT, dict(reset=False, entries=cat_entries)))
                    send_msgs.extend(sub_msgs)
                    self._maybe_append_watch_locked(admitted, send_msgs)
            if changed_topology:
                for mk in set(invalidated) | set(admitted) | affected_edge_keys:
                    self._invalidate_eval(mk)
            enabled, unsub_pending = self._occupied_counts_locked()
            pending_count = len(self._pending_adds)

        self._send_control_batch(send_msgs)
        if invalidated and not self._is_shadow:
            self.bus.invalidate(invalidated)
        if changed_topology:
            self._compile()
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
        self._validate(inst)
        self._configure(inst.market.key, replace(inst))

    def _configure(self, key: str, inst: Instrument | None):
        invalidated = False
        changed_topology = False
        send_msgs = []
        with self._lock:
            self._reap_disabled_locked()
            slot = self._slots.get(key)
            if inst is None:
                self._regular_targets.pop(key, None)
                self._spec_refresh_hidden.discard(key)
                self._pending_adds.pop(key, None)
                if slot is None:
                    return
                if slot.enabled:
                    slot.epoch = self._next_epoch_locked(key)
                    slot.enabled = False
                    slot.reset_mirror()
                    if slot.remote_subscribed:
                        slot.unsub_pending = True
                        if self._connected:
                            send_msgs.append((L.MSG_UNSUBSCRIBE, dict(idx=slot.idx, slot_epoch=slot.epoch)))
                    self._invalidate_eval(key)
                    invalidated = True
                    changed_topology = True
                self._reap_disabled_locked()
                admitted = self._admit_pending_locked()
                if admitted:
                    changed_topology = True
                    cat_entries = []
                    for mk in admitted:
                        self._invalidate_eval(mk)
                        s = self._slots.get(mk)
                        if s is not None and s.enabled and self._connected:
                            cat_entries.append(self._catalog_wire(s))
                            s.remote_subscribed = True
                            send_msgs.append((L.MSG_SUBSCRIBE, dict(idx=s.idx, slot_epoch=s.epoch)))
                    if cat_entries:
                        send_msgs.insert(0, (L.MSG_CATALOG_UPSERT, dict(reset=False, entries=cat_entries)))
                    self._maybe_append_watch_locked(admitted, send_msgs)
            else:
                self._regular_targets[key] = inst
                if slot is not None and slot.enabled:
                    slot.epoch = self._next_epoch_locked(key)
                    slot.inst = inst
                    slot.factor = dec(inst.spec.contract_size) if inst.market.exchange in ('okx', 'gate') else 1
                    slot.reset_mirror()
                    if self._connected:
                        slot.remote_subscribed = True
                        send_msgs.append((L.MSG_SUBSCRIBE, dict(idx=slot.idx, slot_epoch=slot.epoch)))
                    self._invalidate_eval(key)
                    invalidated = True
                    changed_topology = True
                else:
                    self._pending_adds[key] = inst
                    admitted = self._admit_pending_locked()
                    if admitted:
                        changed_topology = True
                        cat_entries = []
                        for mk in admitted:
                            self._invalidate_eval(mk)
                            s = self._slots.get(mk)
                            if s is not None and s.enabled and self._connected:
                                cat_entries.append(self._catalog_wire(s))
                                s.remote_subscribed = True
                                send_msgs.append((L.MSG_SUBSCRIBE, dict(idx=s.idx, slot_epoch=s.epoch)))
                        if cat_entries:
                            send_msgs.insert(0, (L.MSG_CATALOG_UPSERT, dict(reset=False, entries=cat_entries)))
                        self._maybe_append_watch_locked(admitted, send_msgs)
                    invalidated = True

        self._send_control_batch(send_msgs)
        if invalidated and not self._is_shadow:
            self.bus.invalidate((key,))
        if changed_topology:
            self._compile()

    def _invalidate_eval(self, key: str):
        self._eval_gen += 1
        eval_state = self._eval_state
        if not eval_state:
            return
        eval_state.pop(key, None)
        if not stage3c_perf_fast_path_enabled():
            for mk in self.bus.peer_keys(key):
                eval_state.pop(mk, None)

    def _can_skip_eval_locked(self, key: str, view: _LazyBookView, now: float, *, top_only: bool = False) -> bool:
        if not fresh_book(view, now, 1.0) or not self._fresh_mono_receipt(view, 1.0):
            return False
        state = self._eval_state.get(key)
        if state is None:
            return False
        if len(state) == 10:
            # 阶段 3C P0-2：完整校验 fx_version/fx_expiry_seq、松弛代号、自身顶档与全量 peer 6 项，零连坐失效且零假阴性。
            (graph_obj, saved_skew, saved_fx, my_epoch, my_top,
             eval_now, min_fresh_until, had_active, peer_snaps, saved_relax) = state
            if had_active or saved_relax is None:
                return False
            bus = self.bus
            if (graph_obj is not bus._edges or saved_skew != bus.max_skew_ms
                    or saved_fx != (bus._fx_version, bus._fx_expiry_seq)
                    or saved_relax != (bus._global_relax_gen, bus._key_relax_gen.get(key, 0))
                    or my_epoch != (view.shard_epoch, view.slot_epoch)):
                return False
            if (my_top[0] is None or my_top[1] is None
                    or view.raw_top_bid_px != my_top[0] or view.raw_top_ask_px != my_top[1]):
                return False
            if not (eval_now <= now < min_fresh_until):
                return False
            ex_ms = view.exchange_ms or round(view.exchange_at * 1000)
            slots = self._slots
            hidden = self._spec_refresh_hidden
            session_gen = self._session_gen
            fresh_mono = self._fresh_mono_receipt
            for mk, p_fresh, p_se, p_sle, p_bid, p_ask, p_skew in peer_snaps:
                pslot = slots.get(mk)
                pv = (
                    pslot.view
                    if (pslot is not None and pslot.enabled and pslot.ack and mk not in hidden)
                    else None
                )
                cur_fresh = (
                    pv is not None
                    and pslot.rust_shard_epoch > 0
                    and pv.shard_epoch == _composite_shard_epoch(session_gen, pslot.rust_shard_epoch)
                    and pv.slot_epoch == pslot.epoch
                    and fresh_book(pv, now, 1.0)
                    and fresh_mono(pv, 1.0)
                )
                if cur_fresh != p_fresh:
                    return False
                if not cur_fresh:
                    continue
                if (pv.shard_epoch != p_se or pv.slot_epoch != p_sle
                        or p_bid is None or p_ask is None
                        or pv.raw_top_bid_px != p_bid or pv.raw_top_ask_px != p_ask):
                    return False
                p_ex_ms = pv.exchange_ms or round(pv.exchange_at * 1000)
                if (abs(ex_ms - p_ex_ms) <= saved_skew) != p_skew:
                    return False
            return True
        graph_obj, saved_skew, my_epoch, eval_now, eval_ex_ms, min_fresh_until, half_margin, had_active = state
        if top_only and had_active:
            return False
        if (graph_obj is not self.bus._edges or saved_skew != self.bus.max_skew_ms
                or my_epoch != (view.shard_epoch, view.slot_epoch)):
            return False
        if not (eval_now <= now < min_fresh_until):
            return False
        ex_ms = view.exchange_ms or round(view.exchange_at * 1000)
        return abs(ex_ms - eval_ex_ms) < half_margin

    def _reveal_spec_locked(self, key: str, slot: _MdSlot, view: _LazyBookView, now: float):
        cur_se = _composite_shard_epoch(self._session_gen, slot.rust_shard_epoch) if slot.rust_shard_epoch else 0
        if (key in self._spec_refresh_hidden
                and cur_se > 0
                and (view.shard_epoch, view.slot_epoch) == (cur_se, slot.epoch)
                and fresh_book(view, now, 1.0) and self._fresh_mono_receipt(view, 1.0)):
            self._spec_refresh_hidden.remove(key)
            self._topology_ver += 1

    @staticmethod
    def _catalog_wire(slot: _MdSlot) -> dict:
        return dict(
            idx=slot.idx,
            key=slot.inst.market.key,
            exchange=slot.inst.market.exchange,
            raw_symbol=slot.inst.market.raw_symbol,
        )

    def _maybe_append_watch_locked(self, keys, send_msgs: list[tuple[int, dict]]) -> None:
        if self._is_shadow or not self._connected or self._watch_key is None:
            return
        if self._watch_key in keys:
            slot = self._slots.get(self._watch_key)
            if slot is not None and slot.enabled:
                send_msgs.append((L.MSG_SET_WATCH, dict(indices=[slot.idx])))

    def _send_control_batch(self, msgs: list[tuple[int, dict]]) -> None:
        if not msgs or self._link is None or not self._link.connected:
            return
        frames = [
            encode_json_frame(mt, body, flags=L.FLAG_URGENT, seq_or_req_id=self._link.next_req_id())
            for mt, body in msgs
        ]
        self._link.enqueue_batch(frames, urgent=True)

    # =========================================================================
    # UDS 生命周期与数据面处理
    # =========================================================================

    def _prepare_connect_replay(self, session_gen: int) -> tuple[list[dict], list[tuple[int, dict]], dict[str, int], list[int]]:
        """新会话建连：解冻旧断连残留的 unsub_pending 并产出全量重放清单。"""
        with self._lock:
            self._connected = True
            self._session_gen = int(session_gen)
            self._feed_states.clear()
            for slot in self._slots.values():
                slot.reset_mirror()
                if not slot.enabled:
                    slot.unsub_pending = False
                    slot.remote_subscribed = False
            self._reap_disabled_locked()
            admitted = self._admit_pending_locked()
            cat_entries = []
            sub_msgs = []
            for slot in self._slots.values():
                if slot.enabled:
                    cat_entries.append(self._catalog_wire(slot))
                    slot.remote_subscribed = True
                    sub_msgs.append((L.MSG_SUBSCRIBE, dict(idx=slot.idx, slot_epoch=slot.epoch)))
            lighter_ids = dict(self._lighter_market_ids)
            watch_indices = []
            if not self._is_shadow and self._watch_key is not None:
                ws = self._slots.get(self._watch_key)
                if ws is not None and ws.enabled:
                    watch_indices.append(ws.idx)
        if admitted and not self._is_shadow and not self._managed_by_router:
            self._compile()
        return cat_entries, sub_msgs, lighter_ids, watch_indices

    def _on_connect(self, session_gen: int, _welcome: dict) -> None:
        cat_entries, sub_msgs, lighter_ids, watch_indices = self._prepare_connect_replay(session_gen)
        msgs = [(L.MSG_CATALOG_UPSERT, dict(reset=True, entries=cat_entries))]
        if lighter_ids:
            msgs.append((L.MSG_SET_LIGHTER_ROUTING, dict(market_ids=lighter_ids)))
        msgs.extend(sub_msgs)
        if watch_indices:
            msgs.append((L.MSG_SET_WATCH, dict(indices=watch_indices)))
        self._send_control_batch(msgs)

    def _on_disconnect(self, new_session_gen: int, _reason: str) -> None:
        """断连立即原子 fail-closed：清空全部镜像返 inactive_book、冻结 unsub_pending、通知 bus.invalidate。"""
        with self._lock:
            self._connected = False
            self._session_gen = int(new_session_gen)
            self._feed_states.clear()
            all_keys = tuple(self._slots.keys())
            for slot in self._slots.values():
                slot.reset_mirror()
            self._eval_state.clear()
            self._eval_gen += 1
            self._metrics['disconnects'] += 1
        if all_keys and not self._is_shadow:
            self.bus.invalidate(all_keys)

    def _on_tick(self) -> None:
        if not self._is_shadow:
            self.bus.check_hedge(self._clock())

    def _on_hedge_change(self, hedge_key: str | None) -> None:
        if self._is_shadow:
            return
        with self._lock:
            self._watch_key = hedge_key
            indices = []
            if hedge_key is not None:
                slot = self._slots.get(hedge_key)
                if slot is not None and slot.enabled:
                    indices.append(slot.idx)
            connected = self._connected
        if connected and self._link is not None:
            self._link.send_json(L.MSG_SET_WATCH, dict(indices=indices), urgent=True)

    def _on_sub_ack(self, msg: dict) -> None:
        idx = msg.get('idx')
        slot_epoch = msg.get('slot_epoch')
        rust_se = msg.get('rust_shard_epoch')
        shard_index = msg.get('shard_index', 0)
        with self._lock:
            key = self._idx_to_key.get(idx)
            if key is None:
                return
            slot = self._slots.get(key)
            if slot is None or not slot.enabled or slot.epoch != slot_epoch:
                return
            slot.ack = True
            slot.rust_shard_epoch = int(rust_se)
            slot.shard_index = int(shard_index)
            self._metrics['sub_acks'] += 1

    def _on_unsub_ack(self, msg: dict) -> None:
        idx = msg.get('idx')
        slot_epoch = msg.get('slot_epoch')
        admitted = []
        send_msgs = []
        with self._lock:
            key = self._idx_to_key.get(idx)
            if key is None:
                return
            slot = self._slots.get(key)
            if slot is None:
                return
            if not slot.enabled and slot.epoch == slot_epoch:
                slot.unsub_pending = False
                slot.remote_subscribed = False
                slot.reset_mirror()
                self._metrics['unsub_acks'] += 1
                self._reap_disabled_locked()
                admitted = self._admit_pending_locked()
                if admitted and self._connected:
                    cat_entries = []
                    for mk in admitted:
                        self._invalidate_eval(mk)
                        s = self._slots.get(mk)
                        if s is not None and s.enabled:
                            cat_entries.append(self._catalog_wire(s))
                            s.remote_subscribed = True
                            send_msgs.append((L.MSG_SUBSCRIBE, dict(idx=s.idx, slot_epoch=s.epoch)))
                    if cat_entries:
                        send_msgs.insert(0, (L.MSG_CATALOG_UPSERT, dict(reset=False, entries=cat_entries)))
                    self._maybe_append_watch_locked(admitted, send_msgs)
        self._send_control_batch(send_msgs)
        if admitted:
            self._compile()

    def _on_sub_fail(self, msg: dict) -> None:
        idx = msg.get('idx')
        slot_epoch = msg.get('slot_epoch')
        invalidated = None
        with self._lock:
            key = self._idx_to_key.get(idx)
            if key is None:
                return
            slot = self._slots.get(key)
            if slot is None or slot.epoch != slot_epoch:
                return
            slot.reset_mirror()
            self._invalidate_eval(key)
            self._metrics['sub_fails'] += 1
            invalidated = key
        if invalidated is not None and not self._is_shadow:
            self.bus.invalidate((invalidated,))

    def _on_feed_state(self, fs: dict) -> None:
        shard_idx = int(fs['shard_index'])
        rust_se = int(fs['rust_shard_epoch'])
        state = int(fs['state'])
        last_rx_mono = int(fs['last_rx_mono_ns']) / 1_000_000_000
        last_rx_wall = int(fs['last_rx_wall_ns']) / 1_000_000_000
        invalidated = []
        with self._lock:
            self._feed_states[shard_idx] = _ShardFeedInfo(
                shard_index=shard_idx,
                rust_shard_epoch=rust_se,
                venue_id=int(fs['venue_id']),
                state=state,
                last_rx_mono=last_rx_mono,
                last_rx_wall=last_rx_wall,
            )
            self._metrics['feed_states'] += 1
            if state == L.FEED_STATE_DOWN:
                for key, slot in self._slots.items():
                    if slot.shard_index == shard_idx and slot.rust_shard_epoch != rust_se:
                        slot.reset_mirror()
                        self._invalidate_eval(key)
                        invalidated.append(key)
        if invalidated and not self._is_shadow:
            self.bus.invalidate(invalidated)

    def _on_slot_event(self, ev: dict) -> None:
        idx = int(ev['idx'])
        slot_epoch = int(ev['slot_epoch'])
        kind = int(ev['kind'])
        exch_stamp_ms = int(ev['exch_stamp_ms'])

        with self._lock:
            key = self._idx_to_key.get(idx)
            if key is None:
                return
            slot = self._slots.get(key)
            if slot is None or not slot.enabled or slot.epoch != slot_epoch:
                return

        # 严守锁序：在释放 self._lock 后调用 bus.hedge_timestamp_fault，杜绝与 bus._lock->_hedge_view 的 AB-BA 死锁。
        if kind == L.SLOT_EVENT_TS_ANOMALY and exch_stamp_ms > 0 and not self._is_shadow:
            if not self.bus.hedge_timestamp_fault(key, exch_stamp_ms / 1000.0):
                return

        resub_msg = None
        should_invalidate = False
        is_gap_for_shadow = False

        with self._lock:
            slot = self._slots.get(key)
            if slot is None or not slot.enabled or slot.epoch != slot_epoch:
                return
            self._metrics['slot_events'] += 1
            if kind == L.SLOT_EVENT_TS_ANOMALY:
                self._hedge_ts_fault_gaps += 1
                slot.epoch = self._next_epoch_locked(key)
                slot.reset_mirror()
                self._invalidate_eval(key)
                should_invalidate = True
                if self._connected:
                    resub_msg = (L.MSG_SUBSCRIBE, dict(idx=slot.idx, slot_epoch=slot.epoch))
            elif kind in (L.SLOT_EVENT_GAP, L.SLOT_EVENT_RESUB):
                is_gap_for_shadow = True
                slot.epoch = self._next_epoch_locked(key)
                slot.reset_mirror()
                self._invalidate_eval(key)
                should_invalidate = True
                if self._connected:
                    resub_msg = (L.MSG_SUBSCRIBE, dict(idx=slot.idx, slot_epoch=slot.epoch))
            elif kind in (L.SLOT_EVENT_SHARD_DOWN, L.SLOT_EVENT_DISABLED):
                slot.reset_mirror()
                self._invalidate_eval(key)
                should_invalidate = True

        if resub_msg is not None:
            self._send_control_batch([resub_msg])
        if should_invalidate and key is not None and not self._is_shadow:
            self.bus.invalidate((key,))
        if is_gap_for_shadow and key is not None and self._shadow_observer is not None:
            self._shadow_observer.on_rust_gap(key)

    def _on_book_batch(self, _batch_mono_ns: int, _batch_flags: int, records: list) -> None:
        if not records:
            return
        if not self._is_shadow and self.bus.drain_floor_changes is not None:
            self.bus.drain_floor_changes(blocking=False)

        if not stage3_perf_fast_path_enabled():
            self._on_book_batch_legacy(_batch_mono_ns, _batch_flags, records)
            return

        perf_ns = time.perf_counter_ns
        t0 = perf_ns()
        ipc_arrival_mono = self._mono()
        check_top_before = self._stage_check_top_ns
        now = self._clock()
        frames_handled = 0
        invalidated_keys: list[str] = []
        shadow_views: list[tuple[str, _LazyBookView]] = []
        frame_events: list[tuple] = []

        is_shadow = self._is_shadow
        top_kind = L.RECORD_KIND_TOP
        touch_kind = L.RECORD_KIND_TOUCH
        f_changed = L.BOOK_FLAG_CHANGED
        f_top_px = L.BOOK_FLAG_TOP_PX_CHANGED
        f_depth = L.BOOK_FLAG_DEPTH_CHANGED

        s3d_fast = stage3d_perf_fast_path_enabled()
        # Lock 1：单次批锁校验并更新本批全部槽视图，产出原始帧序 frame_events（绝不持锁调 bus）。
        with self._lock:
            if not self._connected:
                return
            idx_to_key = self._idx_to_key
            idx_to_slot = self._idx_to_slot
            slots = self._slots
            spec_hidden = self._spec_refresh_hidden
            from_blob_pos = _LazyBookView._from_levels_blob_pos
            session_gen = self._session_gen
            seen_non_skip: set[str] = set()
            for rec in records:
                is_tup = isinstance(rec, tuple)
                if is_tup:
                    kind = rec[0]
                    idx = rec[1]
                    slot_epoch = rec[2]
                    rust_se = rec[3]
                    rflags = rec[4]
                    revision = rec[5]
                    recv_mono = rec[6] / 1_000_000_000
                    recv_wall = rec[7] / 1_000_000_000
                    exch_ms = rec[8]
                    exch_at = exch_ms / 1000.0
                else:
                    idx = rec['idx']
                    slot_epoch = rec['slot_epoch']
                    rust_se = rec['rust_shard_epoch']
                    kind = rec['record_kind']
                    rflags = rec['record_flags']
                    recv_mono = rec['recv_mono_ns'] / 1_000_000_000
                    recv_wall = rec['recv_wall_ns'] / 1_000_000_000
                    exch_ms = int(rec['exch_ms'])
                    exch_at = exch_ms / 1000.0
                    revision = int(rec['revision'])

                if s3d_fast:
                    ks = idx_to_slot.get(idx)
                    if ks is None:
                        continue
                    key, slot = ks
                    if not slot.enabled or slot.epoch != slot_epoch:
                        continue
                else:
                    key = idx_to_key.get(idx)
                    if key is None:
                        continue
                    slot = slots.get(key)
                    if slot is None or not slot.enabled or slot.epoch != slot_epoch:
                        continue
                if not slot.ack or slot.rust_shard_epoch != rust_se:
                    continue
                comp_se = _composite_shard_epoch(session_gen, rust_se)

                # 第二道时钟防线：单槽单调钟严格不倒退
                if not (math.isfinite(recv_mono) and recv_mono > 0.0 and recv_mono >= slot.last_received_mono):
                    slot.revision = max(slot.revision + 1, revision)
                    slot.view = None
                    self._invalidate_eval(key)
                    seen_non_skip.discard(key)
                    invalidated_keys.append(key)
                    frame_events.append((None, key))
                    self._metrics['mono_regressions'] += 1
                    continue

                old = slot.view
                if kind == top_kind:
                    if is_tup:
                        bid_n = rec[9]
                        ask_n = rec[10]
                        if not bid_n or not ask_n:
                            continue
                        if s3d_fast:
                            view = from_blob_pos(
                                rec[13], bid_n, ask_n, rec[11], rec[12], slot.factor,
                                recv_wall, exch_at, comp_se, slot_epoch, exch_ms, recv_mono,
                            )
                        else:
                            view = _LazyBookView.from_levels_blob(
                                rec[13],
                                bid_n,
                                ask_n,
                                rec[11],
                                rec[12],
                                slot.factor,
                                received_at=recv_wall,
                                exchange_at=exch_at,
                                shard_epoch=comp_se,
                                slot_epoch=slot_epoch,
                                exchange_ms=exch_ms,
                                received_mono=recv_mono,
                            )
                    else:
                        raw_bids = tuple(rec['bids'])
                        raw_asks = tuple(rec['asks'])
                        if not raw_bids or not raw_asks:
                            continue
                        view = _LazyBookView(
                            raw_bids,
                            raw_asks,
                            slot.factor,
                            received_at=recv_wall,
                            exchange_at=exch_at,
                            shard_epoch=comp_se,
                            slot_epoch=slot_epoch,
                            exchange_ms=exch_ms,
                            received_mono=recv_mono,
                        )
                elif kind == touch_kind:
                    if old is None or (old.shard_epoch, old.slot_epoch) != (comp_se, slot_epoch):
                        continue
                    if s3d_fast:
                        view = old._touch_copy_pos(
                            recv_wall, exch_at, comp_se, slot_epoch, exch_ms, recv_mono,
                        )
                    else:
                        view = old.touch_copy(
                            received_at=recv_wall,
                            exchange_at=exch_at,
                            shard_epoch=comp_se,
                            slot_epoch=slot_epoch,
                            exchange_ms=exch_ms,
                            received_mono=recv_mono,
                        )
                else:
                    continue

                slot.last_received_mono = recv_mono
                slot.revision = max(slot.revision + 1, revision)
                slot.view = view
                frames_handled += 1
                self._metrics['book_records'] += 1

                if is_shadow:
                    shadow_views.append((key, view))
                    continue

                if not s3d_fast or (spec_hidden and key in spec_hidden):
                    self._reveal_spec_locked(key, slot, view, now)
                changed = bool(rflags & f_changed) or old is None
                top_px_changed = bool(rflags & f_top_px) or old is None
                depth_changed = bool(rflags & f_depth) or old is None
                no_batch_pending = key not in seen_non_skip
                skip_clean = (
                    not changed and not depth_changed and no_batch_pending
                    and self._can_skip_eval_locked(key, view, now, top_only=False)
                )
                skip_top = (
                    changed and not top_px_changed and no_batch_pending
                    and self._can_skip_eval_locked(key, view, now, top_only=True)
                )
                if not skip_clean and not skip_top:
                    self._invalidate_eval(key)
                    seen_non_skip.add(key)
                frame_events.append((key, old, view, changed, depth_changed, skip_clean, skip_top))

        if is_shadow:
            obs = self._shadow_observer
            if obs is not None:
                for key, view in shadow_views:
                    obs.on_rust_book(key, view, ipc_arrival_mono=ipc_arrival_mono)
            return

        # 锁外阶段 1：严格按原始到达顺序逐帧不折叠执行 check_top（P0-5），并汇总 batch_updates。
        s3c_fast = stage3c_perf_fast_path_enabled()
        batch_updates: dict[str, tuple] = {}
        skip_candidates: dict[str, tuple] = {}
        re_invalidate_keys: set[str] = set()
        bus = self.bus
        check_top_fn = bus.check_top
        has_expired_floor_fn = bus.has_expired_floor
        has_active_fn = bus.has_active
        fast_check_top = (
            s3d_fast and isinstance(bus, CandidateBus)
            and method_unhooked(bus, 'check_top', _ORIG_BUS_CHECK_TOP)
        )
        for ev in frame_events:
            key = ev[0]
            if key is None:
                batch_updates.pop(ev[1], None)
                skip_candidates.pop(ev[1], None)
                continue
            _, old, view, changed, depth_changed, skip_clean, skip_top = ev
            if not fast_check_top or (bus._hedge_key is not None and key == bus._hedge_key):
                ct0 = perf_ns()
                check_top_fn(key, old, view, now)
                self._stage_check_top_ns += max(0, perf_ns() - ct0)

            if s3c_fast:
                if (skip_clean or skip_top) and key not in batch_updates:
                    prev_sk = skip_candidates.get(key)
                    if prev_sk is None:
                        skip_candidates[key] = (view, changed, depth_changed, now, bool(skip_top))
                    else:
                        skip_candidates[key] = (
                            view,
                            prev_sk[1] or changed,
                            prev_sk[2] or depth_changed,
                            now,
                            prev_sk[4] or bool(skip_top),
                        )
                    continue
                prev_sk = skip_candidates.pop(key, None)
                if prev_sk is not None:
                    changed = prev_sk[1] or changed
                    depth_changed = prev_sk[2] or depth_changed
            else:
                if skip_clean and key not in batch_updates:
                    if not has_expired_floor_fn(key, now):
                        continue
                    re_invalidate_keys.add(key)
                if skip_top and key not in batch_updates:
                    if not has_active_fn(key) and not has_expired_floor_fn(key, now):
                        continue
                    re_invalidate_keys.add(key)

            prev = batch_updates.get(key)
            if prev is None:
                batch_updates[key] = (view, changed, depth_changed, now)
            else:
                batch_updates[key] = (view, prev[1] or changed, prev[2] or depth_changed, now)

        if s3c_fast and skip_candidates:
            must_eval = bus.filter_skippable_keys(
                [(k, info[4]) for k, info in skip_candidates.items()],
                now,
            )
            for k in must_eval:
                re_invalidate_keys.add(k)
                v, c, dc, pub_at, _ = skip_candidates[k]
                batch_updates[k] = (v, c, dc, pub_at)

        if invalidated_keys:
            bus.invalidate(invalidated_keys)

        t_parse_end = perf_ns()
        check_top_delta = max(0, self._stage_check_top_ns - check_top_before)
        parse_ns = max(0, (t_parse_end - t0) - check_top_delta)
        cand_ns = check_top_delta
        cand_updates = 0

        if batch_updates:
            tc0 = perf_ns()
            if self._router is not None:
                if re_invalidate_keys:
                    with self._lock:
                        for mk in re_invalidate_keys:
                            self._invalidate_eval(mk)
                for key, (view, changed, depth_changed, published_at) in batch_updates.items():
                    cand_updates += 1
                    self._router._update_candidates(
                        key, view, published_at, depth_changed=depth_changed, changed=changed)
            elif s3c_fast:
                # 阶段 3C WP-6：单次 peer_snapshots + 单次 Lock 2 + 单次 bus.update_batch + 全量 6 项 peer _eval_state。
                fresh_keys: list[str] = []
                stale_keys: list[str] = []
                for key, (view, changed, depth_changed, published_at) in batch_updates.items():
                    if not fresh_book(view, published_at, 1.0) or not self._fresh_mono_receipt(view, 1.0):
                        stale_keys.append(key)
                        re_invalidate_keys.add(key)
                    else:
                        fresh_keys.append(key)
                graph_obj = None
                max_skew_ms = 0.0
                peers_by_key: dict[str, frozenset] = {}
                all_needed_peers: set[str] = set()
                if fresh_keys:
                    graph_obj, max_skew_ms, peers_by_key = bus.peer_snapshots(fresh_keys)
                    for peers in peers_by_key.values():
                        all_needed_peers.update(peers)

                # Lock 2：单次批量 _invalidate_eval + 一次性采集全部 peer 共享快照。
                shared_snap: dict[str, tuple] = {}
                shared_future: set[str] = set()
                gen = 0
                if re_invalidate_keys or peers_by_key:
                    with self._lock:
                        for mk in re_invalidate_keys:
                            self._invalidate_eval(mk)
                        for key in peers_by_key:
                            self._invalidate_eval(key)
                        gen = self._eval_gen
                        for mk in all_needed_peers:
                            entry, fut = self._collect_snap_entry_locked(mk, now)
                            if entry is not None:
                                shared_snap[mk] = entry
                            elif fut:
                                shared_future.add(mk)

                for key in stale_keys:
                    bus.clear_key(key)
                batch_items: list[tuple] = []
                for key in peers_by_key:
                    view, changed, depth_changed, published_at = batch_updates[key]
                    cand_updates += 1
                    if key not in shared_snap:
                        bus.clear_key(key)
                        continue
                    batch_items.append((key, view.received_at, published_at, depth_changed, changed))

                if batch_items:
                    had_active_map, eval_fx_ver, eval_fx_exp_seq, missing_fx_keys, relax_map = bus.update_batch(
                        batch_items,
                        self.read_books,
                        shared_snap,
                        BookToken,
                    )
                    if had_active_map is not None:
                        new_eval_states: dict[str, tuple] = {}
                        _nextafter = math.nextafter
                        _ninf = -math.inf
                        skew_ok = math.isfinite(max_skew_ms) and max_skew_ms > 0
                        saved_fx = (eval_fx_ver, eval_fx_exp_seq)
                        for key, _recv_at, published_at, _dc, _chg in batch_items:
                            if not skew_ok or key in missing_fx_keys:
                                continue
                            saved_relax = relax_map.get(key)
                            if saved_relax is None:
                                continue
                            peers = peers_by_key[key]
                            if any(mk != key and mk in shared_future for mk in peers):
                                continue
                            had_active = had_active_map.get(key, True)
                            if had_active:
                                continue
                            view = batch_updates[key][0]
                            if view.raw_top_bid_px is None or view.raw_top_ask_px is None:
                                continue
                            my_entry = shared_snap[key]
                            my_ms = my_entry[4]
                            min_fresh_until = _nextafter(
                                (view.received_at if view.received_at <= view.exchange_at else view.exchange_at) + 1.0,
                                _ninf,
                            )
                            peer_snaps = []
                            peer_top_valid = True
                            for mk in peers:
                                if mk == key:
                                    continue
                                entry = shared_snap.get(mk)
                                if entry is None:
                                    peer_snaps.append((mk, False, 0, 0, None, None, False))
                                else:
                                    pv = entry[1]
                                    if pv.raw_top_bid_px is None or pv.raw_top_ask_px is None:
                                        peer_top_valid = False
                                        break
                                    peer_exp = _nextafter(
                                        (pv.received_at if pv.received_at <= pv.exchange_at else pv.exchange_at) + 1.0,
                                        _ninf,
                                    )
                                    if peer_exp < min_fresh_until:
                                        min_fresh_until = peer_exp
                                    within_skew = abs(my_ms - entry[4]) <= max_skew_ms
                                    peer_snaps.append((
                                        mk,
                                        True,
                                        pv.shard_epoch,
                                        pv.slot_epoch,
                                        pv.raw_top_bid_px,
                                        pv.raw_top_ask_px,
                                        within_skew,
                                    ))
                            if peer_top_valid and published_at < min_fresh_until:
                                new_eval_states[key] = (
                                    graph_obj,
                                    max_skew_ms,
                                    saved_fx,
                                    (view.shard_epoch, view.slot_epoch),
                                    (view.raw_top_bid_px, view.raw_top_ask_px),
                                    published_at,
                                    min_fresh_until,
                                    False,
                                    tuple(peer_snaps),
                                    saved_relax,
                                )
                        if new_eval_states:
                            with self._lock:
                                if self._eval_gen == gen:
                                    cur_edges = bus._edges
                                    for key, st_tuple in new_eval_states.items():
                                        if st_tuple[0] is cur_edges:
                                            self._eval_state[key] = st_tuple
            else:
                # 锁外收集 peer 并集，准备 Lock 2 单次批量采集。
                peer_info: dict[str, tuple] = {}
                all_needed_peers: set[str] = set()
                stale_keys: list[str] = []
                for key, (view, changed, depth_changed, published_at) in batch_updates.items():
                    if not fresh_book(view, published_at, 1.0) or not self._fresh_mono_receipt(view, 1.0):
                        stale_keys.append(key)
                        re_invalidate_keys.add(key)
                        continue
                    graph_obj, peers, max_skew_ms = bus.peer_snapshot(key)
                    if not peers:
                        continue
                    peer_info[key] = (graph_obj, peers, max_skew_ms)
                    all_needed_peers.update(peers)

                # Lock 2：单次批量 _invalidate_eval + 一次性采集全部 peer 共享快照。
                shared_snap: dict[str, tuple] = {}
                shared_future: set[str] = set()
                gen = 0
                if re_invalidate_keys or peer_info:
                    with self._lock:
                        for mk in re_invalidate_keys:
                            self._invalidate_eval(mk)
                        for key in peer_info:
                            self._invalidate_eval(key)
                        gen = self._eval_gen
                        for mk in all_needed_peers:
                            entry, fut = self._collect_snap_entry_locked(mk, now)
                            if entry is not None:
                                shared_snap[mk] = entry
                            elif fut:
                                shared_future.add(mk)

                # 锁外阶段 2：逐 key 调 bus.update；全部完成后再统一采样 had_active 与 half_margin。
                for key in stale_keys:
                    bus.clear_key(key)
                updated_keys: list[str] = []
                for key, (graph_obj, peers, max_skew_ms) in peer_info.items():
                    view, changed, depth_changed, published_at = batch_updates[key]
                    cand_updates += 1
                    if key not in shared_snap:
                        bus.clear_key(key)
                        continue
                    bus.update(
                        key,
                        view.received_at,
                        self.read_books,
                        published_at,
                        fast_snap=shared_snap,
                        token_factory=BookToken,
                        depth_changed=depth_changed,
                        changed=changed,
                    )
                    updated_keys.append(key)
                new_eval_states: dict[str, tuple] = {}
                _nextafter = math.nextafter
                _ninf = -math.inf
                for key in updated_keys:
                    graph_obj, peers, max_skew_ms = peer_info[key]
                    view, _changed, _depth_changed, published_at = batch_updates[key]
                    has_future_peer = any(mk != key and mk in shared_future for mk in peers)
                    if not has_future_peer and math.isfinite(max_skew_ms) and max_skew_ms > 0:
                        had_active = has_active_fn(key)
                        my_entry = shared_snap[key]
                        my_ms = my_entry[4]
                        min_fresh_until = _nextafter(
                            (view.received_at if view.received_at <= view.exchange_at else view.exchange_at) + 1.0,
                            _ninf,
                        )
                        half_margin = max_skew_ms * 0.5
                        for mk in peers:
                            if mk == key:
                                continue
                            entry = shared_snap.get(mk)
                            if entry is None:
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
                            new_eval_states[key] = (
                                graph_obj,
                                max_skew_ms,
                                (view.shard_epoch, view.slot_epoch),
                                published_at,
                                my_ms,
                                min_fresh_until,
                                half_margin,
                                had_active,
                            )

                # Lock 3：单次批量回写 _eval_state。
                if new_eval_states:
                    with self._lock:
                        if self._eval_gen == gen:
                            cur_edges = bus._edges
                            for key, st_tuple in new_eval_states.items():
                                if st_tuple[0] is cur_edges:
                                    self._eval_state[key] = st_tuple
            cand_ns += max(0, perf_ns() - tc0)
        elif re_invalidate_keys:
            with self._lock:
                for mk in re_invalidate_keys:
                    self._invalidate_eval(mk)

        if frames_handled or cand_updates:
            self._record_stage_timing(parse_ns, cand_ns, frames_handled, cand_updates)

    _on_book_batch._accepts_fast_records = True

    def _on_book_batch_legacy(self, _batch_mono_ns: int, _batch_flags: int, records: list[dict]) -> None:
        perf_ns = time.perf_counter_ns
        t0 = perf_ns()
        ipc_arrival_mono = self._mono()
        check_top_before = self._stage_check_top_ns
        batch_updates: dict[str, tuple] = {}
        invalidated_keys: list[str] = []
        shadow_views: list[tuple[str, _LazyBookView]] = []
        now = self._clock()
        frames_handled = 0

        for rec in records:
            if isinstance(rec, tuple):
                kind = rec[0]
                idx = rec[1]
                slot_epoch = rec[2]
                rust_se = rec[3]
                rflags = rec[4]
                revision = int(rec[5])
                recv_mono = rec[6] / 1_000_000_000
                recv_wall = rec[7] / 1_000_000_000
                exch_ms = int(rec[8])
                exch_at = exch_ms / 1000.0
            else:
                idx = rec['idx']
                slot_epoch = rec['slot_epoch']
                rust_se = rec['rust_shard_epoch']
                kind = rec['record_kind']
                rflags = rec['record_flags']
                recv_mono = rec['recv_mono_ns'] / 1_000_000_000
                recv_wall = rec['recv_wall_ns'] / 1_000_000_000
                exch_ms = int(rec['exch_ms'])
                exch_at = exch_ms / 1000.0
                revision = int(rec['revision'])

            with self._lock:
                if not self._connected:
                    return
                key = self._idx_to_key.get(idx)
                if key is None:
                    continue
                slot = self._slots.get(key)
                if slot is None or not slot.enabled or slot.epoch != slot_epoch:
                    continue
                # 严守认证边界：仅 _on_sub_ack 允许置 slot.ack=True 并推进 rust_shard_epoch，
                # 杜绝任何未 ACK 或跨会话残留的 TopRecord/TouchRecord 绕过认证注入盘口。
                if not slot.ack or slot.rust_shard_epoch != rust_se:
                    continue
                comp_se = _composite_shard_epoch(self._session_gen, rust_se)

                # 第二道时钟防线：单槽单调钟严格不倒退
                if not (math.isfinite(recv_mono) and recv_mono > 0.0 and recv_mono >= slot.last_received_mono):
                    slot.revision = max(slot.revision + 1, revision)
                    slot.view = None
                    self._invalidate_eval(key)
                    invalidated_keys.append(key)
                    batch_updates.pop(key, None)
                    self._metrics['mono_regressions'] += 1
                    continue

                old = slot.view
                if kind == L.RECORD_KIND_TOP:
                    if isinstance(rec, tuple):
                        raw_bids, raw_asks = _split_levels_blob(rec[13], rec[9], rec[10])
                    else:
                        raw_bids = tuple(rec['bids'])
                        raw_asks = tuple(rec['asks'])
                    if not raw_bids or not raw_asks:
                        continue
                    view = _LazyBookView(
                        raw_bids,
                        raw_asks,
                        slot.factor,
                        received_at=recv_wall,
                        exchange_at=exch_at,
                        shard_epoch=comp_se,
                        slot_epoch=slot_epoch,
                        exchange_ms=exch_ms,
                        received_mono=recv_mono,
                    )
                elif kind == L.RECORD_KIND_TOUCH:
                    if old is None or (old.shard_epoch, old.slot_epoch) != (comp_se, slot_epoch):
                        continue
                    view = old.touch_copy(
                        received_at=recv_wall,
                        exchange_at=exch_at,
                        shard_epoch=comp_se,
                        slot_epoch=slot_epoch,
                        exchange_ms=exch_ms,
                        received_mono=recv_mono,
                    )
                else:
                    continue

                slot.last_received_mono = recv_mono
                slot.revision = max(slot.revision + 1, revision)
                slot.view = view
                frames_handled += 1
                self._metrics['book_records'] += 1

                if self._is_shadow:
                    shadow_views.append((key, view))
                    continue

                self._reveal_spec_locked(key, slot, view, now)
                changed = bool(rflags & L.BOOK_FLAG_CHANGED) or old is None
                top_px_changed = bool(rflags & L.BOOK_FLAG_TOP_PX_CHANGED) or old is None
                depth_changed = bool(rflags & L.BOOK_FLAG_DEPTH_CHANGED) or old is None
                no_batch_pending = key not in batch_updates
                skip_clean = (
                    not changed and not depth_changed and no_batch_pending
                    and self._can_skip_eval_locked(key, view, now, top_only=False)
                )
                skip_top = (
                    changed and not top_px_changed and no_batch_pending
                    and self._can_skip_eval_locked(key, view, now, top_only=True)
                )
                if not skip_clean and not skip_top:
                    self._invalidate_eval(key)

            # 影子模式只通知对账器，绝不污染实盘 CandidateBus！
            if self._is_shadow:
                continue

            # 对冲护栏即时检查（不合并，同 ws_books.py:2150）
            ct0 = perf_ns()
            self.bus.check_top(key, old, view, now)
            self._stage_check_top_ns += max(0, perf_ns() - ct0)

            if skip_clean:
                if not self.bus.has_expired_floor(key, now):
                    continue
                with self._lock:
                    self._invalidate_eval(key)
            if skip_top:
                if not self.bus.has_active(key) and not self.bus.has_expired_floor(key, now):
                    continue
                with self._lock:
                    self._invalidate_eval(key)

            prev = batch_updates.get(key)
            if prev is None:
                batch_updates[key] = (view, changed, depth_changed, now)
            else:
                batch_updates[key] = (view, prev[1] or changed, prev[2] or depth_changed, now)

        if invalidated_keys and not self._is_shadow:
            self.bus.invalidate(invalidated_keys)

        if self._is_shadow:
            obs = self._shadow_observer
            if obs is not None:
                for key, view in shadow_views:
                    obs.on_rust_book(key, view, ipc_arrival_mono=ipc_arrival_mono)
            return

        t_parse_end = perf_ns()
        check_top_delta = max(0, self._stage_check_top_ns - check_top_before)
        parse_ns = max(0, (t_parse_end - t0) - check_top_delta)
        cand_ns = check_top_delta
        cand_updates = 0
        if batch_updates:
            tc0 = perf_ns()
            for key, (view, changed, depth_changed, published_at) in batch_updates.items():
                cand_updates += 1
                self._update_candidates(key, view, published_at, depth_changed=depth_changed, changed=changed)
            cand_ns += max(0, perf_ns() - tc0)
        if frames_handled or cand_updates:
            self._record_stage_timing(parse_ns, cand_ns, frames_handled, cand_updates)

    def _collect_snap_entry_locked(self, mk: str, now: float):
        if not self._connected:
            return None, False
        slot = self._slots.get(mk)
        if slot is None or not slot.enabled or not slot.ack:
            return None, False
        v = slot.view
        cur_se = _composite_shard_epoch(self._session_gen, slot.rust_shard_epoch) if slot.rust_shard_epoch else 0
        if v is None or cur_se == 0 or (v.shard_epoch, v.slot_epoch) != (cur_se, slot.epoch):
            return None, False
        if not (v.exchange_at > 0 and 0 <= now - v.received_at <= 1.0 and 0 <= now - v.exchange_at <= 1.0
                and self._fresh_mono_receipt(v, 1.0)):
            has_future = v.exchange_at > 0 and (now < v.received_at or now < v.exchange_at)
            return None, has_future
        return (
            slot.inst,
            v,
            (mk, cur_se, slot.epoch),
            slot.revision,
            v.exchange_ms or round(v.exchange_at * 1000),
        ), False

    def _update_candidates(self, key: str, view: _LazyBookView, now: float, **changes):
        if self._router is not None:
            self._router._update_candidates(key, view, now, **changes)
            return
        if not fresh_book(view, now, 1.0) or not self._fresh_mono_receipt(view, 1.0):
            with self._lock:
                self._invalidate_eval(key)
            self.bus.clear_key(key)
            return
        graph_obj, peers, max_skew_ms = self.bus.peer_snapshot(key)
        if not peers:
            return
        snap = {}
        has_future_peer = False
        with self._lock:
            self._invalidate_eval(key)
            gen = self._eval_gen
            for mk in peers:
                entry, fut = self._collect_snap_entry_locked(mk, now)
                if entry is not None:
                    snap[mk] = entry
                elif mk != key and fut:
                    has_future_peer = True
        if key not in snap:
            self.bus.clear_key(key)
            return
        self.bus.update(
            key,
            view.received_at,
            self.read_books,
            now,
            fast_snap=snap,
            token_factory=BookToken,
            **changes,
        )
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
                        self._eval_state[key] = (
                            graph_obj,
                            max_skew_ms,
                            (view.shard_epoch, view.slot_epoch),
                            now,
                            my_ms,
                            min_fresh_until,
                            half_margin,
                            had_active,
                        )

    def _record_stage_timing(self, parse_ns: int, cand_ns: int, frames: int, cand_updates: int):
        self._stage_parse_ns += parse_ns
        self._stage_cand_ns += cand_ns
        self._stage_frames += frames
        self._stage_batches += 1
        self._stage_cand_updates += cand_updates
        self._stage_parse_ms.append(parse_ns / 1_000_000.0)
        self._stage_cand_ms.append(cand_ns / 1_000_000.0)

    def stage_timing_metrics(self) -> dict:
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

    def md_metrics(self) -> dict:
        with self._lock:
            return dict(
                self._metrics,
                connected=self._connected,
                session_gen=self._session_gen,
                slots=len(self._slots),
                feed_shards=len(self._feed_states),
                is_shadow=self._is_shadow,
            )

    def start(self):
        with self._lifecycle:
            if self._started:
                raise RuntimeError('engine_already_started')
            self._started = True
            if not self._managed_by_router and self._link is not None:
                self._link.register_lifecycle(
                    on_connect=self._on_connect,
                    on_disconnect=self._on_disconnect,
                    on_tick=self._on_tick if not self._is_shadow else None,
                )
                self._link.set_handlers(
                    on_book_batch=self._on_book_batch,
                    on_slot_event=self._on_slot_event,
                    on_feed_state=self._on_feed_state,
                    on_sub_ack=self._on_sub_ack,
                    on_unsub_ack=self._on_unsub_ack,
                    on_sub_fail=self._on_sub_fail,
                )
                if not self._is_shadow:
                    self.bus.set_hedge_listener(self._on_hedge_change)
                if self._link.connected:
                    self._on_connect(self._link.session_gen, {})
        return self

    def request_stop(self):
        with self._lifecycle:
            if not self._started:
                return
            if not self._managed_by_router:
                if not self._is_shadow:
                    self.bus.set_hedge_listener(None)
                if self._link is not None:
                    # 退场时显式清空 Rust 侧 watch 与目录（即使 UDS 暂未断开，也立即关闭全部上游 WS 分片，满足 I12）。
                    if self._link.connected:
                        self._send_control_batch([
                            (L.MSG_SET_WATCH, dict(indices=[])),
                            (L.MSG_CATALOG_UPSERT, dict(reset=True, entries=[])),
                        ])
                    self._link.unregister_lifecycle(
                        on_connect=self._on_connect,
                        on_disconnect=self._on_disconnect,
                        on_tick=self._on_tick if not self._is_shadow else None,
                    )
                    self._link.clear_ws_handlers()

    def stop(self):
        self.request_stop()
        with self._lifecycle:
            self._started = False
        with self._lock:
            self._connected = False
            for slot in self._slots.values():
                slot.reset_mirror()


class HybridWsRouter:
    """按 D4 正交开关路由 WS 盘口：
    - `ws_venues` 走 Rust `MdBooks`（权威实盘）；
    - 其余所走原生 Python `WsBooks`（权威实盘）；
    - `ws_shadow_venues`（与 `ws_venues` 严格互斥）经影子 `MdBooks` 与 `WsShadowComparator` 双跑对账。
    对外暴露与 `WsBooks` 100% 一致的签名与不变量（含全局容量守恒、跨后端合图与双腿偏斜校验）。
    """

    def __init__(
        self,
        instruments,
        *,
        bus=None,
        shard_size=80,
        urls=None,
        ssl_context=None,
        capacity=None,
        priority_keys=(),
        lighter_market_ids=None,
        link: MdLink | None = None,
        ws_venues: frozenset[str] = frozenset(),
        ws_shadow_venues: frozenset[str] = frozenset(),
        mono_clock=time.monotonic,
        wall_clock=time.time,
    ):
        self._ws_venues = frozenset(ws_venues)
        self._shadow_venues = frozenset(ws_shadow_venues)
        if self._ws_venues & self._shadow_venues:
            raise ValueError('ws_venues_overlap_shadow')
        self.bus = bus or CandidateBus()
        self._link = link
        self._mono = mono_clock
        self._clock = wall_clock
        self._router_lock = threading.Lock()
        self._lease_lock = threading.Lock()
        self._lifecycle = threading.Lock()
        self._capacity = capacity
        self._topology_ver = 0
        self._deferred_edges = frozenset()
        self._lease_gen = 0
        self._composite_leases: dict[int, tuple[int | None, int | None]] = {}
        self._started = False
        self._last_axis2_mono = 0.0
        self._shadow_callback_errors = 0

        all_insts = list(instruments)
        md_insts = [i for i in all_insts if i.market.exchange in self._ws_venues]
        py_insts = [i for i in all_insts if i.market.exchange not in self._ws_venues]
        sh_insts = [i for i in all_insts if i.market.exchange in self._shadow_venues]

        # 按当前集合与 priority_keys 分配初始容量预算（优先保障两端优先配额，总和严格 <= capacity）
        prio_set = frozenset(priority_keys)
        prio_md = sum(1 for i in md_insts if i.market.key in prio_set)
        prio_py = sum(1 for i in py_insts if i.market.key in prio_set)
        md_cap, py_cap = self._split_initial_caps(
            capacity, len(md_insts), len(py_insts), prio_md=prio_md, prio_py=prio_py,
        )

        self.shadow_comparator = (
            WsShadowComparator(self._shadow_venues, mono_clock=mono_clock)
            if self._shadow_venues else None
        )
        self.live_md: MdBooks | None = None
        if self._ws_venues:
            self.live_md = MdBooks(
                md_insts,
                bus=self.bus,
                shard_size=shard_size,
                urls=urls,
                ssl_context=ssl_context,
                capacity=md_cap,
                priority_keys=priority_keys,
                lighter_market_ids=lighter_market_ids,
                link=link,
                is_shadow=False,
                mono_clock=mono_clock,
                wall_clock=wall_clock,
                managed_by_router=True,
            )
            self.live_md._attach_router(self)

        self.live_py: WsBooks | None = None
        if self._ws_venues != _ALL_VENUES:
            self.live_py = WsBooks(
                py_insts,
                bus=self.bus,
                shard_size=shard_size,
                urls=urls,
                ssl_context=ssl_context,
                capacity=py_cap,
                priority_keys=priority_keys,
                lighter_market_ids=lighter_market_ids,
            )
            self.live_py._attach_router(self)

        self.shadow_md: MdBooks | None = None
        if self._shadow_venues:
            # 影子 Rust 严格仅镜像 live_py 实际在位（enabled）的影子所合约，杜绝无界订阅与 P0 建连批膨胀。
            init_sh_insts = list(self._py_enabled_shadow_targets().values()) if self.live_py is not None else sh_insts
            self.shadow_md = MdBooks(
                init_sh_insts,
                bus=None,
                shard_size=shard_size,
                urls=urls,
                ssl_context=ssl_context,
                capacity=None,
                priority_keys=(),
                lighter_market_ids=lighter_market_ids,
                link=link,
                is_shadow=True,
                mono_clock=mono_clock,
                wall_clock=wall_clock,
                managed_by_router=True,
                shadow_observer=self.shadow_comparator,
            )

        self._compile_from_backend()

    @staticmethod
    def _split_initial_caps(
        capacity: int | None,
        n_md: int,
        n_py: int,
        *,
        prio_md: int = 0,
        prio_py: int = 0,
    ) -> tuple[int | None, int | None]:
        if capacity is None:
            return None, None
        # 先预留双后端各自的 priority_keys 配额，防止单端子配额偏小误触发 allow_priority_overflow。
        if prio_md + prio_py <= capacity:
            rem_cap = capacity - prio_md - prio_py
            extra_md = min(max(0, n_md - prio_md), rem_cap)
            rem_after_md = rem_cap - extra_md
            extra_py = min(max(0, n_py - prio_py), rem_after_md)
            leftover = rem_after_md - extra_py
            return prio_md + extra_md, prio_py + extra_py + leftover
        # 全局 priority_keys 本身已超出 capacity：各按优先数上界切分，保持与单后端一致的溢出语义。
        take_md = min(capacity, prio_md)
        return take_md, max(0, capacity - take_md)

    @property
    def _hedge_ts_fault_gaps(self) -> int:
        total = 0
        if self.live_md is not None:
            total += getattr(self.live_md, '_hedge_ts_fault_gaps', 0)
        if self.live_py is not None:
            total += getattr(self.live_py, '_hedge_ts_fault_gaps', 0)
        return total

    def _backend_for_exchange(self, exchange: str):
        if exchange in self._ws_venues and self.live_md is not None:
            return self.live_md
        return self.live_py

    def _backend_for_key(self, key: str):
        ex = key.split('|', 1)[0] if isinstance(key, str) else ''
        return self._backend_for_exchange(ex)

    def _compile_from_backend(self) -> None:
        enabled = []
        if self.live_md is not None:
            with self.live_md._lock:
                enabled.extend(self.live_md._enabled_for_bus_locked())
        if self.live_py is not None:
            with self.live_py._lock:
                enabled.extend(
                    (_LeaseOnlyInstrument(**vars(slot.inst)) if k in self.live_py._lease_hidden else slot.inst)
                    for k, (_, slot) in self.live_py._index.items() if slot.enabled
                )
        with self._router_lock:
            self._topology_ver += 1
            topo_ver = self._topology_ver
        self.bus.compile(
            enabled,
            self.read_books,
            hedge_view=self._hedge_view,
            check_books=self.check_books,
            topology_version=topo_ver,
        )
        # 统一在每次拓扑变更（含 reconcile / try_lease / release_lease / 异步 UnsubAck 接纳）后同步镜像 shadow_md。
        if self.shadow_md is not None and self.live_py is not None:
            self._sync_shadow_from_live_py()

    def _hedge_view(self, key: str):
        be = self._backend_for_key(key)
        return be._hedge_view(key) if be is not None else None

    def _all_lease_hidden(self) -> set[str]:
        hidden = set()
        if self.live_md is not None:
            with self.live_md._lock:
                hidden.update(self.live_md._lease_hidden)
        if self.live_py is not None:
            with self.live_py._lock:
                hidden.update(self.live_py._lease_hidden)
        return hidden

    def _visible_edges(self, edges, *, restore_deferred=False):
        hidden = self._all_lease_hidden()
        with self._router_lock:
            if restore_deferred:
                edges = edges | self._deferred_edges
            self._deferred_edges = (
                frozenset(edge for edge in edges if not hidden.isdisjoint(edge))
                if hidden else frozenset()
            )
            return edges - self._deferred_edges

    def _sync_lease_edges(self):
        edges, _ = self.bus.allowed_edges_snapshot()
        if edges is not None:
            visible = self._visible_edges(edges, restore_deferred=True)
            if visible != edges:
                self.bus.set_allowed_edges(visible)

    def _on_py_publish(self, key: str, view, _now: float) -> None:
        comp = self.shadow_comparator
        if comp is not None:
            try:
                comp.on_py_book(key, view)
            except Exception:
                self._shadow_callback_errors += 1

    def _on_py_gap(self, key: str) -> None:
        comp = self.shadow_comparator
        if comp is not None:
            try:
                comp.on_py_gap(key)
            except Exception:
                self._shadow_callback_errors += 1

    def _update_candidates(self, key: str, view, now: float, **changes):
        if not fresh_book(view, now, 1.0):
            self.bus.clear_key(key)
            return
        if self._backend_for_key(key) is self.live_md and self.live_md is not None:
            if not self.live_md._fresh_mono_receipt(view, 1.0):
                self.bus.clear_key(key)
                return
        _graph_obj, peers, _max_skew_ms = self.bus.peer_snapshot(key)
        if not peers:
            return
        snap = {}
        for mk in peers:
            be = self._backend_for_key(mk)
            if be is None:
                continue
            if be is self.live_md:
                with be._lock:
                    entry, _ = be._collect_snap_entry_locked(mk, now)
                if entry is not None:
                    snap[mk] = entry
            else:
                with be._lock:
                    idx_entry = be._index.get(mk)
                    if idx_entry is None:
                        continue
                    shard, slot = idx_entry
                    active = shard.active
                    if not slot.enabled or active is None:
                        continue
                    state = active.states.get(slot.inst.market.raw_symbol)
                    v = state.view if state and state.ack else None
                    if v is None or (v.shard_epoch, v.slot_epoch) != (shard.epoch, slot.epoch):
                        continue
                    if not (v.exchange_at > 0 and 0 <= now - v.received_at <= 1.0 and 0 <= now - v.exchange_at <= 1.0):
                        continue
                    snap[mk] = (
                        slot.inst,
                        v,
                        (mk, shard.epoch, slot.epoch),
                        state.revision,
                        v.exchange_ms or round(v.exchange_at * 1000),
                    )
        if key not in snap:
            self.bus.clear_key(key)
            return
        self.bus.update(
            key,
            view.received_at,
            self.read_books,
            now,
            fast_snap=snap,
            token_factory=BookToken,
            **changes,
        )

    def set_lighter_market_ids(self, mapping):
        cleaned = WsBooks._validate_lighter_market_ids(mapping)
        if self.live_md is not None:
            self.live_md.set_lighter_market_ids(cleaned)
        if self.live_py is not None:
            self.live_py.set_lighter_market_ids(cleaned)
        if self.shadow_md is not None:
            self.shadow_md.set_lighter_market_ids(cleaned)

    def read_books(self, instruments, now, *, max_age=1.0, max_skew_ms=500, require_mono: bool = False):
        return self._read_books(instruments, now, max_age, max_skew_ms, build_books=True, require_mono=require_mono)

    def check_books(self, instruments, now, *, max_age=1.0, max_skew_ms=500, require_mono: bool = False):
        return self._read_books(instruments, now, max_age, max_skew_ms, build_books=False, require_mono=require_mono)

    def _read_books(self, instruments, now, max_age, max_skew_ms, *, build_books=True, require_mono: bool = False):
        instruments = tuple(instruments)
        if not (math.isfinite(max_age) and max_age > 0 and math.isfinite(max_skew_ms) and max_skew_ms > 0):
            return None, 'invalid_book_limits'
        if not instruments:
            return None, 'missing_book'
        # 快速单后端路径
        backends = [self._backend_for_exchange(i.market.exchange) for i in instruments]
        if any(b is None for b in backends):
            return None, 'unknown_market'
        if all(b is backends[0] for b in backends):
            fn = backends[0].read_books if build_books else backends[0].check_books
            return fn(instruments, now, max_age=max_age, max_skew_ms=max_skew_ms, require_mono=require_mono)

        # 跨后端（如 Rust binance + Python okx）：逐腿单读后再统一按精确 exchange_ms 校验 max_skew_ms。
        books = []
        epochs = []
        received_ats = []
        revisions = []
        received_monos = []
        exch_stamps_ms = []
        for inst, be in zip(instruments, backends):
            fn = be.read_books if build_books else be.check_books
            res, tok = fn([inst], now, max_age=max_age, max_skew_ms=max_skew_ms, require_mono=require_mono)
            if res is None:
                return None, tok
            v = be._peek_view(inst.market.key) if hasattr(be, '_peek_view') else be._hedge_view(inst.market.key)
            if build_books:
                books.append(res[0])
                if v is not None and (inst.market.key, v.shard_epoch, v.slot_epoch) == tok.epochs[0]:
                    exch_stamps_ms.append(v.exchange_ms or round(v.exchange_at * 1000))
                else:
                    exch_stamps_ms.append(round(res[0].exchange_at * 1000))
            else:
                if v is None:
                    return None, 'book_epoch'
                exch_stamps_ms.append(v.exchange_ms or round(v.exchange_at * 1000))
            epochs.extend(tok.epochs)
            received_ats.extend(tok.received_at)
            revisions.extend(tok.revisions)
            received_monos.extend(tok.received_mono)
        if len(exch_stamps_ms) >= 2 and max(exch_stamps_ms) - min(exch_stamps_ms) > max_skew_ms:
            return None, 'book_skew'
        merged_token = BookToken(
            tuple(epochs),
            tuple(received_ats),
            tuple(revisions),
            tuple(received_monos),
        )
        return (books if build_books else True), merged_token

    def read_quiet_peer_book(self, inst, now, *, max_book_age=5.0, max_feed_silence=1.0):
        be = self._backend_for_exchange(inst.market.exchange)
        if be is None:
            return None
        return be.read_quiet_peer_book(inst, now, max_book_age=max_book_age, max_feed_silence=max_feed_silence)

    def book_age_snapshot(self, inst, now) -> tuple[float, float] | None:
        be = self._backend_for_exchange(inst.market.exchange)
        return be.book_age_snapshot(inst, now) if be is not None else None

    def hedge_stale_status(self, inst, now, max_age=1.0, expected_epoch=None, *, require_mono: bool = False):
        be = self._backend_for_exchange(inst.market.exchange)
        if be is None:
            return 'unknown_market', None, None, None
        return be.hedge_stale_status(
            inst, now, max_age=max_age, expected_epoch=expected_epoch, require_mono=require_mono,
        )

    def hedge_revision_snapshot(self, inst, expected_epoch=None):
        be = self._backend_for_exchange(inst.market.exchange)
        if be is None:
            return None, None, None, None
        return be.hedge_revision_snapshot(inst, expected_epoch=expected_epoch)

    def diagnose_book_stale(self, inst, now, max_age=1.0) -> str:
        be = self._backend_for_exchange(inst.market.exchange)
        if be is None:
            return 'unknown_market'
        return be.diagnose_book_stale(inst, now, max_age=max_age)

    def occupancy(self):
        enabled = unsub_pending = pending_adds = 0
        for be in (self.live_md, self.live_py):
            if be is None:
                continue
            occ = be.occupancy()
            enabled += occ['enabled']
            unsub_pending += occ['unsub_pending']
            pending_adds += occ['pending_adds']
        return dict(
            enabled=enabled,
            unsub_pending=unsub_pending,
            occupied=enabled + unsub_pending,
            pending_adds=pending_adds,
        )

    def topology_version(self):
        with self._router_lock:
            return self._topology_ver

    def status_snapshot(self):
        occ = self.occupancy()
        return self.topology_version(), occ['pending_adds']

    def active_markets(self):
        out = {}
        if self.live_md is not None:
            out.update(self.live_md.active_markets())
        if self.live_py is not None:
            out.update(self.live_py.active_markets())
        return out

    def active_markets_with_version(self):
        return self.active_markets(), self.topology_version()

    def snapshot_markets(self):
        out = {}
        if self.live_md is not None:
            out.update(self.live_md.snapshot_markets())
        if self.live_py is not None:
            out.update(self.live_py.snapshot_markets())
        return out

    def has_active_lease(self, key, *, generation=None) -> bool:
        be = self._backend_for_key(key)
        if be is None:
            return False
        if generation is None:
            return be.has_active_lease(key)
        with self._router_lock:
            pair = self._composite_leases.get(generation)
        if pair is None:
            return False
        md_gen, py_gen = pair
        sub_gen = md_gen if be is self.live_md else py_gen
        return sub_gen is not None and be.has_active_lease(key, generation=sub_gen)

    def try_lease(self, insts, *, ttl_s=60.0, capacity_total=None) -> LeaseGrant | None:
        insts = tuple(insts)
        if not insts:
            return None
        md_insts = [i for i in insts if i.market.exchange in self._ws_venues]
        py_insts = [i for i in insts if i.market.exchange not in self._ws_venues]
        with self._lease_lock:
            with self._router_lock:
                cap = self._capacity if capacity_total is None else capacity_total
            occ_md = self.live_md.occupancy() if self.live_md is not None else dict(occupied=0, pending_adds=0)
            occ_py = self.live_py.occupancy() if self.live_py is not None else dict(occupied=0, pending_adds=0)
            md_grant = py_grant = None
            if md_insts and self.live_md is not None:
                md_cap = None if cap is None else max(0, cap - occ_py['occupied'] - occ_py['pending_adds'])
                md_grant = self.live_md.try_lease(md_insts, ttl_s=ttl_s, capacity_total=md_cap)
                if md_grant is None:
                    return None
                occ_md = self.live_md.occupancy()
            if py_insts and self.live_py is not None:
                py_cap = None if cap is None else max(0, cap - occ_md['occupied'] - occ_md['pending_adds'])
                py_grant = self.live_py.try_lease(py_insts, ttl_s=ttl_s, capacity_total=py_cap)
                if py_grant is None:
                    if md_grant is not None and self.live_md is not None:
                        self.live_md.release_lease(md_grant.generation)
                    return None
            with self._router_lock:
                self._lease_gen += 1
                gen = self._lease_gen
                self._composite_leases[gen] = (
                    md_grant.generation if md_grant is not None else None,
                    py_grant.generation if py_grant is not None else None,
                )
            created = md_grant.created_at if md_grant is not None else py_grant.created_at
            expires = md_grant.expires_at if md_grant is not None else py_grant.expires_at
            keys = tuple(i.market.key for i in insts)
        self._sync_lease_edges()
        self._compile_from_backend()
        return LeaseGrant(gen, keys, created, expires)

    def release_lease(self, generation) -> bool:
        with self._lease_lock:
            with self._router_lock:
                pair = self._composite_leases.pop(generation, None)
            if pair is None:
                return False
            md_gen, py_gen = pair
            ok = False
            if md_gen is not None and self.live_md is not None:
                ok |= self.live_md.release_lease(md_gen)
            if py_gen is not None and self.live_py is not None:
                ok |= self.live_py.release_lease(py_gen)
        self._sync_lease_edges()
        self._compile_from_backend()
        return ok

    def lease_ready(self, inst, now, *, max_age=1.0, max_skew_ms=500.0) -> BookToken | None:
        ok, token = self.check_books([inst], now, max_age=max_age, max_skew_ms=max_skew_ms, require_mono=True)
        return token if ok else None

    def _py_enabled_shadow_targets(self) -> dict[str, Instrument]:
        if self.live_py is None or not self._shadow_venues:
            return {}
        with self.live_py._lock:
            return {
                k: slot.inst
                for k, (_, slot) in self.live_py._index.items()
                if slot.enabled and slot.inst.market.exchange in self._shadow_venues
            }

    def _sync_shadow_from_live_py(self) -> None:
        if self.shadow_md is None or self.live_py is None:
            return
        self.shadow_md.reconcile(
            self._py_enabled_shadow_targets(),
            capacity=None,
            allowed_edges=None,
            priority_keys=(),
            freeze_evictions=False,
        )

    @staticmethod
    def _inspect_backend_reconcile_state(be, sub_targets: dict, prio_set: frozenset, freeze_evictions: bool):
        """在单后端锁内精确采集租约、在位槽、在途退订、有效优先键与待接纳优先数，供全局容量守恒分配使用。"""
        with be._lock:
            leased_keys = set()
            for record in be._lease_records.values():
                leased_keys.update(record['insts'].keys())
            effective_targets = set(sub_targets) | leased_keys

            enabled_keys = set()
            unsub_pending_keys = set()
            will_become_unsub = 0
            if isinstance(be, MdBooks):
                for key, slot in be._slots.items():
                    if slot.enabled:
                        enabled_keys.add(key)
                        if not freeze_evictions and key not in effective_targets and slot.remote_subscribed:
                            will_become_unsub += 1
                    elif slot.unsub_pending:
                        unsub_pending_keys.add(key)
            else:
                for key, (shard, slot) in be._index.items():
                    if slot.enabled:
                        enabled_keys.add(key)
                        if not freeze_evictions and key not in effective_targets:
                            raw = slot.inst.market.raw_symbol
                            if any(
                                feed is not None and (raw in feed.states or raw in feed.pending_topics)
                                for feed in (shard.active, shard.warming)
                            ):
                                will_become_unsub += 1
                    elif be._slot_occupied_locked(shard, slot.inst.market.raw_symbol, slot):
                        unsub_pending_keys.add(key)

            kept_enabled_keys = enabled_keys if freeze_evictions else (enabled_keys & effective_targets)
            min_occupied = len(kept_enabled_keys) + len(unsub_pending_keys) + will_become_unsub
            effective_keys = effective_targets | (enabled_keys | set(be._pending_adds) if freeze_evictions else set())
            # 与单后端 reconcile 口径一致：租约键不计入 priority_keys 溢出通道；已启用键优先排前以保证截断稳定性。
            raw_prio = [k for k in effective_keys if k in prio_set and k not in leased_keys]
            raw_prio.sort(key=lambda k: (0 if k in kept_enabled_keys else 1, k))
            # 排除已在 unsub_pending 屏障中占位的优先键（本轮会被 _admit_pending_locked 跳过），防配额虚增误接普通槽。
            pending_prio = sum(
                1 for k in raw_prio
                if k not in kept_enabled_keys and k not in unsub_pending_keys
            )
            return min_occupied, raw_prio, pending_prio

    @staticmethod
    def _bound_priority_keys(eff_prio: list[str], sub_cap: int | None, *, global_prio_overflow: bool):
        if sub_cap is None or global_prio_overflow or len(eff_prio) <= sub_cap:
            return tuple(eff_prio)
        # 全局有效 priority_keys 未超总容量，仅因另一后端租约/冻结占槽导致本端 sub_cap 偏小时，
        # 截断传给单端的 priority_keys 至 sub_cap，杜绝单端误触发 allow_priority_overflow 突破全局容量上限。
        return tuple(eff_prio[:max(0, sub_cap)])

    def reconcile(self, target_markets, *, capacity=192, allowed_edges=None, priority_keys=(),
                  freeze_evictions=False):
        if capacity is not None and (type(capacity) is not int or capacity < 0):
            raise ValueError('invalid_capacity')
        md_targets = {k: v for k, v in target_markets.items() if v.market.exchange in self._ws_venues}
        py_targets = {k: v for k, v in target_markets.items() if v.market.exchange not in self._ws_venues}

        edges_changed = False
        if allowed_edges is not None:
            visible = self._visible_edges(frozenset(allowed_edges))
            _, edges_changed = self.bus.set_allowed_edges(visible)

        with self._router_lock:
            self._capacity = capacity

        # 单后端快速路径
        if self.live_md is None and self.live_py is not None:
            res = self.live_py.reconcile(
                py_targets, capacity=capacity, allowed_edges=None,
                priority_keys=priority_keys, freeze_evictions=freeze_evictions,
            )
            self._sync_shadow_from_live_py()
            if edges_changed:
                self._compile_from_backend()
            return res

        if self.live_py is None and self.live_md is not None:
            res = self.live_md.reconcile(
                md_targets, capacity=capacity, allowed_edges=None,
                priority_keys=priority_keys, freeze_evictions=freeze_evictions,
            )
            if edges_changed:
                self._compile_from_backend()
            return res

        # 双后端全局容量守恒：精确纳入租约、freeze_evictions 保底槽、在途退订占位与待接纳 priority_keys 配额。
        prio_set = frozenset(priority_keys)
        if capacity is None:
            cap_md = cap_py = None
            md_prio_1 = py_prio_arg = priority_keys
            global_prio_overflow = False
            md_eff_prio = py_eff_prio = []
        else:
            min_md, md_eff_prio, md_pending_prio = self._inspect_backend_reconcile_state(
                self.live_md, md_targets, prio_set, freeze_evictions,
            )
            min_py, py_eff_prio, py_pending_prio = self._inspect_backend_reconcile_state(
                self.live_py, py_targets, prio_set, freeze_evictions,
            )
            total_eff_prio = len(md_eff_prio) + len(py_eff_prio)
            global_prio_overflow = total_eff_prio > capacity
            if global_prio_overflow:
                # 全局优先已超总容量：仅放行 live_md 的保底槽与待接纳优先槽，严禁混入普通非优先槽。
                cap_md = min_md + md_pending_prio
            else:
                # 在真实剩余空位 free 中先保障两端 pending_prio，避免 live_md 普通槽饿死 live_py 优先槽。
                free = max(0, capacity - min_md - min_py)
                py_prio_reserve = min(py_pending_prio, max(0, free - md_pending_prio))
                py_reserve = min_py + py_prio_reserve
                cap_md = max(0, capacity - py_reserve)
            md_prio_1 = self._bound_priority_keys(
                md_eff_prio, cap_md, global_prio_overflow=global_prio_overflow,
            )

        r_md = self.live_md.reconcile(
            md_targets, capacity=cap_md, allowed_edges=None,
            priority_keys=md_prio_1, freeze_evictions=freeze_evictions,
        )
        # 依据 live_md 真实占用精确分配 live_py 配额（严守 occupied_md + occupied_py <= capacity）
        if capacity is not None:
            actual_md = self.live_md.occupancy()['occupied']
            cap_py = max(0, capacity - actual_md)
            py_prio_arg = self._bound_priority_keys(
                py_eff_prio, cap_py, global_prio_overflow=global_prio_overflow,
            )
        r_py = self.live_py.reconcile(
            py_targets, capacity=cap_py, allowed_edges=None,
            priority_keys=py_prio_arg, freeze_evictions=freeze_evictions,
        )
        # 若 live_py 释放了空位且 live_md 仍有待接纳槽（非全局优先超容时），再精确回补一轮
        if capacity is not None and not global_prio_overflow and r_md['pending_adds'] > 0:
            actual_py = self.live_py.occupancy()['occupied']
            new_cap_md = max(0, capacity - actual_py)
            if new_cap_md > (cap_md or 0):
                md_prio_2 = self._bound_priority_keys(
                    md_eff_prio, new_cap_md, global_prio_overflow=global_prio_overflow,
                )
                r_md2 = self.live_md.reconcile(
                    md_targets, capacity=new_cap_md, allowed_edges=None,
                    priority_keys=md_prio_2, freeze_evictions=freeze_evictions,
                )
                r_md['added'] = list(r_md['added']) + list(r_md2['added'])
                r_md['pending_adds'] = r_md2['pending_adds']
                r_md['occupied'] = r_md2['occupied']

        # 收紧双端驻留子配额使非溢出态恒满足 live_md._capacity + live_py._capacity <= capacity
        if capacity is not None and not global_prio_overflow:
            self._tighten_sub_caps()

        self._compile_from_backend()
        occ = self.occupancy()
        return dict(
            added=list(r_md['added']) + list(r_py['added']),
            removed=list(r_md['removed']) + list(r_py['removed']),
            kept=list(r_md['kept']) + list(r_py['kept']),
            pending_adds=occ['pending_adds'],
            occupied=occ['occupied'],
        )

    def _tighten_sub_caps(self) -> None:
        with self._router_lock:
            cap = self._capacity
        if cap is None or self.live_md is None or self.live_py is None:
            return
        occ_md = self.live_md.occupancy()['occupied']
        occ_py = self.live_py.occupancy()['occupied']
        md_cap = min(cap, occ_md)
        py_cap = min(max(0, cap - md_cap), occ_py)
        with self.live_md._lock:
            self.live_md._capacity = md_cap
        with self.live_py._lock:
            self.live_py._capacity = py_cap

    def _admit_other_backend_pending(self, other, free_cap: int) -> None:
        if isinstance(other, MdBooks):
            other._set_capacity_and_admit(free_cap)
            return
        admitted = []
        with other._lock:
            other._capacity = free_cap
            other._reap_disabled_locked()
            if other._pending_adds:
                admitted = other._admit_pending_locked()
                if admitted:
                    for mk in admitted:
                        other._invalidate_eval(mk)
        if admitted:
            other._compile()
            other._wake()

    def unsubscribe(self, market_key):
        be = self._backend_for_key(market_key)
        if be is not None:
            be.unsubscribe(market_key)
        with self._router_lock:
            cap = self._capacity
        if cap is not None and self.live_md is not None and self.live_py is not None and be is not None:
            other = self.live_py if be is self.live_md else self.live_md
            be_occ = be.occupancy()['occupied']
            with be._lock:
                be._capacity = min(cap, be_occ)
            free_for_other = max(0, cap - min(cap, be_occ))
            other_occ = other.occupancy()
            if other_occ['pending_adds'] > 0 and free_for_other > other_occ['occupied']:
                self._admit_other_backend_pending(other, free_for_other)
            self._tighten_sub_caps()
        if self.shadow_md is not None and self.live_py is not None:
            self._sync_shadow_from_live_py()

    def replace_instrument(self, inst):
        be = self._backend_for_exchange(inst.market.exchange)
        with self._router_lock:
            cap = self._capacity
        if cap is not None and self.live_md is not None and self.live_py is not None and be is not None:
            other = self.live_py if be is self.live_md else self.live_md
            other_occ = other.occupancy()['occupied']
            with other._lock:
                other._capacity = min(cap, other_occ)
            with be._lock:
                be._capacity = max(0, cap - min(cap, other_occ))
        if be is not None:
            be.replace_instrument(inst)
        if cap is not None and self.live_md is not None and self.live_py is not None:
            self._tighten_sub_caps()
        if self.shadow_md is not None and self.live_py is not None:
            self._sync_shadow_from_live_py()

    def stage_timing_metrics(self) -> dict:
        if self.live_py is not None and self.live_md is None:
            return self.live_py.stage_timing_metrics()
        if self.live_md is not None and self.live_py is None:
            return self.live_md.stage_timing_metrics()
        return self.live_md.stage_timing_metrics() if self.live_md is not None else {}

    def md_metrics(self) -> dict:
        out = dict(
            ws_venues=sorted(self._ws_venues),
            ws_shadow_venues=sorted(self._shadow_venues),
        )
        if self.live_md is not None:
            out['live_md'] = self.live_md.md_metrics()
        if self.shadow_md is not None:
            out['shadow_md'] = self.shadow_md.md_metrics()
        if self.shadow_comparator is not None:
            out['shadow_ws'] = self.shadow_comparator.snapshot_metrics()
            if self._shadow_callback_errors:
                out['shadow_callback_errors'] = self._shadow_callback_errors
        return out

    # =========================================================================
    # 单一 MdLink 联合分发（确保 live_md 与 shadow_md 共享单次 CATALOG_UPSERT(reset=True)）
    # =========================================================================

    def _on_link_connect(self, session_gen: int, welcome: dict) -> None:
        all_cat = []
        all_subs = []
        lighter_ids = {}
        watch_indices = []
        if self.live_md is not None:
            cat, subs, lids, widx = self.live_md._prepare_connect_replay(session_gen)
            all_cat.extend(cat)
            all_subs.extend(subs)
            lighter_ids.update(lids)
            watch_indices.extend(widx)
        if self.shadow_md is not None:
            cat, subs, lids, _ = self.shadow_md._prepare_connect_replay(session_gen)
            all_cat.extend(cat)
            all_subs.extend(subs)
            lighter_ids.update(lids)
        msgs = [(L.MSG_CATALOG_UPSERT, dict(reset=True, entries=all_cat))]
        if lighter_ids:
            msgs.append((L.MSG_SET_LIGHTER_ROUTING, dict(market_ids=lighter_ids)))
        msgs.extend(all_subs)
        if watch_indices:
            msgs.append((L.MSG_SET_WATCH, dict(indices=watch_indices)))
        if self._link is not None and self._link.connected:
            frames = [
                encode_json_frame(mt, body, flags=L.FLAG_URGENT, seq_or_req_id=self._link.next_req_id())
                for mt, body in msgs
            ]
            self._link.enqueue_batch(frames, urgent=True)
        self._compile_from_backend()

    def _on_link_disconnect(self, new_session_gen: int, reason: str) -> None:
        if self.live_md is not None:
            self.live_md._on_disconnect(new_session_gen, reason)
        if self.shadow_md is not None:
            self.shadow_md._on_disconnect(new_session_gen, reason)
        if self.shadow_comparator is not None:
            self.shadow_comparator.clear_pending()

    def _on_link_tick(self) -> None:
        if self.live_md is not None:
            self.bus.check_hedge(self._clock())
        # 轴二抽样：每 1s 抽样对比一次原生 Python 与影子 Rust 的 7 态 hedge_stale_status。
        if self.shadow_md is not None and self.live_py is not None and self.shadow_comparator is not None:
            mono_now = self._mono()
            if mono_now - self._last_axis2_mono >= 1.0:
                self._last_axis2_mono = mono_now
                now = self._clock()
                with self.shadow_md._lock:
                    connected = self.shadow_md._connected
                    acked_insts = [
                        (k, s.inst) for k, s in self.shadow_md._slots.items()
                        if s.enabled and s.ack
                    ]
                if connected:
                    for key, inst in acked_insts:
                        try:
                            py_st = self.live_py.hedge_stale_status(inst, now)[0]
                            ru_st = self.shadow_md.hedge_stale_status(inst, now)[0]
                            if py_st != 'unknown_market':
                                self.shadow_comparator.record_hedge_status_compare(key, py_st, ru_st)
                        except Exception:
                            self._shadow_callback_errors += 1

    def _on_book_batch(self, batch_mono_ns: int, batch_flags: int, records: list) -> None:
        if self.live_md is not None and self.shadow_md is None:
            self.live_md._on_book_batch(batch_mono_ns, batch_flags, records)
            return
        if self.shadow_md is not None and self.live_md is None:
            self.shadow_md._on_book_batch(batch_mono_ns, batch_flags, records)
            return
        live_recs = []
        shadow_recs = []
        with self.live_md._lock:
            live_ids = set(self.live_md._idx_to_key)
        for rec in records:
            rec_idx = rec[1] if isinstance(rec, tuple) else rec['idx']
            if rec_idx in live_ids:
                live_recs.append(rec)
            else:
                shadow_recs.append(rec)
        if live_recs:
            self.live_md._on_book_batch(batch_mono_ns, batch_flags, live_recs)
        if shadow_recs:
            self.shadow_md._on_book_batch(batch_mono_ns, batch_flags, shadow_recs)

    _on_book_batch._accepts_fast_records = True

    def _on_slot_event(self, ev: dict) -> None:
        if self.live_md is not None:
            self.live_md._on_slot_event(ev)
        if self.shadow_md is not None:
            self.shadow_md._on_slot_event(ev)

    def _on_feed_state(self, fs: dict) -> None:
        if self.live_md is not None:
            self.live_md._on_feed_state(fs)
        if self.shadow_md is not None:
            self.shadow_md._on_feed_state(fs)

    def _on_sub_ack(self, msg: dict) -> None:
        if self.live_md is not None:
            self.live_md._on_sub_ack(msg)
        if self.shadow_md is not None:
            self.shadow_md._on_sub_ack(msg)

    def _on_unsub_ack(self, msg: dict) -> None:
        if self.live_md is not None:
            self.live_md._on_unsub_ack(msg)
        if self.shadow_md is not None:
            self.shadow_md._on_unsub_ack(msg)

    def _on_sub_fail(self, msg: dict) -> None:
        if self.live_md is not None:
            self.live_md._on_sub_fail(msg)
        if self.shadow_md is not None:
            self.shadow_md._on_sub_fail(msg)

    def start(self):
        with self._lifecycle:
            if self._started:
                raise RuntimeError('engine_already_started')
            self._started = True
            if self.live_py is not None:
                self.live_py.start()
            if self._link is not None and (self.live_md is not None or self.shadow_md is not None):
                self._link.register_lifecycle(
                    on_connect=self._on_link_connect,
                    on_disconnect=self._on_link_disconnect,
                    on_tick=self._on_link_tick,
                )
                self._link.set_handlers(
                    on_book_batch=self._on_book_batch,
                    on_slot_event=self._on_slot_event,
                    on_feed_state=self._on_feed_state,
                    on_sub_ack=self._on_sub_ack,
                    on_unsub_ack=self._on_unsub_ack,
                    on_sub_fail=self._on_sub_fail,
                )
                if self.live_md is not None:
                    self.live_md.start()
                    self.bus.set_hedge_listener(self.live_md._on_hedge_change)
                if self.shadow_md is not None:
                    self.shadow_md.start()
                if self._link.connected:
                    self._on_link_connect(self._link.session_gen, {})
        return self

    def request_stop(self):
        with self._lifecycle:
            if not self._started:
                return
            if self.live_md is not None:
                self.bus.set_hedge_listener(None)
            if self._link is not None:
                # 退场时显式清空 Rust 侧 watch 与目录（即使 UDS 暂未断开，也立即关闭全部上游 WS 分片，满足 I12）。
                if self._link.connected and (self.live_md is not None or self.shadow_md is not None):
                    frames = [
                        encode_json_frame(
                            L.MSG_SET_WATCH, dict(indices=[]),
                            flags=L.FLAG_URGENT, seq_or_req_id=self._link.next_req_id(),
                        ),
                        encode_json_frame(
                            L.MSG_CATALOG_UPSERT, dict(reset=True, entries=[]),
                            flags=L.FLAG_URGENT, seq_or_req_id=self._link.next_req_id(),
                        ),
                    ]
                    self._link.enqueue_batch(frames, urgent=True)
                self._link.unregister_lifecycle(
                    on_connect=self._on_link_connect,
                    on_disconnect=self._on_link_disconnect,
                    on_tick=self._on_link_tick,
                )
                self._link.clear_ws_handlers()
            if self.live_py is not None:
                self.live_py.request_stop()
            if self.live_md is not None:
                self.live_md.request_stop()
            if self.shadow_md is not None:
                self.shadow_md.request_stop()

    def stop(self):
        self.request_stop()
        with self._lifecycle:
            self._started = False
        if self.live_py is not None:
            self.live_py.stop()
        if self.live_md is not None:
            self.live_md.stop()
        if self.shadow_md is not None:
            self.shadow_md.stop()
