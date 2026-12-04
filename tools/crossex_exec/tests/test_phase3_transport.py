"""通过回环 TCP/TLS 检查私有连接池、消息边界和发单恢复。"""
import json
import selectors
import socket
import ssl
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from http.client import HTTPMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import pytest

from tools.crossex_exec import execution, transport
from tools.crossex_exec.adapters import CrossEx
from tools.crossex_exec.execution import Executor
from tools.crossex_exec.security import Credentials
from tools.crossex_exec.storage import Store
from tools.crossex_exec.tests.test_exec import intent
from tools.crossex_exec.transport import APIError, Transport, try_reserve_batch


# 此自签证书和公开的测试私钥仅用于 127.0.0.1 回环单测。
LOOPBACK_PEM = """\
-----BEGIN CERTIFICATE-----
MIIBTTCB9KADAgECAhNxO3WYMWpkswxzL3dxzQT5Z0V/MAoGCCqGSM49BAMCMBwx
GjAYBgNVBAMMEVdQMiBsb29wYmFjayB0ZXN0MCAXDTIwMDEwMTAwMDAwMFoYDzIw
OTkwMTAxMDAwMDAwWjAcMRowGAYDVQQDDBFXUDIgbG9vcGJhY2sgdGVzdDBZMBMG
ByqGSM49AgEGCCqGSM49AwEHA0IABPraNHXdzEli5iFYg287qGic25d9ZaHqjWCF
tzUSRz2fxoVJNpk0eJa+nHeFoQrBJEW6xV5CMv/1CZPFVgA8s92jEzARMA8GA1Ud
EQQIMAaHBH8AAAEwCgYIKoZIzj0EAwIDSAAwRQIgeERqtRJX5j14xBBJLe+RWLTp
8/oMRh6e0yAoqSSOPpkCIQCbXc76edE0DA1dsjPkMnkt2kWK/SJ6S2VoDHTZA/HD
VQ==
-----END CERTIFICATE-----
-----BEGIN PRIVATE KEY-----
MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQguF1JbImBaNeX8iLv
3K18pyHJGThr2ZqQWeJHtTVQ7dKhRANCAAT62jR13cxJYuYhWINvO6honNuXfWWh
6o1ghbc1Ekc9n8aFSTaZNHiWvpx3haEKwSRFusVeQjL/9QmTxVYAPLPd
-----END PRIVATE KEY-----
"""


def reply(handler, body=b'{}', *, status=200, close=False):
    handler.send_response(status)
    handler.send_header('Content-Length', str(len(body)))
    if close:
        handler.send_header('Connection', 'close')
    handler.end_headers()
    handler.wfile.write(body)


@contextmanager
def loopback(serve=reply, *, tls=False, tls13=False, venue='gate', **options):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def handle_one_request(self):
            try:
                super().handle_one_request()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, ssl.SSLEOFError,
                    ssl.SSLZeroReturnError):
                self.close_connection = True

        def do_GET(self):
            self.body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
            requests.append((self.command, self.client_address, self.headers['Connection']))
            serve(self)

        do_POST = do_GET

        def log_message(self, *args):
            pass

    class Server(ThreadingHTTPServer):
        accepts = 0

        def get_request(self):
            result = super().get_request()
            self.accepts += 1
            return result

    with Server(('127.0.0.1', 0), Handler) as server:
        if tls:
            server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            if tls13:
                server_context.minimum_version = ssl.TLSVersion.TLSv1_3
                server_context.num_tickets = 2
            client_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            with TemporaryDirectory() as directory:
                cert = Path(directory) / 'loopback.pem'
                cert.write_text(LOOPBACK_PEM, encoding='ascii')
                server_context.load_cert_chain(cert)
                client_context.load_verify_locations(cafile=str(cert))
            server.socket = server_context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
        thread.start()
        http = Transport(venue, Credentials('test-key', 'test-secret', 'test-pass'), live=True, local_test=True,
                         base=f'{"https" if tls else "http"}://127.0.0.1:{server.server_port}', **options)
        try:
            if tls:
                with patch.object(ssl, '_create_default_https_context', return_value=client_context):
                    yield http, server, requests
            else:
                yield http, server, requests
        finally:
            for slots in http._idle.values():
                for slot in slots:
                    slot.conn.close()
            server.shutdown()
            thread.join()


