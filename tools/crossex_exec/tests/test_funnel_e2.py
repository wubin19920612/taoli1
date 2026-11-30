"""执行漏斗 E2：Gate/Bybit OI 双源容错、并发资金费与实例缓存、费率按需刷新隔离单测。"""
from dataclasses import replace
from pathlib import Path
import tempfile
from unittest.mock import Mock, patch

import pytest

from tools.crossex_exec.accounts import Accounts, FeeSnapshot
from tools.crossex_exec.market import MarketData, history_url, value_open_interests
from tools.crossex_exec.open_interest import OIStaleError, bybit_ticker_oi_url, oi_urls, parse_oi
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.storage import Store
from tools.fill_sim.core import Book, Market, Spec, dec
from tools.fill_sim.funding import funding_urls
from tools.fill_sim.network import Limiter, PublicClient
from test_exec import instrument, setUpModule, tearDownModule  # noqa: F401


def _make_instrument(exchange, base='BTC'):
    raw = (f'{base}_USDT' if exchange == 'gate'
           else f'{base}-USDT-SWAP' if exchange == 'okx'
           else f'{base}USDT')
    symbol = (raw if exchange == 'bitget'
              else f'{exchange.upper()}_FUTURE_{base}_USDT')
    return Instrument(
        Market(exchange, 'future', raw),
        Spec(base, 'USDT', '1', '.001', '.001', '5'),
        symbol,
        '.01',
        category='crypto',
    )


def test_gate_oi_allows_mark_deviation_and_records_bps_while_keeping_hard_checks():
    """验证 Gate OI 移除 1% 标记价偏离误杀，同时保留全部单位、身份与新鲜度硬校验。"""
    market = Market('gate', 'future', 'ETH_USDT')
    ticker = dict(contract='ETH_USDT', total_size='500', quanto_multiplier='0.01', mark_price='2060')
    row = parse_oi(market, [[ticker]], '2000', 1000, contract_size='0.01', received_at=999.0)
    assert row['unit_verified'] is True
    assert dec(row['usd']) == dec('500') * dec('0.01') * dec('2060')
    assert row['evidence']['mark_vs_mid_bps'] == '300.00'

    no_mid = parse_oi(market, [[ticker]], None, 1000, contract_size='0.01', received_at=999.0)
    assert no_mid['unit_verified'] is True
    assert 'mark_vs_mid_bps' not in no_mid['evidence']

    # 其余硬校验必须继续严格拒绝
    with pytest.raises(ValueError, match='^oi_ambiguous$'):
        parse_oi(market, [[ticker, ticker]], '2000', 1000, contract_size='0.01', received_at=999.0)
    with pytest.raises(ValueError, match='^oi_identity_mismatch$'):
        parse_oi(market, [[dict(ticker, contract='BTC_USDT')]], '2000', 1000, contract_size='0.01', received_at=999.0)
    for bad in (dict(total_size='-1'), dict(quanto_multiplier='0'), dict(mark_price='0')):
        with pytest.raises(ValueError, match='^oi_unit_unverified$'):
            parse_oi(market, [[dict(ticker, **bad)]], '2000', 1000, contract_size='0.01', received_at=999.0)
    with pytest.raises(ValueError, match='^oi_unit_unverified$'):
        parse_oi(market, [[ticker]], '2000', 1000, contract_size='0.1', received_at=999.0)
    with pytest.raises(ValueError, match='^oi_missing$'):
        parse_oi(market, [[ticker]], '2000', 1000, contract_size='0.01', received_at=None)
    with pytest.raises(OIStaleError):
        parse_oi(market, [[ticker]], '2000', 1300.1, contract_size='0.01', received_at=999.0)


