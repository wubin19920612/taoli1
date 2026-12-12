"""OptW.3 端到端集成测试：覆盖 Engine / Maker / __main__ 透传、A/B/C/F 联动、禁叠、回滚防卡仓与缓存失效。"""
from collections import Counter, OrderedDict, deque
from decimal import Decimal
import threading
from types import SimpleNamespace

import pytest

from tools.fill_sim.core import Book, Market, Spec, dec
from tools.crossex_exec.__main__ import _apply_optw_env_overrides
from tools.crossex_exec.admission import AdmissionError, OpeningLimits
from tools.crossex_exec.engine import Engine, _FundingReject, _funding_diff_real_breach
from tools.crossex_exec import maker
from tools.crossex_exec.optw3_policy import optw3_funding_fingerprint, optw3_policy_fingerprint
from tools.crossex_exec.policy import Instrument


NOW = 1_797_000_000.0


def _inst(exchange, base='AT', *, quote='USDT', raw_base=None, quantity_multiplier='1',
          category='crypto', trading_blocked=False, mapping_id='m1'):
    rb = raw_base or base
    sym = f'{rb}{quote}'
    market = Market(exchange, 'future', sym)
    spec = Spec(
        base=rb, quote=quote, qty_step='0.1', min_qty='0.1', min_notional='5',
        contract_size='1', price_multiplier='1', max_qty='100000',
    )
    return Instrument(
        market=market, spec=spec, symbol=sym, tick='0.0001', category=category,
        canonical_base=base, quantity_multiplier=quantity_multiplier, mapping_id=mapping_id,
    )


def _book(mid, *, spread_bps='2', qty='100', ts=NOW):
    m = dec(mid)
    half = m * dec(spread_bps) / dec('20000')
    bid = str(m - half)
    ask = str(m + half)
    return Book([[bid, qty]], [[ask, qty]], ts, ts)


def _funding_rows(buy_rate_8h, sell_rate_8h, *, next_offset=10800, max_abs_24h='0.002', history_ok=True, now=NOW):
    return [
        dict(rate=str(buy_rate_8h), interval=28800, next=now + next_offset,
             captured_at=now - 10, history_ok=history_ok, max_abs_24h=max_abs_24h),
        dict(rate=str(sell_rate_8h), interval=28800, next=now + next_offset,
             captured_at=now - 10, history_ok=history_ok, max_abs_24h=max_abs_24h),
    ]


def _bare_engine():
    eng = Engine.__new__(Engine)
    eng.clock = lambda: NOW
    eng._ws_optw3_diag = Counter()
    eng._ws_funnel = Counter()
    eng._ws_retry_lock = threading.Lock()
    eng._ws_recent = {}
    eng._ws_indep_reject = OrderedDict()
    eng._ws_post_gate_funding_reject = OrderedDict()
    eng._ws_preflight_retry = OrderedDict()
    eng._ws_retry_ready = set()
    eng.ws_books = None
    eng.ws_markets = {}
    eng.ws_counts = Counter()
    eng.ws_diag_counts = Counter()
    eng.ws_latency = {k: deque(maxlen=16) for k in (
        'local_receipt_to_review', 'local_receipt_to_write', 'rx_to_enqueue',
        'enqueue_to_review', 'first_enqueue_to_review')}
    eng.universe = SimpleNamespace(
        eligibility=lambda inst: ('crypto', 'confirmed'),
        mappings=lambda: [],
    )
    eng.market = SimpleNamespace(mapping={}, _last_ticker_rows={})
    eng.baseline = SimpleNamespace(short_window_assessment=lambda *a, **k: dict(active=False, b10m_bps=None, sample_count=0))
    eng.phase3_mode = 0
    eng.opening_limits = OpeningLimits({'CROSSEX_MAX_FUNDING_DIFF_BPS_H': '6'})
    return eng


@pytest.fixture(autouse=True)
def _clean_optw3_env(monkeypatch):
    for key in (
        'CROSSEX_OPTW3_WS_PEER_REFRESH',
        'CROSSEX_OPTW3_PEER_CONSENSUS',
        'CROSSEX_OPTW3_MISSING_LEG_REF',
        'CROSSEX_OPTW3_FAVORABLE_FUNDING',
    ):
        monkeypatch.delenv(key, raising=False)


def test_main_forwards_optw3_env_overrides(monkeypatch):
    import os
    monkeypatch.setattr(os, 'environ', dict(os.environ))
    _apply_optw_env_overrides({
        'CROSSEX_OPTW3_WS_PEER_REFRESH': 'live',
        'CROSSEX_OPTW3_PEER_CONSENSUS': 'shadow',
        'CROSSEX_OPTW3_MISSING_LEG_REF': 'shadow',
        'CROSSEX_OPTW3_FAVORABLE_FUNDING': 'shadow',
        'UNRELATED_SECRET': 'do-not-leak',
    })
    assert os.environ['CROSSEX_OPTW3_WS_PEER_REFRESH'] == 'live'
    assert os.environ['CROSSEX_OPTW3_PEER_CONSENSUS'] == 'shadow'
    assert os.environ['CROSSEX_OPTW3_MISSING_LEG_REF'] == 'shadow'
    assert os.environ['CROSSEX_OPTW3_FAVORABLE_FUNDING'] == 'shadow'
    assert 'UNRELATED_SECRET' not in os.environ


