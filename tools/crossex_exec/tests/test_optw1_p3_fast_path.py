"""P3 regression checks through the WS coordinator and the persisted risk journal."""
from contextlib import closing
from dataclasses import replace
from decimal import FloatOperation, Inexact, localcontext
import os
from pathlib import Path
import sqlite3
import threading
from unittest.mock import MagicMock, Mock, patch

import pytest

from tools.crossex_exec import engine, external_fx, limits, program_risk
from tools.crossex_exec.baseline import Baseline
from tools.crossex_exec.__main__ import Phase3Coordinator
from tools.crossex_exec.ownership import ProgramOwnership
from tools.crossex_exec.storage import Store
from test_engine import oi_payloads
from test_optw1_p2_fast_review import VALUES, calls_to, require_program_proof, risk
from test_optw1_preflight import publish, review, withdraw
from test_phase1_wp2 import sim


FAST = 'CROSSEX_OPTW_P3_FAST_PATH'


@pytest.fixture
def live_review(review, monkeypatch):
    e, legs, candidate, state = review
    monkeypatch.setenv(FAST, '1')
    e.phase3_mode, e.phase3_env = 3, '3'
    return e, legs, candidate, state


@pytest.fixture
def warm_risk(risk, monkeypatch):
    monkeypatch.setenv(FAST, '1')
    return risk


def next_tick(c, step=1):
    return replace(c, token=replace(c.token, revisions=tuple(i + step for i in c.token.revisions)))


@pytest.mark.parametrize('reason', ['funding_unavailable', 'funding_diff', 'funding_unknown_or_near'])
@pytest.mark.parametrize('post', [False, True])
def test_revisions_skip_baseline_and_refresh_retry(live_review, monkeypatch, reason, post):
    e, legs, c, _ = live_review
    key = c.buy_key, c.sell_key
    if post:
        monkeypatch.setattr(e, '_ws_baseline_ready', lambda *args: False)
        e.settings.update({'watch_window_seconds': 5}, source='admin_api')
    inst = next(i for i in legs if i.market.exchange == 'bitget')
    withdraw(e.prewarmer, inst.market.key, reason)
    e.ingest_ws(c)
    assert e.ws_counts[reason] == 1 and e._ws_indep_reject[key].reason == reason
    sql = []
    e.store.db.set_trace_callback(sql.append)
    try:
        with patch.object(e.baseline, 'status', wraps=e.baseline.status) as status:
            for step in (1, 2):
                latest = next_tick(c, step)
                e.ingest_ws(latest)
                assert e._ws_preflight_retry[key][0] is latest
                assert e.ws_diag_counts['dedup_skipped'] == step
            status.assert_not_called()
    finally:
        e.store.db.set_trace_callback(None)
    assert not any('baseline_state' in s.lower() for s in sql)
    publish(e.prewarmer, inst, reason)
    assert key not in e._ws_indep_reject and e.ws_books.bus.pop() is latest


@pytest.mark.parametrize('edge', ['future_cap', 'future_history', 'history_ok', 'funding_blacklist', 'oi_missing'])
def test_transient_rejections(live_review, sim, edge):
    e, legs, c, _ = live_review
    hot, key = e.prewarmer, legs[1].market.key
    start, end, series = hot.history[key]
    if edge == 'future_cap':
        hot.current[key]['captured_at'] = e.clock() + .5
    elif edge == 'future_history':
        hot.history[key] = e.clock() + .5, end, series
    elif edge == 'history_ok':
        hot.history[key] = start, end, ()
    else:
        withdraw(hot, key, edge)
    if edge == 'oi_missing':
        with patch.object(e, '_ws_baseline_ready', return_value=False):
            e.ingest_ws(c)
    else:
        e.ingest_ws(c)
    reason = ('funding_unavailable' if edge.startswith('future') else
              'funding_unknown_or_near' if edge == 'history_ok' else edge)
    assert e.ws_counts[reason] == 1 and not e._ws_indep_reject
    if edge.startswith('future'):
        sim.now[0] += .5
        assert len(hot.funding(legs, e.clock())) == 2


