"""卖 Call 备兑引擎与 Binance/OKX 买卖双视角比价引擎的离线单测。"""

from datetime import UTC, datetime
from decimal import Decimal
from math import sqrt

import pytest

from app.models.options_put import ChainSnapshot, Instrument, Quote
from app.models.options_radar import CompareScanParams, SellCallScanParams
from app.services.options.compare import build_exchange_compare
from app.services.options.sell_call import build_sell_call_scan

D = Decimal
DAY = 86_400_000
# 2026-12-04 08:00 UTC（周五），便于精确验证周度/月度/季度/日度到期分类。
NOW = int(datetime(2026, 12, 4, 8, tzinfo=UTC).timestamp() * 1000)


def make_binance_quote(
    strike="110000",
    days=7,
    side="CALL",
    delta=0.22,
    iv=0.55,
    *,
    bid="2000",
    ask="2040",
    mark="2020",
    unit="1",
    min_qty="0.01",
    max_qty="10000",
    step_size="0.01",
    tick_size="5",
    symbol=None,
    **kwargs,
) -> Quote:
    expiry = NOW + int(days * DAY)
    inst = Instrument(
        symbol=symbol or f"BTC-BN-{expiry}-{strike}-{side}",
        side=side,
        expiry_ms=expiry,
        strike=D(str(strike)),
        unit=D(str(unit)),
        min_qty=D(str(min_qty)),
        max_qty=D(str(max_qty)),
        step_size=D(str(step_size)),
        tick_size=D(str(tick_size)),
        settlement_type="linear",
        settle_currency="USDT",
        quote_currency="USDT",
        native_tick_size=None,
    )
    defaults = {
        "bid": D(str(bid)) if bid is not None else None,
        "ask": D(str(ask)) if ask is not None else None,
        "mark": D(str(mark)) if mark is not None else None,
        "bid_iv": iv - 0.01 if iv is not None else None,
        "ask_iv": iv + 0.01 if iv is not None else None,
        "mark_iv": iv,
        "delta": delta,
        "volume": 120.0,
        "open_interest": 300.0,
        "open_interest_usd": 30_000_000.0,
    }
    defaults.update(kwargs)
    return Quote(inst, **defaults)


def make_okx_quote(
    strike="110000",
    days=7,
    side="CALL",
    delta=0.22,
    iv=0.52,
    *,
    spot="100000",
    native_bid="0.0200",
    native_ask="0.0204",
    native_mark="0.0202",
    unit="0.01",
    min_qty="1",
    max_qty="10000",
    step_size="1",
    native_tick_size="0.0001",
    currency="BTC",
    symbol=None,
    **kwargs,
) -> Quote:
    expiry = NOW + int(days * DAY)
    spot_d = D(str(spot))
    nb = D(str(native_bid)) if native_bid is not None else None
    na = D(str(native_ask)) if native_ask is not None else None
    nm = D(str(native_mark)) if native_mark is not None else None
    tick = D(str(native_tick_size))
    inst = Instrument(
        symbol=symbol or f"{currency}-USD-OKX-{expiry}-{strike}-{side}",
        side=side,
        expiry_ms=expiry,
        strike=D(str(strike)),
        unit=D(str(unit)),
        min_qty=D(str(min_qty)),
        max_qty=D(str(max_qty)),
        step_size=D(str(step_size)),
        tick_size=tick,
        settlement_type="inverse",
        settle_currency=currency,
        quote_currency=currency,
        native_tick_size=tick,
    )
    defaults = {
        "bid": nb * spot_d if nb is not None else None,
        "ask": na * spot_d if na is not None else None,
        "mark": nm * spot_d if nm is not None else None,
        "native_bid": nb,
        "native_ask": na,
        "native_mark": nm,
        "forward_price": spot_d,
        "bid_iv": iv - 0.01 if iv is not None else None,
        "ask_iv": iv + 0.01 if iv is not None else None,
        "mark_iv": iv,
        "delta": delta,
        "volume": 80.0,
        "open_interest": 250.0,
        "open_interest_usd": 25_000_000.0,
    }
    defaults.update(kwargs)
    return Quote(inst, **defaults)


def scan_call(
    *quotes: Quote,
    exchange: str = "binance",
    underlying: str = "BTC",
    spot: str = "100000",
    as_of_ms: int = NOW,
    stale: bool = False,
    **kwargs,
):
    snap = ChainSnapshot(exchange, underlying, as_of_ms, D(spot), as_of_ms, quotes)
    params = SellCallScanParams(**({"exchange": exchange, "underlying": underlying} | kwargs))
    return build_sell_call_scan(snap, params, now_ms=NOW, stale=stale)


