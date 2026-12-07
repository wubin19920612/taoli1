"""期权雷达二期 M2 三大套利扫描纯函数引擎离线单测（含三大核心验收反例）。"""

from decimal import Decimal

import pytest

from app.models.options_arb import (
    CalendarArbParams,
    CrossArbParams,
    ParityArbParams,
    PerpLegSummary,
)
from app.models.options_put import ChainSnapshot, Instrument, Quote
from app.services.options import arb_calendar
from app.services.options.arb_calendar import _t1_pnl, build_calendar_arb
from app.services.options.arb_cross import build_cross_exchange_arb
from app.services.options.arb_parity import build_parity_perp_arb
from app.services.options.common import bs_option_price, calc_open_fee, resolve_fee_schedule

D = Decimal
DEFAULT_UNIT = D(1)
DEFAULT_INDEX_PRICE = D(54000)
DAY_MS = 86_400_000
NOW_MS = 1_765_000_000_000  # 固定基准时间戳（无 I/O 确定性测试）


def _make_quote(
    *,
    symbol: str,
    side: str,
    expiry_ms: int,
    strike: Decimal,
    bid: Decimal,
    ask: Decimal,
    unit: Decimal = DEFAULT_UNIT,
    settlement_type: str = "linear",
    settle_currency: str = "USDT",
    quote_currency: str = "USDT",
    native_tick_size: Decimal | None = None,
    native_bid: Decimal | None = None,
    native_ask: Decimal | None = None,
    mark_iv: float | None = 0.60,
    bid_iv: float | None = 0.59,
    ask_iv: float | None = 0.61,
    delta: float | None = None,
    theta: float | None = None,
    vega: float | None = None,
    forward_price: Decimal | None = None,
) -> Quote:
    inst = Instrument(
        symbol=symbol,
        side=side,  # type: ignore[arg-type]
        expiry_ms=expiry_ms,
        strike=strike,
        unit=unit,
        min_qty=unit,
        max_qty=D(1000),
        step_size=unit,
        tick_size=D("0.5"),
        settlement_type=settlement_type,  # type: ignore[arg-type]
        settle_currency=settle_currency,
        quote_currency=quote_currency,
        native_tick_size=native_tick_size,
    )
    return Quote(
        instrument=inst,
        bid=bid,
        ask=ask,
        mark=(bid + ask) / D(2),
        mark_iv=mark_iv,
        bid_iv=bid_iv,
        ask_iv=ask_iv,
        delta=delta,
        theta=theta,
        vega=vega,
        native_bid=native_bid,
        native_ask=native_ask,
        forward_price=forward_price,
    )


def _make_chain(
    *,
    exchange: str,
    underlying: str = "BTC",
    as_of_ms: int = NOW_MS - 1_000,
    index_price: Decimal = DEFAULT_INDEX_PRICE,
    quotes: tuple[Quote, ...] = (),
    partial_warnings: tuple[str, ...] = (),
) -> ChainSnapshot:
    return ChainSnapshot(
        exchange=exchange,
        underlying=underlying,
        as_of_ms=as_of_ms,
        index_price=index_price,
        index_time_ms=as_of_ms,
        quotes=quotes,
        partial_warnings=partial_warnings,
    )


def test_counterexample_1_okx_inverse_parity_scale_q_and_roundtrip_fee() -> None:
    """反例 1：OKX 反向合成 q = 1 - d != 1、永续双边费按 2*q 计且缺资费不填 0。"""
    expiry_ms = NOW_MS + 7 * DAY_MS
    spot = D(54000)
    strike = D(50000)
    perp_ask = D(55000)
    perp_bid = D(54990)

    # C_native_bid=0.15, P_native_ask=0.05 => d=0.10, q=0.90, F=50000/0.90=55555.5555...
    call_q = _make_quote(
        symbol="BTC-USD-261214-50000-C",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=strike,
        bid=D("0.15") * spot,
        ask=D("0.152") * spot,
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_tick_size=D("0.0005"),
        native_bid=D("0.15"),
        native_ask=D("0.152"),
        forward_price=D(55400),
    )
    put_q = _make_quote(
        symbol="BTC-USD-261214-50000-P",
        side="PUT",
        expiry_ms=expiry_ms,
        strike=strike,
        bid=D("0.049") * spot,
        ask=D("0.05") * spot,
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_tick_size=D("0.0005"),
        native_bid=D("0.049"),
        native_ask=D("0.05"),
        forward_price=D(55400),
    )
    snap = _make_chain(
        exchange="okx",
        underlying="BTC",
        as_of_ms=NOW_MS - 2_000,
        index_price=spot,
        quotes=(call_q, put_q),
    )
    perp = PerpLegSummary(
        exchange="okx",
        underlying="BTC",
        symbol="BTC-USDT-SWAP",
        bid=perp_bid,
        ask=perp_ask,
        bbo_as_of_ms=NOW_MS - 1_500,
        funding_rate=None,
        funding_interval_hours=None,
        funding_apr_pct=None,
        funding_as_of_ms=None,
    )

    resp = build_parity_perp_arb(
        snapshot=snap,
        perp=perp,
        params=ParityArbParams(exchange="okx", underlying="BTC", perp_fee_rate=D("0.0005")),
        now_ms=NOW_MS,
    )

    assert resp.summary.freshness_ok is True
    short_cand = next(c for c in resp.opportunities if c.direction == "short_syn_long_perp")
    assert short_cand.executable_flag is True
    assert short_cand.hedge_perp_qty_per_coin == D("0.90")

    expected_syn_fwd = strike / D("0.90")
    assert abs(short_cand.synthetic_forward_usd - expected_syn_fwd) < D("1e-20")

    # 反向毛基差 = q * (F - perp_ask) = 0.90 * (50000/0.90 - 55000) = 500（不是 555.55...）
    expected_gross = D("0.90") * (expected_syn_fwd - perp_ask)
    assert abs(short_cand.gross_basis_usd - expected_gross) < D("1e-20")
    assert abs(short_cand.gross_basis_usd - D(500)) < D("1e-20")

    # 永续双边费严格按 2 * q * perp_ask * perp_fee_rate = 49.5（不是按 1 币算的 55）
    expected_perp_fee = D(2) * D("0.90") * perp_ask * D("0.0005")
    assert short_cand.perp_roundtrip_fee_usd == expected_perp_fee
    assert short_cand.perp_roundtrip_fee_usd == D("49.5")

    # 验证 7 天期永续平仓费确实计入，不虚高年化
    fee_rate, fee_cap = resolve_fee_schedule("okx")
    c_fee, _, _, _ = calc_open_fee(
        spot=spot,
        unit=D(1),
        price_usd=call_q.bid or D(0),
        fee_rate=fee_rate,
        fee_cap_ratio=fee_cap,
        settlement_type="inverse",
        native_price=D("0.15"),
    )
    p_fee, _, _, _ = calc_open_fee(
        spot=spot,
        unit=D(1),
        price_usd=put_q.ask or D(0),
        fee_rate=fee_rate,
        fee_cap_ratio=fee_cap,
        settlement_type="inverse",
        native_price=D("0.05"),
    )
    assert short_cand.total_est_fee_usd == c_fee + p_fee + expected_perp_fee
    notional = D("0.90") * perp_ask
    one_side_fee_only_net = expected_gross - (c_fee + p_fee + expected_perp_fee / D(2))
    inflated_apr = (one_side_fee_only_net / notional) * D(100) * (D(365) / D(7))
    expected_apr = (short_cand.net_basis_usd / notional) * D(100) * (D(365) / D(7))
    assert abs(short_cand.basis_net_apr_pct - expected_apr) < D("1e-18")
    assert inflated_apr - short_cand.basis_net_apr_pct > D("2.5")

    # 缺资费时绝不填 0，combined_ref_apr_pct 必须为 None
    assert short_cand.perp_funding_effect_apr_pct is None
    assert short_cand.combined_ref_apr_pct is None
    assert resp.summary.best_combined_ref_apr_pct is None
    assert any("资金费率暂缺" in note for note in short_cand.risk_notes)
    assert any("0.9000 币线性永续" in note for note in short_cand.risk_notes)
    assert any("行权费" in note for note in short_cand.risk_notes)