@pytest.mark.parametrize('tls', [False, True])
def test_reuse_one_tcp_connection(tls):
    with loopback(tls=tls) as (http, server, requests):
        for method in ('GET', 'POST', 'GET', 'POST'):
            assert http.request(method, '/', group='write') == {}
        assert server.accepts == 1
        assert len({addr for _, addr, _ in requests}) == 1
        assert all(header == 'keep-alive' for _, _, header in requests)
        assert http.pool_stats() == dict(hits=3, misses=1, evictions=0, active_leases=0,
                                         idle={'query': 0, 'write': 1})


def test_env_disables_warm_and_reuse(monkeypatch):
    monkeypatch.setenv('CROSSEX_KEEPALIVE_ENABLED', '0')
    with loopback() as (http, server, requests):
        http.warm_pool()
        for _ in range(2):
            http.request('GET', '/')
        assert [header for _, _, header in requests] == ['close', 'close']
        assert server.accepts == 2 and http.pool_stats()['idle']['query'] == 0
        leases = try_reserve_batch([(http, 'write')] * (http._capacity['write'] + 1))
        sockets = [lease.slot.conn.sock for lease in leases]
        for lease in leases:
            lease.release()
        assert all(sock.fileno() == -1 for sock in sockets)


@pytest.mark.skipif(not ssl.HAS_TLSv1_3, reason='需要 TLS 1.3')
def test_tls13_warm_ticket_reuses_same_socket():
    with loopback(tls=True, tls13=True) as (http, server, requests):
        http.warm_pool(write_slots=1, query_slots=0)
        sock = http._idle['write'][0].conn.sock
        assert sock.version() == 'TLSv1.3' and sock.pending() == 0
        with selectors.DefaultSelector() as selector:
            selector.register(sock, selectors.EVENT_READ)
            assert selector.select(1)
        timeout = sock.gettimeout()
        with patch.object(sock, 'recv', wraps=sock.recv) as recv:
            lease, = try_reserve_batch([(http, 'write')])
            try:
                recv.assert_called_once_with(1)
                assert lease.slot.conn.sock is sock and sock.gettimeout() == timeout
                assert http.request('POST', '/', group='write', lease=lease) == {}
            finally:
                lease.release()
        assert http._idle['write'][0].conn.sock is sock
        assert server.accepts == len(requests) == 1


@pytest.mark.parametrize('tls', [False, True])
def test_will_close_fragmented_body(tls):
    def serve(h):
        h.send_response(200)
        h.send_header('Connection', 'close')
        h.send_header('Content-Length', '11')
        h.end_headers()
        h.wfile.write(b'{"ok":')
        time.sleep(.025)
        h.wfile.write(b'true}')

    with loopback(serve, tls=tls) as (http, server, _):
        for _ in range(2):
            http.warm_pool(write_slots=0, query_slots=1)
            sock = http._idle['query'][0].conn.sock
            if tls:
                assert isinstance(sock, ssl.SSLSocket)
            assert http.request('GET', '/') == {'ok': True}
            assert sock.fileno() == -1 and http.pool_stats()['idle']['query'] == 0
        assert server.accepts == 2


@pytest.mark.parametrize('headers,body', [
    (b'Content-Length: 20', b'{}'),
    (b'Transfer-Encoding: chunked', b'2\r\n{}\r\n'),
    (b'Transfer-Encoding: chunked', b'2\r\n{}\r\n0\r\n'),
    (b'Transfer-Encoding: chunked', b'2\r\n{}xx0\r\n\r\n'),
    (b'Transfer-Encoding: chunked', b'200001\r\n{}' + b' ' * (2 * 1024 * 1024 - 1) + b'\r\n0\r\n\r\n'),
], ids=['short-length', 'missing-zero-chunk', 'missing-final-crlf', 'bad-crlf', 'oversize'])
def test_incomplete_or_oversize_discards_connection(headers, body):
    def serve(h):
        if h.path == '/bad':
            h.wfile.write(b'HTTP/1.1 200 OK\r\n' + headers + b'\r\n\r\n' + body)
            h.close_connection = True
        else:
            reply(h)

    with loopback(serve) as (http, server, _):
        with pytest.raises(APIError) as error:
            http.request('GET', '/bad')
        assert error.value.http_status == 200 and http.pool_stats()['idle']['query'] == 0
        if len(body) > transport.MAX_BODY:
            assert error.value.kind == 'invalid_response'
        assert http.request('GET', '/') == {} and server.accepts == 2


