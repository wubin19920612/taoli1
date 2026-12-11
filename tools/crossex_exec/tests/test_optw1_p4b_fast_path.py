"""WP-P4b-2 checks at the bus, coordinator and journal boundaries."""
from dataclasses import replace
from decimal import Decimal
import math
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from tools.crossex_exec import engine
from tools.crossex_exec.__main__ import Phase3Coordinator
from tools.crossex_exec.storage import Store, path_lock
from tools.crossex_exec.ws_books import BookToken
from test_crossex_phase2_e2e_runtime import _fx_rows
from test_optw1_p2_fast_review import calls_to
from test_optw1_preflight import review, withdraw
from test_phase1_wp2 import sim


FLAG = 'CROSSEX_OPTW_P4B_FAST_PATH'


@pytest.fixture
def live(monkeypatch, request):
    monkeypatch.setenv(FLAG, '1')
    e, legs, candidate, state = request.getfixturevalue('review')
    e.phase3_mode, e.phase3_env = 3, '3'
    return e, legs, candidate, state


@pytest.mark.parametrize('fast', [False, True])
def test_floor_hysteresis_expiry_and_inactive_replay(live, fast, monkeypatch):
    e, legs, c, _ = live
    bus, now = e.ws_books.bus, e.clock()
    pair = c.buy_key, c.sell_key
    bus.clear_key(pair[0])
    bus.set_allowed_edges([pair])
    levels = [Decimal('100'), Decimal('101')]
    legs = [replace(e.ws_markets[k], tick='.001') for k in pair]

    def views():
        return [SimpleNamespace(bids=[(p, 1)], asks=[(p, 1)], received_at=now) for p in levels]

    def reader(insts, at, **options):
        assert not bus._lock.locked()
        assert options['max_skew_ms'] == bus.max_skew_ms
        return views(), c.token

    bus.compile(legs, reader, topology_version=1000)

    def update(at):
        snap = {k: (inst, view, epoch, rev, now * 1000)
                for k, inst, view, epoch, rev in zip(pair, legs, views(), c.token.epochs, c.token.revisions)}
        bus.update(pair[0], now, reader, at, fast_snap=snap if fast else None, token_factory=BookToken)

    def floor(value, until):
        bus.set_pair_floors({pair: (value, until, False, None)}, now=now)

    floor(.03, now + 10)
    update(now)
    assert not bus.has_active(pair[0]) and bus.pop(now) is None
    floor(.009, now + 2)
    hint = bus.pop(now)
    assert hint and hint.floor_ver > c.floor_ver
    update(now)
    assert bus.pop(now).floor_ver == hint.floor_ver
    levels[1] = Decimal('100.899')
    update(now)
    assert bus.has_active(pair[0]) and bus.pop(now) is None
    levels[1] = Decimal('100.89')
    update(now)
    assert not bus.has_active(pair[0])
    update(now)
    assert bus.pop(now) is None
    update(now + 2)
    assert bus.pop(now + 2) is not None
    monkeypatch.setenv(FLAG, '0')
    floor(.1, now + 10)
    update(now)
    assert not bus._pair_floors and bus.pop(now).floor_ver == 0


def test_floor_version_passes_ingress(live):
    e, _, c, _ = live
    with patch.object(e, '_review_claimed') as review_call:
        for candidate in (c, c, replace(c, floor_ver=c.floor_ver + 1)):
            e.ingest_ws(candidate)
    assert review_call.call_count == 2


def test_floor_source_direction_and_window(live, monkeypatch):
    e, legs, _, state = live
    now = e.clock()
    forward = sorted(legs, key=lambda i: i.market.exchange)
    pair = tuple(i.market.key for i in forward)
    first = now - engine.WINDOW_SECONDS + 2
    key = state['key']
    entry = SimpleNamespace(stats=dict(ready=True, blocked=False, baseline_bps='-2',
                                       first_at=first, latest_at=now), reversed_stats=None,
                            since=first-10, until=now, no_future=True, context=engine.arithmetic_context(),
                            revision=e.store.baseline_revision(key))
    monkeypatch.setattr(e.baseline._cache, 'get', lambda k: entry if k == key else None)
    e.refresh_pair_floors()
    bus = e.ws_books.bus
    vals = e.settings.read()['values']
    req = max(Decimal(str(vals['min_excess_bps'])), Decimal(str(vals['min_target_net_bps'])) /
              Decimal(str(vals['convergence_fraction'])))
    assert bus._pair_floors[pair][0] == math.nextafter(float((req - 3) / 10000), -math.inf)
    assert bus._pair_floors[pair][2] == now + 2
    assert pair[::-1] not in bus._pair_floors
    entry.reversed_stats = dict(baseline_bps='7')
    e.refresh_pair_floors()
    assert bus._pair_floors[pair[::-1]][0] == math.nextafter(float((req + 6) / 10000), -math.inf)
    entry.stats['first_at'] = now - 300
    e.refresh_pair_floors()
    assert bus._pair_floors[pair][2] == now + 15
    entry.stats['first_at'] = first - 2
    e.refresh_pair_floors()
    assert not bus._pair_floors