# ---------------------------------------------------------------------------
# 卖 Call 备兑测试
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("basis", "expected_price"),
    [("bid", D("2000")), ("mid", D("2020")), ("mark", D("2013"))],
)
def test_sell_call_binance_core_metrics_and_basis(basis, expected_price):
    q = make_binance_quote(
        strike="110000",
        days=7,
        delta=0.22,
        bid="2000",
        ask="2040",
        mark="2013",
        tick_size="5",
    )
    resp = scan_call(
        q,
        holding_qty=D("1.559"),
        price_basis=basis,
        min_premium_usdt=D(0),
    )

    assert resp.settlement_type == "linear"
    assert resp.settle_currency == "USDT"
    assert resp.quote_currency == "USDT"
    assert "USDT 保证金" in resp.settlement_notice
    assert resp.fee_rate_used == D("0.00024")
    assert resp.fee_cap_ratio_used == D("0.10")
    assert len(resp.contracts) == 1

    r = resp.contracts[0]
    # 1.559 按 step=0.01 向下取整为 1.55，闲置 0.009 BTC
    assert r.sell_qty == D("1.55")
    assert r.covered_underlying_qty == D("1.55")
    assert r.idle_underlying_qty == D("0.009")
    assert r.collateral_value_usdt == D("155000")

    # 开仓费：0.00024 * 100000 * 1 = 24 USDT（低于 10% 封顶）
    assert r.premium == expected_price
    assert r.fee_per_contract == D("24")
    assert r.native_fee is None
    assert r.fee_cap_applied is False
    net = expected_price - D("24")
    assert r.net_premium_per_contract == net
    assert r.native_net_premium_per_contract is None

    # 静态年化、有效卖价、防卖飞空间与被行权综合年化
    expected_eff_sell = D("110000") + net
    assert r.effective_sell_price == expected_eff_sell
    assert r.upside_room_pct == D("10")
    assert r.effective_upside_pct == (expected_eff_sell - D("100000")) / D("100000") * 100
    assert float(r.static_net_apr_pct) == pytest.approx(float(net / D("100000") * 100 * 365 / 7))
    assert float(r.exercised_apr_pct) == pytest.approx(
        float((expected_eff_sell - D("100000")) / D("100000") * 100 * 365 / 7)
    )
    assert float(r.daily_yield_per_contract) == pytest.approx(float(net / 7))
    assert r.total_net_premium_usdt == net * D("1.55")
    assert float(r.capital_daily_yield_usdt) == pytest.approx(float(net * D("1.55") / 7))
    assert r.abs_delta == pytest.approx(0.22)
    assert r.assign_prob_pct == pytest.approx(22.0)

    # 建议限价：min(mid=2020, mark=2013)=2013，按 tick=5 向下取整为 2010
    assert r.suggested_limit_price == D("2010")
    assert r.suggested_limit_native is None
    assert r.cost_basis_profit_pct is None
    assert isinstance(r.model_dump(mode="json")["effective_sell_price"], float)


def test_sell_call_okx_inverse_coverage_native_fee_cap_and_limit():
    # 常规权利金（走名义费率 0.03%）+ 极低权利金（触发 12.5% 封顶）
    normal_q = make_okx_quote(
        strike="110000",
        days=7,
        delta=0.22,
        spot="100000",
        native_bid="0.0200",
        native_ask="0.0208",
        native_mark="0.02037",
        unit="0.01",
    )
    capped_q = make_okx_quote(
        strike="130000",
        days=7,
        delta=0.12,
        spot="100000",
        native_bid="0.0010",
        native_ask="0.00104",
        native_mark="0.00102",
        unit="0.01",
    )
    # 极端场景：native_bid 非 tick 整数倍且 native_mark 低于 native_bid，确保限价不低于 native_bid
    odd_bid_q = make_okx_quote(
        strike="120000",
        days=7,
        delta=0.15,
        spot="100000",
        native_bid="0.01005",
        native_ask="0.01040",
        native_mark="0.00990",
        unit="0.01",
    )
    resp = scan_call(
        normal_q,
        capped_q,
        odd_bid_q,
        exchange="okx",
        holding_qty=D("0.055"),
        min_premium_usdt=D(0),
    )

    assert resp.settlement_type == "inverse"
    assert resp.settle_currency == "BTC"
    assert resp.quote_currency == "BTC"
    assert "OKX 币本位反向结算" in resp.settlement_notice
    assert resp.fee_rate_used == D("0.0003")
    assert resp.fee_cap_ratio_used == D("0.125")

    by_strike = {r.strike: r for r in resp.contracts}
    r_normal = by_strike[D("110000")]
    # 0.055 BTC / (0.01 BTC/张) = 5 张，闲置 0.005 BTC
    assert r_normal.sell_qty == D("5")
    assert r_normal.covered_underlying_qty == D("0.05")
    assert r_normal.idle_underlying_qty == D("0.005")
    assert r_normal.collateral_value_usdt == D("5000")
    # 原生开仓费：0.0003 * 0.01 = 0.000003 BTC -> 折 USD = 0.3 USDT
    assert r_normal.native_fee == D("0.000003")
    assert r_normal.fee_per_contract == D("0.3")
    assert r_normal.fee_cap_applied is False
    assert r_normal.native_net_premium_per_contract == D("0.0002") - D("0.000003")
    assert r_normal.net_premium_per_contract == D("20") - D("0.3")
    # 建议原生限价：min(mid=0.0204, mark=0.02037)=0.02037 按 0.0001 向下取整 = 0.0203 >= native_bid
    assert r_normal.suggested_limit_native == D("0.0203")
    assert r_normal.suggested_limit_price == D("2030")

    # 触发 12.5% 费率封顶：gross_native = 0.0010 * 0.01 = 0.00001 BTC，cap = 0.00000125 BTC < 0.000003
    r_capped = by_strike[D("130000")]
    assert r_capped.fee_cap_applied is True
    assert r_capped.native_fee == D("0.00000125")
    assert r_capped.fee_per_contract == D("0.125")
    assert r_capped.fee_drag_pct == D("12.5")

    # 保底不低于 native_bid
    r_odd = by_strike[D("120000")]
    assert r_odd.suggested_limit_native == D("0.01005")

    # 持币不足 1 张（0.005 < 0.01）时 sell_qty=0，不得进入任何推荐
    tiny_resp = scan_call(normal_q, exchange="okx", holding_qty=D("0.005"), min_premium_usdt=D(0))
    assert tiny_resp.contracts[0].sell_qty == D(0)
    assert tiny_resp.contracts[0].idle_underlying_qty == D("0.005")
    assert all(
        rec.contract is None and rec.fallback_contract is None
        for rec in tiny_resp.recommendations.values()
    )


