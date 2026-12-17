"""Disposable, byte-budgeted exact windows. SQLite remains the source of truth."""
from array import array
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation, getcontext
import math
import os
from statistics import median
import sys
import threading
import zlib

from ._parse import stage3_perf_fast_path_enabled, stage3c_perf_fast_path_enabled


CACHE_BYTES = 96*1024*1024
CACHE_ENTRIES = 16384
MAX_WINDOW_BYTES = 128*1024
_UINT32_REBASE = 0xFFFF_0000
_COLD_COMPRESS_MIN_COUNT = 32
_COLD_COMPRESS_MAX_COUNT = 65535


def _cache_compress_enabled() -> bool:
    return os.environ.get('CROSSEX_OPTW_BASELINE_CACHE_COMPRESS', '0') == '1'


def _pack_cold_window(vbytes, stamps_bytes, order, base_seq, count):
    """纯 C 速标准库 100% 无损压缩：8-lane 字节重排时间戳 + 归一化 uint16 序 + zlib(level=1)。"""
    if (count < _COLD_COMPRESS_MIN_COUNT or count > _COLD_COMPRESS_MAX_COUNT
            or len(stamps_bytes) != count * 8 or len(order) != count):
        return None
    try:
        norm = array('H', (s - base_seq for s in order)) if base_seq else array('H', order)
    except (OverflowError, ValueError, TypeError):
        return None
    sb_shuf = b''.join(stamps_bytes[k::8] for k in range(8))
    ord16 = norm.tobytes()
    blob = len(vbytes).to_bytes(4, 'little') + len(stamps_bytes).to_bytes(4, 'little') + vbytes + sb_shuf + ord16
    return zlib.compress(blob, 1)


def _unpack_cold_window(compressed, count):
    """在锁外 100% 逐字节无损还原 vbytes、stamps_bytes、offsets_bytes 与 uint32 order_bytes。"""
    raw = zlib.decompress(compressed)
    lv = int.from_bytes(raw[:4], 'little')
    ls = int.from_bytes(raw[4:8], 'little')
    vbytes = raw[8:8 + lv]
    shuf = raw[8 + lv:8 + lv + ls]
    ord16_b = raw[8 + lv + ls:]
    n_s = ls // 8
    sb_out = bytearray(ls)
    for k in range(8):
        sb_out[k::8] = shuf[k * n_s:(k + 1) * n_s]
    ord16 = array('H')
    ord16.frombytes(ord16_b)
    order_bytes = array('I', ord16).tobytes()
    parts = vbytes.split(b'\n') if count else []
    offsets_bytes = _build_offsets(parts).tobytes()
    return vbytes, bytes(sb_out), offsets_bytes, order_bytes


def _default_cache_bytes():
    raw = os.environ.get('CROSSEX_BASELINE_CACHE_MB')
    if raw is not None:
        try:
            mb = int(raw.strip())
            if 16 <= mb <= 240:
                return mb * 1024 * 1024
        except (TypeError, ValueError):
            pass
    return CACHE_BYTES


def _cache_key_base(key):
    parts = key.split('|', 2)
    if len(parts) == 3 and parts[0] == 'v2':
        return parts[1]
    return parts[0]


def arithmetic_context():
    context = getcontext()
    return (context.prec, context.rounding, context.Emin, context.Emax, context.capitals,
            context.clamp, tuple(k for k, v in context.traps.items() if v))


def _parse_decimal(text):
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError, TypeError):
        return None
    return value if value.is_finite() else None


class LazySortedValues:
    """Lazy O(log N) exact Decimal view over a compact byte window + stable sorted index."""
    __slots__ = ('vbytes', 'offsets', 'order', 'base_seq', 'base_off', 'cache', '_all')

    def __init__(self, vbytes, offsets, order, base_seq, base_off, cache=None):
        self.vbytes = vbytes
        self.offsets = offsets
        self.order = order
        self.base_seq = base_seq
        self.base_off = base_off
        self.cache = {} if cache is None else cache
        self._all = None

    def __len__(self):
        return len(self.order)

    def seq_at(self, i):
        return self.order[i]

    def __getitem__(self, i):
        s = self.order[i]
        d = self.cache.get(s)
        if d is None:
            idx = s - self.base_seq
            start = self.offsets[idx] - self.base_off
            end = self.offsets[idx + 1] - self.base_off - 1
            d = Decimal(self.vbytes[start:end].decode('ascii'))
            self.cache[s] = d
        return d

    def all_values(self):
        if self._all is None:
            self._all = [Decimal(v) for v in self.vbytes.decode('ascii').split('\n')] if self.order else []
        return self._all


def _build_offsets(parts):
    offsets = array('I', (0,))
    pos = 0
    for part in parts:
        pos += len(part) + 1
        offsets.append(pos)
    return offsets


