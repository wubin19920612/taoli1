"""用可控时钟、内存交易所和真实 SQLite 事务验证盯盘与开平仓。"""
import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from tools.crossex_exec import __main__ as cli
from tools.crossex_exec.api_data import JournalView
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.market import MarketData
from tools.crossex_exec.management import Management
from tools.crossex_exec.policy import send_review
from tools.crossex_exec.storage import Store
from tools.fill_sim.core import Book, dec
from test_exec import setUpModule, tearDownModule
import test_round7 as fixtures
from test_funnel_e4_latency import rig


@pytest.fixture
def sim():
    case = fixtures.EngineAdmissionTests()
    case.setUp()
    try:
        yield case
    finally:
        case.doCleanups()


def settings(sim, **changes):
    return sim.engine.settings.update(changes, source='admin_api')


def price(sim, bps):
    sim.market.books = lambda legs: fixtures.books(sim.now[0], prices=('100', str(100 + dec(bps) / 100)))


def claim(sim, identity):
    row = sim.store.db.execute('SELECT value FROM triggers WHERE id=?', (identity,)).fetchone()
    return json.loads(row[0])


def active(sim):
    view = JournalView(Path(sim.tmp.name) / 'exec.db', {}, clock=sim.engine.clock)
    return view.get('summary', {}).get('watch_active_count', 0)


def enqueue(sim, identity='first', *, age=0):
    row = sim.trigger(identity)
    row['opened_at'] -= age
    price(sim, 22)
    assert sim.engine.ingest(row) is None
    assert claim(sim, identity)['watching'] is True
    return row


def test_disabled_and_far_rejections_are_immediate(sim):
    price(sim, 22)
    sim.engine.ingest(sim.trigger('off'))
    settings(sim, watch_window_seconds=12)
    price(sim, -30)
    sim.engine.ingest(sim.trigger('reversed'))
    assert active(sim) == 0
    assert sim.skips() == [dict(id=k, reason='review_rejected', stage='review') for k in ('off', 'reversed')]


def test_watch_max_gap_bps_catches_first_second_sweep_rebound(sim):
    """复现首秒被扫至 -12 bp、+1s 反抽至 +52 bp 的实盘脉冲场景。"""
    settings(sim, watch_window_seconds=12, watch_max_gap_bps=150)
    price(sim, -12)
    assert sim.engine.ingest(sim.trigger('aria-rebound')) is None
    assert active(sim) == 1 and sim.skips() == []
    sim.now[0] += 1
    price(sim, -15)
    assert sim.engine.step_watch() and active(sim) == 1
    sim.now[0] += 2
    price(sim, 52)
    assert sim.engine.step_watch() and active(sim) == 0
    assert len(sim.store.pairs(active=True)) == 1 and sim.skips() == []


def test_absolute_backoff_to_atomic_pair_and_single_execution(sim):
    settings(sim, watch_window_seconds=12)
    row = enqueue(sim)
    assert active(sim) == 1 and sim.skips() == []
    execute = sim.engine.executor.execute_pair

    def observe(intents):
        pair_id = intents[0]['pair_id']
        assert claim(sim, 'first')['pair_id'] == pair_id and active(sim) == 0
        assert sim.store.get_pair(pair_id)['state'] == 'OPENING'
        return execute(intents)

    with patch.object(sim.engine.executor, 'execute_pair', side_effect=observe) as sent:
        assert not sim.engine.step_watch()
        sim.now[0] += 1
        price(sim, 24)
        assert sim.engine.step_watch() and not sim.engine.step_watch()
        sim.now[0] += 1.99
        assert not sim.engine.step_watch()
        sim.now[0] += .01
        price(sim, 28)
        assert sim.engine.step_watch()
        assert not sim.engine.step_watch()
        sim.engine.ingest(row)
        sent.assert_called_once()
    assert sim.store.pairs()[0]['state'] == 'OPEN'
    assert len(sim.store.all_orders()) == 2 and not sim.skips()


