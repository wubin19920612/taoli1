"""WP3 离线验收。网络测试只监听回环地址，TLS 证书仅用于本测试进程。"""
import base64
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal, Inexact, localcontext
from fractions import Fraction
import gzip
import hashlib
import json
from pathlib import Path
import queue
import selectors
import socket
import ssl
import struct
import tempfile
import threading
import time
import tracemalloc
import unittest
from unittest.mock import Mock, patch
import zlib

from tools.fill_sim.core import Market, Spec, dec
from tools.crossex_exec.market import parse_execution_book
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.trigger_bus import CandidateBus, WakeHub, _align_tick
from tools.crossex_exec import ws_books as ws
from tools.crossex_exec import ws_wire as wire


CERT = """-----BEGIN CERTIFICATE-----
MIIBVDCB/KADAgECAgEBMAoGCCqGSM49BAMCMBQxEjAQBgNVBAMMCWxvY2FsaG9z
dDAgFw0yMDAxMDEwMDAwMDBaGA8yMDk5MDEwMTAwMDAwMFowFDESMBAGA1UEAwwJ
bG9jYWxob3N0MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEaxfR8uEsQkf4vObl
Y6RA8ncDfYEt6zOg9KE5RdiYwpZP40Li/hp/m47n60p8D54WK84zV2sxXs7LtkBo
N79R9aM9MDswGgYDVR0RBBMwEYIJbG9jYWxob3N0hwR/AAABMB0GA1UdDgQWBBS0
Z6OZnrXvpnHeADLwipyeXv2g4TAKBggqhkjOPQQDAgNHADBEAiBD3iJrrJGOnds6
Z+RAfplQMqCKsX9Z7gSNB11Lvy60MQIgWjFAxJvvSMlsJomQrRpw8vJwQ2/o2B4t
wPVfRlG1IDU=
-----END CERTIFICATE-----
"""


def _tls(tmp_path):
    # P-256 公开测试标量 1，对应公钥就是曲线生成元。只在临时目录构造 SEC1。
    der = bytes.fromhex("30310201010420") + (1).to_bytes(32, "big") + bytes.fromhex("a00a06082a8648ce3d030107")
    pem = tmp_path / "localhost-test.pem"
    pem.write_text(CERT + "-----BEGIN EC PRIVATE KEY-----\n" + base64.b64encode(der).decode()
                   + "\n-----END EC PRIVATE KEY-----\n", encoding="ascii")
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(pem)
    client = ssl.create_default_context(cadata=CERT)
    return server, client


def _frame(op, data, fin=True):
    if isinstance(data, dict):
        data = json.dumps(data).encode()
    size = len(data)
    length = bytes([size]) if size < 126 else (b"\x7e" + struct.pack("!H", size) if size < 65536
                                               else b"\x7f" + struct.pack("!Q", size))
    return bytes([(128 if fin else 0) | op]) + length + data


def _exact(sock, n):
    result = bytearray()
    while len(result) < n:
        chunk = sock.recv(n - len(result))
        if not chunk:
            raise EOFError("test_peer_closed")
        result.extend(chunk)
    return bytes(result)


def _client_frame(sock):
    op, size = _exact(sock, 2)
    assert op & 128 and size & 128
    size &= 127
    if size >= 126:
        size = int.from_bytes(_exact(sock, 2 if size == 126 else 8), "big")
    mask = _exact(sock, 4)
    return op & 15, bytes(x ^ mask[i % 4] for i, x in enumerate(_exact(sock, size)))


def _upgrade(sock, first=b"", headers=None):
    data = bytearray()
    while b"\r\n\r\n" not in data:
        data.extend(_exact(sock, 1))
    lines = data.decode("ascii").split("\r\n")
    assert lines[0].startswith("GET /")
    fields = dict(line.split(": ", 1) for line in lines[1:] if line)
    assert len(base64.b64decode(fields["Sec-WebSocket-Key"])) == 16
    assert "Sec-WebSocket-Extensions" not in fields
    for name, value in (headers or {}).items():
        assert fields[name] == value
    digest = hashlib.sha1(fields["Sec-WebSocket-Key"].encode() + wire.GUID).digest()
    sock.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: WebSocket\r\n"
                 b"Connection: keep-alive, Upgrade\r\nSec-WebSocket-Accept: " +
                 base64.b64encode(digest) + b"\r\n\r\n" + first)


@contextmanager
def _server(handler, tls=None):
    errors = queue.Queue()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(5)

        def run():
            try:
                sock, _ = listener.accept()
                with sock:
                    sock.settimeout(5)
                    if tls:
                        with tls.wrap_socket(sock, server_side=True) as secured:
                            handler(secured)
                    else:
                        handler(sock)
            except BaseException as exc:
                errors.put(exc)

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        try:
            yield ("wss" if tls else "ws") + f"://127.0.0.1:{listener.getsockname()[1]}/stream"
        finally:
            worker.join(6)
            assert not worker.is_alive()
            if not errors.empty():
                raise errors.get()


def _await(predicate):
    limit = time.monotonic() + 4
    while time.monotonic() < limit:
        value = predicate()
        if value:
            return value
        time.sleep(0.002)
    raise AssertionError("condition_timeout")


class TlsTests(unittest.TestCase):
    def test_tls_upgrade_first_frame_and_interleaved_ping(self):
        with tempfile.TemporaryDirectory() as directory:
            server, client = _tls(Path(directory))

        def handler(sock):
            _upgrade(sock, _frame(1, b"first") + _frame(1, b"seg", False) + _frame(9, b"probe")
                     + _frame(0, b"ment"), {"X-Gate-Size-Decimal": "1"})
            assert _client_frame(sock) == (10, b"probe")
            assert _client_frame(sock) == (1, b"s" * 70000)
            sock.sendall(_frame(8, struct.pack("!H", 1000)))
            assert _client_frame(sock) == (8, struct.pack("!H", 1000))

        with _server(handler, server) as url:
            conn = wire.connect(url, ssl_context=client, headers={"X-Gate-Size-Decimal": "1"})
            try:
                assert conn.next_frame().data == "first"  # 此处没有第二次 recv。
                conn.queue(1, "s" * 70000)
                assert conn.next_frame().data is None
                assert conn.next_frame().opcode == 9
                assert conn.next_frame().data == "segment"
                with selectors.DefaultSelector() as selector:
                    selector.register(conn.sock, conn.events)
                    while not conn.closing or conn.out_size:
                        events = selector.select(3)
                        assert events
                        mask = events[0][1]
                        if conn.out_size and mask & (conn.want_send or wire.WRITE):
                            conn.flush()
                        if not conn.closing and mask & (conn.want_recv or wire.READ):
                            conn.receive()
                            conn.next_frame()
                        selector.modify(conn.sock, conn.events)
            finally:
                conn.close()