def test_bybit_oi_urls_unchanged_and_parse_oi_supports_both_primary_and_ticker_fallback():
    """验证 oi_urls('bybit') 保持单 URL 不变，且 parse_oi 兼容 5m 主源与 V5 linear tickers 回退源。"""
    market = Market('bybit', 'future', 'BTCUSDT')
    primary_urls = oi_urls(market)
    assert primary_urls == [
        'https://api.bybit.com/v5/market/open-interest?category=linear&symbol=BTCUSDT&intervalTime=5min&limit=1'
    ]
    ticker_url = bybit_ticker_oi_url(market)
    assert ticker_url == 'https://api.bybit.com/v5/market/tickers?category=linear&symbol=BTCUSDT'

    # 1. 主源 5min open-interest
    primary = {
        'retCode': 0,
        'result': {
            'category': 'linear',
            'symbol': 'BTCUSDT',
            'list': [{'openInterest': '12.5', 'timestamp': '1000000'}],
        },
    }
    row_primary = parse_oi(market, [primary], '100', 1050)
    assert dec(row_primary['usd']) == dec('1250')
    assert row_primary['at'] == 1000.0
    assert row_primary['unit'] == 'base_both_sides'
    assert row_primary['source'] == primary_urls[0]
    assert 'fallback' not in row_primary['evidence']

    # 2. 回退源 V5 linear tickers（取 min(server_at, recv_at) 保守时间）
    fallback = {
        'retCode': 0,
        'result': {
            'category': 'linear',
            'list': [{'symbol': 'BTCUSDT', 'openInterest': '15'}],
        },
        'time': 1020000,
    }
    row_fb = parse_oi(market, [fallback], '100', 1050, received_at=1018.5)
    assert dec(row_fb['usd']) == dec('1500')
    assert row_fb['at'] == 1018.5
    assert row_fb['unit'] == 'base_both_sides'
    assert row_fb['source'] == ticker_url
    assert row_fb['evidence'] == dict(quantity='15', price='100', quote='USDT', fallback='tickers')

    # server_at 更早时取 server_at
    row_fb_server_older = parse_oi(market, [fallback], '100', 1050, received_at=1025.0)
    assert row_fb_server_older['at'] == 1020.0

    # 时钟偏斜 > 90s 抛 OIStaleError
    with pytest.raises(OIStaleError, match='^oi_missing$'):
        parse_oi(market, [fallback], '100', 1050, received_at=1110.1)

    # 缺少 received_at 或顶层 time 拒绝
    with pytest.raises(ValueError, match='^oi_missing$'):
        parse_oi(market, [fallback], '100', 1050, received_at=None)
    with pytest.raises(ValueError, match='^oi_missing$'):
        parse_oi(market, [dict(fallback, time=None)], '100', 1050, received_at=1020.0)

    # 负数或非法 openInterest、混入 timestamp 或错误品种拒绝
    bad_neg = {'retCode': 0, 'result': {'category': 'linear', 'list': [{'symbol': 'BTCUSDT', 'openInterest': '-1'}]}, 'time': 1020000}
    with pytest.raises(ValueError, match='^oi_unit_unverified$'):
        parse_oi(market, [bad_neg], '100', 1050, received_at=1020.0)
    bad_hybrid = {'retCode': 0, 'result': {'category': 'linear', 'list': [{'symbol': 'BTCUSDT', 'openInterest': '1', 'timestamp': '1020000'}]}, 'time': 1020000}
    with pytest.raises(ValueError, match='^oi_identity_mismatch$'):
        parse_oi(market, [bad_hybrid], '100', 1050, received_at=1020.0)
    with pytest.raises(OIStaleError, match='^oi_missing$'):
        parse_oi(market, [fallback], '100', 1318.6, received_at=1018.5)


