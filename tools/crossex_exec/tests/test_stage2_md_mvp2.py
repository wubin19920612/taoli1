"""Stage 2 Step 2.2 (MVP-2) G0 offline gate: MdBooks/HybridWsRouter API parity,
12 invariants, WsShadowComparator, all-8-venues Golden Frame Replay, and real Rust UDS tests."""

import base64
from dataclasses import replace
from decimal import Decimal
import hashlib
import inspect
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.fill_sim.core import Market, Spec, dec
from tools.crossex_exec import __main__ as main
from tools.crossex_exec import _md_layout as L
from tools.crossex_exec.emergency_lease import LeaseTable
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.md_books import HybridWsRouter, MdBooks, _LazyBookView
from tools.crossex_exec.md_link import MdLink, decode_frame_header, encode_json_frame
from tools.crossex_exec.md_sentinel import secs_to_ns
from tools.crossex_exec.md_shadow import WsShadowComparator
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.storage import Store
from tools.crossex_exec.trigger_bus import CandidateBus
from tools.crossex_exec.ws_books import ALL_URLS, BookToken, WsBooks
from tools.crossex_exec import ws_wire
from tools.crossex_exec.tests.test_ws_books import ack, deliver, feed_for, instrument, snapshot


def _crossex_md_binary() -> Path | None:
    if os.name != 'posix':
        return None
    root = Path(__file__).resolve().parents[2] / 'crossex_md' / 'target'
    for rel in (
        ('x86_64-unknown-linux-gnu', 'release', 'crossex-md'),
        ('release', 'crossex-md'),
        ('debug', 'crossex-md'),
    ):
        cand = root.joinpath(*rel)
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    return None


def _make_inst(ex: str, base: str = 'BTC', **overrides) -> Instrument:
    if ex == 'hyperliquid':
        return replace(
            Instrument(
                Market('hyperliquid', 'future', base),
                Spec(base, 'USDC', '1', '0.0001', '0.001', '10', '1', None),
                f'HYPERLIQUID_FUTURE_{base}_USDC',
                '0.01',
                category='crypto',
                sz_decimals=4,
                price_grid_kind='hyperliquid',
            ),
            **overrides,
        )
    if ex == 'lighter':
        return replace(
            Instrument(
                Market('lighter', 'future', base),
                Spec(base, 'USDC', '1', '0.0001', '0.001', '10', '1', None),
                f'LIGHTER_FUTURE_{base}_USDC',
                '0.01',
                category='crypto',
            ),
            **overrides,
        )
    return instrument(ex, base, **overrides)


def _await(predicate, timeout: float = 5.0, msg: str = 'timeout'):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(0.01)
    raise AssertionError(msg)


class _FakeMdLink:
    """解码出站 JSON 帧的轻量假 MdLink，供离线单元测试断言控制面消息。"""

    def __init__(self, *, connected: bool = True):
        self.connected = connected
        self.session_gen = 1
        self._req = 0
        self._idx = 0
        self.sent: list[tuple[int, dict]] = []

    def next_req_id(self):
        self._req += 1
        return self._req

    def next_slot_idx(self):
        self._idx += 1
        return self._idx

    def register_lifecycle(self, **_kw):
        pass

    def unregister_lifecycle(self, **_kw):
        pass

    def set_handlers(self, **_kw):
        pass

    def clear_ws_handlers(self):
        pass

    def enqueue_batch(self, frames, urgent=True):
        for frame in frames:
            _length, _magic, _ver, msg_type, _flags, _seq = L.FRAME_HEADER_STRUCT.unpack_from(frame, 0)
            payload = frame[L.FRAME_HEADER_SIZE:]
            self.sent.append((msg_type, json.loads(payload.decode('utf-8'))))
        return True

    def send_json(self, mt, body, urgent=True):
        self.sent.append((mt, body))
        return True


# =============================================================================
# 轻量回环 RFC 6455 WebSocket 服务端（用于实进程 Rust crossex-md 离线 Golden Frame Replay）
# =============================================================================

def _ws_server_frame(opcode: int, payload: bytes) -> bytes:
    n = len(payload)
    if n < 126:
        hdr = bytes([0x80 | opcode, n])
    elif n <= 65535:
        hdr = bytes([0x80 | opcode, 126]) + struct.pack('!H', n)
    else:
        hdr = bytes([0x80 | opcode, 127]) + struct.pack('!Q', n)
    return hdr + payload


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError('ws_eof')
        buf.extend(chunk)
    return bytes(buf)


