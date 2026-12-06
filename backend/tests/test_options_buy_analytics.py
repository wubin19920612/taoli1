"""买方优选三模式引擎（情景反推 / 现货保险 / 借方垂直价差）离线单元测试。"""

from datetime import UTC, datetime
from decimal import Decimal, localcontext

import pytest

from app.models.options_put import ChainSnapshot, Instrument, Quote
from app.models.options_radar import BuyScanParams
from app.services.options.buy_analytics import build_buy_scan
from app.services.options.common import bs_option_price

D = Decimal
DAY = 86_400_000
NOW = int(datetime(2026, 12, 4, 8, tzinfo=UTC).timestamp() * 1000)
DEFAULT_BID = D("2400")
DEFAULT_ASK = D("2500")
DEFAULT_MARK = D("2450")


def make_quote(
    strike: str,
    *,
    days: float = 14,
    side: str = "CALL",
    delta: float | None = 0.35,
    theta: float | None = -20.0,
    vega: float | None = 50.0,
    iv: float | None = 0.55,
    bid: Decimal | None = DEFAULT_BID,
    ask: Decimal | None = DEFAULT_ASK,
    mark: Decimal | None = DEFAULT_MARK,
    unit: str = "1",
    min_qty: str = "0.01",
    max_qty: str = "1000",
    step_size: str = "0.01",
    tick_size: str = "5",
    settlement_type: str = "linear",
    settle_currency: str = "USDT",
    quote_currency: str = "USDT",
    native_bid: Decimal | None = None,
    native_ask: Decimal | None = None,
    native_mark: Decimal | None = None,
    volume: float | None = 120.0,
    open_interest: float | None = 300.0,
    symbol: str | None = None,
) -> Quote:
    expiry = NOW + int(days * DAY)
    inst = Instrument(
        symbol=symbol or f"{expiry}-{strike}-{side}",
        side=side,
        expiry_ms=expiry,
        strike=D(strike),
        unit=D(unit),
        min_qty=D(min_qty),
        max_qty=D(max_qty),
        step_size=D(step_size),
        tick_size=D(tick_size),
        settlement_type=settlement_type,
        settle_currency=settle_currency,
        quote_currency=quote_currency,
        native_tick_size=D("0.0001") if settlement_type == "inverse" else None,
    )
    return Quote(
        inst,
        bid=bid,
        ask=ask,
        mark=mark,
        mark_iv=iv,
        delta=delta,
        theta=theta,
        vega=vega,
        volume=volume,
        open_interest=open_interest,
        native_bid=native_bid,
        native_ask=native_ask,
        native_mark=native_mark,
    )


def run_buy_scan(
    *quotes: Quote,
    exchange: str = "binance",
    underlying: str = "BTC",
    spot: str = "100000",
    **param_kwargs,
):
    snap = ChainSnapshot(
        exchange=exchange,
        underlying=underlying,
        as_of_ms=NOW,
        index_price=D(spot),
        index_time_ms=NOW,
        quotes=quotes,
    )
    params = BuyScanParams(exchange=exchange, underlying=underlying, **param_kwargs)
    return build_buy_scan(snap, params, now_ms=NOW)


def test_scenario_call_and_put_budget_fee_breakeven_and_payoff():
    # Binance 默认开仓费：0.024% * 100000 * 1 = 24 USDT（封顶 10% * 2500 = 250，不触发封顶）
    # 单张含费成本 = 2500 + 24 = 2524；预算 5047.99 只够 1.99 张（step=0.01，差 0.01 买不起 2 张）
    call_q = make_quote(
        "105000",
        days=14,
        side="CALL",
        delta=0.35,
        theta=-25.0,
        bid=D("2450"),
        ask=D("2500"),
        mark=D("2475"),
    )
    resp = run_buy_scan(
        call_q,
        mode="scenario",
        direction="bullish",
        price_basis="ask",
        budget_usdt=D("5047.99"),
        target_price=D("120000"),
    )
    assert resp.mode == "scenario" and resp.direction == "bullish"
    assert resp.target_price_used == D("120000")
    assert "USDT 正向现金结算" in resp.settlement_notice
    assert resp.spreads == []

    row = resp.contracts[0]
    assert row.fee_per_contract == D("24")
    assert row.fee_cap_applied is False
    assert row.cost_per_contract == D("2524")
    assert row.buy_qty == D("1.99")
    assert row.total_cost_usdt == D("1.99") * D("2524")
    assert row.idle_budget_usdt == D("5047.99") - row.total_cost_usdt
    assert row.breakeven_price == D("107524")
    assert row.required_move_pct == D("7.524")

    # 到期内在值 = (120000 - 105000) * 1 = 15000
    assert row.target_pnl_per_contract == D("12476")
    assert float(row.target_payoff_multiple) == pytest.approx(15000 / 2524)
    assert float(row.target_roi_pct) == pytest.approx(12476 / 2524 * 100)
    assert row.target_total_pnl_usdt == D("12476") * D("1.99")
    # 保留原始负 theta 符号及带符号的日时间衰减百分比（通常为负），同时计算弹性杠杆
    assert row.theta == -25.0
    assert row.theta_decay_pct_per_day == pytest.approx(-25.0 / 2500.0 * 100.0)
    assert row.score_components["theta"] == pytest.approx(88.0)
    assert row.elasticity == pytest.approx(0.35 * 100000.0 / 2500.0)
    assert isinstance(resp.model_dump(mode="json")["contracts"][0]["cost_per_contract"], float)

    # 看跌买 Put（不传 target_price 默认 0.85x = 85000）：
    # mid 理论成本=1975+24=1999，但可成交张数严格按真实卖一含费成本 2000+24=2024 向下取整防超支；
    # 同时保留正 theta 符号，损耗评分内部取 max(-theta_decay, 0)=0 -> 满分 100
    put_q = make_quote(
        "95000",
        days=14,
        side="PUT",
        delta=-0.30,
        theta=3.5,
        bid=D("1950"),
        ask=D("2000"),
        mark=D("1975"),
    )
    put_resp = run_buy_scan(
        call_q,
        put_q,
        mode="scenario",
        direction="bearish",
        price_basis="mid",
        budget_usdt=D("1999"),
    )
    assert put_resp.target_price_used == D("85000")
    assert len(put_resp.contracts) == 1
    p_row = put_resp.contracts[0]
    assert p_row.side == "PUT"
    assert p_row.premium == D("1975")
    assert p_row.cost_per_contract == D("1999")
    assert p_row.buy_qty == D("0.98")  # floor(1999 / (2024 * 0.01)) * 0.01 = 0.98
    assert p_row.total_cost_usdt == D("0.98") * D("2024")
    assert p_row.total_cost_usdt <= D("1999")
    assert p_row.idle_budget_usdt == D("1999") - p_row.total_cost_usdt
    assert p_row.breakeven_price == D("93001")
    assert p_row.required_move_pct == D("6.999")
    assert p_row.target_pnl_per_contract == D("10000") - D("1999")
    assert p_row.target_total_pnl_usdt == p_row.target_pnl_per_contract * D("0.98")
    assert p_row.theta == 3.5
    assert p_row.theta_decay_pct_per_day == pytest.approx(3.5 / 1975.0 * 100.0)
    assert p_row.score_components["theta"] == pytest.approx(100.0)

    # 逆向目标价不报错，在 partial_warnings 给出提示
    warn_resp = run_buy_scan(
        call_q, mode="scenario", direction="bullish", target_price=D("98000")
    )
    assert any("未高于当前指数价" in msg for msg in warn_resp.partial_warnings)
    assert warn_resp.contracts[0].target_roi_pct == D("-100")


