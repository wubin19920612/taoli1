"""无 I/O 的现金担保收益、波动率、筛选和组合计算。"""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, Decimal, localcontext
from math import log1p
from statistics import fmean

from app.models.options_put import (
    ChainSnapshot,
    ExpiryMetrics,
    MatrixCell,
    OptionsPutScanResponse,
    PutContract,
    PyramidLayer,
    PyramidPlan,
    Quote,
    Recommendation,
    ScanParams,
    StrikeMatrix,
)

D = Decimal
DAY = 86_400_000
PROFILES = {
    "conservative": (0.12, 0.20, (25, 35, 15, 15, 10)),
    "balanced": (0.20, 0.28, (30, 25, 20, 15, 10)),
    "aggressive": (0.28, 0.38, (40, 15, 20, 15, 10)),
}


def _interpolate(points, target):
    """按横坐标就近夹取两侧；仅一侧有数据时取最近值。"""
    if not points:
        return None
    xs = sorted(points)
    pos = bisect_left(xs, target)
    if pos == 0 or pos == len(xs) or xs[pos] == target:
        return fmean(points[xs[min(pos, len(xs) - 1)]])
    lo, hi = xs[pos - 1], xs[pos]
    left, right = fmean(points[lo]), fmean(points[hi])
    return left + (right - left) * float((target - lo) / (hi - lo))


def _term_structure(groups, spot, now_ms):
    terms = {}
    for expiry, chain in sorted(groups.items()):
        day = datetime.fromtimestamp(expiry / 1000, UTC).date()
        kind = "daily"
        if day.weekday() == 4:
            kind = "weekly"
            if (day + timedelta(days=7)).month != day.month:
                kind = "quarterly" if day.month % 3 == 0 else "monthly"
        strikes, deltas = defaultdict(list), defaultdict(list)
        for q in chain:
            if q.mark_iv is None or not 0.001 < q.mark_iv <= 5:
                continue
            strikes[q.instrument.strike].append(q.mark_iv)
            if q.instrument.side == "PUT" and q.delta is not None and -1 <= q.delta <= 0:
                deltas[abs(q.delta)].append(q.mark_iv)
        terms[expiry] = ExpiryMetrics(
            expiry_date=day.isoformat(),
            expiry_ms=expiry,
            expiry_type=kind,
            is_major_expiry=kind != "daily",
            dte_days=(expiry - now_ms) / DAY,
            atm_iv=_interpolate(strikes, spot),
            put_25d_iv=_interpolate(deltas, 0.25),
        )
    valid = [t for t in terms.values() if t.atm_iv is not None]
    preferred = [t for t in valid if t.is_major_expiry and 20 <= t.dte_days <= 60]
    anchor = min(preferred or valid, key=lambda t: abs(t.dte_days - 30), default=None)
    for t in valid:
        diff = D(str(t.atm_iv)) - D(str(anchor.atm_iv))
        # 插值后的 IV 带有机器尾差，阈值比较统一按银行家舍入到 12 位小数。
        diff = diff.quantize(D("0.000000000001"), rounding=ROUND_HALF_EVEN)
        t.term_spread_vs_30d = float(diff)
        t.structure_signal = (
            "backwardation" if diff >= D("0.03") else "contango" if diff <= D("-0.03") else "flat"
        )
    return terms, anchor.atm_iv if anchor else None


