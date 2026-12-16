"""Pure-stdlib UDS SOCK_STREAM IPC client and binary codec for Rust crossex-md sidecar."""

from collections import Counter, deque
from collections.abc import Callable
import json
import math
import os
import selectors
import socket
import threading
import time

from . import _md_layout as L
from ._parse import stage3_perf_fast_path_enabled, stage3c_perf_fast_path_enabled


_DATA_MSG_TYPES = frozenset((L.MSG_BOOK_BATCH, L.MSG_SLOT_EVENT, L.MSG_FEED_STATE))
_CTRL_MSG_TYPES = frozenset((
    L.MSG_HELLO, L.MSG_WELCOME,
    L.MSG_CATALOG_UPSERT, L.MSG_SUBSCRIBE, L.MSG_UNSUBSCRIBE,
    L.MSG_SET_LIGHTER_ROUTING, L.MSG_SET_WATCH,
    L.MSG_SENTINEL_CATALOG, L.MSG_SENTINEL_BASELINE, L.MSG_SENTINEL_HOTPARAMS,
    L.MSG_SENTINEL_RECORD_REJECT, L.MSG_VENUE_RATE_LIMIT,
    L.MSG_SUB_ACK, L.MSG_UNSUB_ACK, L.MSG_SUB_FAIL,
    L.MSG_SENTINEL_ROUND, L.MSG_SENTINEL_TEE_RESULT,
    L.MSG_PING, L.MSG_PONG, L.MSG_GOODBYE,
))

PING_INTERVAL_S = 0.200
PONG_TIMEOUT_S = 1.000
HANDSHAKE_TIMEOUT_S = 2.000
DEFAULT_CLOCK_PROOF_MAX_RTT_NS = 5_000_000
WALL_MONO_DRIFT_WARN_NS = 50_000_000
RECONNECT_BACKOFF_S = (0.1, 0.2, 0.5, 1.0)
P0_OUTBOX_CAP = 4096
P1_OUTBOX_CAP = 64


class ProtocolError(ValueError):
    """Raised when an IPC frame violates magic, version, length, or layout invariants."""


def is_data_msg(msg_type: int) -> bool:
    return msg_type in _DATA_MSG_TYPES


def max_payload_len_for(msg_type: int) -> int:
    if msg_type in _DATA_MSG_TYPES:
        return L.MAX_DATA_PAYLOAD_LEN
    if msg_type == L.MSG_SHADOW_TICKER_TEE:
        return L.MAX_TEE_PAYLOAD_LEN
    if msg_type in _CTRL_MSG_TYPES:
        return L.MAX_CTRL_PAYLOAD_LEN
    raise ProtocolError(f'unknown_msg_type:0x{msg_type:02x}')


def encode_frame(msg_type: int, payload: bytes, *, flags: int = 0, seq_or_req_id: int = 0) -> bytes:
    limit = max_payload_len_for(msg_type)
    n = len(payload)
    if n > limit:
        raise ProtocolError(f'payload_too_large:{n}>{limit}')
    header = L.FRAME_HEADER_STRUCT.pack(
        n, L.FRAME_MAGIC, L.PROTOCOL_VERSION, msg_type, flags & 0xFF, seq_or_req_id & 0xFFFFFFFFFFFFFFFF,
    )
    return header + payload


def encode_json_frame(msg_type: int, body: dict, *, flags: int = 0, seq_or_req_id: int = 0) -> bytes:
    raw = json.dumps(body, separators=(',', ':'), allow_nan=False).encode('utf-8')
    return encode_frame(msg_type, raw, flags=flags, seq_or_req_id=seq_or_req_id)


def decode_frame_header(buf: bytes | bytearray | memoryview, offset: int = 0) -> tuple[int, int, int, int]:
    if len(buf) - offset < L.FRAME_HEADER_SIZE:
        raise ProtocolError('truncated_frame_header')
    payload_len, magic, version, msg_type, flags, seq_or_req_id = L.FRAME_HEADER_STRUCT.unpack_from(buf, offset)
    if magic != L.FRAME_MAGIC:
        raise ProtocolError(f'invalid_magic:0x{magic:02x}')
    if version != L.PROTOCOL_VERSION:
        raise ProtocolError(f'unsupported_version:{version}')
    limit = max_payload_len_for(msg_type)
    if payload_len > limit:
        raise ProtocolError(f'payload_too_large:{payload_len}>{limit}')
    return payload_len, msg_type, flags, seq_or_req_id


def encode_tee_payload(
    *,
    recv_wall_ns: int,
    recv_mono_ns: int,
    round_id: int,
    venue_id: int,
    tee_flags: int,
    raw_bytes: bytes = b'',
) -> bytes:
    raw_len = len(raw_bytes)
    if L.TEE_HEADER_SIZE + raw_len > L.MAX_TEE_PAYLOAD_LEN:
        raise ProtocolError('tee_payload_too_large')
    hdr = L.TEE_HEADER_STRUCT.pack(
        max(0, int(recv_wall_ns)),
        max(0, int(recv_mono_ns)),
        int(round_id) & 0xFFFFFFFF,
        int(venue_id) & 0xFF,
        int(tee_flags) & 0xFF,
        0,
        raw_len,
    )
    return hdr + raw_bytes


def decode_tee_payload(payload: bytes | memoryview) -> tuple[dict, memoryview]:
    mv = memoryview(payload)
    if len(mv) < L.TEE_HEADER_SIZE:
        raise ProtocolError('truncated_tee_header')
    vals = L.TEE_HEADER_STRUCT.unpack_from(mv, 0)
    hdr = dict(zip(L.TEE_HEADER_FIELDS, vals))
    if L.TEE_HEADER_SIZE + hdr['raw_len'] != len(mv):
        raise ProtocolError('tee_raw_len_mismatch')
    return hdr, mv[L.TEE_HEADER_SIZE:]


