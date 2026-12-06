"""无 I/O 的买方优选三模式引擎：情景反推、现货保险与借方垂直价差。"""

import heapq
from bisect import bisect_left, bisect_right
from collections import defaultdict
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from math import isfinite, lcm, log1p

from app.models.options_put import ChainSnapshot, ExpiryMetrics, Quote
from app.models.options_radar import (
    BuyContract,
    BuyRecommendation,
    BuyScanParams,
    BuyScanResponse,
    DebitSpreadCandidate,
    Direction,
    SettlementType,
)
from app.services.options.common import (
    bs_option_price,
    calc_open_fee,
    classify_expiry,
    floor_step_qty,
    interpolate_atm_iv_30d,
    interpolate_linear,
    resolve_fee_schedule,
)

D = Decimal
DAY = 86_400_000
BINANCE_SETTLEMENT_NOTICE = (
    "USDT 正向现金结算，买方最大亏损严格锁定为实付权利金与开仓费（仅计开仓费）"
)
OKX_SETTLEMENT_NOTICE = (
    "OKX 币本位反向结算：需以标的币支付权利金与开仓费，USD 金额按当前指数折算（仅计开仓费）"
)
SPREAD_EXECUTION_NOTE = "双腿分开成交不保证锁定净价；仅计开仓费"

# 情景反推三档推荐（半开区间防重复）：(下界, 上界, 上界是否闭区间, 中文档名, 权重)
SCENARIO_PROFILES: dict[str, tuple[float, float, bool, str, tuple[int, int, int, int, int]]] = {
    "high_winrate": (0.40, 0.65, True, "高胜率稳健", (25, 30, 20, 10, 15)),
    "balanced": (0.25, 0.40, False, "均衡赔率", (35, 20, 20, 10, 15)),
    "high_convexity": (0.10, 0.25, False, "高倍凸性", (45, 10, 20, 10, 15)),
}

# 现货保险三档推荐（半开区间防重复）：(下界, 上界, 上界是否闭区间, 中文档名, 权重)
HEDGE_PROFILES: dict[str, tuple[float, float, bool, str, tuple[int, int, int, int]]] = {
    "tight_shield": (0.30, 0.45, True, "贴身防护", (25, 40, 20, 15)),
    "balanced_shield": (0.18, 0.30, False, "均衡保险", (35, 30, 20, 15)),
    "tail_insurance": (0.08, 0.18, False, "极端尾部险", (45, 20, 20, 15)),
}

SPREAD_MAX_LEGS_PER_SIDE = 18
SPREAD_TOP_LIMIT = 30
SPREAD_LONG_DELTA_MIN = 0.15
SPREAD_LONG_DELTA_MAX = 0.75
SPREAD_SHORT_DELTA_MIN = 0.05
SPREAD_SHORT_DELTA_MAX = 0.50


def _clip(value: float) -> float:
    return min(100.0, max(0.0, value))


def _percentile(sorted_values: list[Decimal] | list[float], value: Decimal | float) -> float:
    if not sorted_values:
        return 50.0
    return (
        50.0
        * (bisect_left(sorted_values, value) + bisect_right(sorted_values, value))
        / len(sorted_values)
    )


def _valid_iv(value: float | None) -> bool:
    return value is not None and isfinite(value) and 0.001 < value <= 5.0


def _valid_abs_delta(side: str, delta: float | None) -> float | None:
    if delta is None or not isfinite(delta):
        return None
    if side == "CALL" and 0.0 <= delta <= 1.0:
        return abs(delta)
    if side == "PUT" and -1.0 <= delta <= 0.0:
        return abs(delta)
    return None


def _in_delta_band(abs_delta: float, lo: float, hi: float, hi_inclusive: bool) -> bool:
    return lo <= abs_delta <= hi if hi_inclusive else lo <= abs_delta < hi


def _common_step(step1: Decimal, step2: Decimal) -> Decimal:
    """将两个正 Decimal 步长转为同尺度整数求最小公倍数，确保双腿张数同时整除步长。"""
    if step1 <= 0 or step2 <= 0 or not (step1.is_finite() and step2.is_finite()):
        return D(0)
    s1 = step1.normalize()
    s2 = step2.normalize()
    e1 = s1.as_tuple().exponent
    e2 = s2.as_tuple().exponent
    assert isinstance(e1, int) and isinstance(e2, int)
    scale = max(0, -e1, -e2)
    factor = D(10) ** scale
    a = int((s1 * factor).to_integral_exact())
    b = int((s2 * factor).to_integral_exact())
    return D(lcm(a, b)) / factor


def _settlement_meta(
    snapshot: ChainSnapshot, active_quotes: list[Quote]
) -> tuple[SettlementType, str, str, str]:
    if active_quotes:
        inst = active_quotes[0].instrument
        settlement_type: SettlementType = inst.settlement_type
        settle_currency = inst.settle_currency
        quote_currency = inst.quote_currency
    elif snapshot.exchange.lower() == "okx":
        settlement_type = "inverse"
        settle_currency = snapshot.underlying
        quote_currency = snapshot.underlying
    else:
        settlement_type = "linear"
        settle_currency = "USDT"
        quote_currency = "USDT"
    notice = OKX_SETTLEMENT_NOTICE if settlement_type == "inverse" else BINANCE_SETTLEMENT_NOTICE
    return settlement_type, settle_currency, quote_currency, notice


def _build_term_structure(
    groups: dict[int, list[Quote]], spot: Decimal, now_ms: int
) -> tuple[dict[int, ExpiryMetrics], float | None]:
    """基于全链（PUT + CALL）构建期限结构与 30D ATM IV 基准锚。"""
    terms: dict[int, ExpiryMetrics] = {}
    for expiry_ms, chain in sorted(groups.items()):
        expiry_date, expiry_type, is_major = classify_expiry(expiry_ms)
        strikes: dict[float | Decimal, list[float]] = defaultdict(list)
        put_deltas: dict[float | Decimal, list[float]] = defaultdict(list)
        for q in chain:
            if not _valid_iv(q.mark_iv):
                continue
            assert q.mark_iv is not None
            strikes[q.instrument.strike].append(q.mark_iv)
            if q.instrument.side == "PUT" and q.delta is not None and -1.0 <= q.delta <= 0.0:
                put_deltas[abs(q.delta)].append(q.mark_iv)
        terms[expiry_ms] = ExpiryMetrics(
            expiry_date=expiry_date,
            expiry_ms=expiry_ms,
            expiry_type=expiry_type,
            is_major_expiry=is_major,
            dte_days=(expiry_ms - now_ms) / DAY,
            atm_iv=interpolate_linear(strikes, spot),
            put_25d_iv=interpolate_linear(put_deltas, 0.25),
        )

    anchor_30d, _ = interpolate_atm_iv_30d(
        (t.dte_days, t.atm_iv, t.is_major_expiry)
        for t in terms.values()
        if t.atm_iv is not None and t.atm_iv > 0
    )
    if anchor_30d is not None:
        anchor_dec = D(str(anchor_30d))
        for t in terms.values():
            if t.atm_iv is None:
                continue
            diff = (D(str(t.atm_iv)) - anchor_dec).quantize(
                D("0.000000000001"), rounding=ROUND_HALF_EVEN
            )
            t.term_spread_vs_30d = float(diff)
            t.structure_signal = (
                "backwardation"
                if diff >= D("0.03")
                else "contango"
                if diff <= D("-0.03")
                else "flat"
            )
    return terms, anchor_30d