def test_a_level_ws_peer_refresh_live_and_shadow_and_1000x(monkeypatch):
    eng = _bare_engine()
    inst_buy = _inst('okx', 'PEPE')
    inst_sell = _inst('gate', 'PEPE')
    # 旁观所 binance 在 WS 中用 1000PEPE（m=1000），confirmed 映射也是 k=1000，归算后与 PEPE 基准一致。
    peer_binance = _inst('binance', 'PEPE', raw_base='1000PEPE', quantity_multiplier='1000')
    eng.market.mapping = {
        inst_buy.market.key: inst_buy,
        inst_sell.market.key: inst_sell,
        peer_binance.market.key: peer_binance,
    }
    eng.ws_markets = {peer_binance.market.key: peer_binance}
    eng.universe.mappings = lambda: [dict(status='confirmed', base='PEPE', legs=[
        dict(market_key=peer_binance.market.key, quantity_multiplier='1000'),
        dict(market_key=inst_buy.market.key, quantity_multiplier='1'),
        dict(market_key=inst_sell.market.key, quantity_multiplier='1'),
    ])]
    # ws_books.read_books 返回已 common_book 的 PEPE 单位价（100.01，相对 100 偏离 +1bps）。
    eng.ws_books = SimpleNamespace(
        read_books=lambda insts, now, **kw: ([_book('100.01')], None),
    )
    limits = OpeningLimits()
    books = [_book('100.00'), _book('100.50')]  # sell 异常 +50 bps
    # 原 baseline_quotes 里 binance 过期卡在 +25 bps，导致 not_single_venue_outlier。
    refs = dict(at=NOW - 30, mids={
        'okx': '100.00', 'gate': '100.50', 'bybit': '100.01', 'bitget': '99.99', 'binance': '100.25',
    })

    # shadow 仍拒但记录 shadow_rescued
    monkeypatch.setenv('CROSSEX_OPTW3_WS_PEER_REFRESH', 'shadow')
    with pytest.raises(AdmissionError) as exc_info:
        eng._check_outlier(limits, (inst_buy, inst_sell), books, refs, dec('48'), NOW)
    assert exc_info.value.reason == 'not_single_venue_outlier'
    assert eng._ws_optw3_diag['shadow_rescued:ws_peer_refresh'] == 1

    # live 用实时 WS 替换 binance 后通过严格 10bps 门禁
    monkeypatch.setenv('CROSSEX_OPTW3_WS_PEER_REFRESH', 'live')
    ev = eng._check_outlier(limits, (inst_buy, inst_sell), books, refs, dec('48'), NOW)
    assert ev['outlier_exchange'] == 'gate'
    assert ev['optw3_rule'] == 'ws_peer_refresh'
    assert ev['optw3_refreshed_peers'] == ['binance']
    assert eng._ws_optw3_diag['live_rescued:ws_peer_refresh'] == 1


def test_b_level_peer_consensus_blocks_same_dir_crash_and_allows_hist_or_opp_dir(monkeypatch):
    eng = _bare_engine()
    inst_buy = _inst('okx', 'AT')
    inst_sell = _inst('gate', 'AT')
    limits = OpeningLimits()
    monkeypatch.setenv('CROSSEX_OPTW3_PEER_CONSENSUS', 'live')

    # 反例：Codex 合成同向崩盘（买腿 -50bps，异常旁观 binance 同向 -17bps，10m 历史 0bps）必须拦下！
    books_crash = [_book('99.50'), _book('100.00')]
    refs_crash = dict(at=NOW - 10, mids={
        'okx': '99.50', 'gate': '100.00', 'bybit': '100.00', 'bitget': '100.00', 'binance': '99.83',
    })
    eng.baseline = SimpleNamespace(
        short_window_assessment=lambda base, buy, sell, g, **kw: dict(active=True, b10m_bps='0.0', sample_count=20),
    )
    with pytest.raises(AdmissionError):
        eng._check_outlier(limits, (inst_buy, inst_sell), books_crash, refs_crash, dec('48'), NOW)
    assert eng._ws_optw3_diag['peer_consensus:peer_same_dir_fresh_shock'] == 1

    # 同向但 10 分钟历史已有稳定 -14bps 偏离（>= 0.5 * 17bps）-> 允许
    eng.baseline = SimpleNamespace(
        short_window_assessment=lambda base, buy, sell, g, **kw: dict(active=True, b10m_bps='-14.0', sample_count=20),
    )
    ev_hist = eng._check_outlier(limits, (inst_buy, inst_sell), books_crash, refs_crash, dec('48'), NOW)
    assert ev_hist['optw3_rule'] == 'peer_consensus_5v'
    assert ev_hist['optw3_subreason'] == 'peer_single_outlier_same_dir_hist_ok'

    # 反向旁观异常（买腿 -50bps，旁观 binance +17bps）-> 无需历史直接通过
    refs_opp = dict(at=NOW - 10, mids={
        'okx': '99.50', 'gate': '100.00', 'bybit': '100.00', 'bitget': '100.00', 'binance': '100.17',
    })
    eng.baseline = SimpleNamespace(
        short_window_assessment=lambda *a, **k: dict(active=False, b10m_bps=None, sample_count=0),
    )
    ev_opp = eng._check_outlier(limits, (inst_buy, inst_sell), books_crash, refs_opp, dec('48'), NOW)
    assert ev_opp['optw3_rule'] == 'peer_consensus_5v'
    assert ev_opp['optw3_subreason'] == 'peer_single_outlier_opp_dir'

    # listed_equity 严禁进入 OptW.3 恢复
    eng.universe.eligibility = lambda inst: ('listed_equity', 'confirmed')
    with pytest.raises(AdmissionError):
        eng._check_outlier(limits, (inst_buy, inst_sell), books_crash, refs_opp, dec('48'), NOW)


