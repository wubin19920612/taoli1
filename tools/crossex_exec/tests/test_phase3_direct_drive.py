"""WP4 离线验收。使用真实 SQLite、WS 帧、写前屏障及回环私有 HTTP。"""
from collections import deque
from contextlib import ExitStack, closing
from dataclasses import replace
import http.client
import json
import math
import queue
import socket
import sqlite3
import statistics
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import pytest

from tools.crossex_exec import api, maker, transport
from tools.crossex_exec.admission import AdmissionError
from tools.crossex_exec.__main__ import Phase3Coordinator, ShadowPoller, _SeenTriggers, consume_triggers
from tools.crossex_exec.accounts import Accounts, LeverageMismatch
from tools.crossex_exec.adapters import CrossEx, Bitget
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.management import Management
from tools.crossex_exec.market import MarketData
from tools.crossex_exec.policy import Instrument, send_review
from tools.crossex_exec.prewarm import Prewarmer, PublicBudget
from tools.crossex_exec.settings import Settings
from tools.crossex_exec.storage import Store
from tools.crossex_exec.transport import try_reserve_batch
from tools.crossex_exec.trigger_bus import WakeHub
from tools.crossex_exec.ws_books import WsBooks
from tools.fill_sim.core import dec, day
from tools.fill_sim.network import PublicClient, Limiter
from test_auto_leverage import LeverageHTTP, BG_SETTINGS, GATE_LEVERAGE, GATE
from baseline_fixtures import seed_baseline
from test_engine import FakeMarket, FakeAccounts, oi_payloads
from test_opening_book_latency import depth
from test_exec import setUpModule, tearDownModule
from test_phase1_wp2 import sim
from test_phase2_wp3 import desk, step
from test_phase3_transport import loopback, reply
import test_ws_books as wire


def prime(engine, legs):
    engine.market.clock = engine.clock
    hot = Prewarmer(engine.market, engine.accounts, legs)
    now = engine.clock()
    for inst, raw in zip(legs, oi_payloads(legs, now)):
        key = inst.market.key
        hot.current[key] = dict(rate='0', interval=28800, next=now+10000, captured_at=now)
        hot.history[key] = (now, now+1800, tuple((dec(now)-n*28800, dec(0)) for n in reversed(range(5))))
        hot.oi[key] = raw
    engine.prewarmer = hot
    engine.ws_markets = {i.market.key: i for i in legs}
    return hot


def feed(engine, books, *, mode=3, tracking_legs=()):
    legs = list(engine.market.mapping.values())
    engine.phase3_env = str(mode)
    engine.phase3_mode = mode
    prime(engine, legs)
    engine.ws_books = ws = WsBooks([*legs, *tracking_legs], shard_size=1)
    now = engine.clock()
    for inst, book in zip(legs, books):
        source = wire.feed_for(ws, inst)
        wire.deliver(source, wire.ack(source, source.wire.commands()[0]), at=now)
        wire.deliver(source, wire.snapshot(inst, int(now*1000), book.bids, book.asks), at=now)
    return ws


def publish_during_read(hot, now, fault):
    inst = next(i for i in hot.instruments if i.market.exchange == 'bitget')
    symbol = inst.market.raw_symbol
    stamp = int(now * 1000)
    if fault == 'history':
        rows = [dict(symbol=symbol, fundingTime=stamp - n*28800000, fundingRate='.008')
                for n in range(5)]
        job = ('bitget', 'history', symbol)
    else:
        rows = [dict(symbol=symbol, fundingRate='.008', nextUpdate=stamp+10000000, fundingRateInterval='8')]
        job = ('bitget', 'funding', '')
    client = SimpleNamespace(fetch=lambda ex, url: dict(code='00000', data=rows))
    with patch.object(hot.market, 'client', client, create=True):
        hot._fetch(job)
        if fault == 'aba':
            rows[0]['fundingRate'] = '0'
            hot._fetch(job)


def test_config_api_and_modes(sim, monkeypatch):
    engine = sim.engine
    before = engine.settings.read()
    path = sim.store._baseline_path
    hub = WakeHub()
    monkeypatch.setenv('CROSSEX_PHASE3_MODE', '1')
    manager = Management(path, wake_hub=hub)
    assert manager.get('phase3-runtime')['source'] == 'env'
    monkeypatch.setenv('CROSSEX_PHASE3_MODE', 'bad')
    assert manager.get('phase3-runtime')['mode'] == 0
    config = dict(CROSSEX_EXEC_API_TOKEN='reader-test', CROSSEX_EXEC_ADMIN_TOKEN='admin-test',
                  CROSSEX_EXEC_API_BIND='127.0.0.1')
    server = api._Server
    with patch.object(api, '_Server', side_effect=lambda _, handler: server(('127.0.0.1', 0), handler)):
        service = api.start_api(config, path, wake_hub=hub)
        assert service.ready.wait(2)
    def call(method, body=None, token='admin-test'):
        conn = http.client.HTTPConnection(*service.addresses[0], timeout=2)
        try:
            conn.request(method, '/api/v1/phase3-runtime', body=json.dumps(body) if body is not None else None,
                         headers={'Content-Type':'application/json', 'X-Api-Token':token})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()
    transports = [SimpleNamespace(keepalive=False), SimpleNamespace(keepalive=False)]
    coordinator = Phase3Coordinator(engine, sim.store, config, transports)
    try:
        with patch.object(Prewarmer, 'start'), patch.object(WsBooks, 'start'):
            coordinator.refresh()
            for version, mode in enumerate((1, 2, 3, 0)):
                status, row = call('PUT', dict(expected_version=version, mode=mode))
                assert status == 200 and row['version'] == version + 1
                assert 'phase3_runtime' in hub.wait_next(version, 0)[1]
                assert call('GET', token='reader-test') == (200, row)
                coordinator.refresh()
                assert engine.phase3_mode == mode
                assert all(t.keepalive == bool(mode) for t in transports)
                assert bool(coordinator.ws) == bool(mode)
        assert call('PUT', dict(mode=3, expected_version=0)) == (409, dict(error='PHASE3_RUNTIME_CONFLICT', current_version=4))
        for mode in (True, -1, 4, '3'):
            assert call('PUT', dict(mode=mode, expected_version=4))[0] == 400
        assert call('PUT', dict(mode=1, expected_version=4), token='reader-test')[0] == 403
        monkeypatch.setenv('CROSSEX_PHASE3_MODE', '3')
        assert manager.get('phase3-runtime')['mode'] == 0 and engine.settings.read() == before
        sim.store.db.execute("UPDATE meta SET value='{' WHERE key='phase3_runtime'")
        assert call('GET', token='reader-test')[1]['source'] == 'invalid'
        assert call('PUT', dict(expected_version=0, mode=0))[0] == 200
        coordinator.refresh()
        assert engine._runtime_current() and engine.settings.read() == before
    finally:
        coordinator.stop()
        service.close()


def test_background_poll_does_not_hold_coordinator():
    entered, finish = threading.Event(), threading.Event()
    def poll():
        entered.set()
        finish.wait(2)
        return [{'id':'one'}]
    hub = WakeHub()
    poller = ShadowPoller(SimpleNamespace(poll=poll), hub)
    poller.thread.start()
    try:
        assert entered.wait(1) and not poller.poll()
        seq = hub.notify('candidate')
        assert hub.wait_next(0, .01) == (seq, {'candidate'})
        finish.set()
        assert hub.wait_next(seq, 2)[1] == {'shadow'}
        assert poller.poll() == [{'id':'one'}]
    finally:
        finish.set()
        poller.stop()


@pytest.mark.parametrize('cached', [False, True])
def test_shadow_old_rows_yield_at_budget(sim, cached):
    rows = [{'id': f'old-{n}'} for n in range(200)]
    seen = _SeenTriggers()
    with sim.store.transaction():
        for row in rows:
            assert sim.store.claim(row['id'], {})
            if cached:
                seen.add(row['id'])
    engine = Mock()
    engine.can_open.return_value = True
    pending = deque(rows)
    mono = Mock(side_effect=[0.0, 0.0005, 0.001])
    queries = []
    sim.store.db.set_trace_callback(queries.append)
    try:
        consume_triggers(engine, sim.store, SimpleNamespace(poll=lambda: []), pending,
                         seen_ids=seen, monotonic=mono, budget_seconds=.001)
    finally:
        sim.store.db.set_trace_callback(None)
    engine.can_open.assert_called_once_with()
    engine.ingest.assert_not_called()
    assert list(pending) == rows[2:]
    assert len(queries) == (0 if cached else 2)
    assert all(seen.contains(row['id']) for row in rows[:2])


