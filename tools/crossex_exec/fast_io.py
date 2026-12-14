"""Wave 7 public REST evidence. No engine, order, or shared public scheduler access."""
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor, wait
from copy import deepcopy
from dataclasses import dataclass
import gzip
import http.client
import json
import math
import threading
import time
from types import MappingProxyType
from typing import Mapping
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit

from tools.fill_sim.core import Book
from .baseline import BATCH_URLS
from .market import (ColdReads, OI_DATA_ERRORS, _parse_instrument_oi,
                     _parse_retry_after_seconds, check_response, parse_execution_book)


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


class _Slot:
    def __init__(self, rate):
        self.lock = threading.Lock()
        self.conn = None
        self.rate = self.tokens = rate
        self.updated = self.blocked_until = self.failures = 0

    def disconnect(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def admit(self, now, weight):
        self.tokens = min(self.rate, self.tokens + (now - self.updated) * self.rate)
        self.updated = now
        if self.tokens < weight:
            return False
        self.tokens -= weight
        return True


class LiteTransport:
    """opener/transport_fn(url, timeout=seconds) returns bytes or (status, headers, bytes)."""

    def __init__(self, opener=None, *, transport_fn=None, mono=time.monotonic, clock=time.time):
        self._open = transport_fn or opener
        self._mono, self._clock = mono, clock
        self._slots = {ex: _Slot(rate) for ex, rate in _RATES.items()}
        self._lock = threading.Lock()
        self._metrics = dict(requests=0, errors=0, rate_limited=0, circuit_open=0, bytes_read=0)
        self._closed = False
        # Share the two workers with FastIO. Direct calls also have a bounded
        # wait for DNS, TLS, trickling bodies and uncooperative recording hooks.
        self._local = threading.local()
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='exec-fast',
                                       initializer=self._enter_worker)

    def _enter_worker(self):
        self._local.worker = True

    def _count(self, **changes):
        with self._lock:
            for name, delta in changes.items():
                self._metrics[name] += delta

    def snapshot_metrics(self):
        with self._lock:
            return dict(self._metrics)

    def _remaining(self, deadline):
        left = deadline - self._mono()
        if left <= 0:
            raise TimeoutError
        return left

    def _read(self, slot, url, deadline):
        if self._open:
            result = self._open(url, timeout=self._remaining(deadline))
            if isinstance(result, bytes):
                return 200, {}, result
            if isinstance(result, tuple):
                return result
            with result as response:
                return response.status, response.headers, response.read()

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
        conn.sock.settimeout(self._remaining(deadline))
        with conn.getresponse() as response:
            if response.status != 200:
                return response.status, response.headers, b''
            if conn.sock is not None:
                conn.sock.settimeout(self._remaining(deadline))
            return response.status, response.headers, response.read()

    def get(self, ex, path, params=None, *, weight=1, deadline_mono):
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

        args = (self._slots[ex], url, weight, deadline_mono, fail)
        if getattr(self._local, 'worker', False):
            return self._request(*args)
        future = None
        try:
            self._remaining(deadline_mono)
            future = self.pool.submit(self._request, *args)
            data = future.result(timeout=self._remaining(deadline_mono))
            self._remaining(deadline_mono)
            return data
        except (CancelledError, RuntimeError, TimeoutError):
            if future is not None:
                future.cancel()
            fail()
            return None

    def _request(self, slot, url, weight, deadline, fail):
        left = deadline - self._mono()
        if left <= 0 or not slot.lock.acquire(timeout=left):
            fail()
            return None
        try:
            now = self._mono()
            if self._closed or now >= deadline:
                fail()
                return None
            if now < slot.blocked_until:
                self._count(circuit_open=1)
                return None
            for attempt in range(2):
                if not slot.admit(self._mono(), weight):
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
                retry = _parse_retry_after_seconds(
                    {'Retry-After': headers.get('Retry-After', headers.get('retry-after'))}, self._clock())
                if retry:
                    slot.blocked_until = self._mono() + retry
                raise OSError('rate_limited')
            if status != 200:
                raise OSError('http_error')
            if headers.get('Content-Encoding', headers.get('content-encoding', '')).lower() == 'gzip':
                body = gzip.decompress(body)
            self._remaining(deadline)
            slot.failures = 0
            return body
        except Exception:
            slot.disconnect()
            slot.failures = min(slot.failures + 1, 8)
            slot.blocked_until = max(slot.blocked_until, self._mono() + min(30, .25 * 2 ** (slot.failures - 1)))
            fail()
            return None
        finally:
            if self._closed:
                slot.disconnect()
            slot.lock.release()

    def close(self):
        self._closed = True
        self.pool.shutdown(wait=False, cancel_futures=True)
        for slot in self._slots.values():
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