def test_duplicate_preserves_deadline_and_expiry_works_while_gated(sim):
    settings(sim, watch_window_seconds=12)
    enqueue(sim, age=116)
    sim.now[0] += 2
    sim.engine.ingest(sim.trigger('duplicate'))
    sim.engine.risk = 'STOP'
    sim.now[0] += 2
    assert not sim.engine.step_watch() and not sim.engine.step_watch()
    assert active(sim) == 0
    assert sim.skips() == [
        dict(id='duplicate', reason='filter_or_open_gate', stage='watch_duplicate'),
        dict(id='first', reason='review_rejected', stage='watch_expired', watch_attempts=1)]


def test_capacity_and_only_one_heavy_review_per_step(sim):
    settings(sim, watch_window_seconds=12)
    price(sim, 22)
    buy = next(iter(sim.market.mapping.values()))
    for n in range(9):
        row = sim.trigger(str(n))
        inst = replace(buy, market=replace(buy.market, raw_symbol=f'RAW{n}USDT'))
        sim.market.mapping[inst.market.key] = inst
        sim.accounts.fee_snapshots[inst.market.key] = sim.accounts.fee_snapshots[buy.market.key]
        row['buy_market_key'] = inst.dump()['market']
        sim.engine.ingest(row)
    assert active(sim) == 8
    assert sim.skips() == [dict(id='8', reason='review_rejected', stage='watch_full')]
    sim.now[0] += 1
    with patch.object(sim.engine, 'opening_review', wraps=sim.engine.opening_review) as reviewed:
        assert sim.engine.step_watch()
        reviewed.assert_called_once()
        assert reviewed.call_args.kwargs['timeout_seconds'] == .75


@pytest.mark.parametrize('pause', ['STOP', 'HALTING', 'HALTED', 'close'])
def test_pause_or_close_abandons_and_never_revives(sim, pause):
    settings(sim, watch_window_seconds=12)
    enqueue(sim)
    if pause == 'close':
        sim.engine.close()
    elif pause == 'STOP':
        sim.engine.stop_file.touch()
        assert not sim.engine.step_watch()
        sim.engine.stop_file.unlink()
    else:
        sim.store.set_meta('state', pause)
        assert not sim.engine.step_watch()
        sim.store.set_meta('state', 'RUNNING')
    sim.now[0] += 3
    assert not sim.engine.step_watch()
    assert active(sim) == 0 and sim.store.pairs() == []
    assert sim.skips() == [dict(id='first', reason='open_gate_changed', stage='watch_abandoned', watch_attempts=1)]


def test_all_offsets_exhausted_before_window_end(sim):
    settings(sim, watch_window_seconds=30)
    enqueue(sim)
    for delta in (1, 2, 3, 4):
        sim.now[0] += delta
        sim.engine.account_cache.publish(sim.snapshot())
        assert sim.engine.step_watch()
    assert not sim.engine.step_watch()
    assert sim.skips() == [dict(id='first', reason='review_rejected', stage='watch_expired', watch_attempts=5)]


def test_admin_pause_and_resume_between_steps_invalidates_watch(sim):
    settings(sim, watch_window_seconds=12)
    enqueue(sim)
    admin = Management(Path(sim.tmp.name) / 'exec.db', stop_file=sim.engine.stop_file)
    admin.write(('opening', 'pause'), dict(expected_paused=False))
    admin.write(('opening', 'resume'), dict(expected_paused=True))
    price(sim, 40)
    sim.now[0] += 1
    assert not sim.engine.step_watch()
    assert active(sim) == 0 and sim.skips()[-1]['stage'] == 'watch_abandoned'


def test_expiry_during_book_request_prevents_execution(sim):
    settings(sim, watch_window_seconds=12)
    enqueue(sim, age=118)
    sim.now[0] += 1

    def slow(legs):
        sim.now[0] += 1
        return fixtures.books(sim.now[0])

    sim.market.books = slow
    assert sim.engine.step_watch()
    assert sim.store.pairs() == [] and sim.store.all_orders() == []
    assert sim.skips() == [dict(id='first', reason='review_rejected', stage='watch_expired', watch_attempts=2)]