def test_complete_chunked_with_trailers_reuses_at_size_limit():
    def serve(h):
        body = b'{}' + b' ' * (2 * 1024 * 1024 - 2)
        h.wfile.write(b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n'
                      + b'1;ext=foo\r\n{\r\n1fffff\r\n' + body[1:] + b'\r\n0\r\nX-End: ok\r\n\r\n')

    with loopback(serve) as (http, server, _):
        for _ in range(2):
            assert http.request('GET', '/') == {}
        assert server.accepts == 1


@pytest.mark.parametrize('version,connection,accepts', [
    (b'1.1', b'Connection: keep-alive\r\n', 1),
    (b'1.1', b'Connection: x-close\r\n', 1),
    (b'1.1', b'Connection: keep-alive\r\nConnection: other, ClOsE\r\n', 2),
    (b'1.0', b'', 2),
    (b'1.0', b'Connection: keep-alive\r\n', 1),
])
def test_connection_tokens_and_length_ows(version, connection, accepts):
    def serve(h):
        h.wfile.write(b'HTTP/' + version + b' 200 OK\r\n' + connection + b'Content-Length: \t2 \t\r\n\r\n{}')

    with loopback(serve) as (http, server, _):
        result = http._result

        def check_response(response, group):
            assert response.will_close == (accepts == 2)
            return result(response, group)

        with patch.object(http, '_result', side_effect=check_response):
            for _ in range(2):
                assert http.request('GET', '/') == {}
        assert server.accepts == accepts


def test_content_length_with_excess_leading_zeroes_rejected():
    def serve(h):
        h.wfile.write(b'HTTP/1.1 200 OK\r\nContent-Length: ' + b'0' * 5000 + b'20\r\n\r\n{}')
        h.close_connection = True

    with loopback(serve) as (http, _, _):
        with pytest.raises(APIError, match='invalid_response'):
            http.request('GET', '/')
        assert http.pool_stats()['idle']['query'] == http.pool_stats()['active_leases'] == 0


@pytest.mark.parametrize('parsed', [None, 1])
def test_inconsistent_response_length_rejected_before_read(parsed):
    http = Transport('gate', None)
    response = Mock(status=200, length=parsed)
    response.headers = HTTPMessage()
    response.headers['Content-Length'] = '0002'
    with pytest.raises(APIError, match='invalid_response'):
        http._result(response, 'query')
    response.read.assert_not_called()


@pytest.mark.parametrize('times, expected_body', [
    ([9, 9.8, 9.95], b'{}'), ([9, 10.1], b''), ([9, 9.8, 10.1], b'{'),
])
def test_body_write_uses_time_left_after_headers(times, expected_body):
    conn = transport._PooledHTTPConnection('127.0.0.1', timeout=2)
    conn.sock = Mock()
    conn.deadline = 10
    writes = []

    def short_write(data):
        chunk = bytes(data if not writes else data[:1])
        writes.append(chunk)
        return len(chunk)

    conn.sock.send.side_effect = short_write
    with patch.object(transport, 'time') as clock:
        clock.monotonic.side_effect = times
        if times[-1] < conn.deadline:
            conn.request('POST', '/', body=b'{}')
        else:
            with pytest.raises(TimeoutError):
                conn.request('POST', '/', body=b'{}')
    assert writes[0].startswith(b'POST / HTTP/1.1') and b''.join(writes[1:]) == expected_body
    assert [call.args[0] for call in conn.sock.settimeout.call_args_list] == pytest.approx(
        [conn.deadline - t for t in times if t < conn.deadline])