def _resolve_target_price(
    spot: Decimal, direction: Direction, target_price: Decimal | None, warnings: list[str]
) -> Decimal:
    if target_price is not None:
        if direction == "bullish" and target_price <= spot:
            warnings.append("看涨情景目标价未高于当前指数价，到期情景赔率将为负或偏低")
        elif direction == "bearish" and target_price >= spot:
            warnings.append("看跌情景目标价未低于当前指数价，到期情景赔率将为负或偏低")
        return target_price
    return spot * (D("1.15") if direction == "bullish" else D("0.85"))


def _pick_buy_prices(
    q: Quote, basis: str
) -> tuple[Decimal | None, Decimal | None, Decimal | None, Decimal | None]:
    """按买方定价口径提取 USD 价格、原生币价格、中间价与点差百分比。"""
    bid, ask, mark = q.bid, q.ask, q.mark
    valid_bid = bid if bid is not None and bid > 0 else None
    valid_ask = ask if ask is not None and ask > 0 else None
    valid_mark = mark if mark is not None and mark > 0 else None

    mid = (
        (valid_bid + valid_ask) / 2
        if valid_bid is not None and valid_ask is not None and valid_ask >= valid_bid
        else None
    )
    spread_pct = (
        (valid_ask - valid_bid) / valid_ask * 100
        if valid_bid is not None and valid_ask is not None
        else None
    )
    price = {"ask": valid_ask, "mid": mid, "mark": valid_mark}[basis]

    nbid = q.native_bid if q.native_bid is not None and q.native_bid > 0 else None
    nask = q.native_ask if q.native_ask is not None and q.native_ask > 0 else None
    nmark = q.native_mark if q.native_mark is not None and q.native_mark > 0 else None
    nmid = (
        (nbid + nask) / 2
        if nbid is not None and nask is not None and nask >= nbid
        else None
    )
    native_price = {"ask": nask, "mid": nmid, "mark": nmark}[basis]
    return price, native_price, mid, spread_pct


def _quality_flags(q: Quote, days: Decimal, spread_pct: Decimal | None) -> list[str]:
    flags: list[str] = []
    if q.ask is None or q.ask <= 0:
        flags.append("NO_ASK")
    if q.bid is None or q.bid <= 0:
        flags.append("NO_BID")
    if days < D("0.25"):
        flags.append("NEAR_EXPIRY")
    if spread_pct is not None and spread_pct < 0:
        flags.append("CROSSED_BOOK")
    if not _valid_iv(q.mark_iv):
        flags.append("NO_IV")
    return flags


def _is_quality_eligible(row: BuyContract) -> bool:
    """买方评分与推荐准入硬防线，拦截一切残缺或畸形合约。"""
    return (
        not row.flags
        and row.cost_per_contract is not None
        and row.cost_per_contract > 0
        and row.abs_delta is not None
    )


def _is_scenario_scorable(row: BuyContract, params: BuyScanParams) -> bool:
    """情景反推评分与推荐准入：指定到达天数时必须具备有效 horizon_roi_pct。"""
    return _is_quality_eligible(row) and (
        params.horizon_days is None or row.horizon_roi_pct is not None
    )


def _base_buy_contract(
    q: Quote,
    term: ExpiryMetrics,
    spot: Decimal,
    params: BuyScanParams,
    fee_rate: Decimal,
    fee_cap_ratio: Decimal,
    now_ms: int,
) -> tuple[BuyContract, Decimal]:
    inst = q.instrument
    days = D(inst.expiry_ms - now_ms) / DAY
    price, native_price, mid, spread_pct = _pick_buy_prices(q, params.price_basis)
    flags = _quality_flags(q, days, spread_pct)
    abs_delta = _valid_abs_delta(inst.side, q.delta)

    fee_usd: Decimal | None = None
    fee_native: Decimal | None = None
    fee_cap_applied: bool | None = None
    fee_drag_pct: Decimal | None = None
    cost_per_contract: Decimal | None = None
    native_cost_per_contract: Decimal | None = None
    breakeven: Decimal | None = None
    required_move_pct: Decimal | None = None
    theta_decay_pct: float | None = None
    elasticity: float | None = None

    if price is not None and price > 0:
        fee_usd, fee_native, fee_cap_applied, fee_drag_pct = calc_open_fee(
            spot=spot,
            unit=inst.unit,
            price_usd=price,
            fee_rate=fee_rate,
            fee_cap_ratio=fee_cap_ratio,
            settlement_type=inst.settlement_type,
            native_price=native_price,
        )
        cost_per_contract = price * inst.unit + fee_usd
        if (
            inst.settlement_type == "inverse"
            and native_price is not None
            and native_price > 0
            and fee_native is not None
        ):
            native_cost_per_contract = native_price * inst.unit + fee_native
        if inst.unit > 0:
            per_unit_cost = cost_per_contract / inst.unit
            if inst.side == "CALL":
                breakeven = inst.strike + per_unit_cost
                if spot > 0:
                    required_move_pct = (breakeven - spot) / spot * 100
            else:
                breakeven = inst.strike - per_unit_cost
                if spot > 0:
                    required_move_pct = (spot - breakeven) / spot * 100
        if q.theta is not None and isfinite(q.theta):
            theta_decay_pct = q.theta / float(price) * 100.0
        if abs_delta is not None and spot > 0:
            elasticity = abs_delta * float(spot) / float(price)

    skew_abs = (
        q.mark_iv - term.atm_iv
        if _valid_iv(q.mark_iv) and term.atm_iv is not None
        else None
    )
    row = BuyContract(
        symbol=inst.symbol,
        side=inst.side,
        expiry_date=term.expiry_date,
        expiry_ms=inst.expiry_ms,
        expiry_type=term.expiry_type,
        is_major_expiry=term.is_major_expiry,
        dte_days=float(days),
        strike=inst.strike,
        unit=inst.unit,
        min_qty=inst.min_qty,
        max_qty=inst.max_qty,
        step_size=inst.step_size,
        tick_size=inst.tick_size,
        native_tick_size=inst.native_tick_size,
        bid=q.bid,
        ask=q.ask,
        mark=q.mark,
        mid=mid,
        last=q.last,
        premium=price,
        native_bid=q.native_bid,
        native_ask=q.native_ask,
        native_mark=q.native_mark,
        native_premium=native_price,
        fee_per_contract=fee_usd,
        native_fee=fee_native,
        fee_cap_applied=fee_cap_applied,
        fee_drag_pct=fee_drag_pct,
        mark_iv=q.mark_iv,
        bid_iv=q.bid_iv,
        ask_iv=q.ask_iv,
        delta=q.delta,
        theta=q.theta,
        gamma=q.gamma,
        vega=q.vega,
        volume=q.volume,
        open_interest=q.open_interest,
        spread_pct=spread_pct,
        abs_delta=abs_delta,
        flags=flags,
        buy_qty=D(0),
        cost_per_contract=cost_per_contract,
        native_cost_per_contract=native_cost_per_contract,
        breakeven_price=breakeven,
        required_move_pct=required_move_pct,
        theta_decay_pct_per_day=theta_decay_pct,
        elasticity=elasticity,
        atm_iv=term.atm_iv,
        skew_abs=skew_abs,
    )
    return row, days