def test_c_level_missing_leg_requires_silence_and_unique_mapping_and_1000x(monkeypatch):
    eng = _bare_engine()
    inst_buy = _inst('bybit', 'PEPE')
    # Aster 在交易对按 1000PEPE 执行（m=1，canonical_base='PEPE' 未被 common 除以 1000），但 confirmed 映射 k=1000 -> λ=1000。
    inst_sell = _inst('aster', 'PEPE', raw_base='1000PEPE', quantity_multiplier='1')
    eng.market.mapping = {inst_buy.market.key: inst_buy, inst_sell.market.key: inst_sell}
    eng.universe.mappings = lambda: [dict(status='confirmed', base='PEPE', legs=[
        dict(market_key=inst_buy.market.key, quantity_multiplier='1'),
        dict(market_key=inst_sell.market.key, quantity_multiplier='1000'),
    ])]
    limits = OpeningLimits()
    # buy 正常 100.00，sell 1000PEPE 实盘价 100500.00（/1000 = 100.50 -> +50bps）。
    books = [_book('100.00'), _book('100500.00')]
    refs = dict(at=NOW - 10, mids={'bybit': '100.00', 'binance': '100.01', 'okx': '99.99'})
    monkeypatch.setenv('CROSSEX_OPTW3_MISSING_LEG_REF', 'live')

    # Case 1：_last_ticker_rows 中 aster 行情仍新鲜 -> 说明是被过滤而非静默 -> 必须拒绝！
    eng.market._last_ticker_rows = {inst_sell.market.key: dict(at=NOW - 10)}
    with pytest.raises(AdmissionError) as exc_fresh:
        eng._check_outlier(limits, (inst_buy, inst_sell), books, refs, dec('48'), NOW)
    assert exc_fresh.value.reason == 'too_few_venues'
    assert eng._ws_optw3_diag['missing_leg:unproven'] == 1

    # Case 2：aster 确实超时静默（独立 quote_at > 90s）且映射唯一 -> 通过并正确换算 1000x！
    eng.market._last_ticker_rows = {inst_sell.market.key: dict(at=NOW - 200, quote_at=NOW - 200)}
    ev = eng._check_outlier(limits, (inst_buy, inst_sell), books, refs, dec('48'), NOW)
    assert ev['optw3_rule'] == 'missing_leg_3v'
    assert ev['missing_leg_exchange'] == 'aster'
    assert eng._ws_optw3_diag['missing_leg:aster_silent'] == 1
    assert eng._ws_optw3_diag['live_rescued:missing_leg_3v'] == 1

    # Case 2b：只有综合 at 而无独立 quote_at -> 严禁回退综合 at 放行！
    eng.market._last_ticker_rows = {inst_sell.market.key: dict(at=NOW - 200)}
    with pytest.raises(AdmissionError):
        eng._check_outlier(limits, (inst_buy, inst_sell), books, refs, dec('48'), NOW)

    # Case 3：同所存在第二个活跃原生合约冲突 -> 必须拒绝！
    dup = _inst('aster', 'PEPE', raw_base='PEPE', quantity_multiplier='1')
    eng.market.mapping[dup.market.key] = dup
    with pytest.raises(AdmissionError):
        eng._check_outlier(limits, (inst_buy, inst_sell), books, refs, dec('48'), NOW)


