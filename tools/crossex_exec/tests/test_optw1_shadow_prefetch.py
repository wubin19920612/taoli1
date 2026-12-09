"""Shadow prefetch with a real coordinator, admission gates and in-memory journal."""
from collections import deque
from dataclasses import replace
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tools.crossex_exec import __main__ as cli
from tools.crossex_exec.accounts import FeeSnapshot
from tools.fill_sim.core import Book
from baseline_fixtures import seed_baseline
from test_engine import FakeAccounts, FakeMarket, trigger
from test_exec import setUpModule, tearDownModule
from test_phase3_direct_drive import feed
from test_round2 import settings as bitget_settings
import test_ws_books as wire


@pytest.fixture
def desk(tmp_path):
    calls = []
    delay = [0.]

    def read(kind, legs):
        calls.append((kind, tuple(i.market.key for i in legs), threading.current_thread()))
        if delay[0]:
            time.sleep(delay[0])

    class Market(FakeMarket):
        def opening_books(self, legs, *, timings, deadline=None):
            read('books', legs)
            return super().books(legs)

        def funding(self, legs, *, timeout=None):
            read('funding', legs)
            return super().funding(legs)

        def open_interest_payloads(self, legs, **kwargs):
            read('oi', legs)
            return super().open_interest_payloads(legs)

        def cached_turnovers(self, legs):
            return super().turnovers(legs)

        def turnovers(self, legs):
            read('turnovers', legs)
            return super().turnovers(legs)

    def request(method, path, *args, **kwargs):
        assert method == 'GET'
        if path.endswith('/settings'):
            read('settings', [])
            return bitget_settings()
        assert kwargs['deadline'] > time.monotonic()
        read('fee', [])
        if path.endswith('/fee-rate'):
            return dict(takerFeeRate='.0002', makerFeeRate='.0001')
        assert path.endswith('/fee')
        return [dict(exchange_type='BINANCE', future_taker_fee='.0002', special_fee_list=[])]

    market = Market()
    legs = list(market.mapping.values())
    http = SimpleNamespace(request=request)
    accounts = cli.Accounts(cli.CrossEx(http), cli.Bitget(http), risk_confirmed=True)
    accounts.leverages = {legs[0].symbol: '3'}
    accounts.prewarm_bitget_settings(legs[1].symbol)
    calls.clear()
    with cli.Store(':memory:') as store:
        engine = cli.Engine(store, market, accounts, stop_file=tmp_path / 'STOP',
                            config={'CROSSEX_PHASE3_MODE': '3', 'CROSSEX_RISK_SCOPE': 'dedicated_account'})
        try:
            engine.risk, engine.phase3_mode = 'RUN', 3
            engine.last_reconcile = now = engine.clock()
            snapshot = FakeAccounts(None, None, market).data
            engine.limits.initialize(snapshot)
            engine.account_cache.publish(snapshot)
            store.set_meta('mapping', dict(at=now))
            seed_baseline(store, now)
            engine.baseline.record(market.baseline_quotes(('BTC',)), ('BTC',))
            yield engine, legs, calls, delay
        finally:
            assert engine.close()


def skips(engine):
    return [json.loads(row['value'])['reason'] for row in engine.store.events() if row['kind'] == 'SKIP']


