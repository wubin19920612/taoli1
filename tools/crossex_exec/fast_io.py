"""Wave 7 public REST evidence. No engine, order, or shared public scheduler access."""
from collections import OrderedDict
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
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
from ._parse import (
    fast_io_lane_budget_enabled,
    record_fast_path,
    shared_public_ssl_context,
    stage3d_perf_fast_path_enabled,
)
from .baseline import BATCH_URLS
from .market import (ColdReads, LIVE_FUNDING_TTL, OI_DATA_ERRORS, _parse_instrument_oi,
                     _parse_retry_after_seconds, check_response, parse_execution_book)


_MAX_OI_ENTRIES = 512

# Weight per second, with at most one second of burst credit.
_RATES = dict(binance=1800 / 60, okx=6, bybit=6, gate=6, bitget=6)
# 阶段 2 Sidecar 静态令牌桶切分：Rust 负责 Sentinel tickers，Python 负责 depth20/cold；
# 双端总和严格等于 _RATES（binance: 24 + 6 = 30/s；其余四所: 4.5 + 1.5 = 6/s）。
PYTHON_SPLIT_RATES = dict(binance=24.0, okx=4.5, bybit=4.5, gate=4.5, bitget=4.5)
RUST_SPLIT_RATES = dict(binance=6.0, okx=1.5, bybit=1.5, gate=1.5, bitget=1.5)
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


# S7 后台（warm/ticker）单桶保留水位：前台突发优先，绝不改动 _RATES / PYTHON_SPLIT_RATES 上限。
_BG_RESERVE_FLOOR = dict(binance=8.0, okx=2.5, bybit=2.5, gate=2.5, bitget=2.5)
_FG_WAIT_STEP_S = 0.020


class _Budget:
    def __init__(self, rate):
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.rate = self.tokens = rate
        self.updated = self.rate_limited_until = 0

    def refill(self, now):
        dt = now - self.updated
        if dt > 0:
            self.tokens = min(self.rate, self.tokens + dt * self.rate)
            self.updated = now
        elif self.updated == 0:
            self.updated = now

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


_POOL_CLOSED = object()


def _bounded_submit(pool, permits, fn, *args):
    if not permits.acquire(blocking=False):
        return None
    try:
        future = pool.submit(fn, *args)
    except RuntimeError:
        permits.release()
        return _POOL_CLOSED
    future.add_done_callback(lambda _: permits.release())
    return future


def _join_pool_threads(pool, deadline):
    threads = tuple(pool._threads)
    current = threading.current_thread()
    if deadline is not None:
        for thread in threads:
            if thread is current:
                continue
            thread.join(max(0., deadline - time.monotonic()))
    return not any(thread.is_alive() for thread in threads)


def _shutdown_pool(pool, deadline):
    pool.shutdown(wait=False, cancel_futures=True)
    return _join_pool_threads(pool, deadline)