def _is_otm(row: BuyContract, spot: Decimal) -> bool:
    return row.strike > spot if row.side == "CALL" else row.strike < spot


def _contract_hard_violations(row: BuyContract, spot: Decimal, params: BuyScanParams) -> list[str]:
    reasons: list[str] = []
    if not _is_quality_eligible(row):
        reasons.append("行情质量不达标")
    if not (params.min_dte_days <= row.dte_days <= params.max_dte_days):
        reasons.append("剩余天数")
    if params.only_major_expiries and not row.is_major_expiry:
        reasons.append("非主力到期日")
    if params.otm_only and not _is_otm(row, spot):
        reasons.append("非虚值")
    if row.spread_pct is None or row.spread_pct > params.max_spread_pct:
        reasons.append("点差超限")
    if row.buy_qty <= 0:
        reasons.append("预算或持仓不足最小张数")
    if (
        params.mode == "scenario"
        and params.horizon_days is not None
        and row.horizon_roi_pct is None
    ):
        reasons.append("缺少指定到达时间估值")
    return reasons


def _buyer_vol_score(
    row: BuyContract, term_spread_vs_30d: float | None, sorted_ivs: list[float]
) -> float:
    skew_score = _clip(60.0 - row.skew_abs * 300.0) if row.skew_abs is not None else 50.0
    term_score = (
        _clip(60.0 - term_spread_vs_30d * 250.0) if term_spread_vs_30d is not None else 50.0
    )
    if row.mark_iv is not None and _valid_iv(row.mark_iv):
        abs_iv = _clip(100.0 - max(0.0, (row.mark_iv - 0.30) * 100.0))
        rel_iv = 100.0 - _percentile(sorted_ivs, row.mark_iv) if sorted_ivs else abs_iv
        iv_score = 0.6 * abs_iv + 0.4 * rel_iv
    else:
        iv_score = 50.0
    return _clip(0.45 * skew_score + 0.35 * iv_score + 0.20 * term_score)


def _buyer_liquidity_score(row: BuyContract) -> float:
    spread = float(row.spread_pct) if row.spread_pct is not None else 100.0
    activity = log1p(max(0.0, row.volume or 0.0)) + log1p(max(0.0, row.open_interest or 0.0))
    fee_drag = float(row.fee_drag_pct or 0)
    return _clip(
        0.65 * _clip(100.0 - 10.0 * spread)
        + 0.35 * _clip(activity * 8.0)
        - 1.5 * fee_drag
    )


def _scenario_reachability(row: BuyContract, delta_center: float) -> float:
    req = float(row.required_move_pct) if row.required_move_pct is not None else 100.0
    move_score = _clip(100.0 - max(0.0, req) * 3.0)
    delta_val = row.abs_delta if row.abs_delta is not None else 1.0
    delta_fit = _clip(100.0 - abs(delta_val - delta_center) * 280.0)
    return _clip(0.55 * move_score + 0.45 * delta_fit)


def _weighted_score(
    parts: dict[str, float], keys: tuple[str, ...], weights: tuple[int, ...]
) -> float:
    return round(
        sum(parts[key] * weight for key, weight in zip(keys, weights, strict=True)) / 100.0,
        4,
    )


def _populate_scenario_contract(
    q: Quote,
    term: ExpiryMetrics,
    spot: Decimal,
    target: Decimal,
    params: BuyScanParams,
    fee_rate: Decimal,
    fee_cap_ratio: Decimal,
    now_ms: int,
) -> BuyContract:
    row, _ = _base_buy_contract(q, term, spot, params, fee_rate, fee_cap_ratio, now_ms)
    inst = q.instrument
    cost = row.cost_per_contract

    valid_ask = q.ask if q.ask is not None and q.ask > 0 else None
    valid_native_ask = q.native_ask if q.native_ask is not None and q.native_ask > 0 else None
    ask_cost: Decimal | None = None
    if valid_ask is not None:
        if params.price_basis == "ask" and cost is not None and cost > 0:
            ask_cost = cost
        else:
            ask_fee, _, _, _ = calc_open_fee(
                spot=spot,
                unit=inst.unit,
                price_usd=valid_ask,
                fee_rate=fee_rate,
                fee_cap_ratio=fee_cap_ratio,
                settlement_type=inst.settlement_type,
                native_price=valid_native_ask,
            )
            ask_cost = valid_ask * inst.unit + ask_fee

    if cost is not None and cost > 0:
        # 可成交张数严格按真实卖一含费成本计算，防止 mid/mark 口径下实际吃卖一超支。
        if ask_cost is not None and ask_cost > 0:
            buy_qty = floor_step_qty(
                params.budget_usdt, ask_cost, inst.step_size, inst.min_qty, inst.max_qty
            )
            total_cost = buy_qty * ask_cost
        else:
            buy_qty = D(0)
            total_cost = D(0)
        row.buy_qty = buy_qty
        row.total_cost_usdt = total_cost
        row.idle_budget_usdt = params.budget_usdt - total_cost

        unit_intrinsic = (
            max(D(0), target - inst.strike)
            if inst.side == "CALL"
            else max(D(0), inst.strike - target)
        )
        intrinsic = unit_intrinsic * inst.unit
        pnl_per = intrinsic - cost
        row.target_pnl_per_contract = pnl_per
        row.target_roi_pct = pnl_per / cost * 100
        row.target_payoff_multiple = intrinsic / cost
        row.target_total_pnl_usdt = pnl_per * buy_qty
    else:
        row.idle_budget_usdt = params.budget_usdt

    if params.horizon_days is not None:
        horizon_ms = round(params.horizon_days * DAY)
        remaining_ms = inst.expiry_ms - now_ms
        if horizon_ms == remaining_ms:
            unit_intrinsic = (
                max(D(0), target - inst.strike)
                if inst.side == "CALL"
                else max(D(0), inst.strike - target)
            )
            row.horizon_option_price = unit_intrinsic
            if cost is not None and cost > 0:
                est_contract = unit_intrinsic * inst.unit
                row.horizon_roi_pct = (est_contract - cost) / cost * 100
                row.horizon_multiple = est_contract / cost
            row.horizon_note = "到达时间与到期日重合，按到期内在值计"
        elif horizon_ms > remaining_ms:
            row.horizon_option_price = None
            row.horizon_roi_pct = None
            row.horizon_multiple = None
            row.horizon_note = "预期到达天数超过合约到期日，合约届时已到期"
        elif _valid_iv(q.mark_iv):
            assert q.mark_iv is not None
            t_years = (remaining_ms - horizon_ms) / (365.0 * DAY)
            v_unit = bs_option_price(
                inst.side, float(target), float(inst.strike), t_years, q.mark_iv
            )
            if v_unit is not None:
                v_dec = D(str(v_unit))
                row.horizon_option_price = v_dec
                if cost is not None and cost > 0:
                    est_contract = v_dec * inst.unit
                    row.horizon_roi_pct = (est_contract - cost) / cost * 100
                    row.horizon_multiple = est_contract / cost
                row.horizon_note = "理论值（r=0，固定当前 IV，不含退出手续费）"
            else:
                row.horizon_note = "理论估值失败，无法估算提前到达理论价"
        else:
            row.horizon_note = "缺少有效隐含波动率，无法估算提前到达理论价"
    return row