def test_bybit_stale_5m_bucket_falls_back_to_tickers_and_revalues_locally():
    """验证 Bybit 5m 换桶刚超 300s 时自动回退 tickers，且重估价复用同一接收时刻零网络请求。"""
    now = [2000.0]
    bybit_leg = _make_instrument('bybit', 'BTC')
    bitget_leg = _make_instrument('bitget', 'BTC')
    legs = [bybit_leg, bitget_leg]

    stale_5m = {
        'retCode': 0,
        'result': {
            'category': 'linear',
            'symbol': 'BTCUSDT',
            'list': [{'openInterest': '20', 'timestamp': str(int((now[0] - 301.2) * 1000))}],
        },
    }
    fresh_ticker = {
        'retCode': 0,
        'result': {
            'category': 'linear',
            'list': [{'symbol': 'BTCUSDT', 'openInterest': '30'}],
        },
        'time': int(now[0] * 1000),
    }
    bitget_oi = {
        'code': '00000',
        'data': {'openInterestList': [{'symbol': 'BTCUSDT', 'size': '40'}], 'ts': str(int(now[0] * 1000))},
    }

    primary_url = oi_urls(bybit_leg.market)[0]
    fallback_url = bybit_ticker_oi_url(bybit_leg.market)
    bitget_url = oi_urls(bitget_leg.market)[0]
    calls = []

    def transport(url):
        calls.append(url)
        if url == primary_url:
            return stale_5m
        if url == fallback_url:
            now[0] = 2000.25
            return fresh_ticker
        if url == bitget_url:
            return bitget_oi
        raise KeyError(url)

    with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp) / 'exec.db') as store:
        clock = lambda: now[0]
        market = MarketData(store, clock=clock, client=PublicClient(Limiter(clock=clock), transport))
        try:
            failures = []
            payloads = market.open_interest_payloads(legs, failures=failures)
            assert failures == []
            assert calls.count(primary_url) == 1
            assert calls.count(fallback_url) == 1
            assert calls.count(bitget_url) == 1
            # 回退腿保存 (ticker_data, received_at) 元组
            assert payloads[0] == [(fresh_ticker, 2000.25)]

            # 时间推进后本地重估价：零网络调用，且保留原始时间戳 2000.0（min(2000.0, 2000.25)）
            now[0] = 2010.0
            books = [
                Book([['100', '5']], [['102', '5']], 2010.0),
                Book([['101', '5']], [['103', '5']], 2010.0),
            ]
            before_calls = len(calls)
            valued = value_open_interests(legs, books, payloads, now[0], failures=failures)
            assert len(calls) == before_calls
            assert failures == []
            assert dec(valued[0]['usd']) == dec('30') * dec('101')
            assert valued[0]['at'] == 2000.0
            assert valued[0]['source'] == fallback_url
            assert valued[0]['evidence']['fallback'] == 'tickers'
            assert dec(valued[1]['usd']) == dec('40') * dec('102')
        finally:
            market.close()


def test_bybit_fallback_failure_modes_report_accurate_diagnostics():
    """验证 Bybit 回退请求超时、网络失败、仍过期或格式非法时均按原诊断结构记录失败。"""
    now = 2000.0
    bybit_leg = _make_instrument('bybit', 'BTC')
    bitget_leg = _make_instrument('bitget', 'BTC')
    legs = [bybit_leg, bitget_leg]
    primary_url = oi_urls(bybit_leg.market)[0]
    fallback_url = bybit_ticker_oi_url(bybit_leg.market)
    bitget_url = oi_urls(bitget_leg.market)[0]

    stale_5m = {
        'retCode': 0,
        'result': {'category': 'linear', 'symbol': 'BTCUSDT', 'list': [{'openInterest': '20', 'timestamp': str(int((now - 305) * 1000))}]},
    }
    bitget_oi = {
        'code': '00000',
        'data': {'openInterestList': [{'symbol': 'BTCUSDT', 'size': '40'}], 'ts': str(int(now * 1000))},
    }
    stale_ticker = {
        'retCode': 0,
        'result': {'category': 'linear', 'list': [{'symbol': 'BTCUSDT', 'openInterest': '20'}]},
        'time': int((now - 100) * 1000),
    }
    invalid_ticker = {
        'retCode': 0,
        'result': {'category': 'linear', 'list': [{'symbol': 'BTCUSDT', 'openInterest': '-5'}]},
        'time': int(now * 1000),
    }

    cases = [
        (TimeoutError('wire timeout'), 'timeout'),
        (OSError('connection reset'), 'request_failed'),
        (stale_ticker, 'stale'),
        (invalid_ticker, 'parse_invalid'),
    ]
    with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp) / 'exec.db') as store:
        for fb_outcome, expected_kind in cases:
            def transport(url, outcome=fb_outcome):
                if url == primary_url:
                    return stale_5m
                if url == bitget_url:
                    return bitget_oi
                if url == fallback_url:
                    if isinstance(outcome, Exception):
                        raise outcome
                    return outcome
                raise KeyError(url)

            market = MarketData(store, clock=lambda: now, client=PublicClient(Limiter(clock=lambda: now), transport))
            try:
                failures = []
                payloads = market.open_interest_payloads(legs, failures=failures)
                assert payloads == [[], [bitget_oi]]
                assert len(failures) == 1
                assert failures[0]['leg'] == 0
                assert failures[0]['exchange'] == 'bybit'
                assert failures[0]['stage'] == 'payload'
                assert failures[0]['kind'] == expected_kind
            finally:
                market.close()


