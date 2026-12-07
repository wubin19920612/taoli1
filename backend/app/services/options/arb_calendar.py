"""无 I/O 的日历倒挂扫描与近月到期情景估值引擎（128 位 Decimal）。"""

import heapq
from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal, localcontext
from math import isfinite
from typing import Literal

from app.models.options_arb import (
    CalendarArbCandidate,
    CalendarArbParams,
    CalendarArbResponse,
    CalendarArbSummary,
    Side,
)
from app.models.options_put import ChainSnapshot, Quote
from app.services.options.common import (
    EXCHANGE_FEE_DEFAULTS,
    bs_option_price,
    calc_open_fee,
    classify_expiry,
    resolve_fee_schedule,
)

D = Decimal
DAY_MS = 86_400_000
MAX_AGE_MS = 30_000
TOP_LIMIT = 40
SCAN_SEGMENTS = 24
BISECT_STEPS = 24
LEFT_BOUND_RATIO = 0.25
RIGHT_BOUND_RATIO = 2.5
MIN_STRESS_IV = 0.01
PNL_TOL = 1e-9
INVERSE_USD_MAX_DEVIATION = D("0.05")

BreakevenSearchState = Literal["root", "no_crossing", "eval_error"]


class _CalendarHeapItem:
    """最小堆包装器：弹出排序键最差的候选项以流式保留 Top N。"""

    __slots__ = ("candidate", "sort_key")

    def __init__(
        self,
        sort_key: tuple[bool, float, bool, float, str, str],
        candidate: CalendarArbCandidate,
    ) -> None:
        self.sort_key = sort_key
        self.candidate = candidate

    def __lt__(self, other: "_CalendarHeapItem") -> bool:
        return self.sort_key > other.sort_key


def _positive(value: Decimal | None) -> Decimal | None:
    return (
        value
        if isinstance(value, Decimal) and value.is_finite() and value > 0
        else None
    )


def _valid_iv(value: float | None) -> float | None:
    return value if value is not None and isfinite(value) and 0.001 < value <= 5.0 else None


def _valid_greek_diff(far_val: float | None, near_val: float | None) -> float | None:
    if far_val is None or near_val is None:
        return None
    if not (isfinite(far_val) and isfinite(near_val)):
        return None
    diff = far_val - near_val
    return diff if isfinite(diff) else None


def _spread_pct(bid: Decimal | None, ask: Decimal | None) -> Decimal | None:
    if bid is None or ask is None or bid <= 0 or ask <= 0 or bid > ask:
        return None
    return (ask - bid) / ask * D(100)


def _mid_spread_pct(bid: Decimal | None, ask: Decimal | None) -> Decimal | None:
    if bid is None or ask is None or bid <= 0 or ask <= 0 or bid > ask:
        return None
    mid = (ask + bid) / D(2)
    if mid <= 0:
        return None
    return (ask - bid) / mid * D(100)


def _float_to_exact_decimal(value: float | None) -> Decimal | None:
    if value is None or not isfinite(value):
        return None
    dec = D(str(value))
    return dec if dec.is_finite() else None


def _is_valid_instrument_identity(
    quote: Quote,
    *,
    expected_exchange: str,
    expected_underlying: str,
) -> bool:
    """逐腿校验合约 symbol 归属标的与计价/结算币一致性。"""
    inst = quote.instrument
    if inst.side not in ("CALL", "PUT"):
        return False
    if not isinstance(inst.symbol, str) or not inst.symbol.strip():
        return False
    symbol = inst.symbol.strip().upper()
    und = expected_underlying
    if expected_exchange == "binance":
        if not symbol.startswith(f"{und}-") or symbol.startswith((f"{und}-USD-", f"{und}-USDT-")):
            return False
    elif expected_exchange == "okx":
        if not symbol.startswith((f"{und}-USD-", f"{und}-USDT-")):
            return False
    else:
        if not symbol.startswith(f"{und}-"):
            return False

    settle_ccy = inst.settle_currency.strip().upper() if isinstance(inst.settle_currency, str) else ""
    quote_ccy = inst.quote_currency.strip().upper() if isinstance(inst.quote_currency, str) else ""
    if inst.settlement_type == "linear":
        return settle_ccy in ("USDT", "USD") and quote_ccy in ("USDT", "USD")
    if inst.settlement_type == "inverse":
        return settle_ccy == und and quote_ccy in (und, "USD")
    return False