def test_restart_recovers_orphan_but_preserves_persisted_pair(sim):
    path = Path(sim.tmp.name) / 'crash.db'
    with Store(path) as old:
        for identity in ('orphan', 'linked'):
            old.claim(identity, {})
            old.mark_watching(identity)
        old.pair(dict(id='saved', trigger_id='linked', state='SHADOW'))
    with Store(path) as fresh:
        engine = Engine(fresh, sim.market, sim.accounts, clock=sim.engine.clock,
                        config={'CROSSEX_RISK_SCOPE': 'dedicated_account'})
        with patch.object(engine, 'start_background'), patch.object(engine, 'reconcile'):
            engine.startup()
            engine.startup()
        engine.close()
        rows = {key: json.loads(value) for key, value in fresh.db.execute('SELECT id,value FROM triggers')}
        assert rows['linked'] == dict(watching=False, pair_id='saved')
        assert rows['orphan']['skip_reason'] == 'open_gate_changed'
        skips = [json.loads(e['value']) for e in fresh.events() if e['kind'] == 'SKIP']
        assert skips == [dict(id='orphan', reason='open_gate_changed', stage='watch_abandoned')]


def test_timeout_reaches_public_batch_and_legacy_signature_still_works(sim):
    legs = list(sim.market.mapping.values())
    market = object.__new__(MarketData)
    market.clock = sim.engine.clock
    market.batch = Mock(return_value=fixtures.books(sim.now[0]))
    with patch.object(sim.engine, 'market', market), patch('time.monotonic', return_value=43):
        assert all(sim.engine.fetch_opening_books(legs, timeout_seconds=.75))
        assert market.batch.call_args.kwargs['deadline'] == 43.75
        market.opening_books = lambda instruments: fixtures.books(sim.now[0])
        assert all(sim.engine.fetch_opening_books(legs, timeout_seconds=.75))


def test_stale_hot_books_use_one_bounded_request_per_round(sim):
    settings(sim, watch_window_seconds=12)
    enqueue(sim)
    sim.now[0] += 1
    with patch.object(sim.engine, 'fetch_opening_books', return_value=[None, None]) as fetch:
        assert sim.engine.step_watch()
        fetch.assert_called_once()
        assert fetch.call_args.kwargs['timeout_seconds'] == .75
        assert not sim.engine.step_watch()
    assert active(sim) == 1 and not sim.skips()


def test_static_funding_rejection_precedes_watchable_book_failure(sim):
    settings(sim, watch_window_seconds=12)
    row = sim.trigger()
    funding = sim.market.funding(list(sim.market.mapping.values()))
    funding[1]['next'] = sim.now[0] + 1799
    sim.market.funding = lambda legs: funding
    with patch.object(sim.market, 'books', return_value=[None, None]) as books:
        sim.engine.ingest(row)
        books.assert_not_called()
    assert active(sim) == 0 and sim.skips()[-1]['reason'] == 'funding_unknown_or_near'


def test_config_change_while_waiting_abandons_claim(sim):
    settings(sim, watch_window_seconds=12)
    enqueue(sim)
    settings(sim, order_usd_max=25)
    sim.now[0] += 1
    assert not sim.engine.step_watch()
    assert active(sim) == 0 and not sim.store.pairs()
    assert sim.skips()[-1]['reason'] == 'config_version_changed'


@pytest.mark.parametrize('change', ['fee', 'config', 'volume', 'exposure', 'pause', 'position'])
def test_gate_changes_during_hot_review_cannot_create_pair(sim, change):
    settings(sim, watch_window_seconds=12)
    enqueue(sim)
    price(sim, 40)
    sim.now[0] += 1
    original = sim.engine.opening_review

    def change_during_review(*args, **kwargs):
        result = original(*args, **kwargs)
        if change == 'fee':
            sim.accounts.fee_snapshots.clear()
        elif change == 'config':
            settings(sim, min_excess_bps=50)
        elif change == 'volume':
            sim.market.cached_turnovers = lambda legs: [0, 0]
        elif change == 'exposure':
            sim.engine.limits.exposure = lambda snapshot: dec(600)
        elif change == 'pause':
            sim.engine.stop_file.touch()
        else:
            sim.store.pair(dict(id='foreign', state='OPEN', base='BTC'))
        return result

    with patch.object(sim.engine, 'opening_review', side_effect=change_during_review):
        assert sim.engine.step_watch()
    assert active(sim) == 0 and 'pair_id' not in claim(sim, 'first')
    assert not sim.store.all_orders() and len(sim.skips()) == 1