def test_f_level_rollback_hedge_grant_and_non_stacking(monkeypatch):
    eng = _bare_engine()
    limits = OpeningLimits({'CROSSEX_MAX_FUNDING_DIFF_BPS_H': '6'})
    inst_buy = _inst('okx', 'AT')
    inst_sell = _inst('gate', 'AT')
    # 买腿 -0.0028/8h (-3.5 bps/h)，卖腿 +0.0028/8h (+3.5 bps/h) -> 顺风 +7.0 bps/h，每腿 <=5，24h<=0.4%，下次结算 3h 后（>2h+600s）
    funding = _funding_rows('-0.0028', '0.0028', next_offset=10800, max_abs_24h='0.003')
    values = dict(funding_stress_seconds=600, max_funding_diff_bps_h=6, max_funding_rate_8h=0.005,
                  min_excess_bps=10, min_target_net_bps=4, convergence_fraction=0.7,
                  maker_min_hedge_depth_mult=3, order_usd_max=15, maker_order_usd_max=15)

    # 1. live 模式准入并返回 grant（预检记录 funding:favorable_qualified，不提前虚计 live_rescued）
    monkeypatch.setenv('CROSSEX_OPTW3_FAVORABLE_FUNDING', 'live')
    dec_live = eng._check_funding(limits, funding, values=values, now=NOW, instruments=(inst_buy, inst_sell), record_diag=True)
    assert dec_live.allowed is True and dec_live.used_favorable is True and dec_live.grant is not None
    assert eng._ws_optw3_diag['funding:favorable_qualified'] == 1
    assert eng._ws_optw3_diag['live_rescued:favorable_funding'] == 0

    # 2. 禁叠：当 allow_optw3_rescue=False（因已使用 F 级顺风）时，B 级 5 所旁观容错必须被拦，但 A 级 WS 纠偏仍可生效
    monkeypatch.setenv('CROSSEX_OPTW3_PEER_CONSENSUS', 'live')
    books_b = [_book('99.50'), _book('100.00')]
    refs_b = dict(at=NOW - 10, mids={
        'okx': '99.50', 'gate': '100.00', 'bybit': '100.00', 'bitget': '100.00', 'binance': '100.17',
    })
    with pytest.raises(AdmissionError):
        eng._check_outlier(limits, (inst_buy, inst_sell), books_b, refs_b, dec('48'), NOW, allow_optw3_rescue=False)
    assert eng._ws_optw3_diag['optw3_stacking_blocked:peer_consensus_5v'] == 1

    # 3. 回滚防卡仓：模拟挂单成交瞬间将 FAVORABLE_FUNDING 切回 off，对冲放行（posting=False）凭 grant 必须放行！
    monkeypatch.setenv('CROSSEX_OPTW3_FAVORABLE_FUNDING', 'off')
    books_m = [
        Book([['99.50', '10'], ['99.49', '10']], [['99.51', '10']], NOW, NOW),
        Book([['100.00', '10'], ['99.99', '10']], [['100.01', '10']], NOW, NOW),
    ]
    reservation = dict(
        maker_leg=0, hedge_leg=1, maker_price='99.50', hedge_limit_price='99.99',
        hedge_depth_limit_price='99.99', quantity='0.1', maker_fee_rate='0.0002',
        hedge_fee_rate='0.0005', optw3_funding_grant=dec_live.grant,
    )
    hedge_order = dict(role='hedge_open', leg=1, quantity='0.1', price='99.99')
    post_order = dict(role='maker_open', leg=0, quantity='0.1', price='99.50')
    fees = [dec('0.0005'), dec('0.0005')]

    # 新挂单（posting=True）在 off 下必须被拒
    with pytest.raises(AdmissionError) as exc_post:
        maker.release_edge(reservation, books_m, post_order, (inst_buy, inst_sell), fees, dec('0.0002'),
                           funding, dec('0'), values, limits, NOW)
    assert exc_post.value.reason == 'funding_diff'

    # 对冲单（posting=False）凭 grant 在 off 下必须放行！
    excess = maker.release_edge(reservation, books_m, hedge_order, (inst_buy, inst_sell), fees, dec('0.0002'),
                                funding, dec('0'), values, limits, NOW, funding_grant=dec_live.grant)
    assert excess > 0

    # Engine._release_funding(allow_grant=True) 同样在 off 下凭 grant 放行，allow_grant=False 则拒绝
    pair = dict(funding=funding, config_at_open=dict(values=values), optw3_funding_grant=dec_live.grant)
    rows_ok = eng._release_funding(pair, (inst_buy, inst_sell), limits, allow_grant=True)
    assert rows_ok == funding
    with pytest.raises(AdmissionError):
        eng._release_funding(pair, (inst_buy, inst_sell), limits, allow_grant=False)

    # live 下新挂单反向深度不足 -> 拒绝（必须显式 allow_favorable=True 且预留含合法 grant）
    monkeypatch.setenv('CROSSEX_OPTW3_FAVORABLE_FUNDING', 'live')
    thin_books = [
        Book([['99.50', '0.05']], [['99.51', '10']], NOW, NOW),  # 买腿 bids 深度仅 0.05 < 0.1
        Book([['100.00', '10'], ['99.99', '10']], [['100.01', '10']], NOW, NOW),
    ]
    with pytest.raises(AdmissionError) as exc_thin:
        maker.release_edge(reservation, thin_books, post_order, (inst_buy, inst_sell), fees, dec('0.0002'),
                           funding, dec('0'), values, limits, NOW, allow_favorable=True)
    assert exc_thin.value.subreason == 'favorable_6_to_8_reverse_depth_fail'


def test_maker_native_candidate_beats_optw3_rescued_candidate(monkeypatch):
    eng = _bare_engine()
    inst_buy = _inst('okx', 'AT')
    inst_sell = _inst('gate', 'AT')
    instruments = (inst_buy, inst_sell)
    books = [_book('99.50'), _book('100.00')]
    funding = _funding_rows('0.0001', '0.0001')
    config = dict(version=1, values=dict(
        maker_enabled=1, max_funding_diff_bps_h=6, max_funding_rate_8h=0.005,
        max_book_skew_ms=500, max_book_age_seconds=1, max_baseline_bps=50, max_baseline_mad_bps=50,
        max_normal_deviation_bps=10, max_reference_age_seconds=90, min_outlier_share=0.7, min_venues=3,
        funding_stress_seconds=600,
    ))
    taker_err = ValueError('review_rejected')
    taker_err.maker_context = (books, dec('0'), [None, None], None)
    eng.opening_review = lambda *a, **k: (_ for _ in ()).throw(taker_err)
    eng.maker_fees_for = lambda insts: {i.market.key: dec('0.0002') for i in insts}
    eng._trading_fx_band = lambda insts, now: None
    eng.reference_snapshot = lambda insts: dict(at=NOW, mids={})
    eng.limits = SimpleNamespace(leg=dec('150'))

    cand_rescued = dict(
        maker_leg=0, excess_bps='48', target_net_bps='25', quantity='0.1',
        sizing=dict(oi_legs_used=[0, 1]), reservation=dict(maker_leg=0, hedge_leg=1),
    )
    cand_native = dict(
        maker_leg=1, excess_bps='45', target_net_bps='20', quantity='0.1',
        sizing=dict(oi_legs_used=[0, 1]), reservation=dict(maker_leg=1, hedge_leg=0),
    )
    monkeypatch.setattr(maker, 'quote_maker_candidates', lambda *a, **k: (cand_rescued, cand_native))
    monkeypatch.setattr(maker, '_ORIG_QUOTE_MAKER_CANDIDATES', maker.quote_maker_candidates)
    monkeypatch.setattr(maker, 'leg_pref_config', lambda: ('off', dec('0')))

    def fake_outlier(limits, insts, bks, ref, excess_bps, now, **kw):
        if dec(excess_bps) == dec('48'):
            return dict(outlier_exchange='okx', optw3_rule='peer_consensus_5v')
        return dict(outlier_exchange='okx')

    eng._check_outlier = fake_outlier
    _, quote, ev, is_maker = eng._review_entry(
        instruments, [dec('0.0005'), dec('0.0005')], funding, [dec('2e6'), dec('2e6')],
        dict(baseline_bps='0'), config,
    )
    assert is_maker is True
    assert quote is cand_native
    assert 'optw3_rule' not in ev