def test_shadow_poller_keeps_seen_page_quiet(sim):
    old = {'id': 'old'}
    new = {'id': 'new'}
    assert sim.store.claim(old['id'], {})
    seen = _SeenTriggers()
    seen.add(old['id'])
    source = Mock()
    source.poll.side_effect = [[old], [old, new]]
    hub = WakeHub()
    poller = ShadowPoller(source, hub, is_seen=seen.contains, interval_fn=Mock(side_effect=[1.0, 0.01]))
    for delay, expected_seq, expected_rows in [(1.0, 0, []), (0.05, 1, [new])]:
        poller.done.clear()
        with patch.object(poller.done, 'wait', side_effect=lambda _: poller.done.set()) as wait:
            poller._run()
        wait.assert_called_once_with(delay)
        assert hub.wake_seq == expected_seq
        assert poller.poll() == expected_rows


def test_shadow_gate_retains_unclaimed_row_for_recovery(sim):
    first, blocked = {'id': 'first'}, {'id': 'blocked'}
    seen, pending = _SeenTriggers(), deque()
    source, engine = Mock(), Mock()
    source.poll.side_effect = [[first, blocked], [], []]
    engine.can_open.side_effect = [False, True, False, True, True, False, True, True]
    engine.last_ingest_yielded = False
    engine.ingest.side_effect = lambda row: sim.store.claim(row['id'], {})

    consume_triggers(engine, sim.store, source, pending, seen_ids=seen)
    source.poll.assert_not_called()
    # Gate closes while poll() is running: neither row is ingested and both stay pending.
    consume_triggers(engine, sim.store, source, pending, seen_ids=seen, monotonic=lambda: 0)
    engine.ingest.assert_not_called()
    assert list(pending) == [first, blocked] and not seen.contains('first')
    consume_triggers(engine, sim.store, source, pending, seen_ids=seen, monotonic=lambda: 0)
    engine.ingest.assert_called_once_with(first)
    assert list(pending) == [blocked] and not seen.contains('blocked')
    consume_triggers(engine, sim.store, source, pending, seen_ids=seen)
    engine.ingest.assert_called_with(blocked)
    assert not pending and sim.store.db.execute("SELECT 1 FROM triggers WHERE id='blocked'").fetchone()


def test_shadow_ingest_failure_before_claim_can_retry(sim):
    row = {'id': 'retry'}
    source = SimpleNamespace(poll=Mock(side_effect=[[row], []]))
    seen, pending = _SeenTriggers(), deque()
    engine = Mock()
    engine.can_open.return_value = True
    engine.ingest.side_effect = RuntimeError('before claim')
    with pytest.raises(RuntimeError, match='before claim'):
        consume_triggers(engine, sim.store, source, pending, seen_ids=seen)
    assert not seen.contains(row['id']) and list(pending) == [row]
    engine.ingest.side_effect = lambda r: sim.store.claim(r['id'], {})
    consume_triggers(engine, sim.store, source, pending, seen_ids=seen)
    assert engine.ingest.call_count == 2 and not pending
    assert sim.store.db.execute("SELECT 1 FROM triggers WHERE id='retry'").fetchone()


@pytest.mark.parametrize('enqueued_offset,updated_offset,rx_ms,queue_ms', [
    (-.375, -.375, 125., 375.),
    (-.625, -.125, 375., 125.),
    (-.625, -.625, 0., 500.),
    (.125, .125, 500., 0.),
])
def test_ws_review_latency_segments(sim, enqueued_offset, updated_offset, rx_ms, queue_ms):
    sim.trigger()
    engine = sim.engine
    books = sim.market.books(list(sim.market.mapping.values()))
    for book in books:
        book.asks = [[str(dec(book.bids[0][0]) + dec('.01')), '10']]
    with patch('time.time', side_effect=engine.clock):
        ws = feed(engine, books, mode=1)
        now = engine.clock()
        candidate = ws.bus.pop()
        assert candidate is not None
        candidate = replace(candidate, received_at=now - .5, enqueued_at=now + enqueued_offset,
                            updated_at=now + updated_offset)
        engine.ingest_ws(candidate, now=now)
    assert list(engine.ws_latency['local_receipt_to_review']) == [500.]
    assert list(engine.ws_latency['rx_to_enqueue']) == [rx_ms]
    assert list(engine.ws_latency['enqueue_to_review']) == [queue_ms]
    assert rx_ms + queue_ms == 500.


@pytest.mark.parametrize('mode', [0, 1, 2, 3])
def test_trigger_source_and_leverage(sim, mode):
    engine = sim.engine
    row = sim.trigger('backend')
    legs = list(sim.market.mapping.values())
    books = sim.market.books(legs)
    for book in books:
        book.asks = [[str(dec(book.bids[0][0])+dec('.01')), '10']]
    with patch('time.time', side_effect=engine.clock):
        ws = feed(engine, books, mode=mode)
        candidate = ws.bus.pop()
        assert candidate is not None
        if mode == 0:
            assert engine.ingest_ws(candidate) is None
            assert engine.ingest(row)['source'] == 'shadow'
        elif mode == 1:
            engine.ingest_ws(candidate)
            assert engine.ws_counts['qualified'] == 1
            assert not sim.store.all_orders() and not sim.store.pairs()
        elif mode == 2:
            with patch.object(sim.market, 'books', side_effect=AssertionError):
                pair = engine.ingest(row)
            assert pair['source'] == 'shadow' and pair['ws_epochs']
        else:
            assert engine.ingest(row) is None and not sim.store.pairs()
            engine.accounts.check_instruments.side_effect = [LeverageMismatch([('bitget', 'BTCUSDT')]), None]
            pair = engine.ingest_ws(candidate)
            assert pair and pair['state'] == 'OPEN', engine.ws_counts
            engine.accounts.ensure_opening_leverage.assert_called_once()
            assert pair['source'] == 'ws' and pair['first_seen_at'] == candidate.first_seen_at
            assert engine.ingest_ws(candidate) is None and len(sim.store.pairs()) == 1


def test_dead_signal_no_leverage(sim):
    sim.trigger()
    engine = sim.engine
    books = sim.market.books(list(sim.market.mapping.values()))
    books[0].asks, books[1].bids, books[1].asks = [['101','10']], [['100.01','10']], [['100.02','10']]
    with patch('time.time', side_effect=engine.clock):
        ws = feed(engine, books)
        candidate = ws.bus.pop()
        assert candidate
        engine.accounts.check_instruments.side_effect = LeverageMismatch([('bitget','BTCUSDT')])
        engine.ingest_ws(candidate)
        engine.accounts.ensure_opening_leverage.assert_not_called()
        assert not sim.store.all_orders()


@pytest.mark.parametrize('gate', ['check_pair', 'check_release'])
@pytest.mark.parametrize('fault', ['epoch', 'stale', 'adverse', 'current', 'history', 'aba', 'funding_expiry'])
def test_final_books(sim, gate, fault):
    sim.trigger()
    engine = sim.engine
    legs = list(sim.market.mapping.values())
    books = sim.market.books(legs)
    for b in books:
        b.asks = [[str(dec(b.bids[0][0])+dec('.01')), '10']]
    with patch('time.time', side_effect=engine.clock):
        ws = feed(engine, books)
        original = getattr(engine.executor, gate)
        checks = []
        def invalidate(intents):
            checks.append([engine.executor.order(i['cid'])['state'] for i in intents])
            if fault in ('current', 'history', 'aba', 'funding_expiry'):
                read_books = ws.read_books
                if fault == 'aba':
                    # Seed the identical parsed rate and timestamp used at both
                    # ends of the subsequent good -> bad -> good publication.
                    publish_during_read(engine.prewarmer, engine.clock(), fault)
                if fault == 'funding_expiry':
                    key = legs[0].market.key
                    at, _, series = engine.prewarmer.history[key]
                    engine.prewarmer.history[key] = at, engine.clock() + .1, series
                def read(*args, **opts):
                    result = read_books(*args, **opts)
                    if fault == 'funding_expiry':
                        sim.now[0] += .1
                    else:
                        publish_during_read(engine.prewarmer, engine.clock(), fault)
                    return result
                with patch.object(ws, 'read_books', side_effect=read) as observed:
                    try:
                        return original(intents)
                    finally:
                        observed.assert_called_once()
            elif fault == 'epoch':
                ws.replace_instrument(legs[1])
            elif fault == 'stale':
                sim.now[0] += 1.01
            else:
                shard, _ = ws._index[legs[1].market.key]
                wire.deliver(shard.active, wire.snapshot(legs[1], int(engine.clock()*1000),
                             [['99','10']], [['100','10']]), at=engine.clock())
            return original(intents)
        with patch.object(engine.executor, gate, side_effect=invalidate):
            pair = engine.ingest_ws(ws.bus.pop())
        assert checks == [['SENT' if gate == 'check_release' else 'INTENT']*2]
        assert pair['state'] == 'SKIPPED'
        assert all(o['state'] == 'UNSENT' for o in sim.store.all_orders())
        assert not any(event[0] == 'place' for event in sim.trace)