def test_sell_call_target_sell_price_and_cost_basis_profit():
    q_hit = make_binance_quote(strike="110000", days=10, delta=0.22, bid="2024", ask="2060")
    q_miss = make_binance_quote(strike="106000", days=10, delta=0.30, bid="3024", ask="3080")

    resp = scan_call(
        q_hit,
        q_miss,
        holding_qty=D("1"),
        target_sell_price=D("111000"),
        cost_basis_price=D("95000"),
        min_premium_usdt=D(0),
    )
    by_strike = {r.strike: r for r in resp.contracts}
    # 110000 + (2024 - 24) = 112000 >= 111000 -> 达标
    hit = by_strike[D("110000")]
    assert hit.effective_sell_price == D("112000")
    assert hit.meets_target_price is True
    assert hit.meets_filter is True
    assert float(hit.cost_basis_profit_pct) == pytest.approx(
        float((D("112000") - D("95000")) / D("95000") * 100)
    )

    # 106000 + (3024 - 24) = 109000 < 111000 -> 未达标
    miss = by_strike[D("106000")]
    assert miss.effective_sell_price == D("109000")
    assert miss.meets_target_price is False
    assert miss.meets_filter is False

    # aggressive 档位（[0.28, 0.40)）无达标合约，回退到最接近候选并说明原因
    agg = resp.recommendations["aggressive"]
    assert agg.contract is None
    assert agg.fallback_contract is not None
    assert "仅供对照" in agg.note


def test_sell_call_term_structure_uses_full_chain_and_filters_calls_only():
    # 到期 14 天（双侧平均 ATM IV=0.50）与到期 42 天（ATM IV=0.70），30D 按总方差插值
    t1, t2 = 14, 42
    iv1, iv2 = 0.50, 0.70
    quotes = (
        make_binance_quote(strike="95000", days=t1, side="PUT", delta=-0.25, iv=0.40),
        make_binance_quote(strike="95000", days=t1, side="CALL", delta=0.75, iv=0.60),
        make_binance_quote(strike="105000", days=t1, side="CALL", delta=0.25, iv=0.50),
        make_binance_quote(strike="100000", days=t2, side="PUT", delta=-0.50, iv=iv2),
        make_binance_quote(strike="100000", days=t2, side="CALL", delta=0.50, iv=iv2),
        # 已过期合约必须剔除
        make_binance_quote(strike="105000", days=0, side="CALL", delta=0.25, iv=0.80),
        make_binance_quote(strike="105000", days=-2, side="CALL", delta=0.25, iv=0.80),
    )
    resp = scan_call(*quotes, min_premium_usdt=D(0))

    assert all("PUT" not in r.symbol for r in resp.contracts)
    assert len(resp.contracts) == 3
    assert len(resp.term_structure) == 2

    term14, term42 = resp.term_structure
    assert term14.atm_iv == pytest.approx(0.50)
    assert term14.put_25d_iv == pytest.approx(0.40)
    assert term42.atm_iv == pytest.approx(0.70)

    w1, w2 = iv1**2 * t1, iv2**2 * t2
    expected_30d = sqrt((w1 + (w2 - w1) * (30 - t1) / (t2 - t1)) / 30)
    assert resp.anchor_30d_atm_iv == pytest.approx(expected_30d)
    assert term14.structure_signal == "contango"
    assert term42.structure_signal == "backwardation"


