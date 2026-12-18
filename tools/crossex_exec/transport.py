"""私有签名请求、限频和独占借用的 HTTP/1.1 连接池。"""
import base64
import hashlib
import hmac
import http.client
import io
import json
import os
import re
import selectors
import socket
import ssl
import sys
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit
from tools.fill_sim.network import DNS_RESOLVER, DeadlineSocket, connect_addresses, remaining_timeout
from ._parse import ioc_send_shrink_enabled, shared_public_ssl_context, stage3d_perf_fast_path_enabled
from .security import REDACTOR


class AdmitWaitCollector:
    """线程安全的限频等待耗时脱敏聚合器（仅记录 venue:group 与毫秒数）。"""
    def __init__(self):
        self._lock = threading.Lock()
        self._waits_ms = defaultdict(float)

    def add(self, venue, group, wait_ms):
        key = f'{venue}:{group}'
        with self._lock:
            self._waits_ms[key] += max(0.0, float(wait_ms))

    def snapshot(self):
        with self._lock:
            return {k: round(v, 2) for k, v in sorted(self._waits_ms.items())}


_ADMIT_WAIT_TLS = threading.local()


def get_admit_wait_collector():
    return getattr(_ADMIT_WAIT_TLS, 'collector', None)


def set_admit_wait_collector(collector):
    previous = getattr(_ADMIT_WAIT_TLS, 'collector', None)
    _ADMIT_WAIT_TLS.collector = collector
    return previous


@contextmanager
def collect_admit_wait(collector):
    previous = set_admit_wait_collector(collector)
    try:
        yield collector
    finally:
        set_admit_wait_collector(previous)


def gate_sign(secret, method, path, query, body, timestamp):
    pre = '\n'.join((method.upper(), path, query, hashlib.sha512(body.encode()).hexdigest(), str(timestamp)))
    return hmac.new(secret.encode(), pre.encode(), hashlib.sha512).hexdigest()


def bitget_sign(secret, method, path, query, body, timestamp):
    pre = str(timestamp) + method.upper() + path + ('?' + query if query else '') + body
    return base64.b64encode(hmac.new(secret.encode(), pre.encode(), hashlib.sha256).digest()).decode()


_VENUE_REJECT_CODE_ALLOWLIST = frozenset(('-5018',))


def _extract_codes_from_json_pairs(raw_json, *, top_keys, depth=0):
    """解析 JSON 对象并保留全部重复键（含多层嵌套对象与嵌套 JSON 字符串），杜绝前置白名单拒单码被覆盖。"""
    if depth > 4:
        return None
    class _Obj(list):
        pass
    try:
        loaded = json.loads(raw_json, object_pairs_hook=_Obj)
    except Exception:
        return None
    def _scan(obj, keys, d):
        if d > 4 or not isinstance(obj, _Obj):
            return None
        for k, v in obj:
            if k not in keys:
                continue
            if type(v) in (int, str) and str(v).strip() in _VENUE_REJECT_CODE_ALLOWLIST:
                return str(v).strip()
            if isinstance(v, _Obj):
                hit = _scan(v, ('code', 'label', 'message', 'reason', 'msg', 'error', 'data'), d + 1)
                if hit is not None:
                    return hit
            elif isinstance(v, str):
                text = v.strip()
                if text.startswith('{') and len(text) <= 4096:
                    hit = _extract_codes_from_json_pairs(
                        text, top_keys=('code', 'label', 'message', 'reason', 'msg', 'error', 'data'), depth=d + 1,
                    )
                    if hit is not None:
                        return hit
        return None
    return _scan(loaded, top_keys, depth)


