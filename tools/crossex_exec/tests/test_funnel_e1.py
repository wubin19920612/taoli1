"""执行漏斗 E1 的离线策略契约。"""
from dataclasses import replace
from pathlib import Path
import tempfile

import pytest

from tools.crossex_exec.admission import exec_trigger_reason
from tools.crossex_exec.policy import close_net_bps, review, send_review
from tools.crossex_exec.sizing import size_plan
from tools.crossex_exec.storage import Store
from tools.crossex_exec.universe import category, validate_resolved_market
from tools.fill_sim.core import Book, dec
from tools.fill_sim.funding import parse_funding
from test_exec import instrument
import test_round6 as pricing


def test_resolved_market_accepts_only_native_or_confirmed_multiplier():
    native = instrument()
    mapped = replace(native, mapping_id='confirmed', canonical_base='PEPE', quantity_multiplier='1000')
    common = replace(native.market, price_multiplier='.001')
    validate_resolved_market(common, mapped)
    validate_resolved_market(native.market, mapped)
    with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp) / 'exec.db') as store:
        store.set_meta('symbol_mappings', {'confirmed': dict(
            status='pending', legs=[dict(market_key=native.market.key, quantity_multiplier='1000')])})
        with pytest.raises(ValueError, match='^spec_mismatch$'):
            validate_resolved_market(common, mapped, store=store)
        store.set_meta('symbol_mappings', {'confirmed': dict(
            status='confirmed', legs=[dict(market_key=native.market.key, quantity_multiplier='1000')])})
        validate_resolved_market(common, mapped, store=store)
    assert category('binance', {'underlyingType': 'COIN', 'symbolType': 'RWA', 'underlyingSubType': ['DEFI']}) == 'unconfirmed'
    with pytest.raises(ValueError, match='funding_interval_unavailable'):
        parse_funding(native.market, {'symbol': 'BTCUSDT', 'lastFundingRate': '0', 'nextFundingTime': 200000},
                      100, [{'symbol': 'BTCUSDT ', 'fundingIntervalHours': 8}])
    for market, row in ((common, native), (replace(common, price_multiplier='.01'), mapped),
                        (common, replace(mapped, canonical_base=None)),
                        (replace(common, contract_size_multiplier='2'), mapped)):
        with pytest.raises(ValueError, match='^spec_mismatch$'):
            validate_resolved_market(market, row)
    for invalid in (dict(max_qty='0'), dict(contract_size='0'), dict(qty_step='0'),
                    dict(min_qty='-1'), dict(min_notional='-1'), dict(quote='USD')):
        with pytest.raises(ValueError):
            validate_resolved_market(common, replace(mapped, spec=replace(mapped.spec, **invalid)))


def test_sizing_applies_both_venue_caps_before_common_step():
    rows, books, _, _, _, now = pricing.PricingTests().inputs()
    oi = [dict(unit_verified=True, market_key=i.market.key, at=now, usd=1000000) for i in rows]
    config = dict(order_usd_max=200, depth_fraction=1, oi_fraction=1)
    sloped_sell = [books[0], Book([['104.2', '1'], ['104.19', '10']], [['105', '10']], now)]
    sloped_plan = size_plan(rows, sloped_sell, oi, config, 600, now, hard_leg_usd=25)
    assert all(dec(sloped_plan['quantity']) * dec(p) <= 25 for p in sloped_plan['limits'])
    for leg in (0, 1):
        legs = list(rows)
        legs[leg] = replace(legs[leg], spec=replace(legs[leg].spec, max_qty='.7999', qty_step='.01'))
        args = (legs, books, oi, config, 600, now)
        plan = size_plan(*args)
        assert dec(plan['quantity']) == dec('.79')
        assert plan['limiting'] == 'exchange_max'
        assert dec(size_plan(*args, hard_leg_usd=25)['quantity']) == dec('.24')
        legs[leg].spec = replace(legs[leg].spec, min_qty='.8')
        with pytest.raises(ValueError, match='^size_too_small$'):
            size_plan(*args)