@pytest.mark.parametrize('venue,group,status,body', [
    ('gate', 'query', 429, b'Too Many Requests'), ('bitget', 'fee', 429, b'Too Many Requests'),
    ('gate', 'query', 200, b'{"label":"TOO_MANY_REQUESTS"}'),
    ('gate', 'query', 200, b'{"code":429}'),
    ('bitget', 'fee', 200, b'{"code":"429000"}'),
])
def test_rate_limit_before_json(venue, group, status, body):
    with loopback(lambda h: reply(h, body, status=status), venue=venue) as (http, _, requests):
        start = time.monotonic()
        with pytest.raises(APIError) as error:
            http.request('GET', '/api/v3/test', group=group)
        assert (error.value.kind, error.value.http_status) == ('rate_limited', status)
        pause, other = (http.fee_paused, http.paused) if group == 'fee' else (http.paused, http.fee_paused)
        assert start + 60 <= pause <= time.monotonic() + 60 and other == 0
        with pytest.raises(APIError, match='rate_limited'):
            http.request('GET', '/api/v3/test', group=group)
        assert len(requests) == 1 and http.pool_stats()['idle']['query'] == 0


def test_idle_fin_before_reserved_write_hook():
    peers = []

    def record(h):
        peers.append(h.connection)
        reply(h)

    with loopback(record) as (http, server, requests):
        http.request('GET', '/', group='write')
        lease, = try_reserve_batch([(http, 'write')])
        peers[0].shutdown(socket.SHUT_WR)
        with selectors.DefaultSelector() as selector:
            selector.register(lease.slot.conn.sock, selectors.EVENT_READ)
            assert selector.select(1)

        events = []
        connect = http._connect

        def replacement(deadline):
            slot = connect(deadline)
            events.append('connected')
            return slot

        with patch.object(http, '_connect', side_effect=replacement):
            http.request('POST', '/', before_send=lambda: events.append('callback'), group='write', lease=lease)
        assert events == ['connected', 'callback']
        lease.release()
        assert server.accepts == 2 and len(requests) == 2
        assert http.pool_stats()['active_leases'] == 0


@pytest.mark.parametrize('drop_again', [False, True])
def test_get_disconnect_after_probe_retries_once(drop_again):
    attempts = []
    def serve(h):
        if h.path == '/read':
            attempts.append(h.headers['SIGN'])
            if drop_again or len(attempts) == 1:
                h.close_connection = True
                return
        reply(h)

    with loopback(serve) as (http, server, _):
        http.request('GET', '/warm')
        deadline = time.monotonic() + 1
        with patch.object(http, 'admit', wraps=http.admit) as admit, \
                patch.object(http, '_connect', wraps=http._connect) as connect, \
                patch.object(transport, 'gate_sign', wraps=transport.gate_sign) as sign:
            if drop_again:
                with pytest.raises(APIError, match='unknown'):
                    http.request('GET', '/read', deadline=deadline)
            else:
                assert http.request('GET', '/read', deadline=deadline) == {}
            admit.assert_called_once_with('query', deadline)
            connect.assert_called_once_with(deadline)
            assert len(attempts) == sign.call_count == server.accepts == 2
        assert len(http.history['query']) == 2 and http.inflight['query'] == 0


def test_partial_response_never_retries_get():
    received = threading.Event()

    def serve(h):
        if h.path == '/partial':
            # 已收到临时响应，再读最终状态行时遇到 EOF，会走首字节重试的判断。
            h.wfile.write(b'HTTP/1.1 100 Continue\r\n\r\n')
            h.wfile.flush()
            received.wait(1)
            h.close_connection = True
        else:
            reply(h)

    readinto = transport._DeadlineReader.readinto

    def observe(reader, buffer):
        count = readinto(reader, buffer)
        if count:
            received.set()
        return count

    with loopback(serve) as (http, server, requests):
        http.request('GET', '/')
        with patch.object(transport._DeadlineReader, 'readinto', observe), \
                patch.object(http, '_connect', wraps=http._connect) as connect, \
                patch.object(http, '_send', wraps=http._send) as send:
            with pytest.raises(APIError, match='unknown'):
                http.request('GET', '/partial')
            assert received.is_set()
            connect.assert_not_called()
            assert send.call_count == 1
        assert server.accepts == 1 and len(requests) == 2