def decode_slot_event(payload: bytes | memoryview) -> dict:
    if len(payload) < L.SLOT_EVENT_SIZE:
        raise ProtocolError('truncated_slot_event')
    vals = L.SLOT_EVENT_STRUCT.unpack_from(payload, 0)
    return dict(zip(L.SLOT_EVENT_FIELDS, vals))


def decode_feed_state(payload: bytes | memoryview) -> dict:
    if len(payload) < L.FEED_STATE_SIZE:
        raise ProtocolError('truncated_feed_state')
    vals = L.FEED_STATE_STRUCT.unpack_from(payload, 0)
    return dict(zip(L.FEED_STATE_FIELDS, vals))


def decode_book_batch(payload: bytes | memoryview) -> tuple[int, int, list[dict]]:
    mv = memoryview(payload)
    if len(mv) < L.BATCH_HEADER_SIZE:
        raise ProtocolError('truncated_batch_header')
    batch_mono_ns, record_count, batch_flags = L.BATCH_HEADER_STRUCT.unpack_from(mv, 0)
    offset = L.BATCH_HEADER_SIZE
    records = []
    total = len(mv)
    for _ in range(record_count):
        if offset + 16 > total:
            raise ProtocolError('truncated_batch_record')
        kind = int.from_bytes(mv[offset + 12:offset + 14], 'little')
        if kind == L.RECORD_KIND_TOP:
            if offset + L.TOP_RECORD_HEADER_SIZE > total:
                raise ProtocolError('truncated_top_record')
            vals = L.TOP_RECORD_HEADER_STRUCT.unpack_from(mv, offset)
            rec = dict(zip(L.TOP_RECORD_HEADER_FIELDS, vals))
            bid_n = rec['bid_levels']
            ask_n = rec['ask_levels']
            if bid_n > L.TOP_LEVELS_N or ask_n > L.TOP_LEVELS_N:
                raise ProtocolError('levels_exceed_top_levels_n')
            start = offset
            offset += L.TOP_RECORD_HEADER_SIZE
            bids = []
            for _ in range(bid_n):
                if offset >= total:
                    raise ProtocolError('truncated_level')
                px_len = mv[offset]
                offset += 1
                if offset + px_len >= total:
                    raise ProtocolError('truncated_level')
                px = bytes(mv[offset:offset + px_len])
                offset += px_len
                qty_len = mv[offset]
                offset += 1
                if offset + qty_len > total:
                    raise ProtocolError('truncated_level')
                qty = bytes(mv[offset:offset + qty_len])
                offset += qty_len
                bids.append((px, qty))
            asks = []
            for _ in range(ask_n):
                if offset >= total:
                    raise ProtocolError('truncated_level')
                px_len = mv[offset]
                offset += 1
                if offset + px_len >= total:
                    raise ProtocolError('truncated_level')
                px = bytes(mv[offset:offset + px_len])
                offset += px_len
                qty_len = mv[offset]
                offset += 1
                if offset + qty_len > total:
                    raise ProtocolError('truncated_level')
                qty = bytes(mv[offset:offset + qty_len])
                offset += qty_len
                asks.append((px, qty))
            rem = (offset - start) % 8
            if rem:
                pad = 8 - rem
                if offset + pad > total:
                    raise ProtocolError('truncated_top_padding')
                offset += pad
            rec['bids'] = bids
            rec['asks'] = asks
            records.append(rec)
        elif kind == L.RECORD_KIND_TOUCH:
            if offset + L.TOUCH_RECORD_SIZE > total:
                raise ProtocolError('truncated_touch_record')
            vals = L.TOUCH_RECORD_STRUCT.unpack_from(mv, offset)
            records.append(dict(zip(L.TOUCH_RECORD_FIELDS, vals)))
            offset += L.TOUCH_RECORD_SIZE
        else:
            raise ProtocolError(f'unknown_record_kind:{kind}')
    return batch_mono_ns, batch_flags, records