def test_scenario_horizon_bs_vs_equal_dte_vs_exceeds_dte():
    q_long = make_quote(
        "105000", days=20, side="CALL", delta=0.35, iv=0.60, bid=D("2940"), ask=D("3000")
    )
    q_exact = make_quote(
        "105000", days=10, side="CALL", delta=0.35, iv=0.60, bid=D("1960"), ask=D("2000")
    )
    q_short = make_quote(
        "105000", days=7, side="CALL", delta=0.35, iv=0.60, bid=D("1470"), ask=D("1500")
    )

    resp = run_buy_scan(
        q_long,
        q_exact,
        q_short,
        mode="scenario",
        direction="bullish",
        target_price=D("112000"),
        horizon_days=10.0,
    )
    by_dte = {round(c.dte_days): c for c in resp.contracts}

    # 1) horizon < dte：用 BS 理论价（r=0，剩余 10 天），包含时间价值故大于到期内在值 7000
    c_long = by_dte[20]
    assert c_long.meets_filter is True
    expected_bs = bs_option_price("CALL", 112000.0, 105000.0, 10.0 / 365.0, 0.60)
    assert expected_bs is not None
    assert float(c_long.horizon_option_price) == pytest.approx(expected_bs)
    assert float(c_long.horizon_option_price) > 7000.0
    assert c_long.horizon_roi_pct > c_long.target_roi_pct
    with localcontext(prec=128):
        assert c_long.horizon_multiple == c_long.horizon_option_price / c_long.cost_per_contract
    assert c_long.horizon_note == "理论值（r=0，固定当前 IV，不含退出手续费）"

    # 2) horizon == dte：按到期内在值计算
    c_exact = by_dte[10]
    assert c_exact.horizon_option_price == D("7000")
    assert c_exact.horizon_roi_pct == c_exact.target_roi_pct
    assert c_exact.horizon_multiple == c_exact.target_payoff_multiple
    assert c_exact.horizon_note == "到达时间与到期日重合，按到期内在值计"

    # 3) horizon > dte：合约届时已到期，估值字段置空、评分归零且不进入筛选与推荐池
    c_short = by_dte[7]
    assert c_short.horizon_option_price is None
    assert c_short.horizon_roi_pct is None
    assert c_short.horizon_multiple is None
    assert c_short.horizon_note == "预期到达天数超过合约到期日，合约届时已到期"
    assert c_short.score == 0.0
    assert c_short.score_components == {}
    assert c_short.meets_filter is False