def test_sell_call_three_tier_half_open_delta_bands_no_overlap():
    # 边界值 0.10 -> conservative，0.18 -> balanced（不进 conservative），
    # 0.28 -> aggressive（不进 balanced），0.40 -> 不进 aggressive（严格半开 [0.28, 0.40)）
    quotes = (
        make_binance_quote(strike="118000", days=14, delta=0.10, bid="1200", ask="1220"),
        make_binance_quote(strike="114000", days=14, delta=0.18, bid="2200", ask="2230"),
        make_binance_quote(strike="110000", days=14, delta=0.28, bid="3600", ask="3650"),
        make_binance_quote(strike="106000", days=14, delta=0.40, bid="5100", ask="5160"),
    )
    resp = scan_call(*quotes, min_premium_usdt=D(0), min_abs_delta=0.10, max_abs_delta=0.40)

    cons = resp.recommendations["conservative"].contract
    bal = resp.recommendations["balanced"].contract
    agg = resp.recommendations["aggressive"].contract

    assert cons is not None and cons.abs_delta == pytest.approx(0.10)
    assert bal is not None and bal.abs_delta == pytest.approx(0.18)
    assert agg is not None and agg.abs_delta == pytest.approx(0.28)
    assert len({cons.symbol, bal.symbol, agg.symbol}) == 3

    # 边界 0.18：仅命中 balanced，conservative 与 aggressive 走 fallback（含档位 Delta）
    only_018 = scan_call(quotes[1], min_premium_usdt=D(0), max_abs_delta=0.40)
    assert only_018.recommendations["balanced"].contract is not None
    assert only_018.recommendations["conservative"].contract is None
    assert only_018.recommendations["conservative"].fallback_contract is not None
    assert "档位 Delta" in only_018.recommendations["conservative"].note
    assert only_018.recommendations["aggressive"].contract is None
    assert "档位 Delta" in only_018.recommendations["aggressive"].note

    # 边界 0.28：仅命中 aggressive，balanced 走 fallback（含档位 Delta）
    only_028 = scan_call(quotes[2], min_premium_usdt=D(0), max_abs_delta=0.40)
    assert only_028.recommendations["aggressive"].contract is not None
    assert only_028.recommendations["balanced"].contract is None
    assert only_028.recommendations["balanced"].fallback_contract is not None
    assert "档位 Delta" in only_028.recommendations["balanced"].note

    # 边界 0.40：三档严格半开均不命中，aggressive 走 fallback（含档位 Delta）
    only_040 = scan_call(quotes[3], min_premium_usdt=D(0), max_abs_delta=0.40)
    assert all(rec.contract is None for rec in only_040.recommendations.values())
    assert only_040.recommendations["aggressive"].fallback_contract is not None
    assert "档位 Delta" in only_040.recommendations["aggressive"].note

    # 验证评分分量齐全且严格位于 [0, 100]
    for r in resp.contracts:
        assert set(r.score_components) == {"yield", "upside", "vol", "liquidity", "expiry"}
        assert 0 <= r.score <= 100
        assert all(0 <= v <= 100 for v in r.score_components.values())


def test_sell_call_okx_missing_native_refs_clears_both_suggested_limits():
    # OKX 币本位合约虽有 USD 报价，但原生参考价全缺时，两建议限价必须同时置空
    q_missing_native = make_okx_quote(
        strike="110000",
        days=7,
        delta=0.22,
        spot="100000",
        native_bid=None,
        native_ask=None,
        native_mark=None,
        bid=D("2000"),
        ask=D("2040"),
        mark=D("2020"),
    )
    resp = scan_call(q_missing_native, exchange="okx", holding_qty=D("0.05"), min_premium_usdt=D(0))
    row = resp.contracts[0]
    assert row.bid == D("2000")
    assert row.suggested_limit_native is None
    assert row.suggested_limit_price is None


def test_sell_call_zero_cost_basis_and_target_sell_price_guard_against_zero_division():
    q = make_binance_quote(strike="110000", days=10, delta=0.22, bid="2000", ask="2040")
    snap = ChainSnapshot("binance", "BTC", NOW, D("100000"), NOW, (q,))
    # 绕过 Pydantic 构造零值参数，验证服务层显式校验 > 0 防御除零
    params = SellCallScanParams.model_construct(
        exchange="binance",
        underlying="BTC",
        holding_qty=D("1"),
        min_premium_usdt=D(0),
        cost_basis_price=D(0),
        target_sell_price=D(0),
    )
    resp = build_sell_call_scan(snap, params, now_ms=NOW)
    assert len(resp.contracts) == 1
    row = resp.contracts[0]
    assert row.cost_basis_profit_pct is None
    assert row.meets_target_price is True
    assert row.score > 0


def test_sell_call_flags_near_expiry_no_bid_crossed_never_recommended():
    quotes = (
        make_binance_quote(strike="110000", days=0.24, delta=0.22, bid="500", ask="510"),
        make_binance_quote(strike="112000", days=7, delta=0.22, bid=None, ask="900", mark="850"),
        make_binance_quote(strike="114000", days=7, delta=0.22, bid="1200", ask="1100"),
        make_binance_quote(strike="116000", days=7, delta=-0.22, bid="1000", ask="1020"),
    )
    resp = scan_call(*quotes, min_dte_days=0, price_basis="mark", min_premium_usdt=D(0))

    all_flags = {flag for r in resp.contracts for flag in r.flags}
    assert all_flags == {"NEAR_EXPIRY", "NO_BID", "CROSSED_BOOK"}
    assert all(
        rec.contract is None and rec.fallback_contract is None
        for rec in resp.recommendations.values()
    )


def test_sell_call_matrix_caps_24_strikes_hits_first_descending():
    quotes = []
    # 构造 30 个行权价：包含 2 个较远命中、多个 [spot, spot*1.45] 虚值，以及若干实值与极远虚值
    for idx in range(30):
        strike = 85000 + idx * 3000  # 85000 .. 172000
        in_delta = strike in (151000, 154000)
        quotes.append(
            make_binance_quote(
                strike=str(strike),
                days=14,
                delta=0.20 if in_delta else 0.05,
                bid="1000",
                ask="1020",
            )
        )
    resp = scan_call(*quotes, min_premium_usdt=D(0), min_abs_delta=0.15, max_abs_delta=0.30)

    strikes = resp.matrix.strikes
    assert len(strikes) == 24
    # 命中合约（151000, 154000）必须入选，且最终从高到低排序
    assert "151000" in strikes and "154000" in strikes
    nums = [D(s) for s in strikes]
    assert nums == sorted(nums, reverse=True)
    # 矩阵细胞 key 格式检查
    expiry_date = resp.term_structure[0].expiry_date
    assert f"{expiry_date}|151000" in resp.matrix.cells
    assert resp.matrix.cells[f"{expiry_date}|151000"].meets_filter is True