@pytest.mark.parametrize('change', ['settings', 'cooldown', 'blocked', 'delete', 'stop', 'rollback', 'settle'])
def test_same_book_rechecks_invalidated_reject(live_review, sim, monkeypatch, change):
    e, legs, c, state = live_review
    key = c.buy_key, c.sell_key
    if change == 'rollback':
        sim.now[0] += .25
    reason = 'funding_unknown_or_near' if change == 'settle' else 'funding_diff'
    withdraw(e.prewarmer, legs[1].market.key, reason)
    e.ingest_ws(c)
    assert key in e._ws_indep_reject
    if change == 'settings':
        e.settings.update({'min_excess_bps': 12}, source='admin_api')
    elif change == 'cooldown':
        e.store.set_meta('pair_cooldowns', {state['key']: e.clock()+60})
    elif change == 'blocked':
        e.store.save_baseline_state(dict(state, blocked=True))
    elif change == 'delete':
        e.store.db.execute('DELETE FROM baseline_samples WHERE pair_key=?', (state['key'],))
    elif change == 'stop':
        e._stop_epoch += 1
    elif change == 'rollback':
        sim.now[0] -= .25
    else:
        sim.now[0] = float(e._ws_indep_reject[key].until)
        c = replace(c, received_at=e.clock())
        # Keep the ingress gates fresh to isolate the unchanged-book dedup gate.
        monkeypatch.setattr(e, '_ws_snapshot', Mock(return_value=(None, c.token)))
    e.ingest_ws(c)
    assert e.ws_diag_counts['dedup_skipped'] == 0
    if change == 'settle':
        assert e.ws_counts['funding_unavailable'] == 1
    else:
        expected = {'cooldown': 'pair_cooldown', 'blocked': 'structural_spread',
                    'delete': 'baseline_warming'}.get(change, reason)
        assert e.ws_counts[expected] == (2 if expected == reason else 1)


@pytest.mark.parametrize('switch', [FAST, 'CROSSEX_OPTW_REJECT_PREFLIGHT'])
def test_disabled_ws_cache(live_review, monkeypatch, switch):
    e, legs, c, _ = live_review
    monkeypatch.setenv(switch, '0')
    withdraw(e.prewarmer, legs[0].market.key, 'funding_diff')
    for tick in [c, next_tick(c)]:
        e.ingest_ws(tick)
    assert not e._ws_indep_reject and e.ws_counts['funding_diff'] == 2


def test_ws_cache_respects_environment_switch(review):
    e, legs, c, _ = review
    e.phase3_mode, e.phase3_env = 3, '3'
    withdraw(e.prewarmer, legs[1].market.key, 'funding_diff')
    e.ingest_ws(c)
    e.ingest_ws(next_tick(c))
    enabled = os.environ.get(FAST, '1') != '0'
    assert bool(e._ws_indep_reject) == enabled
    assert e.ws_counts['funding_diff'] == (1 if enabled else 2)


def test_funding_inexact_rejection_recovers(live_review):
    e, legs, c, _ = live_review
    row = e.prewarmer.current[legs[1].market.key]
    row.update(rate='.00001', interval=28801)
    with localcontext() as ctx:
        ctx.traps[Inexact] = True
        e.ingest_ws(c)
    assert e.ws_counts['funding_diff'] == 1 and not e._ws_indep_reject
    with patch.object(e, 'opening_review', wraps=e.opening_review) as opening:
        e.ingest_ws(next_tick(c))
    assert e.ws_counts['funding_diff'] == 1 and not e.ws_diag_counts['dedup_skipped']
    assert e.ws_diag_counts['preflight_rejected'] == 1
    opening.assert_called_once()