@pytest.mark.parametrize('mode', [1, 2, 3])
def test_ioc_settlement_crosses_after_final_pricing(sim, mode):
    engine = sim.engine
    trigger = sim.trigger()
    legs = list(sim.market.mapping.values())
    books = sim.market.books(legs)
    for book in books:
        book.asks = [[str(dec(book.bids[0][0]) + dec('.01')), '10']]
    with patch('time.time', side_effect=engine.clock):
        ws = feed(engine, books, mode=mode)
        settlement = engine.clock() + 1800
        engine.prewarmer.current[legs[1].market.key]['next'] = settlement
        rest = sim.market.funding(legs)
        rest[1]['next'] = settlement
        original = engine.executor.check_release
        errors = []
        def release(intents):
            assert all(sim.store.order(i['cid'])['state'] == 'SENT' for i in intents)
            # Advance on the final funding read, after send_review priced both legs.
            priced = []
            def pricing(*args):
                result = send_review(*args)
                priced.append(True)
                return result
            read = engine._release_funding
            def funding(*args, **kwargs):
                if priced:
                    assert settlement - engine.clock() == 1800
                    sim.now[0] += .01
                return read(*args, **kwargs)
            with (patch('tools.crossex_exec.engine.send_review', side_effect=pricing),
                  patch.object(engine, '_release_funding', side_effect=funding)):
                try:
                    original(intents)
                except AdmissionError as error:
                    errors.append(error.reason)
                    raise
        with (patch.object(sim.market, 'funding', return_value=rest),
              patch.object(engine.executor, 'check_release', side_effect=release)):
            pair = engine.ingest_ws(ws.bus.pop()) if mode == 3 else engine.ingest(trigger)
        assert errors == ['funding_unknown_or_near']
        assert pair['state'] == ('CLOSED' if mode == 1 else 'SKIPPED')
        assert [o['state'] for o in sim.store.all_orders()] == ['UNSENT', 'UNSENT']
        assert not any(event[0] == 'place' for event in sim.trace)


@pytest.mark.parametrize('authorization', [False, True])
def test_maker_hedge_invalidated(desk, authorization):
    world, tape = desk
    engine = world.engine
    with patch('time.time', side_effect=engine.clock):
        ws = feed(engine, world.market.books(world.instruments))
        pair = engine.ingest_ws(ws.bus.pop())
        assert pair and pair['maker_phase'] == 'RESTING', engine.ws_counts
        hedge = world.instruments[pair['maker_reservation']['hedge_leg']]
        if not authorization:
            ws.replace_instrument(hedge)
            coord = Phase3Coordinator(engine, world.store, {}, ())
            coord.ws = ws
            assert coord.urgent() and tape.cancelled
            assert ws.bus._hedge_key is None and engine.clock() == pair['last_hedge_book_at']
        else:
            tape.match(pair['fill']['quantity'])
            for _ in range(3):
                pair = step(world, pair)
                if pair['maker_phase'] == 'HEDGE_PENDING':
                    break
            assert pair['maker_phase'] == 'HEDGE_PENDING'
            execute = engine.executor.execute_reserved_hedge
            def invalidate(intent, *, authorize_send):
                ws.replace_instrument(hedge)
                return execute(intent, authorize_send=authorize_send)
            before = len(world.sends)
            with patch.object(engine.executor, 'execute_reserved_hedge', side_effect=invalidate) as attempted:
                engine.step_maker()
            attempted.assert_called_once()
            assert world.store.get_pair(pair['id'])['maker_phase'] == 'REDUCING'
            hedge_order, = [o for o in world.store.all_orders() if o.get('role') == 'hedge_open']
            assert hedge_order['state'] == 'UNSENT' and hedge_order.get('sent_ms') is None
            assert len(world.sends) == before


def test_prewarm_budget_and_dynamic_window(sim):
    budget = PublicBudget()
    at = 0
    last = {}
    for ex in ['binance','bybit','bybit'] * 20:
        when = max(at, budget.due(ex))
        assert when - last.get(ex, -100) >= 4/3 - 1e-12
        assert not last or when - at >= .8 - 1e-12
        assert budget.try_start(ex, when)
        assert not budget.try_start('gate', when+10)
        budget.finish(ex, when)
        last[ex] = at = when
    inst = next(iter(sim.market.mapping.values()))
    now = sim.engine.clock()
    hot = prime(sim.engine, [inst])
    key = inst.market.key
    old = hot.history[key]
    assert hot.funding([inst], now)[0]['max_abs_24h'] == '0'
    hot.current[key].update(rate='.008', captured_at=now+20)
    assert hot.funding([inst], now+20)[0]['max_abs_24h'] == '0.008' and hot.history[key] is old
    hot.current[key].update(interval=5)
    hot.current[key].update(captured_at=now+120)
    assert not hot.funding([inst], now+120)[0]['history_ok']
    with pytest.raises(ValueError):
        hot.funding([inst], now+180)
    hot.current[key].update(captured_at=now+1800)
    with pytest.raises(ValueError):
        hot.funding([inst], now+1800)


def test_loopback_receipt_to_write(tmp_path):
    """Twenty complete open/close cycles on one continuously running FULL journal."""
    market = FakeMarket()
    legs = list(market.mapping.values())
    samples, review_ms = [], []
    done = threading.Event()
    packets = [queue.Queue(), queue.Queue()]
    def peer(n):
        def serve(sock):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            wire._upgrade(sock)
            cmd = json.loads(wire._client_frame(sock)[1])
            sock.sendall(wire._frame(1, wire.ack(SimpleNamespace(ex=legs[n].market.exchange), cmd)))
            while not done.is_set():
                try:
                    message = packets[n].get(timeout=.1)
                except queue.Empty:
                    continue
                sock.sendall(wire._frame(1, message))
        return serve

    def place(handler):
        handler.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        body = json.loads(handler.body)
        if 'text' in body:
            response = dict(order_id='1', text=body['text'])
        else:
            response = dict(code='00000', data=dict(orderId='1', clientOid=body['clientOid']))
        reply(handler, json.dumps(response).encode())

    with ExitStack() as resources:
        urls = {inst.market.exchange:resources.enter_context(wire._server(peer(n))) for n, inst in enumerate(legs)}
        ws = WsBooks(legs, urls=urls).start()
        resources.callback(ws.stop)
        resources.callback(done.set)
        clients = [resources.enter_context(loopback(place, venue=venue)) for venue in ('gate','bitget')]
        adapters = [CrossEx(clients[0][0]), Bitget(clients[1][0])]
        for adapter in adapters:
            adapter.http.warm_pool(write_slots=1, query_slots=0)
            adapter.fills = lambda o: dict(vwap=o['price'], fee='0', fill_ms=time.time()*1000,
                                            accounting_pending=False, trade_ids=[o['cid']])
        store = resources.enter_context(Store(tmp_path / 'continuous.db'))
        accounts = FakeAccounts(*adapters, market)
        engine = Engine(store, market, accounts, config={'CROSSEX_RISK_SCOPE':'dedicated_account'},
                    live=True, stop_file=tmp_path/'STOP')
        engine.phase3_env = '3'
        engine.phase3_mode, engine.ws_books = 3, ws
        prime(engine, legs)
        now = time.time()
        engine.limits.initialize(accounts.data)
        engine.account_cache.publish(accounts.data)
        engine.risk, engine.last_reconcile = 'RUN', now
        store.set_meta('mapping', {'at':now})
        store.set_meta('daily_upnl', dict(day=day(now), upnl='0', positions={}))
        seed_baseline(store, now)
        engine.baseline.record(market.baseline_quotes(('BTC',)), ('BTC',))
        resources.callback(engine.close)
        stages = {name: [] for name in ('review', 'risk', 'SENT', 'release_check', 'write')}
        stamps = {}
        execute = engine.executor.execute_pair
        def enter(intents):
            stamps['review'] = time.time()
            return execute(intents)
        engine.executor.execute_pair = enter
        def filled(order, **kwargs):
            key = '|'.join(('bitget' if order['leg'] else 'crossex', order['instrument']['symbol'], order['position_side']))
            accounts.data['positions'][key] = '0' if order['reduce_only'] else order['quantity']
            return dict(oid='1', venue_state='FILLED', filled=order['quantity'], terminal=True,
                        rejected=False, average_price=order['price'])
        for adapter in adapters:
            adapter.detail = filled
        assert store.db.execute('PRAGMA synchronous').fetchone()[0] == 2
        for n in range(20):
            # 每次先更新买腿，再由卖腿的新深度触发。发送前等待限频窗口。
            time.sleep(.55)
            engine.account_cache.publish(accounts.data)
            stamp = int(time.time()*1000)
            packets[0].put(wire.snapshot(legs[0], stamp, [['99','10']], [['100','10']], u=100+n))
            wire._await(lambda: (views := ws.read_books(legs[:1], time.time())[0])
                        and round(views[0].exchange_at*1000) == stamp)
            while ws.bus.pop():
                pass
            seq = ws.bus.hub.wake_seq
            packets[1].put(wire.snapshot(legs[1], int(time.time()*1000), [['102',str(20+n)]], [['103','10']]))
            _, kinds = ws.bus.hub.wait_next(seq, 2)
            assert 'candidate' in kinds
            candidate = ws.bus.pop()
            assert candidate and candidate.buy_key == legs[0].market.key
            pair = engine.ingest_ws(candidate)
            assert pair and len(engine.ws_latency['local_receipt_to_write']) == n+1, engine.ws_counts
            orders = store.all_orders(pair_id=pair['id'])
            assert len(orders) == 2 and all(o['state'] == 'TERMINAL' for o in orders)
            samples.append(engine.ws_latency['local_receipt_to_write'][-1])
            review_ms.append(engine.ws_latency['local_receipt_to_review'][-1])
            stamps['risk'] = orders[0]['sent_persisted_ms'] / 1000
            stamps['SENT'] = orders[0]['sent_committed_ms'] / 1000
            stamps['release_check'] = orders[0]['released_ms'] / 1000
            stamps['write'] = max(o['sent_ms'] for o in orders) / 1000
            previous = candidate.received_at
            for name, times in stages.items():
                times.append((stamps[name] - previous) * 1000)
                previous = stamps[name]
            engine.close_pair(pair, 'benchmark_close')
            assert not store.pairs(active=True)
            assert all(o['state'] == 'TERMINAL' for o in store.all_orders(pair_id=pair['id']))
        journal = store.all_orders()
        for leg in (0, 1):
            assert sum(o['leg'] == leg and not o['reduce_only'] for o in journal) == 20
            assert sum(o['leg'] == leg and o['reduce_only'] for o in journal) == 20
        assert all(len(requests) == 40 and server.accepts == 1 for _, server, requests in clients)
    for name, times in stages.items():
        print('%s P50=%.3fms P95=%.3fms' % (name, statistics.median(times), sorted(times)[18]))
    p50 = statistics.median(samples)
    p95 = sorted(samples)[math.ceil(len(samples)*.95)-1]
    print('local_receipt_to_write n=%d P50=%.3fms P95=%.3fms; receipt_to_review P95=%.3fms'
          % (len(samples), p50, p95, sorted(review_ms)[18]))
    assert p50 <= 20 and p95 <= 55