def test_engine_sizes_down_using_discrete_funding_and_frozen_fraction(sim):
    settings(sim, min_excess_bps=8, min_target_net_bps=12, convergence_fraction=.7, funding_stress_seconds=600)
    payload = sim.trigger()
    now = sim.now[0]
    funding = [dict(rate='0', interval=28800, next=now+5000, captured_at=now, history_ok=True,
                    max_abs_24h='0'),
               dict(rate='-.00007', interval=28800, next=now+5200, captured_at=now, history_ok=True,
                    max_abs_24h='.00007')]
    sim.market.funding = lambda legs: funding
    sim.market.books = lambda legs: [
        Book([['100', '10']], [['100', '.2504'], ['100.03', '10']], now),
        Book([['100.30', '.2506'], ['100.27', '10']], [['100.31', '10']], now)]
    # 顶档费用为 8 bp，卖腿支付 0.7021 bp；目标净利门槛只允许在浅档成交。
    pair = sim.engine.ingest(payload)
    assert pair['state'] == 'OPEN'
    assert dec(pair['sizing']['stepped_down_from']) == dec('.498')
    assert dec(pair['fill']['quantity']) == dec('.250')
    assert dec(pair['fill']['funding_cost_bps']) == dec('.7021')
    assert dec(pair['fill']['target_net_bps']) == dec('12.2979')


def test_corrupt_config_stops_opening_and_allows_existing_exit(sim):
    pair = sim.engine.ingest(sim.trigger())
    sim.store.set_meta('runtime_config', dict(version='broken'))
    sim.engine.ingest(sim.trigger('new'))
    assert sim.skips()[-1]['reason'] == 'config_unreadable'
    sim.engine.close_pair(pair, 'manual')
    assert pair['state'] == 'CLOSED'


def test_fraction_frozen_across_ingest_send_and_track(sim):
    settings(sim, convergence_fraction=.7, funding_stress_seconds=600)
    price(sim, 24)
    with patch('tools.crossex_exec.engine.send_review', wraps=send_review) as sent:
        pair = sim.engine.ingest(sim.trigger())
        assert pair['state'] == 'OPEN'
        assert sent.call_count == 2  # Shared send gate, then release after the SENT commit.
        assert sent.call_args_list[0] == sent.call_args_list[1]
        assert dec(pair['fill']['target_net_bps']) == dec('8.8')
    settings(sim, convergence_fraction=.5)
    price(sim, 10)
    sim.engine.track(pair)
    assert pair['state'] == 'OPEN'
    price(sim, 7)
    sim.engine.track(pair)
    assert pair['exit_reason'] == 'converged' and pair['state'] == 'CLOSED'


def test_cold_prune_uses_fraction_and_short_baseline(rig):
    engine, feed, _, ingest = rig
    engine.settings.update(dict(convergence_fraction=.7, funding_stress_seconds=600), source='admin_api')
    feed.sell_price = '100.24'
    with patch.object(engine.baseline, 'short_window_assessment',
                      wraps=engine.baseline.short_window_assessment) as assess:
        pair = ingest('cold')
        assert pair['state'] == 'SHADOW' and assess.call_count == 2
        assert dec(pair['fill']['target_net_bps']) == dec('8.8')


def test_cold_near_miss_populates_watch_and_hot_book_reaches_batch(rig):
    engine, feed, _, ingest = rig
    engine.settings.update(dict(watch_window_seconds=12), source='admin_api')
    feed.sell_price = '100.22'
    assert ingest('cold') is None and not engine.store.pairs()
    feed.sell_price = '100.28'
    feed.now += 1
    with patch.object(MarketData, 'opening_books', autospec=True, side_effect=MarketData.opening_books) as booked:
        assert engine.step_watch()
        booked.assert_called_once()
        assert 'deadline' in booked.call_args.kwargs
    assert engine.store.pairs()[0]['state'] == 'SHADOW' and len(engine.store.all_orders()) == 2