def test_funding_reject_is_bound_to_decimal_context(live_review):
    e, legs, c, _ = live_review
    withdraw(e.prewarmer, legs[1].market.key, 'funding_diff')
    e.ingest_ws(c)
    key = c.buy_key, c.sell_key
    before = e._ws_indep_reject[key]
    with localcontext() as ctx:
        ctx.prec += 1
        e.ingest_ws(c)
    assert e.ws_counts['funding_diff'] == 2 and not e.ws_diag_counts['dedup_skipped']
    assert e._ws_indep_reject[key].ctx != before.ctx


@pytest.mark.parametrize('edge,reason,next_reason,seconds', [
    ('ttl', 'funding_diff', 'funding_unavailable', 1),
    ('settlement', 'funding_unknown_or_near', 'funding_unavailable', 5),
    ('oi', 'funding_unknown_or_near', 'oi_missing', 1),
])
def test_funding_reject_stops_at_evidence_expiry(live_review, sim, monkeypatch, edge, reason, next_reason, seconds):
    e, legs, c, _ = live_review
    key = c.buy_key, c.sell_key
    now = e.clock()
    withdraw(e.prewarmer, legs[1].market.key, reason)
    if edge == 'ttl':
        e.prewarmer.current[legs[1].market.key]['captured_at'] = now - 59
    elif edge == 'oi':
        e.settings.update({'watch_window_seconds': 0}, source='admin_api')
        for inst, rows in zip(legs, oi_payloads(legs, now - 299)):
            e.prewarmer.oi[inst.market.key] = rows
    e.ingest_ws(c)
    assert e._ws_indep_reject[key].until == now + seconds
    sim.now[0] += seconds + .001
    monkeypatch.setattr(e, '_ws_snapshot', Mock(return_value=(None, c.token)))
    e.ingest_ws(replace(next_tick(c), received_at=e.clock(), enqueued_at=e.clock()))
    assert e.ws_counts[next_reason] == 1 and not e.ws_diag_counts['dedup_skipped']


def test_unrelated_ingress_does_not_sample_reject_token(live_review, monkeypatch):
    e, legs, c, _ = live_review
    withdraw(e.prewarmer, legs[1].market.key, 'funding_diff')
    e.ingest_ws(c)
    other_legs = [replace(i, market=replace(i.market, raw_symbol='OTHERUSDT')) for i in legs]
    buy, sell = (i.market.key for i in other_legs)
    e.ws_markets.update(zip((buy, sell), other_legs))
    other = replace(c, buy_key=buy, sell_key=sell)
    assert (c.buy_key, c.sell_key) in e._ws_indep_reject
    # Pass the book gates and isolate the ingress probe from normal review sampling.
    monkeypatch.setattr(e, 'ws_covered', Mock(return_value=True))
    monkeypatch.setattr(e, '_ws_snapshot', Mock(return_value=(None, c.token)))
    monkeypatch.setattr(e, '_review_claimed', Mock())
    with calls_to(Store.mutation_token) as samples:
        e.ingest_ws(other)
    e._review_claimed.assert_called_once()
    assert not samples


def check(e):
    return e.check_new_risk(VALUES, return_snapshot=False)


def test_republication_halts_before_cached_funding_reject(live_review, sim):
    e, legs, c, _ = live_review
    withdraw(e.prewarmer, legs[1].market.key, 'funding_diff')
    e.ingest_ws(c)
    assert e._ws_indep_reject
    sim.data['equity_by_venue']['bitget'] = '1'
    e.account_cache.publish(sim.snapshot())
    with patch.object(e, 'flatten_all') as flatten:
        e.ingest_ws(c)
    flatten.assert_called_once_with('account_equity_drop')
    assert e.store.meta('state') == 'HALTING' and not e._ws_indep_reject