def test_scenario_horizon_excludes_missing_valuation_and_uses_ms_precision(monkeypatch):
    # 1) 仅有超期合约时，不得回退到到期 ROI 评分，也不得进入推荐池
    q_expired_before_horizon = make_quote(
        "105000", days=7, side="CALL", delta=0.35, iv=0.60, bid=D("1470"), ask=D("1500")
    )
    only_short = run_buy_scan(
        q_expired_before_horizon,
        mode="scenario",
        direction="bullish",
        target_price=D("120000"),
        horizon_days=10.0,
    )
    row_short = only_short.contracts[0]
    assert row_short.horizon_roi_pct is None
    assert row_short.score == 0.0
    assert row_short.score_components == {}
    assert row_short.meets_filter is False
    assert all(rec.contract is None for rec in only_short.recommendations.values())

    # 2) BS 估值失败（返回 None）同样踢出评分样本与推荐池
    q_valid = make_quote(
        "105000", days=20, side="CALL", delta=0.35, iv=0.60, bid=D("2940"), ask=D("3000")
    )
    monkeypatch.setattr("app.services.options.buy_analytics.bs_option_price", lambda *a, **kw: None)
    bs_failed = run_buy_scan(
        q_valid,
        mode="scenario",
        direction="bullish",
        target_price=D("120000"),
        horizon_days=10.0,
    )
    row_fail = bs_failed.contracts[0]
    assert row_fail.horizon_roi_pct is None
    assert row_fail.score == 0.0
    assert row_fail.meets_filter is False
    assert all(rec.contract is None for rec in bs_failed.recommendations.values())
    monkeypatch.undo()

    # 3) 毫秒精度判断：10 天到期合约，超期 1 毫秒（< 1e-6 天）必须判超期；提前 1 毫秒走 BS
    q_10d = make_quote(
        "105000", days=10, side="CALL", delta=0.35, iv=0.60, bid=D("1960"), ask=D("2000")
    )
    over_1ms = run_buy_scan(
        q_10d,
        mode="scenario",
        direction="bullish",
        target_price=D("112000"),
        horizon_days=10.0 + 1.0 / DAY,
    )
    c_over = over_1ms.contracts[0]
    assert c_over.horizon_option_price is None
    assert c_over.horizon_roi_pct is None
    assert c_over.score == 0.0
    assert "超过合约到期日" in (c_over.horizon_note or "")

    before_1ms = run_buy_scan(
        q_10d,
        mode="scenario",
        direction="bullish",
        target_price=D("112000"),
        horizon_days=10.0 - 1.0 / DAY,
    )
    c_before = before_1ms.contracts[0]
    assert c_before.horizon_option_price is not None
    assert c_before.horizon_roi_pct is not None
    assert c_before.score > 0
    assert c_before.horizon_note == "理论值（r=0，固定当前 IV，不含退出手续费）"


def test_scenario_mid_mark_sizing_prevents_overspend_and_handles_missing_ask():
    # mark=1900（理论含费 1924）< ask=2000（实际含费 2024），预算 2000 且 min_qty=1/step=1 -> 买不起 1 张
    q_mark_low = make_quote(
        "105000",
        days=14,
        side="CALL",
        delta=0.35,
        bid=D("1950"),
        ask=D("2000"),
        mark=D("1900"),
        min_qty="1",
        step_size="1",
    )
    resp_low = run_buy_scan(
        q_mark_low,
        mode="scenario",
        direction="bullish",
        price_basis="mark",
        budget_usdt=D("2000"),
        target_price=D("115000"),
    )
    r_low = resp_low.contracts[0]
    assert r_low.cost_per_contract == D("1924")
    assert r_low.buy_qty == D("0")
    assert r_low.total_cost_usdt == D("0")
    assert r_low.idle_budget_usdt == D("2000")
    assert r_low.target_pnl_per_contract == D("10000") - D("1924")
    assert r_low.meets_filter is False

    # mark=2100 > ask=2000（实际含费 2024），预算 2050 且 step=1 -> 按卖一可买 1 张，剩余预算非负
    q_mark_high = make_quote(
        "105000",
        days=14,
        side="CALL",
        delta=0.35,
        bid=D("1950"),
        ask=D("2000"),
        mark=D("2100"),
        min_qty="1",
        step_size="1",
    )
    resp_high = run_buy_scan(
        q_mark_high,
        mode="scenario",
        direction="bullish",
        price_basis="mark",
        budget_usdt=D("2050"),
        target_price=D("115000"),
    )
    r_high = resp_high.contracts[0]
    assert r_high.cost_per_contract == D("2124")
    assert r_high.buy_qty == D("1")
    assert r_high.total_cost_usdt == D("2024")
    assert r_high.idle_budget_usdt == D("26")

    # 无 ask 时（即使 mark 有效）可成交张数必须为 0
    q_no_ask = make_quote(
        "105000", days=14, side="CALL", delta=0.35, bid=D("1950"), ask=None, mark=D("1980")
    )
    resp_no_ask = run_buy_scan(
        q_no_ask,
        mode="scenario",
        direction="bullish",
        price_basis="mark",
        budget_usdt=D("5000"),
        target_price=D("115000"),
    )
    r_no_ask = resp_no_ask.contracts[0]
    assert r_no_ask.cost_per_contract == D("2004")
    assert r_no_ask.buy_qty == D("0")
    assert r_no_ask.total_cost_usdt == D("0")
    assert r_no_ask.idle_budget_usdt == D("5000")


def test_scenario_quality_gate_excludes_malformed_contracts_even_on_mark_basis():
    quotes = [
        make_quote("102000", days=14, delta=0.45, bid=D("3000"), ask=None, mark=D("3100")),
        make_quote("104000", days=14, delta=0.35, bid=None, ask=D("2500"), mark=D("2450")),
        make_quote("106000", days=14, delta=0.30, iv=None, bid=D("1800"), ask=D("1850")),
        make_quote("108000", days=0.20, delta=0.25, bid=D("900"), ask=D("920")),
        make_quote("110000", days=14, delta=0.20, bid=D("1600"), ask=D("1500"), mark=D("1550")),
    ]
    resp = run_buy_scan(
        *quotes,
        mode="scenario",
        direction="bullish",
        price_basis="mark",
        min_dte_days=0,
    )
    all_flags = {flag for c in resp.contracts for flag in c.flags}
    assert all_flags == {"NO_ASK", "NO_BID", "NO_IV", "NEAR_EXPIRY", "CROSSED_BOOK"}
    assert all(c.score == 0 for c in resp.contracts)
    assert all(not c.meets_filter for c in resp.contracts)
    assert all(rec.contract is None for rec in resp.recommendations.values())


