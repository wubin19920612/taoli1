"""P1b offline admission and loopback HTTP regression tests."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
import threading
import time
from unittest.mock import Mock

import pytest

from tools.crossex_exec.api import APIService
from tools.crossex_exec.api_data import position, trade
from tools.crossex_exec.manual_open import ManualOpenService
from tools.crossex_exec.quote_worker import ManualQuoteWorker, QuoteCache
from tools.crossex_exec.storage import Store
from test_exec import instrument


KEY = 'a'*32
REF = 'binance|future|BTCUSDT/bitget|future|BTCUSDT'
ROOT = 'manual-open/'
DRAFT = dict(client_request_id=KEY, pair_ref=REF, catalog_revision='rev', entry_mode='taker_taker',
             size=dict(kind='notional_usdt', value='50'), max_slippage_bps='5',
             min_net_spread_bps='10', reason='offline test')


@pytest.fixture
def service(tmp_path):
    config = dict(CROSSEX_EXEC_API_TOKEN='reader-123', CROSSEX_EXEC_ADMIN_TOKEN='writer-456',
                  CROSSEX_MANUAL_OPEN_ENABLED='1', CROSSEX_MANUAL_OPEN_MODE='shadow',
                  CROSSEX_DEPLOY_MAX_OPEN_PAIRS='2', CROSSEX_STOP_FILE=str(tmp_path/'STOP'))
    path = tmp_path/'test.db'
    with Store(path) as store:
        store.event('RECONCILE', dict(risk='RUN'))
    worker = ManualQuoteWorker(QuoteCache(), lambda payload: dict(
        quote_hash='f'*64, preview=dict(common_qty='1'), plan=dict(pair_ref=REF), required_acks=['oi_missing']))
    hub = Mock()
    manual = ManualOpenService(path, config, quote_worker=worker, wake_hub=hub,
        catalog_provider=lambda store, query: dict(catalog_revision='rev', items=[
            dict(pair_ref=REF, canonical_base='BTC')]))
    api = APIService(config, path, None, wake_hub=hub, manual_open_service=manual)
    api.bind = [('127.0.0.1', 0)]
    api.start()
    try:
        assert api.ready.wait(2) and api.addresses
        yield api
    finally:
        api.close()
        worker.stop()


def call(api, path, body=None, admin=None):
    headers = {'X-Api-Token': 'writer-456' if (body is not None if admin is None else admin) else 'reader-123'}
    if body is not None:
        headers.update({'Content-Type': 'application/json', 'Idempotency-Key': body.get('client_request_id', ''),
                        'X-Live-Exec-Actor-Hash': 'actor', 'X-Live-Exec-Session-Hash': 'session'})
    conn = HTTPConnection(*api.addresses[0], timeout=3)
    try:
        conn.request('GET' if body is None else 'POST', '/api/v1/'+path,
                     None if body is None else json.dumps(body), headers)
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


def ready(api):
    status, row = call(api, ROOT+'preflight', DRAFT)
    assert status == 202, row
    for _ in range(100):
        status, quote = call(api, ROOT+'requests/'+KEY)
        assert status == 200 and 'preflight_token' not in quote
        if quote['state'] == 'READY':
            break
        time.sleep(.01)
    assert quote['state'] == 'READY'
    return dict(client_request_id=KEY, confirm=True, preflight_token=row['preflight_token'],
                quote_hash=quote['preview']['quote_hash'], acks=dict(oi_missing=True))


@pytest.mark.parametrize('slot', ['manual_read_slot', 'admin_write_slot'])
def test_isolation(service, slot):
    def summary(_):
        start = time.perf_counter()
        assert call(service, 'summary')[0] == 200
        assert time.perf_counter()-start < .05
    with getattr(service, slot), ThreadPoolExecutor(3) as pool:
        list(pool.map(summary, range(6)))


def test_concurrent_slow_monitor_reads_do_not_503_or_starve_manual(service):
    orig = service.view.get
    def slow_get(endpoint, query):
        time.sleep(.08)
        return orig(endpoint, query)
    service.view.get = slow_get
    with ThreadPoolExecutor(7) as pool:
        mon = [pool.submit(call, service, ep) for ep in ('summary', 'positions', 'trades', 'stats', 'summary', 'positions')]
        man = pool.submit(call, service, ROOT + 'candidates?q=btc')
        assert man.result()[0] == 200
        assert [f.result()[0] for f in mon] == [200] * 6


def test_slow_catalog_slot_does_not_block_monitor_or_manual(service):
    with service.catalog_read_slot:
        start = time.perf_counter()
        assert call(service, 'summary')[0] == 200
        assert call(service, 'positions')[0] == 200
        assert call(service, ROOT + 'candidates?q=btc')[0] == 200
        assert time.perf_counter() - start < .25


def test_admission(service):
    status, data = call(service, ROOT+'candidates?q=btc')
    assert status == 200 and data['items'][0]['pair_ref'] == REF
    assert isinstance(data['caps']['effective_total_cap_usd'], str)
    assert call(service, ROOT+'preflight', DRAFT, False)[0] == 403
    assert call(service, ROOT+'requests/'+KEY)[0] == 404
    body = ready(service)
    submit = lambda b: call(service, ROOT+'requests', b)
    assert submit({k:v for k,v in body.items() if k != 'preflight_token'})[0] == 403
    assert submit(dict(body, preflight_token='wrong'))[0] == 403
    assert submit(dict(body, acks={})) == (409, dict(error='ack_required'))
    status, row = submit(body)
    assert status == 202 and row['state'] == 'ACCEPTED'
    assert submit(body)[0] == 200
    assert submit(dict(body, quote_hash='bad')) == (409, dict(error='idempotency_conflict'))
    assert submit(dict(body, client_request_id='b'*32)) == (409, dict(error='preflight_consumed'))
    manual = service.manual_open_service
    manual.config['CROSSEX_MANUAL_OPEN_ENABLED'] = '0'
    assert call(service, ROOT+'preflight', DRAFT) == (409, dict(error='manual_open_disabled'))
    service.manual_open_service = ManualOpenService(manual.path, manual.config)
    assert submit(body)[1]['pair_id'] == row['pair_id']
    assert call(service, ROOT+'requests/'+KEY)[1]['state'] == 'ACCEPTED'
    manual.wake_hub.notify.assert_called_once_with('manual_open')


def test_concurrent(service):
    body = ready(service)
    manual = service.manual_open_service
    barrier = threading.Barrier(100)

    def accept(_):
        barrier.wait(timeout=5)
        return manual.accept_request(body, idempotency_key=KEY, actor_scope_hash='actor',
                                     session_binding_hash='session')
    with ThreadPoolExecutor(100) as pool:
        results = list(pool.map(accept, range(100)))
    assert sorted(code for code, _ in results) == [200]*99 + [202]
    with Store(manual.path) as store:
        rows = store.db.execute('SELECT pair_id,reason FROM manual_open_requests').fetchall()
        assert len(rows) == 1 and rows[0]['reason'] == DRAFT['reason']
        assert {r['pair_id'] for _, r in results} == {rows[0]['pair_id']}
        assert store.db.execute("SELECT count(*) FROM events WHERE kind='MANUAL_OPEN_ACCEPTED'").fetchone()[0] == 1


def test_pause_and_projections(service):
    def opening(action, expected):
        return call(service, 'opening/'+action, dict(expected_paused=expected))
    assert opening('auto-pause', False) == (200, dict(auto_opening_paused=True))
    assert not service.view.stop_file.exists()
    assert opening('auto-pause', False)[0] == 409
    data = call(service, 'summary')[1]
    assert data['auto_opening_paused'] and not data['opening_paused']
    assert data['caps']['max_pairs'] == 2 and data['manual_open_mode'] == 'shadow'
    assert opening('auto-resume', True)[0] == 200
    assert opening('pause', False)[0] == 200
    assert opening('resume', True)[0] == 200
    with Store(service.view.path) as store:
        assert store.meta('pause_epoch') == 4
    pair = dict(id='p', state='OPEN', origin='manual', exit_profile='manual_v1', opened_at=10,
                instruments=[instrument().dump(), instrument('bitget').dump()], remaining=['1','1'])
    assert position(pair, [], 20)['max_hold_at'] is None
    assert trade(pair, [])['origin'] == 'manual'