@pytest.mark.parametrize('external', [True, False])
def test_attributed_debts_never_skip_equity_review(warm_risk, monkeypatch, external):
    e, clock, _ = warm_risk
    e.store.set_meta('external_income', dict(e.store.meta('external_income'), external_fx={}))
    assert check(e) is None and e._risk_pass_cache
    debt = dict(route='crossex', exchange_type='BINANCE', coin='USDT', liability='2')
    attribution = dict(external=[debt] if external else [], blocking=[] if external else [debt])
    monkeypatch.setattr(limits, 'debt_attribution', lambda *args: attribution)
    clock[0] += .25
    with calls_to(limits.HardLimits.check_equity_details) as checks:
        for _ in range(2):
            if external:
                check(e)
            else:
                with pytest.raises(ValueError, match='account_liability'):
                    check(e)
            assert e._risk_pass_cache is None
    assert len(checks) == 2
    if not external:
        assert e.store.meta('stop_locks')['account_liability']


@pytest.mark.parametrize('key,value,reason', [
    ('account_loss_current', {'daily': '-51', 'total': '-51'}, 'runtime_loss_limit'),
    ('account_equity_baseline', {'bitget': '1000', 'crossex': '500'}, 'account_equity_halt'),
])
def test_dedicated_account_mutation_invalidates_pass(warm_risk, monkeypatch, key, value, reason):
    e, clock, _ = warm_risk
    e.limits.scope = 'dedicated_account'
    assert not e.limits.program_scope
    assert check(e) is None and e._risk_pass_cache
    monkeypatch.setattr(e, 'flatten_all', Mock())
    e.store.set_meta(key, value)
    clock[0] += .25
    with pytest.raises(ValueError, match='^' + reason + '$'):
        check(e)
    if reason == 'account_equity_halt':
        e.flatten_all.assert_called_once_with('account_equity_drop')


def test_lighter_mismatch_overrides_expired_leg(live_review, monkeypatch):
    e, legs, _, _ = live_review
    lt = replace(legs[1], market=replace(legs[1].market, exchange='lighter'))
    hot = e.prewarmer
    monkeypatch.setattr(hot.market, 'lighter_routing', lambda: {lt.market.raw_symbol: 7}, raising=False)
    hot.current.pop(legs[0].market.key)
    hot.current[lt.market.key] = dict(hot.current[legs[1].market.key], market_id=8)
    hot.history[lt.market.key] = (*hot.history[legs[1].market.key], 7)
    assert not engine._funding_unavailable_permanent(hot, [legs[0], lt], e.clock())


def test_retiring_ws_clears_rejects(live_review):
    e, legs, c, _ = live_review
    withdraw(e.prewarmer, legs[1].market.key, 'funding_diff')
    e.ingest_ws(c)
    assert e._ws_indep_reject
    coord = Phase3Coordinator(e, e.store, {}, ())
    coord._retire()
    assert not e._ws_recent and not e._ws_indep_reject and not e._ws_preflight_retry


@pytest.fixture
def unsubscribe_case(live_review, monkeypatch):
    e, legs, active, _ = live_review
    bitget = next(i for i in legs if i.market.exchange == 'bitget')
    other = next(i for i in legs if i is not bitget)
    removed = replace(other, market=replace(other.market, raw_symbol='OTHERUSDT'), symbol='OTHERUSDT')
    markets = {i.market.key: i for i in legs}
    e.ws_books.reconcile(dict(markets, **{removed.market.key: removed}))
    assert removed.market.key in e.ws_books.active_markets()
    withdraw(e.prewarmer, bitget.market.key, 'funding_diff')
    e.ingest_ws(active)
    active_key = active.buy_key, active.sell_key
    reject = e._ws_indep_reject[active_key]
    retired = replace(active, buy_key=removed.market.key, sell_key=bitget.market.key)
    retired_key = retired.buy_key, retired.sell_key
    orphan = retired_key[::-1]
    e._ws_indep_reject[retired_key] = e._ws_indep_reject[orphan] = reject
    e._ws_recent[retired_key] = e._ws_recent[active_key]
    e._ws_preflight_retry[retired_key] = retired, (removed, bitget)
    coord = Phase3Coordinator(e, e.store, {'CROSSEX_PHASE3_MODE': '3'}, ())
    coord.ws, coord.warmer = e.ws_books, e.prewarmer
    coord.markets = e.ws_books.active_markets()
    monkeypatch.setattr(coord, '_select', lambda: (markets, {key: 'active' for key in markets}))
    return e, active, bitget, coord, retired_key, orphan


