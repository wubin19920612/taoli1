"""P4a equivalence checks against the full sizing, review and baseline paths."""
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from decimal import localcontext
import os
import sys
from timeit import repeat
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tools.crossex_exec import __main__ as cli, baseline_cache, engine as engine_module, maker, sizing, ws_books
from tools.crossex_exec.baseline import WINDOW_SECONDS, pair_key
from tools.crossex_exec.storage import Store
from tools.fill_sim.core import Book, dec
from test_exec import instrument
from test_optw1_baseline_pipeline import engine, store
from test_optw1_preflight import review
from test_optw_ws_maker import quote_inputs
from test_phase1_wp2 import sim, price

FLAG = 'CROSSEX_OPTW_P4A_FAST_PATH'


@contextmanager
def observe_calls(function):
    calls = []
    previous = sys.getprofile()
    def observe(frame, event, arg):
        if event == 'call' and frame.f_code is function.__code__:
            calls.append(dict(frame.f_locals))
    try:
        sys.setprofile(observe)
        yield calls
    finally:
        sys.setprofile(previous)


@pytest.mark.parametrize('venues', [('binance', 'hyperliquid'), ('hyperliquid', 'binance'),
                                    ('hyperliquid', 'lighter')])
@pytest.mark.parametrize('rate', ['0', '.0003'])
@pytest.mark.parametrize('reject', [False, True])
def test_maker_fx_equivalence(monkeypatch, venues, rate, reject):
    args = quote_inputs(venues)
    args['baseline_bps'] = -30
    args['values'].update(lighter_live_enabled=1, fx_drift_buffer_bps=2.5, min_excess_bps=200 if reject else 15)
    args['maker_fees'] = dict.fromkeys(args['maker_fees'], rate)
    results = []
    for flag in ('0', '1'):
        monkeypatch.setenv(FLAG, flag)
        diag = {}
        with patch.object(maker, 'size_plan', wraps=maker.size_plan) as plan:
            if reject:
                with pytest.raises(ValueError, match='^review_rejected$') as err:
                    maker.quote_maker(**args, _diag=diag)
                results.append(err.value.top_gap_bps)
            else:
                results.append(maker.quote_maker(**args, _diag=diag))
        assert plan.call_count == (0 if flag == '1' and reject else 2)
        assert diag == ({} if flag == '0' else {'maker_top_skip' if reject else 'maker_full': 2})
    assert results[0] == results[1]


@pytest.mark.parametrize('reason', ['oi_missing', 'invalid_config'])
def test_maker_validation_before_skip(monkeypatch, reason):
    args = quote_inputs(('binance', 'hyperliquid'))
    args['values']['min_excess_bps'] = 300
    if reason == 'oi_missing':
        args['open_interests'] = [None, None]
    else:
        args['values']['maker_hedge_buffer_bps'] = 0
    for flag in ('0', '1'):
        monkeypatch.setenv(FLAG, flag)
        with pytest.raises(ValueError, match='^' + reason + '$'):
            maker.quote_maker(**args)


