"""Crash-durable SQLite journal; a lock serializes commits from both IOC workers."""
import hashlib
import json
import math
import os
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Mapping
from copy import deepcopy
from itertools import islice
from pathlib import Path
from types import MappingProxyType
from weakref import WeakSet, WeakValueDictionary
from contextlib import contextmanager
from .security import REDACTOR
from ._parse import NONTERMINAL, freeze_json_strict, method_unhooked, safe_json_loads as _safe_json_loads, strict_json_loads as _strict_json_loads
from .baseline import (
    BASELINE_SAMPLE_RETENTION_SECONDS,
    INSTRUMENT_COOLDOWN_MISSING,
    SAMPLE_SECONDS,
    WINDOW_SECONDS,
    _entry_until_or_corrupt,
    _finite_nonneg_float,
    _parse_order_filled,
    _valid_market_key,
    active_transaction,
    cooldown_for,
    derive_instrument_cooldowns,
    instrument_cooldown_active,
)
from .public_store import PublicStore, PUBLIC_KEYS
from .policy import Instrument


_PATH_LOCKS = WeakValueDictionary()
_PATH_FLOOR_STATES = WeakValueDictionary()
_MEASURED_PATH_LOCKS = WeakValueDictionary()
_PATH_LOCK_GUARD = threading.Lock()
_RAW_META_CACHE = object()
_ACTIVE_MANUAL_STATES = ('ACCEPTED', 'DISPATCHING', 'EXECUTING', 'VERIFYING', 'RECOVERING', 'ATTENTION')
_SEND_ACTIVITY = "coalesce(json_extract(value,'$.sent_ms'),json_extract(value,'$.sent_persisted_ms'),0)"
_COUNTABLE_ORDER = "coalesce(json_type(value,'$.post_only_cancelled'),'') != 'true'"
_REJECTION = """CASE WHEN json_extract(value,'$.state')='REJECTED'
                     OR coalesce(json_type(value,'$.state'),'') != 'text'
                     OR json_extract(value,'$.rejected')
                     OR coalesce(json_type(value,'$.rejected'),'false') NOT IN
                        ('false','true','integer','real') THEN 1 END"""
_TABLE_CACHE = object()
_META_MISSING = object()
_IMMUTABLE_SCALAR_TYPES = (str, int, float, bool)
_PRUNABLE_EVENT_KINDS = frozenset((
    'SKIP', 'TRIGGER', 'WS_REVIEW_FAILED_CLOSED', 'FEES_UNAVAILABLE',
    'BACKGROUND_FAILED', 'ACCOUNT_REFRESH_SUPERSEDED', 'PAIR_TIMING',
))
_PRUNABLE_EVENT_KINDS_SQL = ','.join(repr(k) for k in sorted(_PRUNABLE_EVENT_KINDS))
_SUSPECT_DUP_STATE_SQL = (
    "(instr(value, '\\u') > 0 OR "
    "(instr(value, '\"state\"') > 0 AND instr(substr(value, instr(value, '\"state\"') + 7), '\"state\"') > 0))"
)
_EXCLUDED_STATE_INDEXES = {
    ('orders', ('SHADOW', 'UNSENT')): (
        'orders_excluded_dup_state',
        "json_extract(value,'$.state') IN ('SHADOW','UNSENT') AND " + _SUSPECT_DUP_STATE_SQL,
    ),
    ('pairs', ('CLOSED', 'SHADOW', 'SKIPPED')): (
        'pairs_excluded_dup_state',
        "json_extract(value,'$.state') IN ('CLOSED','SHADOW','SKIPPED') AND " + _SUSPECT_DUP_STATE_SQL,
    ),
}


def _is_prunable_trigger_obj(obj, cutoff):
    """候选扫描与写事务复核共享的唯一 trigger 裁剪判定，返回 (prunable, reached_recent)。"""
    if not isinstance(obj, dict):
        return False, False
    raw_rec = obj.get('received_at')
    ts = _finite_nonneg_float(obj.get('ws_received_at')) if raw_rec is None else _finite_nonneg_float(raw_rec)
    if ts is None:
        return False, False
    if ts >= cutoff:
        return False, True
    watching = obj.get('watching')
    not_watching = (watching is None or watching is False or (type(watching) is int and watching == 0))
    prunable = (
        not_watching
        and obj.get('pair_id') is None
        and obj.get('abandoned_pair_id') is None
        and isinstance(obj.get('skip_reason'), str)
        and bool(obj['skip_reason'])
    )
    return prunable, False


def _extract_top_level_trigger_ids(raw):
    """按解码后的顶层键统计 trigger_id 出现次数与全部标量值；返回 (ok, key_count, vals)，任何解析失败返回 ok=False。"""
    last_pairs = None
    def _hook(items):
        nonlocal last_pairs
        last_pairs = items
        return {}
    try:
        root = json.loads(raw, object_pairs_hook=_hook)
    except Exception:
        return False, 0, ()
    if not isinstance(root, dict) or last_pairs is None:
        return False, 0, ()
    key_count = 0
    vals = []
    for k, v in last_pairs:
        if k == 'trigger_id':
            key_count += 1
            if v is not None and not isinstance(v, (dict, list)):
                if isinstance(v, bool):
                    vals.append('1' if v else '0')
                else:
                    vals.append(str(v))
    return True, key_count, vals


def _pending_extra_trigger_ids(conn, *, limit=None):
    """先 O(1) 探测脏表，按可选上限取脏 pair 并按主键查 pairs；返回 (protected_ids, has_unparseable_dirty, has_more)。"""
    if limit is None:
        dirty_ids = [r[0] for r in conn.execute("SELECT pair_id FROM pair_trigger_audit_dirty").fetchall()]
        has_more = False
    else:
        rows = conn.execute(
            "SELECT pair_id FROM pair_trigger_audit_dirty ORDER BY pair_id ASC LIMIT ?",
            (limit + 1,),
        ).fetchall()
        has_more = len(rows) > limit
        dirty_ids = [r[0] for r in rows[:limit]]
    if not dirty_ids:
        return frozenset(), False, False
    protected = set()
    has_unparseable = False
    for pair_id in dirty_ids:
        row = conn.execute("SELECT value FROM pairs WHERE id=?", (pair_id,)).fetchone()
        if row is None:
            continue
        raw = row[0]
        ok, key_count, vals = _extract_top_level_trigger_ids(raw)
        if not ok:
            has_unparseable = True
            continue
        if vals and (key_count > 1 or '\\u00' in raw):
            protected.update(vals)
    return protected, has_unparseable, has_more


def _sync_pair_extra_trigger_refs(conn, *, limit=None, after_pair_id='', max_refs=256):
    """在写事务内按有界 pair 数与引用行数增量同步脏 pair；单条超限或解析失败均保留脏标记并报 has_unparseable=True。"""
    if limit is None:
        dirty_ids = [r[0] for r in conn.execute("SELECT pair_id FROM pair_trigger_audit_dirty").fetchall()]
        has_more = False
    else:
        rows = conn.execute(
            "SELECT pair_id FROM pair_trigger_audit_dirty WHERE pair_id > ? ORDER BY pair_id ASC LIMIT ?",
            (after_pair_id, limit + 1),
        ).fetchall()
        has_more = len(rows) > limit
        dirty_ids = [r[0] for r in rows[:limit]]
    if not dirty_ids:
        return 0, False, False, after_pair_id
    synced = 0
    refs_written = 0
    has_unparseable = False
    last_id = after_pair_id
    for idx, pair_id in enumerate(dirty_ids):
        row = conn.execute("SELECT value FROM pairs WHERE id=?", (pair_id,)).fetchone()
        if row is None:
            conn.execute("DELETE FROM pair_extra_trigger_refs WHERE pair_id=?", (pair_id,))
            conn.execute("DELETE FROM pair_trigger_audit_dirty WHERE pair_id=?", (pair_id,))
            synced += 1
            last_id = pair_id
            continue
        raw = row[0]
        ok, key_count, vals = _extract_top_level_trigger_ids(raw)
        if not ok:
            # 无法解析时绝不移除脏标记、绝不清空已有保护引用，交由外层 fail-closed 阻断触发器裁剪。
            has_unparseable = True
            last_id = pair_id
            continue
        unique_tids = set(vals) if (vals and (key_count > 1 or '\\u00' in raw)) else set()
        if max_refs is not None and len(unique_tids) > max_refs:
            # 单条 pair 含超大数量重复 trigger_id 时拒绝无界写事务，保留脏标记并 fail-closed 阻断触发器裁剪。
            has_unparseable = True
            last_id = pair_id
            continue
        if max_refs is not None and refs_written > 0 and refs_written + len(unique_tids) > max_refs:
            has_more = True
            break
        conn.execute("DELETE FROM pair_extra_trigger_refs WHERE pair_id=?", (pair_id,))
        for tid in unique_tids:
            conn.execute(
                "INSERT OR IGNORE INTO pair_extra_trigger_refs(pair_id, trigger_id) VALUES (?, ?)",
                (pair_id, tid),
            )
        refs_written += len(unique_tids)
        conn.execute("DELETE FROM pair_trigger_audit_dirty WHERE pair_id=?", (pair_id,))
        synced += 1
        last_id = pair_id
        if max_refs is not None and refs_written >= max_refs and idx + 1 < len(dirty_ids):
            has_more = True
            break
    return synced, has_unparseable, has_more, last_id


class _PathFloorState:
    def __init__(self):
        self.stores = WeakSet()
        self.pending = {}
        self.listeners = 0
        self.epoch = 0


class _MeasuredRLock:
    """Measure completed outer acquisitions, including Condition.wait release/restore."""

    def __init__(self, lock):
        self._lock = lock
        self._samples = deque(maxlen=256)
        self._depth = 0
        self._acquired = None
        self._wait_ms = 0.0

    def __getattr__(self, name):
        return getattr(self._lock, name)

    @staticmethod
    def _before_acquire():
        try:
            return time.monotonic()
        except Exception:
            return None

    def _start(self, before):
        try:
            self._acquired = time.monotonic() if before is not None else None
            if self._acquired is not None:
                self._wait_ms = (self._acquired - before) * 1000
        except Exception:
            self._acquired = None

    def _finish(self):
        acquired, self._acquired = self._acquired, None
        if acquired is not None:
            try:
                self._samples.append((self._wait_ms, (time.monotonic() - acquired) * 1000))
            except Exception:
                pass  # A lost metric must not prevent a native unlock.

    def acquire(self, *args, **kwargs):
        if self._lock._is_owned():
            acquired = self._lock.acquire(*args, **kwargs)
            self._depth += 1
            return acquired
        before = self._before_acquire()
        acquired = self._lock.acquire(*args, **kwargs)
        if acquired:
            self._depth = 1
            self._start(before)
        return acquired

    __enter__ = acquire

    def release(self):
        try:
            if self._lock._is_owned() and self._depth:
                self._depth -= 1
                if self._depth == 0:
                    self._finish()
        finally:
            self._lock.release()

    def __exit__(self, *exc):
        self.release()

    def _release_save(self):
        if self._lock._is_owned():
            self._finish()
            self._depth = 0
        return self._lock._release_save()

    def _acquire_restore(self, state):
        before = self._before_acquire()
        self._lock._acquire_restore(state)
        self._depth = state[0]
        self._start(before)

    def samples(self):
        return self._samples.copy()