def _score_scenario_contracts(
    rows: list[BuyContract],
    terms: dict[int, ExpiryMetrics],
    params: BuyScanParams,
) -> None:
    """情景反推评分：赔率/ROI 35% + 可达/Delta 20% + 低 IV/Skew 20% + 低 Theta 10% + 流动性 15%。"""
    eligible = [r for r in rows if _is_scenario_scorable(r, params)]
    rois: list[float] = []
    ivs: list[float] = []
    for r in eligible:
        eff_roi = r.horizon_roi_pct if params.horizon_days is not None else r.target_roi_pct
        if eff_roi is not None:
            rois.append(float(eff_roi))
        if r.mark_iv is not None and _valid_iv(r.mark_iv):
            ivs.append(r.mark_iv)
    rois.sort()
    ivs.sort()

    keys = ("payoff", "reachability", "vol", "theta", "liquidity")
    balanced_weights = SCENARIO_PROFILES["balanced"][4]

    for r in rows:
        if not _is_scenario_scorable(r, params):
            r.score = 0.0
            r.score_components = {}
            continue

        eff_roi_dec = r.horizon_roi_pct if params.horizon_days is not None else r.target_roi_pct
        eff_roi = float(eff_roi_dec) if eff_roi_dec is not None else -100.0
        if eff_roi <= 0:
            abs_payoff = _clip(20.0 + eff_roi * 0.2)
        else:
            abs_payoff = _clip(20.0 + min(80.0, eff_roi / 250.0 * 80.0))
        payoff = _clip(0.65 * abs_payoff + 0.35 * _percentile(rois, eff_roi))
        reachability = _scenario_reachability(r, 0.325)
        term = terms.get(r.expiry_ms)
        vol = _buyer_vol_score(r, term.term_spread_vs_30d if term else None, ivs)
        theta = (
            _clip(100.0 - max(-r.theta_decay_pct_per_day, 0.0) * 12.0)
            if r.theta_decay_pct_per_day is not None
            else 50.0
        )
        liquidity = _buyer_liquidity_score(r)

        r.score_components = {
            "payoff": round(payoff, 2),
            "reachability": round(reachability, 2),
            "vol": round(vol, 2),
            "theta": round(theta, 2),
            "liquidity": round(liquidity, 2),
        }
        r.score = _weighted_score(r.score_components, keys, balanced_weights)


def _recommend_scenario(
    rows: list[BuyContract], violations: dict[str, list[str]], params: BuyScanParams
) -> dict[str, BuyRecommendation]:
    keys = ("payoff", "reachability", "vol", "theta", "liquidity")
    pool = [r for r in rows if not violations[r.symbol] and _is_scenario_scorable(r, params)]
    recs: dict[str, BuyRecommendation] = {}
    for name, (lo, hi, hi_inc, label, weights) in SCENARIO_PROFILES.items():
        center = (lo + hi) / 2.0
        band = [
            r
            for r in pool
            if r.abs_delta is not None and _in_delta_band(r.abs_delta, lo, hi, hi_inc)
        ]
        if not band:
            hi_bracket = "]" if hi_inc else ")"
            recs[name] = BuyRecommendation(
                contract=None,
                note=f"{label}档（|Δ| [{lo:.2f}, {hi:.2f}{hi_bracket}）当前无符合条件的候选合约",
            )
            continue

        def _rescore(
            r: BuyContract,
            *,
            band_center: float = center,
            band_weights: tuple[int, ...] = weights,
        ) -> BuyContract:
            parts = {
                **r.score_components,
                "reachability": round(_scenario_reachability(r, band_center), 2),
            }
            return r.model_copy(
                update={
                    "score_components": parts,
                    "score": _weighted_score(parts, keys, band_weights),
                }
            )

        best = max(
            (_rescore(r) for r in band),
            key=lambda r: (r.score, -abs((r.abs_delta or 0.0) - center), -r.expiry_ms),
        )
        recs[name] = BuyRecommendation(
            contract=best,
            note=f"{label}档首选（|Δ|={best.abs_delta:.2f}，已扣除开仓费并排除畸形盘口）",
        )
    return recs


def _populate_hedge_contract(
    q: Quote,
    term: ExpiryMetrics,
    spot: Decimal,
    params: BuyScanParams,
    fee_rate: Decimal,
    fee_cap_ratio: Decimal,
    now_ms: int,
) -> BuyContract:
    row, days = _base_buy_contract(q, term, spot, params, fee_rate, fee_cap_ratio, now_ms)
    inst = q.instrument

    buy_qty = floor_step_qty(
        params.holding_qty, inst.unit, inst.step_size, inst.min_qty, inst.max_qty
    )
    covered = buy_qty * inst.unit
    uncovered = params.holding_qty - covered
    coverage_ratio = covered / params.holding_qty if params.holding_qty > 0 else D(0)

    row.buy_qty = buy_qty
    row.covered_underlying_qty = covered
    row.uncovered_underlying_qty = uncovered
    row.coverage_ratio = coverage_ratio

    cost = row.cost_per_contract
    portfolio_value_0 = params.holding_qty * spot
    if spot > 0:
        row.deductible_pct = (spot - inst.strike) / spot * 100

    if cost is not None and cost > 0:
        total_cost = buy_qty * cost
        row.total_cost_usdt = total_cost
        if inst.unit > 0:
            floor_price = inst.strike - cost / inst.unit
            row.floor_price = floor_price
        else:
            floor_price = None

        if covered > 0 and spot > 0:
            ins_cost_pct = total_cost / (covered * spot) * 100
            row.insurance_cost_pct = ins_cost_pct
            if days > 0:
                row.insurance_apr_pct = ins_cost_pct * 365 / days

        if portfolio_value_0 > 0:
            s20 = spot * D("0.80")
            unhedged_20 = params.holding_qty * (s20 - spot)
            payoff_20 = max(D(0), inst.strike - s20) * covered
            hedged_20 = unhedged_20 + payoff_20 - total_cost
            row.unhedged_pnl_down_20_usdt = unhedged_20
            row.hedged_pnl_down_20_usdt = hedged_20
            row.unhedged_pnl_down_20_pct = D("-20")
            row.hedged_pnl_down_20_pct = hedged_20 / portfolio_value_0 * 100

            s30 = spot * D("0.70")
            unhedged_30 = params.holding_qty * (s30 - spot)
            payoff_30 = max(D(0), inst.strike - s30) * covered
            hedged_30 = unhedged_30 + payoff_30 - total_cost
            row.unhedged_pnl_down_30_usdt = unhedged_30
            row.hedged_pnl_down_30_usdt = hedged_30
            row.unhedged_pnl_down_30_pct = D("-30")
            row.hedged_pnl_down_30_pct = hedged_30 / portfolio_value_0 * 100

            if uncovered == 0 and floor_price is not None and spot > 0:
                row.max_protected_drawdown_pct = (spot - floor_price) / spot * 100
            else:
                row.max_protected_drawdown_pct = (
                    (portfolio_value_0 - (inst.strike * covered - total_cost))
                    / portfolio_value_0
                    * 100
                )
    return row


