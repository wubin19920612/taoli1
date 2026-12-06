"""无 I/O 的卖 Call 备兑（Covered Call）收益、评分、推荐与热力矩阵引擎。"""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, Decimal, localcontext
from math import log1p
from typing import Literal

from app.models.options_put import ChainSnapshot, ExpiryMetrics, Quote
from app.models.options_radar import (
    CallContract,
    CallMatrixCell,
    CallRecommendation,
    CallStrikeMatrix,
    SellCallScanParams,
    SellCallScanResponse,
)
from app.services.options.common import (
    calc_open_fee,
    classify_expiry,
    floor_step_qty,
    interpolate_atm_iv_30d,
    interpolate_linear,
    resolve_fee_schedule,
    round_to_tick,
)

D = Decimal
DAY = 86_400_000

INVERSE_SETTLEMENT_NOTICE = (
    "OKX 币本位反向结算：现货数量覆盖为算术估算（公开行情无法校验账户保证金）；"
    "有效卖价按开仓即折 USD 锁定权利金估算，若留币持有到期实值时每币价值为 "
    "K + 原生净权利金 × 交割价。"
)
LINEAR_SETTLEMENT_NOTICE = (
    "Binance USDT 正向现金结算：现货数量覆盖为算术估算；大幅上涨时现金交割会消耗期权账户 "
    "USDT 保证金，请确保保证金充足且预留现货平仓安排。"
)

# 三档严格半开区间配置 [lo, hi)：(delta_lo, delta_hi, hi_inclusive, (yield, upside, vol, liquidity, expiry))
CALL_PROFILES: dict[str, tuple[float, float, bool, tuple[int, int, int, int, int]]] = {
    "conservative": (0.10, 0.18, False, (25, 35, 15, 15, 10)),
    "balanced": (0.18, 0.28, False, (30, 25, 20, 15, 10)),
    "aggressive": (0.28, 0.40, False, (40, 15, 20, 15, 10)),
}
SCORE_KEYS = ("yield", "upside", "vol", "liquidity", "expiry")


def _positive(value: Decimal | None) -> Decimal | None:
    return value if value is not None and value > 0 else None


def _resolve_settlement_meta(
    snapshot: ChainSnapshot,
) -> tuple[Literal["linear", "inverse"], str, str, str]:
    sample = next((q.instrument for q in snapshot.quotes if q.instrument.side == "CALL"), None)
    if sample is None and snapshot.quotes:
        sample = snapshot.quotes[0].instrument
    if sample is not None:
        settlement_type = sample.settlement_type
        settle_currency = sample.settle_currency
        quote_currency = sample.quote_currency
    elif snapshot.exchange.lower() == "okx":
        settlement_type = "inverse"
        settle_currency = snapshot.underlying.upper()
        quote_currency = snapshot.underlying.upper()
    else:
        settlement_type = "linear"
        settle_currency = "USDT"
        quote_currency = "USDT"
    notice = (
        INVERSE_SETTLEMENT_NOTICE if settlement_type == "inverse" else LINEAR_SETTLEMENT_NOTICE
    )
    return settlement_type, settle_currency, quote_currency, notice


def _term_structure(
    groups: dict[int, list[Quote]], spot: Decimal, now_ms: int
) -> tuple[dict[int, ExpiryMetrics], float | None]:
    terms: dict[int, ExpiryMetrics] = {}
    for expiry, chain in sorted(groups.items()):
        expiry_date, expiry_type, is_major_expiry = classify_expiry(expiry)
        strikes: dict[float | Decimal, list[float]] = defaultdict(list)
        deltas: dict[float | Decimal, list[float]] = defaultdict(list)
        for q in chain:
            if q.mark_iv is None or not 0.001 < q.mark_iv <= 5:
                continue
            strikes[q.instrument.strike].append(q.mark_iv)
            if q.instrument.side == "PUT" and q.delta is not None and -1 <= q.delta <= 0:
                deltas[abs(q.delta)].append(q.mark_iv)
        terms[expiry] = ExpiryMetrics(
            expiry_date=expiry_date,
            expiry_ms=expiry,
            expiry_type=expiry_type,
            is_major_expiry=is_major_expiry,
            dte_days=(expiry - now_ms) / DAY,
            atm_iv=interpolate_linear(strikes, spot),
            put_25d_iv=interpolate_linear(deltas, 0.25),
        )
    anchor, _ = interpolate_atm_iv_30d(
        (t.dte_days, t.atm_iv, t.is_major_expiry) for t in terms.values() if t.atm_iv is not None
    )
    if anchor is not None:
        anchor_dec = D(str(anchor))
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
    return terms, anchor


