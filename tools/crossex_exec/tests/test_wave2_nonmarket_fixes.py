"""Wave 2 非行情开单阻塞修复回归测试：
1. Binance/Aster BBO 报价鲜度与 24h 成交额 closeTime 严格解耦（零放宽 turnovers/volume 准入）；
2. 基线落库阶段 baseline_quotes 动态发布上限（抓包严守 20s，落库防 21~29s 误清空，严守动态 reference_age_seconds）；
3. position_limit 不再误计入 review_failed_closed 刷库；
4. PublicBudget 跨所间隔灰度降至 0.30s 且严守单所 4/3s 限速。
"""
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tools.crossex_exec import baseline as baseline_mod
from tools.crossex_exec.admission import OpeningLimits
from tools.crossex_exec.baseline import Baseline, FRESH_SECONDS
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.liquidity import parse_batch
from tools.crossex_exec.market import MarketData
from tools.crossex_exec.prewarm import DEFAULT_GLOBAL_GAP_SECONDS, PublicBudget
from tools.crossex_exec.settings import Settings
from tools.crossex_exec.storage import Store
from test_round8_universe import native


NOW = 200_000.0


def _hl_inst(base='TRX'):
    from tools.fill_sim.core import Market, Spec
    from tools.crossex_exec.policy import Instrument
    return Instrument(
        Market('hyperliquid', 'future', base),
        Spec(base, 'USDC', '1', '1', '1', '10'),
        f'HYPERLIQUID_FUTURE_{base}_USDC',
        '0.0001',
        category='crypto',
    )


def test_parse_batch_records_mid_only_for_fresh_quote_and_keeps_stale_closetime_out_of_tickers():
    inst = native('aster', 'TRX')
    obs = {}
    # BBO 0.1s 鲜活，但 24h closeTime 滞后 900s（>300s）：market_tickers 必须为空，observations 保留 fresh_quote + mid
    rows = parse_batch(
        'aster',
        [dict(symbol='TRXUSDT', quoteVolume='5000000', closeTime=int((NOW - 900) * 1000))],
        (inst,),
        NOW,
        [dict(symbol='TRXUSDT', bidPrice='0.270', askPrice='0.272', time=int((NOW - 0.1) * 1000))],
        observations=obs,
    )
    assert rows == {}
    assert obs[inst.market.key]['status'] == 'fresh_quote'
    assert obs[inst.market.key]['mid'] == '0.271'
    assert obs[inst.market.key]['quote_at'] == pytest.approx(NOW - 0.1)

    # BBO 陈旧（120s > 90s）：status='stale_quote' 且绝不附带 mid
    obs_stale = {}
    parse_batch(
        'aster',
        [dict(symbol='TRXUSDT', quoteVolume='5000000', closeTime=int((NOW - 10) * 1000))],
        (inst,),
        NOW,
        [dict(symbol='TRXUSDT', bidPrice='0.270', askPrice='0.272', time=int((NOW - 120) * 1000))],
        observations=obs_stale,
    )
    assert obs_stale[inst.market.key]['status'] == 'stale_quote'
    assert 'mid' not in obs_stale[inst.market.key]

    # 非法未来 BBO 时间戳：status='invalid' 且绝不附带 mid
    obs_bad = {}
    parse_batch(
        'aster',
        [dict(symbol='TRXUSDT', quoteVolume='5000000', closeTime=int((NOW - 10) * 1000))],
        (inst,),
        NOW,
        [dict(symbol='TRXUSDT', bidPrice='0.270', askPrice='0.272', time=int((NOW + 5) * 1000))],
        observations=obs_bad,
    )
    assert obs_bad[inst.market.key]['status'] == 'invalid'
    assert 'mid' not in obs_bad[inst.market.key]