_MAX_RAW_BYTES = 1_500_000
_MAX_DECOMPRESSED_BYTES = 4_000_000
_PEER_FRESH_MAX_AGE_S = .85
_WS_PEER_REUSE_MAX_AGE_S = .45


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

    def __init__(self, opener=None, *, transport_fn=None, mono=time.monotonic, clock=time.time,
                 max_workers=6, max_pending=8, enable_ticker_pool=True, rate_overrides=None,
                 on_rate_limit=None, has_pending_fg=None, wait_fn=None):
        if (type(max_workers) is not int or type(max_pending) is not int
                or max_workers < 1 or max_pending < 1):
            raise ValueError('invalid_pool_limits')
        self._open = transport_fn or opener
        self._mono, self._clock = mono, clock
        self._on_rate_limit = on_rate_limit
        self._has_pending_fg = has_pending_fg
        self._wait_fn = wait_fn
        # 仅在阶段 2 Sidecar 启用（注入切分速率或 429/418 联锁回调）时将 HTTP 418 归入 60s 退避，
        # 确保 CROSSEX_MD_SIDECAR_MODE=off 100% 保持 4b329d3 基线语义零漂移。
        self._handle_418_as_rate_limit = bool(rate_overrides is not None or on_rate_limit is not None)
        rates = {}
        for ex, base_rate in _RATES.items():
            if rate_overrides is not None and ex in rate_overrides:
                ov = float(rate_overrides[ex])
                if not math.isfinite(ov) or ov <= 0 or ov > base_rate:
                    raise ValueError('invalid_rate_override')
                rates[ex] = ov
            else:
                rates[ex] = base_rate
        self._rates = rates
        self._slots = {ex: _Slot(_Budget(rate)) for ex, rate in rates.items()}
        # 共享单所令牌桶与 429 退避，隔离各泳道 HTTPS 连接与瞬态传输故障退避。
        self._maint_slots = {ex: _Slot(slot.budget) for ex, slot in self._slots.items()}
        self._cold_slots = {ex: _Slot(slot.budget) for ex, slot in self._slots.items()}
        self._warm_slots = {ex: _Slot(slot.budget) for ex, slot in self._slots.items()}
        self._ticker_slots = {ex: _Slot(slot.budget) for ex, slot in self._slots.items()}
        self._maint_sem = threading.BoundedSemaphore(8)
        self._warm_sem = threading.BoundedSemaphore(8)
        self._ticker_sem = threading.BoundedSemaphore(6)
        self._lock = threading.Lock()
        self._metrics = dict(requests=0, errors=0, rate_limited=0, circuit_open=0, bytes_read=0,
                             payload_too_large=0, queue_full=0)
        self._lane_metrics = dict(warm_yielded=0, fg_waited=0, fg_wait_refunded=0)
        self._external_rate_limits = 0
        self._pending_sem = threading.BoundedSemaphore(max_pending)
        self._closed = False
        self._ticker_pool_enabled = bool(enable_ticker_pool)
        # 与 FastIO 共享热路径工作线程，同时用独立多 worker ticker 池隔离大包轮询并防止单所队头阻塞。
        # 当 Sentinel 迁至 Rust sidecar 时通过 enable_ticker_pool=False 彻底免建 exec-ticker 线程。
        self._local = threading.local()
        self.pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix='exec-fast',
                                       initializer=self._enter_worker, initargs=('hot',))
        self._ticker_pool = (
            ThreadPoolExecutor(max_workers=3, thread_name_prefix='exec-ticker',
                               initializer=self._enter_worker, initargs=('ticker',))
            if self._ticker_pool_enabled else None
        )

    def set_rate_limit_hook(self, callback):
        """注册本地 429/418 通知回调，用于毫秒级双向联锁 Rust crossex-md。"""
        self._on_rate_limit = callback
        if callback is not None:
            self._handle_418_as_rate_limit = True

    def set_pending_fg_probe(self, probe):
        """注册前台待处理准备任务探测函数（S7 用于后台泳道立即让路）。"""
        self._has_pending_fg = probe

    def apply_external_rate_limit(self, ex, retry_after_s, *, until_mono=None):
        """接收对端（Rust）传来的 429/418 联锁通知：仅收紧本地退避且绝不回传，杜绝乒乓回路。"""
        slot = self._slots.get(ex)
        if slot is None:
            return False
        now = self._mono()
        eff = 0.0
        if retry_after_s is not None and not isinstance(retry_after_s, bool):
            try:
                r = float(retry_after_s)
                if math.isfinite(r) and r > 0:
                    eff = max(eff, min(60.0, r))
            except (TypeError, ValueError):
                pass
        if until_mono is not None and not isinstance(until_mono, bool):
            try:
                u = float(until_mono)
                if math.isfinite(u) and u > now:
                    eff = max(eff, min(60.0, u - now))
            except (TypeError, ValueError):
                pass
        if eff <= 0:
            return False
        target = now + eff
        with slot.budget.lock:
            slot.budget.rate_limited_until = max(slot.budget.rate_limited_until, target)
            slot.budget.cond.notify_all()
        with self._lock:
            self._external_rate_limits += 1
        return True

    def _enter_worker(self, lane='hot'):
        self._local.worker = True
        self._local.lane = lane

    def _submit_to(self, pool, permits, fn, *args):
        if self._closed:
            return None
        future = _bounded_submit(pool, permits, fn, *args)
        if future is None:
            with self._lock:
                if not self._closed:
                    self._metrics['queue_full'] += 1
            return None
        if future is _POOL_CLOSED:
            return None
        return future

    def submit(self, fn, *args):
        return self._submit_to(self.pool, self._pending_sem, fn, *args)

    def _count(self, **changes):
        with self._lock:
            for name, delta in changes.items():
                self._metrics[name] += delta

    def _lane_count(self, **changes):
        with self._lock:
            for name, delta in changes.items():
                self._lane_metrics[name] += delta

    def snapshot_metrics(self):
        with self._lock:
            return dict(self._metrics)

    def lane_metrics(self):
        """返回 S7 泳道让路/前台等待/退票统计（独立于 snapshot_metrics 原 7 键契约）。"""
        with self._lock:
            return dict(self._lane_metrics)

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
            if parts.scheme == 'https' and stage3d_perf_fast_path_enabled():
                slot.conn = http.client.HTTPSConnection(
                    parts.netloc, timeout=timeout, context=shared_public_ssl_context(),
                )
            else:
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

    def get(self, ex, path, params=None, *, weight=1, deadline_mono, lane=None):
        if lane in (None, 'hot'):
            return self._get(ex, path, params, weight, deadline_mono,
                             slots=self._slots, pool=self.pool, permits=self._pending_sem,
                             worker_lane='hot', req_lane='hot')
        if lane == 'cold':
            return self._get(ex, path, params, weight, deadline_mono,
                             slots=self._cold_slots, pool=self.pool, permits=self._pending_sem,
                             worker_lane='hot', req_lane='cold')
        if lane == 'ticker':
            if self._ticker_pool is None:
                return None
            return self._get(ex, path, params, weight, deadline_mono,
                             slots=self._ticker_slots, pool=self._ticker_pool, permits=self._ticker_sem,
                             worker_lane='ticker', req_lane='ticker')
        raise ValueError('unknown_lane')

    def get_maint(self, ex, path, params=None, *, weight=1, deadline_mono):
        if self._closed:
            return None
        # Already on FastIO's dedicated worker. Never enqueue behind depth/OI.
        if not self._maint_sem.acquire(blocking=False):
            with self._lock:
                if not self._closed:
                    self._metrics['queue_full'] += 1
            return None
        try:
            return self._get(ex, path, params, weight, deadline_mono,
                             slots=self._maint_slots, direct=True, req_lane='maint')
        finally:
            self._maint_sem.release()

    def get_warm(self, ex, path, params=None, *, weight=1, deadline_mono, cancelled=None):
        if self._closed or (cancelled and cancelled()):
            return None
        # 运行在 FastIO 独立后台预热线程上，绝不与热路径 prepare 争抢槽位和线程。
        if not self._warm_sem.acquire(blocking=False):
            with self._lock:
                if not self._closed:
                    self._metrics['queue_full'] += 1
            return None
        try:
            return self._get(ex, path, params, weight, deadline_mono,
                             slots=self._warm_slots, direct=True, cancelled=cancelled, req_lane='warm')
        finally:
            self._warm_sem.release()

    def _get(self, ex, path, params, weight, deadline_mono, *, slots, direct=False,
             pool=None, permits=None, worker_lane='hot', cancelled=None, req_lane='hot'):
        if ex not in self._slots or self._closed or (cancelled and cancelled()) or not math.isfinite(weight) or weight <= 0:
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

        args = (ex, slots[ex], url, weight, deadline_mono, fail, cancelled)
        reason_box = [None]
        self._local.last_fail_reason = None
        try:
            self._remaining(deadline_mono)
            if direct or getattr(self._local, 'lane', None) == worker_lane:
                data = self._request(*args, reason_box=reason_box, req_lane=req_lane)
                self._local.last_fail_reason = reason_box[0]
                return data
            def queued_request():
                # A timed-out waiter leaves its queue permit with the worker.
                with self._lock:
                    if failed:
                        return None
                return self._request(*args, reason_box=reason_box, req_lane=req_lane)

            future = self._submit_to(pool or self.pool, permits or self._pending_sem, queued_request)
            if future is None:
                fail()
                return None
            data = future.result(timeout=self._remaining(deadline_mono))
            self._local.last_fail_reason = reason_box[0]
            self._remaining(deadline_mono)
            return data
        except (CancelledError, RuntimeError, TimeoutError):
            # Queued work retains its permit until a worker checks the deadline.
            self._local.last_fail_reason = reason_box[0]
            fail()
            return None

    def _admit_with_lane_budget(self, ex, slot, budget, weight, deadline, fail, cancelled, reason_box, req_lane):
        """S7 单桶共享 + 后台保留水位让路 + 前台可取消有界等待与退票；速率/突发上限与基线完全一致。"""
        is_bg = req_lane in ('warm', 'ticker')
        if is_bg:
            probe = self._has_pending_fg
            if callable(probe):
                try:
                    if probe():
                        self._lane_count(warm_yielded=1)
                        record_fast_path('s7_fast_io_lane', 'bg_yield_pending_fg')
                        if reason_box is not None:
                            reason_box[0] = 'warm_yielded'
                        return False
                except Exception:
                    pass
            floor = min(_BG_RESERVE_FLOOR.get(ex, 2.5), budget.rate)
            with budget.lock:
                now = self._mono()
                if now < max(budget.rate_limited_until, slot.blocked_until):
                    self._count(circuit_open=1)
                    if reason_box is not None:
                        reason_box[0] = 'circuit_open'
                    return False
                budget.refill(now)
                if budget.tokens - weight < floor:
                    self._lane_count(warm_yielded=1)
                    record_fast_path('s7_fast_io_lane', 'bg_yield_floor')
                    if reason_box is not None:
                        reason_box[0] = 'warm_yielded'
                    return False
                budget.tokens -= weight
                record_fast_path('s7_fast_io_lane', 'bg_admit')
                return True

        # 前台泳道（hot / cold / maint）：有界预扣等待，锁外/Condition 分段可取消，中止立即退票。
        release_at = None
        with budget.lock:
            now = self._mono()
            if now < max(budget.rate_limited_until, slot.blocked_until):
                self._count(circuit_open=1)
                if reason_box is not None:
                    reason_box[0] = 'circuit_open'
                return False
            budget.refill(now)
            if budget.tokens >= weight:
                budget.tokens -= weight
                record_fast_path('s7_fast_io_lane', 'fg_immediate')
                return True
            max_wait = (
                min(0.12, deadline - now - 0.18)
                if req_lane == 'hot'
                else min(0.28, deadline - now - 0.22)
            )
            deficit = weight - budget.tokens
            wait_s = deficit / budget.rate
            if max_wait <= 0 or wait_s > max_wait or (budget.tokens - weight) < (-max_wait * budget.rate - 1e-12):
                self._count(rate_limited=1)
                record_fast_path('s7_fast_io_lane', 'fg_over_budget')
                if reason_box is not None:
                    reason_box[0] = 'rate_limited'
                return False
            budget.tokens -= weight
            release_at = now + wait_s
            self._lane_count(fg_waited=1)
            record_fast_path('s7_fast_io_lane', f'fg_wait.{req_lane}')

            # 若无外部注入 wait_fn，使用 Condition.wait（释放 budget.lock 并支持 429/shutdown <1ms 唤醒）
            if self._wait_fn is None:
                wall_abort = time.monotonic() + wait_s + 0.05
                while True:
                    now = self._mono()
                    if self._closed or (cancelled and cancelled()) or now >= deadline:
                        budget.refill(now)
                        budget.tokens = min(budget.rate, budget.tokens + weight)
                        self._lane_count(fg_wait_refunded=1)
                        record_fast_path('s7_fast_io_lane', 'fg_wait_refunded')
                        fail()
                        return False
                    if now < max(budget.rate_limited_until, slot.blocked_until):
                        budget.refill(now)
                        budget.tokens = min(budget.rate, budget.tokens + weight)
                        self._lane_count(fg_wait_refunded=1)
                        record_fast_path('s7_fast_io_lane', 'fg_wait_refunded_429')
                        self._count(circuit_open=1)
                        if reason_box is not None:
                            reason_box[0] = 'circuit_open'
                        return False
                    rem = release_at - now
                    if rem <= 0:
                        return True
                    wall_rem = wall_abort - time.monotonic()
                    if wall_rem <= 0:
                        # 兜底防冻结/静态假时钟活锁：超过有界等待墙钟上界仍未到点则立即退票并按限流返回
                        budget.refill(now)
                        budget.tokens = min(budget.rate, budget.tokens + weight)
                        self._lane_count(fg_wait_refunded=1)
                        record_fast_path('s7_fast_io_lane', 'fg_wait_wall_abort_refunded')
                        self._count(rate_limited=1)
                        if reason_box is not None:
                            reason_box[0] = 'rate_limited'
                        return False
                    budget.cond.wait(timeout=min(_FG_WAIT_STEP_S, rem, wall_rem))

        # 自定义 wait_fn 路径（用于伪时钟长时仿真，锁外等待，每步回锁复检与退票）
        while True:
            with budget.lock:
                now = self._mono()
                if self._closed or (cancelled and cancelled()) or now >= deadline:
                    budget.refill(now)
                    budget.tokens = min(budget.rate, budget.tokens + weight)
                    self._lane_count(fg_wait_refunded=1)
                    record_fast_path('s7_fast_io_lane', 'fg_wait_refunded')
                    fail()
                    return False
                if now < max(budget.rate_limited_until, slot.blocked_until):
                    budget.refill(now)
                    budget.tokens = min(budget.rate, budget.tokens + weight)
                    self._lane_count(fg_wait_refunded=1)
                    record_fast_path('s7_fast_io_lane', 'fg_wait_refunded_429')
                    self._count(circuit_open=1)
                    if reason_box is not None:
                        reason_box[0] = 'circuit_open'
                    return False
                rem = release_at - now
                if rem <= 0:
                    return True
            self._wait_fn(min(_FG_WAIT_STEP_S, rem))

    def _request(self, ex, slot, url, weight, deadline, fail, cancelled=None, *, reason_box=None, req_lane='hot'):
        left = deadline - self._mono()
        if left <= 0 or not slot.lock.acquire(timeout=left):
            fail()
            return None
        budget = slot.budget
        try:
            now = self._mono()
            if self._closed or now >= deadline or (cancelled and cancelled()):
                fail()
                return None
            for attempt in range(2):
                if self._closed or (cancelled and cancelled()) or self._mono() >= deadline:
                    fail()
                    return None
                if fast_io_lane_budget_enabled():
                    if not self._admit_with_lane_budget(
                        ex, slot, budget, weight, deadline, fail, cancelled, reason_box, req_lane
                    ):
                        return None
                else:
                    with budget.lock:
                        now = self._mono()
                        if now < max(budget.rate_limited_until, slot.blocked_until):
                            self._count(circuit_open=1)
                            if reason_box is not None:
                                reason_box[0] = 'circuit_open'
                            return None
                        if not budget.admit(now, weight):
                            self._count(rate_limited=1)
                            if reason_box is not None:
                                reason_box[0] = 'rate_limited'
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
                    if attempt or not reused or self._closed or (cancelled and cancelled()) or self._mono() >= deadline:
                        raise
            self._count(bytes_read=len(body))
            if status == 429 or (status == 418 and self._handle_418_as_rate_limit):
                self._count(rate_limited=1)
                if reason_box is not None:
                    reason_box[0] = 'rate_limited'
                headers = headers or {}
                retry = _parse_retry_after_seconds(
                    {'Retry-After': headers.get('Retry-After', headers.get('retry-after'))}, self._clock())
                default_wait = 60. if status == 418 else 5.
                wait_s = min(60., retry or default_wait)
                with budget.lock:
                    budget.rate_limited_until = max(budget.rate_limited_until, self._mono() + wait_s)
                    budget.cond.notify_all()
                cb = self._on_rate_limit
                if callable(cb):
                    try:
                        cb(ex, wait_s, status)
                    except Exception:
                        pass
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
            # 补偿释放锁前与 close() 并发交错的断连窗口，确保至少一方断开连接。
            if self._closed and slot.lock.acquire(blocking=False):
                try:
                    slot.disconnect()
                finally:
                    slot.lock.release()

    def begin_close(self):
        with self._lock:
            self._closed = True
        for slot in self._slots.values():
            with slot.budget.lock:
                slot.budget.cond.notify_all()
        self.pool.shutdown(wait=False, cancel_futures=True)
        if self._ticker_pool is not None:
            self._ticker_pool.shutdown(wait=False, cancel_futures=True)

    def _disconnect_all_slots(self):
        for slot in (*self._slots.values(), *self._maint_slots.values(),
                     *self._cold_slots.values(), *self._warm_slots.values(),
                     *self._ticker_slots.values()):
            if slot.lock.acquire(blocking=False):
                try:
                    slot.disconnect()
                finally:
                    slot.lock.release()

    def close(self, timeout=None):
        self.begin_close()
        deadline = None if timeout is None else time.monotonic() + max(0., timeout)
        stopped = _join_pool_threads(self.pool, deadline)
        if self._ticker_pool is not None:
            stopped = _join_pool_threads(self._ticker_pool, deadline) and stopped
        self._disconnect_all_slots()
        return stopped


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
    rate_limited: bool = False