def _timing_summary(values):
    values = sorted(values)
    n = len(values)

    def percentile(p):
        return values[(n * p - 1) // 100] if n else 0.0

    return dict(count=n, p50_ms=percentile(50), p95_ms=percentile(95),
                p99_ms=percentile(99), max_ms=values[-1] if n else 0.0)


def path_lock(path):
    return _path_resources(path)[0]


def _path_resources(path):
    with _PATH_LOCK_GUARD:
        key = str(Path(path).resolve()).casefold() if str(path) != ':memory:' else object()
        state = _PATH_FLOOR_STATES.get(key)
        if state is None:
            state = _PathFloorState()
            _PATH_FLOOR_STATES[key] = state
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        measured = _MEASURED_PATH_LOCKS.get(key)
        if measured is None:
            measured = _MeasuredRLock(lock)
            _MEASURED_PATH_LOCKS[key] = measured
        return measured, state


def encode(value):
    return json.dumps(REDACTOR.clean(value), separators=(',',':'), allow_nan=False)


def matches_order(order, *, pair_id=None, states=None, exclude_states=(), sent_since=None,
                  accounting_pending=None, reduce_only=None):
    """Same predicates as SQL, also applied to not-yet-durable observations."""
    return ((pair_id is None or order.get('pair_id') == pair_id)
            and (states is None or order.get('state') in states)
            and order.get('state') not in exclude_states
            and (sent_since is None or (order['sent_ms'] if order.get('sent_ms') is not None
                                       else order.get('sent_persisted_ms') or 0) >= sent_since)
            and (accounting_pending is None or bool(order.get('accounting_pending')) == accounting_pending)
            and (reduce_only is None or bool(order.get('reduce_only')) == reduce_only))


def _clone_instrument(inst):
    return Instrument(
        inst.market, inst.spec, inst.symbol, inst.tick,
        inst.category, inst.canonical_base, inst.quantity_multiplier,
        inst.mapping_id, inst.rule_type, inst.default_leverage,
    )


def _clone_instruments(group):
    return tuple(_clone_instrument(inst) for inst in group)


class _IsolatedIndex(Mapping):
    '''Decode once, but expose only detached values for the requested key.'''

    def __init__(self, values, clone=deepcopy):
        self._values = values
        self._clone = clone

    def __getitem__(self, key):
        return self._clone(self._values[key])

    def __contains__(self, key):
        return key in self._values

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def copy(self):
        return dict(self.items())


def _mapping_indexes(obj):
    instruments = {key: Instrument.load(row) for key, row in obj.get('instruments', {}).items()}
    groups = {}
    for inst in instruments.values():
        groups.setdefault(inst.spec.base, []).append(inst)
    by_base = {base: tuple(group) for base, group in groups.items()}
    return (obj.get('at'),
            MappingProxyType(_IsolatedIndex(instruments, _clone_instrument)),
            MappingProxyType(_IsolatedIndex(by_base, _clone_instruments)))


def _decisions_index(obj):
    return MappingProxyType(_IsolatedIndex(obj))


def _symbol_mappings_index(obj):
    confirmed_by_key = {}
    for row in obj.values():
        if not isinstance(row, dict):
            continue
        if not row.get('available', True) or row.get('status') != 'confirmed':
            continue
        legs = row.get('legs')
        if not isinstance(legs, (list, tuple)):
            continue
        seen = set()
        for leg in legs:
            if isinstance(leg, dict):
                mk = leg.get('market_key')
                if isinstance(mk, str) and mk not in seen:
                    seen.add(mk)
                    confirmed_by_key.setdefault(mk, []).append(row)
    by_key = {mk: tuple(rows) for mk, rows in confirmed_by_key.items()}
    return MappingProxyType(_IsolatedIndex(obj)), MappingProxyType(_IsolatedIndex(by_key))


def _catalog_index(obj):
    rules = obj.get('rules', [])
    if not isinstance(rules, list):
        return obj.get('at', 0), None
    groups = {}
    for row in rules:
        if not isinstance(row, dict):
            return obj.get('at', 0), None
        symbol = row.get('symbol')
        if isinstance(symbol, str):
            groups.setdefault(symbol, []).append(row)
    by_symbol = {symbol: tuple(group) for symbol, group in groups.items()}
    return obj.get('at', 0), MappingProxyType(_IsolatedIndex(by_symbol))


def _effective_sample_retention_seconds() -> int:
    """读取有效样本留存秒数：若模块常量被单测 patch 则优先遵从；否则读取可配环境变量 [25200, 86400]，默认 36000。"""
    if BASELINE_SAMPLE_RETENTION_SECONDS != 36000:
        return int(BASELINE_SAMPLE_RETENTION_SECONDS)
    raw = os.environ.get('CROSSEX_BASELINE_SAMPLE_RETENTION_SECONDS')
    if not isinstance(raw, str):
        return 36000
    text = raw.strip()
    if not text or not text.isascii() or not text.isdecimal():
        return 36000
    norm = text.lstrip('0') or '0'
    if len(norm) > 6:
        return 36000
    val = int(norm)
    return val if 25200 <= val <= 86400 else 36000


def _prune_cluster_seconds(retention: int) -> int:
    """读取同 key 聚合裁剪延迟秒数 [0, 1800]（默认 0 保持旧行为；开启时保证留存减去延迟仍高于 6h 窗口至少 600s）。"""
    raw = os.environ.get('CROSSEX_OPTW_BASELINE_PRUNE_CLUSTER_SECONDS')
    if not isinstance(raw, str):
        return 0
    text = raw.strip()
    if not text or not text.isascii() or not text.isdecimal():
        return 0
    norm = text.lstrip('0') or '0'
    if len(norm) > 5:
        return 0
    val = int(norm)
    if not (0 <= val <= 1800):
        return 0
    max_safe = max(0, int(retention) - int(WINDOW_SECONDS) - 600)
    return min(val, max_safe)


def _baseline_edit_clean(revision, previous):
    return (revision[1] == previous.revision[1]
            or (revision[2] is not None and revision[2] < previous.since))


_WINDOW_PROOF_LIMIT = 16384
_WINDOW_PROOF_PER_KEY_LIMIT = 8
_WINDOW_PROOF_LOCK = threading.Lock()


class _ProofMap(OrderedDict):
    """保持 O(1) LRU 移动与淘汰，同时维持普通 dict 的无序相等语义。"""
    __eq__ = dict.__eq__
    __ne__ = dict.__ne__

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._diag = {}

    def copy(self):
        return dict(self)


def _touch_proof_key(proofs, key, recent):
    if isinstance(proofs, OrderedDict):
        proofs.move_to_end(key)
    else:
        proofs.pop(key, None)
        proofs[key] = recent


def _touch_inner_proof(proofs, key, recent, proof):
    if len(recent) > 1 and next(reversed(recent)) != proof:
        updated = dict(recent)
        updated[proof] = updated.pop(proof)
        if isinstance(proofs, OrderedDict):
            proofs[key] = updated
            proofs.move_to_end(key)
        else:
            proofs.pop(key, None)
            proofs[key] = updated
    else:
        _touch_proof_key(proofs, key, recent)


def _clear_window_proofs(proofs, *, cause=None):
    with _WINDOW_PROOF_LOCK:
        had_items = bool(proofs)
        proofs.clear()
        if cause is not None:
            diag = getattr(proofs, '_diag', None)
            if diag is not None and had_items:
                diag[cause] = diag.get(cause, 0) + 1


def _proof_diag_snapshot(proofs):
    with _WINDOW_PROOF_LOCK:
        diag = getattr(proofs, '_diag', None)
        return (dict(diag) if diag else {}), len(proofs)


def _proven_window_since(source, key, revision, until):
    proofs = getattr(source, '_no_future_after', None)
    if not isinstance(proofs, dict):
        return None
    proof = (revision, until)
    with _WINDOW_PROOF_LOCK:
        recent = proofs.get(key)
        if not recent:
            return None
        since = recent.get(proof)
        if since is not None:
            _touch_inner_proof(proofs, key, recent, proof)
        return since


def _window_proven(proofs, key, previous):
    proof = (previous.revision, previous.until)
    with _WINDOW_PROOF_LOCK:
        recent = proofs.get(key)
        if not recent:
            return False
        since = recent.get(proof)
        if since is not None and since <= previous.since:
            # 命中热键与热槽时同步刷新外层与内层 LRU，避免活跃窗口锚点被挤出。
            _touch_inner_proof(proofs, key, recent, proof)
            return True
        return False


def _remember_window_proof(proofs, key, revision, since, until, *, max_keys_for_insert=None):
    # Keep a few exact bounds: an in-flight round and an on-demand read may
    # advance independently. A narrow read cannot certify a wider entry.
    proof = (revision, until)
    with _WINDOW_PROOF_LOCK:
        diag = getattr(proofs, '_diag', None)
        recent = proofs.get(key)
        if recent is not None and proof in recent:
            if since >= recent[proof]:
                _touch_inner_proof(proofs, key, recent, proof)
                return
            updated = dict(recent)
            updated.pop(proof, None)
            updated[proof] = since
            if isinstance(proofs, OrderedDict):
                proofs[key] = updated
                proofs.move_to_end(key)
            else:
                proofs.pop(key, None)
                proofs[key] = updated
            return
        if recent is None:
            if max_keys_for_insert is not None and len(proofs) >= max_keys_for_insert:
                if diag is not None:
                    diag['zero_empty_skipped'] = diag.get('zero_empty_skipped', 0) + 1
                return
            while len(proofs) >= _WINDOW_PROOF_LIMIT:
                if isinstance(proofs, OrderedDict):
                    proofs.popitem(last=False)
                else:
                    proofs.pop(next(iter(proofs)))
                if diag is not None:
                    diag['key_evict'] = diag.get('key_evict', 0) + 1
            proofs[key] = {proof: since}
        else:
            keep = _WINDOW_PROOF_PER_KEY_LIMIT - 1
            items = list(recent.items())
            evicted = max(0, len(items) - keep)
            if evicted and diag is not None:
                diag['slot_evict'] = diag.get('slot_evict', 0) + evicted
            updated = {**dict(items[-keep:] if keep > 0 else ()), proof: since}
            if isinstance(proofs, OrderedDict):
                proofs[key] = updated
                proofs.move_to_end(key)
            else:
                proofs.pop(key, None)
                proofs[key] = updated


def _keys_without_future(db, proofs, revisions, until):
    """Rule out both kinds of rows that a later right boundary could admit."""
    clear = set(revisions)
    with _WINDOW_PROOF_LOCK:
        keys = [key for key, rev in revisions.items() if (rev, until) not in proofs.get(key, {})]
    for start in range(0, len(keys), 500):
        chunk = keys[start:start+500]
        params = ','.join('?' for _ in chunk)
        clear.difference_update(row[0] for row in db.execute(
            'SELECT pair_key FROM baseline_samples INDEXED BY baseline_samples_at '
            f'WHERE at > ? AND pair_key IN ({params})', [until, *chunk]))
        clear.difference_update(row[0] for row in db.execute(
            f'SELECT DISTINCT pair_key FROM baseline_samples WHERE pair_key IN ({params}) AND bucket > ?',
            [*chunk, int(until // SAMPLE_SECONDS)]))
    return clear


def _bucket_range_safe(db, key, since, until, *, reject_future=False):
    lo, hi = int(since // SAMPLE_SECONDS), int(until // SAMPLE_SECONDS)
    mismatch = '(at < bucket * ? OR at >= (bucket + 1) * ?)'
    condition = f'(bucket > ? OR {mismatch})' if reject_future else f'bucket <= ? AND {mismatch}'
    return db.execute(
        f'SELECT 1 FROM baseline_samples WHERE pair_key=? AND bucket>=? AND {condition} LIMIT 1',
        (key, lo, hi, SAMPLE_SECONDS, SAMPLE_SECONDS)).fetchone() is None


def _window_samples(db, key, since, until):
    return db.execute(
        'SELECT bucket,at,bps FROM baseline_samples WHERE pair_key=? AND bucket>=? AND bucket<=? '
        'AND at>=? AND at<=? ORDER BY bucket',
        (key, int(since // SAMPLE_SECONDS), int(until // SAMPLE_SECONDS), since, until))


def _aligned_samples(records):
    rows = []
    aligned = True
    for bucket, at, bps in records:
        if not bucket * SAMPLE_SECONDS <= at < (bucket + 1) * SAMPLE_SECONDS:
            aligned = False
        rows.append((at, bps))
    return rows, aligned


class _DeadlineLock:
    """Thread-local view of the Store RLock during a fallback attempt."""
    def __init__(self, lock, deadline=None, max_wait=None):
        self.lock = lock
        self.deadline = deadline
        self.max_wait = max_wait

    def __getattr__(self, name):
        return getattr(self.lock, name)

    def acquire(self, blocking=True, timeout=-1):
        if not blocking:
            return self.lock.acquire(False)
        cap = None if timeout < 0 else timeout
        if self.max_wait is not None:
            cap = self.max_wait if cap is None else min(cap, self.max_wait)
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                return False
            cap = remaining if cap is None else min(cap, remaining)
        return self.lock.acquire(timeout=-1 if cap is None else cap)

    def __enter__(self):
        if not self.acquire():
            raise sqlite3.OperationalError('database is locked')
        return self

    def __exit__(self, *exc):
        self.lock.release()


class Store(PublicStore):
    _baseline_snapshot = False

    @property
    def lock(self):
        # active_transaction and other baseline reads take this lock before
        # entering transaction(). Bound those acquisitions on the replay thread too.
        return getattr(self._write_budget, 'lock', self._lock)

    @lock.setter
    def lock(self, lock):
        self._lock = lock

    @contextmanager
    def bounded_write_budget(self, deadline=None, *, max_wait=None):
        previous = getattr(self._write_budget, 'lock', None)
        if previous is not None:
            if previous.deadline is not None:
                deadline = previous.deadline if deadline is None else min(previous.deadline, deadline)
            if previous.max_wait is not None:
                max_wait = previous.max_wait if max_wait is None else min(previous.max_wait, max_wait)
        self._write_budget.lock = _DeadlineLock(self._lock, deadline, max_wait)
        try:
            yield
        finally:
            if previous is None:
                del self._write_budget.lock
            else:
                self._write_budget.lock = previous

    @contextmanager
    def _nonblocking_transaction_lock(self):
        with self.lock:
            if self.db.in_transaction:
                yield
                return
            prev_busy = self.db.execute('PRAGMA busy_timeout').fetchone()[0]
            try:
                self.db.execute('PRAGMA busy_timeout=0')
                yield
            finally:
                self.db.execute(f'PRAGMA busy_timeout={int(prev_busy)}')

    def lock_metrics(self):
        """Nearest-rank timings of the last 256 completed outer lock intervals."""
        samples = self.lock.samples() if isinstance(self.lock, _MeasuredRLock) else ()
        return dict(wait_ms=_timing_summary(w for w, _ in samples),
                    hold_ms=_timing_summary(h for _, h in samples))

    def __init__(self, path):
        self._write_budget = threading.local()
        self._floor_callbacks = []
        self._state_revision_ready = False
        self._baseline_path = None if str(path) == ':memory:' else Path(path).resolve()
        self.lock, self._floor_state = _path_resources(path)
        self._ro_cache = {}
        self._ro_frozen_cache = {}
        self._no_future_after = _ProofMap()
        self._review_cache_depth = 0
        self._review_cache_epoch = None
        self._review_cache_tid = None
        self._review_reads = {}
        self._review_reads_epoch = None
        self._local_write_seq = 0
        self._inst_cd_cache = None
        self._inst_cd_active_cache = None
        self._path = str(path)
        self._read_snapshot_depth = 0
        self._read_snap_start_changes = 0
        self._read_snap_owns_tx = False
        self._deferred_snapshot_events = None
        self._prune_events_after_id = 0
        self._prune_triggers_after_rowid = 0
        self._txn_baseline_dirty = False
        self._txn_meta_dirty = set()
        self._txn_start_changes = 0
        self._in_store_txn = False
        self._txn_rollback_hooks = []
        self._txn_commit_hooks = []
        self._txn_post_exit_events = []
        self._pending_audit_events = []
        self._draining_audit_events = False
        self.closed = False
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            PRAGMA busy_timeout=5000;
            PRAGMA journal_size_limit=16777216;
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS manual_open_requests (
                request_id TEXT PRIMARY KEY CHECK(length(request_id)=32),
                body_sha256 TEXT NOT NULL,
                preflight_id TEXT NOT NULL UNIQUE,
                quote_hash TEXT NOT NULL,
                pair_id TEXT NOT NULL UNIQUE,
                actor_scope_hash TEXT NOT NULL,
                session_binding_hash TEXT NOT NULL,
                boot_id TEXT NOT NULL,
                state TEXT NOT NULL,
                revision INTEGER NOT NULL,
                plan_json TEXT NOT NULL,
                result_json TEXT,
                error_code TEXT,
                reason TEXT NOT NULL,
                created_ms INTEGER NOT NULL,
                accepted_ms INTEGER NOT NULL,
                start_deadline_ms INTEGER NOT NULL,
                updated_ms INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ix_mor_state ON manual_open_requests(state, updated_ms);
            CREATE TABLE IF NOT EXISTS meta_revision (key TEXT PRIMARY KEY, rev INTEGER NOT NULL);
            CREATE TRIGGER IF NOT EXISTS meta_insert AFTER INSERT ON meta BEGIN
                INSERT INTO meta_revision(key,rev) VALUES (NEW.key,1)
                ON CONFLICT(key) DO UPDATE SET rev=rev+1;
            END;
            CREATE TRIGGER IF NOT EXISTS meta_delete AFTER DELETE ON meta BEGIN
                INSERT INTO meta_revision(key,rev) VALUES (OLD.key,1)
                ON CONFLICT(key) DO UPDATE SET rev=rev+1;
            END;
            CREATE TRIGGER IF NOT EXISTS meta_update AFTER UPDATE ON meta BEGIN
                INSERT INTO meta_revision(key,rev) VALUES (OLD.key,1)
                ON CONFLICT(key) DO UPDATE SET rev=rev+1;
                INSERT INTO meta_revision(key,rev) VALUES (NEW.key,1)
                ON CONFLICT(key) DO UPDATE SET rev=rev+1;
            END;
            CREATE TABLE IF NOT EXISTS orders (cid TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS pairs (id TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS table_revision (name TEXT PRIMARY KEY, rev INTEGER NOT NULL);
            CREATE TRIGGER IF NOT EXISTS orders_insert AFTER INSERT ON orders BEGIN
                INSERT INTO table_revision(name,rev) VALUES ('orders',1)
                ON CONFLICT(name) DO UPDATE SET rev=rev+1;
            END;
            CREATE TRIGGER IF NOT EXISTS orders_update AFTER UPDATE ON orders BEGIN
                INSERT INTO table_revision(name,rev) VALUES ('orders',1)
                ON CONFLICT(name) DO UPDATE SET rev=rev+1;
            END;
            CREATE TRIGGER IF NOT EXISTS orders_delete AFTER DELETE ON orders BEGIN
                INSERT INTO table_revision(name,rev) VALUES ('orders',1)
                ON CONFLICT(name) DO UPDATE SET rev=rev+1;
            END;
            CREATE TRIGGER IF NOT EXISTS pairs_insert AFTER INSERT ON pairs BEGIN
                INSERT INTO table_revision(name,rev) VALUES ('pairs',1)
                ON CONFLICT(name) DO UPDATE SET rev=rev+1;
            END;
            CREATE TRIGGER IF NOT EXISTS pairs_update AFTER UPDATE ON pairs BEGIN
                INSERT INTO table_revision(name,rev) VALUES ('pairs',1)
                ON CONFLICT(name) DO UPDATE SET rev=rev+1;
            END;
            CREATE TRIGGER IF NOT EXISTS pairs_delete AFTER DELETE ON pairs BEGIN
                INSERT INTO table_revision(name,rev) VALUES ('pairs',1)
                ON CONFLICT(name) DO UPDATE SET rev=rev+1;
            END;
            CREATE TABLE IF NOT EXISTS triggers (id TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, at REAL NOT NULL, cid TEXT, kind TEXT, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS baseline_samples (
                pair_key TEXT NOT NULL, bucket INTEGER NOT NULL, at REAL NOT NULL, bps TEXT NOT NULL,
                PRIMARY KEY(pair_key,bucket));
            CREATE INDEX IF NOT EXISTS baseline_samples_at ON baseline_samples(at);
            CREATE TABLE IF NOT EXISTS baseline_revision (
                pair_key TEXT PRIMARY KEY, inserted INTEGER NOT NULL DEFAULT 0,
                edited INTEGER NOT NULL DEFAULT 0, edited_at REAL);
            CREATE TRIGGER IF NOT EXISTS baseline_insert AFTER INSERT ON baseline_samples BEGIN
                INSERT INTO baseline_revision(pair_key,inserted) VALUES (NEW.pair_key,1)
                ON CONFLICT(pair_key) DO UPDATE SET inserted=inserted+1;
            END;
            CREATE TRIGGER IF NOT EXISTS baseline_delete AFTER DELETE ON baseline_samples BEGIN
                INSERT INTO baseline_revision(pair_key,edited,edited_at) VALUES (OLD.pair_key,1,OLD.at)
                ON CONFLICT(pair_key) DO UPDATE SET edited=edited+1,
                    edited_at=max(coalesce(edited_at,excluded.edited_at),excluded.edited_at);
            END;
            CREATE TRIGGER IF NOT EXISTS baseline_update AFTER UPDATE ON baseline_samples BEGIN
                INSERT INTO baseline_revision(pair_key,edited,edited_at) VALUES (OLD.pair_key,1,OLD.at)
                ON CONFLICT(pair_key) DO UPDATE SET edited=edited+1,
                    edited_at=max(coalesce(edited_at,excluded.edited_at),excluded.edited_at);
                INSERT INTO baseline_revision(pair_key,edited,edited_at) VALUES (NEW.pair_key,1,NEW.at)
                ON CONFLICT(pair_key) DO UPDATE SET edited=edited+1,
                    edited_at=max(coalesce(edited_at,excluded.edited_at),excluded.edited_at);
            END;
            CREATE INDEX IF NOT EXISTS orders_pair ON orders(json_extract(value,'$.pair_id'));
            CREATE INDEX IF NOT EXISTS orders_state ON orders(json_extract(value,'$.state'));
            CREATE INDEX IF NOT EXISTS orders_sent ON orders(coalesce(json_extract(value,'$.sent_ms'),0));
            CREATE INDEX IF NOT EXISTS orders_send_activity ON orders(coalesce(json_extract(value,'$.sent_ms'),json_extract(value,'$.sent_persisted_ms'),0));
            CREATE INDEX IF NOT EXISTS pairs_open ON pairs(id)
                WHERE coalesce(json_extract(value,'$.state'),'') NOT IN ('CLOSED','SHADOW','SKIPPED');
            CREATE INDEX IF NOT EXISTS pairs_state ON pairs(json_extract(value,'$.state'));
            CREATE INDEX IF NOT EXISTS orders_excluded_dup_state ON orders(cid)
                WHERE json_extract(value,'$.state') IN ('SHADOW','UNSENT')
                  AND (instr(value, '\\u') > 0 OR (instr(value, '"state"') > 0 AND instr(substr(value, instr(value, '"state"') + 7), '"state"') > 0));
            CREATE INDEX IF NOT EXISTS pairs_excluded_dup_state ON pairs(id)
                WHERE json_extract(value,'$.state') IN ('CLOSED','SHADOW','SKIPPED')
                  AND (instr(value, '\\u') > 0 OR (instr(value, '"state"') > 0 AND instr(substr(value, instr(value, '"state"') + 7), '"state"') > 0));
            CREATE INDEX IF NOT EXISTS pairs_trigger_id_text ON pairs(CAST(json_extract(value,'$.trigger_id') AS TEXT))
                WHERE json_extract(value,'$.trigger_id') IS NOT NULL;
            CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS pair_trigger_audit_dirty (pair_id TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS pair_extra_trigger_refs (
                pair_id TEXT NOT NULL, trigger_id TEXT NOT NULL, PRIMARY KEY(pair_id, trigger_id));
            CREATE INDEX IF NOT EXISTS pair_extra_trigger_refs_tid ON pair_extra_trigger_refs(trigger_id);
            CREATE TRIGGER IF NOT EXISTS pairs_extra_ref_ins AFTER INSERT ON pairs BEGIN
                DELETE FROM pair_extra_trigger_refs WHERE pair_id = NEW.id;
                DELETE FROM pair_trigger_audit_dirty WHERE pair_id = NEW.id;
                INSERT OR IGNORE INTO pair_trigger_audit_dirty(pair_id)
                SELECT NEW.id
                WHERE instr(NEW.value, '\\u00') > 0
                   OR (instr(NEW.value, 'trigger_id') > 0
                       AND instr(substr(NEW.value, instr(NEW.value, 'trigger_id') + 10), 'trigger_id') > 0);
            END;
            CREATE TRIGGER IF NOT EXISTS pairs_extra_ref_upd AFTER UPDATE OF id, value ON pairs BEGIN
                DELETE FROM pair_extra_trigger_refs WHERE pair_id = OLD.id OR pair_id = NEW.id;
                DELETE FROM pair_trigger_audit_dirty WHERE pair_id = OLD.id OR pair_id = NEW.id;
                INSERT OR IGNORE INTO pair_trigger_audit_dirty(pair_id)
                SELECT NEW.id
                WHERE instr(NEW.value, '\\u00') > 0
                   OR (instr(NEW.value, 'trigger_id') > 0
                       AND instr(substr(NEW.value, instr(NEW.value, 'trigger_id') + 10), 'trigger_id') > 0);
            END;
            CREATE TRIGGER IF NOT EXISTS pairs_extra_ref_del AFTER DELETE ON pairs BEGIN
                DELETE FROM pair_extra_trigger_refs WHERE pair_id = OLD.id;
                DELETE FROM pair_trigger_audit_dirty WHERE pair_id = OLD.id;
            END;
            CREATE INDEX IF NOT EXISTS triggers_watching ON triggers(id) WHERE json_extract(value,'$.watching')=1;
            CREATE INDEX IF NOT EXISTS opening_transitions ON events(id) WHERE kind IN ('OPENING_PAUSED','OPENING_RESUMED');
            CREATE INDEX IF NOT EXISTS events_reconcile_id ON events(id) WHERE kind='RECONCILE';
        ''')
        with self.lock:
            # Cover the hourly admission counts without parsing the entire
            # order journal on every review, authorization and release.
            self.db.execute(f"""CREATE INDEX IF NOT EXISTS orders_rejection_window
                ON orders({_SEND_ACTIVITY}, cid, {_REJECTION}) WHERE {_COUNTABLE_ORDER}""")
            if self.db.execute(
                "SELECT 1 FROM schema_migrations WHERE name='pair_extra_refs_v1'"
            ).fetchone() is None:
                # 历史旧库回填与迁移完成标记原子提交：任一步失败回滚后，重启必重新执行回填。
                with self.transaction():
                    if self.db.execute("SELECT 1 FROM pairs LIMIT 1").fetchone() is not None:
                        self.db.execute(
                            "INSERT OR IGNORE INTO pair_trigger_audit_dirty(pair_id) "
                            "SELECT id FROM pairs "
                            "WHERE instr(value, '\\u00') > 0 "
                            "OR (instr(value, 'trigger_id') > 0 "
                            "AND instr(substr(value, instr(value, 'trigger_id') + 10), 'trigger_id') > 0)"
                        )
                    self.db.execute(
                        "INSERT OR IGNORE INTO schema_migrations(name) VALUES ('pair_extra_refs_v1')"
                    )
            # Older journals may already have accepted requests when upgraded.
            if self.meta('manual_open_active') is None:
                with self.transaction():
                    self.set_meta('manual_open_active', self._has_active_manual_request())
            self.initialize_public()
            self._last_data_version = self.db.execute("PRAGMA data_version").fetchone()[0]
            self._floor_state.stores.add(self)
            if os.environ.get('CROSSEX_OPTW_P4B_FAST_PATH', '1') != '0':
                self._ensure_state_revision()

    def _ensure_state_revision(self):
        if not self._state_revision_ready:
            self.initialize_state_revision()
            self._state_revision_ready = True

    def register_floor_invalidator(self, callback, mark_stale=None):
        with self.lock:
            self._floor_callbacks.append((callback, mark_stale))
            self._floor_state.listeners += 1

    def _record_floor_changes_locked(self, keys):
        if not self._floor_state.listeners:
            return
        if self.db.in_transaction:
            if self._in_store_txn:
                self._txn_floor_keys.update(keys)
        else:
            self._queue_floor_changes_locked(keys)

    def _queue_floor_changes_locked(self, keys):
        if not keys:
            return
        self._floor_state.epoch += 1
        affected = None if None in keys else frozenset(keys)
        for store in self._floor_state.stores:
            for callback, mark_stale in store._floor_callbacks:
                if mark_stale:
                    mark_stale(affected)
                self._floor_state.pending.setdefault(callback, set()).update(keys)

    def _drain_floor_changes(self, blocking=True):
        state = self._floor_state
        if not state.pending or self._in_store_txn:
            return
        lock = self._lock
        is_owned = getattr(lock, '_is_owned', None)
        if is_owned is not None and is_owned():
            return
        acquire = getattr(lock, 'acquire', None)
        if acquire is None:
            with lock:
                pending, state.pending = state.pending, {}
        else:
            if not acquire(blocking):
                return
            try:
                pending, state.pending = state.pending, {}
            finally:
                lock.release()
        for callback, keys in pending.items():
            callback(None if None in keys else keys)

    @contextmanager
    def _floor_delivery(self):
        try:
            yield
        finally:
            self._drain_floor_changes(blocking=not isinstance(self.lock, _DeadlineLock))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        with self.lock:
            if not self.closed:
                self._drain_pending_audit_events()
                if (self._pending_audit_events or self._txn_post_exit_events
                        or self._deferred_snapshot_events):
                    # 待落库审计告警（含尚未退出的外层事务或只读快照队列）未持久化时绝不静默关库丢弃。
                    raise sqlite3.OperationalError('pending_audit_events_unflushed')
            self._ro_cache.clear()
            self._ro_frozen_cache.clear()
            _clear_window_proofs(self._no_future_after)
            self._invalidate_review_on_write_locked()
            self._inst_cd_cache = None
            self._inst_cd_active_cache = None
            self._floor_state.stores.discard(self)
            self._floor_state.listeners -= len(self._floor_callbacks)
            self._floor_callbacks.clear()
            self.db.close()
            self.closed = True

    def data_version(self):
        with self.lock:
            if self.closed:
                return None
            return self.db.execute('PRAGMA data_version').fetchone()[0]

    def mutation_token(self):
        with self.lock:
            if self.closed or self.db.in_transaction:
                return None
            return self.db, self.db.execute('PRAGMA data_version').fetchone()[0], self.db.total_changes

    def indep_reject_key_token(self, baseline_key):
        with self.lock:
            if baseline_key is None or self.closed or self.db.in_transaction:
                return None
            if not self._state_revision_ready:
                if os.environ.get('CROSSEX_OPTW_P4B_FAST_PATH', '1') == '0':
                    return None
                trigger = self.db.execute(
                    "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='baseline_state_rev_upd'"
                ).fetchone()
                if trigger and 'OLD.key != NEW.key' in trigger[0]:
                    self._state_revision_ready = True
                elif self.db.execute('PRAGMA query_only').fetchone()[0]:
                    return None
                else:
                    try:
                        self._ensure_state_revision()
                    except sqlite3.OperationalError as error:
                        if 'readonly' in str(error).lower():
                            return None
                        raise
            row = self.db.execute("""
                SELECT coalesce(b.inserted, 0), coalesce(b.edited, 0), b.edited_at,
                       coalesce(s.rev, 0),
                       (SELECT value FROM meta WHERE key='baseline_samples_pruned_before'),
                       coalesce((SELECT rev FROM meta_revision WHERE key='runtime_config'), 0),
                       coalesce((SELECT rev FROM meta_revision WHERE key='stop_locks'), 0),
                       coalesce((SELECT rev FROM meta_revision WHERE key='pair_cooldowns'), 0),
                       (SELECT value FROM meta WHERE key='state'),
                       (SELECT value FROM meta WHERE key='stop_reason')
                FROM (SELECT ? AS key) AS k
                LEFT JOIN baseline_revision AS b ON b.pair_key=k.key
                LEFT JOIN baseline_state_revision AS s ON s.key=k.key
            """, (baseline_key,)).fetchone()
            return (self.db, *row)

    def _in_clean_read_snapshot(self):
        return (
            self._read_snap_owns_tx
            and self._read_snapshot_depth > 0
            and self.db.in_transaction
            and self.db.total_changes == self._read_snap_start_changes
        )

    def _in_clean_prewrite_txn(self):
        return (
            self._in_store_txn
            and self.db.in_transaction
            and self.db.total_changes == self._txn_start_changes
            and not self._txn_baseline_dirty
            and not self._txn_meta_dirty
        )

    def _invalidate_review_on_write_locked(self):
        self._local_write_seq += 1
        self._review_reads.clear()
        self._review_reads_epoch = None
        self._review_cache_epoch = None

    def _review_epoch_locked(self):
        dv = self.db.execute('PRAGMA data_version').fetchone()[0]
        if dv != self._last_data_version:
            if self._floor_state.listeners:
                self._queue_floor_changes_locked({None})
            self._ro_cache.clear()
            self._ro_frozen_cache.clear()
            _clear_window_proofs(self._no_future_after, cause='dv_clear')
            self._review_reads.clear()
            self._last_data_version = dv
        return dv, self.db.total_changes, self._local_write_seq

    @contextmanager
    def review_read_cache(self):
        """Reuse verified reads across screening passes until the database changes."""
        tid = threading.get_ident()
        with self._floor_delivery(), self.lock:
            entered = (not self.closed and not self.db.in_transaction
                       and self._review_cache_tid in (None, tid))
            if entered:
                if self._review_cache_depth == 0:
                    epoch = self._review_epoch_locked()
                    if epoch != self._review_reads_epoch or len(self._review_reads) > 2048:
                        self._review_reads.clear()
                    self._review_reads_epoch = self._review_cache_epoch = epoch
                    self._review_cache_tid = tid
                self._review_cache_depth += 1
        try:
            yield
        finally:
            if entered:
                with self._floor_delivery(), self.lock:
                    self._review_cache_depth -= 1
                    if not self._review_cache_depth:
                        epoch = self._review_cache_epoch
                        if (epoch is None or self.db.total_changes != epoch[1]
                                or self._local_write_seq != epoch[2]):
                            self._review_reads.clear()
                            self._review_reads_epoch = None
                        self._review_cache_tid = self._review_cache_epoch = None

    def _review_cache_valid_locked(self):
        epoch = self._review_cache_epoch
        if (epoch is None or self._review_cache_tid != threading.get_ident()
                or self.closed or self.db.in_transaction or epoch[1] != self.db.total_changes
                or epoch[2] != self._local_write_seq):
            return False
        self._review_reads_epoch = self._review_cache_epoch = self._review_epoch_locked()
        return True

    def register_rollback_hook(self, fn):
        """在外层 SQLite 写事务内登记回滚恢复回调（回滚后按 LIFO 执行）。"""
        with self.lock:
            if self.db.in_transaction:
                self._txn_rollback_hooks.append(fn)

    def register_commit_hook(self, fn):
        """在外层 Store.transaction() 内登记提交后对账回调（COMMIT 完成后执行）。"""
        with self.lock:
            if self._in_store_txn and self.db.in_transaction:
                self._txn_commit_hooks.append(fn)

    def _flush_deferred_events(self, events, *, preset_ro=False) -> bool:
        """将快照期间暂存的审计事件落库；预设只读文件库仅走独立可写连接（绝不改原连接 query_only），失败返回 False 供后续重试。"""
        if not events or self.closed:
            return True
        if preset_ro:
            if self._path != ':memory:':
                try:
                    conn = sqlite3.connect(self._path, isolation_level=None, timeout=0.5)
                    try:
                        conn.execute('BEGIN IMMEDIATE')
                        for kind, value, cid in events:
                            conn.execute(
                                'INSERT INTO events(at,cid,kind,value) VALUES (?,?,?,?)',
                                (time.time(), cid, kind, encode(value or {})),
                            )
                        conn.execute('COMMIT')
                        return True
                    except Exception:
                        if conn.in_transaction:
                            conn.execute('ROLLBACK')
                        return False
                    finally:
                        conn.close()
                except Exception:
                    return False
            # 仅内存库（无独立连接可用）且当前无活跃事务时使用受保护 PRAGMA 短切，并以单事务原子写入避免半写重放。
            if self.db.in_transaction:
                return False
            self._invalidate_review_on_write_locked()
            try:
                self.db.execute('PRAGMA query_only=OFF')
                self.db.execute('BEGIN IMMEDIATE')
                for kind, value, cid in events:
                    self.db.execute(
                        'INSERT INTO events(at,cid,kind,value) VALUES (?,?,?,?)',
                        (time.time(), cid, kind, encode(value or {})),
                    )
                self.db.execute('COMMIT')
                return True
            except Exception:
                if self.db.in_transaction:
                    try:
                        self.db.execute('ROLLBACK')
                    except Exception:
                        pass
                return False
            finally:
                try:
                    self.db.execute('PRAGMA query_only=ON')
                except Exception:
                    pass
        if self.db.in_transaction:
            return False
        self._invalidate_review_on_write_locked()
        try:
            self.db.execute('BEGIN IMMEDIATE')
            for kind, value, cid in events:
                self.db.execute(
                    'INSERT INTO events(at,cid,kind,value) VALUES (?,?,?,?)',
                    (time.time(), cid, kind, encode(value or {})),
                )
            self.db.execute('COMMIT')
            return True
        except Exception:
            if self.db.in_transaction:
                try:
                    self.db.execute('ROLLBACK')
                except Exception:
                    pass
            return False

    def _drain_pending_audit_events(self):
        """在原生事务结束或文件库写锁释放后自动补写暂存的审计告警。"""
        with self.lock:
            if (self.closed or self._draining_audit_events
                    or self._read_snapshot_depth > 0 or not self._pending_audit_events):
                return
            self._draining_audit_events = True
            try:
                remaining = []
                in_tx = self.db.in_transaction
                for batch, preset_ro in self._pending_audit_events:
                    if in_tx and not (preset_ro and self._path != ':memory:'):
                        remaining.append((batch, preset_ro))
                        continue
                    if not self._flush_deferred_events(batch, preset_ro=preset_ro):
                        remaining.append((batch, preset_ro))
                self._pending_audit_events = remaining
            finally:
                self._draining_audit_events = False

    @contextmanager
    def read_snapshot(self):
        """开启单个 SQLite 只读 MVCC 快照（BEGIN 即登记事务归属、嵌套事务写保护、恢复 PRAGMA、按外层结束方式落库延后告警）。"""
        with self.lock:
            if self.closed:
                yield False
                return
            if self._read_snapshot_depth > 0:
                self._read_snapshot_depth += 1
                try:
                    yield False
                finally:
                    self._read_snapshot_depth -= 1
                return
            self._drain_pending_audit_events()
            prev_qo = bool(self.db.execute('PRAGMA query_only').fetchone()[0])
            in_outer_tx = self.db.in_transaction
            self._read_snapshot_depth += 1
            deferred = []
            self._deferred_snapshot_events = deferred
            changed_qo = False
            try:
                if not prev_qo:
                    self.db.execute('PRAGMA query_only=ON')
                    changed_qo = True
                if not in_outer_tx:
                    self.db.execute('BEGIN')
                    # BEGIN 一旦成功立即标记事务归属，确保紧随其后的首条 SELECT 失败也必触发 ROLLBACK。
                    self._read_snap_owns_tx = True
                    # DEFERRED BEGIN 在首条 SELECT 才固定 WAL 读水位，这里立即锚定快照。
                    self.db.execute("SELECT coalesce((SELECT rev FROM table_revision WHERE name='orders'), 0)").fetchone()
                    self._read_snap_start_changes = self.db.total_changes
                yield not in_outer_tx
            finally:
                self._read_snapshot_depth -= 1
                self._deferred_snapshot_events = None
                owns_tx = self._read_snap_owns_tx
                self._read_snap_owns_tx = False
                try:
                    if owns_tx and self.db.in_transaction:
                        self.db.execute('ROLLBACK')
                finally:
                    if changed_qo:
                        self.db.execute('PRAGMA query_only=OFF')
                if deferred:
                    if self._in_store_txn:
                        # 处于 Store.transaction() 内时统一排队至最外层 COMMIT/ROLLBACK 完成后落库。
                        self._txn_post_exit_events.append((list(deferred), prev_qo))
                    elif self.db.in_transaction:
                        # 处于外部原生 BEGIN IMMEDIATE 事务内时保留至原生事务结束后落库（绝不随原生回滚丢失）。
                        self._pending_audit_events.append((list(deferred), prev_qo))
                    elif not self._flush_deferred_events(deferred, preset_ro=prev_qo):
                        self._pending_audit_events.append((list(deferred), prev_qo))
                if not self.db.in_transaction and not self._in_store_txn:
                    self._drain_pending_audit_events()

    def defer_event(self, kind, value=None, cid=None):
        """若当前处于只读快照内则暂存审计告警并在退出快照后立即落库，否则直接写入。"""
        with self.lock:
            if self._read_snapshot_depth > 0 and self._deferred_snapshot_events is not None:
                self._deferred_snapshot_events.append((kind, value, cid))
                return
        self.event(kind, value, cid)

    @contextmanager
    def transaction(self):
        lock = self.lock
        with self._floor_delivery(), (self._nonblocking_transaction_lock() if isinstance(lock, _DeadlineLock) else lock):
            if self._read_snapshot_depth > 0:
                raise RuntimeError('write_inside_read_snapshot')
            # Nested journal writes participate in the outer atomic batch. The
            # RLock prevents another thread from borrowing this transaction.
            self._invalidate_review_on_write_locked()
            if self.db.in_transaction:
                yield
                return
            self._txn_baseline_dirty = False
            self._txn_meta_dirty = set()
            self._txn_start_changes = self.db.total_changes
            self._txn_rollback_hooks = []
            self._txn_commit_hooks = []
            self._txn_post_exit_events = []
            self._txn_floor_keys = set()
            self.db.execute('BEGIN IMMEDIATE')
            self._in_store_txn = True
            committed = False
            try:
                yield
                self.db.execute('COMMIT')
                committed = True
            except BaseException:
                self._invalidate_review_on_write_locked()
                self._ro_cache.clear()
                self._ro_frozen_cache.clear()
                rb_cause = (
                    'rollback_baseline_dirty' if self._txn_baseline_dirty else
                    'rollback_other_dirty' if self.db.total_changes != self._txn_start_changes else
                    'rollback_empty'
                )
                _clear_window_proofs(self._no_future_after, cause=rb_cause)
                self._inst_cd_cache = None
                self._inst_cd_active_cache = None
                if self.db.in_transaction:
                    self.db.execute('ROLLBACK')
                hooks = list(self._txn_rollback_hooks)
                self._txn_rollback_hooks = []
                for hook in reversed(hooks):
                    try:
                        hook()
                    except Exception:
                        pass
                raise
            finally:
                self._in_store_txn = False
                self._txn_baseline_dirty = False
                self._txn_meta_dirty = set()
                self._txn_rollback_hooks = []
                commit_hooks = list(self._txn_commit_hooks)
                self._txn_commit_hooks = []
                post_events = list(self._txn_post_exit_events)
                self._txn_post_exit_events = []
                floor_keys, self._txn_floor_keys = self._txn_floor_keys, set()
                if committed:
                    self._queue_floor_changes_locked(floor_keys)
                    for hook in commit_hooks:
                        try:
                            hook()
                        except Exception:
                            pass
                for batch, batch_preset_ro in post_events:
                    if not self._flush_deferred_events(batch, preset_ro=batch_preset_ro):
                        self._pending_audit_events.append((batch, batch_preset_ro))
                self._drain_pending_audit_events()

    def _read_projection(self, key, project):
        with self.lock:
            in_txn = self.db.in_transaction
            cache_key = (key, project)
            review = self._review_cache_valid_locked()
            if review and cache_key in self._review_reads:
                return self._review_reads[cache_key]
            if not in_txn or key not in self._txn_meta_dirty:
                rev_row = self.db.execute('SELECT rev FROM meta_revision WHERE key=?', (key,)).fetchone()
                version = rev_row[0] if rev_row else 0
                cached = self._ro_cache.get((key, project))
                if cached is not None and cached[0] == version:
                    if review:
                        self._review_reads[cache_key] = cached[1]
                    return cached[1]
            if not in_txn:
                row = self.db.execute(
                    'SELECT (SELECT value FROM meta WHERE key=?),'
                    ' coalesce((SELECT rev FROM meta_revision WHERE key=?), 0)',
                    (key, key),
                ).fetchone()
                raw, version = row[0], row[1]
                obj = json.loads(raw) if raw is not None else None
                result = project(obj if isinstance(obj, dict) else {})
                self._ro_cache[key, project] = (version, result)
                if review:
                    self._review_reads[cache_key] = result
                return result
            row = self.db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
            obj = json.loads(row[0]) if row else None
            return project(obj if isinstance(obj, dict) else {})

    @staticmethod
    def _at_field(obj):
        return obj.get('at')

    def meta_at(self, key):
        return deepcopy(self._read_projection(key, self._at_field))

    def mapping_snapshot(self):
        stamp, instruments, by_base = self._read_projection('mapping', _mapping_indexes)
        return deepcopy(stamp), instruments, by_base

    def external_catalog_index(self):
        stamp, by_symbol = self._read_projection('external_catalog', _catalog_index)
        return deepcopy(stamp), by_symbol

    def universe_decisions_snapshot(self):
        return self._read_projection('universe_decisions', _decisions_index)

    def symbol_mappings_snapshot(self):
        return self._read_projection('symbol_mappings', _symbol_mappings_index)

    def _orders_rev_locked(self):
        return self.db.execute(
            "SELECT coalesce((SELECT rev FROM table_revision WHERE name='orders'), 0)"
        ).fetchone()[0]

    def orders_version(self):
        """返回基于 orders 表触发器的精确只读缓存版本；处于已写入未提交事务或已关闭时返回 None。"""
        with self.lock:
            if (self.closed or (self.db.in_transaction
                                and not self._in_clean_read_snapshot()
                                and not self._in_clean_prewrite_txn())):
                return None
            return self._table_version_locked('orders')

    def _table_version_locked(self, name):
        if self._review_cache_valid_locked():
            versions = self._orders_pairs_versions_locked(review=True)
            return versions[0] if name == 'orders' else versions[1]
        if name == 'orders':
            return self._orders_rev_locked()
        row = self.db.execute('SELECT rev FROM table_revision WHERE name=?', (name,)).fetchone()
        return row[0] if row else 0

    def _orders_pairs_versions_locked(self, review):
        # Screening asks for both revisions. One statement verifies them at
        # the same instant even if an independent connection is writing.
        key = ('table_revision', 'orders+pairs')
        if review and key in self._review_reads:
            return self._review_reads[key]
        versions = tuple(self.db.execute(
            "SELECT coalesce((SELECT rev FROM table_revision WHERE name='orders'), 0),"
            " coalesce((SELECT rev FROM table_revision WHERE name='pairs'), 0)"
        ).fetchone())
        if review:
            self._review_reads[key] = versions
        return versions

    def orders_pairs_version(self):
        """返回基于 orders+pairs 表触发器的联合精确只读缓存版本；处于已写入未提交事务或已关闭时返回 None。"""
        with self.lock:
            if (self.closed or (self.db.in_transaction
                                and not self._in_clean_read_snapshot()
                                and not self._in_clean_prewrite_txn())):
                return None
            return self._orders_pairs_versions_locked(self._review_cache_valid_locked())

    def meta_with_revision(self, key, default=None):
        """基于 meta_revision 触发器的只读缓存读；写事务内或 store.meta 被类级/实例级 hook 时始终直读并返回 rev=None。"""
        if key in PUBLIC_KEYS:
            return None, self.read_public(key, default)
        if not method_unhooked(self, 'meta', _ORIG_STORE_META):
            return None, self.meta(key, default)
        version, value, _ = self._read_meta_revision(key, None, default)
        return version, value

    def meta_if_changed(self, key, known_rev, default=None):
        """Return a detached value only when the caller's revision is obsolete."""
        if key in PUBLIC_KEYS or not method_unhooked(self, 'meta', _ORIG_STORE_META):
            return None, self.meta(key, default), True
        return self._read_meta_revision(key, known_rev, default)

    def _read_meta_revision(self, key, known_rev, default, *, copy_value=True):
        with self.lock:
            in_ro_snap = self._in_clean_read_snapshot()
            if self.db.in_transaction and not in_ro_snap:
                row = self.db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
                val = json.loads(row[0]) if row else default
                if not copy_value and row and val is not None and type(val) not in _IMMUTABLE_SCALAR_TYPES:
                    frozen = freeze_json_strict(val)
                    if frozen is not None:
                        val = frozen
                return None, val, True
            cache_key = (key, _RAW_META_CACHE)
            review = (self._review_cache_valid_locked()
                      and method_unhooked(self, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION))
            if review and cache_key in self._review_reads:
                version = self._review_reads[cache_key]
            else:
                probe = self.db.execute(
                    'SELECT coalesce((SELECT rev FROM meta_revision WHERE key=?), 0),'
                    ' (SELECT 1 FROM meta WHERE key=?)',
                    (key, key),
                ).fetchone()
                version = (probe[0], probe[1] is not None)
                if review:
                    self._review_reads[cache_key] = version
            if version == known_rev:
                return version, None, False
            cached = self._ro_cache.get(cache_key)
            if cached is not None and cached[0] == version:
                val = cached[1]
            else:
                row = self.db.execute(
                    'SELECT (SELECT value FROM meta WHERE key=?),'
                    ' coalesce((SELECT rev FROM meta_revision WHERE key=?), 0)',
                    (key, key),
                ).fetchone()
                raw, rev_num = row[0], row[1]
                version = (rev_num, raw is not None)
                if review:
                    self._review_reads[cache_key] = version
                if version == known_rev:
                    return version, None, False
                val = _META_MISSING if raw is None else json.loads(raw)
                if not in_ro_snap or cached is None or version[0] > cached[0][0]:
                    self._ro_cache[cache_key] = (version, val)
            if val is _META_MISSING:
                return version, default, True
            if val is None or type(val) in _IMMUTABLE_SCALAR_TYPES:
                return version, val, True
            if not copy_value:
                cached_view = self._ro_frozen_cache.get(cache_key)
                if cached_view is not None and cached_view[0] == version:
                    return version, cached_view[1], True
                frozen = freeze_json_strict(val)
                if frozen is not None:
                    if not in_ro_snap or cached_view is None or version[0] > cached_view[0][0]:
                        self._ro_frozen_cache[cache_key] = (version, frozen)
                    return version, frozen, True
            return version, deepcopy(val), True

    def cached_meta(self, key, default=None):
        return self.meta_with_revision(key, default)[1]

    def meta_readonly(self, key, default=None):
        """Borrow a cached value for internal readers that never mutate it."""
        if (os.environ.get('CROSSEX_OPTW_P2_FAST_REVIEW', '1') != '0'
                and key not in PUBLIC_KEYS
                and method_unhooked(self, 'meta', _ORIG_STORE_META)
                and method_unhooked(self, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION)
                and method_unhooked(self, 'cached_meta', _ORIG_STORE_CACHED_META)):
            return self._read_meta_revision(key, None, default, copy_value=False)[1]
        return self.cached_meta(key, default)

    @staticmethod
    def _manual_request(row):
        if row is None:
            return None
        return dict(row, plan=json.loads(row['plan_json']),
                    result=json.loads(row['result_json']) if row['result_json'] is not None else None)

    def get_manual_open_request(self, request_id):
        with self.lock:
            return self._manual_request(self.db.execute(
                'SELECT * FROM manual_open_requests WHERE request_id=?', (request_id,)).fetchone())

    def insert_manual_open_request(self, record):
        data = dict(result_json=None, error_code=None, revision=0)
        data.update(record)
        for key in ('plan', 'result'):
            if key in record and record[key] is not None:
                data[key + '_json'] = json.dumps(record[key], allow_nan=False, separators=(',', ':'))
        with self.transaction():
            self.db.execute("""
                INSERT INTO manual_open_requests (
                    request_id, body_sha256, preflight_id, quote_hash, pair_id, actor_scope_hash,
                    session_binding_hash, boot_id, state, revision, plan_json, result_json, error_code,
                    reason, created_ms, accepted_ms, start_deadline_ms, updated_ms)
                VALUES (:request_id,:body_sha256,:preflight_id,:quote_hash,:pair_id,:actor_scope_hash,
                    :session_binding_hash,:boot_id,:state,:revision,:plan_json,:result_json,:error_code,
                    :reason,:created_ms,:accepted_ms,:start_deadline_ms,:updated_ms)
            """, data)
            if data['state'] in _ACTIVE_MANUAL_STATES:
                self.set_meta('manual_open_active', True)
            return self.get_manual_open_request(data['request_id'])

    def cas_manual_open_request(self, request_id, expected_revision, *, state, updated_ms,
                                result=None, error_code=None, extra_fields=None):
        extra = dict(extra_fields or {})
        if extra.keys() - {'start_deadline_ms', 'plan_json', 'result_json'}:
            raise ValueError('invalid_request_fields')
        if result is not None:
            extra['result_json'] = json.dumps(result, allow_nan=False, separators=(',', ':'))
        fields = dict(state=state, updated_ms=updated_ms, error_code=error_code, **extra)
        assignments = ', '.join(f'{key}=?' for key in fields)
        with self.transaction():
            changed = self.db.execute(
                f'UPDATE manual_open_requests SET {assignments}, revision=revision+1 '
                'WHERE request_id=? AND revision=?',
                (*fields.values(), request_id, expected_revision)).rowcount == 1
            if changed:
                active = state in _ACTIVE_MANUAL_STATES or self._has_active_manual_request()
                if self.meta('manual_open_active') != active:
                    self.set_meta('manual_open_active', active)
            return changed

    def _has_active_manual_request(self):
        placeholders = ','.join('?' for _ in _ACTIVE_MANUAL_STATES)
        return self.db.execute(
            f'SELECT 1 FROM manual_open_requests WHERE state IN ({placeholders}) LIMIT 1',
            _ACTIVE_MANUAL_STATES).fetchone() is not None

    def active_manual_open_requests(self, states=_ACTIVE_MANUAL_STATES):
        states = tuple(states)
        with self.lock:
            placeholders = ','.join('?' for _ in states)
            return [self._manual_request(row) for row in self.db.execute(
                f'SELECT * FROM manual_open_requests WHERE state IN ({placeholders}) '
                'ORDER BY accepted_ms, request_id', states)]

    # Admission only. Never publish these contracts to the ownership journal.
    def get_open_slot(self):
        return self.meta('open_slot')

    def set_open_slot(self, slot):
        if not slot.get('owner_pair_id'):
            raise ValueError('invalid_open_slot')
        with self.transaction():
            current = self.get_open_slot()
            if current is not None and current != slot:
                raise ValueError('opening_in_progress')
            self.set_meta('open_slot', slot)

    def release_open_slot(self, owner_pair_id=None):
        with self.transaction():
            slot = self.get_open_slot()
            if slot is None or (owner_pair_id is not None and slot['owner_pair_id'] != owner_pair_id):
                return False
            self.set_meta('open_slot', None)
            return True

    def next_open_generation(self):
        with self.transaction():
            generation = self.meta('open_generation', 0) + 1
            self.set_meta('open_generation', generation)
            return generation

    def meta(self, key, default=None):
        if key in PUBLIC_KEYS:
            return self.read_public(key,default)
        with self.lock:
            row = self.db.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone()
            return json.loads(row[0]) if row else default

    def set_meta(self, key, value):
        if key in PUBLIC_KEYS:
            with self._floor_delivery(), self.lock:
                if self._read_snapshot_depth > 0:
                    raise RuntimeError('write_inside_read_snapshot')
                if self.db.in_transaction:
                    return self.write_public(key,value)
                with self.transaction():
                    return self.write_public(key,value)
        with self._floor_delivery(), self.lock:
            self._set_meta_locked(key, value)

    def _set_meta_locked(self, key, value, *, outside_window=False):
        if self._read_snapshot_depth > 0:
            raise RuntimeError('write_inside_read_snapshot')
        if self.db.in_transaction:
            self._txn_meta_dirty.add(key)
        self._invalidate_review_on_write_locked()
        self.db.execute('INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,encode(value)))
        if key == 'runtime_config' or (key == 'baseline_samples_pruned_before' and not outside_window):
            self._record_floor_changes_locked({None})
        for cache_key in [entry for entry in self._ro_cache if entry[0] == key]:
            del self._ro_cache[cache_key]

    def write_public(self, key, value):
        with self._floor_delivery(), self.lock:
            self._invalidate_review_on_write_locked()
            if key == 'baseline_status':
                with self.transaction():
                    super().write_public(key, value)
                    self._record_floor_changes_locked({None})
            else:
                super().write_public(key, value)

    def replace_public_rows(self, table, columns, key_count, rows):
        with self._floor_delivery(), self.lock:
            self._invalidate_review_on_write_locked()
            return super().replace_public_rows(table, columns, key_count, rows)

    def save_baseline_state(self, state):
        try:
            super().save_baseline_state(state)
        finally:
            with self._floor_delivery(), self.lock:
                self._invalidate_review_on_write_locked()

    def save_baseline_states(self, states, *, _encoded=False):
        try:
            if _encoded:
                super().save_baseline_states(states, _encoded=True)
            else:
                super().save_baseline_states(states)
        finally:
            with self._floor_delivery(), self.lock:
                self._invalidate_review_on_write_locked()

    def assert_startable(self):
        if self.meta('state') == 'HALTED':
            raise ValueError('HALTED_manual_clear_required')

    def event(self, kind, value=None, cid=None):
        with self.lock:
            if self._read_snapshot_depth > 0:
                raise RuntimeError('write_inside_read_snapshot')
            self._drain_pending_audit_events()
            self._invalidate_review_on_write_locked()
            self.db.execute('INSERT INTO events(at,cid,kind,value) VALUES (?,?,?,?)',
                            (time.time(), cid, kind, encode(value or {})))

    def events(self):
        with self.lock:
            self._drain_pending_audit_events()
            return [dict(r) for r in self.db.execute('SELECT * FROM events ORDER BY id')]

    def order_events(self, cid):
        with self.lock:
            self._drain_pending_audit_events()
            return [dict(r) for r in self.db.execute('SELECT * FROM events WHERE cid=? ORDER BY id',(cid,))]

    def order(self, cid):
        with self.lock:
            row = self.db.execute('SELECT value FROM orders WHERE cid=?',(cid,)).fetchone()
            return _safe_json_loads(row[0]) if row else None

    def raw_order(self, cid):
        with self.lock:
            row = self.db.execute('SELECT value FROM orders WHERE cid=?', (cid,)).fetchone()
            return row[0] if row else None

    def _inst_cd_ver_locked(self):
        row = self.db.execute(
            "SELECT coalesce((SELECT rev FROM meta_revision WHERE key='instrument_cooldowns'), 0),"
            " coalesce((SELECT rev FROM table_revision WHERE name='orders'), 0)"
            " - coalesce((SELECT rev FROM table_revision WHERE name='orders_harmless'), 0)"
        ).fetchone()
        return (row[0], row[1])

    @staticmethod
    def _inst_cd_fetch_raw(conn):
        meta_row = conn.execute("SELECT value FROM meta WHERE key='instrument_cooldowns'").fetchone()
        raw_meta = meta_row[0] if meta_row is not None else None
        rows = tuple((row[0], row[1]) for row in conn.execute("SELECT cid, value FROM orders ORDER BY cid").fetchall())
        return raw_meta, rows

    @staticmethod
    def _digest_cell(h, val):
        if val is None:
            h.update(b'N')
        elif isinstance(val, str):
            b = val.encode('utf-8', 'surrogatepass')
            h.update(b'S' + len(b).to_bytes(8, 'big') + b)
        elif isinstance(val, (bytes, bytearray, memoryview)):
            b = bytes(val)
            h.update(b'B' + len(b).to_bytes(8, 'big') + b)
        else:
            b = repr(val).encode('utf-8', 'surrogatepass')
            h.update(b'O' + len(b).to_bytes(8, 'big') + b)

    @classmethod
    def _inst_cd_snapshot_digest(cls, raw_meta, raw_rows):
        h = hashlib.sha256()
        cls._digest_cell(h, raw_meta)
        for cid, val in raw_rows:
            cls._digest_cell(h, cid)
            cls._digest_cell(h, val)
        return h.digest()

    @staticmethod
    def _inst_cd_order_is_safe_shape(order, row_cid=None):
        if not isinstance(order, dict):
            return False
        cid = order.get('cid')
        if not isinstance(cid, str) or not cid.strip():
            return False
        if row_cid is not None and cid != row_cid:
            return False
        state = order.get('state')
        if not isinstance(state, str) or state not in ('INTENT', 'SENT', 'ACK', 'UNKNOWN', 'UNSENT', 'SHADOW', 'TERMINAL'):
            return False
        if 'rejected' in order and order['rejected'] is not False:
            return False
        if state == 'TERMINAL' and order.get('reduce_only') is not True:
            if order.get('rejected') is not False or _parse_order_filled(order) is None:
                return False
        return True

    def _inst_cd_order_harmless(self, order):
        """写前只读校验当前缓存属于主库最新版本且该订单写入绝不改变冷却派生结果；任一不满足或异常返回 False 以触发安全失效。"""
        try:
            cache = self._inst_cd_cache
            if cache is None or not self._inst_cd_order_is_safe_shape(order):
                return False
            cid = order.get('cid')
            if not isinstance(cid, str) or cid in cache[3]:
                return False
            return self._inst_cd_ver_locked() == cache[0]
        except Exception:
            return False

    @staticmethod
    def _clone_cooldown_table(result):
        if result is False:
            return False
        return {k: dict(v) if isinstance(v, dict) else v for k, v in result.items()}

    @staticmethod
    def _build_sorted_cooldown_entries(result):
        """按到期时间降序预排冷却项，使活跃集裁剪严格 O(活跃数)，不再随历史过期数增长。"""
        if not isinstance(result, dict):
            return ()
        items = []
        for key, entry in result.items():
            if not _valid_market_key(key):
                return None
            until = _entry_until_or_corrupt(entry)
            items.append((float('inf') if until is None else until, key, entry))
        items.sort(key=lambda item: item[0], reverse=True)
        return tuple(items)

    def _resolve_instrument_cooldowns(self, *, allow_replay=True, allow_in_txn_replay=True, max_attempts=3):
        """内部共享单合约冷却读取器：命中缓存零拷贝，事务内或禁重放未命中立即 fail-closed，锁外用严格 JSON 解析全量校验订单。"""
        try:
            for _ in range(max_attempts):
                with self.lock:
                    if self.closed:
                        return False
                    in_txn = self.db.in_transaction
                    cache = self._inst_cd_cache
                    ver_before = self._inst_cd_ver_locked()
                    if cache is not None and cache[0] == ver_before:
                        return cache[2]
                    if not allow_replay or (in_txn and not allow_in_txn_replay):
                        return False
                    use_ro = (not in_txn) and (self._baseline_path is not None)
                    if not use_ro:
                        raw_meta, raw_rows = self._inst_cd_fetch_raw(self.db)
                    else:
                        raw_meta = raw_rows = None

                if use_ro:
                    conn = sqlite3.connect(
                        self._baseline_path.as_uri() + '?mode=ro',
                        uri=True, isolation_level=None, timeout=1.0,
                    )
                    try:
                        conn.execute('PRAGMA query_only=ON')
                        conn.execute('PRAGMA cache_size=-4096')
                        conn.execute('PRAGMA busy_timeout=1000')
                        conn.execute('BEGIN')
                        try:
                            raw_meta, raw_rows = self._inst_cd_fetch_raw(conn)
                        finally:
                            if conn.in_transaction:
                                conn.execute('ROLLBACK')
                    finally:
                        conn.close()

                # 锁外摘要比对：仅当 orders 或 meta 人工表确实变化时才执行严格 JSON 解码与全量重放；
                # 确定性数据/JSON 损坏（如重复键、语法错、过深递归）按 False 缓存至当前版本，防止协调器每轮反复重扫损坏历史。
                snap_digest = self._inst_cd_snapshot_digest(raw_meta, raw_rows)
                if cache is not None and cache[1] == snap_digest:
                    result = cache[2]
                    tracked_cids = cache[3]
                    sorted_entries = cache[4]
                else:
                    try:
                        manual = INSTRUMENT_COOLDOWN_MISSING if raw_meta is None else _strict_json_loads(raw_meta)
                        decoded = [(cid, _strict_json_loads(val)) for cid, val in raw_rows]
                        result = derive_instrument_cooldowns(decoded, manual_override=manual)
                        sorted_entries = self._build_sorted_cooldown_entries(result)
                        if sorted_entries is None:
                            result = False
                            sorted_entries = ()
                        tracked_cids = frozenset(
                            cid for cid, order in decoded if not self._inst_cd_order_is_safe_shape(order, cid)
                        )
                    except (ValueError, TypeError, RecursionError):
                        result = False
                        sorted_entries = ()
                        tracked_cids = frozenset(cid for cid, _ in raw_rows)

                if in_txn:
                    return result
                with self.lock:
                    if self.closed:
                        return False
                    if not self.db.in_transaction and self._inst_cd_ver_locked() == ver_before:
                        self._inst_cd_cache = (ver_before, snap_digest, result, tracked_cids, sorted_entries)
                        self._inst_cd_active_cache = None
                        return result
            return False
        except Exception:
            try:
                with self.lock:
                    self._inst_cd_cache = None
                    self._inst_cd_active_cache = None
            except Exception:
                pass
            return False

    def _active_cooldown_bundle(self, now, *, allow_replay=True, max_attempts=1):
        """内部 O(活跃数) 活跃冷却快照：版本与 [cached_at, next_expiry) 命中时零遍历；到期时沿降序表早停切片，版本冲突一律 fail-closed 不返旧集。"""
        now_f = _finite_nonneg_float(now)
        if now_f is None:
            return False, None
        try:
            for _ in range(max_attempts):
                with self.lock:
                    if self.closed:
                        return False, None
                    in_txn = self.db.in_transaction
                    cache = self._inst_cd_cache
                    active_cache = self._inst_cd_active_cache
                    ver = self._inst_cd_ver_locked()
                    if cache is not None and cache[0] == ver:
                        if cache[2] is False:
                            return False, None
                        if (not in_txn and active_cache is not None and active_cache[0] == ver
                                and active_cache[1] <= now_f < active_cache[2]):
                            return active_cache[3], active_cache[4]
                        snap_ver, sorted_entries = cache[0], cache[4]
                    else:
                        snap_ver = sorted_entries = None

                if sorted_entries is None:
                    if not allow_replay or in_txn:
                        return False, None
                    res = self._resolve_instrument_cooldowns(
                        allow_replay=True, allow_in_txn_replay=False, max_attempts=1,
                    )
                    if not isinstance(res, dict):
                        return False, None
                    with self.lock:
                        if self.closed or self.db.in_transaction:
                            return False, None
                        cache = self._inst_cd_cache
                        ver = self._inst_cd_ver_locked()
                        if cache is None or cache[0] != ver or not isinstance(cache[2], dict):
                            continue
                        snap_ver, sorted_entries = cache[0], cache[4]

                active_dict = {}
                next_expiry = float('inf')
                for until_key, key, entry in sorted_entries:
                    if until_key <= now_f:
                        break
                    active_dict[key] = entry
                    if math.isfinite(until_key):
                        next_expiry = until_key
                frozen = frozenset(active_dict)
                with self.lock:
                    if self.closed:
                        return False, None
                    cur_in_txn = self.db.in_transaction
                    if (self._inst_cd_cache is not None
                            and self._inst_cd_cache[0] == snap_ver
                            and self._inst_cd_ver_locked() == snap_ver):
                        if not cur_in_txn:
                            self._inst_cd_active_cache = (snap_ver, now_f, next_expiry, active_dict, frozen)
                        return active_dict, frozen
                if not allow_replay or in_txn:
                    return False, None
            return False, None
        except Exception:
            return False, None

    def active_instrument_cooldown_keys(self, now, *, allow_replay=True, max_attempts=1):
        """O(1) 活跃冷却键查询：版本未变且未跨过下次到期时间时直接返回缓存 frozenset（零拷贝、零遍历过期历史）；异常或损坏返回 None。"""
        _, frozen = self._active_cooldown_bundle(now, allow_replay=allow_replay, max_attempts=max_attempts)
        return frozen

    def active_instrument_cooldowns_snapshot(self, now, *, allow_replay=True, max_attempts=1):
        """仅返回当前仍处于活跃期的冷却表浅拷贝与键集合（复杂度 O(活跃数)，不随过期历史增长）；损坏/未命中返回 (False, None)。"""
        active_dict, frozen = self._active_cooldown_bundle(now, allow_replay=allow_replay, max_attempts=max_attempts)
        if active_dict is False or frozen is None:
            return False, None
        return self._clone_cooldown_table(active_dict), frozen

    def is_instrument_cooldown_blocked(self, market_keys, now, *, allow_replay=True):
        """O(1) 零拷贝判定指定市场键是否命中单合约冷却或 fail-closed；在写事务或禁重放上下文未命中缓存时立即 fail-closed，绝不持执行锁全量重放。"""
        result = self._resolve_instrument_cooldowns(allow_replay=allow_replay, allow_in_txn_replay=False)
        if result is False:
            return True
        for mk in market_keys:
            if instrument_cooldown_active(result, mk, now):
                return True
        return False

    def instrument_cooldowns(self, *, allow_replay=True, max_attempts=3):
        """以 orders 终态拒单为单一事实源只读派生单合约冷却表（O(1) 版本检测 + 锁外 WAL 快照/严格 JSON 解码重放）；任何异常或持续版本冲突 fail-closed 返回 False。"""
        return self._clone_cooldown_table(self._resolve_instrument_cooldowns(
            allow_replay=allow_replay, allow_in_txn_replay=allow_replay, max_attempts=max_attempts,
        ))

    def save_order(self, order, kind=None):
        with self.transaction():
            encoded = encode(order)
            harmless = self._inst_cd_order_harmless(order)
            rev_before = self._orders_rev_locked() if harmless else None
            self.db.execute('INSERT INTO orders VALUES (?,?) ON CONFLICT(cid) DO UPDATE SET value=excluded.value',
                            (order['cid'], encoded))
            if harmless and self._orders_rev_locked() == rev_before + 1:
                # 抵扣量落库参与 SQLite 事务与 SAVEPOINT 回滚，绝不与 table_revision('orders') 脱节。
                self.db.execute(
                    "INSERT INTO table_revision(name,rev) VALUES ('orders_harmless',1) "
                    "ON CONFLICT(name) DO UPDATE SET rev=rev+1"
                )
            if kind:
                self.event(kind, order, order['cid'])

    def save_orders(self, orders, kind=None):
        """Both records and their audit events commit or roll back together."""
        with self.transaction():
            for order in orders:
                self.save_order(order, kind)

    def exposure_rows(self, decode):
        return self._pages('orders', "coalesce(json_extract(value,'$.state'),'') NOT IN ('SHADOW','UNSENT')",
                           (), 128, decode)

    def _pages(self, table, where, params, page_size, decode=None, *, active_pairs=False):
        if decode is None:
            decode = _safe_json_loads
        if table not in ('orders', 'pairs') or not 1 <= page_size <= 512:
            raise ValueError('invalid_journal_page')
        after = 0
        with self.lock:
            ceiling = self.db.execute('SELECT coalesce(max(rowid),0) FROM '+table).fetchone()[0]
        source = table + (' INDEXED BY pairs_open' if active_pairs else '')
        while after < ceiling:
            with self.lock:
                rows = self.db.execute('SELECT rowid,value FROM '+source+
                    ' WHERE rowid > ? AND rowid <= ? AND '+where+' ORDER BY rowid LIMIT ?',
                    [after, ceiling, *params, page_size]).fetchall()
            if not rows:
                return
            after = rows[-1][0]
            # Decode one record at a time, outside the writer lock. A changing
            # filter cannot shift an OFFSET and silently skip recovery records.
            for row in rows:
                yield decode(row[1])

    def iter_orders(self, *, pair_id=None, states=None, exclude_states=(), sent_since=None,
                    accounting_pending=None, reduce_only=None, page_size=128):
        terms, params = [], []
        if pair_id is not None:
            terms.append("json_extract(value,'$.pair_id')=?")
            params.append(pair_id)
        for values, negative in ((states, False), (exclude_states, True)):
            if values is not None and (values or not negative):
                field = "coalesce(json_extract(value,'$.state'),'')" if negative else "json_extract(value,'$.state')"
                terms.append(field+' '+('NOT IN' if negative else 'IN')+
                             '('+','.join('?' for _ in values)+')')
                params.extend(values)
        if sent_since is not None:
            terms.append("coalesce(json_extract(value,'$.sent_ms'),json_extract(value,'$.sent_persisted_ms'),0)>=?")
            params.append(sent_since)
        for field, value in (('accounting_pending', accounting_pending), ('reduce_only', reduce_only)):
            if value is not None:
                terms.append("coalesce(json_extract(value,'$."+field+"'),0)=?")
                params.append(int(value))
        where = ' AND '.join(terms) or '1'
        if (pair_id is None and isinstance(states, (tuple, list, set, frozenset))
                and not exclude_states and sent_since is None and accounting_pending is None
                and reduce_only is None and 1 <= page_size <= 512
                and method_unhooked(self, 'iter_orders', _ORIG_STORE_ITER_ORDERS)
                and method_unhooked(self, '_pages', _ORIG_STORE_PAGES)):
            state_set = frozenset(states)
            if state_set == NONTERMINAL or state_set == NONTERMINAL | {'INTENT'}:
                with self.lock:
                    if not self.db.in_transaction:
                        version = self._table_version_locked('orders')
                        cache_key = (_TABLE_CACHE, state_set)
                        cached = self._ro_cache.get(cache_key)
                        if cached is None or cached[0] != version:
                            exists = self.db.execute('SELECT 1 FROM orders WHERE ' + where + ' LIMIT 1',
                                                     params).fetchone() is not None
                            cached = self._ro_cache[cache_key] = (version, exists)
                        if not cached[1]:
                            return
        yield from self._pages('orders', where, params, page_size)

    def recent_rejections(self, since, ignore_cids):
        sql = f"SELECT count(*), count({_REJECTION}) FROM orders WHERE {_SEND_ACTIVITY}>=? AND {_COUNTABLE_ORDER}"
        args = [since]
        if ignore_cids:
            sql += ' AND cid NOT IN (' + ','.join('?' for _ in ignore_cids) + ')'
            args.extend(ignore_cids)
        with self.lock:
            if (not ignore_cids and (not self.db.in_transaction or self._in_clean_prewrite_txn())
                    and method_unhooked(self, 'recent_rejections', _ORIG_STORE_RECENT_REJECTIONS)):
                version = self._table_version_locked('orders')
                key = (_TABLE_CACHE, 'max_send_activity_ms')
                cached = self._ro_cache.get(key)
                if cached is None or cached[0] != version:
                    maximum = self.db.execute(
                        "SELECT coalesce(max(coalesce(json_extract(value,'$.sent_ms'),"
                        "json_extract(value,'$.sent_persisted_ms'),0)),0) FROM orders"
                    ).fetchone()[0]
                    cached = self._ro_cache[key] = (version, maximum)
                # SQLite also admits text-valued JSON timestamps. Keep its native
                # comparison rules for such rows, including malformed legacy data.
                if type(cached[1]) in (int, float) and type(since) in (int, float) and cached[1] < since:
                    return 0, 0
            return tuple(self.db.execute(sql, args).fetchone())

    def all_orders(self, **filters):
        """Explicit materialized export; runtime consumers use iter_orders."""
        return list(self.iter_orders(**filters))

    def pair(self, value):
        encoded = encode(value)
        cooldown = cooldown_for(value)
        with self.lock:
            if self._read_snapshot_depth > 0:
                raise RuntimeError('write_inside_read_snapshot')
            if not self.db.in_transaction:
                row = self.db.execute('SELECT value FROM pairs WHERE id=?', (value['id'],)).fetchone()
                if row is not None and row[0] == encoded:
                    if not cooldown:
                        return
                    key, until = cooldown
                    rows = self.meta('pair_cooldowns', {})
                    if until <= rows.get(key, 0):
                        return
        with self.transaction():
            self.db.execute('INSERT INTO pairs VALUES (?,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value',(value['id'],encoded))
            if cooldown:
                key, until = cooldown
                rows = self.meta('pair_cooldowns', {})
                if until > rows.get(key, 0):
                    rows[key] = until
                    self.set_meta('pair_cooldowns', rows)

    def add_baseline_samples(self, rows, now, active=lambda: True, *, prune=True, batch_size=None):
        if batch_size is None:
            batch_size = 256
        if batch_size < 1:
            raise ValueError('invalid_baseline_batch_size')
        rows = iter(rows)
        while True:
            batch = list(islice(rows, batch_size))
            if not batch:
                break
            with self._floor_delivery(), active_transaction(self, active) as accepted:
                if not accepted:
                    return False
                self._txn_baseline_dirty = True
                changed = self.db.executemany('INSERT OR IGNORE INTO baseline_samples VALUES (?,?,?,?)', batch)
                if changed.rowcount:
                    self._record_floor_changes_locked({row[0] for row in batch})
        if not prune:
            return True
        return self.prune_expired_baseline_samples(now, active, max_rows=None, batch_size=128) is not None

    def prune_expired_baseline_samples(self, now, active=lambda: True, *, max_rows=5000, batch_size=512):
        """Return the committed row count, or None on lifecycle cancellation."""
        if type(batch_size) is not int or batch_size < 1 or (
                max_rows is not None and (type(max_rows) is not int or max_rows < 0)):
            raise ValueError('invalid_baseline_prune_limit')
        # A restart can leave millions of expired rows. Never delete them in a
        # single account-blocking transaction. Tombstone revisions prevent ABA.
        retention = _effective_sample_retention_seconds()
        cluster_lag = _prune_cluster_seconds(retention)
        cutoff = float(now - retention)
        cutoff_bucket = int(cutoff // SAMPLE_SECONDS)
        window_start = float(now - WINDOW_SECONDS)
        total = 0
        outside = None
        while max_rows is None or total < max_rows:
            limit = batch_size if max_rows is None else min(batch_size, max_rows - total)
            with self._floor_delivery(), active_transaction(self, active) as accepted:
                if not accepted:
                    return None
                self._txn_baseline_dirty = True
                if outside is None:
                    prev = self.meta('baseline_samples_pruned_before', None)
                    prev_ok = type(prev) in (int, float) and math.isfinite(prev)
                    max_row = self.db.execute('SELECT MAX(at) FROM baseline_samples').fetchone()
                    max_at = max_row[0] if max_row else None
                    # 仅当 cutoff 严格早于当前 6h 窗口、未发生时钟回拨或跨步前跳（>= retention - 6h 缓冲）、
                    # 且库内存在保留样本满足 cutoff < max_at - 6h（防首次无水位遇大跨度前跳删光全表仍保活旧地板）时，才保留地板。
                    max_step = float(retention - WINDOW_SECONDS)
                    outside = (math.isfinite(cutoff) and math.isfinite(window_start)
                               and cutoff < window_start
                               and (not prev_ok or 0 <= cutoff - prev < max_step)
                               and max_at is not None and math.isfinite(max_at)
                               and cutoff < max_at - WINDOW_SECONDS)
                if cluster_lag > 0:
                    # 有界种子集：通过 at 索引仅扫描至多 min(cluster_limit, 256) 行最老过期样本，按 pair_key 去重后走 PK 范围同叶页聚合删除。
                    # 单次 IN 占位符严格封顶 900（< SQLITE_MAX_VARIABLE_NUMBER=999），外层循环仍保持 max_rows 总量约束。
                    cluster_limit = min(limit, 900)
                    seed_limit = min(cluster_limit, 256)
                    seeds = self.db.execute(
                        'SELECT rowid, pair_key FROM baseline_samples INDEXED BY baseline_samples_at '
                        'WHERE at < ? ORDER BY at, rowid LIMIT ?',
                        (cutoff - cluster_lag, seed_limit),
                    ).fetchall()
                    if not seeds:
                        break
                    seed_keys = []
                    seen_keys = set()
                    max_keys = max(1, min(32, cluster_limit // 8))
                    for _, pk in seeds:
                        if pk not in seen_keys:
                            seen_keys.add(pk)
                            seed_keys.append(pk)
                            if len(seed_keys) >= max_keys:
                                break
                    target_rowids = []
                    for pk in seed_keys:
                        rem = cluster_limit - len(target_rowids)
                        if rem <= 0:
                            break
                        found = self.db.execute(
                            'SELECT rowid FROM baseline_samples '
                            'WHERE pair_key=? AND bucket<=? AND at<? LIMIT ?',
                            (pk, cutoff_bucket, cutoff, rem),
                        ).fetchall()
                        if found:
                            target_rowids.extend(r[0] for r in found)
                    if not target_rowids:
                        # 兜底：若存在 bucket 错位（bucket > cutoff_bucket 但 at < cutoff）的历史行，直接按种子 rowid 删除防空转。
                        target_rowids = [r[0] for r in seeds[:cluster_limit]]
                    placeholders = ','.join('?' for _ in target_rowids)
                    removed = self.db.execute(
                        f'DELETE FROM baseline_samples WHERE rowid IN ({placeholders})',
                        target_rowids,
                    ).rowcount
                else:
                    removed = self.db.execute('DELETE FROM baseline_samples WHERE rowid IN '
                        '(SELECT rowid FROM baseline_samples WHERE at < ? LIMIT ?)',
                        (cutoff, limit)).rowcount
                if removed and not outside:
                    self._record_floor_changes_locked({None})
                if removed and not total:
                    prev = self.meta('baseline_samples_pruned_before', None)
                    prev_ok = type(prev) in (int, float) and math.isfinite(prev)
                    if not prev_ok or cutoff > prev:
                        self._set_meta_locked('baseline_samples_pruned_before', cutoff, outside_window=outside)
            total += removed
            if cluster_lag > 0:
                if removed <= 0:
                    break
            elif removed < limit:
                break
        return total

    def priority_baseline_keys(self, keys, now, recheck_seconds, active, *, limit, ready_due_limit=None):
        """Always return every due blocked/corrupt/crossing-ready key; optionally cap routine ready=1 rechecks oldest-first."""
        due_critical = []
        due_ready = []
        extra = []
        keys = list(dict.fromkeys(keys))
        cutoff = now - recheck_seconds
        since = now - 21600
        since_bkt = int(since // SAMPLE_SECONDS)
        now_bkt = int(now // SAMPLE_SECONDS)
        bounds = (since_bkt, now_bkt, since, now)
        cap_ready = (type(ready_due_limit) is int and ready_due_limit > 0)
        for start in range(0, len(keys), 500):
            batch = keys[start:start + 500]
            values = ','.join(['(?)'] * len(batch))
            due_sql = (
                f'WITH candidates(key) AS (VALUES {values}) '
                'SELECT c.key, s.blocked, s.ready, s.checked_at FROM candidates c '
                'JOIN baseline_state s ON s.key=c.key '
                'WHERE ((s.blocked=1 OR s.ready=1) '
                'AND (s.checked_at IS NULL OR s.checked_at<=? OR s.checked_at>?)) '
                'OR (coalesce(s.ready,0)=0 AND coalesce(s.blocked,0)=0 '
                'AND (? - ('
                'SELECT bs.at FROM baseline_samples bs '
                'WHERE bs.pair_key=c.key AND bs.bucket>=? AND bs.bucket<=? AND bs.at>=? AND bs.at<=? '
                'ORDER BY bs.bucket DESC LIMIT 1)) BETWEEN 0 AND 90 '
                'AND (('
                'SELECT bs.at FROM baseline_samples bs '
                'WHERE bs.pair_key=c.key AND bs.bucket>=? AND bs.bucket<=? AND bs.at>=? AND bs.at<=? '
                'ORDER BY bs.bucket DESC LIMIT 1) - ('
                'SELECT bs.at FROM baseline_samples bs '
                'WHERE bs.pair_key=c.key AND bs.bucket>=? AND bs.bucket<=? AND bs.at>=? AND bs.at<=? '
                'ORDER BY bs.bucket ASC LIMIT 1)) >= 10800 '
                'AND EXISTS ('
                'SELECT 1 FROM baseline_samples bs '
                'WHERE bs.pair_key=c.key AND bs.bucket>=? AND bs.bucket<=? AND bs.at>=? AND bs.at<=? '
                'LIMIT 1 OFFSET 299))'
            )
            with self.lock:
                if not active():
                    break
                for row in self.db.execute(
                    due_sql,
                    [*batch, cutoff, now, now, *bounds, *bounds, *bounds, *bounds],
                ):
                    key, blocked, ready, checked_at = row[0], row[1], row[2], row[3]
                    if (cap_ready and not blocked and ready
                            and type(checked_at) in (int, float)
                            and math.isfinite(checked_at) and checked_at <= cutoff):
                        due_ready.append((float(checked_at), key))
                    else:
                        due_critical.append(key)
                rem = limit - len(extra)
                if rem > 0:
                    extra_sql = (
                        f'WITH candidates(key) AS (VALUES {values}) '
                        'SELECT c.key FROM candidates c LEFT JOIN baseline_state s ON s.key=c.key '
                        'WHERE s.key IS NULL LIMIT ?'
                    )
                    extra.extend(row[0] for row in self.db.execute(extra_sql, [*batch, rem]))
        if cap_ready and due_ready:
            due_ready.sort()
            due_latch = due_critical + [k for _, k in due_ready[:ready_due_limit]]
        else:
            due_latch = due_critical
        if not due_latch:
            return extra
        seen = set(due_latch)
        return due_latch + [k for k in extra if k not in seen]

    def baseline_revision(self, key):
        with self.lock:
            row = self.db.execute('SELECT inserted,edited,edited_at FROM baseline_revision WHERE pair_key=?',
                                  (key,)).fetchone()
            return tuple(row) if row else (0, 0, None)

    def baseline_revisions(self, keys):
        with self.lock:
            keys = list(dict.fromkeys(keys))
            result = {}
            own_snapshot = len(keys) > 500 and not self.db.in_transaction
            if own_snapshot:
                self.db.execute('BEGIN')
            try:
                for start in range(0, len(keys), 500):
                    batch = keys[start:start+500]
                    params = ','.join('?' for _ in batch)
                    for row in self.db.execute(
                        f'SELECT pair_key,inserted,edited,edited_at FROM baseline_revision WHERE pair_key IN ({params})',
                        batch):
                        result[row[0]] = (row[1], row[2], row[3])
                return {key: result.get(key, (0, 0, None)) for key in keys}
            finally:
                if own_snapshot and self.db.in_transaction:
                    self.db.execute('ROLLBACK')

    def baseline_window(self, key, since, until, previous=None):
        """At most 721 rows copied while locked, usually just the new bucket.

        A SQLite read transaction also covers writers from other connections.
        Backfill, raw SQL edits, time reversal and cache eviction all fall back
        to a complete exact window. No migration scan of historical samples.
        """
        with self.lock:
            unhooked = method_unhooked(self, 'baseline_samples', _ORIG_STORE_BASELINE_SAMPLES)
            own = not self.db.in_transaction
            if not own or self._baseline_snapshot:
                return self._baseline_window_snapshot(key, since, until, previous, own, unhooked=unhooked)

            review = unhooked and self._review_cache_valid_locked()
            if review:
                rev_key = ('baseline_rev', key)
                window_key = ('baseline_window', key)
                bounds = (since, until, (previous.since, previous.until, previous.revision)
                          if previous is not None else None)
                cached = self._review_reads.get(window_key)
                if cached is not None and cached[0] == bounds:
                    return cached[1], cached[2], list(cached[3])
            if unhooked and previous is not None:
                revision = self._review_reads.get(rev_key) if review else None
                if revision is None:
                    revision = self.baseline_revision(key)
                    if review:
                        self._review_reads[rev_key] = revision
                if (revision == previous.revision and _window_proven(self._no_future_after, key, previous)
                        and previous.since <= since <= until):
                    if until <= previous.until:
                        return revision, True, []
                    if since <= previous.until:
                        _remember_window_proof(self._no_future_after, key, revision, previous.since, until)
                        return revision, True, []

            # A writer may have committed since the standalone revision probe.
            # Read both the revision and the evidence again in one SQLite snapshot.
            revision, incremental, rows = self._baseline_window_snapshot(
                key, since, until, previous, own, unhooked=unhooked)
            if review:
                self._review_reads[rev_key] = revision
                self._review_reads[window_key] = (bounds, revision, incremental, tuple(rows))
            return revision, incremental, rows

    def _baseline_window_snapshot(self, key, since, until, previous, own, *, unhooked=True):
        """Caller holds the connection lock."""
        writer = not own and not self._baseline_snapshot
        if own:
            self.db.execute('BEGIN')

        def read(start, *, delta=False):
            if unhooked:
                rows, aligned = _aligned_samples(_window_samples(self.db, key, start, until))
                if delta:
                    rows = [r for r in rows if r[0] > start]
                return rows, len(rows), aligned, True
            rows = self.baseline_samples(key, start, until)
            native = _ORIG_STORE_BASELINE_SAMPLES(self, key, start, until)
            if delta:
                rows = [r for r in rows if r[0] > start]
                native = [r for r in native if r[0] > start]
            aligned = _bucket_range_safe(self.db, key, start, until)
            return rows, len(native), aligned, rows == native

        try:
            if writer and (self._txn_baseline_dirty or previous is None):
                return None, False, read(since)[0]
            revision = self.baseline_revision(key)
            if previous is not None and _baseline_edit_clean(revision, previous):
                unchanged = revision[0] == previous.revision[0]
                proven = _window_proven(self._no_future_after, key, previous)
                safe_delta = proven
                overlaps = previous.since <= since <= previous.until <= until
                if unchanged and previous.since <= since <= until:
                    if unhooked and proven and until <= previous.until:
                        return revision, True, []
                    if overlaps and not proven:
                        future = self.db.execute(
                            'SELECT 1 FROM baseline_samples INDEXED BY baseline_samples_at '
                            'WHERE pair_key=? AND at>? LIMIT 1', (key, previous.until)).fetchone()
                        if future is None:
                            proven = _bucket_range_safe(self.db, key, previous.since, previous.until,
                                                        reject_future=True)
                            safe_delta = proven
                            if proven and unhooked and not writer:
                                _remember_window_proof(self._no_future_after, key, revision,
                                                       previous.since, previous.until)
                        else:
                            # A later sample prevents certification. Check this delta's bucket range.
                            safe_delta = _bucket_range_safe(self.db, key, previous.since, until)
                    if unhooked and proven and overlaps and revision == previous.revision:
                        if not writer:
                            _remember_window_proof(self._no_future_after, key, revision, previous.since, until)
                        return revision, True, []
                if (overlaps and safe_delta and revision[0] >= previous.revision[0]
                        and (not writer or self.db.total_changes == self._txn_start_changes)):
                    rows, count, aligned, matches = read(previous.until, delta=True)
                    if count == revision[0] - previous.revision[0]:
                        if not matches or writer:
                            return None, True, rows
                        if aligned and _keys_without_future(self.db, self._no_future_after, {key: revision}, until):
                            _remember_window_proof(self._no_future_after, key, revision, since, until)
                        return revision, True, rows
            # Never publish uncommitted rows under a reusable revision number.
            rows, _, aligned, matches = read(since)
            if writer or not matches:
                return None, False, rows
            if aligned and _keys_without_future(self.db, self._no_future_after, {key: revision}, until):
                _remember_window_proof(self._no_future_after, key, revision, since, until)
            return revision, False, rows
        finally:
            if own:
                self.db.execute('ROLLBACK')

    def checkpoint_wal(self, active=lambda: True, *, truncate_min_bytes=0):
        """无阻塞排空并截断 WAL，避免超大 WAL 长期挤占 cgroup 文件页缓存。"""
        if self._baseline_path is None or self.closed or not active():
            return
        try:
            conn = sqlite3.connect(self._baseline_path.as_uri() + '?mode=rw', uri=True,
                                   isolation_level=None, timeout=0)
        except sqlite3.Error:
            return
        try:
            conn.execute('PRAGMA synchronous=FULL')
            conn.execute('PRAGMA cache_size=-4096')
            conn.execute('PRAGMA busy_timeout=0')
            row = conn.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
        except sqlite3.Error:
            return
        finally:
            conn.close()
        wal_path = Path(str(self._baseline_path) + '-wal')
        try:
            wal_size = wal_path.stat().st_size
        except OSError:
            wal_size = 0
        if not row or row[0] != 0 or row[1] < 0 or row[2] != row[1]:
            return
        if os.environ.get('CROSSEX_OPTW_P3_FAST_PATH', '1') == '0':
            if row[1] == 0 and wal_size <= 16 * 1024 * 1024:
                return
        elif truncate_min_bytes > 0:
            if wal_size <= truncate_min_bytes:
                return
        elif row[1] == 0 and wal_size == 0:
            return
        with self.lock:
            if self.closed or not active():
                return
            try:
                if self.db.in_transaction:
                    return
                self.db.execute('PRAGMA busy_timeout=0')
                try:
                    trunc_row = self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
                    if trunc_row and trunc_row[0] != 0:
                        return
                finally:
                    self.db.execute('PRAGMA busy_timeout=5000')
            except sqlite3.Error:
                pass

    @staticmethod
    def _baseline_reader_cache_kb() -> int:
        raw = os.environ.get('CROSSEX_BASELINE_READER_CACHE_KB')
        if not isinstance(raw, str):
            return 4096
        text = raw.strip()
        if not text or not text.isascii() or not text.isdecimal():
            return 4096
        norm = text.lstrip('0') or '0'
        if len(norm) > 5:
            return 4096
        val = int(norm)
        return val if 4096 <= val <= 32768 else 4096

    @contextmanager
    def baseline_reader(self):
        if self._baseline_path is None:
            yield None
            return
        conn = sqlite3.connect(self._baseline_path.as_uri()+'?mode=ro', uri=True,
                               isolation_level=None, timeout=.05)
        try:
            conn.execute('PRAGMA query_only=ON')
            conn.execute(f'PRAGMA cache_size=-{self._baseline_reader_cache_kb()}')
            yield BaselineReader(conn, self._no_future_after)
        finally:
            conn.close()

    def baseline_samples(self, key, since, until):
        with self.lock:
            return [(at, bps) for at, bps in self.db.execute(
                'SELECT at,bps FROM baseline_samples WHERE pair_key=? AND bucket>=? AND bucket<=? '
                'AND at>=? AND at<=? ORDER BY bucket',
                (key, int(since // SAMPLE_SECONDS), int(until // SAMPLE_SECONDS), since, until))]

    def get_pair(self, pair_id):
        with self.lock:
            row = self.db.execute('SELECT value FROM pairs WHERE id=?', (pair_id,)).fetchone()
            return _safe_json_loads(row[0]) if row else None

    def iter_pairs(self, active=False, *, exclude_states=(), page_size=64):
        if active and not exclude_states:
            yield from self._pages('pairs', "coalesce(json_extract(value,'$.state'),'') NOT IN ('CLOSED','SHADOW','SKIPPED')",
                                   (), page_size, active_pairs=True)
            return
        excluded = tuple(set(exclude_states) | ({'CLOSED','SHADOW','SKIPPED'} if active else set()))
        where = "coalesce(json_extract(value,'$.state'),'') NOT IN ("+','.join('?' for _ in excluded)+')' if excluded else '1'
        yield from self._pages('pairs', where, excluded, page_size)

    def pairs(self, active=False):
        if (active
                and method_unhooked(self, 'pairs', _ORIG_STORE_PAIRS)
                and method_unhooked(self, 'iter_pairs', _ORIG_STORE_ITER_PAIRS)
                and method_unhooked(self, '_pages', _ORIG_STORE_PAGES)):
            with self.lock:
                if not self.db.in_transaction or self._in_clean_prewrite_txn():
                    version = self._table_version_locked('pairs')
                    key = (_TABLE_CACHE, 'active_pairs')
                    cached = self._ro_cache.get(key)
                    if cached is None or cached[0] != version:
                        rows = self.db.execute(
                            "SELECT value FROM pairs INDEXED BY pairs_open WHERE "
                            "coalesce(json_extract(value,'$.state'),'') NOT IN ('CLOSED','SHADOW','SKIPPED') "
                            "ORDER BY rowid")
                        cached = self._ro_cache[key] = (version, tuple(_safe_json_loads(r[0]) for r in rows))
                    return deepcopy(list(cached[1])) if cached[1] else []
        return list(self.iter_pairs(active))

    def claim(self, identity, value):
        with self.lock:
            if self._read_snapshot_depth > 0:
                raise RuntimeError('write_inside_read_snapshot')
            self._invalidate_review_on_write_locked()
            cur = self.db.execute('INSERT OR IGNORE INTO triggers VALUES (?,?)',(identity,encode(value)))
            return cur.rowcount == 1

    def skip(self, identity, reason, **details):
        """One durable abandonment per trigger, even with two waiting senders."""
        from .admission import SKIP_REASONS
        with self.transaction():
            row = self.db.execute('SELECT value FROM triggers WHERE id=?', (identity,)).fetchone()
            trigger = json.loads(row[0]) if row else {}
            if trigger.get('skip_reason'):
                return
            pair_id = trigger.get('pair_id')
            if pair_id:
                if next(self.iter_orders(pair_id=pair_id, exclude_states=('INTENT', 'UNSENT', 'SHADOW')), None):
                    return
                self.db.execute("""UPDATE pairs SET value=json_set(value,'$.state','SKIPPED')
                                   WHERE id=? AND json_extract(value,'$.state')='OPENING'""", (pair_id,))
                trigger['abandoned_pair_id'] = trigger.pop('pair_id')
            if trigger.get('watching'):
                trigger['watching'] = False
            trigger['skip_reason'] = reason
            self.db.execute('INSERT INTO triggers VALUES (?,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value',
                            (identity, encode(trigger)))
            if reason in SKIP_REASONS:
                counts = self.meta('opening_skip_counts', {})
                counts[reason] = counts.get(reason, 0)+1
                self.set_meta('opening_skip_counts', counts)
            self.event('SKIP', dict(id=identity, reason=reason, **details))

    def mark_watching(self, identity):
        with self.transaction():
            updated = self.db.execute("""UPDATE triggers SET value=json_set(value,'$.watching',json('true'))
                WHERE id=? AND json_extract(value,'$.skip_reason') IS NULL
                AND json_extract(value,'$.pair_id') IS NULL""", (identity,))
            if updated.rowcount != 1:
                raise ValueError('watch_claim_changed')

    def watch_pause_epoch(self):
        """用暂停/恢复日志序号识别两次复核之间已经结束的暂停。"""
        with self.lock:
            return self.db.execute("""SELECT coalesce(max(id),0) FROM events
                WHERE kind IN ('OPENING_PAUSED','OPENING_RESUMED')""").fetchone()[0]

    def complete_watch_open(self, identity, pair_id):
        with self.transaction():
            updated = self.db.execute("""UPDATE triggers SET value=json_set(value,'$.watching',json('false'),'$.pair_id',?)
                WHERE id=? AND json_extract(value,'$.watching')=1 AND json_extract(value,'$.skip_reason') IS NULL""",
                (pair_id, identity))
            if updated.rowcount != 1:
                raise ValueError('watch_claim_changed')

    def prune_old_history(self, now, *, active=lambda: True, retention_days=7, max_batches=8):
        """低频有界小批裁剪超期无审计价值的 events 与已跳过 triggers；事务内按严格 JSON 解码与索引 SEARCH 复核全部保护条件，绝不删审计链、最新 RECONCILE、活跃 watch 或已关联 pair 的记录。"""
        now_f = _finite_nonneg_float(now)
        if now_f is None or retention_days < 1 or max_batches < 1:
            return 0, 0
        cutoff = now_f - float(retention_days) * 86400.0
        pruned_events = pruned_triggers = 0
        # 1) events：利用 events_reconcile_id 部分索引 O(1) 读取最新 RECONCILE 水位，损坏时间戳保留并越过，绝不阻塞后续旧事件。
        with self.lock:
            if self.closed or not active():
                return 0, 0
            latest_rec = self.db.execute(
                "SELECT coalesce(max(id),0) FROM events WHERE kind='RECONCILE'"
            ).fetchone()[0]
        event_delete_sql = (
            f"DELETE FROM events WHERE id=? AND cid IS NULL "
            f"AND typeof(at) IN ('integer','real') AND at >= 0 AND at < ? "
            f"AND (kind IN ({_PRUNABLE_EVENT_KINDS_SQL}) OR (kind='RECONCILE' AND id < ?))"
        )
        ev_reached_end = False
        for _ in range(max_batches):
            with self.lock:
                if self.closed or not active():
                    return pruned_events, pruned_triggers
                rows = self.db.execute(
                    'SELECT id, at, cid, kind FROM events WHERE id > ? ORDER BY id ASC LIMIT 512',
                    (self._prune_events_after_id,),
                ).fetchall()
            if not rows:
                ev_reached_end = True
                break
            to_delete = []
            last_kept_id = self._prune_events_after_id
            kept_before_first_delete = None
            for eid, at_val, cid, kind in rows:
                at_f = _finite_nonneg_float(at_val)
                if at_f is None or at_f >= cutoff:
                    last_kept_id = eid
                    continue
                if cid is None and (kind in _PRUNABLE_EVENT_KINDS or (kind == 'RECONCILE' and eid < latest_rec)):
                    if kept_before_first_delete is None:
                        kept_before_first_delete = last_kept_id
                    to_delete.append((eid,))
                    if len(to_delete) >= 256:
                        break
                else:
                    last_kept_id = eid
            if to_delete:
                with active_transaction(self, active) as accepted:
                    if not accepted:
                        return pruned_events, pruned_triggers
                    cur_latest_rec = self.db.execute(
                        "SELECT coalesce(max(id),0) FROM events WHERE kind='RECONCILE'"
                    ).fetchone()[0]
                    deleted = 0
                    for (eid,) in to_delete:
                        deleted += self.db.execute(event_delete_sql, (eid, cutoff, cur_latest_rec)).rowcount
                pruned_events += deleted
                latest_rec = cur_latest_rec
                if deleted == len(to_delete):
                    self._prune_events_after_id = last_kept_id
                else:
                    self._prune_events_after_id = kept_before_first_delete
                    break
            else:
                self._prune_events_after_id = last_kept_id
            if len(rows) < 512 and len(to_delete) < 256:
                ev_reached_end = True
                break
        if ev_reached_end:
            self._prune_events_after_id = 0

        # 2) triggers：先 O(1) 检查 triggers 是否有待扫行（空表直接零开销返回，不碰 pair_trigger_audit_dirty）；
        #    非空时再独立按有界批次同步脏 pair 引用（避免无删除候选时每页重复解析），任何解析失败均 fail-closed 阻断裁剪。
        with self.lock:
            if self.closed or not active():
                return pruned_events, pruned_triggers
            has_triggers = self.db.execute(
                "SELECT 1 FROM triggers WHERE rowid > ? LIMIT 1",
                (self._prune_triggers_after_rowid,),
            ).fetchone() is not None
        if not has_triggers:
            self._prune_triggers_after_rowid = 0
            return pruned_events, pruned_triggers
        dirty_unparseable = False
        dirty_has_more = False
        after_dirty_id = ''
        for _ in range(max_batches):
            with self.lock:
                if self.closed or not active():
                    return pruned_events, pruned_triggers
                has_dirty = self.db.execute(
                    "SELECT 1 FROM pair_trigger_audit_dirty WHERE pair_id > ? LIMIT 1",
                    (after_dirty_id,),
                ).fetchone() is not None
            if not has_dirty:
                dirty_has_more = False
                break
            with active_transaction(self, active) as accepted:
                if not accepted:
                    return pruned_events, pruned_triggers
                _, batch_unparseable, dirty_has_more, after_dirty_id = _sync_pair_extra_trigger_refs(
                    self.db, limit=256, after_pair_id=after_dirty_id
                )
            if batch_unparseable:
                dirty_unparseable = True
            if not dirty_has_more:
                break
        if dirty_unparseable or dirty_has_more:
            # 仍有解析失败或超出本轮 max_batches 预算的脏 pair 未同步完毕时，严格有界退出（下次调用续同步）。
            return pruned_events, pruned_triggers

        trig_link_sql = (
            "SELECT 1 FROM pairs p "
            "WHERE CAST(json_extract(p.value,'$.trigger_id') AS TEXT)=? "
            "AND json_extract(p.value,'$.trigger_id') IS NOT NULL LIMIT 1"
        )
        trig_extra_sql = "SELECT 1 FROM pair_extra_trigger_refs WHERE trigger_id=? LIMIT 1"
        tr_reached_end = False
        cached_pending_rev = None
        cached_pending_extra = frozenset()
        cached_pending_unparseable = False
        cached_pending_has_more = False
        for _ in range(max_batches):
            with self.lock:
                if self.closed or not active():
                    return pruned_events, pruned_triggers
                rows = self.db.execute(
                    "SELECT t.rowid, t.id, t.value, "
                    "EXISTS(SELECT 1 FROM pairs p "
                    "WHERE CAST(json_extract(p.value,'$.trigger_id') AS TEXT)=t.id "
                    "AND json_extract(p.value,'$.trigger_id') IS NOT NULL), "
                    "EXISTS(SELECT 1 FROM pair_extra_trigger_refs r WHERE r.trigger_id=t.id) "
                    "FROM triggers t WHERE t.rowid > ? ORDER BY t.rowid ASC LIMIT 512",
                    (self._prune_triggers_after_rowid,),
                ).fetchall()
                if rows:
                    pairs_rev_row = self.db.execute(
                        "SELECT coalesce((SELECT rev FROM table_revision WHERE name='pairs'), 0)"
                    ).fetchone()
                    pairs_rev = pairs_rev_row[0] if pairs_rev_row else 0
                    if cached_pending_rev != pairs_rev:
                        cached_pending_extra, cached_pending_unparseable, cached_pending_has_more = (
                            _pending_extra_trigger_ids(self.db, limit=256)
                        )
                        cached_pending_rev = pairs_rev
                    pending_extra = cached_pending_extra
                    pending_unparseable = cached_pending_unparseable
                    pending_has_more = cached_pending_has_more
                else:
                    pending_extra = frozenset()
                    pending_unparseable = False
                    pending_has_more = False
            if pending_unparseable or pending_has_more:
                return pruned_events, pruned_triggers
            if not rows:
                tr_reached_end = True
                break
            to_delete = []
            last_kept_rowid = self._prune_triggers_after_rowid
            kept_before_first_delete = None
            for rid, tid, raw, has_pair, has_extra in rows:
                try:
                    obj = _strict_json_loads(raw)
                except (ValueError, TypeError, RecursionError):
                    last_kept_rowid = rid
                    continue
                prunable, _ = _is_prunable_trigger_obj(obj, cutoff)
                if prunable and not has_pair and not has_extra and tid not in pending_extra:
                    if kept_before_first_delete is None:
                        kept_before_first_delete = last_kept_rowid
                    to_delete.append((tid,))
                    if len(to_delete) >= 256:
                        break
                else:
                    last_kept_rowid = rid
            if to_delete:
                abort_dirty = False
                with active_transaction(self, active) as accepted:
                    if not accepted:
                        return pruned_events, pruned_triggers
                    _, sync_unparseable, sync_has_more, _ = _sync_pair_extra_trigger_refs(self.db, limit=256)
                    if sync_unparseable or sync_has_more:
                        abort_dirty = True
                        deleted = 0
                    else:
                        deleted = 0
                        for (tid,) in to_delete:
                            cur_row = self.db.execute('SELECT value FROM triggers WHERE id=?', (tid,)).fetchone()
                            if cur_row is None:
                                continue
                            raw_val = cur_row[0]
                            try:
                                obj = _strict_json_loads(raw_val)
                            except (ValueError, TypeError, RecursionError):
                                continue
                            prunable, _ = _is_prunable_trigger_obj(obj, cutoff)
                            if not prunable:
                                continue
                            if (self.db.execute(trig_link_sql, (tid,)).fetchone() is not None
                                    or self.db.execute(trig_extra_sql, (tid,)).fetchone() is not None):
                                continue
                            deleted += self.db.execute(
                                'DELETE FROM triggers WHERE id=? AND value=?', (tid, raw_val)
                            ).rowcount
                if abort_dirty:
                    return pruned_events, pruned_triggers
                cached_pending_rev = None
                pruned_triggers += deleted
                if deleted == len(to_delete):
                    self._prune_triggers_after_rowid = last_kept_rowid
                else:
                    self._prune_triggers_after_rowid = kept_before_first_delete
                    break
            else:
                self._prune_triggers_after_rowid = last_kept_rowid
            if len(rows) < 512 and len(to_delete) < 256:
                tr_reached_end = True
                break
        if tr_reached_end:
            self._prune_triggers_after_rowid = 0
        return pruned_events, pruned_triggers

    def recover_watches(self):
        """启动时对照实际持久化的仓位，补全认领或结束孤立候选。"""
        with self.transaction():
            rows = self.db.execute("""SELECT t.id, (SELECT p.id FROM pairs p
                WHERE json_extract(p.value,'$.trigger_id')=t.id LIMIT 1)
                FROM triggers t WHERE json_extract(t.value,'$.watching')=1
                AND json_extract(t.value,'$.skip_reason') IS NULL""").fetchall()
            for identity, pair_id in rows:
                if pair_id is None:
                    self.skip(identity, 'open_gate_changed', stage='watch_abandoned')
                else:
                    self.complete_watch_open(identity, pair_id)


_ORIG_STORE_META = Store.meta
_ORIG_STORE_MUTATION_TOKEN = Store.mutation_token
_ORIG_STORE_META_IF_CHANGED = Store.meta_if_changed
_ORIG_STORE_META_READONLY = Store.meta_readonly
_ORIG_STORE_SAVE_BASELINE_STATES = Store.save_baseline_states
_ORIG_STORE_META_WITH_REVISION = Store.meta_with_revision
_ORIG_STORE_CACHED_META = Store.cached_meta
_ORIG_STORE_ITER_ORDERS = Store.iter_orders
_ORIG_STORE_ITER_PAIRS = Store.iter_pairs
_ORIG_STORE_PAIRS = Store.pairs
_ORIG_STORE_PAGES = Store._pages
_ORIG_STORE_RECENT_REJECTIONS = Store.recent_rejections
_ORIG_STORE_EXPOSURE_ROWS = Store.exposure_rows
_ORIG_STORE_BASELINE_SAMPLES = Store.baseline_samples
_ORIG_STORE_ORDER = Store.order
_ORIG_STORE_ORDERS_VERSION = Store.orders_version
_ORIG_STORE_INST_COOLDOWNS = Store.instrument_cooldowns
_ORIG_STORE_READ_SNAPSHOT = Store.read_snapshot
_ORIG_STORE_READ_META_REVISION = getattr(Store, '_read_meta_revision', None)
_ORIG_STORE_BASELINE_REVISION = Store.baseline_revision


class BaselineReader:
    """One thread/round, own bounded page cache and short WAL read snapshots."""
    _baseline_snapshot = True
    baseline_samples = Store.baseline_samples
    baseline_revision = Store.baseline_revision
    priority_baseline_keys = Store.priority_baseline_keys
    baseline_revisions = Store.baseline_revisions
    baseline_window = Store.baseline_window
    _baseline_window_snapshot = Store._baseline_window_snapshot

    def __init__(self, conn, no_future_after=None):
        self.db = conn
        self.lock = threading.RLock()
        self._no_future_after = _ProofMap() if no_future_after is None else no_future_after

    @contextmanager
    def snapshot(self):
        self.db.execute('BEGIN')
        try:
            yield
        finally:
            self.db.execute('ROLLBACK')

    def _incremental_samples(self, keys, entries, until):
        """Read each requested key's (previous until, until] rows in bucket order."""
        b_hi = int(until // SAMPLE_SECONDS)
        bounds = {k: (int(entries[k].until // SAMPLE_SECONDS), entries[k].until) for k in keys}
        earliest = min(prev for _, prev in bounds.values())
        sql = 'SELECT pair_key, bucket, at, bps FROM baseline_samples WHERE at>? AND at<=?'
        limit = max(256, 2 * len(bounds))
        rows = self.db.execute(sql + ' LIMIT ?', (earliest, until, limit)).fetchall()
        dense = len(rows) == limit

        grouped = {}
        if dense:
            del rows
            requests = iter(bounds.items())
            while chunk := list(islice(requests, 300)):
                values = ','.join(['(?,?,?)'] * len(chunk))
                params = [v for key, (lo, prev) in chunk for v in (key, lo, prev)]
                # CROSS JOIN keeps the small VALUES table on the outside of the PK range seek.
                sql = (f'WITH req(pair_key, b_lo, prev_until) AS (VALUES {values}) '
                       'SELECT s.pair_key, s.bucket, s.at, s.bps FROM req CROSS JOIN baseline_samples AS s '
                       'WHERE s.pair_key=req.pair_key AND s.bucket>=req.b_lo AND s.bucket<=? '
                       'AND s.at>req.prev_until AND s.at<=?')
                for key, bucket, at, bps in self.db.execute(sql, [*params, b_hi, until]):
                    grouped.setdefault(key, []).append((bucket, at, bps))
        else:
            for key, bucket, at, bps in rows:
                bound = bounds.get(key)
                if bound is not None and bound[0] <= bucket <= b_hi and at > bound[1]:
                    grouped.setdefault(key, []).append((bucket, at, bps))
        for key, matches in grouped.items():
            if len(matches) > 1:
                matches.sort()
            grouped[key] = _aligned_samples(matches)
        return grouped

    def iter_baseline_windows(self, keys, since, until, entries, active=lambda: True, zero_verified=None,
                              diag_counts=None):
        """单次 WAL 快照内批量取 revision 与增量样本；全量回退逐 key 流式返回，维持有界内存。"""
        if (not self.db.in_transaction
                or not method_unhooked(self, 'baseline_samples', _ORIG_STORE_BASELINE_SAMPLES)):
            for key in keys:
                with self.lock:
                    if not active():
                        return
                    rev, inc, rows = self.baseline_window(key, since, until, entries.get(key))
                yield key, rev, inc, rows
            return
        miss_reasons = {} if diag_counts is not None else None
        with self.lock:
            if not active():
                return
            revisions = self.baseline_revisions(keys)
            sub_set = set()
            inc_keys = set()
            zero_keys = []
            zero_empty = set()
            for key in keys:
                rev = revisions[key]
                entry = entries.get(key)
                if rev != (0, 0, None) and zero_verified is not None:
                    zero_verified.discard(key)
                if entry is not None and _baseline_edit_clean(rev, entry):
                    proven = _window_proven(self._no_future_after, key, entry)
                    unchanged = rev[0] == entry.revision[0]
                    if proven and unchanged and entry.since <= since <= until <= entry.until:
                        sub_set.add(key)
                        continue
                    if (entry.since <= since <= entry.until <= until and rev[0] >= entry.revision[0]
                            and (proven or (unchanged and _bucket_range_safe(
                                self.db, key, entry.since, until)))):
                        inc_keys.add(key)
                        continue
                    if miss_reasons is not None:
                        if not (entry.since <= since <= entry.until <= until and rev[0] >= entry.revision[0]):
                            miss_reasons[key] = 'fs_time_order'
                        else:
                            miss_reasons[key] = 'fs_unproven'
                elif miss_reasons is not None:
                    miss_reasons[key] = 'fs_no_entry' if entry is None else 'fs_edit_dirty'
                if rev == (0, 0, None):
                    if zero_verified is not None and key in zero_verified:
                        zero_empty.add(key)
                    else:
                        zero_keys.append(key)
            inc_ready = {}
            inc_aligned = {}
            batch_inc = [k for k in keys if k in inc_keys and until - entries[k].until <= 90]
            if batch_inc:
                grouped = self._incremental_samples(batch_inc, entries, until)
                for key in batch_inc:
                    entry = entries[key]
                    rev = revisions[key]
                    rows, aligned = grouped.get(key, ([], True))
                    if len(rows) == rev[0] - entry.revision[0]:
                        inc_ready[key] = rows
                        inc_aligned[key] = aligned
            if zero_keys:
                nonempty = set()
                if zero_verified is not None:
                    for start in range(0, len(zero_keys), 500):
                        chunk = zero_keys[start:start + 500]
                        params = ','.join('?' for _ in chunk)
                        for row in self.db.execute(
                            f'SELECT DISTINCT pair_key FROM baseline_samples WHERE pair_key IN ({params})',
                            chunk,
                        ):
                            nonempty.add(row[0])
                    newly_empty = {key for key in zero_keys if key not in nonempty}
                    zero_empty.update(newly_empty)
                    zero_verified.update(newly_empty)
                else:
                    b_lo = int(since // SAMPLE_SECONDS)
                    b_hi = int(until // SAMPLE_SECONDS)
                    for start in range(0, len(zero_keys), 500):
                        chunk = zero_keys[start:start + 500]
                        params = ','.join('?' for _ in chunk)
                        for row in self.db.execute(
                            f'SELECT DISTINCT pair_key FROM baseline_samples '
                            f'WHERE pair_key IN ({params}) AND bucket>=? AND bucket<=? AND at>=? AND at<=?',
                            [*chunk, b_lo, b_hi, since, until],
                        ):
                            nonempty.add(row[0])
                    zero_empty.update(key for key in zero_keys if key not in nonempty)
            # Probe future bounds in bulk; publish only after validating the returned rows.
            if zero_verified is not None:
                proof_cap = _WINDOW_PROOF_LIMIT - 2048
                for key in zero_empty:
                    _remember_window_proof(self._no_future_after, key, revisions[key], since, until,
                                           max_keys_for_insert=proof_cap)
            candidates = revisions.keys() - sub_set
            if zero_verified is not None:
                candidates -= zero_empty
            no_future = _keys_without_future(self.db, self._no_future_after,
                                             {key: revisions[key] for key in candidates}, until)
        for key in keys:
            with self.lock:
                if not active():
                    return
                rev = revisions[key]
                if key in sub_set:
                    yield key, rev, True, []
                    continue
                if key in inc_keys and until - entries[key].until > 90:
                    entry = entries[key]
                    rows, aligned = _aligned_samples(_window_samples(self.db, key, entry.until, until))
                    rows = [r for r in rows if r[0] > entry.until]
                    if len(rows) == rev[0] - entry.revision[0]:
                        inc_ready[key] = rows
                        inc_aligned[key] = aligned
                incremental = key in inc_ready
                aligned = True
                if incremental:
                    rows = inc_ready.pop(key)
                    aligned = inc_aligned.pop(key)
                elif key in zero_empty:
                    rows = []
                else:
                    if diag_counts is not None:
                        cause = 'fs_inc_mismatch' if key in inc_keys else miss_reasons.get(key, 'fs_other')
                        diag_counts[cause] = diag_counts.get(cause, 0) + 1
                    rows, aligned = _aligned_samples(_window_samples(self.db, key, since, until))
                if aligned and key in no_future:
                    _remember_window_proof(self._no_future_after, key, rev, since, until)
                yield key, rev, incremental, rows


_ORIG_STORE_CHECKPOINT_WAL = Store.checkpoint_wal