def _match_allowlisted_reject_value(raw, depth=0):
    if depth > 4:
        return None
    if type(raw) is int and str(raw) in _VENUE_REJECT_CODE_ALLOWLIST:
        return str(raw)
    if isinstance(raw, dict):
        for k in ('code', 'label', 'message', 'reason', 'msg', 'error', 'data'):
            if k in raw:
                hit = _match_allowlisted_reject_value(raw[k], depth + 1)
                if hit is not None:
                    return hit
    elif isinstance(raw, str):
        text = raw.strip()
        if text in _VENUE_REJECT_CODE_ALLOWLIST:
            return text
        if text.startswith('{') and len(text) <= 4096:
            return _extract_codes_from_json_pairs(
                text, top_keys=('code', 'label', 'message', 'reason', 'msg', 'error', 'data'), depth=depth + 1,
            )
    return None


def _extract_allowlisted_venue_reject_code(data, code, gateway_code, *, raw_body=None):
    """仅从已公开错误码白名单提取同步下单上游拒单码（保留重复键检查，绝不保留任意交易所消息正文）。"""
    for cand in (code, gateway_code):
        if isinstance(cand, str) and cand in _VENUE_REJECT_CODE_ALLOWLIST:
            return cand
    if raw_body:
        hit = _extract_codes_from_json_pairs(raw_body, top_keys=('code', 'label', 'message', 'reason', 'msg'))
        if hit is not None:
            return hit
    if not isinstance(data, dict):
        return None
    for field in ('message', 'reason', 'msg'):
        hit = _match_allowlisted_reject_value(data.get(field))
        if hit is not None:
            return hit
    return None


class APIError(Exception):
    def __init__(self, kind='unknown', *, http_status=None, api_code=None, venue_reject_code=None):
        # Never retain response body, request, headers, URL, or original exception.
        self.kind = kind if kind in {'unknown','not_found','duplicate','rejected','rate_limited',
                                    'shadow_write','credentials_missing','invalid_response','forbidden_endpoint'} else 'unknown'
        self.http_status=http_status if type(http_status) is int and 100<=http_status<=599 else None
        # Only published status codes, never arbitrary exchange messages.
        self.api_code=api_code if isinstance(api_code,str) and api_code in {
            '25000','25001','25003','25004',
            '25100','25101','25102','25104','25105','25106','25108',
            '25200','25201','25202','25203','25204','25205','25206','25207','25208',
            '25209','25210','25211','25212',
            '25225','25226','25227','25230','25231','25232','25233','25234','25235','25236','25237',
            '40309','43001','45034','45057',
            '40009','40012','40014','40018','40036','40037','40040','40041','40042','40043',
            '40017','40762','40757','429','429000','TOO_MANY_REQUESTS',
            'INVALID_KEY','INVALID_SIGNATURE','IP_FORBIDDEN','FORBIDDEN','READ_ONLY',
            'INVALID_PARAM_VALUE','MISSING_REQUIRED_PARAM','INVALID_REQUEST_BODY',
            'TRADE_ORDER_NOT_FOUND_ERROR','ORDER_NOT_FOUND','TRADE_ORDER_DUPLICATE_ERROR',
            'TRADE_INVALID_ORDER_QTY','TRADE_INVALID_LIMIT_PRICE','TRADE_INSUFFICIENT_AVAILABLE_ERROR',
            'TRADE_INVALID_ORDER_NOTIONAL','TRADE_ORDER_MIN_NOTIONAL','TRADE_ORDER_AMOUNT_MIN_ERROR',
            'OPEN_ORDERS_CAN_NOT_DELETE_POSITION','CAN_NOT_DELETE_LARGE_POSITION','CAN_NOT_DELETE_POSITION',
            'TRADE_REBASE_TASK_STARTED'} else None
        self.venue_reject_code = (venue_reject_code if isinstance(venue_reject_code, str)
                                  and venue_reject_code in _VENUE_REJECT_CODE_ALLOWLIST else None)
        super().__init__(self.kind)


IDLE_TTL = 25.0
MAX_AGE = 300.0
MAX_REQUESTS = 200
MAX_BODY = 2 * 1024 * 1024


class _DisconnectedBeforeResponse(Exception):
    """只标记请求写入或响应头首字节之前的断连。"""