@pytest.mark.parametrize('enabled, mixed', [(True, False), (True, True), (False, False)])
def test_service_shadow_resumes_on_worker_wake(desk, monkeypatch, enabled, mixed):
    engine, legs, calls, delay = desk
    if not enabled:
        monkeypatch.setenv('CROSSEX_OPTW_SHADOW_PREFETCH', '0')
    if mixed:
        feed(engine, engine.market.books(legs))
        engine.ws_markets = {legs[1].market.key: legs[1]}
        engine.accounts.fee_snapshots[legs[1].market.key] = FeeSnapshot('.0002', engine.clock())
    coord = cli.Phase3Coordinator(engine, engine.store, {}, ())
    coord.ws = engine.ws_books or cli.WsBooks([])
    coord.refresh = lambda: None
    coord.dispatch = coord.urgent = lambda: False
    monkeypatch.setattr(engine, 'tick', lambda: None)
    poller = cli.ShadowPoller(None, coord.hub)
    row = trigger()
    poller.rows[row['id']] = row
    ingest = Mock(wraps=engine.ingest)
    monkeypatch.setattr(engine, 'ingest', ingest)
    snapshot = Mock(wraps=engine._ws_snapshot)
    monkeypatch.setattr(engine, '_ws_snapshot', snapshot)
    main_reads = []
    def observe(owner, name):
        original = getattr(owner, name)

        def checked(*args, **kwargs):
            if threading.current_thread() is threading.main_thread():
                main_reads.append(name)
            return original(*args, **kwargs)

        monkeypatch.setattr(owner, name, checked)

    observe(engine, 'fetch_opening_books')
    observe(cli.Accounts, 'fees')
    observe(engine.accounts.bitget, 'settings')
    wait_next = coord.hub.wait_next
    stopped = False
    wakes = []

    def wait(seq, timeout):
        nonlocal stopped
        if not wakes:
            # Finish the first slice with the original, still unclaimed row.
            assert not cli._trigger_exists(engine.store, row['id'])[0]
            seq, kinds = wait_next(seq, 2.)
            assert 'shadow' in kinds
            if mixed:
                inst = legs[1]
                shard, _ = coord.ws._index[inst.market.key]
                book, = engine.market.books([inst])
                now = engine.clock()
                wire.deliver(shard.active, wire.snapshot(inst, int(now * 1000), book.bids, book.asks), at=now)
            wakes.append(kinds)
            return seq, kinds
        stopped = True
        return seq, set()

    coord.hub.wait_next = wait
    delay[0] = .15 if enabled else 0
    try:
        coord.run(poller, False, lambda: stopped)
        assert len(coord._timings['shadow_ms']) == 2
        assert coord._timings['shadow_ms'][0] < 10
        assert not skips(engine), [row['value'] for row in engine.store.events() if row['kind'] == 'SKIP']
        assert len(engine.store.all_orders()) == 2, engine.store.events()[-3:]
        assert engine.store.pairs()[0]['state'] == 'SHADOW'
        main = threading.current_thread()
        if enabled:
            ingest.assert_called_once_with(row, nonblocking_shadow=True)
            assert main_reads == []
            assert all(thread is not main for _, _, thread in calls)
            assert {kind for kind, _, _ in calls} == {'fee', 'funding', 'oi', 'books'}
            assert [keys for kind, keys, _ in calls if kind == 'books'] == [
                tuple(i.market.key for i in (legs[:1] if mixed else legs))]
            if mixed:
                assert any(call.args[0] == legs[1:] and call.kwargs.get('build_books', True)
                           for call in snapshot.call_args_list)
            metrics = coord.metrics()['shadow_prefetch']
            assert metrics['counts'] == dict(deferred=1, ready=1)
            assert metrics['e2e_ms']['count'] == 1 and metrics['e2e_ms']['max'] >= 150
        else:
            ingest.assert_called_once_with(row)
            assert ('books', tuple(i.market.key for i in legs), main) in calls
            assert 'shadow_prefetch' not in coord.metrics()
    finally:
        assert coord.stop()


def test_single_use_and_missing_book_never_enters_watch(desk):
    engine, legs, calls, _ = desk
    engine.settings.update(dict(watch_window_seconds=12), source='admin_api')
    assert engine.prefetch_cold_instruments(legs, include_books=True)
    assert engine.cold_shadow_prefetch_spec(trigger(), include_books=True) is None
    calls.clear()
    assert engine.ingest(trigger('first'), nonblocking_shadow=True)['state'] == 'SHADOW'
    assert engine.cold_shadow_prefetch_spec(trigger(), include_books=True) is not None
    engine.ingest(trigger('next'), nonblocking_shadow=True)
    assert skips(engine) == ['book_stale']
    assert not calls and not engine._watch and not engine.step_watch()