def test_funding_and_current_funding_single_batch_and_binance_info_cache_isolation():
    """验证双腿 funding / current_funding 单批并发执行，且 Binance fundingInfo 具备 60s 实例级缓存与校验。"""
    now = [100000.0]
    binance_leg = _make_instrument('binance', 'BTC')
    bitget_leg = _make_instrument('bitget', 'BTC')
    legs = [binance_leg, bitget_leg]

    b_urls = funding_urls(binance_leg.market)
    bg_urls = funding_urls(bitget_leg.market)

    def make_responses(ts):
        b_hist = [
            dict(symbol='BTCUSDT', fundingTime=str(int((ts - 100000) * 1000)), fundingRate='0.0001'),
            dict(symbol='BTCUSDT', fundingTime=str(int((ts - 71200) * 1000)), fundingRate='0.0001'),
            dict(symbol='BTCUSDT', fundingTime=str(int((ts - 42400) * 1000)), fundingRate='-0.0002'),
            dict(symbol='BTCUSDT', fundingTime=str(int((ts - 13600) * 1000)), fundingRate='0.0001'),
        ]
        bg_hist = {
            'code': '00000',
            'data': [
                dict(symbol='BTCUSDT', fundingTime=str(int((ts - 100000) * 1000)), fundingRate='0.0001'),
                dict(symbol='BTCUSDT', fundingTime=str(int((ts - 71200) * 1000)), fundingRate='0.0001'),
                dict(symbol='BTCUSDT', fundingTime=str(int((ts - 42400) * 1000)), fundingRate='0.0003'),
                dict(symbol='BTCUSDT', fundingTime=str(int((ts - 13600) * 1000)), fundingRate='0.0001'),
            ],
        }
        return {
            b_urls[0]: dict(symbol='BTCUSDT', lastFundingRate='0.0001', nextFundingTime=int((ts + 15200) * 1000), time=int(ts * 1000)),
            b_urls[1]: [dict(symbol='BTCUSDT', fundingIntervalHours=8)],
            history_url(binance_leg.market, ts): b_hist,
            bg_urls[0]: {'code': '00000', 'requestTime': int(ts * 1000), 'data': [
                dict(symbol='BTCUSDT', fundingRate='0.0002', nextUpdate=str(int((ts + 15200) * 1000)), fundingRateInterval='8')
            ]},
            history_url(bitget_leg.market, ts): bg_hist,
        }

    with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp) / 'exec.db') as store:
        requested = []

        def transport(url):
            requested.append(url)
            return make_responses(now[0])[url]

        clock = lambda: now[0]
        market = MarketData(store, clock=clock, client=PublicClient(Limiter(), transport))
        other_market = MarketData(store, clock=clock, client=PublicClient(Limiter(), transport))
        try:
            assert market.funding([]) == []
            assert market.current_funding([]) == []

            # 首次 funding：冷缓存，单次 batch 并发拉取 5 个 URL
            with patch.object(market, 'batch', wraps=market.batch) as batch_spy:
                rows = market.funding(legs)
                assert batch_spy.call_count == 1
                assert len(batch_spy.call_args.args[0]) == 5
            assert len(rows) == 2
            assert rows[0]['history_ok'] is True and dec(rows[0]['max_abs_24h']) == dec('0.0002')
            assert rows[1]['history_ok'] is True and dec(rows[1]['max_abs_24h']) == dec('0.0003')
            assert rows[0]['interval_source'] == 'override'

            # 30s 后再次调用 funding 与 current_funding：命中 60s 缓存，省去 urls[1]
            now[0] += 30
            requested.clear()
            fresh_limiter = Limiter(clock=clock)
            market.client.limiter = fresh_limiter
            with patch.object(market, 'batch', wraps=market.batch) as batch_spy:
                rows_cached = market.funding(legs)
                assert batch_spy.call_count == 1
                assert len(batch_spy.call_args_list[0].args[0]) == 4
            # 热缓存下每所仅 2 个请求，冻结时钟亦不会触发 2 req/s 限流阻塞
            now[0] += 2
            with patch.object(market, 'batch', wraps=market.batch) as batch_spy:
                curr_cached = market.current_funding(legs)
                assert batch_spy.call_count == 1
                assert len(batch_spy.call_args_list[0].args[0]) == 2
                assert batch_spy.call_args_list[0].kwargs['priority'] == 0
            assert b_urls[1] not in requested
            assert len(rows_cached) == 2 and len(curr_cached) == 2

            # 另一 MarketData 实例缓存严格隔离，首次调用仍需请求 urls[1]
            requested.clear()
            other_market.current_funding(legs)
            assert b_urls[1] in requested

            # 满 60s 后缓存过期（0 <= age < 60），重新请求 urls[1]
            now[0] += 30
            market.client.limiter = Limiter()
            requested.clear()
            market.current_funding(legs)
            assert b_urls[1] in requested

            # 非法 fundingInfo 绝不写入缓存
            now[0] += 61
            bad_table = make_responses(now[0])
            bad_table[b_urls[1]] = ['not-a-dict']
            bad_market = MarketData(store, clock=clock, client=PublicClient(Limiter(), bad_table.__getitem__))
            try:
                with pytest.raises(ValueError):
                    bad_market.current_funding(legs)
                assert bad_market._funding_info_cache == {}
            finally:
                bad_market.close()
        finally:
            market.close()
            other_market.close()