def test_sell_call_empty_chain_and_custom_fee_override():
    empty_okx = scan_call(exchange="okx", underlying="ETH", holding_qty=D("2"))
    assert empty_okx.contracts == []
    assert empty_okx.settlement_type == "inverse"
    assert empty_okx.settle_currency == "ETH"
    assert all(
        rec.contract is None and rec.fallback_contract is None
        for rec in empty_okx.recommendations.values()
    )

    q = make_binance_quote(strike="110000", days=7, delta=0.22, bid="2000", ask="2040")
    custom = scan_call(
        q,
        min_premium_usdt=D(0),
        fee_rate=D("0.0001"),
        fee_cap_ratio=D("0.05"),
    )
    assert custom.fee_rate_used == D("0.0001")
    assert custom.fee_cap_ratio_used == D("0.05")
    assert custom.contracts[0].fee_per_contract == D("10")


# ---------------------------------------------------------------------------
# Binance vs OKX 买卖双视角比价测试
# ---------------------------------------------------------------------------


def test_compare_exact_alignment_sell_and_buy_perspectives_and_deribit_anchor():
    expiry_7d = NOW + 7 * DAY
    expiry_14d = NOW + 14 * DAY

    # 合约 1 (7D, 110000, CALL)：OKX 卖方净价更高，Binance 买方净成本更低
    bn_c1 = make_binance_quote(
        strike="110000", days=7, side="CALL", delta=0.25, iv=0.56, bid="2000", ask="2030"
    )
    okx_c1 = make_okx_quote(
        strike="110000.0",
        days=7,
        side="CALL",
        delta=0.24,
        iv=0.52,
        spot="100000",
        native_bid="0.0210",
        native_ask="0.0214",
    )

    # 合约 2 (14D, 90000, PUT)：Binance 卖方净价更高，OKX 买方净成本更低（差价更大）
    bn_p2 = make_binance_quote(
        strike="90000", days=14, side="PUT", delta=-0.25, iv=0.50, bid="3200", ask="3350"
    )
    okx_p2 = make_okx_quote(
        strike="90000",
        days=14,
        side="PUT",
        delta=-0.26,
        iv=0.53,
        spot="100000",
        native_bid="0.0300",
        native_ask="0.0305",
    )

    # 合约 3：Binance 独有；合约 4：OKX 独有
    bn_only = make_binance_quote(
        strike="120000", days=7, side="CALL", delta=0.15, iv=0.58, bid="800", ask="830"
    )
    okx_only = make_okx_quote(
        strike="85000",
        days=14,
        side="PUT",
        delta=-0.18,
        iv=0.54,
        spot="100000",
        native_bid="0.0150",
        native_ask="0.0155",
    )

    bn_chain = ChainSnapshot("binance", "BTC", NOW, D("100000"), NOW, (bn_c1, bn_p2, bn_only))
    okx_chain = ChainSnapshot(
        "okx", "BTC", NOW + 5_000, D("100000"), NOW + 5_000, (okx_c1, okx_p2, okx_only)
    )
    deribit_ivs = {expiry_7d: 0.54, expiry_14d: 0.51}

    sell_resp = build_exchange_compare(
        underlying="BTC",
        params=CompareScanParams(perspective="sell"),
        binance_chain=bn_chain,
        okx_chain=okx_chain,
        deribit_term_ivs=deribit_ivs,
        now_ms=NOW,
    )

    assert sell_resp.summary.matched_count == 2
    assert sell_resp.summary.binance_only_count == 1
    assert sell_resp.summary.okx_only_count == 1
    assert sell_resp.summary.snapshot_gap_ms == 5_000
    assert sell_resp.summary.binance_better_sell_count == 1
    assert sell_resp.summary.okx_better_sell_count == 1
    assert sell_resp.summary.binance_better_buy_count == 1
    assert sell_resp.summary.okx_better_buy_count == 1

    # matched 行必须排在单所行前面
    assert sell_resp.rows[0].binance is not None and sell_resp.rows[0].okx is not None
    assert sell_resp.rows[1].binance is not None and sell_resp.rows[1].okx is not None
    assert (sell_resp.rows[2].binance is None) ^ (sell_resp.rows[2].okx is None)

    by_key = {(r.expiry_ms, r.strike, r.side): r for r in sell_resp.rows}
    row_c1 = by_key[(expiry_7d, D("110000"), "CALL")]
    row_p2 = by_key[(expiry_14d, D("90000"), "PUT")]

    # 验算 C1 净价与费率：
    # Binance 卖：2000 - 24 = 1976；OKX 卖：2100 - 30 = 2070 -> OKX 胜出，优势 94
    assert row_c1.binance.sell_fee_per_unit == D("24")
    assert row_c1.binance.net_sell_price_usd == D("1976")
    assert row_c1.okx.sell_fee_per_unit == D("30")
    assert row_c1.okx.net_sell_price_usd == D("2070")
    assert row_c1.best_sell_exchange == "okx"
    assert row_c1.sell_advantage_usdt == D("94")
    assert float(row_c1.sell_advantage_pct) == pytest.approx(float(D("94") / D("1976") * 100))

    # Binance 买：2030 + 24 = 2054；OKX 买：2140 + 30 = 2170 -> Binance 胜出，节省 116
    assert row_c1.binance.net_buy_price_usd == D("2054")
    assert row_c1.okx.net_buy_price_usd == D("2170")
    assert row_c1.best_buy_exchange == "binance"
    assert row_c1.buy_saving_usdt == D("116")
    assert float(row_c1.buy_saving_pct) == pytest.approx(float(D("116") / D("2170") * 100))

    # CALL 参考卖方年化分母用 index_price=100000；PUT 分母用 strike=90000
    assert float(row_c1.binance.sell_net_apr_pct) == pytest.approx(
        float(D("1976") / D("100000") * 100 * 365 / 7)
    )
    assert float(row_p2.binance.sell_net_apr_pct) == pytest.approx(
        float(D("3176") / D("90000") * 100 * 365 / 14)
    )

    # Deribit 同到期 ATM IV 与 IV 差
    assert row_c1.deribit_atm_iv == pytest.approx(0.54)
    assert row_c1.iv_diff_pts == pytest.approx(0.04)
    assert row_p2.deribit_atm_iv == pytest.approx(0.51)
    assert row_p2.iv_diff_pts == pytest.approx(-0.03)
    assert any("OKX 为币本位反向结算" in n for n in row_c1.comparison_notes)

    # 卖方视角按 sell_advantage_usdt 降序：P2 (3176 - 2970 = 206) > C1 (94)
    assert sell_resp.rows[0].strike == D("90000")
    assert sell_resp.summary.max_sell_advantage_usdt == D("206")

    # 买方视角按 buy_saving_usdt 降序：P2 (3374 - 3080 = 294) > C1 (116)
    buy_resp = build_exchange_compare(
        underlying="BTC",
        params=CompareScanParams(perspective="buy"),
        binance_chain=bn_chain,
        okx_chain=okx_chain,
        deribit_term_ivs=deribit_ivs,
        now_ms=NOW,
    )
    assert buy_resp.rows[0].strike == D("90000")
    assert buy_resp.summary.max_buy_saving_usdt == D("294")