@pytest.mark.parametrize('mode', [2, 3])
@pytest.mark.parametrize('gate', ['review', 'send', 'release', 'reprice', 'pass'])
def test_mixed_shadow_leg_rechecked(sim, mode, gate):
    engine = sim.engine
    row = sim.trigger('mixed')
    legs = list(sim.market.mapping.values())
    books = sim.market.books(legs)
    for book in books:
        book.asks = [[str(dec(book.bids[0][0]) + dec('.01')), '10']]
    rates = sim.market.funding(legs)
    sim.market.funding = lambda selected: [rates[legs.index(i)] for i in selected]
    with patch('time.time', side_effect=engine.clock):
        ws = feed(engine, books, mode=mode)
        engine.ws_markets.pop(legs[1].market.key)
        sim.market.opening_books = lambda instruments, **opts: [books[legs.index(i)] for i in instruments]
        def invalidate():
            if gate == 'reprice':
                shard, _ = ws._index[legs[0].market.key]
                wire.deliver(shard.active, wire.snapshot(legs[0], int(engine.clock()*1000),
                             [['198', '10']], [['199', '10']], u=101), at=engine.clock())
            else:
                ws.replace_instrument(legs[0])
        with ExitStack() as stack:
            if gate == 'review':
                invalidate()
            elif gate != 'pass':
                name = 'check_pair' if gate == 'send' else 'check_release'
                original = getattr(engine.executor, name)
                def check(orders):
                    invalidate()
                    return original(orders)
                stack.enter_context(patch.object(engine.executor, name, side_effect=check))
            pair = engine.ingest(row)
        orders = sim.store.all_orders()
        if gate == 'pass':
            assert pair['state'] == 'OPEN' and len(pair['ws_epochs']) == 1
            assert len(orders) == 2 and all(o['state'] == 'TERMINAL' for o in orders)
            return
        assert len(orders) == (0 if gate == 'review' else 2), sim.skips()
        assert all(o['state'] == 'UNSENT' for o in orders)
        assert not any(event[0] == 'place' for event in sim.trace)


def test_ws_pending_recertified_and_duplicate_flat(desk):
    world, tape = desk
    engine = world.engine
    world.now += .01
    engine.refresh_accounts()
    assert engine._refresh_pending() and not engine.can_open()
    with patch('time.time', side_effect=engine.clock):
        ws = feed(engine, world.market.books(world.instruments))
        candidate = ws.bus.pop()
        with (patch.object(engine, '_certify_refresh_pending_locally', wraps=engine._certify_refresh_pending_locally) as certify,
              patch.object(engine, 'read_account_snapshot', side_effect=AssertionError)):
            pair = engine.ingest_ws(candidate)
        certify.assert_called_once()
        assert pair and pair['maker_phase'] == 'RESTING'
        tape.bounce = True
        for _ in range(6):
            pair = step(world, pair, delay=.26)
            if pair['state'] == 'CLOSED':
                break
        assert not world.store.pairs(active=True)
        assert engine.can_open()
        assert ws.read_books(world.instruments, world.now)[0]
        assert world.now - candidate.received_at <= 1
        with patch.object(engine, '_review_claimed', wraps=engine._review_claimed) as review:
            engine.ingest_ws(candidate)
        review.assert_not_called()
        assert len(world.store.pairs()) == 1


@pytest.mark.parametrize('raw,version', [
    ('{', 0), ('{"mode":3,"version":7}', 7),
    ('{"mode":3,"version":7,"source":"admin_api"}', 7),
    ('{"mode":3,"version":7,"updated_at":123}', 7),
    *[(json.dumps(dict(mode=3, version=7, source='admin_api', updated_at=at)), 7)
      for at in (True, None, '123', math.nan, math.inf, -math.inf)],
    ('{"mode":3,"version":7,"source":"admin_api","updated_at":123,"other":1}', 7),
])
def test_corrupt_runtime_cancels_and_recovers(desk, raw, version):
    world, tape = desk
    world.open()
    coordinator = Phase3Coordinator(world.engine, world.store, {}, ())
    manager = Management(world.store._baseline_path)
    world.store.db.execute("INSERT OR REPLACE INTO meta VALUES ('phase3_runtime',?)", (raw,))
    with patch.object(world.engine, 'tick', wraps=world.engine.tick) as tick:
        coordinator.run(SimpleNamespace(poll=lambda: []), True, lambda: tape.cancelled)
    assert tick.called and tape.cancelled and not world.engine.can_open()
    assert manager.get('phase3-runtime') == dict(mode=0, version=version, updated_at=None,
                                                source='invalid', corrupted=True)
    assert manager.write(('phase3-runtime',), dict(mode=0, expected_version=version))['version'] == version+1
    coordinator.refresh()
    assert world.engine._runtime_current()
    assert sum(r['kind'] == 'ALERT' and json.loads(r['value']).get('reason') == 'invalid_phase3_runtime'
               for r in world.store.events()) == 1


def test_committed_mode_blocks_old_gate(sim):
    engine = sim.engine
    row = sim.trigger('cutover')
    manager = Management(sim.store._baseline_path)
    original = engine.executor.check_release
    def change(orders):
        assert all(sim.store.order(o['cid'])['state'] == 'SENT' for o in orders)
        manager.write(('phase3-runtime',), dict(mode=3, expected_version=0))
        return original(orders)
    with patch.object(engine.executor, 'check_release', side_effect=change):
        engine.ingest(row)
    assert len(sim.store.all_orders()) == 2 and all(o['state'] == 'UNSENT' for o in sim.store.all_orders())
    assert not any(event[0] == 'place' for event in sim.trace)