def test_funding_real_breach_and_fingerprint_and_ws_diag_bare_stub(monkeypatch):
    limits = OpeningLimits({'CROSSEX_MAX_FUNDING_DIFF_BPS_H': '6'})
    funding = _funding_rows('-0.0028', '0.0028', next_offset=10800, max_abs_24h='0.003')

    monkeypatch.setenv('CROSSEX_OPTW3_FAVORABLE_FUNDING', 'off')
    fp_off = optw3_funding_fingerprint()
    assert _funding_diff_real_breach(funding, limits, now=NOW, stress_seconds=600) is True

    monkeypatch.setenv('CROSSEX_OPTW3_FAVORABLE_FUNDING', 'live')
    fp_live = optw3_funding_fingerprint()
    assert fp_live != fp_off
    assert _funding_diff_real_breach(funding, limits, now=NOW, stress_seconds=600) is False

    # 裸桩 ws_diag_metrics 导出 optw3 不报错
    eng = _bare_engine()
    eng.accounts = SimpleNamespace()
    eng._ws_post_diag = Counter()
    eng._ws_bus_shadow = Counter()
    eng._ws_review_ms = deque(maxlen=16)
    eng._ws_review_by_reason = {}
    eng._ws_optw3_diag = Counter({'live_rescued:favorable_funding': 2})
    diag = eng.ws_diag_metrics()
    assert diag['optw3']['modes']['favorable_funding'] == 'live'
    assert diag['optw3']['diag']['live_rescued:favorable_funding'] == 2
    assert optw3_policy_fingerprint() != (('ws_peer_refresh', 'off'), ('peer_consensus', 'off'),
                                          ('missing_leg_ref', 'off'), ('favorable_funding', 'off'))


def test_ws_reject_fingerprint_invalidates_on_mode_toggle(monkeypatch):
    monkeypatch.setenv('CROSSEX_OPTW3_FAVORABLE_FUNDING', 'off')
    off_fp = optw3_funding_fingerprint()
    off_pol = optw3_policy_fingerprint()
    assert off_fp == ('favorable_funding', 'off')
    assert all(m == 'off' for _, m in off_pol)

    monkeypatch.setenv('CROSSEX_OPTW3_FAVORABLE_FUNDING', 'shadow')
    assert optw3_funding_fingerprint() == ('favorable_funding', 'shadow')
    assert optw3_policy_fingerprint() != off_pol

    monkeypatch.setenv('CROSSEX_OPTW3_FAVORABLE_FUNDING', 'live')
    assert optw3_funding_fingerprint() == ('favorable_funding', 'live')
    assert optw3_policy_fingerprint() != off_pol


