# module: m03_orderbook_fx_and_mt_router
# huice-module: m03
"""Huice v2.3 m03: 中点分母 + Top-20 + FX 精确对齐 + Rule 2.5 COST_OPTIMAL_MT_TT + 同所 MT_USDC_MAKER/MM_UTA（纯标准库）。"""

from __future__ import annotations

from dataclasses import dataclass

USD_ANCHORED_USDC_MARGIN_EXCHANGES = frozenset({"hyperliquid", "hl", "lighter", "gc-lighter"})

EXCHANGE_FEE_BP: dict[tuple[str, str], tuple[float, float]] = {
    ("binance", "perp"):      (4.5, 1.8),
    ("binance", "perp_usdc"): (4.0, 0.0),
    ("binance", "spot"):      (10.0, 7.5),
    ("okx", "perp"):          (5.0, 2.0),
    ("bybit", "perp"):        (5.0, 2.0),
    ("bybit", "perp_usdc"):   (5.0, 2.0),
    ("bitget", "perp"):       (5.0, 2.0),
    ("gate", "perp"):         (5.0, 1.5),
    ("aster", "perp"):        (5.0, 2.0),
    ("hyperliquid", "perp"):  (4.5, 1.5),
    ("lighter", "perp"):      (0.0, 0.0),
}


def midpoint_spread_pct(buy_px: float, sell_px: float) -> float:
    """全链路唯一标准价差口径（中点分母，与 spread_engine.py:L129 严格对齐）。"""
    mid = 0.5 * (buy_px + sell_px)
    return 0.0 if mid <= 0.0 else (sell_px - buy_px) / mid * 100.0


def resolve_price_fx_rate(exchange: str, original_quote_currency: str, usdc_usdt_fx: float) -> float:
    """Hyperliquid/Lighter 永续标价锚定 USD -> 恒返 1.0；仅真 USDC 定价合约 (BN/Bybit *USDC/*PERP) 乘 fx。"""
    ex = (exchange or "").strip().lower()
    quote = (original_quote_currency or "USDT").strip().upper()
    if quote == "USDC" and ex not in USD_ANCHORED_USDC_MARGIN_EXCHANGES:
        return float(usdc_usdt_fx) if usdc_usdt_fx > 0 else 1.0
    return 1.0


def resolve_pair_fx_fee_one_way_bp(buy_ex: str, buy_quote: str, sell_ex: str, sell_quote: str) -> float:
    """同所或跨所双同币种（如 HL USDC <-> Lighter USDC、Bybit *PERP <-> BN *USDC）换汇费恒为 0.0bp。"""
    if buy_ex.strip().lower() == sell_ex.strip().lower():
        return 0.0
    if buy_quote.strip().upper() == sell_quote.strip().upper():
        return 0.0
    return 1.0


def normalize_book_top20_usdt(levels: list[tuple[float, float]], fx_rate: float) -> list[tuple[float, float]]:
    """强制 Top-20 截断（防 Bitget 返 50~100 档）+ 定价 FX 归一化。"""
    return [(float(px) * fx_rate, float(sz)) for px, sz in levels[:20] if px > 0 and sz > 0]


@dataclass(frozen=True, slots=True)
class ExecRouteDecisionV23:
    exec_mode: str              # "TT" | "MT_BUY" | "MT_SELL" | "MM_UTA" | "BLOCK"
    maker_exchange: str | None
    taker_exchange: str | None
    limit_pricing: str          # "POST_ONLY_HALF_SPREAD" | "POST_ONLY_BBO_0BP" | "TAKER_IOC" | "POST_ONLY_BOTH"
    maker_ttl_sec: int
    est_one_way_cost_bp: float
    blocked_reason: str | None = None


def _leg_fees(ex: str, mkt: str, quote: str) -> tuple[float, float]:
    e, m, q = ex.strip().lower(), mkt.strip().lower(), quote.strip().upper()
    if m == "perp" and q == "USDC" and (e, "perp_usdc") in EXCHANGE_FEE_BP:
        return EXCHANGE_FEE_BP[(e, "perp_usdc")]
    return EXCHANGE_FEE_BP.get((e, m), (5.0, 2.0))