@pytest.mark.parametrize('restored', [False, True])
def test_deep_withdrawal_wakes_resting_coordinator(desk, restored):
    world, tape = desk
    engine = world.engine
    with patch('time.time', side_effect=engine.clock):
        books = world.market.books(world.instruments)
        ws = feed(engine, books)
        pair = engine.ingest_ws(ws.bus.pop())
        assert pair and pair['maker_phase'] == 'RESTING'
        coordinator = Phase3Coordinator(engine, world.store, {}, ())
        coordinator.ws, coordinator.hub = ws, ws.bus.hub
        inst = world.instruments[1]
        shard, _ = ws._index[inst.market.key]
        wire.deliver(shard.active, wire.snapshot(inst, int(world.now*1000),
                     [['100.31', '.01'], ['100.30', '20']], books[1].asks), at=world.now)
        assert coordinator.urgent() and not tape.cancelled
        waiting = threading.Event()
        wait_next = coordinator.hub.wait_next
        def wait(seq, timeout):
            if seq == coordinator.hub.wake_seq:
                waiting.set()
            return wait_next(seq, timeout)
        halt = threading.Event()
        with (patch.object(coordinator.hub, 'wait_next', side_effect=wait), patch.object(coordinator, 'refresh'),
              patch.object(engine, 'step_maker', wraps=engine.step_maker) as stepper):
            worker = threading.Thread(target=coordinator.run, args=(SimpleNamespace(poll=lambda: []), True,
                                      lambda: tape.cancelled or halt.is_set()))
            worker.start()
            try:
                assert waiting.wait(2)
                inst = world.instruments[1]
                shard, _ = ws._index[inst.market.key]
                with engine._coordinator_lock:
                    wire.deliver(shard.active, wire.snapshot(inst, int(world.now*1000),
                                 [['100.31', '.01'], ['100.30', '.01']], books[1].asks), at=world.now)
                    if restored:
                        wire.deliver(shard.active, wire.snapshot(inst, int(world.now*1000),
                                     [['100.31', '.01'], ['100.30', '20']], books[1].asks), at=world.now)
                worker.join(1)
                assert not worker.is_alive() and tape.cancelled
                stepper.assert_any_call(urgent=True)
                assert world.store.get_pair(pair['id'])['cancel_reason'] == 'maker_adverse_book'
            finally:
                halt.set()
                coordinator.hub.notify('shutdown')
                worker.join(2)


def test_deep_withdrawal_during_balanced_position_tracking(desk, sim):
    world, tape = desk
    engine = world.engine
    eth = [replace(i, market=replace(i.market, raw_symbol='ETHUSDT'), spec=replace(i.spec, base='ETH'),
                   symbol=i.symbol.replace('BTC', 'ETH')) for i in world.instruments]
    with patch('time.time', side_effect=engine.clock):
        btc_books = world.market.books(world.instruments)
        ws = feed(engine, btc_books, tracking_legs=eth)
        maker = engine.ingest_ws(ws.bus.pop())
        assert maker['maker_phase'] == 'RESTING'
        position = sim.pair()
        position.update(base='ETH', instruments=[i.dump() for i in eth], next_track=world.now,
                        opened_at=world.now-301, funding_checked_at=world.now-300, last_good=[world.now]*2)
        world.store.pair(position)
        for order in sim.store.all_orders(pair_id=position['id']):
            world.store.save_order(dict(order, instrument=eth[order['leg']].dump()))
        for inst, book in zip(eth, position['last_books']):
            source = wire.feed_for(ws, inst)
            wire.deliver(source, wire.ack(source, source.wire.commands()[0]), at=world.now)
            wire.deliver(source, wire.snapshot(inst, int(world.now*1000), book['bids'],
                         [[str(dec(book['bids'][0][0])+dec('.01')), '20']]), at=world.now)
        coordinator = Phase3Coordinator(engine, world.store, {}, ())
        coordinator.ws, coordinator.hub = ws, ws.bus.hub
        times = {}
        save_tracking = engine.save_tracking_upnl
        def withdraw(tracked, books, now):
            assert tracked['id'] == position['id'] and engine.quantities(tracked) == [dec(1), dec(1)]
            assert all(book and book.received_at == world.now for book in books)
            inst = world.instruments[1]
            source = ws._index[inst.market.key][0].active
            times['withdraw'] = time.monotonic()
            wire.deliver(source, wire.snapshot(inst, int(now*1000), [['100.31', '.01'], ['100.30', '.01']],
                                               btc_books[1].asks), at=now)
            return save_tracking(tracked, books, now)
        def cancel(order):
            times['cancel'] = time.monotonic()
            tape.cancel(order)
        deadline = time.monotonic() + 2
        with (patch.object(coordinator, 'refresh'), patch.object(engine, 'save_tracking_upnl', side_effect=withdraw),
              patch.object(tape.venue, 'cancel', side_effect=cancel),
              patch.object(engine, '_phase3_funding', wraps=engine._phase3_funding) as cached,
              patch.object(engine, 'alert', wraps=engine.alert) as alerts,
              patch.object(engine, 'close_pair', wraps=engine.close_pair) as close,
              patch.object(world.market, 'current_funding', side_effect=AssertionError, create=True) as funding_http,
              patch.object(world.market, 'books', side_effect=AssertionError) as public_http):
            coordinator.run(SimpleNamespace(poll=lambda: []), True, lambda: tape.cancelled or time.monotonic() > deadline)
        public_http.assert_not_called()
        funding_http.assert_not_called()
        cached.assert_any_call(eth, cache_only=True)
        close.assert_not_called()
        assert 'funding_refresh_failed' not in [call.args[0] for call in alerts.call_args_list]
        tracked = world.store.get_pair(position['id'])
        assert tracked['state'] == 'OPEN' and tracked['funding_checked_at'] == world.now-300
        assert tape.cancelled and times['cancel'] - times['withdraw'] < .1
        assert world.store.get_pair(maker['id'])['cancel_reason'] == 'maker_adverse_book'


@pytest.mark.parametrize('mode', [1, 2, 3])
def test_shadow_dual_rest_books_send_concurrently(sim, mode):
    engine = sim.engine
    shadow = sim.trigger('rest-opening')
    engine.phase3_env = str(mode)
    coordinator = Phase3Coordinator(engine, sim.store, {'CROSSEX_PHASE3_MODE': str(mode)}, ())
    wires = {}
    both = threading.Barrier(2, timeout=.5)
    def public_send(url):
        ex = 'bitget' if 'bitget' in url else 'binance'
        wires[ex] = time.monotonic()
        both.wait()
        return depth(ex, engine.clock(), '102', '102.01') if ex == 'bitget' else depth(ex, engine.clock())
    limiter = Limiter(opening_book_reserve=True)
    market = MarketData(sim.store, clock=engine.clock, client=PublicClient(limiter, public_send))
    market.mapping = sim.market.mapping
    try:
        # Mode 1 uses REST even with subscriptions. Both uncovered legs of a
        # Mode 2/3 Shadow pair use the same opening queue.
        covered = market.mapping if mode == 1 else {}
        with (patch.object(engine, 'market', market),
              patch.object(coordinator, '_select', return_value=(covered, dict.fromkeys(covered))),
              patch.object(Prewarmer, 'start'), patch.object(WsBooks, 'start')):
            coordinator.refresh()
        assert engine.phase3_mode == mode
        # Occupy the ordinary quota on each venue, leaving the opening reserve.
        for ex in ('binance', 'bitget'):
            for _ in range(2):
                assert limiter.admit_send(ex)
                limiter.finish_send(ex)
        with patch.object(sim.market, 'opening_books', market.opening_books, create=True):
            pair = engine.ingest(shadow)
        assert pair and pair['state'] == 'OPEN', sim.skips()
        assert set(wires) == {'binance', 'bitget'} and abs(wires['binance'] - wires['bitget']) < .5
    finally:
        coordinator.stop()
        market.close()