def test_cross_quote_floor_requires_committed_fx_and_current_version(live, monkeypatch):
    e, legs, c, _ = live
    bus, now = e.ws_books.bus, e.clock()
    buy, sell = legs
    sell = replace(sell, spec=replace(sell.spec, quote='USDC'))
    pair = buy.market.key, sell.market.key
    books = [SimpleNamespace(bids=[(Decimal('100'), 1)], asks=[(Decimal('100.01'), 1)], received_at=now),
             SimpleNamespace(bids=[(Decimal('100.1'), 1)], asks=[(Decimal('100.11'), 1)], received_at=now)]

    def reader(*args, **kwargs):
        return books, c.token

    bus.clear_key(pair[0])
    bus.set_allowed_edges([pair])
    bus.compile([buy, sell], reader, topology_version=1000)
    key = e._v2_baseline_key(buy.base, (buy, sell))
    entry = SimpleNamespace(stats=dict(ready=True, blocked=False, first_at=now-300, latest_at=now,
                                       baseline_bps='70'), since=now-engine.WINDOW_SECONDS,
                            no_future=True, context=engine.arithmetic_context(), revision=e.store.baseline_revision(key))
    monkeypatch.setattr(e.baseline._cache, 'get', lambda k: entry if k == key else None)
    snapshot = dict(e.account_cache.read(), external_fx={'USDC': _fx_rows(now)})
    e.sync_bus_fx(snapshot=snapshot)
    e.refresh_pair_floors()
    assert not bus._pair_floors and 'USDC' not in bus._fx_bounds
    e.account_cache.publish(snapshot)
    e.sync_bus_fx()
    e.refresh_pair_floors()
    assert bus._pair_floors[pair][4:6] == (True, bus._fx_version)
    bus.update(pair[0], now, reader, now)
    assert bus.pop(now) is None
    bus.set_fx_bounds('USDC', 1, 1, now + 5)
    bus.update(pair[0], now, reader, now)
    assert bus.pop(now) is not None
    e.refresh_pair_floors()
    assert not bus._pair_floors
    bus.clear_fx_bounds()
    bus.update(pair[0], now, reader, now)
    assert bus.pop(now) is None


def test_inflight_update_cannot_erase_relaxed_replay(live):
    e, _, c, _ = live
    bus, now = e.ws_books.bus, e.clock()
    pair = c.buy_key, c.sell_key
    reader = bus._reader
    bus.clear_key(pair[0])
    bus.set_pair_floors({pair: (.5, now + 5, False, None)}, now=now)
    did_relax = []

    def stale(legs, at, **kwargs):
        if not did_relax:
            did_relax.append(True)
            bus.clear_pair_floors([pair], now=now)
            assert pair in bus._pending
        return None, None

    bus.update(pair[0], now, stale, now)
    assert did_relax and bus._reader is reader
    assert bus.pop(now).floor_ver > c.floor_ver


@pytest.mark.parametrize('hook', [True, False])
def test_planner_reads(live, hook, monkeypatch):
    e, _, _, _ = live
    coord = Phase3Coordinator(e, e.store, {}, ())
    if hook:
        monkeypatch.setattr(e.store, 'meta', Mock(wraps=e.store.meta))
        monkeypatch.setattr(e.store, 'baseline_states', Mock(wraps=e.store.baseline_states))
    with calls_to(Store.meta_readonly) as ro, calls_to(Store.baseline_states_for_planner) as planner:
        coord._select()
    names = {'universe_decisions', 'symbol_mappings', 'pair_cooldowns'}
    if hook:
        assert names <= {c.args[0] for c in e.store.meta.call_args_list}
        e.store.baseline_states.assert_called_once()
        assert not planner
    else:
        assert names <= {c['key'] for c in ro}
        assert len(planner) == 1


@pytest.mark.parametrize('reason', ['funding_unavailable', 'funding_diff', 'funding_unknown_or_near'])
def test_post_gate_ignores_unrelated_writes(live, reason):
    e, legs, c, _ = live
    withdraw(e.prewarmer, legs[1].market.key, reason)
    e.ingest_ws(c)
    assert (c.buy_key, c.sell_key) in e._ws_post_gate_funding_reject
    with calls_to(engine.Engine._ws_baseline_ready) as proofs, calls_to(engine.Prewarmer.funding) as funding:
        for kind in ('TRIGGER', 'SKIP', 'RECONCILE', 'other_baseline'):
            if kind == 'other_baseline':
                e.store.db.execute("INSERT INTO baseline_samples(pair_key,bucket,at,bps) VALUES('other',1,1,'0')")
            else:
                e.store.event(kind, {})
            e.ingest_ws(c)
    assert e.ws_counts[reason] == 5
    assert not proofs and not funding


@pytest.mark.parametrize('change,expected', [('blocked', 'structural_spread'), ('delete', 'baseline_warming'),
                                              ('volume', 'volume_too_low'), ('off', 'funding_diff')])
def test_post_gate_invalidated(live, monkeypatch, change, expected):
    e, legs, c, state = live
    withdraw(e.prewarmer, legs[1].market.key, 'funding_diff')
    if change == 'off':
        monkeypatch.setenv(FLAG, '0')
    e.ingest_ws(c)
    if change == 'blocked':
        e.store.save_baseline_state(dict(state, blocked=True))
    elif change == 'delete':
        e.store.db.execute('DELETE FROM baseline_samples WHERE pair_key=?', (state['key'],))
    else:
        e.store.event('RECONCILE', {})
        if change == 'volume':
            monkeypatch.setattr(e.market, 'cached_turnovers', lambda legs: ['1', '1'])
    e.ingest_ws(c)
    assert e.ws_counts[expected] == (2 if change == 'off' else 1)
    if change == 'off':
        assert not e._ws_post_gate_funding_reject


def test_equity_gate_precedes_post_cache(live, sim):
    e, legs, c, _ = live
    withdraw(e.prewarmer, legs[1].market.key, 'funding_diff')
    e.ingest_ws(c)
    assert e._ws_post_gate_funding_reject
    sim.data['equity_by_venue']['bitget'] = '1'
    e.account_cache.publish(sim.snapshot())
    with patch.object(e, 'flatten_all') as flatten:
        e.ingest_ws(c)
    flatten.assert_called_once_with('account_equity_drop')