def build_indexed_window(stamps, val_strs, values_dec=None):
    """Build exact compact byte buffers + stable Decimal sort index, or None if noncanonical."""
    count = len(val_strs)
    if len(stamps) != count:
        return None
    if not count:
        return array('d'), b'', array('I', (0,)), array('I'), 0, 0, {}
    if any(not isinstance(v, str) or not v.isascii() or '\n' in v for v in val_strs):
        return None
    if 2 + 9 * count + sum(len(v) for v in val_strs) > MAX_WINDOW_BYTES:
        return None
    stamps_arr = stamps if isinstance(stamps, array) and stamps.typecode == 'd' else array('d', stamps)
    if (not math.isfinite(stamps_arr[0])
            or any(not (a < b) or not math.isfinite(b) for a, b in zip(stamps_arr, stamps_arr[1:]))):
        return None
    if values_dec is None:
        values_dec = []
        for s in val_strs:
            d = _parse_decimal(s)
            if d is None:
                return None
            values_dec.append(d)
    parts = [s.encode('ascii') for s in val_strs]
    vbytes = b'\n'.join(parts)
    offsets = _build_offsets(parts)
    order = array('I', sorted(range(count), key=values_dec.__getitem__))
    return stamps_arr, vbytes, offsets, order, 0, 0, {}


