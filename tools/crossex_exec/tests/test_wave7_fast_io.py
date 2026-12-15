"""Offline Wave 7 transport and evidence tests."""
from concurrent.futures import ThreadPoolExecutor
import gzip
import http.client
import socket
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, Mock, create_autospec, patch
from urllib.parse import urlsplit

from tools.fill_sim.core import Book, Market, Spec
from tools.fill_sim.network import PublicClient
from tools.crossex_exec.accounts import FeeSnapshot
from tools.crossex_exec.baseline import BATCH_URLS, Baseline, pair_key, pair_key_v2
from tools.crossex_exec.fast_io import FastIO, LiteTransport, depth20_url
from tools.crossex_exec.market import MarketData
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.settings import read_w7_env_snapshot
from tools.crossex_exec.storage import Store


NOW = 1_800_000_000
MS = NOW * 1000
URLS = {
    'binance': 'https://fapi.binance.com/fapi/v1/depth?symbol=BTCUSDT&limit=20',
    'okx': 'https://www.okx.com/api/v5/market/books?instId=BTC-USDT-SWAP&sz=20',
    'bybit': 'https://api.bybit.com/v5/market/orderbook?category=linear&symbol=BTCUSDT&limit=20',
    'gate': 'https://api.gateio.ws/api/v4/futures/usdt/order_book?contract=BTC_USDT&limit=20&with_id=true',
    'bitget': 'https://api.bitget.com/api/v2/mix/market/merge-depth?symbol=BTCUSDT&productType=USDT-FUTURES&limit=20',
}
LEVELS = dict(bids=[['100', '2']], asks=[['101', '3']])
DEPTH = {
    'binance': dict(LEVELS, T=MS),
    'okx': dict(code='0', data=[dict(LEVELS, ts=str(MS))]),
    'bybit': dict(retCode=0, result=dict(s='BTCUSDT', cts=MS, b=LEVELS['bids'], a=LEVELS['asks'])),
    'gate': dict(update=NOW, bids=[dict(p='100', s=2)], asks=[dict(p='101', s=3)]),
    'bitget': dict(code='00000', data=dict(LEVELS, ts=str(MS))),
}


def leg(ex):
    raw = {'okx': 'BTC-USDT-SWAP', 'gate': 'BTC_USDT'}.get(ex, 'BTCUSDT')
    return Instrument(Market(ex, 'future', raw), Spec('BTC', 'USDT', '1', '1', '1', '1'), raw, '1')


def encode(data):
    return json.dumps(data).encode()


def cold_response(url, timeout):
    name = urlsplit(url).path.split('/')[-1]
    history = [dict(symbol='BTCUSDT', fundingRate='0.0001', fundingTime=MS - n * 28800000)
               for n in range(5)]
    return encode({
        'premiumIndex': dict(symbol='BTCUSDT', lastFundingRate='0.0001', nextFundingTime=MS + 28800000,
                             time=MS, markPrice='100'),
        'fundingInfo': [],
        'fundingRate': history,
        'openInterest': dict(symbol='BTCUSDT', time=MS, openInterest='20'),
        'current-fund-rate': dict(code='00000', data=[dict(symbol='BTCUSDT', fundingRate='0.0001',
                                                         nextUpdate=MS + 28800000, fundingRateInterval='8')]),
        'history-fund-rate': dict(code='00000', data=history),
        'open-interest': dict(code='00000', data=dict(ts=MS, openInterestList=[dict(symbol='BTCUSDT', size='20')])),
    }[name])