def test_running_workers_publish_and_share_wire_budget(sim):
    engine = sim.engine
    legs = list(engine.market.mapping.values())
    calls = []
    def payload(url):
        ex = 'bitget' if 'bitget' in url else 'binance'
        calls.append((time.monotonic(), ex, url))
        at = time.time()
        stamp = int(at * 1000)
        if 'depth' in url or 'orderbook' in url:
            return depth(ex, at)
        if 'fundingInfo' in url:
            return []
        if 'premiumIndex' in url:
            return [dict(symbol='BTCUSDT', time=stamp, markPrice='100', lastFundingRate='0',
                         nextFundingTime=stamp+7200000)]
        if 'current-fund-rate' in url:
            return dict(code='00000', data=[dict(symbol='BTCUSDT', fundingRate='0', nextUpdate=stamp+7200000,
                                                 fundingRateInterval='8')])
        if 'openInterest' in url or 'open-interest' in url:
            return oi_payloads(legs, at)[int(ex == 'bitget')][0]
        if 'fundingRate?' in url or 'history-fund-rate' in url:
            rows = [dict(symbol='BTCUSDT', fundingTime=stamp - n*28800000, fundingRate='0') for n in range(5)]
            return dict(code='00000', data=rows) if ex == 'bitget' else rows
        raise AssertionError(url)
    def serve_public(handler):
        reply(handler, json.dumps(payload(handler.path)).encode())
    def transport(url):
        parts = urlsplit(url)
        conn = http.client.HTTPConnection(*public_server.server_address, timeout=3)
        try:
            conn.request('GET', '/' + parts.netloc + parts.path + '?' + parts.query)
            return json.loads(conn.getresponse().read())
        finally:
            conn.close()

    market = MarketData(sim.store, client=PublicClient(Limiter(opening_book_reserve=True), transport))
    market.mapping = engine.market.mapping
    private_api = LeverageHTTP()
    private_api.responses['/api/v4/crossex/fee'] = [dict(exchange_type='BINANCE', future_taker_fee='.0002',
                                                 future_maker_fee='0')]
    private_api.responses['/api/v3/account/all-fee-rate'] = [dict(symbol=legs[1].symbol, takerFeeRate='.0002',
                                                          makerFeeRate='0')]
    private_api.responses[GATE_LEVERAGE][GATE] = '3'
    private_api.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '3'
    accounts = Accounts(CrossEx(private_api), Bitget(private_api), risk_confirmed=True)
    coordinator = Phase3Coordinator(engine, sim.store, {}, ())
    manager = Management(sim.store._baseline_path)
    finish = threading.Event()
    def peer(n):
        def serve(sock):
            wire._upgrade(sock)
            cmd = json.loads(wire._client_frame(sock)[1])
            sock.sendall(wire._frame(1, wire.ack(SimpleNamespace(ex=legs[n].market.exchange), cmd)))
            sock.sendall(wire._frame(1, wire.snapshot(legs[n], int(time.time()*1000))))
            finish.wait(30)
        return serve
    with ExitStack() as cleanup:
        _, public_server, _ = cleanup.enter_context(loopback(serve_public))
        cleanup.callback(market.close)
        urls = {inst.market.exchange: cleanup.enter_context(wire._server(peer(n))) for n, inst in enumerate(legs)}
        cleanup.callback(finish.set)
        cleanup.enter_context(patch.object(engine, 'accounts', accounts))
        cleanup.enter_context(patch.object(engine, 'market', market))
        cleanup.enter_context(patch('tools.crossex_exec.__main__.WsBooks',
                                    side_effect=lambda *a, **kw: WsBooks(*a, **kw, urls=urls)))
        cleanup.callback(coordinator.stop)
        manager.write(('phase3-runtime',), dict(mode=3, expected_version=0))
        coordinator.refresh()
        warmer, ws = coordinator.warmer, coordinator.ws
        assert set(coordinator.markets) == set(market.mapping)
        assert all(t.is_alive() for t in warmer.threads) and ws._thread.is_alive()
        wire._await(lambda: ws.read_books(legs, time.time())[0])
        assert all(market.opening_books(legs))
        deadline = time.monotonic() + 24
        while time.monotonic() < deadline:
            try:
                rates = warmer.funding(legs, time.time())
                interests = warmer.interests(legs, time.time())
                break
            except ValueError:
                time.sleep(.05)
        else:
            pytest.fail(str([url for _, _, url in calls]))
        assert len(interests) == 2 and all(r['history_ok'] for r in rates)
        assert any(path == BG_SETTINGS for _, path, _ in private_api.calls)
        before = len(private_api.calls)
        accounts.check_instruments(legs, use_cached_settings=True, cache_only=True)
        assert len(private_api.calls) == before and not private_api.writes
        opening = [c for c in calls if 'depth' in c[2] or 'orderbook' in c[2]]
        assert len(opening) == 2 and opening[1][0] - opening[0][0] < .5
        background = [c for c in calls if c not in opening]
        for group, spacing in ((background, .8), ([c for c in background if c[1]=='binance'], 4/3),
                               ([c for c in background if c[1]=='bitget'], 4/3)):
            assert len(group) >= 2
            assert all(b[0] - a[0] >= spacing for a, b in zip(group, group[1:]))
        private, _, _ = cleanup.enter_context(loopback())
        coordinator.transports = (private,)
        private.warm_pool(write_slots=2, query_slots=1)
        lease, = try_reserve_batch([(private, 'write')])
        cleanup.callback(lease.release)
        idle = [slot for slots in private._idle.values() for slot in slots]
        assert len(idle) == 2
        manager.write(('phase3-runtime',), dict(mode=0, expected_version=1))
        coordinator.refresh()
        assert all(slot.conn.sock is None for slot in idle)
        assert private.pool_stats()['active_leases'] == 1 and lease.slot.conn.sock is not None
        assert private.request('POST', '/', group='write', lease=lease) == {}
        lease.release()
        assert private.pool_stats()['idle'] == {'write': 0, 'query': 0}
        assert not coordinator.ws and not coordinator.warmer
        assert market.client.limiter.opening_book_reserve
        wire._await(lambda: ws._thread is None and not any(t.is_alive() for t in warmer.threads))


@pytest.mark.parametrize('role,fault', [
    ('maker_open', 'cost'), ('hedge_open', 'cost'),
    ('maker_open', 'during_read'), ('hedge_open', 'during_read'),
    ('hedge_open', 'account_expiry'),
    ('maker_open', 'settlement'), ('hedge_open', 'settlement'),
    ('maker_open', 'stop'), ('hedge_open', 'stop'),
])
def test_post_sent_funding_withdraws_order(desk, role, fault):
    world, tape = desk
    engine = world.engine
    with patch('time.time', side_effect=engine.clock):
        ws = feed(engine, world.market.books(world.instruments))
        candidate = ws.bus.pop()
        if role == 'hedge_open':
            pair = engine.ingest_ws(candidate)
            tape.match(pair['fill']['quantity'])
            for _ in range(3):
                pair = step(world, pair)
                if pair['maker_phase'] == 'HEDGE_PENDING':
                    break
            assert pair['maker_phase'] == 'HEDGE_PENDING'
        before = len(world.sends)
        save_order = world.store.save_order
        seen = []
        read_books = ws.read_books
        account_read = engine.account_cache.read
        account_errors = []
        release_errors = []
        release_funding = engine._release_funding
        def funding(*args, **kwargs):
            try:
                return release_funding(*args, **kwargs)
            except AdmissionError as error:
                release_errors.append(error.reason)
                raise
        release_edge = maker.release_edge
        def price(*args):
            result = release_edge(*args)
            if fault == 'settlement' and seen:
                assert args[6][1]['next'] - world.now == 1800
                world.now += .01
            return result
        def read_account():
            try:
                return account_read()
            except ValueError as error:
                if seen:
                    account_errors.append(str(error))
                raise
        reads_after_sent = []
        def read(*args, **opts):
            result = read_books(*args, **opts)
            if seen and fault == 'during_read':
                reads_after_sent.append(True)
                publish_during_read(engine.prewarmer, world.now, 'history')
            return result
        def revoke(order, kind=None):
            save_order(order, kind)
            if order.get('role') == role and kind == 'SENT':
                assert not world.store.db.in_transaction
                seen.append(order['cid'])
                if fault == 'stop':
                    engine.risk = 'STOP'
                if fault == 'settlement':
                    engine.prewarmer.current[world.instruments[1].market.key]['next'] = world.now + 1800
                if fault == 'account_expiry':
                    assert world.now - engine.account_cache.at <= 10
                    world.now = engine.account_cache.at + 10.001
                    # Keep market data fresh so only the account certificate expires.
                    for i, book in zip(world.instruments, world.market.books(world.instruments)):
                        shard, _ = ws._index[i.market.key]
                        wire.deliver(shard.active, wire.snapshot(i, int(world.now*1000), book.bids, book.asks,
                                     u=102), at=world.now)
                if fault != 'cost':
                    return
                # Below the absolute blacklist but expensive enough to fail the original reservation.
                hot = engine.prewarmer
                hot.current[world.instruments[0].market.key]['rate'] = '.004'
                hot.current[world.instruments[0].market.key]['next'] = world.now + 1900
        with (patch.object(world.store, 'save_order', side_effect=revoke),
              patch.object(maker, 'release_edge', side_effect=price),
              patch.object(engine, '_release_funding', side_effect=funding),
              patch.object(ws, 'read_books', side_effect=read),
              patch.object(engine.account_cache, 'read', side_effect=read_account)):
            if role == 'hedge_open':
                engine.step_maker()
                assert world.store.get_pair(pair['id'])['maker_phase'] == 'REDUCING'
            else:
                pair = engine.ingest_ws(candidate)
                assert pair['state'] == 'SKIPPED' and tape.order is None
        row, = [o for o in world.store.all_orders() if o.get('role') == role]
        assert seen == [row['cid']] and row['state'] == 'UNSENT' and len(world.sends) == before
        assert row.get('sent_ms') is None
        if fault == 'during_read':
            assert reads_after_sent == [True]
        if fault == 'settlement':
            assert release_errors == ['funding_unknown_or_near']
        if fault == 'account_expiry':
            assert 'account_snapshot_stale' in account_errors and world.now - engine.account_cache.at > 10


