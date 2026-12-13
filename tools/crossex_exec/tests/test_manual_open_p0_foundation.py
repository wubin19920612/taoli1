"""Offline P0 replay and lock assertions for manual opening."""
from contextlib import ExitStack, closing, contextmanager
from decimal import localcontext
from inspect import getmembers, isroutine
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from tools.crossex_exec.adapters import Bitget, CrossEx
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.ownership import program_contracts, retain_crash_claims
from tools.crossex_exec.policy import (
    evaluate_auto_send_review, exit_reason, send_review, validate_common_send_safety,
)
from tools.crossex_exec.quote_pricing import trading_fx_band
from tools.crossex_exec.storage import Store
from test_crossex_fx_pricing import _book, _funding, _fx_rows, _inst
from test_exec import intent


NOW = 10000


@pytest.fixture
def sample(monkeypatch):
    monkeypatch.setenv('CROSSEX_OPTW2_TAKER_LIMIT_GUARD_MODE', 'shadow')
    monkeypatch.delenv('CROSSEX_MAX_LEG_USD', raising=False)
    funding = [_funding(NOW), _funding(NOW)]
    funding[0].update(rate='.00005')
    funding[1].update(rate='0', interval=28800)
    pair = dict(instruments=[_inst('binance').dump(), _inst('okx').dump()],
                last_books=[_book('99', '100', NOW).to_dict(), _book('101', '102', NOW).to_dict()],
                funding=funding, baseline_at_open='20', config_at_open=dict(values={}))
    orders = [dict(quantity='1', price='100.10'), dict(quantity='1', price='100.90')]
    return pair, orders, ['.0002', '.00025'], NOW


# Captured before the split, including Decimal string scales and field order.
GOLDEN = dict(
    buy=dict(qty='1', notional='100', vwap='100', levels=1, deepest='100', slippage_bps='0'),
    sell=dict(qty='1', notional='101', vwap='101', levels=1, deepest='101', slippage_bps='0'),
    gross_bps=100.0, net_bps=70.0, excess_bps='80.00', funding_cost_bps='1.00000',
    target_net_bps='30.00000', target_spread_bps='60.000',
)


@pytest.mark.parametrize('cross', [False, True])
def test_auto_replay(sample, cross):
    pair = sample[0]
    band, expected = None, GOLDEN
    if cross:
        pair['instruments'][1] = _inst('hyperliquid').dump()
        with pytest.raises(ValueError, match='^fx_unavailable$'):
            send_review(*sample)
        band = trading_fx_band('USDC', _fx_rows(NOW), NOW)
        expected = dict(GOLDEN, gross_bps=97.98, net_bps=65.48, excess_bps='77.980000',
                        target_net_bps='26.4900000', target_spread_bps='58.9900000')
    assert repr(send_review(*sample, fx_band=band)) == repr(expected)
    pair['origin'] = 'auto'
    for review in (send_review, evaluate_auto_send_review):
        assert repr(review(*sample, fx_band=band)) == repr(expected)


def test_manual_has_no_baseline_or_auto_filters(sample):
    pair = sample[0]
    del pair['baseline_at_open']
    pair['origin'] = 'manual'
    pair['config_at_open']['values'].update(convergence_fraction=None, min_excess_bps=999)
    with pytest.raises(ValueError, match='^manual_guard_required$'):
        send_review(*sample)
    ctx = validate_common_send_safety(*sample, max_leg_usd=105)
    assert set(ctx) == set('insts multipliers quantities fills funding bq sq gross cross_bounds '
                           'values fx_buf cost fee_bps leg_cap'.split())
    assert (ctx['gross'], ctx['fee_bps'], ctx['cost'], ctx['fx_buf'], ctx['leg_cap']) == (100, 9, 1, 0, 105)
    assert ctx['fills'] == [GOLDEN['buy'], GOLDEN['sell']]


@pytest.mark.parametrize('review', [send_review, validate_common_send_safety])
def test_common_error_priority(sample, review):
    pair, orders, fees, now = sample
    pair['funding'][1]['captured_at'] -= 301
    orders[1]['quantity'] = '2'
    book = pair['last_books'][0]
    book.update(received_at=now-3, asks=[])
    fees[0] = None

    def rejected(code):
        with pytest.raises(ValueError, match=f'^{code}$'):
            review(*sample)

    orders.append({})
    rejected('opening_pair_missing')
    orders.pop()
    rejected('send_book_stale')
    book['received_at'] = now-2
    rejected('send_fees_missing')
    fees[0] = '.0002'
    rejected('invalid_book')
    book['asks'] = [['100', '10']]
    rejected('opening_quantity_mismatch')
    orders[1]['quantity'] = '1'
    rejected('send_funding_stale')
    pair['funding'][1]['captured_at'] += 1
    review(*sample)
    with pytest.raises(ValueError, match='^send_funding_stale$'):
        review(*sample, funding_ttl=300)


