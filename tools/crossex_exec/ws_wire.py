"""公有行情 WebSocket 客户端。握手受总 deadline 约束，帧读写由 selector 驱动。"""
import base64
from collections import deque
from dataclasses import dataclass
import hashlib
import os
import re
import selectors
import ssl
import struct
import time
from urllib.parse import urlsplit
import zlib

from tools.fill_sim.network import DNS_RESOLVER, connect_addresses, remaining_timeout


BUFFER_LIMIT = 512 * 1024
CONTROL_RESERVE = 4096
SEND_TIMEOUT = 5.0
MESSAGE_LIMIT = 2 * 1024 * 1024
GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
READ, WRITE = selectors.EVENT_READ, selectors.EVENT_WRITE


class ProtocolError(ValueError):
    """当前连接的数据不能再用于交易判断。"""


def _validate_upgrade(header, key):
    status, *lines = header.split(b"\r\n")
    if status.split(b" ", 2)[:2] != [b"HTTP/1.1", b"101"]:
        raise ProtocolError("upgrade_status")
    headers = {}
    for line in lines:
        name, sep, value = line.partition(b":")
        if not sep or not re.fullmatch(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
            raise ProtocolError("upgrade_header")
        headers.setdefault(name.lower(), []).append(value.strip(b" \t"))

    def tokens(name):
        return {v.strip(b" \t").lower() for v in b",".join(headers.get(name, [])).split(b",")}

    accept = base64.b64encode(hashlib.sha1(key + GUID).digest())
    if (b"upgrade" not in tokens(b"connection")
            or [v.lower() for v in headers.get(b"upgrade", ())] != [b"websocket"]
            or headers.get(b"sec-websocket-accept") != [accept]
            or b"sec-websocket-extensions" in headers or b"sec-websocket-protocol" in headers):
        raise ProtocolError("upgrade_mismatch")


def connect(url, *, headers=None, timeout=5.0, ssl_context=None):
    uri = urlsplit(url)
    host = uri.hostname
    if (uri.scheme not in ("wss", "ws") or not host or uri.username is not None
            or uri.fragment or (uri.scheme == "ws" and host not in ("127.0.0.1", "::1", "localhost"))):
        raise ValueError("invalid_ws_url")
    key = base64.b64encode(os.urandom(16))
    target = (uri.path or "/") + ("?" + uri.query if uri.query else "")
    fields = {"Host": uri.netloc, "Upgrade": "websocket", "Connection": "Upgrade",
              "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": key.decode("ascii")}
    for name, value in (headers or {}).items():
        if (not re.fullmatch(r"[A-Za-z0-9-]+", name) or name.lower().startswith("sec-websocket-")
                or name.lower() in ("host", "connection", "upgrade") or not value.isprintable()):
            raise ValueError("invalid_extra_header")
        fields[name] = value
    if not target.isprintable() or " " in target:
        raise ValueError("invalid_ws_target")
    request = "\r\n".join([f"GET {target} HTTP/1.1", *(f"{k}: {v}" for k, v in fields.items()), "", ""])
    deadline = time.monotonic() + timeout
    addrs = DNS_RESOLVER.resolve(host, deadline)
    port = uri.port or (443 if uri.scheme == "wss" else 80)
    sock = connect_addresses(addrs, port, deadline, timeout, time.monotonic)
    try:
        if uri.scheme == "wss":
            context = ssl_context or ssl.create_default_context()
            if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
                raise ValueError("tls_peer_verification_required")
            sock.settimeout(remaining_timeout(deadline, timeout, time.monotonic))
            sock = context.wrap_socket(sock, server_hostname=host)
        sock.settimeout(remaining_timeout(deadline, timeout, time.monotonic))
        sock.sendall(request.encode("ascii"))
        data = bytearray()
        while True:
            sock.settimeout(remaining_timeout(deadline, timeout, time.monotonic))
            block = sock.recv(16384)
            received_at = time.time()
            if not block:
                raise EOFError("upgrade_eof")
            data.extend(block)
            end = data.find(b"\r\n\r\n")
            if end > 16384 or (end < 0 and len(data) >= 16384):
                raise ProtocolError("upgrade_too_large")
            if end >= 0:
                break
        _validate_upgrade(bytes(data[:end]), key)
        remaining_timeout(deadline, timeout, time.monotonic)
        sock.setblocking(False)
        return Wire(sock, data[end + 4:], received_at)
    except BaseException:
        sock.close()
        raise


@dataclass(frozen=True, slots=True)
class Frame:
    opcode: int
    data: object
    received_at: float
    mono_at: float = 0.0
    rx_seq: int = 0
    start_rx_seq: int = None


@dataclass(slots=True)
class _Outgoing:
    remaining: memoryview
    opcode: int
    deadline: float
    on_sent: object


def _inflate(payload):
    gzip = payload.startswith(b"\x1f\x8b")
    if not gzip and (len(payload) < 2 or payload[0] & 15 != 8 or payload[0] >> 4 > 7
                     or int.from_bytes(payload[:2], "big") % 31):
        raise ProtocolError("binary_encoding")
    decoder = zlib.decompressobj(31 if gzip else 15)
    try:
        data = decoder.decompress(payload, BUFFER_LIMIT + 1)
    except zlib.error as exc:
        raise ProtocolError("invalid_compression") from exc
    if len(data) > BUFFER_LIMIT or decoder.unconsumed_tail or not decoder.eof or decoder.unused_data:
        raise ProtocolError("invalid_compressed_message")
    return data


class Wire:
    """按 recv 块保存时间边界；积压和跨块分片也沿用末字节的收包时间。"""

    def __init__(self, sock, initial=b"", received_at=None):
        self.sock = sock
        if len(initial) > BUFFER_LIMIT:
            sock.close()
            raise ProtocolError("receive_overflow")
        self.buffer = bytearray(initial)
        self.received_at = received_at
        self.last_rx_at = time.monotonic() if initial else None
        self.rx_seq = 1 if initial else 0
        self._consumed = 0
        self._timestamps = deque([(len(initial), received_at, self.last_rx_at, self.rx_seq)] if initial else ())
        self._frame_at = received_at
        self._frame_mono = self.last_rx_at or 0.0
        self._frame_rx = self.rx_seq
        self._message_start_rx = self.rx_seq
        self.outbox = deque()
        self.controls = deque()
        self.sending = None
        self.out_size = 0
        self.want_send = self.want_recv = None
        self.fragment = None
        self.message = bytearray()
        self.header = None
        self.remaining = 0
        self.closed = False
        self.closing = False
        self._eof = False

    @property
    def events(self):
        if self.want_send is not None:
            return self.want_send
        if self.want_recv == WRITE:
            return WRITE
        # An idle TLS read can need more peer data before it can finish.
        # Keep outbound requests writable so the peer can produce that data.
        return READ | (WRITE if self.out_size else 0)

    def buffered_read_ready(self):
        return (self.want_send is None and self.want_recv is None
                and (self._eof or bool(getattr(self.sock, "pending", lambda: 0)())))

    def check_send_timeout(self, now):
        for frame in (self.sending, self.controls[0] if self.controls else None):
            if frame and frame.deadline and now > frame.deadline:
                raise TimeoutError("control_send_timeout")

    def close(self):
        self.closed = True
        self.sock.close()

    def queue(self, opcode, payload=b"", *, priority=False, on_sent=None):
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        size = len(payload)
        priority = priority or opcode >= 8
        limit = BUFFER_LIMIT if priority else BUFFER_LIMIT - CONTROL_RESERVE
        if (opcode not in (1, 2, 8, 9, 10) or (opcode >= 8 and size > 125)
                or self.closing or self.out_size + size + 14 > limit):
            raise ProtocolError("invalid_outbox")
        header = bytes([0x80 | opcode])
        if size < 126:
            header += bytes([128 | size])
        elif size <= 65535:
            header += b"\xfe" + struct.pack("!H", size)
        else:
            header += b"\xff" + struct.pack("!Q", size)
        mask = os.urandom(4)
        frame = header + mask + bytes(v ^ mask[i % 4] for i, v in enumerate(payload))
        outgoing = _Outgoing(memoryview(frame), opcode, time.monotonic() + SEND_TIMEOUT if priority else 0, on_sent)
        (self.controls if priority else self.outbox).append(outgoing)
        self.out_size += len(frame)

    def flush(self):
        """一次系统调用；TLS WANT 后保留完全相同的写缓冲供重试。"""
        if not self.out_size or self.want_recv == WRITE:
            return
        selected = None
        if self.sending is None:
            selected = self.controls or self.outbox
            self.sending = selected.popleft()
        block = self.sending.remaining
        try:
            count = self.sock.send(block)
        except ssl.SSLWantReadError:
            self.want_send = READ
            return
        except ssl.SSLWantWriteError:
            self.want_send = WRITE
            return
        except BlockingIOError:
            if selected is not None:
                selected.appendleft(self.sending)
                self.sending = None
            return
        if not count:
            raise EOFError("write_eof")
        self.want_send = None
        self.out_size -= count
        if count == len(block):
            sent, self.sending = self.sending, None
            if sent.opcode == 8:
                self.outbox.clear()
                self.controls.clear()
                self.out_size = 0
            if sent.on_sent:
                sent.on_sent()
        else:
            self.sending.remaining = block[count:]

    def receive(self):
        """保存未解析字节，积压超过预算时立即关闭。"""
        if self.want_send is not None:
            return
        if self._eof:
            raise EOFError("read_eof")
        try:
            data = self.sock.recv(65536)
        except ssl.SSLWantWriteError:
            self.want_recv = WRITE
            return
        except ssl.SSLWantReadError:
            self.want_recv = READ
            return
        except BlockingIOError:
            return
        self.received_at = time.time()
        self.last_rx_at = time.monotonic()
        self.rx_seq += 1
        self.want_recv = None
        if not data:
            raise EOFError("read_eof")
        if len(self.buffer) + len(data) > BUFFER_LIMIT:
            self.close()
            if self.closing:
                self.buffer.clear()
                self._timestamps.clear()
                return
            raise ProtocolError("receive_overflow")
        self.buffer.extend(data)
        total = len(data)
        # TLS 每次 SSL_read 最多解一条记录；在单次 64KB 预算内排空已就绪记录，避免内核 Recv-Q 积压变陈旧。
        if isinstance(self.sock, ssl.SSLSocket) and not self.closing:
            while total < 65536 and len(self.buffer) < 65536:
                try:
                    extra = self.sock.recv(65536 - total)
                except ssl.SSLWantWriteError:
                    self.want_recv = WRITE
                    break
                except (ssl.SSLWantReadError, BlockingIOError):
                    break
                if not extra:
                    self._eof = True
                    break
                if len(self.buffer) + len(extra) > BUFFER_LIMIT:
                    self.close()
                    raise ProtocolError("receive_overflow")
                self.buffer.extend(extra)
                total += len(extra)
            if total > len(data):
                self.received_at = time.time()
                self.last_rx_at = time.monotonic()
        self._timestamps.append((self._consumed + len(self.buffer), self.received_at, self.last_rx_at, self.rx_seq))

    def _consume(self, count):
        if not count:
            return
        self._consumed += count
        while self._timestamps:
            end, self._frame_at, mono, rx_seq = self._timestamps[0]
            self._frame_mono = mono or 0.0
            self._frame_rx = rx_seq
            if end > self._consumed:
                break
            self._timestamps.popleft()
            if end == self._consumed:
                break
        del self.buffer[:count]

    def _start_frame(self):
        if len(self.buffer) < 2:
            return False
        first, second = self.buffer[:2]
        opcode, fin, size = first & 15, bool(first & 128), second & 127
        if (first & 112 or second & 128 or opcode not in (0, 1, 2, 8, 9, 10)
                or (opcode >= 8 and (not fin or size > 125))
                or (opcode < 8 and (opcode == 0) != (self.fragment is not None))):
            raise ProtocolError("invalid_frame_header")
        offset = 2
        if size >= 126:
            offset += 2 if size == 126 else 8
            if len(self.buffer) < offset:
                return False
            size = int.from_bytes(self.buffer[2:offset], "big")
            if size < (126 if offset == 4 else 65536) or size >= 1 << 63:
                raise ProtocolError("invalid_frame_length")
        if opcode < 8 and len(self.message) + size > MESSAGE_LIMIT:
            raise ProtocolError("message_overflow")
        first_rx = self._timestamps[0][3] if self._timestamps else self.rx_seq
        self._consume(offset)
        self.header, self.remaining = (fin, opcode), size
        if opcode in (1, 2):
            self.fragment = opcode
            self._message_start_rx = first_rx
        return True

    def next_frame(self):
        try:
            return self._next_frame()
        except (ProtocolError, UnicodeError):
            self.close()
            raise

    def _next_frame(self):
        if self.header is None and not self._start_frame():
            return None
        fin, opcode = self.header
        start_rx = self._frame_rx
        if opcode >= 8:
            if len(self.buffer) < self.remaining:
                return None
            payload = bytes(self.buffer[:self.remaining])
            self._consume(self.remaining)
            if opcode == 9:
                self.queue(10, payload)
            elif opcode == 8:
                if len(payload) == 1:
                    raise ProtocolError("invalid_close")
                if payload:
                    code = int.from_bytes(payload[:2], "big")
                    if not (code in (1000, 1001, 1002, 1003, 1007, 1008, 1009, 1010, 1011,
                                     1012, 1013, 1014) or 3000 <= code < 5000):
                        raise ProtocolError("invalid_close_code")
                    payload[2:].decode("utf-8")
                self.queue(8, payload)
                self.closing = True
        else:
            if fin and opcode == 1 and not self.message and len(self.buffer) >= self.remaining:
                raw = self.buffer[:self.remaining]
                self._consume(self.remaining)
                self.remaining = 0
                start_rx = self._message_start_rx
                payload = raw.decode("utf-8")
                self.fragment, self._message_start_rx = None, 0
            else:
                count = min(self.remaining, len(self.buffer))
                self.message.extend(self.buffer[:count])
                self._consume(count)
                self.remaining -= count
                if self.remaining:
                    return None
                payload = None
                if fin:
                    opcode = self.fragment
                    start_rx = self._message_start_rx
                    data = _inflate(self.message) if opcode == 2 else self.message
                    payload = data.decode("utf-8")
                    self.fragment, self.message, self._message_start_rx = None, bytearray(), 0
        self.header = None
        return Frame(opcode, payload, self._frame_at, self._frame_mono, self._frame_rx, start_rx)
