"""Single-writer, spawn-only proxy for public baseline samples."""
from collections import deque
from contextlib import nullcontext
from decimal import getcontext, localcontext
import logging
import math
import multiprocessing
import os
import sqlite3
import time
import uuid


def budgeted_baseline(store, clock, cache_budget):
    from .baseline import Baseline

    try:
        return Baseline(store, clock, cache_budget=cache_budget)
    except TypeError as error:
        if "unexpected keyword argument 'cache_budget'" not in str(error):
            raise
        baseline = Baseline(store, clock)
        baseline._cache.budget = cache_budget
        return baseline


# One acknowledged frame always fits in an empty multiprocessing pipe, even
# when the reader is suspended. A large blocking send would defeat cancellation.
_FRAME = 4096


def _shared_connection(info):
    from multiprocessing.connection import Connection
    from socket import fromshare
    return Connection(fromshare(info).detach())


class _SpawnSocket:
    """Duplicate a connected Windows socket directly into the spawned PID."""
    def __init__(self, sock):
        self.sock = sock

    def __reduce__(self):
        from multiprocessing.context import get_spawning_popen
        return _shared_connection, (self.sock.share(get_spawning_popen().pid),)

    def close(self):
        self.sock.close()


def _pipe(ctx):
    if os.name != 'nt':
        return ctx.Pipe()
    # A restricted Windows service token may not reopen a named pipe created
    # with its default DACL. Use a connected pair without a named-pipe listener.
    from multiprocessing.connection import Connection
    from socket import socketpair
    parent, child = socketpair()
    return Connection(parent.detach()), _SpawnSocket(child)


def _error_reply(error):
    # Unexpected exception messages may include data or a filesystem path.
    message = str(error)[:200]
    public = ('baseline_identity_invalid', 'unknown_baseline_operation',
              'invalid_synchronous_mode', 'database is locked')
    return {'ok': False, 'error_type': type(error).__name__,
            'error': message if message in public else 'baseline_write_failed'}


def _parent_alive(parent_pid):
    if os.name != 'nt':
        return os.getppid() == parent_pid
    parent = multiprocessing.parent_process()
    if parent is not None:
        # The spawn sentinel references this exact process, even after PID reuse.
        return parent.pid == parent_pid and parent.is_alive()
    import _winapi
    try:
        handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, parent_pid)
    except OSError:
        return False
    try:
        return _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT
    finally:
        _winapi.CloseHandle(handle)


def _worker_main(conn, db_path, cache_budget, synchronous_mode, parent_pid):
    from pathlib import Path

    store = None
    shutdown = False
    def active():
        return not shutdown and _parent_alive(parent_pid)

    try:
        if os.name == 'posix':
            try:
                os.nice(10)
            except OSError as error:
                conn.send({'ok': False, 'error_type': 'NiceError', 'error': str(error)[:120]})
                return
        from .storage import Store
        store = Store(Path(db_path))
        if synchronous_mode:
            mode = synchronous_mode.upper()
            if mode not in ('OFF', 'NORMAL', 'FULL', 'EXTRA'):
                raise ValueError('invalid_synchronous_mode')
            store.db.execute('PRAGMA synchronous=' + mode)
        baseline = budgeted_baseline(store, time.time, cache_budget)
        while active():
            if not conn.poll(.25):
                continue
            msg = conn.recv()
            if msg['op'] == 'frames':
                import pickle
                data = bytearray()
                while len(data) < msg['size']:
                    conn.send_bytes(b'')
                    while not conn.poll(.25):
                        if not _parent_alive(parent_pid):
                            return
                    data.extend(conn.recv_bytes(_FRAME))
                msg = pickle.loads(data)
                del data
            op = msg['op']
            if op == 'shutdown':
                shutdown = True
                store.close()
                store = None
                conn.send({'ok': True})
                return
            if op == 'ping':
                conn.send({'ok': True, 'pid': os.getpid(), 'cpu_seconds': time.process_time()})
                continue
            try:
                start = time.monotonic()
                with localcontext(msg.get('context')):
                    if op == 'record':
                        deadline = msg['quotes_deadline']
                        baseline.record(msg['mids'], msg['bases'], at=msg['started'], active=active,
                                        quotes_valid=lambda: deadline is not None and
                                        msg['started'] <= time.time() <= deadline and active())
                    elif op == 'record_v2':
                        baseline.record_v2(msg['observations'], now=msg['sample_now'], active=active)
                    else:
                        raise ValueError('unknown_baseline_operation')
                reply = {'ok': True, 'duration_ms': (time.monotonic() - start) * 1000}
            except Exception as error:
                reply = _error_reply(error)
            reply['cpu_seconds'] = time.process_time()
            conn.send(reply)
            del msg
    except (EOFError, BrokenPipeError, OSError):
        pass
    except Exception as error:
        try:
            conn.send(_error_reply(error))
        except (EOFError, OSError):
            pass
    finally:
        try:
            if store is not None:
                store.close()
        finally:
            conn.close()


