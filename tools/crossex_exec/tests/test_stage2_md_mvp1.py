"""Stage 2 Step 2.1 (MVP-1) G0 offline gate, UDS protocol, Sentinel parity, and degradation tests."""

from dataclasses import replace
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tools.crossex_exec import __main__ as main
from tools.crossex_exec import _md_layout as L
from tools.crossex_exec.baseline import pair_key, pair_key_v2
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.fast_io import (
    FastIO,
    LiteTransport,
    PYTHON_SPLIT_RATES,
    RUST_SPLIT_RATES,
    _RATES,
)
from tools.crossex_exec.md_link import (
    MdLink,
    ProtocolError,
    decode_book_batch,
    decode_feed_state,
    decode_frame_header,
    decode_slot_event,
    decode_tee_payload,
    encode_frame,
    encode_json_frame,
    encode_tee_payload,
)
from tools.crossex_exec.md_sentinel import (
    SidecarSentinelProxy,
    build_sentinel_baseline_chunks,
    build_sentinel_catalog_chunks,
    build_sentinel_hotparams,
    secs_to_ns,
)
from tools.crossex_exec.md_shadow import ShadowSentinelTee
from tools.crossex_exec.sentinel import OpenGateSnapshot, Sentinel, SentinelHint
from tools.crossex_exec.settings import md_sidecar_settings
from tools.crossex_exec.storage import Store
from tools.crossex_exec.tests.test_wave7_sentinel import (
    GATE_OPEN,
    MONO,
    VENUES,
    WALL,
    batch_for,
    contract,
    make_plan,
    market_round,
    row_for,
    state,
    v2,
)
from tools.crossex_exec.tests.test_ws_books import ack, deliver, feed_for, instrument, snapshot
from tools.crossex_exec.ws_books import WsBooks


def _recv_frame(sock: socket.socket) -> tuple[int, int, int, bytes]:
    hdr = bytearray()
    while len(hdr) < L.FRAME_HEADER_SIZE:
        chunk = sock.recv(L.FRAME_HEADER_SIZE - len(hdr))
        if not chunk:
            raise EOFError('closed')
        hdr.extend(chunk)
    plen, mtype, flags, seq = decode_frame_header(hdr)
    body = bytearray()
    while len(body) < plen:
        chunk = sock.recv(plen - len(body))
        if not chunk:
            raise EOFError('closed')
        body.extend(chunk)
    return mtype, flags, seq, bytes(body)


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


class LayoutAndCodecTests(unittest.TestCase):
    def test_generated_layout_sizes_and_fingerprint(self):
        self.assertEqual(L.FRAME_MAGIC, 0xC7)
        self.assertEqual(L.PROTOCOL_VERSION, 1)
        self.assertEqual(L.TOP_LEVELS_N, 5)
        self.assertEqual(len(L.LAYOUT_FINGERPRINT), 16)
        self.assertEqual(L.FRAME_HEADER_STRUCT.size, 16)
        self.assertEqual(L.BATCH_HEADER_STRUCT.size, 16)
        self.assertEqual(L.TOP_RECORD_HEADER_STRUCT.size, 64)
        self.assertEqual(L.TOUCH_RECORD_STRUCT.size, 56)
        self.assertEqual(L.SLOT_EVENT_STRUCT.size, 32)
        self.assertEqual(L.FEED_STATE_STRUCT.size, 32)
        self.assertEqual(L.TEE_HEADER_STRUCT.size, 32)

    def test_binary_records_roundtrip_and_strict_validation(self):
        # 构造含 TopRecord (8B 对齐) + TouchRecord 的 BOOK_BATCH
        top_hdr = L.TOP_RECORD_HEADER_STRUCT.pack(
            7, 3, 9, L.RECORD_KIND_TOP, L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED,
            11, 999_000, 1_800_000_000_000_000_000, 1_800_000_000_123, 555, 1, 1,
        )
        levels = b'\x06100.25\x0612.500\x06100.30\x038.1'
        pad_len = (-len(levels)) % 8
        top_rec = top_hdr + levels + (b'\x00' * pad_len)
        touch_rec = L.TOUCH_RECORD_STRUCT.pack(
            8, 4, 9, L.RECORD_KIND_TOUCH, L.BOOK_FLAG_SKIP_CLEAN,
            12, 1_000_000, 1_800_000_000_001_000_000, 1_800_000_000_200, 556,
        )
        batch_payload = L.BATCH_HEADER_STRUCT.pack(1_234_567, 2, 0) + top_rec + touch_rec
        batch_mono_ns, batch_flags, recs = decode_book_batch(batch_payload)
        self.assertEqual((batch_mono_ns, batch_flags, len(recs)), (1_234_567, 0, 2))
        self.assertEqual(recs[0]['idx'], 7)
        self.assertEqual(recs[0]['bids'], [(b'100.25', b'12.500')])
        self.assertEqual(recs[0]['asks'], [(b'100.30', b'8.1')])
        self.assertEqual(recs[1]['idx'], 8)
        self.assertEqual(recs[1]['record_kind'], L.RECORD_KIND_TOUCH)

        se = decode_slot_event(L.SLOT_EVENT_STRUCT.pack(4, 2, 1, L.SLOT_EVENT_GAP, 0, 1_800_000_000_000, 555))
        self.assertEqual(se['kind'], L.SLOT_EVENT_GAP)
        fs = decode_feed_state(L.FEED_STATE_STRUCT.pack(1, 2, L.VENUE_BINANCE, L.FEED_STATE_ACTIVE, 100, 200))
        self.assertEqual(fs['venue_id'], L.VENUE_BINANCE)

        tee = encode_tee_payload(
            recv_wall_ns=1_800_000_000_000_000_000, recv_mono_ns=500_000_000,
            round_id=9, venue_id=L.VENUE_OKX, tee_flags=L.TEE_FLAG_ROUND_END, raw_bytes=b'{"ok":1}',
        )
        hdr, body = decode_tee_payload(tee)
        self.assertEqual(hdr['round_id'], 9)
        self.assertEqual(bytes(body), b'{"ok":1}')

        # 拒绝坏 magic / 坏 version / 超大载荷 / NaN JSON
        bad_magic = bytearray(encode_frame(L.MSG_BOOK_BATCH, b'\x00' * 16))
        bad_magic[4] = 0x00
        with self.assertRaisesRegex(ProtocolError, 'invalid_magic'):
            decode_frame_header(bad_magic)
        with self.assertRaisesRegex(ProtocolError, 'payload_too_large'):
            encode_frame(L.MSG_BOOK_BATCH, b'x' * (L.MAX_DATA_PAYLOAD_LEN + 1))
        with self.assertRaises(ValueError):
            encode_json_frame(L.MSG_PING, {'t0_mono_ns': float('nan')})


