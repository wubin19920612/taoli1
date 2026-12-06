"""三层 USDC ↔ USDT 汇差定价、跨币入场缓冲与自愿平仓原生 PnL 下界复核（纯 Decimal，零 I/O）。

设计不变量：
1. 第一层（交易参考价）：从 2–3 所新鲜、未分歧且未脱锚的公开现货盘口取 L = min(bid)、H = max(ask)
   与中位价；异币开仓用 sell * L_s / (buy * H_b) - 1，且仅在异币入场扣一次可配置 fx_drift_buffer_bps；
   同币对（USDT↔USDT 或 USDC↔USDC）共享汇率严格相消，绝不虚扣 FX 成本。
2. 第二层（自愿平仓 converged 复核）：基于恒等式逐币汇总原生 PnL（USDC 净盈乘 L、净亏乘 H），
   扣除已发生与预计平仓手续费及资金费后确认真实 USDT 净盈下界 >= target；止损/硬退出/修复绝不受此拦截。
3. 第三层（绝对脱锚守卫）：三所一致脱锚（如 0.97）立即抛出 external_fx_depeg 阻断跨币新开。
"""
from collections import defaultdict
from decimal import Decimal

from tools.fill_sim.core import dec
from .external_fx import DEPEG_MAX, NATIVE_USD, check_depeg, checked_quote, quote_band


DEFAULT_FX_DRIFT_BUFFER_BPS = dec("2.5")
SUPPORTED_QUOTES = frozenset(("USDT", "USDC"))


def _checked_quote_currency(quote: str) -> str:
    if quote not in SUPPORTED_QUOTES:
        raise ValueError("unsupported_quote_currency")
    return quote


def trading_fx_band(coin: str, rows, now, *, max_depeg=DEPEG_MAX) -> dict:
    """校验 2–3 所公开现货行情，返回交易级紧致边界 (L=min bid, H=max ask) 及脱锚守卫结果。"""
    band = quote_band(coin, rows, now)
    check_depeg(coin, band, max_depeg=max_depeg)
    bids = []
    asks = []
    for row in band["sources"]:
        bid, ask, _ = checked_quote(coin, row, now)
        bids.append(bid)
        asks.append(ask)
    bid_min = min(bids)
    ask_max = max(asks)
    if bid_min <= 0 or ask_max < bid_min:
        raise ValueError("external_fx_price")
    return dict(
        band,
        coin=coin,
        bid_min=str(bid_min),
        ask_max=str(ask_max),
    )


def require_trading_fx(fx_band, now, *, coin: str = "USDC", max_depeg=DEPEG_MAX) -> dict:
    """在开/平仓节点复验交易级 FX 证明的新鲜度、原始源及绝对脱锚边界。"""
    if not isinstance(fx_band, dict):
        raise ValueError("fx_unavailable")
    sources = fx_band.get("sources")
    if not isinstance(sources, list):
        raise ValueError("fx_unavailable")
    verified = trading_fx_band(coin, sources, now, max_depeg=max_depeg)
    if ("bid_min" in fx_band and dec(fx_band["bid_min"]) != dec(verified["bid_min"])) or (
        "ask_max" in fx_band and dec(fx_band["ask_max"]) != dec(verified["ask_max"])
    ):
        raise ValueError("external_fx_evidence")
    return verified


def quote_usdt_bounds(quote: str, fx_band, now=None, *, max_depeg=DEPEG_MAX) -> tuple[Decimal, Decimal]:
    """返回 1 单位 quote 折合 USDT 的保守区间 (L, H)。USDT 恒为 (1, 1)；非 USDT 强制复验原始源与新鲜度。"""
    q = _checked_quote_currency(quote)
    if q in NATIVE_USD:
        return dec(1), dec(1)
    if fx_band is None or now is None:
        raise ValueError("fx_unavailable")
    verified = require_trading_fx(fx_band, now, coin=q, max_depeg=max_depeg)
    return dec(verified["bid_min"]), dec(verified["ask_max"])


def entry_gross_bps(buy_quote: str, sell_quote: str, buy_price, sell_price,
                    fx_band=None, now=None, *, max_depeg=DEPEG_MAX) -> Decimal:
    """计算开仓毛价差（bps）：同币对共享汇率精确相消，异币对按 sell*L_s / (buy*H_b) - 1 计算。"""
    bq = _checked_quote_currency(buy_quote)
    sq = _checked_quote_currency(sell_quote)
    bp = dec(buy_price)
    sp = dec(sell_price)
    if bp <= 0 or sp <= 0:
        raise ValueError("invalid_price")
    if bq == sq:
        return (sp / bp - 1) * 10000
    _, h_buy = quote_usdt_bounds(bq, fx_band, now=now, max_depeg=max_depeg)
    l_sell, _ = quote_usdt_bounds(sq, fx_band, now=now, max_depeg=max_depeg)
    return (sp * l_sell / (bp * h_buy) - 1) * 10000


def entry_fx_buffer_bps(buy_quote: str, sell_quote: str, buffer_bps=DEFAULT_FX_DRIFT_BUFFER_BPS) -> Decimal:
    """仅异币开仓扣一次可配置汇差漂移缓冲；同币对（含 USDC↔USDC）返回 0。"""
    bq = _checked_quote_currency(buy_quote)
    sq = _checked_quote_currency(sell_quote)
    if bq == sq:
        return dec(0)
    if isinstance(buffer_bps, bool):
        raise ValueError("invalid_fx_buffer")
    buf = dec(buffer_bps)
    if not buf.is_finite() or buf < 0 or buf > dec(50):
        raise ValueError("invalid_fx_buffer")
    return buf