class _DeadlineReader(io.RawIOBase):
    def __init__(self, sock, conn):
        # makefile 持有独立的流引用，连接遇到 will_close 后仍可读取正文。
        self.stream = sock.makefile('rb', buffering=0)
        self.sock, self.conn = sock, conn

    def readable(self):
        return True

    def tell(self):
        return self.conn.response_bytes

    def readinto(self, buffer):
        conn = self.conn
        self.sock.settimeout(remaining_timeout(conn.deadline, conn.timeout, time.monotonic))
        count = self.stream.readinto(buffer)
        conn.response_bytes += count
        remaining_timeout(conn.deadline, conn.timeout, time.monotonic)
        return count

    def close(self):
        try:
            self.stream.close()
        finally:
            super().close()


class _ResponseSocket:
    def __init__(self, sock, conn):
        self.sock, self.conn = sock, conn

    def makefile(self, mode):
        return io.BufferedReader(_DeadlineReader(self.sock, self.conn))


class _DeadlineResponse(http.client.HTTPResponse):
    trailing_bytes = False

    def _check_close(self):
        if self.version != 11:
            return super()._check_close()
        return any(token.strip(' \t\r\n').lower() == 'close'
                   for value in self.headers.get_all('Connection', [])
                   for token in value.split(','))

    def _close_conn(self):
        # 内核探活看不到已被 BufferedReader 预读的多余字节。
        try:
            self.trailing_bytes = self.fp.tell() < self.fp.raw.tell()
        finally:
            super()._close_conn()

    # 标准库容忍缺失的分块尾部空行和错误的块分隔符，连接复用时须严格检查。
    def _get_chunk_left(self):
        if self.chunk_left:
            return self.chunk_left
        if self.chunk_left == 0 and self._safe_read(2) != b'\r\n':
            raise http.client.IncompleteRead(b'')
        line = self.fp.readline(http.client._MAXLINE + 1)
        size_text = line[:-2].split(b';', 1)[0].rstrip(b' \t')
        if (len(line) > http.client._MAXLINE or not line.endswith(b'\r\n')
                or not re.fullmatch(b'[0-9a-fA-F]+', size_text)):
            raise http.client.IncompleteRead(b'')
        size = int(size_text, 16)
        if size:
            self.chunk_left = size
            return size
        for _ in range(http.client._MAXHEADERS + 1):
            line = self.fp.readline(http.client._MAXLINE + 1)
            if line == b'\r\n':
                self._close_conn()
                self.chunk_left = None
                return None
            if len(line) > http.client._MAXLINE or not line.endswith(b'\r\n') or b':' not in line:
                break
        raise http.client.IncompleteRead(b'')


class _PooledConnection:
    auto_open = 0

    def send(self, data):
        # 请求头、编码后的正文以及短写后的剩余字节共用同一截止时间。
        sys.audit('http.client.send', self, data)
        pending = memoryview(data)
        while pending:
            self.sock.settimeout(remaining_timeout(self.deadline, self.timeout, time.monotonic))
            sent = self.sock.send(pending)
            if sent == 0:
                raise BrokenPipeError()
            pending = pending[sent:]

    def response_class(self, sock, *args, **kwargs):
        return _DeadlineResponse(_ResponseSocket(sock, self), *args, **kwargs)


class _PooledHTTPConnection(_PooledConnection, http.client.HTTPConnection):
    pass


class _PooledHTTPSConnection(_PooledConnection, http.client.HTTPSConnection):
    pass


@dataclass(eq=False)
class _Slot:
    conn: http.client.HTTPConnection
    created: float
    idle_since: float
    requests: int = 0


def _expired(slot, now):
    return (now - slot.idle_since >= IDLE_TTL or now - slot.created >= MAX_AGE
            or slot.requests >= MAX_REQUESTS)


def _close_socket(sock):
    if sock is None:
        return
    try:
        sock.close()
    except OSError:
        pass
    # 未读的 makefile 可能仍持有引用，close() 会推迟实际关闭。
    try:
        if sock.fileno() != -1:
            socket.close(sock.detach())
    except OSError:
        pass