@pytest.mark.parametrize('race', ['once', 'twice', 'error', 'store', 'off'])
def test_snapshot_retry(live, monkeypatch, race):
    e, _, c, _ = live
    calls = []
    native = engine.HardLimits.exposure_readonly

    def supersede(limits, snap, *, _proof):
        calls.append(snap['snapshot_version'])
        if len(calls) == 1 or race == 'twice':
            e.account_cache.publish(dict(snap))
            if race == 'error':
                e.store.set_meta('account_snapshot_error', {'error': True})
            elif race == 'store':
                monkeypatch.setattr(e.account_cache, 'store', None)
            raise ValueError('account_snapshot_superseded')
        return native(limits, snap, _proof=_proof)

    monkeypatch.setattr(engine.HardLimits, 'exposure_readonly', supersede)
    monkeypatch.setattr(engine, '_ORIG_HARD_LIMITS_EXPOSURE_READONLY', supersede)
    if race == 'off':
        monkeypatch.setenv(FLAG, '0')
    e.ingest_ws(c)
    assert e.ws_counts['received'] == 1
    assert len(calls) == (2 if race in ('once', 'twice') else 1)
    failures = [row for row in e.store.events() if row['kind'] == 'WS_REVIEW_FAILED_CLOSED']
    assert len(failures) == int(race in ('error', 'store', 'off'))
    if race in ('once', 'twice'):
        assert calls[1] > calls[0]
        assert e.ws_counts['open_gate_changed'] == int(race == 'twice')


def test_config_commit_releases_200bp_book_immediately(live):
    e, _, c, _ = live
    bus, now = e.ws_books.bus, e.clock()
    pair = c.buy_key, c.sell_key
    e.settings.update({'min_excess_bps': 250}, source='admin_api')
    e.sync_bus_floors()
    assert bus._pair_floors[pair][0] > .02
    bus.clear_key(pair[0])
    bus.update(pair[0], now, bus._reader, now)
    assert bus.pop(now) is None
    e.settings.update({'min_excess_bps': 15}, source='admin_api')
    assert not bus._pair_floors
    assert bus.pop(now) is not None
    bus.update(pair[0], now, bus._reader, now)
    assert bus.pop(now) is not None


def test_baseline_commit_deferred_until_outer_unlock(live):
    e, _, c, state = live
    bus, now = e.ws_books.bus, e.clock()
    pair = c.buy_key, c.sell_key
    bus.set_pair_floors({pair: (.03, now + 5, False, None)}, now=now)
    calls = []
    e.store.register_floor_invalidator(lambda keys: calls.append((keys, e.store.lock._is_owned())))
    with Store(e.store._path) as writer:
        with pytest.raises(ValueError), writer.transaction():
            writer.save_baseline_state(dict(state, blocked=True))
            raise ValueError('rollback')
        assert not calls
        writer.add_baseline_samples([('other', 1, 30, '1')], now, prune=False)
        assert pair in bus._pair_floors
        with writer.lock:
            with writer.transaction():
                writer.save_baseline_state(dict(state, blocked=True))
                assert calls == [({'other'}, False)]
            assert pair in bus._pair_floors
        assert bus.has_expired_floor(pair[0], now)
        with writer.review_read_cache():
            pass
        assert pair not in bus._pair_floors
    assert calls == [({'other'}, False), ({state['key']}, False)]


@pytest.mark.parametrize('stale', ['missing', 'below', 'above', 'aba'])
def test_relaxation_retains_newer_ws_candidate(live, stale):
    e, _, c, _ = live
    bus, now = e.ws_books.bus, e.clock()
    pair = c.buy_key, c.sell_key
    bus.clear_key(pair[0])
    bus.set_pair_floors({pair: (.05, now + 5, False, None)}, now=now)
    reader = bus._reader

    def interleave(legs, at, **opts):
        books, token = reader(legs, at, **opts)
        new = replace(token, revisions=(2, 2))
        bus.update(pair[0], now, lambda *a, **kw: (books, new), now)
        if stale == 'missing':
            return None, None
        if stale in ('below', 'aba'):
            original = books
            books = [SimpleNamespace(bids=[(Decimal('99'), 1)], asks=[(Decimal('99'), 1)], received_at=now),
                     SimpleNamespace(bids=[(Decimal('98'), 1)], asks=[(Decimal('98'), 1)], received_at=now)]
            if stale == 'aba':
                bus.update(pair[0], now, lambda *a, **kw: (books, replace(token, revisions=(3, 3))), now)
                books = original
        return books, replace(token, revisions=(1, 1))

    bus.clear_pair_floors([pair], read_books=interleave, now=now)
    if stale == 'aba':
        assert bus.pop(now) is None and pair not in bus._crossings
        return
    assert bus.pop(now).token.revisions == (2, 2)
    assert bus._crossings[pair].revisions == (2, 2)


def test_quantity_only_wire_frame_after_floor_expiry(live, sim):
    from test_ws_books import deliver, snapshot

    e, _, c, _ = live
    ws, now = e.ws_books, e.clock()
    pair = c.buy_key, c.sell_key
    inst = e.ws_markets[c.buy_key]
    feed = ws._index[c.buy_key][0].active
    ws.bus.clear_key(c.buy_key)
    ws.bus.set_pair_floors({pair: (.05, now + .1, False, None)}, now=now)
    for seq, offset in enumerate((0., .125), 20):
        sim.now[0] = now + offset
        frame = snapshot(inst, int(sim.now[0]*1000), [['100', str(seq)]], [['100.01', '10']], u=seq)
        deliver(feed, frame, at=sim.now[0])
        result = ws.bus.pop(sim.now[0])
        if not offset:
            assert result is None and c.buy_key in ws._eval_state
        else:
            assert result and result.token.revisions[0] > c.token.revisions[0]