def test_sample_quotes_recovers_aster_bbo_without_relaxing_volume_or_turnovers(tmp_path):
    store = Store(tmp_path / 'exec.db')
    now = [NOW]
    market = MarketData(store, clock=lambda: now[0])
    try:
        bn_trx = native('binance', 'TRX')
        as_trx = native('aster', 'TRX')
        as_only = native('aster', 'QUIET')  # 仅有 Aster，closeTime 陈旧 -> 绝不可仅凭旧成交额满足 sampling_min_quote_volume_usd
        as_mid = native('aster', 'MIDAGE')  # closeTime 150s（在 300s 内），BBO 5s 鲜活
        bn_mid = native('binance', 'MIDAGE')
        insts = [bn_trx, as_trx, as_only, as_mid, bn_mid]
        market.publish_mapping({i.market.key: i for i in insts}, {})

        def fake_batch(items, priority=1, partial=False, **_):
            out = []
            for ex, url, convert in items:
                if ex == 'binance' and 'bookTicker' in url:
                    data = [
                        dict(symbol='TRXUSDT', bidPrice='0.270', askPrice='0.272', time=int((now[0] - 1) * 1000)),
                        dict(symbol='MIDAGEUSDT', bidPrice='10', askPrice='10.02', time=int((now[0] - 1) * 1000)),
                    ]
                elif ex == 'binance':
                    data = [
                        dict(symbol='TRXUSDT', quoteVolume='50000000', closeTime=int((now[0] - 1) * 1000)),
                        dict(symbol='MIDAGEUSDT', quoteVolume='500000', closeTime=int((now[0] - 1) * 1000)),
                    ]
                elif ex == 'aster' and 'bookTicker' in url:
                    data = [
                        dict(symbol='TRXUSDT', bidPrice='0.271', askPrice='0.273', time=int((now[0] - 0.1) * 1000)),
                        dict(symbol='QUIETUSDT', bidPrice='1.00', askPrice='1.02', time=int((now[0] - 0.1) * 1000)),
                        dict(symbol='MIDAGEUSDT', bidPrice='10.01', askPrice='10.03', time=int((now[0] - 5) * 1000)),
                    ]
                elif ex == 'aster':
                    data = [
                        # TRX: 成交滞后 900s，超出 300s -> 不进 market_tickers，但 BBO 鲜活且 Binance 满足成交额
                        dict(symbol='TRXUSDT', quoteVolume='5000000', closeTime=int((now[0] - 900) * 1000)),
                        # QUIET: 成交滞后 900s，且无他所新鲜成交额 -> 绝不可入选 bases！
                        dict(symbol='QUIETUSDT', quoteVolume='5000000', closeTime=int((now[0] - 900) * 1000)),
                        # MIDAGE: 成交滞后 150s（<=300s，>90s），BBO 5s 鲜活 -> 入选 sample_quotes，但 cached_turnovers 仍按 closeTime 300s 过期
                        dict(symbol='MIDAGEUSDT', quoteVolume='500000', closeTime=int((now[0] - 150) * 1000)),
                    ]
                else:
                    out.append(None)
                    continue
                out.append(convert(data) if convert else data)
            return out

        with patch.object(market, 'batch', side_effect=fake_batch):
            mids, bases = market.sample_quotes(200_000)

        # 1) TRX 与 MIDAGE 成功带出 Aster 鲜活 BBO 参考价；QUIET 严禁凭借 900s 陈旧成交额过检
        assert set(bases) == {'TRX', 'MIDAGE'}
        assert mids['aster']['TRX'] == '0.272'
        assert mids['aster']['MIDAGE'] == '10.02'
        assert 'QUIET' not in mids.get('aster', {})

        # 2) Codex P0-1 成交额隔离：TRX（closeTime=900s）绝未写入 market_tickers，cached_turnovers 严格报 volume_unknown
        with pytest.raises(ValueError, match='^volume_unknown$'):
            market.cached_turnovers([as_trx])
        with pytest.raises(ValueError, match='^volume_unknown$'):
            market.cached_turnovers([as_only])

        # 3) Codex P1-1 缓存不续命：MIDAGE（closeTime = NOW - 150）在 NOW+150 仍可用，NOW+151（距离 closeTime 301s）严格过期
        assert market.cached_turnovers([as_mid]) == ['500000']
        now[0] = NOW + 150.0
        assert market.cached_turnovers([as_mid]) == ['500000']
        now[0] = NOW + 151.0
        with pytest.raises(ValueError, match='^volume_unknown$'):
            market.cached_turnovers([as_mid])
    finally:
        market.close()
        store.close()