def test_readonly_get_replaces_idle_fin():
    def serve(h):
        reply(h)
        h.close_connection = True

    with loopback(serve) as (http, server, _):
        http.request('GET', '/')
        idle = http._idle['query'][0].conn
        with selectors.DefaultSelector() as selector:
            selector.register(idle.sock, selectors.EVENT_READ)
            assert selector.select(1)
        assert http.request('GET', '/') == {}
        assert server.accepts == 2 and http.pool_stats()['evictions'] == 1


@pytest.mark.parametrize('method,hook', [('GET', True), ('POST', False), ('POST', True)])
def test_writes_and_hooked_reads_never_retry(method, hook):
    def serve(h):
        if h.path == '/drop':
            h.close_connection = True
        else:
            reply(h)

    with loopback(serve) as (http, server, requests):
        http.request('GET', '/')
        callbacks = []
        with pytest.raises(APIError, match='unknown'):
            http.request(method, '/drop', before_send=(lambda: callbacks.append(1)) if hook else None)
        assert len(callbacks) == int(hook)
        assert server.accepts == 1 and len(requests) == 2 and http.pool_stats()['idle']['query'] == 0


def test_read_ahead_dirt_discards_slot():
    def serve(h):
        h.wfile.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}junk')

    with loopback(serve) as (http, server, _):
        assert http.request('GET', '/') == http.request('GET', '/') == {}
        assert server.accepts == 2


@pytest.mark.parametrize('tls', [False, True])
def test_slow_body_obeys_total_deadline(tls):
    reading_body = threading.Event()

    def serve(h):
        h.wfile.write(b'HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 22\r\n\r\n{}')
        if not reading_body.wait(1):
            return
        for _ in range(20):
            time.sleep(.025)
            h.wfile.write(b' ')

    read = transport._DeadlineResponse.read

    def read_body(response, amount):
        assert response.status == 200 and response.will_close
        assert response.fp.raw.sock is sock
        reading_body.set()
        return read(response, amount)

    with loopback(serve, tls=tls) as (http, _, _), patch.object(transport._DeadlineResponse, 'read', read_body):
        http.warm_pool(write_slots=0, query_slots=1)
        sock = http._idle['query'][0].conn.sock
        if tls:
            assert isinstance(sock, ssl.SSLSocket)
        start = time.monotonic()
        with pytest.raises(APIError) as error:
            http.request('GET', '/', deadline=start + .15)
        elapsed = time.monotonic() - start
        assert reading_body.is_set() and (error.value.kind, error.value.http_status) == ('unknown', 200)
        assert .13 <= elapsed < .25
        assert sock.fileno() == -1 and http.pool_stats()['idle']['query'] == 0


@pytest.mark.parametrize('field,value', [('created', -301), ('idle_since', -26), ('requests', 200)])
def test_checkout_evicts_expired_slot(field, value):
    with loopback() as (http, server, _):
        http.request('GET', '/')
        slot, = http._idle['query']
        setattr(slot, field, value if field == 'requests' else time.monotonic() + value)
        assert http.request('GET', '/') == {}
        assert server.accepts == 2 and slot.conn.sock is None