def test_counterexample_2_calendar_entry_credit_and_short_leg_intrinsic() -> None:
    """反例 2：日历 entry_credit 语义与含近月短腿内在价值的 T1 估值及 Vol Crush。"""
    spot = D(60000)
    strike_credit = D(60000)
    strike_debit = D(62000)
    near_exp = NOW_MS + 7 * DAY_MS
    far_exp = NOW_MS + 35 * DAY_MS

    # 场景 A：开仓净收款（near_bid > far_ask + fees）=> entry_credit=True, base_roi_pct=None
    near_credit = _make_quote(
        symbol="BTC-261214-60000-C",
        side="CALL",
        expiry_ms=near_exp,
        strike=strike_credit,
        bid=D(2600),
        ask=D(2650),
        bid_iv=0.80,
        ask_iv=0.82,
        mark_iv=0.81,
        delta=0.52,
        theta=-90.0,
        vega=25.0,
    )
    far_credit = _make_quote(
        symbol="BTC-270111-60000-C",
        side="CALL",
        expiry_ms=far_exp,
        strike=strike_credit,
        bid=D(2450),
        ask=D(2500),
        bid_iv=0.54,
        ask_iv=0.56,
        mark_iv=0.55,
        delta=0.55,
        theta=-45.0,
        vega=62.0,
    )

    # 场景 B：正常净付出（net_debit > 0）的倒挂 Call 日历，验证 S >> K 时因扣除近月短腿内在价值转负
    near_debit = _make_quote(
        symbol="BTC-261214-62000-C",
        side="CALL",
        expiry_ms=near_exp,
        strike=strike_debit,
        bid=D(1500),
        ask=D(1530),
        bid_iv=0.78,
        ask_iv=0.80,
        mark_iv=0.79,
        delta=0.42,
        theta=-80.0,
        vega=24.0,
    )
    far_debit = _make_quote(
        symbol="BTC-270111-62000-C",
        side="CALL",
        expiry_ms=far_exp,
        strike=strike_debit,
        bid=D(2950),
        ask=D(3000),
        bid_iv=0.58,
        ask_iv=0.60,
        mark_iv=0.59,
        delta=0.49,
        theta=-42.0,
        vega=60.0,
    )

    snap = _make_chain(
        exchange="binance",
        underlying="BTC",
        as_of_ms=NOW_MS - 1_000,
        index_price=spot,
        quotes=(near_credit, far_credit, near_debit, far_debit),
    )

    resp = build_calendar_arb(
        snapshot=snap,
        params=CalendarArbParams(exchange="binance", underlying="BTC"),
        now_ms=NOW_MS,
    )

    assert resp.summary.freshness_ok is True
    assert resp.summary.entry_credit_count == 1
    assert "无风险硬套利" not in resp.risk_disclaimer

    cand_credit = next(c for c in resp.opportunities if c.strike == strike_credit)
    assert cand_credit.entry_credit is True
    assert cand_credit.net_debit_per_contract_usd < 0
    assert cand_credit.base_roi_pct is None
    # 无穿零根时绝不把搜索端点 0.25*K / 2.5*K 冒充盈亏平衡价
    assert cand_credit.breakeven_low_usd is None
    assert cand_credit.breakeven_high_usd is None
    assert cand_credit.breakeven_status == "unbounded_in_range"
    assert all("无风险硬套利" not in note for note in cand_credit.risk_notes)

    cand_debit = next(c for c in resp.opportunities if c.strike == strike_debit)
    assert cand_debit.entry_credit is False
    assert cand_debit.net_debit_per_contract_usd > 0
    assert cand_debit.base_far_iv_used == pytest.approx(0.59)
    assert cand_debit.scenario_pnl_at_k_base_usd is not None
    assert cand_debit.scenario_pnl_at_k_iv_down_5_usd is not None
    assert cand_debit.scenario_pnl_at_k_iv_down_10_usd is not None
    # Vol Crush -5pp / -10pp 情景严格递减
    assert (
        cand_debit.scenario_pnl_at_k_base_usd
        > cand_debit.scenario_pnl_at_k_iv_down_5_usd
        > cand_debit.scenario_pnl_at_k_iv_down_10_usd
    )
    assert cand_debit.base_roi_pct is not None
    expected_roi = (
        cand_debit.scenario_pnl_at_k_base_usd / cand_debit.net_debit_per_contract_usd * D(100)
    )
    assert abs(cand_debit.base_roi_pct - expected_roi) < D("1e-12")

    # 标的大幅涨破 K 时必须扣除近月 Call 内在价值，导致右侧穿零并精确求得 breakeven_high_usd
    assert cand_debit.breakeven_status == "bounded"
    assert cand_debit.breakeven_low_usd is not None
    assert cand_debit.breakeven_high_usd is not None
    assert cand_debit.breakeven_low_usd < strike_debit < cand_debit.breakeven_high_usd
    assert cand_debit.profit_zone_width_pct is not None and cand_debit.profit_zone_width_pct > 0

    t_rem = (far_exp - near_exp) / (DAY_MS * 365.0)
    deep_itm_pnl = _t1_pnl(
        side="CALL",
        spot_price=float(strike_debit) * 2.0,
        strike=float(strike_debit),
        t_rem_years=t_rem,
        sigma=0.59,
        unit_f=1.0,
        net_debit_f=float(cand_debit.net_debit_per_contract_usd),
    )
    assert deep_itm_pnl is not None and deep_itm_pnl < 0.0

    # 验证右侧盈亏平衡点确实贴近零点且右侧之外转负
    pnl_at_be_high = _t1_pnl(
        side="CALL",
        spot_price=float(cand_debit.breakeven_high_usd),
        strike=float(strike_debit),
        t_rem_years=t_rem,
        sigma=0.59,
        unit_f=1.0,
        net_debit_f=float(cand_debit.net_debit_per_contract_usd),
    )
    assert pnl_at_be_high is not None and abs(pnl_at_be_high) < 2.0
    pnl_above_be_high = _t1_pnl(
        side="CALL",
        spot_price=float(cand_debit.breakeven_high_usd) * 1.05,
        strike=float(strike_debit),
        t_rem_years=t_rem,
        sigma=0.59,
        unit_f=1.0,
        net_debit_f=float(cand_debit.net_debit_per_contract_usd),
    )
    assert pnl_above_be_high is not None and pnl_above_be_high < 0.0

    # 额外核对：净成本恰好为 0 且远端 BS 下溢成 0.0 时，不将左边界误判为盈亏平衡点
    zero_near = _make_quote(
        symbol="BTC-261214-60000-C",
        side="CALL",
        expiry_ms=near_exp,
        strike=D(60000),
        bid=D(2000),
        ask=D(2020),
        bid_iv=0.40,
        ask_iv=0.41,
        mark_iv=0.40,
    )
    # 令 fee_rate=0 以便精确构造 net_debit == 0
    zero_far = _make_quote(
        symbol="BTC-270111-60000-C",
        side="CALL",
        expiry_ms=far_exp,
        strike=D(60000),
        bid=D(1980),
        ask=D(2000),
        bid_iv=0.25,
        ask_iv=0.26,
        mark_iv=0.25,
    )
    zero_resp = build_calendar_arb(
        snapshot=_make_chain(
            exchange="binance",
            as_of_ms=NOW_MS - 1_000,
            index_price=spot,
            quotes=(zero_near, zero_far),
        ),
        params=CalendarArbParams(
            exchange="binance",
            underlying="BTC",
            fee_rate=D(0),
            fee_cap_ratio=D(0),
        ),
        now_ms=NOW_MS,
    )
    assert len(zero_resp.opportunities) == 1
    zero_cand = zero_resp.opportunities[0]
    assert zero_cand.net_debit_per_contract_usd == D(0)
    assert zero_cand.entry_credit is True
    assert zero_cand.base_roi_pct is None
    assert zero_cand.breakeven_low_usd is None
    assert zero_cand.breakeven_high_usd is None
    assert zero_cand.breakeven_status == "unbounded_in_range"


def test_counterexample_3_stale_both_legs_close_gap_blocked() -> None:
    """反例 3：双腿快照时间差仅 1s 但均滞后 45s（或晚于未来 +5s）必须拦截。"""
    expiry_ms = NOW_MS + 14 * DAY_MS
    spot = D(60000)

    bn_q = _make_quote(
        symbol="BTC-261221-60000-C",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(60000),
        bid=D(3200),
        ask=D(3250),
        delta=0.50,
    )
    okx_q = _make_quote(
        symbol="BTC-USD-261221-60000-C",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(60000),
        bid=D(2950),
        ask=D(3000),
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D(2950) / spot,
        native_ask=D(3000) / spot,
        delta=0.50,
    )

    # 1) 跨所：双腿互差仅 1s，但分别滞后 45s 与 44s
    cross_resp = build_cross_exchange_arb(
        underlying="BTC",
        params=CrossArbParams(underlying="BTC"),
        binance_chain=_make_chain(
            exchange="binance",
            as_of_ms=NOW_MS - 45_000,
            index_price=spot,
            quotes=(bn_q,),
        ),
        okx_chain=_make_chain(
            exchange="okx",
            as_of_ms=NOW_MS - 44_000,
            index_price=spot,
            quotes=(okx_q,),
        ),
        now_ms=NOW_MS,
        stale=False,
    )
    assert cross_resp.summary.snapshot_gap_ms == 1_000
    assert cross_resp.summary.freshness_ok is False
    assert cross_resp.summary.freshness_reason is not None
    assert "滞后" in cross_resp.summary.freshness_reason
    assert len(cross_resp.opportunities) >= 1
    assert all(c.executable_flag is False for c in cross_resp.opportunities)
    assert all(
        any("不可执行" in note for note in c.risk_notes) for c in cross_resp.opportunities
    )

    # 2) 跨所：双腿均超前未来 10s（互差 0s，晚于 now_ms + 5_000）也必须拦截
    future_cross = build_cross_exchange_arb(
        underlying="BTC",
        params=CrossArbParams(underlying="BTC"),
        binance_chain=_make_chain(
            exchange="binance",
            as_of_ms=NOW_MS + 10_000,
            index_price=spot,
            quotes=(bn_q,),
        ),
        okx_chain=_make_chain(
            exchange="okx",
            as_of_ms=NOW_MS + 10_000,
            index_price=spot,
            quotes=(okx_q,),
        ),
        now_ms=NOW_MS,
        stale=False,
    )
    assert future_cross.summary.freshness_ok is False
    assert future_cross.summary.freshness_reason is not None
    assert all(c.executable_flag is False for c in future_cross.opportunities)

    # 3) 平价：期权链滞后 45s、永续滞后 44s（互差仅 1s）同样拦截
    bn_put = _make_quote(
        symbol="BTC-261221-60000-P",
        side="PUT",
        expiry_ms=expiry_ms,
        strike=D(60000),
        bid=D(2700),
        ask=D(2750),
        delta=-0.50,
    )
    perp_old = PerpLegSummary(
        exchange="binance",
        underlying="BTC",
        symbol="BTCUSDT",
        bid=D(60200),
        ask=D(60210),
        bbo_as_of_ms=NOW_MS - 44_000,
        funding_apr_pct=10.0,
        funding_as_of_ms=NOW_MS - 44_000,
    )
    parity_resp = build_parity_perp_arb(
        snapshot=_make_chain(
            exchange="binance",
            as_of_ms=NOW_MS - 45_000,
            index_price=spot,
            quotes=(bn_q, bn_put),
        ),
        perp=perp_old,
        params=ParityArbParams(exchange="binance", underlying="BTC"),
        now_ms=NOW_MS,
        stale=False,
        perp_stale=False,
    )
    assert parity_resp.summary.freshness_ok is False
    assert parity_resp.summary.freshness_reason is not None
    assert "滞后" in parity_resp.summary.freshness_reason
    assert len(parity_resp.opportunities) == 2
    assert all(c.executable_flag is False for c in parity_resp.opportunities)

    # 4) 日历：快照滞后 45s 也标记 freshness_ok=False
    cal_resp = build_calendar_arb(
        snapshot=_make_chain(
            exchange="binance",
            as_of_ms=NOW_MS - 45_000,
            index_price=spot,
            quotes=(bn_q,),
        ),
        params=CalendarArbParams(exchange="binance", underlying="BTC"),
        now_ms=NOW_MS,
        stale=False,
    )
    assert cal_resp.summary.freshness_ok is False
    assert cal_resp.summary.freshness_reason is not None
    assert "滞后" in cal_resp.summary.freshness_reason