def test_capture_v2_observations_recovers_aster_fresh_bbo_without_relaxing_volume(tmp_path):
    store = Store(tmp_path / 'v2.db')
    now = [NOW]
    market = MarketData(store, clock=lambda: now[0])
    try:
        hl_trx = _hl_inst('TRX')
        as_trx = native('aster', 'TRX')
        hl_quiet = _hl_inst('QUIET')
        as_quiet = native('aster', 'QUIET')
        market.publish_mapping({i.market.key: i for i in (hl_trx, as_trx, hl_quiet, as_quiet)}, {})
        market._last_ticker_rows = {
            hl_trx.market.key: dict(mid='0.270', volume='500000', at=now[0] - 2, quote_at=now[0] - 2),
            hl_quiet.market.key: dict(mid='1.00', volume='1000', at=now[0] - 2, quote_at=now[0] - 2),
        }
        market._last_quote_observations = {
            as_trx.market.key: dict(status='fresh_quote', quote_at=now[0] - 0.1, mid='0.271'),
            as_quiet.market.key: dict(status='fresh_quote', quote_at=now[0] - 0.1, mid='1.01'),
        }
        market._last_quote_exchanges = frozenset(('aster',))

        eng = Engine.__new__(Engine)
        eng._closed = False
        eng.clock = lambda: now[0]
        eng.market = market
        eng.settings = SimpleNamespace(read=lambda: dict(values=dict(
            hl_data_enabled=1, lighter_data_enabled=0, sampling_min_quote_volume_usd=200_000,
        )))
        fx_snap = {'external_fx': {'USDC': [
            dict(venue='bybit', base='USDC', quote='USDT', market_type='spot', symbol='USDCUSDT',
                 bid='0.9999', ask='1.0001', at=now[0] - 1, received_at=now[0] - 1),
            dict(venue='okx', base='USDC', quote='USDT', market_type='spot', symbol='USDC-USDT',
                 bid='0.9999', ask='1.0001', at=now[0] - 1, received_at=now[0] - 1),
        ]}}
        eng.account_cache = SimpleNamespace(value=fx_snap)
        eng.snapshot = fx_snap
        eng.universe = SimpleNamespace(mappings=lambda: [], _decisions=lambda: {})
        eng.ws_markets = {}
        eng.ws_books = None

        obs, sample_now = eng._capture_v2_observations(now[0] - 1)
        assert sample_now == now[0]
        bases_seen = {(row[0], row[1], row[2]) for row in obs}
        # TRX 因 HL 有 500k 新鲜成交额 + Aster 有 0.1s BBO 鲜活价 -> 双向 V2 观测成功产出
        assert ('TRX', 'hyperliquid', 'aster') in bases_seen
        assert ('TRX', 'aster', 'hyperliquid') in bases_seen
        # QUIET 两边均无 >=200k 新鲜成交额 -> 绝不产出
        assert not any(row[0] == 'QUIET' for row in obs)
    finally:
        market.close()
        store.close()


