"""Crash-durable SQLite journal; a lock serializes commits from both IOC workers."""
import hashlib
import json
import math
import os
import re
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
from tools.fill_sim.core import dec
from .security import REDACTOR
from ._parse import (
    FrozenDict,
    FrozenList,
    NONTERMINAL,
    PlannerBaselineRow,
    coerce_nonneg_float,
    coerce_pos_float,
    fast_clean_txn_probes_enabled,
    fast_exposure_delta_enabled,
    fast_exposure_override_enabled,
    fast_exposure_rows_enabled,
    fast_journal_fp_enabled,
    fast_orders_aux_delta_enabled,
    fast_ownership_delta_enabled,
    fast_txn_meta_readonly_enabled,
    freeze_json_strict,
    has_fill_evidence,
    method_unhooked,
    record_fast_path,
    safe_json_loads as _safe_json_loads,
    send_latency_trim_enabled,
    stage1_perf_fast_path_enabled,
    stage15_perf_fast_path_enabled,
    stage3_perf_fast_path_enabled,
    stage3c_perf_fast_path_enabled,
    stage3d_perf_fast_path_enabled,
    strict_json_loads as _strict_json_loads,
)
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
from .public_store import PublicStore, PUBLIC_KEYS, ticker_row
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
_ORDER_FP_HARMLESS_STATES = frozenset(('INTENT', 'SENT', 'ACK', 'UNKNOWN', 'SHADOW', 'UNSENT'))
_NON_EXCLUDED_ORDERS_EXCLUDED = frozenset(('SHADOW', 'UNSENT'))
_NON_EXCLUDED_ORDERS_MAX_ROWS = 4096
_NON_EXCLUDED_ORDERS_MAX_BYTES = 16 * 1024 * 1024
_HOT_META_REV_PREFETCH_KEYS = (
    'external_contracts',
    'account_snapshot',
    'account_equity_baseline',
    'account_equity_current',
    'liabilities',
    'liability_attribution',
    'external_income',
    'account_snapshot_version',
    'account_snapshot_error',
    'external_attribution_revision',
    'equity_baseline_revision',
    'program_funding_ownership',
    'external_liability_active',
    'external_liability_allowances',
    'program_crash_claims',
    'usdc_liability_zero_at',
    'runtime_config',
    'state',
    'stop_locks',
    'flatten_requested',
    'position_mismatch',
    'stop_reason',
    'open_slot',
)
_HOT_META_REV_PREFETCH_SET = frozenset(_HOT_META_REV_PREFETCH_KEYS)
_TXN_ORDER_OPS_MAX = 16
_JSON_SCALAR_TYPES = (str, int, float, bool, type(None))


_ORDERS_OR_REV_TOKEN_RE = re.compile(r'\b(?:orders|table_revision)\b', re.IGNORECASE)
_ORDERS_OR_REV_QUOTED_DML_RE = re.compile(
    r"(?:into|update|from)\s+(?:main\s*\.\s*)?'(?:orders|table_revision)'",
    re.IGNORECASE,
)
_TRUSTED_ZERO_TRIGGER_TABLES = frozenset((
    'table_revision', 'meta_revision', 'baseline_revision', 'baseline_state_revision',
    'events', 'triggers', 'manual_open_requests',
    'pair_extra_trigger_refs', 'pair_trigger_audit_dirty',
    'public_round', 'baseline_quotes', 'market_tickers', 'schema_migrations',
))
_TRUSTED_TEMP_GUARDED_TABLES = (
    'orders', 'pairs', 'meta', 'baseline_samples', 'baseline_state',
    'table_revision', 'meta_revision', 'baseline_revision', 'baseline_state_revision',
    'events', 'triggers', 'manual_open_requests',
    'pair_extra_trigger_refs', 'pair_trigger_audit_dirty',
    'public_round', 'baseline_quotes', 'market_tickers', 'schema_migrations',
)


def _strip_sql_comments(sql):
    """按词法顺序剥离单引号字面量之外的行注释（--）与块注释（/*...*/），防止注释内含单引号破坏引号配对。"""
    out = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(sql[i:j])
            i = j
        elif ch == '-' and i + 1 < n and sql[i + 1] == '-':
            j = sql.find('\n', i + 2)
            i = n if j < 0 else j + 1
            out.append(' ')
        elif ch == '/' and i + 1 < n and sql[i + 1] == '*':
            j = sql.find('*/', i + 2)
            i = n if j < 0 else j + 2
            out.append(' ')
        else:
            out.append(ch)
            i += 1
    return ''.join(out)


def _normalize_trigger_sql(sql):
    """规范化触发器 SQL：先剥离非字面量注释，仅在单引号字面量外折叠空白与常见标点间距并转小写，严格保留字面量大小写。"""
    cleaned = _strip_sql_comments(sql)
    parts = re.split(r"('(?:''|[^'])*')", cleaned)
    out = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            out.append(part)
        else:
            chunk = re.sub(r'\s+', ' ', part).lower()
            chunk = re.sub(r'\s*([(),=+\-;!<>])\s*', r'\1', chunk)
            out.append(chunk)
    norm = ''.join(out).strip().rstrip(';')
    if norm.startswith('create trigger if not exists '):
        norm = 'create trigger ' + norm[len('create trigger if not exists '):]
    return norm


def _trigger_sql_mentions_orders_or_rev(sql):
    """先按词法剥离注释，再检测非字面量 orders/table_revision 词边界以及单引号 DML 表名（如 INSERT INTO 'orders'）。"""
    cleaned = _strip_sql_comments(sql)
    if _ORDERS_OR_REV_QUOTED_DML_RE.search(cleaned):
        return True
    parts = re.split(r"('(?:''|[^'])*')", cleaned)
    non_literal = ' '.join(part for idx, part in enumerate(parts) if idx % 2 == 0)
    return bool(_ORDERS_OR_REV_TOKEN_RE.search(non_literal))


def _validate_and_clone_json(value, *, _depth=0, freeze=False):
    """校验纯 JSON 树并返回独立副本（freeze=True 时一步构造不可变 FrozenDict/FrozenList），拒绝未知可变对象与超深递归。"""
    if _depth > 64:
        return None, False
    kind = type(value)
    if kind in _JSON_SCALAR_TYPES:
        return value, True
    if kind in (dict, FrozenDict):
        out = {}
        for k, v in value.items():
            if type(k) is not str:
                return None, False
            cv, ok = _validate_and_clone_json(v, _depth=_depth + 1, freeze=freeze)
            if not ok:
                return None, False
            out[k] = cv
        return (FrozenDict(out) if freeze else out), True
    if kind in (list, FrozenList):
        out = []
        for v in value:
            cv, ok = _validate_and_clone_json(v, _depth=_depth + 1, freeze=freeze)
            if not ok:
                return None, False
            out.append(cv)
        return (FrozenList(out) if freeze else out), True
    return None, False


def _clone_json_tree(value):
    """高速纯 JSON 树深拷贝（兼容 FrozenDict/FrozenList，每次迭代返回完全独立的普通可变 dict/list）。"""
    kind = type(value)
    if kind in (dict, FrozenDict):
        return {k: _clone_json_tree(v) for k, v in value.items()}
    if kind in (list, FrozenList):
        return [_clone_json_tree(v) for v in value]
    return value


class _PoisonedDBProxy:
    """回滚失败后替换 Store.db 的全入口隔离代理（正常路径零开销不启用；仅保留 close() 用于释放句柄）。"""
    __slots__ = ('_raw',)

    def __init__(self, raw):
        object.__setattr__(self, '_raw', raw)

    def close(self):
        return object.__getattribute__(self, '_raw').close()

    def __getattr__(self, name):
        raise sqlite3.OperationalError('transaction_rollback_failed')

    def __setattr__(self, name, value):
        raise sqlite3.OperationalError('transaction_rollback_failed')


class _NonExcludedOrdersCache:
    """有界非排除订单（state NOT IN SHADOW/UNSENT）增量缓存，严格按 rowid > 0 升序维护。"""
    __slots__ = (
        'orders_rev', 'data_version', 'schema_version', 'temp_schema_version', 'rev_epoch',
        'rows_by_cid', 'max_rowid', 'total_bytes', 'snapshot', 'raw_snapshot',
        'cache_gen', 'recent_deltas', 'has_raw',
    )

    def __init__(self, orders_rev, data_version, schema_version, temp_schema_version, rev_epoch,
                 rows_by_cid, max_rowid, total_bytes, cache_gen=0, has_raw=False):
        self.orders_rev = orders_rev
        self.data_version = data_version
        self.schema_version = schema_version
        self.temp_schema_version = temp_schema_version
        self.rev_epoch = rev_epoch
        self.rows_by_cid = rows_by_cid
        self.max_rowid = max_rowid
        self.total_bytes = total_bytes
        self.snapshot = None
        self.raw_snapshot = None
        self.cache_gen = cache_gen
        self.recent_deltas = deque(maxlen=16)
        self.has_raw = bool(has_raw)


def _orders_cache_store_raw() -> bool:
    """仅在 S3/S3B/S5/S13/S16/S15 任一快路径启用时在非排除订单缓存中保留原始 JSON 字符串，关开关零额外内存开销。"""
    return (
        fast_exposure_rows_enabled()
        or fast_exposure_delta_enabled()
        or fast_ownership_delta_enabled()
        or fast_orders_aux_delta_enabled()
        or fast_exposure_override_enabled()
    )
_EXPECTED_ORDERS_TRIGGER_SQL = {
    name: _normalize_trigger_sql(sql)
    for name, sql in {
        'orders_insert': (
            "create trigger orders_insert after insert on orders begin "
            "insert into table_revision(name,rev) values ('orders',1) "
            "on conflict(name) do update set rev=rev+1; end"
        ),
        'orders_update': (
            "create trigger orders_update after update on orders begin "
            "insert into table_revision(name,rev) values ('orders',1) "
            "on conflict(name) do update set rev=rev+1; end"
        ),
        'orders_delete': (
            "create trigger orders_delete after delete on orders begin "
            "insert into table_revision(name,rev) values ('orders',1) "
            "on conflict(name) do update set rev=rev+1; end"
        ),
    }.items()
}
_EXPECTED_PAIRS_TRIGGER_SQL = {
    name: _normalize_trigger_sql(sql)
    for name, sql in {
        'pairs_insert': (
            "create trigger pairs_insert after insert on pairs begin "
            "insert into table_revision(name,rev) values ('pairs',1) "
            "on conflict(name) do update set rev=rev+1; end"
        ),
        'pairs_update': (
            "create trigger pairs_update after update on pairs begin "
            "insert into table_revision(name,rev) values ('pairs',1) "
            "on conflict(name) do update set rev=rev+1; end"
        ),
        'pairs_delete': (
            "create trigger pairs_delete after delete on pairs begin "
            "insert into table_revision(name,rev) values ('pairs',1) "
            "on conflict(name) do update set rev=rev+1; end"
        ),
    }.items()
}
_EXPECTED_AUX_SCHEMA_TRIGGERS = {
    'pairs': {
        name: _normalize_trigger_sql(sql)
        for name, sql in {
            'pairs_extra_ref_ins': (
                "CREATE TRIGGER pairs_extra_ref_ins AFTER INSERT ON pairs BEGIN "
                "DELETE FROM pair_extra_trigger_refs WHERE pair_id = NEW.id; "
                "DELETE FROM pair_trigger_audit_dirty WHERE pair_id = NEW.id; "
                "INSERT OR IGNORE INTO pair_trigger_audit_dirty(pair_id) "
                "SELECT NEW.id "
                "WHERE instr(NEW.value, '\\u00') > 0 "
                "OR (instr(NEW.value, 'trigger_id') > 0 "
                "AND instr(substr(NEW.value, instr(NEW.value, 'trigger_id') + 10), 'trigger_id') > 0); "
                "END"
            ),
            'pairs_extra_ref_upd': (
                "CREATE TRIGGER pairs_extra_ref_upd AFTER UPDATE OF id, value ON pairs BEGIN "
                "DELETE FROM pair_extra_trigger_refs WHERE pair_id = OLD.id OR pair_id = NEW.id; "
                "DELETE FROM pair_trigger_audit_dirty WHERE pair_id = OLD.id OR pair_id = NEW.id; "
                "INSERT OR IGNORE INTO pair_trigger_audit_dirty(pair_id) "
                "SELECT NEW.id "
                "WHERE instr(NEW.value, '\\u00') > 0 "
                "OR (instr(NEW.value, 'trigger_id') > 0 "
                "AND instr(substr(NEW.value, instr(NEW.value, 'trigger_id') + 10), 'trigger_id') > 0); "
                "END"
            ),
            'pairs_extra_ref_del': (
                "CREATE TRIGGER pairs_extra_ref_del AFTER DELETE ON pairs BEGIN "
                "DELETE FROM pair_extra_trigger_refs WHERE pair_id = OLD.id; "
                "DELETE FROM pair_trigger_audit_dirty WHERE pair_id = OLD.id; "
                "END"
            ),
        }.items()
    },
    'meta': {
        name: _normalize_trigger_sql(sql)
        for name, sql in {
            'meta_insert': (
                "CREATE TRIGGER meta_insert AFTER INSERT ON meta BEGIN "
                "INSERT INTO meta_revision(key,rev) VALUES (NEW.key,1) "
                "ON CONFLICT(key) DO UPDATE SET rev=rev+1; END"
            ),
            'meta_delete': (
                "CREATE TRIGGER meta_delete AFTER DELETE ON meta BEGIN "
                "INSERT INTO meta_revision(key,rev) VALUES (OLD.key,1) "
                "ON CONFLICT(key) DO UPDATE SET rev=rev+1; END"
            ),
            'meta_update': (
                "CREATE TRIGGER meta_update AFTER UPDATE ON meta BEGIN "
                "INSERT INTO meta_revision(key,rev) VALUES (OLD.key,1) "
                "ON CONFLICT(key) DO UPDATE SET rev=rev+1; "
                "INSERT INTO meta_revision(key,rev) VALUES (NEW.key,1) "
                "ON CONFLICT(key) DO UPDATE SET rev=rev+1; END"
            ),
        }.items()
    },
    'baseline_samples': {
        name: _normalize_trigger_sql(sql)
        for name, sql in {
            'baseline_insert': (
                "CREATE TRIGGER baseline_insert AFTER INSERT ON baseline_samples BEGIN "
                "INSERT INTO baseline_revision(pair_key,inserted) VALUES (NEW.pair_key,1) "
                "ON CONFLICT(pair_key) DO UPDATE SET inserted=inserted+1; END"
            ),
            'baseline_delete': (
                "CREATE TRIGGER baseline_delete AFTER DELETE ON baseline_samples BEGIN "
                "INSERT INTO baseline_revision(pair_key,edited,edited_at) VALUES (OLD.pair_key,1,OLD.at) "
                "ON CONFLICT(pair_key) DO UPDATE SET edited=edited+1,"
                "edited_at=max(coalesce(edited_at,excluded.edited_at),excluded.edited_at); END"
            ),
            'baseline_update': (
                "CREATE TRIGGER baseline_update AFTER UPDATE ON baseline_samples BEGIN "
                "INSERT INTO baseline_revision(pair_key,edited,edited_at) VALUES (OLD.pair_key,1,OLD.at) "
                "ON CONFLICT(pair_key) DO UPDATE SET edited=edited+1,"
                "edited_at=max(coalesce(edited_at,excluded.edited_at),excluded.edited_at);"
                "INSERT INTO baseline_revision(pair_key,edited,edited_at) VALUES (NEW.pair_key,1,NEW.at) "
                "ON CONFLICT(pair_key) DO UPDATE SET edited=edited+1,"
                "edited_at=max(coalesce(edited_at,excluded.edited_at),excluded.edited_at); END"
            ),
        }.items()
    },
    'baseline_state': {
        name: _normalize_trigger_sql(sql)
        for name, sql in {
            'baseline_state_rev_ins': (
                "CREATE TRIGGER baseline_state_rev_ins AFTER INSERT ON baseline_state BEGIN "
                "INSERT INTO baseline_state_revision(key, rev) VALUES (NEW.key, 1) "
                "ON CONFLICT(key) DO UPDATE SET rev = rev + 1; END"
            ),
            'baseline_state_rev_upd': (
                "CREATE TRIGGER baseline_state_rev_upd AFTER UPDATE ON baseline_state BEGIN "
                "INSERT INTO baseline_state_revision(key, rev) VALUES (NEW.key, 1) "
                "ON CONFLICT(key) DO UPDATE SET rev = rev + 1; "
                "INSERT INTO baseline_state_revision(key, rev) "
                "SELECT OLD.key, 1 WHERE OLD.key != NEW.key "
                "ON CONFLICT(key) DO UPDATE SET rev = rev + 1; END"
            ),
            'baseline_state_rev_del': (
                "CREATE TRIGGER baseline_state_rev_del AFTER DELETE ON baseline_state BEGIN "
                "INSERT INTO baseline_state_revision(key, rev) VALUES (OLD.key, 1) "
                "ON CONFLICT(key) DO UPDATE SET rev = rev + 1; END"
            ),
        }.items()
    },
}


def _order_fp_excluded_raw(raw):
    """基于实际落库 JSON 文本严格判定订单绝对不进入 journal_fingerprint（含 6 状态白名单与严格零成交校验）。"""
    if not isinstance(raw, str):
        return False
    try:
        obj = _strict_json_loads(raw)
    except (ValueError, TypeError, RecursionError):
        return False
    if not isinstance(obj, dict):
        return False
    state = obj.get('state')
    if not isinstance(state, str) or state not in _ORDER_FP_HARMLESS_STATES:
        return False
    if 'filled' not in obj:
        return False
    raw_filled = obj['filled']
    if raw_filled is None or isinstance(raw_filled, (bool, dict, list)):
        return False
    if isinstance(raw_filled, float) and not math.isfinite(raw_filled):
        return False
    try:
        d = dec(raw_filled)
    except (ValueError, TypeError, ArithmeticError):
        return False
    return d.is_finite() and d == 0


_JOURNAL_FILL_FP_HARMLESS_STATES = frozenset(('SHADOW', 'UNSENT', 'INTENT'))


def _order_fill_fp_harmless_single(raw):
    """S4 白名单：严格判定单条落库 JSON 对 journal_positions 绝对零影响（仅 SHADOW/UNSENT/INTENT、filled==0 且无成交证据）。"""
    if not isinstance(raw, str):
        return False
    try:
        obj = _strict_json_loads(raw)
    except (ValueError, TypeError, RecursionError):
        return False
    if not isinstance(obj, dict):
        return False
    state = obj.get('state')
    if type(state) is not str or state not in _JOURNAL_FILL_FP_HARMLESS_STATES:
        return False
    if 'filled' not in obj:
        return False
    raw_filled = obj['filled']
    if raw_filled is None or isinstance(raw_filled, (bool, dict, list)):
        return False
    if isinstance(raw_filled, float) and not math.isfinite(raw_filled):
        return False
    try:
        d = dec(raw_filled)
    except (ValueError, TypeError, ArithmeticError):
        return False
    if not (d.is_finite() and d == 0):
        return False
    if has_fill_evidence(obj):
        return False
    if state == 'INTENT':
        inst = obj.get('instrument')
        if not isinstance(inst, dict):
            return False
        mkt = inst.get('market')
        if not isinstance(mkt, dict):
            return False
        if type(mkt.get('exchange')) is not str or type(inst.get('symbol')) is not str:
            return False
        if type(obj.get('position_side')) is not str:
            return False
        if 'pair_id' not in obj or type(obj.get('pair_id')) not in (str, int, type(None)):
            return False
        if type(obj.get('leg')) not in (int, str, type(None)):
            return False
        if type(obj.get('reduce_only')) is not bool:
            return False
    return True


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
        self.global_clear_epoch = 0
        self.key_epochs = {}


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


_WINDOW_PROOF_LIMIT = 32768
_WINDOW_PROOF_PER_KEY_LIMIT = 8
_WINDOW_PROOF_LOCK = threading.Lock()
_NO_TICKER_UPDATE = object()


def _effective_window_proof_limit():
    lim = _WINDOW_PROOF_LIMIT
    if lim == 32768 and not stage3c_perf_fast_path_enabled():
        return 16384
    return lim


def _build_market_tickers_cache(rows_iter):
    cache = {}
    mids = {}
    vols = {}
    raw_mids = {}
    for r in rows_iter:
        k = r[0]
        row_d = FrozenDict(ticker_row(r))
        cache[k] = row_d
        vols[k] = coerce_nonneg_float(r[2])
        if isinstance(k, str) and k.startswith('lighter|'):
            mids[k] = 0.0
        else:
            raw_m = r[1]
            mids[k] = coerce_pos_float(raw_m)
            if raw_m is not None:
                raw_mids[k] = raw_m
    return cache, (mids, vols, raw_mids)


class _ProofMap(OrderedDict):
    """保持 O(1) LRU 移动与淘汰，同时维持普通 dict 的无序相等语义。"""
    __eq__ = dict.__eq__
    __ne__ = dict.__ne__

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._diag = {}
        self._mutation_seq = 0

    def copy(self):
        return dict(self)

    def mutation_seq(self):
        with _WINDOW_PROOF_LOCK:
            return self._mutation_seq


def _touch_proof_key(proofs, key, recent):
    if isinstance(proofs, OrderedDict):
        proofs.move_to_end(key)
    else:
        proofs.pop(key, None)
        proofs[key] = recent


def _touch_inner_proof(proofs, key, recent, proof):
    if len(recent) > 1 and next(reversed(recent)) != proof:
        if stage3d_perf_fast_path_enabled():
            recent[proof] = recent.pop(proof)
            _touch_proof_key(proofs, key, recent)
        else:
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


def _clear_window_proofs_locked(proofs, *, cause=None):
    cleared_keys = len(proofs)
    proofs.clear()
    if cleared_keys and hasattr(proofs, '_mutation_seq'):
        proofs._mutation_seq += 1
    if cause is not None:
        diag = getattr(proofs, '_diag', None)
        if diag is not None and cleared_keys:
            diag[cause] = diag.get(cause, 0) + 1
            keys_cause = cause + '_keys'
            diag[keys_cause] = diag.get(keys_cause, 0) + cleared_keys


def _clear_window_proofs(proofs, *, cause=None):
    with _WINDOW_PROOF_LOCK:
        _clear_window_proofs_locked(proofs, cause=cause)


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


