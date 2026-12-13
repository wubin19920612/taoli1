"""Wave 5 baseline storage, lossless cold cache compression, clustered pruning, and inflight lifecycle tests."""
from array import array
from decimal import Decimal
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from tools.crossex_exec.baseline import (
    BASELINE_SAMPLE_RETENTION_SECONDS,
    Baseline,
    SAMPLE_SECONDS,
    WINDOW_SECONDS,
    pair_key,
)
from tools.crossex_exec.baseline_cache import (
    WindowCache,
    _pack_cold_window,
    _unpack_cold_window,
)
from tools.crossex_exec.storage import (
    Store,
    _effective_sample_retention_seconds,
    _prune_cluster_seconds,
)


NOW = 1797120000.0


class TestWave5LosslessCacheCompression(unittest.TestCase):
    def test_pack_unpack_bit_exact_and_charge_reduction(self):
        stamps = array('d', (NOW - (680 - i) * 30.0 + (i % 7) * 0.013 for i in range(680)))
        vals = [
            f'{(Decimal(100000 + (i * 17) % 97) / Decimal(100000) - 1) * 10000}'
            if i % 5 != 0 else ('12.50' if i % 10 == 0 else '-0.00')
            for i in range(680)
        ]
        with patch.dict(os.environ, {'CROSSEX_OPTW_BASELINE_CACHE_COMPRESS': '1'}):
            cache = WindowCache(budget=64 * 1024 * 1024)
            key_cold = pair_key('BTC', 'binance', 'okx')
            key_hot = pair_key('ETH', 'binance', 'okx')
            cache.pin_hot_keys([key_hot])

            stats = dict(baseline_bps='1.25', mad_bps='0.5', count=680,
                         first_at=stamps[0], latest_at=stamps[-1])
            rev = (680, 0, None)
            tok_cold = cache.put_columns(key_cold, NOW - WINDOW_SECONDS, NOW, rev, stamps, vals, stats, no_future=True)
            tok_hot = cache.put_columns(key_hot, NOW - WINDOW_SECONDS, NOW, rev, stamps, vals, stats, no_future=True)

            self.assertIsNotNone(tok_cold)
            self.assertIsNotNone(tok_hot)
            raw_cold = cache.entries[key_cold]
            raw_hot = cache.entries[key_hot]
            self.assertTrue(bool(raw_cold.compressed))
            self.assertEqual(raw_cold.payload, b'')
            self.assertEqual(raw_hot.compressed, b'')
            self.assertTrue(bool(raw_hot.payload))
            self.assertLess(raw_cold.charge, raw_hot.charge * 0.65)
            self.assertEqual(cache.bytes, sum(e.charge for e in cache.entries.values()))

            mat_cold = cache.get(key_cold)
            mat_hot = cache.get(key_hot)
            self.assertEqual(mat_cold.compressed, b'')
            self.assertEqual(mat_cold.payload, mat_hot.payload)
            self.assertEqual(mat_cold.stamps_bytes, mat_hot.stamps_bytes)
            self.assertEqual(mat_cold.offsets_bytes, mat_hot.offsets_bytes)
            self.assertEqual(mat_cold.order_bytes, mat_hot.order_bytes)
            self.assertEqual(mat_cold.columns(), mat_hot.columns())

            # touch and put_reversed work transparently with token on compressed cold entry
            cache.touch(key_cold, NOW - WINDOW_SECONDS + 30.0, NOW + 30.0, rev,
                        payload=mat_cold.payload, stamps_bytes=mat_cold.stamps_bytes,
                        no_future=True, token=mat_cold.token)
            self.assertEqual(cache.entries[key_cold].until, NOW + 30.0)
            # Wrong token must not update
            cache.touch(key_cold, NOW - WINDOW_SECONDS + 60.0, NOW + 60.0, rev,
                        payload=mat_cold.payload, stamps_bytes=mat_cold.stamps_bytes,
                        no_future=True, token=object())
            self.assertEqual(cache.entries[key_cold].until, NOW + 30.0)

            cache.put_reversed(key_cold, rev, mat_cold.context,
                               {'baseline_bps': '-1.25', 'mad_bps': '0.5'},
                               payload=tok_cold, token=mat_cold.token)
            self.assertEqual(cache.get(key_cold).reversed_stats, {'baseline_bps': '-1.25', 'mad_bps': '0.5'})

    def test_cold_to_hot_promotion_cas_and_stale_reclamation(self):
        stamps = array('d', (NOW - (120 - i) * 30.0 for i in range(120)))
        vals = [f'{(Decimal(100000 + i) / Decimal(100000) - 1) * 10000}' for i in range(120)]
        stats = dict(baseline_bps='1.0', mad_bps='0.2', count=120,
                     first_at=stamps[0], latest_at=stamps[-1])
        rev = (120, 0, None)
        with patch.dict(os.environ, {'CROSSEX_OPTW_BASELINE_CACHE_COMPRESS': '1'}):
            cache = WindowCache(budget=22000)
            k1 = pair_key('SOL', 'binance', 'gate')
            k2 = pair_key('DOGE', 'binance', 'gate')
            cache.put_columns(k1, NOW - WINDOW_SECONDS, NOW, rev, stamps, vals, stats, no_future=True)
            self.assertTrue(bool(cache.entries[k1].compressed))
            snap1 = cache.get(k1)

            # Promote k1 to hot and CAS-update via expected_entry: must materialize uncompressed
            cache.pin_hot_keys([k1])
            cache.put_columns(k1, NOW - WINDOW_SECONDS, NOW + 30.0, (121, 0, None), stamps, vals, stats,
                              no_future=True, expected_entry=snap1)
            self.assertEqual(cache.entries[k1].compressed, b'')
            self.assertEqual(cache.entries[k1].until, NOW + 30.0)

            # Stale CAS with old snap1 must NOT overwrite
            cache.put_columns(k1, NOW - WINDOW_SECONDS, NOW + 60.0, (122, 0, None), stamps, vals, stats,
                              no_future=True, expected_entry=snap1)
            self.assertEqual(cache.entries[k1].until, NOW + 30.0)

            # Fill budget with cold key and close admit_new, then reclaim stale cold entry
            cache.pin_hot_keys([])
            cache.put_columns(k2, NOW - WINDOW_SECONDS, NOW, rev, stamps, vals, stats, no_future=True)
            cache.admit_new = False
            cache.prune_stale_cold(NOW + 100.0)
            self.assertEqual(len(cache.entries), 0)
            self.assertEqual(cache.bytes, 0)
            self.assertTrue(cache.admit_new)


