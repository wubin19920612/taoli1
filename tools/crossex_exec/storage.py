"""Crash-durable SQLite journal; a lock serializes commits from both IOC workers."""
import hashlib
import json
import math
import sqlite3
import threading
import time
from collections.abc import Mapping
from copy import deepcopy
from itertools import islice
from pathlib import Path
from types import MappingProxyType
from weakref import WeakValueDictionary
from contextlib import contextmanager
from .security import REDACTOR
from .baseline import (
    INSTRUMENT_COOLDOWN_MISSING,
    RETENTION_SECONDS,
    SAMPLE_SECONDS,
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
_PATH_LOCK_GUARD = threading.Lock()


def path_lock(path):
    with _PATH_LOCK_GUARD:
        key = str(Path(path).resolve()).casefold() if str(path) != ':memory:' else object()
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


def encode(value):
    return json.dumps(REDACTOR.clean(value), separators=(',',':'), allow_nan=False)


def _strict_json_loads(raw):
    """严格 JSON 解码：仅接受字符串且发现重复键立即抛错，杜绝 SQLite BLOB 及取首键/尾键语义分歧。"""
    if not isinstance(raw, str):
        raise TypeError('non_str_json')
    def _no_dup_pairs(pairs):
        out = {}
        for k, v in pairs:
            if k in out:
                raise ValueError('duplicate_json_key')
            out[k] = v
        return out
    return json.loads(raw, object_pairs_hook=_no_dup_pairs)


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


class Store(PublicStore):
    _baseline_snapshot = False

    def __init__(self, path):
        self._baseline_path = None if str(path) == ':memory:' else Path(path).resolve()
        self.lock = path_lock(path)
        self._ro_cache = {}
        self._inst_cd_cache = None
        self._inst_cd_active_cache = None
        self._inst_cd_safe_changes = 0
        self._txn_baseline_dirty = False
        self._txn_meta_dirty = set()
        self._txn_start_changes = 0
        self.closed = False
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            PRAGMA busy_timeout=5000;
            PRAGMA journal_size_limit=16777216;
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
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
            CREATE INDEX IF NOT EXISTS triggers_watching ON triggers(id) WHERE json_extract(value,'$.watching')=1;
            CREATE INDEX IF NOT EXISTS opening_transitions ON events(id) WHERE kind IN ('OPENING_PAUSED','OPENING_RESUMED');
        ''')
        with self.lock:
            self.initialize_public()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        with self.lock:
            self._ro_cache.clear()
            self._inst_cd_cache = None
            self._inst_cd_active_cache = None
            self.db.close()
            self.closed = True

    @contextmanager
    def transaction(self):
        with self.lock:
            # Nested journal writes participate in the outer atomic batch. The
            # RLock prevents another thread from borrowing this transaction.
            if self.db.in_transaction:
                yield
                return
            self._txn_baseline_dirty = False
            self._txn_meta_dirty = set()
            self._txn_start_changes = self.db.total_changes
            self.db.execute('BEGIN IMMEDIATE')
            try:
                yield
                self.db.execute('COMMIT')
            except BaseException:
                self._ro_cache.clear()
                self._inst_cd_cache = None
                self._inst_cd_active_cache = None
                if self.db.in_transaction:
                    self.db.execute('ROLLBACK')
                raise
            finally:
                self._txn_baseline_dirty = False
                self._txn_meta_dirty = set()

    def _read_projection(self, key, project):
        with self.lock:
            in_txn = self.db.in_transaction
            if not in_txn or key not in self._txn_meta_dirty:
                rev_row = self.db.execute('SELECT rev FROM meta_revision WHERE key=?', (key,)).fetchone()
                version = rev_row[0] if rev_row else 0
                cached = self._ro_cache.get((key, project))
                if cached is not None and cached[0] == version:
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

    def meta(self, key, default=None):
        if key in PUBLIC_KEYS:
            return self.read_public(key,default)
        with self.lock:
            row = self.db.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone()
            return json.loads(row[0]) if row else default

    def set_meta(self, key, value):
        if key in PUBLIC_KEYS:
            with self.lock:
                if self.db.in_transaction:
                    before = self.db.total_changes
                    out = self.write_public(key,value)
                    self._inst_cd_safe_changes += self.db.total_changes - before
                    return out
                with self.transaction():
                    before = self.db.total_changes
                    out = self.write_public(key,value)
                    self._inst_cd_safe_changes += self.db.total_changes - before
                    return out
        with self.lock:
            if self.db.in_transaction:
                self._txn_meta_dirty.add(key)
            before = self.db.total_changes
            self.db.execute('INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,encode(value)))
            if key != 'instrument_cooldowns':
                self._inst_cd_safe_changes += self.db.total_changes - before
            for cache_key in [entry for entry in self._ro_cache if entry[0] == key]:
                del self._ro_cache[cache_key]

    def assert_startable(self):
        if self.meta('state') == 'HALTED':
            raise ValueError('HALTED_manual_clear_required')

    def event(self, kind, value=None, cid=None):
        with self.lock:
            before = self.db.total_changes
            self.db.execute('INSERT INTO events(at,cid,kind,value) VALUES (?,?,?,?)',
                            (time.time(), cid, kind, encode(value or {})))
            self._inst_cd_safe_changes += self.db.total_changes - before

    def events(self):
        with self.lock:
            return [dict(r) for r in self.db.execute('SELECT * FROM events ORDER BY id')]

    def order_events(self, cid):
        with self.lock:
            return [dict(r) for r in self.db.execute('SELECT * FROM events WHERE cid=? ORDER BY id',(cid,))]

    def order(self, cid):
        with self.lock:
            row = self.db.execute('SELECT value FROM orders WHERE cid=?',(cid,)).fetchone()
            return json.loads(row[0]) if row else None

    def raw_order(self, cid):
        with self.lock:
            row = self.db.execute('SELECT value FROM orders WHERE cid=?', (cid,)).fetchone()
            return row[0] if row else None

    def _inst_cd_ver_locked(self):
        dv = self.db.execute('PRAGMA data_version').fetchone()[0]
        return (dv, self.db.total_changes - self._inst_cd_safe_changes)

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
            if (self.db.total_changes - self._inst_cd_safe_changes) != cache[0][1]:
                return False
            dv = self.db.execute('PRAGMA data_version').fetchone()[0]
            return dv == cache[0][0]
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
            before = self.db.total_changes
            self.db.execute('INSERT INTO orders VALUES (?,?) ON CONFLICT(cid) DO UPDATE SET value=excluded.value',
                            (order['cid'], encoded))
            if harmless:
                self._inst_cd_safe_changes += self.db.total_changes - before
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
            decode = json.loads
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
        yield from self._pages('orders', ' AND '.join(terms) or '1', params, page_size)

    def recent_rejections(self, since, ignore_cids):
        sql = """SELECT count(*), count(CASE WHEN json_extract(value,'$.state')='REJECTED'
                                  OR coalesce(json_type(value,'$.state'),'') != 'text'
                                  OR json_extract(value,'$.rejected')
                                  OR coalesce(json_type(value,'$.rejected'),'false') NOT IN
                                     ('false','true','integer','real') THEN 1 END)
                 FROM orders WHERE coalesce(json_extract(value,'$.sent_ms'),json_extract(value,'$.sent_persisted_ms'),0)>=?
                 AND coalesce(json_type(value,'$.post_only_cancelled'),'') != 'true'"""
        args = [since]
        if ignore_cids:
            sql += ' AND cid NOT IN (' + ','.join('?' for _ in ignore_cids) + ')'
            args.extend(ignore_cids)
        with self.lock:
            return tuple(self.db.execute(sql, args).fetchone())

    def all_orders(self, **filters):
        """Explicit materialized export; runtime consumers use iter_orders."""
        return list(self.iter_orders(**filters))

    def pair(self, value):
        with self.transaction():
            before = self.db.total_changes
            self.db.execute('INSERT INTO pairs VALUES (?,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value',(value['id'],encode(value)))
            self._inst_cd_safe_changes += self.db.total_changes - before
            cooldown = cooldown_for(value)
            if cooldown:
                key, until = cooldown
                rows = self.meta('pair_cooldowns', {})
                if until > rows.get(key, 0):
                    rows[key] = until
                    self.set_meta('pair_cooldowns', rows)

    def add_baseline_samples(self, rows, now, active=lambda: True):
        rows = iter(rows)
        while True:
            batch = list(islice(rows, 256))
            if not batch:
                break
            with active_transaction(self, active) as accepted:
                if not accepted:
                    return False
                self._txn_baseline_dirty = True
                before = self.db.total_changes
                self.db.executemany('INSERT OR IGNORE INTO baseline_samples VALUES (?,?,?,?)', batch)
                self._inst_cd_safe_changes += self.db.total_changes - before
        # A restart can leave millions of expired rows. Never delete them in a
        # single account-blocking transaction. Tombstone revisions prevent ABA.
        while True:
            with active_transaction(self, active) as accepted:
                if not accepted:
                    return False
                self._txn_baseline_dirty = True
                before = self.db.total_changes
                removed = self.db.execute('DELETE FROM baseline_samples WHERE rowid IN '
                    '(SELECT rowid FROM baseline_samples WHERE at < ? LIMIT 128)',
                    (now-RETENTION_SECONDS,)).rowcount
                self._inst_cd_safe_changes += self.db.total_changes - before
            if removed < 128:
                return True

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
            own = not self.db.in_transaction
            if not own and not self._baseline_snapshot:
                # 事务内严禁写缓存；仅当本事务未修改 baseline_samples 且触发器 revision 证明无未提交变动时只读复用已提交缓存。
                if not self._txn_baseline_dirty and previous is not None:
                    revision = self.baseline_revision(key)
                    unhooked = (type(self).baseline_samples is Store.baseline_samples
                                and 'baseline_samples' not in vars(self))
                    edit_clean = (revision[1] == previous.revision[1]
                                  or (revision[2] is not None and revision[2] < previous.since))
                    # Case A：触发器证明该 key 无任何新增（inserted 相等）且历史窗口内无编辑，即使 until 超过 previous.until 也不存在新样本。
                    if (unhooked and edit_clean and previous.since <= since <= until
                            and revision[0] == previous.revision[0]):
                        return revision, True, []
                    if (edit_clean and self.db.total_changes == self._txn_start_changes
                            and previous.since <= since <= previous.until <= until
                            and revision[0] >= previous.revision[0]):
                        rows = [r for r in self.baseline_samples(key, previous.until, until) if r[0] > previous.until]
                        if len(rows) == revision[0] - previous.revision[0]:
                            return revision, True, rows
                # Never cache uncommitted data: rollback can reuse the same
                # revision number with different rows (including in send gates).
                return None, False, self.baseline_samples(key, since, until)
            if own:
                self.db.execute('BEGIN')
            try:
                revision = self.baseline_revision(key)
                unhooked = (type(self).baseline_samples is Store.baseline_samples
                            and 'baseline_samples' not in vars(self))
                if (unhooked and previous is not None and previous.since <= since <= until <= previous.until
                        and revision[0] == previous.revision[0]
                        and (revision[1] == previous.revision[1]
                             or (revision[2] is not None and revision[2] < previous.since))):
                    return revision, True, []
                if (previous is not None and previous.since <= since <= previous.until <= until
                        and revision[0] >= previous.revision[0]
                        and (revision[1] == previous.revision[1]
                             or (revision[2] is not None and revision[2] < previous.since))):
                    rows = [r for r in self.baseline_samples(key, previous.until, until) if r[0] > previous.until]
                    if len(rows) == revision[0]-previous.revision[0]:
                        return revision, True, rows
                return revision, False, self.baseline_samples(key, since, until)
            finally:
                if own:
                    self.db.execute('ROLLBACK')

    def checkpoint_wal(self, active=lambda: True):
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
        if not row or row[0] != 0 or row[1] < 0 or row[2] != row[1] or (row[1] == 0 and wal_size <= 16 * 1024 * 1024):
            return
        with self.lock:
            if self.closed or not active():
                return
            try:
                if self.db.in_transaction:
                    return
                self.db.execute('PRAGMA busy_timeout=0')
                try:
                    self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
                finally:
                    self.db.execute('PRAGMA busy_timeout=5000')
            except sqlite3.Error:
                pass

    @contextmanager
    def baseline_reader(self):
        if self._baseline_path is None:
            yield None
            return
        conn = sqlite3.connect(self._baseline_path.as_uri()+'?mode=ro', uri=True,
                               isolation_level=None, timeout=.05)
        try:
            conn.execute('PRAGMA query_only=ON')
            conn.execute('PRAGMA cache_size=-4096')
            yield BaselineReader(conn)
        finally:
            conn.close()

    def baseline_samples(self, key, since, until):
        with self.lock:
            return [(r[0],r[1]) for r in self.db.execute(
                'SELECT at,bps FROM baseline_samples WHERE pair_key=? AND bucket>=? AND bucket<=? '
                'AND at>=? AND at<=? ORDER BY bucket',
                (key,int(since//SAMPLE_SECONDS),int(until//SAMPLE_SECONDS),since,until))]

    def get_pair(self, pair_id):
        with self.lock:
            row = self.db.execute('SELECT value FROM pairs WHERE id=?', (pair_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def iter_pairs(self, active=False, *, exclude_states=(), page_size=64):
        if active and not exclude_states:
            yield from self._pages('pairs', "coalesce(json_extract(value,'$.state'),'') NOT IN ('CLOSED','SHADOW','SKIPPED')",
                                   (), page_size, active_pairs=True)
            return
        excluded = tuple(set(exclude_states) | ({'CLOSED','SHADOW','SKIPPED'} if active else set()))
        where = "coalesce(json_extract(value,'$.state'),'') NOT IN ("+','.join('?' for _ in excluded)+')' if excluded else '1'
        yield from self._pages('pairs', where, excluded, page_size)

    def pairs(self, active=False):
        return list(self.iter_pairs(active))

    def claim(self, identity, value):
        with self.lock:
            before = self.db.total_changes
            cur = self.db.execute('INSERT OR IGNORE INTO triggers VALUES (?,?)',(identity,encode(value)))
            self._inst_cd_safe_changes += self.db.total_changes - before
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
                before = self.db.total_changes
                self.db.execute("""UPDATE pairs SET value=json_set(value,'$.state','SKIPPED')
                                   WHERE id=? AND json_extract(value,'$.state')='OPENING'""", (pair_id,))
                self._inst_cd_safe_changes += self.db.total_changes - before
                trigger['abandoned_pair_id'] = trigger.pop('pair_id')
            if trigger.get('watching'):
                trigger['watching'] = False
            trigger['skip_reason'] = reason
            before = self.db.total_changes
            self.db.execute('INSERT INTO triggers VALUES (?,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value',
                            (identity, encode(trigger)))
            self._inst_cd_safe_changes += self.db.total_changes - before
            if reason in SKIP_REASONS:
                counts = self.meta('opening_skip_counts', {})
                counts[reason] = counts.get(reason, 0)+1
                self.set_meta('opening_skip_counts', counts)
            self.event('SKIP', dict(id=identity, reason=reason, **details))

    def mark_watching(self, identity):
        with self.transaction():
            before = self.db.total_changes
            updated = self.db.execute("""UPDATE triggers SET value=json_set(value,'$.watching',json('true'))
                WHERE id=? AND json_extract(value,'$.skip_reason') IS NULL
                AND json_extract(value,'$.pair_id') IS NULL""", (identity,))
            self._inst_cd_safe_changes += self.db.total_changes - before
            if updated.rowcount != 1:
                raise ValueError('watch_claim_changed')

    def watch_pause_epoch(self):
        """用暂停/恢复日志序号识别两次复核之间已经结束的暂停。"""
        with self.lock:
            return self.db.execute("""SELECT coalesce(max(id),0) FROM events
                WHERE kind IN ('OPENING_PAUSED','OPENING_RESUMED')""").fetchone()[0]

    def complete_watch_open(self, identity, pair_id):
        with self.transaction():
            before = self.db.total_changes
            updated = self.db.execute("""UPDATE triggers SET value=json_set(value,'$.watching',json('false'),'$.pair_id',?)
                WHERE id=? AND json_extract(value,'$.watching')=1 AND json_extract(value,'$.skip_reason') IS NULL""",
                (pair_id, identity))
            self._inst_cd_safe_changes += self.db.total_changes - before
            if updated.rowcount != 1:
                raise ValueError('watch_claim_changed')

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


class BaselineReader:
    """One thread/round, own bounded page cache and short WAL read snapshots."""
    _baseline_snapshot = True
    baseline_samples = Store.baseline_samples
    baseline_revision = Store.baseline_revision
    baseline_revisions = Store.baseline_revisions
    baseline_window = Store.baseline_window

    def __init__(self, conn):
        self.db = conn
        self.lock = threading.RLock()

    @contextmanager
    def snapshot(self):
        self.db.execute('BEGIN')
        try:
            yield
        finally:
            self.db.execute('ROLLBACK')

    def iter_baseline_windows(self, keys, since, until, entries, active=lambda: True, zero_verified=None):
        """单次 WAL 快照内批量取 revision 与增量样本；全量回退逐 key 流式返回，维持有界内存。"""
        if (not self.db.in_transaction
                or type(self).baseline_samples is not Store.baseline_samples
                or 'baseline_samples' in vars(self)):
            for key in keys:
                with self.lock:
                    if not active():
                        return
                    rev, inc, rows = self.baseline_window(key, since, until, entries.get(key))
                yield key, rev, inc, rows
            return
        with self.lock:
            if not active():
                return
            revisions = self.baseline_revisions(keys)
            sub_set = set()
            inc_keys = []
            zero_keys = []
            zero_empty = set()
            for key in keys:
                rev = revisions[key]
                entry = entries.get(key)
                if rev != (0, 0, None) and zero_verified is not None:
                    zero_verified.discard(key)
                if entry is not None and (rev[1] == entry.revision[1] or (rev[2] is not None and rev[2] < entry.since)):
                    if entry.since <= since <= until <= entry.until and rev[0] == entry.revision[0]:
                        sub_set.add(key)
                        continue
                    if entry.since <= since <= entry.until <= until and rev[0] >= entry.revision[0]:
                        inc_keys.append(key)
                        continue
                if rev == (0, 0, None):
                    if zero_verified is not None and key in zero_verified:
                        zero_empty.add(key)
                    else:
                        zero_keys.append(key)
            inc_ready = {}
            batch_inc = [k for k in inc_keys if 0 <= until - entries[k].until <= 90]
            if batch_inc:
                min_prev_until = min(entries[k].until for k in batch_inc)
                inc_set = set(batch_inc)
                grouped = {}
                for pk, bkt, at_val, bps_val in self.db.execute(
                    'SELECT pair_key, bucket, at, bps FROM baseline_samples WHERE at>? AND at<=?',
                    (min_prev_until, until),
                ):
                    if pk in inc_set:
                        grouped.setdefault(pk, []).append((bkt, at_val, bps_val))
                b_hi = int(until // SAMPLE_SECONDS)
                for key in batch_inc:
                    entry = entries[key]
                    rev = revisions[key]
                    b_lo = int(entry.until // SAMPLE_SECONDS)
                    matched = grouped.get(key)
                    if matched:
                        if len(matched) > 1:
                            matched.sort()
                        rows = [(at_val, bps_val) for bkt, at_val, bps_val in matched
                                if b_lo <= bkt <= b_hi and at_val > entry.until]
                    else:
                        rows = []
                    if len(rows) == rev[0] - entry.revision[0]:
                        inc_ready[key] = rows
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
        for key in keys:
            with self.lock:
                if not active():
                    return
                rev = revisions[key]
                if key in sub_set:
                    yield key, rev, True, []
                elif key in inc_ready:
                    yield key, rev, True, inc_ready.pop(key)
                elif key in zero_empty:
                    yield key, rev, False, []
                else:
                    entry = entries.get(key)
                    if (entry is not None and entry.since <= since <= entry.until <= until
                            and rev[0] >= entry.revision[0]
                            and (rev[1] == entry.revision[1]
                                 or (rev[2] is not None and rev[2] < entry.since))):
                        rows = [r for r in self.baseline_samples(key, entry.until, until) if r[0] > entry.until]
                        if len(rows) == rev[0] - entry.revision[0]:
                            yield key, rev, True, rows
                            continue
                    yield key, rev, False, self.baseline_samples(key, since, until)