@pytest.mark.parametrize('missing, reason', [('fee', 'actual_fee_missing_or_stale'),
                         ('funding', 'funding_unavailable'), ('oi', 'oi_missing'),
                         ('settings', 'leverage_set_skipped')])
def test_review_cache_misses_fail_closed(desk, missing, reason):
    engine, legs, calls, _ = desk
    assert engine.prefetch_cold_instruments(legs, include_books=True)
    calls.clear()
    if missing == 'fee':
        engine.accounts.fee_snapshots.clear()
    elif missing == 'funding':
        engine._funding_review_cache.clear()
    elif missing == 'oi':
        engine._oi_payload_cache.clear()
    else:
        engine.accounts._bitget_settings_cache = None
    engine.ingest(trigger(), nonblocking_shadow=True)
    assert skips(engine) == [reason]
    assert not calls and not engine.store.all_orders()


@pytest.mark.parametrize('change', ['wall_back', 'wall_expired', 'mono_back', 'mono_expired', 'contract', 'generation'])
def test_exact_identity_and_both_clocks(desk, change):
    engine, legs, _, _ = desk
    assert engine.prefetch_cold_instruments(legs, monotonic=lambda: 10., include_books=True)
    # Anchor the boundary to the actual transfer completion.
    _, _, _, attempt = next(iter(engine._cold_books_cache.values()))
    wall = attempt[3]
    assert engine._has_fresh_cold_books(legs, wall + 1., 11.)
    if change == 'contract':
        legs = [replace(legs[0], tick='.02'), legs[1]]
    elif change == 'generation':
        engine.cold_generation += 1
    now = {'wall_back': wall - .01, 'wall_expired': wall + 1.01}.get(change, wall)
    mono = {'mono_back': 9.99, 'mono_expired': 11.01}.get(change, 10.)
    assert not engine._has_fresh_cold_books(legs, now, mono)
    assert engine._take_cold_books(legs, now, mono) is None
    assert not engine._cold_books_cache


def test_busy_and_deadline_slices_use_original_unclaimed_rows(desk, monkeypatch):
    engine, legs, calls, _ = desk
    engine.settings.update(dict(watch_window_seconds=12), source='admin_api')
    assert engine.prefetch_cold_instruments(legs)  # Only the book is missing.
    calls.clear()
    coord = cli.Phase3Coordinator(engine, engine.store, {}, ())
    prefetch = coord._cold_prefetch
    release = threading.Event()
    entered = threading.Event()

    def slow(*args, **opts):
        entered.set()
        return release.wait(4)

    monkeypatch.setattr(engine, 'cold_shadow_prefetch_spec', lambda row: (row['id'], legs))
    monkeypatch.setattr(engine, 'prefetch_cold_instruments', slow)
    now = [10.]
    mono = lambda: now[0]
    pending = deque([trigger('ninth'), trigger('tail')])
    engine.store.claim('tail', {'source': 'shadow'})
    source = SimpleNamespace(poll=lambda: [])

    def slice_rows():
        start = time.perf_counter()
        cli.consume_triggers(engine, engine.store, source, pending, cold_prefetch=prefetch,
                             nonblocking_shadow=True, monotonic=mono, budget_seconds=.001)
        assert time.perf_counter() - start < .005

    try:
        for n in range(8):
            assert prefetch.defer_action(trigger(str(n)), mono, nonblocking=True) == 'defer'
        assert entered.wait(1)
        slice_rows()
        assert [r['id'] for r in pending] == ['tail', 'ninth']
        assert not cli._trigger_exists(engine.store, 'ninth')[0] and not skips(engine)
        assert prefetch.busy_since == {'ninth': 10.}
        now[0] = 10.749
        assert prefetch.defer_action(trigger('0'), mono, nonblocking=True) == 'defer'
        now[0] = 10.75
        pending.appendleft(trigger('0'))
        slice_rows()
        assert prefetch.counts['timeout_fallback'] == 1
        assert '0' not in prefetch.rows and '0' not in prefetch.started_at
        now[0] = 13.
        slice_rows()
        assert not prefetch.busy_since and 'ninth' not in prefetch.started_at
        assert prefetch.counts['busy_timeout'] == 1
        assert skips(engine) == ['book_stale', 'book_stale']
        assert not calls and not engine._watch and not engine.step_watch()
    finally:
        release.set()
        assert coord.stop()
    assert not prefetch.rows and not prefetch.started_at and not prefetch.busy_since