def seed_hint(engine, direction):
    legs = [instrument(), instrument('bitget')]
    if direction == 'reverse':
        legs.reverse()
    if direction == 'v2':
        legs[1] = replace(legs[1], market=replace(legs[1].market, exchange='hyperliquid', raw_symbol='BTC'),
                          spec=replace(legs[1].spec, quote='USDC'))
    key = (engine._v2_baseline_key('BTC', legs) if direction == 'v2' else pair_key('BTC', 'binance', 'bitget'))
    now = 120000
    engine.clock = engine.baseline.clock = lambda: now
    engine.store.add_baseline_samples([(key, t//30, t, '2') for t in range(now-WINDOW_SECONDS, now+1, 30)], now)
    state = engine._require_pair_baseline('BTC', legs)
    hints = []
    assert engine._ws_baseline_ready('BTC', legs, now, engine.opening_limits, out_hint=hints)
    return legs, state, hints


@pytest.mark.parametrize('direction', ['forward', 'reverse', 'v2'])
def test_exact_hint_avoids_calculation(engine, monkeypatch, direction):
    monkeypatch.setenv(FLAG, '1')
    legs, expected, (hint,) = seed_hint(engine, direction)
    with observe_calls(engine.baseline._calculate) as calc:
        state = engine._require_pair_baseline('BTC', legs, persist_unchanged=False, baseline_hint=hint)
    assert not calc
    assert state == expected
    assert engine.baseline.diag_metrics()['reuse_hit'] == 1


@pytest.mark.parametrize('change', ['revision', 'cooldown', 'truncated', 'window', 'transaction', 'direction', 'disabled'])
def test_hint_invalidation(engine, monkeypatch, change):
    monkeypatch.setenv(FLAG, '1')
    legs, state, (hint,) = seed_hint(engine, 'forward')
    now, key = engine.clock(), state['key']
    guard = nullcontext()
    if change == 'revision':
        engine.store.db.execute('UPDATE baseline_samples SET bps=? WHERE pair_key=? AND at=?', ('3', key, now))
    elif change == 'cooldown':
        engine.store.set_meta('pair_cooldowns', {key: now+60})
    elif change == 'truncated':
        engine.store.set_meta('baseline_samples_pruned_before', now-100)
    elif change == 'window':
        engine.clock = engine.baseline.clock = lambda: now+1
    elif change == 'transaction':
        guard = engine.store.transaction()
    elif change == 'direction':
        legs.reverse()
    else:
        monkeypatch.setenv(FLAG, '0')
    with guard, observe_calls(engine.baseline._calculate) as calc:
        if change in ('cooldown', 'truncated'):
            with pytest.raises(ValueError, match='^' + ('pair_cooldown' if change == 'cooldown' else 'baseline_warming') + '$'):
                engine._require_pair_baseline('BTC', legs, persist_unchanged=False, baseline_hint=hint)
        else:
            assert engine._require_pair_baseline('BTC', legs, persist_unchanged=False, baseline_hint=hint)['ready']
    assert len(calc) == (0 if change == 'cooldown' else 1)
    if change not in ('disabled', 'cooldown'):
        assert engine.baseline.diag_metrics()['reuse_miss'] == 1
    if change == 'disabled':
        assert engine.baseline.diag_metrics() == {}


@pytest.mark.parametrize('flag', ['0', '1'])
def test_prune_guard(engine, monkeypatch, flag):
    monkeypatch.setenv(FLAG, flag)
    observed = []
    def capture(stage):
        observed.append((stage, engine.baseline._inflight_round_at()))
    engine.market.sample_quotes.side_effect = lambda *_: (capture('quotes') or ({}, ()))
    engine._capture_v2_observations = lambda at: (capture('v2') or ((), at))
    engine._persist_baseline_round = lambda *_: capture('persist')
    engine.store.prune_old_history = lambda *a, **kw: capture('prune')
    engine.refresh_baselines()
    stamp = observed[0][1]
    assert stamp is not None
    assert observed == [('quotes', stamp), ('v2', stamp), ('persist', stamp), ('prune', None if flag == '1' else stamp)]


@pytest.mark.parametrize('flag,slots', [('0', 192), ('1', 192), ('1', 193)])
def test_pin_priority(engine, monkeypatch, flag, slots):
    monkeypatch.setenv(FLAG, flag)
    a, b = instrument(), instrument('bitget')
    for n in range(slots):
        leg = a if n % 2 == 0 else b
        inst = replace(leg, canonical_base='C'+str(n//2), market=replace(leg.market, raw_symbol=str(n)))
        engine.ws_markets[inst.market.key] = inst
    now = engine.clock()
    engine._recent_ws_baseline_keys.update((str(n), now) for n in range(2000))
    pinned = engine._sync_baseline_hot_keys(now)
    active_first = slots <= 192 and flag == '1'
    assert len(pinned) == 2048
    assert ('0' in pinned) is not active_first
    assert ('C95|binance|bitget' in pinned) is active_first
    assert '1999' in pinned


def test_hot_eviction_counter(monkeypatch):
    monkeypatch.setenv(FLAG, '1')
    monkeypatch.setattr(baseline_cache, 'CACHE_ENTRIES', 2)
    cache = baseline_cache.WindowCache(20000)
    cache.pin_hot_keys('ABC')
    for key in 'ABC':
        cache.put(key, 0, 0, (1,), [(0, '1')], {})
    assert list(cache.entries) == ['B', 'C']
    assert cache.hot_evictions == 1


def test_put_reversed_counts_hot_eviction(monkeypatch):
    monkeypatch.setenv(FLAG, '1')
    monkeypatch.setenv('CROSSEX_OPTW_BASELINE_VIEW', '0')
    cache = baseline_cache.WindowCache(20000)
    cache.pin_hot_keys(['HOT'])
    for key in ('HOT', 'REVERSE'):
        cache.put(key, 0, 0, (1,), [(0, '1')], {})
    entry = cache.entries['REVERSE']
    cache.budget = cache.bytes
    reversed_stats = {'baseline_bps': '-1'}
    cache.put_reversed('REVERSE', entry.revision, entry.context, reversed_stats, payload=entry.payload)
    assert list(cache.entries) == ['REVERSE']
    assert cache.entries['REVERSE'].reversed_stats == reversed_stats
    assert cache.hot_evictions == 1


@pytest.mark.parametrize('flag', ['0', '1'])
def test_ws_review_metrics(review, monkeypatch, flag):
    e, legs, candidate, _ = review
    monkeypatch.setenv(FLAG, flag)
    e._ws_baseline_ready = lambda *args: False
    e.baseline._count_diag('reuse_miss')
    e.ingest_ws(candidate)
    assert e.ws_counts['qualified'] == 1
    diag = e.ws_diag_metrics()
    keys = {'baseline_diag', 'post_fast_reject', 'bus_shadow'}
    if flag == '1':
        assert keys <= diag.keys()
        assert diag['bus_shadow'] == {'total': 1}
        assert e._ws_bus_shadow['false_reject'] == 0
        assert diag['post_fast_reject'] == {'taker_full': 1}
    else:
        assert not keys.intersection(diag)
        assert not e._ws_post_diag and not e._ws_bus_shadow


@pytest.mark.parametrize('bounds,result,total', [((0, 0, 0), True, 1), ((0, .02, 0), False, 1),
                                                ((0, float('nan'), 0), None, 0), ((), None, 0),
                                                ((float('-inf'), .02, 0), False, 1),
                                                ((float('-inf'), 0, 0), True, 1),
                                                ((float('-inf'),) * 3, None, 0),
                                                ((True, 0, 0), None, 0)])
def test_shadow_bounds(engine, bounds, result, total):
    args = quote_inputs()
    assert engine._bus_shadow_reject(SimpleNamespace(bounds=bounds), args['instruments'],
                                     {'baseline_bps': '0'}, args['values']) is result
    assert engine._ws_bus_shadow['total'] == total
    assert engine._ws_bus_shadow['would_reject'] == int(result is True)


@pytest.mark.parametrize('flag,scans', [('0', 2), ('1', 1)])
def test_uncacheable_bid_parses_both_sides(monkeypatch, flag, scans):
    monkeypatch.setenv(FLAG, flag)
    state = ws_books._State(0, instrument())
    with patch.object(ws_books, '_snapshot_items', wraps=ws_books._snapshot_items) as freeze, \
         patch.object(ws_books, '_apply', wraps=ws_books._apply) as apply:
        view = ws_books._book('binance', state, dict(b=[['99', 2]], a=[['101', '3']], u=1),
                              {}, 1, 1, 1000, snapshot_reuse=True)
    assert freeze.call_count == scans and apply.call_count == 2
    assert view.bids[0] == (99, 2) and view.asks[0] == (101, 3)


@pytest.mark.parametrize('flag,reads', [('0', 4), ('1', 1)])
def test_hl_switch_between_frames(monkeypatch, flag, reads):
    monkeypatch.setenv(FLAG, flag)
    rows = [dict(px='99', sz='2', n=1)] * 4
    key = 'CROSSEX_OPTW_P2_WS_HL_REUSE'
    for enabled in ('1', '0', '1'):
        monkeypatch.setenv(key, enabled)
        with patch.object(os.environ, 'get', wraps=os.environ.get) as env:
            result = ws_books._snapshot_items(rows, 100, 'hyperliquid', ('px', 'sz'))
        assert (result is not None) == (enabled == '1')
        assert sum(c.args[0] == key for c in env.call_args_list) == (reads if enabled == '1' else 1)



@pytest.mark.parametrize('flag,smaller,policy', [('0', 1, 1), ('1', 0, 1)])
def test_taker_skip_keeps_maker_context(sim, monkeypatch, flag, smaller, policy):
    import sys
    from tools.crossex_exec.policy import review as full_review
    monkeypatch.setenv(FLAG, flag)
    sim.trigger()
    e = sim.engine
    legs = list(sim.market.mapping.values())
    price(sim, -10)
    config = e.settings.read()
    config['values'].update(maker_enabled=1, watch_window_seconds=5)
    baseline = e._require_pair_baseline('BTC', legs)
    calls = []
    def profile(frame, event, arg):
        if event == 'call' and frame.f_code is full_review.__code__:
            calls.append(True)
    with patch.object(sizing, '_smaller_plan', wraps=sizing._smaller_plan) as search:
        previous = sys.getprofile()
        try:
            sys.setprofile(profile)
            with pytest.raises(ValueError, match='^review_rejected$') as err:
                e.opening_review(legs, e.fees_for(legs), sim.market.funding(legs), sim.market.turnovers(legs),
                                 baseline, config, ws_fast_reject=True)
        finally:
            sys.setprofile(previous)
    assert err.value.top_gap_bps > 0 and len(err.value.maker_context) == 4
    assert search.call_count == smaller and len(calls) == policy
    assert e._ws_post_diag == ({'taker_top_skip': 1} if flag == '1' else {})


@pytest.mark.parametrize('failure', ['size_too_small', 'oi_missing', 'below_minimum', 'invalid_depth'])
def test_sizing_preserves_exceptions(failure):
    args = quote_inputs()
    available = 0 if failure == 'size_too_small' else 300
    if failure == 'oi_missing':
        args['open_interests'] = [None, None]
    if failure == 'below_minimum':
        args['instruments'][0].spec = replace(args['instruments'][0].spec, min_qty='10')
    if failure == 'invalid_depth':
        args['books'][0].asks[0][1] = '-1'
    for allow in (True, False):
        with pytest.raises(ValueError) as err:
            sizing.size_plan([i.common() for i in args['instruments']], args['books'], args['open_interests'],
                             args['values'], available, args['now'], edge_check=lambda *_: False, allow_step_down=allow)
        assert err.value.args == ('size_too_small' if failure == 'below_minimum' else failure,)


def test_v1_recovery_publishes(engine, monkeypatch):
    monkeypatch.setenv(FLAG, '1')
    legs, state, (hint,) = seed_hint(engine, 'forward')
    key = state['key']
    prior = state['latest_at'] - 120
    engine.store.db.execute('DELETE FROM baseline_samples WHERE pair_key=? AND at>? AND at<?',
                            (key, prior, state['latest_at']))
    engine.store.save_baseline_state(dict(state, latest_at=prior))
    engine.baseline._calculate(key, engine.clock(), evict=True)
    hints = []
    assert engine._ws_baseline_ready('BTC', legs, engine.clock(), engine.opening_limits, out_hint=hints)
    with patch.object(engine.store, 'save_baseline_state', wraps=engine.store.save_baseline_state) as save:
        result = engine._require_pair_baseline('BTC', legs, persist_unchanged=False, baseline_hint=hints[0])
    save.assert_called_once()
    assert engine.store.baseline_state(key) == result
    assert result['latest_at'] == state['latest_at'] and engine.baseline.diag_metrics()['reuse_miss'] == 1


@pytest.mark.parametrize('flag,duration,count', [('0', .06, 0), ('1', .04, 0), ('1', .06, 16)])
def test_loop_slow_ring(monkeypatch, flag, duration, count):
    monkeypatch.setenv(FLAG, flag)
    wall = [1.]
    ticks = []
    e = SimpleNamespace(phase3_mode=0, step_maker=lambda: False, step_watch=lambda: False, risk='RUN')
    def tick():
        ticks.append(len(ticks))
        e._last_tick_detail = dict(track_ms=ticks[-1])
        wall[0] += duration
    e.tick = tick
    e.reconcile_if_refresh_pending = lambda: None
    coord = cli.Phase3Coordinator(e, SimpleNamespace(meta={}.get), {}, ())
    coord.refresh = lambda: None
    monkeypatch.setattr(cli, 'consume_triggers', lambda *a, **kw: None)
    monkeypatch.setattr(cli, 'time', SimpleNamespace(time=lambda: 1, monotonic=lambda: wall[0],
                                                   sleep=lambda d: wall.__setitem__(0, wall[0] + .11)))
    coord.run(None, False, lambda: len(ticks) == 19)
    assert len(ticks) == 19
    metrics = coord.metrics()
    if count:
        assert [r['track_ms'] for r in metrics['loop_slow_diag']] == list(range(3, 19))
        assert all(r['kind'] == 'tick' and r['total_ms'] == 60 for r in metrics['loop_slow_diag'])
    else:
        assert 'loop_slow_diag' not in metrics and not coord._slow_loops



@pytest.mark.parametrize('direction,name', [('forward', 'status'), ('v2', 'status_v2'),
                                           ('forward', '_calculate'), ('v2', '_calculate_and_save_v2'),
                                           ('forward', '_read_only_state'), ('forward', '_read_window')])
def test_baseline_hooks_are_observed(engine, monkeypatch, direction, name):
    monkeypatch.setenv(FLAG, '1')
    legs, expected, (hint,) = seed_hint(engine, direction)
    with patch.object(engine.baseline, name, wraps=getattr(engine.baseline, name)) as hook:
        assert engine._require_pair_baseline('BTC', legs, persist_unchanged=False, baseline_hint=hint) == expected
    hook.assert_called_once()
    assert engine.baseline.diag_metrics()['reuse_miss'] == 1


def test_hint_falls_back_to_hooked_meta_reader(engine, monkeypatch):
    monkeypatch.setenv(FLAG, '1')
    legs, state, (hint,) = seed_hint(engine, 'forward')

    def read_revision(store, key, known_rev, default, *, copy_value=True):
        assert store is engine.store and key == 'pair_cooldowns'
        return None, {state['key']: engine.clock() + 60}, True

    monkeypatch.setattr(Store, '_read_meta_revision', read_revision)
    with pytest.raises(ValueError, match='^pair_cooldown$'):
        engine._require_pair_baseline('BTC', legs, persist_unchanged=False, baseline_hint=hint)
    assert engine.baseline.diag_metrics()['reuse_miss'] == 1
    assert not engine._ws_baseline_ready('BTC', legs, engine.clock(), engine.opening_limits)


def test_hint_owner_and_immutable_stats(engine, tmp_path, monkeypatch):
    from tools.crossex_exec.baseline import Baseline
    monkeypatch.setenv(FLAG, '1')
    _, _, (hint,) = seed_hint(engine, 'reverse')
    for stats in (hint.stats, hint.reversed_stats):
        with pytest.raises(TypeError):
            stats['count'] = 0
    def use(baseline):
        return baseline._try_require_from_hint(hint.key, False, True, engine.clock(), hint)
    assert use(Baseline(engine.store)) is None
    with Store(tmp_path / 'other.db') as other:
        engine.store.db.backup(other.db)
        monkeypatch.setattr(engine.baseline, 'store', other)
        assert use(engine.baseline) is None


def test_cooldown_cache_isolated_between_stores(engine, tmp_path, monkeypatch):
    monkeypatch.setenv(FLAG, '1')
    legs, state, (hint,) = seed_hint(engine, 'forward')
    now = engine.clock()
    original = engine.store

    def require(baseline_hint):
        return engine._require_pair_baseline('BTC', legs, persist_unchanged=False, baseline_hint=baseline_hint)

    def ready(**kwargs):
        return engine._ws_baseline_ready('BTC', legs, now, engine.opening_limits, **kwargs)

    with Store(tmp_path / 'other.db') as other:
        original.db.backup(other.db)
        original.set_meta('pair_cooldowns', {'OTHER': now + 60})
        assert ready() and require(hint) == state
        with monkeypatch.context() as swap:
            swap.setattr(engine, 'store', other)
            swap.setattr(engine.baseline, 'store', other)
            hints = []
            assert ready(out_hint=hints)
            other.set_meta('pair_cooldowns', {state['key']: now + 60})
            assert original.meta_with_revision('pair_cooldowns')[0] == other.meta_with_revision('pair_cooldowns')[0]
            assert not ready()
            with pytest.raises(ValueError, match='^pair_cooldown$'):
                require(hints[0])
        assert ready() and require(hint) == state


def test_hint_uses_one_sql_on_first_cooldown_and_revision_change(engine, monkeypatch):
    monkeypatch.setenv(FLAG, '1')
    legs, state, (hint,) = seed_hint(engine, 'forward')
    until = engine.clock() + 60
    for key in ('OTHER', state['key']):
        engine.store.set_meta('pair_cooldowns', {key: until})
        sql = []
        engine.store.db.set_trace_callback(sql.append)
        try:
            if key == 'OTHER':
                assert engine._require_pair_baseline('BTC', legs, persist_unchanged=False, baseline_hint=hint) == state
            else:
                with pytest.raises(ValueError, match='^pair_cooldown$'):
                    engine._require_pair_baseline('BTC', legs, persist_unchanged=False, baseline_hint=hint)
        finally:
            engine.store.db.set_trace_callback(None)
        assert len(sql) == 1 and 'FROM baseline_state' in sql[0], sql


def test_warm_hint_sql_and_time(engine, monkeypatch):
    monkeypatch.setenv(FLAG, '1')
    legs, expected, (hint,) = seed_hint(engine, 'forward')
    engine.store.set_meta('pair_cooldowns', {'OTHER': engine.clock()+60})
    def require():
        return engine._require_pair_baseline('BTC', legs, persist_unchanged=False, baseline_hint=hint)
    measured = []
    for flag, count in [('0', 5), ('1', 1)]:
        monkeypatch.setenv(FLAG, flag)
        assert require() == expected
        trace = []
        engine.store.db.set_trace_callback(trace.append)
        try:
            assert require() == expected
        finally:
            engine.store.db.set_trace_callback(None)
        assert len(trace) == count, trace
        micros = min(repeat(require, number=200, repeat=5)) * 5000
        measured.append(micros)
        print(f'P4A={flag} SQL={len(trace)} {micros:.2f} us')
    assert measured[1] < measured[0]


def test_maker_sell_carry_derivative(monkeypatch):
    args = quote_inputs(('binance', 'hyperliquid'))
    args['books'][1].bids[:] = [['101', '.01'], ['100.98', '10']]
    args['taker_fees'] = [0, 0]
    args['maker_fees'] = {args['instruments'][0].market.key: 0}
    args['values']['min_target_net_bps'] = 18
    for row, rate in zip(args['funding'], ['-.005', '-.004959']):
        row.update(rate=rate, interval=18)
    quotes = []
    for flag in ('0', '1'):
        monkeypatch.setenv(FLAG, flag)
        diag = {}
        quotes.append(maker.quote_maker(**args, _diag=diag))
        assert diag == ({} if flag == '0' else {'maker_full': 1})
    assert quotes[0] == quotes[1]
    assert dec(quotes[1]['target_net_bps']) == dec('19.02995416')


def test_maker_invalid_tail_before_missing_oi(monkeypatch):
    args = quote_inputs(('binance', 'hyperliquid'))
    args['open_interests'] = [None, None]
    args['values']['min_excess_bps'] = 300
    args['maker_fees'] = {args['instruments'][0].market.key: 0}
    args['books'][0].bids.append(['.000001', '1'])
    gaps = []
    for flag in ('0', '1'):
        monkeypatch.setenv(FLAG, flag)
        with pytest.raises(ValueError, match='^review_rejected$') as err:
            maker.quote_maker(**args)
        gaps.append(err.value.top_gap_bps)
    assert gaps[0] == gaps[1] and gaps[0].is_finite()


@pytest.mark.parametrize('flag', ['0', '1'])
def test_old_candidate_signature(monkeypatch, flag):
    monkeypatch.setenv(FLAG, flag)
    args = quote_inputs()
    expected = maker.quote_maker(**args)
    calls = []
    def legacy(*args, parsed_books, pricing_bounds, notional_upper, fx_buf):
        calls.append(args[0])
        return maker._ORIG_CANDIDATE(*args, parsed_books=parsed_books, pricing_bounds=pricing_bounds,
                                     notional_upper=notional_upper, fx_buf=fx_buf)
    monkeypatch.setattr(maker, '_candidate', legacy)
    assert maker.quote_maker(**args, _diag={}) == expected
    assert calls == [0, 1]


@pytest.mark.parametrize('flag', ['0', '1'])
def test_old_quote_maker_impl_signature(monkeypatch, flag):
    monkeypatch.setenv(FLAG, flag)
    args = quote_inputs(('binance', 'hyperliquid'))
    expected = maker.quote_maker(**args)
    original = maker._quote_maker_impl

    def legacy(*args, fx_band=None):
        return original(*args, fx_band=fx_band)

    monkeypatch.setattr(maker, '_quote_maker_impl', legacy)
    diag = {}
    assert maker.quote_maker(**args, _diag=diag) == expected
    assert diag == {}


@pytest.mark.parametrize('flag', ['0', '1'])
def test_usdt_maker_top_skip_keeps_missing_oi_precedence(monkeypatch, flag):
    monkeypatch.setenv(FLAG, flag)
    args = quote_inputs()
    args['open_interests'] = [None, None]
    args['values']['min_excess_bps'] = 300
    args['maker_fees'] = {args['instruments'][0].market.key: 0}
    # The deepest passive exit level would fail price projection in full sizing.
    args['books'][0].bids.append(['.000001', '1'])
    with patch.object(maker, 'size_plan', wraps=maker.size_plan) as plan:
        with pytest.raises(ValueError, match='^oi_missing$'):
            maker.quote_maker(**args)
    plan.assert_not_called()


def test_empty_metrics_and_mutating_iterator(engine, monkeypatch):
    monkeypatch.setenv(FLAG, '1')
    keys = {'baseline_diag', 'post_fast_reject', 'bus_shadow'}
    assert not keys.intersection(engine.ws_diag_metrics())
    data = {0: 1}
    bounds = iter(data)
    data[1] = 2
    assert engine._bus_shadow_reject(SimpleNamespace(bounds=bounds), [], {}, {}) is None
    engine._ws_bus_shadow['total'] = 1
    assert keys.intersection(engine.ws_diag_metrics()) == {'bus_shadow'}


def test_taker_low_precision_keeps_profitable_fill(sim, monkeypatch):
    from tools.crossex_exec import engine as module
    sim.trigger()
    e = sim.engine
    legs = list(sim.market.mapping.values())
    price(sim, 30)
    books = sim.market.books(legs)
    now = e.clock()
    baseline = e._require_pair_baseline('BTC', legs)
    oi = module.value_open_interests(legs, books, sim.market.open_interest_payloads(legs), now)
    monkeypatch.setattr(module, 'value_open_interests', lambda *args, **kw: oi)
    monkeypatch.setattr(e, '_check_outlier', lambda *args, **kw: {})
    fills = []
    for flag in ('0', '1'):
        monkeypatch.setenv(FLAG, flag)
        with localcontext() as ctx:
            ctx.prec = 3
            _, fill, _ = e.opening_review(legs, e.fees_for(legs), sim.market.funding(legs),
                sim.market.turnovers(legs), baseline, ws_fast_reject=True,
                prefetched_book_attempt=(books, [], now, now))
        fills.append(fill)
    assert fills[0] == fills[1] and fills[0]['status'] == 'opened'
    assert e._ws_post_diag == {'taker_full': 1}


@pytest.mark.parametrize('precision,minimum', [(12, '48.91682552'), (12, '48.91683'), (28, '48.91682552')])
def test_taker_vwap_boundary_keeps_maker_quote(sim, monkeypatch, precision, minimum):
    sim.trigger()
    e = sim.engine
    legs = list(sim.market.mapping.values())
    now = e.clock()
    books = [
        Book([['100', '10']], [['100.216433111408', '.059'], ['100.216433111409', '.011'],
                              ['100.236433111408', '5']], now),
        Book([['100.706660088621', '.059'], ['100.706660088620', '.011'],
              ['100.686660088621', '5']], [['101', '10']], now),
    ]
    config = e.settings.read()
    config['values'].update(maker_enabled=1, min_excess_bps=minimum)
    monkeypatch.setattr(e, '_check_outlier', lambda *args, **kw: {})
    monkeypatch.setattr(e, 'maker_fees_for', lambda _: {legs[0].market.key: '0'})
    args = (legs, ['0', '0'], sim.market.funding(legs), sim.market.turnovers(legs),
            {'baseline_bps': '0'}, config)
    quotes = []
    for flag in ('0', '1'):
        monkeypatch.setenv(FLAG, flag)
        original_search = sizing._smaller_plan
        taker_steps = []

        def search(*args, **kwargs):
            result = original_search(*args, **kwargs)
            if args[8] == (0, 1):
                taker_steps.append(result[0] if result is not None else None)
            return result

        with localcontext() as ctx, observe_calls(engine_module._call_size_plan) as calls, \
                patch.object(sizing, '_smaller_plan', search):
            ctx.prec = precision
            _, quote, _, maker_entry = e._review_entry(
                *args, ws_fast_reject=True, prefetched_book_attempt=(books, [], now, now))
        assert [call['allow_step_down'] for call in calls] == [True]
        expected_step = dec('.070') if precision == 12 and minimum == '48.91682552' else None
        assert taker_steps == [expected_step]
        assert maker_entry and quote['maker_leg'] == 0 and dec(quote['quantity']) > 0
        quotes.append(quote)
    assert quotes[0] == quotes[1]
    assert e._ws_post_diag == {'taker_full': 1, 'maker_full': 1}


@pytest.mark.parametrize('case,reason', [('max', 'final_size_above_max'), ('min', 'size_too_small'),
                                        ('stale', 'funding_unknown_or_near'), ('carry', 'review_rejected'),
                                        ('carry_max', 'final_size_above_max')])
def test_taker_final_policy_and_zero_funding_floor(sim, monkeypatch, case, reason):
    from tools.crossex_exec import engine as module
    sim.trigger()
    e = sim.engine
    legs = list(sim.market.mapping.values())
    price(sim, 30 if case.startswith('carry') else -10)
    config = e.settings.read()
    config['values'].update(maker_enabled=1, watch_window_seconds=5)
    baseline = e._require_pair_baseline('BTC', legs)
    funding = sim.market.funding(legs)
    if case.startswith('carry'):
        funding[0].update(rate='.001', interval=3600)
    if case == 'stale':
        funding[1]['captured_at'] = dec(e.clock()) - dec('300.01')
    # Feed a boundary quantity from the sizing interface into the real policy.
    original = module.size_plan
    def plan(*args, **kw):
        result = original(*args, **kw)
        if case in ('max', 'carry_max'):
            result['quantity'] = '1'
        elif case == 'min':
            result['quantity'] = '.050'
        return result
    if case in ('max', 'carry_max'):
        legs[1] = replace(legs[1], spec=replace(legs[1].spec, max_qty='.5'))
    if case == 'min':
        legs[0] = replace(legs[0], spec=replace(legs[0].spec, min_notional='0'))
    monkeypatch.setattr(module, 'size_plan', plan)
    monkeypatch.setattr(module, '_ORIG_SIZE_PLAN', plan)
    outcomes = []
    for flag in ('0', '1'):
        monkeypatch.setenv(FLAG, flag)
        with observe_calls(module._call_size_plan) as calls, pytest.raises(ValueError, match='^'+reason+'$') as err:
            e.opening_review(legs, e.fees_for(legs), funding, sim.market.turnovers(legs), baseline,
                             config, ws_fast_reject=True)
        assert [call['allow_step_down'] for call in calls] == [flag == '0' or case.startswith('carry')]
        outcomes.append(vars(err.value))
    assert outcomes[0] == outcomes[1]
    if case == 'min':
        assert outcomes[1]['spec_feasible'] is True and outcomes[1]['top_gap_bps'] > 0
    if reason in ('final_size_above_max', 'funding_unknown_or_near'):
        assert 'maker_context' not in outcomes[1]


def test_throwing_shadow_hook_preserves_admission(review, monkeypatch):
    monkeypatch.setenv(FLAG, '1')
    e, _, candidate, _ = review
    with patch.object(e, '_bus_shadow_reject', side_effect=RuntimeError('changed during iteration')) as shadow:
        e.ingest_ws(candidate)
    shadow.assert_called_once()
    assert e.ws_counts['qualified'] == 1


@pytest.mark.parametrize('case', ['non_bool', 'counter_error', 'true'])
def test_shadow_results_and_counters_preserve_admission(review, monkeypatch, case):
    monkeypatch.setenv(FLAG, '1')
    e, _, candidate, _ = review
    bool_calls = []

    class NonBool:
        def __bool__(self):
            bool_calls.append(True)
            raise RuntimeError('diagnostic result must not be coerced to bool')

    class BrokenCounter(dict):
        def __getitem__(self, key):
            assert key == 'false_reject'
            raise RuntimeError('diagnostic counter failed')

    if case == 'counter_error':
        monkeypatch.setattr(e, '_ws_bus_shadow', BrokenCounter())
    with patch.object(e, '_bus_shadow_reject', return_value=NonBool() if case == 'non_bool' else True) as shadow:
        e.ingest_ws(candidate)
    shadow.assert_called_once()
    assert e.ws_counts['qualified'] == 1
    assert not bool_calls
    assert e._ws_bus_shadow.get('false_reject', 0) == (1 if case == 'true' else 0)
