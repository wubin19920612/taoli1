"""Offline Wave 7 transport and evidence tests."""
from concurrent.futures import ThreadPoolExecutor
import gzip
import json
import threading
import time
import unittest
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import urlsplit

from tools.fill_sim.core import Book, Market, Spec
from tools.fill_sim.network import PublicClient
from tools.crossex_exec.baseline import BATCH_URLS
from tools.crossex_exec.fast_io import FastIO, LiteTransport, depth20_url
from tools.crossex_exec.market import MarketData
from tools.crossex_exec.policy import Instrument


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
                                                          errors=0, rate_limited=1, circuit_open=0))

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
    def test_reuse_and_reconnect(self, connect):
        conn, retry = MagicMock(), MagicMock()
        connect.side_effect = [conn, retry]
        conn.request.side_effect = [None, ConnectionResetError()]
        for obj in (conn, retry):
            response = obj.getresponse.return_value.__enter__.return_value
            response.status, response.headers = 200, {}
            response.read.return_value = b'ok'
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
        result = io.prepare([leg('binance'), leg('gate')], [leg('okx'), leg('bybit')],
                            ws_peer_books={'okx': (ws, 3.5)})
        self.assertFalse(result.errors)
        self.assertTrue(all(result.books))
        self.assertEqual(result.recv_wall, (NOW, NOW))
        self.assertTrue(all(result.recv_mono))
        self.assertEqual(result.peer_sources, {'okx': 'ws', 'bybit': 'rest'})
        self.assertEqual(result.peer_monos['okx'], 3.5)
        self.assertEqual(io.snapshot_metrics()['requests'], 3)
        ws.bids.clear()
        self.assertTrue(result.peer_books['okx'].bids)
        with self.assertRaises(TypeError):
            result.peer_sources['bybit'] = 'ws'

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

    def test_foreground_refresh_wins(self):
        inst = leg('binance')
        key = inst.market.key

        def change(url, timeout):
            with self.market._funding_lock:
                self.market._funding_versions[key] = 9
            return cold_response(url, timeout)

        io = self.make_io(change)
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
        accounts = Mock()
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


if __name__ == '__main__':
    unittest.main()