def _decode_book_batch_fast_mv(mv: memoryview) -> tuple[int, int, list[tuple]]:
    """在已托管的 memoryview 上直接索引解包，严禁创建额外未释放 memoryview 包装（P0-3）。"""
    total = len(mv)
    if total < L.BATCH_HEADER_SIZE:
        raise ProtocolError('truncated_batch_header')
    batch_mono_ns, record_count, batch_flags = L.BATCH_HEADER_STRUCT.unpack_from(mv, 0)
    offset = L.BATCH_HEADER_SIZE
    records = []
    top_kind = L.RECORD_KIND_TOP
    touch_kind = L.RECORD_KIND_TOUCH
    top_hdr_size = L.TOP_RECORD_HEADER_SIZE
    top_hdr_unpack = L.TOP_RECORD_HEADER_STRUCT.unpack_from
    touch_size = L.TOUCH_RECORD_SIZE
    touch_unpack = L.TOUCH_RECORD_STRUCT.unpack_from
    max_levels = L.TOP_LEVELS_N
    for _ in range(record_count):
        if offset + 16 > total:
            raise ProtocolError('truncated_batch_record')
        kind = mv[offset + 12] | (mv[offset + 13] << 8)
        if kind == top_kind:
            if offset + top_hdr_size > total:
                raise ProtocolError('truncated_top_record')
            (idx, slot_epoch, rust_shard_epoch, _rkind, record_flags, revision,
             recv_mono_ns, recv_wall_ns, exch_ms, _exch_seq, bid_n, ask_n) = top_hdr_unpack(mv, offset)
            if bid_n > max_levels or ask_n > max_levels:
                raise ProtocolError('levels_exceed_top_levels_n')
            start = offset
            levels_start = offset + top_hdr_size
            pos = levels_start
            tb_s = tb_e = ta_s = ta_e = 0
            for i in range(bid_n):
                if pos >= total:
                    raise ProtocolError('truncated_level')
                px_len = mv[pos]
                pos += 1
                if pos + px_len >= total:
                    raise ProtocolError('truncated_level')
                if i == 0:
                    tb_s = pos
                    tb_e = pos + px_len
                pos += px_len
                qty_len = mv[pos]
                pos += 1
                if pos + qty_len > total:
                    raise ProtocolError('truncated_level')
                pos += qty_len
            for i in range(ask_n):
                if pos >= total:
                    raise ProtocolError('truncated_level')
                px_len = mv[pos]
                pos += 1
                if pos + px_len >= total:
                    raise ProtocolError('truncated_level')
                if i == 0:
                    ta_s = pos
                    ta_e = pos + px_len
                pos += px_len
                qty_len = mv[pos]
                pos += 1
                if pos + qty_len > total:
                    raise ProtocolError('truncated_level')
                pos += qty_len
            levels_end = pos
            rem = (pos - start) & 7
            if rem:
                pad = 8 - rem
                if pos + pad > total:
                    raise ProtocolError('truncated_top_padding')
                pos += pad
            offset = pos
            raw_top_bid_px = bytes(mv[tb_s:tb_e]) if bid_n else b''
            raw_top_ask_px = bytes(mv[ta_s:ta_e]) if ask_n else b''
            raw_levels_blob = bytes(mv[levels_start:levels_end]) if (bid_n or ask_n) else b''
            records.append((
                top_kind, idx, slot_epoch, rust_shard_epoch, record_flags, revision,
                recv_mono_ns, recv_wall_ns, exch_ms, bid_n, ask_n,
                raw_top_bid_px, raw_top_ask_px, raw_levels_blob,
            ))
        elif kind == touch_kind:
            if offset + touch_size > total:
                raise ProtocolError('truncated_touch_record')
            (idx, slot_epoch, rust_shard_epoch, _rkind, record_flags, revision,
             recv_mono_ns, recv_wall_ns, exch_ms, _exch_seq) = touch_unpack(mv, offset)
            offset += touch_size
            records.append((
                touch_kind, idx, slot_epoch, rust_shard_epoch, record_flags, revision,
                recv_mono_ns, recv_wall_ns, exch_ms,
            ))
        else:
            raise ProtocolError(f'unknown_record_kind:{kind}')
    return batch_mono_ns, batch_flags, records


def decode_book_batch_fast(payload: bytes | memoryview) -> tuple[int, int, list[tuple]]:
    """阶段 3A WP-3 / 3C WP-6 紧凑解包：保留完整 fail-closed 协议校验，仅切顶档 2 价 + raw_levels_blob，零 dict/未释放视图泄漏。"""
    if isinstance(payload, memoryview):
        return _decode_book_batch_fast_mv(payload)
    with memoryview(payload) as mv:
        return _decode_book_batch_fast_mv(mv)