def _fallback_store(fallback):
    from .baseline import Baseline
    from .storage import Store

    owner = getattr(fallback, '__self__', None)
    candidates = [owner]
    closure = getattr(fallback, '__closure__', None)
    if isinstance(closure, tuple):
        for cell in closure:
            try:
                candidates.append(cell.cell_contents)
            except ValueError:  # Empty closure cell.
                continue
    for obj in candidates:
        if isinstance(obj, Baseline):
            return obj.store
    return next((obj for obj in candidates if isinstance(obj, Store)), None)


class BaselineWorkerClient:
    def __init__(self, db_path, synchronous_mode=None, child_cache_budget=72 * 1024 * 1024,
                 round_timeout=25.0, max_consecutive_failures=3, on_fallback=None, on_fallback_event=None,
                 store=None):
        import threading

        self.db_path = db_path
        self.store = store
        self.synchronous_mode = synchronous_mode
        self.child_cache_budget = child_cache_budget
        self.round_timeout = round_timeout
        self.max_consecutive_failures = max_consecutive_failures
        self.on_fallback = on_fallback
        self.on_fallback_event = on_fallback_event
        self._lock = threading.Lock()
        self._lifecycle = threading.Lock()
        self._child = None
        self._shutdown_sent = False
        self._unreaped = False
        self._pending_replays = deque()
        self._closed = False
        self.degraded = False
        self._consecutive_failures = {'record': 0, 'record_v2': 0}
        self._starts = 0
        self._pending_fallback_event = None
        self._child_cpu_seconds = 0.
        self._previous_cpu_seconds = 0.
        self.rounds_ok = self.rounds_fallback = 0
        self.last_duration_ms = None

    def _start(self):
        import multiprocessing

        with self._lifecycle:
            if self._closed:
                raise InterruptedError()
            if self._child is None:
                ctx = multiprocessing.get_context('spawn')
                conn, peer = _pipe(ctx)
                proc = ctx.Process(target=_worker_main, name='baseline-worker', daemon=True,
                                   args=(peer, self.db_path, self.child_cache_budget,
                                         self.synchronous_mode, os.getpid()))
                try:
                    proc.start()
                except BaseException:
                    conn.close()
                    raise
                finally:
                    peer.close()
                self._child = proc, conn
                self._shutdown_sent = False
                self._previous_cpu_seconds = self._child_cpu_seconds
                self._starts += 1
            return self._child

    def _stop(self, deadline, graceful=False):
        remaining = lambda: max(0., deadline - time.monotonic())
        if not self._lifecycle.acquire(timeout=remaining()):
            return False
        try:
            if self._child is None:
                return True
            proc, conn = self._child
            if graceful and proc.is_alive() and remaining() > .05:
                try:
                    if not self._shutdown_sent:
                        conn.send({'op': 'shutdown'})
                    proc.join(max(0., remaining() - min(.2, remaining() / 2)))
                except (EOFError, OSError):
                    pass
            if proc.is_alive():
                try:
                    proc.terminate()
                    proc.join(min(.1, remaining() / 2))
                except OSError:
                    logging.getLogger(__name__).warning('baseline_worker_terminate_failed')
            if proc.is_alive():
                try:
                    proc.kill()
                except OSError:
                    logging.getLogger(__name__).warning('baseline_worker_kill_failed')
                proc.join(remaining())
            conn.close()
            if proc.is_alive():
                return False
            self._child = None
            return True
        finally:
            self._lifecycle.release()

    def _exchange(self, msg, active):
        import pickle

        deadline = time.monotonic() + self.round_timeout
        proc, conn = self._start()
        def wait_readable():
            while active() and not self._closed:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError()
                if conn.poll(min(.1, left)):
                    if active() and not self._closed:
                        return
                    raise InterruptedError()
                if not proc.is_alive():
                    raise ChildProcessError()
            raise InterruptedError()

        msg['context'] = getcontext().copy()
        data = pickle.dumps(msg)
        if len(data) <= _FRAME:
            conn.send_bytes(data)
        else:
            conn.send({'op': 'frames', 'size': len(data)})
            for offset in range(0, len(data), _FRAME):
                wait_readable()
                ack = conn.recv_bytes()
                if ack:  # Startup failure before the first empty frame acknowledgement.
                    return pickle.loads(ack)
                conn.send_bytes(data[offset:offset + _FRAME])
        del data
        wait_readable()
        return conn.recv()

    @property
    def consecutive_failures(self):
        return max(self._consecutive_failures.values())

    def _flush_fallback_event(self, deadline=None):
        if self._pending_fallback_event is None:
            return
        try:
            event_id, reason = self._pending_fallback_event
            budget = getattr(self.store, 'bounded_write_budget', None)
            if deadline is None:
                deadline = time.monotonic() + .25
            with budget(deadline) if budget else nullcontext():
                if self.on_fallback_event is None:
                    self.on_fallback(reason)
                else:
                    self.on_fallback_event(event_id, reason)
        except Exception:
            logging.getLogger(__name__).warning('baseline_worker_fallback_event_unavailable')
        else:
            self._pending_fallback_event = None

    def _run_fallback_with_budget(self, fallback, active, *, deadline=None, retry_deadline=None, closing=False):
        if deadline is not None:
            retry_cap = deadline
        elif retry_deadline is not None:
            retry_cap = retry_deadline
        else:
            retry_cap = time.monotonic() + .23
        store = self.store if self.store is not None else _fallback_store(fallback)
        budget = getattr(store, 'bounded_write_budget', None)
        tried = False
        while active() and (closing or not self._closed):
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                return False
            if deadline is None and tried and now >= retry_cap:
                return False
            tried = True
            try:
                if budget is None:
                    guard = nullcontext()
                elif deadline is not None:
                    guard = budget(deadline)
                else:
                    # Bound lock waits without aborting legitimate unlocked multi-batch progress.
                    left_lock = retry_cap - now
                    guard = budget(max_wait=left_lock if left_lock > 0 else .005)
                with guard:
                    fallback()
                # Shutdown can interrupt an accepted round between its sample and state writes.
                return time.monotonic() < deadline if closing else not self._closed
            except sqlite3.OperationalError as error:
                if not any(word in str(error).lower() for word in ('locked', 'busy')):
                    raise
                left = retry_cap - time.monotonic()
                if left <= 0 or (self._closed and not closing) or not active():
                    return False
                if deadline is None and left <= .016:
                    return False
                time.sleep(min(.020, left))
        return False

    @staticmethod
    def _validate_enqueue(msg):
        from .baseline import pair_key_v2, validate_baseline_key

        if msg['op'] == 'record_v2':
            for row in msg.get('observations', ()):
                if not isinstance(row, (list, tuple)) or len(row) != 10:
                    raise ValueError('baseline_identity_invalid')
                validate_baseline_key(pair_key_v2(*row[:7]))
        stamp = msg.get('sample_now', msg.get('started'))
        if stamp is not None and not math.isfinite(stamp):
            raise ValueError('invalid_baseline_timestamp')
        return stamp

    def _enqueue(self, msg, fallback, *, validated=False, stamp=None):
        from .storage import _effective_sample_retention_seconds

        if not validated:
            stamp = self._validate_enqueue(msg)
        self._pending_replays.append((msg['op'], stamp, getcontext().copy(), fallback))
        if len(self._pending_replays) > 1200:
            latest = max((at for _, at, _, _ in self._pending_replays if at is not None), default=None)
            if latest is not None:
                cutoff = latest - _effective_sample_retention_seconds()
                self._pending_replays = deque(item for item in self._pending_replays
                                             if item[1] is None or item[1] >= cutoff)
        self.rounds_fallback += 1

    def _drain_pending(self, active, *, deadline=None, retry_deadline=None, closing=False):
        while self._pending_replays:
            op, _, context, fallback = self._pending_replays[0]
            try:
                with localcontext(context):
                    if not self._run_fallback_with_budget(fallback, active, deadline=deadline,
                                                          retry_deadline=retry_deadline, closing=closing):
                        return False
            except (ValueError, TypeError, KeyError, ArithmeticError) as error:
                logging.getLogger(__name__).warning('baseline_replay_failed op=%s type=%s', op, type(error).__name__)
                self._pending_replays.popleft()
                continue
            except (sqlite3.Error, OSError) as error:
                logging.getLogger(__name__).warning('baseline_replay_deferred op=%s type=%s', op, type(error).__name__)
                return False
            self._pending_replays.popleft()
        return True

    def _round(self, msg, active, fallback, *, parent_only=False):
        with self._lock:
            lock_deadline = time.monotonic() + .23
            if self._closed:
                return
            if not active():
                self._unreaped = not self._stop(time.monotonic() + 1)
                return
            if self._unreaped:
                self._unreaped = not self._stop(time.monotonic() + 1)
            validated = False
            stamp = None
            if self._unreaped or self._pending_replays or self.degraded or parent_only:
                stamp = self._validate_enqueue(msg)
                validated = True
            if self._unreaped or not self._drain_pending(active, retry_deadline=lock_deadline):
                self._enqueue(msg, fallback, validated=validated, stamp=stamp)
                return
            if self._closed or not active():
                return
            self._flush_fallback_event()
            if not self.degraded and not parent_only:
                try:
                    reply = self._exchange(msg, active)
                    if 'cpu_seconds' in reply:
                        self._child_cpu_seconds = self._previous_cpu_seconds + reply['cpu_seconds']
                    if reply['ok']:
                        self._consecutive_failures[msg['op']] = 0
                        self.rounds_ok += 1
                        self.last_duration_ms = reply['duration_ms']
                        return
                    reason = reply['error_type']
                except Exception as error:
                    reason = type(error).__name__
                # Also reap a child if close exhausted its budget during spawn.
                try:
                    reaped = self._stop(time.monotonic() + 1)
                except Exception:
                    reaped = False
                self._unreaped = not reaped
                if not reaped:
                    logging.getLogger(__name__).warning('baseline_worker_still_running')
                if not active() or self._closed:
                    return
                self._consecutive_failures[msg['op']] += 1
                if self.consecutive_failures >= self.max_consecutive_failures:
                    self.degraded = True
                    if self.on_fallback_event is not None or self.on_fallback is not None:
                        self._pending_fallback_event = (uuid.uuid4().hex, reason)
                        self._flush_fallback_event()
                lock_deadline = time.monotonic() + .23
            if self._unreaped:
                self._enqueue(msg, fallback, validated=validated, stamp=stamp)
                return
            try:
                ok = self._run_fallback_with_budget(fallback, active, retry_deadline=lock_deadline)
            except (sqlite3.Error, OSError) as error:
                logging.getLogger(__name__).warning('baseline_replay_deferred op=%s type=%s', msg['op'], type(error).__name__)
                ok = False
            if not ok:
                self._enqueue(msg, fallback, validated=validated, stamp=stamp)
            else:
                self.rounds_fallback += 1

    def replay(self, op, active, fallback, **round_args):
        # A newly installed parent hook still has to wait for older rounds.
        self._round(dict(op=op, **round_args), active, fallback, parent_only=True)

    def record(self, mids, bases, *, started, quotes_deadline, active, fallback):
        self._round(dict(op='record', mids=mids, bases=bases, started=started,
                         quotes_deadline=quotes_deadline), active, fallback)

    def record_v2(self, observations, *, sample_now, active, fallback):
        self._round(dict(op='record_v2', observations=observations, sample_now=sample_now),
                    active, fallback)

    def request_stop(self):
        self._closed = True
        if not self._lifecycle.acquire(blocking=False):
            return  # A concurrent spawn/reap observes _closed in the exchange loop.
        try:
            if self._child is None or self._shutdown_sent:
                return
            proc, conn = self._child
            if self._lock.acquire(blocking=False):
                try:
                    # No exchange in progress: this single frame fits in the empty pipe.
                    conn.send({'op': 'shutdown'})
                    self._shutdown_sent = True
                finally:
                    self._lock.release()
            elif proc.is_alive():
                proc.terminate()
        except (OSError, ValueError):
            pass  # The timed close still joins or kills the process.
        finally:
            self._lifecycle.release()

    def close(self, timeout=5.0):
        deadline = time.monotonic() + max(0., timeout)
        self._closed = True
        if not self._lock.acquire(timeout=max(0., deadline - time.monotonic())):
            self._stop(deadline, graceful=False)
            return False
        try:
            self._unreaped = not self._stop(deadline, graceful=True)
            if self._unreaped:
                return False
            drained = self._drain_pending(lambda: True, deadline=deadline, closing=True)
            if time.monotonic() < deadline:
                self._flush_fallback_event(deadline)
            return drained
        finally:
            self._lock.release()

    def stats(self):
        # The coordinator must never wait behind a sampling round for telemetry.
        child = self._child
        return dict(enabled=not self._closed, degraded=self.degraded,
                    pid=child[0].pid if child else None,
                    consecutive_failures=self.consecutive_failures, restarts=max(0, self._starts - 1),
                    rounds_ok=self.rounds_ok, rounds_fallback=self.rounds_fallback,
                    last_duration_ms=self.last_duration_ms, cpu_seconds=self._child_cpu_seconds)