def test_scenario_half_open_delta_bands_never_duplicate():
    # 边界测试：0.40 严格归 high_winrate，0.25 严格归 balanced，0.10 归 high_convexity
    q_win = make_quote("102000", days=14, delta=0.40, bid=D("3900"), ask=D("4000"))
    q_bal = make_quote("107000", days=14, delta=0.25, bid=D("1950"), ask=D("2000"))
    q_con = make_quote("115000", days=14, delta=0.10, bid=D("480"), ask=D("500"))
    resp = run_buy_scan(
        q_win,
        q_bal,
        q_con,
        mode="scenario",
        direction="bullish",
        target_price=D("125000"),
    )
    recs = resp.recommendations
    assert recs["high_winrate"].contract.symbol == q_win.instrument.symbol
    assert recs["balanced"].contract.symbol == q_bal.instrument.symbol
    assert recs["high_convexity"].contract.symbol == q_con.instrument.symbol
    symbols = [r.contract.symbol for r in recs.values()]
    assert len(set(symbols)) == 3

    # 验证只有 0.40 时不会渗漏到 balanced，只有 0.25 时不会渗漏到 high_convexity
    only_boundaries = run_buy_scan(
        q_win, q_bal, mode="scenario", direction="bullish", target_price=D("125000")
    )
    ob_recs = only_boundaries.recommendations
    assert ob_recs["high_winrate"].contract.symbol == q_win.instrument.symbol
    assert ob_recs["balanced"].contract.symbol == q_bal.instrument.symbol
    assert ob_recs["high_convexity"].contract is None


def test_hedge_partial_coverage_crash_accounting_and_okx_inverse():
    # 0.015 BTC 现货，OKX Put unit=0.01、step_size=1、min_qty=1 → 仅买 1 张覆盖 0.01，裸露 0.005
    # spot=100000，strike=90000，native_ask=0.02 BTC（USD ask=2000），days=30
    # OKX 默认开仓费：nominal = 0.0003 * 0.01 = 0.000003 BTC；cap = 0.125 * 0.0002 = 0.000025 BTC
    # fee_native = 0.000003 BTC，fee_usd = 0.30 USDT
    # cost_per_contract = 2000 * 0.01 + 0.30 = 20.30 USDT
    okx_put = make_quote(
        "90000",
        days=30,
        side="PUT",
        delta=-0.22,
        iv=0.50,
        bid=D("1960"),
        ask=D("2000"),
        mark=D("1980"),
        unit="0.01",
        min_qty="1",
        max_qty="5000",
        step_size="1",
        tick_size="0.0001",
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.0196"),
        native_ask=D("0.02"),
        native_mark=D("0.0198"),
    )
    # 同时塞一条 CALL 验证 hedge 模式只筛 PUT，且 direction 固定为 bearish
    okx_call = make_quote(
        "110000",
        days=30,
        side="CALL",
        delta=0.25,
        iv=0.52,
        bid=D("1800"),
        ask=D("1850"),
        unit="0.01",
        min_qty="1",
        step_size="1",
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.018"),
        native_ask=D("0.0185"),
    )
    resp = run_buy_scan(
        okx_put,
        okx_call,
        exchange="okx",
        underlying="BTC",
        spot="100000",
        mode="hedge",
        direction="bullish",
        holding_qty=D("0.015"),
    )
    assert resp.direction == "bearish"
    assert resp.settlement_type == "inverse"
    assert "OKX 币本位反向结算" in resp.settlement_notice
    assert len(resp.contracts) == 1
    assert resp.anchor_30d_atm_iv == pytest.approx(0.51)

    row = resp.contracts[0]
    assert row.buy_qty == D("1")
    assert row.covered_underlying_qty == D("0.01")
    assert row.uncovered_underlying_qty == D("0.005")
    assert float(row.coverage_ratio) == pytest.approx(0.01 / 0.015)

    assert row.native_fee == D("0.000003")
    assert row.fee_per_contract == D("0.3")
    assert row.native_cost_per_contract == D("0.000203")
    assert row.cost_per_contract == D("20.3")
    assert row.total_cost_usdt == D("20.3")

    # 覆盖部分现货价值 = 0.01 * 100000 = 1000；当期保费率 = 20.3 / 1000 * 100 = 2.03%
    assert row.insurance_cost_pct == D("2.03")
    assert float(row.insurance_apr_pct) == pytest.approx(2.03 * 365 / 30)
    assert row.deductible_pct == D("10")
    assert row.floor_price == D("87970")

    # 整仓初始价值 = 0.015 * 100000 = 1500
    # 暴跌 20%（S=80000）：未保=-300；Put 赔付=(90000-80000)*0.01=100；投保=-300+100-20.3=-220.3
    assert row.unhedged_pnl_down_20_usdt == D("-300")
    assert row.unhedged_pnl_down_20_pct == D("-20")
    assert row.hedged_pnl_down_20_usdt == D("-220.3")
    assert float(row.hedged_pnl_down_20_pct) == pytest.approx(-220.3 / 1500 * 100)

    # 暴跌 30%（S=70000）：未保=-450；Put 赔付=(90000-70000)*0.01=200；投保=-450+200-20.3=-270.3
    assert row.unhedged_pnl_down_30_usdt == D("-450")
    assert row.unhedged_pnl_down_30_pct == D("-30")
    assert row.hedged_pnl_down_30_usdt == D("-270.3")
    assert float(row.hedged_pnl_down_30_pct) == pytest.approx(-270.3 / 1500 * 100)

    # 含裸露部分的最大回撤（S->0）：(1500 - (90000 * 0.01 - 20.3)) / 1500 * 100
    assert float(row.max_protected_drawdown_pct) == pytest.approx((1500 - 879.7) / 1500 * 100)

    # 全额覆盖对照：holding_qty=0.02 → uncovered=0，max_protected_drawdown_pct=(S-floor)/S*100
    full_resp = run_buy_scan(
        okx_put, exchange="okx", spot="100000", mode="hedge", holding_qty=D("0.02")
    )
    full_row = full_resp.contracts[0]
    assert full_row.uncovered_underlying_qty == D("0")
    assert full_row.max_protected_drawdown_pct == (D("100000") - D("87970")) / D("100000") * 100

    # 验证暴跌 30% 减亏效率按「整仓减亏金额 / 总保费」同口径计算，不重复乘覆盖率
    # 部分覆盖（holding=0.015, covered=0.01）：saved_usdt=179.7, total_cost=20.3 -> eff_ratio=179.7/20.3
    # 全额覆盖（holding=0.02, covered=0.02）：saved_usdt=359.4, total_cost=40.6 -> eff_ratio 完全相同
    saved_pct_partial = float(row.hedged_pnl_down_30_pct - row.unhedged_pnl_down_30_pct)
    eff_partial = float(row.hedged_pnl_down_30_usdt - row.unhedged_pnl_down_30_usdt) / float(
        row.total_cost_usdt
    )
    eff_full = float(full_row.hedged_pnl_down_30_usdt - full_row.unhedged_pnl_down_30_usdt) / float(
        full_row.total_cost_usdt
    )
    assert eff_partial == pytest.approx(eff_full)
    expected_partial_protection = round(
        0.65 * min(100.0, max(0.0, 20.0 + saved_pct_partial * 3.5))
        + 0.35 * min(100.0, max(0.0, 20.0 + eff_partial * 15.0)),
        2,
    )
    assert row.score_components["protection"] == pytest.approx(expected_partial_protection)

    # OKX mid 定价口径下同步按 (native_bid + native_ask)/2 计算原生权利金与原生含费成本
    mid_resp = run_buy_scan(
        okx_put,
        exchange="okx",
        spot="100000",
        mode="scenario",
        direction="bearish",
        price_basis="mid",
    )
    mid_row = mid_resp.contracts[0]
    assert mid_row.native_premium == D("0.0198")
    assert mid_row.native_cost_per_contract == D("0.000201")