def _resolve_quote_prices(
    quote: Quote,
    *,
    spot: Decimal,
    max_spread_pct: Decimal,
) -> tuple[Decimal, Decimal, Decimal, Decimal | None, Decimal | None] | None:
    """统一校验单腿盘口与点差：反向合约以原币盘口校验并统一按 spot 折算 USD。"""
    if quote.instrument.settlement_type == "inverse":
        native_bid = _positive(quote.native_bid)
        native_ask = _positive(quote.native_ask)
        if native_bid is None or native_ask is None or native_bid > native_ask:
            return None
        spread_pct = _mid_spread_pct(native_bid, native_ask)
        if spread_pct is None or not (D(0) <= spread_pct <= max_spread_pct):
            return None
        bid_usd = _positive(native_bid * spot)
        ask_usd = _positive(native_ask * spot)
        if bid_usd is None or ask_usd is None:
            return None
        raw_bid: Decimal | None = None
        if quote.bid is not None:
            raw_bid = _positive(quote.bid)
            if raw_bid is None or abs(raw_bid - bid_usd) / bid_usd > INVERSE_USD_MAX_DEVIATION:
                return None
        raw_ask: Decimal | None = None
        if quote.ask is not None:
            raw_ask = _positive(quote.ask)
            if raw_ask is None or abs(raw_ask - ask_usd) / ask_usd > INVERSE_USD_MAX_DEVIATION:
                return None
        if raw_bid is not None and raw_ask is not None and raw_bid > raw_ask:
            return None
        return bid_usd, ask_usd, spread_pct, native_bid, native_ask

    bid_usd = _positive(quote.bid)
    ask_usd = _positive(quote.ask)
    if bid_usd is None or ask_usd is None or bid_usd > ask_usd:
        return None
    spread_pct = _spread_pct(bid_usd, ask_usd)
    if spread_pct is None or not (D(0) <= spread_pct <= max_spread_pct):
        return None
    return bid_usd, ask_usd, spread_pct, None, None