@pytest.mark.parametrize('venue,capacity', [('gate', 3), ('bitget', 2)])
def test_pool_rotation_and_batch_rollback(venue, capacity):
    with loopback(venue=venue) as (http, _, _):
        http.warm_pool(write_slots=10, query_slots=10)
        assert http.pool_stats()['idle'] == {'write': capacity, 'query': 4}
        old = list(http._idle['write'])
        for slot in old:
            slot.idle_since -= 16
        http.maintain_pool()
        assert all(slot.conn.sock is None for slot in old)
        assert http.pool_stats()['idle'] == {'write': capacity, 'query': 4}
        held = try_reserve_batch([(http, 'write')] * (capacity - 1))
        try:
            with patch.object(http, '_connect') as connect, patch.object(http._pool_cond, 'wait') as wait:
                with pytest.raises(APIError, match='unknown'):
                    try_reserve_batch([(http, 'write')] * 2)
                connect.assert_not_called()
                wait.assert_not_called()
            assert http.pool_stats()['active_leases'] == capacity - 1
            assert http.pool_stats()['idle'] == {'write': 1, 'query': 4}
        finally:
            for lease in held:
                lease.release()
        assert http.pool_stats()['active_leases'] == 0


@pytest.mark.parametrize('phase', ['checking', 'connecting', 'warming'])
def test_capacity_during_probe_or_connect(phase):
    entered, resume = threading.Event(), threading.Event()
    with loopback() as (http, _, _), ThreadPoolExecutor(max_workers=1) as pool:
        http._capacity['write'] = 1
        if phase == 'checking':
            http.warm_pool(1, 0)
        obj, name = (transport, '_healthy') if phase == 'checking' else (http, '_connect')
        original = getattr(obj, name)

        def pause(arg):
            entered.set()
            assert resume.wait(2)
            return original(arg)

        with patch.object(obj, name, side_effect=pause) as operation:
            if phase == 'warming':
                job = pool.submit(http.warm_pool, 1, 0)
            else:
                job = pool.submit(try_reserve_batch, [(http, 'write')])
            try:
                assert entered.wait(1)
                http.warm_pool(1, 0)
                with pytest.raises(APIError, match='unknown'):
                    try_reserve_batch([(http, 'write')])
                with http._pool_lock:
                    assert len(http._pending['write']) == 1
                    assert not http._idle['write'] and not http._active['write']
                assert operation.call_count == 1
            finally:
                resume.set()
            if phase == 'warming':
                job.result()
            else:
                lease, = job.result()
                lease.release()
        assert http.pool_stats()['idle']['write'] == 1


def test_full_lane_waits_until_return_or_deadline():
    with loopback() as (http, server, _), ThreadPoolExecutor(max_workers=1) as pool:
        http._capacity['query'] = 1
        lease, = try_reserve_batch([(http, 'query')])
        try:
            with pytest.raises(APIError, match='unknown'):
                http.request('GET', '/', deadline=time.monotonic() + .04)
            waiting = threading.Event()
            wait = http._pool_cond.wait

            def observe(timeout):
                waiting.set()
                return wait(timeout)

            with patch.object(http._pool_cond, 'wait', side_effect=observe):
                job = pool.submit(http.request, 'GET', '/')
                assert waiting.wait(1)
                lease.release()
                assert job.result(timeout=1) == {}
        finally:
            lease.release()
        assert server.accepts == 1 and http.pool_stats()['active_leases'] == 0


def test_batch_interrupt_preserved_through_rollback():
    with loopback() as (http, _, _):
        http.warm_pool(2, 0)
        put = http._put
        interrupt = KeyboardInterrupt()

        def release(*args, **kwargs):
            put(*args, **kwargs)
            raise OSError()

        with patch.object(http, '_put', side_effect=release) as rollback, \
                patch.object(http, '_connect', side_effect=interrupt), pytest.raises(KeyboardInterrupt) as caught:
            try_reserve_batch([(http, 'write')] * 3)
        assert caught.value is interrupt and rollback.call_count == 2
        assert not http._active['write'] and not http._pending['write']
        assert len(http._idle['write']) == 2


def test_close_failure_on_stale_lease_returns_slot_only_once():
    with loopback() as (http, _, _):
        lease, = try_reserve_batch([(http, 'write')])
        lease.slot.conn.close()
        with patch.object(lease.slot.conn, 'close', side_effect=OSError), \
                patch.object(http, '_put', wraps=http._put) as put, pytest.raises(APIError, match='unknown'):
            http.request('POST', '/', group='write', lease=lease)
        lease.release()
        assert put.call_count == 1
        assert http.pool_stats()['active_leases'] == http.inflight['write'] == 0