def test_claim_and_leverage_review_disable_snapshot_retry(live):
    e, _, c, _ = live
    e.accounts.check_instruments.side_effect = [engine.LeverageMismatch([('bitget', 'BTCUSDT')]), None]

    def ensure(contracts, store, can_open, **options):
        assert can_open()
        e.accounts.last_ensure_wrote = True

    e.accounts.ensure_opening_leverage.side_effect = ensure
    with calls_to(engine.Engine.opening_review) as reviews:
        result = e.ingest_ws(c)
    assert result and result['state'] == 'OPEN'
    assert [r['allow_snapshot_retry'] for r in reviews] == [True, False, False]


@pytest.mark.parametrize('enabled', ['0', '1'])
def test_funding_cache_expires_with_baseline(live, sim, monkeypatch, enabled):
    from baseline_fixtures import seed_baseline

    e, legs, c, state = live
    monkeypatch.setenv(FLAG, enabled)
    now = e.clock()
    e.store.db.execute('DELETE FROM baseline_samples WHERE pair_key=?', (state['key'],))
    seed_baseline(e.store, now - 89.75)
    e._require_pair_baseline(legs[0].base, legs)
    withdraw(e.prewarmer, legs[1].market.key, 'funding_unavailable')
    e.ingest_ws(c)
    assert e.ws_counts['funding_unavailable'] == 1
    if enabled == '1':
        assert e._ws_post_gate_funding_reject[c.buy_key, c.sell_key].until == now + .25
    sim.now[0] += .5
    e.store.event('RECONCILE', {})
    with calls_to(engine.Engine._require_pair_baseline) as required:
        e.ingest_ws(c)
    assert required and e.ws_counts['baseline_warming'] == 1


def test_floor_sync_reads_books_outside_store_lock(live, monkeypatch):
    e, _, c, _ = live
    bus, now = e.ws_books.bus, e.clock()
    pair = c.buy_key, c.sell_key
    bus.set_pair_floors({pair: (.5, now + 5, False, None)}, now=now)
    reader = bus._reader
    locks = []

    def read(*args, **kwargs):
        locks.append(e.store.lock._is_owned())
        return reader(*args, **kwargs)

    def checked(fn):
        def call(*args, **kwargs):
            assert not e.store.lock._is_owned()
            return fn(*args, **kwargs)
        return call

    monkeypatch.setattr(bus, 'floor_edges', checked(bus.floor_edges))
    monkeypatch.setattr(bus, 'set_pair_floors', checked(bus.set_pair_floors))
    monkeypatch.setattr(bus, '_reader', read)
    e.sync_bus_floors()
    assert locks == [False]


def test_zero_floor_version_preserves_revision_shape(live, monkeypatch):
    e, _, c, _ = live
    monkeypatch.setenv('CROSSEX_OPTW_REJECT_PREFLIGHT', '0')
    with patch.object(e, '_review_claimed') as review_call:
        for version in (0, 0, 1):
            e.ingest_ws(replace(c, floor_ver=version))
            expected = (c.token.epochs, c.token.revisions) + ((version,) if version else ())
            assert e._ws_recent[c.buy_key, c.sell_key] == expected
        assert review_call.call_count == 2


def test_disabled_schema_and_lazy_enable(monkeypatch):
    monkeypatch.setenv(FLAG, '0')
    with Store(':memory:') as store:
        schema = lambda: set(store.db.execute('SELECT name FROM sqlite_master').fetchall())
        before = {r[0] for r in schema()}
        assert not any(name.startswith('baseline_state_rev') for name in before)
        assert store.indep_reject_key_token('key') is None
        monkeypatch.setenv(FLAG, '1')
        with store.transaction():
            assert store.indep_reject_key_token('key') is None
        token = store.indep_reject_key_token('key')
        assert token and store.indep_reject_key_token('key') == token
        assert {r[0] for r in schema()} - before == {
            'baseline_state_revision', 'sqlite_autoindex_baseline_state_revision_1',
            'baseline_state_rev_ins', 'baseline_state_rev_upd', 'baseline_state_rev_del'}

@pytest.mark.parametrize('metrics', ['0', '1'])
def test_native_floor_notifications(tmp_path, monkeypatch, metrics):
    monkeypatch.setenv('CROSSEX_OPTW_LOCK_METRICS', metrics)
    monkeypatch.setenv(FLAG, '1')
    path = tmp_path / 'journal.db'
    with Store(path) as store:
        lock = path_lock(path)
        assert lock is store.lock
        assert type(lock if metrics == '0' else lock._lock) is type(threading.RLock())
        calls = []
        marks = []
        store.register_floor_invalidator(lambda keys: calls.append((keys, lock._is_owned())), marks.append)
        with store.lock:
            store.set_meta('runtime_config', 1)
            assert marks == [None] and calls == []
        assert type(store.db) is sqlite3.Connection
        with store.review_read_cache():
            assert store.meta('runtime_config') == 1
        assert calls == [(None, False)]
        with sqlite3.connect(path) as external:
            external.execute("UPDATE meta SET value='2' WHERE key='runtime_config'")
        external.close()
        with store.review_read_cache():
            assert store.meta_with_revision('runtime_config')[1] == 2
        assert calls == [(None, False), (None, False)] and marks == [None, None]


def test_readonly_lazy_enable(monkeypatch):
    monkeypatch.setenv(FLAG, '0')
    with Store(':memory:') as store:
        store.db.execute('PRAGMA query_only=ON')
        monkeypatch.setenv(FLAG, '1')
        assert store.indep_reject_key_token('old') is None
        assert not store._state_revision_ready