class FastIO:
    def __init__(self, market, transport=None, *, opener=None, transport_fn=None,
                 max_workers=6, max_pending=8, mono=None, enable_ticker_pool=True,
                 rate_overrides=None, on_rate_limit=None, has_pending_fg=None):
        self.market = market
        self.transport = transport or LiteTransport(
            opener, transport_fn=transport_fn,
            mono=time.monotonic if mono is None else mono,
            max_workers=max_workers, max_pending=max_pending,
            enable_ticker_pool=enable_ticker_pool,
            rate_overrides=rate_overrides,
            on_rate_limit=on_rate_limit,
            has_pending_fg=has_pending_fg,
        )
        self._pool = (self.transport.pool if isinstance(self.transport, LiteTransport)
                      else ThreadPoolExecutor(max_workers=2, thread_name_prefix='exec-fast'))
        self._mono = mono
        self._lock = threading.Lock()
        self._closed = False
        self._warm_gen = 0
        self._waiters = set()
        self._warm_waiters = set()
        self._waiter_lock = threading.Lock()
        self._future_waiters = {}
        self._flights = {}
        self._oi = OrderedDict()
        self._oi_source_at = {}
        self._oi_valid_keys = None
        self._submit = self.transport.submit if isinstance(self.transport, LiteTransport) else self._pool.submit
        self._maint_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='exec-w7-maint')
        self._maint_sem = threading.BoundedSemaphore(8)
        self._warm_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='exec-w7-warm')
        self._warm_sem = threading.BoundedSemaphore(8)
        self._fee_slot = _Budget(6)
        self._fee_flights = {}
        self._fee_metrics = dict(fee_refresh_ok=0, fee_refresh_failed=0)
        self._io_metrics = dict(prepare_expired=0, prepare_cold_incomplete=0,
                                prepare_book_failed=0, warm_queue_full=0,
                                prepare_peer_pruned=0, prepare_leg_exch_stale=0)
        self._flight_rl_local = threading.local()

    def _now_mono(self):
        return time.monotonic() if self._mono is None else self._mono()

    def _publish_deadline(self, deadline):
        if self._mono is None:
            return deadline
        rem = deadline - self._now_mono()
        if not math.isfinite(rem) or rem <= 0:
            return -1.
        return time.monotonic() + rem

    def current_warm_gen(self):
        with self._lock:
            return self._warm_gen

    def cancel_background_warm(self):
        with self._lock:
            self._warm_gen += 1
            waiters = tuple(self._warm_waiters)
        for ev in waiters:
            ev.set()

    def _flight_cancelled(self, background, warm_gen):
        return self._closed or (background and warm_gen is not None and warm_gen != self._warm_gen)

    def _dispatch_future_done(self, future):
        with self._waiter_lock:
            callbacks = tuple(self._future_waiters.pop(future, ()))
        for cb in callbacks:
            cb(future)

    def _wait_futures(self, futures, deadline, *, warm_gen=None):
        items = tuple(futures)
        if not items:
            aborted = self._closed or (warm_gen is not None and warm_gen != self._warm_gen)
            return set(), set(), aborted
        pending = len(items)
        all_done = threading.Event()
        done_lock = threading.Lock()
        seen = set()

        def on_done(f):
            nonlocal pending
            with done_lock:
                if f in seen:
                    return
                seen.add(f)
                pending -= 1
                if pending == 0:
                    all_done.set()

        # 每个共享 Future 仅注册一次完成回调，退出时注销等待者，避免重复超时累积闭包泄漏。
        registered = []
        to_attach = []
        already_done = []
        with self._waiter_lock:
            for f in items:
                if f.done():
                    already_done.append(f)
                    continue
                bucket = self._future_waiters.get(f)
                if bucket is None:
                    bucket = set()
                    self._future_waiters[f] = bucket
                    to_attach.append(f)
                bucket.add(on_done)
                registered.append(f)
        for f in already_done:
            on_done(f)
        for f in to_attach:
            f.add_done_callback(self._dispatch_future_done)

        with self._lock:
            aborted = self._closed or (warm_gen is not None and warm_gen != self._warm_gen)
            if aborted:
                all_done.set()
            else:
                self._waiters.add(all_done)
                if warm_gen is not None:
                    self._warm_waiters.add(all_done)
        try:
            while not all_done.is_set():
                if self._closed or (warm_gen is not None and warm_gen != self._warm_gen):
                    break
                before = self._now_mono()
                rem = deadline - before
                if not math.isfinite(rem) or rem <= 0:
                    break
                if not all_done.wait(timeout=rem) and self._mono is not None and self._now_mono() <= before:
                    break
        finally:
            with self._lock:
                self._waiters.discard(all_done)
                if warm_gen is not None:
                    self._warm_waiters.discard(all_done)
            with self._waiter_lock:
                for f in registered:
                    bucket = self._future_waiters.get(f)
                    if bucket is not None:
                        bucket.discard(on_done)

        done = {f for f in items if f.done()}
        not_done = set(items) - done
        aborted = self._closed or (warm_gen is not None and warm_gen != self._warm_gen)
        return done, not_done, aborted

    def tickers(self, ex, deadline_mono):
        if ex not in _RATES:
            return None
        weight = 5 if ex == 'binance' else 1
        if isinstance(self.transport, LiteTransport):
            return self.transport.get(ex, BATCH_URLS[ex], None, weight=weight,
                                      deadline_mono=deadline_mono, lane='ticker')
        return self.transport.get(ex, BATCH_URLS[ex], None, weight=weight,
                                  deadline_mono=deadline_mono)

    def _submit_warm(self, fn, *args):
        if self._closed:
            return None
        future = _bounded_submit(self._warm_pool, self._warm_sem, fn, *args)
        if future is None:
            with self._lock:
                if not self._closed:
                    self._io_metrics['warm_queue_full'] += 1
            return None
        if future is _POOL_CLOSED:
            return None
        return future

    def depth20(self, inst, deadline_mono):
        m = inst.market
        url = depth20_url(m)
        if not url:
            return None, None, 'unsupported_exchange'
        if not math.isfinite(deadline_mono) or self._now_mono() >= deadline_mono:
            return None, None, 'timeout'
        try:
            raw = self.transport.get(m.exchange, url, None, weight=2 if m.exchange == 'binance' else 1,
                                     deadline_mono=deadline_mono)
            wall, mono = self.market.clock(), self._now_mono()
            if mono >= deadline_mono:
                return None, None, 'timeout'
            if raw is None:
                if getattr(getattr(self.transport, '_local', None), 'last_fail_reason', None) == 'rate_limited':
                    return None, None, 'fastio_rate_limited'
                return None, None, 'request_failed'
            if not _valid_stamp(mono) or not _valid_stamp(wall):
                return None, None, 'invalid_timestamp'
            book = inst.common_book(parse_execution_book(m, inst.spec, json.loads(raw), wall))
            if self._now_mono() >= deadline_mono:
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
                self._oi_source_at.pop(key, None)
                removed += 1
        return removed

    def prune_oi(self, valid_keys=None, now=None) -> int:
        with self._lock:
            cur = self.market.clock() if now is None else now
            if valid_keys is not None:
                # Also fence late completions from workers on the previous directory.
                self._oi_valid_keys = frozenset(valid_keys)
            return self._prune_oi_locked(cur)

    def cached_oi(self, inst):
        """Detached raw evidence for a later value_open_interests call with real prices."""
        key = inst.market.key
        with self._lock:
            now = self.market.clock()
            entry = self._oi.get(key)
            if entry is None:
                return None
            if not 0 <= now - entry[0] < 120:
                del self._oi[key]
                self._oi_source_at.pop(key, None)
                return None
            self._oi.move_to_end(key)
        try:
            _parse_instrument_oi(inst, entry[1], None, now)
            return deepcopy(entry[1])
        except OI_DATA_ERRORS:
            with self._lock:
                if self._oi.get(key) is entry:
                    del self._oi[key]
                    self._oi_source_at.pop(key, None)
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

    def _prefetch_fee(self, inst, deadline, accounts, cancelled=None, *, background=False):
        if self._closed or (cancelled and cancelled()):
            return False
        if not self.fee_missing(inst, accounts):
            return True
        fees = getattr(accounts, 'fees', None)
        if not callable(fees):
            return False
        key = inst.market.key
        # 手续费单飞区分前后台归属：热路径保持 (id(accounts), key)，后台用独立键且可复用在途热路径。
        hot_key = id(accounts), key
        flight_key = (id(accounts), key, 'warm') if background else hot_key
        with self._lock:
            now = self._now_mono()
            if now >= deadline or self._closed or (cancelled and cancelled()):
                return False
            existing = None
            if background and hot_key in self._fee_flights:
                existing = self._fee_flights[hot_key]
            if existing is None:
                existing = self._fee_flights.get(flight_key)
            if existing is None:
                if not self._fee_slot.admit(now, 1):
                    self._fee_metrics['fee_refresh_failed'] += 1
                    return False
                self._fee_flights[flight_key] = threading.Event()
        if existing is not None:
            while not existing.is_set():
                if self._closed or (cancelled and cancelled()):
                    return False
                rem = deadline - self._now_mono()
                if not math.isfinite(rem) or rem <= 0:
                    return False
                existing.wait(timeout=min(.05, rem))
            return (not self._closed
                    and not (cancelled and cancelled())
                    and not self.fee_missing(inst, accounts))

        ok = False
        try:
            params = inspect.signature(fees).parameters
            options = {'refresh_leverage': False} if 'refresh_leverage' in params else {}
            if self._now_mono() < deadline and not self._closed and not (cancelled and cancelled()):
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

    def _published_funding_fresh(self, inst):
        try:
            now = self.market.clock()
            row, = self.market.phase3_funding([inst], now, cache_only=True)
        except Exception:
            return False
        if not isinstance(row, Mapping):
            return False
        captured_at = row.get('captured_at')
        history_at = row.get('history_captured_at')
        next_at = row.get('next')
        return (bool(row.get('history_ok'))
                and _valid_stamp(captured_at) and 0 <= now - captured_at < LIVE_FUNDING_TTL
                and _valid_stamp(history_at) and 0 <= now - history_at < LIVE_FUNDING_TTL
                and _valid_stamp(next_at) and now < next_at - 5)

    def _funding_reads(self, inst, deadline, force_refresh, get, cancelled=None):
        m = inst.market
        if not depth20_url(m) or self._now_mono() >= deadline or (cancelled and cancelled()):
            return None

        def fetch(ex, url):
            if self._now_mono() >= deadline or (cancelled and cancelled()):
                raise TimeoutError
            raw = get(ex, url, None, weight=1, deadline_mono=deadline)
            if cancelled and cancelled():
                raise TimeoutError
            if raw is None:
                if getattr(getattr(self.transport, '_local', None), 'last_fail_reason', None) == 'rate_limited':
                    rl_flag = getattr(self._flight_rl_local, 'flag', None)
                    if rl_flag is not None:
                        rl_flag[0] = True
                raise OSError('cold_request_failed')
            data = json.loads(raw)
            check_response(ex, data)
            return data

        reads = ColdReads(self.market, m.key, fetch, force_refresh=force_refresh)
        reads.phase3_funding([inst], self.market.clock())
        return reads

    def _funding_only(self, inst, deadline, force_refresh):
        if self._closed:
            return False
        get = getattr(self.transport, 'get_maint', None) or self.transport.get
        reads = self._funding_reads(inst, deadline, force_refresh, get, lambda: self._closed)
        return reads is not None and not self._closed and reads.publish(inst, self._publish_deadline(deadline))

    def _refresh_one(self, inst, deadline, accounts, force_refresh=False, background=False, warm_gen=None):
        cancelled = lambda: self._flight_cancelled(background, warm_gen)
        if cancelled():
            return False
        m = inst.market
        if background:
            if isinstance(self.transport, LiteTransport):
                def get(ex, path, params=None, *, weight=1, deadline_mono):
                    return self.transport.get_warm(ex, path, params, weight=weight,
                                                   deadline_mono=deadline_mono, cancelled=cancelled)
            else:
                get = getattr(self.transport, 'get_warm', None) or self.transport.get
        elif isinstance(self.transport, LiteTransport):
            def get(ex, path, params=None, *, weight=1, deadline_mono):
                return self.transport.get(ex, path, params, weight=weight,
                                          deadline_mono=deadline_mono, lane='cold')
        else:
            get = self.transport.get
        reads = self._funding_reads(inst, deadline, force_refresh, get, cancelled)
        if reads is None or cancelled():
            return False
        raw = self.cached_oi(inst)
        fetched_at = None
        if raw is None:
            raw, = reads.open_interest_payloads([inst], timeout=deadline - self._now_mono())
            if not raw or self._now_mono() >= deadline or cancelled():
                return False
            fetched_at = self.market.clock()
        if accounts is not None and self._now_mono() < deadline and not cancelled():
            self._prefetch_fee(inst, deadline, accounts, cancelled=cancelled, background=background)
        if m.exchange == 'bitget' and accounts is not None and not cancelled():
            prewarm = getattr(accounts, 'prewarm_bitget_settings', None)
            if callable(prewarm) and self._now_mono() < deadline and not cancelled():
                prewarm(inst.symbol)
        if cancelled():
            return False
        oi_source_at = None
        if fetched_at is None:
            if self.cached_oi(inst) is None:
                return False
        else:
            parsed_oi = _parse_instrument_oi(inst, raw, None, self.market.clock())
            if isinstance(parsed_oi, Mapping) and _valid_stamp(parsed_oi.get('at')):
                oi_source_at = float(parsed_oi['at'])
        if cancelled():
            return False
        try:
            published = reads.publish(inst, self._publish_deadline(deadline))
        except ValueError as exc:
            if str(exc) != 'funding_unavailable':
                raise
            published = False
        if not published:
            # 普通前台刷新仅因并发版本推进失败（含本地快照在等 OI 期间过期）时，严格复核已发布资费有效性；
            # 强刷、后台预热或已发布资费不满足准入条件时仍严格失败。
            with self.market._funding_lock:
                cur_ver = self.market._funding_versions.get(m.key, 0)
            if (force_refresh or background or cancelled()
                    or self._now_mono() >= deadline
                    or cur_ver == reads.version
                    or not self._published_funding_fresh(inst)):
                return False
        if fetched_at is not None:
            with self._lock:
                if cancelled():
                    return False
                now = self.market.clock()
                self._prune_oi_locked(now)
                if (not 0 <= now - fetched_at < 120
                        or self._oi_valid_keys is not None and m.key not in self._oi_valid_keys):
                    return False
                existing = self._oi.get(m.key)
                existing_src = self._oi_source_at.get(m.key)
                newer_source = (existing_src is None or oi_source_at is None
                                or oi_source_at >= existing_src)
                if (existing is None or fetched_at >= existing[0]) and newer_source:
                    self._oi[m.key] = (fetched_at, raw)
                    if oi_source_at is not None:
                        self._oi_source_at[m.key] = oi_source_at
                    else:
                        self._oi_source_at.pop(m.key, None)
                    self._oi.move_to_end(m.key)
                    while len(self._oi) > _MAX_OI_ENTRIES:
                        old_k, _ = self._oi.popitem(last=False)
                        self._oi_source_at.pop(old_k, None)
        return True

    def _flight(self, inst, deadline, accounts, force_refresh=False, *, background=False, warm_gen=None):
        hot_key = inst.market.key, force_refresh, False, None
        placeholder = Future()
        with self._lock:
            if self._closed:
                placeholder.set_result(False)
                return placeholder
            if background:
                if warm_gen is None:
                    warm_gen = self._warm_gen
                elif warm_gen != self._warm_gen:
                    placeholder.set_result(False)
                    return placeholder
                # 若热路径已在途，后台预热可直接复用，但热路径绝不等待阻塞中的后台预热。
                if hot_key in self._flights:
                    existing, existing_owner = self._flights[hot_key]
                    if accounts is None or accounts is existing_owner:
                        return existing
                key = inst.market.key, force_refresh, True, warm_gen
            else:
                warm_gen = None
                key = hot_key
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
            rl_flag = [False]
            prev_flag = getattr(self._flight_rl_local, 'flag', None)
            self._flight_rl_local.flag = rl_flag
            try:
                if background:
                    result = bool(self._refresh_one(inst, deadline, accounts, force_refresh, True, warm_gen))
                else:
                    result = bool(self._refresh_one(inst, deadline, accounts, force_refresh))
            finally:
                self._flight_rl_local.flag = prev_flag
                if rl_flag[0]:
                    placeholder._fastio_rate_limited = True
                finish(result)

        def completed(done):
            if done.cancelled() or done.exception() is not None:
                finish(False)

        submit = self._submit_warm if background else self._submit
        # shutdown(cancel_futures=True) can invoke completed under the pool lock.
        try:
            submitted = submit(run)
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

    def refresh_cold(self, insts, *, deadline_mono=None, accounts=None, force_refresh=False,
                     background=False, warm_gen=None):
        deadline = self._now_mono() + 3 if deadline_mono is None else deadline_mono
        unique = {i.market.key: i for i in insts}
        if not math.isfinite(deadline) or self._now_mono() >= deadline:
            return dict.fromkeys(unique, False)
        if background:
            with self._lock:
                if self._closed:
                    return dict.fromkeys(unique, False)
                if warm_gen is None:
                    warm_gen = self._warm_gen
                elif warm_gen != self._warm_gen:
                    return dict.fromkeys(unique, False)
        else:
            warm_gen = None
        jobs = {key: self._flight(i, deadline, accounts, force_refresh,
                                  background=background, warm_gen=warm_gen)
                for key, i in unique.items()}
        done, _, _ = self._wait_futures(jobs.values(), deadline, warm_gen=warm_gen)
        return self._cold_results(jobs, done)

    def _refresh_only(self, insts, deadline_mono, submit, fn, arg):
        deadline = self._now_mono() + 3 if deadline_mono is None else deadline_mono
        unique = {i.market.key: i for i in insts}
        results = dict.fromkeys(unique, False)
        if not math.isfinite(deadline) or self._now_mono() >= deadline:
            return results
        jobs = {}
        for key, inst in unique.items():
            future = submit(fn, inst, deadline, arg)
            if future is not None:
                jobs[key] = future
        done, _, _ = self._wait_futures(jobs.values(), deadline)
        results.update(self._cold_results(jobs, done))
        return results

    def refresh_funding_only(self, insts, *, deadline_mono=None, force_refresh=True) -> dict[str, bool]:
        def submit(fn, *args):
            res = _bounded_submit(self._maint_pool, self._maint_sem, fn, *args)
            return None if res is _POOL_CLOSED else res

        return self._refresh_only(insts, deadline_mono, submit, self._funding_only, force_refresh)

    def refresh_fees_only(self, insts, accounts, *, deadline_mono=None) -> dict[str, bool]:
        return self._refresh_only(insts, deadline_mono, self._submit, self._prefetch_fee, accounts)

    def prepare(self, hint_legs, peer_insts, *, ws_peer_books=None, need_cold_insts=(),
                deadline_mono=None, accounts=None, mapping_at=None, mapping_rev=None):
        start = self._now_mono()
        deadline = start + .40 if deadline_mono is None else deadline_mono
        if not math.isfinite(deadline):
            deadline = start
        legs = tuple(replace(i) for i in hint_legs)
        if len(legs) != 2:
            raise ValueError('two_legs_required')
        books, monos = [None, None], [None, None]
        peers, sources, stamps, errors = {}, {}, {}, {}
        jobs, tokens, peer_instruments = {}, {}, {}

        # Stage 1：若存在冷拉合约，先完成资费/OI/费率预热，成功后再拉取全新 depth20 盘口，
        # 避免盘口在等待 300–800ms 冷拉期间提前老化触发 book_stale，同时冷拉失败时省去无效盘口请求。
        unique = {i.market.key: i for i in need_cold_insts}
        cold = {}
        cold_done = set()
        status = {}
        closed_abort = self._closed
        stage1_expired = False
        fee_short_circuit = False
        had_rate_limited = False
        if unique:
            cold = {key: self._flight(i, deadline, accounts) for key, i in unique.items()
                    if not self._closed and self._now_mono() < deadline}
            cold_done, cold_not_done, cold_closed = self._wait_futures(cold.values(), deadline)
            status = self._cold_results(cold, cold_done)
            for key, ok in status.items():
                if not ok:
                    f_cold = cold[key]
                    if f_cold not in cold_done:
                        errors['cold:' + key] = 'closed' if cold_closed else 'timeout'
                    elif getattr(f_cold, '_fastio_rate_limited', False):
                        had_rate_limited = True
                        errors['cold:' + key] = 'fastio_rate_limited'
                    else:
                        errors['cold:' + key] = 'cold_unavailable'
            closed_abort = cold_closed or self._closed
            stage1_expired = (not closed_abort) and (self._now_mono() >= deadline or bool(cold_not_done))
            if accounts is not None and not closed_abort and not stage1_expired:
                # 前台冷拉完成后复核全部开仓腿必需手续费，任一缺失/失效直接短路省去无效 depth20。
                for inst in legs:
                    key = inst.market.key
                    if self.fee_missing(inst, accounts):
                        if key in status:
                            status[key] = False
                        errors['cold:' + key] = 'fee_unavailable'
                        fee_short_circuit = True
            stage1_ok = (not closed_abort and not stage1_expired and not fee_short_circuit
                         and len(status) == len(unique) and all(status.values()))
        else:
            stage1_ok = not closed_abort and self._now_mono() < deadline
            stage1_expired = (not closed_abort) and not stage1_ok

        def submit_depth(pos, inst):
            if self._closed:
                errors[inst.market.key] = 'closed'
                return
            if self._now_mono() >= deadline:
                errors[inst.market.key] = 'timeout'
                return
            future = self._submit(self.depth20, inst, deadline)
            if future is None:
                errors[inst.market.key] = 'closed' if self._closed else 'queue_full'
            else:
                jobs[future] = pos, inst

        depth_not_done = set()
        depth_closed = closed_abort
        if stage1_ok:
            for pos, inst in enumerate(legs):
                submit_depth(pos, inst)
            wall_stage2, mono_stage2 = self.market.clock(), self._now_mono()
            for inst in peer_insts:
                if self._closed or self._now_mono() >= deadline:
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
                        exch_ws = book.received_at if book.exchange_at is None else book.exchange_at
                        # 同步校验墙钟与（存在真实 received_mono 时的）单调钟，防止系统墙钟回拨掩盖老化 WS 旁观。
                        has_real_mono = isinstance(meta, Mapping) and _valid_stamp(meta.get('received_mono'))
                        ws_mono_fresh = (
                            not has_real_mono
                            or (_valid_stamp(stamp) and 0.0 <= mono_stage2 - stamp <= _WS_PEER_REUSE_MAX_AGE_S)
                        )
                        ws_still_fresh = (
                            _valid_stamp(exch_ws)
                            and 0.0 <= wall_stage2 - book.received_at <= _WS_PEER_REUSE_MAX_AGE_S
                            and 0.0 <= wall_stage2 - exch_ws <= _WS_PEER_REUSE_MAX_AGE_S
                            and ws_mono_fresh
                        )
                        if ws_still_fresh:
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
            done, depth_not_done, depth_closed = self._wait_futures(jobs, deadline)
            for future, (pos, inst) in jobs.items():
                if future not in done:
                    errors[inst.market.key] = 'closed' if depth_closed else 'timeout'
                    continue
                if future.cancelled() or future.exception():
                    errors[inst.market.key] = 'closed' if depth_closed and future.cancelled() else 'request_failed'
                    continue
                book, stamp, error = future.result()
                if book is None:
                    errors[inst.market.key] = error
                    if error == 'fastio_rate_limited':
                        had_rate_limited = True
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

        # 先做旁观盘口剔除与开仓腿诊断，最后统一采时并在锁内判定最终超时/关闭状态，消除构包窗口漂移。
        pruned_peers = 0
        leg_exch_stale = 0
        if not stage1_expired and not depth_not_done and not closed_abort and not depth_closed and not self._closed:
            wall_now, mono_now = self.market.clock(), self._now_mono()
            for ex in tuple(peers):
                b = peers[ex]
                exch = b.received_at if b.exchange_at is None else b.exchange_at
                wall_ok = (
                    _valid_stamp(b.received_at) and _valid_stamp(exch)
                    and 0.0 <= wall_now - b.received_at <= _PEER_FRESH_MAX_AGE_S
                    and 0.0 <= wall_now - exch <= _PEER_FRESH_MAX_AGE_S
                )
                mono_ok = True
                if sources.get(ex) == 'rest':
                    s = stamps.get(ex)
                    mono_ok = _valid_stamp(s) and 0.0 <= mono_now - s <= _PEER_FRESH_MAX_AGE_S
                elif sources.get(ex) == 'ws':
                    tok = tokens.get(ex)
                    if isinstance(tok, Mapping) and _valid_stamp(tok.get('received_mono')):
                        s = stamps.get(ex)
                        mono_ok = _valid_stamp(s) and 0.0 <= mono_now - s <= _PEER_FRESH_MAX_AGE_S
                if not (wall_ok and mono_ok):
                    inst_p = peer_instruments.pop(ex, None)
                    peers.pop(ex, None)
                    sources.pop(ex, None)
                    stamps.pop(ex, None)
                    tokens.pop(ex, None)
                    if inst_p is not None:
                        errors[inst_p.market.key] = 'peer_book_stale'
                    pruned_peers += 1
            if all(b is not None for b in books):
                for b in books:
                    exch = b.received_at if b.exchange_at is None else b.exchange_at
                    if not (_valid_stamp(exch) and 0.0 <= wall_now - exch <= 1.0):
                        leg_exch_stale = 1
                        break

        with self._lock:
            finished = self._now_mono()
            closed_abort = closed_abort or depth_closed or self._closed
            expired = (not closed_abort) and (stage1_expired or finished >= deadline or bool(depth_not_done))
            cold_ok = (not expired and not closed_abort and not fee_short_circuit
                       and len(status) == len(unique) and all(status.values()))
            if not closed_abort:
                if expired:
                    self._io_metrics['prepare_expired'] += 1
                else:
                    if pruned_peers:
                        self._io_metrics['prepare_peer_pruned'] += pruned_peers
                    if leg_exch_stale:
                        self._io_metrics['prepare_leg_exch_stale'] += leg_exch_stale
                    if not cold_ok:
                        self._io_metrics['prepare_cold_incomplete'] += 1
                    if stage1_ok and any(b is None for b in books):
                        self._io_metrics['prepare_book_failed'] += 1

        if expired or closed_abort:
            if expired:
                errors.update({i.market.key: 'timeout' for i in legs})
                # 仅对未提交或未完成的冷拉补标 timeout，保留已完成冷拉的成功或明确失败归因。
                for key in unique:
                    if key not in cold or cold[key] not in cold_done:
                        errors.setdefault('cold:' + key, 'timeout')
            else:
                errors.update({i.market.key: 'closed' for i in legs if i.market.key not in errors})
                for key in unique:
                    if key not in cold or cold[key] not in cold_done:
                        errors.setdefault('cold:' + key, 'closed')
            books, monos = [None, None], [None, None]
            peers, sources, stamps, tokens = {}, {}, {}, {}
            peer_instruments.clear()
        return FastBundle(tuple(books), tuple(b.received_at if b else None for b in books), tuple(monos),
                          MappingProxyType(peers), MappingProxyType(sources), MappingProxyType(stamps),
                          cold_ok, (finished - start) * 1000, MappingProxyType(errors),
                          leg_instruments=legs, mapping_at=mapping_at, mapping_rev=mapping_rev, peer_tokens=MappingProxyType(tokens),
                          peer_instruments=MappingProxyType(peer_instruments), rate_limited=had_rate_limited)

    def set_rate_limit_hook(self, callback):
        if isinstance(self.transport, LiteTransport):
            self.transport.set_rate_limit_hook(callback)

    def apply_external_rate_limit(self, ex, retry_after_s, *, until_mono=None):
        if isinstance(self.transport, LiteTransport):
            return self.transport.apply_external_rate_limit(ex, retry_after_s, until_mono=until_mono)
        return False

    def lane_metrics(self):
        if isinstance(self.transport, LiteTransport):
            return self.transport.lane_metrics()
        return {}

    def snapshot_metrics(self):
        with self._lock:
            return dict(self.transport.snapshot_metrics(), **self._fee_metrics, **self._io_metrics)

    def begin_close(self):
        # 第一阶段关闭：同步标记两层关闭状态、唤醒等待者并取消全部线程池排队任务。
        if isinstance(self.transport, LiteTransport):
            with self.transport._lock:
                self.transport._closed = True
        with self._lock:
            self._closed = True
            self._warm_gen += 1
            waiters = tuple(self._waiters)
        for ev in waiters:
            ev.set()
        self._maint_pool.shutdown(wait=False, cancel_futures=True)
        self._warm_pool.shutdown(wait=False, cancel_futures=True)
        if isinstance(self.transport, LiteTransport):
            self.transport.begin_close()
        else:
            self._pool.shutdown(wait=False, cancel_futures=True)

    def close(self, timeout=None):
        self.begin_close()
        if not isinstance(self.transport, LiteTransport):
            self.transport.close()
        deadline = None if timeout is None else time.monotonic() + max(0., timeout)
        stopped = _join_pool_threads(self._maint_pool, deadline)
        stopped = _join_pool_threads(self._warm_pool, deadline) and stopped
        if isinstance(self.transport, LiteTransport):
            stopped = _join_pool_threads(self.transport.pool, deadline) and stopped
            if self.transport._ticker_pool is not None:
                stopped = _join_pool_threads(self.transport._ticker_pool, deadline) and stopped
            self.transport._disconnect_all_slots()
        else:
            stopped = _join_pool_threads(self._pool, deadline) and stopped
        return stopped