def test_response_close_failure_discards_slot_and_returns_admission():
    with loopback() as (http, _, _):
        http.warm_pool(0, 1)
        sock = http._idle['query'][0].conn.sock
        with patch.object(transport._DeadlineResponse, 'close', side_effect=OSError), \
                pytest.raises(APIError, match='unknown'):
            http.request('GET', '/')
        assert sock.fileno() == -1 and http.pool_stats()['idle']['query'] == 0
        assert http.pool_stats()['active_leases'] == http.inflight['query'] == 0


@pytest.mark.parametrize('tls', [False, True])
def test_unread_will_close_stream_failure_destroys_detached_socket(tls):
    def serve(h):
        reply(h, b'unread body', status=429, close=True)

    with loopback(serve, tls=tls) as (http, _, _):
        http.warm_pool(0, 1)
        conn = http._idle['query'][0].conn
        raw_sock = conn.sock
        streams = []

        def fail_close(response):
            assert response.will_close and conn.sock is None
            assert response.length == len(b'unread body') and raw_sock.fileno() != -1
            streams.append(response.fp)  # 持有未读流，使 GC 无法代为关闭。
            raise OSError()

        with patch.object(transport._DeadlineResponse, 'close', fail_close), pytest.raises(APIError):
            http.request('GET', '/')
        assert len(streams) == 1 and raw_sock.fileno() == -1
        assert http.pool_stats()['active_leases'] == http.inflight['query'] == 0
        assert http.pool_stats()['idle']['query'] == 0
        streams[0].close()


@pytest.mark.parametrize('warm', [True, False])
def test_batch_interrupt_at_checkout_return(warm):
    with loopback() as (http, _, _):
        if warm:
            http.warm_pool(2, 0)
        checkout = http._checkout

        def interrupt_second(*args, **kwargs):
            checkout(*args, **kwargs)
            if http.pool_stats()['active_leases'] == 2:
                raise KeyboardInterrupt()

        with patch.object(http, '_checkout', side_effect=interrupt_second), pytest.raises(KeyboardInterrupt):
            try_reserve_batch([(http, 'write')] * 2)
        assert http.pool_stats()['active_leases'] == 0 and http.pool_stats()['idle']['write'] == 2
        assert not http._pending['write']


@pytest.mark.parametrize('published', [False, True])
def test_interrupt_at_active_slot_publication(published):
    class InterruptSecond(dict):
        def __setitem__(self, slot, owner):
            if not self:
                return super().__setitem__(slot, owner)
            if published:
                super().__setitem__(slot, owner)
            raise KeyboardInterrupt()

    with loopback() as (http, _, _):
        http.warm_pool(2, 0)
        sockets = [s.conn.sock for s in http._idle['write']]
        with patch.dict(http._active, write=InterruptSecond()):
            with pytest.raises(KeyboardInterrupt):
                try_reserve_batch([(http, 'write')] * 2)
            assert http.pool_stats()['active_leases'] == 0
        assert not http._pending['write']
        assert http.pool_stats()['idle']['write'] == (2 if published else 1)
        assert sum(sock.fileno() != -1 for sock in sockets) == len(http._idle['write'])


def test_request_interrupt_after_taking_reserved_lease():
    with loopback() as (http, _, requests), ExitStack() as cleanup:
        lease, = try_reserve_batch([(http, 'write')], cleanup=cleanup)
        raw_sock = lease.slot.conn.sock
        take = lease.take

        def interrupt(owner):
            take(owner)
            raise KeyboardInterrupt()

        with patch.object(lease, 'take', side_effect=interrupt), pytest.raises(KeyboardInterrupt):
            http.request('POST', '/', group='write', lease=lease)
        assert raw_sock.fileno() == -1 and not requests
        assert http.pool_stats()['active_leases'] == http.inflight['write'] == 0