def test_rest_maker_releases_with_ninety_second_funding(desk):
    world, tape = desk
    engine = world.engine
    market = MarketData(world.store, clock=engine.clock)
    captured = world.now - 90
    for inst in world.instruments:
        key = inst.market.key
        market._current_rates[key] = dict(rate='0', interval=28800, next=world.now+7200, captured_at=captured)
        series = tuple((dec(captured)-n*28800, dec(0)) for n in reversed(range(5)))
        market._publish_settlements(key, captured, world.now+7200, series)
    with ExitStack() as stack:
        stack.callback(market.close)
        market.mapping = world.market.mapping
        for name in ('books', 'open_interest_payloads', 'turnovers', 'cached_turnovers'):
            stack.enter_context(patch.object(market, name, getattr(world.market, name)))
        stack.enter_context(patch.object(market, 'opening_books', world.market.books))
        fetch = stack.enter_context(patch.object(market, 'funding', side_effect=AssertionError))
        stack.enter_context(patch.object(engine, 'market', market))
        engine.settings.update(dict(watch_window_seconds=12), source='admin_api')
        rows = market.phase3_funding(world.instruments, world.now, cache_only=True, current_ttl=180)
        engine._funding_review_cache.update((i.market.key, row) for i, row in zip(world.instruments, rows))
        assert engine.phase3_mode == 0 and engine.prewarmer is None
        world.open()
        pair, = world.store.pairs()
        assert pair['maker_phase'] == 'RESTING' and tape.order is not None
        assert all(row['captured_at'] == captured for row in pair['funding'])
        tape.match(pair['fill']['quantity'])
        for _ in range(4):
            pair = step(world, pair)
            if pair['maker_phase'] == 'SETTLING':
                break
        hedge, = [o for o in world.store.all_orders() if o.get('role') == 'hedge_open']
        assert dec(hedge['filled']) == dec(pair['fill']['quantity'])
        fetch.assert_not_called()


@pytest.mark.parametrize('mode,ttl', [(0, 180), (1, 60), (2, 60), (3, 60)])
def test_review_funding_cache_ttl(sim, mode, ttl):
    engine = sim.engine
    engine.phase3_mode = mode
    now = engine.clock()
    row = dict(history_ok=True, next=now+4000, captured_at=now-ttl+.01)
    assert engine._funding_cacheable(row, now)
    row['captured_at'] = now-ttl
    assert not engine._funding_cacheable(row, now)


def test_final_funding_rejects_future_capture(sim):
    engine = sim.engine
    legs = list(sim.market.mapping.values())
    engine.phase3_mode = 3
    hot = prime(engine, legs)
    rates = hot.funding(legs, engine.clock())
    hot.current[legs[1].market.key]['captured_at'] = engine.clock() + .01
    with pytest.raises(AdmissionError, match='^funding_unknown_or_near$'):
        engine._release_funding(dict(funding=rates), legs, engine.opening_limits, expected=rates)


@pytest.mark.parametrize('covered', [1, 2])
def test_settlement_forces_close_with_fresh_ws_depth(sim, covered):
    engine = sim.engine
    pair = sim.pair()
    legs = [Instrument.load(raw) for raw in pair['instruments']]
    now = engine.clock()
    books = sim.market.books(legs)
    ws = engine.ws_books = WsBooks(legs[:covered], shard_size=1)
    for inst, book in zip(legs[:covered], books):
        book.asks = [[str(dec(book.bids[0][0]) + dec('.01')), '10']]
        source = wire.feed_for(ws, inst)
        wire.deliver(source, wire.ack(source, source.wire.commands()[0]), at=now)
        wire.deliver(source, wire.snapshot(inst, int(now*1000), book.bids, book.asks), at=now)
    pair['funding'][0]['next'] = now + 299
    sim.store.pair(pair)
    def public(instruments):
        assert instruments == legs[covered:]
        return [books[legs.index(i)] for i in instruments]
    with patch.object(sim.market, 'books', side_effect=public) as rest:
        engine.track(pair, cache_only=True)
    assert rest.call_count == int(covered == 1)
    assert pair['exit_reason'] == 'funding_exit' and pair['state'] == 'CLOSED'


def test_sqlite_commit_precedes_last_ws_read(sim):
    sim.trigger()
    engine = sim.engine
    legs = list(sim.market.mapping.values())
    books = sim.market.books(legs)
    for book in books:
        book.asks = [[str(dec(book.bids[0][0]) + dec('.01')), '10']]
    with patch('time.time', side_effect=engine.clock):
        ws = feed(engine, books)
        trace = []
        approved = threading.Event()
        first_received = threading.Event()
        second_received = threading.Event()
        original = engine.executor.check_release
        read_books = ws.read_books
        def read(*args, **options):
            assert not sim.store.db.in_transaction
            trace.append('READ_WS')
            return read_books(*args, **options)
        def release(intents):
            # 用独立只读连接核验两笔 CID 的 SENT 行与 SENT 审计事件在进入 RELEASE / 最终 WS 读前已持久提交。
            with closing(sqlite3.connect(sim.store._baseline_path.as_uri() + '?mode=ro', uri=True)) as ro:
                for i in intents:
                    row = ro.execute('SELECT value FROM orders WHERE cid=?', (i['cid'],)).fetchone()
                    assert row is not None and json.loads(row[0])['state'] == 'SENT'
                    ev = ro.execute("SELECT 1 FROM events WHERE cid=? AND kind='SENT'", (i['cid'],)).fetchone()
                    assert ev is not None
            trace.append('RELEASE')
            with patch.object(ws, 'read_books', side_effect=read):
                original(intents)
            approved.set()

        def acknowledge(handler):
            body = json.loads(handler.body)
            if 'text' in body:
                first_received.set()
                assert second_received.wait(2)
            else:
                second_received.set()
            response = (dict(order_id='1', text=body['text']) if 'text' in body else
                        dict(code='00000', data=dict(orderId='1', clientOid=body['clientOid'])))
            reply(handler, json.dumps(response).encode())

        wire_send = transport._PooledConnection.send
        def send(conn, data):
            if data.startswith(b'POST '):
                assert approved.is_set()
                if conn.port == second_port:
                    assert first_received.wait(2)
                trace.append(('HTTP_WRITE', conn.port))
            return wire_send(conn, data)

        with ExitStack() as stack:
            ports = set()
            received = []
            for venue, adapter_type, name in zip(sim.venues, (CrossEx, Bitget), ('gate', 'bitget')):
                http, server, requests = stack.enter_context(loopback(acknowledge, venue=name))
                ports.add(server.server_port)
                if name == 'bitget':
                    second_port = server.server_port
                received.append(requests)
                place, fill = adapter_type(http).place, venue.place
                def place_and_fill(order, before_send, *, place=place, fill=fill):
                    place(order, before_send=before_send)
                    return fill(order, lambda: None)
                stack.enter_context(patch.object(venue, 'place', side_effect=place_and_fill))
            stack.enter_context(patch.object(transport._PooledConnection, 'send', send))
            stack.enter_context(patch.object(engine.executor, 'check_release', side_effect=release))
            save = sim.store.save_order
            def save_order(row, kind=None):
                with sim.store.lock:
                    save(row, kind)
                    if kind == 'ACK':
                        assert second_received.is_set() and not sim.store.db.in_transaction
                        trace.append('ACK_' + str(row['leg']))
            stack.enter_context(patch.object(sim.store, 'save_order', side_effect=save_order))
            sim.store.db.set_trace_callback(lambda sql: trace.append(' '.join(sql.split()).upper()))
            stack.callback(sim.store.db.set_trace_callback, None)
            pair = engine.ingest_ws(ws.bus.pop())
            assert all(len(requests) == 1 and requests[0][0] == 'POST' for requests in received)
        assert pair['state'] == 'OPEN'
        last = max(i for i, event in enumerate(trace) if event == 'READ_WS')
        rel_idx = trace.index('RELEASE')
        # 持久化 SENT 写入（INSERT+COMMIT）必在 RELEASE 与最终 WS 读之前完成（且已在上方由独立只读连接实证），
        # 同时按顺序状态机核验完整 SQL 序列：拒绝孤立的 PRAGMA QUERY_ONLY=OFF 及任何写语句/写 PRAGMA。
        assert any(isinstance(e, str) and e == 'COMMIT' for e in trace[:rel_idx])
        assert any(isinstance(e, str) and e.startswith('INSERT ') for e in trace[:rel_idx])
        def _assert_ro_sequence(events):
            qo_depth = 0
            tx_depth = 0
            for e in events:
                if not isinstance(e, str):
                    continue
                if e == 'PRAGMA QUERY_ONLY=ON':
                    assert qo_depth == 0 and tx_depth == 0, f'unexpected {e} (qo={qo_depth}, tx={tx_depth})'
                    qo_depth += 1
                elif e == 'BEGIN':
                    assert qo_depth > 0 and tx_depth == 0, f'unexpected {e} (qo={qo_depth}, tx={tx_depth})'
                    tx_depth += 1
                elif e == 'ROLLBACK':
                    assert tx_depth == 1, f'unexpected {e} (qo={qo_depth}, tx={tx_depth})'
                    tx_depth -= 1
                elif e == 'PRAGMA QUERY_ONLY=OFF':
                    assert qo_depth == 1 and tx_depth == 0, f'isolated/unmatched {e} (qo={qo_depth}, tx={tx_depth})'
                    qo_depth -= 1
                elif e in ('RELEASE', 'PRAGMA QUERY_ONLY', 'PRAGMA DATA_VERSION') or e.startswith('SELECT '):
                    continue
                else:
                    raise AssertionError(f'non-readonly SQL in release window: {e}')
            assert qo_depth == 0 and tx_depth == 0, f'unclosed read snapshot (qo={qo_depth}, tx={tx_depth})'
        _assert_ro_sequence(trace[rel_idx:last])
        writes = [i for i, event in enumerate(trace) if isinstance(event, tuple)]
        assert len(writes) == 2 and {trace[i][1] for i in writes} == ports and last < min(writes)
        _assert_ro_sequence(trace[last+1:max(writes)])
        assert all(trace.index('ACK_' + str(leg)) > max(writes) for leg in (0, 1))