def _score_hedge_contracts(rows: list[BuyContract], terms: dict[int, ExpiryMetrics]) -> None:
    """保险评分：低年化保费 35% + 暴跌 30% 减亏效率 30% + 低 IV/Skew 20% + 流动性/覆盖 15%。"""
    eligible = [r for r in rows if _is_quality_eligible(r)]
    aprs = sorted(float(r.insurance_apr_pct) for r in eligible if r.insurance_apr_pct is not None)
    ivs = sorted(r.mark_iv for r in eligible if r.mark_iv is not None and _valid_iv(r.mark_iv))

    keys = ("cost", "protection", "vol", "liquidity")
    balanced_weights = HEDGE_PROFILES["balanced_shield"][4]

    for r in rows:
        if not _is_quality_eligible(r):
            r.score = 0.0
            r.score_components = {}
            continue

        if r.insurance_apr_pct is not None:
            apr = float(r.insurance_apr_pct)
            abs_cost = _clip(100.0 - apr * 2.0)
            rel_cost = 100.0 - _percentile(aprs, apr) if aprs else abs_cost
            cost_score = _clip(0.65 * abs_cost + 0.35 * rel_cost)
        else:
            cost_score = 0.0

        if (
            r.hedged_pnl_down_30_pct is not None
            and r.unhedged_pnl_down_30_pct is not None
            and r.hedged_pnl_down_30_usdt is not None
            and r.unhedged_pnl_down_30_usdt is not None
            and r.total_cost_usdt is not None
            and r.total_cost_usdt > 0
        ):
            saved_pct = float(r.hedged_pnl_down_30_pct - r.unhedged_pnl_down_30_pct)
            # 减亏效率采用同口径：暴跌 30% 整仓净减亏金额 / 总保费，避免将覆盖率重复乘两次。
            saved_usdt = float(r.hedged_pnl_down_30_usdt - r.unhedged_pnl_down_30_usdt)
            eff_ratio = saved_usdt / float(r.total_cost_usdt)
            protection_score = _clip(
                0.65 * _clip(20.0 + saved_pct * 3.5) + 0.35 * _clip(20.0 + eff_ratio * 15.0)
            )
        else:
            protection_score = 0.0

        term = terms.get(r.expiry_ms)
        vol_score = _buyer_vol_score(r, term.term_spread_vs_30d if term else None, ivs)
        cov_score = _clip(float(r.coverage_ratio or 0) * 100.0)
        liq_score = _clip(0.65 * _buyer_liquidity_score(r) + 0.35 * cov_score)

        r.score_components = {
            "cost": round(cost_score, 2),
            "protection": round(protection_score, 2),
            "vol": round(vol_score, 2),
            "liquidity": round(liq_score, 2),
        }
        r.score = _weighted_score(r.score_components, keys, balanced_weights)


def _recommend_hedge(
    rows: list[BuyContract], violations: dict[str, list[str]]
) -> dict[str, BuyRecommendation]:
    keys = ("cost", "protection", "vol", "liquidity")
    pool = [r for r in rows if not violations[r.symbol] and _is_quality_eligible(r)]
    recs: dict[str, BuyRecommendation] = {}
    for name, (lo, hi, hi_inc, label, weights) in HEDGE_PROFILES.items():
        center = (lo + hi) / 2.0
        band = [
            r
            for r in pool
            if r.abs_delta is not None and _in_delta_band(r.abs_delta, lo, hi, hi_inc)
        ]
        if not band:
            hi_bracket = "]" if hi_inc else ")"
            recs[name] = BuyRecommendation(
                contract=None,
                note=f"{label}档（|Δ| [{lo:.2f}, {hi:.2f}{hi_bracket}）当前无符合条件的保险合约",
            )
            continue

        best = max(
            (
                r.model_copy(update={"score": _weighted_score(r.score_components, keys, weights)})
                for r in band
            ),
            key=lambda r: (r.score, -abs((r.abs_delta or 0.0) - center), -r.expiry_ms),
        )
        cov_pct = float(best.coverage_ratio or 0) * 100
        recs[name] = BuyRecommendation(
            contract=best,
            note=f"{label}档首选（|Δ|={best.abs_delta:.2f}，覆盖率 {cov_pct:.1f}%）",
        )
    return recs


def _score_debit_spread(
    *,
    reward_risk_ratio: Decimal,
    target_roi_pct: Decimal,
    required_move_pct: Decimal,
    cost_saving_pct: Decimal,
    avg_spread_pct: Decimal,
    net_theta: float | None,
    unit: Decimal,
    net_cost: Decimal,
) -> float:
    rr_score = _clip(float(reward_risk_ratio) / 3.0 * 100.0)
    roi = float(target_roi_pct)
    scen_score = (
        _clip(20.0 + roi * 0.2)
        if roi <= 0
        else _clip(20.0 + min(80.0, roi / 200.0 * 80.0))
    )
    move_score = _clip(100.0 - max(0.0, float(required_move_pct)) * 3.5)
    saving_score = _clip(float(cost_saving_pct) * 2.0)
    liq_score = _clip(100.0 - float(avg_spread_pct) * 10.0)
    if net_theta is not None and isfinite(net_theta) and net_cost > 0:
        decay_pct = max(-net_theta, 0.0) * float(unit) / float(net_cost) * 100.0
        theta_score = _clip(100.0 - decay_pct * 12.0)
    else:
        theta_score = 50.0
    return round(
        (
            30.0 * scen_score
            + 25.0 * rr_score
            + 20.0 * move_score
            + 10.0 * saving_score
            + 5.0 * theta_score
            + 10.0 * liq_score
        )
        / 100.0,
        4,
    )


def _spread_sort_key(
    c: DebitSpreadCandidate,
) -> tuple[bool, float, Decimal, int, Decimal, Decimal, str, str]:
    """借方价差精确确定性排序键（升序越前越优）：可开仓优先，并用双腿标识破平局。"""
    return (
        c.qty <= 0,
        -c.score,
        -c.reward_risk_ratio,
        c.expiry_ms,
        c.long_strike,
        c.short_strike,
        c.long_symbol,
        c.short_symbol,
    )