@pytest.mark.parametrize('boundary', ['register_second', 'batch_return'])
def test_pair_interrupt_during_lease_handoff(boundary):
    with loopback() as (http, _, requests), Store(':memory:') as store:
        executor = Executor(store, {'crossex': CrossEx(http)}, live=True)

        stack = ExitStack()
        register = stack.callback

        def interrupt_registration(callback):
            if http.pool_stats()['active_leases'] == 1:
                raise KeyboardInterrupt()
            return register(callback)

        def interrupt_batch(*args, **kwargs):
            try_reserve_batch(*args, **kwargs)
            assert http.pool_stats()['active_leases'] == 2
            raise KeyboardInterrupt()

        inject = (patch.object(stack, 'callback', side_effect=interrupt_registration)
                  if boundary == 'register_second' else
                  patch.object(execution, 'try_reserve_batch', side_effect=interrupt_batch))
        with patch.object(execution, 'ExitStack', return_value=stack), inject, pytest.raises(KeyboardInterrupt):
            executor.execute_pair([intent('left'), intent('right', 'okx')])
        assert http.pool_stats()['idle']['write'] == (1 if boundary == 'register_second' else 2)
        assert http.pool_stats()['active_leases'] == 0 and not requests
        assert all(event['kind'] != 'SENT' for event in store.events())


def test_second_connection_failure_retires_pair_before_sent():
    with loopback() as (http, _, requests), Store(':memory:') as store:
        http.warm_pool(write_slots=1, query_slots=0)
        executor = Executor(store, {'crossex': CrossEx(http)}, live=True)
        with patch.object(http, '_connect', side_effect=OSError):
            rows = executor.execute_pair([intent('left'), intent('right', 'okx')])
        assert [row['state'] for row in rows] == ['UNSENT', 'UNSENT']
        assert requests == [] and 'SENT' not in [e['kind'] for e in store.events()]
        assert http.pool_stats()['active_leases'] == 0 and http.pool_stats()['idle']['write'] == 1


@pytest.mark.parametrize('lose_ack', [False, True])
def test_same_gate_pair_reserves_two_and_recovers_lost_ack(lose_ack):
    placements, details = {}, []
    simultaneous = threading.Barrier(2, timeout=2)
    def serve(h):
        if h.command == 'POST':
            order = json.loads(h.body)
            cid = order['text']
            placements.setdefault(cid, []).append((order, h.client_address))
            simultaneous.wait()
            if lose_ack and cid == 'lost':
                h.close_connection = True
                return
            reply(h, json.dumps(dict(text=cid, order_id=cid)).encode())
        else:
            cid = h.path.rsplit('/', 1)[1]
            details.append(cid)
            order = placements[cid][0][0]
            reply(h, json.dumps(dict(text=cid, order_id=cid, symbol=order['symbol'],
                                     executed_qty='0', state='CANCELLED')).encode())

    with loopback(serve) as (http, _, _), Store(':memory:') as store:
        http.warm_pool(write_slots=3, query_slots=0)
        def check_release(_):
            stats = http.pool_stats()
            assert stats['active_leases'] == 2 and stats['idle']['write'] == 1
            assert stats['hits'] == 2
        executor = Executor(store, {'crossex': CrossEx(http)}, live=True, check_release=check_release,
                            poll_interval=.01, confirm_timeout=1)
        orders = [intent('ack', 'binance'), intent('lost', 'okx', side='sell')]
        orders[1]['position_side'] = 'short'
        orders[1]['instrument']['symbol'] = 'OKX_FUTURE_BTC_USDT'
        assert [row['state'] for row in executor.execute_pair(orders)] == ['TERMINAL'] * 2
        assert {cid: len(rows) for cid, rows in placements.items()} == {'lost': 1, 'ack': 1}
        assert placements['lost'][0][1] != placements['ack'][0][1]
        assert Counter(details) == {'lost': 1, 'ack': 1}
        expected = ['INTENT', 'SENT'] + (['UNKNOWN'] if lose_ack else []) + ['ACK', 'TERMINAL', 'FILLS']
        assert [e['kind'] for e in store.events() if e['cid'] == 'lost'] == expected
        assert http.pool_stats()['active_leases'] == 0
        assert http.pool_stats()['idle']['write'] == (2 if lose_ack else 3)