class MdSettingsTests(unittest.TestCase):
    def test_d4_orthogonal_knobs_and_fail_closed(self):
        default = md_sidecar_settings({})
        self.assertEqual(default['mode'], 'off')
        self.assertTrue(default['valid'])
        self.assertEqual(default['ws_venues'], frozenset())
        self.assertEqual(default['ws_shadow_venues'], frozenset())
        self.assertFalse(default['sentinel_tee'])

        shadow = md_sidecar_settings({'CROSSEX_MD_SIDECAR_MODE': 'shadow', 'CROSSEX_MD_WS_SHADOW_VENUES': 'binance,bybit'})
        self.assertTrue(shadow['valid'])
        self.assertEqual(shadow['mode'], 'shadow')
        self.assertTrue(shadow['sentinel_tee'])
        self.assertEqual(shadow['ws_shadow_venues'], frozenset({'binance', 'bybit'}))

        # 一键冷回退：只改 MODE=off 即使残留 WS_VENUES 也不报错
        rollback = md_sidecar_settings({
            'CROSSEX_MD_SIDECAR_MODE': 'off',
            'CROSSEX_MD_WS_VENUES': 'binance,bybit',
            'CROSSEX_MD_WS_SHADOW_VENUES': 'binance',
        })
        self.assertTrue(rollback['valid'])
        self.assertEqual(rollback['mode'], 'off')
        self.assertEqual(rollback['ws_venues'], frozenset())

        # full 模式下 WS_VENUES 与 WS_SHADOW_VENUES 重叠必须 fail-closed
        overlap = md_sidecar_settings({
            'CROSSEX_MD_SIDECAR_MODE': 'full',
            'CROSSEX_MD_WS_VENUES': 'binance,bybit',
            'CROSSEX_MD_WS_SHADOW_VENUES': 'bybit,okx',
        })
        self.assertFalse(overlap['valid'])
        self.assertEqual(overlap['mode'], 'off')

        bad = md_sidecar_settings({'CROSSEX_MD_SIDECAR_MODE': 'hybrid'})
        self.assertFalse(bad['valid'])
        self.assertEqual(bad['mode'], 'off')


class FastIoSplitAndInterlockTests(unittest.TestCase):
    def test_static_split_sum_equals_full_rates_and_disables_ticker_pool(self):
        self.assertEqual(set(PYTHON_SPLIT_RATES), set(_RATES))
        self.assertEqual(set(RUST_SPLIT_RATES), set(_RATES))
        for ex, full_rate in _RATES.items():
            self.assertAlmostEqual(PYTHON_SPLIT_RATES[ex] + RUST_SPLIT_RATES[ex], full_rate)

        t = LiteTransport(
            transport_fn=lambda url, timeout: b'[]',
            enable_ticker_pool=False,
            rate_overrides=PYTHON_SPLIT_RATES,
        )
        self.addCleanup(t.close)
        self.assertIsNone(t._ticker_pool)
        self.assertIsNone(t.get('binance', '/fapi/v1/ticker/bookTicker', deadline_mono=time.monotonic() + 1, lane='ticker'))
        self.assertEqual(t.get('binance', '/fapi/v1/depth?symbol=BTCUSDT&limit=20', deadline_mono=time.monotonic() + 1), b'[]')

    def test_bidirectional_429_418_interlock_without_echo(self):
        now = [100.0]
        emitted = []
        opener = Mock(side_effect=[
            (429, {'Retry-After': '12'}, b''),
            (418, {}, b''),
            b'ok',
        ])
        t = LiteTransport(
            transport_fn=opener,
            mono=lambda: now[0],
            clock=lambda: WALL,
            on_rate_limit=lambda ex, retry_s, status: emitted.append((ex, retry_s, status)),
        )
        self.addCleanup(t.close)

        # 本地收到 429 通知对端
        self.assertIsNone(t.get('binance', '/fapi/v1/depth', deadline_mono=now[0] + 1))
        self.assertEqual(emitted, [('binance', 12.0, 429)])

        # 本地收到 418 无 Retry-After 默认 60s 退避并通知对端
        self.assertIsNone(t.get('okx', '/api/v5/market/books', deadline_mono=now[0] + 1))
        self.assertEqual(emitted[-1], ('okx', 60.0, 418))

        # 接收对端 Rust 传来的限频：立即熔断本地对应所且绝不触发回调回传（防乒乓），并夹紧在 60s 内
        before_len = len(emitted)
        self.assertTrue(t.apply_external_rate_limit('bybit', 999.0))
        self.assertEqual(len(emitted), before_len)
        self.assertIsNone(t.get('bybit', '/v5/market/orderbook', deadline_mono=now[0] + 1))
        self.assertEqual(t.snapshot_metrics()['circuit_open'], 1)
        now[0] += 60.5
        self.assertEqual(t.get('bybit', '/v5/market/orderbook', deadline_mono=now[0] + 1), b'ok')

    def test_off_mode_preserves_baseline_418_semantics_and_goodbye_flushes_pending_tx(self):
        """回归验证：1) 默认（MODE=off）不改变 418 基线行为；2) stop() 先排空残留 tx_buf 再发 GOODBYE 防半帧错位。"""
        now = [100.0]
        t_off = LiteTransport(
            transport_fn=Mock(side_effect=[(418, {}, b''), b'ok']),
            mono=lambda: now[0],
            clock=lambda: WALL,
        )
        self.addCleanup(t_off.close)
        # MODE=off 下 418 走基线 http_error（普通短错误退避，不触发 60s rate_limited 熔断）
        self.assertIsNone(t_off.get('okx', '/api/v5/market/books', deadline_mono=now[0] + 1))
        self.assertEqual(t_off.snapshot_metrics()['rate_limited'], 0)
        now[0] += 5.0
        self.assertEqual(t_off.get('okx', '/api/v5/market/books', deadline_mono=now[0] + 1), b'ok')

        # 验证 _send_goodbye_best_effort 完整合并 pending_tx（模拟残留半帧）后再追加 GOODBYE
        c_sock, s_sock = socket.socketpair()
        self.addCleanup(c_sock.close)
        self.addCleanup(s_sock.close)
        link = MdLink(verify_clock_proof=False)
        first_frame = encode_json_frame(L.MSG_PING, {'t0_mono_ns': 1, 't0_wall_ns': 2}, flags=L.FLAG_URGENT, seq_or_req_id=1)
        # 先发前半帧，后半帧留在 pending_tx
        split = len(first_frame) // 2
        c_sock.sendall(first_frame[:split])
        pending = bytearray(first_frame[split:])
        link._send_goodbye_best_effort(c_sock, pending)
        c_sock.shutdown(socket.SHUT_WR)
        raw = bytearray()
        while True:
            chunk = s_sock.recv(4096)
            if not chunk:
                break
            raw.extend(chunk)
        # 对端必须能严丝合缝解出完整 PING + 完整 GOODBYE(release=True)，零帧边界错位
        plen1, mt1, _, _ = decode_frame_header(raw)
        end1 = L.FRAME_HEADER_SIZE + plen1
        self.assertEqual(mt1, L.MSG_PING)
        plen2, mt2, _, _ = decode_frame_header(raw[end1:])
        end2 = end1 + L.FRAME_HEADER_SIZE + plen2
        self.assertEqual(mt2, L.MSG_GOODBYE)
        gb = json.loads(raw[end1 + L.FRAME_HEADER_SIZE:end2].decode('utf-8'))
        self.assertTrue(gb['release'])
        self.assertEqual(end2, len(raw))