class _SpreadHeapItem:
    """最小堆包装：堆顶始终保存当前 Top-N 中最劣项，与最终排序键严格互逆。"""

    __slots__ = ("candidate", "rank_key")

    def __init__(self, candidate: DebitSpreadCandidate) -> None:
        self.rank_key = _spread_sort_key(candidate)
        self.candidate = candidate

    def __lt__(self, other: "_SpreadHeapItem") -> bool:
        return self.rank_key > other.rank_key

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, _SpreadHeapItem):
            return NotImplemented
        return self.rank_key == other.rank_key


def _spread_winrate_key(
    s: DebitSpreadCandidate,
) -> tuple[float, Decimal, float, Decimal, int, Decimal, Decimal, str, str]:
    return (
        -(abs(s.net_delta) if s.net_delta is not None else -1.0),
        s.required_move_pct,
        -s.score,
        -s.reward_risk_ratio,
        s.expiry_ms,
        s.long_strike,
        s.short_strike,
        s.long_symbol,
        s.short_symbol,
    )


def _spread_balanced_key(
    s: DebitSpreadCandidate,
) -> tuple[float, Decimal, int, Decimal, Decimal, str, str]:
    return (
        -s.score,
        -s.reward_risk_ratio,
        s.expiry_ms,
        s.long_strike,
        s.short_strike,
        s.long_symbol,
        s.short_symbol,
    )


def _spread_high_rr_key(
    s: DebitSpreadCandidate,
) -> tuple[Decimal, float, int, Decimal, Decimal, str, str]:
    return (
        -s.reward_risk_ratio,
        -s.score,
        s.expiry_ms,
        s.long_strike,
        s.short_strike,
        s.long_symbol,
        s.short_symbol,
    )