def test_gate_c_p0_and_p1_hardening_regressions(monkeypatch):
    from tools.crossex_exec.optw3_policy import (
        evaluate_peer_consensus_5v,
        favorable_settlement_horizon_ok,
        funding_decision,
    )
    from tools.crossex_exec.liquidity import parse_batch

    eng = _bare_engine()
    inst_buy = _inst('okx', 'AT')
    inst_sell = _inst('gate', 'AT')
    limits_6 = OpeningLimits({'CROSSEX_MAX_FUNDING_DIFF_BPS_H': '6'})
    limits_2 = OpeningLimits({'CROSSEX_MAX_FUNDING_DIFF_BPS_H': '2'})
    values = dict(funding_stress_seconds=600, max_funding_diff_bps_h=6, max_funding_rate_8h=0.005,
                  min_excess_bps=10, min_target_net_bps=4, convergence_fraction=0.7,
                  maker_min_hedge_depth_mult=3, order_usd_max=15, maker_order_usd_max=15)

    # P0-4：配置收紧到 2bps/h 时，F=4 bps/h 严禁被 F 级放行！
    funding_4 = _funding_rows('-0.0016', '0.0016', next_offset=10800, max_abs_24h='0.002')
    d_tight = funding_decision(funding_4, limits_2, mode='live', now=NOW, stress_seconds=600)
    assert d_tight.allowed is False and d_tight.subreason == 'favorable_below_window'

    # P0-5：股票 / DEX / USDC 严禁申请 F 级顺风资费！
    monkeypatch.setenv('CROSSEX_OPTW3_FAVORABLE_FUNDING', 'live')
    funding_7 = _funding_rows('-0.0028', '0.0028', next_offset=10800, max_abs_24h='0.003')
    equity_buy = _inst('okx', 'AAPL', category='listed_equity')
    equity_sell = _inst('gate', 'AAPL', category='listed_equity')
    with pytest.raises(AdmissionError):
        eng._check_funding(limits_6, funding_7, values=values, now=NOW, instruments=(equity_buy, equity_sell))
    books_m = [
        Book([['99.50', '10'], ['99.49', '10']], [['99.51', '10']], NOW, NOW),
        Book([['100.00', '10'], ['99.99', '10']], [['100.01', '10']], NOW, NOW),
    ]
    res = dict(maker_leg=0, hedge_leg=1, maker_price='99.50', hedge_limit_price='99.99',
               hedge_depth_limit_price='99.99', quantity='0.1', maker_fee_rate='0.0002', hedge_fee_rate='0.0005')
    post_order = dict(role='maker_open', leg=0, quantity='0.1', price='99.50')
    with pytest.raises(AdmissionError):
        maker.release_edge(res, books_m, post_order, (equity_buy, equity_sell),
                           [dec('0.0005'), dec('0.0005')], dec('0.0002'), funding_7, dec('0'), values, limits_6, NOW)

    # P0-1：Maker 报价时无 grant（F=5），挂单放行时升至 F=7（allow_favorable=False）必须被拒！
    with pytest.raises(AdmissionError):
        maker.release_edge(res, books_m, post_order, (inst_buy, inst_sell),
                           [dec('0.0005'), dec('0.0005')], dec('0.0002'), funding_7, dec('0'), values, limits_6, NOW,
                           allow_favorable=False)

    # P0-3：A 级 live 拿到实时 -50bps 旁观行情并被严格门禁拒绝后，B 级必须用实时行情（不能退回旧的 +17bps 反向旁观）！
    monkeypatch.setenv('CROSSEX_OPTW3_WS_PEER_REFRESH', 'live')
    monkeypatch.setenv('CROSSEX_OPTW3_PEER_CONSENSUS', 'live')
    peer_bin = _inst('binance', 'AT')
    eng.market.mapping = {inst_buy.market.key: inst_buy, inst_sell.market.key: inst_sell, peer_bin.market.key: peer_bin}
    eng.ws_markets = {peer_bin.market.key: peer_bin}
    eng.ws_books = SimpleNamespace(read_books=lambda insts, now, **kw: ([_book('99.50')], None))  # 实时 -50bps 同向崩盘！
    refs_stale_opp = dict(at=NOW - 10, mids={
        'okx': '99.50', 'gate': '100.00', 'bybit': '100.00', 'bitget': '100.00', 'binance': '100.17',
    })
    with pytest.raises(AdmissionError):
        eng._check_outlier(limits_6, (inst_buy, inst_sell), [_book('99.50'), _book('100.00')], refs_stale_opp, dec('48'), NOW)

    # P1-2：三锚漂移必须同时检查 M_P 相对 M_0 <= 3bps（M_0=10000, M_C=10000, M_P=10006 -> 漂移 6bps 必拒）
    mids_mp_drift = {'okx': '9950', 'gate': '10000', 'bybit': '10000', 'bitget': '10006', 'binance': '10017'}
    ev_mp, sub_mp = evaluate_peer_consensus_5v(
        ('okx', 'gate'), [_book('9950'), _book('10000')], mids_mp_drift, dec('48'), limits_6, ref_at=NOW,
    )
    assert ev_mp is None and sub_mp == 'peer_anchor_drift_gt_3'

    # P1-3 & P1-4：缺失腿沉默证明拒绝 None/True/<=0/未来时间，且使用 quote_at 不被陈旧 closeTime 误导
    inst_aster = _inst('aster', 'AT')
    eng.market.mapping = {inst_buy.market.key: inst_buy, inst_aster.market.key: inst_aster}
    mids_3 = {'okx': dec('100'), 'binance': dec('100'), 'bybit': dec('100')}
    for bad_row in (
        dict(at=None), dict(at=True), dict(at=0), dict(at=NOW + 5),
        dict(at=NOW - 120, quote_at=NOW - 10),  # 成交额滞后 120s 但报价 10s 新鲜 -> 非静默！
    ):
        eng.market._last_ticker_rows = {inst_aster.market.key: bad_row}
        assert eng._optw3_missing_leg_proof('AT', (inst_buy, inst_aster), mids_3, NOW, {}) is None
    # parse_batch 为 binance/aster 单独保留 quote_at
    parsed = parse_batch(
        'aster',
        [dict(symbol='ATUSDT', quoteVolume='5000000', closeTime=int((NOW - 120) * 1000))],
        (inst_aster,), NOW,
        [dict(symbol='ATUSDT', bidPrice='100', askPrice='100.1', time=int((NOW - 5) * 1000))],
    )
    assert parsed[inst_aster.market.key]['at'] == pytest.approx(NOW - 120)
    assert parsed[inst_aster.market.key]['quote_at'] == pytest.approx(NOW - 5)

    # P1-1：最终时钟跨越 7800s 结算窗 -> favorable_settlement_horizon_ok 返回 False
    assert favorable_settlement_horizon_ok(funding_7, NOW, 600) is True
    assert favorable_settlement_horizon_ok(
        _funding_rows('-0.0028', '0.0028', next_offset=7799.9, max_abs_24h='0.003'), NOW, 600
    ) is False

    # P2-1：全 off 时不产生额外诊断漂移
    for k in ('CROSSEX_OPTW3_WS_PEER_REFRESH', 'CROSSEX_OPTW3_PEER_CONSENSUS',
              'CROSSEX_OPTW3_MISSING_LEG_REF', 'CROSSEX_OPTW3_FAVORABLE_FUNDING'):
        monkeypatch.setenv(k, 'off')
    eng_off = _bare_engine()
    with pytest.raises(AdmissionError):
        eng_off._check_outlier(limits_6, (inst_buy, inst_sell), [_book('99.50'), _book('100.00')], refs_stale_opp, dec('48'), NOW)
    assert not eng_off._ws_optw3_diag