def _suggested_limits(
    *,
    bid: Decimal | None,
    mid: Decimal | None,
    mark: Decimal | None,
    native_bid: Decimal | None,
    native_mid: Decimal | None,
    native_mark: Decimal | None,
    quote_currency: str,
    settlement_type: str,
    tick_size: Decimal,
    native_tick_size: Decimal | None,
    spot: Decimal,
) -> tuple[Decimal | None, Decimal | None]:
    refs = [n for n in (mid, mark) if n is not None and n > 0]
    raw_usd = max(bid or D(0), min(refs)) if refs else bid
    if raw_usd is not None and raw_usd <= 0:
        raw_usd = None

    if quote_currency != "USDT" or settlement_type == "inverse":
        native_refs = [n for n in (native_mid, native_mark) if n is not None and n > 0]
        raw_native = max(native_bid or D(0), min(native_refs)) if native_refs else native_bid
        if raw_native is not None and raw_native <= 0:
            raw_native = None
        ntick = native_tick_size or tick_size
        suggested_native = round_to_tick(raw_native, ntick, direction="down")
        if native_bid is not None and (
            suggested_native is None or suggested_native < native_bid
        ):
            suggested_native = native_bid
        if suggested_native is None:
            return None, None
        suggested_usd = suggested_native * spot if spot > 0 else None
        return suggested_usd, suggested_native

    suggested_usd = (
        round_to_tick(raw_usd, tick_size, direction="down")
        if settlement_type == "linear"
        else raw_usd
    )
    return suggested_usd, None


def _contract(
    q: Quote,
    t: ExpiryMetrics,
    spot: Decimal,
    params: SellCallScanParams,
    *,
    fee_rate: Decimal,
    fee_cap_ratio: Decimal,
    now_ms: int,
) -> CallContract:
    i = q.instrument
    k, u = i.strike, i.unit
    bid, ask, mark = _positive(q.bid), _positive(q.ask), _positive(q.mark)
    native_bid = _positive(q.native_bid)
    native_ask = _positive(q.native_ask)
    native_mark = _positive(q.native_mark)
    days = D(i.expiry_ms - now_ms) / DAY

    mid = (bid + ask) / 2 if bid is not None and ask is not None and ask >= bid else None
    native_mid = (
        (native_bid + native_ask) / 2
        if native_bid is not None and native_ask is not None and native_ask >= native_bid
        else None
    )
    price = {"bid": bid, "mid": mid, "mark": mark}[params.price_basis]
    native_price = {"bid": native_bid, "mid": native_mid, "mark": native_mark}[params.price_basis]
    spread = (ask - bid) / ask * 100 if ask is not None and bid is not None else None

    suggested_limit_price, suggested_limit_native = _suggested_limits(
        bid=bid,
        mid=mid,
        mark=mark,
        native_bid=native_bid,
        native_mid=native_mid,
        native_mark=native_mark,
        quote_currency=i.quote_currency,
        settlement_type=i.settlement_type,
        tick_size=i.tick_size,
        native_tick_size=i.native_tick_size,
        spot=spot,
    )

    sell_qty = floor_step_qty(params.holding_qty, u, i.step_size, i.min_qty, i.max_qty)
    covered_qty = sell_qty * u
    idle_qty = params.holding_qty - covered_qty
    collateral_value = covered_qty * spot

    abs_delta = q.delta if q.delta is not None and 0 <= q.delta <= 1 else None
    assign_prob_pct = abs_delta * 100 if abs_delta is not None else None
    atm = t.atm_iv
    upside_room_pct = (k - spot) / spot * 100 if spot > 0 else None

    row = CallContract(
        symbol=i.symbol,
        expiry_date=t.expiry_date,
        expiry_ms=i.expiry_ms,
        expiry_type=t.expiry_type,
        is_major_expiry=t.is_major_expiry,
        dte_days=float(days),
        strike=k,
        unit=u,
        min_qty=i.min_qty,
        max_qty=i.max_qty,
        step_size=i.step_size,
        tick_size=i.tick_size,
        native_tick_size=i.native_tick_size,
        bid=bid,
        ask=ask,
        mark=mark,
        mid=mid,
        last=q.last,
        premium=price,
        native_bid=native_bid,
        native_ask=native_ask,
        native_mark=native_mark,
        native_premium=native_price,
        mark_iv=q.mark_iv,
        bid_iv=q.bid_iv,
        ask_iv=q.ask_iv,
        delta=q.delta,
        theta=q.theta,
        gamma=q.gamma,
        vega=q.vega,
        volume=q.volume,
        open_interest=q.open_interest,
        spread_pct=spread,
        abs_delta=abs_delta,
        assign_prob_pct=assign_prob_pct,
        sell_qty=sell_qty,
        covered_underlying_qty=covered_qty,
        idle_underlying_qty=idle_qty,
        collateral_value_usdt=collateral_value,
        upside_room_pct=upside_room_pct,
        atm_iv=atm,
        skew_abs=q.mark_iv - atm if q.mark_iv is not None and atm is not None else None,
        term_spread_vs_30d=t.term_spread_vs_30d,
        suggested_limit_price=suggested_limit_price,
        suggested_limit_native=suggested_limit_native,
        meets_target_price=params.target_sell_price is None,
    )

    if price is not None and spot > 0 and u > 0 and days > 0:
        fee_usd, fee_native, fee_cap_applied, fee_drag_pct = calc_open_fee(
            spot=spot,
            unit=u,
            price_usd=price,
            fee_rate=fee_rate,
            fee_cap_ratio=fee_cap_ratio,
            settlement_type=i.settlement_type,
            native_price=native_price,
        )
        net_per_contract = price * u - fee_usd
        row.fee_per_contract = fee_usd
        row.native_fee = fee_native
        row.fee_cap_applied = fee_cap_applied
        row.fee_drag_pct = fee_drag_pct
        row.net_premium_per_contract = net_per_contract
        if fee_native is not None and native_price is not None:
            row.native_net_premium_per_contract = native_price * u - fee_native

        annual_factor = D(365) / days
        row.static_net_apr_pct = (net_per_contract / (spot * u)) * 100 * annual_factor
        effective_sell_price = k + net_per_contract / u
        row.effective_sell_price = effective_sell_price
        row.effective_upside_pct = (effective_sell_price - spot) / spot * 100
        row.exercised_apr_pct = row.effective_upside_pct * annual_factor
        if params.cost_basis_price is not None and params.cost_basis_price > 0:
            row.cost_basis_profit_pct = (
                (effective_sell_price - params.cost_basis_price) / params.cost_basis_price * 100
            )
        row.daily_yield_per_contract = net_per_contract / days
        row.total_net_premium_usdt = net_per_contract * sell_qty
        row.capital_daily_yield_usdt = row.daily_yield_per_contract * sell_qty
        row.meets_target_price = (
            params.target_sell_price is None
            or params.target_sell_price <= 0
            or effective_sell_price >= params.target_sell_price
        )

    if bid is None:
        row.flags.append("NO_BID")
    if days < D("0.25"):
        row.flags.append("NEAR_EXPIRY")
    if spread is not None and spread < 0:
        row.flags.append("CROSSED_BOOK")
    return row