def test_monotonic_floor_expires_once(live, monkeypatch):
    e, _, c, _ = live
    bus, now = e.ws_books.bus, e.clock()
    pair = c.buy_key, c.sell_key
    mono = [100.]
    monkeypatch.setattr('time.monotonic', lambda: mono[0])
    bus.set_pair_floors({pair: (.5, now + 5, False, None)}, now=now)
    assert not bus.has_expired_floor(pair[0], now)
    deadline = bus._pair_floors[pair][8]
    bus.set_pair_floors({pair: (.5, now + 5, False, None)}, now=now - 5)
    assert bus._pair_floors[pair][8] == deadline == 105.
    mono[0] += 5
    assert bus.has_expired_floor(pair[0], now - 1)
    assert pair not in bus._pair_floors
    assert not bus.has_expired_floor(pair[1], now - 2)


def test_first_funding_reject_at_reference_boundary(live, sim):
    from baseline_fixtures import seed_baseline

    e, legs, c, state = live
    now = e.clock()
    e.store.db.execute('DELETE FROM baseline_samples WHERE pair_key=?', (state['key'],))
    seed_baseline(e.store, now - 90)
    e._require_pair_baseline(legs[0].base, legs)
    withdraw(e.prewarmer, legs[1].market.key, 'funding_unavailable')
    e.ingest_ws(c)
    pair = c.buy_key, c.sell_key
    assert e.ws_counts['funding_unavailable'] == 1
    assert pair not in e._ws_indep_reject and pair not in e._ws_post_gate_funding_reject
    sim.now[0] += .1
    e.ingest_ws(c)
    assert e.ws_counts['baseline_warming'] == 1


def test_unrelated_invalidation_and_floor_expiry(live):
    e, _, c, _ = live
    bus, now = e.ws_books.bus, e.clock()
    pair = c.buy_key, c.sell_key
    bus.floor_source_key = e._floor_edge_key
    bus.set_pair_floors({pair: (.5, now + 5, False, None)}, now=now)
    bus.enqueue_floor_invalidation({'other'})
    assert bus.has_expired_floor(pair[0], now + 5)
    assert pair not in bus._pair_floors
    assert not bus.has_expired_floor(pair[0], now + 5)


def test_baseline_state_key_rename_invalidates_both_tokens(live):
    e, _, _, state = live
    store = e.store
    store.db.execute('UPDATE baseline_state SET key=? WHERE key=?', ('k1', state['key']))
    before = [store.indep_reject_key_token(key) for key in ('k1', 'k2')]
    store.db.execute("UPDATE baseline_state SET key='k2' WHERE key='k1'")
    after = [store.indep_reject_key_token(key) for key in ('k1', 'k2')]
    assert all(new[4] == old[4] + 1 for old, new in zip(before, after))


def test_p4b1_floor_continuity_left_slide_reverse_and_fx_wake(live, sim, monkeypatch):
    from baseline_fixtures import seed_baseline

    e, legs, _, state = live
    bus, store = e.ws_books.bus, e.store
    forward = sorted(legs, key=lambda i: i.market.exchange)
    pair_fwd = tuple(i.market.key for i in forward)
    pair_rev = pair_fwd[::-1]
    key = state['key']
    now = e.clock()

    # 1. Seed a real 6h+ window whose oldest sample will slide off at now + 10s,
    #    populate WindowCache via hot record_pipeline and verify BOTH directions get floors.
    store.db.execute('DELETE FROM baseline_samples WHERE pair_key=?', (key,))
    base, *venues = key.split('|')
    seed_baseline(store, now, base=base, venues=venues, count=721, spacing=30)
    e.baseline._cache.pin_hot_keys({key})
    with store.baseline_reader() as reader:
        e.baseline._record_key_states([key], now, lambda: True, reader, pipeline=True)
    entry = e.baseline._cache.get(key)
    assert entry is not None and entry.no_future is True and entry.reversed_stats is not None
    # Simulate real wall-clock advancing 1s after record_pipeline(started), sliding past the exact 6h boundary sample.
    sim.now[0] += 1.0
    now = e.clock()
    e.refresh_pair_floors()
    assert pair_fwd in bus._pair_floors and pair_rev in bus._pair_floors
    fm = bus.floor_metrics(now)
    assert fm['valid'] >= 2 and fm['edges'] >= 2
    entry = e.baseline._cache.get(key)

    # 2. Advance clock past first_at + WINDOW_SECONDS (and past 15s floor TTL) with NO new DB writes.
    #    sync_bus_floors must slide in-memory outside store.lock and keep BOTH floors valid.
    sim.now[0] = entry.stats['first_at'] + engine.WINDOW_SECONDS + 5.0
    t_later = e.clock()
    assert not bus._valid_floor(bus._pair_floors[pair_fwd], t_later, bus._fx_version)
    e.sync_bus_floors()
    slid_entry = e.baseline._cache.get(key)
    assert slid_entry.stats['first_at'] >= t_later - engine.WINDOW_SECONDS
    assert slid_entry.no_future is True and slid_entry.reversed_stats is not None
    assert bus._valid_floor(bus._pair_floors[pair_fwd], t_later, bus._fx_version)
    assert bus._valid_floor(bus._pair_floors[pair_rev], t_later, bus._fx_version)

    # 3. Verify sync_bus_fx notifies bus.hub('floor_refresh') OUTSIDE store.lock when FX updates.
    wakes = []
    lock_states = []
    orig_notify = bus.hub.notify

    def spy_notify(kind='candidate'):
        wakes.append(kind)
        lock_states.append(store._lock._is_owned())
        return orig_notify(kind)

    monkeypatch.setattr(bus.hub, 'notify', spy_notify)
    snapshot = dict(e.account_cache.value, external_fx={'USDC': _fx_rows(t_later)})
    e.account_cache.publish(snapshot)
    e.sync_bus_fx()
    assert 'floor_refresh' in wakes
    assert lock_states[wakes.index('floor_refresh')] is False

    # 4. Outer store.lock held (e.g. refresh_accounts) must NOT call hub.notify while holding lock.
    wakes.clear()
    with store.lock:
        e.sync_bus_fx()
    assert 'floor_refresh' not in wakes

    # 5. Wall-clock rollback before floor creation timestamp immediately invalidates the slid floor.
    assert not bus._valid_floor(bus._pair_floors[pair_fwd], t_later - 1.0, bus._fx_version)
    assert bus.has_expired_floor(pair_fwd[0], t_later - 1.0)
    assert pair_fwd not in bus._pair_floors

    # 6. Queued stale invalidation must not be counted as valid in floor_metrics().
    e.sync_bus_floors()
    assert bus.floor_metrics(t_later)['valid'] >= 2
    bus.enqueue_floor_invalidation(None)
    assert bus.floor_metrics(t_later)['valid'] == 0