def test_unsubscribe_clears_both_tables_and_replays_only_active_candidate(unsubscribe_case):
    e, active, bitget, coord, retired, orphan = unsubscribe_case
    key = active.buy_key, active.sell_key
    coord.refresh()
    assert retired[0] not in e.ws_markets and retired[1] in e.ws_markets
    assert retired not in e._ws_recent and retired not in e._ws_indep_reject
    assert orphan not in e._ws_indep_reject
    assert key in e._ws_recent and key in e._ws_indep_reject
    publish(e.prewarmer, bitget, 'funding_diff')
    assert e.ws_books.bus.pop() is active
    assert e.ws_books.bus.pop() is None and retired not in e._ws_preflight_retry


def test_publication_ingress_and_unsubscribe_threads_exit(unsubscribe_case, monkeypatch):
    e, active, bitget, coord, retired, orphan = unsubscribe_case
    barrier = threading.Barrier(3, timeout=3)
    errors = []
    reconcile = coord.warmer.reconcile

    def interleaved_reconcile(markets):
        barrier.wait()
        reconcile(markets)

    def run(action, *, wait=True):
        try:
            if wait:
                barrier.wait()
            action()
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(coord.warmer, 'reconcile', interleaved_reconcile)
    threads = [
        threading.Thread(target=run, args=(lambda: publish(e.prewarmer, bitget, 'funding_diff'),), daemon=True),
        threading.Thread(target=run, args=(lambda: e.ingest_ws(next_tick(active)),), daemon=True),
        threading.Thread(target=run, args=(coord.refresh,), kwargs={'wait': False}, daemon=True),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=4)
    assert not any(thread.is_alive() for thread in threads)
    assert not errors
    assert retired not in e._ws_recent and not {retired, orphan}.intersection(e._ws_indep_reject)


@pytest.mark.parametrize('hook', [None, FAST, 'pairs', 'risk_settings', '_review_program_proof',
                                  'require_fresh_fx', 'read_readonly_proof', 'clock',
                                  'checked_quote', 'quote_band', 'read_snapshot',
                                  'fx_require_fresh', 'program_debt'])
def test_pass_cache_and_bypass(warm_risk, monkeypatch, hook):
    e, clock, _ = warm_risk
    assert check(e) is None and e._risk_pass_cache
    if hook == FAST:
        monkeypatch.setenv(FAST, '0')
    elif hook == 'clock':
        monkeypatch.setattr(e.limits, 'clock', lambda: clock[0])
    elif hook:
        owner, name = {
            'pairs': (e.store, 'pairs'), 'risk_settings': (limits, 'risk_settings'),
            '_review_program_proof': (e, '_review_program_proof'),
            'require_fresh_fx': (engine, 'require_fresh_fx'),
            'read_readonly_proof': (e.account_cache, 'read_readonly_proof'),
            'checked_quote': (external_fx, 'checked_quote'), 'quote_band': (external_fx, 'quote_band'),
            'read_snapshot': (e.store, 'read_snapshot'),
            'fx_require_fresh': (external_fx, 'require_fresh_fx'),
            'program_debt': (program_risk, 'debt_attribution'),
        }[hook]
        monkeypatch.setattr(owner, name, Mock(wraps=getattr(owner, name)))
    with calls_to(limits.HardLimits.check_equity_details) as details, calls_to(require_program_proof) as proofs:
        assert check(e) is None
    assert len(details) == int(hook is not None)
    assert bool(proofs) == (hook is not None)


@pytest.mark.parametrize('edge,reason', [('loss', 'external_income_unverifiable'), ('day', 'external_income_unverifiable'),
                                         ('fx', 'external_fx_stale'), ('snapshot', 'account_snapshot_stale')])