def _violations(row: CallContract, params: SellCallScanParams) -> list[str]:
    """三档共用的备兑硬约束；用户主表 Delta 范围由调用方单独叠加。"""
    # 按每 1 整个标的币权利金（USD）过滤，确保 Binance（unit=1）与 OKX（unit=0.01/0.1）同量纲可比。
    return [
        reason
        for failed, reason in (
            (bool(row.flags), "行情无效或临近到期"),
            (not params.min_dte_days <= row.dte_days <= params.max_dte_days, "剩余天数"),
            (params.only_major_expiries and not row.is_major_expiry, "非主力到期日"),
            (
                params.otm_only and (row.upside_room_pct is None or row.upside_room_pct <= 0),
                "非虚值",
            ),
            (row.spread_pct is None or row.spread_pct > params.max_spread_pct, "点差"),
            (row.premium is None or row.premium < params.min_premium_usdt, "权利金"),
            (not row.meets_target_price, "目标止盈卖价"),
            (row.sell_qty == 0, "持币不足最小张数"),
            (row.abs_delta is None, "无有效 Delta"),
        )
        if failed
    ]


def _clip(value: float) -> float:
    return min(100.0, max(0.0, value))


def _percentile(values: list[Decimal], value: Decimal) -> float:
    if not values:
        return 0.0
    return 50.0 * (bisect_left(values, value) + bisect_right(values, value)) / len(values)


def _upside_score(row: CallContract, center: float, target: Decimal | None) -> float:
    room = _clip(20.0 + float(row.effective_upside_pct or 0) * 4.0)
    fit = _clip(100.0 - abs((row.abs_delta if row.abs_delta is not None else 1.0) - center) * 400.0)
    base = 0.6 * room + 0.4 * fit
    if (
        target is not None
        and target > 0
        and row.meets_target_price
        and row.effective_sell_price is not None
    ):
        base += _clip(100.0 - float((row.effective_sell_price - target) / target) * 500.0) / 10.0
    return _clip(base)