def _healthy(slot):
    conn = slot.conn
    sock = conn.sock
    if (_expired(slot, time.monotonic()) or sock is None
            or getattr(conn, '_HTTPConnection__state', None) != http.client._CS_IDLE):
        return False
    try:
        if isinstance(sock, ssl.SSLSocket) and sock.pending():
            return False
        with selectors.DefaultSelector() as selector:
            selector.register(sock, selectors.EVENT_READ)
            if not selector.select(0):
                return True
        if not isinstance(sock, ssl.SSLSocket):
            return False
        # 非阻塞读取会处理 TLS 控制记录。读到应用字节或关闭通知都须弃用。
        timeout = sock.gettimeout()
        try:
            sock.setblocking(False)
            sock.recv(1)
            return False
        except ssl.SSLWantReadError:
            return True
        finally:
            sock.settimeout(timeout)
    except (OSError, EOFError, ValueError):
        return False


class _Lease:
    """单次预留。请求接管后，批量清理不会再次归还同一个槽。"""
    def __init__(self, transport, lane):
        self.transport, self.lane = transport, lane
        self.slot, self.reused = None, False

    def take(self, owner):
        with self.transport._pool_lock:
            active = self.transport._active[self.lane]
            if (owner.transport is not self.transport or owner.lane != self.lane
                    or active.get(self.slot) is not self):
                raise APIError('unknown')
            owner.slot, owner.reused = self.slot, self.reused
            active[self.slot] = owner
            self.slot = None

    def release(self, reusable=True, *, used=False):
        if self.slot is not None:
            self.transport._put(self, reusable, used=used)


def try_reserve_batch(transports_and_groups, deadline=None, *, cleanup=None):
    """按输入顺序预留，失败即归还整批。可传入 ExitStack，在申请前登记归还。"""
    routes = list(transports_and_groups)
    if not routes:
        return []
    end = time.monotonic() + min(t.timeout for t, _ in routes)
    deadline = end if deadline is None else min(end, deadline)
    leases = []
    try:
        for transport, group in routes:
            lane = transport._lane(group)
            lease = _Lease(transport, lane)
            leases.append(lease)
            if cleanup is not None:
                cleanup.callback(lease.release)
            transport._checkout(lease, deadline, wait=False)
        return leases
    except BaseException:
        for lease in reversed(leases):
            try:
                lease.release()
            except BaseException:
                # 继续归还其余预留，并保留最初的中断或错误。
                pass
        raise