def test_pipeline_publishes_baseline_quotes_before_prune_housekeeping_while_keeping_20s_compute_guard(tmp_path):
    store = Store(tmp_path / 'pipe.db')
    now = [NOW]
    try:
        eng = Engine.__new__(Engine)
        eng.store = store
        eng.clock = lambda: now[0]
        eng._closed = False
        eng.baseline = Baseline(store, clock=lambda: now[0])
        eng._sync_baseline_hot_keys = lambda started: set()
        eng._native_baseline_writer = lambda: True
        eng._baseline_v2_error = lambda e: (_ for _ in ()).throw(e)

        mids = {'binance': {'BTC': '100'}, 'bitget': {'BTC': '100.1'}, 'okx': {'BTC': '100.05'}}

        # 1) 状态计算在 T+12s 完成，后续 20k 过期样本裁剪把时钟推至 T+25s（>20s）：
        #    baseline_quotes 已在裁剪前原子发布，保留 at=started，绝不被后台清理误清空！
        orig_rec = eng.baseline._record_key_states
        orig_prune = store.prune_expired_baseline_samples
        quotes_seen_before_prune = []

        def compute_12s(*args, **kwargs):
            now[0] = NOW + 12.0
            return orig_rec(*args, **kwargs)

        def slow_prune(*args, **kwargs):
            quotes_seen_before_prune.append(eng.baseline.latest('BTC'))
            now[0] = NOW + 25.0
            return orig_prune(*args, **kwargs)

        with (patch.object(eng.baseline, '_record_key_states', side_effect=compute_12s),
              patch.object(store, 'prune_expired_baseline_samples', side_effect=slow_prune)):
            eng._persist_baseline_round(mids, ('BTC',), NOW, (), NOW + 1.0)
        assert len(quotes_seen_before_prune) == 1
        assert quotes_seen_before_prune[0] == dict(at=NOW, mids={'binance': '100', 'bitget': '100.1', 'okx': '100.05'})
        assert eng.baseline.latest('BTC') == dict(at=NOW, mids={'binance': '100', 'bitget': '100.1', 'okx': '100.05'})

        # 2) 抓包与样本入库在 20s 内完成，后续状态计算本身卡超过 20s（T+21s）：
        #    baseline_quotes 已在进入 states_ms 前鲜活发布（at=started2），不再被慢状态计算误清空；
        #    消费端 admission.outlier() 仍按真实 at 强校验 reference_age_seconds。
        now[0] = NOW + 100.0
        started2 = now[0]
        quotes_seen_in_compute = []

        def slow_compute_21s(*args, **kwargs):
            quotes_seen_in_compute.append(eng.baseline.latest('BTC'))
            now[0] = started2 + 21.0
            return orig_rec(*args, **kwargs)

        with patch.object(eng.baseline, '_record_key_states', side_effect=slow_compute_21s):
            eng._persist_baseline_round(mids, ('BTC',), started2, (), started2 + 1.0)
        assert quotes_seen_in_compute and quotes_seen_in_compute[0] == dict(
            at=started2, mids={'binance': '100', 'bitget': '100.1', 'okx': '100.05'})
        assert eng.baseline.latest('BTC') == dict(
            at=started2, mids={'binance': '100', 'bitget': '100.1', 'okx': '100.05'})

        # 3) 抓包/样本落库阶段本身跨过 20s（T+21s）：仍严守 20s 红线，fail-closed 清空 baseline_quotes！
        now[0] = NOW + 150.0
        started_ingest_slow = now[0]
        orig_add = store.add_baseline_samples

        def slow_add_samples(*args, **kwargs):
            now[0] = started_ingest_slow + 21.0
            return orig_add(*args, **kwargs)

        with patch.object(store, 'add_baseline_samples', side_effect=slow_add_samples):
            eng._persist_baseline_round(mids, ('BTC',), started_ingest_slow, (), started_ingest_slow + 1.0)
        assert eng.baseline.latest('BTC') == dict(at=started_ingest_slow, mids={})

        # 4) V1 状态计算抛异常时仍 fail-closed 清空；进入尾部 prune 后抛异常则不撤销已发布的有效盘口！
        now[0] = NOW + 200.0
        started3 = now[0]
        with patch.object(eng.baseline, '_record_key_states', side_effect=RuntimeError('compute_boom')):
            with pytest.raises(RuntimeError, match='compute_boom'):
                eng._persist_baseline_round(mids, ('BTC',), started3, (), started3 + 1.0)
        assert eng.baseline.latest('BTC') == dict(at=started3, mids={})

        now[0] = NOW + 250.0
        started4 = now[0]
        with patch.object(store, 'prune_expired_baseline_samples', side_effect=RuntimeError('disk_full')):
            with pytest.raises(RuntimeError, match='disk_full'):
                eng._persist_baseline_round(mids, ('BTC',), started4, (), started4 + 1.0)
        assert eng.baseline.latest('BTC') == dict(
            at=started4, mids={'binance': '100', 'bitget': '100.1', 'okx': '100.05'})
    finally:
        store.close()


def test_public_budget_staged_global_gap_preserves_per_venue_ceiling(monkeypatch):
    # 1) 默认保持 0.80s 兼容既有契约
    monkeypatch.delenv('CROSSEX_PREWARM_GLOBAL_GAP_SECONDS', raising=False)
    default_budget = PublicBudget()
    assert DEFAULT_GLOBAL_GAP_SECONDS == pytest.approx(0.80)
    assert default_budget.global_gap == pytest.approx(0.80)

    # 2) 非法/越界环境变量安全回退 0.80s
    for bad in ('0.01', '5.0', 'nan', 'abc', ''):
        monkeypatch.setenv('CROSSEX_PREWARM_GLOBAL_GAP_SECONDS', bad)
        assert PublicBudget().global_gap == pytest.approx(0.80)

    # 3) 合法环境变量灰度至 0.30s，单所限速 4/3s 与 backoff 严格保留
    monkeypatch.setenv('CROSSEX_PREWARM_GLOBAL_GAP_SECONDS', '0.30')
    budget = PublicBudget()
    assert budget.global_gap == pytest.approx(0.30)
    assert budget.try_start('binance', 100.0) is True
    # 单线程互斥
    assert budget.try_start('okx', 100.0) is False
    budget.finish('binance', 100.1, backoff=0)
    # 跨所间隔 0.30s
    assert budget.global_due == pytest.approx(100.40)
    assert budget.try_start('okx', 100.39) is False
    assert budget.try_start('okx', 100.40) is True
    budget.finish('okx', 100.5, backoff=0)
    # 单所独立限速严格保留 >= 4/3s
    assert budget.venue_due['binance'] == pytest.approx(100.1 + 4 / 3)
    assert budget.try_start('binance', 101.40) is False
    assert budget.try_start('binance', 100.1 + 4 / 3 + 0.01) is True
    # backoff 仍严格生效
    budget.finish('binance', 102.0, backoff=8.0)
    assert budget.venue_due['binance'] == pytest.approx(110.0)