def _remember_window_proof(proofs, key, revision, since, until, *, max_keys_for_insert=None,
                           single_slot=False):
    # Keep a few exact bounds: an in-flight round and an on-demand read may
    # advance independently. A narrow read cannot certify a wider entry.
    proof = (revision, until)
    s3d_fast = stage3d_perf_fast_path_enabled()
    with _WINDOW_PROOF_LOCK:
        diag = getattr(proofs, '_diag', None)
        recent = proofs.get(key)
        if recent is not None and proof in recent:
            if since >= recent[proof]:
                _touch_inner_proof(proofs, key, recent, proof)
                return
            if s3d_fast:
                recent.pop(proof, None)
                recent[proof] = since
                _touch_proof_key(proofs, key, recent)
            else:
                updated = dict(recent)
                updated.pop(proof, None)
                updated[proof] = since
                if isinstance(proofs, OrderedDict):
                    proofs[key] = updated
                    proofs.move_to_end(key)
                else:
                    proofs.pop(key, None)
                    proofs[key] = updated
            if hasattr(proofs, '_mutation_seq'):
                proofs._mutation_seq += 1
            return
        if recent is None:
            if max_keys_for_insert is not None and len(proofs) >= max_keys_for_insert:
                if diag is not None:
                    diag['zero_empty_skipped'] = diag.get('zero_empty_skipped', 0) + 1
                return
            eff_limit = _effective_window_proof_limit()
            while len(proofs) >= eff_limit:
                if isinstance(proofs, OrderedDict):
                    proofs.popitem(last=False)
                else:
                    proofs.pop(next(iter(proofs)))
                if diag is not None:
                    diag['key_evict'] = diag.get('key_evict', 0) + 1
            proofs[key] = {proof: since}
            if hasattr(proofs, '_mutation_seq'):
                proofs._mutation_seq += 1
        elif s3d_fast and single_slot:
            # zero_empty 键（无任何样本且永不进 WindowCache）单槽原地覆盖最新 (rev, until)，零 slot_evict 与零 dict 重建。
            recent.clear()
            recent[proof] = since
            _touch_proof_key(proofs, key, recent)
            if hasattr(proofs, '_mutation_seq'):
                proofs._mutation_seq += 1
        elif s3d_fast:
            keep = max(0, _WINDOW_PROOF_PER_KEY_LIMIT - 1)
            evicted = max(0, len(recent) - keep)
            if evicted:
                for _ in range(evicted):
                    recent.pop(next(iter(recent)))
                if diag is not None:
                    diag['slot_evict'] = diag.get('slot_evict', 0) + evicted
            if _WINDOW_PROOF_PER_KEY_LIMIT > 0:
                recent[proof] = since
            _touch_proof_key(proofs, key, recent)
            if hasattr(proofs, '_mutation_seq'):
                proofs._mutation_seq += 1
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
            if hasattr(proofs, '_mutation_seq'):
                proofs._mutation_seq += 1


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
        self._meta_probe_cache = {}
        self._meta_key_rev_cache = {}
        self._meta_key_rev_ctx = None
        self._frozen_probe_memo = {}
        self._baseline_planner_cache = None
        self._baseline_planner_cache_ver = None
        self._baseline_planner_cache_epoch = 0
        self._txn_baseline_planner_ops = None
        self._market_tickers_cache = None
        self._market_tickers_parsed = None
        self._market_tickers_cache_ver = None
        self._market_tickers_cache_epoch = 0
        self._txn_market_tickers_next = _NO_TICKER_UPDATE
        self._active_pairs_cache = None
        self._universe_decisions_hint_seq = 0
        self._hint_rollback_seq = 0
        self._baseline_meta_hint_seq = 0
        self._hint_seen_data_version = None
        self._no_future_after = _ProofMap()
        self._review_cache_depth = 0
        self._review_cache_epoch = None
        self._review_cache_tid = None
        self._review_reads = {}
        self._review_reads_epoch = None
        self._local_write_seq = 0
        self._inst_cd_cache = None
        self._inst_cd_active_cache = None
        self._non_excluded_orders_cache = None
        self._orders_cache_gen = 0
        self._orders_triggers_schema_ver = None
        self._orders_triggers_main_intact = False
        self._orders_triggers_temp_ver = None
        self._orders_triggers_temp_intact = False
        self._orders_rev_epoch = 0
        self._orders_rev_hwm_ctx = None
        self._orders_rev_hwm = 0
        self._fp_harmless_hwm = 0
        self._expected_fp_harmless_rev = None
        self._txn_fp_harmless_inc = 0
        self._journal_fill_fp_seq = 0
        self._journal_fill_fp_ctx = None
        self._txn_fill_fp_harmless = True
        self._pending_commit_fill_harmless = False
        self._accounted_total_changes = 0
        self._txn_trusted_changes = 0
        self._trusted_write_depth = 0
        self._rollback_poisoned = False
        self._poisoned_raw_db = None
        self._data_version_auth_denied_until = 0.0
        self._path = str(path)
        self._read_snapshot_depth = 0
        self._read_snap_start_changes = 0
        self._read_snap_owns_tx = False
        self._deferred_snapshot_events = None
        self._prune_events_after_id = 0
        self._prune_triggers_after_rowid = 0
        self._txn_baseline_dirty = False
        self._txn_meta_dirty = set()
        self._txn_ro_frozen_memo = {}
        self._txn_start_changes = 0
        self._txn_proof_obj = None
        self._txn_proof_seq = None
        self._txn_standalone_order_op = None
        self._txn_order_ops = []
        self._txn_order_ops_trim = False
        self._txn_orders_cache_tainted = False
        self._orders_cache_rebuilds = 0
        self._empty_abort_predicates = threading.local()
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
            CREATE INDEX IF NOT EXISTS pairs_closed_at ON pairs(json_extract(value,'$.closed_at') DESC, id DESC)
                WHERE json_extract(value,'$.state')='CLOSED';
            CREATE INDEX IF NOT EXISTS orders_non_excluded ON orders(cid)
                WHERE coalesce(json_extract(value,'$.state'),'') NOT IN ('SHADOW','UNSENT');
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
            CREATE INDEX IF NOT EXISTS events_alert_id ON events(id) WHERE kind='ALERT';
            CREATE INDEX IF NOT EXISTS events_config_audit_id ON events(id) WHERE kind IN ('CONFIG_CHANGED','CONFIG_CONFLICT');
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
            self._hint_seen_data_version = (self.db, self._last_data_version)
            self._accounted_total_changes = self.db.total_changes
            init_meta = self._read_orders_meta_and_pragmas_locked()
            if init_meta is not None:
                i_ord, i_fp, i_dv, i_sv, i_tsv = init_meta
                self._orders_triggers_intact_locked(i_sv, i_tsv)
                self._orders_rev_hwm_ctx = (i_dv, i_sv, i_tsv)
                self._orders_rev_hwm = i_ord
                self._fp_harmless_hwm = i_fp
                self._expected_fp_harmless_rev = i_fp
            self._floor_state.stores.add(self)
            if os.environ.get('CROSSEX_OPTW_P4B_FAST_PATH', '1') != '0':
                self._ensure_state_revision()
            self._accounted_total_changes = self.db.total_changes

    def _ensure_state_revision(self):
        if not self._state_revision_ready:
            self.initialize_state_revision()
            self._state_revision_ready = True

    def register_floor_invalidator(self, callback, mark_stale=None, hot_keys_fn=None):
        with self.lock:
            self._floor_callbacks.append((callback, mark_stale, hot_keys_fn))
            self._floor_state.listeners += 1

    def baseline_floor_key_epoch(self, key: str | None) -> tuple[int, int]:
        """无锁读取单键基线样本/状态及全量清理 epoch（供 WP-2 零 store.lock 并发校验）。"""
        fs = self._floor_state
        g_ep = fs.global_clear_epoch
        if key is None:
            return (g_ep, 0)
        return (g_ep, fs.key_epochs.get(key, 0))

    def _record_floor_changes_locked(self, keys):
        if self.db.in_transaction:
            if self._in_store_txn:
                self._txn_floor_keys.update(keys)
        else:
            self._queue_floor_changes_locked(keys)

    def _queue_floor_changes_locked(self, keys):
        if not keys:
            return
        s3c_fast = stage3c_perf_fast_path_enabled()
        fs = self._floor_state
        fs.epoch += 1
        has_global = None in keys
        if has_global:
            fs.global_clear_epoch += 1
        else:
            # P0-5：无论冷热，全量 batch 无条件递增 fs.key_epochs[k] 保证基线版本记账精确不漏。
            key_epochs = fs.key_epochs
            for k in keys:
                key_epochs[k] = key_epochs.get(k, 0) + 1
            epoch_limit = 32768 if s3c_fast else 8192
            if len(key_epochs) > epoch_limit:
                fs.global_clear_epoch += 1
                fs.key_epochs = {}
        if not fs.listeners:
            return
        affected = None if has_global else frozenset(keys)
        for store in fs.stores:
            for item in store._floor_callbacks:
                if len(item) == 3:
                    callback, mark_stale, hot_keys_fn = item
                else:
                    callback, mark_stale = item
                    hot_keys_fn = None
                listener_keys = keys
                listener_affected = affected
                if not has_global and s3c_fast and hot_keys_fn is not None:
                    try:
                        hot_set = hot_keys_fn()
                    except Exception:
                        hot_set = None
                    if hot_set is not None:
                        filtered = keys & hot_set
                        if not filtered:
                            continue
                        listener_keys = filtered
                        listener_affected = frozenset(filtered)
                if mark_stale:
                    mark_stale(listener_affected)
                fs.pending.setdefault(callback, set()).update(listener_keys)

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
            pending_unflushed = False
            if not self.closed:
                if not self._rollback_poisoned:
                    self._drain_pending_audit_events()
                pending_unflushed = bool(
                    self._pending_audit_events or self._txn_post_exit_events
                    or self._deferred_snapshot_events
                )
                if pending_unflushed and not self._rollback_poisoned:
                    # 待落库审计告警（含尚未退出的外层事务或只读快照队列）未持久化时绝不静默关库丢弃。
                    raise sqlite3.OperationalError('pending_audit_events_unflushed')
            self._ro_cache.clear()
            self._ro_frozen_cache.clear()
            self._meta_probe_cache.clear()
            self._meta_key_rev_cache.clear()
            self._meta_key_rev_ctx = None
            self._frozen_probe_memo.clear()
            self._baseline_planner_cache = None
            self._baseline_planner_cache_ver = None
            self._txn_baseline_planner_ops = None
            _clear_window_proofs(self._no_future_after)
            self._invalidate_review_on_write_locked()
            self._inst_cd_cache = None
            self._inst_cd_active_cache = None
            self._non_excluded_orders_cache = None
            self._floor_state.stores.discard(self)
            self._floor_state.listeners -= len(self._floor_callbacks)
            self._floor_callbacks.clear()
            self.db.close()
            self.closed = True
            if pending_unflushed:
                raise sqlite3.OperationalError('pending_audit_events_unflushed')

    @staticmethod
    def _is_auth_denied_error(err):
        return isinstance(err, sqlite3.DatabaseError) and 'not authorized' in str(err).lower()

    def _ensure_not_poisoned(self):
        if self._rollback_poisoned:
            raise sqlite3.OperationalError('transaction_rollback_failed')

    def _poison_connection_locked(self):
        """回滚失败时永久隔离该连接：清全部缓存与证明，并用 _PoisonedDBProxy 拦截后续一切数据库入口。"""
        self._rollback_poisoned = True
        self._ro_cache.clear()
        self._ro_frozen_cache.clear()
        self._txn_ro_frozen_memo.clear()
        self._meta_probe_cache.clear()
        self._meta_key_rev_cache.clear()
        self._meta_key_rev_ctx = None
        self._frozen_probe_memo.clear()
        self._journal_fill_fp_ctx = None
        self._baseline_planner_cache = None
        self._baseline_planner_cache_ver = None
        self._baseline_planner_cache_epoch = 0
        self._txn_baseline_planner_ops = None
        self._market_tickers_cache = None
        self._market_tickers_parsed = None
        self._market_tickers_cache_ver = None
        self._market_tickers_cache_epoch = 0
        self._txn_market_tickers_next = _NO_TICKER_UPDATE
        self._active_pairs_cache = None
        self._universe_decisions_hint_seq = 0
        self._hint_rollback_seq = 0
        self._baseline_meta_hint_seq = 0
        self._hint_seen_data_version = None
        self._inst_cd_cache = None
        self._inst_cd_active_cache = None
        self._non_excluded_orders_cache = None
        self._orders_cache_gen = 0
        self._orders_triggers_schema_ver = None
        self._orders_triggers_temp_ver = None
        self._orders_rev_epoch += 1
        _clear_window_proofs(self._no_future_after, cause='rollback_failed')
        if not isinstance(self.db, _PoisonedDBProxy):
            self._poisoned_raw_db = self.db
            self.db = _PoisonedDBProxy(self._poisoned_raw_db)

    def _safe_rollback_or_poison_locked(self):
        """统一回滚封装：ROLLBACK 异常或结束后仍处于事务中，立即隔离连接并向上传播。"""
        self._meta_probe_cache.clear()
        self._meta_key_rev_cache.clear()
        self._meta_key_rev_ctx = None
        self._frozen_probe_memo.clear()
        if not self.db.in_transaction:
            return
        try:
            self.db.execute('ROLLBACK')
        except BaseException:
            self._poison_connection_locked()
            raise
        if self.db.in_transaction:
            self._poison_connection_locked()
            raise sqlite3.OperationalError('transaction_rollback_failed')

    @contextmanager
    def _trusted_write_locked(self):
        """标记 Store 受控写语句产生的合法 total_changes 增量（仅最外层成功退出时归账，杜绝嵌套重复计数）。"""
        is_outer = (self._trusted_write_depth == 0)
        in_txn_at_entry = self._in_store_txn
        before = self.db.total_changes if is_outer else 0
        self._trusted_write_depth += 1
        succeeded = False
        try:
            yield
            succeeded = True
        finally:
            self._trusted_write_depth -= 1
            if is_outer and succeeded and not self._rollback_poisoned:
                delta = self.db.total_changes - before
                if delta > 0:
                    if in_txn_at_entry and self._in_store_txn:
                        self._txn_trusted_changes += delta
                    else:
                        self._accounted_total_changes += delta

    def _trusted_exec_exact_locked(self, sql, params=()):
        """执行无触发器目标表的受控写语句：仅当 total_changes 增量精确等于 rowcount 时才归账，防止外键级联/未知触发器/UDF 副作用混入可信增量。"""
        in_txn = self._in_store_txn
        before = self.db.total_changes
        cur = self.db.execute(sql, params)
        delta = self.db.total_changes - before
        if cur.rowcount >= 0 and delta == cur.rowcount and delta > 0:
            if in_txn:
                self._txn_trusted_changes += delta
            else:
                self._accounted_total_changes += delta
        return cur

    def data_version(self):
        with self.lock:
            self._ensure_not_poisoned()
            if self.closed:
                return None
            try:
                row = self.db.execute('PRAGMA data_version').fetchone()
            except sqlite3.DatabaseError as err:
                if self._is_auth_denied_error(err):
                    self._data_version_auth_denied_until = time.monotonic() + 1.0
                raise
            if row is None or type(row[0]) is not int:
                return None
            self._data_version_auth_denied_until = 0.0
            return row[0]

    def mutation_token(self):
        with self.lock:
            self._ensure_not_poisoned()
            if self.closed or self.db.in_transaction:
                return None
            try:
                row = self.db.execute('PRAGMA data_version').fetchone()
                if row is None or type(row[0]) is not int:
                    return None
                attached = None
                db_list = self.db.execute('PRAGMA database_list').fetchall()
                for db_entry in db_list:
                    name = db_entry[1]
                    if name not in ('main', 'temp'):
                        qname = name.replace('"', '""')
                        adv = self.db.execute(f'PRAGMA "{qname}".data_version').fetchone()
                        asv = self.db.execute(f'PRAGMA "{qname}".schema_version').fetchone()
                        if (adv is None or len(adv) != 1 or type(adv[0]) is not int
                                or asv is None or len(asv) != 1 or type(asv[0]) is not int):
                            return None
                        if attached is None:
                            attached = []
                        attached.append((name, adv[0], asv[0]))
            except sqlite3.DatabaseError as err:
                if self._is_auth_denied_error(err):
                    self._data_version_auth_denied_until = time.monotonic() + 1.0
                raise
            self._data_version_auth_denied_until = 0.0
            if attached is not None:
                return self.db, row[0], self.db.total_changes, tuple(attached)
            return self.db, row[0], self.db.total_changes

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
        self._frozen_probe_memo.clear()
        self._meta_key_rev_cache.clear()
        self._meta_key_rev_ctx = None

    def _observe_hint_data_version_locked(self, dv: int):
        """推进独立 _hint_seen_data_version 水位：仅首次观测到新外连 dv 时清 active_pairs 缓存并推进一次计数。"""
        key = (self.db, dv)
        if self._hint_seen_data_version != key:
            self._hint_seen_data_version = key
            self._active_pairs_cache = None
            self._universe_decisions_hint_seq += 1
            self._baseline_meta_hint_seq += 1

    def _review_epoch_locked(self):
        dv = self.db.execute('PRAGMA data_version').fetchone()[0]
        if dv != self._last_data_version:
            if self._floor_state.listeners:
                self._queue_floor_changes_locked({None})
            self._ro_cache.clear()
            self._ro_frozen_cache.clear()
            self._observe_hint_data_version_locked(dv)
            self._non_excluded_orders_cache = None
            _clear_window_proofs(self._no_future_after, cause='dv_clear')
            self._review_reads.clear()
            self._last_data_version = dv
        return dv, self.db.total_changes, self._local_write_seq

    def quick_change_token(self):
        """阶段 3C WP-8A 零写入快速变更令牌：仅查 data_version + total_changes + _local_write_seq。"""
        with self.lock:
            if self.closed or self.db.in_transaction or self._rollback_poisoned:
                return None
            try:
                row = self.db.execute('PRAGMA data_version').fetchone()
            except sqlite3.DatabaseError as err:
                if self._is_auth_denied_error(err):
                    return None
                raise
            if not row or type(row[0]) is not int:
                return None
            dv = row[0]
            self._observe_hint_data_version_locked(dv)
            return (self.db, dv, self.db.total_changes, self._local_write_seq)

    def quick_unchanged_since(self, token) -> bool:
        """阶段 3C WP-8A 零写入快速变更探针：任何本连接或跨连接写库立即返回 False。"""
        if token is None:
            return False
        with self.lock:
            if self.closed or self.db.in_transaction or self._rollback_poisoned:
                return False
            if (self.db is not token[0] or self.db.total_changes != token[2]
                    or self._local_write_seq != token[3]):
                return False
            try:
                row = self.db.execute('PRAGMA data_version').fetchone()
            except sqlite3.DatabaseError as err:
                if self._is_auth_denied_error(err):
                    return False
                raise
            if not row or type(row[0]) is not int:
                return False
            dv = row[0]
            self._observe_hint_data_version_locked(dv)
            return dv == token[1]

    def unaccounted_changes(self) -> int:
        """返回本连接绕过 Store 写入接口的未归账变更差值（0 SQL）。"""
        if self.closed:
            return -1
        return self.db.total_changes - self._accounted_total_changes

    def universe_decisions_rev_hint(self) -> int:
        """阶段 3C WP-8B 零锁只读 universe_decisions 变更提示计数（供 exec-md-ipc 无锁校验）。"""
        return self._universe_decisions_hint_seq

    def universe_resolve_version(self):
        """阶段 3C WP-8C 轻量 universe.resolve 版本令牌：写事务返回 None，审查缓存内 0 SQL，否则 1 次 data_version。"""
        with self.lock:
            if self.closed or self._rollback_poisoned:
                return None
            in_ro_snap = self._in_clean_read_snapshot()
            in_clean_prewrite = self._in_clean_prewrite_txn()
            if self.db.in_transaction and not in_ro_snap and not in_clean_prewrite:
                return None
            if self._review_cache_valid_locked():
                ep = self._review_cache_epoch
                return (self.db, ep[0], ep[1], ep[2], self._hint_rollback_seq)
            try:
                row = self.db.execute('PRAGMA data_version').fetchone()
            except sqlite3.DatabaseError as err:
                if self._is_auth_denied_error(err):
                    return None
                raise
            if not row or type(row[0]) is not int:
                return None
            dv = row[0]
            self._observe_hint_data_version_locked(dv)
            if in_ro_snap and dv != self._last_data_version:
                return None
            return (self.db, dv, self.db.total_changes, self._local_write_seq, self._hint_rollback_seq)

    def baseline_hint_version_locked(self, key: str, *, expected=None):
        """阶段 3C WP-8C（P1-5）在已持有 self.lock 且非事务下返回单键基线提示版本，捕捉外连/裸SQL/回滚/meta/单键变更。"""
        if self.closed or self.db.in_transaction or self._rollback_poisoned:
            return None
        unacc = self.db.total_changes - self._accounted_total_changes
        rb_seq = self._hint_rollback_seq
        meta_seq = self._baseline_meta_hint_seq
        bkey_ep = self.baseline_floor_key_epoch(key)
        if expected is not None:
            if (self.db is not expected[0] or unacc != expected[2]
                    or rb_seq != expected[3] or meta_seq != expected[4] or bkey_ep != expected[5]):
                return None
        if self._review_cache_valid_locked():
            dv = self._review_cache_epoch[0]
        else:
            try:
                row = self.db.execute('PRAGMA data_version').fetchone()
            except sqlite3.DatabaseError as err:
                if self._is_auth_denied_error(err):
                    return None
                raise
            if not row or type(row[0]) is not int:
                return None
            dv = row[0]
            self._observe_hint_data_version_locked(dv)
        return (self.db, dv, unacc, rb_seq, self._baseline_meta_hint_seq, bkey_ep)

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
                with self._trusted_write_locked():
                    for kind, value, cid in events:
                        self.db.execute(
                            'INSERT INTO events(at,cid,kind,value) VALUES (?,?,?,?)',
                            (time.time(), cid, kind, encode(value or {})),
                        )
                self.db.execute('COMMIT')
                return True
            except Exception:
                self._safe_rollback_or_poison_locked()
                return False
            finally:
                if not self._rollback_poisoned:
                    try:
                        self.db.execute('PRAGMA query_only=ON')
                    except Exception:
                        self._poison_connection_locked()
                        raise
        if self.db.in_transaction:
            return False
        self._invalidate_review_on_write_locked()
        try:
            self.db.execute('BEGIN IMMEDIATE')
            with self._trusted_write_locked():
                for kind, value, cid in events:
                    self.db.execute(
                        'INSERT INTO events(at,cid,kind,value) VALUES (?,?,?,?)',
                        (time.time(), cid, kind, encode(value or {})),
                    )
            self.db.execute('COMMIT')
            return True
        except Exception:
            self._safe_rollback_or_poison_locked()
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
            self._ensure_not_poisoned()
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
                if self._read_snapshot_depth == 0 and not self._in_store_txn:
                    self._frozen_probe_memo.clear()
                self._deferred_snapshot_events = None
                owns_tx = self._read_snap_owns_tx
                self._read_snap_owns_tx = False
                deferred_queued = False
                try:
                    try:
                        if owns_tx and self.db.in_transaction:
                            self._safe_rollback_or_poison_locked()
                    finally:
                        if changed_qo and not self._rollback_poisoned:
                            try:
                                self.db.execute('PRAGMA query_only=OFF')
                            except Exception:
                                self._poison_connection_locked()
                                raise
                    if not self._rollback_poisoned:
                        if deferred:
                            if self._in_store_txn:
                                # 处于 Store.transaction() 内时统一排队至最外层 COMMIT/ROLLBACK 完成后落库。
                                self._txn_post_exit_events.append((list(deferred), prev_qo))
                            elif self.db.in_transaction:
                                # 处于外部原生 BEGIN IMMEDIATE 事务内时保留至原生事务结束后落库（绝不随原生回滚丢失）。
                                self._pending_audit_events.append((list(deferred), prev_qo))
                            elif not self._flush_deferred_events(deferred, preset_ro=prev_qo):
                                self._pending_audit_events.append((list(deferred), prev_qo))
                            deferred_queued = True
                        if not self.db.in_transaction and not self._in_store_txn:
                            self._drain_pending_audit_events()
                finally:
                    if deferred and not deferred_queued:
                        # 回滚或恢复 PRAGMA 失败时绝不丢弃暂存告警，保留至队列供独立连接补写或 close() 告警。
                        self._pending_audit_events.append((list(deferred), prev_qo))

    def defer_event(self, kind, value=None, cid=None):
        """若当前处于只读快照内则暂存审计告警并在退出快照后立即落库，否则直接写入。"""
        with self.lock:
            if self._read_snapshot_depth > 0 and self._deferred_snapshot_events is not None:
                self._deferred_snapshot_events.append((kind, value, cid))
                return
        self.event(kind, value, cid)

    @contextmanager
    def preserve_proofs_on_empty_abort(self, predicate):
        """仅当空写事务回滚由显式白名单异常触发且未发生任何 SQL/证明变更时，保留 _no_future_after 证明缓存。"""
        stack = getattr(self._empty_abort_predicates, 'stack', None)
        if stack is None:
            stack = []
            self._empty_abort_predicates.stack = stack
        stack.append(predicate)
        try:
            yield
        finally:
            stack.pop()

    @contextmanager
    def transaction(self):
        lock = self.lock
        with self._floor_delivery(), (self._nonblocking_transaction_lock() if isinstance(lock, _DeadlineLock) else lock):
            if self._read_snapshot_depth > 0:
                raise RuntimeError('write_inside_read_snapshot')
            if self._rollback_poisoned:
                raise sqlite3.OperationalError('transaction_rollback_failed')
            # Nested journal writes participate in the outer atomic batch. The
            # RLock prevents another thread from borrowing this transaction.
            self._invalidate_review_on_write_locked()
            if self.db.in_transaction:
                if not self._in_store_txn:
                    self._txn_orders_cache_tainted = True
                    self._txn_standalone_order_op = None
                    self._txn_order_ops.clear()
                    self._txn_order_ops_trim = False
                    self._non_excluded_orders_cache = None
                    self._txn_ro_frozen_memo.clear()
                    self._txn_fill_fp_harmless = False
                try:
                    yield
                except BaseException:
                    self._txn_orders_cache_tainted = True
                    self._txn_standalone_order_op = None
                    self._txn_order_ops.clear()
                    self._txn_order_ops_trim = False
                    self._non_excluded_orders_cache = None
                    self._txn_ro_frozen_memo.clear()
                    self._meta_probe_cache.clear()
                    self._meta_key_rev_cache.clear()
                    self._meta_key_rev_ctx = None
                    self._frozen_probe_memo.clear()
                    self._txn_fill_fp_harmless = False
                    raise
                return
            self._frozen_probe_memo.clear()
            self._txn_baseline_dirty = False
            self._txn_meta_dirty = set()
            self._txn_ro_frozen_memo = {}
            self._txn_start_changes = self.db.total_changes
            proofs_obj = self._no_future_after
            self._txn_proof_obj = proofs_obj
            self._txn_proof_seq = proofs_obj.mutation_seq() if isinstance(proofs_obj, _ProofMap) else None
            self._txn_standalone_order_op = None
            self._txn_order_ops = []
            self._txn_order_ops_trim = False
            self._txn_orders_cache_tainted = False
            self._txn_fp_harmless_inc = 0
            self._txn_fill_fp_harmless = True
            self._txn_trusted_changes = 0
            self._txn_rollback_hooks = []
            self._txn_commit_hooks = []
            self._txn_post_exit_events = []
            self._txn_floor_keys = set()
            self._txn_baseline_planner_ops = []
            self._txn_market_tickers_next = _NO_TICKER_UPDATE
            self.db.execute('BEGIN IMMEDIATE')
            self._in_store_txn = True
            committed = False
            rb_had_orders_ops = False
            rb_txn_accounted = False
            try:
                yield
                self.db.execute('COMMIT')
                committed = True
            except BaseException as exc:
                rb_had_orders_ops = bool(
                    self._txn_order_ops or self._txn_standalone_order_op or self._txn_fp_harmless_inc
                )
                rb_txn_accounted = (
                    self._trusted_write_depth == 0
                    and self._txn_start_changes == self._accounted_total_changes
                    and (self.db.total_changes - self._txn_start_changes) == self._txn_trusted_changes
                )
                self._invalidate_review_on_write_locked()
                self._ro_cache.clear()
                self._ro_frozen_cache.clear()
                self._txn_ro_frozen_memo.clear()
                self._meta_probe_cache.clear()
                self._meta_key_rev_cache.clear()
                self._meta_key_rev_ctx = None
                self._frozen_probe_memo.clear()
                self._baseline_planner_cache = None
                self._baseline_planner_cache_ver = None
                self._baseline_planner_cache_epoch += 1
                self._txn_baseline_planner_ops = None
                self._market_tickers_cache = None
                self._market_tickers_parsed = None
                self._market_tickers_cache_ver = None
                self._market_tickers_cache_epoch += 1
                self._txn_market_tickers_next = _NO_TICKER_UPDATE
                self._inst_cd_cache = None
                self._inst_cd_active_cache = None
                self._non_excluded_orders_cache = None
                self._txn_standalone_order_op = None
                self._txn_order_ops.clear()
                self._txn_order_ops_trim = False
                self._txn_orders_cache_tainted = True
                self._txn_fill_fp_harmless = False
                self._journal_fill_fp_seq += 1
                self._journal_fill_fp_ctx = None
                self._orders_triggers_schema_ver = None
                self._orders_triggers_temp_ver = None
                was_baseline_dirty = self._txn_baseline_dirty
                had_sql_changes = (self.db.total_changes != self._txn_start_changes)
                if had_sql_changes:
                    self._orders_rev_epoch += 1
                proof_handled = False
                hooks = list(self._txn_rollback_hooks)
                self._txn_rollback_hooks = []
                try:
                    rollback_ok = True
                    if self.db.in_transaction:
                        try:
                            self._safe_rollback_or_poison_locked()
                        except BaseException:
                            proof_handled = True
                            raise
                    if not self._rollback_poisoned and had_sql_changes:
                        self._accounted_total_changes = self.db.total_changes
                    pred_ok = False
                    if rollback_ok and not was_baseline_dirty and not had_sql_changes:
                        stack = getattr(self._empty_abort_predicates, 'stack', None)
                        if stack:
                            for pred in reversed(stack):
                                try:
                                    if pred(exc) is True:
                                        pred_ok = True
                                        break
                                except Exception:
                                    pred_ok = False
                                    break
                    with _WINDOW_PROOF_LOCK:
                        proofs_now = self._no_future_after
                        proofs_untouched = (
                            proofs_now is self._txn_proof_obj
                            and self._txn_proof_seq is not None
                            and isinstance(proofs_now, _ProofMap)
                            and proofs_now._mutation_seq == self._txn_proof_seq
                        )
                        if rollback_ok and not was_baseline_dirty and not had_sql_changes and proofs_untouched and pred_ok:
                            diag = getattr(proofs_now, '_diag', None)
                            if diag is not None and proofs_now:
                                diag['rollback_empty_preserved'] = diag.get('rollback_empty_preserved', 0) + 1
                        else:
                            rb_cause = (
                                'rollback_failed' if not rollback_ok else
                                'rollback_baseline_dirty' if was_baseline_dirty else
                                'rollback_other_dirty' if had_sql_changes else
                                'rollback_proof_dirty' if not proofs_untouched else
                                'rollback_empty'
                            )
                            _clear_window_proofs_locked(proofs_now, cause=rb_cause)
                        proof_handled = True
                finally:
                    if not proof_handled:
                        _clear_window_proofs(self._no_future_after, cause='rollback_abort')
                    hook_base_exc = None
                    for hook in reversed(hooks):
                        try:
                            hook()
                        except Exception:
                            pass
                        except BaseException as herr:
                            if hook_base_exc is None:
                                hook_base_exc = herr
                    if hook_base_exc is not None:
                        raise hook_base_exc
                raise
            finally:
                txn_meta_dirty = self._txn_meta_dirty
                self._in_store_txn = False
                self._frozen_probe_memo.clear()
                self._txn_baseline_dirty = False
                self._txn_meta_dirty = set()
                self._txn_ro_frozen_memo.clear()
                if not committed:
                    self._active_pairs_cache = None
                    self._hint_rollback_seq += 1
                    if 'universe_decisions' in txn_meta_dirty:
                        self._universe_decisions_hint_seq += 1
                    if 'pair_cooldowns' in txn_meta_dirty or 'baseline_samples_pruned_before' in txn_meta_dirty:
                        self._baseline_meta_hint_seq += 1
                self._txn_proof_obj = None
                self._txn_proof_seq = None
                standalone_op = self._txn_standalone_order_op
                order_ops = self._txn_order_ops
                order_ops_trim = self._txn_order_ops_trim
                orders_tainted = self._txn_orders_cache_tainted
                fp_inc = self._txn_fp_harmless_inc
                txn_fill_harmless = self._txn_fill_fp_harmless
                trusted_delta = self._txn_trusted_changes
                txn_start_changes = self._txn_start_changes
                self._txn_standalone_order_op = None
                self._txn_order_ops = []
                self._txn_order_ops_trim = False
                self._txn_orders_cache_tainted = False
                self._txn_fp_harmless_inc = 0
                self._txn_fill_fp_harmless = True
                self._txn_trusted_changes = 0
                self._txn_rollback_hooks = []
                commit_hooks = list(self._txn_commit_hooks)
                self._txn_commit_hooks = []
                post_events = list(self._txn_post_exit_events)
                self._txn_post_exit_events = []
                floor_keys, self._txn_floor_keys = self._txn_floor_keys, set()
                planner_ops = self._txn_baseline_planner_ops
                self._txn_baseline_planner_ops = None
                txn_tickers_next = self._txn_market_tickers_next
                self._txn_market_tickers_next = _NO_TICKER_UPDATE
                if committed and not self._rollback_poisoned:
                    actual_delta = self.db.total_changes - txn_start_changes
                    delta_ok = (self._trusted_write_depth == 0 and actual_delta == trusted_delta)
                    if delta_ok:
                        self._accounted_total_changes += trusted_delta
                        if planner_ops and self._baseline_planner_cache is not None:
                            self._apply_planner_cache_ops_locked(planner_ops)
                        if txn_tickers_next is not _NO_TICKER_UPDATE:
                            if txn_tickers_next is None:
                                self._market_tickers_cache = None
                                self._market_tickers_parsed = None
                                self._market_tickers_cache_ver = None
                                self._market_tickers_cache_epoch += 1
                            else:
                                self._market_tickers_cache, self._market_tickers_parsed = txn_tickers_next
                                self._market_tickers_cache_ver = self._public_db_version_locked()
                                self._market_tickers_cache_epoch += 1
                    else:
                        self._baseline_planner_cache = None
                        self._baseline_planner_cache_ver = None
                        self._baseline_planner_cache_epoch += 1
                        self._market_tickers_cache = None
                        self._market_tickers_parsed = None
                        self._market_tickers_cache_ver = None
                        self._market_tickers_cache_epoch += 1
                        self._active_pairs_cache = None
                        self._universe_decisions_hint_seq += 1
                        self._baseline_meta_hint_seq += 1
                        self._hint_rollback_seq += 1
                        floor_keys.add(None)
                    commit_trim = send_latency_trim_enabled() and stage1_perf_fast_path_enabled()
                    if (standalone_op is not None or order_ops) and order_ops_trim != commit_trim:
                        orders_tainted = True
                    if commit_trim and order_ops and not orders_tainted and delta_ok:
                        self._pending_commit_fill_harmless = txn_fill_harmless
                        try:
                            if len(order_ops) == 1:
                                self._apply_standalone_order_cache_locked(order_ops[0], fp_inc)
                            else:
                                self._apply_order_ops_cache_locked(order_ops, fp_inc)
                        finally:
                            self._pending_commit_fill_harmless = False
                    elif not commit_trim and standalone_op is not None and not orders_tainted and delta_ok:
                        self._pending_commit_fill_harmless = txn_fill_harmless
                        try:
                            self._apply_standalone_order_cache_locked(standalone_op, fp_inc)
                        finally:
                            self._pending_commit_fill_harmless = False
                    else:
                        if orders_tainted or standalone_op is not None or order_ops or not delta_ok:
                            self._journal_fill_fp_seq += 1
                            self._journal_fill_fp_ctx = None
                        if orders_tainted or standalone_op is not None or order_ops:
                            self._non_excluded_orders_cache = None
                        if fp_inc:
                            # 嵌套多单/异常/幂等重放事务先推进 epoch 令旧指纹彻底失效；若总增量完全归账且触发器完整，再安全重基线 HWM 避免后续只读快照持续失缓。
                            self._expected_fp_harmless_rev = None
                            self._orders_rev_epoch += 1
                            if delta_ok:
                                self._rebaseline_fp_hwm_after_epoch_bump_locked()
                    self._queue_floor_changes_locked(floor_keys)
                    for hook in commit_hooks:
                        try:
                            hook()
                        except Exception:
                            pass
                if post_events:
                    # 先无损转入待落库队列，仅在 _drain_pending_audit_events 持久成功后移除，防止中途回滚异常丢告警。
                    self._pending_audit_events.extend(post_events)
                if not self._rollback_poisoned:
                    self._drain_pending_audit_events()
                # P1-6: 非 orders 受控事务回滚后恢复触发器 schema 水位，防止后续 read_snapshot 连环重扫 sqlite_master。
                if (not committed
                        and fast_clean_txn_probes_enabled()
                        and not rb_had_orders_ops
                        and rb_txn_accounted
                        and not self._rollback_poisoned
                        and not self.db.in_transaction):
                    self._rebaseline_fp_hwm_after_epoch_bump_locked()

    def _meta_cache_schema_locked(self):
        """校验 main/TEMP 触发器及同名遮蔽完整性并返回 (schema_ver, temp_schema_ver)；任一异常立即失效 _ro_cache 返回 None。"""
        if fast_clean_txn_probes_enabled() and self._frozen_probe_key_locked() is not None:
            hdr = self._ensure_frozen_header_locked(in_ro_snap=self._in_clean_read_snapshot())
            if hdr is None:
                return None
            return (hdr[4], hdr[5])
        try:
            sv_row = self.db.execute("PRAGMA main.schema_version").fetchone()
            tsv_row = self.db.execute("PRAGMA temp.schema_version").fetchone()
        except sqlite3.DatabaseError:
            self._ro_cache.clear()
            self._ro_frozen_cache.clear()
            return None
        if (sv_row is None or len(sv_row) != 1 or type(sv_row[0]) is not int
                or tsv_row is None or len(tsv_row) != 1 or type(tsv_row[0]) is not int):
            self._ro_cache.clear()
            self._ro_frozen_cache.clear()
            return None
        sv, tsv = sv_row[0], tsv_row[0]
        reuse_ok = (
            send_latency_trim_enabled()
            and stage1_perf_fast_path_enabled()
            and self._trigger_cache_reuse_ok_locked()
        )
        if not self._orders_triggers_intact_locked(sv, tsv, allow_trusted_txn_cache=reuse_ok):
            return None
        return (sv, tsv)

    def _read_projection(self, key, project):
        with self.lock:
            self._ensure_not_poisoned()
            in_txn = self.db.in_transaction
            cache_key = (key, project)
            schema_key = self._meta_cache_schema_locked()
            review = schema_key is not None and self._review_cache_valid_locked()
            if review and cache_key in self._review_reads:
                return self._review_reads[cache_key]
            if schema_key is not None and (not in_txn or key not in self._txn_meta_dirty):
                rev_row = self.db.execute('SELECT rev FROM main.meta_revision WHERE key=?', (key,)).fetchone()
                version = rev_row[0] if rev_row else 0
                version_key = (version, schema_key[0], schema_key[1])
                cached = self._ro_cache.get((key, project))
                if cached is not None and cached[0] == version_key:
                    if review:
                        self._review_reads[cache_key] = cached[1]
                    return cached[1]
            if not in_txn and schema_key is not None:
                row = self.db.execute(
                    'SELECT (SELECT value FROM main.meta WHERE key=?),'
                    ' coalesce((SELECT rev FROM main.meta_revision WHERE key=?), 0)',
                    (key, key),
                ).fetchone()
                raw, version = row[0], row[1]
                obj = json.loads(raw) if raw is not None else None
                result = project(obj if isinstance(obj, dict) else {})
                self._ro_cache[key, project] = ((version, schema_key[0], schema_key[1]), result)
                if review:
                    self._review_reads[cache_key] = result
                return result
            row = self.db.execute('SELECT value FROM main.meta WHERE key=?', (key,)).fetchone()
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
            "SELECT coalesce((SELECT rev FROM main.table_revision WHERE name='orders'), 0)"
        ).fetchone()[0]

    def _read_orders_meta_and_pragmas_locked(self):
        """单点显式从 main.table_revision 读取版本与双 schema_version；
        严格区分缺行与 SQLITE_IGNORE NULL，仅对权限拒绝短窗退避并在期满或成功探测后自动恢复。"""
        if self._data_version_auth_denied_until:
            if time.monotonic() < self._data_version_auth_denied_until:
                return None
            self._data_version_auth_denied_until = 0.0
        try:
            row = self.db.execute(
                "SELECT (SELECT count(*) FROM main.table_revision WHERE name='orders'),"
                " (SELECT rev FROM main.table_revision WHERE name='orders'),"
                " (SELECT count(*) FROM main.table_revision WHERE name='orders_fp_harmless'),"
                " (SELECT rev FROM main.table_revision WHERE name='orders_fp_harmless'),"
                " (SELECT count(*) FROM main.table_revision),"
                " (SELECT count(name) FROM main.table_revision),"
                " (SELECT data_version FROM pragma_data_version),"
                " (SELECT schema_version FROM pragma_schema_version)"
            ).fetchone()
            temp_row = self.db.execute("PRAGMA temp.schema_version").fetchone()
        except sqlite3.DatabaseError as err:
            if self._is_auth_denied_error(err):
                self._data_version_auth_denied_until = time.monotonic() + 1.0
            return None
        if row is None or len(row) != 8 or temp_row is None or len(temp_row) != 1:
            return None
        ord_cnt, ord_rev, fp_cnt, fp_rev, total_rev_cnt, named_rev_cnt, data_ver, schema_ver = row
        temp_schema_ver = temp_row[0]
        if (type(ord_cnt) is not int or type(fp_cnt) is not int
                or type(total_rev_cnt) is not int or type(named_rev_cnt) is not int
                or total_rev_cnt != named_rev_cnt
                or type(data_ver) is not int or type(schema_ver) is not int
                or type(temp_schema_ver) is not int):
            return None
        if ord_cnt == 0:
            orders_rev = 0
        elif ord_cnt == 1 and type(ord_rev) is int:
            orders_rev = ord_rev
        else:
            return None
        if fp_cnt == 0:
            fp_harmless_rev = 0
        elif fp_cnt == 1 and type(fp_rev) is int:
            fp_harmless_rev = fp_rev
        else:
            return None
        return (orders_rev, fp_harmless_rev, data_ver, schema_ver, temp_schema_ver)

    def _orders_cache_clean_in_txn_locked(self):
        """纯只读判定：处于 Store.transaction() 写事务中、总变更数完全归账且本事务从未触碰 orders 表。"""
        return (
            stage1_perf_fast_path_enabled()
            and self._in_store_txn
            and self.db.in_transaction
            and not self._txn_orders_cache_tainted
            and self._txn_standalone_order_op is None
            and not self._txn_order_ops
            and self._txn_fp_harmless_inc == 0
            and self._trusted_write_depth == 0
            and self._txn_start_changes == self._accounted_total_changes
            and (self.db.total_changes - self._txn_start_changes) == self._txn_trusted_changes
        )

    def _trigger_cache_reuse_ok_locked(self, *, own_read_tx=False):
        """前置归账门禁：仅在已完全归账的只读快照/受控读事务或未污染 Store 写事务内允许复用已验触发器缓存。"""
        if self.closed or self._rollback_poisoned or not self.db.in_transaction:
            return False
        if own_read_tx:
            return not self._in_store_txn and self.db.total_changes == self._accounted_total_changes
        if not self._in_store_txn:
            return (
                self._in_clean_read_snapshot()
                and self.db.total_changes == self._accounted_total_changes
            )
        return (
            not self._txn_orders_cache_tainted
            and self._trusted_write_depth == 0
            and self._txn_start_changes == self._accounted_total_changes
            and (self.db.total_changes - self._txn_start_changes) == self._txn_trusted_changes
        )

    def _orders_triggers_intact_locked(self, schema_ver, temp_schema_ver, *, allow_trusted_txn_cache=False):
        """完整校验 main 与 TEMP 触发器及同名表/视图遮蔽；事务内绝不发布缓存，异常立即推进 epoch。"""
        if type(schema_ver) is not int or type(temp_schema_ver) is not int:
            self._orders_rev_epoch += 1
            self._non_excluded_orders_cache = None
            return False
        in_tx = self.db.in_transaction
        bypass_cache = in_tx and not allow_trusted_txn_cache
        if bypass_cache or schema_ver != self._orders_triggers_schema_ver:
            # 审计全库 main 触发器及关键表外键：
            # 1) orders/table_revision/pairs 严禁定义外键（阻断 ON DELETE CASCADE / SET DEFAULT 跨表隐式写）；
            # 2) orders 与 pairs 三大版本触发器必须完整且精确匹配规范化 SQL；
            # 3) 所有 Store 受控写入表的全部合法触发器（meta/pairs_extra_ref/baseline_samples/baseline_state）必须精确匹配规范化 SQL，
            #    其余受控写入表严禁任何触发器（彻底阻断同名替换触发器调用自定义 UDF 或单引号表名修改 orders）；
            # 4) 仅无关外部表允许自定义触发器，且其剥离注释后的 SQL 严禁引用 orders 或 table_revision。
            fk_orders = self.db.execute("PRAGMA main.foreign_key_list(orders)").fetchall()
            fk_rev = self.db.execute("PRAGMA main.foreign_key_list(table_revision)").fetchall()
            fk_pairs = self.db.execute("PRAGMA main.foreign_key_list(pairs)").fetchall()
            main_intact = (not fk_orders and not fk_rev and not fk_pairs)
            found_orders = {}
            found_pairs = {}
            found_meta = {}
            if main_intact:
                rows = self.db.execute(
                    "SELECT name, tbl_name, sql FROM main.sqlite_master WHERE type='trigger'"
                ).fetchall()
                for name, tbl_name, sql in rows:
                    if not isinstance(sql, str):
                        main_intact = False
                        break
                    tbl_low = tbl_name.lower() if isinstance(tbl_name, str) else ''
                    if tbl_low == 'orders':
                        if name not in _EXPECTED_ORDERS_TRIGGER_SQL or name in found_orders:
                            main_intact = False
                            break
                        found_orders[name] = _normalize_trigger_sql(sql)
                    elif tbl_low in _TRUSTED_ZERO_TRIGGER_TABLES:
                        main_intact = False
                        break
                    elif tbl_low == 'pairs':
                        if name in _EXPECTED_PAIRS_TRIGGER_SQL:
                            if name in found_pairs:
                                main_intact = False
                                break
                            found_pairs[name] = _normalize_trigger_sql(sql)
                        else:
                            expected_sql = _EXPECTED_AUX_SCHEMA_TRIGGERS['pairs'].get(name)
                            if expected_sql is None or _normalize_trigger_sql(sql) != expected_sql:
                                main_intact = False
                                break
                    elif tbl_low == 'meta':
                        expected_sql = _EXPECTED_AUX_SCHEMA_TRIGGERS['meta'].get(name)
                        if expected_sql is None or name in found_meta or _normalize_trigger_sql(sql) != expected_sql:
                            main_intact = False
                            break
                        found_meta[name] = expected_sql
                    elif tbl_low in _EXPECTED_AUX_SCHEMA_TRIGGERS:
                        expected_sql = _EXPECTED_AUX_SCHEMA_TRIGGERS[tbl_low].get(name)
                        if expected_sql is None or _normalize_trigger_sql(sql) != expected_sql:
                            main_intact = False
                            break
                    else:
                        if _trigger_sql_mentions_orders_or_rev(sql):
                            main_intact = False
                            break
            if main_intact:
                main_intact = (
                    found_orders == _EXPECTED_ORDERS_TRIGGER_SQL
                    and found_pairs == _EXPECTED_PAIRS_TRIGGER_SQL
                    and found_meta == _EXPECTED_AUX_SCHEMA_TRIGGERS['meta']
                )
            if not in_tx:
                self._orders_triggers_schema_ver = schema_ver
                self._orders_triggers_main_intact = main_intact
        else:
            main_intact = self._orders_triggers_main_intact
        if bypass_cache or temp_schema_ver != self._orders_triggers_temp_ver:
            temp_rows = self.db.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_temp_master "
                "WHERE type IN ('trigger','table','view')"
            ).fetchall()
            temp_intact = True
            for t_type, t_name, t_tbl, t_sql in temp_rows:
                t_name_low = t_name.lower() if isinstance(t_name, str) else ''
                t_tbl_low = t_tbl.lower() if isinstance(t_tbl, str) else ''
                if t_type in ('table', 'view'):
                    if t_name_low in ('orders', 'table_revision', 'pairs', 'meta', 'meta_revision'):
                        temp_intact = False
                        break
                elif t_type == 'trigger':
                    if (t_tbl_low in _TRUSTED_TEMP_GUARDED_TABLES
                            or not isinstance(t_sql, str)
                            or _trigger_sql_mentions_orders_or_rev(t_sql)):
                        temp_intact = False
                        break
            if not in_tx:
                self._orders_triggers_temp_ver = temp_schema_ver
                self._orders_triggers_temp_intact = temp_intact
        else:
            temp_intact = self._orders_triggers_temp_intact
        if not (main_intact and temp_intact):
            self._orders_rev_epoch += 1
            self._non_excluded_orders_cache = None
            self._ro_cache.clear()
            self._ro_frozen_cache.clear()
            self._review_reads.clear()
            return False
        return True

    def _rebaseline_fp_hwm_after_epoch_bump_locked(self):
        """在已推进 _orders_rev_epoch 令旧缓存彻底失效后，若处于安全事务外且 total_changes 完全归账、触发器完整，重新建立 HWM 以恢复后续只读快照热缓存。"""
        if (self.closed or self._rollback_poisoned or self.db.in_transaction
                or self.db.total_changes != self._accounted_total_changes):
            return
        meta_rb = self._read_orders_meta_and_pragmas_locked()
        if meta_rb is None:
            return
        rb_rev, rb_fp, rb_dv, rb_sv, rb_tsv = meta_rb
        try:
            if self._orders_triggers_intact_locked(rb_sv, rb_tsv):
                self._observe_orders_revs_locked(rb_rev, rb_fp, rb_dv, rb_sv, rb_tsv)
        except sqlite3.DatabaseError:
            pass

    def _observe_orders_revs_locked(self, orders_rev, fp_harmless_rev, data_ver, schema_ver, temp_schema_ver,
                                    *, in_ro_snap=False):
        """检测同连接异常 revision 重置、倒退、未解释 total_changes 增量或绕过 save_order 篡改 orders_fp_harmless；只读快照任何不确定态直接禁用缓存。"""
        ctx = (data_ver, schema_ver, temp_schema_ver)
        cur_total_changes = self.db.total_changes
        unexplained_changes = (cur_total_changes != self._accounted_total_changes)
        if in_ro_snap:
            if (self._orders_rev_hwm_ctx != ctx
                    or self._expected_fp_harmless_rev is None
                    or unexplained_changes
                    or orders_rev < self._orders_rev_hwm
                    or fp_harmless_rev < self._fp_harmless_hwm
                    or fp_harmless_rev > orders_rev
                    or fp_harmless_rev != self._expected_fp_harmless_rev):
                return None
            return self._orders_rev_epoch
        if self._orders_rev_hwm_ctx != ctx:
            self._orders_rev_hwm_ctx = ctx
            self._orders_rev_hwm = orders_rev
            self._fp_harmless_hwm = fp_harmless_rev
            self._expected_fp_harmless_rev = fp_harmless_rev
            if unexplained_changes or fp_harmless_rev > orders_rev:
                self._orders_rev_epoch += 1
                self._non_excluded_orders_cache = None
                self._ro_cache.clear()
                self._ro_frozen_cache.clear()
                self._accounted_total_changes = cur_total_changes
            return self._orders_rev_epoch
        unexpected_fp = (
            self._expected_fp_harmless_rev is not None
            and fp_harmless_rev != self._expected_fp_harmless_rev
        )
        if (unexplained_changes
                or orders_rev < self._orders_rev_hwm
                or fp_harmless_rev < self._fp_harmless_hwm
                or fp_harmless_rev > orders_rev
                or unexpected_fp):
            self._orders_rev_epoch += 1
            self._non_excluded_orders_cache = None
            self._ro_cache.clear()
            self._ro_frozen_cache.clear()
            self._orders_rev_hwm = orders_rev
            self._fp_harmless_hwm = fp_harmless_rev
            self._expected_fp_harmless_rev = fp_harmless_rev
            self._accounted_total_changes = cur_total_changes
        else:
            if orders_rev > self._orders_rev_hwm:
                self._orders_rev_hwm = orders_rev
            if fp_harmless_rev > self._fp_harmless_hwm:
                self._fp_harmless_hwm = fp_harmless_rev
            if self._expected_fp_harmless_rev is None:
                self._expected_fp_harmless_rev = fp_harmless_rev
        return self._orders_rev_epoch

    def _frozen_probe_key_locked(self):
        """CVR 阶段 2 模块 1：在洁净只读快照或全归账受控 Store.transaction() 内返回探针记忆绑定键，否则返回 None。"""
        if (not self.db.in_transaction
                or self.closed
                or self._rollback_poisoned
                or not fast_clean_txn_probes_enabled()):
            return None
        if self._in_clean_read_snapshot():
            if self.db.total_changes != self._accounted_total_changes:
                return None
            return (False, True, self.db.total_changes, self._local_write_seq, self._orders_rev_epoch)
        if (self._in_store_txn
                and not self._txn_orders_cache_tainted
                and self._trusted_write_depth == 0
                and self._txn_start_changes == self._accounted_total_changes
                and (self.db.total_changes - self._txn_start_changes) == self._txn_trusted_changes):
            return (True, False, self.db.total_changes, self._local_write_seq, self._orders_rev_epoch)
        return None

    def _ensure_frozen_header_locked(self, *, in_ro_snap):
        """锁内惰性冻结探针头：完整校验触发器与 HWM 后按 fkey 缓存 (orders_rev, fp_rev, pairs_rev, dv, sv, tsv, rev_epoch)。"""
        fkey = self._frozen_probe_key_locked()
        if fkey is None:
            return None
        bucket = self._frozen_probe_memo.get(fkey)
        if bucket is not None and 'header' in bucket:
            return bucket['header']
        if self._data_version_auth_denied_until:
            if time.monotonic() < self._data_version_auth_denied_until:
                return None
            self._data_version_auth_denied_until = 0.0
        try:
            row = self.db.execute(
                "SELECT (SELECT count(*) FROM main.table_revision WHERE name='orders'),"
                " (SELECT rev FROM main.table_revision WHERE name='orders'),"
                " (SELECT count(*) FROM main.table_revision WHERE name='orders_fp_harmless'),"
                " (SELECT rev FROM main.table_revision WHERE name='orders_fp_harmless'),"
                " (SELECT count(*) FROM main.table_revision WHERE name='pairs'),"
                " (SELECT rev FROM main.table_revision WHERE name='pairs'),"
                " (SELECT count(*) FROM main.table_revision),"
                " (SELECT count(name) FROM main.table_revision),"
                " (SELECT data_version FROM pragma_data_version),"
                " (SELECT schema_version FROM pragma_schema_version)"
            ).fetchone()
            temp_row = self.db.execute("PRAGMA temp.schema_version").fetchone()
        except sqlite3.DatabaseError as err:
            if self._is_auth_denied_error(err):
                self._data_version_auth_denied_until = time.monotonic() + 1.0
            self._ro_cache.clear()
            self._ro_frozen_cache.clear()
            self._meta_probe_cache.clear()
            self._meta_key_rev_cache.clear()
            self._meta_key_rev_ctx = None
            self._frozen_probe_memo.clear()
            return None
        if row is None or len(row) != 10 or temp_row is None or len(temp_row) != 1:
            return None
        (ord_cnt, ord_rev, fp_cnt, fp_rev, pairs_cnt, pairs_rev_raw,
         total_rev_cnt, named_rev_cnt, data_ver, schema_ver) = row
        temp_schema_ver = temp_row[0]
        if (type(ord_cnt) is not int or type(fp_cnt) is not int or type(pairs_cnt) is not int
                or type(total_rev_cnt) is not int or type(named_rev_cnt) is not int
                or total_rev_cnt != named_rev_cnt
                or type(data_ver) is not int or type(schema_ver) is not int
                or type(temp_schema_ver) is not int):
            return None
        if ord_cnt == 0:
            orders_rev = 0
        elif ord_cnt == 1 and type(ord_rev) is int:
            orders_rev = ord_rev
        else:
            return None
        if fp_cnt == 0:
            fp_harmless_rev = 0
        elif fp_cnt == 1 and type(fp_rev) is int:
            fp_harmless_rev = fp_rev
        else:
            return None
        if pairs_cnt == 0:
            pairs_rev = 0
        elif pairs_cnt == 1 and type(pairs_rev_raw) is int:
            pairs_rev = pairs_rev_raw
        else:
            return None
        reuse_ok = (
            send_latency_trim_enabled()
            and stage1_perf_fast_path_enabled()
            and self._trigger_cache_reuse_ok_locked()
        )
        try:
            if not self._orders_triggers_intact_locked(
                schema_ver, temp_schema_ver, allow_trusted_txn_cache=reuse_ok
            ):
                self._meta_probe_cache.clear()
                self._meta_key_rev_cache.clear()
                self._meta_key_rev_ctx = None
                self._frozen_probe_memo.clear()
                return None
        except sqlite3.DatabaseError:
            self._frozen_probe_memo.clear()
            return None
        in_clean_prewrite = self._in_clean_prewrite_txn()
        if in_ro_snap or in_clean_prewrite:
            rev_epoch = self._observe_orders_revs_locked(
                orders_rev, fp_harmless_rev, data_ver, schema_ver, temp_schema_ver,
                in_ro_snap=in_ro_snap,
            )
        elif self._orders_cache_clean_in_txn_locked():
            ctx = (data_ver, schema_ver, temp_schema_ver)
            if (self._orders_rev_hwm_ctx == ctx
                    and self._expected_fp_harmless_rev is not None
                    and orders_rev == self._orders_rev_hwm
                    and fp_harmless_rev == self._expected_fp_harmless_rev
                    and fp_harmless_rev >= self._fp_harmless_hwm
                    and fp_harmless_rev <= orders_rev):
                rev_epoch = self._orders_rev_epoch
            else:
                rev_epoch = None
        else:
            rev_epoch = None
        hdr = (orders_rev, fp_harmless_rev, pairs_rev, data_ver, schema_ver, temp_schema_ver, rev_epoch)
        fkey_post = self._frozen_probe_key_locked()
        if fkey_post is not None:
            if len(self._frozen_probe_memo) >= 4:
                self._frozen_probe_memo.clear()
            b = self._frozen_probe_memo.get(fkey_post)
            if b is None:
                b = {}
                self._frozen_probe_memo[fkey_post] = b
            b['header'] = hdr
        return hdr

    def _probe_meta_keys_cte_locked(self, keys, dv, sv, tsv, *, in_txn, in_ro_snap):
        """单键缓存 _meta_key_rev_cache（<=64 键）+ CTE LEFT JOIN 单 SQL 查回缺失键，严格保真已删键 rev。"""
        in_write_txn = bool(in_txn and not in_ro_snap)
        meta_ctx = (dv, sv, tsv, self._local_write_seq, self.db.total_changes, in_write_txn)
        if self._meta_key_rev_ctx != meta_ctx:
            self._meta_key_rev_ctx = meta_ctx
            self._meta_key_rev_cache.clear()
        key_cache = self._meta_key_rev_cache
        missing = tuple(dict.fromkeys(k for k in keys if k not in key_cache))
        if missing:
            if (not key_cache
                    and fast_clean_txn_probes_enabled()
                    and all(k in _HOT_META_REV_PREFETCH_SET for k in missing)):
                dirty = self._txn_meta_dirty if in_write_txn else ()
                missing = tuple(dict.fromkeys((
                    *missing,
                    *(k for k in _HOT_META_REV_PREFETCH_KEYS if k not in dirty),
                )))
            vals_sql = ','.join('(?)' for _ in missing)
            rows = self.db.execute(
                f'WITH req(k) AS (VALUES {vals_sql}) '
                'SELECT req.k, (r.rowid IS NOT NULL), r.rev, (m.key IS NOT NULL) '
                'FROM req '
                'LEFT JOIN main.meta_revision r ON r.key = req.k '
                'LEFT JOIN main.meta m ON m.key = req.k',
                missing,
            ).fetchall()
            if len(rows) != len(missing):
                return None
            fetched = {}
            for r in rows:
                if len(r) != 4:
                    return None
                rk, r_has, r_rev, m_has = r
                if type(rk) is not str or m_has not in (0, 1) or r_has not in (0, 1):
                    return None
                if r_has == 0:
                    if r_rev is not None:
                        return None
                    rev_num = 0
                else:
                    if type(r_rev) is not int:
                        return None
                    rev_num = r_rev
                fetched[rk] = (rev_num, bool(m_has))
            if len(fetched) != len(missing) or any(k not in fetched for k in missing):
                return None
            if len(fetched) <= 64:
                if len(key_cache) + len(fetched) > 64:
                    key_cache.clear()
                key_cache.update(fetched)
                return tuple(key_cache[k] for k in keys)
            return tuple(key_cache[k] if k in key_cache else fetched[k] for k in keys)
        return tuple(key_cache[k] for k in keys)

    def frozen_table_rev(self, name):
        """CVR 阶段 2 模块 1：若冻结探针头已校验且表在当前上下文洁净，O(1) 返回 orders/pairs revision，否则 None。"""
        if name not in ('orders', 'pairs') or not fast_clean_txn_probes_enabled():
            return None
        with self.lock:
            fkey = self._frozen_probe_key_locked()
            if fkey is None:
                return None
            if (name == 'pairs' and self.db.in_transaction
                    and not self._in_clean_read_snapshot()
                    and not self._in_clean_prewrite_txn()):
                return None
            if (name == 'orders' and self.db.in_transaction
                    and not self._in_clean_read_snapshot()
                    and not self._in_clean_prewrite_txn()
                    and not self._orders_cache_clean_in_txn_locked()):
                return None
            bucket = self._frozen_probe_memo.get(fkey)
            if bucket is None or 'header' not in bucket:
                return None
            hdr = bucket['header']
            return hdr[0] if name == 'orders' else hdr[2]

    def _orders_version_tuple_locked(self, *, subtract_fp_harmless):
        """内部统一 orders 版本探针（调用方已持 self.lock）：返回 5 元组或 None。"""
        self._ensure_not_poisoned()
        if self.closed:
            return None
        in_ro_snap = self._in_clean_read_snapshot()
        in_clean_prewrite = self._in_clean_prewrite_txn()
        if (fast_clean_txn_probes_enabled()
                and self.db.in_transaction
                and (in_ro_snap or in_clean_prewrite or self._orders_cache_clean_in_txn_locked())
                and self._frozen_probe_key_locked() is not None):
            hdr = self._ensure_frozen_header_locked(in_ro_snap=in_ro_snap)
            if hdr is None or hdr[6] is None:
                return None
            orders_rev, fp_harmless_rev, _pairs_rev, data_ver, schema_ver, temp_schema_ver, rev_epoch = hdr
            first = (orders_rev - fp_harmless_rev) if subtract_fp_harmless else orders_rev
            return (first, data_ver, schema_ver, temp_schema_ver, rev_epoch)
        if self.db.in_transaction and not in_ro_snap and not in_clean_prewrite:
            if not self._orders_cache_clean_in_txn_locked():
                return None
            meta = self._read_orders_meta_and_pragmas_locked()
            if meta is None:
                return None
            orders_rev, fp_harmless_rev, data_ver, schema_ver, temp_schema_ver = meta
            try:
                if not self._orders_triggers_intact_locked(
                    schema_ver, temp_schema_ver, allow_trusted_txn_cache=True
                ):
                    return None
            except sqlite3.DatabaseError:
                return None
            ctx = (data_ver, schema_ver, temp_schema_ver)
            if (self._orders_rev_hwm_ctx != ctx
                    or self._expected_fp_harmless_rev is None
                    or orders_rev != self._orders_rev_hwm
                    or fp_harmless_rev != self._expected_fp_harmless_rev
                    or fp_harmless_rev < self._fp_harmless_hwm
                    or fp_harmless_rev > orders_rev):
                return None
            first = (orders_rev - fp_harmless_rev) if subtract_fp_harmless else orders_rev
            return (first, data_ver, schema_ver, temp_schema_ver, self._orders_rev_epoch)
        meta = self._read_orders_meta_and_pragmas_locked()
        if meta is None:
            return None
        orders_rev, fp_harmless_rev, data_ver, schema_ver, temp_schema_ver = meta
        reuse_ok = (
            send_latency_trim_enabled()
            and stage1_perf_fast_path_enabled()
            and self._trigger_cache_reuse_ok_locked()
        )
        try:
            if not self._orders_triggers_intact_locked(
                schema_ver, temp_schema_ver, allow_trusted_txn_cache=reuse_ok
            ):
                return None
        except sqlite3.DatabaseError:
            return None
        rev_epoch = self._observe_orders_revs_locked(
            orders_rev, fp_harmless_rev, data_ver, schema_ver, temp_schema_ver,
            in_ro_snap=in_ro_snap,
        )
        if rev_epoch is None:
            return None
        first = (orders_rev - fp_harmless_rev) if subtract_fp_harmless else orders_rev
        return (first, data_ver, schema_ver, temp_schema_ver, rev_epoch)

    def journal_fp_version(self):
        """返回 (effective_rev, data_version, schema_version, temp_schema_version, rev_epoch)；异常/脏事务/隔离/只读快照倒退时返回 None。"""
        with self.lock:
            return self._orders_version_tuple_locked(subtract_fp_harmless=True)

    def orders_full_version(self):
        """返回含完整 orders_rev 的 5 元组 (orders_rev, data_ver, schema_ver, temp_schema_ver, rev_epoch)；零成交 INTENT/SENT 写入亦会立即递增。"""
        with self.lock:
            return self._orders_version_tuple_locked(subtract_fp_harmless=False)

    def journal_fill_fp(self):
        """S4 白名单指纹（仅作用于 journal_positions）：返回 (fill_fp_seq, data_ver, schema_ver, temp_schema_ver, rev_epoch) 或 None。"""
        with self.lock:
            full_ver = self._orders_version_tuple_locked(subtract_fp_harmless=False)
            if full_ver is None:
                return None
            if self._journal_fill_fp_ctx == full_ver:
                return (self._journal_fill_fp_seq, full_ver[1], full_ver[2], full_ver[3], full_ver[4])
            if self._in_clean_read_snapshot():
                return None
            self._journal_fill_fp_seq += 1
            self._journal_fill_fp_ctx = full_ver
            return (self._journal_fill_fp_seq, full_ver[1], full_ver[2], full_ver[3], full_ver[4])

    def _table_cache_version_locked(self, name):
        """返回含 PRAGMA data_version 与未归账变更偏移的 5 元组 (rev, data_ver, schema_ver, temp_schema_ver, unaccounted)；不可安全缓存时返回 None。"""
        if self.closed:
            return None
        in_ro_snap = self._in_clean_read_snapshot()
        in_clean_prewrite = self._in_clean_prewrite_txn()
        if self.db.in_transaction and not in_ro_snap and not in_clean_prewrite:
            return None
        if (fast_clean_txn_probes_enabled()
                and name in ('orders', 'pairs')
                and self._frozen_probe_key_locked() is not None):
            hdr = self._ensure_frozen_header_locked(in_ro_snap=in_ro_snap)
            if hdr is None:
                return None
            rev = hdr[0] if name == 'orders' else hdr[2]
            data_ver, sv, tsv = hdr[3], hdr[4], hdr[5]
            unaccounted = self.db.total_changes - self._accounted_total_changes
            if in_ro_snap and (data_ver != self._last_data_version or unaccounted != 0):
                return None
            return (rev, data_ver, sv, tsv, unaccounted)
        if self._data_version_auth_denied_until:
            if time.monotonic() < self._data_version_auth_denied_until:
                return None
            self._data_version_auth_denied_until = 0.0
        try:
            row = self.db.execute(
                'SELECT coalesce((SELECT rev FROM main.table_revision WHERE name=?), 0),'
                ' (SELECT data_version FROM pragma_data_version),'
                ' (SELECT schema_version FROM pragma_schema_version)',
                (name,),
            ).fetchone()
            temp_row = self.db.execute('PRAGMA temp.schema_version').fetchone()
        except sqlite3.DatabaseError as err:
            if self._is_auth_denied_error(err):
                self._data_version_auth_denied_until = time.monotonic() + 1.0
            self._ro_cache.clear()
            self._ro_frozen_cache.clear()
            return None
        if (row is None or len(row) != 3 or temp_row is None or len(temp_row) != 1):
            self._ro_cache.clear()
            self._ro_frozen_cache.clear()
            return None
        rev, data_ver, sv = row
        tsv = temp_row[0]
        if (type(rev) is not int or type(data_ver) is not int
                or type(sv) is not int or type(tsv) is not int):
            self._ro_cache.clear()
            self._ro_frozen_cache.clear()
            return None
        reuse_ok = (
            send_latency_trim_enabled()
            and stage1_perf_fast_path_enabled()
            and self._trigger_cache_reuse_ok_locked()
        )
        if not self._orders_triggers_intact_locked(sv, tsv, allow_trusted_txn_cache=reuse_ok):
            return None
        unaccounted = self.db.total_changes - self._accounted_total_changes
        if in_ro_snap and (data_ver != self._last_data_version or unaccounted != 0):
            return None
        return (rev, data_ver, sv, tsv, unaccounted)

    def orders_version(self):
        """返回基于 orders 表触发器的精确只读缓存版本；处于已写入未提交事务或已关闭时返回 None。"""
        with self.lock:
            self._ensure_not_poisoned()
            if (self.closed or (self.db.in_transaction
                                and not self._in_clean_read_snapshot()
                                and not self._in_clean_prewrite_txn())):
                return None
            return self._table_version_locked('orders')

    def _table_version_locked(self, name):
        if self._review_cache_valid_locked():
            versions = self._orders_pairs_versions_locked(review=True)
            return versions[0] if name == 'orders' else versions[1]
        if fast_clean_txn_probes_enabled() and name in ('orders', 'pairs'):
            fkey = self._frozen_probe_key_locked()
            if fkey is not None:
                bucket = self._frozen_probe_memo.get(fkey)
                if bucket is not None and 'header' in bucket:
                    hdr = bucket['header']
                    if (not self.db.in_transaction
                            or self._in_clean_read_snapshot()
                            or self._in_clean_prewrite_txn()
                            or (name == 'orders' and self._orders_cache_clean_in_txn_locked())):
                        return hdr[0] if name == 'orders' else hdr[2]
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
            self._ensure_not_poisoned()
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

    def meta_revision_only(self, key):
        """只读 meta 版本探针：仅查 main.meta_revision 与 main.meta 存在性，零 JSON 解析、零深拷贝。"""
        if (not stage1_perf_fast_path_enabled()
                or key in PUBLIC_KEYS
                or not method_unhooked(self, 'meta', _ORIG_STORE_META)
                or not method_unhooked(self, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION)
                or not method_unhooked(self, '_read_meta_revision', _ORIG_STORE_READ_META_REVISION)):
            return self.meta_with_revision(key)[0]
        with self.lock:
            self._ensure_not_poisoned()
            in_ro_snap = self._in_clean_read_snapshot()
            if self.db.in_transaction and not in_ro_snap:
                return None
            if (in_ro_snap
                    and fast_clean_txn_probes_enabled()
                    and self._frozen_probe_key_locked() is not None
                    and method_unhooked(self, 'set_meta', _ORIG_STORE_SET_META)
                    and method_unhooked(self, 'cached_meta', _ORIG_STORE_CACHED_META)
                    and method_unhooked(self, 'meta_readonly', _ORIG_STORE_META_READONLY)):
                hdr = self._ensure_frozen_header_locked(in_ro_snap=True)
                if hdr is not None and hdr[3] == self._last_data_version:
                    res = self._probe_meta_keys_cte_locked(
                        (key,), hdr[3], hdr[4], hdr[5], in_txn=True, in_ro_snap=True,
                    )
                    if res is not None:
                        return res[0]
            cache_key = (key, _RAW_META_CACHE)
            review = self._review_cache_valid_locked()
            if review and cache_key in self._review_reads:
                return self._review_reads[cache_key]
            probe = self.db.execute(
                'SELECT coalesce((SELECT rev FROM main.meta_revision WHERE key=?), 0),'
                ' (SELECT 1 FROM main.meta WHERE key=?)',
                (key, key),
            ).fetchone()
            version = (probe[0], probe[1] is not None)
            if review:
                self._review_reads[cache_key] = version
            return version

    def meta_revisions_probe(self, keys):
        """S6 批量只读 meta 版本探针：单次校验 data_version/schema/triggers/txn 洁净性并批量返回 (rev, exists)。"""
        if not keys:
            return None
        if any(k in PUBLIC_KEYS for k in keys):
            return None
        if (not method_unhooked(self, 'meta', _ORIG_STORE_META)
                or not method_unhooked(self, 'set_meta', _ORIG_STORE_SET_META)
                or not method_unhooked(self, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION)
                or not method_unhooked(self, 'cached_meta', _ORIG_STORE_CACHED_META)
                or not method_unhooked(self, 'meta_readonly', _ORIG_STORE_META_READONLY)
                or not method_unhooked(self, '_read_meta_revision', _ORIG_STORE_READ_META_REVISION)
                or not method_unhooked(self, 'meta_revisions_probe', _ORIG_STORE_META_REVISIONS_PROBE)):
            return None
        with self.lock:
            self._ensure_not_poisoned()
            if self.closed or self._rollback_poisoned:
                return None
            in_ro_snap = self._in_clean_read_snapshot()
            clean_ro = (not self.db.in_transaction) or in_ro_snap
            clean_txn = (
                self._in_store_txn
                and self.db.in_transaction
                and self._trusted_write_depth == 0
                and self._txn_start_changes == self._accounted_total_changes
                and (self.db.total_changes - self._txn_start_changes == self._txn_trusted_changes)
                and not any(k in self._txn_meta_dirty for k in keys)
            )
            if not (clean_ro or clean_txn):
                return None
            if clean_ro and self.db.total_changes != self._accounted_total_changes:
                return None
            use_cte_fast = fast_clean_txn_probes_enabled()
            hdr = None
            if use_cte_fast and self._frozen_probe_key_locked() is not None:
                hdr = self._ensure_frozen_header_locked(in_ro_snap=in_ro_snap)
                if hdr is None:
                    return None
                dv, sv, tsv = hdr[3], hdr[4], hdr[5]
                schema_key = (sv, tsv)
            else:
                if self._data_version_auth_denied_until:
                    if time.monotonic() < self._data_version_auth_denied_until:
                        return None
                    self._data_version_auth_denied_until = 0.0
                try:
                    probe_row = self.db.execute(
                        'SELECT (SELECT data_version FROM pragma_data_version),'
                        ' (SELECT schema_version FROM pragma_schema_version)'
                    ).fetchone()
                    temp_row = self.db.execute('PRAGMA temp.schema_version').fetchone()
                except sqlite3.DatabaseError as err:
                    if self._is_auth_denied_error(err):
                        self._data_version_auth_denied_until = time.monotonic() + 1.0
                    self._ro_cache.clear()
                    self._ro_frozen_cache.clear()
                    self._meta_probe_cache.clear()
                    self._meta_key_rev_cache.clear()
                    self._meta_key_rev_ctx = None
                    return None
                if (probe_row is None or len(probe_row) != 2
                        or temp_row is None or len(temp_row) != 1):
                    self._ro_cache.clear()
                    self._ro_frozen_cache.clear()
                    self._meta_probe_cache.clear()
                    self._meta_key_rev_cache.clear()
                    self._meta_key_rev_ctx = None
                    return None
                dv, sv = probe_row
                tsv = temp_row[0]
                if type(dv) is not int or type(sv) is not int or type(tsv) is not int:
                    self._ro_cache.clear()
                    self._ro_frozen_cache.clear()
                    self._meta_probe_cache.clear()
                    self._meta_key_rev_cache.clear()
                    self._meta_key_rev_ctx = None
                    return None
                schema_key = (sv, tsv)
                if not self._meta_triggers_intact_locked(sv, tsv):
                    self._meta_probe_cache.clear()
                    self._meta_key_rev_cache.clear()
                    self._meta_key_rev_ctx = None
                    return None
            if in_ro_snap and dv != self._last_data_version:
                return None
            in_txn = bool(self.db.in_transaction)
            if use_cte_fast:
                result_revs = self._probe_meta_keys_cte_locked(
                    keys, dv, sv, tsv, in_txn=in_txn, in_ro_snap=in_ro_snap,
                )
                if result_revs is None:
                    return None
                return (dv, schema_key, result_revs)
            cache_key = (
                keys, dv, sv, tsv,
                self._local_write_seq, self.db.total_changes, in_txn, in_ro_snap,
            )
            cached = self._meta_probe_cache.get(cache_key)
            if cached is not None:
                return (dv, schema_key, cached)
            ph = ','.join('?' for _ in keys)
            rev_rows = self.db.execute(
                f'SELECT key, rev FROM main.meta_revision WHERE key IN ({ph})', keys
            ).fetchall()
            exists_rows = self.db.execute(
                f'SELECT key FROM main.meta WHERE key IN ({ph})', keys
            ).fetchall()
            if (any(len(r) != 2 or type(r[0]) is not str or type(r[1]) is not int for r in rev_rows)
                    or any(len(r) != 1 or type(r[0]) is not str for r in exists_rows)):
                return None
            rev_map = dict(rev_rows)
            exists_set = {r[0] for r in exists_rows}
            result_revs = tuple((rev_map.get(k, 0), k in exists_set) for k in keys)
            if len(self._meta_probe_cache) >= 32:
                self._meta_probe_cache.clear()
            self._meta_probe_cache[cache_key] = result_revs
            return (dv, schema_key, result_revs)

    def pairs_version_fast(self):
        """S6 pairs 表只读版本探针：在锁内校验 pairs 版本，写事务脏态/异常一律返回 None。"""
        with self.lock:
            self._ensure_not_poisoned()
            return self._table_cache_version_locked('pairs')

    def meta_if_changed(self, key, known_rev, default=None):
        """Return a detached value only when the caller's revision is obsolete."""
        if key in PUBLIC_KEYS or not method_unhooked(self, 'meta', _ORIG_STORE_META):
            return None, self.meta(key, default), True
        return self._read_meta_revision(key, known_rev, default)

    def _meta_triggers_intact_locked(self, schema_ver, temp_schema_ver):
        """校验 meta/main/TEMP 触发器与同名遮蔽完整性（供 S1 事务内只读 meta 复用调用）。"""
        reuse_ok = self._trigger_cache_reuse_ok_locked()
        return self._orders_triggers_intact_locked(
            schema_ver, temp_schema_ver, allow_trusted_txn_cache=reuse_ok
        )

    def _can_reuse_meta_in_txn_locked(self, key, copy_value):
        """S1 守卫：判定写事务内是否可安全复用已冻结只读 meta 或事务私有 memo，返回 (ok, reason)。"""
        if copy_value:
            return False, 'copy_value'
        if not fast_txn_meta_readonly_enabled():
            return False, 'disabled'
        if self.closed or self._rollback_poisoned:
            return False, 'closed_or_poisoned'
        if not self._in_store_txn:
            return False, 'not_store_txn'
        if key in PUBLIC_KEYS:
            return False, 'public_key'
        if key in self._txn_meta_dirty:
            return False, 'meta_dirty'
        if not (method_unhooked(self, 'meta', _ORIG_STORE_META)
                and method_unhooked(self, 'set_meta', _ORIG_STORE_SET_META)
                and method_unhooked(self, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION)
                and method_unhooked(self, 'cached_meta', _ORIG_STORE_CACHED_META)
                and method_unhooked(self, 'meta_readonly', _ORIG_STORE_META_READONLY)
                and method_unhooked(self, '_read_meta_revision', _ORIG_STORE_READ_META_REVISION)):
            return False, 'hooked'
        if self._txn_start_changes != self._accounted_total_changes:
            self._txn_ro_frozen_memo.clear()
            return False, 'unaccounted_prior'
        clean_prewrite = self._in_clean_prewrite_txn()
        if not (clean_prewrite or (
                self._trusted_write_depth == 0
                and (self.db.total_changes - self._txn_start_changes) == self._txn_trusted_changes)):
            self._txn_ro_frozen_memo.clear()
            return False, 'untrusted_txn_write'
        schema_key = self._meta_cache_schema_locked()
        if schema_key is None or not self._meta_triggers_intact_locked(*schema_key):
            self._txn_ro_frozen_memo.clear()
            return False, 'triggers_unverified'
        return True, None

    def _read_meta_revision(self, key, known_rev, default, *, copy_value=True):
        with self.lock:
            self._ensure_not_poisoned()
            in_ro_snap = self._in_clean_read_snapshot()
            if self.db.in_transaction and not in_ro_snap:
                if not copy_value and fast_txn_meta_readonly_enabled():
                    can_reuse, fb_reason = self._can_reuse_meta_in_txn_locked(key, copy_value)
                    if can_reuse:
                        denied_until = self._data_version_auth_denied_until
                        if denied_until and time.monotonic() < denied_until:
                            record_fast_path('s1_txn_meta', 'fallback.pragma_denied')
                        else:
                            if denied_until:
                                self._data_version_auth_denied_until = 0.0
                            probe = None
                            version = None
                            data_ver = None
                            if fast_clean_txn_probes_enabled() and self._frozen_probe_key_locked() is not None:
                                hdr_m = self._ensure_frozen_header_locked(in_ro_snap=False)
                                if hdr_m is not None:
                                    res_m = self._probe_meta_keys_cte_locked(
                                        (key,), hdr_m[3], hdr_m[4], hdr_m[5], in_txn=True, in_ro_snap=False,
                                    )
                                    if res_m is not None:
                                        version = res_m[0]
                                        data_ver = hdr_m[3]
                            if version is None:
                                try:
                                    probe = self.db.execute(
                                        'SELECT coalesce((SELECT rev FROM main.meta_revision WHERE key=?), 0),'
                                        ' (SELECT 1 FROM main.meta WHERE key=?),'
                                        ' (SELECT data_version FROM pragma_data_version)',
                                        (key, key),
                                    ).fetchone()
                                except sqlite3.DatabaseError as err:
                                    if self._is_auth_denied_error(err):
                                        self._data_version_auth_denied_until = time.monotonic() + 1.0
                                    probe = None
                                if (probe is not None and len(probe) == 3
                                        and type(probe[0]) is int and type(probe[2]) is int):
                                    version = (probe[0], probe[1] is not None)
                                    data_ver = probe[2]
                            if version is not None and data_ver is not None:
                                if not version[1]:
                                    self._txn_ro_frozen_memo[key] = ((version, data_ver), _META_MISSING)
                                    record_fast_path('s1_txn_meta', 'hit')
                                    return None, default, True
                                if data_ver == self._last_data_version:
                                    cached_view = self._ro_frozen_cache.get((key, _RAW_META_CACHE))
                                    if cached_view is not None and cached_view[0] == version:
                                        record_fast_path('s1_txn_meta', 'hit')
                                        return None, cached_view[1], True
                                    if fast_clean_txn_probes_enabled():
                                        cached_raw = self._ro_cache.get((key, _RAW_META_CACHE))
                                        if cached_raw is not None and cached_raw[0] == version:
                                            val_raw = cached_raw[1]
                                            if val_raw is _META_MISSING:
                                                record_fast_path('s1_txn_meta', 'hit')
                                                return None, default, True
                                            if val_raw is None or type(val_raw) in _IMMUTABLE_SCALAR_TYPES:
                                                record_fast_path('s1_txn_meta', 'hit')
                                                return None, val_raw, True
                                memo_entry = self._txn_ro_frozen_memo.get(key)
                                if memo_entry is not None and memo_entry[0] == (version, data_ver):
                                    record_fast_path('s1_txn_meta', 'hit')
                                    return None, (default if memo_entry[1] is _META_MISSING else memo_entry[1]), True
                                row = self.db.execute('SELECT value FROM main.meta WHERE key=?', (key,)).fetchone()
                                if row is None:
                                    self._txn_ro_frozen_memo[key] = ((version, data_ver), _META_MISSING)
                                    record_fast_path('s1_txn_meta', 'hit')
                                    return None, default, True
                                val = json.loads(row[0])
                                if val is not None and type(val) not in _IMMUTABLE_SCALAR_TYPES:
                                    frozen = freeze_json_strict(val)
                                    if frozen is not None:
                                        val = frozen
                                if (val is None or type(val) in _IMMUTABLE_SCALAR_TYPES
                                        or type(val) in (FrozenDict, FrozenList)):
                                    self._txn_ro_frozen_memo[key] = ((version, data_ver), val)
                                    record_fast_path('s1_txn_meta', 'hit')
                                else:
                                    record_fast_path('s1_txn_meta', 'fallback.unfreezable')
                                return None, val, True
                            record_fast_path('s1_txn_meta', 'fallback.probe_failed')
                    else:
                        record_fast_path('s1_txn_meta', f'fallback.{fb_reason}')
                elif (copy_value
                        and fast_clean_txn_probes_enabled()
                        and self._in_store_txn
                        and key not in PUBLIC_KEYS
                        and key not in self._txn_meta_dirty
                        and self._frozen_probe_key_locked() is not None
                        and method_unhooked(self, 'meta', _ORIG_STORE_META)
                        and method_unhooked(self, 'set_meta', _ORIG_STORE_SET_META)
                        and method_unhooked(self, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION)
                        and method_unhooked(self, 'cached_meta', _ORIG_STORE_CACHED_META)
                        and method_unhooked(self, 'meta_readonly', _ORIG_STORE_META_READONLY)
                        and method_unhooked(self, '_read_meta_revision', _ORIG_STORE_READ_META_REVISION)):
                    hdr_c = self._ensure_frozen_header_locked(in_ro_snap=False)
                    if hdr_c is not None:
                        res_c = self._probe_meta_keys_cte_locked(
                            (key,), hdr_c[3], hdr_c[4], hdr_c[5], in_txn=True, in_ro_snap=False,
                        )
                        if res_c is not None:
                            version_c = res_c[0]
                            data_ver_c = hdr_c[3]
                            if not version_c[1]:
                                self._txn_ro_frozen_memo[key] = ((version_c, data_ver_c), _META_MISSING)
                                return None, default, True
                            if data_ver_c == self._last_data_version:
                                cached_c = self._ro_cache.get((key, _RAW_META_CACHE))
                                if cached_c is not None and cached_c[0] == version_c:
                                    val_c = cached_c[1]
                                    if val_c is _META_MISSING:
                                        return None, default, True
                                    if val_c is None or type(val_c) in _IMMUTABLE_SCALAR_TYPES:
                                        return None, val_c, True
                                    return None, deepcopy(val_c), True
                            memo_c = self._txn_ro_frozen_memo.get(key)
                            if memo_c is not None and memo_c[0] == (version_c, data_ver_c):
                                val_c = memo_c[1]
                                if val_c is _META_MISSING:
                                    return None, default, True
                                if val_c is None or type(val_c) in _IMMUTABLE_SCALAR_TYPES:
                                    return None, val_c, True
                                return None, deepcopy(val_c), True
                            row_c = self.db.execute('SELECT value FROM main.meta WHERE key=?', (key,)).fetchone()
                            if row_c is None:
                                self._txn_ro_frozen_memo[key] = ((version_c, data_ver_c), _META_MISSING)
                                return None, default, True
                            val_c = json.loads(row_c[0])
                            if val_c is None or type(val_c) in _IMMUTABLE_SCALAR_TYPES:
                                self._txn_ro_frozen_memo[key] = ((version_c, data_ver_c), val_c)
                                return None, val_c, True
                            frozen_c = freeze_json_strict(val_c)
                            if frozen_c is not None:
                                self._txn_ro_frozen_memo[key] = ((version_c, data_ver_c), frozen_c)
                            return None, val_c, True
                row = self.db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
                val = json.loads(row[0]) if row else default
                if not copy_value and row and val is not None and type(val) not in _IMMUTABLE_SCALAR_TYPES:
                    frozen = freeze_json_strict(val)
                    if frozen is not None:
                        val = frozen
                return None, val, True
            cache_key = (key, _RAW_META_CACHE)
            can_use_ro_cache = (self.db.total_changes == self._accounted_total_changes)
            review = (self._review_cache_valid_locked()
                      and method_unhooked(self, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION))
            if review and cache_key in self._review_reads:
                version = self._review_reads[cache_key]
            else:
                version = None
                if in_ro_snap and fast_clean_txn_probes_enabled():
                    if (self._frozen_probe_key_locked() is not None
                            and method_unhooked(self, 'meta', _ORIG_STORE_META)
                            and method_unhooked(self, 'set_meta', _ORIG_STORE_SET_META)
                            and method_unhooked(self, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION)
                            and method_unhooked(self, 'cached_meta', _ORIG_STORE_CACHED_META)
                            and method_unhooked(self, 'meta_readonly', _ORIG_STORE_META_READONLY)
                            and method_unhooked(self, '_read_meta_revision', _ORIG_STORE_READ_META_REVISION)):
                        hdr_r = self._ensure_frozen_header_locked(in_ro_snap=True)
                        if hdr_r is None or hdr_r[3] != self._last_data_version:
                            # P1-RT2: 触发器/TEMP 篡改或跨连接 data_version 推进时严禁读写全局 _ro_cache/_ro_frozen_cache
                            can_use_ro_cache = False
                        else:
                            res_r = self._probe_meta_keys_cte_locked(
                                (key,), hdr_r[3], hdr_r[4], hdr_r[5], in_txn=True, in_ro_snap=True,
                            )
                            if res_r is not None:
                                version = res_r[0]
                    else:
                        can_use_ro_cache = False
                if version is None:
                    probe = self.db.execute(
                        'SELECT coalesce((SELECT rev FROM main.meta_revision WHERE key=?), 0),'
                        ' (SELECT 1 FROM main.meta WHERE key=?)',
                        (key, key),
                    ).fetchone()
                    version = (probe[0], probe[1] is not None)
                if review:
                    self._review_reads[cache_key] = version
            if version == known_rev:
                return version, None, False
            cached = self._ro_cache.get(cache_key) if can_use_ro_cache else None
            ro_cache_hit = (cached is not None and cached[0] == version)
            if ro_cache_hit:
                val = cached[1]
            else:
                row = self.db.execute(
                    'SELECT (SELECT value FROM main.meta WHERE key=?),'
                    ' coalesce((SELECT rev FROM main.meta_revision WHERE key=?), 0)',
                    (key, key),
                ).fetchone()
                raw, rev_num = row[0], row[1]
                version = (rev_num, raw is not None)
                if review:
                    self._review_reads[cache_key] = version
                if version == known_rev:
                    return version, None, False
                val = _META_MISSING if raw is None else json.loads(raw)
                if can_use_ro_cache and (not in_ro_snap or cached is None or version[0] > cached[0][0]):
                    self._ro_cache[cache_key] = (version, val)
            if val is _META_MISSING:
                return version, default, True
            if val is None or type(val) in _IMMUTABLE_SCALAR_TYPES:
                return version, val, True
            if not copy_value:
                cached_view = self._ro_frozen_cache.get(cache_key) if (can_use_ro_cache and ro_cache_hit) else None
                if cached_view is not None and cached_view[0] == version:
                    return version, cached_view[1], True
                frozen = freeze_json_strict(val)
                if frozen is not None:
                    if can_use_ro_cache and (not in_ro_snap or cached_view is None or version[0] > cached_view[0][0]):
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
            self._trusted_exec_exact_locked("""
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
            changed = self._trusted_exec_exact_locked(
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
            self._ensure_not_poisoned()
            if (fast_clean_txn_probes_enabled()
                    and self.db.in_transaction
                    and key not in self._txn_meta_dirty
                    and method_unhooked(self, 'meta', _ORIG_STORE_META)
                    and method_unhooked(self, 'set_meta', _ORIG_STORE_SET_META)
                    and method_unhooked(self, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION)
                    and method_unhooked(self, 'cached_meta', _ORIG_STORE_CACHED_META)
                    and method_unhooked(self, 'meta_readonly', _ORIG_STORE_META_READONLY)
                    and method_unhooked(self, '_read_meta_revision', _ORIG_STORE_READ_META_REVISION)):
                fkey = self._frozen_probe_key_locked()
                bucket = self._frozen_probe_memo.get(fkey) if fkey is not None else None
                hdr_m = bucket.get('header') if bucket is not None else None
                if hdr_m is not None and (not self._in_clean_read_snapshot() or hdr_m[3] == self._last_data_version):
                    return self._read_meta_revision(key, None, default, copy_value=True)[1]
            row = self.db.execute('SELECT value FROM main.meta WHERE key=?',(key,)).fetchone()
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
        if self._rollback_poisoned:
            raise sqlite3.OperationalError('transaction_rollback_failed')
        if self.db.in_transaction:
            self._txn_meta_dirty.add(key)
            self._txn_ro_frozen_memo.pop(key, None)
        self._invalidate_review_on_write_locked()
        with self._trusted_write_locked():
            self.db.execute('INSERT INTO main.meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,encode(value)))
        if key == 'universe_decisions':
            self._universe_decisions_hint_seq += 1
        if key in ('pair_cooldowns', 'baseline_samples_pruned_before'):
            self._baseline_meta_hint_seq += 1
        if key == 'runtime_config' or (key == 'baseline_samples_pruned_before' and not outside_window):
            self._record_floor_changes_locked({None})
        for cache_key in [entry for entry in self._ro_cache if entry[0] == key]:
            del self._ro_cache[cache_key]
        for cache_key in [entry for entry in self._ro_frozen_cache if entry[0] == key]:
            del self._ro_frozen_cache[cache_key]

    @staticmethod
    def _planner_entry_from_row(row):
        r1, r2 = row[6], row[7]
        ready = bool(r1) if type(r1) is int and (r1 == 0 or r1 == 1) else r1
        blocked = bool(r2) if type(r2) is int and (r2 == 0 or r2 == 1) else r2
        return PlannerBaselineRow(ready, blocked, row[1], row[2])

    def _apply_planner_cache_ops_locked(self, ops):
        cache = self._baseline_planner_cache
        if cache is None:
            return
        changed = False
        for op in ops:
            kind = op[0]
            if kind == 'clear':
                self._baseline_planner_cache = None
                self._baseline_planner_cache_ver = None
                self._baseline_planner_cache_epoch += 1
                return
            if kind == 'put':
                k, val = op[1], op[2]
                prev = cache.get(k)
                if prev != val:
                    cache[k] = val
                    changed = True
            elif kind == 'del_many':
                for k in op[1]:
                    if cache.pop(k, None) is not None:
                        changed = True
        if changed:
            self._baseline_planner_cache_epoch += 1

    def _record_planner_cache_ops_locked(self, ops):
        if not ops:
            return
        if self._in_store_txn:
            if self._txn_baseline_planner_ops is not None:
                self._txn_baseline_planner_ops.extend(ops)
        elif self._baseline_planner_cache is not None:
            if self.db.in_transaction:
                self._baseline_planner_cache = None
                self._baseline_planner_cache_ver = None
                self._baseline_planner_cache_epoch += 1
            else:
                self._apply_planner_cache_ops_locked(ops)

    def _public_db_version_locked(self):
        """校验 main 与任意 ATTACH 库（如 public）的 data_version/schema_version 及零未归账写入。"""
        if self.closed or self._rollback_poisoned:
            return None
        in_ro_snap = self._in_clean_read_snapshot()
        in_clean_prewrite = self._in_clean_prewrite_txn()
        if self.db.in_transaction and not in_ro_snap and not in_clean_prewrite:
            return None
        if self._data_version_auth_denied_until:
            if time.monotonic() < self._data_version_auth_denied_until:
                return None
            self._data_version_auth_denied_until = 0.0
        schema_key = self._meta_cache_schema_locked()
        if schema_key is None:
            return None
        if self.db.total_changes != self._accounted_total_changes:
            return None
        try:
            dv_row = self.db.execute('PRAGMA main.data_version').fetchone()
            db_list = self.db.execute('PRAGMA database_list').fetchall()
            attached = []
            for db_entry in db_list:
                name = db_entry[1]
                if name not in ('main', 'temp'):
                    qname = name.replace('"', '""')
                    adv = self.db.execute(f'PRAGMA "{qname}".data_version').fetchone()
                    asv = self.db.execute(f'PRAGMA "{qname}".schema_version').fetchone()
                    if (adv is None or len(adv) != 1 or type(adv[0]) is not int
                            or asv is None or len(asv) != 1 or type(asv[0]) is not int):
                        return None
                    attached.append((name, adv[0], asv[0]))
        except sqlite3.DatabaseError as err:
            if self._is_auth_denied_error(err):
                self._data_version_auth_denied_until = time.monotonic() + 1.0
            return None
        if dv_row is None or len(dv_row) != 1 or type(dv_row[0]) is not int:
            return None
        data_ver = dv_row[0]
        if in_ro_snap and data_ver != self._last_data_version:
            return None
        return (data_ver, schema_key[0], schema_key[1], tuple(attached))

    def _planner_cache_get_locked(self):
        """WP-4B / 3C P0-6 增量基线规划视图缓存：校验 main+ATTACH data_version + schema_version + 零未归账写入。"""
        in_ro_snap = self._in_clean_read_snapshot()
        ver_tuple = self._public_db_version_locked()
        if ver_tuple is None:
            if self._baseline_planner_cache is not None:
                self._baseline_planner_cache = None
                self._baseline_planner_cache_ver = None
                self._baseline_planner_cache_epoch += 1
            return None
        if self._baseline_planner_cache is not None and self._baseline_planner_cache_ver == ver_tuple:
            return self._baseline_planner_cache
        if in_ro_snap:
            return None
        cache = {}
        for r in self.db.execute('SELECT key, ready, blocked, baseline_bps, mad_bps FROM baseline_state'):
            r1, r2 = r[1], r[2]
            ready = bool(r1) if type(r1) is int and (r1 == 0 or r1 == 1) else r1
            blocked = bool(r2) if type(r2) is int and (r2 == 0 or r2 == 1) else r2
            cache[r[0]] = PlannerBaselineRow(ready, blocked, r[3], r[4])
        self._baseline_planner_cache = cache
        self._baseline_planner_cache_ver = ver_tuple
        self._baseline_planner_cache_epoch += 1
        return cache

    def baseline_states_for_planner(self, keys, *, _ro_epoch=_NO_TICKER_UPDATE):
        if _ro_epoch is not _NO_TICKER_UPDATE:
            return self.baseline_states_for_planner_ro(known_epoch=_ro_epoch)
        if (stage3_perf_fast_path_enabled()
                and method_unhooked(self, '_planner_rows', PublicStore._planner_rows)):
            if not keys:
                return {}
            with self.lock:
                self._ensure_not_poisoned()
                cache = self._planner_cache_get_locked()
                if cache is not None:
                    return {k: dict(cache[k]) for k in dict.fromkeys(keys) if k in cache}
        return super().baseline_states_for_planner(keys)

    def baseline_states_for_planner_ro(self, known_epoch=None):
        """阶段 3C P0-6：持锁校验版本后返回 (epoch, dict(cache))；epoch 未变时返回 (epoch, None) 供调用方零拷贝复用。"""
        if (not stage3c_perf_fast_path_enabled()
                or not method_unhooked(self, '_planner_rows', PublicStore._planner_rows)):
            return None, None
        with self.lock:
            self._ensure_not_poisoned()
            cache = self._planner_cache_get_locked()
            if cache is None:
                return None, None
            ep = self._baseline_planner_cache_epoch
            if known_epoch is not None and ep == known_epoch:
                return ep, None
            return ep, dict(cache)

    def _market_tickers_cache_get_locked(self):
        """阶段 3C P1-5：market_tickers 内存只读缓存（校验 main+ATTACH data_version + schema_version + 零未归账写入）。"""
        in_ro_snap = self._in_clean_read_snapshot()
        ver_tuple = self._public_db_version_locked()
        if ver_tuple is None:
            if self._market_tickers_cache is not None:
                self._market_tickers_cache = None
                self._market_tickers_parsed = None
                self._market_tickers_cache_ver = None
                self._market_tickers_cache_epoch += 1
            return None, None, 0
        if self._market_tickers_cache is not None and self._market_tickers_cache_ver == ver_tuple:
            return self._market_tickers_cache, self._market_tickers_parsed, self._market_tickers_cache_epoch
        if in_ro_snap:
            return None, None, 0
        cache, parsed = _build_market_tickers_cache(self.db.execute('SELECT * FROM market_tickers'))
        self._market_tickers_cache = cache
        self._market_tickers_parsed = parsed
        self._market_tickers_cache_ver = ver_tuple
        self._market_tickers_cache_epoch += 1
        return cache, parsed, self._market_tickers_cache_epoch

    def market_tickers(self, keys):
        if (stage3c_perf_fast_path_enabled()
                and method_unhooked(self, '_planner_rows', PublicStore._planner_rows)
                and method_unhooked(self, 'replace_public_rows', _ORIG_STORE_REPLACE_PUBLIC_ROWS)):
            if not keys:
                return {}
            with self.lock:
                self._ensure_not_poisoned()
                cache, _, _ = self._market_tickers_cache_get_locked()
                if cache is not None:
                    return {k: dict(cache[k]) for k in dict.fromkeys(keys) if k in cache}
        return super().market_tickers(keys)

    def market_tickers_ro(self, keys):
        """阶段 3C P1-5：返回 (epoch, quotes_ro, parsed_tuple) 零拷贝只读视图，跳过逐行 dict 拷贝与字符串浮点重解析。"""
        if (not stage3c_perf_fast_path_enabled()
                or not method_unhooked(self, 'market_tickers', _ORIG_STORE_MARKET_TICKERS)
                or not method_unhooked(self, '_planner_rows', PublicStore._planner_rows)
                or not method_unhooked(self, 'replace_public_rows', _ORIG_STORE_REPLACE_PUBLIC_ROWS)):
            return None, self.market_tickers(keys), None
        if not keys:
            return 0, {}, None
        with self.lock:
            self._ensure_not_poisoned()
            cache, parsed, ep = self._market_tickers_cache_get_locked()
            if cache is None:
                return None, super().market_tickers(keys), None
            filtered = {k: cache[k] for k in keys if k in cache}
            if len(filtered) == len(cache):
                return ep, filtered, parsed
            pm, pv, prm = parsed
            sub_m = {k: pm[k] for k in filtered if k in pm}
            sub_v = {k: pv[k] for k in filtered if k in pv}
            sub_rm = {k: prm[k] for k in filtered if k in prm}
            return ep, filtered, (sub_m, sub_v, sub_rm)

    def delete_stale_v2_baseline_states(self, stale_keys):
        """阶段 3C WP-7A：收口过期冷 v2 baseline_state 删除，走 _trusted_write_locked + 增量规划缓存更新。"""
        stale = [(k,) for k in stale_keys]
        if not stale:
            return 0
        with self._floor_delivery(), self.lock:
            self._ensure_not_poisoned()
            if self._read_snapshot_depth > 0:
                raise RuntimeError('write_inside_read_snapshot')
            self._invalidate_review_on_write_locked()
            with self._trusted_write_locked():
                cur = self.db.executemany('DELETE FROM baseline_state WHERE key=?', stale)
            if self._baseline_planner_cache is not None:
                self._record_planner_cache_ops_locked((('del_many', list(stale_keys)),))
            if cur.rowcount:
                self._record_floor_changes_locked(set(stale_keys))
            return cur.rowcount

    def write_public(self, key, value):
        with self._floor_delivery(), self.lock:
            self._ensure_not_poisoned()
            self._invalidate_review_on_write_locked()
            if key == 'baseline_status':
                with self.transaction():
                    with self._trusted_write_locked():
                        super().write_public(key, value)
                    self._record_planner_cache_ops_locked((('clear',),))
                    self._record_floor_changes_locked({None})
            else:
                with self._trusted_write_locked():
                    super().write_public(key, value)

    def replace_public_rows(self, table, columns, key_count, rows):
        with self._floor_delivery(), self.lock:
            self._ensure_not_poisoned()
            self._invalidate_review_on_write_locked()
            is_tickers = (table == 'market_tickers')
            rows_arg = list(rows) if is_tickers else rows
            with self._trusted_write_locked():
                res = super().replace_public_rows(table, columns, key_count, rows_arg)
            if is_tickers:
                if tuple(columns) == ('market_key', 'mid', 'volume', 'at', 'received_at', 'volume_basis'):
                    next_cache = _build_market_tickers_cache(rows_arg)
                else:
                    next_cache = None
                if self._in_store_txn:
                    self._txn_market_tickers_next = next_cache
                elif self.db.in_transaction:
                    self._market_tickers_cache = None
                    self._market_tickers_parsed = None
                    self._market_tickers_cache_ver = None
                    self._market_tickers_cache_epoch += 1
                elif next_cache is None:
                    self._market_tickers_cache = None
                    self._market_tickers_parsed = None
                    self._market_tickers_cache_ver = None
                    self._market_tickers_cache_epoch += 1
                else:
                    self._market_tickers_cache, self._market_tickers_parsed = next_cache
                    self._market_tickers_cache_ver = self._public_db_version_locked()
                    self._market_tickers_cache_epoch += 1
            return res

    def save_baseline_state(self, state):
        with self._floor_delivery(), self.lock:
            self._ensure_not_poisoned()
            try:
                with self._trusted_write_locked():
                    super().save_baseline_state(state)
                if self._baseline_planner_cache is not None:
                    row = self._baseline_state_row(state)
                    self._record_planner_cache_ops_locked((('put', row[0], self._planner_entry_from_row(row)),))
            finally:
                self._invalidate_review_on_write_locked()

    def save_baseline_states(self, states, *, _encoded=False):
        with self._floor_delivery(), self.lock:
            self._ensure_not_poisoned()
            try:
                rows = list(states) if _encoded else list(states)
                with self._trusted_write_locked():
                    if _encoded:
                        super().save_baseline_states(rows, _encoded=True)
                    else:
                        super().save_baseline_states(rows)
                if self._baseline_planner_cache is not None and rows:
                    if _encoded:
                        ops = [('put', r[0], self._planner_entry_from_row(r)) for r in rows]
                    else:
                        ops = [
                            ('put', r[0], self._planner_entry_from_row(r))
                            for r in (self._baseline_state_row(s) for s in rows)
                        ]
                    self._record_planner_cache_ops_locked(ops)
            finally:
                self._invalidate_review_on_write_locked()

    def prune_baseline_states(self, bases, active=lambda: True, *, include_v2=True):
        from .baseline import baseline_key_base
        bases = set(bases)
        after = ''
        while True:
            with self.lock:
                self._ensure_not_poisoned()
                if not active():
                    return
                keys = [r[0] for r in self.db.execute(
                    'SELECT key FROM baseline_state WHERE key>? ORDER BY key LIMIT 512', (after,))]
            if not keys:
                return
            stale = [
                (key,) for key in keys
                if (include_v2 or not key.startswith('v2|')) and baseline_key_base(key) not in bases
            ]
            if stale:
                with self._floor_delivery(), active_transaction(self, active) as accepted:
                    if not accepted:
                        return
                    with self._trusted_write_locked():
                        self.db.executemany('DELETE FROM baseline_state WHERE key=?', stale)
                    stale_keys = [row[0] for row in stale]
                    if self._baseline_planner_cache is not None:
                        self._record_planner_cache_ops_locked((('del_many', stale_keys),))
                    self._record_floor_changes_locked(set(stale_keys))
            if len(keys) < 512:
                return
            after = keys[-1]

    def assert_startable(self):
        if self.meta('state') == 'HALTED':
            raise ValueError('HALTED_manual_clear_required')

    def event(self, kind, value=None, cid=None):
        with self.lock:
            if self._read_snapshot_depth > 0:
                raise RuntimeError('write_inside_read_snapshot')
            if self._rollback_poisoned:
                raise sqlite3.OperationalError('transaction_rollback_failed')
            self._drain_pending_audit_events()
            self._invalidate_review_on_write_locked()
            with self._trusted_write_locked():
                self.db.execute('INSERT INTO events(at,cid,kind,value) VALUES (?,?,?,?)',
                                (time.time(), cid, kind, encode(value or {})))

    def events(self):
        with self.lock:
            self._ensure_not_poisoned()
            self._drain_pending_audit_events()
            return [dict(r) for r in self.db.execute('SELECT * FROM events ORDER BY id')]

    def order_events(self, cid, *, exclude_kinds=()):
        with self.lock:
            self._ensure_not_poisoned()
            self._drain_pending_audit_events()
            if exclude_kinds:
                excluded = tuple(str(k) for k in exclude_kinds)
                placeholders = ','.join('?' for _ in excluded)
                return [dict(r) for r in self.db.execute(
                    f'SELECT * FROM events WHERE cid=? AND kind NOT IN ({placeholders}) ORDER BY id',
                    (cid, *excluded))]
            return [dict(r) for r in self.db.execute('SELECT * FROM events WHERE cid=? ORDER BY id',(cid,))]

    def order(self, cid):
        with self.lock:
            self._ensure_not_poisoned()
            if fast_clean_txn_probes_enabled() and method_unhooked(self, 'order', _ORIG_STORE_ORDER):
                fkey = self._frozen_probe_key_locked()
                if fkey is not None:
                    bucket = self._frozen_probe_memo.get(fkey)
                    hdr = bucket.get('header') if bucket is not None else None
                    if hdr is not None and hdr[6] is not None:
                        cache = self._non_excluded_orders_cache
                        if (cache is not None
                                and cache.orders_rev == hdr[0]
                                and cache.data_version == hdr[3]
                                and cache.schema_version == hdr[4]
                                and cache.temp_schema_version == hdr[5]
                                and cache.rev_epoch == hdr[6]):
                            entry = cache.rows_by_cid.get(cid)
                            if entry is not None:
                                return _safe_json_loads(entry[3]) if entry[3] is not None else deepcopy(entry[1])
            row = self.db.execute('SELECT value FROM orders WHERE cid=?',(cid,)).fetchone()
            return _safe_json_loads(row[0]) if row else None

    def raw_order(self, cid):
        with self.lock:
            self._ensure_not_poisoned()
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

    def _apply_standalone_order_cache_locked(self, op, fp_inc=0):
        """在单笔 save_order（含嵌套 intent_commit）提交后复核主键回读与版本链，安全推进 fp_harmless 并 O(1) 增量更新订单缓存；任何失配立即保守失效。"""
        fill_harmless = self._pending_commit_fill_harmless
        def _fail_closed():
            self._non_excluded_orders_cache = None
            self._journal_fill_fp_seq += 1
            self._journal_fill_fp_ctx = None
            if fp_inc:
                self._expected_fp_harmless_rev = None
                self._orders_rev_epoch += 1
                self._rebaseline_fp_hwm_after_epoch_bump_locked()
        def _sync_fill_fp(rev_before_v, cur_rev_v, ctx4_v):
            if fill_harmless and self._journal_fill_fp_ctx == (rev_before_v, *ctx4_v):
                self._journal_fill_fp_ctx = (cur_rev_v, *ctx4_v)
            else:
                self._journal_fill_fp_seq += 1
                self._journal_fill_fp_ctx = None
        try:
            rev_before, rev_after, stored_cid, rowid, encoded, included, is_fp_harmless = op
            if self.closed or self._rollback_poisoned or self.db.in_transaction:
                _fail_closed()
                return
            if not isinstance(stored_cid, str) or not stored_cid:
                _fail_closed()
                return
            if fp_inc != (1 if is_fp_harmless else 0):
                _fail_closed()
                return
            meta = self._read_orders_meta_and_pragmas_locked()
            if meta is None:
                _fail_closed()
                return
            cur_rev, cur_fp_rev, cur_dv, cur_sv, cur_tsv = meta
            if not self._orders_triggers_intact_locked(cur_sv, cur_tsv):
                _fail_closed()
                return
            if cur_rev != rev_after or rev_after != rev_before + 1:
                _fail_closed()
                return
            # 提交后按主键直读复核最终落库值，彻底封堵外层事务 SAVEPOINT 局部回滚伪造增量。
            rb = self.db.execute(
                "SELECT rowid, cid, value FROM main.orders WHERE cid=?", (stored_cid,)
            ).fetchone()
            if rb is None or rb[0] != rowid or rb[1] != stored_cid or rb[2] != encoded:
                _fail_closed()
                return
            if fp_inc:
                if (self._expected_fp_harmless_rev is not None
                        and self._orders_rev_hwm_ctx == (cur_dv, cur_sv, cur_tsv)
                        and cur_fp_rev == self._expected_fp_harmless_rev + fp_inc
                        and cur_fp_rev <= cur_rev):
                    self._expected_fp_harmless_rev = cur_fp_rev
                else:
                    _fail_closed()
                    return
            cache = self._non_excluded_orders_cache
            cvr_orders_on = (
                fast_journal_fp_enabled()
                or fast_exposure_delta_enabled()
                or fast_ownership_delta_enabled()
                or fast_orders_aux_delta_enabled()
                or fast_exposure_override_enabled()
            )
            if not cvr_orders_on and cache is None:
                self._journal_fill_fp_seq += 1
                self._journal_fill_fp_ctx = None
                return
            cur_epoch = self._observe_orders_revs_locked(cur_rev, cur_fp_rev, cur_dv, cur_sv, cur_tsv)
            if cur_epoch is None:
                if cvr_orders_on:
                    _fail_closed()
                else:
                    self._non_excluded_orders_cache = None
                    self._journal_fill_fp_seq += 1
                    self._journal_fill_fp_ctx = None
                return
            ctx4 = (cur_dv, cur_sv, cur_tsv, cur_epoch)
            _sync_fill_fp(rev_before, cur_rev, ctx4)
            if cache is None:
                return
            if (self._non_excluded_orders_cache is not cache
                    or cache.orders_rev != rev_before
                    or cache.data_version != cur_dv
                    or cache.schema_version != cur_sv
                    or cache.temp_schema_version != cur_tsv
                    or cache.rev_epoch != cur_epoch):
                self._non_excluded_orders_cache = None
                return
            od = cache.rows_by_cid
            keep_raw = cache.has_raw
            if not included:
                old = od.pop(stored_cid, None)
                if old is not None:
                    cache.total_bytes -= old[2]
                    if old[0] == cache.max_rowid:
                        cache.max_rowid = next(reversed(od.values()))[0] if od else 0
                cache.orders_rev = cur_rev
                cache.snapshot = None
                cache.raw_snapshot = None
                if keep_raw:
                    changes = ((stored_cid, None, None, None),) if old is not None else ()
                    cache.recent_deltas.append((rev_before, cur_rev, ctx4, changes))
                return
            decoded = _safe_json_loads(encoded)
            if not isinstance(decoded, dict):
                self._non_excluded_orders_cache = None
                return
            if type(decoded.get('cid')) is not str or decoded.get('cid') != stored_cid:
                self._non_excluded_orders_cache = None
                return
            cloned, ok = _validate_and_clone_json(decoded, freeze=True)
            if not ok or not isinstance(cloned, FrozenDict):
                self._non_excluded_orders_cache = None
                return
            val_len = len(encoded.encode('utf-8'))
            new_bytes = len(stored_cid.encode('utf-8')) + (val_len * 2 if keep_raw else val_len)
            stored_raw = encoded if keep_raw else None
            old = od.get(stored_cid)
            if old is not None:
                if old[0] != rowid:
                    self._non_excluded_orders_cache = None
                    return
                new_total = cache.total_bytes - old[2] + new_bytes
                if new_total > _NON_EXCLUDED_ORDERS_MAX_BYTES:
                    self._non_excluded_orders_cache = None
                    return
                od[stored_cid] = (rowid, cloned, new_bytes, stored_raw)
                cache.total_bytes = new_total
                cache.orders_rev = cur_rev
                cache.snapshot = None
                cache.raw_snapshot = None
                if keep_raw:
                    cache.recent_deltas.append((rev_before, cur_rev, ctx4, ((stored_cid, rowid, encoded, cloned),)))
                return
            if (not isinstance(rowid, int) or rowid <= cache.max_rowid
                    or len(od) + 1 > _NON_EXCLUDED_ORDERS_MAX_ROWS
                    or cache.total_bytes + new_bytes > _NON_EXCLUDED_ORDERS_MAX_BYTES):
                self._non_excluded_orders_cache = None
                return
            od[stored_cid] = (rowid, cloned, new_bytes, stored_raw)
            cache.max_rowid = rowid
            cache.total_bytes += new_bytes
            cache.orders_rev = cur_rev
            cache.snapshot = None
            cache.raw_snapshot = None
            if keep_raw:
                cache.recent_deltas.append((rev_before, cur_rev, ctx4, ((stored_cid, rowid, encoded, cloned),)))
        except Exception:
            _fail_closed()

    def _apply_order_ops_cache_locked(self, ops, fp_inc=0):
        """在事务内多笔 save_order（含 save_orders）提交后复核连续版本链与单 SQL 主键回读，安全推进 fp_harmless 并增量更新订单缓存；任一步失配立即 fail-closed。"""
        fill_harmless = self._pending_commit_fill_harmless
        def _fail_closed():
            self._non_excluded_orders_cache = None
            self._journal_fill_fp_seq += 1
            self._journal_fill_fp_ctx = None
            if fp_inc:
                self._expected_fp_harmless_rev = None
                self._orders_rev_epoch += 1
                self._rebaseline_fp_hwm_after_epoch_bump_locked()
        def _sync_fill_fp(rev_before_v, cur_rev_v, ctx4_v):
            if fill_harmless and self._journal_fill_fp_ctx == (rev_before_v, *ctx4_v):
                self._journal_fill_fp_ctx = (cur_rev_v, *ctx4_v)
            else:
                self._journal_fill_fp_seq += 1
                self._journal_fill_fp_ctx = None
        try:
            if self.closed or self._rollback_poisoned or self.db.in_transaction or not ops:
                _fail_closed()
                return
            if sum(1 if op[6] else 0 for op in ops) != fp_inc:
                _fail_closed()
                return
            final = {}
            prev_after = None
            for idx, op in enumerate(ops):
                rev_before, rev_after, stored_cid, rowid, encoded, included, is_fp_harmless = op
                if (type(rev_before) is not int or type(rev_after) is not int
                        or rev_after != rev_before + 1
                        or (idx > 0 and rev_before != prev_after)
                        or not isinstance(stored_cid, str) or not stored_cid
                        or type(rowid) is not int or rowid <= 0
                        or not isinstance(encoded, str)):
                    _fail_closed()
                    return
                prev_after = rev_after
                prev_for_cid = final.get(stored_cid)
                if prev_for_cid is not None and prev_for_cid[3] != rowid:
                    _fail_closed()
                    return
                final[stored_cid] = op
            meta = self._read_orders_meta_and_pragmas_locked()
            if meta is None:
                _fail_closed()
                return
            cur_rev, cur_fp_rev, cur_dv, cur_sv, cur_tsv = meta
            if cur_rev != ops[-1][1]:
                _fail_closed()
                return
            if not self._orders_triggers_intact_locked(cur_sv, cur_tsv):
                _fail_closed()
                return
            # 提交后单 SQL 主键回读全部折叠后终值，封堵 SAVEPOINT 局部回滚、同 CID 覆盖及外连写。
            cids = list(final.keys())
            placeholders = ','.join('?' for _ in cids)
            rb_rows = self.db.execute(
                f"SELECT rowid, cid, value FROM main.orders WHERE cid IN ({placeholders})",
                cids,
            ).fetchall()
            if len(rb_rows) != len(final):
                _fail_closed()
                return
            seen_cids = set()
            for rb_rowid, rb_cid, rb_val in rb_rows:
                fop = final.get(rb_cid)
                if (fop is None or rb_cid in seen_cids
                        or rb_rowid != fop[3] or rb_cid != fop[2] or rb_val != fop[4]):
                    _fail_closed()
                    return
                seen_cids.add(rb_cid)
            if len(seen_cids) != len(final):
                _fail_closed()
                return
            if fp_inc:
                if (self._expected_fp_harmless_rev is not None
                        and self._orders_rev_hwm_ctx == (cur_dv, cur_sv, cur_tsv)
                        and cur_fp_rev == self._expected_fp_harmless_rev + fp_inc
                        and cur_fp_rev <= cur_rev):
                    self._expected_fp_harmless_rev = cur_fp_rev
                else:
                    _fail_closed()
                    return
            cache = self._non_excluded_orders_cache
            cvr_orders_on = (
                fast_journal_fp_enabled()
                or fast_exposure_delta_enabled()
                or fast_ownership_delta_enabled()
                or fast_orders_aux_delta_enabled()
                or fast_exposure_override_enabled()
            )
            if not cvr_orders_on and cache is None:
                self._journal_fill_fp_seq += 1
                self._journal_fill_fp_ctx = None
                return
            cur_epoch = self._observe_orders_revs_locked(cur_rev, cur_fp_rev, cur_dv, cur_sv, cur_tsv)
            if cur_epoch is None:
                if cvr_orders_on:
                    _fail_closed()
                else:
                    self._non_excluded_orders_cache = None
                    self._journal_fill_fp_seq += 1
                    self._journal_fill_fp_ctx = None
                return
            _sync_fill_fp(ops[0][0], cur_rev, (cur_dv, cur_sv, cur_tsv, cur_epoch))
            if cache is None:
                return
            if (self._non_excluded_orders_cache is not cache
                    or cache.orders_rev != ops[0][0]
                    or cache.data_version != cur_dv
                    or cache.schema_version != cur_sv
                    or cache.temp_schema_version != cur_tsv
                    or cache.rev_epoch != cur_epoch):
                self._non_excluded_orders_cache = None
                return
            od = cache.rows_by_cid
            keep_raw = cache.has_raw
            to_remove = []
            to_update = []
            to_insert = []
            for stored_cid, fop in final.items():
                _, _, _, rowid, encoded, included, _ = fop
                if not included:
                    to_remove.append(stored_cid)
                    continue
                decoded = _safe_json_loads(encoded)
                if not isinstance(decoded, dict):
                    self._non_excluded_orders_cache = None
                    return
                if type(decoded.get('cid')) is not str or decoded.get('cid') != stored_cid:
                    self._non_excluded_orders_cache = None
                    return
                cloned, ok = _validate_and_clone_json(decoded, freeze=True)
                if not ok or not isinstance(cloned, FrozenDict):
                    self._non_excluded_orders_cache = None
                    return
                val_len = len(encoded.encode('utf-8'))
                new_bytes = len(stored_cid.encode('utf-8')) + (val_len * 2 if keep_raw else val_len)
                stored_raw = encoded if keep_raw else None
                if stored_cid in od:
                    to_update.append((stored_cid, rowid, cloned, new_bytes, stored_raw))
                else:
                    to_insert.append((stored_cid, rowid, cloned, new_bytes, stored_raw))
            delta_changes = []
            for stored_cid in to_remove:
                old = od.pop(stored_cid, None)
                if old is not None:
                    cache.total_bytes -= old[2]
                    if keep_raw:
                        delta_changes.append((stored_cid, None, None, None))
            cache.max_rowid = next(reversed(od.values()))[0] if od else 0
            for stored_cid, rowid, cloned, new_bytes, raw_str in to_update:
                old = od[stored_cid]
                if old[0] != rowid:
                    self._non_excluded_orders_cache = None
                    return
                new_total = cache.total_bytes - old[2] + new_bytes
                if new_total > _NON_EXCLUDED_ORDERS_MAX_BYTES:
                    self._non_excluded_orders_cache = None
                    return
                od[stored_cid] = (rowid, cloned, new_bytes, raw_str)
                cache.total_bytes = new_total
                if keep_raw:
                    delta_changes.append((stored_cid, rowid, raw_str, cloned))
            to_insert.sort(key=lambda item: item[1])
            for stored_cid, rowid, cloned, new_bytes, raw_str in to_insert:
                if (rowid <= cache.max_rowid
                        or len(od) + 1 > _NON_EXCLUDED_ORDERS_MAX_ROWS
                        or cache.total_bytes + new_bytes > _NON_EXCLUDED_ORDERS_MAX_BYTES):
                    self._non_excluded_orders_cache = None
                    return
                od[stored_cid] = (rowid, cloned, new_bytes, raw_str)
                cache.max_rowid = rowid
                cache.total_bytes += new_bytes
                if keep_raw:
                    delta_changes.append((stored_cid, rowid, raw_str, cloned))
            cache.orders_rev = cur_rev
            cache.snapshot = None
            cache.raw_snapshot = None
            if keep_raw:
                cache.recent_deltas.append((ops[0][0], cur_rev, (cur_dv, cur_sv, cur_tsv, cur_epoch), tuple(delta_changes)))
        except Exception:
            _fail_closed()

    def _cached_non_excluded_orders_snapshot(self, *, require_raw=False):
        store_raw = bool(require_raw) or _orders_cache_store_raw()
        with self.lock:
            self._ensure_not_poisoned()
            if self.closed:
                return None
            in_ro_snap = self._in_clean_read_snapshot()
            in_clean_prewrite = self._in_clean_prewrite_txn()
            if (fast_clean_txn_probes_enabled()
                    and self.db.in_transaction
                    and (in_ro_snap or in_clean_prewrite or self._orders_cache_clean_in_txn_locked())
                    and self._frozen_probe_key_locked() is not None):
                hdr_ord = self._ensure_frozen_header_locked(in_ro_snap=in_ro_snap)
                if hdr_ord is None or hdr_ord[6] is None:
                    return None
                cur_rev, _cur_fp_rev, _, cur_dv, cur_sv, cur_tsv, cur_epoch = hdr_ord
                cache = self._non_excluded_orders_cache
                if (cache is not None
                        and cache.orders_rev == cur_rev
                        and cache.data_version == cur_dv
                        and cache.schema_version == cur_sv
                        and cache.temp_schema_version == cur_tsv
                        and cache.rev_epoch == cur_epoch):
                    if cache.snapshot is None:
                        cache.snapshot = tuple(entry[1] for entry in cache.rows_by_cid.values())
                    return cache.snapshot
                if not in_ro_snap and not in_clean_prewrite:
                    return None
            if self.db.in_transaction and not in_ro_snap and not in_clean_prewrite:
                if not self._orders_cache_clean_in_txn_locked():
                    return None
                cache = self._non_excluded_orders_cache
                if cache is None:
                    return None
                meta = self._read_orders_meta_and_pragmas_locked()
                if meta is None:
                    return None
                cur_rev, cur_fp_rev, cur_dv, cur_sv, cur_tsv = meta
                try:
                    triggers_ok = self._orders_triggers_intact_locked(
                        cur_sv, cur_tsv, allow_trusted_txn_cache=True
                    )
                except sqlite3.DatabaseError:
                    return None
                if not triggers_ok:
                    return None
                ctx = (cur_dv, cur_sv, cur_tsv)
                if (self._orders_rev_hwm_ctx == ctx
                        and self._expected_fp_harmless_rev is not None
                        and cur_fp_rev == self._expected_fp_harmless_rev
                        and cur_rev == self._orders_rev_hwm
                        and cur_fp_rev >= self._fp_harmless_hwm
                        and cur_fp_rev <= cur_rev
                        and cache.orders_rev == cur_rev
                        and cache.data_version == cur_dv
                        and cache.schema_version == cur_sv
                        and cache.temp_schema_version == cur_tsv
                        and cache.rev_epoch == self._orders_rev_epoch):
                    if cache.snapshot is None:
                        cache.snapshot = tuple(entry[1] for entry in cache.rows_by_cid.values())
                    return cache.snapshot
                return None
            meta = self._read_orders_meta_and_pragmas_locked()
            if meta is None:
                self._non_excluded_orders_cache = None
                return None
            cur_rev, cur_fp_rev, cur_dv, cur_sv, cur_tsv = meta
            trim = send_latency_trim_enabled() and stage1_perf_fast_path_enabled()
            try:
                triggers_ok = self._orders_triggers_intact_locked(
                    cur_sv, cur_tsv,
                    allow_trusted_txn_cache=(trim and self._trigger_cache_reuse_ok_locked()),
                )
            except sqlite3.DatabaseError:
                self._non_excluded_orders_cache = None
                return None
            if not triggers_ok:
                self._non_excluded_orders_cache = None
                return None
            cur_epoch = self._observe_orders_revs_locked(
                cur_rev, cur_fp_rev, cur_dv, cur_sv, cur_tsv, in_ro_snap=in_ro_snap
            )
            if cur_epoch is None:
                return None
            cache = self._non_excluded_orders_cache
            if (cache is not None
                    and cache.orders_rev == cur_rev
                    and cache.data_version == cur_dv
                    and cache.schema_version == cur_sv
                    and cache.temp_schema_version == cur_tsv
                    and cache.rev_epoch == cur_epoch):
                if cache.snapshot is None:
                    cache.snapshot = tuple(entry[1] for entry in cache.rows_by_cid.values())
                return cache.snapshot
            if (in_ro_snap and cache is not None
                    and cache.data_version == cur_dv
                    and cache.schema_version == cur_sv
                    and cache.temp_schema_version == cur_tsv
                    and cache.rev_epoch == cur_epoch
                    and cur_rev < cache.orders_rev):
                return None
            # P2-2：在同一 SQLite MVCC 读快照内完成显式 main.orders 预检（拒绝 NULL/非 text CID）与分批流式加载。
            own_load_tx = not self.db.in_transaction
            if own_load_tx:
                self.db.execute('BEGIN')
            try:
                if own_load_tx:
                    meta_snap = self._read_orders_meta_and_pragmas_locked()
                    if meta_snap is None:
                        return None
                    cur_rev, cur_fp_rev, cur_dv, cur_sv, cur_tsv = meta_snap
                    if not self._orders_triggers_intact_locked(
                        cur_sv, cur_tsv,
                        allow_trusted_txn_cache=(trim and self._trigger_cache_reuse_ok_locked(own_read_tx=True)),
                    ):
                        self._non_excluded_orders_cache = None
                        return None
                    cur_epoch = self._observe_orders_revs_locked(
                        cur_rev, cur_fp_rev, cur_dv, cur_sv, cur_tsv, in_ro_snap=False
                    )
                    if cur_epoch is None:
                        return None
                pre = self.db.execute(
                    "SELECT count(*),"
                    " coalesce(sum(CASE WHEN cid IS NULL OR typeof(cid) != 'text' OR cid = '' OR typeof(value) != 'text'"
                    " THEN 1 ELSE 0 END), 0),"
                    " coalesce(sum(length(CAST(coalesce(cid, '') AS BLOB)) + "
                    + ("2 * " if store_raw else "")
                    + "length(CAST(coalesce(value, '') AS BLOB))), 0) "
                    "FROM main.orders WHERE rowid > 0 AND coalesce(json_extract(value,'$.state'),'') NOT IN ('SHADOW','UNSENT')"
                ).fetchone()
                if (pre is None or type(pre[0]) is not int or type(pre[1]) is not int or type(pre[2]) is not int
                        or pre[1] > 0
                        or pre[0] > _NON_EXCLUDED_ORDERS_MAX_ROWS
                        or pre[2] > _NON_EXCLUDED_ORDERS_MAX_BYTES):
                    if (not in_ro_snap and self._non_excluded_orders_cache is not None
                            and self._non_excluded_orders_cache.orders_rev <= cur_rev):
                        self._non_excluded_orders_cache = None
                    return None
                raw_rows = []
                raw_bytes_total = 0
                over_limit = False
                self._orders_cache_rebuilds += 1
                cur = self.db.execute(
                    "SELECT rowid, cid, value FROM main.orders "
                    "WHERE rowid > 0 AND coalesce(json_extract(value,'$.state'),'') NOT IN ('SHADOW','UNSENT') "
                    "ORDER BY rowid ASC"
                )
                try:
                    while True:
                        batch = cur.fetchmany(64)
                        if not batch:
                            break
                        for rowid, db_cid, raw in batch:
                            if (len(raw_rows) >= _NON_EXCLUDED_ORDERS_MAX_ROWS
                                    or not isinstance(rowid, int) or rowid <= 0
                                    or not isinstance(db_cid, str) or not db_cid
                                    or not isinstance(raw, str)):
                                over_limit = True
                                break
                            val_b = len(raw.encode('utf-8'))
                            rb = len(db_cid.encode('utf-8')) + (val_b * 2 if store_raw else val_b)
                            raw_bytes_total += rb
                            if raw_bytes_total > _NON_EXCLUDED_ORDERS_MAX_BYTES:
                                over_limit = True
                                break
                            raw_rows.append((rowid, db_cid, raw, rb))
                        if over_limit:
                            break
                finally:
                    cur.close()
                if over_limit:
                    if (not in_ro_snap and self._non_excluded_orders_cache is not None
                            and self._non_excluded_orders_cache.orders_rev <= cur_rev):
                        self._non_excluded_orders_cache = None
                    return None
            finally:
                if own_load_tx and self.db.in_transaction:
                    self._safe_rollback_or_poison_locked()
        od = OrderedDict()
        max_rowid = 0
        total_bytes = 0
        for rowid, db_cid, raw, raw_bytes in raw_rows:
            if rowid <= max_rowid or db_cid in od:
                return None
            try:
                decoded = _safe_json_loads(raw)
            except Exception:
                return None
            if not isinstance(decoded, dict):
                return None
            if type(decoded.get('cid')) is not str or decoded.get('cid') != db_cid:
                return None
            cloned, ok = _validate_and_clone_json(decoded, freeze=True)
            if not ok or not isinstance(cloned, FrozenDict):
                return None
            od[db_cid] = (rowid, cloned, raw_bytes, raw if store_raw else None)
            max_rowid = rowid
            total_bytes += raw_bytes
        new_cache = _NonExcludedOrdersCache(
            cur_rev, cur_dv, cur_sv, cur_tsv, cur_epoch, od, max_rowid, total_bytes, has_raw=store_raw
        )
        new_cache.snapshot = tuple(entry[1] for entry in od.values())
        with self.lock:
            if not self.closed and not self._rollback_poisoned:
                meta2 = self._read_orders_meta_and_pragmas_locked()
                if meta2 is not None:
                    now_rev, now_fp_rev, now_dv, now_sv, now_tsv = meta2
                    trim_post = send_latency_trim_enabled() and stage1_perf_fast_path_enabled()
                    try:
                        triggers_ok = self._orders_triggers_intact_locked(
                            now_sv, now_tsv,
                            allow_trusted_txn_cache=(trim_post and self._trigger_cache_reuse_ok_locked()),
                        )
                    except sqlite3.DatabaseError:
                        triggers_ok = False
                    if triggers_ok:
                        now_epoch = self._observe_orders_revs_locked(
                            now_rev, now_fp_rev, now_dv, now_sv, now_tsv, in_ro_snap=in_ro_snap
                        )
                        if (now_epoch is not None and now_rev == cur_rev and now_dv == cur_dv
                                and now_sv == cur_sv and now_tsv == cur_tsv and now_epoch == cur_epoch):
                            prev = self._non_excluded_orders_cache
                            if not (in_ro_snap and prev is not None
                                    and prev.data_version == now_dv
                                    and prev.schema_version == now_sv
                                    and prev.temp_schema_version == now_tsv
                                    and prev.rev_epoch == now_epoch
                                    and now_rev < prev.orders_rev):
                                self._orders_cache_gen += 1
                                new_cache.cache_gen = self._orders_cache_gen
                                self._non_excluded_orders_cache = new_cache
        return new_cache.snapshot

    def save_order(self, order, kind=None):
        with self.transaction():
            db_cid = order['cid']
            encoded = encode(order)
            cid_is_valid_str = isinstance(db_cid, str) and bool(db_cid)
            trim = send_latency_trim_enabled() and stage1_perf_fast_path_enabled()
            try:
                sv_row = self.db.execute("PRAGMA main.schema_version").fetchone()
                tsv_row = self.db.execute("PRAGMA temp.schema_version").fetchone()
                if (sv_row is not None and len(sv_row) == 1 and type(sv_row[0]) is int
                        and tsv_row is not None and len(tsv_row) == 1 and type(tsv_row[0]) is int):
                    triggers_ok = self._orders_triggers_intact_locked(
                        sv_row[0], tsv_row[0],
                        allow_trusted_txn_cache=(trim and self._trigger_cache_reuse_ok_locked()),
                    )
                else:
                    triggers_ok = False
            except sqlite3.DatabaseError:
                triggers_ok = False
            prev_row = self.db.execute('SELECT value FROM main.orders WHERE cid=?', (db_cid,)).fetchone()
            prev_raw = prev_row[0] if prev_row is not None else None
            if self._txn_order_ops:
                ops_slot_ok = (
                    trim
                    and self._txn_order_ops_trim
                    and len(self._txn_order_ops) < _TXN_ORDER_OPS_MAX
                )
            else:
                ops_slot_ok = self._txn_standalone_order_op is None
            standalone_eligible = (
                cid_is_valid_str
                and triggers_ok
                and self._in_store_txn
                and not self._txn_orders_cache_tainted
                and ops_slot_ok
                and prev_raw != encoded
                and (kind is None or method_unhooked(self, 'event', _ORIG_STORE_EVENT))
            )
            fp_harmless_pre = (
                cid_is_valid_str
                and triggers_ok
                and (prev_raw is None or _order_fp_excluded_raw(prev_raw))
                and _order_fp_excluded_raw(encoded)
            )
            if fast_journal_fp_enabled():
                fill_fp_harmless_pre = (
                    cid_is_valid_str
                    and triggers_ok
                    and standalone_eligible
                    and (prev_raw is None or _order_fill_fp_harmless_single(prev_raw))
                    and _order_fill_fp_harmless_single(encoded)
                )
                if not fill_fp_harmless_pre:
                    self._txn_fill_fp_harmless = False
            else:
                self._txn_fill_fp_harmless = False
            harmless = self._inst_cd_order_harmless(order)
            need_rev = harmless or fp_harmless_pre or standalone_eligible
            rev_before = self._orders_rev_locked() if need_rev else None
            changes_before = self.db.total_changes
            cur = self.db.execute(
                'INSERT INTO main.orders VALUES (?,?) ON CONFLICT(cid) DO UPDATE SET value=excluded.value',
                (db_cid, encoded),
            )
            changes_delta = self.db.total_changes - changes_before
            if triggers_ok and cur.rowcount == 1 and changes_delta == 2:
                self._txn_trusted_changes += changes_delta
            rev_after = self._orders_rev_locked() if need_rev else None
            single_rev_bump = (
                need_rev
                and triggers_ok
                and cur.rowcount == 1
                and changes_delta == 2
                and rev_after == rev_before + 1
            )
            readback = None
            verified_write = False
            if single_rev_bump and (fp_harmless_pre or standalone_eligible):
                readback = self.db.execute(
                    "SELECT rowid, cid, value, coalesce(json_extract(value,'$.state'),'') NOT IN ('SHADOW','UNSENT') "
                    "FROM main.orders WHERE cid=?",
                    (db_cid,),
                ).fetchone()
                verified_write = (
                    readback is not None
                    and isinstance(readback[1], str)
                    and readback[1] == db_cid
                    and readback[2] == encoded
                )
            if harmless and single_rev_bump:
                # 抵扣量落库参与 SQLite 事务与 SAVEPOINT 回滚，绝不与 table_revision('orders') 脱节。
                with self._trusted_write_locked():
                    self.db.execute(
                        "INSERT INTO main.table_revision(name,rev) VALUES ('orders_harmless',1) "
                        "ON CONFLICT(name) DO UPDATE SET rev=rev+1"
                    )
            fp_bumped = False
            if fp_harmless_pre and verified_write:
                # 零成交非终态写前/写后均经主库/TEMP 触发器完整性、实际落库文本、rowcount、total_changes==2、orders_rev 与主键回读校验后才持久化抵扣。
                with self._trusted_write_locked():
                    self.db.execute(
                        "INSERT INTO main.table_revision(name,rev) VALUES ('orders_fp_harmless',1) "
                        "ON CONFLICT(name) DO UPDATE SET rev=rev+1"
                    )
                self._txn_fp_harmless_inc += 1
                fp_bumped = True
            if kind:
                self.event(kind, order, db_cid)
            chain_ok = (not self._txn_order_ops) or (rev_before == self._txn_order_ops[-1][1])
            post_trim = send_latency_trim_enabled() and stage1_perf_fast_path_enabled()
            if (standalone_eligible and verified_write
                    and not self._txn_orders_cache_tainted
                    and type(readback[0]) is int and readback[0] > 0
                    and post_trim == trim
                    and (not trim or chain_ok)):
                op = (
                    rev_before, rev_after, readback[1], readback[0], encoded,
                    bool(readback[3]), fp_bumped,
                )
                if trim:
                    if not self._txn_order_ops:
                        self._txn_order_ops_trim = True
                    self._txn_order_ops.append(op)
                    self._txn_standalone_order_op = op
                else:
                    self._txn_order_ops_trim = False
                    self._txn_standalone_order_op = op
            else:
                self._txn_orders_cache_tainted = True
                self._txn_fill_fp_harmless = False
                self._txn_standalone_order_op = None
                self._txn_order_ops.clear()
                self._txn_order_ops_trim = False
                self._non_excluded_orders_cache = None

    def save_orders(self, orders, kind=None):
        """Both records and their audit events commit or roll back together."""
        with self.transaction():
            trim = send_latency_trim_enabled() and stage1_perf_fast_path_enabled()
            if not (trim and method_unhooked(self, 'save_order', _ORIG_STORE_SAVE_ORDER)):
                self._txn_orders_cache_tainted = True
                self._txn_standalone_order_op = None
                self._txn_order_ops.clear()
                self._txn_order_ops_trim = False
                self._non_excluded_orders_cache = None
            for order in orders:
                self.save_order(order, kind)

    def cached_exposure_raw_rows(self):
        """S3 只读接口：在 5 元组版本与缓存一致且无未提交订单写时返回 (ver_5tuple, ((cid, raw_str), ...))，否则 (None, None)。"""
        with self.lock:
            self._ensure_not_poisoned()
            if self.closed:
                return None, None
            if self._non_excluded_orders_cache is not None and not self._non_excluded_orders_cache.has_raw:
                self._non_excluded_orders_cache = None
            snap = self._cached_non_excluded_orders_snapshot(require_raw=True)
            if snap is None:
                return None, None
            cache = self._non_excluded_orders_cache
            if cache is None or cache.snapshot is not snap or not cache.has_raw:
                return None, None
            if cache.raw_snapshot is None:
                cache.raw_snapshot = tuple((cid, entry[3]) for cid, entry in cache.rows_by_cid.items())
            ver = (
                cache.orders_rev,
                cache.data_version,
                cache.schema_version,
                cache.temp_schema_version,
                cache.rev_epoch,
            )
            return ver, cache.raw_snapshot

    def cached_raw_orders_by_cids(self, expected_ver, cids):
        """S15 只读按 CID 精确查询非排除订单缓存的 (rowid, raw_str)；版本不一致、缺 raw 或超 64 上限返回 None。"""
        if expected_ver is None or len(expected_ver) != 5:
            return None
        cids_tuple = tuple(cids)
        if len(cids_tuple) > 64:
            return None
        with self.lock:
            self._ensure_not_poisoned()
            if self.closed:
                return None
            cache = self._non_excluded_orders_cache
            if cache is None or not cache.has_raw:
                return None
            cur_ver = (
                cache.orders_rev,
                cache.data_version,
                cache.schema_version,
                cache.temp_schema_version,
                cache.rev_epoch,
            )
            if cur_ver != expected_ver:
                return None
            out = {}
            for cid in cids_tuple:
                entry = cache.rows_by_cid.get(cid)
                if entry is not None:
                    if entry[3] is None:
                        return None
                    out[cid] = (entry[0], entry[3])
            return out

    def orders_delta_since(self, from_ver, from_cache_gen=None):
        """S3B/S5 只读增量接口：返回 (cur_ver, cur_cache_gen, deltas_or_None, rowid_raw_rows_or_None, snap_or_None)。
        - 命中同版本：deltas=()；
        - 同代际连续差分链完整：deltas=tuple((cid, rowid_or_None, raw_or_None, frozen_or_None), ...)；
        - 断链或冷启动：deltas=None 并返回 rowid_raw_rows 与 snap 供 S3 回落全量重建；
        - 事务含未提交订单写/触发器异常/缓存不可用：返回全 None。
        """
        with self.lock:
            self._ensure_not_poisoned()
            if self.closed:
                return None, None, None, None, None
            if self._non_excluded_orders_cache is not None and not self._non_excluded_orders_cache.has_raw:
                self._non_excluded_orders_cache = None
            snap = self._cached_non_excluded_orders_snapshot(require_raw=True)
            if snap is None:
                return None, None, None, None, None
            cache = self._non_excluded_orders_cache
            if cache is None or cache.snapshot is not snap or not cache.has_raw:
                return None, None, None, None, None
            cur_ver = (
                cache.orders_rev,
                cache.data_version,
                cache.schema_version,
                cache.temp_schema_version,
                cache.rev_epoch,
            )
            cur_gen = cache.cache_gen
            if from_ver == cur_ver and (from_cache_gen is None or from_cache_gen == cur_gen):
                return cur_ver, cur_gen, (), None, None
            if (from_ver is not None
                    and (from_cache_gen is None or from_cache_gen == cur_gen)
                    and from_ver[1:] == cur_ver[1:]
                    and from_ver[0] < cur_ver[0]):
                need_rev = from_ver[0]
                chain = []
                for rb, ra, ctx4, changes in cache.recent_deltas:
                    if ctx4 != cur_ver[1:]:
                        continue
                    if rb == need_rev:
                        chain.extend(changes)
                        need_rev = ra
                        if need_rev == cur_ver[0]:
                            # 按 cid 折叠跨版本区间内的中间态，仅保留最终态（避免已转 UNSENT 的历史脏态被下游误解码）
                            if len(chain) > 1:
                                by_cid = {}
                                for item in chain:
                                    by_cid[item[0]] = item
                                chain = list(by_cid.values())
                            return cur_ver, cur_gen, tuple(chain), None, None
            rowid_raw_rows = tuple((cid, entry[0], entry[3]) for cid, entry in cache.rows_by_cid.items())
            return cur_ver, cur_gen, None, rowid_raw_rows, snap

    def exposure_rows(self, decode):
        if fast_exposure_rows_enabled():
            if (method_unhooked(self, 'exposure_rows', _ORIG_STORE_EXPOSURE_ROWS)
                    and method_unhooked(self, '_pages', _ORIG_STORE_PAGES)
                    and method_unhooked(self, 'save_order', _ORIG_STORE_SAVE_ORDER)
                    and method_unhooked(self, 'iter_orders', _ORIG_STORE_ITER_ORDERS)
                    and method_unhooked(self, '_cached_non_excluded_orders_snapshot', _ORIG_STORE_CACHED_NON_EXCLUDED_ORDERS)):
                ver, raw_rows = self.cached_exposure_raw_rows()
                if ver is not None and raw_rows is not None:
                    record_fast_path('s3_exposure_rows', 'hit')
                    for _, raw in raw_rows:
                        yield decode(raw)
                    return
                record_fast_path('s3_exposure_rows', 'fallback.cache_unavailable')
            else:
                record_fast_path('s3_exposure_rows', 'fallback.hooked')
        yield from self._pages(
            'orders', "coalesce(json_extract(value,'$.state'),'') NOT IN ('SHADOW','UNSENT')",
            (), 128, decode,
        )

    def _pages(self, table, where, params, page_size, decode=None, *, active_pairs=False):
        if decode is None:
            decode = _safe_json_loads
        if table not in ('orders', 'pairs') or not 1 <= page_size <= 512:
            raise ValueError('invalid_journal_page')
        after = 0
        with self.lock:
            self._ensure_not_poisoned()
            ceiling = self.db.execute('SELECT coalesce(max(rowid),0) FROM main.'+table).fetchone()[0]
        source = 'main.' + table + (' INDEXED BY pairs_open' if active_pairs else '')
        while after < ceiling:
            with self.lock:
                self._ensure_not_poisoned()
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

    def _iter_orders_impl(self, *, pair_id=None, states=None, exclude_states=(), sent_since=None,
                          accounting_pending=None, reduce_only=None, page_size=128, use_cache=True):
        self._ensure_not_poisoned()
        if (use_cache
                and pair_id is None and states is None and sent_since is None
                and accounting_pending is None and reduce_only is None
                and isinstance(exclude_states, (tuple, list, set, frozenset))
                and frozenset(exclude_states) == _NON_EXCLUDED_ORDERS_EXCLUDED
                and 1 <= page_size <= 512
                and method_unhooked(self, 'iter_orders', _ORIG_STORE_ITER_ORDERS)
                and method_unhooked(self, '_iter_orders_impl', _ORIG_STORE_ITER_ORDERS_IMPL)
                and method_unhooked(self, '_cached_non_excluded_orders_snapshot', _ORIG_STORE_CACHED_NON_EXCLUDED_ORDERS)
                and method_unhooked(self, '_pages', _ORIG_STORE_PAGES)
                and method_unhooked(self, 'save_order', _ORIG_STORE_SAVE_ORDER)):
            snapshot = self._cached_non_excluded_orders_snapshot()
            if snapshot is not None:
                for item in snapshot:
                    yield _clone_json_tree(item)
                return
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
                            exists = self.db.execute('SELECT 1 FROM main.orders WHERE ' + where + ' LIMIT 1',
                                                     params).fetchone() is not None
                            cached = self._ro_cache[cache_key] = (version, exists)
                        if not cached[1]:
                            return
        yield from self._pages('orders', where, params, page_size)

    def iter_orders(self, *, pair_id=None, states=None, exclude_states=(), sent_since=None,
                    accounting_pending=None, reduce_only=None, page_size=128):
        yield from self._iter_orders_impl(
            pair_id=pair_id, states=states, exclude_states=exclude_states,
            sent_since=sent_since, accounting_pending=accounting_pending,
            reduce_only=reduce_only, page_size=page_size, use_cache=True,
        )

    def iter_orders_readonly(self, *, exclude_states=('SHADOW', 'UNSENT')):
        """零拷贝返回非排除订单的不可变 FrozenDict 元组；不满足快速路径条件时安全退回 iter_orders。"""
        self._ensure_not_poisoned()
        if (stage1_perf_fast_path_enabled()
                and isinstance(exclude_states, (tuple, list, set, frozenset))
                and frozenset(exclude_states) == _NON_EXCLUDED_ORDERS_EXCLUDED
                and method_unhooked(self, 'iter_orders', _ORIG_STORE_ITER_ORDERS)
                and method_unhooked(self, '_iter_orders_impl', _ORIG_STORE_ITER_ORDERS_IMPL)
                and method_unhooked(self, '_cached_non_excluded_orders_snapshot', _ORIG_STORE_CACHED_NON_EXCLUDED_ORDERS)
                and method_unhooked(self, '_pages', _ORIG_STORE_PAGES)
                and method_unhooked(self, 'save_order', _ORIG_STORE_SAVE_ORDER)):
            snapshot = self._cached_non_excluded_orders_snapshot()
            if snapshot is not None:
                return snapshot
        return self.iter_orders(exclude_states=exclude_states)

    def recent_rejections(self, since, ignore_cids):
        sql = f"SELECT count(*), count({_REJECTION}) FROM main.orders WHERE {_SEND_ACTIVITY}>=? AND {_COUNTABLE_ORDER}"
        args = [since]
        if ignore_cids:
            sql += ' AND cid NOT IN (' + ','.join('?' for _ in ignore_cids) + ')'
            args.extend(ignore_cids)
        with self.lock:
            self._ensure_not_poisoned()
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
        if method_unhooked(self, 'iter_orders', _ORIG_STORE_ITER_ORDERS):
            return list(self._iter_orders_impl(**filters, use_cache=False))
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
            with self._trusted_write_locked():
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
                with self._trusted_write_locked():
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
                    with self._trusted_write_locked():
                        removed = self.db.execute(
                            f'DELETE FROM baseline_samples WHERE rowid IN ({placeholders})',
                            target_rowids,
                        ).rowcount
                else:
                    with self._trusted_write_locked():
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
                    rb = getattr(self, '_safe_rollback_or_poison_locked', None)
                    if rb is not None:
                        rb()
                    else:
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
                rb = getattr(self, '_safe_rollback_or_poison_locked', None)
                if rb is not None:
                    rb()
                else:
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
            if fast_clean_txn_probes_enabled() and method_unhooked(self, 'get_pair', _ORIG_STORE_GET_PAIR):
                fkey = self._frozen_probe_key_locked()
                if fkey is not None:
                    bucket = self._frozen_probe_memo.get(fkey)
                    if bucket is not None and 'header' in bucket:
                        pm = bucket.get('pairs')
                        if pm is not None and pair_id in pm:
                            raw = pm[pair_id]
                            return _safe_json_loads(raw) if raw is not None else None
                        row = self.db.execute('SELECT value FROM pairs WHERE id=?', (pair_id,)).fetchone()
                        raw = row[0] if row else None
                        if pm is None:
                            pm = {}
                            bucket['pairs'] = pm
                        if len(pm) < 16:
                            pm[pair_id] = raw
                        return _safe_json_loads(raw) if raw is not None else None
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

    def _active_pairs_cached_locked(self):
        """阶段 3C WP-8C 轻量 active_pairs 缓存（单次 PRAGMA main.data_version + total_changes + _local_write_seq 校验）。"""
        if self.closed:
            return None
        in_ro_snap = self._in_clean_read_snapshot()
        in_clean_prewrite = self._in_clean_prewrite_txn()
        if self.db.in_transaction and not in_ro_snap and not in_clean_prewrite:
            return None
        review_valid = self._review_cache_valid_locked()
        if review_valid:
            epoch = self._review_cache_epoch
            ver_key = (epoch[0], epoch[1], epoch[2])
        elif fast_clean_txn_probes_enabled() and self._frozen_probe_key_locked() is not None:
            hdr_ap = self._ensure_frozen_header_locked(in_ro_snap=in_ro_snap)
            if hdr_ap is None:
                return None
            dv = hdr_ap[3]
            self._observe_hint_data_version_locked(dv)
            if in_ro_snap and dv != self._last_data_version:
                return None
            ver_key = (dv, self.db.total_changes, self._local_write_seq)
        else:
            try:
                dv_row = self.db.execute('PRAGMA data_version').fetchone()
            except sqlite3.DatabaseError as err:
                if self._is_auth_denied_error(err):
                    return None
                raise
            if not dv_row or type(dv_row[0]) is not int:
                return None
            dv = dv_row[0]
            self._observe_hint_data_version_locked(dv)
            if in_ro_snap and dv != self._last_data_version:
                return None
            ver_key = (dv, self.db.total_changes, self._local_write_seq)
        cached = self._active_pairs_cache
        if cached is not None and cached[0] == ver_key:
            return cached[1]
        rows = self.db.execute(
            "SELECT value FROM main.pairs INDEXED BY pairs_open WHERE "
            "coalesce(json_extract(value,'$.state'),'') NOT IN ('CLOSED','SHADOW','SKIPPED') "
            "ORDER BY rowid")
        items = tuple(_safe_json_loads(r[0]) for r in rows)
        if not in_ro_snap:
            frozen_items = tuple(MappingProxyType(item) if isinstance(item, dict) else item for item in items)
            self._active_pairs_cache = (ver_key, (items, frozen_items))
            return items, frozen_items
        frozen_items = tuple(MappingProxyType(item) if isinstance(item, dict) else item for item in items)
        return items, frozen_items

    def active_pairs_ro(self):
        """阶段 3C WP-8C 只读零拷贝 active_pairs 视图（返回只读 MappingProxyType 元组；事务写/回滚/外连更新/hook 自动安全退化）。"""
        self._ensure_not_poisoned()
        if (stage3c_perf_fast_path_enabled()
                and method_unhooked(self, 'pairs', _ORIG_STORE_PAIRS)
                and method_unhooked(self, 'iter_pairs', _ORIG_STORE_ITER_PAIRS)
                and method_unhooked(self, '_pages', _ORIG_STORE_PAGES)):
            with self.lock:
                res = self._active_pairs_cached_locked()
                if res is not None:
                    return res[1]
        return tuple(self.pairs(active=True))

    def pairs(self, active=False):
        self._ensure_not_poisoned()
        if (active
                and method_unhooked(self, 'pairs', _ORIG_STORE_PAIRS)
                and method_unhooked(self, 'iter_pairs', _ORIG_STORE_ITER_PAIRS)
                and method_unhooked(self, '_pages', _ORIG_STORE_PAGES)):
            if stage3c_perf_fast_path_enabled():
                with self.lock:
                    res = self._active_pairs_cached_locked()
                    if res is not None:
                        items = res[0]
                        return deepcopy(list(items)) if items else []
            s15_fast = stage15_perf_fast_path_enabled()
            with self.lock:
                in_ro_snap = s15_fast and self._in_clean_read_snapshot()
                if not self.db.in_transaction or self._in_clean_prewrite_txn() or in_ro_snap:
                    if s15_fast:
                        if self._review_cache_valid_locked():
                            schema_key = self._meta_cache_schema_locked()
                            if schema_key is not None:
                                version = self._table_version_locked('pairs')
                                unaccounted = self.db.total_changes - self._accounted_total_changes
                                version_key = (version, self._last_data_version, schema_key[0], schema_key[1], unaccounted)
                            else:
                                version_key = None
                        else:
                            version_key = self._table_cache_version_locked('pairs')
                    else:
                        schema_key = self._meta_cache_schema_locked()
                        if schema_key is not None:
                            version = self._table_version_locked('pairs')
                            version_key = (version, schema_key[0], schema_key[1])
                        else:
                            version_key = None
                    if version_key is not None:
                        key = (_TABLE_CACHE, 'active_pairs')
                        cached = self._ro_cache.get(key)
                        if cached is not None and cached[0] == version_key:
                            return deepcopy(list(cached[1])) if cached[1] else []
                        rows = self.db.execute(
                            "SELECT value FROM main.pairs INDEXED BY pairs_open WHERE "
                            "coalesce(json_extract(value,'$.state'),'') NOT IN ('CLOSED','SHADOW','SKIPPED') "
                            "ORDER BY rowid")
                        items = tuple(_safe_json_loads(r[0]) for r in rows)
                        # 只读快照内绝不反向覆盖全局 _ro_cache，防旧 WAL 视图叠加新 data_version 污染后续读。
                        if not in_ro_snap:
                            self._ro_cache[key] = (version_key, items)
                        return deepcopy(list(items)) if items else []
        return list(self.iter_pairs(active))

    @staticmethod
    def _pair_definitely_closed_zero_remaining(pair):
        """仅当 pair 确凿为 CLOSED 且所有腿 remaining 均为有限 0 时返回 True；任何畸形/异常/重复键覆盖均返回 False 保守保留。"""
        if not isinstance(pair, dict) or pair.get('state') != 'CLOSED':
            return False
        instruments = pair.get('instruments')
        remaining = pair.get('remaining')
        if not isinstance(instruments, (list, tuple)) or not isinstance(remaining, (list, tuple)):
            return False
        if len(remaining) < len(instruments):
            return False
        for idx in range(len(instruments)):
            try:
                q = dec(remaining[idx])
            except Exception:
                return False
            if not q.is_finite() or q != 0:
                return False
        return True

    def closed_nonzero_remaining_pairs(self):
        """返回 state='CLOSED'（按 SQL 提取）中仍可能贡献 local_positions 或触发异常的 pair 副本；正常全平库按 pairs 版本缓存 O(1) 返回 []。"""
        self._ensure_not_poisoned()
        if (not stage15_perf_fast_path_enabled()
                or not method_unhooked(self, 'pairs', _ORIG_STORE_PAIRS)
                or not method_unhooked(self, 'iter_pairs', _ORIG_STORE_ITER_PAIRS)
                or not method_unhooked(self, '_pages', _ORIG_STORE_PAGES)):
            return [p for p in self.iter_pairs(exclude_states=('SHADOW', 'SKIPPED'))
                    if not self._pair_definitely_closed_zero_remaining(p)]
        key = (_TABLE_CACHE, 'closed_nonzero_remaining_pairs')
        with self.lock:
            self._ensure_not_poisoned()
            in_txn = self.db.in_transaction
            version_key = self._table_cache_version_locked('pairs')
            if version_key is not None:
                cached = self._ro_cache.get(key)
                if cached is not None and cached[0] == version_key:
                    return deepcopy(list(cached[1])) if cached[1] else []
            raw_rows = [
                r[0] for r in self.db.execute(
                    "SELECT value FROM main.pairs WHERE json_extract(value,'$.state')='CLOSED' ORDER BY rowid"
                )
            ]
            if in_txn:
                kept = tuple(
                    p for raw in raw_rows
                    for p in (_safe_json_loads(raw),)
                    if not self._pair_definitely_closed_zero_remaining(p)
                )
                # 事务/只读快照内只读命中，绝不反向覆盖全局 _ro_cache。
                return deepcopy(list(kept)) if kept else []
        # 非事务态在 store.lock 外完成 JSON 解码与 remaining 判定，避免首次缓存加载拉高 store_lock.hold_ms。
        kept = tuple(
            p for raw in raw_rows
            for p in (_safe_json_loads(raw),)
            if not self._pair_definitely_closed_zero_remaining(p)
        )
        if version_key is not None:
            with self.lock:
                if not self.closed and self._table_cache_version_locked('pairs') == version_key:
                    self._ro_cache[key] = (version_key, kept)
        return deepcopy(list(kept)) if kept else []

    @staticmethod
    def _compute_latest_fill_observation(rows):
        return max(
            (max(float(o.get('fill_observed_at', 0)),
                 float(o.get('fill_ms') or 0) / 1000,
                 float(o.get('terminal_ms') or 0) / 1000)
             for o in rows if dec(o.get('filled', 0)) > 0),
            default=0,
        )

    def latest_fill_observation(self):
        """返回全表 orders 中最大成交观测时间戳（与 Engine._latest_fill_observation 100% 等价），按 orders_full_version 缓存并在锁外解码。"""
        self._ensure_not_poisoned()
        if (not stage15_perf_fast_path_enabled()
                or not method_unhooked(self, 'iter_orders', _ORIG_STORE_ITER_ORDERS)
                or not method_unhooked(self, '_iter_orders_impl', _ORIG_STORE_ITER_ORDERS_IMPL)
                or not method_unhooked(self, '_pages', _ORIG_STORE_PAGES)
                or not method_unhooked(self, 'save_order', _ORIG_STORE_SAVE_ORDER)):
            return self._compute_latest_fill_observation(self.iter_orders())
        trim = send_latency_trim_enabled() and stage1_perf_fast_path_enabled()
        key = (_TABLE_CACHE, 'latest_fill_observation_fp' if trim else 'latest_fill_observation')
        with self.lock:
            self._ensure_not_poisoned()
            in_txn = self.db.in_transaction
            ver = self._orders_version_tuple_locked(subtract_fp_harmless=trim)
            if ver is not None:
                cached = self._ro_cache.get(key)
                if cached is not None and cached[0] == ver:
                    return cached[1]
            raw_rows = [r[0] for r in self.db.execute('SELECT value FROM main.orders')]
            if in_txn:
                return self._compute_latest_fill_observation(_safe_json_loads(raw) for raw in raw_rows)
        # 非事务态在 store.lock 外解码全部订单，避免未命中时拉高 store_lock.hold_ms；抛错绝不写缓存。
        latest = self._compute_latest_fill_observation(_safe_json_loads(raw) for raw in raw_rows)
        if ver is not None:
            with self.lock:
                if (not self.closed
                        and (send_latency_trim_enabled() and stage1_perf_fast_path_enabled()) == trim
                        and self._orders_version_tuple_locked(subtract_fp_harmless=trim) == ver):
                    prev = self._ro_cache.get(key)
                    if prev is None or prev[0][1:] != ver[1:] or ver[0] >= prev[0][0]:
                        self._ro_cache[key] = (ver, latest)
        return latest

    def claim(self, identity, value):
        with self.lock:
            self._ensure_not_poisoned()
            if self._read_snapshot_depth > 0:
                raise RuntimeError('write_inside_read_snapshot')
            self._invalidate_review_on_write_locked()
            with self._trusted_write_locked():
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
                with self._trusted_write_locked():
                    self.db.execute("""UPDATE pairs SET value=json_set(value,'$.state','SKIPPED')
                                       WHERE id=? AND json_extract(value,'$.state')='OPENING'""", (pair_id,))
                self._ro_cache.pop((_TABLE_CACHE, 'active_pairs'), None)
                trigger['abandoned_pair_id'] = trigger.pop('pair_id')
            if trigger.get('watching'):
                trigger['watching'] = False
            trigger['skip_reason'] = reason
            self._trusted_exec_exact_locked(
                'INSERT INTO triggers VALUES (?,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value',
                (identity, encode(trigger)),
            )
            if reason in SKIP_REASONS:
                counts = self.meta('opening_skip_counts', {})
                counts[reason] = counts.get(reason, 0)+1
                self.set_meta('opening_skip_counts', counts)
            self.event('SKIP', dict(id=identity, reason=reason, **details))

    def mark_watching(self, identity):
        with self.transaction():
            updated = self._trusted_exec_exact_locked("""UPDATE triggers SET value=json_set(value,'$.watching',json('true'))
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
            updated = self._trusted_exec_exact_locked("""UPDATE triggers SET value=json_set(value,'$.watching',json('false'),'$.pair_id',?)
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
                        deleted += self._trusted_exec_exact_locked(
                            event_delete_sql, (eid, cutoff, cur_latest_rec)
                        ).rowcount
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
                with self._trusted_write_locked():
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
                    with self._trusted_write_locked():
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
                            deleted += self._trusted_exec_exact_locked(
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
_ORIG_STORE_SET_META = Store.set_meta
_ORIG_STORE_MUTATION_TOKEN = Store.mutation_token
_ORIG_STORE_META_IF_CHANGED = Store.meta_if_changed
_ORIG_STORE_META_READONLY = Store.meta_readonly
_ORIG_STORE_SAVE_BASELINE_STATES = Store.save_baseline_states
_ORIG_STORE_META_WITH_REVISION = Store.meta_with_revision
_ORIG_STORE_META_REVISION_ONLY = Store.meta_revision_only
_ORIG_STORE_CACHED_META = Store.cached_meta
_ORIG_STORE_ITER_ORDERS = Store.iter_orders
_ORIG_STORE_ITER_ORDERS_IMPL = Store._iter_orders_impl
_ORIG_STORE_ITER_ORDERS_READONLY = Store.iter_orders_readonly
_ORIG_STORE_CACHED_NON_EXCLUDED_ORDERS = Store._cached_non_excluded_orders_snapshot
_ORIG_STORE_ITER_PAIRS = Store.iter_pairs
_ORIG_STORE_PAIR = Store.pair
_ORIG_STORE_GET_PAIR = Store.get_pair
_ORIG_STORE_PAIRS = Store.pairs
_ORIG_STORE_ACTIVE_PAIRS_RO = Store.active_pairs_ro
_ORIG_STORE_PAGES = Store._pages
_ORIG_STORE_RECENT_REJECTIONS = Store.recent_rejections
_ORIG_STORE_EXPOSURE_ROWS = Store.exposure_rows
_ORIG_STORE_BASELINE_SAMPLES = Store.baseline_samples
_ORIG_STORE_ORDER = Store.order
_ORIG_STORE_ORDERS_VERSION = Store.orders_version
_ORIG_STORE_ORDERS_FULL_VERSION = Store.orders_full_version
_ORIG_STORE_TABLE_CACHE_VERSION_LOCKED = Store._table_cache_version_locked
_ORIG_STORE_REPLACE_PUBLIC_ROWS = Store.replace_public_rows
_ORIG_STORE_MARKET_TICKERS = Store.market_tickers
_ORIG_STORE_SAVE_ORDER = Store.save_order
_ORIG_STORE_EVENT = Store.event
_ORIG_STORE_JOURNAL_FP_VERSION = Store.journal_fp_version
_ORIG_STORE_INST_COOLDOWNS = Store.instrument_cooldowns
_ORIG_STORE_READ_SNAPSHOT = Store.read_snapshot
_ORIG_STORE_READ_META_REVISION = getattr(Store, '_read_meta_revision', None)
_ORIG_STORE_BASELINE_REVISION = Store.baseline_revision


def can_commit_orders_delta(store, cur_ver, prev_ver=None, *, allow_clean_prewrite=True):
    """统一校验 orders 增量索引是否允许写回缓存：非写事务/洁净只读快照/（可选）洁净写前事务，且 (data_ver, rev_epoch, orders_rev) 单调不倒退。"""
    db = getattr(store, 'db', None)
    if db is None or cur_ver is None or len(cur_ver) != 5:
        return False
    clean_ctx = (
        (not db.in_transaction)
        or (hasattr(store, '_in_clean_read_snapshot') and store._in_clean_read_snapshot())
        or (allow_clean_prewrite
            and hasattr(store, '_in_clean_prewrite_txn')
            and store._in_clean_prewrite_txn())
    )
    if not clean_ctx:
        return False
    if prev_ver is not None:
        # cur_ver = (orders_rev, data_ver, schema_ver, temp_schema_ver, rev_epoch)
        if cur_ver[1] < prev_ver[1]:
            return False
        if cur_ver[4] < prev_ver[4]:
            return False
        if prev_ver[1:] == cur_ver[1:] and cur_ver[0] < prev_ver[0]:
            return False
    return True


def orders_fast_guard_ok(store):
    """集中式 G-ORD 全量守卫：确认 store 为原生 Store 且全部 orders 读/写/版本方法均未被 hook。"""
    return (
        isinstance(store, Store)
        and method_unhooked(store, 'iter_orders', _ORIG_STORE_ITER_ORDERS)
        and method_unhooked(store, '_iter_orders_impl', _ORIG_STORE_ITER_ORDERS_IMPL)
        and method_unhooked(store, 'iter_orders_readonly', _ORIG_STORE_ITER_ORDERS_READONLY)
        and method_unhooked(store, '_cached_non_excluded_orders_snapshot', _ORIG_STORE_CACHED_NON_EXCLUDED_ORDERS)
        and method_unhooked(store, '_pages', _ORIG_STORE_PAGES)
        and method_unhooked(store, 'save_order', _ORIG_STORE_SAVE_ORDER)
        and method_unhooked(store, 'orders_version', _ORIG_STORE_ORDERS_VERSION)
        and method_unhooked(store, 'orders_full_version', _ORIG_STORE_ORDERS_FULL_VERSION)
    )


def readonly_non_excluded_orders(store):
    """集中式非排除订单只读零拷贝入口；支持原生 Store 与受控代理，其余一律退回 iter_orders。"""
    if stage1_perf_fast_path_enabled():
        if (isinstance(store, Store)
                and method_unhooked(store, 'iter_orders', _ORIG_STORE_ITER_ORDERS)):
            return store.iter_orders_readonly(exclude_states=('SHADOW', 'UNSENT'))
        delegate_cls = getattr(type(store), '_readonly_orders_delegate_cls', None)
        if (delegate_cls is type(store)
                and getattr(type(store), 'iter_orders', None) is getattr(delegate_cls, '_orig_iter_orders', None)
                and 'iter_orders' not in vars(store)):
            inner = getattr(store, 'store', None)
            if inner is not None and inner is not store:
                return readonly_non_excluded_orders(inner)
    return store.iter_orders(exclude_states=('SHADOW', 'UNSENT'))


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
                proof_cap = _effective_window_proof_limit() - 2048
                s3d_single = stage3d_perf_fast_path_enabled()
                for key in zero_empty:
                    _remember_window_proof(self._no_future_after, key, revisions[key], since, until,
                                           max_keys_for_insert=proof_cap, single_slot=s3d_single)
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
_ORIG_STORE_MAPPING_SNAPSHOT = Store.mapping_snapshot
_ORIG_STORE_UNIVERSE_DECISIONS_SNAPSHOT = Store.universe_decisions_snapshot
_ORIG_STORE_SYMBOL_MAPPINGS_SNAPSHOT = Store.symbol_mappings_snapshot
_ORIG_STORE_GET_OPEN_SLOT = Store.get_open_slot
_ORIG_STORE_CACHED_EXPOSURE_RAW_ROWS = Store.cached_exposure_raw_rows
_ORIG_STORE_CACHED_RAW_ORDERS_BY_CIDS = Store.cached_raw_orders_by_cids
_ORIG_STORE_ORDERS_DELTA_SINCE = Store.orders_delta_since
_ORIG_STORE_JOURNAL_FILL_FP = Store.journal_fill_fp
_ORIG_STORE_META_REVISIONS_PROBE = Store.meta_revisions_probe
_ORIG_STORE_PAIRS_VERSION_FAST = Store.pairs_version_fast
