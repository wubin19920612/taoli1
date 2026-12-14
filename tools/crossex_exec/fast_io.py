"""Wave 7 public REST evidence. No engine, order, or shared public scheduler access."""
from collections import OrderedDict
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor, wait
from copy import deepcopy
from dataclasses import dataclass, field, replace
import http.client
import inspect
import io
import json
import math
import threading
import time
from types import MappingProxyType
from typing import Mapping
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
import zlib

from tools.fill_sim.core import Book
from .baseline import BATCH_URLS
from .market import (ColdReads, OI_DATA_ERRORS, _parse_instrument_oi,
                     _parse_retry_after_seconds, check_response, parse_execution_book)


_MAX_OI_ENTRIES = 512

# Weight per second, with at most one second of burst credit.
_RATES = dict(binance=1800 / 60, okx=6, bybit=6, gate=6, bitget=6)
_HOSTS = {ex: urlsplit(BATCH_URLS[ex]).netloc for ex in _RATES}
_DEPTH = {
    'binance': '/fapi/v1/depth?symbol={}&limit=20',
    'okx': '/api/v5/market/books?instId={}&sz=20',
    'bybit': '/v5/market/orderbook?category=linear&symbol={}&limit=20',
    'gate': '/api/v4/futures/usdt/order_book?contract={}&limit=20&with_id=true',
    'bitget': '/api/v2/mix/market/merge-depth?symbol={}&productType=USDT-FUTURES&limit=20',
}


def depth20_url(market):
    ex = market.exchange
    if ex not in _DEPTH or market.market_type != 'future':
        return None
    return 'https://' + _HOSTS[ex] + _DEPTH[ex].format(quote(market.raw_symbol, safe=''))


class _Budget:
    def __init__(self, rate):
        self.lock = threading.Lock()
        self.rate = self.tokens = rate
        self.updated = self.rate_limited_until = 0

    def admit(self, now, weight):
        self.tokens = min(self.rate, self.tokens + (now - self.updated) * self.rate)
        self.updated = now
        if self.tokens < weight:
            return False
        self.tokens -= weight
        return True


