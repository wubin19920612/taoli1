"""第一阶段开仓筛选、成本和分档缩量的离线契约。"""
from dataclasses import asdict, replace
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory

import pytest

from tools.crossex_exec.admission import OpeningLimits, exec_trigger_reason
from tools.crossex_exec.baseline import Baseline
from tools.crossex_exec.policy import discrete_funding_cost_bps, exit_reason, review, send_review
from tools.crossex_exec.settings import Settings, validate
from tools.crossex_exec.sizing import size_plan
from tools.crossex_exec.storage import Store
from tools.crossex_exec.universe import validate_resolved_market
from tools.fill_sim.core import Book, dec
from test_exec import instrument


NOW = 18000


@pytest.fixture
def database_path():
    with TemporaryDirectory() as directory:
        yield Path(directory) / 'exec.db'


@pytest.mark.parametrize('exchange,kind,contract,step,multiplier,price,error', [
    ('bitget', 'future', '1', '.1', '0.10', '1', None),
    ('bitget', 'spot', '1', '.1', '.1', '1', 'spec_mismatch'),
    ('gate', 'future', '.01', '.1', '.1', '1', 'spec_mismatch'),
    ('okx', 'future', '10', '.1', '.1', '1', 'spec_mismatch'),
    ('bitget', 'future', '2', '.1', '.1', '1', 'spec_mismatch'),
    ('bitget', 'future', '1', '.1', '.2', '1', 'spec_mismatch'),
    ('bitget', 'future', '1', '.1', '.1', '1000', 'spec_mismatch'),
    ('bitget', 'future', '1', '.1', '0', '1', 'spec_mismatch'),
    ('bitget', 'future', '1', '0', '0', '1', 'invalid_spec'),
    ('bitget', 'future', '0', '.1', '.1', '1', 'invalid_spec'),
])
def test_resolved_contract_multiplier(exchange, kind, contract, step, multiplier, price, error):
    i = instrument(exchange)
    i = replace(i, market=replace(i.market, market_type=kind),
                spec=replace(i.spec, contract_size=contract, qty_step=step))
    market = replace(i.market, contract_size_multiplier=multiplier, price_multiplier=price)
    if error:
        with pytest.raises(ValueError, match=f'^{error}$'):
            validate_resolved_market(market, i)
    else:
        validate_resolved_market(market, i)
        assert market.contract_size_multiplier == multiplier
        with pytest.raises(ValueError, match='^spec_mismatch$'):
            i.spec.validate(market)


def test_old_settings_receive_defaults_and_new_bounds_apply(database_path):
    with Store(database_path) as store:
        store.set_meta('runtime_config', dict(version=1, values={'order_usd_max': 25}))
        record = Settings(store).read()
    assert not record['fallback']
    values = record['values']
    defaults = dict(min_excess_bps=15, max_funding_diff_bps_h=2, max_funding_rate_8h=.002,
                    convergence_fraction=.5, funding_stress_seconds=-1, watch_window_seconds=0)
    assert {k: values[k] for k in defaults} == defaults
    limits = OpeningLimits().restricted(values)
    assert (limits.funding_diff_bps_h, limits.funding_rate_8h) == (2, dec('.002'))
    changes = dict(min_excess_bps=8, max_funding_diff_bps_h=10, max_funding_rate_8h=.005,
                   convergence_fraction=.7, funding_stress_seconds=600, watch_window_seconds=12)
    assert validate(changes) == changes


@pytest.mark.parametrize('liquidity,reason', [('gt50k', None), ('5k-50k', None),
                                              ('500-5k', 'skipped_filter'), ('lt500', 'skipped_filter')])
def test_lower_tier_requires_liquidity(liquidity, reason):
    payload = dict(strategy_version='shadow-v2', variant='conv-half', spread_tier='0.3–0.5%',
                   liquidity=liquidity, fake_flag=False, symbol='BTC', opened_at=NOW,
                   buy_market_key=asdict(instrument().market), sell_market_key=asdict(instrument('bitget').market))
    assert exec_trigger_reason(payload, NOW) == reason
    assert exec_trigger_reason(dict(payload, fake_flag=True), NOW) == 'skipped_filter'


def schedule(rate, offset, interval=28800):
    return dict(rate=rate, next=NOW + offset, interval=interval, captured_at=NOW,
                history_ok=True, max_abs_24h=abs(dec(rate)))


@pytest.mark.parametrize('funding,stress,expected', [
    ([schedule('.001', 9000), schedule('-.001', 12000)], 600, 0),
    ([schedule('.001', 2000), schedule('-.001', 2300)], 299, 0),
    ([schedule('.001', 2000), schedule('-.001', 2300)], 300, 10),
    ([schedule('.001', 2000), schedule('-.001', 2300)], 600, 22),
    # 买腿的收入在卖腿付款之前或同时结算，都不能抵扣卖腿成本。
    ([schedule('-.005', 1900), schedule('-.001', 2200)], 600, 12),
    ([schedule('-.005', 2200), schedule('-.001', 2200)], 600, 12),
    ([schedule('-.005', 1900), schedule('-.001', 2201)], 600, 0),
    # 上次结算距今 100 秒，排除恰好落在 now 的事件，包含右端点。
    ([schedule('.001', -100, 100), schedule('0', 2000)], 600, 20),
    ([schedule('.001', 0, 100), schedule('0', 2000)], 300, 0),
])
def test_discrete_settlement_events(funding, stress, expected):
    assert discrete_funding_cost_bps(funding, NOW, stress_seconds=stress, leg_notionals=(100, 120)) == expected