def _dedup(items: Iterable[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _intrinsic(side: Side, spot_price: float, strike: float) -> float:
    return max(0.0, spot_price - strike) if side == "CALL" else max(0.0, strike - spot_price)


def _t1_pnl(
    *,
    side: Side,
    spot_price: float,
    strike: float,
    t_rem_years: float,
    sigma: float,
    unit_f: float,
    net_debit_f: float,
) -> float | None:
    """近月到期日 T1 的单张日历理论损益（严格扣除近月短腿到期内在价值）。"""
    far_price = bs_option_price(side, spot_price, strike, t_rem_years, sigma)
    if far_price is None or not isfinite(far_price):
        return None
    near_intrinsic = _intrinsic(side, spot_price, strike)
    pnl = (far_price - near_intrinsic) * unit_f - net_debit_f
    return pnl if isfinite(pnl) else None


def _find_breakeven_left(
    *,
    side: Side,
    strike: float,
    t_rem_years: float,
    sigma: float,
    unit_f: float,
    net_debit_f: float,
) -> tuple[float | None, BreakevenSearchState]:
    """在 [0.25*K, K] 分 24 段从 K 向左扫描首个变号区间并二分至 1e-4*K 精度。"""
    low_bound = LEFT_BOUND_RATIO * strike
    step = (strike - low_bound) / SCAN_SEGMENTS
    tol = 1e-4 * strike

    hi_x = strike
    hi_val = _t1_pnl(
        side=side,
        spot_price=hi_x,
        strike=strike,
        t_rem_years=t_rem_years,
        sigma=sigma,
        unit_f=unit_f,
        net_debit_f=net_debit_f,
    )
    if hi_val is None:
        return None, "eval_error"
    if hi_val <= PNL_TOL:
        return None, "no_crossing"

    bracket: tuple[float, float] | None = None
    zero_hit: float | None = None
    for idx in range(SCAN_SEGMENTS - 1, -1, -1):
        lo_x = low_bound + step * idx
        lo_val = _t1_pnl(
            side=side,
            spot_price=lo_x,
            strike=strike,
            t_rem_years=t_rem_years,
            sigma=sigma,
            unit_f=unit_f,
            net_debit_f=net_debit_f,
        )
        if lo_val is None:
            return None, "eval_error"
        if lo_val < -PNL_TOL:
            if zero_hit is not None:
                return (zero_hit, "root") if isfinite(zero_hit) else (None, "eval_error")
            bracket = (lo_x, hi_x)
            break
        if abs(lo_val) <= PNL_TOL:
            if zero_hit is None:
                zero_hit = lo_x
            continue
        hi_x = lo_x

    if bracket is None:
        return None, "no_crossing"

    lo, hi = bracket
    for _ in range(BISECT_STEPS):
        mid = (lo + hi) * 0.5
        mid_val = _t1_pnl(
            side=side,
            spot_price=mid,
            strike=strike,
            t_rem_years=t_rem_years,
            sigma=sigma,
            unit_f=unit_f,
            net_debit_f=net_debit_f,
        )
        if mid_val is None:
            return None, "eval_error"
        if mid_val > 0.0:
            hi = mid
        else:
            lo = mid
        if hi - lo <= tol:
            break
    root = (lo + hi) * 0.5
    return (root, "root") if isfinite(root) else (None, "eval_error")


def _find_breakeven_right(
    *,
    side: Side,
    strike: float,
    t_rem_years: float,
    sigma: float,
    unit_f: float,
    net_debit_f: float,
) -> tuple[float | None, BreakevenSearchState]:
    """在 [K, 2.5*K] 分 24 段从 K 向右扫描首个变号区间并二分至 1e-4*K 精度。"""
    high_bound = RIGHT_BOUND_RATIO * strike
    step = (high_bound - strike) / SCAN_SEGMENTS
    tol = 1e-4 * strike

    lo_x = strike
    lo_val = _t1_pnl(
        side=side,
        spot_price=lo_x,
        strike=strike,
        t_rem_years=t_rem_years,
        sigma=sigma,
        unit_f=unit_f,
        net_debit_f=net_debit_f,
    )
    if lo_val is None:
        return None, "eval_error"
    if lo_val <= PNL_TOL:
        return None, "no_crossing"

    bracket: tuple[float, float] | None = None
    zero_hit: float | None = None
    for idx in range(1, SCAN_SEGMENTS + 1):
        hi_x = strike + step * idx
        hi_val = _t1_pnl(
            side=side,
            spot_price=hi_x,
            strike=strike,
            t_rem_years=t_rem_years,
            sigma=sigma,
            unit_f=unit_f,
            net_debit_f=net_debit_f,
        )
        if hi_val is None:
            return None, "eval_error"
        if hi_val < -PNL_TOL:
            if zero_hit is not None:
                return (zero_hit, "root") if isfinite(zero_hit) else (None, "eval_error")
            bracket = (lo_x, hi_x)
            break
        if abs(hi_val) <= PNL_TOL:
            if zero_hit is None:
                zero_hit = hi_x
            continue
        lo_x = hi_x

    if bracket is None:
        return None, "no_crossing"

    lo, hi = bracket
    for _ in range(BISECT_STEPS):
        mid = (lo + hi) * 0.5
        mid_val = _t1_pnl(
            side=side,
            spot_price=mid,
            strike=strike,
            t_rem_years=t_rem_years,
            sigma=sigma,
            unit_f=unit_f,
            net_debit_f=net_debit_f,
        )
        if mid_val is None:
            return None, "eval_error"
        if mid_val > 0.0:
            lo = mid
        else:
            hi = mid
        if hi - lo <= tol:
            break
    root = (lo + hi) * 0.5
    return (root, "root") if isfinite(root) else (None, "eval_error")


def _evaluate_freshness(
    *, snapshot: ChainSnapshot, now_ms: int, stale: bool
) -> tuple[bool, str | None]:
    reasons: list[str] = []
    if stale:
        reasons.append("期权链快照来自陈旧降级缓存")
    age_ms = now_ms - snapshot.as_of_ms
    if age_ms > MAX_AGE_MS:
        reasons.append(f"期权链快照已滞后 {age_ms / 1000:.1f} 秒（上限 30 秒）")
    elif age_ms < 0:
        reasons.append(f"期权链快照时间戳超前当前时间 {-age_ms / 1000:.1f} 秒")
    if reasons:
        return False, "；".join(reasons)
    return True, None


def _dedup_active_quotes(
    snapshot: ChainSnapshot,
    *,
    expected_exchange: str,
    expected_underlying: str,
    now_ms: int,
    warnings: list[str],
) -> list[Quote]:
    """建键前校验规格与身份，按唯一键 (expiry_ms, strike, side) 消歧未到期合约。"""
    indexed: dict[tuple[int, Decimal, Side], Quote] = {}
    duplicated: set[tuple[int, Decimal, Side]] = set()
    dup_samples: list[str] = []
    invalid_spec_count = 0
    invalid_identity_count = 0
    invalid_identity_samples: list[str] = []

    for quote in snapshot.quotes:
        inst = quote.instrument
        if isinstance(inst.expiry_ms, bool) or not isinstance(inst.expiry_ms, int):
            invalid_spec_count += 1
            continue
        if inst.expiry_ms <= now_ms:
            continue
        if _positive(inst.strike) is None or _positive(inst.unit) is None:
            invalid_spec_count += 1
            continue
        if not _is_valid_instrument_identity(
            quote,
            expected_exchange=expected_exchange,
            expected_underlying=expected_underlying,
        ):
            invalid_identity_count += 1
            if len(invalid_identity_samples) < 3 and isinstance(inst.symbol, str):
                invalid_identity_samples.append(inst.symbol)
            continue

        key = (inst.expiry_ms, inst.strike, inst.side)
        if key in duplicated:
            continue
        if key in indexed:
            duplicated.add(key)
            del indexed[key]
            if len(dup_samples) < 3:
                dup_samples.append(inst.symbol)
            continue
        indexed[key] = quote

    label = snapshot.exchange.upper()
    if invalid_spec_count:
        warnings.append(f"{label} 期权链存在 {invalid_spec_count} 个执行价或合约单位无效的合约，已跳过")
    if invalid_identity_count:
        sample_text = "、".join(invalid_identity_samples)
        suffix = f"（如 {sample_text}）" if sample_text else ""
        warnings.append(
            f"{label} 期权链存在 {invalid_identity_count} 个标的或结算币身份不匹配的合约{suffix}，已跳过"
        )
    if duplicated:
        sample_text = "、".join(dup_samples)
        warnings.append(
            f"{label} 期权链存在 {len(duplicated)} 个重复合约键"
            f"（如 {sample_text}），已跳过对应日历配对"
        )
    return list(indexed.values())


def _calc_score(
    *,
    entry_credit: bool,
    iv_spread_pts: float | None,
    pnl_down5: Decimal | None,
    width_pct: Decimal | None,
    near_spread_pct: Decimal,
    far_spread_pct: Decimal,
) -> float:
    iv_val = iv_spread_pts if iv_spread_pts is not None and isfinite(iv_spread_pts) else 0.0
    iv_term = max(-20.0, min(45.0, iv_val * 250.0))
    credit_bonus = 20.0 if entry_credit else 0.0
    stress_bonus = 10.0 if pnl_down5 is not None and pnl_down5 > 0 else 0.0
    width_f = float(width_pct) if width_pct is not None else 0.0
    width_bonus = min(15.0, max(0.0, width_f) * 0.75) if isfinite(width_f) else 0.0
    spread_f = float(near_spread_pct + far_spread_pct)
    spread_penalty = min(20.0, max(0.0, spread_f * 0.6)) if isfinite(spread_f) else 20.0
    raw_score = 25.0 + iv_term + credit_bonus + stress_bonus + width_bonus - spread_penalty
    if not isfinite(raw_score):
        return 0.0
    return round(max(0.0, min(100.0, raw_score)), 2)


def _candidate_sort_key(
    candidate: CalendarArbCandidate,
) -> tuple[bool, float, bool, float, str, str]:
    return (
        not candidate.entry_credit,
        -candidate.score,
        candidate.iv_spread_pts is None,
        -(candidate.iv_spread_pts if candidate.iv_spread_pts is not None else 0.0),
        candidate.near_symbol,
        candidate.far_symbol,
    )


def _push_top(heap: list[_CalendarHeapItem], candidate: CalendarArbCandidate) -> None:
    item = _CalendarHeapItem(_candidate_sort_key(candidate), candidate)
    if len(heap) < TOP_LIMIT:
        heapq.heappush(heap, item)
    elif item.sort_key < heap[0].sort_key:
        heapq.heapreplace(heap, item)


def build_calendar_arb(
    *,
    snapshot: ChainSnapshot,
    params: CalendarArbParams,
    now_ms: int,
    stale: bool = False,
    extra_warnings: Iterable[str] = (),
) -> CalendarArbResponse:
    """按同所同 (strike, side) 扫描日历倒挂机会并输出 T1 情景估值与盈亏平衡区间。"""
    with localcontext() as ctx:
        ctx.prec = 128

        expected_exchange = params.exchange.strip().lower()
        expected_underlying = params.underlying.strip().upper()
        warnings: list[str] = list(extra_warnings)
        warnings.extend(snapshot.partial_warnings)

        identity_errors: list[str] = []
        if (
            snapshot.exchange.strip().lower() != expected_exchange
            or snapshot.underlying.strip().upper() != expected_underlying
        ):
            identity_errors.append(
                f"期权链快照身份不匹配（收到 {snapshot.exchange}/{snapshot.underlying}，"
                f"期望 {expected_exchange}/{expected_underlying}）"
            )
        if expected_exchange not in EXCHANGE_FEE_DEFAULTS:
            identity_errors.append(f"不支持的交易所：{expected_exchange}")

        spot = _positive(snapshot.index_price)
        if spot is None:
            identity_errors.append("期权链现货指数无效")

        if identity_errors:
            reason = "；".join(identity_errors)
            warnings.extend(identity_errors)
            return CalendarArbResponse(
                exchange=expected_exchange,
                underlying=expected_underlying,
                as_of_ms=snapshot.as_of_ms,
                index_price=spot if spot is not None else D(0),
                stale=stale,
                partial_warnings=_dedup(warnings),
                summary=CalendarArbSummary(
                    as_of_ms=snapshot.as_of_ms,
                    freshness_ok=False,
                    freshness_reason=reason,
                ),
                opportunities=[],
            )

        assert spot is not None
        freshness_ok, freshness_reason = _evaluate_freshness(
            snapshot=snapshot,
            now_ms=now_ms,
            stale=stale,
        )
        if not freshness_ok and freshness_reason:
            warnings.append(f"日历扫描新鲜度校验未通过：{freshness_reason}")

        fee_rate, fee_cap = resolve_fee_schedule(
            expected_exchange,
            params.fee_rate,
            params.fee_cap_ratio,
        )

        active_quotes = _dedup_active_quotes(
            snapshot,
            expected_exchange=expected_exchange,
            expected_underlying=expected_underlying,
            now_ms=now_ms,
            warnings=warnings,
        )
        near_min_ms = D(str(params.near_min_dte_days)) * D(DAY_MS)
        near_max_ms = D(str(params.near_max_dte_days)) * D(DAY_MS)
        far_min_ms = D(str(params.far_min_dte_days)) * D(DAY_MS)
        far_max_ms = D(str(params.far_max_dte_days)) * D(DAY_MS)
        min_gap_ms = D(str(params.min_dte_gap_days)) * D(DAY_MS)

        grouped: dict[
            tuple[Decimal, Side],
            list[
                tuple[
                    Quote,
                    Decimal,
                    float,
                    Decimal,
                    Decimal,
                    Decimal,
                    Decimal,
                    Decimal | None,
                    Decimal | None,
                ]
            ],
        ] = defaultdict(list)

        for quote in active_quotes:
            inst = quote.instrument
            if params.side is not None and inst.side != params.side:
                continue
            moneyness_pct = abs(inst.strike - spot) / spot * D(100)
            if moneyness_pct > params.max_moneyness_pct:
                continue
            prices = _resolve_quote_prices(
                quote,
                spot=spot,
                max_spread_pct=params.max_spread_pct,
            )
            if prices is None:
                continue
            bid, ask, spread, native_bid, native_ask = prices
            rem_ms = D(inst.expiry_ms - now_ms)
            dte_days = float(rem_ms / D(DAY_MS))
            if not isfinite(dte_days):
                continue
            grouped[(inst.strike, inst.side)].append(
                (quote, rem_ms, dte_days, bid, ask, spread, moneyness_pct, native_bid, native_ask)
            )

        evaluated_pairs = 0
        entry_credit_count = 0
        positive_iv_spread_count = 0
        max_iv_spread_pts: float | None = None
        top_heap: list[_CalendarHeapItem] = []

        for (strike, side), legs in grouped.items():
            near_legs = [leg for leg in legs if near_min_ms <= leg[1] <= near_max_ms]
            far_legs = [leg for leg in legs if far_min_ms <= leg[1] <= far_max_ms]
            if not near_legs or not far_legs:
                continue

            for (
                near_q,
                _,
                near_dte,
                near_bid,
                _,
                near_spread,
                moneyness_pct,
                near_nbid,
                _,
            ) in near_legs:
                near_inst = near_q.instrument
                for (
                    far_q,
                    _,
                    far_dte,
                    _,
                    far_ask,
                    far_spread,
                    _,
                    _,
                    far_nask,
                ) in far_legs:
                    far_inst = far_q.instrument
                    gap_ms = far_inst.expiry_ms - near_inst.expiry_ms
                    if gap_ms <= 0 or D(gap_ms) < min_gap_ms:
                        continue
                    dte_gap_days = float(D(gap_ms) / D(DAY_MS))
                    if not isfinite(dte_gap_days):
                        continue
                    if (
                        near_inst.unit != far_inst.unit
                        or near_inst.settlement_type != far_inst.settlement_type
                    ):
                        continue

                    unit = near_inst.unit
                    is_inverse = near_inst.settlement_type == "inverse"
                    if is_inverse:
                        near_native_bid = near_nbid
                        far_native_ask = far_nask
                        if near_native_bid is None or far_native_ask is None:
                            continue
                        near_fee_usd, near_fee_native, _, _ = calc_open_fee(
                            spot=spot,
                            unit=unit,
                            price_usd=near_bid,
                            fee_rate=fee_rate,
                            fee_cap_ratio=fee_cap,
                            settlement_type="inverse",
                            native_price=near_native_bid,
                        )
                        far_fee_usd, far_fee_native, _, _ = calc_open_fee(
                            spot=spot,
                            unit=unit,
                            price_usd=far_ask,
                            fee_rate=fee_rate,
                            fee_cap_ratio=fee_cap,
                            settlement_type="inverse",
                            native_price=far_native_ask,
                        )
                        if (
                            near_fee_native is None
                            or far_fee_native is None
                            or not near_fee_native.is_finite()
                            or not far_fee_native.is_finite()
                            or near_fee_native < 0
                            or far_fee_native < 0
                        ):
                            continue
                        if fee_rate > 0 and fee_cap > 0 and (
                            near_fee_native <= 0 or far_fee_native <= 0
                        ):
                            continue
                        native_net_debit: Decimal | None = (
                            (far_native_ask - near_native_bid) * unit
                            + near_fee_native
                            + far_fee_native
                        )
                        net_debit_usd = native_net_debit * spot
                    else:
                        near_native_bid = None
                        far_native_ask = None
                        native_net_debit = None
                        near_fee_usd, _, _, _ = calc_open_fee(
                            spot=spot,
                            unit=unit,
                            price_usd=near_bid,
                            fee_rate=fee_rate,
                            fee_cap_ratio=fee_cap,
                            settlement_type="linear",
                        )
                        far_fee_usd, _, _, _ = calc_open_fee(
                            spot=spot,
                            unit=unit,
                            price_usd=far_ask,
                            fee_rate=fee_rate,
                            fee_cap_ratio=fee_cap,
                            settlement_type="linear",
                        )
                        net_debit_usd = (far_ask - near_bid) * unit + near_fee_usd + far_fee_usd

                    if not net_debit_usd.is_finite():
                        continue
                    evaluated_pairs += 1
                    entry_credit = net_debit_usd <= D(0)

                    near_bid_iv = _valid_iv(near_q.bid_iv)
                    far_ask_iv = _valid_iv(far_q.ask_iv)
                    far_mark_iv = _valid_iv(far_q.mark_iv)
                    iv_spread_pts: float | None = None
                    if near_bid_iv is not None and far_ask_iv is not None:
                        raw_iv_spread = near_bid_iv - far_ask_iv
                        if isfinite(raw_iv_spread):
                            iv_spread_pts = raw_iv_spread

                    if not (
                        entry_credit
                        or (
                            iv_spread_pts is not None
                            and iv_spread_pts >= params.min_iv_spread_pts
                        )
                    ):
                        continue

                    if entry_credit:
                        entry_credit_count += 1
                    if iv_spread_pts is not None and iv_spread_pts > 0:
                        positive_iv_spread_count += 1
                    if iv_spread_pts is not None and (
                        max_iv_spread_pts is None or iv_spread_pts > max_iv_spread_pts
                    ):
                        max_iv_spread_pts = iv_spread_pts

                    far_iv_candidates = [v for v in (far_mark_iv, far_ask_iv) if v is not None]
                    base_far_iv = min(far_iv_candidates) if far_iv_candidates else None

                    scenario_base_usd: Decimal | None = None
                    scenario_dn5_usd: Decimal | None = None
                    scenario_dn10_usd: Decimal | None = None
                    base_roi_pct: Decimal | None = None
                    be_low_usd: Decimal | None = None
                    be_high_usd: Decimal | None = None
                    width_pct: Decimal | None = None
                    vol_crush_floor_notes: list[str] = []

                    if base_far_iv is None:
                        breakeven_status = "missing_far_iv"
                    else:
                        t_rem_years = gap_ms / (DAY_MS * 365.0)
                        k_f = float(strike)
                        unit_f = float(unit)
                        net_debit_f = float(net_debit_usd)

                        if not (
                            isfinite(t_rem_years)
                            and t_rem_years > 0.0
                            and isfinite(k_f)
                            and k_f > 0.0
                            and isfinite(unit_f)
                            and unit_f > 0.0
                            and isfinite(net_debit_f)
                        ):
                            breakeven_status = "eval_error"
                        else:
                            sigma_dn5 = min(base_far_iv, max(MIN_STRESS_IV, base_far_iv - 0.05))
                            sigma_dn10 = min(base_far_iv, max(MIN_STRESS_IV, base_far_iv - 0.10))
                            for target_pp, stress_sigma in ((5.0, sigma_dn5), (10.0, sigma_dn10)):
                                actual_drop_pp = max(0.0, (base_far_iv - stress_sigma) * 100.0)
                                if target_pp - actual_drop_pp > 1e-6:
                                    vol_crush_floor_notes.append(
                                        f"Vol Crush -{target_pp:.0f}pp 压力 IV 已触底至 "
                                        f"{stress_sigma * 100:.1f}%（基准 {base_far_iv * 100:.1f}%，"
                                        f"实际降幅 {actual_drop_pp:.1f}pp）"
                                    )

                            pnl_base = _t1_pnl(
                                side=side,
                                spot_price=k_f,
                                strike=k_f,
                                t_rem_years=t_rem_years,
                                sigma=base_far_iv,
                                unit_f=unit_f,
                                net_debit_f=net_debit_f,
                            )
                            pnl_dn5 = _t1_pnl(
                                side=side,
                                spot_price=k_f,
                                strike=k_f,
                                t_rem_years=t_rem_years,
                                sigma=sigma_dn5,
                                unit_f=unit_f,
                                net_debit_f=net_debit_f,
                            )
                            pnl_dn10 = _t1_pnl(
                                side=side,
                                spot_price=k_f,
                                strike=k_f,
                                t_rem_years=t_rem_years,
                                sigma=sigma_dn10,
                                unit_f=unit_f,
                                net_debit_f=net_debit_f,
                            )
                            scenario_base_usd = _float_to_exact_decimal(pnl_base)
                            scenario_dn5_usd = _float_to_exact_decimal(pnl_dn5)
                            scenario_dn10_usd = _float_to_exact_decimal(pnl_dn10)

                            if net_debit_usd > 0 and scenario_base_usd is not None:
                                raw_roi = scenario_base_usd / net_debit_usd * D(100)
                                base_roi_pct = raw_roi if raw_roi.is_finite() else None
                            else:
                                base_roi_pct = None

                            if pnl_base is None:
                                breakeven_status = "eval_error"
                                be_low_usd = None
                                be_high_usd = None
                                width_pct = None
                            elif abs(pnl_base) <= PNL_TOL:
                                breakeven_status = "breakeven_at_strike"
                                be_low_usd = strike
                                be_high_usd = strike
                                width_pct = D(0)
                            elif pnl_base < -PNL_TOL:
                                breakeven_status = "no_profit_at_strike"
                            else:
                                be_low_f, left_state = _find_breakeven_left(
                                    side=side,
                                    strike=k_f,
                                    t_rem_years=t_rem_years,
                                    sigma=base_far_iv,
                                    unit_f=unit_f,
                                    net_debit_f=net_debit_f,
                                )
                                be_high_f, right_state = _find_breakeven_right(
                                    side=side,
                                    strike=k_f,
                                    t_rem_years=t_rem_years,
                                    sigma=base_far_iv,
                                    unit_f=unit_f,
                                    net_debit_f=net_debit_f,
                                )
                                if left_state == "eval_error" or right_state == "eval_error":
                                    breakeven_status = "eval_error"
                                    be_low_usd = None
                                    be_high_usd = None
                                    width_pct = None
                                else:
                                    be_low_usd = (
                                        _float_to_exact_decimal(be_low_f)
                                        if left_state == "root"
                                        else None
                                    )
                                    be_high_usd = (
                                        _float_to_exact_decimal(be_high_f)
                                        if right_state == "root"
                                        else None
                                    )
                                    if (left_state == "root" and be_low_usd is None) or (
                                        right_state == "root" and be_high_usd is None
                                    ):
                                        breakeven_status = "eval_error"
                                        be_low_usd = None
                                        be_high_usd = None
                                        width_pct = None
                                    elif be_low_usd is not None and be_high_usd is not None:
                                        breakeven_status = "bounded"
                                        width_pct = (be_high_usd - be_low_usd) / spot * D(100)
                                    elif be_low_usd is None and be_high_usd is not None:
                                        breakeven_status = "open_left"
                                    elif be_low_usd is not None and be_high_usd is None:
                                        breakeven_status = "open_right"
                                    else:
                                        breakeven_status = "unbounded_in_range"

                    net_theta = _valid_greek_diff(far_q.theta, near_q.theta)
                    net_vega = _valid_greek_diff(far_q.vega, near_q.vega)
                    net_delta = _valid_greek_diff(far_q.delta, near_q.delta)

                    near_expiry_date, _, _ = classify_expiry(near_inst.expiry_ms)
                    far_expiry_date, _, _ = classify_expiry(far_inst.expiry_ms)

                    risk_notes: list[str] = []
                    if not freshness_ok and freshness_reason:
                        risk_notes.append(f"行情新鲜度校验未通过：{freshness_reason}")
                    if entry_credit:
                        risk_notes.append(
                            "开仓净收款（entry_credit），但不同到期远期贴水/升水基差差异及近月到期实值交割仍可能导致亏损"
                        )
                    if is_inverse:
                        risk_notes.append(
                            "OKX 币本位反向结算：净开仓成本先按标的币核算再按同刻指数折 USD"
                        )
                    if scenario_dn5_usd is not None and scenario_dn5_usd < 0:
                        risk_notes.append(
                            "Vol Crush -5pp 压力情景下 T1 理论盈亏转负，对事件后远月 IV 回落敏感"
                        )
                    risk_notes.extend(vol_crush_floor_notes)
                    if base_far_iv is None:
                        risk_notes.append("远月 IV 缺失，已跳过 T1 理论情景估值与盈亏平衡测算")
                    elif breakeven_status == "eval_error":
                        risk_notes.append("T1 情景估值或盈亏平衡求根失败，已省略平衡区间")
                    risk_notes.append(
                        "T1 情景估值基于近月到期日远月 BS 理论价并已扣除近月短腿内在价值，"
                        "未扣退出滑点与交割费"
                    )

                    score = _calc_score(
                        entry_credit=entry_credit,
                        iv_spread_pts=iv_spread_pts,
                        pnl_down5=scenario_dn5_usd,
                        width_pct=width_pct,
                        near_spread_pct=near_spread,
                        far_spread_pct=far_spread,
                    )

                    candidate = CalendarArbCandidate(
                        exchange=expected_exchange,
                        settlement_type=near_inst.settlement_type,
                        quote_currency=near_inst.quote_currency,
                        side=side,
                        strike=strike,
                        moneyness_pct=moneyness_pct,
                        unit=unit,
                        near_symbol=near_inst.symbol,
                        far_symbol=far_inst.symbol,
                        near_expiry_date=near_expiry_date,
                        far_expiry_date=far_expiry_date,
                        near_expiry_ms=near_inst.expiry_ms,
                        far_expiry_ms=far_inst.expiry_ms,
                        near_dte_days=near_dte,
                        far_dte_days=far_dte,
                        dte_gap_days=dte_gap_days,
                        near_bid_usd=near_bid,
                        far_ask_usd=far_ask,
                        near_native_bid=near_native_bid,
                        far_native_ask=far_native_ask,
                        near_open_fee_usd=near_fee_usd,
                        far_open_fee_usd=far_fee_usd,
                        net_debit_per_contract_usd=net_debit_usd,
                        native_net_debit_per_contract=native_net_debit,
                        entry_credit=entry_credit,
                        near_bid_iv=near_bid_iv,
                        far_ask_iv=far_ask_iv,
                        far_mark_iv=far_mark_iv,
                        iv_spread_pts=iv_spread_pts,
                        base_far_iv_used=base_far_iv,
                        scenario_pnl_at_k_base_usd=scenario_base_usd,
                        scenario_pnl_at_k_iv_down_5_usd=scenario_dn5_usd,
                        scenario_pnl_at_k_iv_down_10_usd=scenario_dn10_usd,
                        base_roi_pct=base_roi_pct,
                        breakeven_low_usd=be_low_usd,
                        breakeven_high_usd=be_high_usd,
                        profit_zone_width_pct=width_pct,
                        breakeven_status=breakeven_status,
                        net_theta=net_theta,
                        net_vega=net_vega,
                        net_delta=net_delta,
                        near_spread_pct=near_spread,
                        far_spread_pct=far_spread,
                        score=score,
                        risk_notes=risk_notes,
                    )
                    _push_top(top_heap, candidate)

        opportunities = [
            item.candidate
            for item in sorted(top_heap, key=lambda item: item.sort_key)
        ]
        summary = CalendarArbSummary(
            evaluated_pairs=evaluated_pairs,
            entry_credit_count=entry_credit_count,
            positive_iv_spread_count=positive_iv_spread_count,
            max_iv_spread_pts=max_iv_spread_pts,
            as_of_ms=snapshot.as_of_ms,
            freshness_ok=freshness_ok,
            freshness_reason=freshness_reason,
        )
        return CalendarArbResponse(
            exchange=expected_exchange,
            underlying=expected_underlying,
            as_of_ms=snapshot.as_of_ms,
            index_price=spot,
            stale=stale,
            partial_warnings=_dedup(warnings),
            summary=summary,
            opportunities=opportunities,
        )