class WsBooksTwoStageTimingTests(unittest.TestCase):
    def test_stage_timing_metrics_records_parse_and_candidate_stages(self):
        from collections import deque
        from tools.crossex_exec.ws_wire import Frame

        class _StubWire:
            def __init__(self, inner):
                self._inner = inner
                self.want_recv = None
                self.want_send = None
                self.out_size = 0
                self.buffer = b''
                self.last_rx_at = time.monotonic()
                self._frames = deque()

            def check_send_timeout(self, _now):
                pass

            def buffered_read_ready(self):
                return bool(self._frames)

            def next_frame(self):
                return self._frames.popleft() if self._frames else None

            def receive(self):
                pass

            def flush(self):
                pass

            def queue(self, *args, **kwargs):
                return self._inner.queue(*args, **kwargs)

            def push(self, payload_dict):
                now = time.time()
                self._frames.append(Frame(1, json.dumps(payload_dict), now, mono_at=time.monotonic()))

        bn = instrument('binance', 'BTC')
        by = instrument('bybit', 'BTC')
        books = WsBooks([bn, by])
        f_bn = feed_for(books, bn)
        f_by = feed_for(books, by)
        deliver(f_bn, ack(f_bn, json.loads(f_bn.wire.sent[0][1])))
        deliver(f_by, ack(f_by, json.loads(f_by.wire.sent[0][1])))
        w_bn = _StubWire(f_bn.wire)
        w_by = _StubWire(f_by.wire)
        f_bn.wire = w_bn
        f_by.wire = w_by
        now_ms = int(time.time() * 1000)
        # 经真实 _Feed.service 路径驱动两段埋点
        w_bn.push(snapshot(bn, now_ms))
        f_bn.service(1)
        w_by.push(snapshot(by, now_ms))
        f_by.service(1)
        stats = books.stage_timing_metrics()
        self.assertGreaterEqual(stats['frames_handled'], 2)
        self.assertGreaterEqual(stats['batches'], 2)
        self.assertGreaterEqual(stats['candidate_updates'], 2)
        self.assertAlmostEqual(stats['parse_book_share'] + stats['candidate_eval_share'], 1.0, places=3)
        self.assertGreaterEqual(stats['parse_book_ms']['count'], 2)
        self.assertGreaterEqual(stats['candidate_eval_ms']['count'], 2)


