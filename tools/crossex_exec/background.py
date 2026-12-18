"""Bounded daemon refreshers; opening workers only consume an immutable cache."""
import copy
from decimal import Decimal
import logging
import os
import re
import threading
import time
import weakref

from ._parse import FrozenDict, FrozenList, freeze_json_strict, send_latency_trim_enabled


_LATEST_PUBLISHED = weakref.WeakKeyDictionary()
_THAW_SCALARS = (type(None), bool, int, float, str, bytes, Decimal)


def latest_published(store):
    """返回指定 Store 最近一次成功冻结发布的账户快照对象（无或 store.db 已变更时返回 None）。"""
    if store is None:
        return None
    try:
        entry = _LATEST_PUBLISHED.get(store)
    except TypeError:
        return None
    if entry is None or entry[0] is not getattr(store, 'db', None):
        return None
    return entry[1]


def _thaw(value):
    """将已冻结 JSON 树等价还原为独立可变容器（与 FrozenDict.__deepcopy__ 逐节点类型一致）。"""
    kind = type(value)
    if kind in _THAW_SCALARS:
        return value
    if kind is FrozenDict:
        return {k: _thaw(v) for k, v in value.items()}
    if kind is FrozenList:
        return [_thaw(v) for v in value]
    if kind is tuple:
        return tuple(_thaw(v) for v in value)
    if kind is frozenset:
        return frozenset(_thaw(v) for v in value)
    return copy.deepcopy(value)


def exception_location(error):
    """Innermost module/line only: no source, paths, locals or exception text."""
    trace = error.__traceback__
    if trace is None:
        return 'unknown:0'
    while trace.tb_next is not None:
        trace = trace.tb_next
    module = trace.tb_frame.f_globals.get('__name__', 'unknown')
    if not isinstance(module, str) or not re.fullmatch(r'[A-Za-z0-9_.]{1,200}', module):
        module = 'unknown'
    return module+':'+str(trace.tb_lineno)


def exception_details(error):
    """Allowlisted metadata only; never stringify an exception or its chain."""
    kind = type(error).__name__
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,199}', kind):
        kind = 'unknown'
    return dict(error_type=kind, location=exception_location(error))


ACCOUNT_FAILURE_REASONS = frozenset(('crossex_account_mode_mismatch','crossex_equity_invalid',
    'crossex_margin_unit_mismatch','bitget_margin_invalid','bitget_account_mode_mismatch',
    'account_liability_unknown','positions_unknown','position_direction_unknown',
    'position_margin_mode_unknown','duplicate_remote_position','position_mark_missing',
    'account_snapshot_stale','external_catalog_unavailable','external_identity_unverifiable'))


def account_failure_details(error):
    # Equality against local literals only. Never call str/repr, inspect the
    # response, or walk the exception chain, even for an unexpected exception.
    from .transport import APIError
    reason='account_refresh_unavailable'
    if isinstance(error,APIError):
        reason='account_request_failed'
    elif type(error) is ValueError and len(error.args)==1 and type(error.args[0]) is str:
        if error.args[0] in ACCOUNT_FAILURE_REASONS:
            reason=error.args[0]
    return dict(exception_details(error),reason=reason)


class _PublishedSnapshotProof:
    __slots__ = ('_cache', '_snapshot', '_token', '_has_store', '_store')

    def __init__(self, cache, snapshot):
        self._cache = weakref.ref(cache)
        self._snapshot = snapshot
        self._token = cache._publish_token
        owner = cache._published_owner[0]
        self._has_store = owner is not None
        self._store = weakref.ref(owner) if self._has_store else None

    def valid(self, snapshot, *, store=None):
        if (self._token is None or self._snapshot is not snapshot
                or (store is not None and (not self._has_store or self._store() is not store))):
            return False
        cache = self._cache()
        return (isinstance(cache, SnapshotCache)
                and cache._publish_token is self._token
                and SnapshotCache.is_published(cache, snapshot)
                and (store is None or (cache.store is store
                                       and cache._published_owner == (store, getattr(store, 'db', None)))))