def _build_debit_spreads(
    groups: dict[int, list[Quote]],
    terms: dict[int, ExpiryMetrics],
    spot: Decimal,
    target: Decimal,
    params: BuyScanParams,
    fee_rate: Decimal,
    fee_cap_ratio: Decimal,
    now_ms: int,
) -> tuple[list[DebitSpreadCandidate], dict[str, BuyRecommendation]]:
    """借方垂直价差（Bull Call / Bear Put）双腿过滤、全量三档维护与流式 Top 30 裁剪。"""
    side = "CALL" if params.direction == "bullish" else "PUT"
    # 用最小堆流式只保留精确排序键 Top 30（优先保留 qty > 0），同时全量维护三档最优推荐。
    top_heap: list[_SpreadHeapItem] = []
    has_any_candidate = False
    best_winrate: DebitSpreadCandidate | None = None
    best_balanced: DebitSpreadCandidate | None = None
    best_rr: DebitSpreadCandidate | None = None

    for expiry_ms, chain in sorted(groups.items()):
        term = terms[expiry_ms]
        days = D(expiry_ms - now_ms) / DAY
        if days < D("0.25"):
            continue
        if not (params.min_dte_days <= term.dte_days <= params.max_dte_days):
            continue
        if params.only_major_expiries and not term.is_major_expiry:
            continue

        # 严格按 (unit, settlement_type, settle_currency, quote_currency) 分桶隔离同规格合约。
        buckets: dict[tuple[Decimal, str, str, str], list[Quote]] = defaultdict(list)
        for q in chain:
            inst = q.instrument
            if inst.side != side:
                continue
            key = (inst.unit, inst.settlement_type, inst.settle_currency, inst.quote_currency)
            buckets[key].append(q)

        for bucket_key, bucket_quotes in buckets.items():
            is_inverse = bucket_key[1] == "inverse"
            if is_inverse and spot <= 0:
                continue

            long_legs: list[tuple[Quote, float, Decimal]] = []
            short_legs: list[tuple[Quote, float, Decimal]] = []

            for q in bucket_quotes:
                if q.bid is None or q.bid <= 0 or q.ask is None or q.ask <= 0:
                    continue
                if q.ask < q.bid:
                    continue
                if (
                    is_inverse
                    and q.native_bid is not None
                    and q.native_ask is not None
                    and q.native_ask < q.native_bid
                ):
                    continue
                spread_pct = (q.ask - q.bid) / q.ask * 100
                if spread_pct > params.max_spread_pct:
                    continue
                abs_delta = _valid_abs_delta(side, q.delta)
                if abs_delta is None:
                    continue
                if params.otm_only and (
                    (side == "CALL" and q.instrument.strike <= spot)
                    or (side == "PUT" and q.instrument.strike >= spot)
                ):
                    continue
                if SPREAD_LONG_DELTA_MIN <= abs_delta <= SPREAD_LONG_DELTA_MAX and (
                    not is_inverse or (q.native_ask is not None and q.native_ask > 0)
                ):
                    long_legs.append((q, abs_delta, spread_pct))
                if SPREAD_SHORT_DELTA_MIN <= abs_delta <= SPREAD_SHORT_DELTA_MAX and (
                    not is_inverse or (q.native_bid is not None and q.native_bid > 0)
                ):
                    short_legs.append((q, abs_delta, spread_pct))

            if not long_legs or not short_legs:
                continue

            # 每到期每侧最多取最贴近主区间的 18 条候选腿，防止组合爆炸并保证顺序确定。
            long_legs.sort(
                key=lambda item: (
                    abs(item[1] - 0.45),
                    item[2],
                    abs(item[0].instrument.strike - spot),
                    item[0].instrument.symbol,
                )
            )
            short_legs.sort(
                key=lambda item: (
                    abs(item[1] - 0.25),
                    item[2],
                    abs(item[0].instrument.strike - spot),
                    item[0].instrument.symbol,
                )
            )
            long_legs = long_legs[:SPREAD_MAX_LEGS_PER_SIDE]
            short_legs = short_legs[:SPREAD_MAX_LEGS_PER_SIDE]

            for q1, _, spread1 in long_legs:
                i1 = q1.instrument
                k1 = i1.strike
                u = i1.unit
                if is_inverse:
                    if q1.native_ask is None or q1.native_ask <= 0:
                        continue
                    long_ask_usd = q1.native_ask * spot
                    long_fee, native_long_fee, long_cap, _ = calc_open_fee(
                        spot=spot,
                        unit=u,
                        price_usd=long_ask_usd,
                        fee_rate=fee_rate,
                        fee_cap_ratio=fee_cap_ratio,
                        settlement_type="inverse",
                        native_price=q1.native_ask,
                    )
                    if native_long_fee is None:
                        continue
                    native_naked_cost = q1.native_ask * u + native_long_fee
                    if native_naked_cost <= 0:
                        continue
                    naked_cost = native_naked_cost * spot
                else:
                    assert q1.ask is not None
                    long_ask_usd = q1.ask
                    long_fee, native_long_fee, long_cap, _ = calc_open_fee(
                        spot=spot,
                        unit=u,
                        price_usd=long_ask_usd,
                        fee_rate=fee_rate,
                        fee_cap_ratio=fee_cap_ratio,
                        settlement_type=i1.settlement_type,
                        native_price=None,
                    )
                    naked_cost = long_ask_usd * u + long_fee
                    if naked_cost <= 0:
                        continue

                for q2, _, spread2 in short_legs:
                    i2 = q2.instrument
                    k2 = i2.strike
                    if side == "CALL" and k2 <= k1:
                        continue
                    if side == "PUT" and k2 >= k1:
                        continue

                    native_long_ask: Decimal | None = None
                    native_short_bid: Decimal | None = None
                    native_net_cost: Decimal | None = None
                    out_native_long_fee: Decimal | None = None
                    out_native_short_fee: Decimal | None = None

                    if is_inverse:
                        if q2.native_bid is None or q2.native_bid <= 0:
                            continue
                        assert q1.native_ask is not None and native_long_fee is not None
                        short_bid_usd = q2.native_bid * spot
                        short_fee, native_short_fee, short_cap, _ = calc_open_fee(
                            spot=spot,
                            unit=u,
                            price_usd=short_bid_usd,
                            fee_rate=fee_rate,
                            fee_cap_ratio=fee_cap_ratio,
                            settlement_type="inverse",
                            native_price=q2.native_bid,
                        )
                        if native_short_fee is None:
                            continue
                        native_long_ask = q1.native_ask
                        native_short_bid = q2.native_bid
                        out_native_long_fee = native_long_fee
                        out_native_short_fee = native_short_fee
                        native_net_cost = (
                            (native_long_ask - native_short_bid) * u
                            + native_long_fee
                            + native_short_fee
                        )
                        if native_net_cost <= 0:
                            continue
                        net_cost = native_net_cost * spot
                    else:
                        assert q2.bid is not None
                        short_bid_usd = q2.bid
                        short_fee, _, short_cap, _ = calc_open_fee(
                            spot=spot,
                            unit=u,
                            price_usd=short_bid_usd,
                            fee_rate=fee_rate,
                            fee_cap_ratio=fee_cap_ratio,
                            settlement_type=i2.settlement_type,
                            native_price=None,
                        )
                        net_cost = (long_ask_usd - short_bid_usd) * u + long_fee + short_fee

                    width = abs(k2 - k1) * u
                    if net_cost <= 0 or width <= net_cost:
                        continue

                    max_loss = net_cost
                    max_profit = width - net_cost
                    rr = max_profit / max_loss
                    max_roi_pct = rr * 100

                    per_unit_net = net_cost / u
                    if side == "CALL":
                        breakeven = k1 + per_unit_net
                        req_move = (breakeven - spot) / spot * 100 if spot > 0 else D(0)
                        scen_intrinsic = min(max(D(0), target - k1), k2 - k1) * u
                    else:
                        breakeven = k1 - per_unit_net
                        req_move = (spot - breakeven) / spot * 100 if spot > 0 else D(0)
                        scen_intrinsic = min(max(D(0), k1 - target), k1 - k2) * u

                    cost_saving_pct = (naked_cost - net_cost) / naked_cost * 100
                    scen_pnl = scen_intrinsic - net_cost
                    target_roi_pct = scen_pnl / net_cost * 100

                    step = _common_step(i1.step_size, i2.step_size)
                    min_qty = max(i1.min_qty, i2.min_qty)
                    max_qty = min(i1.max_qty, i2.max_qty)
                    if step <= 0 or max_qty < min_qty:
                        qty = D(0)
                    else:
                        qty = floor_step_qty(params.budget_usdt, net_cost, step, min_qty, max_qty)

                    net_delta = (
                        q1.delta - q2.delta
                        if q1.delta is not None and q2.delta is not None
                        else None
                    )
                    net_theta = (
                        q1.theta - q2.theta
                        if q1.theta is not None and q2.theta is not None
                        else None
                    )
                    net_vega = (
                        q1.vega - q2.vega
                        if q1.vega is not None and q2.vega is not None
                        else None
                    )

                    notes = [SPREAD_EXECUTION_NOTE]
                    if is_inverse:
                        notes.append("OKX 币本位反向结算：双腿按标的币收付权利金与开仓费")
                    if long_cap or short_cap:
                        notes.append("单腿或双腿已触发交易所开仓费封顶上限")
                    if qty <= 0:
                        notes.append(
                            "双腿数量上下限无交集，无法同张数开仓"
                            if step <= 0 or max_qty < min_qty
                            else "当前预算不足最小开仓张数"
                        )

                    score = _score_debit_spread(
                        reward_risk_ratio=rr,
                        target_roi_pct=target_roi_pct,
                        required_move_pct=req_move,
                        cost_saving_pct=cost_saving_pct,
                        avg_spread_pct=(spread1 + spread2) / 2,
                        net_theta=net_theta,
                        unit=u,
                        net_cost=net_cost,
                    )

                    candidate = DebitSpreadCandidate(
                        long_symbol=i1.symbol,
                        short_symbol=i2.symbol,
                        expiry_date=term.expiry_date,
                        expiry_ms=expiry_ms,
                        dte_days=term.dte_days,
                        side=side,
                        long_strike=k1,
                        short_strike=k2,
                        unit=u,
                        qty=qty,
                        long_ask=long_ask_usd,
                        short_bid=short_bid_usd,
                        long_fee_per_contract=long_fee,
                        short_fee_per_contract=short_fee,
                        native_long_ask=native_long_ask,
                        native_short_bid=native_short_bid,
                        native_long_fee=out_native_long_fee,
                        native_short_fee=out_native_short_fee,
                        native_net_cost_per_contract=native_net_cost,
                        quote_currency=i1.quote_currency,
                        net_cost_per_contract=net_cost,
                        max_loss_per_contract=max_loss,
                        max_profit_per_contract=max_profit,
                        max_roi_pct=max_roi_pct,
                        reward_risk_ratio=rr,
                        breakeven_price=breakeven,
                        required_move_pct=req_move,
                        cost_saving_pct=cost_saving_pct,
                        total_max_loss_usdt=qty * max_loss,
                        total_max_profit_usdt=qty * max_profit,
                        scenario_pnl_per_contract=scen_pnl,
                        target_roi_pct=target_roi_pct,
                        net_delta=net_delta,
                        net_theta=net_theta,
                        net_vega=net_vega,
                        score=score,
                        notes=notes,
                    )

                    has_any_candidate = True
                    if qty > 0:
                        if best_winrate is None or _spread_winrate_key(
                            candidate
                        ) < _spread_winrate_key(best_winrate):
                            best_winrate = candidate
                        if best_balanced is None or _spread_balanced_key(
                            candidate
                        ) < _spread_balanced_key(best_balanced):
                            best_balanced = candidate
                        if best_rr is None or _spread_high_rr_key(
                            candidate
                        ) < _spread_high_rr_key(best_rr):
                            best_rr = candidate

                    item = _SpreadHeapItem(candidate)
                    if len(top_heap) < SPREAD_TOP_LIMIT:
                        heapq.heappush(top_heap, item)
                    elif item.rank_key < top_heap[0].rank_key:
                        heapq.heapreplace(top_heap, item)

    spreads = [item.candidate for item in top_heap]
    spreads.sort(key=_spread_sort_key)
    recs = _build_debit_spread_recommendations(
        best_winrate=best_winrate,
        best_balanced=best_balanced,
        best_rr=best_rr,
        has_any_candidate=has_any_candidate,
    )
    return spreads, recs