class MdLinkAndProxyUnitTests(unittest.TestCase):
    def test_md_link_handshake_ping_goodbye_and_fail_closed_seq_gap(self):
        srv_sock, cli_sock = socket.socketpair()
        received = []
        connected_ev = threading.Event()
        disconnected_ev = threading.Event()
        disconnect_reasons = []

        def fake_server():
            try:
                mtype, _f, req_id, body = _recv_frame(srv_sock)
                self.assertEqual(mtype, L.MSG_HELLO)
                hello = json.loads(body)
                now_m = time.monotonic_ns()
                welcome = dict(
                    server_version='0.1.0-test',
                    layout_fingerprint=L.LAYOUT_FINGERPRINT,
                    top_levels_n=L.TOP_LEVELS_N,
                    session_gen=hello['session_gen'],
                    t0_mono_ns=hello['t0_mono_ns'],
                    t1_mono_ns=now_m,
                    t1_wall_ns=time.time_ns(),
                    linger_secs=15,
                )
                srv_sock.sendall(encode_json_frame(L.MSG_WELCOME, welcome, flags=L.FLAG_URGENT, seq_or_req_id=req_id))
                # 发送一条跳号数据帧（期望 seq=1，实发 seq=2）验证立即 fail-closed 断连
                bad_seq_ev = encode_frame(
                    L.MSG_SLOT_EVENT,
                    L.SLOT_EVENT_STRUCT.pack(1, 1, 1, L.SLOT_EVENT_GAP, 0, 1000, 1000),
                    flags=L.FLAG_URGENT,
                    seq_or_req_id=2,
                )
                srv_sock.sendall(bad_seq_ev)
                srv_sock.settimeout(1.0)
                while True:
                    try:
                        m, _fl, _sq, b = _recv_frame(srv_sock)
                        received.append((m, b))
                    except (EOFError, OSError):
                        break
            finally:
                srv_sock.close()

        t_srv = threading.Thread(target=fake_server, daemon=True)
        t_srv.start()
        dialed = [False]

        def dial_once():
            if dialed[0]:
                raise ConnectionRefusedError('stop_redial')
            dialed[0] = True
            return cli_sock

        link = MdLink(
            dial_fn=dial_once,
            verify_clock_proof=True,
            clock_proof_max_rtt_ns=500_000_000,
            on_connect=lambda g, w: connected_ev.set(),
            on_disconnect=lambda g, r: (disconnect_reasons.append(r), disconnected_ev.set()),
        )
        link.start()
        try:
            self.assertTrue(connected_ev.wait(2.0))
            self.assertTrue(disconnected_ev.wait(2.0))
            self.assertTrue(any('data_seq_gap' in r for r in disconnect_reasons), disconnect_reasons)
            self.assertEqual(link.snapshot_metrics()['seq_errors'], 1)
        finally:
            link.stop(timeout=1.0)
            t_srv.join(1.0)

    def test_proxy_fail_closed_on_disconnect_and_clock_drift_and_v2_none_serialization(self):
        buy = contract('binance', 'BTC')
        sell = contract('bybit', 'BTC')
        plan = make_plan(
            [buy, sell],
            baseline_states={v2(buy, sell): None, pair_key('BTC', 'binance', 'bybit'): state()},
            max_baseline_bps=float('nan'),
        )
        bs_chunks = build_sentinel_baseline_chunks(plan, sync_id=1)
        self.assertEqual(len(bs_chunks), 1)
        self.assertIn(v2(buy, sell), bs_chunks[0]['states'])
        self.assertIsNone(bs_chunks[0]['states'][v2(buy, sell)])
        hot = build_sentinel_hotparams(
            plan, gate=GATE_OPEN, paused=False, interval_s=1.0,
            prewarm_enabled=True, trigger_rpm=60.0, tee_mode=False,
        )
        # NaN 必须序列化为 None（允许严格 allow_nan=False JSON 传输，Rust 侧解码回 NaN fail-closed）
        self.assertIsNone(hot['max_baseline_bps'])
        encode_json_frame(L.MSG_SENTINEL_HOTPARAMS, hot)

        # 验证 SidecarSentinelProxy 断连即刻清队列（fail-closed）与时钟漂移清队列
        sent_frames = []
        fake_link = SimpleNamespace(
            connected=True,
            register_lifecycle=lambda **kw: None,
            unregister_lifecycle=lambda **kw: None,
            set_handlers=lambda **kw: None,
            start=lambda: None,
            next_req_id=lambda: 1,
            enqueue_batch=lambda frames, urgent=True: sent_frames.extend(frames) or True,
            send_json=lambda mt, body, urgent=True: sent_frames.append((mt, body)) or True,
        )
        now_m = [100.0]
        prewarmed = []
        proxy = SidecarSentinelProxy(
            fake_link, plan=plan, open_gate=GATE_OPEN,
            mono_clock=lambda: now_m[0], wall_clock=lambda: WALL, prewarm_fn=prewarmed.append,
        )
        proxy._on_sentinel_round(dict(
            plan_gen=plan.plan_gen,
            open_gate_gen=GATE_OPEN.gen,
            matched_directions=1,
            hints=[dict(
                buy_key=buy.market.key, sell_key=sell.market.key, base='BTC', side_mode='maker_buy',
                buy_bid=100.0, buy_ask=100.1, sell_bid=100.3, sell_ask=100.35,
                score_bps=20.0, est_net_bps=20.0, exch_ts=WALL, recv_mono=99.9,
                plan_gen=plan.plan_gen, hint_id=1,
            )],
            prewarm_keys=[buy.market.key, sell.market.key],
        ))
        self.assertEqual(proxy.snapshot_metrics()['queue_size'], 1)
        self.assertEqual(prewarmed, [[buy.market.key, sell.market.key]])

        # 时钟漂移 >50ms 仅清未绑定 Hint 队列
        proxy._on_clock_drift(80.0)
        self.assertEqual(proxy.snapshot_metrics()['queue_size'], 0)
        self.assertIsNone(proxy.pop_ready(now_m[0]))

        # 重新注入后模拟断连 -> 立刻清队列且 pop_ready 返回 None
        proxy._on_sentinel_round(dict(
            plan_gen=plan.plan_gen, open_gate_gen=GATE_OPEN.gen, matched_directions=1,
            hints=[dict(
                buy_key=buy.market.key, sell_key=sell.market.key, base='BTC', side_mode='maker_buy',
                buy_bid=100.0, buy_ask=100.1, sell_bid=100.3, sell_ask=100.35,
                score_bps=20.0, est_net_bps=20.0, exch_ts=WALL, recv_mono=99.9,
                plan_gen=plan.plan_gen, hint_id=2,
            )],
            prewarm_keys=[],
        ))
        fake_link.connected = False
        proxy._on_disconnect(2, 'peer_eof')
        self.assertEqual(proxy.snapshot_metrics()['queue_size'], 0)
        self.assertIsNone(proxy.pop_ready(now_m[0]))

    def test_mode_off_degradation_creates_zero_sidecar_objects(self):
        store = Store(':memory:')
        self.addCleanup(store.close)
        legs = (instrument('binance'), instrument('bybit'))
        keys = tuple(i.market.key for i in legs)
        market = SimpleNamespace(mapping=dict(zip(keys, legs)), clock=lambda: WALL)
        eng = Engine(store, market, SimpleNamespace(cross=None, bitget=None), clock=market.clock)
        self.addCleanup(eng.close)
        cfg = dict(CROSSEX_W7_SENTINEL_MODE='shadow', CROSSEX_MD_SIDECAR_MODE='off')
        coord = main.Phase3Coordinator(eng, store, cfg, [])
        self.addCleanup(coord.stop)
        self.assertEqual(coord._md_cfg['mode'], 'off')
        self.assertIsNone(coord._md_link)
        self.assertIsNone(coord._md_shadow)
        fio = coord._new_w7_fast_io()
        self.addCleanup(fio.close)
        self.assertIsNotNone(fio.transport._ticker_pool)
        self.assertEqual(fio.transport._rates, _RATES)
        self.assertNotIn('md_sidecar', coord.metrics())

    def test_redteam_fixes_control_revision_explicit_none_fee_p0_overflow_and_lifecycle_unbind(self):
        # 1) 显式 None/NaN 费率保留键（绝不省略成默认 6bp）
        buy, sell = contract('binance', 'BTC'), contract('bybit', 'BTC')
        plan = make_plan(
            [buy, sell],
            fee_bps_by_exchange={'binance': None, 'bybit': float('nan'), 'okx': 2.0},
        )
        hot = build_sentinel_hotparams(
            plan, gate=GATE_OPEN, paused=False, interval_s=1.0,
            prewarm_enabled=True, trigger_rpm=60.0, tee_mode=False, control_revision=5,
        )
        self.assertIn('binance', hot['fee_bps_by_exchange'])
        self.assertIsNone(hot['fee_bps_by_exchange']['binance'])
        self.assertIn('bybit', hot['fee_bps_by_exchange'])
        self.assertIsNone(hot['fee_bps_by_exchange']['bybit'])
        self.assertEqual(hot['fee_bps_by_exchange']['okx'], 2.0)
        self.assertEqual(hot['control_revision'], 5)

        # 2) 同 gate.gen 发生 True -> False -> True 翻转必推升 control_revision，拦截旧轮次逃逸
        link = MdLink(verify_clock_proof=False)
        link._connected = True
        proxy = SidecarSentinelProxy(link, plan=plan, open_gate=GATE_OPEN, mono_clock=lambda: 100.0)
        rev0 = proxy._control_revision
        proxy.publish_open_gate(OpenGateSnapshot(False, GATE_OPEN.gen, WALL + 1))
        proxy.publish_open_gate(OpenGateSnapshot(True, GATE_OPEN.gen, WALL + 2))
        self.assertGreater(proxy._control_revision, rev0)
        proxy._on_sentinel_round(dict(
            plan_gen=plan.plan_gen, open_gate_gen=GATE_OPEN.gen, control_revision=rev0,
            matched_directions=1,
            hints=[dict(
                buy_key=buy.market.key, sell_key=sell.market.key, base='BTC', side_mode='taker_taker',
                buy_bid=100.0, buy_ask=100.1, sell_bid=100.5, sell_ask=100.6,
                score_bps=30.0, est_net_bps=30.0, exch_ts=WALL, recv_mono=99.9,
                plan_gen=plan.plan_gen, hint_id=1,
            )],
            prewarm_keys=[],
        ))
        self.assertEqual(proxy.snapshot_metrics()['queue_size'], 0)
        self.assertEqual(proxy.snapshot_metrics()['stale_rounds_dropped'], 1)

        # 3) stop()/close() 严格解绑 MdLink 生命周期回调，防 trigger_rpm 重建泄漏
        self.assertIn(proxy._on_connect, link._on_connect_cbs)
        proxy.stop()
        self.assertNotIn(proxy._on_connect, link._on_connect_cbs)

        shadow = ShadowSentinelTee(link, tee_enabled=True)
        self.assertIn(shadow._on_connect, link._on_connect_cbs)
        shadow.publish_plan(plan)
        shadow.publish_open_gate(GATE_OPEN)
        shadow._pending[77] = dict(
            plan_gen=plan.plan_gen, control_revision=shadow._control_revision,
            py_hints=(), py_prewarm=(), excluded=frozenset(), cooldowns=frozenset(),
        )
        # 4) Shadow Tee 遇到跨计划/门禁竞态结果记为 rounds_skipped_plan_race 而非伪 hint_mismatches
        shadow._on_tee_result(dict(round_id=77, plan_gen=plan.plan_gen + 1, control_revision=999, hints=[{'buy_key': 'x'}]))
        sm = shadow.snapshot_metrics()
        self.assertEqual(sm['rounds_skipped_plan_race'], 1)
        self.assertEqual(sm.get('hint_mismatches', 0), 0)
        shadow.close()
        self.assertNotIn(shadow._on_connect, link._on_connect_cbs)

        # 5) P1 Tee 溢出按整轮原子丢弃（不撕裂已入队轮次），P0 满 P0_OUTBOX_CAP 主动触发 fail-closed 断连标志
        from tools.crossex_exec.md_link import P0_OUTBOX_CAP
        link._p1_out.clear()
        self.assertTrue(link.enqueue_batch([b'a'] * 60, urgent=False))
        self.assertFalse(link.enqueue_batch([b'b'] * 6, urgent=False))
        self.assertEqual(len(link._p1_out), 60)
        self.assertEqual(link.snapshot_metrics()['tee_dropped'], 6)

        link._p0_out.clear()
        self.assertTrue(link.enqueue_batch([b'p'] * P0_OUTBOX_CAP, urgent=True))
        self.assertFalse(link.enqueue_raw(b'overflow', urgent=True))
        self.assertEqual(link._force_disconnect_reason, 'p0_out_overflow')
        self.assertEqual(link.snapshot_metrics()['p0_out_overflow'], 1)

    def test_open_gate_ts_refresh_and_noop_configure_do_not_spam_hotparams(self):
        """回归验证：主循环高频仅刷新 gate.ts 或重复同参 configure_polling 严禁重发 SENTINEL_HOTPARAMS。"""
        buy, sell = contract('binance', 'BTC'), contract('bybit', 'BTC')
        plan = make_plan([buy, sell])

        for cls_name, factory in (
            ('proxy', lambda lk: SidecarSentinelProxy(lk, plan=plan, open_gate=GATE_OPEN, mono_clock=lambda: 100.0)),
            ('shadow', lambda lk: ShadowSentinelTee(lk, tee_enabled=True)),
        ):
            link = MdLink(verify_clock_proof=False)
            link._connected = True
            obj = factory(link)
            if cls_name == 'shadow':
                obj.publish_plan(plan)
                obj.publish_open_gate(GATE_OPEN)
                obj.configure_polling(interval_s=1.0, paused=False, prewarm_enabled=True)
            link._p0_out.clear()
            rev0 = obj._control_revision

            # 1) allowed=True 态以 8Hz 仅刷新 ts 100 次 -> 0 帧入队、control_revision 不变
            for i in range(1, 101):
                obj.publish_open_gate(OpenGateSnapshot(True, GATE_OPEN.gen, WALL + i * 0.125))
            self.assertEqual(len(link._p0_out), 0, f'{cls_name} spammed HOTPARAMS on allowed=True ts refresh')
            self.assertEqual(obj._control_revision, rev0)

            # 2) 重复同参 configure_polling -> 0 帧入队、control_revision 不变
            obj.configure_polling(interval_s=1.0, paused=False, prewarm_enabled=True)
            self.assertEqual(len(link._p0_out), 0, f'{cls_name} spammed HOTPARAMS on no-op configure_polling')
            self.assertEqual(obj._control_revision, rev0)

            # 3) allowed True -> False 真实切换：精确发 1 帧并递增 control_revision
            obj.publish_open_gate(OpenGateSnapshot(False, GATE_OPEN.gen, WALL + 20.0))
            self.assertEqual(len(link._p0_out), 1, f'{cls_name} failed to emit HOTPARAMS on allowed flip')
            self.assertEqual(obj._control_revision, rev0 + 1)
            link._p0_out.clear()

            # 4) 持续 allowed=False 态仅刷新 ts 50 次 -> 0 帧入队、control_revision 不再无谓递增
            for i in range(1, 51):
                obj.publish_open_gate(OpenGateSnapshot(False, GATE_OPEN.gen, WALL + 20.0 + i * 0.125))
            self.assertEqual(len(link._p0_out), 0, f'{cls_name} spammed HOTPARAMS on allowed=False ts refresh')
            self.assertEqual(obj._control_revision, rev0 + 1)

            # 5) gate.gen 递增或 interval_s 真实修改 -> 各精确发 1 帧
            obj.publish_open_gate(OpenGateSnapshot(True, GATE_OPEN.gen + 1, WALL + 40.0))
            self.assertEqual(len(link._p0_out), 1)
            self.assertEqual(obj._control_revision, rev0 + 2)
            link._p0_out.clear()

            obj.configure_polling(interval_s=3.0)
            self.assertEqual(len(link._p0_out), 1)
            if cls_name == 'proxy':
                obj.stop()
            else:
                obj.close()