def test_compare_independent_fee_caps_can_flip_winner():
    # 同样的裸买一 100 USD：
    # Binance 封顶 10% -> fee = 10, net_sell = 90
    # OKX 封顶 12.5% -> fee = 12.5, net_sell = 87.5 -> Binance 胜出
    bn_q = make_binance_quote(
        strike="130000", days=7, side="CALL", delta=0.10, bid="100", ask="105"
    )
    okx_q = make_okx_quote(
        strike="130000",
        days=7,
        side="CALL",
        delta=0.10,
        spot="100000",
        native_bid="0.0010",
        native_ask="0.00105",
    )
    resp = build_exchange_compare(
        underlying="BTC",
        params=CompareScanParams(perspective="sell"),
        binance_chain=ChainSnapshot("binance", "BTC", NOW, D("100000"), NOW, (bn_q,)),
        okx_chain=ChainSnapshot("okx", "BTC", NOW, D("100000"), NOW, (okx_q,)),
        now_ms=NOW,
    )
    row = resp.rows[0]
    assert row.binance.sell_fee_per_unit == D("10")
    assert row.okx.sell_fee_per_unit == D("12.5")
    assert row.binance.net_sell_price_usd == D("90")
    assert row.okx.net_sell_price_usd == D("87.5")
    assert row.best_sell_exchange == "binance"
    assert row.sell_advantage_usdt == D("2.5")
    # 买方同理：Binance 105 + 10.5 = 115.5 < OKX 105 + 13.125 = 118.125 -> Binance 胜出
    assert row.binance.buy_fee_per_unit == D("10.5")
    assert row.okx.buy_fee_per_unit == D("13.125")
    assert row.best_buy_exchange == "binance"


def test_compare_snapshot_gap_gate_at_30s_boundary():
    bn_q = make_binance_quote(strike="110000", days=7, delta=0.25, bid="2000", ask="2040")
    okx_q = make_okx_quote(
        strike="110000", days=7, delta=0.25, spot="100000", native_bid="0.0210", native_ask="0.0214"
    )

    # 刚好 30 秒：仍允许判定最优
    ok_resp = build_exchange_compare(
        underlying="BTC",
        params=CompareScanParams(),
        binance_chain=ChainSnapshot("binance", "BTC", NOW, D("100000"), NOW, (bn_q,)),
        okx_chain=ChainSnapshot("okx", "BTC", NOW + 30_000, D("100000"), NOW + 30_000, (okx_q,)),
        now_ms=NOW,
    )
    assert ok_resp.summary.snapshot_gap_ms == 30_000
    assert ok_resp.rows[0].best_sell_exchange == "okx"
    assert ok_resp.rows[0].best_buy_exchange == "binance"

    # 超过 30 秒（30_001 ms）：保留可见行情，强制清空 best_* 与优势指标并写入备注
    blocked = build_exchange_compare(
        underlying="BTC",
        params=CompareScanParams(),
        binance_chain=ChainSnapshot("binance", "BTC", NOW, D("100000"), NOW, (bn_q,)),
        okx_chain=ChainSnapshot("okx", "BTC", NOW + 30_001, D("100000"), NOW + 30_001, (okx_q,)),
        now_ms=NOW,
    )
    row = blocked.rows[0]
    assert blocked.summary.snapshot_gap_ms == 30_001
    assert blocked.summary.matched_count == 1
    assert blocked.summary.binance_better_sell_count == 0
    assert blocked.summary.okx_better_sell_count == 0
    assert blocked.summary.max_sell_advantage_usdt is None
    assert blocked.summary.max_buy_saving_usdt is None
    assert row.binance is not None and row.okx is not None
    assert row.best_sell_exchange is None
    assert row.sell_advantage_usdt is None
    assert row.sell_advantage_pct is None
    assert row.best_buy_exchange is None
    assert row.buy_saving_usdt is None
    assert row.buy_saving_pct is None
    assert row.iv_diff_pts is None
    assert any("30 秒" in note for note in row.comparison_notes)