class MdLink:
    """单条全双工 UDS 异步客户端线程（exec-md-ipc），负责握手、保活、断连 fail-closed 与背压分发。"""

    def __init__(
        self,
        socket_path: str = '/run/crossex-md/md.sock',
        *,
        mode: str = 'shadow',
        client_id: str | None = None,
        dial_fn: Callable[[], socket.socket] | None = None,
        mono_ns_fn: Callable[[], int] = time.monotonic_ns,
        wall_ns_fn: Callable[[], int] = time.time_ns,
        verify_clock_proof: bool | None = None,
        clock_proof_max_rtt_ns: int = DEFAULT_CLOCK_PROOF_MAX_RTT_NS,
        ping_interval_s: float = PING_INTERVAL_S,
        pong_timeout_s: float = PONG_TIMEOUT_S,
        on_connect: Callable[[int, dict], None] | None = None,
        on_disconnect: Callable[[int, str], None] | None = None,
        on_clock_drift: Callable[[float], None] | None = None,
        on_venue_rate_limit: Callable[[dict], None] | None = None,
        on_sentinel_round: Callable[[dict], None] | None = None,
        on_sentinel_tee_result: Callable[[dict], None] | None = None,
        on_book_batch: Callable[[int, int, list[dict]], None] | None = None,
        on_slot_event: Callable[[dict], None] | None = None,
        on_feed_state: Callable[[dict], None] | None = None,
        on_sub_ack: Callable[[dict], None] | None = None,
        on_unsub_ack: Callable[[dict], None] | None = None,
        on_sub_fail: Callable[[dict], None] | None = None,
        on_tick: Callable[[], None] | None = None,
    ):
        self._socket_path = socket_path
        self._mode = mode
        self._client_id = client_id or f'crossex-exec-{os.getpid()}'
        self._dial_fn = dial_fn
        self._mono_ns = mono_ns_fn
        self._wall_ns = wall_ns_fn
        self._verify_clock_proof = (os.name == 'posix') if verify_clock_proof is None else bool(verify_clock_proof)
        self._clock_proof_max_rtt_ns = int(clock_proof_max_rtt_ns)
        self._ping_interval_ns = int(max(0.01, float(ping_interval_s)) * 1_000_000_000)
        self._pong_timeout_ns = int(max(0.05, float(pong_timeout_s)) * 1_000_000_000)

        self._lock = threading.Lock()
        self._on_connect_cbs: list[Callable[[int, dict], None]] = []
        self._on_disconnect_cbs: list[Callable[[int, str], None]] = []
        self._on_clock_drift_cbs: list[Callable[[float], None]] = []
        if on_connect is not None:
            self._on_connect_cbs.append(on_connect)
        if on_disconnect is not None:
            self._on_disconnect_cbs.append(on_disconnect)
        if on_clock_drift is not None:
            self._on_clock_drift_cbs.append(on_clock_drift)

        self._on_venue_rate_limit = on_venue_rate_limit
        self._on_sentinel_round = on_sentinel_round
        self._on_sentinel_tee_result = on_sentinel_tee_result
        self._on_book_batch = on_book_batch
        self._on_slot_event = on_slot_event
        self._on_feed_state = on_feed_state
        self._on_sub_ack = on_sub_ack
        self._on_unsub_ack = on_unsub_ack
        self._on_sub_fail = on_sub_fail
        self._on_tick_cbs: list[Callable[[], None]] = []
        if on_tick is not None:
            self._on_tick_cbs.append(on_tick)
        self._handlers_ver = 0

        self._p0_out: deque[bytes] = deque()
        self._p1_out: deque[bytes] = deque()
        self._force_disconnect_reason: str | None = None
        self._req_id = 0
        self._slot_idx_seq = 0
        self._session_gen = 0
        self._connected = False
        self._last_welcome: dict | None = None
        self._metrics = Counter()
        self._rtt_us_last = 0.0

        self._stop = threading.Event()
        self._release_on_stop = True
        self._thread: threading.Thread | None = None
        self._wake_r: socket.socket | None = None
        self._wake_w: socket.socket | None = None

    def register_lifecycle(
        self,
        *,
        on_connect: Callable[[int, dict], None] | None = None,
        on_disconnect: Callable[[int, str], None] | None = None,
        on_clock_drift: Callable[[float], None] | None = None,
        on_tick: Callable[[], None] | None = None,
    ) -> None:
        with self._lock:
            if on_connect is not None and on_connect not in self._on_connect_cbs:
                self._on_connect_cbs.append(on_connect)
            if on_disconnect is not None and on_disconnect not in self._on_disconnect_cbs:
                self._on_disconnect_cbs.append(on_disconnect)
            if on_clock_drift is not None and on_clock_drift not in self._on_clock_drift_cbs:
                self._on_clock_drift_cbs.append(on_clock_drift)
            if on_tick is not None and on_tick not in self._on_tick_cbs:
                self._on_tick_cbs.append(on_tick)
            self._handlers_ver += 1

    def unregister_lifecycle(
        self,
        *,
        on_connect: Callable[[int, dict], None] | None = None,
        on_disconnect: Callable[[int, str], None] | None = None,
        on_clock_drift: Callable[[float], None] | None = None,
        on_tick: Callable[[], None] | None = None,
    ) -> None:
        with self._lock:
            if on_connect is not None and on_connect in self._on_connect_cbs:
                self._on_connect_cbs.remove(on_connect)
            if on_disconnect is not None and on_disconnect in self._on_disconnect_cbs:
                self._on_disconnect_cbs.remove(on_disconnect)
            if on_clock_drift is not None and on_clock_drift in self._on_clock_drift_cbs:
                self._on_clock_drift_cbs.remove(on_clock_drift)
            if on_tick is not None and on_tick in self._on_tick_cbs:
                self._on_tick_cbs.remove(on_tick)
            self._handlers_ver += 1

    def set_handlers(
        self,
        *,
        on_venue_rate_limit=None,
        on_sentinel_round=None,
        on_sentinel_tee_result=None,
        on_book_batch=None,
        on_slot_event=None,
        on_feed_state=None,
        on_sub_ack=None,
        on_unsub_ack=None,
        on_sub_fail=None,
    ) -> None:
        with self._lock:
            if on_venue_rate_limit is not None:
                self._on_venue_rate_limit = on_venue_rate_limit
            if on_sentinel_round is not None:
                self._on_sentinel_round = on_sentinel_round
            if on_sentinel_tee_result is not None:
                self._on_sentinel_tee_result = on_sentinel_tee_result
            if on_book_batch is not None:
                self._on_book_batch = on_book_batch
            if on_slot_event is not None:
                self._on_slot_event = on_slot_event
            if on_feed_state is not None:
                self._on_feed_state = on_feed_state
            if on_sub_ack is not None:
                self._on_sub_ack = on_sub_ack
            if on_unsub_ack is not None:
                self._on_unsub_ack = on_unsub_ack
            if on_sub_fail is not None:
                self._on_sub_fail = on_sub_fail
            self._handlers_ver += 1

    def clear_ws_handlers(self) -> None:
        with self._lock:
            self._on_book_batch = None
            self._on_slot_event = None
            self._on_feed_state = None
            self._on_sub_ack = None
            self._on_unsub_ack = None
            self._on_sub_fail = None
            self._handlers_ver += 1

    def next_slot_idx(self) -> int:
        with self._lock:
            self._slot_idx_seq += 1
            return self._slot_idx_seq

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._connected

    @property
    def session_gen(self) -> int:
        with self._lock:
            return self._session_gen

    def next_req_id(self) -> int:
        with self._lock:
            self._req_id += 1
            return self._req_id

    def send_json(self, msg_type: int, body: dict, *, urgent: bool = True, req_id: int | None = None) -> bool:
        rid = self.next_req_id() if req_id is None else req_id
        flags = L.FLAG_URGENT if urgent else 0
        raw = encode_json_frame(msg_type, body, flags=flags, seq_or_req_id=rid)
        return self.enqueue_raw(raw, urgent=urgent)

    def send_tee(
        self,
        *,
        recv_wall_ns: int,
        recv_mono_ns: int,
        round_id: int,
        venue_id: int,
        tee_flags: int,
        raw_bytes: bytes = b'',
    ) -> bool:
        payload = encode_tee_payload(
            recv_wall_ns=recv_wall_ns,
            recv_mono_ns=recv_mono_ns,
            round_id=round_id,
            venue_id=venue_id,
            tee_flags=tee_flags,
            raw_bytes=raw_bytes,
        )
        raw = encode_frame(
            L.MSG_SHADOW_TICKER_TEE,
            payload,
            flags=L.FLAG_SHADOW,
            seq_or_req_id=round_id,
        )
        return self.enqueue_raw(raw, urgent=False)

    def send_venue_rate_limit(self, venue: str, retry_after_s: float, http_status: int = 429) -> bool:
        now_ns = self._mono_ns()
        clamped = min(60.0, max(0.0, float(retry_after_s))) if math.isfinite(retry_after_s) else 5.0
        until_ns = now_ns + int(clamped * 1_000_000_000)
        body = dict(
            venue=venue,
            retry_after_s=clamped,
            until_mono_ns=until_ns,
            http_status=int(http_status),
            origin='python',
        )
        return self.send_json(L.MSG_VENUE_RATE_LIMIT, body, urgent=True)

    def enqueue_raw(self, frame_bytes: bytes, *, urgent: bool = True) -> bool:
        return self.enqueue_batch([frame_bytes], urgent=urgent)

    def enqueue_batch(self, frames: list[bytes], *, urgent: bool = True) -> bool:
        """原子入队整批帧：P0 溢出（>P0_OUTBOX_CAP）立即主动断开当前会话触发 fail-closed 重连重放；
        P1/Tee 溢出时按整轮原子丢弃，绝不撕裂单轮多所数据。"""
        if not frames:
            return True
        trigger_wake = False
        with self._lock:
            if not self._connected or self._stop.is_set() or self._force_disconnect_reason is not None:
                self._metrics['tx_dropped_disconnected'] += len(frames)
                return False
            if urgent:
                if len(self._p0_out) + len(frames) > P0_OUTBOX_CAP:
                    self._metrics['p0_out_overflow'] += 1
                    self._p0_out.clear()
                    self._force_disconnect_reason = 'p0_out_overflow'
                    trigger_wake = True
                    ok = False
                else:
                    self._p0_out.extend(frames)
                    trigger_wake = True
                    ok = True
            else:
                if len(self._p1_out) + len(frames) > P1_OUTBOX_CAP:
                    self._metrics['tee_dropped'] += len(frames)
                    ok = False
                else:
                    self._p1_out.extend(frames)
                    trigger_wake = True
                    ok = True
        if trigger_wake:
            self._wake()
        return ok

    def start(self) -> 'MdLink':
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self
            self._stop.clear()
            self._release_on_stop = True
            self._wake_r, self._wake_w = socket.socketpair()
            self._wake_r.setblocking(False)
            self._wake_w.setblocking(False)
            self._thread = threading.Thread(target=self._run, name='exec-md-ipc', daemon=True)
            self._thread.start()
        return self

    def stop(self, *, release: bool = True, timeout: float = 1.0) -> bool:
        with self._lock:
            self._release_on_stop = bool(release)
            thread = self._thread
        self._stop.set()
        self._wake()
        if thread is None:
            self._close_wake()
            return True
        if thread is threading.current_thread():
            return False
        thread.join(max(0.0, float(timeout)))
        stopped = not thread.is_alive()
        if stopped:
            with self._lock:
                self._thread = None
            self._close_wake()
        return stopped

    def snapshot_metrics(self) -> dict:
        with self._lock:
            return dict(
                self._metrics,
                connected=self._connected,
                session_gen=self._session_gen,
                rtt_us_last=round(self._rtt_us_last, 2),
                p0_out_len=len(self._p0_out),
                p1_out_len=len(self._p1_out),
                layout_fingerprint=L.LAYOUT_FINGERPRINT,
            )

    def _wake(self) -> None:
        w = self._wake_w
        if w is not None:
            try:
                w.send(b'w')
            except OSError:
                pass

    def _close_wake(self) -> None:
        for attr in ('_wake_r', '_wake_w'):
            s = getattr(self, attr, None)
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
                setattr(self, attr, None)

    def _dial(self) -> socket.socket:
        if self._dial_fn is not None:
            return self._dial_fn()
        if not hasattr(socket, 'AF_UNIX'):
            raise OSError('af_unix_unsupported_on_platform')
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(HANDSHAKE_TIMEOUT_S)
        try:
            sock.connect(self._socket_path)
            return sock
        except Exception:
            sock.close()
            raise

    @staticmethod
    def _recv_exact_blocking(sock: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise EOFError('handshake_eof')
            buf.extend(chunk)
        return bytes(buf)

    def _handshake(self, sock: socket.socket, session_gen: int) -> tuple[dict, int, int]:
        sock.settimeout(HANDSHAKE_TIMEOUT_S)
        t0_mono = self._mono_ns()
        t0_wall = self._wall_ns()
        hello = dict(
            client_id=self._client_id,
            session_gen=session_gen,
            layout_fingerprint=L.LAYOUT_FINGERPRINT,
            t0_mono_ns=t0_mono,
            t0_wall_ns=t0_wall,
            mode=self._mode,
        )
        sock.sendall(encode_json_frame(L.MSG_HELLO, hello, flags=L.FLAG_URGENT, seq_or_req_id=self.next_req_id()))
        raw_hdr = self._recv_exact_blocking(sock, L.FRAME_HEADER_SIZE)
        plen, mtype, _flags, _seq = decode_frame_header(raw_hdr)
        if mtype != L.MSG_WELCOME:
            raise ProtocolError(f'expected_welcome_got:0x{mtype:02x}')
        raw_body = self._recv_exact_blocking(sock, plen) if plen else b''
        t2_mono = self._mono_ns()
        t2_wall = self._wall_ns()
        welcome = json.loads(raw_body.decode('utf-8'))
        if welcome.get('layout_fingerprint') != L.LAYOUT_FINGERPRINT:
            raise ProtocolError('layout_fingerprint_mismatch')
        if welcome.get('top_levels_n') != L.TOP_LEVELS_N:
            raise ProtocolError('top_levels_n_mismatch')
        t1_mono = welcome.get('t1_mono_ns')
        if type(t1_mono) is not int or t1_mono < 0:
            raise ProtocolError('invalid_welcome_mono')
        if self._verify_clock_proof:
            rtt = t2_mono - t0_mono
            if not (t0_mono <= t1_mono <= t2_mono and 0 <= rtt < self._clock_proof_max_rtt_ns):
                with self._lock:
                    self._metrics['clock_violations'] += 1
                raise ProtocolError(f'clock_proof_failed:rtt_ns={rtt}')
        with self._lock:
            self._rtt_us_last = max(0, t2_mono - t0_mono) / 1000.0
        return welcome, t2_mono, t2_wall

    def _emit_lifecycle(self, callbacks, *args) -> None:
        for cb in callbacks:
            try:
                cb(*args)
            except Exception:
                with self._lock:
                    self._metrics['callback_errors'] += 1

    def _run(self) -> None:
        backoff_idx = 0
        while not self._stop.is_set():
            sock = None
            reason = 'disconnected'
            with self._lock:
                self._session_gen += 1
                sgen = self._session_gen
            try:
                sock = self._dial()
                welcome, base_mono_ns, base_wall_ns = self._handshake(sock, sgen)
                sock.setblocking(False)
                backoff_idx = 0
                with self._lock:
                    self._connected = True
                    self._force_disconnect_reason = None
                    self._last_welcome = welcome
                    self._p0_out.clear()
                    self._p1_out.clear()
                    self._metrics['connects'] += 1
                    connect_cbs = tuple(self._on_connect_cbs)
                self._emit_lifecycle(connect_cbs, sgen, welcome)
                reason = self._session_loop(sock, base_mono_ns, base_wall_ns)
            except Exception as exc:
                reason = str(exc) or type(exc).__name__
                with self._lock:
                    self._metrics['connect_errors'] += 1
            finally:
                was_connected = False
                with self._lock:
                    was_connected = self._connected
                    self._connected = False
                    self._force_disconnect_reason = None
                    self._p0_out.clear()
                    self._p1_out.clear()
                    if was_connected:
                        self._session_gen += 1
                        self._metrics['disconnects'] += 1
                    end_gen = self._session_gen
                    disconnect_cbs = tuple(self._on_disconnect_cbs)
                if sock is not None:
                    if self._stop.is_set() and was_connected and reason != 'stopped_goodbye_sent':
                        self._send_goodbye_best_effort(sock)
                    try:
                        sock.close()
                    except OSError:
                        pass
                if was_connected:
                    self._emit_lifecycle(disconnect_cbs, end_gen, reason)

            if self._stop.is_set():
                break
            delay = RECONNECT_BACKOFF_S[min(backoff_idx, len(RECONNECT_BACKOFF_S) - 1)]
            backoff_idx = min(backoff_idx + 1, len(RECONNECT_BACKOFF_S) - 1)
            self._stop.wait(delay)

    def _send_goodbye_best_effort(self, sock: socket.socket, pending_tx: bytearray | None = None) -> None:
        try:
            sock.setblocking(True)
            sock.settimeout(0.2)
            frame = encode_json_frame(
                L.MSG_GOODBYE,
                dict(release=bool(self._release_on_stop), reason='shutdown'),
                flags=L.FLAG_URGENT,
                seq_or_req_id=self.next_req_id(),
            )
            if pending_tx:
                pending_tx.extend(frame)
                sock.sendall(pending_tx)
                pending_tx.clear()
            else:
                sock.sendall(frame)
        except OSError:
            pass

    def _session_loop(self, sock: socket.socket, base_mono_ns: int, base_wall_ns: int) -> str:
        sel = selectors.DefaultSelector()
        wake_r = self._wake_r
        if wake_r is not None:
            sel.register(wake_r, selectors.EVENT_READ, 'wake')
        sel.register(sock, selectors.EVENT_READ, 'sock')
        sock_events = selectors.EVENT_READ

        rx_buf = bytearray()
        rx_pos = 0
        tx_buf = bytearray()
        expected_data_seq = 1
        last_ping_mono_ns = base_mono_ns
        ping_inflight_t0_ns: int | None = None
        last_clock_mono_ns = base_mono_ns
        last_clock_wall_ns = base_wall_ns
        cached_hver = -1
        cached_tick_cbs = ()
        cached_handlers = (None,) * 9

        def _refresh_handlers():
            nonlocal cached_hver, cached_tick_cbs, cached_handlers
            with self._lock:
                cached_hver = self._handlers_ver
                cached_tick_cbs = tuple(self._on_tick_cbs)
                cached_handlers = (
                    self._on_venue_rate_limit,
                    self._on_sentinel_round,
                    self._on_sentinel_tee_result,
                    self._on_book_batch,
                    self._on_slot_event,
                    self._on_feed_state,
                    self._on_sub_ack,
                    self._on_unsub_ack,
                    self._on_sub_fail,
                )

        try:
            while not self._stop.is_set():
                s3c_fast = stage3c_perf_fast_path_enabled()
                with self._lock:
                    forced = self._force_disconnect_reason
                if forced is not None:
                    return forced
                now_ns = self._mono_ns()
                if ping_inflight_t0_ns is not None:
                    if now_ns - ping_inflight_t0_ns > self._pong_timeout_ns:
                        with self._lock:
                            self._metrics['pong_timeouts'] += 1
                        return 'pong_timeout'
                elif now_ns - last_ping_mono_ns >= self._ping_interval_ns:
                    ping_t0 = now_ns
                    ping_frame = encode_json_frame(
                        L.MSG_PING,
                        dict(t0_mono_ns=ping_t0, t0_wall_ns=self._wall_ns()),
                        flags=L.FLAG_URGENT,
                        seq_or_req_id=self.next_req_id(),
                    )
                    tx_buf.extend(ping_frame)
                    ping_inflight_t0_ns = ping_t0
                    last_ping_mono_ns = ping_t0

                # 拉取队列待发帧：P0 永远插队在 P1 之前
                if len(tx_buf) < 262_144:
                    with self._lock:
                        while self._p0_out and len(tx_buf) < 524_288:
                            tx_buf.extend(self._p0_out.popleft())
                        while self._p1_out and len(tx_buf) < 262_144:
                            tx_buf.extend(self._p1_out.popleft())

                want = selectors.EVENT_READ | (selectors.EVENT_WRITE if tx_buf else 0)
                if want != sock_events:
                    sel.modify(sock, want, 'sock')
                    sock_events = want

                ready = sel.select(0.05)
                if s3c_fast:
                    if self._handlers_ver != cached_hver:
                        _refresh_handlers()
                    tick_cbs = cached_tick_cbs
                else:
                    with self._lock:
                        tick_cbs = tuple(self._on_tick_cbs)
                if tick_cbs:
                    self._emit_lifecycle(tick_cbs)
                for key, mask in ready:
                    if key.data == 'wake':
                        try:
                            wake_r.recv(4096)
                        except OSError:
                            pass
                        continue
                    if mask & selectors.EVENT_WRITE and tx_buf:
                        try:
                            sent = sock.send(tx_buf)
                            if sent == 0:
                                return 'send_eof'
                            del tx_buf[:sent]
                            with self._lock:
                                self._metrics['tx_bytes'] += sent
                        except BlockingIOError:
                            pass
                        except OSError as exc:
                            return f'send_error:{exc}'
                    if mask & selectors.EVENT_READ:
                        try:
                            chunk = sock.recv(65536)
                        except BlockingIOError:
                            chunk = None
                        except OSError as exc:
                            return f'recv_error:{exc}'
                        if chunk == b'':
                            return 'peer_eof'
                        if chunk:
                            rx_buf.extend(chunk)
                            with self._lock:
                                self._metrics['rx_bytes'] += len(chunk)

                # 解析全部完整帧
                if s3c_fast:
                    frames_parsed = 0
                    hdr_size = L.FRAME_HEADER_SIZE
                    msg_book_batch = L.MSG_BOOK_BATCH
                    msg_pong = L.MSG_PONG
                    try:
                        while len(rx_buf) - rx_pos >= hdr_size:
                            plen, mtype, _flags, seq_or_req = decode_frame_header(rx_buf, rx_pos)
                            frame_end = rx_pos + hdr_size + plen
                            if len(rx_buf) < frame_end:
                                break
                            payload_start = rx_pos + hdr_size
                            rx_pos = frame_end
                            frames_parsed += 1

                            if is_data_msg(mtype):
                                if seq_or_req != expected_data_seq:
                                    with self._lock:
                                        self._metrics['seq_errors'] += 1
                                    return f'data_seq_gap:expected={expected_data_seq},got={seq_or_req}'
                                expected_data_seq += 1

                            if mtype == msg_pong:
                                payload = bytes(rx_buf[payload_start:frame_end])
                                t2_mono = self._mono_ns()
                                t2_wall = self._wall_ns()
                                pong = json.loads(payload.decode('utf-8'))
                                t0_m = pong.get('t0_mono_ns')
                                t1_m = pong.get('t1_mono_ns')
                                if (type(t0_m) is not int or type(t1_m) is not int
                                        or (self._verify_clock_proof and not (t0_m <= t1_m <= t2_mono))):
                                    with self._lock:
                                        self._metrics['clock_violations'] += 1
                                    return 'pong_clock_violation'
                                if ping_inflight_t0_ns == t0_m:
                                    ping_inflight_t0_ns = None
                                rtt_ns = max(0, t2_mono - t0_m)
                                d_mono = t2_mono - last_clock_mono_ns
                                d_wall = t2_wall - last_clock_wall_ns
                                last_clock_mono_ns, last_clock_wall_ns = t2_mono, t2_wall
                                drift_ns = abs(d_wall - d_mono)
                                with self._lock:
                                    self._metrics['pongs'] += 1
                                    self._rtt_us_last = rtt_ns / 1000.0
                                    drift_cbs = tuple(self._on_clock_drift_cbs) if drift_ns > WALL_MONO_DRIFT_WARN_NS else ()
                                    if drift_ns > WALL_MONO_DRIFT_WARN_NS:
                                        self._metrics['wall_mono_drift_alerts'] += 1
                                if drift_cbs:
                                    self._emit_lifecycle(drift_cbs, drift_ns / 1_000_000.0)
                            else:
                                if self._handlers_ver != cached_hver:
                                    _refresh_handlers()
                                cb_bb = cached_handlers[3]
                                if (mtype == msg_book_batch
                                        and stage3_perf_fast_path_enabled()
                                        and cb_bb is not None
                                        and getattr(cb_bb, '_accepts_fast_records', False)):
                                    # P0-3：仅在显式 with 上下文内切片并解码，释放全部 memoryview 后再调回调。
                                    with memoryview(rx_buf) as root_mv:
                                        with root_mv[payload_start:frame_end] as sub_mv:
                                            batch_mono_ns, batch_flags, records = decode_book_batch_fast(sub_mv)
                                    cb_bb(batch_mono_ns, batch_flags, records)
                                else:
                                    payload = bytes(rx_buf[payload_start:frame_end])
                                    self._dispatch_frame_with_handlers(mtype, payload, cached_handlers)
                    finally:
                        if frames_parsed:
                            with self._lock:
                                self._metrics['rx_frames'] += frames_parsed
                        if rx_pos:
                            if rx_pos >= len(rx_buf):
                                rx_buf.clear()
                                rx_pos = 0
                            elif rx_pos >= 65536 or rx_pos * 2 >= len(rx_buf):
                                del rx_buf[:rx_pos]
                                rx_pos = 0
                else:
                    if rx_pos:
                        del rx_buf[:rx_pos]
                        rx_pos = 0
                    while len(rx_buf) >= L.FRAME_HEADER_SIZE:
                        plen, mtype, _flags, seq_or_req = decode_frame_header(rx_buf)
                        total_len = L.FRAME_HEADER_SIZE + plen
                        if len(rx_buf) < total_len:
                            break
                        payload = bytes(rx_buf[L.FRAME_HEADER_SIZE:total_len])
                        del rx_buf[:total_len]
                        with self._lock:
                            self._metrics['rx_frames'] += 1

                        if is_data_msg(mtype):
                            if seq_or_req != expected_data_seq:
                                with self._lock:
                                    self._metrics['seq_errors'] += 1
                                return f'data_seq_gap:expected={expected_data_seq},got={seq_or_req}'
                            expected_data_seq += 1

                        if mtype == L.MSG_PONG:
                            t2_mono = self._mono_ns()
                            t2_wall = self._wall_ns()
                            pong = json.loads(payload.decode('utf-8'))
                            t0_m = pong.get('t0_mono_ns')
                            t1_m = pong.get('t1_mono_ns')
                            if (type(t0_m) is not int or type(t1_m) is not int
                                    or (self._verify_clock_proof and not (t0_m <= t1_m <= t2_mono))):
                                with self._lock:
                                    self._metrics['clock_violations'] += 1
                                return 'pong_clock_violation'
                            if ping_inflight_t0_ns == t0_m:
                                ping_inflight_t0_ns = None
                            rtt_ns = max(0, t2_mono - t0_m)
                            d_mono = t2_mono - last_clock_mono_ns
                            d_wall = t2_wall - last_clock_wall_ns
                            last_clock_mono_ns, last_clock_wall_ns = t2_mono, t2_wall
                            drift_ns = abs(d_wall - d_mono)
                            with self._lock:
                                self._metrics['pongs'] += 1
                                self._rtt_us_last = rtt_ns / 1000.0
                                drift_cbs = tuple(self._on_clock_drift_cbs) if drift_ns > WALL_MONO_DRIFT_WARN_NS else ()
                                if drift_ns > WALL_MONO_DRIFT_WARN_NS:
                                    self._metrics['wall_mono_drift_alerts'] += 1
                            if drift_cbs:
                                self._emit_lifecycle(drift_cbs, drift_ns / 1_000_000.0)
                        else:
                            self._dispatch_frame(mtype, payload)
            # 正常 stop 退出：将 GOODBYE 追加到残留 tx_buf 末尾一并刷出，严防半帧拼接破坏 UDS 帧边界。
            if self._stop.is_set():
                self._send_goodbye_best_effort(sock, tx_buf)
                return 'stopped_goodbye_sent'
        finally:
            sel.close()
        return 'stopped'

    def _dispatch_frame(self, mtype: int, payload: bytes) -> None:
        with self._lock:
            handlers = (
                self._on_venue_rate_limit,
                self._on_sentinel_round,
                self._on_sentinel_tee_result,
                self._on_book_batch,
                self._on_slot_event,
                self._on_feed_state,
                self._on_sub_ack,
                self._on_unsub_ack,
                self._on_sub_fail,
            )
        self._dispatch_frame_with_handlers(mtype, payload, handlers)

    @staticmethod
    def _dispatch_frame_with_handlers(mtype: int, payload: bytes, handlers: tuple) -> None:
        cb_rl, cb_sr, cb_tee, cb_bb, cb_se, cb_fs, cb_sa, cb_ua, cb_sf = handlers

        if mtype == L.MSG_VENUE_RATE_LIMIT:
            msg = json.loads(payload.decode('utf-8'))
            if cb_rl is not None:
                cb_rl(msg)
        elif mtype == L.MSG_SENTINEL_ROUND:
            msg = json.loads(payload.decode('utf-8'))
            if cb_sr is not None:
                cb_sr(msg)
        elif mtype == L.MSG_SENTINEL_TEE_RESULT:
            msg = json.loads(payload.decode('utf-8'))
            if cb_tee is not None:
                cb_tee(msg)
        elif mtype == L.MSG_BOOK_BATCH:
            use_fast = (
                stage3_perf_fast_path_enabled()
                and cb_bb is not None
                and getattr(cb_bb, '_accepts_fast_records', False)
            )
            if use_fast:
                batch_mono_ns, batch_flags, records = decode_book_batch_fast(payload)
            else:
                batch_mono_ns, batch_flags, records = decode_book_batch(payload)
            if cb_bb is not None:
                cb_bb(batch_mono_ns, batch_flags, records)
        elif mtype == L.MSG_SLOT_EVENT:
            ev = decode_slot_event(payload)
            if cb_se is not None:
                cb_se(ev)
        elif mtype == L.MSG_FEED_STATE:
            fs = decode_feed_state(payload)
            if cb_fs is not None:
                cb_fs(fs)
        elif mtype == L.MSG_SUB_ACK:
            msg = json.loads(payload.decode('utf-8'))
            if cb_sa is not None:
                cb_sa(msg)
        elif mtype == L.MSG_UNSUB_ACK:
            msg = json.loads(payload.decode('utf-8'))
            if cb_ua is not None:
                cb_ua(msg)
        elif mtype == L.MSG_SUB_FAIL:
            msg = json.loads(payload.decode('utf-8'))
            if cb_sf is not None:
                cb_sf(msg)