def test_accounts_fees_preserves_other_contracts_unless_prune_is_enabled():
    """验证 Accounts.fees 默认按需刷新不误清其他合约缓存，仅撤销失败键；prune=True 执行全量裁剪。"""
    now = [1000.0]
    btc_bn = _make_instrument('binance', 'BTC')
    btc_bg = _make_instrument('bitget', 'BTC')
    eth_bn = _make_instrument('binance', 'ETH')

    cross = Mock()
    bitget = Mock()
    cross.fees.return_value = [dict(exchange_type='BINANCE', future_taker_fee='.0002')]
    cross.leverage.return_value = {btc_bn.symbol: '3', eth_bn.symbol: '3'}
    bitget.fee.return_value = '.0006'

    accounts = Accounts(cross, bitget, clock=lambda: now[0])
    # 先预置其他合约快照
    accounts.fees([eth_bn], prune=True)
    assert set(accounts.fee_snapshots) == {eth_bn.market.key}
    assert accounts.leverages == {btc_bn.symbol: '3', eth_bn.symbol: '3'}

    # 空列表默认不清空现有缓存
    now[0] = 1005.0
    assert accounts.fees([]) == {}
    assert eth_bn.market.key in accounts.fee_snapshots

    # 单候选按需刷新：保留 eth_bn，新增 btc_bn 与 btc_bg
    rates = accounts.fees([btc_bn, btc_bg])
    assert rates == {btc_bn.market.key: '.0002', btc_bg.market.key: '.0006'}
    assert set(accounts.fee_snapshots) == {eth_bn.market.key, btc_bn.market.key, btc_bg.market.key}

    # 单腿获取失败且 leverage 瞬时异常：仅撤销失败键 btc_bg，保留 eth_bn / btc_bn 及已有 leverages
    now[0] = 1010.0
    bitget.fee.side_effect = ValueError('bitget fee timeout')
    cross.leverage.side_effect = ValueError('leverage transient error')
    rates_partial = accounts.fees([btc_bn, btc_bg])
    assert rates_partial == {btc_bn.market.key: '.0002'}
    assert set(accounts.fee_snapshots) == {eth_bn.market.key, btc_bn.market.key}
    assert accounts.fee_snapshots[btc_bn.market.key].captured_at == 1010.0
    assert accounts.leverages == {btc_bn.symbol: '3', eth_bn.symbol: '3'}

    # 乱序旧时间戳快照不能覆盖更新快照
    accounts.fee_snapshots[btc_bn.market.key] = FeeSnapshot('.00015', 1020.0)
    now[0] = 1015.0
    accounts.fees([btc_bn])
    assert accounts.fee_snapshots[btc_bn.market.key] == FeeSnapshot('.00015', 1020.0)

    # prune=True 时裁剪不在 allowed 内的旧键，且 leverage 异常时清空 leverages
    now[0] = 1030.0
    accounts.fees([btc_bn], prune=True)
    assert set(accounts.fee_snapshots) == {btc_bn.market.key}
    assert accounts.fee_snapshots[btc_bn.market.key] == FeeSnapshot('.0002', 1030.0)
    assert accounts.leverages == {}

    # prune=True 且空列表时清空全部 fee_snapshots
    assert accounts.fees([], prune=True) == {}
    assert accounts.fee_snapshots == {}