@pytest.mark.parametrize('heavy', [True, False])
def test_main_shares_heavy_budget_after_tick_and_reconcile(sim, heavy, monkeypatch):
    path = Path(sim.tmp.name) / 'main.db'
    order = []
    engine = Mock()
    engine.tick.side_effect = lambda: order.append('tick')
    engine.reconcile_if_refresh_pending.side_effect = lambda: order.append('reconcile')

    def step():
        order.append('watch')
        with Store(path) as store:
            store.set_meta('state', 'HALTED')
        return heavy

    engine.step_watch.side_effect = step
    monkeypatch.setitem(sys.modules, 'fcntl', SimpleNamespace(flock=lambda *args: None, LOCK_EX=1, LOCK_NB=2))
    monkeypatch.setattr(cli, 'load_env', lambda _: {'CROSSEX_DB': str(path)})
    monkeypatch.setattr(cli, 'Engine', lambda *args, **kwargs: engine)
    monkeypatch.setattr(cli, 'MarketData', Mock())
    monkeypatch.setattr(cli, 'start_api', lambda *args, **kwargs: None)
    monkeypatch.setattr(cli.signal, 'signal', Mock())
    monkeypatch.setattr(cli.time, 'sleep', Mock())
    monkeypatch.setattr(cli, 'emit', Mock())
    monkeypatch.setattr(cli, 'consume_triggers', lambda *args: order.append('consume'))
    assert cli.main(['run']) == 0
    assert order == ['tick', 'reconcile', 'watch'] + ([] if heavy else ['consume'])


@pytest.mark.parametrize('effective,persistent,expected', [(51, False, 'baseline_not_flat'),
                                                         (20, True, 'structural_spread'), (20, False, None)])
def test_effective_baseline_frozen_or_rejected_before_pair(sim, effective, persistent, expected):
    settings(sim, funding_stress_seconds=600)
    with patch.object(sim.engine.baseline, 'short_window_assessment',
                      return_value=dict(effective_baseline_bps=effective, persistent=persistent)):
        pair = sim.engine.ingest(sim.trigger())
    if expected:
        assert pair is None and sim.skips()[-1]['reason'] == expected
    else:
        assert pair['state'] == 'OPEN' and dec(pair['baseline_at_open']) == effective
        assert dec(pair['excess_at_open']) == 180


@pytest.mark.parametrize('offset,reason', [(7800.25, 'send_spread_or_limit_changed'), (1800.25, 'send_funding_stale')])
def test_sent_commit_crosses_funding_boundary_before_transport(sim, offset, reason):
    settings(sim, funding_stress_seconds=600)
    row = sim.trigger()
    now = sim.now[0]
    price(sim, 28)
    funding = sim.market.funding(list(sim.market.mapping.values()))
    for leg in funding:
        leg.update(next=now + offset)
    funding[0].update(rate='.001' if offset > 7200 else '0')
    sim.market.funding = lambda _: funding
    save = sim.store.save_orders
    def delayed(orders, kind):
        save(orders, kind)
        if kind == 'SENT':
            assert all(o['state'] == 'SENT' for o in sim.store.all_orders())
            sim.now[0] += .5
    def release(orders):
        with pytest.raises(ValueError, match=f'^{reason}$') as caught:
            sim.engine.check_release(list(reversed(orders)))
        raise caught.value
    with patch.object(sim.store, 'save_orders', side_effect=delayed), \
            patch.object(sim.engine.executor, 'check_release', side_effect=release) as released:
        sim.engine.ingest(row)
    released.assert_called_once()
    assert [o['state'] for o in sim.store.all_orders()] == ['UNSENT', 'UNSENT']
    assert not any(event[0] == 'place' for event in sim.trace)


def short_samples(sim, value):
    sim.store.db.execute("""UPDATE baseline_samples SET bps=? WHERE pair_key=?
                            AND at BETWEEN ? AND ?""",
                         (str(value), 'BTC|binance|bitget', sim.now[0] - 600, sim.now[0]))


@pytest.mark.parametrize('retry,short_bps,send_bps,expected', [
    (False, 100, 200, 'structural_spread'), (True, 16, 32, 'structural_spread'),
    (True, 51, 200, 'baseline_not_flat'), (False, 6, 28, 'send_spread_or_limit_changed'),
    (True, 20, 202, None)])