class WireTests(unittest.TestCase):
    def test_bomb_caps_native_decoder_output_and_peak_allocation(self):
        native_decoder = zlib.decompressobj
        chunk = b"x" * 65536
        for wbits in (15, 31):
            with self.subTest(wbits=wbits):
                encoder = zlib.compressobj(wbits=wbits)
                bomb = b"".join(encoder.compress(chunk) for _ in range(512)) + encoder.flush()
                decoder = Mock(wraps=native_decoder(wbits))
                with patch.object(zlib, "decompressobj", return_value=decoder):
                    tracemalloc.start()
                    try:
                        with self.assertRaisesRegex(wire.ProtocolError, "invalid_compressed_message"):
                            wire._inflate(bomb)
                        _, peak = tracemalloc.get_traced_memory()
                    finally:
                        tracemalloc.stop()
                decoder.decompress.assert_called_once_with(bomb, wire.BUFFER_LIMIT + 1)
                decoder.flush.assert_not_called()
                self.assertLess(peak, 4 * wire.BUFFER_LIMIT)

    def test_selector_interleaves_tls_wants_without_crossing_operations(self):
        inst = instrument("binance")
        feed = feed_for(ws.WsBooks([inst]), inst)
        local, peer = socket.socketpair()
        with local, peer, selectors.DefaultSelector() as selector:
            local.setblocking(False)
            peer.settimeout(1)
            tls = Mock(wraps=local)
            conn = feed.wire = wire.Wire(tls)
            conn.queue(1, "subscription")
            tls.send.side_effect = [ssl.SSLWantWriteError(), ssl.SSLWantReadError()]
            tls.recv.side_effect = [ssl.SSLWantWriteError(), ssl.SSLWantReadError()]
            # Deliberately report plaintext pending during prohibited retry directions.
            tls.pending = lambda: int(bool(conn.want_send or conn.want_recv))
            selector.register(local, conn.events)

            def tick(expected):
                selector.modify(local, conn.events)
                events = selector.select(1)
                self.assertEqual([mask for _, mask in events], [expected])
                feed.service(events[0][1])

            tick(wire.WRITE)
            self.assertEqual(conn.events, wire.WRITE)
            tick(wire.WRITE)
            self.assertEqual(conn.events, wire.READ)
            feed.service(0)
            self.assertFalse(feed.more)
            tls.recv.assert_not_called()
            attempts = tls.send.call_args_list
            self.assertIs(attempts[0].args[0], attempts[1].args[0])
            original = attempts[0].args[0]

            def partial(block):
                self.assertIs(block, original)
                return local.send(block[:3])

            tls.send.side_effect = partial
            peer.sendall(_frame(10, b"books"))
            tick(wire.READ)
            self.assertEqual(conn.want_recv, wire.WRITE)
            feed.service(0)
            self.assertFalse(feed.more)
            self.assertEqual(tls.recv.call_count, 1)
            tick(wire.WRITE)
            self.assertEqual(conn.want_recv, wire.READ)
            self.assertEqual(tls.send.call_count, 3)
            tls.recv.side_effect = local.recv
            feed.ping_sent_at = time.time()
            feed.ping_due = time.monotonic() + 1
            tick(wire.READ | wire.WRITE)
            self.assertIsNone(feed.ping_due)
            tls.send.side_effect = local.send
            tick(wire.WRITE)
            self.assertEqual(conn.out_size, 0)
            self.assertEqual(_client_frame(peer), (1, b"subscription"))

    def test_tls_read_waiting_for_peer_allows_new_outbound_request(self):
        inst = instrument("binance")
        feed = feed_for(ws.WsBooks([inst]), inst)
        local, peer = socket.socketpair()
        with local, peer, selectors.DefaultSelector() as selector:
            local.setblocking(False)
            peer.settimeout(1)
            transport = Mock(wraps=local)
            conn = feed.wire = wire.Wire(transport)
            peer.sendall(b"x")

            def read_record(size):
                local.recv(size)
                raise ssl.SSLWantReadError()

            transport.recv.side_effect = read_record
            selector.register(local, conn.events)
            feed.service(selector.select(1)[0][1])
            self.assertEqual(conn.want_recv, wire.READ)
            conn.queue(1, "subscribe")
            transport.send.side_effect = local.send
            selector.modify(local, conn.events)
            feed.service(selector.select(1)[0][1])
            self.assertEqual(_client_frame(peer), (1, b"subscribe"))
            peer.sendall(_frame(10, b"books"))
            transport.recv.side_effect = local.recv
            selector.modify(local, conn.events)
            feed.service(selector.select(1)[0][1])
            self.assertIsNone(conn.want_recv)

    def test_control_reserve_and_priority_after_partial_frame(self):
        local, peer = socket.socketpair()
        with local, peer:
            peer.settimeout(1)
            transport = Mock(wraps=local)
            conn = wire.Wire(transport)
            conn.queue(1, "first")
            transport.send.side_effect = lambda block: local.send(block[:2])
            conn.flush()
            conn.queue(1, b"x" * (wire.BUFFER_LIMIT - wire.CONTROL_RESERVE - 30))
            with self.assertRaises(wire.ProtocolError):
                conn.queue(1, "another subscription")
            conn.queue(10, b"pong")
            conn.queue(8, b"")
            transport.send.side_effect = local.send
            for _ in range(3):
                conn.flush()
            self.assertEqual([_client_frame(peer) for _ in range(3)],
                             [(1, b"first"), (10, b"pong"), (8, b"")])
            self.assertEqual(conn.out_size, 0)

    def test_ping_send_deadline_and_pong_deadline_start_separately(self):
        inst = instrument("binance")
        feed = feed_for(ws.WsBooks([inst]), inst)
        deliver(feed, ack(feed, feed.wire.commands()[0]))
        conn = feed.wire = wire.Wire(Mock())
        conn.sock.send.side_effect = lambda block: len(block)
        start = feed.last_rx + 20
        with patch.object(time, "monotonic", return_value=start):
            feed.heartbeat(start)
        self.assertIsNone(feed.ping_due)
        self.assertEqual(feed.ping_send_due, start + wire.SEND_TIMEOUT)
        with self.assertRaisesRegex(TimeoutError, "control_send_timeout"):
            feed.heartbeat(feed.ping_send_due + 0.01)
        sent = feed.ping_send_due - 0.1
        with patch.object(time, "monotonic", return_value=sent):
            conn.flush()
        self.assertIsNone(feed.ping_send_due)
        self.assertEqual(feed.ping_due, sent + 5)
        feed.last_rx = sent
        feed.heartbeat(sent + 4.9)
        with self.assertRaisesRegex(TimeoutError, "heartbeat"):
            feed.heartbeat(sent + 5.1)

    def test_buffered_pong_cannot_ack_ping_sent_during_flush(self):
        pongs = {"binance": (10, b"books"), "bybit": (1, {"op": "pong"}),
                 "gate": (1, {"channel": "futures.pong"}), "okx": (1, b"pong"), "bitget": (1, b"pong")}
        for ex, pong in pongs.items():
            with self.subTest(ex=ex):
                inst = instrument(ex)
                feed = feed_for(ws.WsBooks([inst]), inst)
                deliver(feed, ack(feed, feed.wire.commands()[0]))
                sock = Mock()
                sock.pending.return_value = 0
                sock.send.side_effect = len
                conn = feed.wire = wire.Wire(sock)
                start = feed.started + 21
                with patch.object(time, "monotonic", return_value=start):
                    feed.heartbeat(start)
                    sock.recv.return_value = _frame(10, b"old") * ws.FRAME_BUDGET + _frame(*pong)
                    with patch.object(time, "time", return_value=100):
                        conn.receive()
                    with patch.object(time, "time", return_value=101):
                        feed.service(wire.WRITE)
                        feed.service(0)
                    self.assertEqual(feed.ping_due, start + 5)
                    self.assertEqual(feed.ping_sent_at, 101)
                    # A matching Pong received exactly when the Ping was sent is valid.
                    sock.recv.return_value = _frame(*pong)
                    with patch.object(time, "time", return_value=101):
                        feed.service(wire.READ)
                    self.assertIsNone(feed.ping_due)

    def test_pong_deadline_uses_arrival_behind_frame_budget(self):
        for arrival, timely in ((104.9, True), (105.1, False)):
            with self.subTest(arrival=arrival):
                inst = instrument("binance")
                feed = feed_for(ws.WsBooks([inst]), inst)
                deliver(feed, ack(feed, feed.wire.commands()[0]))
                start = feed.started + 21
                with patch.object(time, "monotonic", return_value=start), patch.object(time, "time", return_value=100):
                    feed.heartbeat(start)
                sock = Mock()
                sock.pending.return_value = 0
                sock.recv.return_value = _frame(10, b"other") * (2 * ws.FRAME_BUDGET) + _frame(10, b"books")
                feed.wire = wire.Wire(sock)
                with patch.object(time, "time", return_value=arrival), \
                        patch.object(time, "monotonic", return_value=start + arrival - 100):
                    feed.wire.receive()
                now = start + 5.2
                feed.service(0)
                if not timely:
                    with self.assertRaises(TimeoutError):
                        feed.heartbeat(now)
                    continue
                for _ in range(2):
                    self.assertEqual(feed.ping_due, start + 5)
                    feed.heartbeat(now)
                    feed.service(0)
                self.assertIsNone(feed.ping_due)
                feed.heartbeat(now)

    def test_split_lengths_and_timestamp(self):
        for size in (0, 125, 126, 65535, 65536, wire.BUFFER_LIMIT + 19):
            with self.subTest(size=size):
                payload = b"x" * size
                frame = _frame(1, payload)
                chunks = [frame[:1], frame[1:2], frame[2:4], frame[4:9]]
                chunks += [frame[i:i + 49152] for i in range(9, len(frame), 49152)]
                conn = wire.Wire(Mock())
                chunks = [chunk for chunk in chunks if chunk]
                conn.sock.recv.side_effect = chunks
                for index in range(len(chunks)):
                    conn.receive()
                    event = conn.next_frame()
                    if index + 1 < len(chunks):
                        self.assertIsNone(event)
                self.assertEqual(event.data.encode(), payload)
                self.assertEqual(event.received_at, conn.received_at)

    def test_invalid_frames_and_bounded_compression(self):
        bad = [b"\xc1\x00", b"\x81\x80", b"\x09\x00", b"\x89\x7e", b"\x80\x00",
               b"\x81\x7e\x00\x01", b"\x81\x7f" + struct.pack("!Q", wire.MESSAGE_LIMIT + 1),
               _frame(2, b"plain binary"), _frame(1, b"\xff"), _frame(8, b"x"),
               _frame(2, gzip.compress(b"x" * (wire.BUFFER_LIMIT + 1))),
               _frame(2, zlib.compress(b"ok")[:-1]), _frame(2, gzip.compress(b"a") + b"trailing")]
        for data in bad:
            with self.subTest(header=data[:4]):
                conn = wire.Wire(Mock(), data, 123)
                with self.assertRaises((wire.ProtocolError, UnicodeError)):
                    conn.next_frame()
                self.assertTrue(conn.closed)
        for compress in (gzip.compress, zlib.compress):
            self.assertEqual(wire.Wire(Mock(), _frame(2, compress(b"{}")), 123).next_frame().data, "{}")
        conn = wire.Wire(Mock(), b" " * wire.BUFFER_LIMIT)
        conn.sock.recv.return_value = b"x"
        with self.assertRaises(wire.ProtocolError):
            conn.receive()
        self.assertTrue(conn.closed)

    def test_continuation_limit(self):
        conn = wire.Wire(Mock())
        for i in range(4):
            conn.buffer.extend(_frame(0 if i else 1, b"x" * wire.BUFFER_LIMIT, False))
            self.assertIsNone(conn.next_frame().data)
        conn.buffer.extend(_frame(0, b"x"))
        with self.assertRaisesRegex(wire.ProtocolError, "overflow"):
            conn.next_frame()

    def test_upgrade_rejects_bad_status_tokens_digest_and_extensions(self):
        key = b"a"
        digest = base64.b64encode(hashlib.sha1(key + wire.GUID).digest())
        good = (b"HTTP/1.1 101 OK\r\nConnection: upgrade\r\nUpgrade: websocket\r\n"
                b"Sec-WebSocket-Accept: " + digest)
        wire._validate_upgrade(good.replace(b"websocket", b"\t WebSocket \t"), key)
        for control in (b"\x0b", b"\x0c"):
            for value in (control + b"websocket", b"websocket" + control):
                with self.subTest(value=value), self.assertRaises(wire.ProtocolError):
                    wire._validate_upgrade(good.replace(b"websocket", value), key)
        for bad in (good.replace(b"101", b"200"), good.replace(b": upgrade", b": upgraded"),
                    good.replace(b"websocket", b"foo"), good.replace(b"websocket", b"websocket, h2c"),
                    good + b"\r\nUpgrade: websocket", good.replace(digest, b"wrong"),
                    good + b"\r\nSec-WebSocket-Extensions: permessage-deflate"):
            with self.assertRaises(wire.ProtocolError):
                wire._validate_upgrade(bad, key)

    def test_tls_want_directions_and_partial_writes(self):
        conn = wire.Wire(Mock())
        conn.queue(1, "subscription")
        size = conn.out_size
        conn.sock.send.side_effect = [ssl.SSLWantReadError(), 2, ssl.SSLWantWriteError(), size - 2]
        conn.flush()
        self.assertEqual(conn.want_send, selectors.EVENT_READ)
        conn.flush()
        self.assertEqual(conn.out_size, size - 2)
        conn.flush()
        self.assertEqual(conn.want_send, selectors.EVENT_WRITE)
        conn.flush()
        self.assertFalse(conn.out_size)
        conn.sock.recv.side_effect = [ssl.SSLWantWriteError(), ssl.SSLWantReadError(), _frame(1, b"ok")]
        conn.receive()
        self.assertEqual(conn.want_recv, selectors.EVENT_WRITE)
        conn.receive()
        self.assertEqual(conn.want_recv, selectors.EVENT_READ)
        conn.receive()
        self.assertEqual(conn.next_frame().data, "ok")


def instrument(ex, base="BTC", **overrides):
    raw = base + {"okx": "-USDT-SWAP", "gate": "_USDT"}.get(ex, "USDT")
    factor = "0.01" if ex in ("okx", "gate") else "1"
    return replace(Instrument(Market(ex, "future", raw), Spec(base, "USDT", factor, "1", "1", "1"),
                              raw, "0.1", category="crypto"), **overrides)


class _Recorder:
    def __init__(self):
        self.sent = []

    def check_send_timeout(self, now):
        pass

    def queue(self, op, text, *, priority=False, on_sent=None):
        self.sent.append((op, text))
        if on_sent:
            on_sent()

    def commands(self):
        return [json.loads(s) for op, s in self.sent if op == 1 and s.startswith("{")]


def feed_for(engine, inst, warming=False):
    shard, _ = engine._index[inst.market.key]
    feed = ws._Feed(engine, shard, _Recorder(), shard.epoch + int(warming))
    if warming:
        shard.warming = feed
    else:
        shard.active = feed
    feed.sync()
    return feed


def deliver(feed, msg, at=None):
    feed.handle(wire.Frame(1, json.dumps(msg), time.time() if at is None else at))


def ack(feed, command):
    ex = feed.ex
    if ex in ("binance", "aster"):
        return {"result": None, "id": command["id"]}
    if ex == "bybit":
        return {"op": command["op"], "success": True, "req_id": command["req_id"]}
    if ex == "gate":
        return {**command, "result": {"status": "success"}}
    return {"event": command["op"], "arg": command["args"][0],
            **({"id": command["id"]} if ex == "okx" else {})}


def snapshot(inst, stamp, bids=None, asks=None, u=10):
    ex, raw = inst.market.exchange, inst.market.raw_symbol
    bids = [["99", "1.5"], ["98", "2"]] if bids is None else bids
    asks = [["101", "2.5"], ["102", "3"]] if asks is None else asks
    if ex == "binance":
        return {"stream": raw.lower() + "@depth5@100ms", "data": dict(s=raw, T=stamp, u=u, b=bids, a=asks)}
    if ex == "aster":
        return {"stream": raw.lower() + "@depth5@100ms",
                "data": dict(s=raw, T=stamp, U=u, u=u, pu=max(0, u - 1), b=bids, a=asks)}
    if ex == "gate":
        return {"channel": "futures.obu", "result": dict(s="ob." + raw + ".50", t=stamp,
                                                         u=u, full=True, b=bids, a=asks)}
    if ex == "bybit":
        return {"topic": "orderbook.50." + raw, "type": "snapshot", "cts": stamp,
                "data": dict(s=raw, u=u, seq=u + 10, b=bids, a=asks)}
    arg = {"channel": "books5", "instId": raw}
    if ex == "bitget":
        arg["instType"] = "USDT-FUTURES"
    return {"arg": arg, "ts": stamp + 9999, "action": "snapshot",
            "data": [dict(ts=str(stamp), bids=bids, asks=asks)]}