class Transport:
    def __init__(self, venue, credentials, *, live=False, base=None, local_test=False, timeout=2,
                 keepalive=True):
        self.venue, self.credentials, self.live = venue, credentials, live
        expected = 'https://api.gateio.ws' if venue == 'gate' else 'https://api.bitget.com'
        self.base = base or expected
        parsed = urlsplit(self.base)
        if self.base != expected and not (local_test and parsed.scheme in ('http', 'https') and parsed.hostname == '127.0.0.1'
                                         and not parsed.path and not parsed.username and not parsed.query):
            raise ValueError('private_origin_not_allowed')
        self.parsed, self.timeout = parsed, timeout
        self.lock, self.history, self.paused, self.fee_paused = threading.Lock(), defaultdict(deque), 0, 0
        self.inflight=defaultdict(int)
        self._admit_tls = threading.local()
        self.keepalive = keepalive and os.environ.get('CROSSEX_KEEPALIVE_ENABLED', '1') != '0'
        self._pool_lock = threading.Lock()
        self._pool_cond = threading.Condition(self._pool_lock)
        self._capacity = {'write': 3 if venue == 'gate' else 2, 'query': 4}
        self._idle = {lane: [] for lane in self._capacity}
        self._active = {lane: {} for lane in self._capacity}
        self._pending = {lane: set() for lane in self._capacity}
        self._targets = dict.fromkeys(self._capacity, 0)
        self._hits = self._misses = self._evictions = 0

    @staticmethod
    def _lane(group):
        return 'write' if group == 'write' else 'query'

    def _connect(self, deadline):
        parsed = self.parsed
        addresses = DNS_RESOLVER.resolve(parsed.hostname, deadline)
        timeout = self.timeout
        if parsed.scheme == 'https':
            if stage3d_perf_fast_path_enabled():
                conn = _PooledHTTPSConnection(
                    parsed.hostname, parsed.port, timeout=timeout, context=shared_public_ssl_context(),
                )
            else:
                conn = _PooledHTTPSConnection(parsed.hostname, parsed.port, timeout=timeout)
        else:
            conn = _PooledHTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
        conn._create_connection = lambda address, *args: connect_addresses(
            addresses, address[1], deadline, timeout, time.monotonic)
        try:
            conn.connect()
            remaining_timeout(deadline, self.timeout, time.monotonic)
            now = time.monotonic()
            return _Slot(conn, now, now)
        except BaseException:
            conn.close()
            raise

    def _slot_count(self, lane):
        # 调用者持有池锁，锁外探活和建连也各占一个槽。
        return len(self._idle[lane]) + len(self._pending[lane]) + len(self._active[lane])

    def _cancel_checkout(self, owner, slot):
        lane = owner.lane
        with self._pool_cond:
            if owner in self._pending[lane]:
                try:
                    if slot is not None and slot not in self._active[lane]:
                        slot.conn.close()
                        self._evictions += 1
                finally:
                    self._pending[lane].remove(owner)
                    self._pool_cond.notify_all()

    def _checkout(self, owner, deadline, *, fresh=False, wait=True):
        lane = owner.lane
        pending, active = self._pending[lane], self._active[lane]
        idle = self._idle[lane]
        while True:
            slot = None
            try:
                with self._pool_cond:
                    use_idle = False
                    if self.keepalive:
                        while not idle and self._slot_count(lane) >= self._capacity[lane]:
                            remaining = deadline - time.monotonic()
                            if not wait or remaining <= 0:
                                raise APIError('unknown')
                            self._pool_cond.wait(remaining)
                        if time.monotonic() >= deadline:
                            raise APIError('unknown')
                        use_idle = bool(idle) and not (fresh and self._slot_count(lane) < self._capacity[lane])
                    pending.add(owner)
                    if use_idle:
                        slot = idle.pop()
                    elif self.keepalive:
                        self._misses += 1
                reused = slot is not None
                if reused:
                    if fresh or not _healthy(slot):
                        self._cancel_checkout(owner, slot)
                        continue
                else:
                    try:
                        slot = self._connect(deadline)
                    except OSError:
                        pass
                    if slot is None:
                        raise APIError('unknown')
                with self._pool_cond:
                    owner.slot, owner.reused = slot, reused
                    # 一次写入同时发布活动槽位和已登记清理的所有者。
                    active[slot] = owner
                    pending.remove(owner)
                    if reused:
                        self._hits += 1
                return
            except BaseException:
                self._cancel_checkout(owner, slot)
                raise

    def _put(self, owner, reusable, *, used):
        lane = owner.lane
        with self._pool_cond:
            slot = owner.slot
            if self._active[lane].get(slot) is not owner:
                return
            try:
                now = time.monotonic()
                if used:
                    slot.requests += 1
                    slot.idle_since = now
                if self.keepalive and reusable and not _expired(slot, now):
                    self._idle[lane].append(slot)
                else:
                    slot.conn.close()
                    if self.keepalive:
                        self._evictions += 1
            finally:
                del self._active[lane][slot]
                owner.slot = None
                self._pool_cond.notify_all()

    def close_idle(self):
        with self._pool_cond:
            slots = [slot for lane in self._idle.values() for slot in lane]
            for lane in self._idle.values():
                lane.clear()
            self._pool_cond.notify_all()
        for slot in slots:
            slot.conn.close()

    def pool_stats(self):
        with self._pool_lock:
            return dict(hits=self._hits, misses=self._misses, evictions=self._evictions,
                        active_leases=sum(map(len, self._active.values())),
                        idle={lane: len(slots) for lane, slots in self._idle.items()})

    def warm_pool(self, write_slots=None, query_slots=None):
        if not self.keepalive:
            return
        with self._pool_lock:
            for lane, count in (('write', write_slots), ('query', query_slots)):
                capacity = self._capacity[lane]
                self._targets[lane] = capacity if count is None else max(0, min(count, capacity))
        self.maintain_pool()

    def maintain_pool(self):
        if not self.keepalive:
            return
        for lane in self._capacity:
            with self._pool_lock:
                # 即使尚未主动预热，已使用的写槽也可原位轮换。
                target = max(self._targets[lane], len(self._idle[lane]) if lane == 'write' else 0)
            while True:
                claim = object()
                slot = None
                try:
                    with self._pool_lock:
                        if not self.keepalive:
                            break
                        now = time.monotonic()
                        idle = self._idle[lane]
                        old = next((s for s in idle if _expired(s, now)
                                    or (lane == 'write' and now - s.idle_since >= 15)), None)
                        if old is None and self._slot_count(lane) >= target:
                            break
                        self._pending[lane].add(claim)
                        if old is not None:
                            idle.remove(old)
                            self._evictions += 1
                    if old is not None:
                        old.conn.close()
                    else:
                        slot = self._connect(time.monotonic() + self.timeout)
                finally:
                    with self._pool_cond:
                        if slot is not None:
                            if self.keepalive:
                                idle.append(slot)
                            else:
                                slot.conn.close()
                        self._pending[lane].discard(claim)
                        self._pool_cond.notify_all()

    def admit(self, group='query', budget_deadline=None):
        limit = (20 if self.venue == 'gate' else 10) if group == 'query' else (10 if group == 'write' else 5)
        if self.venue == 'bitget' and group == 'fee':
            limit = 2
        started = time.monotonic()
        deadline = min(started+2,budget_deadline) if budget_deadline is not None else started+2
        try:
            while True:
                with self.lock:
                    now = time.monotonic()
                    paused = max(self.paused, self.fee_paused) if group == 'fee' else self.paused
                    history = self.history[group]
                    while history and history[0] <= now-1.05:
                        history.popleft()
                    if now<deadline and now >= paused and len(history)+self.inflight[group] < limit:
                        self.inflight[group]+=1
                        self._admit_tls.count = getattr(self._admit_tls, 'count', 0) + 1
                        return
                    if now >= deadline or paused > deadline:
                        raise APIError('rate_limited')
                time.sleep(.01)
        finally:
            collector = get_admit_wait_collector()
            if collector is not None:
                try:
                    collector.add(self.venue, group, max(0.0, (time.monotonic() - started) * 1000.0))
                except Exception:
                    pass

    def _send(self, conn, method, path, query, payload, before_send, deadline, *, body=None):
        remaining_timeout(deadline, self.timeout, time.monotonic)
        if before_send is not None:
            before_send()
            # 风控和持久化完成后才签名，保留原有的独立发单时限。
            deadline = time.monotonic() + self.timeout
        if payload is None:
            payload = json.dumps(body, separators=(',', ':'), ensure_ascii=True) if body is not None else ''
        ts = str(int(time.time() * (1 if self.venue == 'gate' else 1000)))
        sign = gate_sign if self.venue == 'gate' else bitget_sign
        signature = sign(self.credentials.secret, method, path, query, payload, ts)
        REDACTOR.signature(signature)
        headers = {'Content-Type': 'application/json', 'User-Agent': 'taoli1-crossex-exec/1',
                   'Connection': 'keep-alive' if self.keepalive else 'close'}
        headers.update({'KEY':self.credentials.key, 'Timestamp':ts, 'SIGN':signature} if self.venue == 'gate' else
                       {'ACCESS-KEY':self.credentials.key, 'ACCESS-TIMESTAMP':ts, 'ACCESS-SIGN':signature,
                        'ACCESS-PASSPHRASE':self.credentials.passphrase})
        conn.deadline = deadline
        conn.response_bytes = 0
        on_send = getattr(before_send, 'on_send', None)
        if on_send:
            on_send()
        try:
            conn.request(method, path + ('?' + query if query else ''), body=payload.encode(), headers=headers)
            return conn.getresponse()
        except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError, EOFError,
                ssl.SSLEOFError, ssl.SSLZeroReturnError):
            if conn.response_bytes:
                raise
            raise _DisconnectedBeforeResponse from None

    def _pause(self, group):
        with self.lock:
            if group == 'fee' and self.venue == 'bitget':
                self.fee_paused = time.monotonic() + 60
            else:
                self.paused = time.monotonic() + 60

    def _result(self, response, group, *, method=None, path=None):
        status = response.status
        if status == 429:
            self._pause(group)
            raise APIError('rate_limited', http_status=status)
        lengths = [value.strip(' \t') for value in response.headers.get_all('Content-Length', [])]
        encodings = [value.strip(' \t\r\n').lower() for value in response.headers.get_all('Transfer-Encoding', [])]
        if lengths:
            if len(lengths) != 1 or not re.fullmatch('[0-9]{1,16}', lengths[0]):
                raise APIError('invalid_response', http_status=status)
            parsed_len = int(lengths[0])
            if parsed_len > MAX_BODY or response.length != parsed_len:
                raise APIError('invalid_response', http_status=status)
        if encodings and (lengths or encodings != ['chunked'] or not response.chunked):
            raise APIError('invalid_response', http_status=status)
        raw = bytearray()
        while True:
            part = response.read(min(65536, MAX_BODY + 1 - len(raw)))
            if not part:
                break
            raw.extend(part)
            if len(raw) > MAX_BODY:
                raise APIError('invalid_response', http_status=status)
        if response.length not in (None, 0):
            raise APIError('invalid_response', http_status=status)
        data = json.loads(raw)
        code = str(data.get('label' if self.venue=='gate' else 'code','')) if isinstance(data,dict) else ''
        rate_codes = ('429','429000','25004','TOO_MANY_REQUESTS')
        gateway_code = str(data.get('code', '')) if isinstance(data, dict) else ''
        if code in rate_codes or gateway_code in rate_codes:
            self._pause(group)
            raise APIError('rate_limited', http_status=status, api_code=code if code in rate_codes else gateway_code)
        if status >= 500 or 300 <= status < 400:
            raise APIError('unknown', http_status=status, api_code=code)
        if status >= 400 or (self.venue=='bitget' and code!='00000') or (self.venue=='gate' and code):
            kind = 'unknown'
            if code in ('TRADE_ORDER_NOT_FOUND_ERROR','ORDER_NOT_FOUND','43001','45057') or (
                    self.venue == 'bitget' and code == '25204'):
                kind = 'not_found'
            elif code in ('TRADE_ORDER_DUPLICATE_ERROR','45034') or (
                    self.venue == 'bitget' and code == '25212'):
                kind = 'duplicate'
            elif code in ('TRADE_INVALID_ORDER_QTY','TRADE_INVALID_LIMIT_PRICE','TRADE_INSUFFICIENT_AVAILABLE_ERROR',
                          '40017','40762','40757','25104','40309'):
                kind = 'rejected'
            elif (self.venue == 'bitget' and (status == 200 or 400 <= status < 500)
                  and method == 'POST' and path == '/api/v3/trade/place-order'
                  and code in (
                      '25100','25101','25102','25105','25106','25108',
                      '25200','25201','25202','25203','25205','25206','25207','25208','25211',
                      '25225','25226','25227','25230','25231','25232','25233','25234','25235','25236','25237',
                  )):
                kind = 'rejected'
            elif (self.venue == 'gate' and 400 <= status < 500 and method == 'POST'
                  and ((path == '/api/v4/crossex/position'
                        and code in ('OPEN_ORDERS_CAN_NOT_DELETE_POSITION', 'CAN_NOT_DELETE_LARGE_POSITION',
                                     'CAN_NOT_DELETE_POSITION', 'TRADE_REBASE_TASK_STARTED'))
                       or (path == '/api/v4/crossex/orders'
                           and code in ('TRADE_ORDER_AMOUNT_MIN_ERROR', 'TRADE_REBASE_TASK_STARTED',
                                        'TRADE_INVALID_ORDER_NOTIONAL', 'TRADE_ORDER_MIN_NOTIONAL')))):
                kind = 'rejected'
            venue_reject_code = (_extract_allowlisted_venue_reject_code(data, code, gateway_code, raw_body=raw)
                                 if kind == 'rejected' and self.venue == 'gate' else None)
            raise APIError(kind, http_status=status, api_code=code, venue_reject_code=venue_reject_code)
        return data if self.venue=='gate' else data['data']

    def request(self, method, path, params=None, body=None, before_send=None, group='query', deadline=None,
                lease=None):
        if self.venue=='bitget' and not path.startswith('/api/v3/'):
            raise APIError('forbidden_endpoint')
        if method != 'GET' and not self.live:
            raise APIError('shadow_write')
        if not self.credentials.key or not self.credentials.secret or (self.venue == 'bitget' and not self.credentials.passphrase):
            raise APIError('credentials_missing')
        deadline=min(time.monotonic()+self.timeout,deadline) if deadline is not None else time.monotonic()+self.timeout
        lane = self._lane(group)
        owner = _Lease(self, lane)
        raw_sock = response = status = None
        reusable = False
        admit_seq = getattr(self._admit_tls, 'count', 0)
        admitted = False
        try:
            self.admit(group, deadline)
            admitted = True
            try:
                if before_send is not None:
                    _bs_shrink = getattr(before_send, 'shrink_enabled', None)
                    defer_serialize = ioc_send_shrink_enabled() if _bs_shrink is None else bool(_bs_shrink)
                else:
                    defer_serialize = False
                payload = None if defer_serialize else (
                    json.dumps(body, separators=(',',':'), ensure_ascii=True) if body is not None else ''
                )
                query = urlencode(sorted((params or {}).items()))
                if lease is not None:
                    lease.take(owner)
                    if not _healthy(owner.slot):
                        owner.release(reusable=False)
                if owner.slot is None:
                    self._checkout(owner, deadline)
                with self.lock:
                    paused = max(self.paused, self.fee_paused) if group == 'fee' else self.paused
                if time.monotonic() < paused:
                    owner.release(reusable=True, used=False)
                    raise APIError('rate_limited')
                raw_sock = owner.slot.conn.sock
                try:
                    if defer_serialize:
                        response = self._send(owner.slot.conn, method, path, query, None, before_send, deadline, body=body)
                    else:
                        response = self._send(owner.slot.conn, method, path, query, payload, before_send, deadline)
                except _DisconnectedBeforeResponse:
                    if method != 'GET' or before_send is not None or not owner.reused:
                        raise
                    # 复用的只读请求尚未收到任何响应字节；在原限频槽和时限内仅补发一次。
                    try:
                        _close_socket(raw_sock)
                    finally:
                        owner.release(reusable=False, used=True)
                    self._checkout(owner, deadline, fresh=True)
                    raw_sock = owner.slot.conn.sock
                    response = self._send(owner.slot.conn, method, path, query, payload, None, deadline)
                status = response.status
                result = self._result(response, group, method=method, path=path)
                reusable = (owner.slot.conn.sock is raw_sock and raw_sock is not None
                            and not response.will_close and not response.trailing_bytes)
                return result
            finally:
                keep = False
                try:
                    if response is not None:
                        response.close()
                    keep = reusable
                finally:
                    try:
                        if not keep:
                            _close_socket(raw_sock)
                    finally:
                        owner.release(keep, used=True)
        except APIError as exc:
            error = APIError(exc.kind, http_status=exc.http_status or status, api_code=exc.api_code,
                             venue_reject_code=exc.venue_reject_code)
        except Exception:
            error = APIError('unknown', http_status=status)
        finally:
            if admitted or getattr(self._admit_tls, 'count', 0) != admit_seq:
                with self.lock:
                    self.inflight[group]-=1
                    self.history[group].append(time.monotonic())
        # 在异常处理块之外抛出，防止原异常通过上下文泄漏签名或响应正文。
        raise error