@pytest.mark.parametrize('invalid', [None, [], [None, {}], [schedule('0', 2000), {}]] +
                         [[schedule('0', 2000), dict(schedule('0', 2000), **{field: value})]
                          for field, value in [('next', None), ('next', 'NaN'), ('rate', 'inf'),
                                               ('interval', 'NaN'), ('interval', 0), ('interval', -1)]])
def test_invalid_funding_rejected_even_when_no_settlement(invalid):
    with pytest.raises(ValueError, match='^funding_unknown_or_near$'):
        discrete_funding_cost_bps(invalid, NOW, stress_seconds=0)


def add_samples(store, samples):
    rows = [('BTC|binance|bitget', at // 30, at, str(v)) for at, v in samples]
    store.add_baseline_samples(rows, NOW)


@pytest.mark.parametrize('count,age,active', [(15, 0, False), (16, 61, False), (16, 60, True)])
def test_short_window_freshness_and_count(database_path, count, age, active):
    with Store(database_path) as store:
        add_samples(store, [(NOW - age - 30 * n, 30) for n in range(count)] +
                    [(NOW - 601, 80), (NOW + 30, 80)])
        result = Baseline(store, lambda: NOW).short_window_assessment(
            'BTC', 'binance', 'bitget', 50, baseline_6h_bps=10)
        assert result == dict(active=active, effective_baseline_bps='30' if active else '10',
                              b10m_bps='30' if active else None, persistent=active, sample_count=count)


def test_short_window_direction_and_persistence_threshold(database_path):
    with Store(database_path) as store:
        # 16 个样本分布在两个值上，偶数样本先换向再取中位数。
        values = [20] * 8 + [40] * 8
        add_samples(store, [(NOW - 600 + n * 30, v) for n, v in enumerate(values[:-1])] + [(NOW, values[-1])])
        baseline = Baseline(store)
        def assess(buy, sell, gross, b6):
            return baseline.short_window_assessment('BTC', buy, sell, gross, NOW, baseline_6h_bps=b6)
        assert assess('binance', 'bitget', 30, 10)['persistent']
        assert not assess('binance', 'bitget', '30.01', 10)['persistent']
        assert not assess('binance', 'bitget', 10, 10)['persistent']
        expected = median((1 / (1 + dec(v) / 10000) - 1) * 10000 for v in values)
        reverse = assess('bitget', 'binance', 10, -50)
        assert dec(reverse['b10m_bps']) == dec(reverse['effective_baseline_bps']) == expected
        assert not reverse['persistent']
        assert dec(assess('bitget', 'binance', 50, 20)['effective_baseline_bps']) == 20
        assert dec(assess('bitget', 'binance', 50, -5)['effective_baseline_bps']) == -5
        assert store.baseline_state('BTC|binance|bitget') == {}


@pytest.mark.parametrize('quantity', [None, '.5'])
def test_open_send_and_exit_share_fraction_and_weighted_cost(quantity):
    legs = [instrument(), instrument('bitget')]
    books = [Book([], [['100', '10']], NOW), Book([['101', '10']], [], NOW)]
    funding = [schedule('-.001', 5000), schedule('-.001', 5200)]
    fees = ['.0002', '.00025']
    args = (legs, books, fees, funding, [5000000] * 2, NOW)
    params = dict(convergence_fraction='.7', funding_stress_seconds=600, min_target_net_bps='8.9')
    fill = review(*args, quantity=quantity, baseline_bps=60, **params)
    assert dec(fill['convergence_fraction']) == dec('.7')
    assert dec(fill['target_spread_bps']) == 72
    pair = dict(instruments=[i.dump() for i in legs], last_books=[b.to_dict() for b in books],
                funding=funding, baseline_at_open=60, config_at_open=dict(values=params.copy()), fill=fill)
    orders = [dict(quantity=fill['quantity'], price=p) for p in fill['limits']]
    for result in (fill, send_review(pair, orders, fees, NOW)):
        assert dec(result['target_spread_bps']) == 72
        assert dec(result['funding_cost_bps']) == dec('10.1')
        assert dec(result['net_bps']) == dec('20.9')
        assert dec(result['target_net_bps']) == dec('8.9')
    del pair['config_at_open']['values']['convergence_fraction']
    assert dec(send_review(pair, orders, fees, NOW)['target_net_bps']) == dec('8.9')
    for name, value in [('min_target_net_bps', '8.91'), ('min_excess_bps', '20.91'), ('convergence_fraction', '.5')]:
        stricter = dict(params, **{name: value})
        with pytest.raises(ValueError, match='^review_rejected$'):
            review(*args, quantity=quantity, baseline_bps=60, **stricter)
        pair['config_at_open']['values'] = stricter
        with pytest.raises(ValueError, match='^send_spread_or_limit_changed$'):
            send_review(pair, orders, fees, NOW)
    for frac in ('.49', '.91', 'NaN'):
        with pytest.raises(ValueError):
            review(*args, quantity=quantity, baseline_bps=60, convergence_fraction=frac)
    close = dict(age=60, entry_spread=100, pnl=0, notional=100, next_funding=3000,
                 stale_age=0, baseline_at_open=60, excess_at_open=40, convergence_fraction='.7')
    assert exit_reason(**close, spread=72) == 'converged'
    assert exit_reason(**close, spread='72.001') is None


def sizing_inputs():
    legs = [instrument(), instrument('bitget')]
    books = [Book([], [['100', '.2504'], ['100.03', '10']], NOW),
             Book([['100.30', '.2506'], ['100.27', '10']], [], NOW)]
    oi = [dict(unit_verified=True, market_key=i.market.key, at=NOW, usd=1000000) for i in legs]
    return legs, books, oi, dict(order_usd_max=50, depth_fraction=.2, oi_fraction=.0005), 600, NOW


def test_size_plan_selects_largest_profitable_depth_boundary():
    args = sizing_inputs()
    original = size_plan(*args)
    checked = []
    def profitable(q, fills, limits):
        gross = (dec(fills[1]['vwap']) / dec(fills[0]['vwap']) - 1) * 10000
        target_net = gross * dec('.7') - 20
        checked.append((q, target_net))
        return target_net >= 0
    plan = size_plan(*args, edge_check=profitable)
    assert dec(original['quantity']) == dec('.498')
    assert [q for q, _ in checked] == [dec('.498'), dec('.250')]
    assert checked[0][1] < 0 < checked[1][1]
    assert plan['stepped_down_from'] == original['quantity']
    assert dec(plan['quantity']) * 100 == 25
    assert plan['limits'] == ['100.03', '100.26']
    assert size_plan(*args, edge_check=lambda *_: True) == original
    pricing = (*args[:2], ['.0005'] * 2, [schedule('0', 5000)] * 2, [5000000] * 2, NOW)
    thresholds = dict(baseline_bps=0, convergence_fraction='.7', min_excess_bps=8, min_target_net_bps=0)
    with pytest.raises(ValueError, match='^review_rejected$'):
        review(*pricing, quantity=original['quantity'], **thresholds)
    accepted = review(*pricing, quantity=plan['quantity'], **thresholds)
    assert dec(accepted['target_net_bps']) == checked[-1][1]


def test_size_plan_both_books_candidates_and_minimum_fallback():
    args = sizing_inputs()
    legs, books = args[:2]
    legs[1].spec = replace(legs[1].spec, qty_step='.002', min_qty='.023', min_notional='10.31')
    books[1].bids[0][1] = '.339'
    original = size_plan(*args)
    tried = []
    def reject(q, fills, limits):
        tried.append(q)
        assert all(dec(i.spec.min_notional) <= q * dec(p) <= 50 for i, p in zip(legs, limits))
        return False
    assert size_plan(*args, edge_check=reject) == original
    assert tried == list(map(dec, ['.498', '.338', '.250', '.104']))
    fallback = size_plan(*args, edge_check=lambda q, *_: q == tried[-1])
    assert dec(fallback['quantity']) == dec('.104')
    legs[0].spec = replace(legs[0].spec, min_qty='.341')
    assert dec(size_plan(*args, edge_check=lambda q, *_: q <= dec('.342'))['quantity']) == dec('.342')


@pytest.mark.parametrize('require_edge', [False, True])
def test_shallow_sell_limit_rescues_min_notional(require_edge):
    legs, books, oi, values, remaining, now = sizing_inputs()
    # Adjacent common steps straddle the sell depth boundary. The deeper
    # step has the lower limit notional, despite its larger quantity.
    for leg in legs:
        leg.spec = replace(leg.spec, qty_step='.00001')
    books[1].bids[0][1] = '.49849'
    legs[1].spec = replace(legs[1].spec, min_notional='49.977')
    assert dec('.49850') * dec('100.23') < dec('49.977') <= dec('.49849') * dec('100.26')
    values['order_usd_max'] = dec('.49850') * dec('100.30')
    def edge(q, fills, limits):
        assert q * dec(limits[1]) >= dec('49.977')
        return q == dec('.49849')
    plan = size_plan(legs, books, oi, values, remaining, now, edge_check=edge if require_edge else None)
    assert dec(plan['stepped_down_from']) == dec('.49850')
    assert dec(plan['quantity']) == dec('.49849') and dec(plan['limits'][1]) == dec('100.26')
    with pytest.raises(ValueError, match='^size_too_small$'):
        size_plan(legs, books, oi, values, remaining, now, edge_check=lambda *_: False)