def advance_window(entry, since, now, added):
    """Incrementally advance a cached Window in O(log N) exact Decimal order, or None on fallback."""
    stamps = entry.stamps_array()
    cnt = entry.count
    lo = bisect_left(stamps, since)
    hi = bisect_right(stamps, now)
    kept = hi - lo
    if added:
        prev_at = stamps[hi - 1] if kept else None
        added_parts = []
        added_decs = []
        for at_val, bps_val in added:
            if isinstance(at_val, bool) or not isinstance(at_val, (int, float)):
                return None
            at_f = float(at_val)
            if not math.isfinite(at_f) or (prev_at is not None and not (prev_at < at_f)):
                return None
            if not isinstance(bps_val, str) or not bps_val.isascii() or '\n' in bps_val:
                return None
            d = _parse_decimal(bps_val)
            if d is None:
                return None
            prev_at = at_f
            added_parts.append(bps_val.encode('ascii'))
            added_decs.append(d)
    else:
        added_parts = []
        added_decs = []
    new_count = kept + len(added)
    if not new_count:
        return array('d'), b'', array('I', (0,)), array('I'), 0, 0, {}
    off = entry.offsets_array()
    base_off = entry.base_off
    base_seq = entry.base_seq
    vb = entry.payload
    k_start = (off[lo] - base_off) if kept else 0
    k_end = (off[hi] - base_off - 1) if kept else 0
    kept_vb_len = (k_end - k_start) if kept else 0
    added_text_len = sum(len(p) for p in added_parts)
    if 2 + 9 * new_count + kept_vb_len + added_text_len > MAX_WINDOW_BYTES:
        return None
    added_offset_span = added_text_len + len(added_parts)
    dropped = lo + (cnt - hi)
    # Rebase cleanly on empty kept slice, bulk jump, or uint32 safety boundary.
    if (kept == 0 or dropped + len(added) > max(16, cnt // 4)
            or base_seq + cnt + len(added) >= _UINT32_REBASE
            or off[-1] + added_offset_span >= _UINT32_REBASE):
        stamps_new = stamps[lo:hi]
        for at_val, _ in added:
            stamps_new.append(at_val)
        kept_strs = vb[k_start:k_end].decode('ascii').split('\n') if kept else []
        all_strs = kept_strs + [b for _, b in added]
        all_decs = [Decimal(s) for s in kept_strs] + added_decs
        return build_indexed_window(stamps_new, all_strs, values_dec=all_decs)
    ord_ = entry.order_array()
    cache = {}
    if dropped:
        def _get_old(s):
            d = cache.get(s)
            if d is None:
                idx = s - base_seq
                d = Decimal(vb[off[idx] - base_off : off[idx + 1] - base_off - 1].decode('ascii'))
                cache[s] = d
            return d
        for idx in (*range(lo), *range(hi, cnt)):
            exp_seq = base_seq + idx
            exp_val = _get_old(exp_seq)
            left, right = 0, len(ord_)
            while left < right:
                mid = (left + right) // 2
                if _get_old(ord_[mid]) < exp_val:
                    left = mid + 1
                else:
                    right = mid
            while left < len(ord_) and ord_[left] != exp_seq:
                left += 1
            del ord_[left]
            cache.pop(exp_seq, None)
        new_base_off = off[lo]
        vb = vb[k_start:k_end]
        stamps = stamps[lo:hi]
        off = off[lo:hi + 1]
        base_off = new_base_off
        base_seq += lo
    if added:
        vb = (vb + b'\n' + b'\n'.join(added_parts)) if vb else b'\n'.join(added_parts)
        for (at_val, _), part, nv in zip(added, added_parts, added_decs):
            new_seq = base_seq + len(stamps)
            cache[new_seq] = nv
            stamps.append(at_val)
            off.append(off[-1] + len(part) + 1)
            # Upper-bound binary search (d <= nv) preserves stable sort order for equal Decimals.
            left, right = 0, len(ord_)
            while left < right:
                mid = (left + right) // 2
                s = ord_[mid]
                d = cache.get(s)
                if d is None:
                    idx = s - base_seq
                    d = Decimal(vb[off[idx] - base_off : off[idx + 1] - base_off - 1].decode('ascii'))
                    cache[s] = d
                if d <= nv:
                    left = mid + 1
                else:
                    right = mid
            ord_.insert(left, new_seq)
    return stamps, vb, off, ord_, base_off, base_seq, cache


@dataclass(frozen=True)
class ShortView:
    lo: int
    hi: int
    values: tuple
    median: Decimal
    charge: int


@dataclass(frozen=True)
class Window:
    since: float
    until: float
    revision: tuple
    payload: bytes
    stats: dict
    context: tuple
    charge: int
    reversed_stats: dict | None = None
    stamps_bytes: bytes = b''
    offsets_bytes: bytes = b''
    order_bytes: bytes = b''
    base_off: int = 0
    base_seq: int = 0
    count: int = 0
    no_future: bool = False
    short_views: tuple = (None, None)  # Forward and reverse share the parent revision/context.
    short_at: float | None = None
    compressed: bytes = b''
    token: object | None = None

    def stamps_array(self):
        stamps = array('d')
        if self.stamps_bytes:
            stamps.frombytes(self.stamps_bytes)
        return stamps

    def offsets_array(self):
        off = array('I')
        if self.offsets_bytes:
            off.frombytes(self.offsets_bytes)
        return off

    def order_array(self):
        ord_ = array('I')
        if self.order_bytes:
            ord_.frombytes(self.order_bytes)
        return ord_

    def columns(self):
        stamps = self.stamps_array()
        values = self.payload.decode('ascii').split('\n') if self.count else []
        return stamps, values

    def rows(self):
        stamps, values = self.columns()
        return list(zip(stamps, values))


@dataclass(frozen=True, slots=True)
class WindowMeta:
    """只读轻量元数据快照，零解压、零大字节复制。"""
    since: float
    until: float
    revision: tuple
    stats: dict
    reversed_stats: dict | None
    context: tuple
    count: int
    no_future: bool
    has_stamps: bool
    compressed: bool
    token: object | None = None


class WindowCache:
    def __init__(self, budget=None):
        self.budget = _default_cache_bytes() if budget is None else budget
        self.bytes = 0
        self.entries = OrderedDict()
        self.lock = threading.Lock()
        self.admit_new = True
        self._hot_keys = set()
        self.hot_evictions = 0
        self._short_view_keys = set()
        self._short_at = {}

    def pin_hot_keys(self, keys):
        pinned = set()
        for key in keys:
            pinned.add(key)
            if len(pinned) == 2048:
                break
        with self.lock:
            self._hot_keys = pinned

    def is_hot(self, key):
        with self.lock:
            return key in self._hot_keys

    def _admission_closed(self, key, evict):
        return (not self.admit_new and not evict and key not in self.entries
                and key not in self._hot_keys)

    def peek_meta(self, key):
        """锁内仅读元数据与浅拷贝 stats/reversed_stats，零 zlib 解压、零大字节复制。"""
        with self.lock:
            value = self.entries.get(key)
            if value is None:
                return None
            return WindowMeta(
                since=value.since,
                until=value.until,
                revision=value.revision,
                stats=dict(value.stats),
                reversed_stats=dict(value.reversed_stats) if value.reversed_stats is not None else None,
                context=value.context,
                count=value.count,
                no_future=value.no_future,
                has_stamps=bool(value.stamps_bytes) or bool(value.compressed and value.count > 0),
                compressed=bool(value.compressed),
                token=value.token,
            )

    def snapshot_entries_for_round(self, keys):
        """阶段 3D.1：单次持锁批量取轮次视图，未压缩键直接返回完整 Window（零双查），压缩冷键保留只读压缩快照（零提前解压）。"""
        result = {}
        with self.lock:
            entries = self.entries
            move = entries.move_to_end
            for key in keys:
                value = entries.get(key)
                if value is None:
                    result[key] = None
                    continue
                move(key)
                stats_copy = dict(value.stats)
                rev_copy = dict(value.reversed_stats) if value.reversed_stats is not None else None
                result[key] = replace(value, stats=stats_copy, reversed_stats=rev_copy)
        return result

    @staticmethod
    def unpack_snapshot(snap):
        """锁外按需解压压缩冷键快照，返回可直接送入 advance_window 的未压缩 Window。"""
        if not snap.compressed:
            return snap
        vbytes, stamps_bytes, offsets_bytes, order_bytes = _unpack_cold_window(snap.compressed, snap.count)
        return replace(
            snap,
            payload=vbytes,
            stamps_bytes=stamps_bytes,
            offsets_bytes=offsets_bytes,
            order_bytes=order_bytes,
            base_off=0,
            base_seq=0,
            compressed=b'',
        )

    def get(self, key):
        with self.lock:
            value = self.entries.get(key)
            if value is None:
                return None
            self.entries.move_to_end(key)
            stats_copy = dict(value.stats)
            rev_copy = dict(value.reversed_stats) if value.reversed_stats is not None else None
            if not value.compressed:
                return replace(value, stats=stats_copy, reversed_stats=rev_copy)
            comp = value.compressed
            count = value.count
            snap = value
            promote = stage3_perf_fast_path_enabled() and key in self._hot_keys
        # 冷键解压放在锁外，零阻塞其他读写线程；返回与未压缩完全一致的 Window 视图并保留 token。
        vbytes, stamps_bytes, offsets_bytes, order_bytes = _unpack_cold_window(comp, count)
        if promote:
            data_bytes = len(vbytes) + len(stamps_bytes) + len(offsets_bytes) + len(order_bytes)
            with self.lock:
                cur = self.entries.get(key)
                if (cur is not None and cur.compressed and key in self._hot_keys
                        and cur.token is not None and cur.token is snap.token
                        and cur.revision == snap.revision):
                    # WP-4A 安全 CAS 晋升：严格保留 cur.token / since / until / no_future / reversed_stats。
                    rev_extra = (sum(4 * len(v) for v in cur.reversed_stats.values())
                                 if cur.reversed_stats is not None else 0)
                    key_stats_overhead = (4 * len(key)
                                          + sum(4 * len(v) for v in cur.stats.values() if isinstance(v, str)))
                    new_charge = data_bytes + 4096 + key_stats_overhead + rev_extra
                    delta = new_charge - cur.charge
                    if new_charge <= self.budget:
                        if self.bytes + delta > self.budget:
                            cold_avail = sum(
                                ev.charge for ek, ev in self.entries.items()
                                if ek != key and ek not in self._hot_keys
                            )
                            if self.bytes + delta - cold_avail <= self.budget:
                                while self.bytes + delta > self.budget:
                                    victim = next(
                                        (k for k in self.entries if k != key and k not in self._hot_keys),
                                        None,
                                    )
                                    if victim is None:
                                        break
                                    self.bytes -= self.entries.pop(victim).charge
                                    self._short_view_keys.discard(victim)
                                    self._short_at.pop(victim, None)
                        if self.bytes + delta <= self.budget:
                            promoted = replace(
                                cur,
                                payload=vbytes,
                                stamps_bytes=stamps_bytes,
                                offsets_bytes=offsets_bytes,
                                order_bytes=order_bytes,
                                base_off=0,
                                base_seq=0,
                                compressed=b'',
                                charge=new_charge,
                            )
                            self.entries[key] = promoted
                            self.entries.move_to_end(key)
                            self.bytes += delta
        return replace(snap, payload=vbytes, stamps_bytes=stamps_bytes,
                       offsets_bytes=offsets_bytes, order_bytes=order_bytes,
                       base_off=0, base_seq=0, compressed=b'',
                       stats=stats_copy, reversed_stats=rev_copy)

    def retain(self, bases, *, include_v2=True):
        bases = set(bases)
        with self.lock:
            self._hot_keys = {key for key in self._hot_keys if _cache_key_base(key) in bases
                              or (not include_v2 and key.startswith('v2|'))}
            for key in tuple(self.entries):
                if not include_v2 and key.startswith('v2|'):
                    continue
                if _cache_key_base(key) not in bases:
                    self.bytes -= self.entries.pop(key).charge
                    self._short_view_keys.discard(key)
                    self._short_at.pop(key, None)
                    self.admit_new = True

    def prune_expired_v2(self, cutoff):
        """回收已完全滑出 6h 窗口且不再更新的 V2 缓存项，释放字节预算并重新开放新键准入。"""
        compress_on = _cache_compress_enabled()
        with self.lock:
            removed_any = False
            for key in tuple(self.entries):
                if not key.startswith('v2|'):
                    continue
                entry = self.entries[key]
                latest = entry.stats.get('latest_at')
                if entry.until < cutoff or (latest is not None and latest < cutoff):
                    self.bytes -= self.entries.pop(key).charge
                    self._hot_keys.discard(key)
                    self._short_view_keys.discard(key)
                    self._short_at.pop(key, None)
                    removed_any = True
            if removed_any:
                if not compress_on or (self.bytes <= int(self.budget * 0.85) and len(self.entries) < CACHE_ENTRIES):
                    self.admit_new = True

    def prune_stale_cold(self, cutoff):
        """回收所有已滑出 6h 窗口的失活非热键（含 V1/V2），并在占用回落至 85% 水位以下时恢复准入防永久锁死。"""
        with self.lock:
            for key in tuple(self.entries):
                if key in self._hot_keys:
                    continue
                entry = self.entries[key]
                latest = entry.stats.get('latest_at')
                if entry.until < cutoff or (latest is not None and latest < cutoff):
                    self.bytes -= self.entries.pop(key).charge
                    self._short_view_keys.discard(key)
                    self._short_at.pop(key, None)
            if (not self.admit_new and self.bytes <= int(self.budget * 0.85)
                    and len(self.entries) < CACHE_ENTRIES):
                self.admit_new = True

    def _diag_snapshot_locked(self):
        comp_cnt = sum(1 for e in self.entries.values() if e.compressed)
        return dict(
            cache_entries=len(self.entries),
            cache_compressed=comp_cnt,
            cache_bytes=self.bytes,
            cache_admit_new=self.admit_new,
        )

    def put(self, key, since, until, revision, rows, stats, *, evict=False):
        if not rows:
            return self.put_columns(key, since, until, revision, array('d'), (), stats, evict=evict)
        with self.lock:
            if self._admission_closed(key, evict):
                return
        if 2+9*len(rows)+sum(len(r[1]) for r in rows) > MAX_WINDOW_BYTES:
            return
        stamps = array('d', (r[0] for r in rows))
        values = [r[1] for r in rows]
        return self.put_columns(key, since, until, revision, stamps, values, stats, evict=evict)

    @staticmethod
    def _matches_expected(old, expected):
        if old is None:
            return False
        if old.token is not None or expected.token is not None:
            identity_ok = old.token is expected.token
        else:
            identity_ok = old.payload is expected.payload
        return (old.revision == expected.revision
                and old.since == expected.since and old.until == expected.until
                and old.context == expected.context
                and old.no_future == expected.no_future
                and old.reversed_stats == expected.reversed_stats
                and identity_ok)

    def put_columns(self, key, since, until, revision, stamps, val_strs, stats, *, evict=False,
                    values_dec=None, no_future=False, expected_entry=None):
        # SQLite REAL timestamps are already doubles. Bps retain their exact
        # Decimal text/scale; only one window is ever decoded into Python rows.
        count = len(val_strs)
        if len(stamps) != count:
            return
        if not count:
            # Catalog combinations without observations must not evict useful
            # windows; their DB read and empty statistics are already cheap.
            with self.lock:
                cur = self.entries.get(key)
                if expected_entry is not None and not self._matches_expected(cur, expected_entry):
                    return
                old = self.entries.pop(key, None)
                if old is not None:
                    self.bytes -= old.charge
                    self._short_view_keys.discard(key)
                    self._short_at.pop(key, None)
                    self.admit_new = True
            return
        with self.lock:
            if expected_entry is not None and not self._matches_expected(self.entries.get(key), expected_entry):
                return
            if self._admission_closed(key, evict):
                return
        built = build_indexed_window(stamps, val_strs, values_dec=values_dec)
        if built is None:
            return
        stamps_arr, vbytes, offsets, order, base_off, base_seq, _ = built
        return self.put_indexed(key, since, until, revision, stamps_arr, vbytes, offsets, order,
                                base_off, base_seq, stats, evict=evict, no_future=no_future,
                                expected_entry=expected_entry)

    def put_indexed(self, key, since, until, revision, stamps_arr, vbytes, offsets, order,
                    base_off, base_seq, stats, *, evict=False, no_future=False, expected_entry=None):
        count = len(stamps_arr)
        if not count:
            with self.lock:
                cur = self.entries.get(key)
                if expected_entry is not None and not self._matches_expected(cur, expected_entry):
                    return
                old = self.entries.pop(key, None)
                if old is not None:
                    self.bytes -= old.charge
                    self._short_view_keys.discard(key)
                    self._short_at.pop(key, None)
                    self.admit_new = True
            return
        with self.lock:
            if expected_entry is not None and not self._matches_expected(self.entries.get(key), expected_entry):
                return
            if self._admission_closed(key, evict):
                return
            is_pinned_hint = key in self._hot_keys
        stamps_bytes = stamps_arr.tobytes()
        offsets_bytes = offsets.tobytes()
        order_bytes = order.tobytes()
        # Conservatively charge key, entry, OrderedDict node, statistics, and
        # allocator overhead as well as all binary buffers. The entry limit is separate.
        # Legacy Decimal result strings can be large even for a one-row window.
        data_bytes = len(vbytes) + len(stamps_bytes) + len(offsets_bytes) + len(order_bytes)
        key_stats_overhead = 4*len(key) + sum(4*len(v) for v in stats.values() if isinstance(v, str))
        raw_charge = data_bytes + 4096 + key_stats_overhead
        tok = object()
        comp = None
        if _cache_compress_enabled() and not is_pinned_hint:
            cand = _pack_cold_window(vbytes, stamps_bytes, order, base_seq, count)
            if cand is not None and len(cand) + 1536 < data_bytes + 4096:
                comp = cand
        ctx = arithmetic_context()
        if comp is not None:
            charge = len(comp) + 1536 + key_stats_overhead
            entry = Window(since, until, revision, b'', dict(stats), ctx, charge,
                           None, b'', b'', b'', 0, 0, count, no_future, compressed=comp, token=tok)
            ret_token = comp
        else:
            charge = raw_charge
            entry = Window(since, until, revision, vbytes, dict(stats), ctx, charge,
                           None, stamps_bytes, offsets_bytes, order_bytes, base_off, base_seq, count, no_future,
                           token=tok)
            ret_token = vbytes
        with self.lock:
            pinned = key in self._hot_keys
            if pinned and entry.compressed:
                # 若锁外压缩期间该键刚升为热键，改存未压缩版本保证 WS 热路径零解压开销。
                charge = raw_charge
                entry = Window(since, until, revision, vbytes, dict(stats), ctx, charge,
                               None, stamps_bytes, offsets_bytes, order_bytes, base_off, base_seq, count, no_future,
                               token=tok)
                ret_token = vbytes
            hot = evict or pinned
            old = self.entries.get(key)
            if expected_entry is not None and not self._matches_expected(old, expected_entry):
                return
            available = self.budget - self.bytes + (old.charge if old else 0)
            full = old is None and len(self.entries) >= CACHE_ENTRIES
            if charge > self.budget:
                if not hot:
                    self.admit_new = False
                return
            if not hot and (
                    (old is None and not self.admit_new) or charge > available or full):
                self.admit_new = False
                return
            if not pinned and (self.bytes + charge - (old.charge if old else 0) > self.budget or full):
                hot_bytes = sum(ev.charge for ek, ev in self.entries.items() if ek in self._hot_keys and ek != key)
                hot_count = sum(1 for ek in self.entries if ek in self._hot_keys and ek != key)
                if hot_bytes + charge > self.budget or hot_count >= CACHE_ENTRIES:
                    return
            if old is not None:
                self.bytes -= self.entries.pop(key).charge
                self._short_view_keys.discard(key)
                self._short_at.pop(key, None)
            while self.entries and (self.bytes+charge > self.budget or len(self.entries) >= CACHE_ENTRIES):
                victim = next(iter(self.entries))
                if victim in self._hot_keys:
                    victim = next((k for k in self.entries if k not in self._hot_keys), victim)
                self.bytes -= self.entries.pop(victim).charge
                if victim in self._hot_keys and os.environ.get('CROSSEX_OPTW_P4A_FAST_PATH', '1') != '0':
                    self.hot_evictions += 1
                self._short_view_keys.discard(victim)
                self._short_at.pop(victim, None)
            self.entries[key] = entry
            self.bytes += charge
            return ret_token

    def touch(self, key, since, until, revision, *, payload, stamps_bytes, no_future=False, token=None):
        """无新增样本且窗口首尾未变时推进缓存时间边界，避免静默键 until 漂移过旧。"""
        with self.lock:
            entry = self.entries.get(key)
            if entry is None:
                return
            if entry.compressed:
                if token is None or entry.token is not token:
                    return
            else:
                if entry.payload is not payload or not entry.stamps_bytes or entry.stamps_bytes is not stamps_bytes:
                    return
            if (entry.revision != revision
                    or not (entry.since <= since <= entry.until <= until)
                    or (entry.stats['first_at'] is not None and entry.stats['first_at'] < since)
                    or (entry.stats['latest_at'] is not None and entry.stats['latest_at'] > until)):
                return
            self.entries.move_to_end(key)
            self.entries[key] = replace(entry, since=since, until=until, no_future=entry.no_future or no_future)

    def put_reversed(self, key, revision, context, reversed_stats, *, payload, token=None):
        """Publish only to the exact window used, even if its revision spans multiple windows."""
        with self.lock:
            entry = self.entries.get(key)
            if entry is None:
                return
            if token is not None and entry.token is not None:
                if entry.token is not token:
                    return
            elif entry.compressed:
                if entry.compressed is not payload:
                    return
            elif entry.payload is not payload:
                return
            if (entry.revision != revision
                    or entry.context != context or entry.reversed_stats is not None):
                return
            extra = sum(4*len(value) for value in reversed_stats.values())
            if entry.charge+extra > self.budget or self.bytes+extra > self.budget:
                return
            self.entries.move_to_end(key)
            self.entries[key] = replace(entry, charge=entry.charge+extra, reversed_stats=dict(reversed_stats))
            self.bytes += extra

    def get_short_at(self, key, parent):
        with self.lock:
            rec = self._short_at.get(key)
            if rec is not None and rec[0] is parent.stamps_bytes:
                return rec[1]
            return parent.short_at

    def short_view(self, key, parent, reverse, lo, hi, now):
        s3c_fast = stage3c_perf_fast_path_enabled()
        with self.lock:
            entry = self.entries.get(key)
            if entry is None or entry.compressed or entry.stamps_bytes is not parent.stamps_bytes:
                return None
            if s3c_fast:
                rec = self._short_at.get(key)
                last = rec[1] if (rec is not None and rec[0] is entry.stamps_bytes) else entry.short_at
                if last is None or now > last:
                    self._short_at[key] = (entry.stamps_bytes, now)
                elif now < last:
                    return None
            else:
                last = entry.short_at
                if last is None or now > last:
                    self.entries[key] = replace(entry, short_at=now)
                elif now < last:
                    return None
            view = entry.short_views[reverse]
            if view is not None and (view.lo, view.hi) == (lo, hi):
                return view

    def put_short_view(self, key, parent, reverse, lo, hi, now, values, center):
        # Each direction owns at most one immutable slice. Include Decimal coefficient storage.
        charge = 512 + sys.getsizeof(values) + sys.getsizeof(center) + sum(map(sys.getsizeof, values))
        view = ShortView(lo, hi, values, center, charge)
        s3c_fast = stage3c_perf_fast_path_enabled()
        with self.lock:
            entry = self.entries.get(key)
            if entry is None or entry.compressed or entry.stamps_bytes is not parent.stamps_bytes:
                return
            if s3c_fast:
                rec = self._short_at.get(key)
                last = rec[1] if (rec is not None and rec[0] is entry.stamps_bytes) else entry.short_at
                if last is not None and now < last:
                    return
            elif entry.short_at is not None and now < entry.short_at:
                return
            views = list(entry.short_views)
            old = views[reverse]
            extra = charge - (old.charge if old else 0)
            if self.bytes + extra <= self.budget:
                views[reverse] = view
                if s3c_fast:
                    self._short_at[key] = (entry.stamps_bytes, now)
                    self.entries[key] = replace(entry, short_views=tuple(views), charge=entry.charge+extra)
                else:
                    self.entries[key] = replace(entry, short_views=tuple(views), short_at=now,
                                                charge=entry.charge+extra)
                self.bytes += extra
                self._short_view_keys.add(key)

    def hot_short_window(self, key, reverse, now, *, context, expected_token=None):
        """阶段 3D WP-9B：对未压缩热键复用或就地构造精确 10m ShortView，返回 (b10m, v_16, valid_10m, revision) 或 None。"""
        res = self._hot_short_window_core(
            key, reverse, now, context=context, expected_token=expected_token, extend_horizon=None,
        )
        if res is None:
            return None
        b10m_lo, _b10m_hi, v_16, valid_10m, rev = res
        return b10m_lo, v_16, valid_10m, rev

    def hot_short_window_bounded(self, key, reverse, now, *, context, extend_horizon, expected_token=None):
        """阶段 3D.1：临期左端滑出时计算 W0=[lo,hi) 与 W1=[lo+1,hi) 的零假阴性双窗保守包络。

        返回 (b10m_lo, b10m_hi, v16_safe, valid_10m, revision) 或 None；未跨窗时 b10m_lo == b10m_hi。
        """
        return self._hot_short_window_core(
            key, reverse, now, context=context, expected_token=expected_token, extend_horizon=extend_horizon,
        )

    def _hot_short_window_core(self, key, reverse, now, *, context, expected_token=None, extend_horizon=None):
        since = now - 600.0
        with self.lock:
            entry = self.entries.get(key)
            if (entry is None or entry.compressed or not entry.no_future
                    or not entry.stamps_bytes or entry.context != context
                    or entry.since > since or entry.until > now):
                return None
            if expected_token is not None and entry.token is not expected_token:
                return None
            rec = self._short_at.get(key)
            last = rec[1] if (rec is not None and rec[0] is entry.stamps_bytes) else entry.short_at
            if last is not None and now < last:
                return None
            stamps = memoryview(entry.stamps_bytes).cast('d')
            n_stamps = len(stamps)
            lo = bisect_left(stamps, since)
            hi = bisect_right(stamps, now)
            # 严守 Carbon [P0-3]：必须 hi == len(stamps) 杜绝未来样本滑入，且扣减 1e-5s（~42 ULP）防 float64 边界漂移。
            if hi != n_stamps or hi - lo < 16:
                return None
            first_at = stamps[lo]
            last_at = stamps[hi - 1]
            if not (0.0 <= now - last_at <= 60.0):
                return None
            valid_0 = min(first_at + 600.0, last_at + 60.0) - 1e-5
            if not (math.isfinite(valid_0) and valid_0 > now):
                return None
            valid_1 = None
            if (extend_horizon is not None and valid_0 < extend_horizon
                    and first_at + 600.0 < last_at + 60.0 and hi - (lo + 1) >= 16):
                cand_v1 = min(stamps[lo + 1] + 600.0, last_at + 60.0) - 1e-5
                if math.isfinite(cand_v1) and cand_v1 > valid_0:
                    valid_1 = cand_v1
            view = entry.short_views[reverse]
            cached_ordered = (
                view.values
                if (view is not None and (view.lo, view.hi) == (lo, hi) and len(view.values) >= 16)
                else None
            )
            cached_b10m = view.median if cached_ordered is not None else None
            snap = entry
        if cached_ordered is not None:
            ordered = cached_ordered
            b10m_0 = cached_b10m
            v16_0 = ordered[-16]
            first_val_dec = None
        else:
            # 锁外解码至多 ~20 条 10m 样本并与 short_window_assessment 完全同源写入 ShortView。
            try:
                if snap.offsets_bytes:
                    off = memoryview(snap.offsets_bytes).cast('I')
                    k_start = off[lo] - snap.base_off
                    k_end = off[hi] - snap.base_off - 1
                    kept_vals = snap.payload[k_start:k_end].decode('ascii').split('\n')
                else:
                    _, all_vals = snap.columns()
                    kept_vals = all_vals[lo:hi]
                if len(kept_vals) != hi - lo or len(kept_vals) < 16:
                    return None
                values = [Decimal(v) for v in kept_vals]
                if reverse:
                    values = [(1 / (1 + v / 10000) - 1) * 10000 for v in values]
                if not all(v.is_finite() for v in values):
                    return None
                first_val_dec = values[0]
                ordered = tuple(sorted(values))
                n_ord = len(ordered)
                b10m_0 = median(ordered[(n_ord - 1) // 2:n_ord // 2 + 1])
                if not b10m_0.is_finite():
                    return None
                v16_0 = ordered[-16]
            except (ValueError, TypeError, ArithmeticError, UnicodeDecodeError, IndexError):
                return None
            self.put_short_view(key, snap, reverse, lo, hi, now, ordered, b10m_0)
        if valid_1 is None:
            return b10m_0, b10m_0, v16_0, valid_0, snap.revision
        # 左端临期：仅解析待滑出首样本，在 W0=[lo,hi) 与 W1=[lo+1,hi) 上取严格保守包络，零假阴性延展有效期。
        try:
            if first_val_dec is None:
                if snap.offsets_bytes:
                    off = memoryview(snap.offsets_bytes).cast('I')
                    s0 = off[lo] - snap.base_off
                    e0 = off[lo + 1] - snap.base_off - 1
                    raw_drop = snap.payload[s0:e0].decode('ascii')
                else:
                    _, all_vals = snap.columns()
                    raw_drop = all_vals[lo]
                v_drop = Decimal(raw_drop)
                if reverse:
                    v_drop = (1 / (1 + v_drop / 10000) - 1) * 10000
                if not v_drop.is_finite():
                    return b10m_0, b10m_0, v16_0, valid_0, snap.revision
            else:
                v_drop = first_val_dec
            drop_idx = bisect_left(ordered, v_drop)
            if drop_idx >= len(ordered) or ordered[drop_idx] != v_drop:
                return b10m_0, b10m_0, v16_0, valid_0, snap.revision
            ordered_1 = ordered[:drop_idx] + ordered[drop_idx + 1:]
            n1 = len(ordered_1)
            if n1 < 16:
                return b10m_0, b10m_0, v16_0, valid_0, snap.revision
            b10m_1 = median(ordered_1[(n1 - 1) // 2:n1 // 2 + 1])
            v16_1 = ordered_1[-16]
            if not (b10m_1.is_finite() and v16_1.is_finite()):
                return b10m_0, b10m_0, v16_0, valid_0, snap.revision
        except (ValueError, TypeError, ArithmeticError, UnicodeDecodeError, IndexError):
            return b10m_0, b10m_0, v16_0, valid_0, snap.revision
        b10m_lo = b10m_0 if b10m_0 <= b10m_1 else b10m_1
        b10m_hi = b10m_0 if b10m_0 >= b10m_1 else b10m_1
        v16_safe = v16_0 if v16_0 <= v16_1 else v16_1
        return b10m_lo, b10m_hi, v16_safe, valid_1, snap.revision