def test_send_uses_latest_books_and_short_history_with_default_stress(sim, retry, short_bps, send_bps, expected):
    assert sim.engine.settings.read()['values']['funding_stress_seconds'] == -1
    row = sim.trigger()
    price(sim, 200 if retry else send_bps)
    execute = sim.engine.executor.execute_pair
    def change(intents):
        short_samples(sim, short_bps)
        if retry:
            sim.now[0] += 1.01
            price(sim, send_bps)
        return execute(intents)
    errors = []
    def before_send(intents):
        try:
            sim.engine.check_pair(intents)
        except ValueError as error:
            errors.append(str(error))
            raise
    with patch.object(sim.engine.executor, 'execute_pair', side_effect=change), \
            patch.object(sim.engine.executor, 'check_pair', side_effect=before_send):
        pair = sim.engine.ingest(row)
    if expected:
        assert errors == [expected]
        assert [o['state'] for o in sim.store.all_orders()] == ['UNSENT', 'UNSENT']
        assert not any(event[0] == 'place' for event in sim.trace)
    else:
        assert pair['state'] == 'OPEN' and dec(pair['baseline_at_open']) == 20
        assert dec(pair['fill']['baseline_bps']) == 20
        assert dec(pair['excess_at_open']) == 182
        assert dec(pair['fill']['target_spread_bps']) == 111


def test_default_stress_rejects_persistent_short_discount_at_review(sim):
    short_samples(sim, 20)
    price(sim, 40)
    assert sim.engine.ingest(sim.trigger()) is None
    assert sim.skips()[-1]['reason'] == 'structural_spread'
    assert sim.store.pairs() == []


@pytest.mark.parametrize('gate', ['check_pair', 'check_release'])
@pytest.mark.parametrize('source', ['admin', 'file'])
def test_pause_cycle_after_watch_pair_commit_prevents_both_sends(sim, gate, source):
    settings(sim, watch_window_seconds=12)
    enqueue(sim)
    sim.now[0] += 1
    price(sim, 40)
    engine = sim.engine
    observed = []
    def pause_before_gate(orders):
        pair = sim.store.get_pair(orders[0]['pair_id'])
        assert tuple(pair['watch_pause_epoch']) == engine._current_pause_epoch()
        if source == 'admin':
            admin = Management(Path(sim.tmp.name) / 'exec.db', stop_file=engine.stop_file)
            admin.write(('opening', 'pause'), dict(expected_paused=False))
            admin.write(('opening', 'resume'), dict(expected_paused=True))
        else:
            engine.stop_file.touch()
            assert not engine.can_open()
            epoch = engine._current_pause_epoch()
            assert epoch == engine._current_pause_epoch()
            stamp = engine.stop_file.stat().st_mtime_ns + 1_000_000_000
            os.utime(engine.stop_file, ns=(stamp, stamp))
            assert engine._current_pause_epoch()[1] > epoch[1]
            engine.stop_file.unlink()
        try:
            getattr(engine, gate)(orders)
        except ValueError as error:
            observed.append(str(error))
            raise
    with patch.object(engine.executor, gate, side_effect=pause_before_gate):
        assert engine.step_watch()
    assert observed == ['open_gate_changed']
    assert sim.store.pairs()[0]['state'] == 'SKIPPED'
    trigger = claim(sim, 'first')
    assert 'pair_id' not in trigger and trigger['abandoned_pair_id'] == sim.store.pairs()[0]['id']
    assert trigger['skip_reason'] == 'open_gate_changed' and not trigger['watching']
    assert sim.skips()[-1]['stage'] == ('release' if gate == 'check_release' else 'send')
    assert [o['state'] for o in sim.store.all_orders()] == ['UNSENT', 'UNSENT']
    assert not any(event[0] == 'place' for event in sim.trace)


@pytest.mark.parametrize('cold', ['fees', 'settings', 'leverage', 'funding', 'oi', 'volumes', None])
def test_hot_watch_never_refreshes_slow_dependencies(rig, cold):
    engine, feed, private, ingest = rig
    engine.settings.update(dict(watch_window_seconds=12), source='admin_api')
    feed.sell_price = '100.22'
    assert ingest('first') is None and engine._watch
    if cold == 'fees':
        engine.accounts.fee_snapshots.clear()
    elif cold == 'settings':
        engine.accounts._bitget_settings_cache = None
    elif cold == 'leverage':
        engine.accounts.leverages.clear()
        engine.live = engine.executor.live = True
    elif cold == 'funding':
        engine._funding_review_cache.clear()
    elif cold == 'oi':
        engine._oi_payload_cache.clear()
    elif cold == 'volumes':
        engine.store.set_meta('market_tickers', {})
    feed.sell_price = '100.28'
    feed.now += 1
    feed.calls.clear()
    private.calls.clear()
    with patch.object(engine.accounts, 'fees') as fees, patch.object(engine.accounts, 'ensure_opening_leverage') as write, \
            patch.object(engine, 'check_volumes') as volumes:
        engine.step_watch()
        fees.assert_not_called()
        volumes.assert_not_called()
        write.assert_not_called()
    assert not private.calls and not engine._watch
    if cold:
        assert not feed.calls and not engine.store.pairs()
        skips = [json.loads(e['value']) for e in engine.store.events() if e['kind'] == 'SKIP']
        assert skips[-1]['stage'] == 'watch_abandoned'
    else:
        assert sorted(feed.calls) == ['depth', 'merge-depth']
        assert engine.store.pairs()[0]['state'] == 'SHADOW'