def _weighted(parts: dict[str, float], weights: tuple[int, int, int, int, int]) -> float:
    return round(
        sum(parts[key] * weight for key, weight in zip(SCORE_KEYS, weights, strict=True)) / 100.0,
        4,
    )


def _per_unit_daily(row: CallContract) -> Decimal:
    if row.daily_yield_per_contract is None or row.unit <= 0:
        return D(0)
    return row.daily_yield_per_contract / row.unit


def _score(
    rows: list[CallContract], candidates: list[CallContract], params: SellCallScanParams
) -> None:
    aprs = sorted(
        r.static_net_apr_pct for r in candidates if r.static_net_apr_pct is not None
    )
    dailies = sorted(_per_unit_daily(r) for r in candidates)
    balanced_center = (CALL_PROFILES["balanced"][0] + CALL_PROFILES["balanced"][1]) / 2
    balanced_weights = CALL_PROFILES["balanced"][3]

    for r in rows:
        if r.static_net_apr_pct is None:
            continue
        raw_yield = 0.6 * _clip(float(r.static_net_apr_pct) / 45.0 * 100.0) + 0.2 * (
            _percentile(aprs, r.static_net_apr_pct) + _percentile(dailies, _per_unit_daily(r))
        )
        yield_score = _clip(raw_yield * (0.85 + 0.15 * min(1.0, r.dte_days / 3.0)))
        activity = log1p(max(0.0, r.volume or 0.0)) + log1p(max(0.0, r.open_interest or 0.0))
        spread = float(r.spread_pct) if r.spread_pct is not None else 100.0
        bid_vs_mark_pct = (
            float((r.bid - r.mark) / r.mark * 100)
            if r.bid is not None and r.mark is not None and r.mark > 0
            else 0.0
        )
        liquidity = (
            0.7 * _clip(100.0 - 12.0 * spread)
            + 0.3 * _clip(activity * 8.0)
            + min(10.0, bid_vs_mark_pct)
            - float(r.fee_drag_pct or 0)
        )
        expiry_base = {"weekly": 92.0, "daily": 65.0, "monthly": 100.0, "quarterly": 100.0}[
            r.expiry_type
        ]
        distance = max(7.0 - r.dte_days, r.dte_days - 21.0, 0.0)
        r.score_components = {
            "yield": round(yield_score, 4),
            "upside": round(_upside_score(r, balanced_center, params.target_sell_price), 4),
            "vol": round(
                _clip(
                    50.0
                    + (r.skew_abs or 0.0) * 350.0
                    + max(0.0, r.term_spread_vs_30d or 0.0) * 250.0
                ),
                4,
            ),
            "liquidity": round(_clip(liquidity), 4),
            "expiry": round(_clip(expiry_base - min(30.0, distance)), 4),
        }
        r.score = _weighted(r.score_components, balanced_weights)


def _profile_score(
    row: CallContract,
    center: float,
    weights: tuple[int, int, int, int, int],
    target: Decimal | None,
) -> CallContract:
    parts = {**row.score_components, "upside": round(_upside_score(row, center, target), 4)}
    return row.model_copy(update={"score_components": parts, "score": _weighted(parts, weights)})


def _in_delta_band(delta: float, lo: float, hi: float, hi_inclusive: bool) -> bool:
    return lo <= delta <= hi if hi_inclusive else lo <= delta < hi


def _recommend(
    rows: list[CallContract],
    violations: dict[str, list[str]],
    params: SellCallScanParams,
) -> dict[str, CallRecommendation]:
    result: dict[str, CallRecommendation] = {}
    basic = [
        r
        for r in rows
        if not r.flags
        and r.bid is not None
        and r.premium is not None
        and r.sell_qty > 0
        and r.abs_delta is not None
        and r.spread_pct is not None
        and r.static_net_apr_pct is not None
    ]
    for name, (lo, hi, hi_inclusive, weights) in CALL_PROFILES.items():
        center = (lo + hi) / 2
        eligible = [
            r
            for r in basic
            if not violations[r.symbol] and _in_delta_band(r.abs_delta, lo, hi, hi_inclusive)
        ]
        if eligible:
            best = max(
                (_profile_score(r, center, weights, params.target_sell_price) for r in eligible),
                key=lambda r: (r.score, -abs(r.abs_delta - center)),
            )
            result[name] = CallRecommendation(contract=best, note="满足该档全部筛选条件")
            continue

        near = min(
            basic,
            key=lambda r: (
                len(violations[r.symbol]),
                0 if _in_delta_band(r.abs_delta, lo, hi, hi_inclusive) else 1,
                max(lo - r.abs_delta, r.abs_delta - hi, 0.0),
                abs(r.abs_delta - center),
                -r.score,
            ),
            default=None,
        )
        if near is None:
            result[name] = CallRecommendation(note="无有效买盘且可备兑覆盖的候选合约")
            continue
        reasons = list(violations[near.symbol])
        if not _in_delta_band(near.abs_delta, lo, hi, hi_inclusive):
            reasons.append("档位 Delta")
        result[name] = CallRecommendation(
            fallback_contract=_profile_score(near, center, weights, params.target_sell_price),
            note="仅供对照，未满足：" + "、".join(reasons),
        )
    return result