def test_compare_single_exchange_and_both_unavailable_degradation():
    bn_q = make_binance_quote(strike="110000", days=7, delta=0.25, bid="2000", ask="2040")
    okx_q = make_okx_quote(
        strike="110000", days=7, delta=0.25, spot="100000", native_bid="0.0210", native_ask="0.0214"
    )

    bn_only = build_exchange_compare(
        underlying="BTC",
        params=CompareScanParams(),
        binance_chain=ChainSnapshot("binance", "BTC", NOW, D("100000"), NOW, (bn_q,)),
        okx_chain=None,
        now_ms=NOW,
        extra_warnings=("OKX 请求超时",),
    )
    assert bn_only.summary.binance_only_count == 1
    assert bn_only.summary.matched_count == 0
    assert bn_only.summary.snapshot_gap_ms is None
    assert bn_only.rows[0].best_sell_exchange is None
    assert "OKX 请求超时" in bn_only.partial_warnings

    okx_only = build_exchange_compare(
        underlying="BTC",
        params=CompareScanParams(),
        binance_chain=None,
        okx_chain=ChainSnapshot("okx", "BTC", NOW, D("100000"), NOW, (okx_q,)),
        now_ms=NOW,
    )
    assert okx_only.summary.okx_only_count == 1
    assert okx_only.rows[0].binance is None
    assert any("币本位" in n for n in okx_only.rows[0].comparison_notes)

    both_down = build_exchange_compare(
        underlying="BTC",
        params=CompareScanParams(),
        binance_chain=None,
        okx_chain=None,
        now_ms=NOW,
        stale=True,
    )
    assert both_down.stale is True
    assert both_down.as_of_ms == NOW
    assert both_down.rows == []
    assert both_down.summary.matched_count == 0
    assert both_down.partial_warnings


def test_compare_missing_quote_or_wide_spread_keeps_row_without_winner():
    bn_q = make_binance_quote(strike="110000", days=7, delta=0.25, bid="2000", ask="2040")
    # OKX 缺失卖一（单边盘口），Binance 腿在过滤范围内因此整行保留，但不得判最优
    okx_no_ask = make_okx_quote(
        strike="110000", days=7, delta=0.25, spot="100000", native_bid="0.0220", native_ask=None
    )
    # 第二对：双方净价完全相等（Binance bid=2024 -> 2000；OKX bid=2030 -> 2000）
    bn_tie = make_binance_quote(strike="112000", days=7, delta=0.20, bid="2024", ask="2076")
    okx_tie = make_okx_quote(
        strike="112000",
        days=7,
        delta=0.20,
        spot="100000",
        native_bid="0.0203",
        native_ask="0.0207",
    )

    resp = build_exchange_compare(
        underlying="BTC",
        params=CompareScanParams(side="CALL", max_spread_pct=D("5")),
        binance_chain=ChainSnapshot("binance", "BTC", NOW, D("100000"), NOW, (bn_q, bn_tie)),
        okx_chain=ChainSnapshot("okx", "BTC", NOW, D("100000"), NOW, (okx_no_ask, okx_tie)),
        now_ms=NOW,
    )
    by_strike = {r.strike: r for r in resp.rows}

    r_no_ask = by_strike[D("110000")]
    assert r_no_ask.okx is not None and r_no_ask.okx.ask is None
    assert r_no_ask.best_sell_exchange is None
    assert r_no_ask.best_buy_exchange is None
    assert any("暂不判定" in n for n in r_no_ask.comparison_notes)

    r_tie = by_strike[D("112000")]
    assert r_tie.binance.net_sell_price_usd == D("2000")
    assert r_tie.okx.net_sell_price_usd == D("2000")
    assert r_tie.best_sell_exchange is None
    assert r_tie.sell_advantage_usdt == D("0")
    assert r_tie.binance.net_buy_price_usd == D("2100")
    assert r_tie.okx.net_buy_price_usd == D("2100")
    assert r_tie.best_buy_exchange is None
    assert r_tie.buy_saving_usdt == D("0")