def test_sample_quotes_rejects_ambiguous_same_venue_mix_of_rows_and_quote_obs(tmp_path):
    from dataclasses import replace
    from tools.fill_sim.core import Market
    from tools.crossex_exec.policy import Instrument

    store = Store(tmp_path / 'ambig.db')
    market = MarketData(store, clock=lambda: NOW)
    try:
        bn = native('binance', 'FOO')
        as1 = native('aster', 'FOO')
        # 同一 base/exchange 存在第二个不同 raw_symbol 合约（一个进 rows，一个仅在 quote_obs）
        as2 = Instrument(
            Market('aster', 'future', 'FOO2USDT'),
            replace(as1.spec, base='FOO'),
            'ASTER_FUTURE_FOO2_USDT',
            as1.tick,
            category='crypto',
        )
        market.publish_mapping({i.market.key: i for i in (bn, as1, as2)}, {})

        def fake_batch(items, priority=1, partial=False, **_):
            out = []
            for ex, url, convert in items:
                if ex == 'binance' and 'bookTicker' in url:
                    data = [dict(symbol='FOOUSDT', bidPrice='10', askPrice='10.02', time=int((NOW - 1) * 1000))]
                elif ex == 'binance':
                    data = [dict(symbol='FOOUSDT', quoteVolume='500000', closeTime=int((NOW - 1) * 1000))]
                elif ex == 'aster' and 'bookTicker' in url:
                    data = [
                        dict(symbol='FOOUSDT', bidPrice='10.01', askPrice='10.03', time=int((NOW - 1) * 1000)),
                        dict(symbol='FOO2USDT', bidPrice='10.01', askPrice='10.03', time=int((NOW - 1) * 1000)),
                    ]
                elif ex == 'aster':
                    data = [
                        dict(symbol='FOOUSDT', quoteVolume='500000', closeTime=int((NOW - 1) * 1000)),
                        dict(symbol='FOO2USDT', quoteVolume='500000', closeTime=int((NOW - 900) * 1000)),
                    ]
                else:
                    out.append(None)
                    continue
                out.append(convert(data) if convert else data)
            return out

        with patch.object(market, 'batch', side_effect=fake_batch):
            mids, bases = market.sample_quotes(200_000)
        assert bases == ('FOO',)
        assert 'FOO' in mids.get('binance', {})
        # 同币同所双合约歧义必须剔除 aster
        assert 'FOO' not in mids.get('aster', {})
    finally:
        market.close()
        store.close()


def test_position_limit_classified_as_skip_not_review_failed_closed():
    import inspect
    src = inspect.getsource(Engine)
    # 持仓限额检查显式抛出 AdmissionError('position_limit')，不再污染通用异常文本白名单或误计为 review_failed_closed
    assert "raise AdmissionError('position_limit')" in src


def test_sample_quotes_minimum_zero_and_missing_at_key_do_not_break_isolation(tmp_path):
    store = Store(tmp_path / 'min0.db')
    market = MarketData(store, clock=lambda: NOW)
    try:
        as_only = native('aster', 'ZEROONLY')
        bn_no_at = native('binance', 'NOAT')
        market.publish_mapping({i.market.key: i for i in (as_only, bn_no_at)}, {})

        # 1) 即使 minimum=0，纯 BBO 补充分支（volume_eligible=False）仍绝不可满足成交额准入！
        def fake_batch(items, priority=1, partial=False, **_):
            out = []
            for ex, url, convert in items:
                if ex == 'aster' and 'bookTicker' in url:
                    data = [dict(symbol='ZEROONLYUSDT', bidPrice='1.0', askPrice='1.01', time=int((NOW - 1) * 1000))]
                elif ex == 'aster':
                    data = [dict(symbol='ZEROONLYUSDT', quoteVolume='500000', closeTime=int((NOW - 900) * 1000))]
                else:
                    out.append(None)
                    continue
                out.append(convert(data) if convert else data)
            return out

        with patch.object(market, 'batch', side_effect=fake_batch):
            mids, bases = market.sample_quotes(0)
        assert bases == ()
        assert mids == {}

        # 2) rows 缺失 'at' 字段但含合法 'quote_at' 时不抛出 KeyError，且仍禁止成交额准入
        with patch.object(market, 'refresh_tickers',
                          return_value={bn_no_at.market.key: dict(mid='10', volume='500000', quote_at=NOW - 1)}):
            mids2, bases2 = market.sample_quotes(0)
        assert bases2 == ()
        assert mids2 == {}
    finally:
        market.close()
        store.close()