def _quantity(budget, margin, step, minimum, maximum):
    steps = min(budget // (margin * step), maximum // step)
    qty = steps * step
    return qty if qty >= minimum else D(0)


def _contract(q: Quote, t: ExpiryMetrics, spot: Decimal, p: ScanParams, now_ms: int):
    i = q.instrument
    k, u, bid, ask, mark = i.strike, i.unit, q.bid, q.ask, q.mark
    days = D(i.expiry_ms - now_ms) / DAY
    mid = (bid + ask) / 2 if bid and ask and ask >= bid else None
    price = {"bid": bid, "mid": mid, "mark": mark}[p.price_basis]
    spread = (ask - bid) / ask * 100 if ask and bid else None
    refs = [n for n in (mid, mark) if n is not None]
    limit = max(bid or 0, min(refs)) if refs else bid
    suggested_limit = limit // i.tick_size * i.tick_size if limit else None
    if suggested_limit is not None and suggested_limit <= 0:
        suggested_limit = None
    margin = k * u
    qty = _quantity(p.capital_usdt, margin, i.step_size, i.min_qty, i.max_qty)
    atm = t.atm_iv
    row = PutContract(
        symbol=i.symbol,
        expiry_date=t.expiry_date,
        expiry_ms=i.expiry_ms,
        dte_days=float(days),
        expiry_type=t.expiry_type,
        is_major_expiry=t.is_major_expiry,
        strike=k,
        unit=u,
        step_size=i.step_size,
        min_qty=i.min_qty,
        max_qty=i.max_qty,
        tick_size=i.tick_size,
        bid=bid,
        ask=ask,
        last=q.last,
        mid=mid,
        mark=mark,
        premium=price,
        spread_pct=spread,
        bid_vs_mark_pct=(bid - mark) / mark * 100 if bid and mark else None,
        suggested_limit_price=suggested_limit,
        otm_pct=(spot - k) / spot * 100,
        collateral_per_contract=margin,
        sell_qty=qty,
        collateral_used_usdt=margin * qty,
        idle_usdt=p.capital_usdt - margin * qty,
        mark_iv=q.mark_iv,
        bid_iv=q.bid_iv,
        ask_iv=q.ask_iv,
        atm_iv=atm,
        skew_abs=q.mark_iv - atm if q.mark_iv and atm else None,
        bid_skew_abs=q.bid_iv - atm if q.bid_iv and atm else None,
        skew_ratio=q.mark_iv / atm if q.mark_iv and atm else None,
        term_spread_vs_30d=t.term_spread_vs_30d,
        delta=q.delta,
        abs_delta=abs(q.delta) if q.delta is not None and -1 <= q.delta <= 0 else None,
        theta=q.theta,
        gamma=q.gamma,
        vega=q.vega,
        volume=q.volume,
        amount=q.amount,
        trade_count=q.trade_count,
        open_interest=q.open_interest,
        open_interest_usd=q.open_interest_usd,
        meets_target_price=p.target_buy_price is None,
    )
    if price:
        gross = price * u
        cap, nominal = p.fee_cap_ratio * gross, p.fee_rate * spot * u
        fee = min(cap, nominal)
        net = gross - fee
        row.fee_per_contract = fee
        row.fee_cap_applied = nominal > cap
        row.fee_drag_pct = fee / gross * 100
        row.net_premium_per_contract = net
        row.gross_period_roi_pct = price / k * 100
        row.net_period_roi_pct = net / margin * 100
        row.gross_apr_pct = row.gross_period_roi_pct * 365 / days
        row.net_apr_pct = row.net_period_roi_pct * 365 / days
        row.daily_yield_per_contract = net / days
        row.total_net_premium_usdt = net * qty
        row.capital_daily_yield_usdt = net * qty / days
        row.gross_breakeven = k - price
        row.net_breakeven = k - net / u
        row.safety_cushion_pct = (spot - row.net_breakeven) / spot * 100
        row.meets_target_price = (
            p.target_buy_price is None or row.net_breakeven <= p.target_buy_price
        )
    if not bid:
        row.flags.append("NO_BID")
    if days < D("0.25"):
        row.flags.append("NEAR_EXPIRY")
    if spread is not None and spread < 0:
        row.flags.append("CROSSED_BOOK")
    return row


def _violations(r, p):
    """三档共用硬约束；用户的主表 Delta 范围由调用者单独应用。"""
    return [
        reason
        for failed, reason in (
            (bool(r.flags), "行情无效或临近到期"),
            (not p.min_dte_days <= r.dte_days <= p.max_dte_days, "剩余天数"),
            (p.only_major_expiries and not r.is_major_expiry, "非主力到期日"),
            (p.otm_only and r.otm_pct <= 0, "非虚值"),
            (r.spread_pct is None or r.spread_pct > p.max_spread_pct, "点差"),
            (r.premium is None or r.premium * r.unit < p.min_premium_usdt, "权利金"),
            (not r.meets_target_price, "目标接货价"),
            (r.sell_qty == 0, "资金不足"),
            (r.abs_delta is None, "无有效 Delta"),
        )
        if failed
    ]


def _clip(x):
    return min(100.0, max(0.0, x))


def _percentile(values, value):
    if not values:
        return 0
    return 50 * (bisect_left(values, value) + bisect_right(values, value)) / len(values)


def _safety(r, center, target):
    cushion = _clip(20 + float(r.safety_cushion_pct or 0) * 4)
    fit = _clip(100 - abs((r.abs_delta if r.abs_delta is not None else 1) - center) * 400)
    base = 0.6 * cushion + 0.4 * fit
    if target and r.meets_target_price and r.net_breakeven is not None:
        base += _clip(100 - float((target - r.net_breakeven) / target) * 500) / 10
    return _clip(base)


def _weighted(parts, weights):
    return round(
        sum(
            parts[k] * w
            for k, w in zip(("yield", "safety", "vol", "liquidity", "expiry"), weights, strict=True)
        )
        / 100,
        4,
    )


def _per_10k(r):
    qty = _quantity(D(10000), r.collateral_per_contract, r.step_size, r.min_qty, r.max_qty)
    return (r.daily_yield_per_contract or D(0)) * qty


def _score(rows, candidates, p):
    aprs = sorted(r.net_apr_pct for r in candidates)
    daily = sorted(_per_10k(r) for r in candidates)
    for r in rows:
        if r.net_apr_pct is None:
            continue
        y = 0.6 * _clip(float(r.net_apr_pct) / 45 * 100) + 0.2 * (
            _percentile(aprs, r.net_apr_pct) + _percentile(daily, _per_10k(r))
        )
        activity = log1p(max(0, r.volume or 0)) + log1p(max(0, r.open_interest or 0))
        spread = float(r.spread_pct) if r.spread_pct is not None else 100
        liquidity = (
            0.7 * _clip(100 - 12 * spread)
            + 0.3 * _clip(activity * 8)
            + min(10, float(r.bid_vs_mark_pct or 0))
            - float(r.fee_drag_pct or 0)
        )
        expiry = {"weekly": 92, "daily": 65, "monthly": 100, "quarterly": 100}[r.expiry_type]
        distance = max(7 - r.dte_days, r.dte_days - 21, 0)
        r.score_components = {
            "yield": y * (0.85 + 0.15 * min(1, r.dte_days / 3)),
            "safety": _safety(r, 0.24, p.target_buy_price),
            "vol": _clip(50 + (r.skew_abs or 0) * 350 + max(0, r.term_spread_vs_30d or 0) * 250),
            "liquidity": _clip(liquidity),
            "expiry": _clip(expiry - min(30, distance)),
        }
        r.score = _weighted(r.score_components, PROFILES["balanced"][2])


def _profile_score(r, center, weights, target):
    parts = {**r.score_components, "safety": _safety(r, center, target)}
    return r.model_copy(update={"score_components": parts, "score": _weighted(parts, weights)})


def _recommend(rows, violations, p):
    result = {}
    basic = [
        r
        for r in rows
        if not r.flags
        and r.bid
        and r.premium
        and r.sell_qty
        and r.abs_delta is not None
        and r.spread_pct is not None
    ]
    for name, (lo, hi, weights) in PROFILES.items():
        center = (lo + hi) / 2
        eligible = [r for r in basic if not violations[r.symbol] and lo <= r.abs_delta <= hi]

        if eligible:
            best = max(
                (_profile_score(r, center, weights, p.target_buy_price) for r in eligible),
                key=lambda r: (r.score, -abs(r.abs_delta - center)),
            )
            result[name] = Recommendation(contract=best, note="满足该档全部筛选条件")
            continue
        near = min(
            basic,
            key=lambda r: (
                len(violations[r.symbol]),
                max(lo - r.abs_delta, r.abs_delta - hi, 0),
                abs(r.abs_delta - center),
                -r.score,
            ),
            default=None,
        )
        reasons = list(violations[near.symbol]) if near else []
        if near and not lo <= near.abs_delta <= hi:
            reasons.append("档位 Delta")
        result[name] = Recommendation(
            fallback_contract=_profile_score(near, center, weights, p.target_buy_price)
            if near
            else None,
            note="仅供对照，未满足：" + "、".join(reasons)
            if near
            else "无有效买盘且可担保的候选合约",
        )
    return result


def _strike_key(n):
    return format(n.normalize(), "f")


def _matrix(rows, terms, spot):
    hits = {r.strike for r in rows if r.meets_filter}
    keys = {r.strike for r in rows}
    # 命中优先，同组按距离现价排序；最终展示始终从高到低。
    selected = sorted(
        keys,
        key=lambda k: (
            k not in hits,
            not spot * D("0.65") <= k <= spot,
            abs(spot - k),
            -k,
        ),
    )[:24]
    selected.sort(reverse=True)
    keep = set(selected)
    cells = {
        f"{r.expiry_date}|{_strike_key(r.strike)}": MatrixCell.model_validate(
            r, from_attributes=True
        )
        for r in rows
        if r.strike in keep
    }
    return StrikeMatrix(
        expiries=[t.expiry_date for t in terms.values()],
        strikes=[_strike_key(k) for k in selected],
        cells=cells,
    )


def _ladder(rows, weights, p):
    plan = PyramidPlan(mode=p.pyramid_mode, idle_usdt=p.capital_usdt)
    pool = [r for r in rows if r.meets_filter and r.sell_qty]
    if p.pyramid_mode == "same_expiry":
        groups = defaultdict(list)
        for r in pool:
            if r.is_major_expiry:
                groups[r.expiry_ms].append(r)
        if not groups and pool:
            for r in pool:
                groups[r.expiry_ms].append(r)
            plan.notes.append("候选池无主力到期日，同到期日阶梯已回退至日度到期日")
        pool = max(
            groups.values(),
            key=lambda g: (
                len({r.strike for r in g}) >= 2,
                fmean(r.score for r in g),
                -g[0].expiry_ms,
            ),
            default=[],
        )
    ladder = []
    while pool and len(ladder) < len(weights):
        if p.pyramid_mode == "staggered_expiry":
            earliest = min(r.expiry_ms for r in pool)
            choices = [r for r in pool if r.expiry_ms == earliest]
        else:
            choices = pool
        if ladder:
            prev = ladder[-1].strike
            within = [r for r in choices if D("0.92") * prev <= r.strike <= D("0.97") * prev]
            best = max(within or choices, key=lambda r: (r.strike, r.score))
        elif p.target_buy_price:
            best = min(choices, key=lambda r: (abs(r.net_breakeven - p.target_buy_price), -r.score))
        else:
            best = max(choices, key=lambda r: (r.strike, r.score))
        ladder.append(best)
        pool = [
            r
            for r in pool
            if r.strike < best.strike
            and (p.pyramid_mode == "same_expiry" or r.expiry_ms > best.expiry_ms)
        ]
    if len(ladder) < len(weights):
        plan.notes.append("符合条件的到期日或不同行权价不足，已缩减层数")
    allocation = list(zip(ladder, weights[: len(ladder)], strict=True))
    while allocation:
        total = sum(w for _, w in allocation)
        layers = []
        for pos, (r, w) in enumerate(allocation):
            # 直接在加权分子上取整，避免循环小数预算在整步边界误差一档。
            margin = r.collateral_per_contract
            n = (p.capital_usdt * w) // (total * margin * r.step_size)
            qty = min(n, r.max_qty // r.step_size) * r.step_size
            if qty < r.min_qty:
                plan.notes.append(f"{r.symbol} 预算不足最小张数，移除该层并重分配")
                allocation.pop(pos)
                break
            layers.append(
                PyramidLayer(
                    symbol=r.symbol,
                    expiry_date=r.expiry_date,
                    strike=r.strike,
                    unit=r.unit,
                    sell_qty=qty,
                    budget_usdt=p.capital_usdt * w / total,
                    collateral_used_usdt=qty * margin,
                    total_net_premium_usdt=qty * r.net_premium_per_contract,
                    capital_daily_yield_usdt=qty * r.daily_yield_per_contract,
                )
            )
        else:
            plan.layers = layers
            break
    plan.collateral_used_usdt = sum((x.collateral_used_usdt for x in plan.layers), D(0))
    plan.idle_usdt -= plan.collateral_used_usdt
    plan.total_net_premium_usdt = sum((x.total_net_premium_usdt for x in plan.layers), D(0))
    plan.capital_daily_yield_usdt = sum((x.capital_daily_yield_usdt for x in plan.layers), D(0))
    return plan


def build_scan(snapshot: ChainSnapshot, params: ScanParams, *, now_ms: int, stale: bool = False):
    """每次按请求重算；同一快照可服务多个预算和定价口径。"""
    with localcontext() as ctx:
        ctx.prec = 128
        ctx.rounding = ROUND_DOWN
        groups = defaultdict(list)
        for q in snapshot.quotes:
            if q.instrument.expiry_ms > now_ms:
                groups[q.instrument.expiry_ms].append(q)
        spot = snapshot.index_price
        terms, anchor = _term_structure(groups, spot, now_ms)
        rows = [
            _contract(q, terms[expiry], spot, params, now_ms)
            for expiry, chain in groups.items()
            for q in chain
            if q.instrument.side == "PUT"
        ]
        violations = {r.symbol: _violations(r, params) for r in rows}
        for r in rows:
            r.meets_filter = (
                not violations[r.symbol]
                and params.min_abs_delta <= r.abs_delta <= params.max_abs_delta
            )
        _score(rows, [r for r in rows if not violations[r.symbol]], params)
        rows.sort(key=lambda r: (not r.meets_filter, -r.score, r.expiry_ms, -r.strike))
        pyramid = None
        if params.pyramid_enabled:
            pyramid = _ladder(rows, [D(w) for w in params.pyramid_weights.split(",")], params)
        return OptionsPutScanResponse(
            exchange=snapshot.exchange,
            underlying=snapshot.underlying,
            index_price=spot,
            as_of_ms=snapshot.as_of_ms,
            index_time_ms=snapshot.index_time_ms,
            stale=stale,
            partial_warnings=list(snapshot.partial_warnings),
            price_basis=params.price_basis,
            contracts=rows,
            term_structure=list(terms.values()),
            anchor_30d_atm_iv=anchor,
            recommendations=_recommend(rows, violations, params),
            matrix=_matrix(rows, terms, spot),
            pyramid=pyramid,
        )