class ShadowTests(unittest.TestCase):
    def test_env_content_revision_is_normalized_and_allowlisted(self):
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            path = Path(tmp.name)
        try:
            path.write_bytes(b'CROSSEX_W7_SENTINEL_MODE=shadow\nPRIVATE_KEY=ignored\nCROSSEX_W7_TRIGGER_RPM=2')
            stamp = path.stat().st_mtime_ns
            values, digest = read_w7_env_snapshot(path)
            self.assertEqual(values, {'CROSSEX_W7_SENTINEL_MODE': 'shadow', 'CROSSEX_W7_TRIGGER_RPM': '2'})
            self.assertEqual(len(digest), 64)
            path.write_bytes(b'CROSSEX_W7_TRIGGER_RPM = 2\r\nCROSSEX_W7_SENTINEL_MODE=shadow\nPRIVATE_KEY=changed')
            normalized, replacement = read_w7_env_snapshot(path)
            self.assertEqual(normalized, values)
            self.assertNotEqual(replacement, digest)
            self.assertEqual(read_w7_env_snapshot(path)[1], replacement)
            path.write_bytes(path.read_bytes().replace(b'= 2', b'= 3'))
            os.utime(path, ns=(stamp, stamp))
            self.assertNotEqual(read_w7_env_snapshot(path)[1], digest)
            with patch('builtins.open', side_effect=PermissionError):
                self.assertEqual(read_w7_env_snapshot(path), ({}, 'error'))
        finally:
            path.unlink()
        self.assertEqual(read_w7_env_snapshot(path), ({}, 'missing'))

    def test_shadow_require_never_opens_writer(self):
        store = Store(':memory:')
        self.addCleanup(store.close)
        baseline = Baseline(store, clock=lambda: NOW)
        legs = ('BTC', 'binance', 'bitget')
        raw = (*legs, 'BTCUSDT', 'BTCUSDT', 'USDT', 'USDT')
        for require, args, key in ((baseline.require, legs, pair_key(*legs)),
                                   (baseline.require_v2, raw, pair_key_v2(*raw))):
            for ready in (False, True):
                if ready:
                    store.add_baseline_samples([(key, NOW // 30 - n, NOW - n * 30, '1')
                                                for n in range(361)], NOW, prune=False)
                changes = store.db.total_changes
                with patch.object(store, 'transaction', side_effect=AssertionError('writer')), \
                        patch.object(store, 'save_baseline_state', side_effect=AssertionError('save')):
                    if ready:
                        state = require(*args, read_only=True, persist_unchanged=False)
                        self.assertEqual(state['checked_at'], NOW)
                    else:
                        with self.assertRaisesRegex(ValueError, 'baseline_warming'):
                            require(*args, read_only=True)
                self.assertEqual(store.db.total_changes, changes)
            self.assertEqual(require(*args), state)


class TransportTests(unittest.TestCase):
    def transport(self, fn):
        self.now = 5.
        self.t = LiteTransport(transport_fn=fn, mono=lambda: self.now)
        self.addCleanup(self.t.close)

    def get(self, ex='binance', weight=1):
        return self.t.get(ex, '/test', {}, weight=weight, deadline_mono=self.now + 1)

    def test_gzip_and_weighted_buckets(self):
        body = gzip.compress(b'[]')
        self.transport(Mock(return_value=(200, {'Content-Encoding': 'gzip'}, body)))
        for _ in range(6):
            self.assertEqual(self.get(weight=5), b'[]')
        self.assertIsNone(self.get(weight=2))
        self.assertEqual(self.get('okx'), b'[]')
        self.now += .1
        self.assertEqual(self.get(weight=2), b'[]')
        self.assertEqual(self.t.snapshot_metrics(), dict(requests=8, bytes_read=8 * len(body),
                                                          errors=0, rate_limited=1, circuit_open=0,
                                                          queue_full=0, payload_too_large=0))

    def test_bounded_body_and_gzip(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status, response.headers = 200, {}
        response.read.return_value = b'x' * 1_500_001
        compressed = gzip.compress(b'x' * 4_000_001)
        self.transport(Mock(side_effect=[response, (200, {'Content-Encoding': 'gzip'}, compressed)]))
        self.assertIsNone(self.get())
        response.read.assert_called_once_with(16384)
        self.assertIsNone(self.get('gate'))
        self.assertEqual(self.t.snapshot_metrics()['payload_too_large'], 2)

    def test_queued_timeout_keeps_permit_until_worker_finishes(self):
        release = threading.Event()
        t = LiteTransport(opener=Mock(return_value=b'ok'))
        self.addCleanup(t.close)
        self.addCleanup(release.set)
        blockers = [t.submit(release.wait, 2) for _ in range(7)]
        self.assertIsNone(t.get('gate', '/test', deadline_mono=time.monotonic() + .04))
        self.assertIsNone(t.get('gate', '/test', deadline_mono=time.monotonic() + 1))
        self.assertEqual(t.snapshot_metrics()['queue_full'], 1)
        release.set()
        for task in blockers:
            task.result(timeout=1)
        self.assertEqual(t.get('binance', '/test', deadline_mono=time.monotonic() + 1), b'ok')
        t._open.assert_called_once()

    def test_body_read_crosses_absolute_deadline(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status, response.headers = 200, {}

        def late_read(size):
            self.now += 1
            return b'ok'

        response.read.side_effect = late_read
        self.transport(Mock(return_value=response))
        self.assertIsNone(self.get())
        self.assertEqual(self.t.snapshot_metrics()['bytes_read'], 0)

    def test_retry_after_and_exponential_isolation(self):
        self.transport(Mock(side_effect=[(429, {'Retry-After': '45'}, b''), b'ok', OSError(), b'ok']))
        self.assertIsNone(self.get())
        self.now += 44
        self.assertIsNone(self.get())
        self.assertEqual(self.get('gate'), b'ok')
        self.now += 1
        self.assertIsNone(self.get())
        self.now += .3
        self.assertIsNone(self.get())
        self.now += .21
        self.assertEqual(self.get(), b'ok')
        self.assertEqual(self.t.snapshot_metrics()['circuit_open'], 2)
        self.assertEqual(self.t.snapshot_metrics()['errors'], 2)

    def test_shared_429_default_and_cap(self):
        for headers, delay in (({}, 5), ({'Retry-After': 'invalid'}, 5), ({'retry-after': '120'}, 60)):
            opener = Mock(side_effect=[(429, headers, b''), b'funding'])
            self.transport(opener)
            self.assertIsNone(self.get())
            self.now += delay - .1
            self.assertIsNone(self.t.get_maint('binance', '/funding', deadline_mono=self.now+1))
            opener.assert_called_once()
            self.now += .1
            self.assertEqual(self.t.get_maint('binance', '/funding', deadline_mono=self.now+1), b'funding')

    def test_maintenance_shares_exchange_rate_and_circuit(self):
        self.transport(Mock(side_effect=[b'ok', (429, {'Retry-After': '45'}, b'')]))
        self.assertEqual(self.get('gate', 6), b'ok')
        self.assertIsNone(self.t.get_maint('gate', '/test', deadline_mono=self.now + 1))
        self.now += 1
        self.assertIsNone(self.t.get_maint('gate', '/test', deadline_mono=self.now + 1))
        self.assertIsNone(self.get('gate'))
        self.assertEqual(self.t.snapshot_metrics()['circuit_open'], 1)
        self.assertEqual(self.t.snapshot_metrics()['requests'], 2)

    def test_ticker_backoff_does_not_block_45s_maintenance(self):
        def fetch(url, **kwargs):
            if url.endswith('/test'):
                raise TimeoutError
            return b'funding'
        self.transport(fetch)
        for elapsed in (0, 1, 2, 4, 8, 12, 21, 38):
            self.now = 5 + elapsed
            self.assertIsNone(self.get())
        self.now = 5 + 45
        self.assertGreater(self.t._slots['binance'].blocked_until, self.now)
        self.assertEqual(self.t.get_maint('binance', '/funding', deadline_mono=self.now+1), b'funding')
        self.assertIsNone(self.get())

    @patch('http.client.HTTPSConnection')
    def test_chunk_size_drip_cannot_hold_worker_past_deadline(self, connect):
        client, server = socket.socketpair()
        self.addCleanup(client.close)
        self.addCleanup(server.close)
        conn = connect.return_value
        conn.sock = client
        def parse():
            response = http.client.HTTPResponse(conn.sock)
            response.begin()
            return response
        conn.getresponse.side_effect = parse
        server.sendall(b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n1;')
        stop = threading.Event()
        def drip():
            for _ in range(16):
                if stop.wait(.015):
                    break
                server.sendall(b'x')
        worker = threading.Thread(target=drip, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 1)
        self.addCleanup(stop.set)
        t = LiteTransport()
        self.addCleanup(t.close)
        start = time.monotonic()
        self.assertIsNone(t.get_maint('gate', '/test', deadline_mono=start + .1))
        self.assertLess(time.monotonic() - start, .19)
        self.assertIsNone(t._maint_slots['gate'].conn)

    def test_injected_blocking_read_interrupted_by_close(self):
        stopped = threading.Event()
        class Recording:
            status, headers = 200, {}
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.close()
            def close(self):
                stopped.set()
            def read1(self, size):
                stopped.wait(.5)
                raise TimeoutError
        transport = LiteTransport(opener=lambda *args, **kwargs: Recording())
        self.addCleanup(transport.close)
        start = time.monotonic()
        self.assertIsNone(transport.get_maint('gate', '/test', deadline_mono=start+.1))
        self.assertLess(time.monotonic()-start, .25)
        self.assertTrue(stopped.is_set())

    def test_deadline_even_when_opener_blocks(self):
        release = threading.Event()
        t = LiteTransport(opener=lambda *a, **kw: release.wait(2))
        self.addCleanup(t.close)
        self.addCleanup(release.set)
        start = time.monotonic()
        self.assertIsNone(t.get('gate', '/test', deadline_mono=start + .04))
        self.assertLess(time.monotonic() - start, .5)
        self.assertEqual(t.snapshot_metrics()['errors'], 1)

    @patch('http.client.HTTPSConnection')
    def test_drip_disconnects_and_releases_worker_at_absolute_deadline(self, connect):
        self.transport(None)
        conn = connect.return_value
        response = conn.getresponse.return_value.__enter__.return_value
        response.status, response.headers = 200, {}

        def drip(size):
            self.now += .25
            return b'x'

        response.read.side_effect = drip
        task = self.t.submit(self.get)
        self.assertIsNone(task.result(1))
        self.assertEqual(response.read.call_count, 4)
        self.assertEqual([c.args[0] for c in conn.sock.settimeout.call_args_list][-4:], [1, .75, .5, .25])
        conn.close.assert_called_once()
        self.assertIsNone(self.t._slots['binance'].conn)
        self.assertFalse(self.t._slots['binance'].lock.locked())

    @patch('http.client.HTTPSConnection')
    def test_reuse_and_reconnect(self, connect):
        conn, retry = MagicMock(), MagicMock()
        connect.side_effect = [conn, retry]
        conn.request.side_effect = [None, ConnectionResetError()]
        for obj in (conn, retry):
            response = obj.getresponse.return_value.__enter__.return_value
            response.status, response.headers = 200, {}
            response.read.side_effect = [b'ok', b'']
        self.transport(None)
        self.assertEqual(self.get(), b'ok')
        self.assertEqual(self.get(), b'ok')
        self.assertEqual(connect.call_count, 2)
        conn.close.assert_called_once()
        retry.request.assert_called_with('GET', '/test', headers={'Accept-Encoding': 'gzip'})


class FastIOTests(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        self.market = MarketData.__new__(MarketData)
        self.market.clock = lambda: self.now
        self.market._funding_lock = threading.Lock()
        self.market._current_rates = {}
        self.market._settlements = {}
        self.market._funding_info_cache = {}
        self.market._funding_versions = {}
        self.market.client = Mock(spec=PublicClient)
        self.market.client.fetch.side_effect = AssertionError('shared client')

    def tearDown(self):
        self.assertEqual(self.market.client.mock_calls, [])

    def make_io(self, fn):
        io = FastIO(self.market, opener=fn)
        self.addCleanup(io.close)
        return io

    def test_five_books_tickers_and_exclusions(self):
        opener = Mock()
        io = self.make_io(opener)
        with patch.object(io.transport, 'get', wraps=io.transport.get) as get:
            for ex, url in URLS.items():
                with self.subTest(ex=ex):
                    inst = leg(ex)
                    inst.quantity_multiplier = '1000'
                    self.assertEqual(depth20_url(inst.market), url)
                    opener.return_value = encode(DEPTH[ex])
                    book, mono, error = io.depth20(inst, time.monotonic() + 1)
                    self.assertIsNone(error)
                    self.assertEqual(get.call_args.kwargs['weight'], 2 if ex == 'binance' else 1)
                    self.assertEqual(opener.call_args.args[0], url)
                    self.assertEqual(book.bids, [['0.1', '2000']])
                    self.assertEqual((book.exchange_at, book.received_at, book.source), (NOW, NOW, 'rest_lite'))
                    self.assertIsNotNone(mono)
                    opener.return_value = b'[]'
                    self.assertEqual(io.tickers(ex, time.monotonic() + 1), b'[]')
                    self.assertEqual(opener.call_args.args[0], BATCH_URLS[ex])
                    self.assertEqual(get.call_args.kwargs['weight'], 5 if ex == 'binance' else 1)
        for ex in ('aster', 'hl', 'hyperliquid', 'lighter'):
            self.assertIsNone(depth20_url(leg(ex).market))
            self.assertIsNone(io.depth20(leg(ex), time.monotonic() + 1)[0])
            self.assertIsNone(io.tickers(ex, time.monotonic() + 1))
            self.assertFalse(io.refresh_cold([leg(ex)])[leg(ex).market.key])
        self.assertEqual(opener.call_count, 10)
        opener.return_value = encode(LEVELS)
        self.assertEqual(io.depth20(leg('binance'), time.monotonic() + 1)[2], 'book_exchange_time_missing')

    def test_parallel_and_immutable_peer_evidence(self):
        barrier = threading.Barrier(2, timeout=1)

        def read(url, timeout):
            ex = next(k for k, v in URLS.items() if v == url)
            if ex in ('binance', 'gate'):
                barrier.wait()
            return encode(DEPTH[ex])

        io = self.make_io(read)
        ws = Book([['100', '2']], [['101', '3']], NOW, NOW)
        peers = [leg('okx'), leg('bybit')]
        result = io.prepare([leg('binance'), leg('gate')], peers,
                            ws_peer_books={'okx': (ws, 3.5)})
        self.assertFalse(result.errors)
        self.assertTrue(all(result.books))
        self.assertEqual(result.recv_wall, (NOW, NOW))
        self.assertTrue(all(result.recv_mono))
        self.assertEqual(result.peer_sources, {'okx': 'ws', 'bybit': 'rest'})
        self.assertEqual(result.peer_instruments.keys(), result.peer_books.keys())
        for inst in peers:
            frozen = result.peer_instruments[inst.market.exchange]
            self.assertEqual(frozen, inst)
            inst.quantity_multiplier = '1000'
            self.assertEqual(frozen.quantity_multiplier, '1')
        with self.assertRaises(TypeError):
            result.peer_instruments['okx'] = peers[1]
        self.assertEqual(result.peer_monos['okx'], 3.5)
        self.assertEqual(result.peer_tokens, {})
        self.assertEqual(io.snapshot_metrics()['requests'], 3)
        ws.bids.clear()
        self.assertTrue(result.peer_books['okx'].bids)
        with self.assertRaises(TypeError):
            result.peer_sources['bybit'] = 'ws'

    def test_frozen_identity_and_ws_token(self):
        io = self.make_io(lambda url, timeout: encode(DEPTH['binance' if url == URLS['binance'] else 'gate']))
        buy, sell, peer = leg('binance'), leg('gate'), leg('okx')
        ws = Book([['100', '2']], [['101', '3']], NOW, NOW)
        token = dict(inst=peer, session=7, epoch=4, received_at=NOW)
        result = io.prepare([buy, sell], [peer, leg('bybit'), leg('bitget')], mapping_at=NOW - 1, mapping_rev=(3, True),
                            ws_peer_books={'okx': (ws, 4.5, token), 'bybit': (ws, float('nan')), 'bitget': ws})
        self.assertTrue(all(result.books))
        self.assertEqual(result.mapping_at, NOW - 1)
        self.assertEqual(result.mapping_rev, (3, True))
        self.assertEqual(result.leg_instruments, (buy, sell))
        self.assertEqual(result.peer_tokens, {'okx': token})
        self.assertEqual(result.peer_monos, {'okx': 4.5, 'bybit': None, 'bitget': None})
        token['session'] = 99
        buy.quantity_multiplier = peer.quantity_multiplier = '1000'
        self.assertEqual(result.leg_instruments[0].quantity_multiplier, '1')
        self.assertEqual(result.peer_tokens['okx']['inst'].quantity_multiplier, '1')
        self.assertEqual(result.peer_tokens['okx']['session'], 7)
        with self.assertRaises(TypeError):
            result.peer_tokens['okx']['epoch'] = 9
        with self.assertRaises(TypeError):
            result.peer_tokens['okx'] = {}

    def test_prepare_deadline(self):
        release = threading.Event()
        io = self.make_io(lambda url, timeout: release.wait(2))
        self.addCleanup(release.set)
        inst = leg('binance')
        result = io.prepare([inst, leg('okx')], [], need_cold_insts=[inst])
        self.assertEqual(result.books, (None, None))
        self.assertFalse(result.cold_ok)
        self.assertEqual(result.errors[inst.market.key], 'timeout')
        self.assertLess(result.elapsed_ms, 750)
        self.assertGreaterEqual(result.elapsed_ms, 380)

    def test_invalid_rest_receipt_is_never_admitted(self):
        io = self.make_io(cold_response)
        legs = [leg('binance'), leg('gate')]
        ws = Book([['100', '2']], [['101', '3']], NOW, NOW)
        for stamp in (None, 0, -1, float('inf'), float('nan')):
            with self.subTest(stamp=stamp), patch.object(io, 'depth20', return_value=(ws, stamp, None)):
                result = io.prepare(legs, [leg('okx')], ws_peer_books={'okx': (ws, stamp)})
                self.assertEqual(result.books, (None, None))
                self.assertIsNone(result.peer_monos['okx'])
                self.assertEqual(result.errors[legs[0].market.key], 'invalid_timestamp')

    def test_publish_and_ttls(self):
        opener = Mock(side_effect=cold_response)
        io = self.make_io(opener)
        inst = leg('binance')
        key = inst.market.key
        self.assertTrue(io.refresh_cold([inst])[key])
        row, = self.market.phase3_funding([inst], NOW, cache_only=True)
        self.assertTrue(row['history_ok'])
        self.assertEqual(row['funding_generation'], 2)
        self.assertIn('binance', self.market._funding_info_cache)
        count = opener.call_count
        self.assertTrue(io.refresh_cold([inst])[key])
        self.assertEqual(opener.call_count, count)
        self.now += 60
        self.assertTrue(io.refresh_cold([inst])[key])
        self.assertEqual(self.market._settlements[key][0], self.now)
        self.assertIsNotNone(io.cached_oi(inst))
        self.now += 60
        self.assertIsNone(io.cached_oi(inst))

    def test_oi_lru_expiry_and_directory_pruning(self):
        io = self.make_io(cold_response)
        inst = leg('binance')
        key = inst.market.key
        for n in range(512):
            io._oi[n] = (self.now, {})
        self.assertTrue(io.refresh_cold([inst])[key])
        self.assertEqual(len(io._oi), 512)
        self.assertNotIn(0, io._oi)
        io._oi.move_to_end(key, last=False)
        self.assertIsNotNone(io.cached_oi(inst))
        self.assertEqual(next(reversed(io._oi)), key)
        io._oi[1] = (self.now - 120, {})
        self.assertEqual(io.prune_oi(valid_keys={1, key}), 511)
        self.now += 120
        self.assertIsNone(io.cached_oi(inst))
        self.assertFalse(io._oi)

    def test_force_refresh_renews_both_funding_timestamps_before_expiry(self):
        opener = Mock(side_effect=cold_response)
        io = self.make_io(opener)
        inst = leg('binance')
        key = inst.market.key
        self.assertTrue(io.refresh_cold([inst])[key])
        opener.reset_mock()
        self.now += 50
        self.assertTrue(io.refresh_cold([inst])[key])
        opener.assert_not_called()
        self.assertTrue(io.refresh_cold([inst], force_refresh=True)[key])
        self.assertEqual([urlsplit(c.args[0]).path.split('/')[-1] for c in opener.call_args_list],
                         ['premiumIndex', 'fundingRate'])
        self.assertEqual(self.market._current_rates[key]['captured_at'], self.now)
        self.assertEqual(self.market._settlements[key][0], self.now)
        self.assertEqual(self.market._funding_versions[key], 4)

    def test_close_cancels_queued_flight_while_another_submit_is_paused(self):
        io = FastIO(self.market, transport=Mock())
        self.addCleanup(io.close)
        resume, entered, busy = threading.Event(), threading.Event(), threading.Event()
        workers = [io._pool.submit(busy.wait, 4) for _ in range(2)]
        submit = io._submit
        deadline = time.monotonic() + 4
        queued = io._flight(leg('binance'), deadline, None)

        def paused_submit(fn):
            entered.set()
            resume.wait(3)
            return submit(fn)

        io._submit = paused_submit
        with ThreadPoolExecutor(max_workers=2) as callers:
            try:
                pending = callers.submit(io._flight, leg('bybit'), deadline, None)
                self.assertTrue(entered.wait(1))
                callers.submit(io.close).result(1)
                self.assertFalse(queued.result(1))
            finally:
                resume.set()
                busy.set()
            self.assertFalse(pending.result(1).result(1))
        self.assertFalse(io._flights)
        self.assertFalse(io._flight(leg('binance'), deadline, None).result(1))
        for worker in workers:
            if not worker.cancelled():
                worker.result(1)

    def test_forced_flight_is_separate_and_deduplicated(self):
        io = self.make_io(cold_response)
        inst = leg('binance')
        release = threading.Event()
        with patch.object(io, '_refresh_one', side_effect=lambda *args: release.wait(2)) as refresh:
            deadline = time.monotonic() + 1
            try:
                ordinary = io._flight(inst, deadline, None)
                forced = io._flight(inst, deadline, None, True)
                self.assertIsNot(ordinary, forced)
                self.assertIs(forced, io._flight(inst, deadline, None, True))
            finally:
                release.set()
            self.assertTrue(ordinary.result(1) and forced.result(1))
            self.assertEqual(refresh.call_count, 2)

    def test_funding_maintenance_bypasses_saturated_queue_and_same_exchange_oi(self):
        inst = leg('bitget')
        key = inst.market.key
        started, release = threading.Event(), threading.Event()
        paths = []

        def fetch(url, timeout):
            if 'open-interest' in url:
                started.set()
                release.wait(3)
                raise OSError('OI unavailable')
            paths.append(urlsplit(url).path.split('/')[-1])
            return cold_response(url, timeout)

        io = self.make_io(fetch)
        self.addCleanup(release.set)
        accounts = Mock()
        accounts.prewarm_bitget_settings.side_effect = OSError('unavailable')
        candidate = io._flight(inst, time.monotonic() + 3, accounts)
        self.assertTrue(started.wait(1))
        paths.clear()
        blockers = [io.transport.submit(release.wait, 3) for _ in range(7)]
        self.assertTrue(all(blockers))
        self.assertIsNone(io.transport.submit(lambda: None))
        self.now += 45
        self.assertEqual(io.refresh_funding_only([inst], deadline_mono=time.monotonic() + 1), {key: True})
        self.assertEqual(paths, ['current-fund-rate', 'history-fund-rate'])
        self.assertEqual(self.market._current_rates[key]['captured_at'], self.now)
        self.assertEqual(self.market._settlements[key][0], self.now)
        self.assertFalse(candidate.done())
        accounts.prewarm_bitget_settings.assert_not_called()
        release.set()

    def test_maker_missing_single_flight_and_independent_ttls(self):
        io = self.make_io(cold_response)
        inst = leg('binance')
        key = inst.market.key
        accounts = Mock(fee_snapshots={key: FeeSnapshot('0.0004', NOW)}, maker_fee_snapshots={})
        started, release = threading.Event(), threading.Event()

        def fees(insts, *, refresh_leverage=True):
            self.assertFalse(refresh_leverage)
            started.set()
            release.wait(2)
            accounts.maker_fee_snapshots[key] = FeeSnapshot('0', NOW)
            return {key: '0.0004'}

        accounts.fees = create_autospec(fees, side_effect=fees)
        self.assertTrue(io.fee_missing(inst, accounts))
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(io.refresh_fees_only, [inst], accounts)
            try:
                self.assertTrue(started.wait(1))
                second = pool.submit(io.refresh_fees_only, [inst], accounts)
            finally:
                release.set()
            self.assertEqual(first.result(1), {key: True})
            self.assertEqual(second.result(1), {key: True})
        accounts.fees.assert_called_once_with([inst], refresh_leverage=False)
        self.assertFalse(io.fee_missing(inst, accounts))
        self.assertTrue(io.fee_missing(inst, accounts, NOW + 300))
        accounts.fee_snapshots[key] = FeeSnapshot('0.0004', NOW + 1800)
        self.assertTrue(io.fee_missing(inst, accounts, NOW + 1800))
        accounts.set_leverage.assert_not_called()

    def test_read_only_fee_prefetch_only_for_missing_or_stale_rates(self):
        io = self.make_io(cold_response)
        inst = leg('binance')
        key = inst.market.key
        accounts = Mock(fee_snapshots={}, maker_fee_snapshots={})

        def fees(insts, *, refresh_leverage=True):
            self.assertFalse(refresh_leverage)
            self.assertEqual(insts, [inst])
            accounts.fee_snapshots[key] = FeeSnapshot('0.0004', self.now)
            accounts.maker_fee_snapshots[key] = FeeSnapshot('0.0002', self.now)
            return {key: '0.0004'}

        accounts.fees = fees
        for _ in range(2):
            self.assertTrue(io.refresh_cold([inst], accounts=accounts)[key])
        self.assertEqual(io.snapshot_metrics()['fee_refresh_ok'], 1)
        accounts.fee_snapshots[key] = FeeSnapshot('0.0004', NOW - 3601)
        accounts.fees = Mock(return_value={})
        io.refresh_cold([inst], accounts=accounts)
        accounts.fees.assert_called_once_with([inst])
        self.assertEqual(io.snapshot_metrics()['fee_refresh_failed'], 1)
        accounts.set_leverage.assert_not_called()

    def test_overlapping_funding_flights_share_one_account_read(self):
        io = self.make_io(cold_response)
        inst = leg('binance')
        key = inst.market.key
        started, release = threading.Event(), threading.Event()
        accounts = Mock(fee_snapshots={})

        def read(insts):
            started.set()
            release.wait(2)
            return {key: '0.0004'}

        accounts.fees.side_effect = read
        self.assertTrue(io.refresh_cold([inst])[key])
        deadline = time.monotonic() + 2
        first = io._flight(inst, deadline, accounts)
        try:
            self.assertTrue(started.wait(1))
            event = io._fee_flights[id(accounts), key]
            joined = threading.Event()
            original_wait = event.wait

            def wait_for_fee(timeout):
                joined.set()
                return original_wait(timeout)

            with patch.object(event, 'wait', side_effect=wait_for_fee):
                forced = io._flight(inst, deadline, accounts, True)
                self.assertTrue(joined.wait(1))
        finally:
            release.set()
        first.result(1)  # The forced publication may supersede this older version.
        self.assertTrue(forced.result(1))
        accounts.fees.assert_called_once_with([inst])

    def test_foreground_refresh_wins(self):
        inst = leg('binance')
        key = inst.market.key

        def change(url, timeout):
            with self.market._funding_lock:
                self.market._funding_versions[key] = 9
            return cold_response(url, timeout)

        io = self.make_io(change)
        self.assertFalse(io.refresh_funding_only([inst])[key])
        self.assertFalse(self.market._current_rates)
        self.market._funding_versions.clear()
        self.assertFalse(io.refresh_cold([inst])[key])
        self.assertEqual(self.market._funding_versions[key], 9)
        self.assertFalse(self.market._current_rates)
        self.assertFalse(self.market._settlements)
        self.assertFalse(self.market._funding_info_cache)
        self.assertIsNone(io.cached_oi(inst))

    def test_stale_oi_source_refused_before_cache_ttl(self):
        inst = leg('binance')

        def old_source(url, timeout):
            if 'openInterest' in url:
                return encode(dict(symbol='BTCUSDT', time=MS - 299000, openInterest='20'))
            return cold_response(url, timeout)

        io = self.make_io(old_source)
        self.assertTrue(io.refresh_cold([inst])[inst.market.key])
        self.now += 2
        self.assertIsNone(io.cached_oi(inst))

    def test_expired_prepare_does_not_admit_or_send_depth(self):
        opener = Mock()
        io = self.make_io(opener)
        result = io.prepare([leg('binance'), leg('gate')], [], deadline_mono=time.monotonic() - 1)
        self.assertEqual(result.books, (None, None))
        self.assertTrue(result.errors)
        opener.assert_not_called()

    def test_bitget_single_flight_read_only(self):
        started, release = threading.Event(), threading.Event()
        inst = leg('bitget')
        accounts = Mock(spec=['prewarm_bitget_settings', 'set_leverage'])
        accounts.prewarm_bitget_settings.side_effect = lambda symbol: (started.set(), release.wait(2))
        io = self.make_io(cold_response)
        with ThreadPoolExecutor(1) as callers:
            first = callers.submit(io.refresh_cold, [inst], accounts=accounts)
            try:
                self.assertTrue(started.wait(1))
                self.assertFalse(io.refresh_cold([inst], accounts=accounts,
                                                 deadline_mono=time.monotonic() + .05)[inst.market.key])
            finally:
                release.set()
            self.assertTrue(first.result(1)[inst.market.key])
        accounts.prewarm_bitget_settings.assert_called_once_with(inst.symbol)
        accounts.set_leverage.assert_not_called()
        self.assertEqual(len(accounts.mock_calls), 1)
        self.assertEqual(io.snapshot_metrics()['requests'], 3)

    def test_public_flight_cannot_supply_bitget_settings(self):
        started, release = threading.Event(), threading.Event()
        inst = leg('bitget')
        accounts = Mock()

        def slow(url, timeout):
            started.set()
            release.wait(1)
            return cold_response(url, timeout)

        io = self.make_io(slow)
        with ThreadPoolExecutor(1) as callers:
            first = callers.submit(io.refresh_cold, [inst])
            try:
                self.assertTrue(started.wait(1))
                self.assertFalse(io.refresh_cold([inst], accounts=accounts)[inst.market.key])
            finally:
                release.set()
            self.assertTrue(first.result(1)[inst.market.key])
        self.assertEqual(accounts.mock_calls, [])
        self.assertEqual(io.snapshot_metrics()['requests'], 3)

    def test_background_warm_and_ticker_do_not_starve_hot_prepare(self):
        warm_started = threading.Event()
        warm_count = 0
        warm_lock = threading.Lock()
        ticker_started = threading.Event()
        release = threading.Event()
        depth_barrier = threading.Barrier(5, timeout=1)
        self.addCleanup(release.set)

        def fetch(url, timeout):
            nonlocal warm_count
            if url == BATCH_URLS['binance']:
                ticker_started.set()
                release.wait(3)
                return b'[]'
            for ex, depth_url in URLS.items():
                if url == depth_url:
                    depth_barrier.wait()
                    return encode(DEPTH[ex])
            with warm_lock:
                warm_count += 1
                if warm_count >= 2:
                    warm_started.set()
            release.wait(3)
            return cold_response(url, timeout)

        io = FastIO(self.market, opener=fetch, max_workers=6, max_pending=24)
        self.addCleanup(io.close)
        with ThreadPoolExecutor(max_workers=2) as callers:
            warm_f = callers.submit(
                io.refresh_cold, [leg('binance'), leg('gate')],
                deadline_mono=time.monotonic() + 3, background=True,
            )
            ticker_f = callers.submit(io.tickers, 'binance', time.monotonic() + 3)
            try:
                self.assertTrue(warm_started.wait(1))
                self.assertTrue(ticker_started.wait(1))
                # 后台预热和 ticker 均阻塞在 binance/gate 时，热路径 5 路 depth20 仍可真并发秒过。
                result = io.prepare(
                    [leg('binance'), leg('gate')],
                    [leg('okx'), leg('bybit'), leg('bitget')],
                    deadline_mono=time.monotonic() + .5,
                )
            finally:
                release.set()
            warm_f.result(2)
            ticker_f.result(2)
        self.assertFalse(result.errors)
        self.assertTrue(all(result.books))
        self.assertEqual(set(result.peer_books), {'okx', 'bybit', 'bitget'})
        self.assertTrue(result.cold_ok)
        metrics = io.snapshot_metrics()
        self.assertEqual(metrics['queue_full'], 0)
        self.assertEqual(metrics['prepare_expired'], 0)

    def test_prepare_cold_runs_before_fresh_depth20_and_cross_prepare_slots_parallel(self):
        # 1. 单次冷拉 prepare 严格两段式：Stage 1 冷拉完成后才发 Stage 2 新鲜 depth20。
        events = []
        clock_now = [NOW]
        self.market.clock = lambda: clock_now[0]

        def ordered_fetch(url, timeout):
            if url in (URLS['binance'], URLS['gate']):
                events.append(('depth', url))
                return encode(DEPTH['binance' if url == URLS['binance'] else 'gate'])
            events.append(('cold', url))
            return cold_response(url, timeout)

        io_seq = FastIO(self.market, opener=ordered_fetch, max_workers=6, max_pending=24)
        self.addCleanup(io_seq.close)
        inst = leg('binance')
        res = io_seq.prepare([inst, leg('gate')], [], need_cold_insts=[inst],
                             deadline_mono=time.monotonic() + 1.2)
        self.assertFalse(res.errors)
        self.assertTrue(all(res.books))
        self.assertTrue(res.cold_ok)
        cold_indices = [idx for idx, (kind, _) in enumerate(events) if kind == 'cold']
        depth_indices = [idx for idx, (kind, _) in enumerate(events) if kind == 'depth']
        self.assertTrue(cold_indices and depth_indices)
        self.assertLess(max(cold_indices), min(depth_indices))

        # 2. 冷拉失败时直接短路，不发多余 depth20。
        depth_called = []

        def cold_fail_fetch(url, timeout):
            if url in URLS.values():
                depth_called.append(url)
                return encode(DEPTH['binance'])
            return None

        io_skip = self.make_io(cold_fail_fetch)
        res_skip = io_skip.prepare([leg('binance'), leg('gate')], [leg('okx')],
                                   need_cold_insts=[leg('binance')],
                                   deadline_mono=time.monotonic() + 1.0)
        self.assertFalse(res_skip.cold_ok)
        self.assertEqual(res_skip.books, (None, None))
        self.assertEqual(depth_called, [])
        self.assertEqual(io_skip.snapshot_metrics()['prepare_cold_incomplete'], 1)
        self.assertEqual(io_skip.snapshot_metrics()['prepare_book_failed'], 0)

        # 3. 并发两路 prepare（一路冷拉 binance、一路热盘口 binance）仍通过 _cold_slots 与 _slots 真并发。
        same_ex_barrier = threading.Barrier(2, timeout=1)
        premium_waited = threading.Event()
        depth_waited = threading.Event()

        def parallel_fetch(url, timeout):
            if url == URLS['binance'] and not depth_waited.is_set():
                depth_waited.set()
                same_ex_barrier.wait()
                return encode(DEPTH['binance'])
            if 'premiumIndex' in url and not premium_waited.is_set():
                premium_waited.set()
                same_ex_barrier.wait()
                return cold_response(url, timeout)
            if url == URLS['binance']:
                return encode(DEPTH['binance'])
            if url == URLS['gate']:
                return encode(DEPTH['gate'])
            return cold_response(url, timeout)

        self.market._current_rates.clear()
        self.market._settlements.clear()
        self.market._funding_versions.clear()
        io_par = FastIO(self.market, opener=parallel_fetch, max_workers=6, max_pending=24)
        self.addCleanup(io_par.close)
        with ThreadPoolExecutor(max_workers=2) as callers:
            f_cold = callers.submit(io_par.prepare, [inst, leg('gate')], [],
                                    need_cold_insts=[inst], deadline_mono=time.monotonic() + 1.2)
            f_hot = callers.submit(io_par.prepare, [inst, leg('gate')], [],
                                   deadline_mono=time.monotonic() + 1.2)
            r_cold = f_cold.result(2)
            r_hot = f_hot.result(2)
        self.assertFalse(r_cold.errors)
        self.assertFalse(r_hot.errors)
        self.assertTrue(r_cold.cold_ok and r_hot.cold_ok)

    def test_stale_rest_peer_pruned_aged_ws_peer_upgraded_and_stale_leg_counted(self):
        # 1. 静默旁观所（gate update 落后 12.3s）被剔除而不毒化新鲜开仓腿与其他旁观所；
        #    已老化 WS 旁观所（bybit 0.60s 旧）在 Stage 2 自动升级为新鲜 REST 旁观所。
        stale_gate = dict(update=NOW - 12.3, bids=[dict(p='100', s=2)], asks=[dict(p='101', s=3)])

        def fetch(url, timeout):
            if url == URLS['gate']:
                return encode(stale_gate)
            for ex, u in URLS.items():
                if url == u:
                    return encode(DEPTH[ex])
            return cold_response(url, timeout)

        io = self.make_io(fetch)
        aged_ws = Book([['100', '2']], [['101', '3']], NOW - .60, NOW - .60)
        res = io.prepare(
            [leg('binance'), leg('okx')],
            [leg('bitget'), leg('gate'), leg('bybit')],
            ws_peer_books={'bybit': (aged_ws, 9.5)},
            deadline_mono=time.monotonic() + 1.0,
        )
        self.assertTrue(all(res.books))
        self.assertTrue(res.cold_ok)
        self.assertNotIn('gate', res.peer_books)
        self.assertNotIn('gate', res.peer_instruments)
        self.assertEqual(res.errors[leg('gate').market.key], 'peer_book_stale')
        self.assertIn('bitget', res.peer_books)
        self.assertEqual(res.peer_sources['bybit'], 'rest')
        self.assertEqual(io.snapshot_metrics()['prepare_peer_pruned'], 1)
        self.assertEqual(io.snapshot_metrics()['prepare_leg_exch_stale'], 0)

        # 2. 开仓腿本身交易所戳超过 1.0s 时，绝不放宽准入，仅记 prepare_leg_exch_stale 便于区分。
        stale_leg_binance = dict(LEVELS, T=MS - 1500)

        def stale_leg_fetch(url, timeout):
            if url == URLS['binance']:
                return encode(stale_leg_binance)
            return encode(DEPTH['okx'])

        io_leg = self.make_io(stale_leg_fetch)
        res_leg = io_leg.prepare([leg('binance'), leg('okx')], [], deadline_mono=time.monotonic() + 1.0)
        self.assertTrue(all(res_leg.books))
        self.assertEqual(io_leg.snapshot_metrics()['prepare_leg_exch_stale'], 1)

        # 3. 墙钟回拨后 WS 旁观盘口的单调钟已超 0.45s（带真实 received_mono）时，Stage 2 仍升级为新鲜 REST；
        #    且 Stage 1 手续费缺失失败直接短路不发 depth20；Stage 2 超时不把已成功 Stage 1 标为 timeout。
        mono_now = [100.0]
        io_mono = FastIO(self.market, opener=fetch, mono=lambda: mono_now[0])
        self.addCleanup(io_mono.close)
        bybit_peer = leg('bybit')
        rolled_ws = Book([['100', '2']], [['101', '3']], NOW, NOW)
        rolled_meta = dict(inst=bybit_peer, session='s1', epoch=(bybit_peer.market.key, 1, 1),
                           received_at=NOW, received_mono=99.3)  # 单调钟已过 0.7s > 0.45s，墙钟看似 0s
        res_roll = io_mono.prepare([leg('binance'), leg('okx')], [bybit_peer],
                                   ws_peer_books={'bybit': (rolled_ws, 99.3, rolled_meta)},
                                   deadline_mono=101.0)
        self.assertEqual(res_roll.peer_sources['bybit'], 'rest')

        # Stage 1 必需手续费刷新失败时短路且不发 depth20
        depth_sent = []

        def cold_only_ok(url, timeout):
            if url in URLS.values():
                depth_sent.append(url)
                return encode(DEPTH['binance'])
            return cold_response(url, timeout)

        bad_acc = Mock(fee_snapshots={}, maker_fee_snapshots={})
        bad_acc.fees.return_value = {}
        self.market._current_rates.clear()
        self.market._settlements.clear()
        self.market._funding_versions.clear()
        io_fee = self.make_io(cold_only_ok)
        res_fee = io_fee.prepare([leg('binance'), leg('okx')], [], need_cold_insts=[leg('binance')],
                                 accounts=bad_acc, deadline_mono=time.monotonic() + 1.0)
        self.assertFalse(res_fee.cold_ok)
        self.assertEqual(res_fee.errors['cold:' + leg('binance').market.key], 'fee_unavailable')
        self.assertEqual(depth_sent, [])
        self.assertEqual(io_fee.snapshot_metrics()['prepare_cold_incomplete'], 1)

        # Stage 1 成功后仅 Stage 2 depth20 超时：已成功的 cold:<key> 不被误标为 timeout
        block_depth = threading.Event()
        self.addCleanup(block_depth.set)

        def stage2_timeout_fetch(url, timeout):
            if url in URLS.values():
                block_depth.wait(2)
                return None
            return cold_response(url, timeout)

        self.market._current_rates.clear()
        self.market._settlements.clear()
        self.market._funding_versions.clear()
        io_s2 = self.make_io(stage2_timeout_fetch)
        res_s2 = io_s2.prepare([leg('binance'), leg('okx')], [], need_cold_insts=[leg('binance')],
                               deadline_mono=time.monotonic() + .15)
        self.assertFalse(res_s2.cold_ok)
        self.assertEqual(res_s2.errors[leg('binance').market.key], 'timeout')
        self.assertNotIn('cold:' + leg('binance').market.key, res_s2.errors)
        self.assertEqual(io_s2.snapshot_metrics()['prepare_expired'], 1)
        block_depth.set()

    def test_lanes_share_429_backoff_and_isolate_transient_errors(self):
        now = 10.
        opener = Mock(side_effect=[TimeoutError(), TimeoutError(), b'depth_ok',
                                   (429, {'Retry-After': '30'}, b'')])
        t = LiteTransport(transport_fn=opener, mono=lambda: now)
        self.addCleanup(t.close)
        self.assertIsNone(t.get('binance', '/ticker', deadline_mono=now + 1, lane='ticker'))
        self.assertIsNone(t.get_warm('binance', '/warm', deadline_mono=now + 1))
        # ticker/warm 的瞬态超时退避绝不能污染热路径 depth20 槽位。
        self.assertEqual(t.get('binance', '/depth', deadline_mono=now + 1), b'depth_ok')
        self.assertEqual(t._slots['binance'].blocked_until, 0)
        # 任意泳道收到 429 后，全泳道必须共享限流退避。
        now += 1.
        self.assertIsNone(t.get('binance', '/ticker', deadline_mono=now + 1, lane='ticker'))
        self.assertEqual(opener.call_count, 4)
        self.assertIsNone(t.get('binance', '/depth', deadline_mono=now + 1))
        self.assertIsNone(t.get('binance', '/cold', deadline_mono=now + 1, lane='cold'))
        self.assertIsNone(t.get_warm('binance', '/warm', deadline_mono=now + 1))
        self.assertIsNone(t.get_maint('binance', '/maint', deadline_mono=now + 1))
        self.assertEqual(opener.call_count, 4)
        self.assertEqual(t.snapshot_metrics()['circuit_open'], 4)

    def test_prepare_diagnostic_counters_and_background_close_cleanup(self):
        # 1. prepare 超时记 prepare_expired（可控时钟，消除 Windows 15.625ms 调度量化抖动）
        now = 100.
        release = threading.Event()
        self.addCleanup(release.set)

        def slow_block(url, timeout):
            release.wait(2)
            return None

        io_timeout = FastIO(self.market, opener=slow_block, mono=lambda: now)
        self.addCleanup(io_timeout.close)
        # 即使受控时钟未推进，wait 到时退出且存在未完成任务，仍必计 prepare_expired。
        res_timeout = io_timeout.prepare([leg('binance'), leg('gate')], [],
                                         deadline_mono=now + .03)
        self.assertEqual(res_timeout.books, (None, None))
        self.assertEqual(io_timeout.snapshot_metrics()['prepare_expired'], 1)
        self.assertEqual(io_timeout.snapshot_metrics()['prepare_cold_incomplete'], 0)
        self.assertEqual(io_timeout.snapshot_metrics()['prepare_book_failed'], 0)

        # 2. 未超时但冷数据失败与热腿盘口失败时分别计数
        def fail_some(url, timeout):
            if url == URLS['binance']:
                return encode(DEPTH['binance'])
            return None

        io_fail = self.make_io(fail_some)
        res_cold_fail = io_fail.prepare([leg('binance'), leg('gate')], [],
                                        need_cold_insts=[leg('binance')],
                                        deadline_mono=time.monotonic() + 1)
        self.assertFalse(res_cold_fail.cold_ok)
        self.assertEqual(io_fail.snapshot_metrics()['prepare_expired'], 0)
        self.assertEqual(io_fail.snapshot_metrics()['prepare_cold_incomplete'], 1)
        self.assertEqual(io_fail.snapshot_metrics()['prepare_book_failed'], 0)
        res_book_fail = io_fail.prepare([leg('binance'), leg('gate')], [],
                                        deadline_mono=time.monotonic() + 1)
        self.assertTrue(res_book_fail.cold_ok)
        self.assertIsNone(res_book_fail.books[1])
        self.assertEqual(io_fail.snapshot_metrics()['prepare_book_failed'], 1)

        # 3. 后台预热队列满计数；线程池关闭拒绝不误计 warm_queue_full；排队 background flight 取消并回收 permit
        block = threading.Event()
        self.addCleanup(block.set)
        io_warm = self.make_io(cold_response)
        started_events = [threading.Event(), threading.Event()]

        def hold_worker(ev):
            ev.set()
            block.wait(3)

        running = [io_warm._submit_warm(hold_worker, ev) for ev in started_events]
        self.assertTrue(all(running))
        for ev in started_events:
            self.assertTrue(ev.wait(1))
        queued_flight = io_warm._flight(leg('binance'), time.monotonic() + 3, None, background=True)
        # 再填满剩余 5 个 permit，合计 8 个 permit 满载，第 9 个触发 warm_queue_full=1。
        extra = [io_warm._submit_warm(block.wait, 3) for _ in range(5)]
        self.assertTrue(all(extra))
        self.assertIsNone(io_warm._submit_warm(lambda: None))
        self.assertEqual(io_warm.snapshot_metrics()['warm_queue_full'], 1)
        # 关闭取消排队中的 queued_flight，占位 Future 应立返 False、_flights 清空且不误增 warm_queue_full。
        io_warm.close()
        self.assertFalse(queued_flight.result(1))
        self.assertFalse(io_warm._flights)
        self.assertIsNone(io_warm._submit_warm(lambda: None))
        self.assertEqual(io_warm.snapshot_metrics()['warm_queue_full'], 1)
        block.set()
        for f in running:
            f.result(1)
        # 等待所有 done callback 释放 permit
        deadline_rec = time.monotonic() + 1
        while io_warm._warm_sem._value < 8 and time.monotonic() < deadline_rec:
            time.sleep(.01)
        self.assertEqual(io_warm._warm_sem._value, 8)

    def test_blocked_background_warm_same_instrument_does_not_block_hot_cold_prepare(self):
        # 覆盖 P1 #1：同一合约后台预热卡在 _warm_slots 时，前台 prepare 携带 need_cold_insts 仍走空闲 _cold_slots 秒过。
        warm_started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        inst = leg('binance')
        gate_inst = leg('gate')
        accounts = Mock(
            fee_snapshots={inst.market.key: FeeSnapshot('0.0004', NOW),
                           gate_inst.market.key: FeeSnapshot('0.0004', NOW)},
            maker_fee_snapshots={inst.market.key: FeeSnapshot('0.0002', NOW),
                                 gate_inst.market.key: FeeSnapshot('0.0002', NOW)},
        )

        def fetch(url, timeout):
            if url == URLS['binance']:
                return encode(DEPTH['binance'])
            if url == URLS['gate']:
                return encode(DEPTH['gate'])
            # 只有后台预热线程（exec-w7-warm）才模拟阻塞，证明前台热冷拉走独立槽位与线程。
            if threading.current_thread().name.startswith('exec-w7-warm'):
                warm_started.set()
                release.wait(3)
            return cold_response(url, timeout)

        io = FastIO(self.market, opener=fetch, max_workers=6, max_pending=24)
        self.addCleanup(io.close)
        with ThreadPoolExecutor(max_workers=1) as callers:
            warm_f = callers.submit(
                io.refresh_cold, [inst],
                deadline_mono=time.monotonic() + 3, accounts=accounts, background=True,
            )
            try:
                self.assertTrue(warm_started.wait(1))
                result = io.prepare(
                    [inst, leg('gate')], [],
                    need_cold_insts=[inst], accounts=accounts,
                    deadline_mono=time.monotonic() + .85,
                )
            finally:
                release.set()
            warm_f.result(2)
        self.assertFalse(result.errors)
        self.assertTrue(all(result.books))
        self.assertTrue(result.cold_ok)
        self.assertEqual(io.snapshot_metrics()['prepare_expired'], 0)

    def test_blocked_ticker_venue_does_not_head_of_line_block_other_venues(self):
        # 覆盖 P1 #2：首家交易所 ticker 阻塞超时后，其余交易所仍可在同一轮通过多 worker ticker 池完成。
        release = threading.Event()
        self.addCleanup(release.set)
        seen = []

        def fetch(url, timeout):
            if url == BATCH_URLS['binance']:
                release.wait(3)
                return b'[]'
            seen.append(url)
            return b'[]'

        io = FastIO(self.market, opener=fetch, max_workers=6, max_pending=24)
        self.addCleanup(io.close)
        try:
            self.assertIsNone(io.tickers('binance', time.monotonic() + .04))
            for ex in ('bybit', 'okx', 'gate', 'bitget'):
                self.assertEqual(io.tickers(ex, time.monotonic() + .5), b'[]')
        finally:
            release.set()
        self.assertEqual(seen, [BATCH_URLS['bybit'], BATCH_URLS['okx'], BATCH_URLS['gate'], BATCH_URLS['bitget']])

    def test_inflight_warm_aborts_account_reads_and_publish_after_close_or_cancel(self):
        # 覆盖 P2 #1：在途预热阻塞在 Bitget OI 期间发生 cancel_background_warm() 或 close() 后，
        # 解除阻塞不得再调用 fees() / prewarm_bitget_settings() 或写入 funding/OI 缓存。
        for mode in ('cancel', 'close'):
            with self.subTest(mode=mode):
                oi_started = threading.Event()
                release = threading.Event()
                self.addCleanup(release.set)
                self.market._current_rates.clear()
                self.market._settlements.clear()
                self.market._funding_versions.clear()

                def fetch(url, timeout):
                    if 'open-interest' in url:
                        oi_started.set()
                        release.wait(3)
                    return cold_response(url, timeout)

                io = FastIO(self.market, opener=fetch, max_workers=6, max_pending=24)
                self.addCleanup(io.close)
                inst = leg('bitget')
                accounts = Mock(fee_snapshots={}, maker_fee_snapshots={})
                flight = io._flight(inst, time.monotonic() + 3, accounts, background=True)
                try:
                    self.assertTrue(oi_started.wait(1))
                    if mode == 'cancel':
                        io.cancel_background_warm()
                    else:
                        io.close()
                finally:
                    release.set()
                self.assertFalse(flight.result(2))
                accounts.fees.assert_not_called()
                accounts.prewarm_bitget_settings.assert_not_called()
                self.assertFalse(self.market._current_rates)
                self.assertIsNone(io.cached_oi(inst))

    def test_close_disconnect_race_always_closes_slot_connection(self):
        # 覆盖 P2 #2：_request() 即将释放 slot.lock 前并发 close()，补偿清理仍保证断开连接。
        t = LiteTransport(mono=lambda: 10.)
        self.addCleanup(t.close)
        slot = t._warm_slots['binance']
        conn = MagicMock()
        slot.conn = conn
        in_read = threading.Event()
        resume = threading.Event()
        self.addCleanup(resume.set)

        def fake_read(s, url, deadline):
            in_read.set()
            resume.wait(2)
            return 200, {}, b'ok'

        t._read = fake_read
        with ThreadPoolExecutor(max_workers=1) as pool:
            f = pool.submit(t.get_warm, 'binance', '/test', deadline_mono=15.)
            try:
                self.assertTrue(in_read.wait(1))
                # 此时 worker 仍持有 slot.lock，close() 的 non-blocking acquire 会跳过该槽位。
                t.close()
            finally:
                resume.set()
            f.result(2)
        conn.close.assert_called_once()
        self.assertIsNone(slot.conn)

    def test_close_wakes_prepare_immediately_without_counting_prepare_expired(self):
        # 覆盖 P2 #3：close() 取消排队任务并立即唤醒 prepare()，不阻塞到完整 deadline 也不误计 prepare_expired。
        block = threading.Event()
        self.addCleanup(block.set)
        io = FastIO(self.market, opener=lambda url, timeout: (block.wait(3), b'{}')[1],
                    max_workers=2, max_pending=8)
        self.addCleanup(io.close)
        holders_started = [threading.Event(), threading.Event()]

        def hold_hot(ev):
            ev.set()
            block.wait(3)

        holders = [io.transport.submit(hold_hot, ev) for ev in holders_started]
        self.assertTrue(all(holders))
        for ev in holders_started:
            self.assertTrue(ev.wait(1))
        prep_started = threading.Event()
        orig_wait = io._wait_futures

        def wrapped_wait(futures, deadline, **kw):
            prep_started.set()
            return orig_wait(futures, deadline, **kw)

        io._wait_futures = wrapped_wait
        with ThreadPoolExecutor(max_workers=1) as callers:
            start = time.monotonic()
            fut = callers.submit(io.prepare, [leg('binance'), leg('gate')], [],
                                 deadline_mono=start + 2.0)
            self.assertTrue(prep_started.wait(1))
            io.close()
            bundle = fut.result(1)
            elapsed = time.monotonic() - start
        block.set()
        for h in holders:
            h.result(1)
        self.assertLess(elapsed, .5)
        self.assertEqual(bundle.books, (None, None))
        self.assertFalse(bundle.cold_ok)
        self.assertEqual(io.snapshot_metrics()['prepare_expired'], 0)

    def test_blocked_background_fee_flight_does_not_block_hot_prepare(self):
        # 覆盖 R2 P1-1：后台预热阻塞在 accounts.fees() 时，前台同合约冷拉走独立热键不被阻塞。
        warm_in_fee = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        inst = leg('binance')
        gate_inst = leg('gate')
        key = inst.market.key
        accounts = Mock(
            fee_snapshots={gate_inst.market.key: FeeSnapshot('0.0004', NOW)},
            maker_fee_snapshots={gate_inst.market.key: FeeSnapshot('0.0002', NOW)},
        )

        def fees(insts, *, refresh_leverage=True):
            if threading.current_thread().name.startswith('exec-w7-warm'):
                warm_in_fee.set()
                release.wait(3)
                return {}
            accounts.fee_snapshots[key] = FeeSnapshot('0.0004', NOW)
            accounts.maker_fee_snapshots[key] = FeeSnapshot('0.0002', NOW)
            return {key: '0.0004'}

        accounts.fees = create_autospec(fees, side_effect=fees)

        def fetch(url, timeout):
            if url == URLS['binance']:
                return encode(DEPTH['binance'])
            if url == URLS['gate']:
                return encode(DEPTH['gate'])
            return cold_response(url, timeout)

        io = FastIO(self.market, opener=fetch, max_workers=6, max_pending=24)
        self.addCleanup(io.close)
        with ThreadPoolExecutor(max_workers=1) as callers:
            warm_f = callers.submit(io.refresh_cold, [inst],
                                    deadline_mono=time.monotonic() + 3, accounts=accounts, background=True)
            try:
                self.assertTrue(warm_in_fee.wait(1))
                res = io.prepare([inst, leg('gate')], [], need_cold_insts=[inst],
                                 accounts=accounts, deadline_mono=time.monotonic() + .85)
            finally:
                release.set()
            warm_f.result(2)
        self.assertFalse(res.errors)
        self.assertTrue(res.cold_ok)
        self.assertFalse(io.fee_missing(inst, accounts))

    def test_hot_cold_survives_background_funding_publish_version_race(self):
        # 覆盖 R2 P1-2：后台先起并抢先发布递增 _funding_versions 后，并发普通前台复核已发布资费有效仍成功。
        inst = leg('binance')
        warm_in_oi = threading.Event()
        hot_in_oi = threading.Event()
        release_warm = threading.Event()
        release_hot = threading.Event()
        self.addCleanup(release_warm.set)
        self.addCleanup(release_hot.set)

        def fetch(url, timeout):
            if url == URLS['binance']:
                return encode(DEPTH['binance'])
            if url == URLS['gate']:
                return encode(DEPTH['gate'])
            if 'openInterest' in url:
                if threading.current_thread().name.startswith('exec-w7-warm'):
                    warm_in_oi.set()
                    release_warm.wait(2)
                elif threading.current_thread().name.startswith('exec-fast'):
                    hot_in_oi.set()
                    release_hot.wait(2)
            return cold_response(url, timeout)

        io = FastIO(self.market, opener=fetch, max_workers=6, max_pending=24)
        self.addCleanup(io.close)
        with ThreadPoolExecutor(max_workers=2) as callers:
            warm_f = callers.submit(io.refresh_cold, [inst],
                                    deadline_mono=time.monotonic() + 2, background=True)
            self.assertTrue(warm_in_oi.wait(1))
            hot_f = callers.submit(io.prepare, [inst, leg('gate')], [], need_cold_insts=[inst],
                                   deadline_mono=time.monotonic() + 2)
            self.assertTrue(hot_in_oi.wait(1))
            # 先放行后台发布，再放行前台
            release_warm.set()
            self.assertTrue(warm_f.result(2)[inst.market.key])
            release_hot.set()
            bundle = hot_f.result(2)
        self.assertFalse(bundle.errors)
        self.assertTrue(bundle.cold_ok)
        self.assertIsNotNone(io.cached_oi(inst))

    def test_shared_future_wait_does_not_accumulate_callbacks_and_close_no_false_queue_full(self):
        # 覆盖 R2 P2-7 与 P2-8：重复超时共享同一 Future 不累积回调；满载关闭后再提交不误计 queue_full。
        block = threading.Event()
        self.addCleanup(block.set)
        io = FastIO(self.market, opener=lambda url, timeout: (block.wait(3), cold_response(url, timeout))[1],
                    max_workers=1, max_pending=1)
        self.addCleanup(io.close)
        flight = io._flight(leg('binance'), time.monotonic() + 3, None)
        for _ in range(10):
            io._wait_futures([flight], time.monotonic() + .005)
        self.assertLessEqual(len(flight._done_callbacks), 1)
        self.assertEqual(len(io._future_waiters.get(flight, ())), 0)
        # 满载状态下关闭后再次提交，不误增 queue_full
        before_qf = io.snapshot_metrics()['queue_full']
        io.close()
        self.assertIsNone(io.transport.submit(lambda: None))
        self.assertEqual(io.snapshot_metrics()['queue_full'], before_qf)
        block.set()

    def test_injected_mono_clock_aligns_with_cold_publish_and_stale_warm_gen_rejected(self):
        # 覆盖 R2 P2-2 与 P2-9：注入受控单调时钟时 refresh_cold 正常发布；过时 warm_gen 被直接拒绝。
        now = 100.
        io = FastIO(self.market, opener=cold_response, mono=lambda: now)
        self.addCleanup(io.close)
        inst = leg('binance')
        stale_gen = io.current_warm_gen()
        io.cancel_background_warm()
        self.assertFalse(io.refresh_cold([inst], deadline_mono=now + 2, background=True,
                                         warm_gen=stale_gen)[inst.market.key])
        self.assertTrue(io.refresh_cold([inst], deadline_mono=now + 2, background=True,
                                        warm_gen=io.current_warm_gen())[inst.market.key])


if __name__ == '__main__':
    unittest.main()