@pytest.mark.parametrize('change', ['mode', 'stop', 'mapping'])
def test_invalidation_during_book_read(desk, monkeypatch, change):
    engine, legs, _, _ = desk
    coord = cli.Phase3Coordinator(engine, engine.store, {}, ())
    prefetch = coord._cold_prefetch
    assert engine.prefetch_cold_instruments(legs, include_books=True)
    assert engine._has_fresh_cold_books(legs, engine.clock())
    entered, release = threading.Event(), threading.Event()
    fetch = engine.fetch_opening_books

    def hold(legs, **opts):
        assert 0 < opts['timeout_seconds'] <= .75
        entered.set()
        assert release.wait(2)
        return fetch(legs, **opts)

    monkeypatch.setattr(engine, 'fetch_opening_books', hold)
    monkeypatch.setattr(engine, 'cold_shadow_prefetch_spec', lambda row: ('key', legs))
    try:
        assert prefetch.defer_action(trigger(), time.monotonic, nonblocking=True) == 'defer'
        future = prefetch.rows['shadow-1'][1]
        assert entered.wait(1.)
        if change == 'mapping':
            engine.market.mapping[legs[0].market.key] = replace(legs[0], quantity_multiplier='1000')
        else:
            start = time.monotonic()
            if change == 'stop':
                assert not coord.stop(worker_timeout=.01)
            else:
                prefetch.set_runtime(2, False)
            assert time.monotonic() - start < .2
            assert not (prefetch.busy_since or prefetch.started_at or prefetch.rows or engine._cold_books_cache)
        release.set()
        assert future.result(1.) is False
        assert not engine._has_fresh_cold_books(legs, engine.clock())
    finally:
        release.set()
        assert coord.stop()


def test_recoverable_reject_enters_watch_and_step_watch_is_nonblocking(desk, monkeypatch):
    engine, legs, calls, delay = desk
    engine.settings.update(dict(watch_window_seconds=12), source='admin_api')
    tight = engine.market.books(legs)
    tight[0].asks, tight[1].bids, tight[1].asks = [['100.00', '10']], [['100.16', '10']], [['100.17', '10']]
    monkeypatch.setattr(engine.market, 'opening_books', lambda items, **kw: tight)
    assert engine.prefetch_cold_instruments(legs, include_books=True)
    calls.clear()
    assert engine.ingest(trigger('tight-1'), nonblocking_shadow=True) is None
    # Preserves watch window & retry schedule on recoverable rejection.
    assert len(engine._watch) == 1 and not calls
    key = next(iter(engine._watch))
    engine._watch[key].claimed_at = engine.clock() - 10.0
    slow_entered, slow_release = threading.Event(), threading.Event()
    main_reads = []

    def slow_books(items, **kw):
        if threading.current_thread() is threading.main_thread():
            main_reads.append('books')
        slow_entered.set()
        slow_release.wait(2)
        return tight

    monkeypatch.setattr(engine.market, 'opening_books', slow_books)
    t0 = time.perf_counter()
    assert engine.step_watch() is False
    assert time.perf_counter() - t0 < .02
    assert not main_reads
    assert slow_entered.wait(1.)
    slow_release.set()
    _, fut = engine._watch_prefetch[key]
    assert fut.result(2.) is True
    assert engine.step_watch() is True
    assert not main_reads