def test_compare_major_expiry_dte_and_wide_spread_filters():
    # NOW 是周五；days=6 为周四（daily），days=7 为周五（weekly 主力），days=70 超过默认 max_dte=60
    bn_daily = make_binance_quote(strike="110000", days=6, delta=0.25, bid="1800", ask="1830")
    bn_weekly = make_binance_quote(strike="110000", days=7, delta=0.25, bid="2000", ask="2040")
    okx_wide = make_okx_quote(
        strike="110000",
        days=7,
        delta=0.25,
        spot="100000",
        native_bid="0.0200",
        native_ask="0.0250",  # spread = 20% > 5%
    )
    bn_far = make_binance_quote(strike="120000", days=70, delta=0.25, bid="5000", ask="5050")

    resp = build_exchange_compare(
        underlying="BTC",
        params=CompareScanParams(
            only_major_expiries=True,
            min_dte_days=5,
            max_dte_days=60,
            max_spread_pct=D("5"),
        ),
        binance_chain=ChainSnapshot(
            "binance", "BTC", NOW, D("100000"), NOW, (bn_daily, bn_weekly, bn_far)
        ),
        okx_chain=ChainSnapshot("okx", "BTC", NOW, D("100000"), NOW, (okx_wide,)),
        deribit_term_ivs={},
        now_ms=NOW,
    )
    assert len(resp.rows) == 1
    row = resp.rows[0]
    assert row.is_major_expiry is True
    assert row.deribit_atm_iv is None
    # Binance 腿合规所以行保留，但 OKX 点差超限 -> 双方最优均置空
    assert row.best_sell_exchange is None
    assert row.best_buy_exchange is None
    assert any("点差超限" in n for n in row.comparison_notes)


def test_compare_validates_snapshot_exchange_and_underlying_identity():
    bn_q = make_binance_quote(strike="110000", days=7, delta=0.25, bid="2000", ask="2040")
    okx_q = make_okx_quote(
        strike="110000", days=7, delta=0.25, spot="100000", native_bid="0.0210", native_ask="0.0214"
    )

    # 1) 对调两家交易所快照：均因 exchange 不匹配被忽略，不得误配对或套错费率
    swapped = build_exchange_compare(
        underlying="BTC",
        params=CompareScanParams(),
        binance_chain=ChainSnapshot("okx", "BTC", NOW, D("100000"), NOW, (okx_q,)),
        okx_chain=ChainSnapshot("binance", "BTC", NOW, D("100000"), NOW, (bn_q,)),
        now_ms=NOW,
    )
    assert swapped.rows == []
    assert swapped.summary.matched_count == 0
    assert any("Binance 快照身份不匹配" in w for w in swapped.partial_warnings)
    assert any("OKX 快照身份不匹配" in w for w in swapped.partial_warnings)

    # 2) 单侧标的错传（请求 BTC 但 OKX 侧为 ETH）：忽略 OKX 腿，仅展示 Binance 腿
    wrong_underlying = build_exchange_compare(
        underlying="BTC",
        params=CompareScanParams(),
        binance_chain=ChainSnapshot("binance", "BTC", NOW, D("100000"), NOW, (bn_q,)),
        okx_chain=ChainSnapshot("okx", "ETH", NOW, D("3000"), NOW, (okx_q,)),
        now_ms=NOW,
    )
    assert wrong_underlying.summary.matched_count == 0
    assert wrong_underlying.summary.binance_only_count == 1
    assert wrong_underlying.summary.okx_only_count == 0
    assert wrong_underlying.summary.snapshot_gap_ms is None
    assert len(wrong_underlying.rows) == 1
    assert wrong_underlying.rows[0].binance is not None
    assert wrong_underlying.rows[0].okx is None
    assert wrong_underlying.rows[0].best_sell_exchange is None
    assert any("OKX 快照身份不匹配" in w for w in wrong_underlying.partial_warnings)


def test_compare_stale_keeps_visible_quotes_but_suppresses_winners_and_summary_stats():
    expiry_7d = NOW + 7 * DAY
    bn_q = make_binance_quote(strike="110000", days=7, delta=0.25, iv=0.60, bid="2000", ask="2040")
    okx_q = make_okx_quote(
        strike="110000",
        days=7,
        delta=0.25,
        iv=0.50,
        spot="100000",
        native_bid="0.0210",
        native_ask="0.0214",
    )
    resp = build_exchange_compare(
        underlying="BTC",
        params=CompareScanParams(),
        binance_chain=ChainSnapshot("binance", "BTC", NOW, D("100000"), NOW, (bn_q,)),
        okx_chain=ChainSnapshot("okx", "BTC", NOW, D("100000"), NOW, (okx_q,)),
        deribit_term_ivs={expiry_7d: 0.55},
        now_ms=NOW,
        stale=True,
    )
    assert resp.stale is True
    assert resp.summary.matched_count == 1
    assert resp.summary.snapshot_gap_ms == 0
    assert resp.summary.binance_better_sell_count == 0
    assert resp.summary.okx_better_sell_count == 0
    assert resp.summary.max_sell_advantage_usdt is None
    assert resp.summary.binance_better_buy_count == 0
    assert resp.summary.okx_better_buy_count == 0
    assert resp.summary.max_buy_saving_usdt is None

    row = resp.rows[0]
    assert row.binance is not None and row.okx is not None
    assert row.deribit_atm_iv == pytest.approx(0.55)
    assert row.iv_diff_pts is None
    assert row.best_sell_exchange is None
    assert row.sell_advantage_usdt is None
    assert row.sell_advantage_pct is None
    assert row.best_buy_exchange is None
    assert row.buy_saving_usdt is None
    assert row.buy_saving_pct is None
    assert "行情陈旧，暂不判定最优" in row.comparison_notes