def test_hedge_recommendations_half_open_bands():
    q_tight = make_quote("95000", days=30, side="PUT", delta=-0.30, bid=D("3500"), ask=D("3600"))
    q_bal = make_quote("88000", days=30, side="PUT", delta=-0.18, bid=D("1500"), ask=D("1550"))
    q_tail = make_quote("80000", days=30, side="PUT", delta=-0.09, bid=D("480"), ask=D("500"))
    resp = run_buy_scan(q_tight, q_bal, q_tail, mode="hedge", holding_qty=D("1"))
    recs = resp.recommendations
    assert recs["tight_shield"].contract.symbol == q_tight.instrument.symbol
    assert recs["balanced_shield"].contract.symbol == q_bal.instrument.symbol
    assert recs["tail_insurance"].contract.symbol == q_tail.instrument.symbol
    assert len({r.contract.symbol for r in recs.values()}) == 3


def test_debit_spread_bull_call_and_bear_put_fees_caps_filters_and_greeks():
    # Bull Call：买 100k Call (ask=4000, fee=24) + 卖 105k Call (bid=200, 10% 封顶 fee=20)
    long_call = make_quote(
        "100000",
        days=21,
        side="CALL",
        delta=0.55,
        theta=-30.0,
        vega=60.0,
        bid=D("3900"),
        ask=D("4000"),
        step_size="0.01",
        min_qty="0.01",
        max_qty="100",
    )
    short_call_capped = make_quote(
        "105000",
        days=21,
        side="CALL",
        delta=0.20,
        theta=-12.0,
        vega=35.0,
        bid=D("200"),
        ask=D("210"),
        step_size="0.05",
        min_qty="0.05",
        max_qty="50",
    )
    # 必亏组合（width <= net_cost）：买 100k(ask=4000) 卖 101k(bid=3000)
    # net_cost = 1000 + 24 + 24 = 1048 > width=1000，必须剔除
    short_call_unprofitable = make_quote(
        "101000",
        days=21,
        side="CALL",
        delta=0.45,
        bid=D("3000"),
        ask=D("3050"),
    )
    # 卖腿无 bid -> 必须剔除
    short_call_no_bid = make_quote(
        "108000",
        days=21,
        side="CALL",
        delta=0.15,
        bid=None,
        ask=D("120"),
    )
    # 不同 unit（2 vs 1）-> 严格隔离不可配对
    short_call_diff_unit = make_quote(
        "106000",
        days=21,
        side="CALL",
        delta=0.18,
        bid=D("600"),
        ask=D("620"),
        unit="2",
    )

    resp = run_buy_scan(
        long_call,
        short_call_capped,
        short_call_unprofitable,
        short_call_no_bid,
        short_call_diff_unit,
        mode="debit_spread",
        direction="bullish",
        budget_usdt=D("1000"),
        target_price=D("110000"),
    )
    assert resp.contracts == []
    # 只应留下合法配对：100k+105k 与 101k+105k，剔除必亏、无 bid、跨 unit 组合
    pair_keys = {(s.long_strike, s.short_strike) for s in resp.spreads}
    assert (D("100000"), D("101000")) not in pair_keys
    assert all(s.short_strike != D("108000") for s in resp.spreads)
    assert all(s.short_strike != D("106000") for s in resp.spreads)

    spread = next(
        s
        for s in resp.spreads
        if s.long_strike == D("100000") and s.short_strike == D("105000")
    )
    assert spread.long_fee_per_contract == D("24")
    assert spread.short_fee_per_contract == D("20")  # 10% * 200 = 20 < 24，独立触发封顶
    assert spread.net_cost_per_contract == D("3844")
    assert spread.max_loss_per_contract == D("3844")
    assert spread.max_profit_per_contract == D("1156")  # 5000 - 3844
    with localcontext(prec=128):
        assert spread.reward_risk_ratio == D("1156") / D("3844")
        assert spread.cost_saving_pct == D("180") / D("4024") * 100
    assert spread.breakeven_price == D("103844")
    assert spread.required_move_pct == D("3.844")
    # 步长取双腿最大 step=0.05，预算 1000 / 3844 = 0.2601 -> 向下取整为 0.25
    assert spread.qty == D("0.25")
    assert spread.total_max_loss_usdt == D("0.25") * D("3844")
    assert spread.total_max_profit_usdt == D("0.25") * D("1156")
    # 目标价 110000 超过 K2=105000，收益封顶在宽度 5000 - 3844 = 1156
    assert spread.scenario_pnl_per_contract == D("1156")
    # 净 Greeks 相对裸买显著减负
    assert spread.net_delta == pytest.approx(0.35)
    assert spread.net_theta == pytest.approx(-18.0)  # 从 -30 减负至 -18
    assert spread.net_vega == pytest.approx(25.0)  # 从 60 减负至 25
    assert any("双腿分开成交不保证锁定净价" in note for note in spread.notes)

    # Bear Put Spread：买高行权价 100000 Put + 卖低行权价 92000 Put
    long_put = make_quote(
        "100000",
        days=21,
        side="PUT",
        delta=-0.50,
        theta=-28.0,
        vega=55.0,
        bid=D("3700"),
        ask=D("3800"),
    )
    short_put = make_quote(
        "92000",
        days=21,
        side="PUT",
        delta=-0.20,
        theta=-14.0,
        vega=32.0,
        bid=D("1200"),
        ask=D("1240"),
    )
    bear_resp = run_buy_scan(
        long_put, short_put, mode="debit_spread", direction="bearish", target_price=D("90000")
    )
    assert len(bear_resp.spreads) == 1
    bs = bear_resp.spreads[0]
    assert bs.side == "PUT" and bs.long_strike == D("100000") and bs.short_strike == D("92000")
    assert bs.net_cost_per_contract == D("2648")  # (3800 - 1200) + 24 + 24
    assert bs.max_profit_per_contract == D("5352")  # 8000 - 2648
    assert bs.breakeven_price == D("97352")
    assert bs.required_move_pct == D("2.648")
    assert bs.net_delta == pytest.approx(-0.30)
    assert bs.net_theta == pytest.approx(-14.0)
    assert bs.scenario_pnl_per_contract == D("5352")


