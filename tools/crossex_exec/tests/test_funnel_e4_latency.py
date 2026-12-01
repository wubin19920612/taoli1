"""用内存行情和私有账户响应验证开仓预审的请求次序与缓存边界。"""
from collections import Counter
from itertools import count
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

import pytest

from tools.crossex_exec.accounts import Accounts, FeeSnapshot
from tools.crossex_exec.adapters import Bitget, CrossEx
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.market import MarketData
from tools.crossex_exec.storage import Store
from tools.fill_sim.core import dec
from tools.fill_sim.network import Limiter, PublicClient
from baseline_fixtures import seed_baseline
from round18_fixtures import OfflineAccountHTTP
from test_auto_leverage import BG_SETTINGS, events
from test_engine import oi_payloads, trigger
from test_exec import instrument, setUpModule, tearDownModule
from test_opening_book_latency import depth
from test_round2 import settings


BOOKS = Counter(['depth', 'merge-depth'])
FUNDING = Counter(['premiumIndex', 'fundingInfo', 'fundingRate', 'current-fund-rate', 'history-fund-rate'])
OI = Counter(['openInterest', 'premiumIndex', 'open-interest'])


class PublicFeed:
    def __init__(self):
        self.now = 1794355200.0
        self.calls = []
        self.legs = [instrument(), instrument('bitget')]
        self.sell_price = '100.8'
        self.delay = 0
        self.settlement = self.now + 10000
        self.oi_age = 0
        self.fail_oi = False
        self.bad_first_depth = False

    def clock(self):
        return self.now

    def __call__(self, url):
        path = urlsplit(url).path.rsplit('/', 1)[-1]
        self.calls.append(path)
        if path in BOOKS:
            if self.bad_first_depth and path == 'depth' and self.calls.count(path) == 1:
                return {}
            if path == 'depth':
                return depth('binance', self.now, '99.99', '100')
            return depth('bitget', self.now, self.sell_price, str(dec(self.sell_price) + dec('.01')))
        if path == 'fundingInfo':
            return []
        if path in ('fundingRate', 'history-fund-rate'):
            rows = [dict(symbol='BTCUSDT', fundingRate='0', fundingTime=int((self.now - n * 28800) * 1000))
                    for n in range(5)]
            return rows if path == 'fundingRate' else dict(code='00000', data=rows)
        if path == 'current-fund-rate':
            self.now += self.delay
            return dict(code='00000', data=[dict(symbol='BTCUSDT', fundingRate='0',
                        nextUpdate=int(self.settlement * 1000), fundingRateInterval='8')])
        if path == 'premiumIndex':
            return dict(symbol='BTCUSDT', lastFundingRate='0', nextFundingTime=int(self.settlement * 1000),
                        markPrice='100', time=int(self.now * 1000))
        if path == 'openInterest':
            return oi_payloads(self.legs, self.now)[0][0]
        if path == 'open-interest':
            if self.fail_oi:
                raise TimeoutError()
            return oi_payloads(self.legs, self.now - self.oi_age)[1][0]
        raise AssertionError(url)


@pytest.fixture
def rig():
    feed = PublicFeed()
    private = OfflineAccountHTTP()
    private.responses[BG_SETTINGS] = settings()
    accounts = Accounts(CrossEx(private), Bitget(private), risk_confirmed=True, clock=feed.clock)
    accounts.leverages[feed.legs[0].symbol] = '3'
    accounts.fee_snapshots = {i.market.key: FeeSnapshot('.0002', feed.now) for i in feed.legs}
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        with Store(tmp_path / 'exec.db') as store:
            # 独立推进限流器时钟，业务时钟只反映用例指定的行情年龄和依赖耗时。
            limiter = Limiter(clock=count(1).__next__, opening_book_reserve=True)
            market = MarketData(store, clock=feed.clock, client=PublicClient(limiter, feed))
            market.mapping = {i.market.key: i for i in feed.legs}
            engine = Engine(store, market, accounts, clock=feed.clock, stop_file=tmp_path / 'STOP',
                            config={'CROSSEX_RISK_SCOPE': 'dedicated_account'})
            try:
                snapshot = accounts.snapshot()
                engine.limits.initialize(snapshot)
                engine.risk = 'RUN'
                store.set_meta('mapping', {'at': feed.now})
                seed_baseline(store, feed.now)
                private.calls.clear()

                def ingest(identity):
                    engine.last_reconcile = feed.now
                    engine.account_cache.publish(snapshot)
                    engine.baseline.record({ex: {'BTC': '100'} for ex in ('binance', 'bitget', 'bybit')}, ('BTC',))
                    store.set_meta('market_tickers', {k: dict(at=feed.now, mid='100', volume='5000000') for k in market.mapping})
                    return engine.ingest(dict(trigger(identity), opened_at=feed.now))

                yield engine, feed, private, ingest
            finally:
                engine.close()
                market.close()


def assert_shadow(engine, pair):
    assert pair is not None, events(engine, 'SKIP')
    assert engine.store.get_pair(pair['id'])['state'] == 'SHADOW'


def test_hot_trigger_only_fetches_depth(rig):
    engine, feed, private, ingest = rig
    assert_shadow(engine, ingest('cold'))
    assert Counter(feed.calls) == BOOKS + FUNDING + OI
    feed.now += 20
    feed.calls.clear()
    assert_shadow(engine, ingest('hot'))
    assert Counter(feed.calls) == BOOKS
    assert [c[1] for c in private.calls if c[0] == 'GET'] == [BG_SETTINGS]