class FastIO:
    def __init__(self, market, transport=None, *, opener=None, transport_fn=None):
        self.market = market
        self.transport = transport or LiteTransport(opener, transport_fn=transport_fn)
        self._pool = (self.transport.pool if isinstance(self.transport, LiteTransport)
                      else ThreadPoolExecutor(max_workers=2, thread_name_prefix='exec-fast'))
        self._lock = threading.Lock()
        self._flights = {}
        self._oi = {}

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
        try:
            raw = self.transport.get(m.exchange, url, None, weight=2 if m.exchange == 'binance' else 1,
                                     deadline_mono=deadline_mono)
            wall, mono = self.market.clock(), time.monotonic()
            if mono >= deadline_mono:
                return None, None, 'timeout'
            if raw is None:
                return None, None, 'request_failed'
            book = inst.common_book(parse_execution_book(m, inst.spec, json.loads(raw), wall))
            if time.monotonic() >= deadline_mono:
                return None, None, 'timeout'
            book.source = 'rest_lite'
            return book, mono, None
        except ValueError as exc:
            return None, None, str(exc) or 'invalid_book'
        except Exception:
            return None, None, 'invalid_book'

    def cached_oi(self, inst):
        """Detached raw evidence for a later value_open_interests call with real prices."""
        with self._lock:
            entry = self._oi.get(inst.market.key)
        now = self.market.clock()
        if entry and 0 <= now - entry[0] < 120:
            try:
                _parse_instrument_oi(inst, entry[1], None, now)
                return deepcopy(entry[1])
            except OI_DATA_ERRORS:
                pass
        return None

    def _refresh_one(self, inst, deadline, accounts):
        m = inst.market
        if not depth20_url(m) or time.monotonic() >= deadline:
            return False

        def fetch(ex, url):
            raw = self.transport.get(ex, url, None, weight=1, deadline_mono=deadline)
            if raw is None:
                raise OSError('cold_request_failed')
            data = json.loads(raw)
            check_response(ex, data)
            return data

        reads = ColdReads(self.market, m.key, fetch)
        reads.phase3_funding([inst], self.market.clock())
        raw = self.cached_oi(inst)
        fetched_at = None
        if raw is None:
            raw, = reads.open_interest_payloads([inst], timeout=deadline - time.monotonic())
            if not raw or time.monotonic() >= deadline:
                return False
            fetched_at = self.market.clock()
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
            with self._lock:
                self._oi[m.key] = (fetched_at, raw)
        return True

    def _flight(self, inst, deadline, accounts):
        key = inst.market.key
        owner = accounts if inst.market.exchange == 'bitget' else None
        with self._lock:
            if key in self._flights:
                existing, existing_owner = self._flights[key]
                if owner is None or owner is existing_owner:
                    return existing
                # A public-only flight cannot attest to this account's settings.
                missing = Future()
                missing.set_result(False)
                return missing
            future = self._pool.submit(self._refresh_one, inst, deadline, accounts)
            self._flights[key] = future, owner

        def release(done):
            with self._lock:
                self._flights.pop(key, None)

        future.add_done_callback(release)
        return future

    @staticmethod
    def _cold_results(jobs, done):
        return {key: f in done and not f.cancelled() and f.exception() is None and f.result() is True
                for key, f in jobs.items()}

    def refresh_cold(self, insts, *, deadline_mono=None, accounts=None):
        deadline = time.monotonic() + 3 if deadline_mono is None else deadline_mono
        unique = {i.market.key: i for i in insts}
        jobs = {key: self._flight(i, deadline, accounts) for key, i in unique.items()}
        done, _ = wait(jobs.values(), timeout=max(0, deadline - time.monotonic()))
        return self._cold_results(jobs, done)

    def prepare(self, hint_legs, peer_insts, *, ws_peer_books=None, need_cold_insts=(),
                deadline_mono=None, accounts=None):
        start = time.monotonic()
        deadline = start + .40 if deadline_mono is None else deadline_mono
        legs = tuple(hint_legs)
        if len(legs) != 2:
            raise ValueError('two_legs_required')
        books, monos = [None, None], [None, None]
        peers, sources, stamps, errors = {}, {}, {}, {}
        jobs = {self._pool.submit(self.depth20, inst, deadline): (pos, inst)
                for pos, inst in enumerate(legs)}
        for inst in peer_insts:
            ex = inst.market.exchange
            if not depth20_url(inst.market):
                errors[inst.market.key] = 'unsupported_exchange'
                continue
            ws = (ws_peer_books or {}).get(ex)
            if ws is not None:
                # Preserve the actual WS receipt, never synthesize a fresh monotonic stamp.
                book, stamp = ws if isinstance(ws, tuple) else (ws, getattr(ws, 'recv_mono', None))
                if book is not None:
                    peers[ex] = _BookSnapshot.freeze(book)
                    sources[ex], stamps[ex] = 'ws', stamp
                    continue
            jobs[self._pool.submit(self.depth20, inst, deadline)] = (None, inst)
        # A timed-out review cannot admit the pair. Its single-flight warmup may still finish.
        unique = {i.market.key: i for i in need_cold_insts}
        cold = {key: self._flight(i, max(start + 3, deadline), accounts) for key, i in unique.items()}
        done, _ = wait([*jobs, *cold.values()], timeout=max(0, deadline - time.monotonic()))
        for future, (pos, inst) in jobs.items():
            if future not in done:
                future.cancel()
                errors[inst.market.key] = 'timeout'
                continue
            if future.cancelled() or future.exception():
                errors[inst.market.key] = 'request_failed'
                continue
            book, stamp, error = future.result()
            if book is None:
                errors[inst.market.key] = error
            elif pos is None:
                ex = inst.market.exchange
                peers[ex] = _BookSnapshot.freeze(book)
                sources[ex], stamps[ex] = 'rest', stamp
            else:
                books[pos], monos[pos] = _BookSnapshot.freeze(book), stamp
        status = self._cold_results(cold, done)
        for key, ok in status.items():
            if not ok:
                errors['cold:' + key] = 'timeout' if cold[key] not in done else 'cold_unavailable'
        return FastBundle(tuple(books), tuple(b.received_at if b else None for b in books), tuple(monos),
                          MappingProxyType(peers), MappingProxyType(sources), MappingProxyType(stamps),
                          all(status.values()), (time.monotonic() - start) * 1000, MappingProxyType(errors))

    def snapshot_metrics(self):
        return self.transport.snapshot_metrics()

    def close(self):
        if not isinstance(self.transport, LiteTransport):
            self._pool.shutdown(wait=False, cancel_futures=True)
        self.transport.close()