def test_debit_spread_okx_native_cashflow_and_top30_cap():
    # 同到期 12 条合法 CALL 腿可配出 C(12, 2)=66 对价差，验证流式堆裁剪只保留 Top 30
    quotes: list[Quote] = []
    for idx in range(12):
        strike = 96000 + idx * 1000
        # 构造严格单调且具吸引力的价格与 Delta（都在 [0.15, 0.50] 内，兼作买腿和卖腿）
        native_bid = D("0.0800") - D(idx) * D("0.0050")
        native_ask = native_bid + D("0.0010")
        delta = 0.50 - idx * 0.03
        quotes.append(
            make_quote(
                str(strike),
                days=21,
                side="CALL",
                delta=delta,
                theta=-20.0 + idx * 1.0,
                vega=45.0 - idx * 2.0,
                bid=native_bid * D("100000"),
                ask=native_ask * D("100000"),
                unit="0.01",
                min_qty="1",
                max_qty="1000",
                step_size="1",
                tick_size="0.0001",
                settlement_type="inverse",
                settle_currency="BTC",
                quote_currency="BTC",
                native_bid=native_bid,
                native_ask=native_ask,
            )
        )

    resp = run_buy_scan(
        *quotes,
        exchange="okx",
        underlying="BTC",
        spot="100000",
        mode="debit_spread",
        direction="bullish",
        budget_usdt=D("5000"),
        target_price=D("112000"),
    )
    assert len(resp.spreads) == 30
    assert [s.score for s in resp.spreads] == sorted((s.score for s in resp.spreads), reverse=True)

    sample = resp.spreads[0]
    assert sample.quote_currency == "BTC"
    assert sample.native_long_ask is not None and sample.native_short_bid is not None
    assert sample.native_long_fee is not None and sample.native_short_fee is not None
    expected_native_net = (
        (sample.native_long_ask - sample.native_short_bid) * sample.unit
        + sample.native_long_fee
        + sample.native_short_fee
    )
    assert sample.native_net_cost_per_contract == expected_native_net
    assert sample.net_cost_per_contract == expected_native_net * D("100000")
    assert any("双腿分开成交不保证锁定净价" in note for note in sample.notes)

    assert set(resp.recommendations) == {"high_winrate", "balanced", "high_rr"}
    assert all(
        rec.spread is not None and rec.contract is None
        for rec in resp.recommendations.values()
    )
    assert resp.recommendations["balanced"].spread.score == max(s.score for s in resp.spreads)
    # 三档最优遍历全量 66 对可开仓组合维护，不因 Top 30 裁剪而漏掉全场最高盈亏比组合
    assert resp.recommendations["high_rr"].spread.reward_risk_ratio >= max(
        s.reward_risk_ratio for s in resp.spreads
    )
    assert resp.recommendations["high_rr"].spread.long_strike == D("96000")
    assert resp.recommendations["high_rr"].spread.short_strike == D("107000")