class TestWave5RetentionAndClusteredPrune(unittest.TestCase):
    def test_retention_and_cluster_env_parsers(self):
        self.assertEqual(BASELINE_SAMPLE_RETENTION_SECONDS, 36000)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CROSSEX_BASELINE_SAMPLE_RETENTION_SECONDS', None)
            os.environ.pop('CROSSEX_OPTW_BASELINE_PRUNE_CLUSTER_SECONDS', None)
            self.assertEqual(_effective_sample_retention_seconds(), 36000)
            self.assertEqual(_prune_cluster_seconds(36000), 0)

        with patch.dict(os.environ, {'CROSSEX_BASELINE_SAMPLE_RETENTION_SECONDS': '27000'}):
            self.assertEqual(_effective_sample_retention_seconds(), 27000)
        with patch.dict(os.environ, {'CROSSEX_BASELINE_SAMPLE_RETENTION_SECONDS': '0027000'}):
            self.assertEqual(_effective_sample_retention_seconds(), 27000)
        for bad in ('', 'abc', '20000', '999999', '9' * 20, '-100'):
            with patch.dict(os.environ, {'CROSSEX_BASELINE_SAMPLE_RETENTION_SECONDS': bad}):
                self.assertEqual(_effective_sample_retention_seconds(), 36000)

        # Monkeypatch on storage constant takes precedence over env var
        with patch.dict(os.environ, {'CROSSEX_BASELINE_SAMPLE_RETENTION_SECONDS': '27000'}):
            with patch('tools.crossex_exec.storage.BASELINE_SAMPLE_RETENTION_SECONDS', 21600):
                self.assertEqual(_effective_sample_retention_seconds(), 21600)

        # Cluster lag clamped safely so retention - cluster_lag >= WINDOW_SECONDS + 600
        with patch.dict(os.environ, {'CROSSEX_OPTW_BASELINE_PRUNE_CLUSTER_SECONDS': '300'}):
            self.assertEqual(_prune_cluster_seconds(27000), 300)
            self.assertEqual(_prune_cluster_seconds(22300), 100)
            self.assertEqual(_prune_cluster_seconds(21600), 0)
        for bad in ('', 'abc', '99999', '9' * 20):
            with patch.dict(os.environ, {'CROSSEX_OPTW_BASELINE_PRUNE_CLUSTER_SECONDS': bad}):
                self.assertEqual(_prune_cluster_seconds(27000), 0)

    def test_clustered_prune_defers_until_lag_then_deletes_pk_clusters_and_handles_misaligned(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'w5_prune.db')
            try:
                retention = 27000
                cutoff = NOW - retention
                k1 = pair_key('BTC', 'binance', 'okx')
                k2 = pair_key('ETH', 'binance', 'okx')
                k_bad = pair_key('XRP', 'binance', 'okx')

                rows = []
                # 5 rows between cutoff-240 and cutoff-120 (within cluster_lag=300, must NOT trigger delete yet)
                for i in range(5):
                    at = cutoff - 240.0 + i * 30.0
                    rows.append((k1, int(at // SAMPLE_SECONDS), at, '1.5'))
                # Keep fresh rows within 6h window so max_at > cutoff + WINDOW_SECONDS
                for k in (k1, k2, k_bad):
                    rows.append((k, int(NOW // SAMPLE_SECONDS), NOW, '2.0'))
                store.add_baseline_samples(rows, NOW, prune=False)

                env = {
                    'CROSSEX_BASELINE_SAMPLE_RETENTION_SECONDS': str(retention),
                    'CROSSEX_OPTW_BASELINE_PRUNE_CLUSTER_SECONDS': '300',
                }
                with patch.dict(os.environ, env):
                    # Nothing older than cutoff - 300 yet -> 0 deletes!
                    self.assertEqual(store.prune_expired_baseline_samples(NOW, max_rows=500, batch_size=64), 0)
                    self.assertEqual(store.db.execute('SELECT COUNT(*) FROM baseline_samples WHERE pair_key=?', (k1,)).fetchone()[0], 6)

                    # Now add 10 older rows for k1 & k2 crossing cutoff - 300, plus a misaligned bucket row for k_bad
                    old_rows = []
                    for i in range(10):
                        at = cutoff - 600.0 + i * 30.0
                        old_rows.append((k1, int(at // SAMPLE_SECONDS), at, '1.1'))
                        old_rows.append((k2, int(at // SAMPLE_SECONDS), at, '1.2'))
                    # Misaligned row: bucket far in future, but at < cutoff - 400
                    old_rows.append((k_bad, int((NOW + 3600) // SAMPLE_SECONDS), cutoff - 450.0, '9.9'))
                    store.add_baseline_samples(old_rows, NOW, prune=False)

                    # Verify query plans use expected indexes
                    p1 = [tuple(r) for r in store.db.execute(
                        'EXPLAIN QUERY PLAN SELECT rowid, pair_key FROM baseline_samples '
                        'INDEXED BY baseline_samples_at WHERE at < ? ORDER BY at, rowid LIMIT 64',
                        (cutoff - 300.0,),
                    ).fetchall()]
                    self.assertTrue(any('baseline_samples_at' in str(r) for r in p1), p1)
                    p2 = [tuple(r) for r in store.db.execute(
                        'EXPLAIN QUERY PLAN SELECT rowid FROM baseline_samples '
                        'WHERE pair_key=? AND bucket<=? AND at<? LIMIT 64',
                        (k1, int(cutoff // SAMPLE_SECONDS), cutoff),
                    ).fetchall()]
                    self.assertTrue(any('sqlite_autoindex_baseline_samples' in str(r) or 'PRIMARY KEY' in str(r) for r in p2), p2)

                    # Prune with small batch_size=16: must cluster-delete all expired rows across multiple bounded txns
                    removed = store.prune_expired_baseline_samples(NOW, max_rows=200, batch_size=16)
                    # k1 had 15 expired (5 + 10), k2 had 10 expired, k_bad had 1 misaligned expired = 26 total
                    self.assertEqual(removed, 26)
                    self.assertEqual(store.db.execute('SELECT COUNT(*) FROM baseline_samples').fetchone()[0], 3)
                    self.assertEqual(store.meta('baseline_samples_pruned_before'), cutoff)
            finally:
                store.close()


class TestWave5InflightLifecycleAndDiagnostics(unittest.TestCase):
    def test_inflight_tokens_independent_and_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'w5_tok.db')
            try:
                bl = Baseline(store, clock=lambda: NOW)
                r1 = bl.acquire_inflight_round(NOW)
                r2 = bl.acquire_inflight_round(NOW)
                self.assertEqual(bl._inflight_round_at(), NOW)
                r1()
                r1()  # Idempotent second call must NOT remove r2
                self.assertEqual(bl._inflight_round_at(), NOW)
                r2()
                self.assertIsNone(bl._inflight_round_at())
            finally:
                store.close()

    def test_record_pipeline_releases_inflight_before_prune_and_not_on_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'w5_pipe.db')
            try:
                bl = Baseline(store, clock=lambda: NOW)
                mids = {'binance': {'BTC': '100'}, 'okx': {'BTC': '100.1'}}
                observed = {}
                orig_prune = store.prune_expired_baseline_samples
                orig_states = bl._record_key_states

                def spy_states(*args, **kwargs):
                    observed['inflight_during_states'] = bl._inflight_round_at()
                    return orig_states(*args, **kwargs)

                def spy_prune(*args, **kwargs):
                    observed['inflight_during_prune'] = bl._inflight_round_at()
                    return orig_prune(*args, **kwargs)

                published_calls = []
                with patch.object(bl, '_record_key_states', side_effect=spy_states), \
                     patch.object(store, 'prune_expired_baseline_samples', side_effect=spy_prune):
                    bl.record_pipeline(
                        mids, ('BTC',), NOW, (), NOW, set(),
                        active=lambda: True, quotes_valid=lambda: True,
                        on_v2_error=lambda e: None,
                        on_published=lambda: published_calls.append(bl._inflight_round_at()),
                    )

                self.assertEqual(observed['inflight_during_states'], NOW)
                self.assertIsNone(observed['inflight_during_prune'])
                self.assertEqual(published_calls, [None])
                self.assertIsNone(bl._inflight_round_at())

                # Diagnostics populated after first round
                diag = bl.diag_metrics()
                self.assertIn('cache_entries', diag)
                self.assertIn('cache_compressed', diag)
                self.assertIn('cache_bytes', diag)
                self.assertIn('cache_admit_new', diag)
                self.assertGreaterEqual(diag.get('fs_no_entry', 0), 1)

                # On exception during states, on_published must NOT fire and inflight must release
                err_published = []
                with patch.object(bl, '_record_key_states', side_effect=RuntimeError('boom')):
                    with self.assertRaises(RuntimeError):
                        bl.record_pipeline(
                            mids, ('BTC',), NOW + 30.0, (), NOW + 30.0, set(),
                            active=lambda: True, quotes_valid=lambda: True,
                            on_v2_error=lambda e: None,
                            on_published=lambda: err_published.append(True),
                        )
                self.assertEqual(err_published, [])
                self.assertIsNone(bl._inflight_round_at())
            finally:
                store.close()

    def test_engine_refresh_baseline_round_releases_outer_inflight_and_notifies_hub(self):
        from tools.crossex_exec.engine import Engine
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'w5_eng.db')
            try:
                bl = Baseline(store, clock=lambda: NOW)
                eng = Engine.__new__(Engine)
                eng.store = store
                eng.baseline = bl
                eng.bases = ('BTC',)
                eng.clock = lambda: NOW
                eng._closed = False
                eng._last_history_prune = NOW
                eng.settings = MagicMock()
                eng.settings.read.return_value = {'values': {'sampling_min_quote_volume_usd': 0}}
                eng.market = MagicMock()
                eng.market.sample_quotes.return_value = ({'binance': {'BTC': '100'}, 'okx': {'BTC': '100.1'}}, ('BTC',))
                eng._capture_v2_observations = lambda started: ((), started)
                eng._native_baseline_writer = lambda: True
                eng._sync_baseline_hot_keys = lambda started: set()
                eng._baseline_v2_error = lambda err: None
                eng.refresh_pair_floors = MagicMock()
                hub_events = []
                eng.ws_books = MagicMock()
                eng.ws_books.bus.hub.notify.side_effect = hub_events.append

                observed = {}
                orig_prune = store.prune_expired_baseline_samples

                def spy_prune(*args, **kwargs):
                    observed['inflight_during_prune'] = bl._inflight_round_at()
                    observed['hub_before_prune'] = list(hub_events)
                    return orig_prune(*args, **kwargs)

                with patch.object(store, 'prune_expired_baseline_samples', side_effect=spy_prune):
                    eng._refresh_baseline_round()

                self.assertIsNone(observed['inflight_during_prune'])
                self.assertIn('floor_refresh', observed['hub_before_prune'])
                self.assertIsNone(bl._inflight_round_at())

                # Verify **kwargs wrappers on _persist_baseline_round still receive on_published.
                hub_events.clear()
                observed.clear()
                orig_persist = eng._persist_baseline_round
                eng._persist_baseline_round = lambda *a, **kw: orig_persist(*a, **kw)
                with patch.object(store, 'prune_expired_baseline_samples', side_effect=spy_prune):
                    eng._refresh_baseline_round()
                self.assertIsNone(observed['inflight_during_prune'])
                self.assertIn('floor_refresh', observed['hub_before_prune'])
            finally:
                store.close()

    def test_on_published_error_does_not_wipe_committed_quotes_or_skip_prune(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'w5_onpub_err.db')
            try:
                bl = Baseline(store, clock=lambda: NOW)
                mids = {'binance': {'BTC': '100'}, 'okx': {'BTC': '100.1'}}
                pruned = []
                orig_prune = store.prune_expired_baseline_samples

                def spy_prune(*args, **kwargs):
                    pruned.append(True)
                    return orig_prune(*args, **kwargs)

                with patch.object(store, 'prune_expired_baseline_samples', side_effect=spy_prune):
                    bl.record_pipeline(
                        mids, ('BTC',), NOW, (), NOW, set(),
                        active=lambda: True, quotes_valid=lambda: True,
                        on_v2_error=lambda e: None,
                        on_published=lambda: (_ for _ in ()).throw(RuntimeError('notify_fail')),
                    )

                self.assertEqual(store.meta('baseline_quotes')['mids'], mids)
                self.assertEqual(pruned, [True])
                self.assertEqual(bl.diag_metrics().get('on_published_error'), 1)
            finally:
                store.close()

    def test_clustered_prune_respects_sqlite_999_variable_cap_when_batch_size_exceeds_1000(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'w5_999.db')
            try:
                retention = 27000
                cutoff = NOW - retention
                k1 = pair_key('BTC', 'binance', 'okx')
                rows = [(k1, int((cutoff - 35000.0 + i * 30.0) // SAMPLE_SECONDS), cutoff - 35000.0 + i * 30.0, '1.0')
                        for i in range(1050)]
                rows.append((k1, int(NOW // SAMPLE_SECONDS), NOW, '2.0'))
                store.add_baseline_samples(rows, NOW, prune=False)
                env = {
                    'CROSSEX_BASELINE_SAMPLE_RETENTION_SECONDS': str(retention),
                    'CROSSEX_OPTW_BASELINE_PRUNE_CLUSTER_SECONDS': '300',
                }
                with patch.dict(os.environ, env):
                    removed = store.prune_expired_baseline_samples(NOW, max_rows=1200, batch_size=1200)
                self.assertEqual(removed, 1050)
                self.assertEqual(store.db.execute('SELECT COUNT(*) FROM baseline_samples').fetchone()[0], 1)
            finally:
                store.close()


if __name__ == '__main__':
    unittest.main()