def test_leverage_mismatch_reaches_ensure_only_when_qualified(desk, monkeypatch):
    engine, legs, calls, _ = desk
    engine.live = True
    engine.accounts.leverages[legs[0].symbol] = '10'
    ensure = Mock(side_effect=ValueError('leverage_set_skipped'))
    monkeypatch.setattr(engine.accounts, 'ensure_opening_leverage', ensure)
    tight = engine.market.books(legs)
    tight[0].asks, tight[1].bids, tight[1].asks = [['100.00', '10']], [['100.01', '10']], [['100.02', '10']]
    monkeypatch.setattr(engine.market, 'opening_books', lambda items, **kw: tight)
    assert engine.prefetch_cold_instruments(legs, include_books=True)
    assert engine.ingest(trigger('rej-lev'), nonblocking_shadow=True) is None
    assert skips(engine)[-1] == 'review_rejected'
    ensure.assert_not_called()
    # Now with qualifying wide spread, ensure_opening_leverage IS reached under risk guards.
    wide = engine.market.books(legs)
    monkeypatch.setattr(engine.market, 'opening_books', lambda items, **kw: wide)
    assert engine.prefetch_cold_instruments(legs, include_books=True)
    assert engine.ingest(trigger('qual-lev'), nonblocking_shadow=True) is None
    ensure.assert_called_once()
    assert skips(engine)[-1] == 'leverage_set_skipped'


def test_shared_prefetch_job_second_waiter_re_prefetches(desk):
    engine, legs, _, _ = desk
    coord = cli.Phase3Coordinator(engine, engine.store, {}, ())
    prefetch = coord._cold_prefetch
    source = SimpleNamespace(poll=lambda: [])
    r1, r2 = trigger('dup-1'), trigger('dup-2')
    pending = deque([r1, r2])
    try:
        cli.consume_triggers(engine, engine.store, source, pending, cold_prefetch=prefetch,
                             nonblocking_shadow=True, budget_seconds=.05)
        assert len(prefetch.rows) == 2
        fut = prefetch.rows['dup-1'][1]
        assert fut.result(2.) is True
        # First waiter consumes single-use book and opens SHADOW; second waiter re-prefetches cleanly.
        cli.consume_triggers(engine, engine.store, source, pending, cold_prefetch=prefetch,
                             nonblocking_shadow=True, budget_seconds=.05)
        assert len(engine.store.pairs()) == 1
        assert 'dup-2' in [r['id'] for r in pending]
        assert not skips(engine)  # No false book_stale!
        # Close first pair so second waiter isn't blocked by position_limit, wait for its fresh prefetch.
        engine.store.pair(dict(engine.store.pairs()[0], state='CLOSED'))
        cli.consume_triggers(engine, engine.store, source, pending, cold_prefetch=prefetch,
                             nonblocking_shadow=True, budget_seconds=.05)
        if 'dup-2' in prefetch.rows:
            assert prefetch.rows['dup-2'][1].result(2.) is True
            cli.consume_triggers(engine, engine.store, source, pending, cold_prefetch=prefetch,
                                 nonblocking_shadow=True, budget_seconds=.05)
        assert len(engine.store.pairs()) == 2
        assert not skips(engine)
    finally:
        assert coord.stop()


def test_stale_ready_false_cold_state_still_prefetches(desk):
    engine, legs, _, _ = desk
    pk = cli.pair_key('BTC', 'binance', 'bitget') if hasattr(cli, 'pair_key') else 'BTC|binance|bitget'
    engine._cold_baseline_states[pk] = dict(ready=False, blocked=False, checked_at=None)
    row = trigger('stale-ready')
    spec = engine.cold_shadow_prefetch_spec(row, include_books=True)
    assert spec is not None
    assert engine.prefetch_cold_instruments(spec[1], include_books=True)
    pair = engine.ingest(row, nonblocking_shadow=True)
    assert pair is not None and pair['state'] == 'SHADOW', skips(engine)