def test_shadow_funding_rolls_window_without_refetching_history(sim):
    original = next(iter(sim.market.mapping.values()))
    leg = replace(original, market=replace(original.market, exchange='aster'))
    start = sim.engine.clock()
    clock = [start]
    rate = ['0']
    calls = []
    def payload(exchange, url):
        assert exchange == 'aster'
        calls.append(url)
        symbol = leg.market.raw_symbol
        if 'fundingRate?' in url:
            return [dict(symbol=symbol, fundingTime=int((start - n*28800)*1000),
                         fundingRate='.004' if n == 3 else '0') for n in range(5)]
        if 'fundingInfo?' in url:
            return [dict(symbol=symbol, fundingIntervalHours=8)]
        assert 'premiumIndex?' in url
        return dict(symbol=symbol, lastFundingRate=rate[0], nextFundingTime=int((start+7200)*1000))

    def batch(items, **options):
        return [parse(payload(ex, url)) for ex, url, parse in items]
    market = MarketData(sim.store, clock=lambda: clock[0])
    try:
        with patch.object(market, 'batch', side_effect=batch), patch.object(market, 'fetch', side_effect=payload):
            row, = market.phase3_funding([leg], start)
            assert row['history_ok'] and dec(row['max_abs_24h']) == dec('.004')
            clock[0] += 1
            row, = market.phase3_funding([leg], clock[0], cache_only=True)
            assert dec(row['max_abs_24h']) == 0 and len(calls) == 3
            clock[0] += 60
            rate[0] = '.003'
            row, = market.phase3_funding([leg], clock[0])
            assert dec(row['max_abs_24h']) == dec('.003') and row['history_captured_at'] == start
            assert len(calls) == 5 and sum('fundingRate?' in url for url in calls) == 1
    finally:
        market.close()


def test_ws_hot_review_avoids_mapping_blob_and_unchanged_baseline_write(sim):
    sim.trigger()
    engine = sim.engine
    legs = list(sim.market.mapping.values())
    engine.baseline.require('BTC', legs[0].market.exchange, legs[1].market.exchange)
    books = sim.market.books(legs)
    books[0].asks, books[1].bids, books[1].asks = [['101', '10']], [['100.01', '10']], [['100.02', '10']]
    with patch('time.time', side_effect=engine.clock):
        ws = feed(engine, books, mode=3)
        candidate = ws.bus.pop()
        assert candidate is not None
        with (patch.object(sim.store, 'meta', wraps=sim.store.meta) as meta_calls,
              patch.object(sim.store, 'save_baseline_state', wraps=sim.store.save_baseline_state) as save_calls):
            result = engine.ingest_ws(candidate)
    assert result is None
    assert engine.ws_counts['received'] == 1
    assert engine.ws_counts['review_rejected'] >= 1
    called_keys = [call.args[0] for call in meta_calls.call_args_list]
    assert 'mapping' not in called_keys
    assert 'market_tickers' not in called_keys
    assert save_calls.call_count == 0


def test_phase3_select_skips_unsupported_non_ascii_bases(sim):
    engine = sim.engine
    legs = list(sim.market.mapping.values())
    bad_base = '\u725b\u6765'
    for inst in legs:
        bad_market = replace(inst.market, raw_symbol=bad_base + 'USDT')
        bad_spec = replace(inst.spec, base=bad_base)
        bad_inst = replace(inst, market=bad_market, spec=bad_spec, symbol=bad_base + 'USDT')
        sim.market.mapping[bad_market.key] = bad_inst
    coordinator = Phase3Coordinator(engine, sim.store, {}, ())
    markets, classes = coordinator._select()
    assert markets
    assert all(inst.base == 'BTC' for inst in markets.values())
    assert all(bad_base not in key for key in markets)
    assert set(classes) == set(markets)


def test_prewarmer_prioritizes_missing_hot_history_over_periodic_oi(sim):
    legs = list(sim.market.mapping.values())
    hot = Prewarmer(sim.engine.market, sim.engine.accounts, legs)
    now = sim.engine.clock()
    for inst in legs:
        hot.current[inst.market.key] = dict(rate='0', next=now + 3600, interval=3600, captured_at=now)
        hot.oi[inst.market.key] = [{'openInterest': '1000'}]
    hot.prioritize(legs)
    ranks = dict(hot._jobs(now))
    for inst in legs:
        hist_job = (inst.market.exchange, 'history', inst.market.raw_symbol)
        assert ranks[hist_job] == 1
        oi_job = (inst.market.exchange, 'oi', inst.market.raw_symbol)
        if oi_job in ranks:
            assert ranks[hist_job] < ranks[oi_job]


def test_prewarmer_prioritizes_missing_and_expiring_hot_oi_ahead_of_cold_history(sim):
    legs = list(sim.market.mapping.values())
    hot_inst = next(i for i in legs if i.market.exchange in ('binance', 'bitget'))
    cold_inst = next(i for i in legs if i.market.key != hot_inst.market.key)
    prewarmer = Prewarmer(sim.engine.market, sim.engine.accounts, legs)
    now = sim.engine.clock()
    for inst in legs:
        prewarmer.current[inst.market.key] = dict(rate='0', next=now + 3600, interval=3600, captured_at=now)
    prewarmer.prioritize([hot_inst])
    # 缺失的热点 OI 应优于冷门币种历史资金费 (rank 1 < rank 2)。
    ranks = dict(prewarmer._jobs(now))
    hot_oi = (hot_inst.market.exchange, 'oi', hot_inst.market.raw_symbol)
    cold_hist = (cold_inst.market.exchange, 'history', cold_inst.market.raw_symbol)
    assert ranks[hot_oi] == 1
    assert ranks[cold_hist] == 2
    assert ranks[hot_oi] < ranks[cold_hist]
    # 新鲜热点 OI 降回 rank 3；过期 (>=240s) 热点 OI 重新升回 rank 1。
    prewarmer.oi[hot_inst.market.key] = [{'openInterest': '1000'}]
    prewarmer.oi_at[hot_inst.market.key] = now - 30
    assert dict(prewarmer._jobs(now))[hot_oi] == 3
    prewarmer.oi_at[hot_inst.market.key] = now - 245
    assert dict(prewarmer._jobs(now))[hot_oi] == 1