def _build_debit_spread_recommendations(
    *,
    best_winrate: DebitSpreadCandidate | None,
    best_balanced: DebitSpreadCandidate | None,
    best_rr: DebitSpreadCandidate | None,
    has_any_candidate: bool,
) -> dict[str, BuyRecommendation]:
    if best_winrate is None or best_balanced is None or best_rr is None:
        empty_note = (
            "当前预算不足最小开仓张数，暂无可开仓价差推荐"
            if has_any_candidate
            else "当前筛选条件下暂无符合条件的借方价差组合"
        )
        return {
            "high_winrate": BuyRecommendation(spread=None, note=empty_note),
            "balanced": BuyRecommendation(spread=None, note=empty_note),
            "high_rr": BuyRecommendation(spread=None, note=empty_note),
        }

    return {
        "high_winrate": BuyRecommendation(
            spread=best_winrate,
            note=(
                f"高胜率价差（净 Δ={best_winrate.net_delta:+.2f}，盈亏平衡需变动 "
                f"{float(best_winrate.required_move_pct):.2f}%）"
                if best_winrate.net_delta is not None
                else f"高胜率价差（盈亏平衡需变动 {float(best_winrate.required_move_pct):.2f}%）"
            ),
        ),
        "balanced": BuyRecommendation(
            spread=best_balanced,
            note=(
                f"综合评分最高价差（评分 {best_balanced.score:.1f}，"
                f"盈亏比 {float(best_balanced.reward_risk_ratio):.2f}x）"
            ),
        ),
        "high_rr": BuyRecommendation(
            spread=best_rr,
            note=(
                f"高盈亏比价差（最大盈亏比 {float(best_rr.reward_risk_ratio):.2f}x，"
                f"相对裸买省成本 {float(best_rr.cost_saving_pct):.1f}%）"
            ),
        ),
    }


def build_buy_scan(
    snapshot: ChainSnapshot,
    params: BuyScanParams,
    *,
    now_ms: int,
    stale: bool = False,
) -> BuyScanResponse:
    """按买方三模式（scenario / hedge / debit_spread）重算买方扫描结果。"""
    with localcontext() as ctx:
        ctx.prec = 128
        fee_rate, fee_cap_ratio = resolve_fee_schedule(
            snapshot.exchange, params.fee_rate, params.fee_cap_ratio
        )
        active_quotes = [q for q in snapshot.quotes if q.instrument.expiry_ms > now_ms]
        groups: dict[int, list[Quote]] = defaultdict(list)
        for q in active_quotes:
            groups[q.instrument.expiry_ms].append(q)

        spot = snapshot.index_price
        settlement_type, settle_currency, quote_currency, settlement_notice = _settlement_meta(
            snapshot, active_quotes
        )
        terms, anchor_30d = _build_term_structure(groups, spot, now_ms)
        warnings = list(snapshot.partial_warnings)

        contracts: list[BuyContract] = []
        spreads: list[DebitSpreadCandidate] = []
        recommendations: dict[str, BuyRecommendation] = {}
        target_price_used: Decimal | None = None
        horizon_days_used: float | None = None
        direction_out: Direction = params.direction
        price_basis_out = params.price_basis

        if params.mode == "scenario":
            target_price_used = _resolve_target_price(
                spot, params.direction, params.target_price, warnings
            )
            horizon_days_used = params.horizon_days
            side = "CALL" if params.direction == "bullish" else "PUT"
            contracts = [
                _populate_scenario_contract(
                    q,
                    terms[expiry_ms],
                    spot,
                    target_price_used,
                    params,
                    fee_rate,
                    fee_cap_ratio,
                    now_ms,
                )
                for expiry_ms, chain in sorted(groups.items())
                for q in chain
                if q.instrument.side == side
            ]
            violations = {r.symbol: _contract_hard_violations(r, spot, params) for r in contracts}
            for r in contracts:
                r.meets_filter = (
                    not violations[r.symbol]
                    and r.abs_delta is not None
                    and params.min_abs_delta <= r.abs_delta <= params.max_abs_delta
                )
            _score_scenario_contracts(contracts, terms, params)
            contracts.sort(key=lambda r: (not r.meets_filter, -r.score, r.expiry_ms, r.strike))
            recommendations = _recommend_scenario(contracts, violations, params)

        elif params.mode == "hedge":
            direction_out = "bearish"
            contracts = [
                _populate_hedge_contract(
                    q, terms[expiry_ms], spot, params, fee_rate, fee_cap_ratio, now_ms
                )
                for expiry_ms, chain in sorted(groups.items())
                for q in chain
                if q.instrument.side == "PUT"
            ]
            violations = {r.symbol: _contract_hard_violations(r, spot, params) for r in contracts}
            for r in contracts:
                r.meets_filter = (
                    not violations[r.symbol]
                    and r.abs_delta is not None
                    and params.min_abs_delta <= r.abs_delta <= params.max_abs_delta
                )
            _score_hedge_contracts(contracts, terms)
            contracts.sort(key=lambda r: (not r.meets_filter, -r.score, r.expiry_ms, -r.strike))
            recommendations = _recommend_hedge(contracts, violations)

        else:
            price_basis_out = "ask"
            if params.price_basis != "ask":
                warnings.append("借方价差固定按买腿卖一/卖腿买一计算")
            target_price_used = _resolve_target_price(
                spot, params.direction, params.target_price, warnings
            )
            spreads, recommendations = _build_debit_spreads(
                groups, terms, spot, target_price_used, params, fee_rate, fee_cap_ratio, now_ms
            )

        return BuyScanResponse(
            exchange=snapshot.exchange,
            underlying=snapshot.underlying,
            as_of_ms=snapshot.as_of_ms,
            index_time_ms=snapshot.index_time_ms,
            index_price=spot,
            stale=stale,
            partial_warnings=warnings,
            settlement_type=settlement_type,
            settle_currency=settle_currency,
            quote_currency=quote_currency,
            settlement_notice=settlement_notice,
            fee_rate_used=fee_rate,
            fee_cap_ratio_used=fee_cap_ratio,
            anchor_30d_atm_iv=anchor_30d,
            term_structure=list(terms.values()),
            mode=params.mode,
            direction=direction_out,
            price_basis=price_basis_out,
            target_price_used=target_price_used,
            horizon_days_used=horizon_days_used,
            contracts=contracts,
            spreads=spreads,
            recommendations=recommendations,
        )
