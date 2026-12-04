"""Public observations are incrementally persisted without losing invalidations."""
import json
import sqlite3
import unittest
from contextlib import closing
from copy import deepcopy
from unittest.mock import patch

import pytest
from tools.crossex_exec.storage import Store
from tools.crossex_exec.baseline import Baseline
from test_exec import instrument, setUpModule, tearDownModule


class IncrementalTests(unittest.TestCase):
    def test_market_ticker_point_reads_match_full_projection(self):
        with Store(':memory:') as store:
            tickers = {f'binance|future|{base}USDT': dict(at=10, received_at=11, mid='2', volume='3',
                       volume_basis='base_times_low24h_lower_bound') for base in ('BTC', 'ETH')}
            store.set_meta('market_tickers', tickers)
            full = store.meta('market_tickers')
            first, second = full
            queries = []
            store.db.set_trace_callback(queries.append)
            self.assertEqual(store.market_tickers(set()), {})
            self.assertEqual(queries, [])
            for keys in ([first, first, 'absent'], [second, first], ['absent']):
                queries.clear()
                self.assertEqual(store.market_tickers(iter(keys)), {key: full[key] for key in keys if key in full})
                self.assertEqual(len(queries), 1)
                self.assertIn('WHERE market_key IN (', queries[0])
                self.assertEqual(queries[0].count(first), int(first in keys))

    def test_crash_before_wire_observation_keeps_recent_risk_window(self):
        from test_exec import intent
        from tools.crossex_exec.storage import matches_order
        with Store(':memory:') as store:
            row=dict(intent(),state='REJECTED',sent_persisted_ms=1000,filled='0',accounting_pending=False)
            store.save_order(row)
            self.assertEqual([o['cid'] for o in store.iter_orders(sent_since=1000)],[row['cid']])
            self.assertTrue(matches_order(row,sent_since=1000))
            self.assertFalse(matches_order(row,sent_since=1001))
            self.assertNotIn('sent_ms',store.order(row['cid']))
            row['sent_ms']=1100
            store.save_order(row)
            self.assertEqual(len(list(store.iter_orders(sent_since=1100))),1)
            self.assertTrue(matches_order(row,sent_since=1100))
            self.assertEqual(list(store.iter_orders(sent_since=1101)),[])

    def test_sample_window_uses_bucket_range_without_changing_exact_time_edges(self):
        with Store(':memory:') as store:
            key='BTC|binance|bitget'
            store.add_baseline_samples([(key,int(t//30),t,str(t)) for t in (29,30,60,91)],100)
            self.assertEqual(store.baseline_samples(key,30,90),[(30,'30'),(60,'60')])
            queries=[]
            store.db.set_trace_callback(queries.append)
            self.assertEqual(store.baseline_samples(key,31,91),[(60,'60'),(91,'91')])
            query=next(q for q in queries if 'SELECT at,bps' in q)
            plan=' '.join(str(tuple(r)) for r in store.db.execute('EXPLAIN QUERY PLAN '+query))
            self.assertIn('bucket>?',plan)
            self.assertIn('bucket<?',plan)

    def test_identical_public_round_is_noop_and_removed_quotes_are_revoked(self):
        with Store(':memory:') as store:
            for key,value,smaller in (
                ('baseline_quotes',dict(at=100,mids={'binance':{'BTC':'100'},'bitget':{'BTC':'101'}}),
                 dict(at=101,mids={'binance':{'BTC':'100'}})),
                ('market_tickers',{'binance|future|BTCUSDT':dict(at=100,mid='100',volume='1000000'),
                                   'bitget|future|BTCUSDT':dict(at=100,mid='101',volume='1000000')},
                 {'binance|future|BTCUSDT':dict(at=101,mid='100',volume='1000000')})):
                with self.subTest(key=key):
                    store.set_meta(key,value)
                    changes=store.db.total_changes
                    store.set_meta(key,value)
                    self.assertEqual(store.db.total_changes,changes)
                    store.set_meta(key,smaller)
                    current=store.meta(key)
                    self.assertNotIn('bitget',current.get('mids',{}))
                    self.assertNotIn('bitget|future|BTCUSDT',current)
            self.assertEqual(store.db.execute("SELECT count(*) FROM meta WHERE key IN ('market_tickers','baseline_quotes')").fetchone()[0],0)

    def test_identical_baseline_state_writes_nothing_but_changed_age_revokes_ready(self):
        with Store(':memory:') as store:
            state=dict(key='BTC|binance|bitget',baseline_bps='0',mad_bps='0',count=400,
                       first_at=1,latest_at=12000,ready=True,blocked=False,checked_at=12000,at=12000)
            store.save_baseline_state(state)
            changes=store.db.total_changes
            store.save_baseline_state(state)
            self.assertEqual(store.db.total_changes,changes)
            store.save_baseline_state(dict(state,ready=False,at=12091))
            self.assertFalse(store.baseline_state(state['key'])['ready'])


def test_ticker_batches_share_one_read_snapshot(tmp_path):
    path = tmp_path / 'tickers.db'
    with Store(path) as store, closing(sqlite3.connect(path)) as writer:
        last = 'binance|future|BTCUSDT'
        store.set_meta('market_tickers', {last: dict(at=10, mid='2', volume='3')})
        batches = []

        def between_batches(sql):
            if 'WHERE market_key IN (' in sql:
                batches.append(sql)
                if len(batches) == 2:
                    with writer:
                        writer.execute('UPDATE market_tickers SET mid=? WHERE market_key=?', ('4', last))

        store.db.set_trace_callback(between_batches)
        missing = [str(number) for number in range(500)]
        assert store.market_tickers(missing + missing + [last])[last]['mid'] == '2'
        assert [batch.count(',') + 1 for batch in batches] == [500, 1]
        assert not store.db.in_transaction
        assert store.market_tickers([last])[last]['mid'] == '4'


def projection_inputs(stamp):
    instruments = {key: dict(instrument(exchange).dump(), tick=str(stamp), canonical_base='other')
                   for key, exchange in [('second', 'binance'), ('first', 'bitget')]}
    rules = [dict(symbol=symbol, details=[dict(value=stamp, rank=rank)])
             for rank, symbol in enumerate(('BTC', 'ETH', 'BTC'))]
    return {'mapping': dict(at=stamp, instruments=instruments), 'external_catalog': dict(at=stamp, rules=rules)}


def assert_projections(store, stamp):
    assert store.meta_at('mapping') == stamp
    mapping_at, instruments, by_base = store.mapping_snapshot()
    assert mapping_at == stamp
    assert list(instruments) == ['second', 'first']
    assert [inst.tick for inst in instruments.values()] == [str(stamp)] * 2
    assert by_base['BTC'] == tuple(instruments.values())
    catalog_at, by_symbol = store.external_catalog_index()
    assert catalog_at == stamp
    assert [row['details'][0] for row in by_symbol['BTC']] == [dict(value=stamp, rank=rank) for rank in (0, 2)]


def test_projection_versions_and_transaction_isolation(tmp_path):
    path = tmp_path / 'projection.db'
    with Store(path) as store, closing(sqlite3.connect(path)) as writer:
        def set_local(stamp):
            for key, value in projection_inputs(stamp).items():
                store.set_meta(key, value)

        def update_sql(connection, stamp):
            connection.executemany('UPDATE meta SET value=? WHERE key=?',
                                   [(json.dumps(value), key) for key, value in projection_inputs(stamp).items()])

        set_local(1)
        assert_projections(store, 1)
        with patch('tools.crossex_exec.storage.json.loads', side_effect=AssertionError('cache miss')), \
             patch('tools.crossex_exec.storage.Instrument.load', side_effect=AssertionError('instrument rebuilt')):
            assert_projections(store, 1)
        set_local(2)
        assert_projections(store, 2)
        with pytest.raises(RuntimeError):
            with store.transaction():
                set_local(3)
                assert_projections(store, 3)
                raise RuntimeError('rollback')
        assert not store._ro_cache
        assert_projections(store, 2)

        with writer:
            update_sql(writer, 4)
            assert_projections(store, 2)
        assert_projections(store, 4)

        store.db.execute('BEGIN')
        try:
            update_sql(store.db, 5)
            assert_projections(store, 5)
            update_sql(store.db, 6)
            assert_projections(store, 6)
        finally:
            store.db.rollback()
        with patch('tools.crossex_exec.storage.json.loads', side_effect=AssertionError('cache polluted')):
            assert_projections(store, 4)

        with store.transaction():
            update_sql(store.db, 7)
            assert_projections(store, 7)
        assert_projections(store, 7)
        with patch('tools.crossex_exec.storage.json.loads', side_effect=AssertionError('cache miss')):
            assert_projections(store, 7)

        store.db.execute('BEGIN')
        try:
            assert_projections(store, 7)
            with writer:
                for key, value in projection_inputs(8).items():
                    writer.execute('UPDATE meta SET value=? WHERE key=?', (json.dumps(dict(value, at=7)), key))
            assert_projections(store, 7)
        finally:
            store.db.rollback()
        assert store.meta_at('mapping') == 7
        mapping_at, instruments, by_base = store.mapping_snapshot()
        assert mapping_at == 7 and instruments['second'].tick == by_base['BTC'][0].tick == '8'
        catalog_at, by_symbol = store.external_catalog_index()
        assert catalog_at == 7 and by_symbol['BTC'][0]['details'][0]['value'] == 8


def test_projection_defaults_and_mutation_isolation():
    with Store(':memory:') as store:
        for non_dict in (False, True):
            if non_dict:
                store.set_meta('mapping', ['not a dict'])
                store.set_meta('external_catalog', 'invalid')
            assert store.meta_at('mapping') is None
            assert store.mapping_snapshot() == (None, {}, {})
            assert store.external_catalog_index() == (0, {})
        for key, value in projection_inputs(1).items():
            store.set_meta(key, dict(value, at={'nested': [1]}))
        stamp, instruments, by_base = store.mapping_snapshot()
        catalog_at, by_symbol = store.external_catalog_index()
        for mutable_stamp in (stamp, catalog_at, store.meta_at('mapping')):
            mutable_stamp['nested'].clear()
        for index in (instruments, by_base, by_symbol):
            with pytest.raises(TypeError):
                index['new'] = None
        instruments['second'].tick = 'bad'
        by_base['BTC'][0].symbol = 'bad'
        by_symbol['BTC'][0]['details'].clear()
        row = deepcopy(by_symbol['BTC'][0])
        row['details'][0]['value'] = 'bad'
        assert instruments['second'].tick == '1'
        assert by_base['BTC'][0].symbol != 'bad'
        assert by_symbol['BTC'][0]['details'] == [dict(value=1, rank=0)]
        assert store.meta_at('mapping') == store.mapping_snapshot()[0] == store.external_catalog_index()[0] == {'nested': [1]}


def test_external_catalog_index_handles_malformed_rules_and_fast_contains():
    with Store(':memory:') as store:
        store.set_meta('external_catalog', dict(at=100, rules=[
            dict(symbol=['unhashable'], tag='x'),
            dict(symbol={'nested': 1}, tag='y'),
            dict(symbol='OK', tag='dex1'),
        ]))
        at, by_symbol = store.external_catalog_index()
        assert at == 100 and 'OK' in by_symbol and len(by_symbol['OK']) == 1
        with patch('tools.crossex_exec.storage.deepcopy', side_effect=AssertionError('unexpected deepcopy')):
            assert 'OK' in by_symbol and 'MISSING' not in by_symbol
        for bad_rules in (None, 'not-a-list', ['not-a-dict']):
            store.set_meta('external_catalog', dict(at=200, rules=bad_rules))
            assert store.external_catalog_index() == (200, None)


def test_unrelated_writes_keep_meta_projection_cache_warm_while_target_updates_invalidate(tmp_path):
    db = tmp_path / 'exec.db'
    with Store(db) as store, sqlite3.connect(str(db), isolation_level=None) as other:
        for key, value in projection_inputs(10).items():
            store.set_meta(key, value)
        assert store.meta_at('mapping') == 10
        assert store.mapping_snapshot()[0] == 10
        assert store.external_catalog_index()[0] == 10
        with patch('tools.crossex_exec.storage.json.loads', wraps=json.loads) as loads:
            with store.transaction():
                store.event('RECONCILE', {'ok': True})
                store.set_meta('account_snapshot', {'at': 11})
                store.set_meta('market_tickers', {'binance|future|BTCUSDT': {'mid': '1', 'volume': '1', 'at': 11}})
            other.execute("INSERT INTO events(at, cid, kind, value) VALUES (11, NULL, 'RECONCILE', '{}')")
            other.execute("INSERT INTO meta VALUES ('other_key', '1') ON CONFLICT(key) DO UPDATE SET value=excluded.value")
            assert store.meta_at('mapping') == 10
            assert store.mapping_snapshot()[0] == 10
            assert store.external_catalog_index()[0] == 10
            assert loads.call_count == 0
        other.execute("UPDATE meta SET value=? WHERE key='mapping'", (json.dumps(projection_inputs(20)['mapping']),))
        assert store.meta_at('mapping') == 20
        assert store.mapping_snapshot()[0] == 20
        other.execute("DELETE FROM meta WHERE key='mapping'")
        assert store.meta_at('mapping') is None
        assert store.mapping_snapshot() == (None, {}, {})