def test_p4b1_slide_skips_during_inflight_round_and_p4b0(live, sim, monkeypatch):
    from baseline_fixtures import seed_baseline

    e, legs, _, state = live
    store = e.store
    key = state['key']
    now = e.clock()
    store.db.execute('DELETE FROM baseline_samples WHERE pair_key=?', (key,))
    base, *venues = key.split('|')
    seed_baseline(store, now, base=base, venues=venues, count=721, spacing=30)
    e.baseline._cache.pin_hot_keys({key})
    with store.baseline_reader() as reader:
        e.baseline._record_key_states([key], now, lambda: True, reader, pipeline=True)
    entry = e.baseline._cache.get(key)
    t_later = entry.stats['first_at'] + engine.WINDOW_SECONDS + 5.0
    # During inflight_round, slide_cached_for_floors must not mutate cache.
    with e.baseline.inflight_round(t_later - 1.0):
        assert e.baseline.slide_cached_for_floors({key: True}, t_later) == (0, False)
    assert e.baseline._cache.get(key) == entry
    # Under P4B=0, slide_cached_for_floors is a strict no-op.
    monkeypatch.setenv('CROSSEX_OPTW_P4B_FAST_PATH', '0')
    assert e.baseline.slide_cached_for_floors({key: True}, t_later) == (0, False)