def test_gate_c_round2_residuals_closed(monkeypatch):
    from tools.crossex_exec.liquidity import parse_batch

    eng = _bare_engine()
    limits_6 = OpeningLimits({'CROSSEX_MAX_FUNDING_DIFF_BPS_H': '6'})
    inst_buy = _inst('okx', 'AT')
    inst_sell = _inst('gate', 'AT')
    funding_7 = _funding_rows('-0.0028', '0.0028', next_offset=10800, max_abs_24h='0.003')
    values = dict(funding_stress_seconds=600, max_funding_diff_bps_h=6, max_funding_rate_8h=0.005,
                  min_excess_bps=10, min_target_net_bps=4, convergence_fraction=0.7,
                  maker_min_hedge_depth_mult=3, order_usd_max=15, maker_order_usd_max=15)
    books_m = [
        Book([['99.50', '10'], ['99.49', '10']], [['99.51', '10']], NOW, NOW),
        Book([['100.00', '10'], ['99.99', '10']], [['100.01', '10']], NOW, NOW),
    ]
    fees = [dec('0.0005'), dec('0.0005')]
    monkeypatch.setenv('CROSSEX_OPTW3_FAVORABLE_FUNDING', 'live')

    # R2-1：直接调用 maker.release_edge 默认禁止 F 级升级（无 allow_favorable=True、非布尔真值或无 grant 均拒绝）
    res_no_grant = dict(maker_leg=0, hedge_leg=1, maker_price='99.50', hedge_limit_price='99.99',
                        hedge_depth_limit_price='99.99', quantity='0.1', maker_fee_rate='0.0002', hedge_fee_rate='0.0005')
    res_with_grant = dict(res_no_grant, optw3_funding_grant=dict(direction='favorable', cap_bps_h='8'))
    post_order = dict(role='maker_open', leg=0, quantity='0.1', price='99.50')
    for bad_flag in (False, 'false', 1, 'true'):
        with pytest.raises(AdmissionError):
            maker.release_edge(res_with_grant, books_m, post_order, (inst_buy, inst_sell),
                               fees, dec('0.0002'), funding_7, dec('0'), values, limits_6, NOW, allow_favorable=bad_flag)
    with pytest.raises(AdmissionError):
        maker.release_edge(res_no_grant, books_m, post_order, (inst_buy, inst_sell),
                           fees, dec('0.0002'), funding_7, dec('0'), values, limits_6, NOW, allow_favorable=True)

    # R2-3 + 实盘验证：
    # 1) 独立 maker.release_edge 未传严格布尔 verified_crypto=True 时严拒原始 unconfirmed（含 XAU/OPENAI/AT）；
    # 2) 无 universe.eligibility 证明的裸 Engine 严拒原始 unconfirmed；
    # 3) 经 universe.eligibility 双腿确证为 'crypto' 时允许 Binance/Bybit/Gate/Aster 等原始 unconfirmed 加密对，但仍严拒 XAU/OPENAI/listed_equity！
    u_bybit = _inst('bybit', 'AT', category='unconfirmed')
    assert eng._optw3_cex_crypto_eligible((u_bybit, inst_sell)) is True  # eng.universe.eligibility 返回 ('crypto', ...)
    eng_no_elig = _bare_engine()
    eng_no_elig.universe = SimpleNamespace()  # 无 eligibility 证明 -> 严拒 unconfirmed
    assert eng_no_elig._optw3_cex_crypto_eligible((u_bybit, inst_sell)) is False
    # 即使 universe.eligibility 返回 crypto，XAU/OPENAI 仍被 COMMODITY/PRE_IPO 兜底拦下
    assert eng._optw3_cex_crypto_eligible((_inst('bybit', 'XAU', category='unconfirmed'), inst_sell)) is False
    assert eng._optw3_cex_crypto_eligible((_inst('bybit', 'OPENAI', category='unconfirmed'), inst_sell)) is False
    # 独立 maker.release_edge 传非布尔 truthy verified_crypto='true' / 1 仍严拒 unconfirmed
    for bad_vc in (False, 'true', 1):
        with pytest.raises(AdmissionError):
            maker.release_edge(res_with_grant, books_m, post_order, (u_bybit, inst_sell),
                               fees, dec('0.0002'), funding_7, dec('0'), values, limits_6, NOW,
                               allow_favorable=True, verified_crypto=bad_vc)
    # 显式严格布尔 verified_crypto=True（来自 Engine universe.eligibility 确证）且 allow_favorable=True + grant -> 允许！
    assert maker.release_edge(res_with_grant, books_m, post_order, (u_bybit, inst_sell),
                              fees, dec('0.0002'), funding_7, dec('0'), values, limits_6, NOW,
                              allow_favorable=True, verified_crypto=True) > 0

    # R2-3：独立 Maker 与缺 instruments 的 Engine._check_funding 严拒未分类 XAU / OPENAI 及缺失身份证明
    for sym in ('XAU', 'OPENAI'):
        u_buy = _inst('okx', sym, category='unconfirmed')
        u_sell = _inst('gate', sym, category='unconfirmed')
        res_g = dict(res_no_grant, optw3_funding_grant=dict(direction='favorable', cap_bps_h='8'))
        with pytest.raises(AdmissionError):
            maker.release_edge(res_g, books_m, post_order, (u_buy, u_sell),
                               fees, dec('0.0002'), funding_7, dec('0'), values, limits_6, NOW, allow_favorable=True)
    with pytest.raises(AdmissionError):
        eng._check_funding(limits_6, funding_7, values=values, now=NOW, instruments=None)

    # R2-4：刷新后安全剩余时间缩至 1s 时，_clamp_favorable_maker_expiry 立即收紧 expires_at
    pair_f = dict(
        optw3_funding_grant=dict(direction='favorable', cap_bps_h='8'),
        expires_at=NOW + 12.0,
        funding=_funding_rows('-0.0028', '0.0028', next_offset=7801.0, max_abs_24h='0.003'),
    )
    assert eng._clamp_favorable_maker_expiry(pair_f, values, NOW) is True
    assert pair_f['expires_at'] == pytest.approx(NOW + 1.0)
    pair_f['funding'] = _funding_rows('-0.0028', '0.0028', next_offset=7799.0, max_abs_24h='0.003')
    with pytest.raises(ValueError, match='open_gate_changed'):
        eng._clamp_favorable_maker_expiry(pair_f, values, NOW)

    # R2-6：parse_batch 丢弃异常时间/滞后 301s 成交额行后，observations 精确标为 invalid / fresh_quote，严禁触发 C 级恢复！
    inst_aster = _inst('aster', 'AT')
    eng.market.mapping = {inst_buy.market.key: inst_buy, inst_aster.market.key: inst_aster}
    mids_3 = {'okx': dec('100'), 'binance': dec('100'), 'bybit': dec('100')}
    for case_bbo, case_close, expected_status in (
        (dict(symbol='ATUSDT', bidPrice='100', askPrice='100.1', time=int((NOW + 5) * 1000)), int((NOW - 10) * 1000), 'invalid'),
        (dict(symbol='ATUSDT', bidPrice='100', askPrice='100.1', time=None), int((NOW - 10) * 1000), 'invalid'),
        (dict(symbol='ATUSDT', bidPrice='100', askPrice='100.1', time=True), int((NOW - 10) * 1000), 'invalid'),
        (dict(symbol='ATUSDT', bidPrice='100', askPrice='100.1', time=int((NOW - 5) * 1000)), int((NOW - 301) * 1000), 'fresh_quote'),
    ):
        obs = {}
        rows = parse_batch('aster', [dict(symbol='ATUSDT', quoteVolume='5000000', closeTime=case_close)],
                           (inst_aster,), NOW, [case_bbo], observations=obs)
        assert rows == {}
        assert obs[inst_aster.market.key]['status'] == expected_status
        eng.market._last_ticker_rows = rows
        eng.market._last_quote_observations = obs
        eng.market._last_quote_exchanges = frozenset(('aster',))
        assert eng._optw3_missing_leg_proof('AT', (inst_buy, inst_aster), mids_3, NOW, {}) is None

    # 畸形 BBO 批次 [{}] 或 Gate 返回 {}（非列表）均严禁被当成有效空批次触发 C 级恢复！
    obs_bad_bbo = {}
    parse_batch('aster', [dict(symbol='ATUSDT', quoteVolume='5000000', closeTime=int((NOW - 10) * 1000))],
                (inst_aster,), NOW, [{}], observations=obs_bad_bbo)
    assert obs_bad_bbo[inst_aster.market.key]['status'] == 'invalid'
    assert '__batch_invalid__:aster' in obs_bad_bbo
    obs_bad_gate = {}
    assert parse_batch('gate', {}, (_inst('gate', 'AT'),), NOW, None, observations=obs_bad_gate) == {}
    assert '__batch_invalid__:gate' in obs_bad_gate
    eng.market._last_ticker_rows = {}
    eng.market._last_quote_observations = obs_bad_bbo
    eng.market._last_quote_exchanges = frozenset()
    assert eng._optw3_missing_leg_proof('AT', (inst_buy, inst_aster), mids_3, NOW, {}) is None

    # 真正的 aster 报价静默（quote_time 150s 前，仍在 300s 内或超过 300s 均记为 stale_quote）-> 允许 C 级证明！
    obs_silent = {}
    rows_silent = parse_batch(
        'aster',
        [dict(symbol='ATUSDT', quoteVolume='5000000', closeTime=int((NOW - 150) * 1000))],
        (inst_aster,), NOW,
        [dict(symbol='ATUSDT', bidPrice='100', askPrice='100.1', time=int((NOW - 150) * 1000))],
        observations=obs_silent,
    )
    assert obs_silent[inst_aster.market.key]['status'] == 'stale_quote'
    eng.market._last_ticker_rows = rows_silent
    eng.market._last_quote_observations = obs_silent
    eng.market._last_quote_exchanges = frozenset(('aster',))
    proof_ok = eng._optw3_missing_leg_proof('AT', (inst_buy, inst_aster), mids_3, NOW, {})
    assert proof_ok is not None and proof_ok['silent_confirmed'] is True