def test_resolved_1000x_pair_prefetches_and_consumes_common_books(desk, monkeypatch):
    engine, legs, calls, _ = desk
    now = engine.clock()
    buy_raw = replace(legs[0],
                      market=replace(legs[0].market, raw_symbol='1000SHIBUSDT'),
                      spec=replace(legs[0].spec, base='1000SHIB',
                                   min_qty='1', qty_step='1', max_qty='1000000'),
                      symbol='1000SHIBUSDT', tick='.001')
    sell_raw = replace(legs[1],
                       market=replace(legs[1].market, raw_symbol='SHIBUSDT'),
                       spec=replace(legs[1].spec, base='SHIB',
                                    min_qty='1', qty_step='1', max_qty='1000000000'),
                       symbol='SHIBUSDT', tick='.000001')
    engine.market.mapping[buy_raw.market.key] = buy_raw
    engine.market.mapping[sell_raw.market.key] = sell_raw
    engine.store.set_meta('mapping', {'at': now, 'instruments': {
        i.market.key: i.dump() for i in engine.market.mapping.values()}})
    engine.store.set_meta('symbol_mappings', {'m_shib': {
        'id': 'm_shib', 'base': 'SHIB', 'status': 'confirmed', 'available': True, 'at': now,
        'legs': [
            {'market_key': buy_raw.market.key, 'raw_base': '1000SHIB', 'quantity_multiplier': '1000'},
            {'market_key': sell_raw.market.key, 'raw_base': 'SHIB', 'quantity_multiplier': '1'},
        ],
    }})
    engine.accounts.leverages[buy_raw.symbol] = '3'
    engine.accounts.fee_snapshots[buy_raw.market.key] = FeeSnapshot('.0002', now)
    engine.accounts.fee_snapshots[sell_raw.market.key] = FeeSnapshot('.0002', now)
    orig_settings = engine.accounts.bitget.settings
    monkeypatch.setattr(engine.accounts.bitget, 'settings', lambda *a, **kw: {
        **orig_settings(),
        'symbolConfigList': list(orig_settings().get('symbolConfigList', [])) + [
            dict(category='USDT-FUTURES', symbol='SHIBUSDT', marginMode='crossed', leverage='3')],
    })
    engine.accounts.prewarm_bitget_settings(sell_raw.symbol)
    seed_baseline(engine.store, now, base='SHIB')
    engine.baseline.record({ex: {'SHIB': '0.001'} for ex in ('binance', 'bitget', 'bybit')}, ('SHIB',))

    def shib_books(items, **kwargs):
        out = []
        for inst in items:
            if inst.market.raw_symbol == '1000SHIBUSDT':
                # Raw 1000SHIB price is 1000x the common SHIB price (0.001 -> 1.000).
                out.append(Book([['0.999', '10000']], [['1.000', '10000']], now, now))
            else:
                out.append(Book([['0.0010035', '10000000']], [['0.0010040', '10000000']], now, now))
        return out

    orig_oi = engine.market.open_interest_payloads

    def shib_oi(items, **kwargs):
        rows = orig_oi(items, **kwargs)
        for inst, payload in zip(items, rows):
            for entry in payload:
                if 'openInterest' in entry:
                    entry['openInterest'] = '100000000'
                if 'data' in entry and isinstance(entry['data'], dict) and 'openInterestList' in entry['data']:
                    for item in entry['data']['openInterestList']:
                        item['size'] = '10000000000'
        return rows

    monkeypatch.setattr(engine.market, 'open_interest_payloads', shib_oi)
    monkeypatch.setattr(engine.market, 'opening_books', shib_books)
    seen_mults = []
    orig_fetch = engine.fetch_opening_books

    def spy_fetch(items, **kwargs):
        seen_mults.append([str(i.multiplier) for i in items])
        return orig_fetch(items, **kwargs)

    monkeypatch.setattr(engine, 'fetch_opening_books', spy_fetch)
    row = trigger('shib-1')
    row['symbol'] = 'SHIBUSDT'
    row['buy_market_key'] = dict(row['buy_market_key'], raw_symbol='1000SHIBUSDT')
    row['sell_market_key'] = dict(row['sell_market_key'], raw_symbol='SHIBUSDT')
    spec = engine.cold_shadow_prefetch_spec(row, include_books=True)
    assert spec is not None and [str(i.multiplier) for i in spec[1]] == ['1000', '1']
    assert engine.prefetch_cold_instruments(spec[1], include_books=True)
    assert seen_mults == [['1000', '1']]
    calls.clear()
    pair = engine.ingest(row, nonblocking_shadow=True)
    assert pair is not None and pair['state'] == 'SHADOW', skips(engine)
    assert not calls and len(engine.store.all_orders(pair_id=pair['id'])) == 2