class _Slot:
    def __init__(self, budget):
        self.lock = threading.Lock()
        self.conn = None
        self.budget = budget
        self.failures = self.blocked_until = 0

    def disconnect(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None


def _bounded_submit(pool, permits, fn, *args):
    if not permits.acquire(blocking=False):
        return None
    try:
        future = pool.submit(fn, *args)
    except RuntimeError:
        permits.release()
        return None
    future.add_done_callback(lambda _: permits.release())
    return future


_MAX_RAW_BYTES = 1_500_000
_MAX_DECOMPRESSED_BYTES = 4_000_000


def _valid_stamp(value):
    return type(value) in (float, int) and 0 < value < math.inf


class _DeadlineReader(io.RawIOBase):
    """Re-arm before each raw read, including HTTP header and chunk lines."""

    def __init__(self, raw, arm):
        self.raw, self.arm = raw, arm

    def readable(self):
        return True

    def readinto(self, buffer):
        self.arm()
        if hasattr(self.raw, 'readinto1'):
            return self.raw.readinto1(buffer)
        if hasattr(self.raw, 'readinto'):
            return self.raw.readinto(buffer)
        read = getattr(self.raw, 'read1', None) or self.raw.read
        chunk = read(len(buffer))
        buffer[:len(chunk)] = chunk
        return len(chunk)

    def close(self):
        try:
            self.raw.close()
        finally:
            super().close()


class _DeadlineSocket:
    def __init__(self, sock, remaining):
        self.sock, self.remaining = sock, remaining

    def __getattr__(self, name):
        return getattr(self.sock, name)

    def arm(self):
        try:
            self.sock.settimeout(self.remaining())
        except TimeoutError:
            self.sock.close()
            raise

    def recv(self, *args):
        self.arm()
        return self.sock.recv(*args)

    def recv_into(self, *args):
        self.arm()
        return self.sock.recv_into(*args)

    def makefile(self, mode):
        # Keep SocketIO's ownership of Connection: close sockets. Its unbuffered
        # readinto performs one recv_into per call, below HTTPResponse.readline.
        raw = self.sock.makefile(mode, buffering=0)
        return io.BufferedReader(_DeadlineReader(raw, self.arm))


class LiteTransport:
    """opener/transport_fn(url, timeout=seconds) returns bytes or (status, headers, bytes)."""

    def __init__(self, opener=None, *, transport_fn=None, mono=time.monotonic, clock=time.time):
        self._open = transport_fn or opener
        self._mono, self._clock = mono, clock
        self._slots = {ex: _Slot(_Budget(rate)) for ex, rate in _RATES.items()}
        # Share the token bucket and all 429 backoffs, but isolate transport failures.
        self._maint_slots = {ex: _Slot(slot.budget) for ex, slot in self._slots.items()}
        self._maint_sem = threading.BoundedSemaphore(8)
        self._lock = threading.Lock()
        self._metrics = dict(requests=0, errors=0, rate_limited=0, circuit_open=0, bytes_read=0,
                             payload_too_large=0, queue_full=0)
        self._pending_sem = threading.BoundedSemaphore(8)
        self._closed = False
        # Share the two workers with FastIO. Direct calls also have a bounded
        # wait for DNS, TLS, trickling bodies and uncooperative recording hooks.
        self._local = threading.local()
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='exec-fast',
                                       initializer=self._enter_worker)

    def _enter_worker(self):
        self._local.worker = True

    def submit(self, fn, *args):
        future = _bounded_submit(self.pool, self._pending_sem, fn, *args)
        if future is None:
            self._count(queue_full=1)
        return future

    def _count(self, **changes):
        with self._lock:
            for name, delta in changes.items():
                self._metrics[name] += delta

    def snapshot_metrics(self):
        with self._lock:
            return dict(self._metrics)

    def _remaining(self, deadline):
        left = deadline - self._mono()
        if not math.isfinite(left) or left <= 0:
            raise TimeoutError
        return left

    def _read_body(self, response, deadline, sock=None):
        # HTTPResponse.read(n) may wait for n bytes across many socket reads.
        read = response.read1 if hasattr(type(response), 'read1') else response.read
        body = bytearray()
        while len(body) <= _MAX_RAW_BYTES:
            rem = self._remaining(deadline)
            if sock is not None:
                sock.settimeout(rem)
            chunk = read(min(16384, _MAX_RAW_BYTES + 1 - len(body)))
            self._remaining(deadline)
            if not chunk:
                if isinstance(getattr(response, 'length', None), int) and response.length > 0:
                    raise OSError('truncated_body')
                break
            body.extend(chunk)
            if getattr(response, 'length', None) == 0:
                break
        return response.status, response.headers, bytes(body)

    def _read(self, slot, url, deadline):
        if self._open:
            result = self._open(url, timeout=self._remaining(deadline))
            if isinstance(result, bytes):
                self._remaining(deadline)
                return 200, {}, result
            if isinstance(result, tuple):
                self._remaining(deadline)
                return result
            with result as response:
                fp = getattr(response, 'fp', None)
                sock = getattr(getattr(fp, 'raw', None), '_sock', None)
                if sock is None:
                    sock = getattr(response, 'sock', None)
                if sock is None and hasattr(response, 'settimeout'):
                    sock = response
                if isinstance(response, http.client.HTTPResponse) and fp is not None:
                    def arm():
                        left = self._remaining(deadline)
                        if sock is not None:
                            sock.settimeout(left)
                    response.fp = io.BufferedReader(_DeadlineReader(fp, arm))
                if sock is not None or not callable(getattr(response, 'close', None)):
                    return self._read_body(response, deadline, sock)
                # A recording adapter may only expose a blocking read and close.
                interrupt = threading.Timer(self._remaining(deadline), response.close)
                interrupt.daemon = True
                interrupt.start()
                try:
                    return self._read_body(response, deadline)
                finally:
                    interrupt.cancel()

        parts = urlsplit(url)
        target = parts.path + ('?' + parts.query if parts.query else '')
        timeout = self._remaining(deadline)
        if slot.conn is None:
            slot.conn = http.client.HTTPSConnection(parts.netloc, timeout=timeout)
        conn = slot.conn
        conn.timeout = timeout
        if conn.sock is not None:
            conn.sock.settimeout(timeout)
        conn.request('GET', target, headers={'Accept-Encoding': 'gzip'})
        sock = conn.sock  # getresponse may detach a Connection: close socket.
        wrapper = _DeadlineSocket(sock, lambda: self._remaining(deadline))
        wrapper.arm()
        conn.sock = wrapper
        try:
            with conn.getresponse() as response:
                if response.status != 200:
                    return response.status, response.headers, b''
                return self._read_body(response, deadline, sock)
        finally:
            if conn.sock is wrapper:
                conn.sock = sock

    def get(self, ex, path, params=None, *, weight=1, deadline_mono):
        return self._get(ex, path, params, weight, deadline_mono, maintenance=False)

    def get_maint(self, ex, path, params=None, *, weight=1, deadline_mono):
        # Already on FastIO's dedicated worker. Never enqueue behind depth/OI.
        if not self._maint_sem.acquire(blocking=False):
            self._count(queue_full=1)
            return None
        try:
            return self._get(ex, path, params, weight, deadline_mono, maintenance=True)
        finally:
            self._maint_sem.release()

    def _get(self, ex, path, params, weight, deadline_mono, *, maintenance):
        if ex not in self._slots or self._closed or not math.isfinite(weight) or weight <= 0:
            return None
        url = 'https://' + _HOSTS[ex] + path if path.startswith('/') else path
        parts = urlsplit(url)
        if parts.scheme != 'https' or parts.netloc != _HOSTS[ex]:
            return None
        if params:
            url += ('&' if parts.query else '?') + urlencode(params)
        # A caller can time out before the underlying socket returns. Both
        # paths account for the same failure, even when the worker finishes late.
        failed = False

        def fail():
            nonlocal failed
            with self._lock:
                if not failed:
                    self._metrics['errors'] += 1
                    failed = True

        slots = self._maint_slots if maintenance else self._slots
        args = (slots[ex], url, weight, deadline_mono, fail)
        try:
            self._remaining(deadline_mono)
            if maintenance or getattr(self._local, 'worker', False):
                return self._request(*args)
            def queued_request():
                # A timed-out waiter leaves its queue permit with the worker.
                with self._lock:
                    if failed:
                        return None
                return self._request(*args)

            future = self.submit(queued_request)
            if future is None:
                fail()
                return None
            data = future.result(timeout=self._remaining(deadline_mono))
            self._remaining(deadline_mono)
            return data
        except (CancelledError, RuntimeError, TimeoutError):
            # Queued work retains its permit until a worker checks the deadline.
            fail()
            return None

    def _request(self, slot, url, weight, deadline, fail):
        left = deadline - self._mono()
        if left <= 0 or not slot.lock.acquire(timeout=left):
            fail()
            return None
        budget = slot.budget
        try:
            now = self._mono()
            if self._closed or now >= deadline:
                fail()
                return None
            for attempt in range(2):
                with budget.lock:
                    now = self._mono()
                    if now < max(budget.rate_limited_until, slot.blocked_until):
                        self._count(circuit_open=1)
                        return None
                    if not budget.admit(now, weight):
                        self._count(rate_limited=1)
                        return None
                self._count(requests=1)
                reused = slot.conn is not None and slot.conn.sock is not None
                try:
                    status, headers, body = self._read(slot, url, deadline)
                    break
                except HTTPError as exc:
                    status, headers, body = exc.code, exc.headers, b''
                    exc.close()
                    break
                except (ConnectionError, http.client.HTTPException):
                    slot.disconnect()
                    if attempt or not reused or self._mono() >= deadline:
                        raise
            self._count(bytes_read=len(body))
            if status == 429:
                self._count(rate_limited=1)
                headers = headers or {}
                retry = _parse_retry_after_seconds(
                    {'Retry-After': headers.get('Retry-After', headers.get('retry-after'))}, self._clock())
                with budget.lock:
                    budget.rate_limited_until = max(budget.rate_limited_until, self._mono() + min(60., retry or 5.))
                raise OSError('rate_limited')
            if len(body) > _MAX_RAW_BYTES:
                self._count(payload_too_large=1)
                raise ValueError('payload_too_large')
            if status != 200:
                raise OSError('http_error')
            if headers.get('Content-Encoding', headers.get('content-encoding', '')).lower() == 'gzip':
                decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
                body = decoder.decompress(body, _MAX_DECOMPRESSED_BYTES + 1)
                if len(body) > _MAX_DECOMPRESSED_BYTES:
                    self._count(payload_too_large=1)
                    raise ValueError('payload_too_large')
                if not decoder.eof or decoder.unused_data:
                    raise ValueError('invalid_gzip')
            self._remaining(deadline)
            slot.failures = slot.blocked_until = 0
            return body
        except Exception:
            slot.disconnect()
            slot.failures = min(slot.failures + 1, 8)
            slot.blocked_until = self._mono() + min(30, .25 * 2 ** (slot.failures - 1))
            fail()
            return None
        finally:
            if self._closed:
                slot.disconnect()
            slot.lock.release()

    def close(self):
        self._closed = True
        self.pool.shutdown(wait=False, cancel_futures=True)
        for slot in (*self._slots.values(), *self._maint_slots.values()):
            if slot.lock.acquire(blocking=False):
                try:
                    slot.disconnect()
                finally:
                    slot.lock.release()