def test_warm_risk_expiry(warm_risk, edge, reason):
    e, clock, _ = warm_risk
    loss = e.store.meta('external_income')
    if edge != 'fx':
        loss['external_fx'] = {}
    if edge == 'loss':
        loss['captured_at'] -= 10
    e.store.set_meta('external_income', loss)
    assert check(e) is None and e._risk_pass_cache
    clock[0] += {'day': 1, 'snapshot': 10.01}.get(edge, .25)
    with pytest.raises(ValueError, match='^'+reason+'$'):
        check(e)


def test_warm_cache_propagates_clock_and_trap(warm_risk):
    e, clock, _ = warm_risk
    assert check(e) is None and e._risk_pass_cache
    source = Mock(side_effect=[clock[0], RuntimeError('clock')])
    e.clock = e.account_cache.clock = e.limits.clock = source
    with pytest.raises(RuntimeError, match='clock'):
        check(e)
    e.clock = e.account_cache.clock = e.limits.clock = lambda: clock[0]
    with localcontext() as ctx, calls_to(limits.HardLimits.check_equity_details) as checks:
        ctx.traps[FloatOperation] = True
        check(e)
    assert len(checks) == 1


@pytest.mark.parametrize('hook', [None, FAST, 'meta', 'meta_with_revision', 'cached_meta', 'meta_readonly'])
def test_ownership_snapshot_reader(warm_risk, monkeypatch, hook):
    e, _, _ = warm_risk
    if hook == FAST:
        monkeypatch.setenv(FAST, '0')
    elif hook:
        monkeypatch.setattr(e.store, hook, Mock(wraps=getattr(e.store, hook)))
    with calls_to(Store.meta_readonly) as ro, calls_to(Store.meta) as rw:
        ProgramOwnership(e.store).check_order(dict(instrument=dict(market=dict(exchange='bitget'), symbol='BTCUSDT')))
    assert any(call['key'] == 'account_snapshot' for call in (rw if hook else ro))


def test_checkpoint_size_lock_and_switch(tmp_path, monkeypatch):
    monkeypatch.setenv(FAST, '1')
    path = tmp_path / 'journal.db'
    threshold = 16 * 1024**2
    wal = Path(str(path)+'-wal')
    with Store(path) as store:
        store.db.execute('PRAGMA wal_autocheckpoint=0')
        store.set_meta('write', 1)
        assert 0 < wal.stat().st_size <= threshold
        with patch.object(store, '_lock', None):
            store.checkpoint_wal(truncate_min_bytes=threshold)
        assert wal.stat().st_size > 0
        store.db.execute('CREATE TABLE wal_test AS SELECT zeroblob(?) AS payload', (threshold,))
        assert wal.stat().st_size > threshold
        with patch.object(store, '_lock', MagicMock()) as lock:
            store.checkpoint_wal(truncate_min_bytes=threshold)
            lock.__enter__.assert_called_once()
        assert wal.stat().st_size == 0
        store.set_meta('write', 2)
        with closing(sqlite3.connect(path)) as reader:
            reader.execute('BEGIN')
            reader.execute('SELECT * FROM wal_test LIMIT 0').fetchall()
            reader.execute('SELECT count(*) FROM meta').fetchone()
            store.checkpoint_wal()
            assert wal.stat().st_size and store.db.execute('PRAGMA busy_timeout').fetchone()[0] == 5000
        store.checkpoint_wal()
        assert wal.stat().st_size == 0
        monkeypatch.setenv(FAST, '0')
        store.set_meta('write', 3)
        store.checkpoint_wal(truncate_min_bytes=threshold)
        assert wal.stat().st_size == 0
        monkeypatch.setenv(FAST, '1')
        baseline = Baseline.__new__(Baseline)
        baseline.store = store
        with patch.object(store, 'checkpoint_wal') as hook:
            baseline._checkpoint_wal(bool)
        hook.assert_called_once_with(active=bool)