def native_cashflow_lower_usdt(amount_by_currency: dict, fx_band=None, now=None, *, max_depeg=DEPEG_MAX) -> Decimal:
    """按原生币种净额分别折算 USDT 保守下界（正净额乘 L，负净额乘 H）。"""
    total = dec(0)
    for coin, raw_amt in amount_by_currency.items():
        amt = dec(raw_amt)
        if amt == 0:
            continue
        low, high = quote_usdt_bounds(coin, fx_band, now=now, max_depeg=max_depeg)
        total += amt * (low if amt >= 0 else high)
    return total


def realized_exit_pnl_lower_bound_usdt(
    *,
    quantity,
    buy_quote: str,
    sell_quote: str,
    open_buy_price,
    open_sell_price,
    exit_bid_vwap,
    exit_ask_vwap,
    buy_fee_native=0,
    sell_fee_native=0,
    buy_exit_fee_rate=0,
    sell_exit_fee_rate=0,
    funding_by_currency=None,
    fx_band=None,
    now=None,
    max_depeg=DEPEG_MAX,
) -> dict:
    """精确核算双腿平仓后的原生币种净盈亏及折合 USDT 严苛下界，杜绝汇差漂移造成的假收敛。"""
    q = dec(quantity)
    if q <= 0:
        raise ValueError("invalid_close_inputs")
    bq = _checked_quote_currency(buy_quote)
    sq = _checked_quote_currency(sell_quote)
    ob = dec(open_buy_price)
    os_ = dec(open_sell_price)
    eb = dec(exit_bid_vwap)
    ea = dec(exit_ask_vwap)
    if min(ob, os_, eb, ea) <= 0:
        raise ValueError("invalid_close_inputs")
    bf_open, sf_open = dec(buy_fee_native), dec(sell_fee_native)
    bf_rate, sf_rate = dec(buy_exit_fee_rate), dec(sell_exit_fee_rate)
    if min(bf_rate, sf_rate) < 0:
        raise ValueError("invalid_close_inputs")

    by_coin = defaultdict(lambda: dec(0))
    # 多腿平仓（卖出）原生 PnL：q * (exit_bid - open_buy) - 开仓费 - 平仓费
    long_close_notional = q * eb
    by_coin[bq] += q * (eb - ob) - bf_open - long_close_notional * bf_rate
    # 空腿平仓（买入）原生 PnL：q * (open_sell - exit_ask) - 开仓费 - 平仓费
    short_close_notional = q * ea
    by_coin[sq] += q * (os_ - ea) - sf_open - short_close_notional * sf_rate

    if funding_by_currency:
        for coin, raw_fund in funding_by_currency.items():
            by_coin[_checked_quote_currency(coin)] += dec(raw_fund)

    # 若两腿同币（含 USDC↔USDC）且全部非零现金流均在该原生币种内，共享汇率在 bps 比率中严格相消；
    # 同时仍输出按 (L, H) 保守折算的 pnl_lower_usdt / entry_notional_usdt。
    pure_same_quote = (bq == sq and all(amt == 0 for c, amt in by_coin.items() if c != bq))
    needs_fx = any(c not in NATIVE_USD and amt != 0 for c, amt in by_coin.items()) or bq not in NATIVE_USD
    if needs_fx and (fx_band is None or now is None):
        raise ValueError("fx_unavailable")
    pnl_lower_usdt = native_cashflow_lower_usdt(by_coin, fx_band=fx_band, now=now, max_depeg=max_depeg)
    low_b, high_b = quote_usdt_bounds(bq, fx_band, now=now, max_depeg=max_depeg)
    entry_notional_native = q * ob
    if pure_same_quote:
        net_bps_lower = by_coin[bq] * 10000 / entry_notional_native
    else:
        # 异币对折算 bps 分母取保守上界（正盈时除以 H 降低 bps，负亏时除以 L 放大亏损 bps）。
        denom_usdt = entry_notional_native * (high_b if pnl_lower_usdt >= 0 else low_b)
        net_bps_lower = pnl_lower_usdt * 10000 / denom_usdt
    return {
        "native_pnl_by_currency": {k: str(v) for k, v in by_coin.items()},
        "pnl_lower_usdt": str(pnl_lower_usdt),
        "entry_notional_usdt": str(entry_notional_native * high_b),
        "net_bps_lower": str(net_bps_lower),
    }


def converged_exit_allowed(
    *,
    quantity,
    buy_quote: str,
    sell_quote: str,
    open_buy_price,
    open_sell_price,
    exit_bid_vwap,
    exit_ask_vwap,
    target_net_bps,
    buy_fee_native=0,
    sell_fee_native=0,
    buy_exit_fee_rate=0,
    sell_exit_fee_rate=0,
    funding_by_currency=None,
    fx_band=None,
    now=None,
    max_depeg=DEPEG_MAX,
) -> tuple[bool, dict]:
    """自愿 converged 退出前复核：仅当折算 USDT 净 PnL 下界 >= target_net_bps 时允许自愿收敛平仓。"""
    details = realized_exit_pnl_lower_bound_usdt(
        quantity=quantity,
        buy_quote=buy_quote,
        sell_quote=sell_quote,
        open_buy_price=open_buy_price,
        open_sell_price=open_sell_price,
        exit_bid_vwap=exit_bid_vwap,
        exit_ask_vwap=exit_ask_vwap,
        buy_fee_native=buy_fee_native,
        sell_fee_native=sell_fee_native,
        buy_exit_fee_rate=buy_exit_fee_rate,
        sell_exit_fee_rate=sell_exit_fee_rate,
        funding_by_currency=funding_by_currency,
        fx_band=fx_band,
        now=now,
        max_depeg=max_depeg,
    )
    allowed = dec(details["net_bps_lower"]) >= dec(target_net_bps)
    return allowed, details