def _read_client_ws_frame(sock: socket.socket) -> tuple[int, bytes]:
    b1, b2 = _recv_exact(sock, 2)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack('!H', _recv_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack('!Q', _recv_exact(sock, 8))[0]
    mask = _recv_exact(sock, 4) if masked else b'\x00\x00\x00\x00'
    data = _recv_exact(sock, length) if length else b''
    if masked:
        data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
    return opcode, data


class _LoopbackWsServer:
    """支持多连接（用于 22h 轮换与重连演练）的回环 WS 测试服务器。"""

    def __init__(self, on_client):
        self._on_client = on_client
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(('127.0.0.1', 0))
        self._sock.listen(16)
        self._sock.settimeout(0.1)
        self.port = self._sock.getsockname()[1]
        self.url = f'ws://127.0.0.1:{self.port}/stream'
        self._stop = threading.Event()
        self.connections = 0
        self.closed_count = 0
        self.headers_seen: list[dict[str, str]] = []
        self.errors: list[Exception] = []
        self._lock = threading.Lock()
        self._workers: list[threading.Thread] = []
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                cli, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                self.connections += 1
                conn_id = self.connections
            t = threading.Thread(target=self._serve_client, args=(cli, conn_id), daemon=True)
            t.start()
            self._workers.append(t)

    def _serve_client(self, cli: socket.socket, conn_id: int):
        try:
            cli.settimeout(5.0)
            raw = bytearray()
            while b'\r\n\r\n' not in raw:
                chunk = cli.recv(4096)
                if not chunk:
                    return
                raw.extend(chunk)
            lines = raw.decode('ascii', errors='replace').split('\r\n')
            hdrs = {}
            for line in lines[1:]:
                if ':' in line:
                    k, v = line.split(':', 1)
                    hdrs[k.strip().lower()] = v.strip()
            with self._lock:
                self.headers_seen.append(hdrs)
            key = hdrs['sec-websocket-key'].encode('ascii')
            accept = base64.b64encode(hashlib.sha1(key + ws_wire.GUID).digest())
            cli.sendall(
                b'HTTP/1.1 101 Switching Protocols\r\n'
                b'Upgrade: websocket\r\n'
                b'Connection: Upgrade\r\n'
                b'Sec-WebSocket-Accept: ' + accept + b'\r\n\r\n'
            )
            self._on_client(cli, conn_id, self._stop)
        except (EOFError, OSError):
            pass
        except Exception as exc:
            with self._lock:
                self.errors.append(exc)
        finally:
            try:
                cli.close()
            except OSError:
                pass
            with self._lock:
                self.closed_count += 1

    def close(self):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._accept_thread.join(2.0)
        for t in self._workers:
            t.join(1.0)


# =============================================================================
# 1. G0 API 签名 0 差异与 MdBooks/HybridWsRouter 核心不变量单测（双平台）
# =============================================================================

class MdBooksApiAndInvariantsTests(unittest.TestCase):
    PUBLIC_METHODS = (
        'set_lighter_market_ids',
        'read_books',
        'check_books',
        'read_quiet_peer_book',
        'book_age_snapshot',
        'hedge_stale_status',
        'hedge_revision_snapshot',
        'diagnose_book_stale',
        'occupancy',
        'topology_version',
        'status_snapshot',
        'active_markets',
        'active_markets_with_version',
        'snapshot_markets',
        'has_active_lease',
        'try_lease',
        'release_lease',
        'lease_ready',
        'reconcile',
        'unsubscribe',
        'replace_instrument',
        'stage_timing_metrics',
        'start',
        'request_stop',
        'stop',
    )

    def test_g0_api_signature_zero_diff_between_wsbooks_mdbooks_and_router(self):
        for name in self.PUBLIC_METHODS:
            with self.subTest(method=name):
                ws_sig = inspect.signature(getattr(WsBooks, name))
                md_sig = inspect.signature(getattr(MdBooks, name))
                rt_sig = inspect.signature(getattr(HybridWsRouter, name))
                self.assertEqual(md_sig, ws_sig, f'MdBooks.{name} signature drifted')
                self.assertEqual(rt_sig, ws_sig, f'HybridWsRouter.{name} signature drifted')

    def test_lazy_mirror_contract_size_exact_decimal_and_touch_zero_reparse(self):
        # okx/gate contract_size 缩放与 trailing zero 必须与 WsBooks._apply 逐位一致
        okx_inst = _make_inst('okx', 'BTC', spec=Spec('BTC', 'USDT', '0.01', '1', '1', '1'))
        gate_unit = _make_inst('gate', 'ETH', spec=Spec('ETH', 'USDT', '1.00', '1', '1', '1'))
        bn_inst = _make_inst('binance', 'BTC')

        mono_now = [100.0]
        wall_now = [1_796_570_000.0]
        mb = MdBooks([okx_inst, gate_unit, bn_inst], mono_clock=lambda: mono_now[0], wall_clock=lambda: wall_now[0])
        mb._on_connect(1, {})

        okx_slot = mb._slots[okx_inst.market.key]
        gate_slot = mb._slots[gate_unit.market.key]
        bn_slot = mb._slots[bn_inst.market.key]

        mb._on_sub_ack(dict(idx=okx_slot.idx, slot_epoch=okx_slot.epoch, rust_shard_epoch=1, shard_index=0))
        mb._on_sub_ack(dict(idx=gate_slot.idx, slot_epoch=gate_slot.epoch, rust_shard_epoch=1, shard_index=1))
        mb._on_sub_ack(dict(idx=bn_slot.idx, slot_epoch=bn_slot.epoch, rust_shard_epoch=1, shard_index=2))

        exch_ms = int(wall_now[0] * 1000)
        mono_ns = secs_to_ns(mono_now[0])
        wall_ns = secs_to_ns(wall_now[0])
        mb._on_book_batch(mono_ns, 0, [
            dict(
                idx=okx_slot.idx, slot_epoch=okx_slot.epoch, rust_shard_epoch=1,
                record_kind=L.RECORD_KIND_TOP, record_flags=L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED,
                revision=1, recv_mono_ns=mono_ns, recv_wall_ns=wall_ns, exch_ms=exch_ms, exch_seq=1,
                bids=[(b'100.00', b'123.40')], asks=[(b'100.10', b'50.0')],
            ),
            dict(
                idx=gate_slot.idx, slot_epoch=gate_slot.epoch, rust_shard_epoch=1,
                record_kind=L.RECORD_KIND_TOP, record_flags=L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED,
                revision=1, recv_mono_ns=mono_ns, recv_wall_ns=wall_ns, exch_ms=exch_ms, exch_seq=1,
                bids=[(b'2500.5', b'1.2')], asks=[(b'2500.6', b'2.3')],
            ),
        ])
        # 惰性验证：未读盘口前未物化 Decimal
        self.assertIsNone(gate_slot.view._bids)
        self.assertEqual(okx_slot.view.bids[0][1].as_tuple(), (Decimal('123.40') * Decimal('0.01')).as_tuple())
        self.assertEqual(gate_slot.view.bids[0][1].as_tuple(), (Decimal('1.2') * Decimal('1.00')).as_tuple())

        # TouchRecord 复用缓存 bids/asks 对象（零重复解析），且递增 revision 刷新时间戳
        old_bids_ref = gate_slot.view.bids
        mono_now[0] += 0.2
        wall_now[0] += 0.2
        mb._on_book_batch(secs_to_ns(mono_now[0]), 0, [
            dict(
                idx=gate_slot.idx, slot_epoch=gate_slot.epoch, rust_shard_epoch=1,
                record_kind=L.RECORD_KIND_TOUCH, record_flags=0,
                revision=2, recv_mono_ns=secs_to_ns(mono_now[0]), recv_wall_ns=secs_to_ns(wall_now[0]),
                exch_ms=exch_ms + 200, exch_seq=2,
            ),
        ])
        self.assertIs(gate_slot.view.bids, old_bids_ref)
        self.assertEqual(gate_slot.revision, 2)

    def test_three_clock_defenses_disconnect_fail_closed_freeze_and_hedge_watch(self):
        bn = _make_inst('binance', 'BTC')
        ast = _make_inst('aster', 'BTC')
        sent = []

        class _FakeLink:
            connected = True
            session_gen = 1
            _req = 0
            _idx = 0

            def next_req_id(self):
                self._req += 1
                return self._req

            def next_slot_idx(self):
                self._idx += 1
                return self._idx

            def register_lifecycle(self, **_kw):
                pass

            def unregister_lifecycle(self, **_kw):
                pass

            def set_handlers(self, **_kw):
                pass

            def clear_ws_handlers(self):
                pass

            def enqueue_batch(self, frames, urgent=True):
                sent.append(('batch', len(frames), urgent))
                return True

            def send_json(self, mt, body, urgent=True):
                sent.append((mt, body, urgent))
                return True

        link = _FakeLink()
        bus = CandidateBus()
        mono_now = [500.0]
        wall_now = [1_796_570_000.0]
        mb = MdBooks(
            [bn, ast], bus=bus, capacity=2, link=link,
            mono_clock=lambda: mono_now[0], wall_clock=lambda: wall_now[0],
        )
        mb.start()
        self.addCleanup(mb.stop)

        # aster 旁观权威保留在 Python，绝不被 MdBooks 静默丢弃
        self.assertIn(ast.market.key, mb.active_markets())

        bn_slot = mb._slots[bn.market.key]
        ast_slot = mb._slots[ast.market.key]
        mb._on_sub_ack(dict(idx=bn_slot.idx, slot_epoch=bn_slot.epoch, rust_shard_epoch=1, shard_index=0))
        mb._on_sub_ack(dict(idx=ast_slot.idx, slot_epoch=ast_slot.epoch, rust_shard_epoch=1, shard_index=1))
        mb._on_feed_state(dict(
            shard_index=0, rust_shard_epoch=1, venue_id=L.VENUE_BINANCE, state=L.FEED_STATE_ACTIVE,
            last_rx_mono_ns=secs_to_ns(mono_now[0]), last_rx_wall_ns=secs_to_ns(wall_now[0]),
        ))

        exch_ms = int(wall_now[0] * 1000)
        mb._on_book_batch(secs_to_ns(mono_now[0]), 0, [
            dict(
                idx=bn_slot.idx, slot_epoch=bn_slot.epoch, rust_shard_epoch=1,
                record_kind=L.RECORD_KIND_TOP, record_flags=L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED,
                revision=1, recv_mono_ns=secs_to_ns(mono_now[0]), recv_wall_ns=secs_to_ns(wall_now[0]),
                exch_ms=exch_ms, exch_seq=10,
                bids=[(b'100.0', b'5.0')], asks=[(b'100.1', b'5.0')],
            ),
        ])
        books, tok = mb.read_books([bn], wall_now[0])
        self.assertIsNotNone(books)
        self.assertIsInstance(tok, BookToken)
        self.assertEqual(mb.hedge_stale_status(bn, wall_now[0])[0], 'fresh')

        # 对冲监听自动发送 SET_WATCH([idx]) -> 注销发送 SET_WATCH([])
        bus.register_hedge(bn.market.key, 'buy')
        self.assertTrue(any(m[0] == L.MSG_SET_WATCH and m[1]['indices'] == [bn_slot.idx] for m in sent))

        # 防线 #3：墙钟不动但单调钟推进 1.5s -> 无条件判陈旧（即便 require_mono=False）！
        mono_now[0] += 1.5
        self.assertEqual(mb.read_books([bn], wall_now[0], require_mono=False), (None, 'book_stale'))
        self.assertEqual(mb.hedge_stale_status(bn, wall_now[0])[0], 'feed_quiet_or_local_stall')

        # 若分片心跳新鲜（mono_now），仅该合约静默 -> 精确区分 contract_quiet
        mb._on_feed_state(dict(
            shard_index=0, rust_shard_epoch=1, venue_id=L.VENUE_BINANCE, state=L.FEED_STATE_ACTIVE,
            last_rx_mono_ns=secs_to_ns(mono_now[0]), last_rx_wall_ns=secs_to_ns(wall_now[0]),
        ))
        self.assertEqual(mb.diagnose_book_stale(bn, wall_now[0] + 1.5), 'contract_quiet')
        self.assertEqual(mb.hedge_stale_status(bn, wall_now[0] + 1.5)[0], 'contract_quiet')

        # 刷新后测试防线 #2：单槽 recv_mono 倒退 -> fail-closed 清盘口并触发 maker_urgent
        wall_now[0] += 1.5
        mb._on_book_batch(secs_to_ns(mono_now[0]), 0, [
            dict(
                idx=bn_slot.idx, slot_epoch=bn_slot.epoch, rust_shard_epoch=1,
                record_kind=L.RECORD_KIND_TOP, record_flags=L.BOOK_FLAG_CHANGED,
                revision=2, recv_mono_ns=secs_to_ns(mono_now[0]), recv_wall_ns=secs_to_ns(wall_now[0]),
                exch_ms=int(wall_now[0] * 1000), exch_seq=11,
                bids=[(b'100.0', b'5.0')], asks=[(b'100.1', b'5.0')],
            ),
        ])
        bus.take_maker_urgent()
        mb._on_book_batch(secs_to_ns(mono_now[0]), 0, [
            dict(
                idx=bn_slot.idx, slot_epoch=bn_slot.epoch, rust_shard_epoch=1,
                record_kind=L.RECORD_KIND_TOP, record_flags=L.BOOK_FLAG_CHANGED,
                revision=3, recv_mono_ns=secs_to_ns(mono_now[0] - 0.5), recv_wall_ns=secs_to_ns(wall_now[0]),
                exch_ms=int(wall_now[0] * 1000), exch_seq=12,
                bids=[(b'100.0', b'5.0')], asks=[(b'100.1', b'5.0')],
            ),
        ])
        self.assertTrue(bus.take_maker_urgent())
        self.assertEqual(mb.read_books([bn], wall_now[0]), (None, 'book_epoch'))

        # 槽位退订在 unsub_pending 未 ACK 前不可被新合约顶替（容量守恒 I4）
        eth = _make_inst('binance', 'ETH')
        mb.unsubscribe(ast.market.key)
        self.assertEqual(mb.occupancy()['unsub_pending'], 1)
        mb.replace_instrument(eth)
        self.assertNotIn(eth.market.key, mb.active_markets())
        self.assertEqual(mb.occupancy()['pending_adds'], 1)

        # UDS 断连立即原子 fail-closed：镜像全失效返 inactive_book + 冻结 unsub_pending + 触发 maker_urgent
        link.connected = False
        mb._on_disconnect(2, 'peer_eof')
        self.assertEqual(mb.read_books([bn], wall_now[0]), (None, 'inactive_book'))
        self.assertEqual(mb.hedge_stale_status(bn, wall_now[0])[0], 'inactive_book')
        self.assertEqual(mb.occupancy()['unsub_pending'], 1)
        self.assertTrue(bus.take_maker_urgent())

        # 重连后解冻旧 unsub_pending、回收旧槽并接纳排队中的 eth
        link.connected = True
        mb._on_connect(3, {})
        self.assertEqual(mb.occupancy()['unsub_pending'], 0)
        self.assertIn(eth.market.key, mb.active_markets())

        integrity, _adverse = bus.unregister_hedge_snapshot(bn.market.key)
        self.assertTrue(integrity)
        self.assertTrue(any(m[0] == L.MSG_SET_WATCH and m[1]['indices'] == [] for m in sent))

    def test_hybrid_router_global_capacity_cross_backend_lease_and_shadow_comparator(self):
        bn = _make_inst('binance', 'BTC')
        okx = _make_inst('okx', 'BTC')
        by = _make_inst('bybit', 'ETH')
        mono_now = [200.0]
        wall_now = [1_796_570_000.0]

        router = HybridWsRouter(
            [bn, okx],
            capacity=2,
            ws_venues=frozenset({'binance'}),
            ws_shadow_venues=frozenset({'okx'}),
            mono_clock=lambda: mono_now[0],
            wall_clock=lambda: wall_now[0],
        )
        self.assertEqual(router.occupancy()['occupied'], 2)
        # 满容 2 槽时，跨后端 LeaseTable 申请第 3 槽必须被容量守恒严格拒绝
        lt = LeaseTable(router, capacity_total=2, max_emergency_slots=2,
                        clock=lambda: wall_now[0], mono=lambda: mono_now[0])
        self.assertIsNone(lt.request([by]))

        # 扩容到 3 槽后成功申请应急租约，并在释放后回收
        lt.capacity_total = 3
        lease = lt.request([by])
        self.assertIsNotNone(lease)
        self.assertEqual(router.occupancy()['occupied'], 3)
        self.assertTrue(router.has_active_lease(by.market.key, generation=lease.generation))
        self.assertTrue(lt.release(lease.lease_id, 'done'))

        # 跨后端 read_books([binance_rust, okx_python]) + WsShadowComparator 对账
        router.live_md._on_connect(1, {})
        router.shadow_md._on_connect(1, {})
        bn_slot = router.live_md._slots[bn.market.key]
        okx_sh = router.shadow_md._slots[okx.market.key]
        router.live_md._on_sub_ack(dict(idx=bn_slot.idx, slot_epoch=bn_slot.epoch, rust_shard_epoch=1, shard_index=0))
        router.shadow_md._on_sub_ack(dict(idx=okx_sh.idx, slot_epoch=okx_sh.epoch, rust_shard_epoch=1, shard_index=1))

        exch_ms = int(wall_now[0] * 1000)
        f_okx = feed_for(router.live_py, okx)
        deliver(f_okx, ack(f_okx, f_okx.wire.commands()[0]), at=wall_now[0])
        f_okx.handle(ws_wire.Frame(
            1,
            json.dumps(snapshot(okx, exch_ms, bids=[['100.5', '10']], asks=[['100.6', '20']])),
            wall_now[0],
            mono_at=mono_now[0],
        ))
        router.live_md._on_book_batch(secs_to_ns(mono_now[0]), 0, [
            dict(
                idx=bn_slot.idx, slot_epoch=bn_slot.epoch, rust_shard_epoch=1,
                record_kind=L.RECORD_KIND_TOP, record_flags=L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED,
                revision=1, recv_mono_ns=secs_to_ns(mono_now[0]), recv_wall_ns=secs_to_ns(wall_now[0]),
                exch_ms=exch_ms, exch_seq=1,
                bids=[(b'99.8', b'5')], asks=[(b'99.9', b'5')],
            ),
        ])
        # 跨后端读双腿成功且精确校验 max_skew_ms
        books, tok = router.read_books([bn, okx], wall_now[0], max_skew_ms=100)
        self.assertIsNotNone(books)
        self.assertEqual(len(books), 2)
        self.assertEqual(len(tok.epochs), 2)

        # 影子 Rust 推送相同 okx 盘口（原始量 10/20，Python MdBooks 乘 contract_size=0.01 -> 0.10/0.20）
        router.shadow_md._on_book_batch(secs_to_ns(mono_now[0] + 0.001), 0, [
            dict(
                idx=okx_sh.idx, slot_epoch=okx_sh.epoch, rust_shard_epoch=1,
                record_kind=L.RECORD_KIND_TOP, record_flags=L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED,
                revision=1, recv_mono_ns=secs_to_ns(mono_now[0] + 0.0003), recv_wall_ns=secs_to_ns(wall_now[0]),
                exch_ms=exch_ms, exch_seq=1,
                bids=[(b'100.5', b'10')], asks=[(b'100.6', b'20')],
            ),
        ])
        sm = router.shadow_comparator.snapshot_metrics()
        self.assertEqual(sm['paired'], 1, sm)
        self.assertEqual(sm['exact_matches'], 1, sm)
        self.assertEqual(sm.get('top5_mismatches', 0), 0, sm)

        # 影子回调异常隔离：shadow_comparator 抛异常绝不能砸穿实盘 Python WsBooks 发布/gap 热路径
        with patch.object(router.shadow_comparator, 'on_py_book', side_effect=RuntimeError('shadow_boom')), \
             patch.object(router.shadow_comparator, 'on_py_gap', side_effect=RuntimeError('shadow_gap_boom')):
            router._on_py_publish(okx.market.key, books[1], wall_now[0])
            router._on_py_gap(okx.market.key)
        self.assertEqual(router.md_metrics().get('shadow_callback_errors'), 2)

    def test_d4_coordinator_ws_factory_routing_and_mode_off_degradation(self):
        store = Store(':memory:')
        self.addCleanup(store.close)
        legs = (_make_inst('binance', 'BTC'), _make_inst('okx', 'BTC'))
        keys = tuple(i.market.key for i in legs)
        market = SimpleNamespace(mapping=dict(zip(keys, legs)), clock=lambda: 1_796_570_000.0)
        eng = Engine(store, market, SimpleNamespace(cross=None, bitget=None), clock=market.clock)
        self.addCleanup(eng.close)

        # 1) MODE=off -> 原生 WsBooks，零 sidecar 对象
        c_off = main.Phase3Coordinator(eng, store, {'CROSSEX_MD_SIDECAR_MODE': 'off'}, [])
        self.addCleanup(c_off.stop)
        ws_off = c_off._build_ws_books(legs, dict(capacity=8))
        self.assertIs(type(ws_off), WsBooks)
        self.assertIsNone(c_off._md_link)

        # 2) MODE=full + WS_VENUES=all -> 纯 MdBooks（零原生 WsBooks 线程）
        c_full = main.Phase3Coordinator(
            eng, store,
            {'CROSSEX_MD_SIDECAR_MODE': 'full', 'CROSSEX_MD_WS_VENUES': 'all'},
            [],
        )
        self.addCleanup(c_full.stop)
        with patch.object(c_full, '_ensure_md_link', return_value=MdLink(verify_clock_proof=False)):
            ws_full = c_full._build_ws_books(legs, dict(capacity=8))
            self.assertIs(type(ws_full), MdBooks)

        # 3) MODE=full + WS_VENUES=binance,bybit + WS_SHADOW_VENUES=okx,gate -> HybridWsRouter
        c_hyb = main.Phase3Coordinator(
            eng, store,
            {
                'CROSSEX_MD_SIDECAR_MODE': 'full',
                'CROSSEX_MD_WS_VENUES': 'binance,bybit',
                'CROSSEX_MD_WS_SHADOW_VENUES': 'okx,gate',
            },
            [],
        )
        self.addCleanup(c_hyb.stop)
        with patch.object(c_hyb, '_ensure_md_link', return_value=MdLink(verify_clock_proof=False)):
            ws_hyb = c_hyb._build_ws_books(legs, dict(capacity=8))
            self.assertIs(type(ws_hyb), HybridWsRouter)
            self.assertIsNotNone(ws_hyb.live_md)
            self.assertIsNotNone(ws_hyb.live_py)
            self.assertIsNotNone(ws_hyb.shadow_md)

    def test_hybrid_router_capacity_with_leases_freeze_and_cross_backend_priority(self):
        # 1) __init__ 跨后端 priority_keys 预留：capacity=4, md=4(1 prio), py=4(2 prio) -> 绝不超容且 3 优先全入驻
        md_insts = [_make_inst('binance', f'M{i}') for i in range(4)]
        py_insts = [_make_inst('okx', f'P{i}') for i in range(4)]
        prio = (md_insts[0].market.key, py_insts[0].market.key, py_insts[1].market.key)
        bus = CandidateBus()
        link = _FakeMdLink()
        router = HybridWsRouter(
            md_insts + py_insts,
            bus=bus,
            link=link,
            ws_venues=frozenset({'binance'}),
            capacity=4,
            priority_keys=prio,
        )
        occ = router.occupancy()
        self.assertLessEqual(occ['occupied'], 4, occ)
        active = router.active_markets()
        for pk in prio:
            self.assertIn(pk, active)

        # 2) reconcile + 活跃租约不在 target_markets 中：live_py 持 1 租约，md_targets=2, capacity=2 -> 总占用严格 <= 2
        bus2 = CandidateBus()
        link2 = _FakeMdLink()
        router2 = HybridWsRouter(
            [],
            bus=bus2,
            link=link2,
            ws_venues=frozenset({'binance'}),
            capacity=2,
        )
        lease_py = _make_inst('okx', 'LEASE1')
        grant = router2.try_lease([lease_py], ttl_s=60.0)
        self.assertIsNotNone(grant)
        m0, m1 = _make_inst('binance', 'A0'), _make_inst('binance', 'A1')
        r = router2.reconcile({m0.market.key: m0, m1.market.key: m1}, capacity=2)
        self.assertLessEqual(r['occupied'], 2, r)
        self.assertLessEqual(router2.occupancy()['occupied'], 2)
        self.assertTrue(router2.has_active_lease(lease_py.market.key))

        # 3) freeze_evictions=True + 跨后端 priority_keys 竞争（live_py 冻结占 2 槽，md 提 2 个优先槽，总 capacity=3）：
        # 全局有效优先数 2 <= 3，绝不误触发 allow_priority_overflow 突破 3！
        bus3 = CandidateBus()
        link3 = _FakeMdLink()
        p0, p1 = _make_inst('okx', 'F0'), _make_inst('okx', 'F1')
        router3 = HybridWsRouter(
            [p0, p1],
            bus=bus3,
            link=link3,
            ws_venues=frozenset({'binance'}),
            capacity=3,
        )
        bm0, bm1 = _make_inst('binance', 'B0'), _make_inst('binance', 'B1')
        r3 = router3.reconcile(
            {bm0.market.key: bm0, bm1.market.key: bm1},
            capacity=3,
            priority_keys=(bm0.market.key, bm1.market.key),
            freeze_evictions=True,
        )
        self.assertLessEqual(r3['occupied'], 3, r3)
        self.assertEqual(router3.live_py.occupancy()['occupied'], 2)
        self.assertEqual(router3.live_md.occupancy()['occupied'], 1)

        # 4) live_py 持 2 租约 + 新增 1 个 py 优先槽 + live_md 申请 2 个普通槽（总 capacity=4）：
        # 绝不能因 max(min_py, prio_py) 让 live_md 普通槽饿死 live_py 优先槽！
        bus4 = CandidateBus()
        link4 = _FakeMdLink()
        router4 = HybridWsRouter(
            [], bus=bus4, link=link4, ws_venues=frozenset({'binance'}),
            ws_shadow_venues=frozenset({'okx'}), capacity=4,
        )
        lp1, lp2 = _make_inst('okx', 'L1'), _make_inst('okx', 'L2')
        self.assertIsNotNone(router4.try_lease([lp1, lp2], ttl_s=60.0))
        py_prio = _make_inst('okx', 'PRIO1')
        md_n1, md_n2 = _make_inst('binance', 'N1'), _make_inst('binance', 'N2')
        r4 = router4.reconcile(
            {py_prio.market.key: py_prio, md_n1.market.key: md_n1, md_n2.market.key: md_n2},
            capacity=4,
            priority_keys=(py_prio.market.key,),
        )
        self.assertLessEqual(r4['occupied'], 4, r4)
        self.assertIn(py_prio.market.key, router4.active_markets())
        # 同时验证 shadow_md 严格镜像 live_py 实际在位集（含 2 租约 + 1 优先 = 3 槽），不无界膨胀
        self.assertEqual(router4.shadow_md.occupancy()['occupied'], 3)

        # 5) global_prio_overflow=True（capacity=2，md 2 优先 + md 2 普通，py 1 优先 -> total_prio=3 > 2）：
        # live_md 严禁在优先超容时混入普通非优先槽！
        bus5 = CandidateBus()
        link5 = _FakeMdLink()
        router5 = HybridWsRouter([], bus=bus5, link=link5, ws_venues=frozenset({'binance'}), capacity=2)
        mp1, mp2 = _make_inst('binance', 'MP1'), _make_inst('binance', 'MP2')
        mn1, mn2 = _make_inst('binance', 'MN1'), _make_inst('binance', 'MN2')
        pp1 = _make_inst('okx', 'PP1')
        r5 = router5.reconcile(
            {i.market.key: i for i in (mp1, mp2, mn1, mn2, pp1)},
            capacity=2,
            priority_keys=(mp1.market.key, mp2.market.key, pp1.market.key),
        )
        active5 = set(router5.active_markets())
        self.assertEqual(active5, {mp1.market.key, mp2.market.key, pp1.market.key})
        self.assertEqual(r5['occupied'], 3)

        # 6) 租约在 reconcile 后释放，shadow_md 同步退订零泄漏 + replace_instrument/unsubscribe 严守全局容量守恒与跨端回拨
        bus6 = CandidateBus()
        link6 = _FakeMdLink()
        router6 = HybridWsRouter(
            [], bus=bus6, link=link6, ws_venues=frozenset({'binance'}),
            ws_shadow_venues=frozenset({'okx'}), capacity=2,
        )
        sh_lease = _make_inst('okx', 'SHL')
        g6 = router6.try_lease([sh_lease], ttl_s=60.0)
        self.assertIsNotNone(g6)
        m6_a = _make_inst('binance', 'MA')
        router6.reconcile({m6_a.market.key: m6_a}, capacity=2)
        self.assertEqual(router6.occupancy()['occupied'], 2)
        self.assertEqual(router6.shadow_md.occupancy()['occupied'], 1)
        # 满容 2 槽时通过 replace_instrument 添加新合约绝不可突破 capacity=2
        m6_b = _make_inst('binance', 'MB')
        router6.replace_instrument(m6_b)
        self.assertEqual(router6.occupancy()['occupied'], 2)
        self.assertNotIn(m6_b.market.key, router6.active_markets())
        # 释放租约后，shadow_md 必须彻底同步清空租约槽（零泄漏），且空位释放后 unsubscribe 另一槽立即回拨接纳 m6_b
        self.assertTrue(router6.release_lease(g6.generation))
        self.assertEqual(router6.shadow_md.occupancy()['occupied'], 0)
        router6.unsubscribe(m6_a.market.key)
        self.assertIn(m6_b.market.key, router6.active_markets())
        self.assertLessEqual(router6.occupancy()['occupied'], 2)

    def test_frozen_wall_clock_stale_mono_triggers_maker_urgent_on_tick(self):
        bn = _make_inst('binance', 'BTC')
        wall_now = [1_796_570_000.0]
        mono_now = [100.0]
        bus = CandidateBus()
        link = _FakeMdLink()
        mb = MdBooks([bn], bus=bus, link=link, capacity=4, mono_clock=lambda: mono_now[0], wall_clock=lambda: wall_now[0])
        mb.start()
        self.addCleanup(mb.stop)
        mb._on_connect(1, {})
        slot = mb._slots[bn.market.key]
        mb._on_sub_ack(dict(idx=slot.idx, slot_epoch=slot.epoch, rust_shard_epoch=1, shard_index=0))
        mb._on_book_batch(secs_to_ns(mono_now[0]), 0, [
            dict(
                idx=slot.idx, slot_epoch=slot.epoch, rust_shard_epoch=1,
                record_kind=L.RECORD_KIND_TOP, record_flags=L.BOOK_FLAG_CHANGED,
                revision=1, recv_mono_ns=secs_to_ns(mono_now[0]), recv_wall_ns=secs_to_ns(wall_now[0]),
                exch_ms=int(wall_now[0] * 1000), exch_seq=1,
                bids=[(b'100', b'2')], asks=[(b'101', b'2')],
            ),
        ])
        with patch('tools.crossex_exec.trigger_bus.time.time', side_effect=lambda: wall_now[0]):
            bus.register_hedge(bn.market.key, 'buy', max_age=1.0)
            bus.take_maker_urgent()
            # 冻结墙钟（wall_now 不变），单调钟推进 +1.5s -> _on_tick 必须通过 _hedge_view 触发 maker_urgent！
            mono_now[0] += 1.5
            mb._on_tick()
            self.assertTrue(bus.take_maker_urgent())
            self.assertEqual(mb.hedge_stale_status(bn, wall_now[0], max_age=1.0)[0], 'feed_quiet_or_local_stall')

    def test_delayed_slot_admission_emits_set_watch_and_request_stop_clears_catalog(self):
        a = _make_inst('binance', 'AAA')
        b = _make_inst('binance', 'BBB')
        bus = CandidateBus()
        link = _FakeMdLink()
        mb = MdBooks([a], bus=bus, link=link, capacity=1)
        mb.start()
        self.addCleanup(mb.stop)
        mb._on_connect(1, {})
        slot_a = mb._slots[a.market.key]
        mb._on_sub_ack(dict(idx=slot_a.idx, slot_epoch=slot_a.epoch, rust_shard_epoch=1, shard_index=0))

        # 1) 在 b 尚未上槽前就注册为对冲腿，随后切换到 b（a 进 unsub_pending，b 进 pending_adds）
        bus.register_hedge(b.market.key, 'buy')
        mb.reconcile({b.market.key: b}, capacity=1)
        self.assertIn(b.market.key, mb._pending_adds)
        link.sent.clear()

        # 2) 收到 a 的 UNSUB_ACK，b 自动接纳上槽，必须同批下发 MSG_SET_WATCH([slot_b.idx])
        mb._on_unsub_ack(dict(idx=slot_a.idx, slot_epoch=slot_a.epoch))
        slot_b = mb._slots[b.market.key]
        self.assertTrue(slot_b.enabled)
        watch_msgs = [body for mt, body in link.sent if mt == L.MSG_SET_WATCH]
        self.assertTrue(any(body.get('indices') == [slot_b.idx] for body in watch_msgs), link.sent)

        # 3) request_stop 在 _link 仍保持连接时必须主动清空 watch 与 catalog（满足 I12）
        link.sent.clear()
        mb.request_stop()
        self.assertIn((L.MSG_SET_WATCH, dict(indices=[])), link.sent)
        self.assertIn((L.MSG_CATALOG_UPSERT, dict(reset=True, entries=[])), link.sent)

        # 4) HybridWsRouter.request_stop 同样主动清空 watch 与 catalog
        link_r = _FakeMdLink()
        router = HybridWsRouter(
            [a, _make_inst('okx', 'AAA')],
            bus=CandidateBus(),
            link=link_r,
            ws_venues=frozenset({'binance'}),
            capacity=4,
        )
        router.start()
        self.addCleanup(router.stop)
        link_r.sent.clear()
        router.request_stop()
        self.assertIn((L.MSG_SET_WATCH, dict(indices=[])), link_r.sent)
        self.assertIn((L.MSG_CATALOG_UPSERT, dict(reset=True, entries=[])), link_r.sent)


# =============================================================================
# 2. G0 实进程 Rust crossex-md + AF_UNIX UDS + 全 8 所回环 WS Golden Frame Replay 对拍
# =============================================================================

@unittest.skipUnless(_crossex_md_binary() is not None, 'Requires compiled Linux crossex-md binary (WSL/Linux)')
class LiveRustWsEightVenuesParityTests(unittest.TestCase):
    """实进程 Rust crossex-md 经真实回环 WS + 真实 AF_UNIX UDS 对拍全部 8 所盘口、轮换与断连自愈。"""

    def _spawn_daemon(self, sock_path: str, extra_args: list[str]) -> subprocess.Popen:
        bin_path = _crossex_md_binary()
        proc = subprocess.Popen(
            [str(bin_path), '--socket', sock_path, '--linger-secs', '2', *extra_args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if os.path.exists(sock_path):
                return proc
            if proc.poll() is not None:
                err = proc.stderr.read().decode(errors='replace')
                raise RuntimeError(f'crossex-md exited early: {err}')
            time.sleep(0.02)
        proc.kill()
        raise RuntimeError('crossex-md did not create UDS socket')

    def _stop_proc(self, proc: subprocess.Popen):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
        for s in (proc.stdout, proc.stderr):
            if s is not None:
                s.close()

    def test_all_eight_venues_golden_frame_replay_zero_diff_over_real_uds(self):
        # 构造 8 所合约与完全一致的 Golden Frame 序列（同时喂给原生 Python WsBooks 和实进程 Rust crossex-md）
        insts = {
            'binance': _make_inst('binance', 'BTC'),
            'bybit': _make_inst('bybit', 'BTC'),
            'okx': _make_inst('okx', 'BTC'),
            'gate': _make_inst('gate', 'BTC'),
            'bitget': _make_inst('bitget', 'BTC'),
            'aster': _make_inst('aster', 'BTC'),
            'hyperliquid': _make_inst('hyperliquid', 'ETH'),
            'lighter': _make_inst('lighter', 'ETH'),
        }
        lighter_ids = {'ETH': 0}
        now_wall = time.time()
        stamp = int(now_wall * 1000)

        golden_frames_by_venue: dict[str, list[dict]] = {
            'binance': [
                {'stream': 'btcusdt@depth5@100ms', 'data': {'s': 'BTCUSDT', 'T': stamp, 'u': 10,
                 'b': [['99.50', '1.250'], ['99.00', '2.0']], 'a': [['100.50', '3.500'], ['101.00', '4.0']]}},
                {'stream': 'btcusdt@depth5@100ms', 'data': {'s': 'BTCUSDT', 'T': stamp + 20, 'u': 11,
                 'b': [['99.60', '1.750'], ['99.00', '2.0']], 'a': [['100.50', '3.500'], ['101.00', '4.0']]}},
            ],
            'aster': [
                {'stream': 'btcusdt@depth5@100ms', 'data': {'s': 'BTCUSDT', 'T': stamp, 'U': 9, 'u': 10, 'pu': 8,
                 'b': [['99.10', '2.0']], 'a': [['100.90', '2.5']]}},
                {'stream': 'btcusdt@depth5@100ms', 'data': {'s': 'BTCUSDT', 'T': stamp + 20, 'U': 11, 'u': 12, 'pu': 10,
                 'b': [['99.20', '3.0']], 'a': [['100.80', '1.5']]}},
            ],
            'bybit': [
                # 先发 snapshot + 2 deltas（检验 pre-ACK 或 post-ACK 增量合并）
                {'topic': 'orderbook.50.BTCUSDT', 'type': 'snapshot', 'cts': stamp,
                 'data': {'s': 'BTCUSDT', 'u': 10, 'seq': 20, 'b': [['99.0', '1.5'], ['98.0', '2']], 'a': [['101.0', '2.5'], ['102.0', '3']]}},
                {'topic': 'orderbook.50.BTCUSDT', 'type': 'delta', 'cts': stamp + 10,
                 'data': {'s': 'BTCUSDT', 'u': 11, 'seq': 21, 'b': [['99.0', '0']], 'a': [['101.0', '4.25']]}},
            ],
            'okx': [
                {'arg': {'channel': 'books5', 'instId': 'BTC-USDT-SWAP'}, 'action': 'snapshot',
                 'data': [{'ts': str(stamp), 'bids': [['100.1', '15', '0', '2']], 'asks': [['100.2', '25', '0', '1']]}]},
            ],
            'gate': [
                {'channel': 'futures.obu', 'event': 'update',
                 'result': {'s': 'ob.BTC_USDT.50', 't': stamp, 'u': 100, 'full': True, 'b': [['90.0', '10']], 'a': [['100.0', '20']]}},
                {'channel': 'futures.obu', 'event': 'update',
                 'result': {'s': 'ob.BTC_USDT.50', 't': stamp + 15, 'U': 101, 'u': 102, 'b': [['91.5', '12']]}},
            ],
            'bitget': [
                {'arg': {'channel': 'books5', 'instId': 'BTCUSDT', 'instType': 'USDT-FUTURES'}, 'action': 'snapshot',
                 'data': [{'ts': str(stamp), 'bids': [['99.80', '6.0']], 'asks': [['100.20', '7.0']]}]},
                # 旧时间戳帧必须被忽略
                {'arg': {'channel': 'books5', 'instId': 'BTCUSDT', 'instType': 'USDT-FUTURES'}, 'action': 'snapshot',
                 'data': [{'ts': str(stamp - 50), 'bids': [['50.00', '9.0']], 'asks': [['100.20', '7.0']]}]},
            ],
            'hyperliquid': [
                {'channel': 'l2Book', 'data': {'coin': 'ETH', 'time': stamp, 'levels': [
                    [{'px': str(2500 - i), 'sz': f'{1.5 + i}', 'n': 1} for i in range(8)],
                    [{'px': str(2501 + i), 'sz': f'{2.0 + i}', 'n': 1} for i in range(8)],
                ]}},
            ],
            'lighter': [
                {'type': 'subscribed/order_book', 'channel': 'order_book:0', 'offset': 100,
                 'order_book': {'code': 0, 'offset': 100, 'nonce': 500, 'last_updated_at': stamp * 1000,
                                'bids': [{'price': '2500.00', 'size': '2.5'}],
                                'asks': [{'price': '2500.50', 'size': '3.0'}]}},
                {'type': 'update/order_book', 'channel': 'order_book:0', 'offset': 101,
                 'order_book': {'offset': 101, 'begin_nonce': 500, 'nonce': 501, 'last_updated_at': (stamp + 25) * 1000,
                                'bids': [{'price': '2500.00', 'size': '0'}, {'price': '2500.20', 'size': '1.75'}],
                                'asks': [{'price': '2500.50', 'size': '4.20'}]}},
            ],
        }

        # 1) 先在原生 Python WsBooks 上跑一遍完全相同的 Golden Frames 作为权威黄金真值
        py_ws = WsBooks(list(insts.values()), lighter_market_ids=lighter_ids)
        py_expected = {}
        for ex, inst in insts.items():
            f = feed_for(py_ws, inst)
            if ex == 'lighter':
                f.handle(ws_wire.Frame(1, json.dumps({'type': 'connected'}), now_wall, mono_at=time.monotonic()))
                for msg in golden_frames_by_venue[ex]:
                    f.handle(ws_wire.Frame(1, json.dumps(msg), now_wall, mono_at=time.monotonic()))
            else:
                sub_cmd = f.wire.commands()[0]
                if ex == 'hyperliquid':
                    ack_msg = {'channel': 'subscriptionResponse', 'data': sub_cmd}
                else:
                    ack_msg = ack(f, sub_cmd)
                f.handle(ws_wire.Frame(1, json.dumps(ack_msg), now_wall, mono_at=time.monotonic()))
                for msg in golden_frames_by_venue[ex]:
                    f.handle(ws_wire.Frame(1, json.dumps(msg), now_wall, mono_at=time.monotonic()))
            st = f.states[inst.market.raw_symbol]
            self.assertIsNotNone(st.view, f'py baseline missing view for {ex}')
            py_expected[ex] = (
                tuple((p.as_tuple(), q.as_tuple()) for p, q in st.view.bids),
                tuple((p.as_tuple(), q.as_tuple()) for p, q in st.view.asks),
                st.view.exchange_ms,
            )

        # 2) 为全部 8 所启动本地回环 WS 服务器，驱动真实编译的 Rust crossex-md 进程 -> 真实 AF_UNIX UDS -> Python MdBooks
        servers: dict[str, _LoopbackWsServer] = {}
        for ex in insts:
            def _make_handler(venue_name: str):
                def _handler(cli: socket.socket, _conn_id: int, stop_ev: threading.Event):
                    if venue_name == 'lighter':
                        cli.sendall(_ws_server_frame(1, json.dumps({'type': 'connected'}).encode()))
                    op, raw_cmd = _read_client_ws_frame(cli)
                    if op != 1:
                        return
                    cmd = json.loads(raw_cmd.decode())
                    if venue_name in ('binance', 'aster'):
                        cli.sendall(_ws_server_frame(1, json.dumps({'result': None, 'id': cmd['id']}).encode()))
                    elif venue_name == 'bybit':
                        cli.sendall(_ws_server_frame(1, json.dumps({'op': 'subscribe', 'success': True, 'req_id': cmd['req_id']}).encode()))
                    elif venue_name == 'gate':
                        cli.sendall(_ws_server_frame(1, json.dumps({**cmd, 'result': {'status': 'success'}}).encode()))
                    elif venue_name in ('okx', 'bitget'):
                        reply = {'event': 'subscribe', 'arg': cmd['args'][0]}
                        if 'id' in cmd:
                            reply['id'] = cmd['id']
                        cli.sendall(_ws_server_frame(1, json.dumps(reply).encode()))
                    elif venue_name == 'hyperliquid':
                        cli.sendall(_ws_server_frame(1, json.dumps({'channel': 'subscriptionResponse', 'data': cmd}).encode()))
                    for msg in golden_frames_by_venue[venue_name]:
                        cli.sendall(_ws_server_frame(1, json.dumps(msg).encode()))
                        time.sleep(0.005)
                    # 保持连接存活，处理退订或退出
                    cli.settimeout(0.1)
                    while not stop_ev.is_set():
                        try:
                            op2, raw2 = _read_client_ws_frame(cli)
                            if op2 == 8:
                                break
                            if op2 == 9:
                                cli.sendall(_ws_server_frame(10, raw2))
                        except socket.timeout:
                            continue
                        except (EOFError, OSError):
                            break
                return _handler
            srv = _LoopbackWsServer(_make_handler(ex))
            servers[ex] = srv
            self.addCleanup(srv.close)

        with tempfile.TemporaryDirectory(prefix='crossex-md-ws8-') as tmp:
            sock_path = os.path.join(tmp, 'md.sock')
            extra_args = []
            for ex, srv in servers.items():
                extra_args.extend(['--ws-url', f'{ex}={srv.url}'])
            proc = self._spawn_daemon(sock_path, extra_args)
            self.addCleanup(lambda: self._stop_proc(proc))

            connected = threading.Event()
            link = MdLink(
                sock_path,
                mode='full',
                verify_clock_proof=True,
                clock_proof_max_rtt_ns=50_000_000,
                on_connect=lambda _g, _w: connected.set(),
            )
            mb = MdBooks(
                list(insts.values()),
                link=link,
                lighter_market_ids=lighter_ids,
                capacity=16,
            )
            mb.start()
            link.start()
            self.addCleanup(lambda: (mb.stop(), link.stop(release=True, timeout=2.0)))
            self.assertTrue(connected.wait(3.0), f'UDS connect failed: {link.snapshot_metrics()}')

            # 等待全部 8 所收到最终帧（注意 binance/aster/bybit/gate/lighter 各 2 帧）
            expected_rev = {
                'binance': 2, 'aster': 2, 'bybit': 2, 'okx': 1,
                'gate': 2, 'bitget': 1, 'hyperliquid': 1, 'lighter': 2,
            }
            for ex, inst in insts.items():
                _await(
                    lambda e=ex, k=inst.market.key: (
                        mb._slots[k].view is not None and mb._slots[k].revision >= expected_rev[e]
                    ),
                    timeout=5.0,
                    msg=f'timed out waiting for {ex} final book; slot={mb._slots[inst.market.key]}',
                )

            # 逐所严格比对顶 5 档 Decimal.as_tuple() 与 exchange_ms（0 差异门禁！）
            for ex, inst in insts.items():
                with self.subTest(venue=ex):
                    slot = mb._slots[inst.market.key]
                    v = slot.view
                    self.assertIsNotNone(v)
                    actual_bids = tuple((p.as_tuple(), q.as_tuple()) for p, q in v.bids)
                    actual_asks = tuple((p.as_tuple(), q.as_tuple()) for p, q in v.asks)
                    exp_bids, exp_asks, exp_ms = py_expected[ex]
                    self.assertEqual(actual_bids, exp_bids, f'{ex} bids mismatch')
                    self.assertEqual(actual_asks, exp_asks, f'{ex} asks mismatch')
                    self.assertEqual(v.exchange_ms, exp_ms, f'{ex} exchange_ms mismatch')
                    # 验证读盘口全绿
                    books, tok = mb.read_books([inst], time.time(), max_age=5.0)
                    self.assertIsNotNone(books, f'{ex} read_books failed: {tok}')
                    self.assertEqual(mb.hedge_stale_status(inst, time.time(), max_age=5.0)[0], 'fresh')

            # 验证 Gate 请求头 X-Gate-Size-Decimal: 1 确实发送给交易所
            self.assertTrue(servers['gate'].headers_seen)
            self.assertEqual(servers['gate'].headers_seen[0].get('x-gate-size-decimal'), '1')
            self.assertEqual(link.snapshot_metrics().get('clock_violations', 0), 0)

            # 验证 GOODBYE(release=true) 立即释放全部上游 WS 连接（不挂机出网 I12）
            mb.stop()
            link.stop(release=True, timeout=2.0)
            _await(
                lambda: all(s.closed_count >= 1 for s in servers.values()),
                timeout=3.0,
                msg='upstream WS connections were not closed after GOODBYE(release=true)',
            )

    def test_compressed_binance_rotation_and_sidecar_restart_self_heal(self):
        bn = _make_inst('binance', 'BTC')
        seq_box = [100]

        def bn_handler(cli: socket.socket, conn_id: int, stop_ev: threading.Event):
            op, raw_cmd = _read_client_ws_frame(cli)
            if op != 1:
                return
            cmd = json.loads(raw_cmd.decode())
            cli.sendall(_ws_server_frame(1, json.dumps({'result': None, 'id': cmd['id']}).encode()))
            cli.settimeout(0.05)
            while not stop_ev.is_set():
                seq_box[0] += 1
                u = seq_box[0]
                stamp = int(time.time() * 1000)
                frame = {
                    'stream': 'btcusdt@depth5@100ms',
                    'data': {'s': 'BTCUSDT', 'T': stamp, 'u': u, 'b': [['100.0', '5.0']], 'a': [['100.1', '5.0']]},
                }
                cli.sendall(_ws_server_frame(1, json.dumps(frame).encode()))
                time.sleep(0.08)

        srv = _LoopbackWsServer(bn_handler)
        self.addCleanup(srv.close)

        with tempfile.TemporaryDirectory(prefix='crossex-md-rot-') as tmp:
            sock_path = os.path.join(tmp, 'md.sock')
            proc = self._spawn_daemon(
                sock_path,
                ['--ws-url', f'binance={srv.url}', '--ws-rotation-secs', '1,10', '--ws-feed-state-ms', '100'],
            )
            self.addCleanup(lambda: self._stop_proc(proc))

            bus = CandidateBus()
            link = MdLink(sock_path, mode='full', verify_clock_proof=True, clock_proof_max_rtt_ns=50_000_000)
            mb = MdBooks([bn], bus=bus, link=link, capacity=4)
            mb.start()
            link.start()
            self.addCleanup(lambda: (mb.stop(), link.stop(release=True, timeout=2.0)))

            # 1) 首次上线 epoch=1
            _await(
                lambda: mb._slots[bn.market.key].rust_shard_epoch == 1 and mb._slots[bn.market.key].view is not None,
                timeout=4.0,
                msg='initial binance epoch=1 did not come online',
            )
            # 2) 1s 后触发压缩 22h 轮换，无缝晋升至 rust_shard_epoch >= 2 且连接数 >= 2
            _await(
                lambda: mb._slots[bn.market.key].rust_shard_epoch >= 2 and srv.connections >= 2,
                timeout=5.0,
                msg=f'binance compressed rotation did not promote; slot={mb._slots[bn.market.key]} conns={srv.connections}',
            )
            self.assertIsNotNone(mb.read_books([bn], time.time(), max_age=2.0)[0])

            # 3) 模拟 crossex-md 崩溃重启：立即 fail-closed + 触发对冲告警，随后 <2s 自动重连恢复
            bus.register_hedge(bn.market.key, 'buy')
            bus.take_maker_urgent()
            self._stop_proc(proc)
            _await(
                lambda: mb.read_books([bn], time.time())[1] == 'inactive_book',
                timeout=2.0,
                msg='disconnect did not fail-closed to inactive_book',
            )
            self.assertTrue(bus.take_maker_urgent())

            proc2 = self._spawn_daemon(
                sock_path,
                ['--ws-url', f'binance={srv.url}', '--ws-feed-state-ms', '100'],
            )
            self.addCleanup(lambda: self._stop_proc(proc2))
            t_restarted = time.monotonic()
            _await(
                lambda: mb.read_books([bn], time.time(), max_age=2.0)[0] is not None,
                timeout=3.0,
                msg='sidecar restart did not auto-recover books',
            )
            self.assertLess(time.monotonic() - t_restarted, 2.5)

    def test_live_rust_linger_rebind_replays_top_without_epoch_stall(self):
        """验证 linger 窗口内同合约热重连（can_rebind）立即回放完整 TopRecord，不因后续 TouchRecord 卡死 book_epoch。"""
        bn = _make_inst('binance', 'BTC')
        send_identical = threading.Event()

        def bn_handler(cli: socket.socket, conn_id: int, stop_ev: threading.Event):
            op, raw_cmd = _read_client_ws_frame(cli)
            if op != 1:
                return
            cmd = json.loads(raw_cmd.decode())
            cli.sendall(_ws_server_frame(1, json.dumps({'result': None, 'id': cmd['id']}).encode()))
            # 发送首帧建簿后，仅发送相同顶档（Rust 会产出 TouchRecord），检测 linger 重连是否回放 TopRecord。
            u = 100
            stamp = int(time.time() * 1000)
            frame0 = {
                'stream': 'btcusdt@depth5@100ms',
                'data': {'s': 'BTCUSDT', 'T': stamp, 'u': u, 'b': [['200.0', '3.0']], 'a': [['200.1', '4.0']]},
            }
            cli.sendall(_ws_server_frame(1, json.dumps(frame0).encode()))
            while not stop_ev.is_set():
                if send_identical.is_set():
                    u += 1
                    stamp = int(time.time() * 1000)
                    frame_same = {
                        'stream': 'btcusdt@depth5@100ms',
                        'data': {'s': 'BTCUSDT', 'T': stamp, 'u': u, 'b': [['200.0', '3.0']], 'a': [['200.1', '4.0']]},
                    }
                    cli.sendall(_ws_server_frame(1, json.dumps(frame_same).encode()))
                time.sleep(0.06)

        srv = _LoopbackWsServer(bn_handler)
        self.addCleanup(srv.close)

        with tempfile.TemporaryDirectory(prefix='crossex-md-rebind-') as tmp:
            sock_path = os.path.join(tmp, 'md.sock')
            proc = self._spawn_daemon(
                sock_path,
                ['--linger-secs', '10', '--ws-url', f'binance={srv.url}', '--ws-feed-state-ms', '100'],
            )
            self.addCleanup(lambda: self._stop_proc(proc))

            # 1) 首个会话上线并建簿，随后非释放断开让 crossex-md 进入 linger 保持上游暖连接
            link1 = MdLink(sock_path, mode='full', verify_clock_proof=False)
            mb1 = MdBooks([bn], link=link1, capacity=4)
            mb1.start()
            link1.start()
            _await(
                lambda: mb1.read_books([bn], time.time(), max_age=5.0)[0] is not None,
                timeout=4.0,
                msg='first session binance book did not come online',
            )
            # 直接关闭 UDS 不发 GOODBYE(release=true) 也不发空 catalog（模拟进程重启进入 linger 热重连）
            link1.stop(release=False, timeout=2.0)
            mb1._started = False  # 避免 stop() 补发清空目录
            self.assertEqual(srv.connections, 1)

            # 2) linger 窗口内第二会话连上并重订同合约（相同 slot_epoch=0），上游仅推相同顶档（TouchRecord）
            send_identical.set()
            link2 = MdLink(sock_path, mode='full', verify_clock_proof=False)
            mb2 = MdBooks([bn], link=link2, capacity=4)
            mb2.start()
            link2.start()
            self.addCleanup(lambda: (mb2.stop(), link2.stop(release=True, timeout=2.0)))

            _await(
                lambda: mb2.read_books([bn], time.time(), max_age=5.0)[0] is not None,
                timeout=4.0,
                msg=f'linger rebind stuck (missing TopRecord replay): {mb2.read_books([bn], time.time(), max_age=5.0)}',
            )
            # 确认确实复用了原 WS 连接（连接数仍为 1）
            self.assertEqual(srv.connections, 1)

    def test_live_rust_large_chunked_frames_survive_2ms_p1_ticks_without_desync(self):
        """P0 对抗回归：分片慢速发送 >=600KB 大帧跨越多次 2ms p1_tick 与活跃 WS 刷出，验证零字节丢失/零断连。"""
        bn = _make_inst('binance', 'BTC')

        def bn_handler(cli: socket.socket, _conn_id: int, stop_ev: threading.Event):
            op, raw_cmd = _read_client_ws_frame(cli)
            if op != 1:
                return
            cmd = json.loads(raw_cmd.decode())
            cli.sendall(_ws_server_frame(1, json.dumps({'result': None, 'id': cmd['id']}).encode()))
            u = 1
            while not stop_ev.is_set():
                u += 1
                stamp = int(time.time() * 1000)
                frame = {
                    'stream': 'btcusdt@depth5@100ms',
                    'data': {
                        's': 'BTCUSDT', 'T': stamp, 'u': u,
                        'b': [[f'{100 + (u % 5) * 0.1:.1f}', '3.0']],
                        'a': [[f'{100.5 + (u % 5) * 0.1:.1f}', '4.0']],
                    },
                }
                try:
                    cli.sendall(_ws_server_frame(1, json.dumps(frame).encode()))
                except OSError:
                    return
                time.sleep(0.005)

        srv = _LoopbackWsServer(bn_handler)
        self.addCleanup(srv.close)

        with tempfile.TemporaryDirectory(prefix='crossex-md-bigframe-') as tmp:
            sock_path = os.path.join(tmp, 'md.sock')
            proc = self._spawn_daemon(
                sock_path,
                ['--ws-url', f'binance={srv.url}', '--ws-feed-state-ms', '50'],
            )
            self.addCleanup(lambda: self._stop_proc(proc))

            # 直接走原生 AF_UNIX 套接字建立会话，启动活跃 WS 盘口刷出，同时以 8KB 分片+4ms 间隔发送 >600KB SENTINEL_BASELINE 帧
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(5.0)
            s.connect(sock_path)
            self.addCleanup(s.close)

            def _recv_exact(n: int) -> bytes:
                buf = bytearray()
                while len(buf) < n:
                    ch = s.recv(n - len(buf))
                    if not ch:
                        raise EOFError('unexpected_eof_on_large_frame_test')
                    buf.extend(ch)
                return bytes(buf)

            t0 = time.monotonic_ns()
            hello = encode_json_frame(L.MSG_HELLO, {
                'client_id': 'bigframe-test', 'session_gen': 1,
                'layout_fingerprint': L.LAYOUT_FINGERPRINT,
                't0_mono_ns': t0, 't0_wall_ns': time.time_ns(), 'mode': 'full',
            }, flags=L.FLAG_URGENT, seq_or_req_id=1)
            s.sendall(hello)
            plen, mtype, _, _ = decode_frame_header(_recv_exact(L.FRAME_HEADER_SIZE))
            self.assertEqual(mtype, L.MSG_WELCOME)
            _ = _recv_exact(plen)

            # 订阅 binance 触发高频 2ms p1_tick + outbox wake_notified 并发刷出
            s.sendall(encode_json_frame(L.MSG_CATALOG_UPSERT, {
                'reset': True,
                'entries': [{'idx': 1, 'key': bn.market.key, 'exchange': 'binance', 'raw_symbol': 'BTCUSDT'}],
            }, flags=L.FLAG_URGENT, seq_or_req_id=2))
            s.sendall(encode_json_frame(L.MSG_SUBSCRIBE, {'idx': 1, 'slot_epoch': 0}, flags=L.FLAG_URGENT, seq_or_req_id=3))

            # 构造 >600KB 的合法 SENTINEL_BASELINE 大帧并刻意按 8KB 分片、每片间隔 4ms 慢速写入（跨越数十次 2ms p1_tick）
            big_states = {
                f'binance|future|SYM{i:05d}USDT::okx|future|SYM{i:05d}USDT': None
                for i in range(11000)
            }
            big_frame = encode_json_frame(L.MSG_SENTINEL_BASELINE, {
                'sync_id': 1,
                'plan_gen': 1,
                'chunk_index': 0,
                'is_final': True,
                'reset': True,
                'states': big_states,
            }, flags=L.FLAG_URGENT, seq_or_req_id=4)
            self.assertGreater(len(big_frame), 600_000)

            chunk_sz = 8192
            for off in range(0, len(big_frame), chunk_sz):
                s.sendall(big_frame[off:off + chunk_sz])
                time.sleep(0.004)

            # 紧接着发 PING，验证 Rust 端完整解析了 >600KB 大帧且帧边界零错位，能正常回复 PONG
            ping_t0 = time.monotonic_ns()
            s.sendall(encode_json_frame(
                L.MSG_PING, {'t0_mono_ns': ping_t0, 't0_wall_ns': time.time_ns()},
                flags=L.FLAG_URGENT, seq_or_req_id=99,
            ))

            got_pong = False
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                plen, mtype, _, req_id = decode_frame_header(_recv_exact(L.FRAME_HEADER_SIZE))
                body = _recv_exact(plen) if plen else b''
                if mtype == L.MSG_PONG and req_id == 99:
                    pong = json.loads(body.decode('utf-8'))
                    self.assertEqual(pong['t0_mono_ns'], ping_t0)
                    got_pong = True
                    break
            self.assertTrue(got_pong, 'did not receive PONG after chunked >600KB frame (possible select! cancel desync)')
            s.sendall(encode_json_frame(
                L.MSG_GOODBYE, {'release': True, 'reason': 'test_done'},
                flags=L.FLAG_URGENT, seq_or_req_id=100,
            ))


if __name__ == '__main__':
    unittest.main()