def select_exec_route_v23(
    *,
    buy_ex: str,
    buy_mkt: str,
    buy_quote: str,
    sell_ex: str,
    sell_mkt: str,
    sell_quote: str,
    slip_buy_bp: float,
    slip_sell_bp: float,
    as_buy_bp: float,
    as_sell_bp: float,
    bbo_half_buy_bp: float,
    bbo_half_sell_bp: float,
    vel_1m_spread_bp: float,
    mode: str = "MODE1_PULSE",
    is_same_exchange_carry: bool = False,
) -> ExecRouteDecisionV23:
    """Rule 2.5 COST_OPTIMAL_MT_TT + 同所 MT_USDC_MAKER / MM_UTA + 毒单速度硬拦截。"""
    vel_limit = 15.0 if mode == "MODE1_PULSE" else 25.0
    if vel_1m_spread_bp > vel_limit:
        return ExecRouteDecisionV23("BLOCK", None, None, "TAKER_IOC", 0, 0.0, f"TOXIC_VEL_1M_SPREAD({vel_1m_spread_bp:.1f}>{vel_limit:.1f})")

    fb_t, fb_m = _leg_fees(buy_ex, buy_mkt, buy_quote)
    fs_t, fs_m = _leg_fees(sell_ex, sell_mkt, sell_quote)
    fx_bp = resolve_pair_fx_fee_one_way_bp(buy_ex, buy_quote, sell_ex, sell_quote)
    same_ex = buy_ex.strip().lower() == sell_ex.strip().lower()

    # 1) 同所双稳定币：吃息轨走 MM_UTA，脉冲轨强制薄腿 USDC Maker (MT_USDC_MAKER)
    if same_ex and {buy_quote.upper(), sell_quote.upper()} == {"USDT", "USDC"}:
        if is_same_exchange_carry:
            cost_mm = fb_m + fs_m + 3.0
            return ExecRouteDecisionV23("MM_UTA", buy_ex, None, "POST_ONLY_BOTH", 180, round(cost_mm, 2))
        if buy_quote.upper() == "USDC":
            cost = fb_m + as_buy_bp + fs_t + slip_sell_bp
            pricing = "POST_ONLY_HALF_SPREAD" if bbo_half_buy_bp >= 6.0 else "POST_ONLY_BBO_0BP"
            return ExecRouteDecisionV23("MT_BUY", buy_ex, sell_ex, pricing, 75, round(cost, 2))
        cost = fb_t + slip_buy_bp + fs_m + as_sell_bp
        pricing = "POST_ONLY_HALF_SPREAD" if bbo_half_sell_bp >= 6.0 else "POST_ONLY_BBO_0BP"
        return ExecRouteDecisionV23("MT_SELL", sell_ex, buy_ex, pricing, 75, round(cost, 2))

    # 2) Rule 2.5 COST_OPTIMAL_MT_TT（内含 Lighter 0-fee 反转与高波防 AS 自动切 TT）
    c_tt = fb_t + slip_buy_bp + fs_t + slip_sell_bp + fx_bp
    c_mt_buy = fb_m + as_buy_bp + fs_t + slip_sell_bp + fx_bp
    c_mt_sell = fb_t + slip_buy_bp + fs_m + as_sell_bp + fx_bp

    b_zero = buy_ex.strip().lower() == "lighter"
    s_zero = sell_ex.strip().lower() == "lighter"
    ttl = 75 if mode == "MODE1_PULSE" else 150

    if b_zero and not s_zero:
        fee_save_s = fs_t - fs_m
        if as_sell_bp <= slip_sell_bp + fee_save_s + 0.5 and slip_buy_bp <= slip_sell_bp + fee_save_s + 1.5 and c_mt_sell <= c_tt + 0.5:
            return ExecRouteDecisionV23("MT_SELL", sell_ex, buy_ex, "POST_ONLY_BBO_0BP", ttl, round(c_mt_sell, 2))
    elif s_zero and not b_zero:
        fee_save_b = fb_t - fb_m
        if as_buy_bp <= slip_buy_bp + fee_save_b + 0.5 and slip_sell_bp <= slip_buy_bp + fee_save_b + 1.5 and c_mt_buy <= c_tt + 0.5:
            return ExecRouteDecisionV23("MT_BUY", buy_ex, sell_ex, "POST_ONLY_BBO_0BP", ttl, round(c_mt_buy, 2))

    best_mode, best_cost = min((("TT", c_tt), ("MT_BUY", c_mt_buy), ("MT_SELL", c_mt_sell)), key=lambda kv: kv[1])
    if best_mode == "TT":
        return ExecRouteDecisionV23("TT", None, None, "TAKER_IOC", 0, round(best_cost, 2))
    if best_mode == "MT_BUY":
        pricing = "POST_ONLY_HALF_SPREAD" if bbo_half_buy_bp >= 6.0 else "POST_ONLY_BBO_0BP"
        return ExecRouteDecisionV23("MT_BUY", buy_ex, sell_ex, pricing, ttl, round(best_cost, 2))
    pricing = "POST_ONLY_HALF_SPREAD" if bbo_half_sell_bp >= 6.0 else "POST_ONLY_BBO_0BP"
    return ExecRouteDecisionV23("MT_SELL", sell_ex, buy_ex, pricing, ttl, round(best_cost, 2))


def run_module_selftest() -> bool:
    assert abs(midpoint_spread_pct(100.0, 105.0) - (10.0 / 205.0 * 100.0)) < 1e-6
    assert resolve_price_fx_rate("hyperliquid", "USDC", 0.985) == 1.0
    assert resolve_price_fx_rate("lighter", "USDC", 0.985) == 1.0
    assert resolve_price_fx_rate("binance", "USDC", 0.985) == 0.985
    assert resolve_pair_fx_fee_one_way_bp("hyperliquid", "USDC", "lighter", "USDC") == 0.0
    assert resolve_pair_fx_fee_one_way_bp("bybit", "USDT", "bybit", "USDC") == 0.0
    # Lighter 0-fee 反转验证：买 Lighter 卖 Binance -> Binance 当 Maker (MT_SELL)
    d1 = select_exec_route_v23(
        buy_ex="lighter", buy_mkt="perp", buy_quote="USDC",
        sell_ex="binance", sell_mkt="perp", sell_quote="USDT",
        slip_buy_bp=2.5, slip_sell_bp=2.5, as_buy_bp=4.0, as_sell_bp=4.5,
        bbo_half_buy_bp=1.5, bbo_half_sell_bp=1.0, vel_1m_spread_bp=6.0,
    )
    assert d1.exec_mode == "MT_SELL" and d1.maker_exchange == "binance"
    # 毒单速度硬拦
    d2 = select_exec_route_v23(
        buy_ex="binance", buy_mkt="perp", buy_quote="USDT",
        sell_ex="gate", sell_mkt="perp", sell_quote="USDT",
        slip_buy_bp=2.0, slip_sell_bp=12.0, as_buy_bp=5.0, as_sell_bp=5.0,
        bbo_half_buy_bp=1.0, bbo_half_sell_bp=7.0, vel_1m_spread_bp=18.0,
    )
    assert d2.exec_mode == "BLOCK"
    return True