def test_cross_arb_signed_coin_flow_and_fx_hedge_fee() -> None:
    """验证跨所有符号 OKX 币现金流（买负卖正）、换汇成本与 dte < 0.25 年化置 None。"""
    spot = D(60000)
    exp_normal = NOW_MS + 10 * DAY_MS
    exp_ultra_short = NOW_MS + int(0.10 * DAY_MS)  # 0.10 天 < 0.25 天

    # 合约 1：sell_binance_buy_okx 有正净边际（买 OKX => okx_signed_coin_flow < 0）
    bn_c1 = _make_quote(
        symbol="BTC-261217-60000-C",
        side="CALL",
        expiry_ms=exp_normal,
        strike=D(60000),
        bid=D(3300),
        ask=D(3350),
        mark_iv=0.68,
        delta=0.50,
    )
    okx_c1 = _make_quote(
        symbol="BTC-USD-261217-60000-C",
        side="CALL",
        expiry_ms=exp_normal,
        strike=D(60000),
        bid=D(2950),
        ask=D(3000),
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.049"),
        native_ask=D("0.050"),
        mark_iv=0.60,
        delta=0.50,
    )
    # 合约 2：sell_okx_buy_binance 有正净边际（卖 OKX => okx_signed_coin_flow > 0），且 dte < 0.25
    bn_c2 = _make_quote(
        symbol="BTC-261207-60000-P",
        side="PUT",
        expiry_ms=exp_ultra_short,
        strike=D(60000),
        bid=D(580),
        ask=D(600),
        mark_iv=0.55,
        delta=-0.48,
    )
    okx_c2 = _make_quote(
        symbol="BTC-USD-261207-60000-P",
        side="PUT",
        expiry_ms=exp_ultra_short,
        strike=D(60000),
        bid=D(840),
        ask=D(860),
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.014"),
        native_ask=D("0.0143"),
        mark_iv=0.70,
        delta=-0.48,
    )

    resp = build_cross_exchange_arb(
        underlying="BTC",
        params=CrossArbParams(
            underlying="BTC",
            min_dte_days=0,
            max_dte_days=30,
            spot_hedge_fee_rate=D("0.001"),
            min_net_edge_usd=D(0),
        ),
        binance_chain=_make_chain(
            exchange="binance",
            as_of_ms=NOW_MS - 1_000,
            index_price=spot,
            quotes=(bn_c1, bn_c2),
        ),
        okx_chain=_make_chain(
            exchange="okx",
            as_of_ms=NOW_MS - 1_500,
            index_price=spot,
            quotes=(okx_c1, okx_c2),
        ),
        now_ms=NOW_MS,
    )

    assert resp.summary.freshness_ok is True
    assert resp.summary.matched_count == 2
    assert resp.summary.positive_hedged_edge_count == 2

    buy_okx = next(c for c in resp.opportunities if c.direction == "sell_binance_buy_okx")
    okx_rate, okx_cap = resolve_fee_schedule("okx")
    _, buy_okx_fee_native, _, _ = calc_open_fee(
        spot=spot,
        unit=D(1),
        price_usd=D("0.050") * spot,
        fee_rate=okx_rate,
        fee_cap_ratio=okx_cap,
        settlement_type="inverse",
        native_price=D("0.050"),
    )
    assert buy_okx_fee_native == D("0.0003")
    expected_buy_flow = -D("0.050") - buy_okx_fee_native
    assert buy_okx.okx_signed_coin_flow == expected_buy_flow
    assert buy_okx.spot_1pct_coin_exposure_usd == abs(expected_buy_flow) * spot * D("0.01")
    assert buy_okx.spot_fx_hedge_fee_usd == abs(expected_buy_flow) * spot * D("0.001")
    assert buy_okx.gross_spread_usd == D(300)
    assert buy_okx.net_open_edge_usd == (
        buy_okx.gross_spread_usd - buy_okx.sell_open_fee_usd - buy_okx.buy_open_fee_usd
    )
    assert buy_okx.spot_hedged_edge_usd == buy_okx.net_open_edge_usd - buy_okx.spot_fx_hedge_fee_usd
    assert buy_okx.est_ref_apr_pct is not None and buy_okx.est_ref_apr_pct > 0
    assert buy_okx.iv_diff_pts == pytest.approx(0.08)
    assert any("未计现货实际买卖盘点差" in note for note in buy_okx.risk_notes)

    sell_okx = next(c for c in resp.opportunities if c.direction == "sell_okx_buy_binance")
    _, sell_okx_fee_native, _, _ = calc_open_fee(
        spot=spot,
        unit=D(1),
        price_usd=D("0.014") * spot,
        fee_rate=okx_rate,
        fee_cap_ratio=okx_cap,
        settlement_type="inverse",
        native_price=D("0.014"),
    )
    assert sell_okx_fee_native == D("0.0003")
    expected_sell_flow = D("0.014") - sell_okx_fee_native
    assert sell_okx.okx_signed_coin_flow == expected_sell_flow
    assert sell_okx.spot_fx_hedge_fee_usd == abs(expected_sell_flow) * spot * D("0.001")
    assert sell_okx.net_open_edge_usd == (
        sell_okx.gross_spread_usd - sell_okx.sell_open_fee_usd - sell_okx.buy_open_fee_usd
    )
    assert sell_okx.est_ref_apr_pct is None  # dte = 0.10 < 0.25


def test_cross_arb_max_coin_exposure_blocks_deep_itm() -> None:
    """验证 max_coin_exposure 默认 0.25 拦截深度实值高币敞口伪套利。"""
    spot = D(60000)
    expiry_ms = NOW_MS + 14 * DAY_MS
    bn_deep = _make_quote(
        symbol="BTC-261221-35000-C",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(35000),
        bid=D(25800),
        ask=D(25900),
        delta=0.60,  # 放宽 delta 检查以单独验证 max_coin_exposure 拦截
    )
    okx_deep = _make_quote(
        symbol="BTC-USD-261221-35000-C",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(35000),
        bid=D(25100),
        ask=D(25200),
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.418"),
        native_ask=D("0.420"),  # 币敞口 0.42 > 默认上限 0.25
        delta=0.60,
    )
    bn_chain = _make_chain(exchange="binance", index_price=spot, quotes=(bn_deep,))
    okx_chain = _make_chain(exchange="okx", index_price=spot, quotes=(okx_deep,))

    blocked = build_cross_exchange_arb(
        underlying="BTC",
        params=CrossArbParams(underlying="BTC", max_coin_exposure=D("0.25")),
        binance_chain=bn_chain,
        okx_chain=okx_chain,
        now_ms=NOW_MS,
    )
    assert blocked.opportunities == []

    allowed = build_cross_exchange_arb(
        underlying="BTC",
        params=CrossArbParams(underlying="BTC", max_coin_exposure=D("0.50")),
        binance_chain=bn_chain,
        okx_chain=okx_chain,
        now_ms=NOW_MS,
    )
    assert len(allowed.opportunities) == 1
    assert allowed.opportunities[0].okx_signed_coin_flow == D("-0.4203")


def test_cross_arb_duplicate_key_disambiguation_and_identity_mismatch() -> None:
    """验证单所重复键整键跳过并告警，以及快照身份不匹配忽略。"""
    spot = D(60000)
    expiry_ms = NOW_MS + 10 * DAY_MS

    bn_dup1 = _make_quote(
        symbol="BTC-261217-60000-C-A",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(60000),
        bid=D(3400),
        ask=D(3450),
        delta=0.50,
    )
    bn_dup2 = _make_quote(
        symbol="BTC-261217-60000-C-B",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(60000),
        bid=D(3410),
        ask=D(3460),
        delta=0.50,
    )
    bn_ok = _make_quote(
        symbol="BTC-261217-62000-C",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(62000),
        bid=D(2400),
        ask=D(2440),
        delta=0.40,
    )
    okx_dup_target = _make_quote(
        symbol="BTC-USD-261217-60000-C",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(60000),
        bid=D(2900),
        ask=D(2950),
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.048"),
        native_ask=D("0.049"),
        delta=0.50,
    )
    okx_ok = _make_quote(
        symbol="BTC-USD-261217-62000-C",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(62000),
        bid=D(2050),
        ask=D(2100),
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.034"),
        native_ask=D("0.035"),
        delta=0.40,
    )

    resp = build_cross_exchange_arb(
        underlying="BTC",
        params=CrossArbParams(underlying="BTC"),
        binance_chain=_make_chain(
            exchange="binance",
            index_price=spot,
            quotes=(bn_dup1, bn_dup2, bn_ok),
        ),
        okx_chain=_make_chain(
            exchange="okx",
            index_price=spot,
            quotes=(okx_dup_target, okx_ok),
        ),
        now_ms=NOW_MS,
    )
    assert len(resp.opportunities) == 1
    assert resp.opportunities[0].strike == D(62000)
    assert any("重复合约键" in w for w in resp.partial_warnings)

    # 身份不匹配（传入 ETH 链给 BTC 请求）
    mismatch = build_cross_exchange_arb(
        underlying="BTC",
        params=CrossArbParams(underlying="BTC"),
        binance_chain=_make_chain(exchange="binance", underlying="ETH", index_price=D(3000)),
        okx_chain=_make_chain(exchange="okx", underlying="BTC", index_price=spot, quotes=(okx_ok,)),
        now_ms=NOW_MS,
    )
    assert mismatch.summary.freshness_ok is False
    assert mismatch.opportunities == []
    assert any("身份不匹配" in w for w in mismatch.partial_warnings)