@pytest.mark.parametrize('leg,buffer', [(0, 600), (1, 1800)])
def test_send_funding_buffer_per_leg(sample, leg, buffer):
    schedule = sample[0]['funding'][leg]
    schedule['next'] = NOW + buffer
    send_review(*sample)
    schedule['next'] -= 1
    with pytest.raises(ValueError, match='^send_funding_stale$'):
        send_review(*sample)


@pytest.mark.parametrize('values,buy,sell', [
    ({'min_excess_bps': '70.01'}, '100', '101'),
    ({'min_target_net_bps': '30.01'}, '100', '101'),
    ({}, '99.99', '101'), ({}, '100', '101.01'),
])
def test_strategy_precedes_cap(sample, values, buy, sell):
    pair, orders, _, _ = sample
    pair['config_at_open']['values'] = values
    orders[0]['price'], orders[1]['price'] = buy, sell
    with pytest.raises(ValueError, match='^send_spread_or_limit_changed$'):
        send_review(*sample, max_leg_usd=99)


def test_live_limit_precedes_cap(sample, monkeypatch):
    monkeypatch.setenv('CROSSEX_OPTW2_TAKER_LIMIT_GUARD_MODE', 'live')
    assert send_review(*sample) == GOLDEN
    monkeypatch.setenv('CROSSEX_OPTW2_TAKER_LIMIT_GUARD_MODE', 'shadow')
    sample[1][1]['price'] = '100.10'
    assert send_review(*sample) == GOLDEN
    monkeypatch.setenv('CROSSEX_OPTW2_TAKER_LIMIT_GUARD_MODE', 'live')
    with pytest.raises(ValueError, match='^send_spread_or_limit_changed$'):
        send_review(*sample, max_leg_usd=99)


@pytest.mark.parametrize('review', [send_review, validate_common_send_safety])
def test_sell_bid_rewalk_in_low_precision(sample, review):
    bids = sample[0]['last_books'][1]['bids']
    with localcontext() as ctx:
        ctx.prec = 3
        bids[0] = ['101.00001', '1']
        with pytest.raises(ValueError, match='^leg_notional_limit$'):
            review(*sample, max_leg_usd=101)
        # walk tolerates residuals <= 1e-24, the final cap check requires exact size.
        bids[0] = ['101', '0.' + '9' * 25]
        with pytest.raises(ValueError, match='^send_size_changed$'):
            review(*sample)


EXIT = dict(age=7199, spread=80, entry_spread=100, pnl=0, notional=100, next_funding=300, stale_age=59)


@pytest.mark.parametrize('changes,reason', [
    (dict(stale_age=60, age=7200, funding_exit_due=1), 'stale_exit'),
    (dict(age=7200, funding_exit_due=1), 'max_age'),
    (dict(next_funding=299, pnl=-1), 'funding_exit'),
    (dict(funding_exit_due=True), 'funding_exit'),
    (dict(funding_exit_due=False, next_funding=1, pnl=-1, spread=150), 'loss_limit'),
    (dict(spread=150), 'adverse_spread'),
    (dict(spread=50), 'converged'),
    (dict(spread=60, baseline_at_open=20, excess_at_open=80), 'converged'),
    (dict(spread=60, baseline_at_open=20, excess_at_open=80, convergence_fraction='.6'), None),
    (dict(spread=50, converged_pnl_ok=False), None),
    ({}, None),
])
def test_auto_exit_priority(changes, reason):
    args = dict(EXIT, **changes)
    assert exit_reason(**args) == reason
    assert exit_reason(**args, exit_profile='auto') == reason


@pytest.mark.parametrize('changes,reason', [
    (dict(stale_age=60, next_funding=1), 'stale_exit'),
    (dict(funding_exit_due=True, pnl=-1), 'funding_exit'),
    (dict(next_funding=299), 'funding_exit'),
    (dict(funding_exit_due=False, next_funding=1, pnl=-1, spread=150), 'loss_limit'),
    (dict(spread=150), 'adverse_spread'),
    (dict(spread=50, baseline_at_open=None), None),
    (dict(spread=60, baseline_at_open=20, excess_at_open=80), None),
    ({}, None),
])
def test_manual_exit_priority(changes, reason):
    args = dict(EXIT, age=7200, exit_profile='manual_v1')
    assert exit_reason(**dict(args, **changes)) == reason