def test_debit_spread_common_step_lcm_and_qty_bounds_intersection():
    # 双腿 step 分别为 0.2 和 0.3 -> 共同最小公倍数步长为 0.6
    long_call = make_quote(
        "100000",
        days=21,
        side="CALL",
        delta=0.55,
        bid=D("3900"),
        ask=D("4000"),
        step_size="0.2",
        min_qty="0.2",
        max_qty="10",
    )
    short_call = make_quote(
        "105000",
        days=21,
        side="CALL",
        delta=0.20,
        bid=D("2000"),
        ask=D("2040"),
        step_size="0.3",
        min_qty="0.3",
        max_qty="10",
    )
    # 单张净成本 = (4000 - 2000) + 24 + 24 = 2048
    # 1) 预算 1000 最多买 0.488 张 < 共同步长 0.6 -> qty 必须为 0（不可产出非法 0.3）
    resp_zero = run_buy_scan(
        long_call,
        short_call,
        mode="debit_spread",
        direction="bullish",
        budget_usdt=D("1000"),
        target_price=D("110000"),
    )
    assert resp_zero.spreads[0].qty == D("0")

    # 2) 预算 3200 -> 3200 / 2048 = 1.5625 张 -> 按共同步长 0.6 向下取整为 1.2（同时整除 0.2 与 0.3）
    resp_lcm = run_buy_scan(
        long_call,
        short_call,
        mode="debit_spread",
        direction="bullish",
        budget_usdt=D("3200"),
        target_price=D("110000"),
    )
    qty = resp_lcm.spreads[0].qty
    assert qty == D("1.2")
    assert qty % D("0.2") == 0 and qty % D("0.3") == 0

    # 3) 双腿上下限无交集（min_qty_bound=5 > max_qty_bound=4）-> qty 必须为 0 且不进入推荐
    long_hi_min = make_quote(
        "100000",
        days=21,
        side="CALL",
        delta=0.55,
        bid=D("3900"),
        ask=D("4000"),
        step_size="1",
        min_qty="5",
        max_qty="10",
    )
    short_lo_max = make_quote(
        "105000",
        days=21,
        side="CALL",
        delta=0.20,
        bid=D("2000"),
        ask=D("2040"),
        step_size="1",
        min_qty="1",
        max_qty="4",
    )
    resp_empty_bounds = run_buy_scan(
        long_hi_min,
        short_lo_max,
        mode="debit_spread",
        direction="bullish",
        budget_usdt=D("100000"),
        target_price=D("110000"),
    )
    assert resp_empty_bounds.spreads[0].qty == D("0")
    assert all(rec.spread is None for rec in resp_empty_bounds.recommendations.values())


def test_debit_spread_okx_requires_native_quotes_and_native_usd_consistency():
    # 买腿有效原生卖一=0.04，故意让 USD ask 与 native*spot 有微小偏差，验证最终以同刻 spot 折算一致
    long_valid = make_quote(
        "100000",
        days=21,
        side="CALL",
        delta=0.50,
        bid=D("3950"),
        ask=D("4015"),  # 故意偏离 0.04 * 100000 = 4000
        unit="0.01",
        min_qty="1",
        step_size="1",
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.0395"),
        native_ask=D("0.0400"),
    )
    short_valid = make_quote(
        "105000",
        days=21,
        side="CALL",
        delta=0.25,
        bid=D("1990"),  # 故意偏离 0.02 * 100000 = 2000
        ask=D("2050"),
        unit="0.01",
        min_qty="1",
        step_size="1",
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.0200"),
        native_ask=D("0.0205"),
    )
    # 缺失 native_bid 的卖腿（即便有 USD bid）必须被剔除
    short_missing_native = make_quote(
        "106000",
        days=21,
        side="CALL",
        delta=0.20,
        bid=D("1500"),
        ask=D("1550"),
        unit="0.01",
        min_qty="1",
        step_size="1",
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=None,
        native_ask=D("0.0155"),
    )
    # 原生净成本 <= 0（native_short_bid=0.0410 > native_long_ask=0.0400），即使 USD bid 更低也必须剔除
    short_nonpositive_native = make_quote(
        "107000",
        days=21,
        side="CALL",
        delta=0.18,
        bid=D("1000"),
        ask=D("1040"),
        unit="0.01",
        min_qty="1",
        step_size="1",
        settlement_type="inverse",
        settle_currency="BTC",
        quote_currency="BTC",
        native_bid=D("0.0410"),
        native_ask=D("0.0415"),
    )

    resp = run_buy_scan(
        long_valid,
        short_valid,
        short_missing_native,
        short_nonpositive_native,
        exchange="okx",
        underlying="BTC",
        spot="100000",
        mode="debit_spread",
        direction="bullish",
        budget_usdt=D("5000"),
        target_price=D("110000"),
    )
    assert len(resp.spreads) == 1
    s = resp.spreads[0]
    assert s.short_strike == D("105000")
    assert s.long_ask == D("4000")
    assert s.short_bid == D("2000")
    expected_native_net = (
        (D("0.0400") - D("0.0200")) * D("0.01") + s.native_long_fee + s.native_short_fee
    )
    assert s.native_net_cost_per_contract == expected_native_net
    assert s.net_cost_per_contract == expected_native_net * D("100000")