@pytest.mark.parametrize('price', ['100.1', '100.25'])
def test_cold_spread_upper_bounds_skip_before_dependencies(rig, price):
    engine, feed, _, ingest = rig
    # 双腿往返费用为 8 bps；25 bps 仅因半收敛目标净收益不足而淘汰。
    feed.sell_price = price
    assert ingest('dead') is None
    assert events(engine, 'SKIP')[-1]['reason'] == 'review_rejected'
    assert Counter(feed.calls) == BOOKS


@pytest.mark.parametrize(('delay', 'retry'), [(0.3, False), (1.2, True)])
def test_cold_spike_reuses_or_retries_first_book_attempt(rig, delay, retry):
    engine, feed, _, ingest = rig
    feed.delay = delay
    assert_shadow(engine, ingest('spike'))
    assert Counter(feed.calls[:2]) == BOOKS
    assert Counter(feed.calls) == FUNDING + OI + BOOKS + (BOOKS if retry else Counter())
    retries = events(engine, 'BOOK_RETRY')
    assert len(retries) == int(retry)
    if retry:
        timing = retries[0]['book_timing']
        assert timing['attempt'] == 0 and timing['checkpoint'] == 'after_fetch'
        assert [leg['receipt_age_ms'] for leg in timing['legs']] == [1200, 1200]
        assert Counter(feed.calls[-2:]) == BOOKS


def test_bound_uses_common_units_once(rig):
    engine, feed, _, _ = rig
    # 模拟卖腿按千枚报价。重复归一会把 80 bps 的尖刺误判为负价差。
    feed.legs[1].quantity_multiplier = '1000'
    feed.sell_price = '100800'
    config = engine.settings.read()['values']
    books, _, _, _ = engine._prefetch_review_books(
        feed.legs, ['.0002'] * 2, {'baseline_bps': '0'}, config, engine.opening_limits.restricted(config))
    assert dec(books[1].bids[0][0]) == dec('100.8')
    assert Counter(feed.calls) == BOOKS


def test_missing_prefetched_leg_preserves_retry_diagnostics(rig):
    engine, feed, _, ingest = rig
    feed.bad_first_depth = True
    assert_shadow(engine, ingest('recover'))
    timing = events(engine, 'BOOK_RETRY')[0]['book_timing']
    assert [leg['fetched'] for leg in timing['legs']] == [False, True]
    assert Counter(feed.calls) == BOOKS + FUNDING + OI + BOOKS


def test_expiration_refreshes_only_the_due_dependency(rig):
    engine, feed, _, ingest = rig
    assert_shadow(engine, ingest('cold'))
    for delta, identity, expected in [(120, 'oi-expired', OI), (60, 'funding-expired', FUNDING)]:
        feed.now += delta
        feed.calls.clear()
        assert_shadow(engine, ingest(identity))
        assert Counter(feed.calls) == BOOKS + expected


def test_near_settlement_refetches_funding_inside_ttl(rig):
    engine, feed, _, ingest = rig
    feed.settlement = feed.now + 1860
    assert_shadow(engine, ingest('at-margin'))
    feed.now += 1
    feed.calls.clear()
    feed.settlement = feed.now + 10000
    assert_shadow(engine, ingest('inside-margin'))
    assert Counter(feed.calls) == BOOKS + FUNDING - Counter(['fundingInfo'])


def test_stale_exchange_oi_remaps_failure_to_original_leg(rig):
    engine, feed, _, ingest = rig
    feed.oi_age = 299
    assert_shadow(engine, ingest('old-bucket'))
    feed.now += 2
    feed.calls.clear()
    feed.fail_oi = True
    assert ingest('failed-refresh') is None
    failure = events(engine, 'SKIP')[-1]
    assert failure['reason'] == 'oi_missing'
    assert [row['leg'] for row in failure['oi_failures']] == [1]
    assert Counter(feed.calls) == BOOKS + Counter(['open-interest'])


def test_shadow_settings_ttl_and_isolated_response(rig):
    engine, feed, private, ingest = rig
    assert_shadow(engine, ingest('crossed'))
    private.responses[BG_SETTINGS]['symbolConfigList'][0]['marginMode'] = 'isolated'
    feed.now += 59
    assert_shadow(engine, ingest('cached-crossed'))
    feed.now += 1
    assert ingest('isolated') is None
    assert events(engine, 'SKIP')[-1]['reason'] == 'leverage_set_skipped'
    assert [c[1] for c in private.calls] == [BG_SETTINGS] * 2


def test_cached_settings_still_reject_isolated_symbol(rig):
    engine, _, private, ingest = rig
    row = private.responses[BG_SETTINGS]['symbolConfigList'][0]
    row['marginMode'] = 'isolated'
    # 另一合约的读取可以缓存整份账户配置，目标合约仍须逐项校验。
    engine.accounts._bitget_leverage('OTHERUSDT', allow_missing=True)
    assert ingest('cached-isolated') is None
    assert events(engine, 'SKIP')[-1]['reason'] == 'leverage_set_skipped'
    assert [c[1] for c in private.calls] == [BG_SETTINGS]


@pytest.mark.parametrize(('live', 'executor_live'), [(True, True), (False, True), (True, False)])
def test_live_flags_always_read_settings(rig, live, executor_live):
    engine, feed, private, ingest = rig
    engine.live, engine.executor.live = live, executor_live
    feed.sell_price = '100.1'
    assert ingest('live-crossed') is None
    assert events(engine, 'SKIP')[-1]['reason'] == 'review_rejected'
    private.responses[BG_SETTINGS]['symbolConfigList'][0]['marginMode'] = 'isolated'
    assert ingest('live-isolated') is None
    assert events(engine, 'SKIP')[-1]['reason'] == 'leverage_set_skipped'
    assert [c[1] for c in private.calls] == [BG_SETTINGS] * 2
