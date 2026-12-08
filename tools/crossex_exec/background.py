"""Bounded daemon refreshers; opening workers only consume an immutable cache."""
import copy
import logging
import re
import threading
import time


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


class SnapshotCache:
    def __init__(self, clock=time.time, store=None):
        self.clock=clock
        self.store=store
        self.lock=store.lock if store else threading.RLock()
        self.value=None
        self.at=None
        self.version=0

    def publish(self, value, at=None, *, on_publish=None):
        with self.lock:
            candidate=copy.deepcopy(value)
            at=self.clock() if at is None else at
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
            self.value,self.at,self.version=candidate,at,version

    def invalidate(self):
        with self.lock:
            self.value=None
            if self.store:
                with self.store.transaction():
                    self.store.set_meta('account_snapshot_error',dict(at=self.clock(),reason='account_snapshot_unavailable'))
                    self.store.set_meta('external_income',dict(verified=False,reason='account_snapshot_unavailable',at=self.clock()))

    def read(self):
        with self.lock:
            if self.value is None or not 0<=self.clock()-self.at<=10:
                raise ValueError('account_snapshot_stale')
            if self.store:
                meta = getattr(self.store, 'cached_meta', self.store.meta)
                if self.version != meta('account_snapshot_version'):
                    raise ValueError('account_snapshot_superseded')
            return dict(copy.deepcopy(self.value),captured_at=self.at)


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
