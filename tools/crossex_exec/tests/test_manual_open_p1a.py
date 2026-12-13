"""Offline replay for manual opening infrastructure."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import sqlite3
import threading
import hmac
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tools.crossex_exec import settings
from tools.crossex_exec.manual_open_policy import (
    build_manual_open_plan, evaluate_manual_send_guard, fmt_decimal, make_pair_ref,
    parse_pair_ref, parse_strict_decimal, project_limit_price,
)
from tools.crossex_exec.ownership import program_contracts, retain_crash_claims
from tools.crossex_exec.quote_pricing import trading_fx_band
from tools.crossex_exec.quote_worker import BusyError, ManualQuoteWorker, QuoteCache
from tools.crossex_exec.storage import Store
from test_crossex_fx_pricing import _book, _funding, _fx_rows, _inst
from test_manual_open_p0_foundation import assert_no_network_while_locked, engine


def test_journal(tmp_path):
    path = str(tmp_path / 'journal.db')
    db = sqlite3.connect(path)
    with db:
        db.execute('CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
    db.close()
    key = 'a'*32
    data = dict(request_id=key, body_sha256='hash', preflight_id='pre', quote_hash='quote',
                pair_id='pair', actor_scope_hash='actor', session_binding_hash='session', boot_id='boot',
                state='ACCEPTED', revision=1, plan={'test': True}, reason='test', created_ms=1,
                accepted_ms=1, start_deadline_ms=10, updated_ms=1)
    with Store(path) as s:
        with s.transaction():
            assert s.insert_manual_open_request(data)['plan'] == data['plan']
        for change in ({}, dict(request_id='b'*32, pair_id='other'),
                       dict(request_id='c'*32, preflight_id='other')):
            with pytest.raises(sqlite3.IntegrityError):
                s.insert_manual_open_request(data | change)
        with ThreadPoolExecutor(6) as pool:
            assert sum(pool.map(lambda t: s.cas_manual_open_request(
                key, 1, state='ATTENTION', updated_ms=t), range(20))) == 1
        assert s.active_manual_open_requests()[0]['revision'] == 2
        assert s.cas_manual_open_request(key, 2, state='OPENED', updated_ms=30, result={'ok': True})
        assert not s.active_manual_open_requests()
        s.set_open_slot(dict(owner_pair_id='pair', contracts=[['crossex', 'ETH']],
                             generation=s.next_open_generation()))
        assert not s.release_open_slot('other')
        assert s.get_open_slot()['generation'] == 1
        retain_crash_claims(s)
        assert not s.meta('program_crash_claims') and not program_contracts(s) and not list(s.iter_orders())
    with Store(path) as s:
        assert s.get_manual_open_request(key)['result']['ok']
        assert s.release_open_slot('pair') and s.get_open_slot() is None
        assert s.next_open_generation() == 2


def test_settings():
    c = dict(CROSSEX_MANUAL_OPEN_MODE='live', CROSSEX_MANUAL_MAX_OPEN_PAIRS='8',
             CROSSEX_DEPLOY_MAX_ORDER_USD='33.99', CROSSEX_DEPLOY_MAX_OPEN_PAIRS='2',
             CROSSEX_MANUAL_MIN_NET_SPREAD_FLOOR_BPS='-9', CROSSEX_MANUAL_QUOTE_TTL_SECONDS='40')
    assert settings.manual_open_mode(c) == 'off'
    c['CROSSEX_MANUAL_OPEN_ENABLED'] = '1'
    with Store(':memory:') as s:
        s.set_meta('manual_open_mode', 'shadow')
        assert settings.manual_open_mode(c, s) == 'shadow'
    assert settings.manual_min_net_spread_floor_bps(c) == 0
    assert settings.manual_quote_ttl_seconds(c) == 15
    assert settings.effective_caps({}, c, SimpleNamespace(leg=100, total=450)) == dict(
        effective_leg_cap_usd=Decimal('33.99'), effective_total_cap_usd=450,
        effective_max_pairs=2, manual_max_open_pairs=2)


def test_inputs_and_grid():
    for raw in [True, 1, 1.2, '1E2', '-0.00', '01', '+1', ' 1']:
        with pytest.raises(ValueError):
            parse_strict_decimal(raw)
    assert fmt_decimal(Decimal('1e-8')) == '0.00000001'
    a, b = _inst('binance'), _inst('hyperliquid')
    keys = a.market.key, b.market.key
    assert make_pair_ref(*keys) != make_pair_ref(*reversed(keys))
    ref = make_pair_ref(*keys, 'map123')
    assert parse_pair_ref(ref) == (*keys, 'map123')
    import re
    assert re.fullmatch(r'[A-Za-z0-9_.:|/-]{3,160}', ref)
    assert parse_pair_ref(make_pair_ref(*keys)) == (*keys, '')
    with pytest.raises(ValueError):
        make_pair_ref(keys[0], keys[1]+':xyz')
    for i, price, expected in [(a, '9.999', ('9.99', '10')), (b, '1234.567', ('1234.5', '1234.6'))]:
        assert [project_limit_price(i, price, side) for side in ('buy', 'sell')] == list(map(Decimal, expected))


@pytest.fixture
def inputs():
    now = 10000
    account = dict(available_margin_usd='90', margin_multiple='10', equity_usd='500',
                   maintenance_margin_usd='50', captured_at=now)
    return dict(instruments=[_inst('binance'), _inst('okx')],
                books=[dict(_book(b, a, now).to_dict(), book_source='ws')
                       for b, a in [(99, 100), (101, 102)]],
                fees=['.0002', '.00025'], funding=[_funding(now), _funding(now)], fx_band=None,
                accounts_margin=dict(crossex=account, bitget=dict(account)),
                caps=settings.effective_caps(dict(order_usd_max=150), {}),
                size_spec=dict(kind='common_base_qty', value='1'), max_slippage_bps='10',
                min_net_spread_bps='0', oi_info=[None, '1000000'], turnover_info=[None, '2000000'],
                cooldown_blocked=False, now=now, leverage_statuses=['verified']*2,
                pause_epoch=1, stop_epoch=2, ws_epochs=[3, 4])


def test_plan(inputs):
    r = build_manual_open_plan(**inputs)
    assert r == build_manual_open_plan(**inputs)
    assert r['warning_codes'] == r['required_acks'] == ['oi_missing', 'volume_too_low']
    assert r['preview']['legs'][0]['oi_usd'] is None
    with pytest.raises(ValueError, match='spread_below_min'):
        build_manual_open_plan(**(inputs | dict(min_net_spread_bps='80')))
    inputs['size_spec']['value'] = '1.0001'
    with pytest.raises(ValueError, match='invalid_size') as exc:
        build_manual_open_plan(**inputs)
    assert exc.value.candidates == dict(lower='1', upper='1.001')
    inputs['size_spec'] = dict(kind='notional_usdt', value='100')
    assert build_manual_open_plan(**inputs)['preview']['common_qty'] == '0.99'


def test_margin(inputs):
    inputs['accounts_margin']['crossex']['available_margin_usd'] = '40'
    with pytest.raises(ValueError, match='margin_insufficient'):
        build_manual_open_plan(**inputs)
    inputs['instruments'][1] = _inst('bitget')
    assert len(build_manual_open_plan(**inputs)['preview']['accounts']) == 2
    inputs['accounts_margin']['bitget']['captured_at'] -= 11
    with pytest.raises(ValueError, match='margin_unverified'):
        build_manual_open_plan(**inputs)


def test_gates(inputs):
    with pytest.raises(ValueError, match='instrument_cooldown'):
        build_manual_open_plan(**(inputs | dict(cooldown_blocked=True)))
    with pytest.raises(ValueError, match='oi_fraction_exceeded'):
        build_manual_open_plan(**(inputs | dict(oi_info=[100, None])))
    inputs['funding'][1].update(interval=14400, next=11799)
    with pytest.raises(ValueError, match='funding_unknown_or_near'):
        build_manual_open_plan(**inputs)


def test_guard(inputs):
    inputs['instruments'][1] = _inst('hyperliquid')
    inputs['fx_band'] = trading_fx_band('USDC', _fx_rows(10000), 10000)
    p = build_manual_open_plan(**inputs)['plan']
    args = (p, p['orders'], inputs['fees'], 10000)
    opts = dict(current_pause_epoch=1, current_stop_epoch=2, ws_epochs=[3, 4], fx_band=inputs['fx_band'])
    evaluate_manual_send_guard(*args, **opts)
    for change, code in [(dict(current_pause_epoch=2), 'release_rejected'),
                         (dict(ws_epochs=[4, 4]), 'release_rejected'), (dict(fx_band=None), 'fx_unavailable')]:
        with pytest.raises(ValueError, match=code):
            evaluate_manual_send_guard(*args, **(opts | change))
    for change, code in [(dict(received_at=9999.6), 'book_skew'), (dict(received_at=9998), 'book_stale'),
                         (dict(asks=[]), 'depth_insufficient'), (dict(asks=[['100.11', '100']]), 'depth_insufficient')]:
        with patch.dict(p['last_books'][0], change), pytest.raises(ValueError, match=code):
            evaluate_manual_send_guard(*args, **opts)


def test_worker(engine):
    cache = QuoteCache()
    started, release = threading.Event(), threading.Event()
    adapter = SimpleNamespace(fetch=lambda: started.set())

    def compute(payload):
        adapter.fetch()
        release.wait(2)
        if payload:
            raise ValueError('private details')
        return dict(plan={}, preview={}, quote_hash='q')

    with assert_no_network_while_locked(engine, adapter):
        worker = ManualQuoteWorker(cache, compute, max_queue=1, clock=lambda: 1)
        try:
            token, row = worker.submit('a', False)
            assert started.wait(1)
            worker.submit('b', True)
            with pytest.raises(BusyError, match='busy'):
                worker.submit('c', False)
        finally:
            release.set()
            worker.stop()
    assert cache.get_snapshot('b', 2)['error_code'] == 'temporarily_unavailable'
    assert cache.get_snapshot('a', 2)['state'] == 'READY'
    with patch('hmac.compare_digest', wraps=hmac.compare_digest) as compare:
        assert cache.verify_token(row, token) and not cache.verify_token(row, 'bad')
        assert compare.call_count == 2
    assert cache.mark_consumed('a') and not cache.mark_consumed('a')
    assert not cache.verify_token(cache.get_snapshot('a', 2), token)
    cache.reserve_preflight('d', 0)
    cache.complete_preflight('d', dict(plan={}), 1)
    assert cache.get_snapshot('d', 15)['state'] == 'EXPIRED'