def test_busy_timeout_not_starved_by_higher_priority_pages(desk, monkeypatch):
    from concurrent.futures import Future
    engine, legs, calls, _ = desk
    assert engine.prefetch_cold_instruments(legs)
    calls.clear()
    coord = cli.Phase3Coordinator(engine, engine.store, {}, ())
    prefetch = coord._cold_prefetch
    now = [10.]
    mono = lambda: now[0]
    monkeypatch.setattr(engine, 'cold_shadow_prefetch_spec', lambda row: (row['id'], legs))
    prefetch.jobs = {str(n): (10.75, Future()) for n in range(8)}
    old = trigger('old-busy')
    old['open_spread_pct'] = '0.5'
    try:
        assert prefetch.defer_action(old, mono, nonblocking=True) == 'busy'
        pending = deque([old])
        polled = []
        source = SimpleNamespace(poll=lambda: list(polled))
        for idx in range(5):
            now[0] = 13.0 + idx * 0.1
            newer = trigger(f'new-hi-{idx}')
            newer['open_spread_pct'] = str(5.0 + idx)
            polled[:] = [newer]
            cli.consume_triggers(engine, engine.store, source, pending, cold_prefetch=prefetch,
                                 nonblocking_shadow=True, monotonic=mono, budget_seconds=.001)
        assert prefetch.counts['busy_timeout'] == 1
        assert 'old-busy' not in prefetch.busy_since and 'old-busy' not in prefetch.started_at
        assert skips(engine) == ['book_stale']
        assert not calls
    finally:
        for _, f in prefetch.jobs.values():
            f.cancel()
        assert coord.stop()


def test_stop_lock_timeout_blocks_stale_worker_publish(desk, monkeypatch):
    engine, legs, _, _ = desk
    coord = cli.Phase3Coordinator(engine, engine.store, {}, ())
    prefetch = coord._cold_prefetch
    entered, release = threading.Event(), threading.Event()
    fetch = engine.fetch_opening_books

    def hold(items, **opts):
        entered.set()
        assert release.wait(2)
        return fetch(items, **opts)

    monkeypatch.setattr(engine, 'fetch_opening_books', hold)
    monkeypatch.setattr(engine, 'cold_shadow_prefetch_spec', lambda row: ('key', legs))
    try:
        assert prefetch.defer_action(trigger('stop-race'), time.monotonic, nonblocking=True) == 'defer'
        future = prefetch.rows['stop-race'][1]
        assert entered.wait(1.)
        with engine._review_cache_lock:
            assert coord.stop(worker_timeout=.01) is False
            assert prefetch.runtime == (3, True)
            assert prefetch.pool._shutdown is True
            release.set()
        assert future.result(2.) is False
        assert not engine._cold_books_cache
    finally:
        release.set()
        assert coord.stop(worker_timeout=1.)