class SnapshotCache:
    def __init__(self, clock=time.time, store=None):
        self.clock=clock
        self.store=store
        self.lock=store.lock if store else threading.RLock()
        self.value=None
        self._published_value=None
        self._published_owner = None
        self._publish_token = None
        self.at=None
        self.version=0

    def publish(self, value, at=None, *, on_publish=None):
        with self.lock:
            candidate=copy.deepcopy(value)
            at=self.clock() if at is None else at
            nested_tx = bool(self.store and getattr(getattr(self.store, 'db', None), 'in_transaction', False))
            if self.store:
                from .external import plain
                # Publication, version allocation and revocation share the same
                # Store lock/SQLite transaction as income certificate CAS.
                with self.store.transaction():
                    if on_publish is not None:
                        on_publish()
                    version=self.store.meta('account_snapshot_version',0)+1
                    candidate.update(captured_at=at,snapshot_version=version)
                    self.store.set_meta('account_snapshot_version',version)
                    self.store.set_meta('account_snapshot',plain(candidate))
                    self.store.set_meta('account_snapshot_error',None)
                    self.store.set_meta('external_income',dict(verified=False,
                        reason='external_refresh_pending',snapshot_version=version,at=at))
            else:
                if on_publish is not None:
                    on_publish()
                version=self.version+1
                candidate.update(captured_at=at,snapshot_version=version)
            # Never make a failed durable publication visible to senders.
            fast = os.environ.get('CROSSEX_OPTW_P2_FAST_REVIEW', '1') != '0'
            frozen = freeze_json_strict(candidate) if fast and not nested_tx else None
            self.value = candidate if frozen is None else frozen
            self._published_value = frozen
            self._published_owner = (self.store, getattr(self.store, 'db', None)) if frozen is not None else None
            self._publish_token = object() if frozen is not None else None
            if self.store is not None:
                try:
                    if frozen is not None:
                        _LATEST_PUBLISHED[self.store] = (getattr(self.store, 'db', None), frozen)
                    else:
                        _LATEST_PUBLISHED.pop(self.store, None)
                except TypeError:
                    pass
            self.at, self.version = at, version

    def invalidate(self):
        with self.lock:
            self.value=None
            self._published_value=None
            self._published_owner = None
            self._publish_token = None
            if self.store is not None:
                try:
                    _LATEST_PUBLISHED.pop(self.store, None)
                except TypeError:
                    pass
            if self.store:
                with self.store.transaction():
                    self.store.set_meta('account_snapshot_error',dict(at=self.clock(),reason='account_snapshot_unavailable'))
                    self.store.set_meta('external_income',dict(verified=False,reason='account_snapshot_unavailable',at=self.clock()))

    def _validate_locked(self, *, readonly=False):
        if self.value is None or not 0 <= self.clock() - self.at <= 10:
            raise ValueError('account_snapshot_stale')
        if self.store:
            meta = getattr(self.store, 'cached_meta', self.store.meta)
            if readonly:
                meta = getattr(self.store, 'meta_readonly', meta)
            if self.version != meta('account_snapshot_version'):
                raise ValueError('account_snapshot_superseded')

    def read(self):
        with self.lock:
            self._validate_locked()
            if (send_latency_trim_enabled()
                    and self.value is self._published_value
                    and type(self.value) is FrozenDict):
                res = _thaw(self.value)
                res['captured_at'] = self.at
                return res
            return dict(copy.deepcopy(self.value),captured_at=self.at)

    def read_readonly(self):
        """Borrow the published snapshot for internal read-only use."""
        if os.environ.get('CROSSEX_OPTW_P2_FAST_REVIEW', '1') == '0':
            return self.read()
        with self.lock:
            self._validate_locked(readonly=True)
            if self.is_published(self.value):
                return self.value
            return dict(copy.deepcopy(self.value), captured_at=self.at)

    def read_readonly_proof(self):
        with self.lock:
            snap = self.read_readonly()
            return snap, _PublishedSnapshotProof(self, snap) if self.is_published(snap) else None

    def is_published(self, snapshot):
        with self.lock:
            return (isinstance(snapshot, FrozenDict) and snapshot is self.value is self._published_value
                    and snapshot.get('captured_at') == self.at and self._publish_token is not None
                    and self._published_owner == (self.store, getattr(self.store, 'db', None)))


_ORIG_SNAPSHOT_CACHE_READ = SnapshotCache.read
_ORIG_SNAPSHOT_CACHE_READ_READONLY = SnapshotCache.read_readonly
_ORIG_SNAPSHOT_CACHE_READ_READONLY_PROOF = SnapshotCache.read_readonly_proof


class PeriodicWorker:
    def __init__(self, callback, interval, name, on_error=None):
        self.callback,self.interval=callback,interval
        self.name,self.on_error=name,on_error
        self.last_errors={}
        self.stopped=threading.Event()
        self.thread=threading.Thread(target=self.run,name=name,daemon=True)
        self.thread.start()

    def run(self):
        while not self.stopped.is_set():
            started=time.monotonic()
            try:
                self.callback()
            except Exception as error:
                kind=type(error).__name__
                location=exception_location(error)
                identity=(kind,location)
                now=time.monotonic()
                if now-self.last_errors.get(identity,float('-inf'))>=60:
                    self.last_errors[identity]=now
                    logging.getLogger(__name__).error('background_callback_failed worker=%s type=%s location=%s',self.name,kind,location)
                    if self.on_error:
                        try:
                            self.on_error(self.name,kind,location)
                        except Exception:
                            logging.getLogger(__name__).error('background_failure_journal_unavailable worker=%s',self.name)
            self.stopped.wait(max(.2,self.interval-(time.monotonic()-started)))

    def close(self, timeout=10.0):
        self.stopped.set()
        if self.thread.is_alive() and threading.current_thread() is not self.thread:
            self.thread.join(timeout)
        return not self.thread.is_alive()