@unittest.skipUnless(_crossex_md_binary() is not None, 'Requires compiled Linux crossex-md binary (WSL/Linux)')
class LiveRustDaemonParityTests(unittest.TestCase):
    """真实跨进程 AF_UNIX UDS 集成测试：Python Sentinel vs Rust crossex-md 离线同源字节 0 差异验证。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='crossex-md-g0-')
        self.sock_path = os.path.join(self._tmp.name, 'md.sock')
        bin_path = _crossex_md_binary()
        self.proc = subprocess.Popen(
            [str(bin_path), '--socket', self.sock_path, '--linger-secs', '2'],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if os.path.exists(self.sock_path):
                break
            if self.proc.poll() is not None:
                err = self.proc.stderr.read().decode(errors='replace')
                raise RuntimeError(f'crossex-md exited early: {err}')
            time.sleep(0.02)
        self.assertTrue(os.path.exists(self.sock_path), 'crossex-md did not create UDS socket')

    def tearDown(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2.0)
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream is not None:
                stream.close()
        self._tmp.cleanup()

    def _wait_rounds(self, shadow: ShadowSentinelTee, expected: int, timeout: float = 3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if shadow.snapshot_metrics().get('rounds_compared', 0) >= expected:
                return
            time.sleep(0.01)
        self.fail(f'timed out waiting for {expected} shadow tee rounds; got {shadow.snapshot_metrics()}')

    def test_sentinel_offline_tee_zero_diff_parity_across_all_edge_cases(self):
        connected = threading.Event()
        link = MdLink(
            self.sock_path,
            mode='shadow',
            verify_clock_proof=True,
            clock_proof_max_rtt_ns=50_000_000,
            on_connect=lambda g, w: connected.set(),
        )
        shadow = ShadowSentinelTee(link, trigger_rpm=60.0, tee_enabled=True)
        link.start()
        self.addCleanup(lambda: link.stop(release=True, timeout=2.0))
        self.assertTrue(connected.wait(3.0), f'UDS connect failed: {link.snapshot_metrics()}')

        # 场景集合：
        # 1) 5 所全覆盖 + 3 模式 (taker_taker / maker_buy / maker_sell) + 负返佣夹紧 0bp
        # 2) multiplier=1000 缩放 (PEPE) + tick 上限严格无滞回
        # 3) V2 有向基线 + V2=None 阻断 V1 回退 + V1 反向倒数换算
        # 4) 跨币种 USDT/USDC fx_drift_buffer
        # 5) 排除所、冷却键、ws_covered_edges 过滤 + Bitget bidPr/askPr 回退 + 重复符号剔除 + NaN/Inf 脏行
        # 6) Gate 0.30s vs 非 Gate 1.50s 偏斜边界
        # 7) 拒单退避 (10/20/40/60s) 与风暴模式 (>20 -> 1.5x)
        bn_btc = contract('binance', 'BTC', tick='0.01')
        by_btc = contract('bybit', 'BTC', tick='0.01')
        ok_btc = contract('okx', 'BTC', tick='0.01')
        gt_btc = contract('gate', 'BTC', tick='0.01')
        bg_btc = contract('bitget', 'BTC', tick='0.01')
        bn_pepe = contract('binance', 'PEPE', tick='0.001', multiplier='1000')
        by_pepe = contract('bybit', 'PEPE', tick='0.000001')
        by_usdc = contract('bybit', 'ETH', quote='USDC', tick='0.01')
        bn_eth = contract('binance', 'ETH', quote='USDT', tick='0.01')
        bn_blk = contract('binance', 'BLK', tick='0.01')
        by_blk = contract('bybit', 'BLK', tick='0.01')

        insts = [bn_btc, by_btc, ok_btc, gt_btc, bg_btc, bn_pepe, by_pepe, bn_eth, by_usdc, bn_blk, by_blk]
        baselines = {
            v2(bn_btc, by_btc): state(3),
            pair_key('BTC', 'binance', 'okx'): state(40),
            pair_key('BTC', 'binance', 'gate'): state(0),
            pair_key('BTC', 'binance', 'bitget'): state(0),
            pair_key('PEPE', 'binance', 'bybit'): state(0),
            v2(bn_eth, by_usdc): state(0),
            v2(bn_blk, by_blk): None,  # 显式 None 阻断 V1 回退
            pair_key('BLK', 'binance', 'bybit'): state(0),
        }
        plan1 = make_plan(
            insts,
            plan_gen=10,
            baseline_states=baselines,
            fee_bps_by_exchange={'binance': 2.0, 'bybit': 2.0, 'okx': 2.0, 'gate': 2.0, 'bitget': 2.0},
            maker_fee_bps_by_exchange={'binance': -1.5, 'bybit': 0.5, 'okx': 1.0, 'gate': 0.0, 'bitget': 1.0},
            maker_enabled=True,
            min_excess_bps=10.0,
            min_target_net_bps=3.0,
            max_open_tick_bps=15.0,
        )

        mono_now = [1000.0]
        wall_now = [WALL]
        venue_batches = {}

        def fetch(ex, _deadline):
            return venue_batches.get(ex)

        py_sent = Sentinel(
            fetch, plan=plan1, open_gate=GATE_OPEN,
            trigger_rpm=60.0,
            wall_clock=lambda: wall_now[0],
            mono_clock=lambda: mono_now[0],
            round_observer=shadow,
        )
        shadow.publish_plan(plan1)
        shadow.publish_open_gate(GATE_OPEN)
        shadow.configure_polling(interval_s=1.0, paused=False, prewarm_enabled=True)

        # 第 1 轮：综合多币种、负返佣 maker_buy、multiplier=1000、V2=None 阻断、Bitget bidPr、重复符号、脏 NaN 行
        venue_batches.update({
            'binance': batch_for('binance', [
                row_for('binance', 'BTCUSDT', '100', '100.1'),
                row_for('binance', '1000PEPEUSDT', '10', '10.01'),
                row_for('binance', 'ETHUSDT', '100', '100.1'),
                row_for('binance', 'BLKUSDT', '100', '100.1'),
                dict(symbol='DUPUSDT', bidPrice=float('nan'), askPrice='101', time=int(WALL * 1000)),
            ]),
            'bybit': batch_for('bybit', [
                row_for('bybit', 'BTCUSDT', '100.3', '100.5'),
                row_for('bybit', 'PEPEUSDT', '0.01003', '0.010035'),
                row_for('bybit', 'ETHUSDC', '100.35', '100.40'),
                row_for('bybit', 'BLKUSDT', '101.0', '101.1'),
            ]),
            'okx': batch_for('okx', [row_for('okx', 'BTC-USDT-SWAP', '100.25', '100.3')]),
            'gate': batch_for('gate', [row_for('gate', 'BTC_USDT', '100.2', '100.25')]),
            'bitget': batch_for('bitget', [
                dict(symbol='BTCUSDT', category='USDT-FUTURES', bidPr='100.22', askPr='100.28', ts=str(int(WALL * 1000))),
            ]),
        })
        with patch.object(py_sent._stop_event, 'wait', return_value=False):
            hints1, prewarm1 = py_sent.poll_once()
        self.assertEqual(len(hints1), 2)
        self.assertTrue(len(prewarm1) >= 4)
        self._wait_rounds(shadow, 1)

        # 第 2 轮：测试拒单退避双向同步（拒单第 1 轮首条方向）
        py_sent.record_reject(hints1[0].buy_key, hints1[0].sell_key, mono_now[0])
        mono_now[0] += 5.0  # 常规 5s 冷却已过，但 10s 拒单退避仍在生效
        with patch.object(py_sent._stop_event, 'wait', return_value=False):
            py_sent.poll_once()
        self._wait_rounds(shadow, 2)

        # 第 3 轮：测试风暴模式 (>20 命中 -> 即时抬高 1.5x 门槛)
        storm_plan, _ = market_round({f'STORM{i}': 0.20 for i in range(21)}, mono_now[0] + 10.0)
        storm_plan = replace(storm_plan, plan_gen=11, min_excess_bps=15.0, min_target_net_bps=7.5)
        py_sent.publish_plan(storm_plan)
        shadow.publish_plan(storm_plan)
        mono_now[0] += 10.0
        venue_batches.clear()
        venue_batches['binance'] = batch_for(
            'binance', [row_for('binance', f'STORM{i}USDT', '100', '100.1') for i in range(21)],
        )
        venue_batches['bybit'] = batch_for(
            'bybit', [row_for('bybit', f'STORM{i}USDT', '100.2', '100.25') for i in range(21)],
        )
        with patch.object(py_sent._stop_event, 'wait', return_value=False):
            storm_hints, _ = py_sent.poll_once()
        self.assertEqual(storm_hints, [])
        self._wait_rounds(shadow, 3)

        # 第 4 轮：测试排除交易所与冷却键拦截
        excl_plan = replace(
            plan1, plan_gen=12, excluded_exchanges=frozenset({'bybit'}), cooldown_keys=frozenset({bn_btc.market.key}),
        )
        py_sent.publish_plan(excl_plan)
        shadow.publish_plan(excl_plan)
        mono_now[0] += 70.0  # 风暴 60s 到期
        with patch.object(py_sent._stop_event, 'wait', return_value=False):
            excl_hints, _ = py_sent.poll_once()
        self.assertEqual(excl_hints, [])
        self._wait_rounds(shadow, 4)

        m = shadow.snapshot_metrics()
        self.assertEqual(m['rounds_compared'], 4, m)
        self.assertEqual(m['rounds_exact_match'], 4, m)
        self.assertEqual(m.get('hint_mismatches', 0), 0, m)
        self.assertEqual(m.get('side_mode_mismatches', 0), 0, m)
        self.assertEqual(m.get('prewarm_mismatches', 0), 0, m)
        self.assertEqual(m.get('excluded_or_cooldown_leaks', 0), 0, m)
        self.assertLess(m['max_bps_diff'], 1e-9, m)
        self.assertEqual(link.snapshot_metrics().get('clock_violations', 0), 0)

    def test_live_daemon_ping_pong_goodbye_and_reconnect_fail_closed(self):
        connected = threading.Event()
        disconnected = threading.Event()
        link = MdLink(
            self.sock_path,
            mode='sentinel',
            ping_interval_s=0.05,
            pong_timeout_s=0.5,
            verify_clock_proof=True,
            clock_proof_max_rtt_ns=50_000_000,
            on_connect=lambda g, w: connected.set(),
            on_disconnect=lambda g, r: disconnected.set(),
        )
        link.start()
        self.addCleanup(lambda: link.stop(release=True, timeout=2.0))
        self.assertTrue(connected.wait(3.0))

        # 等待至少 2 次真实 PING/PONG 闭环
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if link.snapshot_metrics().get('pongs', 0) >= 2:
                break
            time.sleep(0.02)
        lm = link.snapshot_metrics()
        self.assertGreaterEqual(lm.get('pongs', 0), 2, lm)
        self.assertEqual(lm.get('clock_violations', 0), 0, lm)

        # 验证 GOODBYE(release=true) 优雅断开且单会话立即释放，新客户端可秒连
        self.assertTrue(link.stop(release=True, timeout=2.0))
        c2 = threading.Event()
        link2 = MdLink(
            self.sock_path,
            mode='sentinel',
            verify_clock_proof=True,
            clock_proof_max_rtt_ns=50_000_000,
            on_connect=lambda g, w: c2.set(),
        )
        link2.start()
        self.addCleanup(lambda: link2.stop(release=True, timeout=2.0))
        self.assertTrue(c2.wait(2.0), 'second client failed to reconnect after GOODBYE(release=true)')

        # 验证单活跃会话互斥：已有活跃连接时并发第二条 UDS 连接必须被服务端拒绝（EOF/断连）
        extra_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        extra_sock.settimeout(1.0)
        try:
            extra_sock.connect(self.sock_path)
            hello = encode_json_frame(
                L.MSG_HELLO,
                dict(
                    client_id='intruder', session_gen=99, layout_fingerprint=L.LAYOUT_FINGERPRINT,
                    t0_mono_ns=time.monotonic_ns(), t0_wall_ns=time.time_ns(), mode='shadow',
                ),
                flags=L.FLAG_URGENT,
                seq_or_req_id=1,
            )
            try:
                extra_sock.sendall(hello)
                data = extra_sock.recv(64)
                self.assertEqual(data, b'')
            except (BrokenPipeError, ConnectionResetError, EOFError):
                pass
        finally:
            extra_sock.close()

        # 验证 Python 侧 429/418 经真实 UDS 推送 VENUE_RATE_LIMIT 到 Rust 不引发协议异常或断连
        self.assertTrue(link2.send_venue_rate_limit('binance', 15.0, 429))
        self.assertTrue(link2.send_venue_rate_limit('okx', 60.0, 418))
        time.sleep(0.15)
        self.assertTrue(link2.connected)
        self.assertEqual(link2.snapshot_metrics().get('disconnects', 0), 0)

    def test_live_daemon_sentinel_cadence_survives_50hz_hotparams_flood(self):
        """实进程对抗回归：50Hz 持续下发合法 SENTINEL_HOTPARAMS 绝不得打断 Rust interval_s 节拍。"""
        connected = threading.Event()
        link = MdLink(
            self.sock_path,
            mode='sentinel',
            verify_clock_proof=True,
            clock_proof_max_rtt_ns=50_000_000,
            on_connect=lambda g, w: connected.set(),
        )
        # 全部 5 家 CEX 放入 excluded_exchanges，确保 100% 离线零公网请求，纯测轮询器节拍守卫
        all_cex = frozenset({'binance', 'bybit', 'okx', 'gate', 'bitget'})
        buy, sell = contract('binance', 'BTC'), contract('bybit', 'BTC')
        plan = make_plan([buy, sell], plan_gen=1, excluded_exchanges=all_cex)
        proxy = SidecarSentinelProxy(link, plan=plan, open_gate=GATE_OPEN, interval_s=0.25)
        proxy.start()
        self.addCleanup(lambda: (proxy.stop(), link.stop(release=True, timeout=2.0)))
        self.assertTrue(connected.wait(3.0))

        # 等首轮 SENTINEL_ROUND 确认 poller 已进入活跃态
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if proxy.snapshot_metrics().get('scan_rounds', 0) >= 1:
                break
            time.sleep(0.02)
        base_rounds = proxy.snapshot_metrics().get('scan_rounds', 0)
        self.assertGreaterEqual(base_rounds, 1)

        # 在约 0.60s 内以 ~50Hz 狂发 30 帧合法 SENTINEL_HOTPARAMS（动态变动 cooldown_keys）
        t0 = time.monotonic()
        for i in range(30):
            hot = build_sentinel_hotparams(
                plan,
                gate=OpenGateSnapshot(True, GATE_OPEN.gen, WALL + i * 0.02),
                paused=False,
                interval_s=0.25,
                prewarm_enabled=True,
                trigger_rpm=60.0,
                tee_mode=False,
                control_revision=proxy._control_revision,
            )
            hot['cooldown_keys'] = [f'dummy:{i}']
            self.assertTrue(link.send_json(L.MSG_SENTINEL_HOTPARAMS, hot, urgent=True))
            time.sleep(0.02)
        elapsed = time.monotonic() - t0
        end_rounds = proxy.snapshot_metrics().get('scan_rounds', 0)
        delta_rounds = end_rounds - base_rounds
        # 0.60s @ 0.25s 间隔，理论最多 2~3 轮，放宽 1 轮调度抖动上限 <= 4（未修复前会狂飙 ~25~30 轮）
        self.assertGreaterEqual(delta_rounds, 1, f'poller stalled under hotparams: delta={delta_rounds}')
        self.assertLessEqual(
            delta_rounds,
            max(4, int(elapsed / 0.25) + 2),
            f'HOTPARAMS flood broke 0.25s cadence: delta={delta_rounds} in {elapsed:.2f}s',
        )

        # 切 paused=True 应立即唤醒并停扫，后续 0.45s 不再新增轮次
        proxy.configure_polling(paused=True)
        time.sleep(0.08)
        paused_rounds = proxy.snapshot_metrics().get('scan_rounds', 0)
        time.sleep(0.45)
        self.assertEqual(proxy.snapshot_metrics().get('scan_rounds', 0), paused_rounds)


if __name__ == '__main__':
    unittest.main()
