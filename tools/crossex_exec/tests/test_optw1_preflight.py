"""Exercise preflight via the coordinator's real WS review and candidate bus."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from tools.fill_sim.core import dec
from tools.crossex_exec.prewarm import Prewarmer
from test_crossex_phase2_wp25a_data_prewarm import (
    _hl_meta, _lighter_details, _lighter_funding_rates, _lighter_funding_history,
)
from test_engine import oi_payloads
from test_phase1_wp2 import sim
from test_phase3_direct_drive import feed


@pytest.fixture
def review(sim, monkeypatch):
    monkeypatch.setenv('CROSSEX_OPTW_REJECT_PREFLIGHT', '1')
    sim.trigger()
    engine = sim.engine
    legs = list(sim.market.mapping.values())
    books = sim.market.books(legs)
    for book in books:
        book.asks = [[str(dec(book.bids[0][0]) + dec('.01')), '10']]
    with patch('time.time', side_effect=engine.clock):
        ws = feed(engine, books, mode=1)
        candidate = ws.bus.pop()
        assert candidate is not None
        state = engine._require_pair_baseline(legs[0].base, legs)
        assert state['ready'] and not state['blocked']
        yield engine, legs, candidate, state


def withdraw(hot, key, reason):
    if reason == 'oi_missing':
        return hot.oi.pop(key)
    if reason == 'funding_diff':
        hot.current[key]['rate'] = '.02'
    elif reason == 'funding_unknown_or_near':
        hot.current[key]['next'] = hot.market.clock() + 10
    elif reason == 'funding_blacklist':
        start, end, series = hot.history[key]
        hot.history[key] = start, end, tuple((t, dec('.01')) for t, _ in series)
    else:
        return hot.current.pop(key)


@pytest.mark.parametrize('reason', [
    'funding_unavailable', 'funding_diff', 'funding_unknown_or_near', 'funding_blacklist', 'oi_missing',
])
def test_reject_before_baseline_and_depth_without_starving_prewarm(review, monkeypatch, reason):
    engine, legs, candidate, _ = review
    hot = engine.prewarmer
    withdraw(hot, legs[1].market.key, reason)
    hot.hot.clear()
    engine.requested_markets.clear()
    prioritize = Mock(wraps=hot.prioritize)
    monkeypatch.setattr(hot, 'prioritize', prioritize)
    for owner, name in ((engine.baseline, '_calculate'), (engine.baseline, 'status'),
                        (engine, 'fees_for'), (engine.accounts, 'check_instruments'),
                        (engine.ws_books, 'read_books')):
        monkeypatch.setattr(owner, name, lambda *a, **kw: pytest.fail('unexpected heavy review'))
    sql = []
    engine.store.db.set_trace_callback(sql.append)
    try:
        assert engine.ingest_ws(candidate) is None
    finally:
        engine.store.db.set_trace_callback(None)
    assert not any('FROM BASELINE_SAMPLES ' in s.upper() for s in sql)
    assert set(engine.requested_markets) == set(hot.hot) == {i.market.key for i in legs}
    assert prioritize.call_count == 2  # ingress plus the resolved WS legs in review
    assert engine.ws_counts[reason] == 1
    diag = engine.ws_diag_metrics()
    assert diag['counts']['preflight_rejected'] == diag['review_by_reason'][reason]['count'] == 1
    counts = {stage: row['count'] for stage, row in diag['review_stages_ms'].items()}
    assert counts == dict(pre_baseline=1, preflight=1, baseline=0, post_baseline=0)
    assert diag['preflight_sql_counts'] == dict(baseline_state=1, baseline_revision=1)
    assert sum('baseline_state' in s for s in sql) == 1
    assert sum('baseline_revision' in s for s in sql) == 1
    assert not any(s.strip().upper() == 'BEGIN' for s in sql)


@pytest.mark.parametrize('reason', ['baseline_warming', 'structural_spread', 'pair_cooldown'])
def test_baseline_precedes_missing_funding(review, reason):
    engine, legs, candidate, state = review
    withdraw(engine.prewarmer, legs[1].market.key, 'funding_unavailable')
    if reason == 'baseline_warming':
        # Even a previously ready primary-key row is insufficient after a deletion.
        engine.store.db.execute('DELETE FROM baseline_samples WHERE pair_key=?', (state['key'],))
    elif reason == 'structural_spread':
        engine.store.save_baseline_state(dict(state, blocked=True))
    else:
        engine.store.set_meta('pair_cooldowns', {state['key']: engine.clock() + 60})
    with patch.object(engine, '_check_ws_preflight', side_effect=AssertionError):
        engine.ingest_ws(candidate)
    assert engine.ws_counts[reason] == 1
    assert not engine.ws_diag_counts['preflight_rejected']


@pytest.mark.parametrize('enabled', [False, True])
def test_unchanged_book_and_config_revision(review, monkeypatch, enabled):
    engine, legs, candidate, _ = review
    key = candidate.buy_key, candidate.sell_key
    monkeypatch.setenv('CROSSEX_OPTW_REJECT_PREFLIGHT', str(int(enabled)))
    withdraw(engine.prewarmer, legs[0].market.key, 'funding_unavailable')
    with patch.object(engine.baseline, 'status', wraps=engine.baseline.status) as status:
        engine.ingest_ws(candidate)
        assert status.call_count == int(not enabled)
        engine.settings.update({'min_excess_bps': 12}, source='admin_api')
        engine.ingest_ws(candidate)
        with engine.prewarmer.lock:
            engine.prewarmer.funding_versions[key[0]] += 1
        engine.ingest_ws(candidate)
        engine.ingest_ws(candidate)
    assert engine.ws_counts['funding_unavailable'] == (3 if enabled else 1)
    assert engine.ws_diag_counts['dedup_skipped'] == (1 if enabled else 3)
    if not enabled:
        assert engine._ws_recent[key] == (candidate.token.epochs, candidate.token.revisions)
        assert not engine._ws_preflight_retry


def publish(hot, inst, kind):
    now = hot.market.clock()
    if kind == 'oi_missing':
        data = oi_payloads([inst], now)[0][0]
        job = ('bitget', 'oi', inst.market.raw_symbol)
    else:
        data = dict(code='00000', data=[dict(symbol=inst.market.raw_symbol, fundingRate='0',
                                             nextUpdate=int((now + 10000)*1000), fundingRateInterval='8')])
        job = ('bitget', 'funding', '')
    with patch.object(hot.market, 'client', SimpleNamespace(fetch=lambda *_: data), create=True):
        hot._fetch(job)


@pytest.mark.parametrize('reason', ['oi_missing', 'funding_unavailable'])
@pytest.mark.parametrize('age', [0, 1, 1.001, -.01])
def test_publication_retries_original_candidate_only_while_fresh(review, sim, reason, age):
    engine, legs, candidate, _ = review
    hot, bus = engine.prewarmer, engine.ws_books.bus
    inst = next(i for i in legs if i.market.exchange == 'bitget')
    key = inst.market.key
    withdraw(hot, key, reason)
    engine.ingest_ws(candidate)
    assert engine.ws_counts[reason] == 1
    before, = hot.preflight_versions([key])
    sim.now[0] = candidate.received_at + age
    publish(hot, inst, reason)
    after, = hot.preflight_versions([key])
    index = int(reason == 'oi_missing')
    assert after[index] > before[index]
    assert not engine._ws_preflight_retry
    if not 0 <= age <= 1:
        assert bus.pop() is None
        assert engine.ws_diag_counts['stale_dropped'] == 1
        return
    retry = bus.pop()
    assert retry is candidate
    engine.ingest_ws(retry)
    assert engine.ws_counts['qualified'] == 1, engine.ws_counts
    engine.ingest_ws(retry)
    assert engine.ws_diag_counts['dedup_skipped'] == 1


def test_publication_during_registration_is_not_lost(review, monkeypatch):
    engine, legs, candidate, _ = review
    inst = next(i for i in legs if i.market.exchange == 'bitget')
    withdraw(engine.prewarmer, inst.market.key, 'oi_missing')
    remember = engine._remember_ws_preflight

    def publish_first(candidate, legs):
        publish(engine.prewarmer, inst, 'oi_missing')
        remember(candidate, legs)

    monkeypatch.setattr(engine, '_remember_ws_preflight', publish_first)
    engine.ingest_ws(candidate)
    assert engine.ws_counts['oi_missing'] == 1
    assert engine.ws_books.bus.pop() is candidate


def test_retry_capacity_and_expiry(review, sim):
    engine, legs, candidate, _ = review
    for n in range(65):
        engine._remember_ws_preflight(replace(candidate, buy_key=str(n)), legs)
    assert len(engine._ws_preflight_retry) == 64
    assert ('0', candidate.sell_key) not in engine._ws_preflight_retry
    sim.now[0] += 1.01
    engine._ws_prewarm_updated(engine.prewarmer, {candidate.sell_key})
    assert not engine._ws_preflight_retry and engine.ws_books.bus.pop() is None
    assert engine.ws_diag_counts['stale_dropped'] == 64


@pytest.mark.parametrize('enabled', [False, True])
def test_qualified_candidate_runs_full_review(review, monkeypatch, enabled):
    engine, _, candidate, _ = review
    engine.phase3_mode, engine.phase3_env = 3, '3'
    monkeypatch.setenv('CROSSEX_OPTW_REJECT_PREFLIGHT', str(int(enabled)))
    with (patch.object(engine, '_require_pair_baseline', wraps=engine._require_pair_baseline) as baseline,
          patch.object(engine, 'fees_for', wraps=engine.fees_for) as fees,
          patch.object(engine, 'opening_review', wraps=engine.opening_review) as opening):
        pair = engine.ingest_ws(candidate)
    assert pair and pair['state'] == 'OPEN', engine.ws_counts
    assert len(engine.store.all_orders(pair_id=pair['id'])) == 2
    assert baseline.called and fees.called and opening.called and engine.accounts.check_instruments.called
    stages = engine.ws_diag_metrics()['review_stages_ms']
    assert {k: v['count'] for k, v in stages.items()} == dict(
        pre_baseline=1, preflight=int(enabled), baseline=1, post_baseline=1)


def test_oi_revoked_after_preflight_is_rechecked(review, monkeypatch):
    engine, legs, candidate, _ = review
    require = engine._require_pair_baseline

    def revoke(*args, **kwargs):
        withdraw(engine.prewarmer, legs[1].market.key, 'oi_missing')
        return require(*args, **kwargs)

    monkeypatch.setattr(engine, '_require_pair_baseline', revoke)
    engine.ingest_ws(candidate)
    assert engine.ws_counts['oi_missing'] == 1
    assert not engine.ws_diag_counts['preflight_rejected'] and not engine.store.all_orders()


def test_preflight_oi_only_requires_routed_legs(review):
    engine, legs, _, _ = review
    unrouted = replace(legs[0], market=replace(legs[0].market, exchange='aster'))
    with patch.object(engine, '_phase3_funding', return_value=engine.prewarmer.funding(legs, engine.clock())):
        engine._check_ws_preflight([unrouted, legs[1]], engine.opening_limits)
        with patch.object(engine.prewarmer, 'interests', side_effect=AssertionError):
            engine._check_ws_preflight([unrouted, unrouted], engine.opening_limits)


def test_dex_publication_revocation_and_residency_versions(review):
    engine, legs, _, _ = review
    hl, lt = [replace(legs[0], market=replace(legs[0].market, exchange=venue, raw_symbol='BTC'),
                      spec=replace(legs[0].spec, quote='USDC')) for venue in ('hyperliquid', 'lighter')]
    rates, details, routing = _lighter_funding_rates(), _lighter_details(), {'BTC': 7}
    history = _lighter_funding_history(engine.clock())

    def fetch(url):
        if 'funding-rates' in url:
            return rates
        return details if 'orderBookDetails' in url else history

    market = SimpleNamespace(clock=engine.clock, lighter_routing=lambda: dict(routing),
                             fetch_hl_info=lambda _: _hl_meta(), fetch_lighter=fetch)
    hot = Prewarmer(market, None, [hl, lt])
    notices = []

    def notified(keys):
        assert hot.lock.acquire(blocking=False)
        hot.lock.release()
        notices.append(set(keys))
        raise RuntimeError('callback failure')

    hot.set_update_callback(notified)
    keys = hl.market.key, lt.market.key
    for job in [('hyperliquid', 'funding', ''), ('lighter', 'funding', ''),
                ('lighter', 'history', 'BTC'), ('lighter', 'oi', '')]:
        hot._fetch(job)
    assert notices == [{keys[0]}, {keys[1]}, {keys[1]}, {keys[1]}]
    before = hot.preflight_versions(keys)
    assert all(f > 0 and oi > 0 for f, oi, _ in before)
    routing['BTC'] = rates['funding_rates'][0]['market_id'] = 8
    hot._fetch(('lighter', 'funding', ''))
    assert keys[1] not in hot.oi and keys[1] not in hot.history
    after = hot.preflight_versions(keys)
    assert after[0] == before[0] and all(after[1][n] > before[1][n] for n in (0, 1))
    routing.clear()
    hot._fetch(('lighter', 'history', 'BTC'))
    assert hot.preflight_versions(keys)[1][0] > after[1][0]
    # Same market key with a changed instrument identity resets only that leg.
    before = hot.preflight_versions(keys)
    hl = replace(hl, mapping_id='new-hl-mapping')
    hot.reconcile([hl, lt])
    after = hot.preflight_versions(keys)
    assert all(after[0][n] > before[0][n] for n in (0, 1, 2))
    assert after[1] == before[1]
    before = hot.preflight_versions(keys)
    hot.reconcile([])
    removed = hot.preflight_versions(keys)
    hot.reconcile([hl, lt])
    restored = hot.preflight_versions(keys)
    for old, gone, new in zip(before, removed, restored):
        assert gone[2] == 0 and new[2] > old[2]
        assert all(old[n] < gone[n] < new[n] for n in (0, 1))


def test_baseline_not_flat_precedes_missing_funding(review):
    engine, legs, candidate, state = review
    engine.store.db.execute("UPDATE baseline_samples SET bps='30' WHERE pair_key=?", (state['key'],))
    updated = engine._require_pair_baseline(legs[0].base, legs)
    assert updated['ready'] and not updated['blocked'] and updated['baseline_bps'] == '30'
    engine.settings.update({'max_baseline_bps': 20}, source='admin_api')
    withdraw(engine.prewarmer, legs[1].market.key, 'funding_unavailable')
    with patch.object(engine, '_check_ws_preflight', side_effect=AssertionError):
        engine.ingest_ws(candidate)
    assert engine.ws_counts['baseline_not_flat'] == 1
    assert not engine.ws_diag_counts['preflight_rejected']


def test_full_bus_retry_does_not_evict_fresher_candidate(review):
    engine, legs, candidate, _ = review
    hot, bus = engine.prewarmer, engine.ws_books.bus
    inst = next(i for i in legs if i.market.exchange == 'bitget')
    withdraw(hot, inst.market.key, 'oi_missing')
    engine.ingest_ws(candidate)
    assert engine.ws_counts['oi_missing'] == 1
    fresher = []
    with bus._lock:
        for n in range(bus.capacity):
            item = replace(candidate, buy_key=f'fresh-{n}', sell_key=f'sell-{n}',
                           received_at=candidate.received_at + 0.2,
                           enqueued_at=candidate.received_at + 0.2,
                           updated_at=candidate.received_at + 0.2)
            bus._pending[(item.buy_key, item.sell_key)] = item
            fresher.append((item.buy_key, item.sell_key))
    publish(hot, inst, 'oi_missing')
    with bus._lock:
        pending = set(bus._pending)
    assert set(fresher) == pending
    assert (candidate.buy_key, candidate.sell_key) not in pending
    # Retry item stays queued in _ws_retry_ready and enters bus once a slot frees up!
    assert (candidate.buy_key, candidate.sell_key) in engine._ws_retry_ready
    with bus._lock:
        bus._pending.popitem(last=False)
    engine._drain_ws_preflight_retries()
    with bus._lock:
        assert (candidate.buy_key, candidate.sell_key) in bus._pending
    assert (candidate.buy_key, candidate.sell_key) not in engine._ws_retry_ready


def test_persisted_stale_flat_does_not_mask_live_baseline_not_flat(review, sim):
    engine, legs, candidate, state = review
    now = engine.clock()
    # Persisted baseline_state at now-30 still says 0 bps, while at now live samples + WindowCache
    # drift to 30 bps (> max 20 bps) under persist_unchanged=False!
    pk = state['key']
    t0 = now - 30.0
    engine.store.db.execute("DELETE FROM baseline_samples WHERE pair_key=?", (pk,))
    rows = [(pk, int((t0 - 21600 + i * 30) // 30), t0 - 21600 + i * 30, '0' if i < 361 else '30') for i in range(721)]
    engine.store.add_baseline_samples(rows, t0)
    engine.baseline._cache.entries.clear()
    st0 = engine.baseline.status('BTC', 'binance', 'bitget', t0)
    assert st0['baseline_bps'] == '0'
    engine.store.add_baseline_samples([(pk, int(now // 30), now, '30')], now)
    curr = engine.baseline.require('BTC', 'binance', 'bitget', persist_unchanged=False)
    assert curr['baseline_bps'] == '30' and engine.store.baseline_state(pk)['baseline_bps'] == '0'
    engine.settings.update({'max_baseline_bps': 20}, source='admin_api')
    withdraw(engine.prewarmer, legs[1].market.key, 'funding_unavailable')
    with patch.object(engine, '_check_ws_preflight', side_effect=AssertionError):
        engine.ingest_ws(candidate, now=now)
    assert engine.ws_counts['baseline_not_flat'] == 1
    assert not engine.ws_diag_counts['preflight_rejected']