class BookTests(unittest.TestCase):
    def test_align_tick_matches_fraction_divmod(self):
        prices = [Decimal(s) for s in (
            "0", "-0E+999", "2.5000", "-2.5001", "1.24999999999999999999999999999",
            "1.25000000000000000000000000001", "-1E-1000", "123456789E+1000",
        )] + [Fraction(5, 2), Fraction(-13, 7), Fraction(1, 10**1000), 3]
        for price in prices:
            for tick in (Fraction(1, 4), Fraction(3, 7), Fraction(7, 10**1001)):
                for upward in (False, True):
                    with self.subTest(price=price, tick=tick, upward=upward):
                        count, rem = divmod(Fraction(price), tick)
                        expected = (count + int(upward and bool(rem))) * tick
                        actual = _align_tick(price, tick, upward=upward)
                        self.assertIs(type(actual), Fraction)
                        self.assertEqual(actual.as_integer_ratio(), expected.as_integer_ratio())

        for special in ("NaN", "sNaN", "Infinity", "-Infinity"):
            price, tick = Decimal(special), Fraction(1, 4)
            with self.subTest(special=special):
                with self.assertRaises((ValueError, OverflowError)) as original:
                    divmod(Fraction(price), tick)
                with self.assertRaises(type(original.exception)):
                    _align_tick(price, tick, upward=True)

    def test_apply_preserves_quantity_precision_and_zero_levels(self):
        with localcontext() as ctx:
            ctx.prec = 6
            for factor in (1, Decimal("1"), Decimal("1.00"), Decimal("0.01")):
                for raw in ("1.2300", "1234567.89", 12, 0.1, Decimal("2E+3")):
                    with self.subTest(factor=factor, raw=raw):
                        table = {}
                        ws._apply(table, [{"p": "99", "s": raw}], factor, False)
                        expected = dec(raw) * factor
                        self.assertEqual(table[Decimal(99)].as_tuple(), expected.as_tuple())
                        ws._apply(table, [["99", "-0"]], factor, False)
                        self.assertEqual(table[Decimal(99)].as_tuple(), expected.as_tuple())
                        ws._apply(table, [["99", "0"], ["99", "0"]], factor, True)
                        self.assertEqual(table, {})
            ctx.traps[Inexact] = True
            with self.assertRaises(Inexact):
                ws._apply({}, [["99", "1.234567"]], 1, False)

    def test_apply_rejects_invalid_price_and_quantity(self):
        for raw in (True, False, None, [], "invalid", "NaN", Decimal("sNaN"), "Inf", float("-inf")):
            for row in ([raw, "0"], ["99", raw]):
                with self.subTest(row=row):
                    with self.assertRaises(ValueError) as original:
                        dec(raw)
                    with self.assertRaisesRegex(ValueError, str(original.exception)):
                        ws._apply({}, [row], 1, True)
        for row in (["0", "0"], ["-1", "0"], ["99", "-0.001"]):
            with self.subTest(row=row), self.assertRaisesRegex(ValueError, "invalid_level"):
                ws._apply({}, [row], Decimal("0.01"), True)

    def test_top_projects_five_and_retains_best_fifty(self):
        for size in (0, 4, 5, 49, 50, 51, 100):
            for reverse in (False, True):
                with self.subTest(size=size, reverse=reverse):
                    # Interleave the two halves so insertion order differs from price order.
                    keys = [Decimal(i) for i in (*range(0, size, 2), *range(1, size, 2))]
                    table = {p: p + 1 for p in keys}
                    ordered = sorted(table.items(), reverse=reverse)
                    self.assertEqual(ws._top(table, reverse), tuple(ordered[:5]))
                    self.assertEqual(table, dict(ordered[:50]))

    def test_delta_outside_top_five_skips_top_recompute_and_matches_exact_top(self):
        inst = instrument("bybit")
        state = ws._State(1, inst)
        snap = {
            "type": "snapshot",
            "data": {
                "s": "BTCUSDT", "u": 1, "seq": 10,
                "b": [[str(100 - i), "1"] for i in range(10)],
                "a": [[str(101 + i), "1"] for i in range(10)],
            },
            "cts": 1700000000000,
        }
        v1 = ws._book("bybit", state, snap["data"], snap, 1700000000.1, 1, 1700000000000)
        state.view = v1
        # Update only levels strictly worse than 5th bid (96) and 5th ask (105).
        delta_deep = {
            "type": "delta",
            "data": {"s": "BTCUSDT", "u": 2, "seq": 11, "b": [["90", "5"]], "a": [["112", "5"]]},
            "cts": 1700000000100,
        }
        with patch.object(ws, "_top", side_effect=AssertionError("recomputed_top")):
            v2 = ws._book("bybit", state, delta_deep["data"], delta_deep, 1700000000.2, 1, 1700000000100)
        self.assertEqual(v2.bids, v1.bids)
        self.assertEqual(v2.asks, v1.asks)
        state.view = v2
        # Deleting the 5th bid (96) MUST recompute top-5 and promote 95.
        delta_edge = {
            "type": "delta",
            "data": {"s": "BTCUSDT", "u": 3, "seq": 12, "b": [["96", "0"]], "a": []},
            "cts": 1700000000200,
        }
        v3 = ws._book("bybit", state, delta_edge["data"], delta_edge, 1700000000.3, 1, 1700000000200)
        self.assertEqual(v3.bids, ws._top(state.bids, True))
        self.assertEqual(v3.bids[4][0], Decimal("95"))
        self.assertEqual(v3.asks, v2.asks)

    def test_service_coalesces_same_key_updates_and_preserves_immediate_check_top(self):
        legs = [instrument("binance"), instrument("okx")]
        bus = CandidateBus(enter_bps=1)
        engine = ws.WsBooks(legs, bus=bus)
        feeds = [feed_for(engine, leg) for leg in legs]
        now = time.time()
        stamp = int(now * 1000)
        for leg, feed in zip(legs, feeds):
            deliver(feed, ack(feed, feed.wire.commands()[0]))
            deliver(feed, snapshot(leg, stamp, bids=[["100", "2"]], asks=[["100.1", "2"]]), at=now)
        # Register hedge on binance leg so check_top must still observe intermediate worse top!
        bus.register_hedge(legs[0].market.key, side="sell")
        sock = Mock()
        sock.pending.return_value = 0
        # Two updates for binance in one recv: first drops bid to 99 (worse!), second recovers to 100.5.
        f1 = _frame(1, json.dumps(snapshot(legs[0], stamp - 20, bids=[["99", "2"]], asks=[["100.1", "2"]], u=11)).encode())
        f2 = _frame(1, json.dumps(snapshot(legs[0], stamp - 10, bids=[["100.5", "2"]], asks=[["100.6", "2"]], u=12)).encode())
        sock.recv.return_value = f1 + f2
        feeds[0].wire = wire.Wire(sock)
        with patch.object(engine, "_update_candidates", wraps=engine._update_candidates) as upd:
            feeds[0].service(selectors.EVENT_READ)
            self.assertEqual(upd.call_count, 1)
        # Intermediate dip to 99 MUST have triggered maker_urgent via immediate check_top!
        self.assertTrue(bus.maker_urgent)
        # Final view (100.5) must have produced the candidate for okx->binance!
        cand = bus.pop()
        self.assertIsNotNone(cand)
        self.assertEqual(cand.sell_key, legs[0].market.key)

    def test_stale_view_short_circuits_and_clears_pending_candidate(self):
        legs = [instrument("binance"), instrument("okx")]
        bus = CandidateBus(enter_bps=1)
        engine = ws.WsBooks(legs, bus=bus)
        feeds = [feed_for(engine, leg) for leg in legs]
        now = time.time()
        stamp = int(now * 1000)
        for leg, feed, bid, ask in zip(legs, feeds, ("100", "105"), ("100.1", "105.1")):
            deliver(feed, ack(feed, feed.wire.commands()[0]))
            deliver(feed, snapshot(leg, stamp, bids=[[bid, "2"]], asks=[[ask, "2"]]), at=now)
        self.assertTrue(bus._pending)
        # Deliver a 5s-stale binance update -> must clear pending without calling bus.update()!
        with patch.object(bus, "update", side_effect=AssertionError("stale_called_update")):
            deliver(feeds[0], snapshot(legs[0], stamp - 5000, bids=[["100", "2"]], asks=[["100.1", "2"]], u=11), at=now)
        self.assertFalse(bus._pending)
        self.assertFalse(bus._crossings)

    def test_book_skew_uses_exact_exchange_ms_and_legacy_fallback(self):
        legs = [instrument("binance"), instrument("okx")]
        engine = ws.WsBooks(legs)
        # These adjacent millisecond stamps collapse to the same float seconds.
        base = 2**53
        now = (base + 1) / 1000
        for leg, stamp in zip(legs, (base, base + 1)):
            feed = feed_for(engine, leg)
            deliver(feed, ack(feed, feed.wire.commands()[0]))
            deliver(feed, snapshot(leg, stamp), now)
            state = feed.states[leg.market.raw_symbol]
            view = state.view
            self.assertIs(type(view.exchange_ms), int)
            self.assertEqual(view.exchange_ms, stamp)
            self.assertEqual(view.exchange_at, now)
        self.assertEqual(engine.read_books(legs, now, max_skew_ms=0.5)[1], "book_skew")
        self.assertIsNotNone(engine.read_books(legs, now, max_skew_ms=1)[0])
        state.view = ws.BookView(view.bids, view.asks, view.received_at, view.exchange_at,
                                 view.shard_epoch, view.slot_epoch)
        self.assertEqual(state.view.exchange_ms, 0)
        self.assertIsNotNone(engine.read_books(legs, now, max_skew_ms=0.5)[0])

    def test_gate_ack_must_match_request_operation_topic_and_epoch(self):
        btc, eth = instrument("gate"), instrument("gate", "ETH")
        engine = ws.WsBooks([btc, eth])
        feed = feed_for(engine, btc)
        first, second = feed.wire.commands()
        success = {"status": "success"}
        deliver(feed, {"id": second["id"], "result": success})
        deliver(feed, {**ack(feed, first), "payload": second["payload"]})
        self.assertFalse(feed.states[btc.market.raw_symbol].ack)
        self.assertTrue(feed.states[eth.market.raw_symbol].ack)
        stamp = int(time.time() * 1000)
        engine.replace_instrument(btc)
        deliver(feed, snapshot(btc, stamp))
        self.assertIsNone(feed.states[btc.market.raw_symbol].staged)
        feed.sync()
        unsub = feed.wire.commands()[-1]
        deliver(feed, {"id": first["id"], "result": success})
        deliver(feed, {**ack(feed, unsub), "event": "subscribe"})
        self.assertEqual(feed.wire.commands()[-1], unsub)
        deliver(feed, {"event": "unsubscribe", "payload": unsub["payload"], "result": success})
        self.assertEqual(feed.wire.commands()[-1], unsub)
        deliver(feed, snapshot(btc, stamp))
        self.assertIsNone(feed.states[btc.market.raw_symbol].staged)
        deliver(feed, ack(feed, unsub))
        sub = feed.wire.commands()[-1]
        self.assertEqual(sub["event"], "subscribe")
        deliver(feed, snapshot(btc, stamp, bids=[["90", "1"]], u=100))
        deliver(feed, {"id": unsub["id"], "result": success})
        self.assertFalse(feed.states[btc.market.raw_symbol].ack)
        late = ack(feed, first)
        del late["id"]
        deliver(feed, late)
        self.assertFalse(feed.states[btc.market.raw_symbol].ack)
        self.assertEqual(engine.read_books([btc], time.time()), (None, "book_epoch"))
        deliver(feed, {"id": sub["id"], "result": success})
        self.assertTrue(feed.states[btc.market.raw_symbol].ack)
        self.assertEqual(engine.read_books([btc], time.time())[0][0].bids[0], ["90", "0.01"])
        deliver(feed, {"channel": "futures.obu", "result": {
            "s": sub["payload"][0], "t": stamp, "U": 101, "u": 103, "b": [["91", "2"]]}})
        self.assertEqual(engine.read_books([btc], time.time())[0][0].bids, [["91", "0.02"], ["90", "0.01"]])
        self.assertFalse(feed.ids or feed.pending_topics)

    def test_same_connection_unsubscribe_fences_data_and_tracks_latest_configuration(self):
        for ex in ("binance", "bybit"):
            with self.subTest(ex=ex):
                inst = instrument(ex)
                engine = ws.WsBooks([inst])
                feed = feed_for(engine, inst)
                initial, = feed.wire.commands()
                deliver(feed, ack(feed, initial))
                stamp = int(time.time() * 1000)
                deliver(feed, snapshot(inst, stamp))
                engine.unsubscribe(inst.market.key)
                feed.sync()
                unsub = feed.wire.commands()[-1]
                replacement = replace(inst, tick="0.25")
                engine.replace_instrument(replacement)
                feed.sync()
                old = snapshot(inst, stamp, bids=[["95", "2"]], u=1000)
                deliver(feed, ack(feed, initial))
                deliver(feed, old)
                self.assertEqual(len(feed.wire.commands()), 2)
                self.assertTrue(feed.states[inst.market.raw_symbol].unsub_pending)
                self.assertIsNone(feed.states[inst.market.raw_symbol].staged)
                self.assertIsNone(feed.states[inst.market.raw_symbol].view)
                deliver(feed, ack(feed, unsub))
                sub = feed.wire.commands()[-1]
                self.assertEqual(len(feed.wire.commands()), 3)
                deliver(feed, ack(feed, unsub))
                deliver(feed, snapshot(inst, stamp, bids=[["96", "2"]], u=1))
                self.assertIsNone(feed.states[inst.market.raw_symbol].view)
                self.assertEqual(engine.read_books([replacement], time.time()), (None, "book_epoch"))
                deliver(feed, ack(feed, sub))
                if ex == "binance":
                    self.assertEqual(engine.read_books([replacement], time.time()), (None, "book_epoch"))
                else:
                    self.assertEqual(engine.read_books([replacement], time.time())[0][0].bids, [["96", "2"]])
                deliver(feed, snapshot(inst, stamp, u=2))
                books, token = engine.read_books([replacement], time.time())
                self.assertEqual(books[0].bids[0], ["99", "1.5"])
                self.assertEqual(token.epochs[0][-1], 2)

    def test_bybit_applies_two_deltas_before_subscribe_ack(self):
        inst = instrument("bybit")
        engine = ws.WsBooks([inst])
        feed = feed_for(engine, inst)
        sub, = feed.wire.commands()
        state = feed.states[inst.market.raw_symbol]
        stamp = int(time.time() * 1000)
        first = snapshot(inst, stamp)
        with patch.object(engine, "_publish", wraps=engine._publish) as publish:
            deliver(feed, {**first, "type": "delta"})
            self.assertIsNone(state.staged)
            deliver(feed, first)
            for u, bids, asks in ((11, [["99", "0"]], []), (12, [], [["101", "4"]])):
                delta = snapshot(inst, stamp, bids, asks, u=u)
                deliver(feed, {**delta, "type": "delta"})
            for rid in (None, "999"):
                reply = {"op": "subscribe", "success": True}
                if rid is not None:
                    reply["req_id"] = rid
                deliver(feed, reply)
                self.assertFalse(state.ack)
                self.assertIsNone(state.view)
                self.assertEqual(engine.read_books([inst], time.time()), (None, "book_epoch"))
            publish.assert_not_called()
            deliver(feed, ack(feed, sub))
            publish.assert_called_once()
        books, token = engine.read_books([inst], time.time())
        self.assertEqual(books[0].bids, [["98", "2"]])
        self.assertEqual(books[0].asks, [["101", "4"], ["102", "3"]])
        self.assertEqual((state.last_u, state.last_seq), (12, 22))
        self.assertEqual(token.revisions, (1,))
        self.assertIsNone(state.staged)

    def test_gate_gap_before_ack_discards_staged_depth(self):
        inst = instrument("gate")
        engine = ws.WsBooks([inst])
        feed = feed_for(engine, inst)
        sub, = feed.wire.commands()
        state = feed.states[inst.market.raw_symbol]
        stamp = int(time.time() * 1000)
        delta = {"channel": "futures.obu", "result": {
            "s": sub["payload"][0], "t": stamp, "U": 13, "u": 14, "b": [["99", "2"]]}}
        deliver(feed, delta)
        self.assertEqual(feed.wire.commands(), [sub])
        deliver(feed, snapshot(inst, stamp))
        self.assertIsNotNone(state.staged)
        deliver(feed, delta)
        self.assertEqual((state.staged, state.bids, state.asks), (None, None, None))
        self.assertTrue(feed.states[inst.market.raw_symbol].unsub_pending)
        deliver(feed, ack(feed, sub))
        self.assertEqual(engine.read_books([inst], time.time()), (None, "book_epoch"))

    def test_pre_ack_snapshots_must_arrive_after_subscribe_is_sent(self):
        for ex in ("gate", "bybit"):
            with self.subTest(ex=ex):
                inst = instrument(ex)
                raw = inst.market.raw_symbol
                engine = ws.WsBooks([inst])
                shard, _ = engine._index[inst.market.key]
                sock = Mock()
                sock.send.side_effect = len
                conn = wire.Wire(sock)
                feed = shard.active = ws._Feed(engine, shard, conn, shard.epoch)
                feed.sync()
                state = feed.states[raw]
                sub = ws._command(ex, "subscribe", [raw], state.request)
                packet = _frame(1, snapshot(inst, int(time.time() * 1000)))
                sock.recv.return_value = packet * 2
                conn.receive()
                feed.handle(conn.next_frame())  # Subscribe is still queued.
                self.assertIsNone(state.staged)
                sock.recv.return_value = packet
                conn.receive()
                conn.flush()
                for rx in (conn.rx_seq - 1, conn.rx_seq):
                    frame = conn.next_frame()
                    self.assertEqual(frame.rx_seq, rx)
                    feed.handle(frame)
                    self.assertIsNone(state.staged)
                deliver(feed, ack(feed, sub))
                self.assertTrue(state.ack)
                self.assertEqual(engine.read_books([inst], time.time()), (None, "book_epoch"))

    def test_pre_ack_split_snapshot_starting_before_subscribe_sent_is_rejected(self):
        for ex in ("gate", "bybit"):
            with self.subTest(ex=ex):
                inst = instrument(ex)
                raw = inst.market.raw_symbol
                engine = ws.WsBooks([inst])
                shard, _ = engine._index[inst.market.key]
                sock = Mock()
                sock.send.side_effect = len
                conn = wire.Wire(sock)
                feed = shard.active = ws._Feed(engine, shard, conn, shard.epoch)
                feed.sync()
                state = feed.states[raw]
                sub = ws._command(ex, "subscribe", [raw], state.request)
                raw_json = json.dumps(snapshot(inst, int(time.time() * 1000))).encode()
                split = len(raw_json) // 2
                head, tail = _frame(1, raw_json[:split], fin=False), _frame(0, raw_json[split:], fin=True)
                sock.recv.return_value = head
                conn.receive()
                self.assertIsNone(conn.next_frame().data)
                conn.flush()
                sock.recv.return_value = tail
                conn.receive()
                frame = conn.next_frame()
                self.assertGreater(frame.rx_seq, state.sub_after_rx)
                self.assertLessEqual(frame.start_rx_seq, state.sub_after_rx)
                feed.handle(frame)
                self.assertIsNone(state.staged)
                deliver(feed, ack(feed, sub))
                self.assertEqual(engine.read_books([inst], time.time()), (None, "book_epoch"))

    def test_pre_ack_gap_on_registered_hedge_resubscribes_without_wake(self):
        for ex in ("gate", "bybit"):
            with self.subTest(ex=ex):
                inst = instrument(ex)
                raw = inst.market.raw_symbol
                engine = ws.WsBooks([inst])
                bus = engine.bus
                bus.register_hedge(inst.market.key)
                seq = bus.hub.wake_seq
                feed = feed_for(engine, inst)
                state = feed.states[raw]
                stamp = int(time.time() * 1000)
                deliver(feed, snapshot(inst, stamp))
                self.assertIsNotNone(state.staged)
                if ex == "gate":
                    delta = snapshot(inst, stamp, u=12)
                    delta["result"].update(full=False, U=12)  # Missing update 11.
                else:
                    delta = {**snapshot(inst, stamp, u=10), "type": "delta"}  # Non-increasing u.
                deliver(feed, delta)
                self.assertEqual((state.view, state.staged, state.bids, state.asks), (None,) * 4)
                self.assertEqual((state.last_u, state.last_seq, state.stamp), (-1, -1, 0))
                self.assertTrue(feed.states[raw].unsub_pending)
                self.assertFalse(bus.maker_urgent)
                self.assertEqual(bus.hub.wait_next(seq, 0), (seq, set()))

    def test_gate_reconnect_isolates_late_ack_for_staged_snapshot(self):
        inst = instrument("gate")
        raw = inst.market.raw_symbol
        engine = ws.WsBooks([inst])
        old = feed_for(engine, inst)
        stamp = int(time.time() * 1000)
        deliver(old, snapshot(inst, stamp, u=100))
        self.assertIsNotNone(old.states[raw].staged)
        self.assertFalse(old.states[raw].ack)
        engine._detach(old)
        new = feed_for(engine, inst)
        state = new.states[raw]
        self.assertEqual(new.epoch, old.epoch + 1)
        self.assertIsNone(state.staged)
        self.assertIsNone(state.bids)
        deliver(new, snapshot(inst, stamp, bids=[["95", "1"]], u=1))
        self.assertIsNotNone(state.staged)
        deliver(old, ack(old, old.wire.commands()[0]))
        self.assertFalse(state.ack)
        self.assertIsNone(state.view)
        self.assertEqual(engine.read_books([inst], time.time()), (None, "book_epoch"))
        deliver(new, ack(new, new.wire.commands()[0]))
        books, token = engine.read_books([inst], time.time())
        self.assertEqual(books[0].bids, [["95", "0.01"]])
        self.assertEqual(token.epochs, ((inst.market.key, new.epoch, state.epoch),))
        self.assertEqual(token.revisions, (1,))

    def test_stale_bybit_snapshot_at_ack_requires_resubscribe(self):
        inst = instrument("bybit")
        engine = ws.WsBooks([inst])
        feed = feed_for(engine, inst)
        state = feed.states[inst.market.raw_symbol]
        bus = engine.bus
        bus.register_hedge(inst.market.key)
        seq = bus.hub.wake_seq
        stamp = int(time.time() * 1000)
        deliver(feed, snapshot(inst, stamp - 2000))
        self.assertIsNotNone(state.staged)
        deliver(feed, ack(feed, feed.wire.commands()[0]))
        self.assertTrue(state.ack)
        self.assertIsNone(state.staged)
        self.assertEqual((state.bids, state.asks, state.last_u, state.last_seq, state.stamp),
                         (None, None, -1, -1, 0))
        self.assertEqual(state.revision, 0)
        unsub = feed.wire.commands()[-1]
        self.assertEqual(unsub["op"], "unsubscribe")
        self.assertEqual(engine.read_books([inst], time.time()), (None, "book_epoch"))
        delta = {**snapshot(inst, stamp, [], [["101", "0"]], u=11), "type": "delta"}
        deliver(feed, delta)
        self.assertEqual(engine.read_books([inst], time.time()), (None, "book_epoch"))
        deliver(feed, ack(feed, unsub))
        sub = feed.wire.commands()[-1]
        self.assertEqual(sub["op"], "subscribe")
        deliver(feed, delta)
        self.assertEqual(engine.read_books([inst], time.time()), (None, "book_epoch"))
        self.assertFalse(bus.maker_urgent)
        self.assertEqual(bus.hub.wait_next(seq, 0), (seq, set()))
        deliver(feed, snapshot(inst, stamp, asks=[["105", "1"]], u=1))
        deliver(feed, ack(feed, sub))
        self.assertEqual(engine.read_books([inst], time.time())[0][0].asks, [["105", "1"]])

    def test_warming_bybit_batch_ack_releases_staged_books_for_rotation(self):
        legs = [instrument("bybit"), instrument("bybit", "ETH")]
        engine = ws.WsBooks(legs)
        active = feed_for(engine, legs[0])
        warming = feed_for(engine, legs[0], warming=True)
        stamp = int(time.time() * 1000)
        for leg in legs:
            deliver(warming, snapshot(leg, stamp))
        self.assertIsNone(engine._rotate(active.shard))
        deliver(warming, ack(warming, warming.wire.commands()[0]))
        self.assertEqual(engine.read_books(legs, time.time()), (None, "book_epoch"))
        self.assertIs(engine._rotate(active.shard), active)
        books, token = engine.read_books(legs, time.time())
        self.assertEqual(len(books), 2)
        self.assertEqual(token.revisions, (1, 1))

    def test_bybit_rejects_regressive_snapshot_and_unknown_type(self):
        for kind, u, seq in (("snapshot", 9, 21), ("snapshot", 11, 19), ("snapshot", 1, 21),
                             ("unknown", 1, 21), ("unknown", 11, 21), ("snapshot", 10, 20)):
            with self.subTest(kind=kind, u=u, seq=seq):
                inst = instrument("bybit")
                engine = ws.WsBooks([inst])
                feed = feed_for(engine, inst)
                deliver(feed, ack(feed, feed.wire.commands()[0]))
                stamp = int(time.time() * 1000)
                deliver(feed, snapshot(inst, stamp))
                msg = snapshot(inst, stamp, bids=[["96", "1"]], u=u)
                msg["type"], msg["data"]["seq"] = kind, seq
                deliver(feed, msg)
                self.assertIsNone(engine.read_books([inst], time.time())[0])
                self.assertEqual(feed.shard.slots[inst.market.raw_symbol].epoch, 1)
                self.assertEqual(feed.wire.commands()[-1]["op"], "unsubscribe")

    def test_read_books_rejects_invalid_bounds_and_checks_all_three_clocks(self):
        legs = [instrument(ex) for ex in ("okx", "bybit", "binance")]
        engine = ws.WsBooks(legs)
        now = time.time()
        stamp = int(now * 1000)
        for leg, age in zip(legs, (250, 0, 501)):
            feed = feed_for(engine, leg)
            deliver(feed, ack(feed, feed.wire.commands()[0]))
            deliver(feed, snapshot(leg, stamp - age), now)
        self.assertEqual(engine.read_books(legs, now, max_skew_ms=500)[1], "book_skew")
        self.assertIsNotNone(engine.read_books(legs, now, max_skew_ms=501)[0])
        for name in ("max_age", "max_skew_ms"):
            for value in (float("nan"), float("inf"), -float("inf"), 0, -1):
                with self.subTest(name=name, value=value):
                    self.assertIsNone(engine.read_books(legs[:1], now, **{name: value})[0])

    def test_wake_kinds_survive_candidate_and_independent_waiter_consumption(self):
        hub = WakeHub()
        hub.notify("maker_urgent")
        hub.notify("candidate")
        self.assertEqual(hub.wait_next(0, 0), (2, {"maker_urgent", "candidate"}))
        self.assertEqual(hub.wait_next(1, 0), (2, {"candidate"}))
        self.assertEqual(hub.wait_next(2, 0), (2, set()))
        self.assertEqual(hub.wait_next(0, 0), (2, {"maker_urgent", "candidate"}))

    def test_selector_wakes_registered_maker_when_only_pong_arrives(self):
        inst = instrument("binance")
        ready, done = threading.Event(), threading.Event()

        def handler(sock):
            _upgrade(sock)
            cmd = json.loads(_client_frame(sock)[1])
            reply = {"id": cmd["id"], "result": None}
            sock.sendall(_frame(1, reply) + _frame(1, snapshot(inst, int(time.time() * 1000))))
            self.assertTrue(ready.wait(3))
            while not done.wait(0.05):
                sock.sendall(_frame(10, b"books"))

        with _server(handler) as url:
            engine = ws.WsBooks([inst], urls={"binance": url}).start()
            try:
                book = _await(lambda: engine.read_books([inst], time.time())[0])[0]
                engine.bus.register_hedge(inst.market.key, max_age=0.4)
                ready.set()
                seq, kinds = engine.bus.hub.wait_next(0, 3)
                self.assertEqual(kinds, {"maker_urgent"})
                self.assertTrue(engine.bus.take_maker_urgent())
                self.assertIsNone(engine.read_books([inst], time.time(), max_age=0.4)[0])
                view = engine._hedge_view(inst.market.key)
                self.assertEqual(view.received_at, book.received_at)
                self.assertEqual(engine.bus.hub.wait_next(seq, 0.25), (seq, set()))
            finally:
                ready.set()
                done.set()
                engine.stop()

    def test_hedge_clock_fault_wakes_even_with_unchanged_top(self):
        for ex in ws.URLS:
            for offset in (-1500, 1000):
                with self.subTest(ex=ex, offset=offset):
                    inst = instrument(ex)
                    engine = ws.WsBooks([inst])
                    feed = feed_for(engine, inst)
                    deliver(feed, ack(feed, feed.wire.commands()[0]))
                    stamp = int(time.time() * 1000)
                    deliver(feed, snapshot(inst, stamp))
                    engine.bus.register_hedge(inst.market.key, "buy")
                    deliver(feed, snapshot(inst, stamp + offset, u=11))
                    self.assertIsNone(engine.read_books([inst], time.time())[0])
                    self.assertEqual(engine.bus.hub.wait_next(0, 0)[1], {"maker_urgent"})
                    self.assertTrue(engine.bus.take_maker_urgent())

    def test_received_and_exchange_deadlines_independently_disarm_and_rearm(self):
        inst = instrument("binance")
        engine = ws.WsBooks([inst])
        feed = feed_for(engine, inst)
        deliver(feed, ack(feed, feed.wire.commands()[0]))
        base = int(time.time())
        with patch.object(time, "time", return_value=base):
            engine.bus.register_hedge(inst.market.key)
            for index, (rx, tx) in enumerate(((base - 0.8, base), (base, base - 0.8))):
                deliver(feed, snapshot(inst, round(tx * 1000), u=10 + index), rx)
                self.assertFalse(engine.bus.maker_urgent)
                engine.bus.check_hedge(base + 0.25)
                self.assertTrue(engine.bus.take_maker_urgent())
                engine.bus.check_hedge(base + 0.26)
                self.assertFalse(engine.bus.maker_urgent)

    def test_same_top_refresh_latches_expiry_between_hedge_checks(self):
        for old_rx, old_tx in ((100.0, 100.25), (100.25, 100.0)):
            with self.subTest(rx=old_rx, tx=old_tx):
                inst = instrument("binance")
                engine = ws.WsBooks([inst])
                feed = feed_for(engine, inst)
                deliver(feed, ack(feed, feed.wire.commands()[0]))
                with patch.object(time, "time", return_value=100.25):
                    deliver(feed, snapshot(inst, round(old_tx * 1000)), old_rx)
                    engine.bus.register_hedge(inst.market.key, max_age=0.5)
                engine.bus.check_hedge(100.5)
                self.assertFalse(engine.bus.maker_urgent)
                with patch.object(time, "time", return_value=100.6):
                    deliver(feed, snapshot(inst, 100600, u=11), 100.55)
                self.assertIsNotNone(engine.read_books([inst], 100.6, max_age=0.5)[0])
                self.assertEqual(engine.bus.hub.wait_next(0, 0), (1, {"maker_urgent"}))
                self.assertTrue(engine.bus.take_maker_urgent())
                engine.bus.check_hedge(100.61)
                self.assertFalse(engine.bus.take_maker_urgent())

    def test_exact_tick_bound_and_later_leg_receipt_on_out_of_order_delivery(self):
        buy = instrument("binance", tick="0.1")
        sell = instrument("bybit", tick="0.3333333333333333333333333333")
        bus = CandidateBus(enter_bps=100, compatible=lambda a, b: a == buy and b == sell)
        engine = ws.WsBooks([buy, sell], bus=bus)
        b, s = feed_for(engine, buy), feed_for(engine, sell)
        for feed in (b, s):
            deliver(feed, ack(feed, feed.wire.commands()[0]))
        now = int(time.time())
        with patch.object(time, "time", return_value=now):
            deliver(b, snapshot(buy, now * 1000, [["0.9", "1"]], [["1.1", "1"]]), now - 0.1)
            deliver(s, snapshot(sell, now * 1000, [["0.8", "1"]], [["1", "1"]]), now - 0.2)
        with patch.object(time, "time", return_value=now + 0.1):
            deliver(s, snapshot(sell, now * 1000, [["0.8", "2"]], [["1", "1"]], u=11), now)
            item = bus.pop()
        self.assertIsNotNone(item)
        self.assertAlmostEqual(item.bounds[2], 4 / 3 / 1.1 - 1)
        self.assertEqual(item.first_seen_at, now - 0.1)
        self.assertEqual(item.enqueued_at, now)

    def test_common_unit_conversion_preserves_sub_tick_remainder(self):
        buy = instrument("binance", tick="0.1")
        sell = instrument("bybit", tick="3", quantity_multiplier="3")
        bus = CandidateBus(enter_bps=100, compatible=lambda a, b: a == buy and b == sell)
        engine = ws.WsBooks([buy, sell], bus=bus)
        stamp = int(time.time() * 1000)
        for inst, bid, ask in ((buy, "0.9", "1.5"), (sell, "2", "3." + "0" * 29 + "1")):
            feed = feed_for(engine, inst)
            deliver(feed, ack(feed, feed.wire.commands()[0]))
            deliver(feed, snapshot(inst, stamp, [[bid, "1"]], [[ask, "1"]]))
        self.assertAlmostEqual(bus.pop().bounds[2], 2 / 1.5 - 1)

    def test_five_protocols_against_rest_and_common_mapping(self):
        stamp = int(time.time() * 1000)
        now = stamp / 1000
        for ex in ws.URLS:
            inst = instrument(ex, "1000PEPE", canonical_base="PEPE", quantity_multiplier="1000")
            engine = ws.WsBooks([inst])
            feed = feed_for(engine, inst)
            cmd, = feed.wire.commands()
            raw = inst.market.raw_symbol
            if ex in ("binance", "aster"):
                assert cmd["params"] == [raw.lower() + "@depth5@100ms"]
            elif ex == "gate":
                assert cmd["channel"] == "futures.obu" and cmd["payload"] == ["ob." + raw + ".50"]
            elif ex == "bybit":
                assert cmd["args"] == ["orderbook.50." + raw]
            else:
                assert cmd["args"] == [snapshot(inst, stamp)["arg"]]
            msg = snapshot(inst, stamp)
            if ex == "okx":
                for side in ("bids", "asks"):
                    for level in msg["data"][0][side]:
                        level.extend(["0", "3"])
            deliver(feed, msg, now)
            assert engine.read_books([inst], now)[0] is None
            deliver(feed, ack(feed, cmd), now)
            if ex in ("binance", "aster", "bitget", "okx"):
                assert engine.read_books([inst], now) == (None, "book_epoch")
            deliver(feed, msg, now)
            books, token = engine.read_books([inst], now)
            assert token.epochs[0] == (inst.market.key, 1, 0)
            bids, asks = [["99", "1.5"], ["98", "2"]], [["101", "2.5"], ["102", "3"]]
            rest = {"binance": dict(T=stamp, bids=bids, asks=asks),
                    "aster": dict(T=stamp, bids=bids, asks=asks),
                    "gate": dict(update=now, bids=bids, asks=asks),
                    "okx": {"code": "0", "data": [dict(ts=stamp, bids=bids, asks=asks)]},
                    "bitget": {"code": "00000", "data": dict(ts=stamp, bids=bids, asks=asks)},
                    "bybit": {"retCode": 0, "result": dict(s=raw, cts=stamp, b=bids, a=asks)}}[ex]
            expected = inst.common_book(parse_execution_book(inst.market, inst.spec, rest, now))
            assert books == [expected]
            assert dec(books[0].bids[0][0]) == dec("0.099")
            assert dec(books[0].bids[0][1]) == (15 if ex in ("okx", "gate") else 1500)
            deliver(feed, msg, now + 0.7)
            assert engine.read_books([inst], now + 0.8)[0][0].received_at == now
            assert engine.read_books([inst], now + 1.001)[1] == "book_stale"
        assert ws.URLS["okx"] == "wss://ws.okx.com/ws/v5/public"
        assert ws.URLS["bitget"] == "wss://ws.bitget.com/v2/ws/public"


    def test_bitget_wire_bytes_and_shard_limits(self):
        members = [instrument("bitget", "X" * 90 + str(i)) for i in range(100)]
        engine = ws.WsBooks(members)
        assert [len(s.slots) for s in engine._shards] == [48, 48, 4]
        feed = feed_for(engine, members[0])
        messages = feed.wire.sent
        assert len(messages) > 1 and all(len(s.encode()) <= 4096 for _, s in messages)
        assert sum(len(cmd["args"]) for cmd in feed.wire.commands()) == 48
        for ex in ("binance", "gate", "okx", "bybit"):
            engine = ws.WsBooks([instrument(ex, str(i)) for i in range(81)])
            assert [len(s.slots) for s in engine._shards] == [80, 1]
        engine = ws.WsBooks(members[:49] + [instrument("okx", str(i)) for i in range(3)],
                            shard_size={"bitget": 80, "okx": 2})
        assert [len(s.slots) for s in engine._shards] == [48, 1, 2, 1]


    def test_gate_increment_gap_ack_barrier_and_new_full(self):
        inst = instrument("gate")
        engine = ws.WsBooks([inst])
        engine.bus.register_hedge(inst.market.key)
        feed = feed_for(engine, inst)
        stamp = int(time.time() * 1000)
        cmd = feed.wire.commands()[0]
        deliver(feed, ack(feed, cmd))
        deliver(feed, snapshot(inst, stamp))
        inc = {"channel": "futures.obu", "result": {"s": "ob.BTC_USDT.50", "U": 11, "u": 13, "t": stamp,
                                                     "b": [["99", "0"], ["98", "3.5"]]}}
        deliver(feed, inc)
        assert engine.read_books([inst], time.time())[0][0].bids == [["98", "0.035"]]
        inc["result"].update(U=15, u=15)
        deliver(feed, inc)
        unsub = feed.wire.commands()[-1]
        assert unsub["event"] == "unsubscribe"
        assert engine.bus.take_maker_urgent()
        deliver(feed, ack(feed, cmd))
        deliver(feed, snapshot(inst, stamp))
        assert engine.read_books([inst], time.time())[0] is None
        deliver(feed, ack(feed, unsub))
        sub = feed.wire.commands()[-1]
        assert sub["event"] == "subscribe"
        deliver(feed, ack(feed, cmd))
        deliver(feed, snapshot(inst, stamp))
        assert engine.read_books([inst], time.time())[0] is None
        deliver(feed, ack(feed, sub))
        assert engine.read_books([inst], time.time())[1].epochs[0][-1] == 1


    def test_bybit_delta_atomic_reset_and_regressions(self):
        inst = instrument("bybit")
        for fault in ("unbuilt", "u", "seq", "cross", "empty"):
            engine = ws.WsBooks([inst])
            feed = feed_for(engine, inst)
            deliver(feed, ack(feed, feed.wire.commands()[0]))
            stamp = int(time.time() * 1000)
            msg = snapshot(inst, stamp)
            if fault != "unbuilt":
                deliver(feed, msg)
                msg.update(type="delta")
                msg["data"].update(u=11, seq=20, b=[], a=[["101", "0"]])
                deliver(feed, msg)
                assert engine.read_books([inst], time.time())[0][0].asks == [["102", "3"]]
            msg["type"] = "delta"
            msg["data"].update(u=11 if fault == "u" else 12, seq=19 if fault == "seq" else 21,
                               b=[["103", "1"]] if fault == "cross" else [],
                               a=[["102", "0"]] if fault == "empty" else [])
            deliver(feed, msg)
            assert engine.read_books([inst], time.time())[0] is None
            unsub = feed.wire.commands()[-1]
            assert unsub["op"] == "unsubscribe"
            deliver(feed, ack(feed, unsub))
            sub = feed.wire.commands()[-1]
            assert sub["op"] == "subscribe"
            deliver(feed, ack(feed, sub))
            msg = snapshot(inst, stamp, u=1)
            msg["type"] = "delta"
            deliver(feed, msg)
            assert engine.read_books([inst], time.time())[0] is not None


    def test_selector_gate_loopback_gap_resubscribe_and_disconnect(self):
        inst = instrument("gate")
        inspected, disconnect = threading.Event(), threading.Event()

        def handler(sock):
            _upgrade(sock, headers={"X-Gate-Size-Decimal": "1"})
            op, payload = _client_frame(sock)
            cmd = json.loads(payload)
            assert op == 1 and cmd["payload"] == ["ob.BTC_USDT.50"]

            def response(command):
                return {"id": command["id"], "result": {"status": "success"}}

            stamp = int(time.time() * 1000)
            sock.sendall(_frame(1, response(cmd)) + _frame(1, snapshot(inst, stamp)))
            assert inspected.wait(4)
            gap = {"channel": "futures.obu", "result": {"s": "ob.BTC_USDT.50", "U": 90, "u": 91,
                                                         "t": stamp, "b": [["99", "7"]]}}
            sock.sendall(_frame(1, gap))
            unsub = json.loads(_client_frame(sock)[1])
            sock.sendall(_frame(1, response(unsub)))
            sub = json.loads(_client_frame(sock)[1])
            assert [c["event"] for c in (unsub, sub)] == ["unsubscribe", "subscribe"]
            stamp = int(time.time() * 1000)
            sock.sendall(_frame(1, response(unsub)) + _frame(1, response(sub))
                         + _frame(1, snapshot(inst, stamp, bids=[["97", "5"]])))
            assert disconnect.wait(4)
            sock.sendall(b"\xc1\x00")  # 非法 RSV，整个分片失效。

        with _server(handler) as url:
            engine = ws.WsBooks([inst], urls={"gate": url})
            engine.bus.register_hedge(inst.market.key)
            engine.start()
            try:
                books = _await(lambda: engine.read_books([inst], time.time())[0])
                assert books[0].bids[0] == ["99", "0.015"]
                inspected.set()
                _await(lambda: engine.read_books([inst], time.time())[0] and
                       engine.read_books([inst], time.time())[0][0].bids[0][0] == "97")
                assert engine.bus.take_maker_urgent()
                disconnect.set()
                _await(lambda: engine.bus.maker_urgent)
                assert engine.read_books([inst], time.time())[0] is None
                assert engine._shards[0].epoch == 2 and engine._thread.is_alive()
            finally:
                inspected.set()
                disconnect.set()
                engine.stop()


    def test_shard_epoch_constant_time_and_late_old_connection(self):
        members = [instrument("binance", str(i)) for i in range(80)]
        engine = ws.WsBooks(members)
        old = feed_for(engine, members[0])
        deliver(old, ack(old, old.wire.commands()[0]))
        stamp = int(time.time() * 1000)
        for inst in members:
            deliver(old, snapshot(inst, stamp))
        assert all(engine.read_books([i], time.time())[0] for i in members)
        shard = old.shard

        class NoScan(dict):
            def __iter__(self):
                raise AssertionError("shard_invalidation_scanned_slots")
            values = items = keys = __iter__

        shard.slots = NoScan(shard.slots)
        engine.bus.register_hedge(members[-1].market.key)
        engine._detach(old)
        assert engine.bus.maker_urgent and shard.epoch == 2
        assert sum(engine.read_books([i], time.time())[0] is not None for i in members) == 0
        shard.slots = {i.market.raw_symbol: shard.keys[i.market.key] for i in members}
        new = feed_for(engine, members[0])
        inst = members[0]
        deliver(old, snapshot(inst, stamp, u=200))
        deliver(new, snapshot(inst, stamp))
        assert engine.read_books([inst], time.time())[0] is None
        deliver(new, ack(new, new.wire.commands()[0]))
        deliver(new, snapshot(inst, stamp, bids=[["98", "3"]]))
        deliver(old, snapshot(inst, stamp, u=201))
        books, token = engine.read_books([inst], time.time())
        assert books[0].bids == [["98", "3"]] and token.epochs == ((inst.market.key, 2, 0),)


    def test_bitget_changes_require_current_ack_and_spec(self):
        inst = instrument("bitget")
        engine = ws.WsBooks([inst])
        feed = feed_for(engine, inst)
        old = feed.wire.commands()[0]
        replacement = replace(inst, tick="0.25")
        engine.replace_instrument(replacement)
        feed.sync()
        unsub, sub = feed.wire.commands()[-2:]
        msg = snapshot(inst, int(time.time() * 1000))
        wrong = ack(feed, old)
        wrong["arg"] = {**wrong["arg"], "instType": "SPOT"}
        deliver(feed, wrong)
        deliver(feed, ack(feed, old))
        deliver(feed, msg)
        assert engine.read_books([replacement], time.time())[0] is None
        deliver(feed, ack(feed, unsub))
        deliver(feed, msg)
        assert engine.read_books([replacement], time.time())[0] is None
        deliver(feed, ack(feed, sub))
        deliver(feed, msg)
        assert engine.read_books([inst], time.time())[0] is None
        assert engine.read_books([replacement], time.time())[0] is not None
        engine.unsubscribe(inst.market.key)
        assert engine.read_books([replacement], time.time())[0] is None
        feed.sync()
        assert feed.wire.commands()[-1]["op"] == "unsubscribe"


    def test_clock_age_skew_and_binance_sequence(self):
        buy, sell = instrument("binance"), instrument("okx")
        engine = ws.WsBooks([buy, sell])
        stamp = int(time.time() * 1000)
        now = stamp / 1000
        b, s = feed_for(engine, buy), feed_for(engine, sell)
        for feed in (b, s):
            deliver(feed, ack(feed, feed.wire.commands()[0]))
        deliver(b, snapshot(buy, stamp), now)
        deliver(s, snapshot(sell, stamp - 501), now)
        assert engine.read_books([buy, sell], now)[1] == "book_skew"
        deliver(s, snapshot(sell, stamp - 500), now)
        assert engine.read_books([buy, sell], now)[0]
        assert engine.read_books([buy], now - 0.01)[0] is None
        deliver(b, snapshot(buy, stamp + 100, u=11), now)
        assert engine.read_books([buy], now)[1] == "book_stale"
        deliver(b, snapshot(buy, stamp - 1500, u=12), now)
        assert engine.read_books([buy], now)[1] == "book_stale"
        deliver(b, snapshot(buy, stamp, u=11), now)
        assert engine.read_books([buy], now)[0] is None
        assert b.shard.slots[buy.market.raw_symbol].epoch == 1


    def test_heartbeat_pong_deadline_and_no_receipt_refresh(self):
        for ex in ws.URLS:
            inst = instrument(ex)
            engine = ws.WsBooks([inst])
            feed = feed_for(engine, inst)
            deliver(feed, ack(feed, feed.wire.commands()[0]))
            now = time.time()
            deliver(feed, snapshot(inst, int(now * 1000)), now)
            base = max(feed.last_rx, feed.last_ping)
            with patch.object(time, "monotonic", return_value=base + 20.1):
                feed.heartbeat(base + 20.1)
            expected = {"okx": "ping", "bitget": "ping", "binance": b"books", "aster": b"books"}
            if ex in expected:
                assert feed.wire.sent[-1][1] == expected[ex]
            elif ex == "gate":
                assert feed.wire.commands()[-1]["channel"] == "futures.ping"
            else:
                assert feed.wire.commands()[-1] == {"op": "ping"}
            assert feed.ping_due is not None
            before = engine.read_books([inst], now)[0][0].received_at
            feed.last_rx = feed.ping_due - 0.1
            with self.assertRaisesRegex(TimeoutError, "heartbeat"):
                feed.heartbeat(feed.ping_due + 0.01)
            if ex == "bybit":
                deliver(feed, {"op": "ping", "ret_msg": "pong", "success": True})
            elif ex == "gate":
                deliver(feed, {"channel": "futures.pong"})
            else:
                feed.handle(wire.Frame(10 if ex in ("binance", "aster") else 1,
                                       b"books" if ex in ("binance", "aster") else "pong", now + 1))
            assert feed.ping_due is None
            assert engine.read_books([inst], now)[0][0].received_at == before == now
            assert engine.read_books([inst], now + 1.1)[1] == "book_stale"


    def test_selector_budget_counts_physical_frames_and_preserves_timestamp(self):
        inst = instrument("binance")
        engine = ws.WsBooks([inst])
        feed = feed_for(engine, inst)
        sock, peer = socket.socketpair()
        with sock, peer:
            first = _frame(1, b"x", False)
            controls = _frame(9, b"probe") * 35
            feed.wire = wire.Wire(sock, first + controls, 123)
            feed.service(0)
            assert feed.more and len(feed.wire.controls) == 31
            assert len(feed.wire.buffer) == 4 * len(_frame(9, b"probe"))
            feed.service(0)
            assert not feed.more and len(feed.wire.controls) == 35
            assert feed.wire.received_at == 123


    def test_warm_rotation_only_after_fresh_snapshot_and_ack(self):
        inst = instrument("binance")
        engine = ws.WsBooks([inst])
        old = feed_for(engine, inst)
        stamp = int(time.time() * 1000)
        now = stamp / 1000
        deliver(old, ack(old, old.wire.commands()[0]))
        deliver(old, snapshot(inst, stamp), now)
        new = feed_for(engine, inst, warming=True)
        deliver(new, snapshot(inst, stamp), now)
        assert engine._rotate(old.shard, now) is None
        deliver(new, ack(new, new.wire.commands()[0]))
        deliver(new, snapshot(inst, stamp - 3000), now)
        assert engine._rotate(old.shard, now) is None
        assert engine.read_books([inst], now)[1].epochs[0][1] == 1
        deliver(new, snapshot(inst, stamp, u=11), now)
        assert engine._rotate(old.shard, now) is old
        assert engine.read_books([inst], now)[1].epochs[0][1] == 2


    def test_wake_seq_before_wait_and_broadcast(self):
        hub = WakeHub()
        assert hub.notify("early") == 1 and hub.wait_next(0, 0) == (1, {"early"})
        assert hub.wait_next(1, 0.001) == (1, set())
        barrier, results = threading.Barrier(3), queue.Queue()

        def wait():
            barrier.wait()
            results.put(hub.wait_next(1, 1))

        workers = [threading.Thread(target=wait) for _ in range(2)]
        for t in workers:
            t.start()
        barrier.wait()
        hub.notify("candidate")
        for t in workers:
            t.join(2)
        assert [results.get_nowait(), results.get_nowait()] == [(2, {"candidate"})] * 2


    def test_maker_bounds_depth_updates_first_crossing_and_urgent(self):
        buy, sell = instrument("binance", tick="1"), instrument("bybit", tick="1")
        pair = (buy.market.key, sell.market.key)
        bus = CandidateBus(capacity=1, enter_bps=10, exit_bps=1,
                           compatible=lambda a, b: (a.market.key, b.market.key) == pair)
        engine = ws.WsBooks([buy, sell], bus=bus)
        b, s = feed_for(engine, buy), feed_for(engine, sell)
        for feed in (b, s):
            deliver(feed, ack(feed, feed.wire.commands()[0]))
        stamp = int(time.time() * 1000) - 100

        def buy_update(step, second="3", bid="99.6", ask="101.9"):
            deliver(b, snapshot(buy, stamp + step, [[bid, "1"], ["90", second]], [[ask, "1"]], step + 10),
                    (stamp + step) / 1000)

        def sell_update(step, bid, ask):
            deliver(s, snapshot(sell, stamp + step, [[bid, "1"]], [[ask, "1"]], step + 10),
                    (stamp + step) / 1000)

        buy_update(0)
        sell_update(1, "100", "102.1")
        seq = bus.hub.wake_seq
        assert seq > 0
        buy_update(2, second="7")
        assert bus.hub.wait_next(seq, 0)[0] > seq
        item = bus.pop()
        assert item.first_seen_at == (stamp + 1) / 1000 and item.received_at == (stamp + 2) / 1000
        taker, buy_maker, sell_maker = item.bounds
        assert taker < 0 and abs(buy_maker - (100 / 99 - 1)) < 1e-12
        assert abs(sell_maker - (103 / 101.9 - 1)) < 1e-12
        assert bus.pop() is None
        # 队列取空后，单纯微幅动价防抖；二至五档量变仍可再次唤醒。
        buy_update(3, second="7", bid="99.6001")
        assert bus.pop() is None
        buy_update(4, second="8")
        assert bus.pop().first_seen_at == (stamp + 1) / 1000
        sell_update(5, "94", "95")
        assert bus.pop() is None
        sell_update(6, "100", "102.1")
        bus.register_hedge(sell.market.key, "sell")
        seq = bus.hub.wake_seq
        sell_update(7, "99.99999", "102.1")
        assert bus.maker_urgent and bus.hub.wait_next(seq, 0)[0] > seq
        assert bus.pop().first_seen_at == (stamp + 6) / 1000
        assert bus.take_maker_urgent() and not bus.take_maker_urgent()
        buy_update(8, second="9")
        engine._detach(s)
        assert bus.take_maker_urgent() and bus.pop() is None


    def test_capacity_eviction_never_evicts_maker_signal(self):
        members = [instrument(ex) for ex in ("binance", "bybit", "okx")]
        bus = CandidateBus(capacity=1)
        engine = ws.WsBooks(members, bus=bus)
        bus.register_hedge(members[0].market.key)
        feeds = [feed_for(engine, i) for i in members]
        stamp = int(time.time() * 1000)
        for inst, feed, price in zip(members, feeds, ("90", "95", "100")):
            deliver(feed, ack(feed, feed.wire.commands()[0]))
            deliver(feed, snapshot(inst, stamp, bids=[[price, "1"]], asks=[["101", "1"]]))
        assert len(bus._pending) == 1
        engine._detach(feeds[0])
        deliver(feeds[2], snapshot(members[2], stamp, bids=[["100.1", "1"]], asks=[["101", "3"]]))
        assert bus.maker_urgent and len(bus._pending) <= 1
        assert bus.take_maker_urgent()


    def test_multiple_recv_batches_keep_frame_completion_times(self):
        conn = wire.Wire(Mock(), _frame(1, b"one") + _frame(1, b"two")[:-1], 101)
        conn.sock.recv.side_effect = [b"o" + _frame(1, b"x", False), _frame(9, b"") + _frame(0, b"y")]
        with patch.object(wire.time, "time", side_effect=[102, 103]):
            conn.receive()
            conn.receive()
        actual = [conn.next_frame() for _ in range(5)]
        assert [(f.data, f.received_at) for f in actual] == [
            ("one", 101), ("two", 102), (None, 102), (b"", 103), ("xy", 103)]


    def test_fairness_backlog_overflow_disconnects(self):
        inst = instrument("okx")
        engine = ws.WsBooks([inst])
        feed = feed_for(engine, inst)
        sock = Mock()
        sock.pending.return_value = 0
        sock.recv.return_value = _frame(10, b"xx") * 16384  # 每个收包包含 16384 个控制帧。
        feed.wire = wire.Wire(sock)
        with self.assertRaisesRegex(wire.ProtocolError, "receive_overflow"):
            for _ in range(12):
                feed.service(selectors.EVENT_READ)
        assert feed.wire.closed


    def test_exact_raw_identity_and_positive_exchange_clock(self):
        for ex in ws.URLS:
            inst = instrument(ex)
            engine = ws.WsBooks([inst])
            feed = feed_for(engine, inst)
            deliver(feed, ack(feed, feed.wire.commands()[0]))
            correct = snapshot(inst, int(time.time() * 1000))
            if ex in ("binance", "aster", "bybit"):
                correct["data"]["s"] = "OTHERUSDT"
                with self.assertRaisesRegex(wire.ProtocolError, "symbol_mismatch"):
                    deliver(feed, correct)
            else:
                if ex == "gate":
                    correct["result"]["s"] = "ob.OTHER_USDT.50"
                else:
                    correct["arg"]["channel"] = "books"
                deliver(feed, correct)
            assert engine.read_books([inst], time.time())[0] is None
            deliver(feed, snapshot(inst, 0))
            assert engine.read_books([inst], time.time())[0] is None
            assert feed.shard.slots[inst.market.raw_symbol].epoch == 1


    def test_gate_depth_projection_and_unbuilt_delta(self):
        inst = instrument("gate")
        engine = ws.WsBooks([inst])
        feed = feed_for(engine, inst)
        stamp = int(time.time() * 1000)
        deliver(feed, ack(feed, feed.wire.commands()[0]))
        delta = {"channel": "futures.obu", "result": {"t": stamp, "U": 11, "u": 11, "s": "ob.BTC_USDT.50",
                                                       "b": [["100", "0"]]}}
        deliver(feed, delta)
        assert feed.shard.slots[inst.market.raw_symbol].epoch == 1
        for event in ("unsubscribe", "subscribe"):
            cmd = feed.wire.commands()[-1]
            assert cmd["event"] == event
            deliver(feed, ack(feed, cmd))
        bids = [[str(p), "0.5"] for p in range(100, 50, -1)]
        asks = [[str(p), "1.25"] for p in range(101, 151)]
        deliver(feed, snapshot(inst, stamp, bids, asks))
        deliver(feed, delta)
        book = engine.read_books([inst], time.time())[0][0]
        assert [int(p) for p, q in book.bids] == [99, 98, 97, 96, 95]
        assert [int(p) for p, q in book.asks] == [101, 102, 103, 104, 105]
        assert all(dec(q) == dec("0.005") for _, q in book.bids)


    def test_single_profitable_maker_side_independently_wakes(self):
        for bids_asks, winner in [(("90", "101", "100", "100.5"), 1),
                                  (("100", "101", "99", "110"), 2)]:
            buy, sell = instrument("binance"), instrument("okx")
            bus = CandidateBus(enter_bps=1, compatible=lambda a, b: a == buy and b == sell)
            engine = ws.WsBooks([buy, sell], bus=bus)
            stamp = int(time.time() * 1000)
            for index, inst in enumerate((buy, sell)):
                feed = feed_for(engine, inst)
                deliver(feed, ack(feed, feed.wire.commands()[0]))
                bid, ask = bids_asks[2 * index:2 * index + 2]
                deliver(feed, snapshot(inst, stamp, [[bid, "1"]], [[ask, "1"]]))
            bounds = bus.pop().bounds
            assert [i for i, value in enumerate(bounds) if value > 0.0001] == [winner]


    def test_tokens_and_external_mutation_never_alias_internal_book(self):
        inst = instrument("binance")
        engine = ws.WsBooks([inst])
        feed = feed_for(engine, inst)
        deliver(feed, ack(feed, feed.wire.commands()[0]))
        stamp = int(time.time() * 1000)
        now = stamp / 1000
        deliver(feed, snapshot(inst, stamp), now)
        books, first = engine.read_books([inst], now)
        books[0].bids.clear()
        assert engine.read_books([inst], now)[0][0].bids
        deliver(feed, snapshot(inst, stamp, u=20), now)
        assert first != engine.read_books([inst], now)[1]
        inst.quantity_multiplier = "1000"
        assert engine.read_books([inst], now)[0] is None
        assert engine.read_books([replace(inst, quantity_multiplier="1")], now)[0][0].bids[0][0] == "99"


    def test_retiring_wire_failure_leaves_other_shard_publishing(self):
        for failure in ("overflow", "protocol", "write"):
            with self.subTest(failure=failure):
                bad, good = instrument("okx"), instrument("binance")
                engine = ws.WsBooks([bad, good])
                retired, bad_peer = socket.socketpair()
                active, good_peer = socket.socketpair()
                with retired, bad_peer, active, good_peer:
                    for sock in (active, retired):
                        sock.setblocking(False)
                    good_peer.settimeout(3)
                    retiring = wire.Wire(retired)
                    wires = {ws.URLS["okx"]: retiring, ws.URLS["binance"]: wire.Wire(active)}

                    def dial(url, **kwargs):
                        if url not in wires:
                            raise OSError("test reconnect")
                        return wires.pop(url)

                    # Model a TLS read that needs writable readiness after peer Close.
                    next_frame = retiring.next_frame
                    receive = retiring.receive
                    flush = retiring.flush

                    def read_frame():
                        frame = next_frame()
                        if retiring.closing and failure != "write":
                            retiring.want_recv = wire.WRITE
                        return frame

                    def read_retiring():
                        if retiring.closing and failure == "protocol":
                            raise wire.ProtocolError("retiring read")
                        if retiring.closing and failure == "overflow":
                            bad_peer.sendall(b"xxx")
                            with patch.object(wire, "BUFFER_LIMIT", len(retiring.buffer) + 2):
                                receive()
                            return
                        receive()

                    def write_retiring():
                        if retiring.closing and failure == "write":
                            raise OSError("retiring write")
                        flush()

                    with patch.object(wire, "connect", side_effect=dial), \
                            patch.object(retiring, "next_frame", side_effect=read_frame), \
                            patch.object(retiring, "receive", side_effect=read_retiring), \
                            patch.object(retiring, "flush", side_effect=write_retiring):
                        engine.start()
                        try:
                            cmd = json.loads(_client_frame(good_peer)[1])
                            good_peer.sendall(_frame(1, {"id": cmd["id"], "result": None})
                                              + _frame(1, snapshot(good, int(time.time() * 1000))))
                            _await(lambda: engine.read_books([good], time.time())[0])
                            bad_peer.sendall(_frame(8, b"") + b"trailing bytes")
                            _await(lambda: retiring.closed)
                            good_peer.sendall(_frame(1, snapshot(good, int(time.time() * 1000),
                                                                 bids=[["98", "1"]], u=11)))

                            def updated():
                                books, _ = engine.read_books([good], time.time())
                                return books and books[0].bids[0][0] == "98"

                            _await(updated)
                            self.assertTrue(engine._thread.is_alive())
                            if failure == "overflow":
                                self.assertFalse(retiring.buffer)
                        finally:
                            engine.stop()

    def test_selector_reconnect_new_ack_and_snapshot(self):
        inst = instrument("binance")
        release, done = threading.Event(), threading.Event()
        errors = queue.Queue()
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(5)
            url = f"ws://127.0.0.1:{listener.getsockname()[1]}/public/stream"

            def serve():
                try:
                    for phase in range(2):
                        peer, _ = listener.accept()
                        with peer:
                            peer.settimeout(4)
                            _upgrade(peer)
                            cmd = json.loads(_client_frame(peer)[1])
                            msg = snapshot(inst, int(time.time() * 1000), [[str(90 + phase), "1"]], [["100", "1"]])
                            peer.sendall(_frame(1, {"result": None, "id": cmd["id"]}) + _frame(1, msg))
                            assert (done if phase else release).wait(4)
                except BaseException as exc:
                    errors.put(exc)

            worker = threading.Thread(target=serve, daemon=True)
            worker.start()
            engine = ws.WsBooks([inst], urls={"binance": url}).start()
            try:
                _await(lambda: engine.read_books([inst], time.time())[0])
                release.set()
                _await(lambda: engine._shards[0].epoch == 2)
                assert engine.read_books([inst], time.time())[0] is None
                books = _await(lambda: engine.read_books([inst], time.time())[0])
                assert books[0].bids == [["91", "1"]]
            finally:
                release.set()
                done.set()
                engine.stop()
                worker.join(5)
            assert not worker.is_alive()
            if not errors.empty():
                raise errors.get()


    def test_cutover_after_disconnect_recovers_each_ready_slot(self):
        first, second = instrument("binance"), instrument("binance", "ETH")
        engine = ws.WsBooks([first, second])
        old = feed_for(engine, first)
        new = feed_for(engine, first, warming=True)
        stamp = int(time.time() * 1000)
        now = stamp / 1000
        deliver(new, ack(new, new.wire.commands()[0]))
        deliver(new, snapshot(first, stamp), now)
        assert engine._rotate(old.shard, now) is None
        engine._detach(old)
        engine._rotate(old.shard, now)
        assert engine.read_books([first], now)[1].epochs[0][1] == 2
        assert engine.read_books([second], now)[0] is None
        deliver(new, snapshot(second, stamp), now)
        assert engine.read_books([second], now)[0]


    def test_pair_edges_use_confirmed_mapping_and_common_tick(self):
        buy = instrument("binance", "1000PEPE", canonical_base="PEPE", quantity_multiplier="1000",
                         mapping_id="pepe", tick="1")
        sell = instrument("bybit", "PEPE", mapping_id="pepe", tick="0.001")
        unrelated = instrument("okx", "PEPE", mapping_id="different")
        engine = ws.WsBooks([buy, sell, unrelated])
        bus = engine.bus
        keys = {edge[0] for edge in bus._edges[buy.market.key]}
        assert keys == {(buy.market.key, sell.market.key), (sell.market.key, buy.market.key)}
        stamp = int(time.time() * 1000)
        for inst, bid, ask in [(buy, "99.9", "103"), (sell, "0.100", "0.102")]:
            feed = feed_for(engine, inst)
            deliver(feed, ack(feed, feed.wire.commands()[0]))
            deliver(feed, snapshot(inst, stamp, [[bid, "1"]], [[ask, "1"]]))
        candidates = [item for item in iter(bus.pop, None) if item.buy_key == buy.market.key]
        assert len(candidates) == 1
        bounds = candidates[0].bounds
        assert bounds[0] < 0 and bounds[2] < 0
        assert abs(bounds[1] - (0.100 / 0.099 - 1)) < 1e-12


    def test_tls_untrusted_peer_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            server, _ = _tls(Path(directory))

        def handler(sock):
            with self.assertRaises((ssl.SSLError, ConnectionResetError)):
                server.wrap_socket(sock, server_side=True)

        with _server(handler) as url:
            with self.assertRaises(ssl.SSLCertVerificationError):
                wire.connect(url.replace("ws://", "wss://"))


    def test_tls_receive_drains_multiple_records_in_one_service_and_coalesces(self):
        inst_a, inst_b = instrument("binance"), instrument("okx")
        engine = ws.WsBooks([inst_a, inst_b])
        feed_a, feed_b = feed_for(engine, inst_a), feed_for(engine, inst_b)
        now = time.time()
        stamp = int(now * 1000)
        for feed, inst in ((feed_a, inst_a), (feed_b, inst_b)):
            deliver(feed, ack(feed, feed.wire.commands()[0]))
            deliver(feed, snapshot(inst, stamp, [["100", "2"]], [["100.1", "2"]], u=10), at=now)
        with tempfile.TemporaryDirectory() as directory:
            server_ctx, client_ctx = _tls(Path(directory))
            raw_s, raw_c = socket.socketpair()
            server_sock = [None]

            def handshake_server():
                server_sock[0] = server_ctx.wrap_socket(raw_s, server_side=True)

            t = threading.Thread(target=handshake_server)
            t.start()
            client_tls = client_ctx.wrap_socket(raw_c, server_hostname="127.0.0.1")
            t.join(5)
            srv = server_sock[0]
            try:
                client_tls.setblocking(False)
                feed_a.wire = wire.Wire(client_tls)
                # 连续发送 10 条独立 TLS 记录（每条 1 帧行情），验证单次 service 完整排空并合并候选更新。
                for step in range(1, 11):
                    bid = f"{100 + step * 0.1:.1f}"
                    ask = f"{100.1 + step * 0.1:.1f}"
                    payload = json.dumps(snapshot(inst_a, stamp + step, [[bid, "2"]], [[ask, "2"]], u=10 + step)).encode()
                    srv.sendall(_frame(1, payload))
                time.sleep(0.05)
                with patch.object(engine, "_update_candidates", wraps=engine._update_candidates) as upd:
                    feed_a.service(selectors.EVENT_READ)
                    self.assertEqual(upd.call_count, 1)
                books, _ = engine.read_books([inst_a], time.time())
                self.assertEqual(books[0].bids[0][0], "101.0")
            finally:
                client_tls.close()
                if srv is not None:
                    srv.close()


    def test_deep_delta_over_50_trims_without_changing_top_identity(self):
        gate_inst, okx_inst = instrument("gate"), instrument("okx")
        engine = ws.WsBooks([gate_inst, okx_inst])
        gf, of = feed_for(engine, gate_inst), feed_for(engine, okx_inst)
        now = time.time()
        stamp = int(now * 1000)
        deliver(gf, ack(gf, gf.wire.commands()[0]))
        deliver(of, ack(of, of.wire.commands()[0]))
        bids50 = [[f"{100 - i * 0.1:.1f}", "10"] for i in range(50)]
        asks50 = [[f"{100.1 + i * 0.1:.1f}", "10"] for i in range(50)]
        deliver(gf, {"channel": "futures.obu", "result": {
            "s": f"ob.{gate_inst.market.raw_symbol}.50", "t": stamp, "u": 1, "full": True, "b": bids50, "a": asks50}}, at=now)
        deliver(of, snapshot(okx_inst, stamp, [["100.5", "10"]], [["100.6", "10"]], u=1), at=now)
        state = gf.states[gate_inst.market.raw_symbol]
        before_view = state.view
        # 增加第 51/52 档深层价位并删除一个深层零量档位，不触碰前 5 档。
        deliver(gf, {"channel": "futures.obu", "result": {
            "s": f"ob.{gate_inst.market.raw_symbol}.50", "t": stamp + 10, "U": 2, "u": 2,
            "b": [["94.0", "5"], ["93.9", "5"], ["95.5", "0"]],
            "a": [["106.0", "5"], ["106.1", "5"], ["104.5", "0"]]}}, at=now + 0.01)
        self.assertEqual(len(state.bids), 50)
        self.assertEqual(len(state.asks), 50)
        self.assertNotIn(Decimal("93.9"), state.bids)
        self.assertNotIn(Decimal("106.1"), state.asks)
        self.assertIs(state.view.bids, before_view.bids)
        self.assertIs(state.view.asks, before_view.asks)


    def test_candidate_bus_update_fresh_books_no_id_aliasing(self):
        members = [instrument(ex, tick="0.1") for ex in ("binance", "okx", "bybit")]
        prices = {
            members[0].market.key: (Decimal("100.0"), Decimal("100.1")),
            members[1].market.key: (Decimal("110.0"), Decimal("110.1")),
            members[2].market.key: (Decimal("90.0"), Decimal("90.1")),
        }
        now = time.time()
        bus = CandidateBus(enter_bps=10, exit_bps=0)
        bus.compile(members)

        def fresh_reader(legs, _now, *, max_skew_ms):
            books = []
            for inst in legs:
                b, a = prices[inst.market.key]
                books.append(ws.Book(((b, Decimal("5")),), ((a, Decimal("5")),), now, now))
            epochs = tuple((i.market.key, 1, 1) for i in legs)
            return books, ws.BookToken(epochs, (now, now), (1, 1))

        bus.update(members[0].market.key, now, fresh_reader, now)
        got = {}
        while True:
            item = bus.pop()
            if item is None:
                break
            got[(item.buy_key, item.sell_key)] = item.bounds
        # binance(100.1) -> okx(110.0): taker ~ +9.89%, bybit(90.1) -> binance(100.0): taker ~ +10.99%
        self.assertIn((members[0].market.key, members[1].market.key), got)
        self.assertIn((members[2].market.key, members[0].market.key), got)
        self.assertNotIn((members[1].market.key, members[0].market.key), got)
        self.assertNotIn((members[0].market.key, members[2].market.key), got)
        self.assertAlmostEqual(got[(members[0].market.key, members[1].market.key)][0], 110.0 / 100.1 - 1, places=9)
        self.assertAlmostEqual(got[(members[2].market.key, members[0].market.key)][0], 100.0 / 90.1 - 1, places=9)
        with self.assertRaisesRegex(ValueError, "token_factory_required"):
            bus.update(members[0].market.key, now, fresh_reader, now, fast_snap={})


    def test_tls_receive_preserves_eof_after_draining_frame(self):
        with tempfile.TemporaryDirectory() as directory:
            server_ctx, client_ctx = _tls(Path(directory))
            raw_s, raw_c = socket.socketpair()
            server_sock = [None]

            def handshake_server():
                server_sock[0] = server_ctx.wrap_socket(raw_s, server_side=True)

            t = threading.Thread(target=handshake_server)
            t.start()
            client_tls = client_ctx.wrap_socket(raw_c, server_hostname="127.0.0.1")
            t.join(5)
            srv = server_sock[0]
            try:
                client_tls.setblocking(False)
                conn = wire.Wire(client_tls)
                srv.sendall(_frame(1, b'{"ping":1}'))
                # 仅关闭写半部触发 TLS/TCP EOF，不延迟等待心跳超时。
                srv.shutdown(socket.SHUT_WR)
                time.sleep(0.05)
                conn.receive()
                frame = conn.next_frame()
                self.assertIsNotNone(frame)
                self.assertEqual(frame.data, '{"ping":1}')
                self.assertTrue(conn.buffered_read_ready())
                with self.assertRaisesRegex(EOFError, "read_eof"):
                    conn.receive()
            finally:
                client_tls.close()
                if srv is not None:
                    srv.close()


    def test_clean_eval_skips_safe_deep_deltas_but_rechecks_skew_and_peer_expiry(self):
        gate_inst, okx_inst = instrument("gate"), instrument("okx")
        bus = CandidateBus(enter_bps=1, exit_bps=0, max_skew_ms=500)
        engine = ws.WsBooks([gate_inst, okx_inst], bus=bus)
        gf, of = feed_for(engine, gate_inst), feed_for(engine, okx_inst)
        now = time.time() - 0.7
        stamp = int(now * 1000)
        deliver(gf, ack(gf, gf.wire.commands()[0]))
        deliver(of, ack(of, of.wire.commands()[0]))
        bids50 = [[f"{100 - i * 0.1:.1f}", "10"] for i in range(50)]
        asks50 = [[f"{100.1 + i * 0.1:.1f}", "10"] for i in range(50)]
        deliver(of, snapshot(okx_inst, stamp, [["101.0", "10"]], [["101.1", "10"]], u=1), at=now)
        deliver(gf, {"channel": "futures.obu", "event": "update", "result": {
            "s": f"ob.{gate_inst.market.raw_symbol}.50", "t": stamp, "u": 1, "full": True, "b": bids50, "a": asks50}}, at=now)
        # 初始越线应入队候选。
        self.assertIsNotNone(bus.pop())
        # 深层 6..50 档更新且时钟仅偏移 20ms (< half_margin=250ms)，应安全跳过 _update_candidates。
        with patch.object(engine, "_update_candidates", wraps=engine._update_candidates) as upd:
            deliver(gf, {"channel": "futures.obu", "event": "update", "result": {
                "s": f"ob.{gate_inst.market.raw_symbol}.50", "t": stamp + 20, "U": 2, "u": 2,
                "b": [["96.0", "12"]], "a": [["104.0", "12"]]}}, at=now + 0.02)
            self.assertEqual(upd.call_count, 0)
        # 一旦交易所时钟跨越 max_skew_ms (500ms)，即使仍为深层无顶 5 变动更新，也绝不能跳过并必须清空 _crossings。
        with patch.object(engine, "_update_candidates", wraps=engine._update_candidates) as upd:
            deliver(gf, {"channel": "futures.obu", "event": "update", "result": {
                "s": f"ob.{gate_inst.market.raw_symbol}.50", "t": stamp + 600, "U": 3, "u": 3,
                "b": [["96.0", "13"]], "a": [["104.0", "13"]]}}, at=now + 0.6)
            self.assertEqual(upd.call_count, 1)
        self.assertEqual(bus._crossings, {})
        # 验证非有效深层价位（如 NaN/负数）在启用 px_cache 时仍严格触发 gap 校验而非缓存污染。
        deliver(gf, {"channel": "futures.obu", "event": "update", "result": {
            "s": f"ob.{gate_inst.market.raw_symbol}.50", "t": stamp + 620, "U": 4, "u": 4,
            "b": [["-1.0", "5"]], "a": []}}, at=now + 0.62)
        self.assertNotIn("-1.0", gf.states[gate_inst.market.raw_symbol].px_cache or {})

    def test_clean_eval_does_not_cache_over_future_peer_and_fast_paths_keep_control_errors(self):
        # 1. 未来时间戳 peer 尚未进入 fresh 窗口时，不得写入 _eval_state，避免其随后变鲜时漏报候选。
        gate_inst, okx_inst = instrument("gate"), instrument("okx")
        bus = CandidateBus(enter_bps=1, exit_bps=0, max_skew_ms=500)
        engine = ws.WsBooks([gate_inst, okx_inst], bus=bus)
        gf, of = feed_for(engine, gate_inst), feed_for(engine, okx_inst)
        deliver(gf, ack(gf, gf.wire.commands()[0]))
        deliver(of, ack(of, of.wire.commands()[0]))
        t0 = 1000.0
        bids50 = [[f"{100 - i * 0.1:.1f}", "10"] for i in range(50)]
        asks50 = [[f"{100.1 + i * 0.1:.1f}", "10"] for i in range(50)]
        with patch.object(ws.time, "time", return_value=t0):
            deliver(of, snapshot(okx_inst, int((t0 + 0.05) * 1000), [["102.0", "10"]], [["102.1", "10"]], u=1), at=t0)
            deliver(gf, {"channel": "futures.obu", "event": "update", "result": {
                "s": f"ob.{gate_inst.market.raw_symbol}.50", "t": int(t0 * 1000), "u": 1, "full": True, "b": bids50, "a": asks50}}, at=t0)
        self.assertIsNone(bus.pop(t0))
        # 60ms 后 OKX 自然变鲜；Gate 仅收到深层增量仍必须触发重算并发出候选。
        t1 = t0 + 0.06
        with patch.object(ws.time, "time", return_value=t1):
            deliver(gf, {"channel": "futures.obu", "event": "update", "result": {
                "s": f"ob.{gate_inst.market.raw_symbol}.50", "t": int(t1 * 1000), "U": 2, "u": 2,
                "b": [["96.0", "15"]], "a": [["104.0", "15"]]}}, at=t1)
        self.assertIsNotNone(bus.pop(t1))
        # 2. Gate futures.pong 带 event=update 时不能绕过 _pong。
        gf.ping_sent_at = t1
        gf.ping_due = time.monotonic() + 5.0
        deliver(gf, {"channel": "futures.pong", "event": "update"}, at=t1)
        self.assertIsNone(gf.ping_due)
        # 3. Bybit 帧带 topic + event=error 必须抛 subscription_rejected。
        bybit_inst = instrument("bybit")
        bf = feed_for(ws.WsBooks([bybit_inst]), bybit_inst)
        with self.assertRaisesRegex(wire.ProtocolError, "subscription_rejected"):
            deliver(bf, {"topic": f"orderbook.50.{bybit_inst.market.raw_symbol}", "event": "error"}, at=t1)
