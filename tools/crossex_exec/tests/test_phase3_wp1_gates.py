"""Offline opening admission, settings publication, and funding history regressions."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from tools.crossex_exec.accounts import Accounts, BitgetLeverageSkipped
from tools.crossex_exec.adapters import Bitget, CrossEx
from tools.crossex_exec.market import history_url, parse_history
from tools.fill_sim.core import Market, dec
from test_auto_leverage import (BG_LEVERAGE, BG_ORDERS, BG_SETTINGS, BITGET, GATE, GATE_LEVERAGE,
                                LeverageHTTP, catalog_instrument, engine, events, http)
from test_engine import trigger
from test_exec import setUpModule, tearDownModule
from test_funnel_e4_latency import rig
from test_phase1_wp2 import price, settings, sim
from test_phase2_wp3 import desk, finish


def leverage_accounts(runtime, transport):
    accounts = Accounts(CrossEx(transport), Bitget(transport), risk_confirmed=True, clock=runtime.clock)
    accounts.fee_snapshots = runtime.accounts.fee_snapshots
    accounts.leverages[GATE] = '3'
    return accounts


@pytest.mark.parametrize(('bps', 'watch', 'lev'), [(-20, 0, '20'), (22, 0, '5'), (22, 12, '20')])
def test_rejected_or_watching_never_reserves_a_write(sim, bps, watch, lev):
    transport = LeverageHTTP()
    transport.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = lev
    runtime = sim.engine
    runtime.accounts = leverage_accounts(runtime, transport)
    settings(sim, watch_window_seconds=watch)
    price(sim, bps)
    with patch.object(runtime.accounts, 'ensure_opening_leverage', wraps=runtime.accounts.ensure_opening_leverage) as write:
        runtime.ingest(sim.trigger('weak'))
        if watch:
            assert runtime._watch
            sim.now[0] += 1
            runtime.step_watch()
            assert runtime._watch
        else:
            assert sim.skips()[-1]['reason'] == 'review_rejected'
        write.assert_not_called()
    assert not transport.writes and not runtime.store.meta('leverage_set_window', [])
    assert not runtime.store.pairs() and not runtime.store.all_orders()


@pytest.mark.parametrize(('mode', 'fade'), [('taker', False), ('maker', False), ('taker', True), ('maker', True)])
def test_qualified_entry_is_repriced_after_confirmed_write(desk, mode, fade):
    world, tape = desk
    runtime = world.engine
    if mode == 'taker':
        world.prices[1] = dec(102)
        world.advance()
    transport = LeverageHTTP()
    transport.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
    private = leverage_accounts(runtime, transport)
    world.accounts.check_instruments = private.check_instruments
    world.accounts.ensure_opening_leverage = private.ensure_opening_leverage
    trace = []
    review_entry = runtime._review_entry

    def observe(*args, **options):
        trace.append(('review', world.now))
        books, fill, evidence, maker_entry = review_entry(*args, **options)
        assert all(book.received_at == world.now for book in books)
        trace.append(('maker' if maker_entry else 'taker', world.now))
        return books, fill, evidence, maker_entry

    def write():
        trace.append(('write', world.now))
        world.now += 1.3
        if fade:
            world.prices[1] = dec(100)

    start = world.now
    transport.before_write = write
    with patch.object(runtime, '_review_entry', side_effect=observe):
        world.open()
    assert trace[:4] == [('review', start), (mode, start), ('write', start), ('review', start + 1.3)]
    assert transport.writes == [(BG_LEVERAGE, dict(category='USDT-FUTURES', symbol=BITGET,
                                                   marginMode='crossed', leverage='3'))]
    assert len(runtime.store.meta('leverage_set_window')) == 1
    if fade:
        assert len(trace) == 4 and not world.sends and tape.order is None
        assert not runtime.store.pairs() and events(runtime, 'SKIP')[-1]['reason'] == 'review_rejected'
    else:
        assert trace[-1] == (mode, start + 1.3)
        pair, = runtime.store.pairs()
        assert pair['last_good'] == [start + 1.3] * 2
        if mode == 'maker':
            assert pair['maker_phase'] == 'RESTING'
            tape.match(pair['fill']['quantity'])
            pair = finish(world, pair)
        assert pair['state'] == 'OPEN'


def test_cold_prefetch_is_discarded_even_if_still_under_one_second(rig):
    runtime, feed, _, ingest = rig
    transport = LeverageHTTP()
    transport.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
    runtime.accounts = leverage_accounts(runtime, transport)
    runtime.live = runtime.executor.live = True

    def fade():
        feed.now += .2
        feed.sell_price = '100.01'

    transport.before_write = fade
    with patch.object(runtime, 'opening_review', wraps=runtime.opening_review) as reviews:
        assert ingest('cold-spike') is None
    first, second = reviews.call_args_list
    assert first.kwargs['prefetched_book_attempt'] and 'prefetched_book_attempt' not in second.kwargs
    assert feed.calls.count('depth') == feed.calls.count('merge-depth') == 2
    assert len(transport.writes) == 1 and not runtime.store.pairs()
    assert events(runtime, 'SKIP')[-1]['reason'] == 'review_rejected'


@pytest.mark.parametrize('failure', ['occupied', 'write_failed', 'expired_after_write', 'paused_after_write', 'fade'])
def test_watch_write_outcomes(sim, failure):
    runtime = sim.engine
    transport = LeverageHTTP()
    transport.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
    runtime.accounts = leverage_accounts(runtime, transport)
    settings(sim, watch_window_seconds=12)
    price(sim, 22)
    runtime.ingest(sim.trigger('watch'))
    item, = runtime._watch.values()
    assert not transport.writes
    sim.now[0] += 1
    price(sim, 52)

    def after_admission():
        if failure == 'expired_after_write':
            sim.now[0] = item.expires_at
        elif failure == 'paused_after_write':
            runtime.stop_file.touch()
            runtime._current_pause_epoch()
            runtime.stop_file.unlink()
        elif failure == 'fade':
            price(sim, 22)

    # Expire after confirmation, separately from the five-second write deadline.
    ensure = runtime.accounts.ensure_opening_leverage
    def write(*args, **kwargs):
        ensure(*args, **kwargs)
        after_admission()

    if failure == 'occupied':
        transport.responses[BG_ORDERS] = {'list': [dict(symbol=BITGET)], 'cursor': ''}
    elif failure == 'write_failed':
        transport.write_error = TimeoutError()
    with patch.object(runtime.accounts, 'ensure_opening_leverage', side_effect=write) as attempt:
        runtime.step_watch()
        attempt.assert_called_once()
    assert not runtime.store.pairs() and not runtime.store.all_orders()
    assert len(transport.writes) == int(failure != 'occupied')
    if failure == 'fade':
        assert runtime._watch[item.key].last_reason == 'review_rejected'
        private_reads = len(transport.calls)
        sim.now[0] += 2
        price(sim, 52)
        runtime.accounts.position_snapshot = sim.snapshot
        runtime.step_watch()
        assert len(transport.writes) == 1 and len(transport.calls) == private_reads
        assert runtime.store.pairs()[0]['state'] == 'OPEN'
    else:
        assert not runtime._watch
        skip = sim.skips()[-1]
        if failure in ('occupied', 'write_failed'):
            assert skip['reason'] == ('leverage_set_skipped' if failure == 'occupied' else 'leverage_set_failed')
            assert skip['stage'] == 'watch_abandoned'
        else:
            assert skip['stage'] == ('watch_expired' if failure == 'expired_after_write' else 'watch_abandoned')


@pytest.mark.parametrize('lev', ['1', '2'])
def test_compliant_leverage_does_not_write(engine, http, lev):
    selected = catalog_instrument('2')
    engine.market.mapping[selected.market.key] = selected
    engine.accounts.leverages[GATE] = http.responses[GATE_LEVERAGE][GATE] = lev
    http.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = lev
    with patch.object(engine.accounts, 'ensure_opening_leverage') as write, \
            patch.object(engine.executor, 'execute_pair', return_value=[]), patch.object(engine, 'balance'):
        assert engine.ingest(trigger()) is not None
        write.assert_not_called()
    assert not http.writes and not engine.store.meta('leverage_set_window', [])


def test_isolated_before_books_or_write(engine, http):
    http.responses[BG_SETTINGS]['symbolConfigList'][0]['marginMode'] = 'isolated'
    with patch.object(engine, 'opening_review') as review, patch.object(engine.accounts, 'ensure_opening_leverage') as write:
        assert engine.ingest(trigger()) is None
        review.assert_not_called()
        write.assert_not_called()
    assert events(engine, 'LEVERAGE_OUTCOME')[-1]['cause'] == 'not_crossed'


@pytest.mark.parametrize('old_error', [False, True])
def test_older_settings_response_cannot_replace_or_clear_confirmed_cache(engine, http, old_error):
    accounts = engine.accounts
    accounts.leverages[GATE] = '3'
    http.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
    captured, release = threading.Event(), threading.Event()

    def after_read(path):
        if path == BG_SETTINGS and not captured.is_set():
            captured.set()  # The transport has already copied the 5x response.
            assert release.wait(5)
            if old_error:
                raise OSError('old request failed')

    http.after_read = after_read
    with ThreadPoolExecutor(1) as pool:
        slow = pool.submit(accounts._bitget_leverage, BITGET)
        try:
            assert captured.wait(5)
            accounts.ensure_opening_leverage([('bitget', BITGET)], engine.store, lambda: True)
            legs = list(engine.market.mapping.values())
            count = len(http.calls)
            accounts.check_instruments(legs, use_cached_settings=True, cache_only=True)
        finally:
            release.set()
        with pytest.raises(BitgetLeverageSkipped):
            slow.result()
        accounts.check_instruments(legs, use_cached_settings=True, cache_only=True)
    assert len(http.calls) == count
    assert accounts.bitget_symbol_configs[BITGET]['leverage'] == '3'


def test_stale_admission_read_rejected_after_epoch_invalidation(engine, http):
    accounts = engine.accounts
    accounts.leverages[GATE] = '3'
    http.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '3'
    captured, release = threading.Event(), threading.Event()

    def after_read(path):
        if path == BG_SETTINGS and not captured.is_set():
            captured.set()
            assert release.wait(5)

    http.after_read = after_read
    with ThreadPoolExecutor(1) as pool:
        slow = pool.submit(accounts._bitget_leverage, BITGET)
        try:
            assert captured.wait(5)
            http.responses[BG_SETTINGS]['symbolConfigList'][0]['marginMode'] = 'isolated'
            with pytest.raises(BitgetLeverageSkipped, match='leverage_set_skipped'):
                accounts._bitget_leverage(BITGET)
        finally:
            release.set()
        with pytest.raises(BitgetLeverageSkipped):
            slow.result()
    assert BITGET not in accounts.bitget_symbol_configs


def test_newer_isolated_read_clears_earlier_3x_cache(engine, http):
    accounts = engine.accounts
    accounts.leverages[GATE] = '3'
    http.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '3'
    http.responses[BG_SETTINGS]['symbolConfigList'][0]['marginMode'] = 'crossed'
    calls = [0]
    copied_one = threading.Event()
    allow_one = threading.Event()
    allow_two = threading.Event()

    def ordered_read(path):
        if path != BG_SETTINGS:
            return
        calls[0] += 1
        idx = calls[0]
        if idx == 1:
            copied_one.set()
            assert allow_one.wait(5)
        elif idx == 2:
            assert allow_two.wait(5)

    http.after_read = ordered_read
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(accounts._bitget_leverage, BITGET)
        assert copied_one.wait(5)
        http.responses[BG_SETTINGS]['symbolConfigList'][0]['marginMode'] = 'isolated'
        second = pool.submit(accounts._bitget_leverage, BITGET)
        allow_one.set()
        assert first.result() == 3
        allow_two.set()
        with pytest.raises(BitgetLeverageSkipped) as exc:
            second.result()
        assert exc.value.cause == 'not_crossed'
    legs = list(engine.market.mapping.values())
    with pytest.raises(BitgetLeverageSkipped) as watch_exc:
        accounts.check_instruments(legs, use_cached_settings=True, cache_only=True)
    assert watch_exc.value.cause == 'settings_cache_miss'


def test_cached_3x_hit_rejected_after_newer_5x_live_read(engine, http):
    accounts = engine.accounts
    accounts.leverages[GATE] = '3'
    http.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '3'
    assert accounts._bitget_leverage(BITGET) == 3
    captured, release = threading.Event(), threading.Event()
    orig_fn = __import__('tools.crossex_exec.accounts', fromlist=['_bitget_config_leverage'])._bitget_config_leverage

    def slow_hook(data, mode, sym, allow_missing):
        res = orig_fn(data, mode, sym, allow_missing)
        if res == 3 and not captured.is_set():
            captured.set()
            assert release.wait(5)
        return res

    with patch('tools.crossex_exec.accounts._bitget_config_leverage', side_effect=slow_hook):
        with ThreadPoolExecutor(1) as pool:
            stale_hit = pool.submit(accounts._bitget_leverage, BITGET, use_cached_settings=True, cache_only=True)
            assert captured.wait(5)
            http.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
            try:
                assert accounts._bitget_leverage(BITGET) == 5
            finally:
                release.set()
            with pytest.raises(BitgetLeverageSkipped) as exc:
                stale_hit.result()
            assert exc.value.cause == 'settings_cache_miss'
    assert accounts.bitget_symbol_configs[BITGET]['leverage'] == '5'


def test_dedicated_account_snapshot_change_blocks_leverage_write(engine, http):
    snapshot = engine.accounts.snapshot()
    updated = dict(snapshot, liabilities=[dict(coin='USDT', amount='10')])
    orig_risk = engine._check_review_risk
    calls = [0]

    def publish_after_first(values):
        res = orig_risk(values)
        calls[0] += 1
        if calls[0] == 2:
            engine.account_cache.publish(updated, time.time())
        return res

    with patch.object(engine, '_check_review_risk', side_effect=publish_after_first), \
            patch.object(engine.executor, 'execute_pair', return_value=[]):
        assert engine.ingest(trigger('dedicated-race')) is None
    assert not http.writes


def test_flatten_requested_after_first_write_records_gate_cause(desk):
    world, _ = desk
    runtime = world.engine
    world.prices[1] = dec(102)
    world.advance()
    transport = LeverageHTTP()
    transport.responses[GATE_LEVERAGE][GATE] = '5'
    transport.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
    private = leverage_accounts(runtime, transport)
    private.leverages[GATE] = '5'
    world.accounts.check_instruments = private.check_instruments
    world.accounts.ensure_opening_leverage = private.ensure_opening_leverage
    orig_write = transport.before_write

    def flatten_after_first():
        orig_write()
        if len(transport.writes) == 0:
            runtime.store.set_meta('flatten_requested', True)

    transport.before_write = flatten_after_first
    world.open()
    assert len(transport.writes) == 1
    skip = events(runtime, 'SKIP')[-1]
    outcome = events(runtime, 'LEVERAGE_OUTCOME')[-1]
    assert skip['reason'] == 'leverage_set_failed' and skip['cause'] == 'flatten_requested'
    assert outcome['outcome'] == 'leverage_set_failed' and outcome['gate_cause'] == 'flatten_requested'


def test_watch_post_write_timeout_at_expiry_records_watch_expired(sim):
    runtime = sim.engine
    transport = LeverageHTTP()
    transport.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
    runtime.accounts = leverage_accounts(runtime, transport)
    settings(sim, watch_window_seconds=12)
    price(sim, 22)
    runtime.ingest(sim.trigger('watch-post-timeout-exp'))
    item, = runtime._watch.values()
    sim.now[0] += 1
    price(sim, 52)
    orig_write = transport.before_write

    transport.write_error = TimeoutError('post_confirm_timeout')

    def timeout_at_expiry():
        orig_write()
        sim.now[0] = item.expires_at

    transport.before_write = timeout_at_expiry
    runtime.step_watch()
    assert len(transport.writes) == 1
    assert not runtime._watch
    skip = sim.skips()[-1]
    assert skip['stage'] == 'watch_expired'
    assert skip['post_write_stage'] == 'post_write_review'
    assert skip['post_write_reason'] == 'leverage_set_failed'


def test_snapshot_published_after_attempt_commit_blocks_on_send(engine, http):
    snapshot = engine.accounts.snapshot()
    updated = dict(snapshot, liabilities=[dict(coin='USDT', amount='10')])
    orig_req = http.request

    def inject_after_before_send(method, path, *args, **kwargs):
        if method == 'POST' and kwargs.get('before_send') is not None:
            orig_bs = kwargs['before_send']

            def wrapped_bs():
                orig_bs()
                engine.account_cache.publish(updated, time.time())

            wrapped_bs.on_send = orig_bs.on_send
            kwargs['before_send'] = wrapped_bs
        return orig_req(method, path, *args, **kwargs)

    with patch.object(http, 'request', side_effect=inject_after_before_send), \
            patch.object(engine.executor, 'execute_pair', return_value=[]):
        assert engine.ingest(trigger('late-snapshot-onsend')) is None
    assert not http.writes


def test_first_trigger_watch_enabled_stop_after_first_write_preserves_failure(sim):
    runtime = sim.engine
    transport = LeverageHTTP()
    transport.responses[GATE_LEVERAGE][GATE] = '5'
    transport.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
    runtime.accounts = leverage_accounts(runtime, transport)
    runtime.accounts.leverages[GATE] = '5'
    settings(sim, watch_window_seconds=12)
    price(sim, 52)
    orig_write = transport.before_write

    def create_stop_after_first():
        orig_write()
        if len(transport.writes) == 0:
            runtime.stop_file.touch()

    transport.before_write = create_stop_after_first
    runtime.ingest(sim.trigger('first-trigger-stop-midwrite'))
    assert len(transport.writes) == 1
    skip = sim.skips()[-1]
    outcome = events(runtime, 'LEVERAGE_OUTCOME')[-1]
    assert skip['reason'] == 'leverage_set_failed' and skip['cause'] == 'stop_file'
    assert outcome['outcome'] == 'leverage_set_failed' and outcome['gate_cause'] == 'stop_file'


def test_watch_stop_file_after_first_write_preserves_stop_file_and_failure(sim):
    runtime = sim.engine
    transport = LeverageHTTP()
    transport.responses[GATE_LEVERAGE][GATE] = '5'
    transport.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
    runtime.accounts = leverage_accounts(runtime, transport)
    runtime.accounts.leverages[GATE] = '5'
    settings(sim, watch_window_seconds=12)
    price(sim, 22)
    runtime.ingest(sim.trigger('watch-stop-midwrite'))
    sim.now[0] += 1
    price(sim, 52)
    orig_write = transport.before_write

    def create_stop_after_first():
        orig_write()
        if len(transport.writes) == 0:
            runtime.stop_file.touch()

    transport.before_write = create_stop_after_first
    runtime.step_watch()
    assert len(transport.writes) == 1
    assert not runtime._watch
    skip = sim.skips()[-1]
    outcome = events(runtime, 'LEVERAGE_OUTCOME')[-1]
    assert skip['reason'] == 'leverage_set_failed' and skip['cause'] == 'stop_file'
    assert outcome['outcome'] == 'leverage_set_failed' and outcome['gate_cause'] == 'stop_file'


def _wrap_onsend(transport, target_path, in_onsend):
    orig_req = transport.request

    def wrapped(method, path, *args, **kwargs):
        if method == 'POST' and path == target_path and kwargs.get('before_send') is not None:
            orig_bs = kwargs['before_send']
            orig_on_send = orig_bs.on_send

            def on_send_guard():
                in_onsend[0] = True
                try:
                    return orig_on_send()
                finally:
                    in_onsend[0] = False

            orig_bs.on_send = on_send_guard
        return orig_req(method, path, *args, **kwargs)

    return wrapped


@pytest.mark.parametrize('hook', ['watch_current', 'can_open', 'after_can_open_true', 'watch_current_true_post_stop'])
def test_stop_observed_inside_watch_or_can_open_after_first_write(sim, hook):
    runtime = sim.engine
    transport = LeverageHTTP()
    transport.responses[GATE_LEVERAGE][GATE] = '5'
    transport.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
    runtime.accounts = leverage_accounts(runtime, transport)
    runtime.accounts.leverages[GATE] = '5'
    settings(sim, watch_window_seconds=12)
    price(sim, 22)
    runtime.ingest(sim.trigger(f'watch-stop-{hook}'))
    sim.now[0] += 1
    price(sim, 52)
    target = '_current_pause_epoch' if hook in ('watch_current', 'watch_current_true_post_stop') else 'can_open'
    orig = getattr(runtime, target)
    injected = [False]
    in_onsend = [False]

    def spy(*args, **kwargs):
        if hook == 'watch_current_true_post_stop':
            res = orig(*args, **kwargs)
            if in_onsend[0] and not injected[0]:
                injected[0] = True
                runtime.stop_file.touch()
            return res
        if hook == 'after_can_open_true':
            res = orig(*args, **kwargs)
            if len(transport.writes) == 1 and not injected[0] and res:
                injected[0] = True
                runtime.stop_file.touch()
            return res
        if len(transport.writes) == 1 and not injected[0]:
            injected[0] = True
            runtime.stop_file.touch()
        return orig(*args, **kwargs)

    with patch.object(transport, 'request', side_effect=_wrap_onsend(transport, BG_LEVERAGE, in_onsend)), \
            patch.object(runtime, target, side_effect=spy):
        runtime.step_watch()
    assert len(transport.writes) == 1
    assert not runtime._watch
    skip = sim.skips()[-1]
    outcome = events(runtime, 'LEVERAGE_OUTCOME')[-1]
    assert skip['reason'] == 'leverage_set_failed' and skip['cause'] == 'stop_file'
    assert outcome['outcome'] == 'leverage_set_failed' and outcome['gate_cause'] == 'stop_file'


def test_watch_post_write_timeout_expired_and_pause_changed_records_expired(sim):
    runtime = sim.engine
    transport = LeverageHTTP()
    transport.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
    runtime.accounts = leverage_accounts(runtime, transport)
    settings(sim, watch_window_seconds=12)
    price(sim, 22)
    runtime.ingest(sim.trigger('watch-post-timeout-pause'))
    item, = runtime._watch.values()
    sim.now[0] += 1
    price(sim, 52)
    orig_write = transport.before_write
    transport.write_error = TimeoutError('post_confirm_timeout')

    def expire_and_pause():
        orig_write()
        sim.now[0] = item.expires_at
        runtime.stop_file.touch()

    transport.before_write = expire_and_pause
    runtime.step_watch()
    assert len(transport.writes) == 1
    assert not runtime._watch
    skip = sim.skips()[-1]
    assert skip['stage'] == 'watch_expired'
    assert skip['post_write_stage'] == 'post_write_review'
    assert skip['post_write_reason'] == 'leverage_set_failed'


def test_watch_expiry_inside_can_open_blocks_second_leverage_write(sim):
    runtime = sim.engine
    transport = LeverageHTTP()
    transport.responses[GATE_LEVERAGE][GATE] = '5'
    transport.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
    runtime.accounts = leverage_accounts(runtime, transport)
    runtime.accounts.leverages[GATE] = '5'
    settings(sim, watch_window_seconds=4)
    price(sim, 22)
    runtime.ingest(sim.trigger('watch-exp-can-open'))
    item, = runtime._watch.values()
    sim.now[0] += 3.5
    price(sim, 52)
    orig = runtime.can_open
    expired = [False]
    in_onsend = [False]

    def spy_can_open(*args, **kwargs):
        res = orig(*args, **kwargs)
        if in_onsend[0] and not expired[0]:
            expired[0] = True
            sim.now[0] = item.expires_at
        return res

    with patch.object(transport, 'request', side_effect=_wrap_onsend(transport, BG_LEVERAGE, in_onsend)), \
            patch.object(runtime, 'can_open', side_effect=spy_can_open):
        runtime.step_watch()
    assert len(transport.writes) == 1
    assert not runtime._watch
    skip = sim.skips()[-1]
    assert skip['stage'] == 'watch_expired'
    assert skip['post_write_stage'] == 'post_write_review'
    assert skip['post_write_reason'] == 'leverage_set_failed'


def test_watch_expiry_inside_pause_epoch_read_blocks_second_leverage_write(sim):
    runtime = sim.engine
    transport = LeverageHTTP()
    transport.responses[GATE_LEVERAGE][GATE] = '5'
    transport.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
    runtime.accounts = leverage_accounts(runtime, transport)
    runtime.accounts.leverages[GATE] = '5'
    settings(sim, watch_window_seconds=4)
    price(sim, 22)
    runtime.ingest(sim.trigger('watch-exp-pause-epoch'))
    item, = runtime._watch.values()
    sim.now[0] += 3.5
    price(sim, 52)
    orig = runtime._current_pause_epoch
    expired = [False]
    in_onsend = [False]
    pause_calls_in_onsend = [0]

    def spy_pause(*args, **kwargs):
        res = orig(*args, **kwargs)
        if in_onsend[0]:
            pause_calls_in_onsend[0] += 1
            if pause_calls_in_onsend[0] == 2 and not expired[0]:
                expired[0] = True
                sim.now[0] = item.expires_at
        return res

    with patch.object(transport, 'request', side_effect=_wrap_onsend(transport, BG_LEVERAGE, in_onsend)), \
            patch.object(runtime, '_current_pause_epoch', side_effect=spy_pause):
        runtime.step_watch()
    assert len(transport.writes) == 1
    assert not runtime._watch
    skip = sim.skips()[-1]
    assert skip['stage'] == 'watch_expired'
    assert skip['post_write_stage'] == 'post_write_review'
    assert skip['post_write_reason'] == 'leverage_set_failed'


def test_snapshot_change_after_risk_check_blocks_bitget_write(desk):
    world, _ = desk
    runtime = world.engine
    world.prices[1] = dec(102)
    world.advance()
    transport = LeverageHTTP()
    transport.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
    private = leverage_accounts(runtime, transport)
    world.accounts.check_instruments = private.check_instruments
    world.accounts.ensure_opening_leverage = private.ensure_opening_leverage
    base_snapshot = runtime.read_account_snapshot()
    published = [False]
    orig_certify = runtime._certify_refresh_pending_locally

    def inject_after_risk():
        ok = orig_certify()
        return ok

    orig_risk = runtime._check_review_risk

    def risk_then_publish(values):
        res = orig_risk(values)
        if transport.writes == [] and not published[0] and len(getattr(risk_then_publish, 'seen', [])) == 1:
            published[0] = True
            bad = dict(base_snapshot)
            bad['positions'] = dict(bad['positions'])
            sym = world.instruments[0].symbol
            bad['positions'][f'crossex|{sym}|long'] = '1'
            bad['notionals'] = dict(bad.get('notionals', {}))
            runtime.account_cache.publish(bad, world.now)
        risk_then_publish.seen.append(1)
        return res

    risk_then_publish.seen = []
    with patch.object(runtime, '_check_review_risk', side_effect=risk_then_publish):
        world.open()
    assert not transport.writes
    assert not runtime.store.pairs() and not world.sends


def test_partial_leverage_write_preserves_gate_cause_on_both_events(desk):
    world, _ = desk
    runtime = world.engine
    world.prices[1] = dec(102)
    world.advance()
    transport = LeverageHTTP()
    transport.responses[GATE_LEVERAGE][GATE] = '5'
    transport.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
    private = leverage_accounts(runtime, transport)
    private.leverages[GATE] = '5'
    world.accounts.check_instruments = private.check_instruments
    world.accounts.ensure_opening_leverage = private.ensure_opening_leverage
    orig_write = transport.before_write

    def corrupt_after_first_write():
        orig_write()
        if len(transport.writes) == 0:
            proof = runtime.store.meta('external_income')
            runtime.store.set_meta('external_income', dict(proof, program_journal='incorrect'))

    transport.before_write = corrupt_after_first_write
    world.open()
    assert len(transport.writes) == 1
    skip = events(runtime, 'SKIP')[-1]
    outcome = events(runtime, 'LEVERAGE_OUTCOME')[-1]
    assert skip['reason'] == 'leverage_set_failed' and skip['cause'] == 'external_income_unverifiable'
    assert outcome['outcome'] == 'leverage_set_failed' and outcome['gate_cause'] == 'external_income_unverifiable'


@pytest.mark.parametrize('expired', [False, True])
def test_watch_post_write_cache_miss_expired_no_extra_settings_read(sim, expired):
    runtime = sim.engine
    transport = LeverageHTTP()
    transport.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
    runtime.accounts = leverage_accounts(runtime, transport)
    settings(sim, watch_window_seconds=12)
    price(sim, 22)
    runtime.ingest(sim.trigger(f'watch-cache-miss-{expired}'))
    item, = runtime._watch.values()
    sim.now[0] += 1
    price(sim, 52)
    ensure = runtime.accounts.ensure_opening_leverage

    def write_then_invalidate(*args, **kwargs):
        ensure(*args, **kwargs)
        with runtime.accounts._bitget_settings_lock:
            runtime.accounts._invalidate_bitget_settings_locked()
        if expired:
            sim.now[0] = item.expires_at

    transport.calls.clear()
    with patch.object(runtime.accounts, 'ensure_opening_leverage', side_effect=write_then_invalidate):
        runtime.step_watch()
    # Pre-check GET + confirmed GET inside ensure_opening_leverage only; no extra GET after write.
    assert [p for _, p, _ in transport.calls].count(BG_SETTINGS) == 2
    assert len(transport.writes) == 1
    assert not runtime._watch
    skip = sim.skips()[-1]
    if expired:
        assert skip['stage'] == 'watch_expired'
        assert skip['post_write_stage'] == 'post_write_review'
        assert skip['post_write_reason'] == 'open_gate_changed'
    else:
        assert skip['stage'] == 'watch_abandoned'
        assert skip['reason'] == 'leverage_set_skipped'
        assert skip['cause'] == 'settings_cache_miss'


def test_watch_already_compliant_does_not_mark_post_write(sim):
    runtime = sim.engine
    transport = LeverageHTTP()
    transport.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
    runtime.accounts = leverage_accounts(runtime, transport)
    settings(sim, watch_window_seconds=12)
    price(sim, 22)
    runtime.ingest(sim.trigger('watch-precompliant'))
    item, = runtime._watch.values()
    sim.now[0] += 1
    price(sim, 52)
    # Between watch enqueue and step_watch, Bitget leverage became 3x externally.
    transport.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '3'
    review_entry = runtime._review_entry
    calls = [0]

    def expire_on_second_review(*args, **kwargs):
        calls[0] += 1
        if calls[0] == 2:
            sim.now[0] = item.expires_at
            raise ValueError('review_rejected')
        return review_entry(*args, **kwargs)

    with patch.object(runtime, '_review_entry', side_effect=expire_on_second_review):
        runtime.step_watch()
    assert not transport.writes
    skip = sim.skips()[-1]
    assert skip['stage'] == 'watch_expired'
    assert 'post_write_stage' not in skip


def test_external_conflict_before_leverage_write_skips_write(desk):
    world, _ = desk
    runtime = world.engine
    world.prices[1] = dec(102)
    world.advance()
    transport = LeverageHTTP()
    transport.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
    private = leverage_accounts(runtime, transport)
    world.accounts.check_instruments = private.check_instruments
    world.accounts.ensure_opening_leverage = private.ensure_opening_leverage
    review_entry = runtime._review_entry

    def inject_conflict(*args, **kwargs):
        result = review_entry(*args, **kwargs)
        snap = runtime.store.meta('account_snapshot')
        sym = world.instruments[0].symbol
        snap['positions'][f'crossex|{sym}|long'] = '1'
        runtime.store.set_meta('account_snapshot', snap)
        return result

    with patch.object(runtime, '_review_entry', side_effect=inject_conflict):
        world.open()
    assert not transport.writes
    assert not runtime.store.pairs() and not world.sends
    assert events(runtime, 'SKIP')[-1]['reason'] == 'external_contract_forbidden'


def test_leverage_gate_preserves_journal_mismatch_cause(desk):
    world, _ = desk
    runtime = world.engine
    world.prices[1] = dec(102)
    world.advance()
    transport = LeverageHTTP()
    transport.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
    private = leverage_accounts(runtime, transport)
    world.accounts.check_instruments = private.check_instruments
    world.accounts.ensure_opening_leverage = private.ensure_opening_leverage
    review_entry = runtime._review_entry

    def corrupt_proof(*args, **kwargs):
        result = review_entry(*args, **kwargs)
        proof = runtime.store.meta('external_income')
        runtime.store.set_meta('external_income', dict(proof, program_journal='incorrect'))
        return result

    with patch.object(runtime, '_review_entry', side_effect=corrupt_proof):
        world.open()
    assert not transport.writes
    skip = events(runtime, 'SKIP')[-1]
    assert skip['reason'] == 'review_failed_closed' and skip['cause'] == 'external_income_unverifiable'


def test_post_write_expiry_preserves_post_write_details(sim):
    runtime = sim.engine
    transport = LeverageHTTP()
    transport.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
    runtime.accounts = leverage_accounts(runtime, transport)
    settings(sim, watch_window_seconds=12)
    price(sim, 22)
    runtime.ingest(sim.trigger('watch-post-write-exp'))
    item, = runtime._watch.values()
    sim.now[0] += 1
    price(sim, 52)
    review_entry = runtime._review_entry
    calls = [0]

    def fail_second_review(*args, **kwargs):
        calls[0] += 1
        if calls[0] == 2:
            sim.now[0] = item.expires_at
            raise ValueError('post_write_boom')
        return review_entry(*args, **kwargs)

    with patch.object(runtime, '_review_entry', side_effect=fail_second_review):
        runtime.step_watch()
    assert len(transport.writes) == 1
    assert not runtime._watch
    skip = sim.skips()[-1]
    assert skip['stage'] == 'watch_expired'
    assert skip['post_write_stage'] == 'post_write_review'
    assert skip['post_write_reason'] == 'review_failed_closed'
    assert skip['cause'] == 'post_write_boom'


@pytest.mark.parametrize('race', ['once', 'twice', 'wrong_journal', 'wrong_journal_then_refresh', 'wrong_journal_on_retry'])
def test_proof_race_at_opening_risk_gate(desk, race):
    world, _ = desk
    runtime = world.engine
    world.prices[1] = dec(102)
    world.advance()
    # Prepare the same complete snapshot the publisher reads, before instrumenting network boundaries.
    snapshot = runtime.read_account_snapshot()
    original = runtime.check_new_risk
    visits = []
    initial_bad_journal = race in ('wrong_journal', 'wrong_journal_then_refresh')

    def check(values):
        visits.append(world.now)
        if (len(visits) == 1 and not initial_bad_journal) or (len(visits) == 2 and race == 'twice'):
            publisher.submit(runtime.refresh_accounts).result(timeout=5)
        elif initial_bad_journal or (len(visits) == 2 and race == 'wrong_journal_on_retry'):
            proof = runtime.store.meta('external_income')
            runtime.store.set_meta('external_income', dict(proof, program_journal='incorrect'))
        try:
            return original(values)
        except ValueError:
            if race == 'wrong_journal_then_refresh':
                publisher.submit(runtime.refresh_accounts).result(timeout=5)
            raise

    with ThreadPoolExecutor(1) as publisher, patch.object(runtime, 'check_new_risk', side_effect=check), \
            patch.object(runtime, '_certify_refresh_pending_locally', wraps=runtime._certify_refresh_pending_locally) as cert, \
            patch.object(runtime, 'read_account_snapshot', return_value=snapshot) as reads, \
            patch.object(runtime, 'reconcile') as full, patch.object(runtime, 'flatten_all') as flatten, \
            patch('tools.crossex_exec.recovery.recover_observed_stops') as recover:
        world.open()
        assert cert.call_count == int(not initial_bad_journal)
        assert reads.call_count == (2 if race == 'twice' else int(race != 'wrong_journal'))
        for network_branch in (full, flatten, recover):
            network_branch.assert_not_called()
    if race == 'once':
        assert runtime.store.pairs()[0]['state'] == 'OPEN' and len(world.sends) == 2
    else:
        assert not runtime.store.pairs() and not world.sends
        skip, = events(runtime, 'SKIP')
        if race == 'twice':
            assert skip['reason'] == 'open_gate_changed'
        else:
            assert skip['reason'] == 'review_failed_closed' and skip['cause'] == 'external_income_unverifiable'


@pytest.mark.parametrize('block', ['stop', 'flatten', 'mismatch', 'margin', 'rollover'])
def test_local_certification_defers_recovery(desk, block):
    world, _ = desk
    runtime = world.engine
    snapshot = runtime.read_account_snapshot()
    if block == 'margin':
        snapshot['margins'] = ['1.9', '4']
    with patch.object(runtime, 'read_account_snapshot', return_value=snapshot):
        runtime.refresh_accounts()
    if block == 'stop':
        runtime.stops.add('unknown_order')
    elif block == 'flatten':
        runtime.store.set_meta('flatten_requested', True)
    elif block == 'mismatch':
        runtime.store.set_meta('position_mismatch', True)
    elif block == 'rollover':
        runtime.store.set_meta('program_daily_upnl', dict(runtime.store.meta('program_daily_upnl'), day='yesterday'))
    with runtime._coordinator_lock, patch.object(runtime, 'read_account_snapshot') as read, \
            patch.object(runtime, 'flatten_all') as flatten, patch('tools.crossex_exec.recovery.recover_observed_stops') as recover:
        assert not runtime._certify_refresh_pending_locally() and not runtime.can_open()
        for action in (read, flatten, recover):
            action.assert_not_called()


@pytest.mark.parametrize(('exchange', 'raw', 'url'), [
    ('binance', 'BTCUSDT', 'https://fapi.binance.com/fapi/v1/fundingRate?symbol=BTCUSDT&startTime=0&endTime=172800000&limit=100'),
    ('aster', 'BTCUSDT', 'https://fapi.asterdex.com/fapi/v3/fundingRate?symbol=BTCUSDT&startTime=0&endTime=172800000&limit=1000'),
    ('gate', 'BTC_USDT', 'https://api.gateio.ws/api/v4/futures/usdt/funding_rate?contract=BTC_USDT&limit=1000&from=0&to=172800'),
    ('bybit', 'BTCUSDT', 'https://api.bybit.com/v5/market/funding/history?category=linear&symbol=BTCUSDT&endTime=172800000&limit=200'),
    ('okx', 'BTC-USDT-SWAP', 'https://www.okx.com/api/v5/public/funding-rate-history?instId=BTC-USDT-SWAP&limit=100'),
    ('bitget', 'BTCUSDT', 'https://api.bitget.com/api/v2/mix/market/history-fund-rate?symbol=BTCUSDT&productType=USDT-FUTURES&pageSize=100&pageNo=1'),
])
def test_history_urls(exchange, raw, url):
    assert history_url(Market(exchange, 'future', raw), 172800) == url


@pytest.mark.parametrize('hours', [1, 4, 8])
def test_binance_history_coverage_and_gap(hours):
    market = Market('binance', 'future', 'BTCUSDT')
    interval = hours * 3600
    now = 172800
    snapshot = dict(interval=interval, rate='0')
    rows = [dict(symbol='BTCUSDT', fundingTime=at * 1000, fundingRate='-.001' if at == now else '0')
            for at in range(0, now + 1, interval)]
    assert len(rows) <= 49
    parsed = parse_history(market, rows, snapshot, now)
    assert parsed['history_ok'] and parsed['max_abs_24h'] == '0.001'
    assert not parse_history(market, rows[:-2] + rows[-1:], snapshot, now)['history_ok']