def _strike_key(strike: Decimal) -> str:
    return format(strike.normalize(), "f")


def _matrix(
    rows: list[CallContract], terms: dict[int, ExpiryMetrics], spot: Decimal
) -> CallStrikeMatrix:
    hits = {r.strike for r in rows if r.meets_filter}
    keys = {r.strike for r in rows}
    # 命中优先，其次位于 [spot, spot * 1.45] 虚值区间，最终与一期一致按行权价从高到低展示。
    selected = sorted(
        keys,
        key=lambda k: (
            k not in hits,
            not spot <= k <= spot * D("1.45"),
            abs(k - spot),
            -k,
        ),
    )[:24]
    selected.sort(reverse=True)
    keep = set(selected)
    cells = {
        f"{r.expiry_date}|{_strike_key(r.strike)}": CallMatrixCell.model_validate(
            r, from_attributes=True
        )
        for r in rows
        if r.strike in keep
    }
    return CallStrikeMatrix(
        expiries=[t.expiry_date for t in terms.values()],
        strikes=[_strike_key(k) for k in selected],
        cells=cells,
    )


def build_sell_call_scan(
    snapshot: ChainSnapshot,
    params: SellCallScanParams,
    *,
    now_ms: int,
    stale: bool = False,
) -> SellCallScanResponse:
    """基于链快照计算卖 Call 备兑指标、评分、三档推荐与热力矩阵。"""
    with localcontext() as ctx:
        ctx.prec = 128
        ctx.rounding = ROUND_DOWN
        fee_rate, fee_cap_ratio = resolve_fee_schedule(
            snapshot.exchange, params.fee_rate, params.fee_cap_ratio
        )
        settlement_type, settle_currency, quote_currency, settlement_notice = (
            _resolve_settlement_meta(snapshot)
        )

        groups: dict[int, list[Quote]] = defaultdict(list)
        for q in snapshot.quotes:
            if q.instrument.expiry_ms > now_ms:
                groups[q.instrument.expiry_ms].append(q)

        spot = snapshot.index_price
        terms, anchor = _term_structure(groups, spot, now_ms)
        rows = [
            _contract(
                q,
                terms[expiry],
                spot,
                params,
                fee_rate=fee_rate,
                fee_cap_ratio=fee_cap_ratio,
                now_ms=now_ms,
            )
            for expiry, chain in groups.items()
            for q in chain
            if q.instrument.side == "CALL"
        ]
        violations = {r.symbol: _violations(r, params) for r in rows}
        for r in rows:
            r.meets_filter = (
                not violations[r.symbol]
                and r.abs_delta is not None
                and params.min_abs_delta <= r.abs_delta <= params.max_abs_delta
            )
        _score(rows, [r for r in rows if not violations[r.symbol]], params)
        rows.sort(key=lambda r: (not r.meets_filter, -r.score, r.expiry_ms, -r.strike))

        return SellCallScanResponse(
            exchange=snapshot.exchange,
            underlying=snapshot.underlying,
            as_of_ms=snapshot.as_of_ms,
            index_time_ms=snapshot.index_time_ms,
            index_price=spot,
            stale=stale,
            partial_warnings=list(snapshot.partial_warnings),
            settlement_type=settlement_type,
            settle_currency=settle_currency,
            quote_currency=quote_currency,
            settlement_notice=settlement_notice,
            fee_rate_used=fee_rate,
            fee_cap_ratio_used=fee_cap_ratio,
            anchor_30d_atm_iv=anchor,
            term_structure=list(terms.values()),
            price_basis=params.price_basis,
            holding_qty=params.holding_qty,
            target_sell_price=params.target_sell_price,
            cost_basis_price=params.cost_basis_price,
            contracts=rows,
            recommendations=_recommend(rows, violations, params),
            matrix=_matrix(rows, terms, spot),
        )
