"""Disposable, byte-budgeted exact windows. SQLite remains the source of truth."""
from collections import OrderedDict
from array import array
from dataclasses import dataclass, replace
from decimal import getcontext
import math
import threading


CACHE_BYTES = 240*1024*1024
CACHE_ENTRIES = 16384
MAX_WINDOW_BYTES = 128*1024


def arithmetic_context():
    context = getcontext()
    return (context.prec, context.rounding, context.Emin, context.Emax, context.capitals,
            context.clamp, tuple(k for k, v in context.traps.items() if v))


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

    def columns(self):
        count = int.from_bytes(self.payload[:2], 'little')
        stamps = array('d')
        stamps.frombytes(self.payload[2:2+count*8])
        values = self.payload[2+count*8:].decode('ascii').split('\n') if count else []
        return stamps, values

    def rows(self):
        stamps, values = self.columns()
        return list(zip(stamps, values))


class WindowCache:
    def __init__(self, budget=CACHE_BYTES):
        self.budget = budget
        self.bytes = 0
        self.entries = OrderedDict()
        self.lock = threading.Lock()
        self.admit_new = True

    def get(self, key):
        with self.lock:
            value = self.entries.get(key)
            if value is not None:
                self.entries.move_to_end(key)
                return replace(value, stats=dict(value.stats), reversed_stats=(
                    dict(value.reversed_stats) if value.reversed_stats is not None else None))

    def retain(self, bases):
        bases = set(bases)
        with self.lock:
            for key in tuple(self.entries):
                if key.split('|', 1)[0] not in bases:
                    self.bytes -= self.entries.pop(key).charge
                    self.admit_new = True

    def put(self, key, since, until, revision, rows, stats, *, evict=False):
        if not rows:
            return self.put_columns(key, since, until, revision, array('d'), (), stats, evict=evict)
        with self.lock:
            if not evict and key not in self.entries and not self.admit_new:
                return
        if 2+9*len(rows)+sum(len(r[1]) for r in rows) > MAX_WINDOW_BYTES:
            return
        stamps = array('d', (r[0] for r in rows))
        values = [r[1] for r in rows]
        return self.put_columns(key, since, until, revision, stamps, values, stats, evict=evict)

    def put_columns(self, key, since, until, revision, stamps, val_strs, stats, *, evict=False):
        # SQLite REAL timestamps are already doubles. Bps retain their exact
        # Decimal text/scale; only one window is ever decoded into Python rows.
        count = len(val_strs)
        if len(stamps) != count:
            return
        if not count:
            # Catalog combinations without observations must not evict useful
            # windows; their DB read and empty statistics are already cheap.
            with self.lock:
                old = self.entries.pop(key, None)
                if old is not None:
                    self.bytes -= old.charge
                    self.admit_new = True
            return
        with self.lock:
            if not evict and key not in self.entries and not self.admit_new:
                return
        if 2+9*count+sum(len(v) for v in val_strs) > MAX_WINDOW_BYTES:
            return
        if any(not v.isascii() or '\n' in v for v in val_strs):
            return  # Noncanonical imported data still uses the exact DB path.
        stamps_arr = stamps if isinstance(stamps, array) and stamps.typecode == 'd' else array('d', stamps)
        if (not math.isfinite(stamps_arr[0])
                or any(not (a < b) or not math.isfinite(b) for a, b in zip(stamps_arr, stamps_arr[1:]))):
            return  # Noncanonical or nonfinite timestamps still use the exact DB path.
        values = '\n'.join(val_strs).encode('ascii')
        payload = count.to_bytes(2, 'little')+stamps_arr.tobytes()+values
        # Conservatively charge key, entry, OrderedDict node, statistics, and
        # allocator overhead as well as the payload. The entry limit is separate.
        # Legacy Decimal result strings can be large even for a one-row window.
        charge = len(payload)+4096+4*len(key)+sum(4*len(v) for v in stats.values() if isinstance(v, str))
        if charge > self.budget:
            return
        entry = Window(since, until, revision, payload, dict(stats), arithmetic_context(), charge)
        with self.lock:
            # A scan larger than the budget must not evict every useful entry on
            # each round. Keep the admitted working set; misses use exact DB
            # windows. Removed/empty windows reopen admission. Existing entries
            # may evict an older one only when their own payload grows.
            if not evict and key not in self.entries and (not self.admit_new or self.bytes+charge > self.budget
                                           or len(self.entries) >= CACHE_ENTRIES):
                self.admit_new = False
                return
            old = self.entries.pop(key, None)
            if old is not None:
                self.bytes -= old.charge
            while self.entries and (self.bytes+charge > self.budget or len(self.entries) >= CACHE_ENTRIES):
                _, old = self.entries.popitem(last=False)
                self.bytes -= old.charge
            self.entries[key] = entry
            self.bytes += charge
            return payload

    def put_reversed(self, key, revision, context, reversed_stats, *, payload):
        """Publish only to the exact window used, even if its revision spans multiple windows."""
        with self.lock:
            entry = self.entries.get(key)
            if (entry is None or entry.payload is not payload or entry.revision != revision
                    or entry.context != context or entry.reversed_stats is not None):
                return
            extra = sum(4*len(value) for value in reversed_stats.values())
            if entry.charge+extra > self.budget:
                return
            self.entries.move_to_end(key)
            while self.bytes+extra > self.budget:
                _, old = self.entries.popitem(last=False)
                self.bytes -= old.charge
            self.entries[key] = replace(entry, charge=entry.charge+extra, reversed_stats=dict(reversed_stats))
            self.bytes += extra