@pytest.mark.parametrize('profile', ['auto', 'manual_v1'])
def test_funding_flag_validation(profile):
    with pytest.raises(ValueError, match='^invalid_funding_exit_due$'):
        exit_reason(**EXIT, exit_profile=profile, funding_exit_due=1)


@pytest.mark.parametrize('profile', ['manual', None, ''])
def test_invalid_exit_profile(profile):
    with pytest.raises(ValueError, match='^invalid_exit_profile$'):
        exit_reason(**dict(EXIT, stale_age=60), exit_profile=profile)


@contextmanager
def assert_no_network_while_locked(engine, *adapters):
    """Guard adapter methods on the calling thread, including calls inside workers."""
    locks = (('_coordinator_lock', engine._coordinator_lock),
             ('Executor.lock', engine.executor.lock), ('Store.lock', engine.store.lock))
    violations = []

    def guarded(name, method):
        def call(*args, **kwargs):
            for label, lock in locks:
                if lock._is_owned():
                    message = f'{name} called while holding {label}'
                    violations.append(message)
                    raise AssertionError(message)
            return method(*args, **kwargs)
        return call

    # Mock methods are callable objects, as are some HTTP clients. Only wrap
    # those objects when their name belongs to the adapter interface.
    network_names = {name for cls in (CrossEx, Bitget) for name, _ in getmembers(cls, isroutine)}
    with ExitStack() as stack:
        for adapter in adapters or engine.executor.adapters.values():
            for name, method in getmembers(adapter, callable):
                if not name.startswith('__') and (isroutine(method) or name in network_names):
                    stack.enter_context(patch.object(adapter, name, guarded(name, method)))
        yield
    # A worker may have caught the assertion and converted it to an adapter error.
    if violations:
        raise AssertionError(violations[0])


@pytest.fixture
def engine():
    accounts = SimpleNamespace(cross=CrossEx(Mock()), bitget=Bitget(Mock()))
    with Store(':memory:') as store, closing(Engine(store, Mock(), accounts)) as instance:
        yield instance


@pytest.mark.parametrize('venue', ['crossex', 'bitget'])
@pytest.mark.parametrize('label', ['_coordinator_lock', 'Executor.lock', 'Store.lock'])
def test_network_guard(engine, venue, label):
    adapter = engine.executor.adapters[venue]
    adapter.http.request.return_value = [] if venue == 'crossex' else {'list': []}
    lock = {'_coordinator_lock': engine._coordinator_lock, 'Executor.lock': engine.executor.lock,
            'Store.lock': engine.store.lock}[label]
    with pytest.raises(AssertionError, match=label):
        with assert_no_network_while_locked(engine):
            assert adapter.positions() == []
            with lock:
                adapter.positions()
    adapter.http.request.assert_called_once()
    with lock:
        assert adapter.positions() == []  # original method restored, transport still fake


def test_network_guard_reports_swallowed_adapter_error(engine):
    place = Mock()
    adapter = SimpleNamespace(place=place)
    with pytest.raises(AssertionError, match='place called while holding Executor.lock'):
        with assert_no_network_while_locked(engine, adapter):
            with engine.executor.lock, pytest.raises(AssertionError):
                # Simulate a worker that absorbs the immediate assertion.
                # The context must also fail at its outer boundary.
                adapter.place()
    place.assert_not_called()


def test_stop_permits_reduce_only_without_snapshot(engine):
    assert engine.risk == 'STOP'
    with patch.object(engine.limits, 'snapshot', side_effect=AssertionError('unexpected risk read')) as snapshot:
        assert engine.limits.check_order(intent(side='sell', reduce=True)) is None
        snapshot.assert_not_called()


def test_shadow_and_unsent_never_claim_contracts(engine):
    store = engine.store
    for state, venue in [('SHADOW', 'binance'), ('UNSENT', 'okx')]:
        store.save_order(dict(cid=state, state=state, instrument=_inst(venue).dump()))
    assert program_contracts(store) == set()
    retain_crash_claims(store)
    assert store.meta('program_crash_claims', []) == []
    inst = _inst('bybit')
    store.save_order(dict(cid='live-intent', state='INTENT', instrument=inst.dump()))
    assert program_contracts(store) == {('crossex', inst.symbol)}
    retain_crash_claims(store)
    assert store.meta('program_crash_claims') == [['crossex', inst.symbol]]