def test_p4b1_cas_no_clobber_and_reverse_divzero_isolated(live, sim):
    from baseline_fixtures import seed_baseline

    e, legs, _, state = live
    store = e.store
    key = state['key']
    now = e.clock()
    store.db.execute('DELETE FROM baseline_samples WHERE pair_key=?', (key,))
    base, *venues = key.split('|')
    seed_baseline(store, now, base=base, venues=venues, count=721, spacing=30)
    e.baseline._cache.pin_hot_keys({key})
    with store.baseline_reader() as reader:
        e.baseline._record_key_states([key], now, lambda: True, reader, pipeline=True)
    old_entry = e.baseline._cache.get(key)
    # Concurrent newer revision published into WindowCache must NOT be clobbered by stale CAS write.
    store.add_baseline_samples([(key, int((now + 30) // 30), now + 30, '4')], now + 30, prune=False)
    e.baseline._calculate(key, now + 30, allow_cache_write=True)
    newer = e.baseline._cache.get(key)
    assert newer.revision != old_entry.revision
    res = e.baseline._cache.put_columns(
        key, old_entry.since + 1, now + 1, old_entry.revision, [now], ['0'],
        dict(old_entry.stats), no_future=True, expected_entry=old_entry)
    assert res is None
    assert e.baseline._cache.get(key).revision == newer.revision

    # Speculative reverse precompute on -10000 bps must isolate DivisionByZero, Decimal flags, and preserve forward stats.
    from decimal import DivisionByZero, getcontext
    store.db.execute('DELETE FROM baseline_samples WHERE pair_key=?', (key,))
    seed_baseline(store, now + 60, bps='-10000', base=base, venues=venues, count=361, spacing=30)
    getcontext().flags[DivisionByZero] = False
    with store.baseline_reader() as reader:
        e.baseline._record_key_states([key], now + 60, lambda: True, reader, pipeline=True)
    assert getcontext().flags[DivisionByZero] is False
    dz_entry = e.baseline._cache.get(key)
    assert dz_entry is not None and dz_entry.stats['baseline_bps'] == '-10000'
    assert dz_entry.reversed_stats is None
    sim.now[0] = now + 61
    e.sync_bus_floors()
    assert getcontext().flags[DivisionByZero] is False

    # Preemption: should_yield=True stops before sliding even the first key and returns more=True.
    store.db.execute('DELETE FROM baseline_samples WHERE pair_key=?', (key,))
    seed_baseline(store, now + 120, base=base, venues=venues, count=721, spacing=30)
    with store.baseline_reader() as reader:
        e.baseline._record_key_states([key], now + 120, lambda: True, reader, pipeline=True)
    sim.now[0] = now + 121
    assert e.sync_bus_floors(slide_budget_seconds=1.0, should_yield=lambda: True) is True

    # Wall-clock rollback with shared key: clearing one edge must drop other rolled-back edge and replay cleanly.
    bus = e.ws_books.bus
    forward = sorted(legs, key=lambda i: i.market.exchange)
    pair_fwd = tuple(i.market.key for i in forward)
    pair_rev = pair_fwd[::-1]
    t_now = e.clock()
    bus.set_pair_floors({pair_fwd: (.05, t_now + 15, False, None), pair_rev: (.05, t_now + 15, False, None)}, now=t_now)
    bus.clear_pair_floors([pair_fwd], now=t_now - 1.0)
    assert pair_fwd not in bus._pair_floors and pair_rev not in bus._pair_floors


def test_p4b2_10h_prune_after_pipeline_preserves_floors_slide_and_fast_paths(live, sim):
    from baseline_fixtures import seed_baseline
    from tools.crossex_exec.baseline import (
        BASELINE_SAMPLE_RETENTION_SECONDS, _baseline_revision_clean,
    )

    e, legs, _, state = live
    store = e.store
    bus = e.ws_books.bus
    key = state['key']
    now = e.clock()
    base, *venues = key.split('|')
    forward = sorted(legs, key=lambda i: i.market.exchange)
    pair_fwd = tuple(i.market.key for i in forward)
    pair_rev = pair_fwd[::-1]

    # 准备 6h 窗口 720 条（first_at = now - 21570，确保当前有效且 30s 后触发左端滑窗）+ 4 条 >10h 的待裁剪历史行（分两批真实 SQLite 删除）
    store.db.execute('DELETE FROM baseline_samples WHERE pair_key=?', (key,))
    store.db.execute('DELETE FROM baseline_revision WHERE pair_key=?', (key,))
    seed_baseline(store, now, base=base, venues=venues, count=720, spacing=30)
    old_at = now - BASELINE_SAMPLE_RETENTION_SECONDS - 180.0
    expired_rows = [(key, int((old_at + i * 30) // 30), old_at + i * 30, '2') for i in range(4)]
    store.add_baseline_samples(expired_rows, now, prune=False)

    e.baseline._cache.pin_hot_keys({key})
    with store.baseline_reader() as reader:
        e.baseline._record_key_states([key], now, lambda: True, reader, pipeline=True)
    cached_before = e.baseline._cache.get(key)
    assert cached_before is not None and cached_before.reversed_stats is not None
    rev_before = store.baseline_revision(key)
    assert cached_before.revision == rev_before

    # 模拟 _pipeline_round L1704：在 _record_key_states 写缓存之后先删前 3 条 10h 过期行（保留第 4 条供后续真实二批删除）
    removed = store.prune_expired_baseline_samples(now, max_rows=3, batch_size=64)
    assert removed == 3
    rev_after = store.baseline_revision(key)
    assert rev_after[0] == rev_before[0]
    assert rev_after[1] == rev_before[1] + 3
    assert rev_after[2] < cached_before.since
    assert _baseline_revision_clean(rev_after, cached_before) is True

    # 1) sync_bus_floors 在 10h prune 递增 edited 后仍必须同时发布正反双边地板
    e.sync_bus_floors()
    fm = bus.floor_metrics(now)
    assert fm['active'] == 2 and fm['valid'] == 2
    assert pair_fwd in bus._pair_floors and pair_rev in bus._pair_floors

    # 2) _ws_baseline_ready 必须命中 cached_hit 并产出 out_hint，_try_require_from_hint 命中 reuse_hit
    from tools.crossex_exec.admission import OpeningLimits
    limits = OpeningLimits(e.settings.read()['values'])
    hints = []
    assert e._ws_baseline_ready(base, forward, now, limits=limits, out_hint=hints) is True
    assert len(hints) == 1
    assert hints[0].revision == rev_after
    before_hits = e.baseline.diag_metrics().get('reuse_hit', 0)
    req_state = e.baseline.require(base, forward[0].market.exchange, forward[1].market.exchange,
                                   persist_unchanged=False, _hint=hints[0])
    assert req_state['ready'] is True
    assert e.baseline.diag_metrics().get('reuse_hit', 0) == before_hits + 1

    # 2b) 若在 hint 生成与 require 之间又发生一次 10h prune，_try_require_from_hint 依然安全命中
    from tools.crossex_exec.baseline import VerifiedBaselineHint
    older_hint = VerifiedBaselineHint(
        hints[0].key, hints[0].is_v2, hints[0].reverse, rev_before, hints[0].context,
        hints[0].since, hints[0].until, hints[0].no_future, hints[0].stats, hints[0].reversed_stats,
        hints[0].stamps_bytes, hints[0].baseline, hints[0].store,
    )
    req_state2 = e.baseline.require(base, forward[0].market.exchange, forward[1].market.exchange,
                                    persist_unchanged=False, _hint=older_hint)
    assert req_state2['ready'] is True
    assert e.baseline.diag_metrics().get('reuse_hit', 0) == before_hits + 2

    # 3) short_window_assessment 走 _verified_revision 缓存切片零回退
    e.baseline.short_window_assessment(base, forward[0].market.exchange, forward[1].market.exchange,
                                       '25', now=now, baseline_6h_bps=req_state['baseline_bps'])
    orig_bw = store.baseline_window
    calls = []
    def fail_bw(*args, **kwargs):
        calls.append(args)
        return orig_bw(*args, **kwargs)
    store.baseline_window = fail_bw
    try:
        short_res = e.baseline.short_window_assessment(
            base, forward[0].market.exchange, forward[1].market.exchange,
            '25', now=now, baseline_6h_bps=req_state['baseline_bps'])
        assert short_res['active'] is True
        assert calls == []
    finally:
        store.baseline_window = orig_bw

    # 4) 左端样本过期后，slide_cached_for_floors 在 edited 递增态下仍可零 SQL 滑窗并维持双边地板
    t_later = cached_before.stats['first_at'] + engine.WINDOW_SECONDS + 5.0
    sim.now[0] = t_later
    slid, more = e.baseline.slide_cached_for_floors({key: True}, t_later)
    assert slid == 1 and more is False
    after_slide = e.baseline._cache.get(key)
    assert after_slide.revision == rev_after and after_slide.no_future is True
    assert after_slide.reversed_stats is not None
    e.sync_bus_floors()
    fm2 = bus.floor_metrics(t_later)
    assert fm2['active'] == 2 and fm2['valid'] == 2

    # 5) 真实第二批 10h 过期行裁剪后，_read_window 必须零 baseline_window 回退返回当前 SQLite revision
    removed2 = store.prune_expired_baseline_samples(t_later, max_rows=10, batch_size=64)
    assert removed2 == 1
    rev_after2 = store.baseline_revision(key)
    assert rev_after2[0] == rev_after[0] and rev_after2[1] == rev_after[1] + 1
    bw_calls = []
    def spy_bw(*args, **kwargs):
        bw_calls.append(args)
        return orig_bw(*args, **kwargs)
    store.baseline_window = spy_bw
    try:
        st_ok = e.baseline.status(base, forward[0].market.exchange, forward[1].market.exchange,
                                  t_later + 1.0, persist_unchanged=False)
    finally:
        store.baseline_window = orig_bw
    assert st_ok['ready'] is True
    assert bw_calls == []
    assert e.baseline._cache.get(key).revision == rev_after2


def test_p4b2_clean_revision_rejects_in_window_edits_inserts_rollback_and_p4b0(live, monkeypatch):
    from baseline_fixtures import seed_baseline
    from tools.crossex_exec.baseline import _baseline_revision_clean

    e, legs, _, state = live
    store = e.store
    bus = e.ws_books.bus
    key = state['key']
    now = e.clock()
    base, *venues = key.split('|')

    store.db.execute('DELETE FROM baseline_samples WHERE pair_key=?', (key,))
    store.db.execute('DELETE FROM baseline_revision WHERE pair_key=?', (key,))
    seed_baseline(store, now, base=base, venues=venues, count=720, spacing=30)
    e.baseline._cache.pin_hot_keys({key})
    with store.baseline_reader() as reader:
        e.baseline._record_key_states([key], now, lambda: True, reader, pipeline=True)
    entry = e.baseline._cache.get(key)
    i0, e0, _ = entry.revision

    # 负例矩阵：任何窗口内/边界删除、新增、edited 回退、bool/int 别名、NaN 或非法类型均必须严格拒绝
    assert _baseline_revision_clean((i0, e0 + 1, entry.since - 0.001), entry) is True
    assert _baseline_revision_clean((i0, e0 + 1, entry.since), entry) is False          # 精确边界拒绝
    assert _baseline_revision_clean((i0, e0 + 1, entry.since + 10.0), entry) is False   # 窗口内删除拒绝
    assert _baseline_revision_clean((i0 + 1, e0 + 1, entry.since - 100.0), entry) is False  # 新增样本拒绝
    assert _baseline_revision_clean((i0, e0 - 1, entry.since - 100.0), entry) is False  # edited 回退拒绝
    assert _baseline_revision_clean((i0, e0, entry.since - 100.0), entry) is False      # edited 未增但值异拒绝
    assert _baseline_revision_clean((i0, e0 + 1, float('nan')), entry) is False         # NaN 拒绝
    assert _baseline_revision_clean((i0, e0 + 1, None), entry) is False                 # None edited_at 拒绝
    assert _baseline_revision_clean((i0, True, entry.since - 100.0), entry) is False    # bool 拒绝
    assert _baseline_revision_clean((i0, False, None), entry) is False                  # bool/int 相等别名拒绝
    nan_val = float('nan')
    assert _baseline_revision_clean((i0, e0, nan_val), type('E', (), {'revision': (i0, e0, nan_val), 'since': entry.since})()) is False
    assert _baseline_revision_clean(None, entry) is False

    # 关开关 CROSSEX_OPTW_P4B_FAST_PATH=0 必须严格退回精确相等（并在真实 _ws_baseline_ready / _read_window 生效）
    monkeypatch.setenv('CROSSEX_OPTW_P4B_FAST_PATH', '0')
    assert _baseline_revision_clean((i0, e0 + 1, entry.since - 100.0), entry) is False
    assert _baseline_revision_clean(entry.revision, entry) is True
    assert e.baseline._verified_current_revision(store, key, type('E', (), {'revision': (i0, e0 - 1, None), 'since': entry.since})()) is None
    monkeypatch.setenv('CROSSEX_OPTW_P4B_FAST_PATH', '1')

    # 真实 SQLite 窗口内删除（at >= entry.since）后 sync_bus_floors 必须拒绝该键并清空地板
    from tools.crossex_exec.baseline import BASELINE_SAMPLE_RETENTION_SECONDS
    old_at = now - BASELINE_SAMPLE_RETENTION_SECONDS - 120.0
    store.add_baseline_samples([(key, int(old_at // 30), old_at, '2')], now, prune=False)
    with store.baseline_reader() as reader:
        e.baseline._record_key_states([key], now, lambda: True, reader, pipeline=True)
    entry = e.baseline._cache.get(key)
    e.sync_bus_floors()
    assert bus.floor_metrics(now)['active'] == 2
    store.db.execute(
        'DELETE FROM baseline_samples WHERE rowid IN '
        '(SELECT rowid FROM baseline_samples WHERE pair_key=? AND at >= ? LIMIT 1)',
        (key, entry.since),
    )
    store.db.commit()
    rev_dirty = store.baseline_revision(key)
    assert rev_dirty[2] >= entry.since
    assert _baseline_revision_clean(rev_dirty, entry) is False
    e.sync_bus_floors()
    assert bus.floor_metrics(now)['active'] == 0

    # 先发生真实窗口内删除（edited_at >= entry.since），随后真实裁剪 10h 旧行：SQLite max(edited_at) 仍 >= entry.since，必须持续拒绝
    assert store.prune_expired_baseline_samples(now, max_rows=10, batch_size=64) == 1
    rev_dirty2 = store.baseline_revision(key)
    assert rev_dirty2[1] == rev_dirty[1] + 1 and rev_dirty2[2] >= entry.since
    assert _baseline_revision_clean(rev_dirty2, entry) is False