@dataclass(frozen=True)
class _BookSnapshot:
    bids: tuple
    asks: tuple
    received_at: float
    exchange_at: float

    @classmethod
    def freeze(cls, book):
        return cls(tuple(map(tuple, book.bids)), tuple(map(tuple, book.asks)),
                   book.received_at, book.exchange_at)

    def to_dict(self):
        return Book(list(map(list, self.bids)), list(map(list, self.asks)),
                    self.received_at, self.exchange_at).to_dict()


@dataclass(frozen=True)
class FastBundle:
    """Opening tuples follow hint order. Peer maps are keyed by exchange."""
    books: tuple
    recv_wall: tuple
    recv_mono: tuple
    peer_books: Mapping
    peer_sources: Mapping
    peer_monos: Mapping
    cold_ok: bool
    elapsed_ms: float
    errors: Mapping
    source: str = 'rest_lite'
    leg_instruments: tuple = ()
    mapping_at: float | None = None
    peer_tokens: Mapping = field(default_factory=lambda: MappingProxyType({}))
    peer_instruments: Mapping = field(default_factory=lambda: MappingProxyType({}))
    mapping_rev: tuple | None = None


class FastIO:
    def __init__(self, market, transport=None, *, opener=None, transport_fn=None):
        self.market = market
        self.transport = transport or LiteTransport(opener, transport_fn=transport_fn)
        self._pool = (self.transport.pool if isinstance(self.transport, LiteTransport)
                      else ThreadPoolExecutor(max_workers=2, thread_name_prefix='exec-fast'))
        self._lock = threading.Lock()
        self._closed = False
        self._flights = {}
        self._oi = OrderedDict()
        self._oi_valid_keys = None
        self._submit = self.transport.submit if isinstance(self.transport, LiteTransport) else self._pool.submit
        self._maint_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='exec-w7-maint')
        self._maint_sem = threading.BoundedSemaphore(8)
        self._fee_slot = _Budget(6)
        self._fee_flights = {}
        self._fee_metrics = dict(fee_refresh_ok=0, fee_refresh_failed=0)

    def tickers(self, ex, deadline_mono):
        if ex not in _RATES:
            return None
        return self.transport.get(ex, BATCH_URLS[ex], None, weight=5 if ex == 'binance' else 1,
                                  deadline_mono=deadline_mono)

    def depth20(self, inst, deadline_mono):
        m = inst.market
        url = depth20_url(m)
        if not url:
            return None, None, 'unsupported_exchange'
        if not math.isfinite(deadline_mono) or time.monotonic() >= deadline_mono:
            return None, None, 'timeout'
        try:
            raw = self.transport.get(m.exchange, url, None, weight=2 if m.exchange == 'binance' else 1,
                                     deadline_mono=deadline_mono)
            wall, mono = self.market.clock(), time.monotonic()
            if mono >= deadline_mono:
                return None, None, 'timeout'
            if raw is None:
                return None, None, 'request_failed'
            if not _valid_stamp(mono) or not _valid_stamp(wall):
                return None, None, 'invalid_timestamp'
            book = inst.common_book(parse_execution_book(m, inst.spec, json.loads(raw), wall))
            if time.monotonic() >= deadline_mono:
                return None, None, 'timeout'
            book.source = 'rest_lite'
            return book, mono, None
        except ValueError as exc:
            return None, None, str(exc) or 'invalid_book'
        except Exception:
            return None, None, 'invalid_book'

    def _prune_oi_locked(self, now):
        removed = 0
        for key, (at, _) in tuple(self._oi.items()):
            if (not 0 <= now - at < 120
                    or self._oi_valid_keys is not None and key not in self._oi_valid_keys):
                del self._oi[key]
                removed += 1
        return removed

    def prune_oi(self, valid_keys=None, now=None) -> int:
        now = self.market.clock() if now is None else now
        with self._lock:
            if valid_keys is not None:
                # Also fence late completions from workers on the previous directory.
                self._oi_valid_keys = frozenset(valid_keys)
            return self._prune_oi_locked(now)

    def cached_oi(self, inst):
        """Detached raw evidence for a later value_open_interests call with real prices."""
        key = inst.market.key
        now = self.market.clock()
        with self._lock:
            entry = self._oi.get(key)
            if entry is None:
                return None
            if not 0 <= now - entry[0] < 120:
                del self._oi[key]
                return None
            self._oi.move_to_end(key)
        try:
            _parse_instrument_oi(inst, entry[1], None, now)
            return deepcopy(entry[1])
        except OI_DATA_ERRORS:
            with self._lock:
                if self._oi.get(key) is entry:
                    del self._oi[key]
            return None

    def fee_missing(self, inst, accounts, now=None) -> bool:
        key = inst.market.key
        now = self.market.clock() if now is None else now

        def fresh(snap, ttl):
            if isinstance(snap, Mapping):
                at, rate = snap.get('captured_at'), snap.get('rate')
            else:
                at, rate = getattr(snap, 'captured_at', None), getattr(snap, 'rate', None)
            return _valid_stamp(at) and 0 <= now - at < ttl and rate not in (None, '')

        def ttl(prefix, default):
            for name in (prefix + '_ttl_s', prefix + '_ttl_seconds', prefix + '_ttl'):
                for attr in (name, name.upper()):
                    value = getattr(accounts, attr, None)
                    if type(value) in (int, float) and math.isfinite(value):
                        return value
            return default

        takers = getattr(accounts, 'fee_snapshots', None)
        makers = getattr(accounts, 'maker_fee_snapshots', None)
        taker = takers.get(key) if isinstance(takers, Mapping) else None
        maker = makers.get(key) if isinstance(makers, Mapping) else None
        if not fresh(maker, ttl('maker_fee', ttl('fee', 1800))):
            return True
        if taker is None:
            fee_for = getattr(accounts, 'fee_for', None)
            if callable(fee_for):
                try:
                    taker = fee_for(inst)
                except (KeyError, ValueError, TypeError):
                    return True
        return not fresh(taker, ttl('taker_fee', ttl('fee', 300)))

    def _prefetch_fee(self, inst, deadline, accounts):
        if not self.fee_missing(inst, accounts):
            return True
        fees = getattr(accounts, 'fees', None)
        if not callable(fees):
            return False
        key = inst.market.key
        # Forced and ordinary funding flights share the same account read.
        flight_key = id(accounts), key
        with self._lock:
            now = time.monotonic()
            if now >= deadline:
                return False
            existing = self._fee_flights.get(flight_key)
            if existing is None:
                if not self._fee_slot.admit(now, 1):
                    self._fee_metrics['fee_refresh_failed'] += 1
                    return False
                self._fee_flights[flight_key] = threading.Event()
        if existing is not None:
            return (existing.wait(max(0, deadline - time.monotonic()))
                    and not self.fee_missing(inst, accounts))

        ok = False
        try:
            params = inspect.signature(fees).parameters
            options = {'refresh_leverage': False} if 'refresh_leverage' in params else {}
            if time.monotonic() < deadline:
                if self.fee_missing(inst, accounts):
                    fees([inst], **options)
                ok = not self.fee_missing(inst, accounts)
        except Exception:
            # Fee coverage is checked independently of public funding and OI.
            pass
        finally:
            with self._lock:
                self._fee_metrics['fee_refresh_ok' if ok else 'fee_refresh_failed'] += 1
                self._fee_flights.pop(flight_key).set()
        return ok

    def _funding_reads(self, inst, deadline, force_refresh, get):
        m = inst.market
        if not depth20_url(m) or time.monotonic() >= deadline:
            return None

        def fetch(ex, url):
            if time.monotonic() >= deadline:
                raise TimeoutError
            raw = get(ex, url, None, weight=1, deadline_mono=deadline)
            if raw is None:
                raise OSError('cold_request_failed')
            data = json.loads(raw)
            check_response(ex, data)
            return data

        reads = ColdReads(self.market, m.key, fetch, force_refresh=force_refresh)
        reads.phase3_funding([inst], self.market.clock())
        return reads

    def _funding_only(self, inst, deadline, force_refresh):
        get = getattr(self.transport, 'get_maint', None) or self.transport.get
        reads = self._funding_reads(inst, deadline, force_refresh, get)
        return reads is not None and reads.publish(inst, deadline)

    def _refresh_one(self, inst, deadline, accounts, force_refresh=False):
        m = inst.market
        reads = self._funding_reads(inst, deadline, force_refresh, self.transport.get)
        if reads is None:
            return False
        raw = self.cached_oi(inst)
        fetched_at = None
        if raw is None:
            raw, = reads.open_interest_payloads([inst], timeout=deadline - time.monotonic())
            if not raw or time.monotonic() >= deadline:
                return False
            fetched_at = self.market.clock()
        if accounts is not None and time.monotonic() < deadline:
            self._prefetch_fee(inst, deadline, accounts)
        if m.exchange == 'bitget' and accounts is not None:
            prewarm = getattr(accounts, 'prewarm_bitget_settings', None)
            if callable(prewarm) and time.monotonic() < deadline:
                prewarm(inst.symbol)
        if fetched_at is None:
            if self.cached_oi(inst) is None:
                return False
        else:
            _parse_instrument_oi(inst, raw, None, self.market.clock())
        if not reads.publish(inst, deadline):
            return False
        if fetched_at is not None:
            now = self.market.clock()
            with self._lock:
                self._prune_oi_locked(now)
                if (not 0 <= now - fetched_at < 120
                        or self._oi_valid_keys is not None and m.key not in self._oi_valid_keys):
                    return False
                self._oi[m.key] = (fetched_at, raw)
                self._oi.move_to_end(m.key)
                while len(self._oi) > _MAX_OI_ENTRIES:
                    self._oi.popitem(last=False)
        return True

    def _flight(self, inst, deadline, accounts, force_refresh=False):
        key = inst.market.key, force_refresh
        placeholder = Future()
        with self._lock:
            if self._closed:
                placeholder.set_result(False)
                return placeholder
            if key in self._flights:
                existing, existing_owner = self._flights[key]
                if accounts is None or accounts is existing_owner:
                    return existing
                # A public-only flight cannot attest to this account's fees or settings.
                placeholder.set_result(False)
                return placeholder
            # A waiter cannot cancel the shared refresh for other callers.
            placeholder.set_running_or_notify_cancel()
            self._flights[key] = placeholder, accounts

        def finish(result):
            with self._lock:
                current = self._flights.get(key)
                if current is None or current[0] is not placeholder:
                    return
                del self._flights[key]
            # Future callbacks may themselves request another flight.
            placeholder.set_result(result)

        def run():
            result = False
            try:
                result = bool(self._refresh_one(inst, deadline, accounts, force_refresh))
            finally:
                finish(result)

        def completed(done):
            if done.cancelled() or done.exception() is not None:
                finish(False)

        # shutdown(cancel_futures=True) can invoke completed under the pool lock.
        try:
            submitted = self._submit(run)
        except RuntimeError:
            submitted = None
        except Exception:
            finish(False)
            raise
        if submitted is None:
            finish(False)
        else:
            submitted.add_done_callback(completed)
        return placeholder

    @staticmethod
    def _cold_results(jobs, done):
        return {key: f in done and not f.cancelled() and f.exception() is None and f.result() is True
                for key, f in jobs.items()}

    def refresh_cold(self, insts, *, deadline_mono=None, accounts=None, force_refresh=False):
        deadline = time.monotonic() + 3 if deadline_mono is None else deadline_mono
        unique = {i.market.key: i for i in insts}
        if not math.isfinite(deadline) or time.monotonic() >= deadline:
            return dict.fromkeys(unique, False)
        jobs = {key: self._flight(i, deadline, accounts, force_refresh) for key, i in unique.items()}
        done, _ = wait(jobs.values(), timeout=max(0, deadline - time.monotonic()))
        return self._cold_results(jobs, done)

    def _refresh_only(self, insts, deadline_mono, submit, fn, arg):
        deadline = time.monotonic() + 3 if deadline_mono is None else deadline_mono
        unique = {i.market.key: i for i in insts}
        results = dict.fromkeys(unique, False)
        if not math.isfinite(deadline) or time.monotonic() >= deadline:
            return results
        jobs = {}
        for key, inst in unique.items():
            future = submit(fn, inst, deadline, arg)
            if future is not None:
                jobs[key] = future
        done, _ = wait(jobs.values(), timeout=max(0, deadline - time.monotonic()))
        results.update(self._cold_results(jobs, done))
        return results

    def refresh_funding_only(self, insts, *, deadline_mono=None, force_refresh=True) -> dict[str, bool]:
        def submit(fn, *args):
            return _bounded_submit(self._maint_pool, self._maint_sem, fn, *args)

        return self._refresh_only(insts, deadline_mono, submit, self._funding_only, force_refresh)

    def refresh_fees_only(self, insts, accounts, *, deadline_mono=None) -> dict[str, bool]:
        return self._refresh_only(insts, deadline_mono, self._submit, self._prefetch_fee, accounts)

    def prepare(self, hint_legs, peer_insts, *, ws_peer_books=None, need_cold_insts=(),
                deadline_mono=None, accounts=None, mapping_at=None, mapping_rev=None):
        start = time.monotonic()
        deadline = start + .40 if deadline_mono is None else deadline_mono
        if not math.isfinite(deadline):
            deadline = start
        legs = tuple(replace(i) for i in hint_legs)
        if len(legs) != 2:
            raise ValueError('two_legs_required')
        books, monos = [None, None], [None, None]
        peers, sources, stamps, errors = {}, {}, {}, {}
        jobs, tokens, peer_instruments = {}, {}, {}

        def submit_depth(pos, inst):
            if time.monotonic() >= deadline:
                errors[inst.market.key] = 'timeout'
                return
            future = self._submit(self.depth20, inst, deadline)
            if future is None:
                errors[inst.market.key] = 'queue_full'
            else:
                jobs[future] = pos, inst

        for pos, inst in enumerate(legs):
            submit_depth(pos, inst)
        for inst in peer_insts:
            if time.monotonic() >= deadline:
                break
            inst = replace(inst)
            ex = inst.market.exchange
            if not depth20_url(inst.market):
                errors[inst.market.key] = 'unsupported_exchange'
                continue
            ws = (ws_peer_books or {}).get(ex)
            if ws is not None:
                # Preserve the actual WS receipt, never synthesize a fresh monotonic stamp.
                meta = None
                if isinstance(ws, tuple) and len(ws) == 3:
                    book, stamp, meta = ws
                else:
                    book, stamp = ws if isinstance(ws, tuple) else (ws, getattr(ws, 'recv_mono', None))
                if book is not None:
                    if isinstance(meta, Mapping) and 'inst' in meta and meta['inst'] != inst:
                        errors[inst.market.key] = 'peer_identity_mismatch'
                        continue
                    if not _valid_stamp(book.received_at):
                        errors[inst.market.key] = 'invalid_timestamp'
                        continue
                    peers[ex] = _BookSnapshot.freeze(book)
                    peer_instruments[ex] = inst
                    tokens.pop(ex, None)
                    sources[ex], stamps[ex] = 'ws', stamp if _valid_stamp(stamp) else None
                    if (isinstance(meta, Mapping) and meta.get('inst') == inst
                            and meta.get('session') is not None and meta.get('epoch') is not None
                            and meta.get('received_at') == book.received_at):
                        tokens[ex] = MappingProxyType(dict(meta, inst=replace(meta['inst'])))
                    continue
            submit_depth(None, inst)
        unique = {i.market.key: i for i in need_cold_insts}
        cold = {key: self._flight(i, deadline, accounts) for key, i in unique.items()
                if time.monotonic() < deadline}
        done, _ = wait([*jobs, *cold.values()], timeout=max(0, deadline - time.monotonic()))
        for future, (pos, inst) in jobs.items():
            if future not in done:
                errors[inst.market.key] = 'timeout'
                continue
            if future.cancelled() or future.exception():
                errors[inst.market.key] = 'request_failed'
                continue
            book, stamp, error = future.result()
            if book is None:
                errors[inst.market.key] = error
            elif not _valid_stamp(stamp) or not _valid_stamp(book.received_at):
                errors[inst.market.key] = 'invalid_timestamp'
            elif pos is None:
                ex = inst.market.exchange
                peers[ex] = _BookSnapshot.freeze(book)
                peer_instruments[ex] = inst
                tokens.pop(ex, None)
                sources[ex], stamps[ex] = 'rest', stamp
            else:
                books[pos], monos[pos] = _BookSnapshot.freeze(book), stamp
        status = self._cold_results(cold, done)
        for key, ok in status.items():
            if not ok:
                errors['cold:' + key] = 'timeout' if cold[key] not in done else 'cold_unavailable'
        finished = time.monotonic()
        expired = finished >= deadline
        if expired:
            errors.update({i.market.key: 'timeout' for i in legs})
            errors.update({'cold:' + key: 'timeout' for key in unique})
            books, monos = [None, None], [None, None]
            peers, sources, stamps, tokens = {}, {}, {}, {}
            peer_instruments.clear()
        return FastBundle(tuple(books), tuple(b.received_at if b else None for b in books), tuple(monos),
                          MappingProxyType(peers), MappingProxyType(sources), MappingProxyType(stamps),
                          not expired and all(status.values()), (finished - start) * 1000, MappingProxyType(errors),
                          leg_instruments=legs, mapping_at=mapping_at, mapping_rev=mapping_rev, peer_tokens=MappingProxyType(tokens),
                          peer_instruments=MappingProxyType(peer_instruments))

    def snapshot_metrics(self):
        with self._lock:
            return dict(self.transport.snapshot_metrics(), **self._fee_metrics)

    def close(self):
        with self._lock:
            self._closed = True
        self._maint_pool.shutdown(wait=False, cancel_futures=True)
        if not isinstance(self.transport, LiteTransport):
            self._pool.shutdown(wait=False, cancel_futures=True)
        self.transport.close()