@pytest.mark.parametrize('quantity', [None, '0.5'])
def test_full_and_half_convergence_limits_with_costs(quantity):
    rows, books, _, funding, turnovers, now = pricing.PricingTests().inputs(100)
    funding[0].update(rate='.00005', interval=3600)
    fees = ['.0002', '.00025']
    args = rows, books, fees, funding, turnovers, now
    # 全额净超额为 20，半收敛净利为 5，碰到阈值仍可放行。
    result = review(*args, quantity=quantity, baseline_bps=70)
    assert dec(result['net_bps']) == 20
    assert dec(result['target_net_bps']) == 5
    assert dec(result['target_spread_bps']) == 85
    pair = dict(last_books=[b.to_dict() for b in books], instruments=[i.dump() for i in rows],
                funding=funding, baseline_at_open=70, config_at_open=dict(values={}))
    orders = [dict(quantity='0.5', price=p) for p in result['limits']]
    assert dec(send_review(pair, orders, fees, now)['target_net_bps']) == 5
    for key, value in (('min_target_net_bps', '5.001'), ('min_excess_bps', '20.001')):
        with pytest.raises(ValueError, match='^review_rejected$'):
            review(*args, quantity=quantity, baseline_bps=70, **{key: value})
        pair['config_at_open']['values'] = {key: value}
        with pytest.raises(ValueError, match='^send_spread_or_limit_changed$'):
            send_review(pair, orders, fees, now)


def test_close_net_uses_executable_depth_actual_fills_and_fees_in_common_units():
    books = [Book([['102', '.5'], ['100', '2']], [], 100), Book([], [['106', '3']], 100)]
    fees = ['.001', '.002']
    fill = dict(buy={'vwap': '99'}, sell={'vwap': '110'}, fee_a='.003', fee_b='0')
    # 实盘买腿原生成交价为十万，共同单位价格为一百；半仓只分摊一半开仓费。
    orders = [dict(leg=1, vwap='105', filled='2', fee='.6'),
              dict(leg=0, average_price='100000', filled='.002', fee='.4',
                   instrument=dict(quantity_multiplier='1000'))]
    pair = dict(fill=fill, open_orders=orders)
    assert close_net_bps(pair, books, fees, 1) == dec('-81.3')
    assert close_net_bps(pair, books, fees, 1, accrued_funding_usd='-.2') == dec('-101.3')
    assert close_net_bps(pair, books, fees, 1, accrued_funding_usd=1) == dec('18.7')
    expected = (dec(6)-dec('.297')-dec('.101')-dec('.212'))*10000/99
    assert close_net_bps(dict(fill=fill), [b.to_dict() for b in books], fees, 1,
                         accrued_funding_usd=0) == expected
    with pytest.raises(ValueError, match='^close_funding_unknown$'):
        close_net_bps(dict(fill=fill), [b.to_dict() for b in books], fees, 1, accrued_funding_usd=None)
    with pytest.raises(ValueError, match='^close_funding_unsettled$'):
        close_net_bps(dict(fill=fill, funding=[dict(next=100), dict(next=200)]), books, fees, 1, now=100)
    assert close_net_bps(dict(fill=fill, funding=[dict(next=100), dict(next=200)]), books, fees, 1,
                         now=100, accrued_funding_usd=0, funding_settled_ok=True) == expected
    with pytest.raises(ValueError, match='too_thin'):
        close_net_bps(pair, books, fees, 3)


def test_trigger_filters_both_legs_and_exact_time_boundaries():
    buy = dict(exchange='binance', market_type='future', raw_symbol='BTCUSDT')
    sell = dict(buy, exchange='bitget')
    payload = dict(strategy_version='shadow-v2', variant='conv-half', spread_tier='0.5–1%',
                   liquidity='500-5k', fake_flag=False, symbol='BTC', opened_at=1000,
                   buy_market_key=buy, sell_market_key=sell)
    for tier in ('0.5–1%', '1–2%', '2–5%', '>5%'):
        for liquidity in ('gt50k', '5k-50k', '500-5k'):
            for now in (995, 1120):
                assert exec_trigger_reason(dict(payload, spread_tier=tier, liquidity=liquidity), now) is None
    for field, bad in (('liquidity', 'lt500'), ('fake_flag', 0), ('variant', 'other'),
                       ('strategy_version', 'v1'), ('symbol', ' '), ('spread_tier', ''),
                       ('opened_at', 'invalid'), ('buy_market_key', {})):
        assert exec_trigger_reason(dict(payload, **{field: bad}), 1000)
    for key in ('buy_market_key', 'sell_market_key'):
        assert exec_trigger_reason(dict(payload, **{key: dict(payload[key], market_type='spot')}), 1000) == 'unsupported_spot'
    assert exec_trigger_reason(dict(payload, sell_market_key=dict(buy, raw_symbol='ETHUSDT')), 1000) == 'same_exchange'
    assert exec_trigger_reason(payload, 1120.001) == 'skipped_stale_trigger'
    assert exec_trigger_reason(payload, 994.999) == 'skipped_future_trigger'