@pytest.mark.parametrize('cache', ['_oi_payload_cache', '_funding_review_cache'])
def test_hot_cache_expiring_after_precheck_never_starts_a_refresh(rig, cache):
    engine, feed, private, ingest = rig
    engine.settings.update(dict(watch_window_seconds=12), source='admin_api')
    feed.sell_price = '100.22'
    assert ingest('first') is None and engine._watch
    check = engine._has_cold_review_dependency
    def expire(legs):
        assert not check(legs)
        getattr(engine, cache).clear()
        return False
    feed.now += 1
    feed.calls.clear()
    private.calls.clear()
    with patch.object(engine, '_has_cold_review_dependency', side_effect=expire):
        engine.step_watch()
    assert not feed.calls and not private.calls and not engine._watch
    assert not engine.store.pairs()


def test_delayed_duplicate_after_expiration_uses_opened_at(sim):
    settings(sim, watch_window_seconds=12)
    row = enqueue(sim)
    sim.now[0] += 13
    assert not sim.engine.step_watch()
    delayed = sim.trigger('late')
    delayed['opened_at'] = row['opened_at'] + 11.999
    sim.engine.ingest(delayed)
    assert sim.skips()[-1] == dict(id='late', reason='filter_or_open_gate', stage='watch_duplicate')
    assert not sim.engine._watch
    fresh = sim.trigger('fresh')
    fresh['opened_at'] = row['opened_at'] + 12
    sim.engine.ingest(fresh)
    assert claim(sim, 'fresh')['watching']


def test_duplicate_history_keeps_live_windows_bounded(sim):
    settings(sim, watch_window_seconds=12)
    now = sim.now[0]
    engine = sim.engine
    engine._watch_recent_until = {(str(n), 'sell'): now for n in range(256)}
    price(sim, 22)
    sim.engine.ingest(sim.trigger('full'))
    assert len(engine._watch_recent_until) == 256 and not engine._watch
    assert sim.skips()[-1]['stage'] == 'watch_full'
    engine._watch_recent_until[('0', 'sell')] = now - 120
    enqueue(sim, 'room')
    assert len(engine._watch_recent_until) == 256 and ('0', 'sell') not in engine._watch_recent_until


@pytest.mark.parametrize('states,aborted', [
    ([], True), (['INTENT', 'UNSENT'], True), (['SHADOW'], True),
    (['UNSENT', 'SENT'], False), (['ACK'], False), (['UNKNOWN'], False), (['TERMINAL'], False)])
def test_skip_preserves_link_if_any_order_may_have_been_sent(sim, states, aborted):
    sim.store.claim('id', {})
    sim.store.mark_watching('id')
    sim.store.pair(dict(id='p', state='OPENING'))
    sim.store.complete_watch_open('id', 'p')
    for n, state in enumerate(states):
        sim.store.save_order(dict(cid=str(n), pair_id='p', state=state))
    for _ in range(2):
        sim.store.skip('id', 'book_skew', stage='send')
    if aborted:
        assert claim(sim, 'id') == dict(abandoned_pair_id='p', skip_reason='book_skew', watching=False)
        assert sim.store.get_pair('p')['state'] == 'SKIPPED' and len(sim.skips()) == 1
    else:
        assert claim(sim, 'id') == dict(pair_id='p', watching=False)
        assert sim.store.get_pair('p')['state'] == 'OPENING' and not sim.skips()