def test_debit_spread_top30_prioritizes_tradable_deterministic_and_basis_warning():
    # 构造 9 条高 min_qty 不可开仓腿（产生 C(9,2)=36 个 qty=0 组合）+ 2 条可开仓腿（1 个 qty>0 组合）
    unaffordable: list[Quote] = []
    for idx in range(9):
        strike = 96000 + idx * 1000
        bid = D("6000") - D(idx) * D("500")
        unaffordable.append(
            make_quote(
                str(strike),
                days=21,
                side="CALL",
                delta=0.50 - idx * 0.03,
                bid=bid,
                ask=bid + D("80"),
                min_qty="10",
                step_size="10",
                symbol=f"UNAF-{strike}-C",
            )
        )
    # 另给不同 unit 桶放一对可开仓组合，避免跨腿配对干扰，确保只有这一对 qty > 0
    tradable_long = make_quote(
        "101000",
        days=21,
        side="CALL",
        delta=0.42,
        bid=D("3400"),
        ask=D("3500"),
        unit="0.1",
        min_qty="1",
        step_size="1",
        symbol="TRAD-101000-C",
    )
    tradable_short = make_quote(
        "106000",
        days=21,
        side="CALL",
        delta=0.18,
        bid=D("1450"),
        ask=D("1500"),
        unit="0.1",
        min_qty="1",
        step_size="1",
        symbol="TRAD-106000-C",
    )

    quotes_fwd = [*unaffordable, tradable_long, tradable_short]
    quotes_rev = list(reversed(quotes_fwd))

    resp_fwd = run_buy_scan(
        *quotes_fwd,
        mode="debit_spread",
        direction="bullish",
        price_basis="mid",
        budget_usdt=D("500"),
        target_price=D("115000"),
    )
    resp_rev = run_buy_scan(
        *quotes_rev,
        mode="debit_spread",
        direction="bullish",
        price_basis="ask",
        budget_usdt=D("500"),
        target_price=D("115000"),
    )

    # 1) 响应 price_basis 固定为 "ask"，传非 "ask" 时附带口径提示
    assert resp_fwd.price_basis == "ask"
    assert "借方价差固定按买腿卖一/卖腿买一计算" in resp_fwd.partial_warnings
    assert resp_rev.price_basis == "ask"
    assert "借方价差固定按买腿卖一/卖腿买一计算" not in resp_rev.partial_warnings

    # 2) 36 个 qty=0 组合绝不挤掉 qty>0 组合，可开仓组合稳居 Top 30 首位且三档推荐均有值
    assert len(resp_fwd.spreads) == 30
    assert resp_fwd.spreads[0].long_symbol == "TRAD-101000-C"
    assert resp_fwd.spreads[0].short_symbol == "TRAD-106000-C"
    assert resp_fwd.spreads[0].qty > 0
    assert all(
        rec.spread is not None and rec.spread.qty > 0
        for rec in resp_fwd.recommendations.values()
    )

    # 3) 输入顺序颠倒后，Top 30 列表与三档推荐完全一致（精确确定性排序键）
    assert [(s.long_symbol, s.short_symbol, s.score) for s in resp_fwd.spreads] == [
        (s.long_symbol, s.short_symbol, s.score) for s in resp_rev.spreads
    ]
    for tier in ("high_winrate", "balanced", "high_rr"):
        assert (
            resp_fwd.recommendations[tier].spread.long_symbol
            == resp_rev.recommendations[tier].spread.long_symbol
        )
        assert (
            resp_fwd.recommendations[tier].spread.short_symbol
            == resp_rev.recommendations[tier].spread.short_symbol
        )


@pytest.mark.parametrize("mode", ["scenario", "hedge", "debit_spread"])
def test_empty_or_expired_chain_returns_safe_structure(mode):
    expired = make_quote("100000", days=-1)
    resp = run_buy_scan(expired, mode=mode)
    assert resp.contracts == []
    assert resp.spreads == []
    assert resp.term_structure == []
    assert resp.anchor_30d_atm_iv is None
    assert len(resp.recommendations) == 3
    assert all(r.contract is None and r.spread is None for r in resp.recommendations.values())
