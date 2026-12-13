"""Windows/Ubuntu regression coverage for the three independent OptW switches."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from decimal import Inexact, Rounded, localcontext
from pathlib import Path
from types import SimpleNamespace
import os
import sqlite3
import struct
import tempfile
import threading
import unittest
from unittest.mock import patch

from tools.crossex_exec.baseline import Baseline, WINDOW_SECONDS, pair_key, pair_key_v2
from tools.crossex_exec.storage import Store, path_lock
from tools.crossex_exec.stops import StopLocks


METRICS = 'CROSSEX_OPTW_LOCK_METRICS'
NOW = 120000
V1 = ('BTC', 'binance', 'bitget')
V2 = (*V1, 'BTCUSDT', 'BTCUSDT', 'USDT', 'USDT')
KEYS = (pair_key(*V1), pair_key_v2(*V2))


def sample(key, at, value):
    return key, int(at // 30), at, value


class StoreTests(unittest.TestCase):
    def open_store(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(Path(tmp.name) / 'exec.db')
        self.addCleanup(store.close)
        return store


class WindowTests(StoreTests):
    def test_legacy_bucket_bounds_match_cold_windows(self):
        key = KEYS[0]
        for batched in (False, True):
            for bucket, at, before, after in (
                    (4, 89, (0, 90), (0, 120)), (2, 95, (0, 90), (0, 120)),
                    (4, 89, (0, 120), (0, 90)), (2, 95, (0, 120), (90, 120))):
                with self.subTest(batched=batched, bucket=bucket, before=before, after=after):
                    store = self.open_store()
                    store.add_baseline_samples([sample(key, 30, '7'), (key, bucket, at, '81')], 120)

                    def window(bounds, previous=None):
                        if batched:
                            with store.baseline_reader() as reader, reader.snapshot():
                                result, = reader.iter_baseline_windows([key], *bounds, {key: previous})
                                return result[1:]
                        return store.baseline_window(key, *bounds, previous)

                    rev, _, old_rows = window(before)
                    entry = SimpleNamespace(since=before[0], until=before[1], revision=rev)
                    # A different consumer can certify a narrower window with the same right bound.
                    window((before[1], before[1]))
                    revision, incremental, rows = window(after, entry)
                    if incremental:
                        rows = [r for r in old_rows if after[0] <= r[0] <= after[1]] + rows
                    self.assertEqual((revision, rows), (rev, store.baseline_samples(key, *after)))

    def test_new_misaligned_delta_is_exact_but_cannot_certify_next_window(self):
        key = KEYS[0]
        for batched in (False, True):
            for until in (120, 240):
                with self.subTest(batched=batched, until=until):
                    store = self.open_store()
                    store.add_baseline_samples([sample(key, 60, '79')], 90)
                    rev, _, _ = store.baseline_window(key, 0, 90)
                    entry = SimpleNamespace(since=0, until=90, revision=rev)
                    store.add_baseline_samples([(key, 4, 95, '81')], until)
                    if batched:
                        with store.baseline_reader() as reader, reader.snapshot():
                            result, = reader.iter_baseline_windows([key], 0, until, {key: entry})
                            actual = result[1:]
                    else:
                        actual = store.baseline_window(key, 0, until, entry)
                    self.assertEqual(actual, (store.baseline_revision(key), True, [(95, '81')]))
                    self.assertEqual([(60, '79')] + actual[2], store.baseline_samples(key, 0, until))
                    self.assertNotIn((actual[0], until), store._no_future_after.get(key, {}))
                    previous = SimpleNamespace(since=0, until=until, revision=actual[0])
                    if batched:
                        with store.baseline_reader() as reader, reader.snapshot():
                            result, = reader.iter_baseline_windows([key], 0, 100, {key: previous})
                            following = result[1:]
                    else:
                        following = store.baseline_window(key, 0, 100, previous)
                    self.assertEqual(following, (actual[0], False, store.baseline_samples(key, 0, 100)))

    def test_legacy_bucket_crosses_structural_spread_threshold(self):
        store = self.open_store()
        key = KEYS[0]
        rows = [sample(key, NOW-21570+i*60, '77' if i < 180 else '81') for i in range(360)]
        store.add_baseline_samples([*rows, (key, NOW//30+1, NOW-1, '81')], NOW)
        now = NOW-570
        warm = Baseline(store, lambda: now)
        warm.require(*V1)
        now = NOW
        state = warm.require(*V1)
        self.assertEqual((state['count'], state['baseline_bps']), (360, '79'))
        now += 30
        with self.assertRaisesRegex(ValueError, '^structural_spread$'):
            warm.require(*V1)
        state = store.baseline_state(key)
        cold = Baseline(store, lambda: now)
        self.assertEqual((state['count'], state['baseline_bps']), (361, '81'))
        self.assertEqual(cold.status(*V1), state)
        with self.assertRaisesRegex(ValueError, '^structural_spread$'):
            cold.require(*V1)

    def test_changed_sample_hook_cannot_publish_window_or_admission_latch(self):
        key = KEYS[0]
        for incremental in (False, True):
            for reverse in (False, True):
                with self.subTest(incremental=incremental, reverse=reverse):
                    store = self.open_store()
                    warm = Baseline(store, lambda: NOW)
                    rows = [sample(key, NOW-10800+i*30, '100') for i in range(361)]
                    store.add_baseline_samples(rows[:1], NOW)
                    if incremental:
                        warm.status(*V1, now=NOW-10800)
                    store.add_baseline_samples(rows[1:], NOW)
                    previous = warm._cache.get(key)
                    native = store.baseline_samples
                    args = (V1[0], V1[2], V1[1]) if reverse else V1

                    def changed(*bounds):
                        return [(at, '1') for at, _ in native(*bounds)]

                    with patch.object(store, 'baseline_samples', side_effect=changed) as hook:
                        self.assertFalse(warm.require(*args)['blocked'])
                    hook.assert_called_once_with(key, NOW-(10800 if incremental else WINDOW_SECONDS), NOW)
                    self.assertEqual(warm._cache.get(key), previous)
                    with self.assertRaisesRegex(ValueError, '^structural_spread$'):
                        warm.require(*args)
                    cold = Baseline(store, lambda: NOW)
                    self.assertEqual(warm.status(*args), cold.status(*args))
                    with self.assertRaisesRegex(ValueError, '^structural_spread$'):
                        cold.require(*args)

    def test_passthrough_spy_keeps_incremental_revision_and_statistics(self):
        store = self.open_store()
        key = KEYS[0]
        warm = Baseline(store)
        store.add_baseline_samples([sample(key, NOW-i*30, '100') for i in range(361)], NOW)
        with patch.object(store, 'baseline_samples', wraps=store.baseline_samples) as spy:
            warm.status(*V1, now=NOW)
            spy.reset_mock()
            store.add_baseline_samples([sample(key, NOW+30, '99')], NOW+30)
            warm.status(*V1, now=NOW+30)
            spy.assert_called_once_with(key, NOW, NOW+30)
        with patch('tools.crossex_exec.baseline.median', side_effect=AssertionError('recomputed')):
            self.assertEqual(warm.status(*V1, now=NOW+30)['count'], 362)

    def test_tampered_reader_round_cannot_persist_an_admission_latch(self):
        store = self.open_store()
        key = KEYS[0]
        baseline = Baseline(store, lambda: NOW)
        store.add_baseline_samples([sample(key, NOW-i*30, '100') for i in range(361)], NOW)
        with store.baseline_reader() as reader:
            native = reader.baseline_samples

            def changed(*bounds):
                return [(at, '1') for at, _ in native(*bounds)]

            with patch.object(reader, 'baseline_samples', side_effect=changed):
                baseline._record_states(['BTC'], NOW, lambda: True, reader)
        self.assertIsNone(baseline._cache.get(key))
        self.assertEqual(store.baseline_state(key), {})
        with self.assertRaisesRegex(ValueError, '^structural_spread$'):
            baseline.require(*V1)

    def test_backfill_with_preexisting_future_sample(self):
        for batched in (False, True):
            with self.subTest(batched=batched):
                store = self.open_store()
                key = KEYS[0]

                def window(until, previous=None):
                    if not batched:
                        return store.baseline_window(key, 0, until, previous)
                    with store.baseline_reader() as reader, reader.snapshot():
                        item, = reader.iter_baseline_windows([key], 0, until, {key: previous})
                        return item[1:]

                store.add_baseline_samples([sample(key, 60, '1'), sample(key, 120, '2')], 120)
                revision, inc, rows = window(90)
                self.assertEqual((inc, rows), (False, [(60, '1')]))
                store.add_baseline_samples([sample(key, 30, '3')], 120)
                entry = SimpleNamespace(since=0, until=90, revision=revision)
                self.assertEqual(window(120, entry), ((3, 0, None), False,
                                                     [(30, '3'), (60, '1'), (120, '2')]))
                store.add_baseline_samples([sample(key, 150, '4')], 150)
                entry = SimpleNamespace(since=0, until=120, revision=(3, 0, None))
                self.assertEqual(window(150, entry), ((4, 0, None), True, [(150, '4')]))

    def test_sample_hook_replaces_warm_window(self):
        store = self.open_store()
        key = KEYS[0]
        store.add_baseline_samples([sample(key, 60, '1')], 120)
        with store.review_read_cache():
            revision, _, _ = store.baseline_window(key, 0, 120)
            entry = SimpleNamespace(since=0, until=120, revision=revision)
            store.baseline_window(key, 0, 121, entry)
            reads = store._review_reads.copy()
            proofs = store._no_future_after.copy()
            with patch.object(store, 'baseline_samples', return_value=[(60, '20')]) as hook:
                # Hook disables 0-call shortcuts (calls baseline_samples on the narrow slice) and never mutates caches.
                self.assertEqual(store.baseline_window(key, 0, 121, entry),
                                 (revision, True, []))
            hook.assert_called_once_with(key, 120, 121)
            self.assertEqual(store._review_reads, reads)
            self.assertEqual(store._no_future_after, proofs)

    def test_verified_window_advance_uses_only_revision_select(self):
        store = self.open_store()
        key = KEYS[0]
        store.add_baseline_samples([sample(key, NOW, '1.00')], NOW)
        previous = SimpleNamespace(since=NOW-60, until=NOW, revision=store.baseline_revision(key))
        trace = []
        store.db.set_trace_callback(trace.append)
        self.assertEqual(store.baseline_window(key, NOW-59, NOW+1, previous), (previous.revision, True, []))
        self.assertTrue(any(f'AND at>{NOW} LIMIT 1' in q for q in trace), trace)
        previous.until += 1
        for until in (NOW+1, NOW+2):
            trace.clear()
            self.assertEqual(store.baseline_window(key, NOW-58, until, previous), (previous.revision, True, []))
            query, = trace
            self.assertIn('FROM baseline_revision WHERE pair_key=', query)

    def test_preexisting_future_sample_survives_quiet_advances(self):
        store = self.open_store()
        key = KEYS[0]
        store.add_baseline_samples([sample(key, NOW, '1'), sample(key, NOW+50, '2.000')], NOW)
        previous = SimpleNamespace(since=NOW-60, until=NOW, revision=store.baseline_revision(key))
        for step in (1, 49):
            self.assertEqual(store.baseline_window(key, NOW-60, NOW+step, previous), (previous.revision, True, []))
            self.assertNotIn(key, store._no_future_after)
            previous.until = NOW+step
        revision, incremental, rows = store.baseline_window(key, NOW-60, NOW+50, previous)
        visible = [(NOW, '1'), *rows] if incremental else rows
        self.assertEqual((revision, visible), (previous.revision, [(NOW, '1'), (NOW+50, '2.000')]))

    def test_external_insert_invalidates_no_future_proof(self):
        store = self.open_store()
        key = KEYS[0]
        previous = SimpleNamespace(since=NOW-60, until=NOW, revision=store.baseline_revision(key))
        store.baseline_window(key, NOW-59, NOW+1, previous)
        self.assertIn(key, store._no_future_after)
        previous.until += 1
        writer = sqlite3.connect(store._baseline_path, isolation_level=None)
        try:
            writer.execute('INSERT INTO baseline_samples VALUES (?,?,?,?)', sample(key, NOW+30, '1.2300'))
        finally:
            writer.close()
        self.assertEqual(store.baseline_window(key, NOW-30, NOW+30, previous),
                         ((1, 0, None), True, [(NOW+30, '1.2300')]))
        with self.assertRaisesRegex(RuntimeError, 'rollback'):
            with store.transaction():
                raise RuntimeError('rollback')
        self.assertFalse(store._no_future_after)

    def test_external_commit_between_revision_probe_and_snapshot(self):
        store = self.open_store()
        key = KEYS[0]
        previous = SimpleNamespace(since=NOW-60, until=NOW, revision=(0, 0, None))
        writer = sqlite3.connect(store._baseline_path, isolation_level=None)
        def insert_at_begin(sql):
            if sql == 'BEGIN':
                writer.execute('INSERT INTO baseline_samples VALUES (?,?,?,?)', sample(key, NOW+1, '3.000'))
        try:
            store.db.set_trace_callback(insert_at_begin)
            rev, inc, rows = store.baseline_window(key, NOW-59, NOW+1, previous)
            self.assertEqual((rev, rows), ((1, 0, None), [(NOW+1, '3.000')]))
            self.assertFalse(inc)
        finally:
            store.db.set_trace_callback(None)
            writer.close()

    def test_status_revision_recheck_discards_superseded_review_window(self):
        store = self.open_store()
        key = KEYS[0]
        writer = sqlite3.connect(store._baseline_path, isolation_level=None)
        try:
            with store.review_read_cache():
                self.assertEqual(store.baseline_window(key, NOW-60, NOW), ((0, 0, None), False, []))
                writer.execute('INSERT INTO baseline_samples VALUES (?,?,?,?)', sample(key, NOW, '1.2300'))
                self.assertEqual(store.baseline_revision(key), (1, 0, None))
                self.assertEqual(store.baseline_window(key, NOW-60, NOW), ((1, 0, None), False, [(NOW, '1.2300')]))
        finally:
            writer.close()

    def test_dense_sparse_and_disabled_windows(self):
        store = self.open_store()
        keys = [f'pair{i:03}' for i in range(325)]
        special = ['backfill', 'edited', 'future', 'upper', 'bucket', 'old-edit',
                   'rewind', 'boundary', 'quiet']
        requested = [*reversed(keys), *special, 'zero', 'new-empty', 'legacy', 'arrived']
        seed = [sample(k, 60, '1.00') for k in keys + special]
        store.add_baseline_samples([*seed, sample('old-edit', 0, '0'), sample(keys[1], 120, '1.2')], 130)
        entries = {k: SimpleNamespace(revision=store.baseline_revision(k), since=30,
                                      until=130 if i % 2 else 100)
                   for i, k in enumerate(keys + special)}
        entries['rewind'].since = 90
        entries['rewind'].until = 200
        entries['boundary'].until = 100
        # Establish prior no-future proofs for the initial windows (matching real round-1 reads).
        for k, entry in entries.items():
            store.baseline_window(k, entry.since, entry.until)
        rows = [sample(k, 150, '2.000') for k in keys]
        rows += [sample(keys[0], 120, '1.20'), sample('backfill', 90, '9'),
                 sample('future', 151, '151'), sample('upper', 150, '150'),
                 ('bucket', 6, 149, '6'), sample('old-edit', 150, '3'),
                 sample('boundary', 100, '4'), sample('legacy', 120, '6'),
                 sample('arrived', 150, '5')]
        store.add_baseline_samples(rows, 150)
        with store.transaction():
            store.db.execute("UPDATE baseline_samples SET bps='7.0' WHERE pair_key='edited'")
            store.db.execute("UPDATE baseline_samples SET bps='8' WHERE pair_key='old-edit' AND at=0")
            store.db.execute("DELETE FROM baseline_revision WHERE pair_key='legacy'")

        def read(since, until):
            zero = {'zero', 'arrived'}
            with store.baseline_reader() as reader:
                if hasattr(reader.db, 'setlimit'):
                    reader.db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 998)
                trace = []
                reader.db.set_trace_callback(trace.append)
                with reader.snapshot():
                    result = list(reader.iter_baseline_windows(requested, since, until, entries,
                                                               zero_verified=zero))
                reader.db.set_trace_callback(None)
                self.assertEqual([r[0] for r in result], requested)
                self.assertEqual(zero, {'zero', 'new-empty'})
                seeks = [q for q in trace if q.startswith('WITH req(')]
                for q in seeks:
                    plan = [r[3] for r in reader.db.execute('EXPLAIN QUERY PLAN ' + q)]
                    self.assertTrue(any('sqlite_autoindex_baseline_samples_1' in step
                                        and 'pair_key=? AND bucket>?' in step for step in plan), plan)
                    self.assertFalse(any('USE TEMP B-TREE' in step for step in plan), plan)
                scans = [q for q in trace if 'WHERE at>' in q]
                if since == 60:
                    self.assertEqual(len(scans), 1, scans)
                    sql, = scans
                    self.assertTrue(sql.startswith('SELECT pair_key, bucket, at, bps '), sql)
                    self.assertIn(' LIMIT ', sql)
                    plan = [r[3] for r in reader.db.execute('EXPLAIN QUERY PLAN ' + sql)]
                    self.assertTrue(any('baseline_samples_at (at>? AND at<?)' in step for step in plan), plan)
                    self.assertFalse(any('USE TEMP B-TREE' in step for step in plan), plan)
                return result, seeks

        for dense in (False, True):
            if dense:
                store.add_baseline_samples([sample(f'noise{i}', 145, '0') for i in range(1000)], 150)
            for since, until in ((60, 150), (60, 149.999), (60, 151), (29, 99)):
                with self.subTest(dense=dense, since=since, until=until):
                    result, seeks = read(since, until)
                    # 独立冷 SQL 对照：核对每个键增量/全量还原后的完整窗口样本与原始表完全一致。
                    for key, _, inc, rows in result:
                        expected = store.baseline_samples(key, since, until)
                        if inc:
                            prev_rows = store.baseline_samples(key, entries[key].since, entries[key].until)
                            rebuilt = [(at, bps) for at, bps in prev_rows if at >= since] + list(rows)
                            self.assertEqual(rebuilt, expected)
                        else:
                            self.assertEqual(rows, expected)
                    if since == 60:
                        self.assertEqual(len(seeks), 2 if dense else 0)
                    if until == 150:
                        by_key = {key: (inc, rows) for key, _, inc, rows in result}
                        self.assertEqual(by_key[keys[0]], (True, [(120, '1.20'), (150, '2.000')]))
                        self.assertEqual(by_key[keys[1]], (True, [(150, '2.000')]))
                        self.assertEqual(by_key['backfill'], (False, [(60, '1.00'), (90, '9')]))
                        self.assertEqual(by_key['edited'], (False, [(60, '7.0')]))
                        self.assertEqual(by_key['future'], (False, [(60, '1.00')]))
                        self.assertEqual(by_key['bucket'], (False, [(60, '1.00')]))
                        self.assertEqual(by_key['old-edit'], (True, [(150, '3')]))
                        self.assertEqual(by_key['boundary'], (False, [(60, '1.00'), (100, '4')]))
                        self.assertEqual(by_key['quiet'], (True, []))
                        self.assertEqual(by_key['legacy'], (False, [(120, '6')]))

    def test_writer_edit_between_dense_subqueries_stays_outside_snapshot(self):
        store = self.open_store()
        self.assertEqual(store.db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
        self.assertEqual(store.db.execute('PRAGMA synchronous').fetchone()[0], 2)
        keys = [f'key{i}' for i in range(301)]
        store.add_baseline_samples([sample(k, 60, '1') for k in keys], 60)
        entries = {k: SimpleNamespace(since=30, until=60, revision=(1, 0, None)) for k in keys}
        with store.baseline_reader() as warmup, warmup.snapshot():
            list(warmup.iter_baseline_windows(keys, 30, 60, {}))
        store.add_baseline_samples([sample(k, at, '2') for k in keys for at in (90, 120)], 120)
        with store.baseline_reader() as reader:
            queries = []

            def edit_on_second_seek(sql):
                if sql.startswith('WITH req('):
                    queries.append(sql)
                    if len(queries) == 2:
                        store.db.execute('UPDATE baseline_samples SET bps=? WHERE pair_key=? AND at=120',
                                         ('3', keys[-1]))

            reader.db.set_trace_callback(edit_on_second_seek)
            with reader.snapshot():
                rows = list(reader.iter_baseline_windows(keys, 30, 120, entries))
            self.assertEqual(len(queries), 2)
            self.assertEqual(rows[-1], (keys[-1], (3, 0, None), True, [(90, '2'), (120, '2')]))
            with reader.snapshot():
                updated, = reader.iter_baseline_windows(keys[-1:], 30, 120, entries)
            self.assertEqual(updated, (keys[-1], store.baseline_revision(keys[-1]), False,
                                       [(60, '1'), (90, '2'), (120, '3')]))


def table_bits(store):
    return [tuple(struct.pack('>d', v) if type(v) is float else v for v in row)
            for row in store.db.execute('SELECT * FROM baseline_state ORDER BY key')]


def record(baseline, version, at, *, quote=True):
    if version == 1:
        mids = {'binance': {'BTC': '100'}, 'bitget': {'BTC': '100.0123'}} if quote else {}
        baseline._record_round(mids, ['BTC'], at, lambda: True, lambda: True)
    else:
        baseline.record_v2([(*V2, '100', '100.0123', None)], now=at)


class StateTests(StoreTests):
    def test_replaced_state_encoder_validates_inside_writer(self):
        from tools.crossex_exec.public_store import PublicStore

        store = self.open_store()
        baseline = Baseline(store)
        key = KEYS[0]
        stats = dict(count=0, baseline_bps=None, mad_bps=None, first_at=None, latest_at=None)
        computed = [(key, stats, store.baseline_revision(key), None)]

        def reject(state):
            self.assertTrue(store.db.in_transaction)
            raise ValueError('replaced encoder')

        for target, replacement in ((PublicStore, staticmethod(reject)), (store, reject)):
            with self.subTest(target=target):
                with patch.object(target, '_baseline_state_row', replacement):
                    with self.assertRaisesRegex(ValueError, 'replaced encoder'):
                        baseline._save_round_states(computed, NOW, lambda: True)
                self.assertEqual(store.baseline_state(key), {})

    def test_round_latch_preserves_decimal_flags_and_traps(self):
        key = KEYS[0]
        stats = dict(baseline_bps='79.99991', mad_bps='0', count=361,
                     first_at=NOW - 10800, latest_at=NOW)

        def run(trimmed, elapsed, trap):
            store = self.open_store()
            store.save_baseline_state(dict(stats, key=key, ready=True, blocked=False,
                                           checked_at=NOW - elapsed, at=NOW - elapsed))
            baseline = Baseline(store)
            computed = [(key, stats, store.baseline_revision(key), None)]
            enc = store._baseline_state_row
            ctx_mgr = (nullcontext() if trimmed
                       else patch.object(store, '_baseline_state_row', lambda s: enc(s)))
            with ctx_mgr, localcontext() as ctx:
                ctx.prec = 4
                ctx.traps[Inexact] = trap is Inexact
                ctx.traps[Rounded] = trap is Rounded
                ctx.clear_flags()
                if elapsed == 600 and trap:
                    with self.assertRaises(trap):
                        baseline._save_round_states(computed, NOW, lambda: True)
                else:
                    self.assertEqual(baseline._save_round_states(computed, NOW, lambda: True), [])
                self.assertEqual((ctx.flags[Inexact], ctx.flags[Rounded]), (elapsed == 600,) * 2)
                self.assertEqual((ctx.traps[Inexact], ctx.traps[Rounded]), (trap is Inexact, trap is Rounded))
                state = store.baseline_state(key)
                rechecked = elapsed == 600 and trap is None
                self.assertEqual(state['blocked'], rechecked)
                self.assertEqual(state['checked_at'], NOW if rechecked else NOW - elapsed)
                self.assertEqual(state['at'], NOW - elapsed if elapsed == 600 and trap else NOW)
                return table_bits(store), ctx.flags.copy(), ctx.traps.copy()

        for elapsed in (1, 600):
            for trap in (None, Inexact, Rounded):
                with self.subTest(elapsed=elapsed, trap=trap):
                    self.assertEqual(run(True, elapsed, trap), run(False, elapsed, trap))

    def latch_rounds(self, trimmed):
        store = self.open_store()
        clock = NOW
        baseline = Baseline(store, lambda: clock)
        history = []
        store.add_baseline_samples([sample(key, NOW - n * 30, '80.0000') for key in KEYS
                                    for n in range(361)], NOW)

        def run(offset, *, quote=True, ready, blocked, checked):
            nonlocal clock
            clock = NOW + offset
            for version, key in enumerate(KEYS, 1):
                record(baseline, version, clock, quote=quote)
                state = store.baseline_state(key)
                self.assertEqual((state['ready'], state['blocked'], state['checked_at'], state['at']),
                                 (ready, blocked, NOW + checked, clock))
            history.append(table_bits(store))

        enc = store._baseline_state_row
        ctx_mgr = (nullcontext() if trimmed
                   else patch.object(store, '_baseline_state_row', lambda s: enc(s)))
        with ctx_mgr:
            run(0, ready=True, blocked=True, checked=0)
            with store.transaction():
                store.db.execute("UPDATE baseline_samples SET bps='1.23000'")
            run(599, ready=True, blocked=True, checked=0)
            run(600, ready=True, blocked=False, checked=600)
            self.assertEqual(store.baseline_state(KEYS[1])['baseline_bps'], '1.23000')
            # A future sample already owns the V2 bucket, so record_v2 at 690
            # cannot refresh the last visible observation at 600.
            store.add_baseline_samples([sample(KEYS[1], NOW + 691, '0')], NOW + 691)
            run(690, quote=False, ready=True, blocked=False, checked=600)
            run(690.125, quote=False, ready=False, blocked=False, checked=600)
            for key in KEYS:
                store.save_baseline_state(dict(store.baseline_state(key), blocked=True))
            store.set_meta('baseline_samples_pruned_before', NOW + 631 - WINDOW_SECONDS)
            run(630, ready=False, blocked=True, checked=600)
        return history

    def test_round_states_preserve_latch_freshness_decimal_text_and_rollback(self):
        self.assertEqual(self.latch_rounds(True), self.latch_rounds(False))

    def racing_round(self, trimmed, version, newer):
        store = self.open_store()
        baseline = Baseline(store, lambda: NOW + 31)
        key = KEYS[version - 1]
        original = baseline._prepare_round_rows
        published = []

        def race(computed, now):
            prepared = original(computed, now)
            self.assertFalse(store.lock._is_owned())
            if newer:
                on_demand = Baseline(store)
                state = (on_demand.status(*V1, now=now + 30) if version == 1
                         else on_demand.status_v2(*V2, now=now + 30))
                published.append(state)
            else:
                store.add_baseline_samples([sample(key, now - 30, '10.0010')], now)
            return prepared

        enc = store._baseline_state_row
        ctx_mgr = (nullcontext() if trimmed
                   else patch.object(store, '_baseline_state_row', lambda s: enc(s)))
        with ctx_mgr, patch.object(baseline, '_prepare_round_rows', race):
            record(baseline, version, NOW)
        state = store.baseline_state(key)
        if newer:
            self.assertEqual(state, published[0])
        else:
            self.assertEqual((state['count'], state['first_at'], state['latest_at']),
                             (2, NOW - 30, NOW))
        return table_bits(store)

    def test_racing_revision_retries_and_newer_on_demand_state_survives(self):
        for version in (1, 2):
            for newer in (False, True):
                with self.subTest(version=version, newer=newer):
                    self.assertEqual(self.racing_round(True, version, newer),
                                     self.racing_round(False, version, newer))

    def test_row_validation_outside_writer_and_invalid_revision_fallback(self):
        store = self.open_store()
        baseline = Baseline(store)
        encoder = store._baseline_state_row
        positions = []

        def encode(state):
            positions.append((store.lock._is_owned(), store.db.in_transaction))
            return encoder(state)

        with patch.object(store, '_baseline_state_row', encode):
            record(baseline, 1, NOW)
            record(baseline, 2, NOW)
        # Replaced encoder always falls back to in-transaction encoding (#16).
        self.assertEqual(positions, [(True, True)] * 16)
        # With native encoder unhooked, lock-trim pre-encodes outside the writer lock/txn.
        prep_positions = []
        orig_prep = baseline._prepare_round_rows
        def spy_prep(*a, **kw):
            res = orig_prep(*a, **kw)
            prep_positions.append((store.lock._is_owned(), store.db.in_transaction, res is not None))
            return res
        with patch.object(baseline, '_prepare_round_rows', side_effect=spy_prep):
            record(baseline, 1, NOW)
        self.assertEqual(prep_positions, [(False, False, True)])
        key = KEYS[0]
        rev = store.baseline_revision(key)
        malformed = dict(baseline_bps='bad', mad_bps='0', count=1, first_at=NOW, latest_at=NOW)
        self.assertEqual(baseline._save_round_states([(key, malformed, (0, 0, None), None)],
                                                    NOW, lambda: True), [key])
        before = table_bits(store)
        with self.assertRaises(ValueError):
            baseline._save_round_states([(key, malformed, rev, None)], NOW, lambda: True)
        self.assertEqual(table_bits(store), before)


class ReviewReadTests(StoreTests):
    def test_each_warm_state_and_window_hit_only_checks_data_version(self):
        store = self.open_store()
        store.set_meta('state', 'RUNNING')
        with store.review_read_cache():
            rev, _ = store.meta_with_revision('state')
            store.baseline_window(KEYS[0], 0, 90)
        trace = []
        store.db.set_trace_callback(trace.append)
        with patch('tools.crossex_exec.storage.deepcopy', side_effect=AssertionError('unexpected copy')):
            for _ in range(200):
                trace.clear()
                with store.review_read_cache():
                    self.assertEqual(store.meta_with_revision('state'), (rev, 'RUNNING'))
                    self.assertEqual(store.meta_if_changed('state', rev), (rev, None, False))
                    self.assertEqual(store.baseline_window(KEYS[0], 0, 90), ((0, 0, None), False, []))
                self.assertEqual(trace, ['PRAGMA data_version'] * 4)

    def test_external_commit_visible_inside_one_review(self):
        store = self.open_store()
        key = KEYS[0]
        writer = sqlite3.connect(store._baseline_path)
        self.addCleanup(writer.close)
        for first_read in ('meta_with_revision', 'meta_if_changed', 'baseline_window'):
            with self.subTest(first_read=first_read):
                store.set_meta('state', 'RUNNING')
                store.db.execute('DELETE FROM baseline_samples WHERE pair_key=?', (key,))
                with store.review_read_cache():
                    old_rev, state = store.meta_with_revision('state')
                    self.assertEqual(state, 'RUNNING')
                    self.assertEqual(store.meta_if_changed('state', old_rev), (old_rev, None, False))
                    self.assertEqual(store.baseline_window(key, 0, 90)[2], [])
                    with writer:
                        writer.execute('UPDATE meta SET value=? WHERE key=?', ('"HALTING"', 'state'))
                        writer.execute('INSERT INTO baseline_samples VALUES (?,?,?,?)', sample(key, 60, '3'))
                    if first_read == 'baseline_window':
                        self.assertEqual(store.baseline_window(key, 0, 90)[2], [(60, '3')])
                    elif first_read == 'meta_if_changed':
                        self.assertEqual(store.meta_if_changed('state', old_rev)[1:], ('HALTING', True))
                    self.assertEqual(store.meta_with_revision('state')[1], 'HALTING')
                    self.assertEqual(store.meta_if_changed('state', old_rev)[1:], ('HALTING', True))
                    self.assertEqual(store.baseline_window(key, 0, 90)[2], [(60, '3')])

    def test_meta_projections_read_commits_directly_with_wrapped_meta(self):
        store = self.open_store()
        store.set_meta('mapping', {'at': 1})
        writer = sqlite3.connect(store._baseline_path, isolation_level=None)
        self.addCleanup(writer.close)
        with patch.object(store, 'meta', wraps=store.meta) as spy, store.review_read_cache():
            for stamp in (1, 2, 3):
                if stamp == 2:
                    writer.execute("UPDATE meta SET value=? WHERE key='mapping'", ('{"at":2}',))
                elif stamp == 3:
                    store.set_meta('mapping', {'at': 3})
                self.assertEqual(store.meta_at('mapping'), stamp)
                self.assertEqual(store.mapping_snapshot()[0], stamp)
            spy.assert_not_called()

    def test_committed_stop_lock_cleanup_waits_for_end_of_review(self):
        store = self.open_store()
        stops = StopLocks(store)
        stops.flush()
        def add_lock():
            with store.lock:
                store.db.execute('BEGIN')
                stops.add('repair_stopped', 'p1')
                store.db.execute('COMMIT')

        with ThreadPoolExecutor(1) as pool:
            pool.submit(add_lock).result(timeout=2)
        self.assertTrue(stops.has_uncommitted())
        trace = []
        store.db.set_trace_callback(trace.append)
        with store.review_read_cache():
            self.assertTrue(bool(stops))
            self.assertEqual(stops.reasons, {'repair_stopped': {'p1'}})
            self.assertTrue(stops.has_uncommitted())
            self.assertTrue(all(q.startswith(('SELECT', 'PRAGMA')) for q in trace), trace)
        self.assertEqual(store.db.execute('SELECT count(*) FROM temp._stop_lock_journal').fetchone()[0], 1)
        stops.flush()
        self.assertFalse(stops.has_uncommitted())
        self.assertEqual(store.db.execute('SELECT count(*) FROM temp._stop_lock_journal').fetchone()[0], 0)

    def test_nested_review_sql_budget_and_detached_results(self):
        store = self.open_store()
        store.set_meta('external_contracts', {'at': NOW, 'legs': []})
        store.pair({'id': 'p1', 'state': 'OPEN', 'legs': []})
        store.save_order({'cid': 'old', 'state': 'REJECTED', 'sent_persisted_ms': NOW-1})
        key = KEYS[0]
        store.add_baseline_samples([sample(key, NOW, '1.200')], NOW)
        trace = []
        store.db.set_trace_callback(trace.append)
        with store.review_read_cache():
            version, value, changed = store.meta_if_changed('external_contracts', None)
            self.assertTrue(changed)
            value['legs'].append('caller')
            store.pairs(active=True)[0]['legs'].append('caller')
            self.assertEqual(store.recent_rejections(NOW, []), (0, 0))
            nonterminal = ('SENT', 'ACK', 'UNKNOWN')
            self.assertEqual(list(store.iter_orders(states=nonterminal)), [])
            tables = store.orders_pairs_version()
            self.assertEqual(store.meta_at('external_contracts'), NOW)
            full = store.baseline_window(key, NOW-30, NOW)
            full[2].clear()
            self.assertGreaterEqual(trace.count('PRAGMA data_version'), 1)
            trace.clear()
            with store.review_read_cache():
                with patch('tools.crossex_exec.storage.deepcopy', side_effect=AssertionError('unexpected copy')):
                    self.assertEqual(store.meta_if_changed('external_contracts', version), (version, None, False))
                self.assertEqual(store.meta_with_revision('external_contracts')[1]['legs'], [])
                self.assertEqual(store.meta_at('external_contracts'), NOW)
                self.assertEqual(store.pairs(active=True)[0]['legs'], [])
                self.assertEqual(store.orders_version(), tables[0])
                self.assertEqual(store.orders_pairs_version(), tables)
                self.assertEqual(list(store.iter_orders(states=nonterminal)), [])
                self.assertEqual(store.recent_rejections(NOW+1, ()), (0, 0))
                self.assertEqual(store.baseline_window(key, NOW-30, NOW)[2], [(NOW, '1.200')])
                # Every cached hit checks only lightweight PRAGMA data_version (0 table queries).
                self.assertTrue(set(trace) <= {'PRAGMA data_version'}, trace)
            self.assertEqual(store.recent_rejections(NOW-1, ()), (1, 1))
            self.assertEqual(store.recent_rejections(NOW-1, ('old',)), (0, 0))

    def test_writes_invalidate_review_and_rollback_bypasses_cache(self):
        store = self.open_store()
        trace = []
        store.db.set_trace_callback(trace.append)
        with store.review_read_cache():
            self.assertEqual(store.meta_with_revision('test', 'default'), ((0, False), 'default'))
            store.db.execute("INSERT INTO meta VALUES ('test','1')")
            self.assertEqual(store.meta_if_changed('test', (0, False)), ((1, True), 1, True))
            self.assertFalse(store._review_cache_valid_locked())
        with store.review_read_cache():
            with ThreadPoolExecutor(1) as pool:
                self.assertFalse(pool.submit(store._review_cache_valid_locked).result(timeout=2))
                pool.submit(store.set_meta, 'test', 2).result(timeout=2)
            self.assertFalse(store._review_cache_valid_locked())
            self.assertEqual(store.meta_with_revision('test')[1], 2)
        with store.review_read_cache():
            self.assertEqual(store.pairs(active=True), [])
            with self.assertRaisesRegex(RuntimeError, 'rollback'):
                with store.transaction(), store.review_read_cache():
                    store.pair({'id': 'new', 'state': 'OPEN'})
                    store.save_order({'cid': 'new', 'state': 'REJECTED', 'sent_ms': NOW})
                    self.assertEqual(store.recent_rejections(NOW, ()), (1, 1))
                    self.assertEqual(store.meta_if_changed('test', (3, True)), (None, 2, True))
                    self.assertEqual([p['id'] for p in store.pairs(True)], ['new'])
                    raise RuntimeError('rollback')
            self.assertEqual(store.pairs(True), [])
            self.assertEqual(store.recent_rejections(NOW, ()), (0, 0))
        writer = sqlite3.connect(store._baseline_path, isolation_level=None)
        try:
            writer.execute("UPDATE meta SET value='3' WHERE key='test'")
        finally:
            writer.close()
        with store.review_read_cache():
            self.assertEqual(store.meta_with_revision('test')[1], 3)
        with patch.dict(os.environ, CROSSEX_OPTW_REVIEW_READ_CACHE='0'):
            trace.clear()
            with store.review_read_cache():
                self.assertFalse(store._review_cache_valid_locked())
                store.pairs(active=True)
                store.recent_rejections(NOW, ())
            self.assertNotIn('PRAGMA data_version', trace)
            self.assertTrue(any('max(rowid)' in q for q in trace))
            self.assertTrue(any('SELECT count(*)' in q for q in trace))
        with patch.object(store, 'meta', return_value='hook'):
            self.assertEqual(store.meta_if_changed('test', (3, True)), (None, 'hook', True))


class LockTests(StoreTests):
    def test_sampling_failures_preserve_native_lock_and_condition_recursion(self):
        def try_from_other_thread(lock):
            if not lock.acquire(False):
                return False
            lock.release()
            return True

        with patch.dict(os.environ, {METRICS: '1'}), ThreadPoolExecutor(1) as pool:
            # wait(0) splits a nested acquisition into two timed intervals.
            for tick in range(6):
                with self.subTest(tick=tick):
                    lock = path_lock(':memory:')
                    condition = threading.Condition(lock)
                    ticks = [0.] * 6
                    ticks[tick] = RuntimeError('clock unavailable')
                    with patch('tools.crossex_exec.storage.time') as clock:
                        clock.monotonic.side_effect = ticks
                        with lock:
                            with condition:
                                self.assertFalse(condition.wait(timeout=0))
                            self.assertTrue(lock._is_owned())
                    self.assertEqual(len(lock.samples()), 1)
                    self.assertTrue(pool.submit(try_from_other_thread, lock).result(timeout=2))
            with patch.object(lock, '_samples') as samples:
                samples.append.side_effect = RuntimeError('sample unavailable')
                with condition:
                    self.assertFalse(condition.wait(timeout=0))
                self.assertEqual(samples.append.call_count, 2)
            self.assertTrue(pool.submit(try_from_other_thread, lock).result(timeout=2))

    def test_contention_records_only_completed_outer_acquisitions(self):
        with patch.dict(os.environ, {METRICS: '1'}):
            store = self.open_store()
            # Store initialization has a real transaction. Start with a fresh lock.
            store.lock = path_lock(':memory:')
        trace = []
        store.db.set_trace_callback(trace.append)
        empty = dict(count=0, p50_ms=0., p95_ms=0., p99_ms=0., max_ms=0.)
        self.assertEqual(store.lock_metrics(), dict(wait_ms=empty, hold_ms=empty))
        lock = store.lock
        waiting = threading.Event()
        owner = threading.get_ident()
        clock = [0.]

        def monotonic():
            now = clock[0]
            if threading.get_ident() != owner:
                waiting.set()
            return now

        def contend():
            with lock:
                self.assertTrue(lock._is_owned())
                clock[0] = 2.5

        with ThreadPoolExecutor(1) as pool, patch('tools.crossex_exec.storage.time.monotonic', monotonic):
            with lock as acquired:
                self.assertIs(acquired, True)
                with self.assertRaisesRegex(ValueError, 'nested'):
                    with lock:
                        raise ValueError('nested')
                self.assertTrue(lock.acquire(blocking=False))
                lock.release()
                clock[0] = 1.
                future = pool.submit(contend)
                self.assertTrue(waiting.wait(2))
                self.assertEqual(store.lock_metrics()['hold_ms']['count'], 0)
                clock[0] = 2.
            future.result(timeout=2)
        self.assertEqual(store.lock_metrics(), {
            'wait_ms': dict(count=2, p50_ms=0., p95_ms=1000., p99_ms=1000., max_ms=1000.),
            'hold_ms': dict(count=2, p50_ms=500., p95_ms=2000., p99_ms=2000., max_ms=2000.)})
        with self.assertRaises(RuntimeError):
            lock.release()
        for _ in range(300):
            with lock:
                pass
        self.assertEqual(store.lock_metrics()['wait_ms']['count'], 256)
        self.assertEqual(trace, [])

    def test_condition_and_disabled_native_lock_share_path_exclusion(self):
        with patch.dict(os.environ, {METRICS: '1'}):
            store = self.open_store()
            lock = store.lock
            self.assertIs(lock, path_lock(store._baseline_path))
        condition = threading.Condition(lock)
        before = store.lock_metrics()['hold_ms']['count']
        with lock, condition:
            self.assertFalse(condition.wait(timeout=0))
            self.assertTrue(lock._is_owned())
        self.assertEqual(store.lock_metrics()['hold_ms']['count'], before + 2)

        with patch.dict(os.environ, {METRICS: '0'}):
            disabled = self.open_store()
            native = path_lock(store._baseline_path)
            self.assertIs(type(disabled.lock), type(threading.RLock()))
            self.assertIs(type(native), type(threading.RLock()))
            with disabled.lock:
                self.assertEqual(disabled.lock_metrics()['hold_ms']['count'], 0)
            with ThreadPoolExecutor(1) as pool, native:
                self.assertFalse(pool.submit(lock.acquire, False).result(timeout=2))
            self.assertEqual(store.lock_metrics()['wait_ms']['count'], before + 2)


class AdjacentReviewTests(StoreTests):
    def test_warm_review_only_checks_data_version(self):
        store = self.open_store()
        key = KEYS[0]
        store.set_meta('pair_cooldowns', {'at': NOW})
        store.pair({'id': 'p1', 'state': 'OPEN'})
        store.add_baseline_samples([sample(key, NOW, '1.20')], NOW)
        trace = []
        store.db.set_trace_callback(trace.append)

        for warm in (False, True):
            trace.clear()
            with store.review_read_cache():
                version, value = store.meta_with_revision('pair_cooldowns')
                self.assertEqual(value, {'at': NOW})
                self.assertEqual(store.meta_if_changed('pair_cooldowns', version), (version, None, False))
                self.assertEqual(store.meta_at('pair_cooldowns'), NOW)
                self.assertEqual([p['id'] for p in store.pairs(active=True)], ['p1'])
                self.assertEqual(store.orders_pairs_version(), (0, 1))
                revision, incremental, rows = store.baseline_window(key, NOW-60, NOW)
                self.assertEqual((revision, incremental, rows), ((1, 0, None), False, [(NOW, '1.20')]))
                if warm:
                    # Different bounds force the revision fast path, even on a window-cache miss.
                    previous = SimpleNamespace(since=NOW-60, until=NOW, revision=revision)
                    self.assertEqual(store.baseline_window(key, NOW-59, NOW, previous), (revision, True, []))
            if warm:
                self.assertTrue(trace and set(trace) == {'PRAGMA data_version'}, trace)

    def test_raw_and_external_commits_between_reviews(self):
        store = self.open_store()
        key = KEYS[0]
        store.set_meta('stamp', {'at': 1})
        store.add_baseline_samples([sample(key, NOW, '1.20')], NOW)

        def check(stamp, known_rev, rows):
            with store.review_read_cache():
                version, value, changed = store.meta_if_changed('stamp', known_rev)
                self.assertTrue(changed)
                self.assertEqual(value, {'at': stamp})
                self.assertEqual(store.meta_at('stamp'), stamp)
                self.assertEqual(store.baseline_window(key, NOW-60, NOW+30),
                                 ((len(rows), 0, None), False, rows))
                return version

        initial = [(NOW, '1.20')]
        version = check(1, None, initial)
        update = 'UPDATE meta SET value=? WHERE key=?'
        store.db.execute(update, ('{"at":2}', 'stamp'))
        version = check(2, version, initial)
        writer = sqlite3.connect(store._baseline_path)
        try:
            with writer:
                writer.execute(update, ('{"at":3}', 'stamp'))
                writer.execute('INSERT INTO baseline_samples VALUES (?,?,?,?)', sample(key, NOW+30, '2.30'))
        finally:
            writer.close()
        check(3, version, [*initial, (NOW+30, '2.30')])

    def test_explicit_baseline_cache_budget(self):
        baseline = Baseline(self.open_store(), cache_budget=24*1024*1024)
        self.assertEqual(baseline._cache.budget, 24*1024*1024)

    def test_store_writers_discard_retained_reads_immediately(self):
        store = self.open_store()
        state = dict(key=KEYS[0], ready=False, blocked=False, baseline_bps=None, mad_bps=None,
                     count=0, first_at=None, latest_at=None, checked_at=None, at=NOW)

        def rollback():
            with self.assertRaisesRegex(ValueError, 'rollback'):
                with store.transaction():
                    raise ValueError('rollback')

        for name, write in (
            ('set_meta', lambda: store.set_meta('stamp', 1)),
            ('save_order', lambda: store.save_order({'cid': 'o', 'state': 'ACK'})),
            ('pair', lambda: store.pair({'id': 'p', 'state': 'OPEN'})),
            ('write_public', lambda: store.write_public('market_tickers', {})),
            ('save_baseline_state', lambda: store.save_baseline_state(state)),
            ('save_baseline_states', lambda: store.save_baseline_states([dict(state, at=NOW+1)])),
            ('add_baseline_samples', lambda: store.add_baseline_samples([sample(KEYS[0], NOW, '1')], NOW)),
            ('rollback', rollback),
            ('close', store.close),
        ):
            with self.subTest(writer=name):
                with store.review_read_cache():
                    store.meta_with_revision('stamp')
                self.assertTrue(store._review_reads)
                seq = store._local_write_seq
                write()
                self.assertGreater(store._local_write_seq, seq)
                self.assertEqual(store._review_reads, {})
                self.assertIsNone(store._review_reads_epoch)