def test_cross_arb_top40_streaming_and_deterministic_sort() -> None:
    """验证跨所引擎流式裁剪 Top 40 及确定性排序与全量汇总。"""
    spot = D(60000)
    expiry_ms = NOW_MS + 15 * DAY_MS
    bn_quotes: list[Quote] = []
    okx_quotes: list[Quote] = []

    for idx in range(55):
        strike = D(55000 + idx * 100)
        # 故意构造每 2 个合约具有完全相同毛利以检验确定性破平局
        edge_bonus = D((idx // 2) * 15)
        bn_quotes.append(
            _make_quote(
                symbol=f"BTC-261222-{strike}-C",
                side="CALL",
                expiry_ms=expiry_ms,
                strike=strike,
                bid=D(2500) + edge_bonus,
                ask=D(2540) + edge_bonus,
                delta=0.45,
            )
        )
        okx_quotes.append(
            _make_quote(
                symbol=f"BTC-USD-261222-{strike}-C",
                side="CALL",
                expiry_ms=expiry_ms,
                strike=strike,
                bid=D(2180),
                ask=D(2200),
                unit=D("0.01"),
                settlement_type="inverse",
                settle_currency="BTC",
                quote_currency="BTC",
                native_bid=D("0.036"),
                native_ask=D("0.0367"),
                delta=0.45,
            )
        )

    resp = build_cross_exchange_arb(
        underlying="BTC",
        params=CrossArbParams(underlying="BTC", min_net_edge_usd=D(0)),
        binance_chain=_make_chain(exchange="binance", index_price=spot, quotes=tuple(bn_quotes)),
        okx_chain=_make_chain(exchange="okx", index_price=spot, quotes=tuple(okx_quotes)),
        now_ms=NOW_MS,
    )
    assert resp.summary.matched_count == 55
    assert resp.summary.positive_hedged_edge_count == 55
    assert len(resp.opportunities) == 40
    assert resp.summary.max_spot_hedged_edge_usd == resp.opportunities[0].spot_hedged_edge_usd

    sort_keys = [
        (not c.executable_flag, -c.spot_hedged_edge_usd, c.expiry_ms, c.strike, c.side, c.direction)
        for c in resp.opportunities
    ]
    assert sort_keys == sorted(sort_keys)


def test_parity_binance_linear_both_directions_and_funding() -> None:
    """验证 Binance 正向平价双方向、资金费符号与重复键消歧。"""
    spot = D(60000)
    expiry_ms = NOW_MS + 14 * DAY_MS

    call_q = _make_quote(
        symbol="BTC-261221-60000-C",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(60000),
        bid=D(3300),
        ask=D(3340),
    )
    put_q = _make_quote(
        symbol="BTC-261221-60000-P",
        side="PUT",
        expiry_ms=expiry_ms,
        strike=D(60000),
        bid=D(2700),
        ask=D(2740),
    )
    # 故意混入一组重复执行价以测试消歧
    dup_c1 = _make_quote(
        symbol="BTC-261221-61000-C-1",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(61000),
        bid=D(2500),
        ask=D(2540),
    )
    dup_c2 = _make_quote(
        symbol="BTC-261221-61000-C-2",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(61000),
        bid=D(2510),
        ask=D(2550),
    )
    dup_p = _make_quote(
        symbol="BTC-261221-61000-P",
        side="PUT",
        expiry_ms=expiry_ms,
        strike=D(61000),
        bid=D(3200),
        ask=D(3240),
    )

    perp = PerpLegSummary(
        exchange="binance",
        underlying="BTC",
        symbol="BTCUSDT",
        bid=D(60100),
        ask=D(60110),
        bbo_as_of_ms=NOW_MS - 1_000,
        funding_rate=0.0001,
        funding_interval_hours=8,
        funding_apr_pct=10.95,
        funding_as_of_ms=NOW_MS - 1_000,
    )

    resp = build_parity_perp_arb(
        snapshot=_make_chain(
            exchange="binance",
            as_of_ms=NOW_MS - 1_200,
            index_price=spot,
            quotes=(call_q, put_q, dup_c1, dup_c2, dup_p),
        ),
        perp=perp,
        params=ParityArbParams(exchange="binance", underlying="BTC"),
        now_ms=NOW_MS,
    )

    assert resp.summary.freshness_ok is True
    assert resp.summary.evaluated_pairs == 1
    assert any("重复合约键" in w for w in resp.partial_warnings)
    assert len(resp.opportunities) == 2

    short_c = next(c for c in resp.opportunities if c.direction == "short_syn_long_perp")
    assert short_c.hedge_perp_qty_per_coin == D(1)
    assert short_c.synthetic_forward_usd == D(60000) + D(3300) - D(2740)
    assert short_c.gross_basis_usd == short_c.synthetic_forward_usd - D(60110)
    assert short_c.perp_funding_effect_apr_pct == pytest.approx(-10.95)
    assert short_c.combined_ref_apr_pct == pytest.approx(float(short_c.basis_net_apr_pct) - 10.95)
    assert short_c.tick_sensitivity_usd is None

    long_c = next(c for c in resp.opportunities if c.direction == "long_syn_short_perp")
    assert long_c.hedge_perp_qty_per_coin == D(1)
    assert long_c.synthetic_forward_usd == D(60000) + D(3340) - D(2700)
    assert long_c.gross_basis_usd == D(60100) - long_c.synthetic_forward_usd
    assert long_c.perp_funding_effect_apr_pct == pytest.approx(10.95)
    assert long_c.combined_ref_apr_pct == pytest.approx(float(long_c.basis_net_apr_pct) + 10.95)


def test_parity_okx_inverse_q_bounds_and_tick_sensitivity() -> None:
    """验证 OKX 反向 q 越界拦截（<0.2 / >2.0）、1-tick 敏感度与 Top 40 裁剪。"""
    spot = D(60000)
    expiry_ms = NOW_MS + 14 * DAY_MS
    ntick = D("0.0005")

    # 越界 1：d = 0.85 => q = 0.15 < 0.2，必须拦截
    low_q_c = _make_quote(
        symbol="BTC-USD-261221-58000-C",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(58000),
        bid=D(51000),
        ask=D(51500),
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_tick_size=ntick,
        native_bid=D("0.86"),
        native_ask=D("0.87"),
    )
    low_q_p = _make_quote(
        symbol="BTC-USD-261221-58000-P",
        side="PUT",
        expiry_ms=expiry_ms,
        strike=D(58000),
        bid=D(590),
        ask=D(600),
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_tick_size=ntick,
        native_bid=D("0.0098"),
        native_ask=D("0.01"),
    )

    # 越界 2：d = -1.10 => q = 2.10 > 2.0，必须拦截
    high_q_c = _make_quote(
        symbol="BTC-USD-261221-59000-C",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(59000),
        bid=D(600),
        ask=D(610),
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_tick_size=ntick,
        native_bid=D("0.01"),
        native_ask=D("0.0102"),
    )
    high_q_p = _make_quote(
        symbol="BTC-USD-261221-59000-P",
        side="PUT",
        expiry_ms=expiry_ms,
        strike=D(59000),
        bid=D(66600),
        ask=D(67200),
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_tick_size=ntick,
        native_bid=D("1.11"),
        native_ask=D("1.12"),
    )

    # 正常样本 25 对（50 个方向候选）用于检验 tick_sensitivity 与 Top 40 裁剪
    quotes: list[Quote] = [low_q_c, low_q_p, high_q_c, high_q_p]
    for idx in range(25):
        strike = D(59500 + idx * 100)
        quotes.append(
            _make_quote(
                symbol=f"BTC-USD-261221-{strike}-C",
                side="CALL",
                expiry_ms=expiry_ms,
                strike=strike,
                bid=D(4200),
                ask=D(4260),
                unit=D("0.01"),
                settlement_type="inverse",
                settle_currency="BTC",
                quote_currency="BTC",
                native_tick_size=ntick,
                native_bid=D("0.070"),
                native_ask=D("0.071"),
            )
        )
        quotes.append(
            _make_quote(
                symbol=f"BTC-USD-261221-{strike}-P",
                side="PUT",
                expiry_ms=expiry_ms,
                strike=strike,
                bid=D(3000),
                ask=D(3060),
                unit=D("0.01"),
                settlement_type="inverse",
                settle_currency="BTC",
                quote_currency="BTC",
                native_tick_size=ntick,
                native_bid=D("0.050"),
                native_ask=D("0.051"),
            )
        )

    perp = PerpLegSummary(
        exchange="okx",
        underlying="BTC",
        symbol="BTC-USDT-SWAP",
        bid=D(60100),
        ask=D(60110),
        bbo_as_of_ms=NOW_MS - 1_000,
        funding_apr_pct=8.0,
        funding_as_of_ms=NOW_MS - 1_000,
    )
    resp = build_parity_perp_arb(
        snapshot=_make_chain(
            exchange="okx",
            as_of_ms=NOW_MS - 1_000,
            index_price=spot,
            quotes=tuple(quotes),
        ),
        perp=perp,
        params=ParityArbParams(exchange="okx", underlying="BTC"),
        now_ms=NOW_MS,
    )

    assert resp.summary.evaluated_pairs == 25
    assert all(c.strike not in (D(58000), D(59000)) for c in resp.opportunities)
    assert len(resp.opportunities) == 40

    sample = next(
        c
        for c in resp.opportunities
        if c.strike == D(59500) and c.direction == "short_syn_long_perp"
    )
    q_val = D(1) - (D("0.070") - D("0.051"))
    expected_fwd = D(59500) / q_val
    expected_tick_sens = abs(D(59500) / (q_val - ntick) - expected_fwd)
    assert sample.tick_sensitivity_usd is not None
    assert abs(sample.tick_sensitivity_usd - expected_tick_sens) < D("1e-20")

    sort_keys = [
        (not c.executable_flag, -c.basis_net_apr_pct, c.expiry_ms, c.strike, c.direction)
        for c in resp.opportunities
    ]
    assert sort_keys == sorted(sort_keys)


def test_calendar_okx_inverse_native_cost_missing_iv_and_top40() -> None:
    """验证 OKX 反向日历原生币净成本、缺远月 IV、净 Greeks 及 Top 40 确定性排序。"""
    spot = D(60000)
    near_exp = NOW_MS + 7 * DAY_MS
    far_exp = NOW_MS + 35 * DAY_MS
    unit = D("0.01")

    # 1) OKX 反向有效合约：先在原生币算净成本再乘 spot，且验证缺远月 IV 状态
    near_inv = _make_quote(
        symbol="BTC-USD-261214-60000-P",
        side="PUT",
        expiry_ms=near_exp,
        strike=D(60000),
        bid=D(2400),
        ask=D(2450),
        unit=unit,
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.040"),
        native_ask=D("0.0408"),
        bid_iv=0.72,
        ask_iv=0.74,
        mark_iv=0.73,
        delta=-0.48,
        theta=-70.0,
        vega=22.0,
    )
    far_inv = _make_quote(
        symbol="BTC-USD-270111-60000-P",
        side="PUT",
        expiry_ms=far_exp,
        strike=D(60000),
        bid=D(2300),
        ask=D(2340),
        unit=unit,
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.0383"),
        native_ask=D("0.039"),
        bid_iv=None,
        ask_iv=None,
        mark_iv=None,  # 远月 IV 缺失，但因 entry_credit=True 仍准入
        delta=-0.50,
        theta=-35.0,
        vega=58.0,
    )

    resp_inv = build_calendar_arb(
        snapshot=_make_chain(
            exchange="okx",
            as_of_ms=NOW_MS - 1_000,
            index_price=spot,
            quotes=(near_inv, far_inv),
        ),
        params=CalendarArbParams(exchange="okx", underlying="BTC"),
        now_ms=NOW_MS,
    )
    assert len(resp_inv.opportunities) == 1
    cand_inv = resp_inv.opportunities[0]
    assert cand_inv.native_net_debit_per_contract is not None
    assert abs(
        cand_inv.net_debit_per_contract_usd - cand_inv.native_net_debit_per_contract * spot
    ) < D("1e-20")
    assert cand_inv.entry_credit is True
    assert cand_inv.base_roi_pct is None
    assert cand_inv.breakeven_status == "missing_far_iv"
    assert cand_inv.net_theta == pytest.approx(35.0)
    assert cand_inv.net_vega == pytest.approx(36.0)
    assert cand_inv.net_delta == pytest.approx(-0.02)

    # 2) Top 40 流式裁剪与确定性排序（构造 50 对倒挂日历）
    bn_quotes: list[Quote] = []
    for idx in range(50):
        strike = D(56000 + idx * 150)
        bn_quotes.append(
            _make_quote(
                symbol=f"BTC-261214-{strike}-C",
                side="CALL",
                expiry_ms=near_exp,
                strike=strike,
                bid=D(1600),
                ask=D(1640),
                bid_iv=0.75 + (idx % 5) * 0.01,
                ask_iv=0.77 + (idx % 5) * 0.01,
                mark_iv=0.76 + (idx % 5) * 0.01,
            )
        )
        bn_quotes.append(
            _make_quote(
                symbol=f"BTC-270111-{strike}-C",
                side="CALL",
                expiry_ms=far_exp,
                strike=strike,
                bid=D(2600),
                ask=D(2650),
                bid_iv=0.58,
                ask_iv=0.60,
                mark_iv=0.59,
            )
        )

    resp_top = build_calendar_arb(
        snapshot=_make_chain(
            exchange="binance",
            as_of_ms=NOW_MS - 1_000,
            index_price=spot,
            quotes=tuple(bn_quotes),
        ),
        params=CalendarArbParams(exchange="binance", underlying="BTC"),
        now_ms=NOW_MS,
    )
    assert resp_top.summary.evaluated_pairs == 50
    assert resp_top.summary.positive_iv_spread_count == 50
    assert len(resp_top.opportunities) == 40

    sort_keys = [
        (
            not c.entry_credit,
            -c.score,
            c.iv_spread_pts is None,
            -(c.iv_spread_pts or 0.0),
            c.near_symbol,
            c.far_symbol,
        )
        for c in resp_top.opportunities
    ]
    assert sort_keys == sorted(sort_keys)


def test_cross_arb_okx_native_open_fee_in_coin_flow_and_exposure_gate() -> None:
    """回归：OKX 原币开仓费计入净币流、敞口上限与锁汇成本，不重复扣减 USD 开仓费。"""
    spot = D(60000)
    expiry_ms = NOW_MS + 14 * DAY_MS

    bn_q = _make_quote(
        symbol="BTC-261221-46000-C",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(46000),
        bid=D(15600),
        ask=D(15700),
        delta=0.60,
    )
    # 裸权利金 0.2499 <= 0.25，但加 OKX 原币开仓费 0.0003 后净币流 -0.2502，超过 max_coin_exposure=0.25
    okx_q = _make_quote(
        symbol="BTC-USD-261221-46000-C",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(46000),
        bid=D("0.2480") * spot,
        ask=D("0.2499") * spot,
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.2480"),
        native_ask=D("0.2499"),
        delta=0.60,
    )
    bn_chain = _make_chain(exchange="binance", index_price=spot, quotes=(bn_q,))
    okx_chain = _make_chain(exchange="okx", index_price=spot, quotes=(okx_q,))

    blocked = build_cross_exchange_arb(
        underlying="BTC",
        params=CrossArbParams(underlying="BTC", max_coin_exposure=D("0.25")),
        binance_chain=bn_chain,
        okx_chain=okx_chain,
        now_ms=NOW_MS,
    )
    assert blocked.opportunities == []

    allowed = build_cross_exchange_arb(
        underlying="BTC",
        params=CrossArbParams(
            underlying="BTC",
            max_coin_exposure=D("0.26"),
            spot_hedge_fee_rate=D("0.001"),
        ),
        binance_chain=bn_chain,
        okx_chain=okx_chain,
        now_ms=NOW_MS,
    )
    assert len(allowed.opportunities) == 1
    cand = allowed.opportunities[0]
    assert cand.okx_signed_coin_flow == D("-0.2502")
    assert cand.spot_1pct_coin_exposure_usd == D("0.2502") * spot * D("0.01")
    assert cand.spot_fx_hedge_fee_usd == D("0.2502") * spot * D("0.001")
    assert cand.net_open_edge_usd == (
        cand.gross_spread_usd - cand.sell_open_fee_usd - cand.buy_open_fee_usd
    )
    assert cand.spot_hedged_edge_usd == cand.net_open_edge_usd - cand.spot_fx_hedge_fee_usd
    assert any("未计现货实际买卖盘点差" in note for note in cand.risk_notes)


def test_all_engines_reject_inverted_or_divergent_inverse_quotes() -> None:
    """回归：三引擎对反向合约拦截原币倒挂、原币与 USD 偏差 >5%、原始 USD 倒挂，并统一按 native*spot 折算。"""
    spot = D(60000)
    near_exp = NOW_MS + 7 * DAY_MS
    far_exp = NOW_MS + 35 * DAY_MS

    # 1) 跨所：原币盘口倒挂（native_bid > native_ask，尽管 USD 字段看似正常）应被拦截
    bn_q = _make_quote(
        symbol="BTC-261214-60000-C",
        side="CALL",
        expiry_ms=near_exp,
        strike=D(60000),
        bid=D(3300),
        ask=D(3350),
        delta=0.50,
    )
    okx_inverted_native = _make_quote(
        symbol="BTC-USD-261214-60000-C",
        side="CALL",
        expiry_ms=near_exp,
        strike=D(60000),
        bid=D(2950),
        ask=D(3000),
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.051"),
        native_ask=D("0.050"),
        delta=0.50,
    )
    # 原币与 USD 偏差超过 5%（0.050*60000=3000，原始 ask=3300 偏差 10%）
    okx_divergent_usd = _make_quote(
        symbol="BTC-USD-261214-60000-C",
        side="CALL",
        expiry_ms=near_exp,
        strike=D(60000),
        bid=D(2950),
        ask=D(3300),
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.049"),
        native_ask=D("0.050"),
        delta=0.50,
    )
    # 原始 USD 倒挂（bid > ask，尽管原币盘口未倒挂且均在 5% 内）
    okx_inverted_usd = _make_quote(
        symbol="BTC-USD-261214-60000-C",
        side="CALL",
        expiry_ms=near_exp,
        strike=D(60000),
        bid=D(3020),
        ask=D(2990),
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.0495"),
        native_ask=D("0.050"),
        delta=0.50,
    )
    # 合法反向腿：原始 USD 与 native*spot 偏差 1%（<=5%），最终买价必须统一按 native_ask * spot = 3000 折算
    okx_valid_minor_diff = _make_quote(
        symbol="BTC-USD-261214-60000-C",
        side="CALL",
        expiry_ms=near_exp,
        strike=D(60000),
        bid=D(2960),
        ask=D(3030),
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.049"),
        native_ask=D("0.050"),
        delta=0.50,
    )

    bn_chain = _make_chain(exchange="binance", index_price=spot, quotes=(bn_q,))
    for bad_q in (okx_inverted_native, okx_divergent_usd, okx_inverted_usd):
        cross_bad = build_cross_exchange_arb(
            underlying="BTC",
            params=CrossArbParams(underlying="BTC", min_net_edge_usd=D(-1000)),
            binance_chain=bn_chain,
            okx_chain=_make_chain(exchange="okx", index_price=spot, quotes=(bad_q,)),
            now_ms=NOW_MS,
        )
        assert cross_bad.summary.matched_count == 0
        assert cross_bad.opportunities == []

    cross_ok = build_cross_exchange_arb(
        underlying="BTC",
        params=CrossArbParams(underlying="BTC", min_net_edge_usd=D(0)),
        binance_chain=bn_chain,
        okx_chain=_make_chain(exchange="okx", index_price=spot, quotes=(okx_valid_minor_diff,)),
        now_ms=NOW_MS,
    )
    assert len(cross_ok.opportunities) == 1
    assert cross_ok.opportunities[0].buy_ask_usd == D("0.050") * spot

    # 2) 平价：反向原币倒挂被拦截
    okx_put = _make_quote(
        symbol="BTC-USD-261214-60000-P",
        side="PUT",
        expiry_ms=near_exp,
        strike=D(60000),
        bid=D("0.049") * spot,
        ask=D("0.050") * spot,
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.049"),
        native_ask=D("0.050"),
    )
    perp = PerpLegSummary(
        exchange="okx",
        underlying="BTC",
        symbol="BTC-USDT-SWAP",
        bid=D(60100),
        ask=D(60110),
        bbo_as_of_ms=NOW_MS - 1_000,
        funding_apr_pct=5.0,
        funding_as_of_ms=NOW_MS - 1_000,
    )
    parity_bad = build_parity_perp_arb(
        snapshot=_make_chain(
            exchange="okx",
            index_price=spot,
            quotes=(okx_inverted_native, okx_put),
        ),
        perp=perp,
        params=ParityArbParams(exchange="okx", underlying="BTC"),
        now_ms=NOW_MS,
    )
    assert parity_bad.opportunities == []

    # 3) 日历：反向原币倒挂被拦截
    far_okx = _make_quote(
        symbol="BTC-USD-270111-60000-C",
        side="CALL",
        expiry_ms=far_exp,
        strike=D(60000),
        bid=D("0.048") * spot,
        ask=D("0.049") * spot,
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.048"),
        native_ask=D("0.049"),
        bid_iv=0.50,
        ask_iv=0.52,
        mark_iv=0.51,
    )
    cal_bad = build_calendar_arb(
        snapshot=_make_chain(
            exchange="okx",
            index_price=spot,
            quotes=(okx_inverted_native, far_okx),
        ),
        params=CalendarArbParams(exchange="okx", underlying="BTC"),
        now_ms=NOW_MS,
    )
    assert cal_bad.opportunities == []


def test_all_engines_reject_mismatched_leg_identity_and_inverse_perp() -> None:
    """回归：三引擎逐腿拦截异标的/错结算币合约，平价拦截币本位永续（BTC-USD-SWAP）。"""
    spot = D(60000)
    near_exp = NOW_MS + 7 * DAY_MS
    far_exp = NOW_MS + 35 * DAY_MS

    # 混入异标的 ETH 合约和错结算币合约
    eth_in_bn = _make_quote(
        symbol="ETH-261214-60000-C",
        side="CALL",
        expiry_ms=near_exp,
        strike=D(60000),
        bid=D(3300),
        ask=D(3350),
        delta=0.50,
    )
    bad_ccy_okx = _make_quote(
        symbol="BTC-USD-261214-60000-C",
        side="CALL",
        expiry_ms=near_exp,
        strike=D(60000),
        bid=D("0.049") * spot,
        ask=D("0.050") * spot,
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="USDT",  # inverse 却填 USDT 结算币
        quote_currency="BTC",
        native_bid=D("0.049"),
        native_ask=D("0.050"),
        delta=0.50,
    )
    valid_okx = _make_quote(
        symbol="BTC-USD-261214-60000-C",
        side="CALL",
        expiry_ms=near_exp,
        strike=D(60000),
        bid=D("0.049") * spot,
        ask=D("0.050") * spot,
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.049"),
        native_ask=D("0.050"),
        delta=0.50,
    )
    cross_resp = build_cross_exchange_arb(
        underlying="BTC",
        params=CrossArbParams(underlying="BTC", min_net_edge_usd=D(-1000)),
        binance_chain=_make_chain(exchange="binance", index_price=spot, quotes=(eth_in_bn,)),
        okx_chain=_make_chain(exchange="okx", index_price=spot, quotes=(bad_ccy_okx, valid_okx)),
        now_ms=NOW_MS,
    )
    assert cross_resp.opportunities == []
    assert any("身份不匹配" in w for w in cross_resp.partial_warnings)

    # 日历：异标的与错结算币腿均被跳过
    far_eth_bn = _make_quote(
        symbol="ETH-270111-60000-C",
        side="CALL",
        expiry_ms=far_exp,
        strike=D(60000),
        bid=D(2450),
        ask=D(2500),
        bid_iv=0.50,
        ask_iv=0.52,
        mark_iv=0.51,
    )
    cal_resp = build_calendar_arb(
        snapshot=_make_chain(
            exchange="binance",
            index_price=spot,
            quotes=(eth_in_bn, far_eth_bn),
        ),
        params=CalendarArbParams(exchange="binance", underlying="BTC"),
        now_ms=NOW_MS,
    )
    assert cal_resp.opportunities == []
    assert any("身份不匹配" in w for w in cal_resp.partial_warnings)

    # 平价：混入 OKX 币本位永续 BTC-USD-SWAP，必须判定永续无效并降级返回空候选 + warning
    okx_put = _make_quote(
        symbol="BTC-USD-261214-60000-P",
        side="PUT",
        expiry_ms=near_exp,
        strike=D(60000),
        bid=D("0.049") * spot,
        ask=D("0.050") * spot,
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.049"),
        native_ask=D("0.050"),
    )
    inverse_perp = PerpLegSummary(
        exchange="okx",
        underlying="BTC",
        symbol="BTC-USD-SWAP",
        bid=D(60100),
        ask=D(60110),
        bbo_as_of_ms=NOW_MS - 1_000,
        funding_apr_pct=8.0,
        funding_as_of_ms=NOW_MS - 1_000,
    )
    parity_resp = build_parity_perp_arb(
        snapshot=_make_chain(
            exchange="okx",
            index_price=spot,
            quotes=(valid_okx, okx_put),
        ),
        perp=inverse_perp,
        params=ParityArbParams(exchange="okx", underlying="BTC"),
        now_ms=NOW_MS,
    )
    assert parity_resp.perp is None
    assert parity_resp.opportunities == []
    assert parity_resp.summary.freshness_ok is False
    assert any("线性合约不匹配" in w for w in parity_resp.partial_warnings)


def test_parity_linear_rejects_non_positive_synthetic_forward() -> None:
    """回归：线性平价合成远期 K + C - P <= 0 时拦截，不产生卖永续伪正基差。"""
    spot = D(1000)
    expiry_ms = NOW_MS + 14 * DAY_MS

    # strike=1000, call_ask=50, put_bid=1100 => long_syn_short_perp 的 syn_fwd = -50 <= 0
    # short_syn_long_perp: call_bid=49, put_ask=1110 => syn_fwd = -61 <= 0
    call_q = _make_quote(
        symbol="BTC-261221-1000-C",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(1000),
        bid=D(49),
        ask=D(50),
    )
    put_q = _make_quote(
        symbol="BTC-261221-1000-P",
        side="PUT",
        expiry_ms=expiry_ms,
        strike=D(1000),
        bid=D(1100),
        ask=D(1110),
    )
    perp = PerpLegSummary(
        exchange="binance",
        underlying="BTC",
        symbol="BTCUSDT",
        bid=D(1005),
        ask=D(1006),
        bbo_as_of_ms=NOW_MS - 1_000,
        funding_apr_pct=5.0,
        funding_as_of_ms=NOW_MS - 1_000,
    )
    resp = build_parity_perp_arb(
        snapshot=_make_chain(
            exchange="binance",
            index_price=spot,
            quotes=(call_q, put_q),
        ),
        perp=perp,
        params=ParityArbParams(exchange="binance", underlying="BTC"),
        now_ms=NOW_MS,
    )
    assert resp.summary.evaluated_pairs == 0
    assert resp.opportunities == []


def test_all_engines_skip_snan_strike_and_non_positive_unit_before_hashing() -> None:
    """回归：三引擎在建键前校验 strike 与 unit，遇到 sNaN 执行价或非正单位安全跳过不抛错。"""
    spot = D(60000)
    near_exp = NOW_MS + 7 * DAY_MS
    far_exp = NOW_MS + 35 * DAY_MS

    snan_q = _make_quote(
        symbol="BTC-261214-BAD-C",
        side="CALL",
        expiry_ms=near_exp,
        strike=D(60000),
        bid=D(3000),
        ask=D(3050),
        delta=0.50,
    )
    # 通过 object.__setattr__ 模拟绕过模型校验传入的 sNaN 脏执行价
    object.__setattr__(snan_q.instrument, "strike", D("sNaN"))
    zero_unit_q = _make_quote(
        symbol="BTC-261214-60000-C",
        side="CALL",
        expiry_ms=near_exp,
        strike=D(60000),
        bid=D(3300),
        ask=D(3350),
        unit=D(0),
        delta=0.50,
    )
    neg_unit_q = _make_quote(
        symbol="BTC-261214-61000-C",
        side="CALL",
        expiry_ms=near_exp,
        strike=D(61000),
        bid=D(3100),
        ask=D(3150),
        unit=D(-1),
        delta=0.50,
    )
    valid_bn_c = _make_quote(
        symbol="BTC-261214-62000-C",
        side="CALL",
        expiry_ms=near_exp,
        strike=D(62000),
        bid=D(2400),
        ask=D(2440),
        bid_iv=0.78,
        ask_iv=0.80,
        mark_iv=0.79,
        delta=0.45,
    )
    valid_bn_p = _make_quote(
        symbol="BTC-261214-62000-P",
        side="PUT",
        expiry_ms=near_exp,
        strike=D(62000),
        bid=D(4200),
        ask=D(4240),
        delta=-0.55,
    )
    valid_bn_far_c = _make_quote(
        symbol="BTC-270111-62000-C",
        side="CALL",
        expiry_ms=far_exp,
        strike=D(62000),
        bid=D(2250),
        ask=D(2300),
        bid_iv=0.55,
        ask_iv=0.57,
        mark_iv=0.56,
        delta=0.45,
    )
    valid_okx_c = _make_quote(
        symbol="BTC-USD-261214-62000-C",
        side="CALL",
        expiry_ms=near_exp,
        strike=D(62000),
        bid=D("0.034") * spot,
        ask=D("0.035") * spot,
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.034"),
        native_ask=D("0.035"),
        delta=0.45,
    )

    cross_resp = build_cross_exchange_arb(
        underlying="BTC",
        params=CrossArbParams(underlying="BTC"),
        binance_chain=_make_chain(
            exchange="binance",
            index_price=spot,
            quotes=(snan_q, zero_unit_q, neg_unit_q, valid_bn_c),
        ),
        okx_chain=_make_chain(exchange="okx", index_price=spot, quotes=(valid_okx_c,)),
        now_ms=NOW_MS,
    )
    assert len(cross_resp.opportunities) == 1
    assert cross_resp.opportunities[0].strike == D(62000)

    perp = PerpLegSummary(
        exchange="binance",
        underlying="BTC",
        symbol="BTCUSDT",
        bid=D(60100),
        ask=D(60110),
        bbo_as_of_ms=NOW_MS - 1_000,
        funding_apr_pct=6.0,
        funding_as_of_ms=NOW_MS - 1_000,
    )
    parity_resp = build_parity_perp_arb(
        snapshot=_make_chain(
            exchange="binance",
            index_price=spot,
            quotes=(snan_q, zero_unit_q, neg_unit_q, valid_bn_c, valid_bn_p),
        ),
        perp=perp,
        params=ParityArbParams(exchange="binance", underlying="BTC"),
        now_ms=NOW_MS,
    )
    assert parity_resp.summary.evaluated_pairs == 1
    assert len(parity_resp.opportunities) == 2

    cal_resp = build_calendar_arb(
        snapshot=_make_chain(
            exchange="binance",
            index_price=spot,
            quotes=(snan_q, zero_unit_q, neg_unit_q, valid_bn_c, valid_bn_far_c),
        ),
        params=CalendarArbParams(exchange="binance", underlying="BTC"),
        now_ms=NOW_MS,
    )
    assert len(cal_resp.opportunities) == 1
    assert cal_resp.opportunities[0].strike == D(62000)


def test_cross_arb_missing_delta_gate_and_allow_at_one() -> None:
    """回归：max_abs_delta < 1.0 时缺 Delta 被拦截；== 1.0 时放行并写明风险提示。"""
    spot = D(60000)
    expiry_ms = NOW_MS + 10 * DAY_MS

    bn_no_delta = _make_quote(
        symbol="BTC-261217-60000-C",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(60000),
        bid=D(3300),
        ask=D(3350),
        delta=None,
    )
    okx_no_delta = _make_quote(
        symbol="BTC-USD-261217-60000-C",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(60000),
        bid=D("0.049") * spot,
        ask=D("0.050") * spot,
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.049"),
        native_ask=D("0.050"),
        delta=None,
    )
    bn_chain = _make_chain(exchange="binance", index_price=spot, quotes=(bn_no_delta,))
    okx_chain = _make_chain(exchange="okx", index_price=spot, quotes=(okx_no_delta,))

    blocked = build_cross_exchange_arb(
        underlying="BTC",
        params=CrossArbParams(underlying="BTC", max_abs_delta=0.65),
        binance_chain=bn_chain,
        okx_chain=okx_chain,
        now_ms=NOW_MS,
    )
    assert blocked.opportunities == []

    allowed = build_cross_exchange_arb(
        underlying="BTC",
        params=CrossArbParams(underlying="BTC", max_abs_delta=1.0),
        binance_chain=bn_chain,
        okx_chain=okx_chain,
        now_ms=NOW_MS,
    )
    assert len(allowed.opportunities) == 1
    assert allowed.opportunities[0].abs_delta is None
    assert any("Delta" in note for note in allowed.opportunities[0].risk_notes)


def test_parity_inverse_tick_sensitivity_max_of_legs_and_both_sides() -> None:
    """回归：平价反向 1-tick 敏感度取 Call/Put 两腿 tick 最大值并检查 q±ntick 两侧最大变动。"""
    spot = D(60000)
    expiry_ms = NOW_MS + 14 * DAY_MS

    # Call tick=0.0005, Put tick=0.0020 => 必须取最大值 0.0020
    call_q = _make_quote(
        symbol="BTC-USD-261221-60000-C",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(60000),
        bid=D("0.070") * spot,
        ask=D("0.071") * spot,
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_tick_size=D("0.0005"),
        native_bid=D("0.070"),
        native_ask=D("0.071"),
    )
    put_q = _make_quote(
        symbol="BTC-USD-261221-60000-P",
        side="PUT",
        expiry_ms=expiry_ms,
        strike=D(60000),
        bid=D("0.050") * spot,
        ask=D("0.051") * spot,
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_tick_size=D("0.0020"),
        native_bid=D("0.050"),
        native_ask=D("0.051"),
    )
    perp = PerpLegSummary(
        exchange="okx",
        underlying="BTC",
        symbol="BTC-USDT-SWAP",
        bid=D(60100),
        ask=D(60110),
        bbo_as_of_ms=NOW_MS - 1_000,
        funding_apr_pct=8.0,
        funding_as_of_ms=NOW_MS - 1_000,
    )
    resp = build_parity_perp_arb(
        snapshot=_make_chain(exchange="okx", index_price=spot, quotes=(call_q, put_q)),
        perp=perp,
        params=ParityArbParams(exchange="okx", underlying="BTC"),
        now_ms=NOW_MS,
    )
    short_c = next(c for c in resp.opportunities if c.direction == "short_syn_long_perp")
    q_val = D(1) - (D("0.070") - D("0.051"))
    syn_fwd = D(60000) / q_val
    max_tick = D("0.0020")
    expected_sens = max(
        abs(D(60000) / (q_val - max_tick) - syn_fwd),
        abs(D(60000) / (q_val + max_tick) - syn_fwd),
    )
    assert short_c.tick_sensitivity_usd is not None
    assert abs(short_c.tick_sensitivity_usd - expected_sens) < D("1e-20")

    # 极端大 tick 令 q_scale - ntick <= 0 时，仍应由 q_scale + ntick 侧算出有效敏感度
    call_big_tick = _make_quote(
        symbol="BTC-USD-261221-60000-C",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(60000),
        bid=D("0.810") * spot,
        ask=D("0.811") * spot,
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_tick_size=D("0.25"),
        native_bid=D("0.810"),
        native_ask=D("0.811"),
    )
    put_big_tick = _make_quote(
        symbol="BTC-USD-261221-60000-P",
        side="PUT",
        expiry_ms=expiry_ms,
        strike=D(60000),
        bid=D("0.010") * spot,
        ask=D("0.010") * spot,
        unit=D("0.01"),
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_tick_size=D("0.0005"),
        native_bid=D("0.010"),
        native_ask=D("0.010"),
    )
    resp_big_tick = build_parity_perp_arb(
        snapshot=_make_chain(
            exchange="okx",
            index_price=spot,
            quotes=(call_big_tick, put_big_tick),
        ),
        perp=perp,
        params=ParityArbParams(exchange="okx", underlying="BTC"),
        now_ms=NOW_MS,
    )
    short_big = next(c for c in resp_big_tick.opportunities if c.direction == "short_syn_long_perp")
    q_edge = D("0.20")
    syn_edge = D(60000) / q_edge
    expected_plus_only = abs(D(60000) / (q_edge + D("0.25")) - syn_edge)
    assert short_big.tick_sensitivity_usd is not None
    assert abs(short_big.tick_sensitivity_usd - expected_plus_only) < D("1e-20")


def test_parity_funding_timestamp_missing_stale_or_future_masks_combined_apr() -> None:
    """回归：资金费时间戳缺失、过期（>180s）或超前（>15s）时屏蔽资金费贡献与合并年化。"""
    spot = D(60000)
    expiry_ms = NOW_MS + 14 * DAY_MS
    call_q = _make_quote(
        symbol="BTC-261221-60000-C",
        side="CALL",
        expiry_ms=expiry_ms,
        strike=D(60000),
        bid=D(3300),
        ask=D(3340),
    )
    put_q = _make_quote(
        symbol="BTC-261221-60000-P",
        side="PUT",
        expiry_ms=expiry_ms,
        strike=D(60000),
        bid=D(2700),
        ask=D(2740),
    )
    snap = _make_chain(exchange="binance", index_price=spot, quotes=(call_q, put_q))

    # 允许 15 秒以内的常见跨主机 NTP 时钟偏移（例如 6 秒）正常参与合并年化
    mild_skew_perp = PerpLegSummary(
        exchange="binance",
        underlying="BTC",
        symbol="BTCUSDT",
        bid=D(60100),
        ask=D(60110),
        bbo_as_of_ms=NOW_MS + 6_000,
        funding_apr_pct=12.0,
        funding_as_of_ms=NOW_MS + 6_000,
    )
    mild_resp = build_parity_perp_arb(
        snapshot=snap,
        perp=mild_skew_perp,
        params=ParityArbParams(exchange="binance", underlying="BTC"),
        now_ms=NOW_MS,
    )
    assert mild_resp.summary.freshness_ok is True
    assert mild_resp.summary.best_combined_ref_apr_pct is not None

    for bad_ts in (None, NOW_MS - 181_000, NOW_MS + 16_000):
        perp = PerpLegSummary(
            exchange="binance",
            underlying="BTC",
            symbol="BTCUSDT",
            bid=D(60100),
            ask=D(60110),
            bbo_as_of_ms=NOW_MS - 1_000,
            funding_apr_pct=12.0,
            funding_as_of_ms=bad_ts,
        )
        resp = build_parity_perp_arb(
            snapshot=snap,
            perp=perp,
            params=ParityArbParams(exchange="binance", underlying="BTC"),
            now_ms=NOW_MS,
        )
        assert len(resp.opportunities) == 2
        assert resp.summary.best_combined_ref_apr_pct is None
        assert all(c.perp_funding_effect_apr_pct is None for c in resp.opportunities)
        assert all(c.combined_ref_apr_pct is None for c in resp.opportunities)
        assert any("资金费率" in w for w in resp.partial_warnings)
        assert all(
            any("已屏蔽资金费贡献" in note for note in c.risk_notes) for c in resp.opportunities
        )


def test_calendar_low_iv_vol_crush_capped_at_base_iv_with_floor_notes() -> None:
    """回归：日历基准远月 IV=3%（或 0.8%）时 Vol Crush 压力 IV 不抬高估值并标注触底降幅。"""
    spot = D(60000)
    near_exp = NOW_MS + 7 * DAY_MS
    far_exp = NOW_MS + 35 * DAY_MS

    # 基准远月 IV = 3.0%
    near_q = _make_quote(
        symbol="BTC-261214-60000-C",
        side="CALL",
        expiry_ms=near_exp,
        strike=D(60000),
        bid=D(300),
        ask=D(305),
        bid_iv=0.08,
        ask_iv=0.09,
        mark_iv=0.085,
    )
    far_q = _make_quote(
        symbol="BTC-270111-60000-C",
        side="CALL",
        expiry_ms=far_exp,
        strike=D(60000),
        bid=D(340),
        ask=D(350),
        bid_iv=0.029,
        ask_iv=0.030,
        mark_iv=0.030,
    )
    resp = build_calendar_arb(
        snapshot=_make_chain(exchange="binance", index_price=spot, quotes=(near_q, far_q)),
        params=CalendarArbParams(exchange="binance", underlying="BTC"),
        now_ms=NOW_MS,
    )
    assert len(resp.opportunities) == 1
    cand = resp.opportunities[0]
    assert cand.base_far_iv_used == pytest.approx(0.03)
    assert cand.scenario_pnl_at_k_base_usd is not None
    assert cand.scenario_pnl_at_k_iv_down_5_usd is not None
    assert cand.scenario_pnl_at_k_iv_down_10_usd is not None
    # 压力估值绝不高于基准估值
    assert cand.scenario_pnl_at_k_iv_down_5_usd < cand.scenario_pnl_at_k_base_usd
    assert cand.scenario_pnl_at_k_iv_down_10_usd == cand.scenario_pnl_at_k_iv_down_5_usd
    assert any("已触底至 1.0%" in note and "实际降幅 2.0pp" in note for note in cand.risk_notes)

    # 极端超低基准 IV = 0.8% (< 1.0%)：压力 IV 保持 0.8%，估值等于基准，绝不抬高至 1.0%
    far_ultra_low = _make_quote(
        symbol="BTC-270111-60000-C",
        side="CALL",
        expiry_ms=far_exp,
        strike=D(60000),
        bid=D(200),
        ask=D(205),
        bid_iv=0.0075,
        ask_iv=0.008,
        mark_iv=0.008,
    )
    resp_ultra = build_calendar_arb(
        snapshot=_make_chain(exchange="binance", index_price=spot, quotes=(near_q, far_ultra_low)),
        params=CalendarArbParams(exchange="binance", underlying="BTC"),
        now_ms=NOW_MS,
    )
    assert len(resp_ultra.opportunities) == 1
    cand_ultra = resp_ultra.opportunities[0]
    assert cand_ultra.scenario_pnl_at_k_iv_down_5_usd == cand_ultra.scenario_pnl_at_k_base_usd
    assert cand_ultra.scenario_pnl_at_k_iv_down_10_usd == cand_ultra.scenario_pnl_at_k_base_usd
    assert any("已触底至 0.8%" in note and "实际降幅 0.0pp" in note for note in cand_ultra.risk_notes)


def test_calendar_breakeven_at_strike_eval_error_and_unrounded_roi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归：日历精确识别 PnL(K)==0、区分估值失败 eval_error、并保留未舍入损益算 ROI。"""
    spot = D(60000)
    strike = D(60000)
    near_exp = NOW_MS + 7 * DAY_MS
    far_exp = NOW_MS + 35 * DAY_MS
    t_rem_years = (far_exp - near_exp) / (DAY_MS * 365.0)
    far_iv = 0.50

    bs_at_k = bs_option_price("CALL", float(strike), float(strike), t_rem_years, far_iv)
    assert bs_at_k is not None
    # 令 fee_rate=0，精确构造 far_ask - near_bid == bs_at_k => PnL(K) == 0
    near_bid = D(1000)
    exact_far_ask = near_bid + D(str(bs_at_k))

    near_zero = _make_quote(
        symbol="BTC-261214-60000-C",
        side="CALL",
        expiry_ms=near_exp,
        strike=strike,
        bid=near_bid,
        ask=near_bid + D(10),
        bid_iv=0.70,
        ask_iv=0.72,
        mark_iv=0.71,
    )
    far_zero = _make_quote(
        symbol="BTC-270111-60000-C",
        side="CALL",
        expiry_ms=far_exp,
        strike=strike,
        bid=exact_far_ask - D(10),
        ask=exact_far_ask,
        bid_iv=0.49,
        ask_iv=far_iv,
        mark_iv=far_iv,
    )
    zero_resp = build_calendar_arb(
        snapshot=_make_chain(exchange="binance", index_price=spot, quotes=(near_zero, far_zero)),
        params=CalendarArbParams(
            exchange="binance",
            underlying="BTC",
            fee_rate=D(0),
            fee_cap_ratio=D(0),
        ),
        now_ms=NOW_MS,
    )
    assert len(zero_resp.opportunities) == 1
    zero_cand = zero_resp.opportunities[0]
    assert zero_cand.breakeven_status == "breakeven_at_strike"
    assert zero_cand.breakeven_low_usd == strike
    assert zero_cand.breakeven_high_usd == strike
    assert zero_cand.profit_zone_width_pct == D(0)

    # 极小正损益（3e-9 > PNL_TOL=1e-9，旧版 8 位舍入会归零）：必须保持未舍入正 ROI 与求根一致
    tiny_far_ask = near_bid + D(str(bs_at_k - 3e-9))
    far_tiny = _make_quote(
        symbol="BTC-270111-60000-C",
        side="CALL",
        expiry_ms=far_exp,
        strike=strike,
        bid=tiny_far_ask - D(10),
        ask=tiny_far_ask,
        bid_iv=0.49,
        ask_iv=far_iv,
        mark_iv=far_iv,
    )
    tiny_resp = build_calendar_arb(
        snapshot=_make_chain(exchange="binance", index_price=spot, quotes=(near_zero, far_tiny)),
        params=CalendarArbParams(
            exchange="binance",
            underlying="BTC",
            fee_rate=D(0),
            fee_cap_ratio=D(0),
        ),
        now_ms=NOW_MS,
    )
    assert len(tiny_resp.opportunities) == 1
    tiny_cand = tiny_resp.opportunities[0]
    assert tiny_cand.scenario_pnl_at_k_base_usd is not None
    assert tiny_cand.scenario_pnl_at_k_base_usd > D(0)
    assert tiny_cand.base_roi_pct is not None and tiny_cand.base_roi_pct > D(0)

    # 估值失败（求根过程中 _t1_pnl 返回 None）：必须返回 eval_error，绝不误报 open_left/open_right
    orig_t1_pnl = arb_calendar._t1_pnl

    def _failing_on_left(**kwargs: object) -> float | None:
        spot_price = kwargs["spot_price"]
        assert isinstance(spot_price, float)
        if spot_price < float(strike):
            return None
        return orig_t1_pnl(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(arb_calendar, "_t1_pnl", _failing_on_left)
    far_profit = _make_quote(
        symbol="BTC-270111-60000-C",
        side="CALL",
        expiry_ms=far_exp,
        strike=strike,
        bid=D(2450),
        ask=D(2500),
        bid_iv=0.49,
        ask_iv=far_iv,
        mark_iv=far_iv,
    )
    err_resp = build_calendar_arb(
        snapshot=_make_chain(exchange="binance", index_price=spot, quotes=(near_zero, far_profit)),
        params=CalendarArbParams(
            exchange="binance",
            underlying="BTC",
            fee_rate=D(0),
            fee_cap_ratio=D(0),
        ),
        now_ms=NOW_MS,
    )
    assert len(err_resp.opportunities) == 1
    err_cand = err_resp.opportunities[0]
    assert err_cand.breakeven_status == "eval_error"
    assert err_cand.breakeven_low_usd is None
    assert err_cand.breakeven_high_usd is None
    assert err_cand.profit_zone_width_pct is None


def test_calendar_exact_ms_dte_gap_and_float_overflow_guards() -> None:
    """回归：日历毫秒精确间隔边界（4.1 - 0.1 == 4.0）与浮点溢出防 Inf 保护。"""
    spot = D(60000)
    # 0.1 天 = 8_640_000 ms，4.1 天 = 354_240_000 ms，浮点 4.1 - 0.1 = 3.9999999999999996 < 4.0
    near_exp = NOW_MS + 8_640_000
    far_exp = NOW_MS + 354_240_000

    near_q = _make_quote(
        symbol="BTC-261207-60000-C",
        side="CALL",
        expiry_ms=near_exp,
        strike=D(60000),
        bid=D(1200),
        ask=D(1220),
        bid_iv=0.75,
        ask_iv=0.77,
        mark_iv=0.76,
        theta=-1e308,
        vega=1e308,
    )
    far_q = _make_quote(
        symbol="BTC-261211-60000-C",
        side="CALL",
        expiry_ms=far_exp,
        strike=D(60000),
        bid=D(1150),
        ask=D(1180),
        bid_iv=0.55,
        ask_iv=0.57,
        mark_iv=0.56,
        theta=1e308,  # far_theta - near_theta = 2e308 => Inf，必须置 None
        vega=-1e308,  # far_vega - near_vega = -2e308 => -Inf，必须置 None
    )

    resp = build_calendar_arb(
        snapshot=_make_chain(exchange="binance", index_price=spot, quotes=(near_q, far_q)),
        params=CalendarArbParams(
            exchange="binance",
            underlying="BTC",
            near_min_dte_days=0.1,
            near_max_dte_days=1.0,
            far_min_dte_days=4.0,
            far_max_dte_days=10.0,
            min_dte_gap_days=4.0,
        ),
        now_ms=NOW_MS,
    )
    assert len(resp.opportunities) == 1
    cand = resp.opportunities[0]
    assert cand.dte_gap_days == pytest.approx(4.0)
    assert cand.net_theta is None
    assert cand.net_vega is None

    # 平价浮点加法溢出防 Inf 保护：构造 basis_net_apr_pct (~1.48e308) + funding_effect_apr (+1e308) => Inf
    perp_huge_neg_funding = PerpLegSummary(
        exchange="binance",
        underlying="BTC",
        symbol="BTCUSDT",
        bid=D(60100),
        ask=D(60110),
        bbo_as_of_ms=NOW_MS - 1_000,
        funding_apr_pct=-1e308,
        funding_as_of_ms=NOW_MS - 1_000,
    )
    call_huge = _make_quote(
        symbol="BTC-261211-60000-C",
        side="CALL",
        expiry_ms=far_exp,
        strike=D(60000),
        bid=D("1e309"),
        ask=D("1.0001e309"),
    )
    put_q = _make_quote(
        symbol="BTC-261211-60000-P",
        side="PUT",
        expiry_ms=far_exp,
        strike=D(60000),
        bid=D(2700),
        ask=D(2740),
    )
    parity_overflow = build_parity_perp_arb(
        snapshot=_make_chain(exchange="binance", index_price=spot, quotes=(call_huge, put_q)),
        perp=perp_huge_neg_funding,
        params=ParityArbParams(exchange="binance", underlying="BTC"),
        now_ms=NOW_MS,
    )
    short_overflow = next(
        c for c in parity_overflow.opportunities if c.direction == "short_syn_long_perp"
    )
    assert short_overflow.combined_ref_apr_pct is None
