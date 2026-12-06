"""无 I/O 的实现波动率（RV）、Deribit 基准分位、期限结构对照与市场状态判定引擎。"""

from collections import defaultdict
from collections.abc import Iterable, Sequence
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from math import isfinite, log, sqrt
from statistics import median, stdev
from typing import Literal

from app.models.options_put import ChainSnapshot, D
from app.models.options_radar import (
    DeribitBenchmarkMetrics,
    MarketRegimeResponse,
    MarketRegimeSummary,
    RealizedVolMetrics,
    TermComparePoint,
)
from app.services.options.common import (
    classify_expiry,
    interpolate_atm_iv_30d,
    interpolate_linear,
)
from app.services.options.providers.volatility import (
    DAY_MS,
    DeribitSummaryPoint,
    DvolCandle,
    SpotCandle,
    VolatilityBenchmarkSnapshot,
)

DAY_GAP_TOLERANCE_MS = 3_600_000
MIN_RV_FOR_RATIO = 1e-6
MIN_DVOL_SAMPLES = 5
DVOL_FUTURE_TOLERANCE_MS = 300_000
DVOL_LATEST_MAX_AGE_MS = 6 * 3_600_000
DVOL_DAILY_MAX_LAG_MS = 2 * DAY_MS
_QUANT = D("0.000000000001")

_IV_SOURCE_LABELS: dict[str, str] = {
    "deribit_dvol": "Deribit DVOL",
    "binance_30d_atm": "Binance 30D ATM IV",
    "okx_30d_atm": "OKX 30D ATM IV",
}


def _is_valid_iv(value: float | None) -> bool:
    return value is not None and isfinite(value) and 0.001 < value <= 5.0


def _q(value: float) -> Decimal:
    return D(str(value)).quantize(_QUANT, rounding=ROUND_HALF_EVEN)


def _sub_float(a: float, b: float) -> float:
    return float((D(str(a)) - D(str(b))).quantize(_QUANT, rounding=ROUND_HALF_EVEN))


def _div_float(a: float, b: float) -> float:
    with localcontext(prec=128):
        return float((D(str(a)) / D(str(b))).quantize(_QUANT, rounding=ROUND_HALF_EVEN))


def _is_valid_spot_candle(candle: SpotCandle) -> bool:
    values = (candle.open, candle.high, candle.low, candle.close)
    if any(not v.is_finite() or v <= 0 for v in values):
        return False
    if (
        candle.open_time_ms < 0
        or candle.open_time_ms % DAY_MS != 0
        or candle.close_time_ms != candle.open_time_ms + DAY_MS - 1
    ):
        return False
    return candle.high >= max(candle.open, candle.close) and min(
        candle.open, candle.close
    ) >= candle.low


def _is_valid_dvol_candle(candle: DvolCandle) -> bool:
    if candle.ts_ms < 0:
        return False
    if not all(_is_valid_iv(v) for v in (candle.open, candle.high, candle.low, candle.close)):
        return False
    return (
        candle.low <= candle.open <= candle.high
        and candle.low <= candle.close <= candle.high
    )


def _is_dvol_latest_fresh(dvol_latest_ms: int | None, now_ms: int) -> bool:
    return (
        dvol_latest_ms is not None
        and dvol_latest_ms > 0
        and dvol_latest_ms <= now_ms + DVOL_FUTURE_TOLERANCE_MS
        and now_ms - dvol_latest_ms <= DVOL_LATEST_MAX_AGE_MS
    )


def _is_dvol_daily_fresh(ts_ms: int, today_utc_start: int) -> bool:
    return ts_ms < today_utc_start and (today_utc_start - ts_ms) <= DVOL_DAILY_MAX_LAG_MS


def _select_nearest_7d_iv(
    expiry_atm_ivs: dict[int, float | None],
    *,
    now_ms: int,
) -> float | None:
    """从 3–14 天有效期限中选取最接近 7D 的 ATM IV。"""
    candidates: list[tuple[float, bool, float, float]] = []
    for expiry_ms, atm_iv in expiry_atm_ivs.items():
        if not _is_valid_iv(atm_iv) or expiry_ms <= now_ms:
            continue
        dte_days = (expiry_ms - now_ms) / DAY_MS
        if 3.0 <= dte_days <= 14.0:
            _, _, is_major = classify_expiry(expiry_ms)
            candidates.append((abs(dte_days - 7.0), not is_major, dte_days, atm_iv))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return candidates[0][3]


def compute_realized_vol(
    candles: Iterable[SpotCandle],
    spot_price: Decimal | None,
    *,
    now_ms: int,
    deribit_hv_15d: float | None = None,
) -> RealizedVolMetrics:
    """计算 Close-to-Close 年化 RV（7/14/30/60D）、Parkinson 30D RV 与日内相对昨收涨跌幅。"""
    today_utc_start = (now_ms // DAY_MS) * DAY_MS
    yesterday_utc_start = today_utc_start - DAY_MS
    by_open: dict[int, SpotCandle] = {}
    for candle in candles:
        if not _is_valid_spot_candle(candle):
            continue
        # 严格排除尚未收盘日 K，避免把盘中不完整日线混入历史实现波动率。
        if candle.close_time_ms >= now_ms:
            continue
        by_open[candle.open_time_ms] = candle

    if not by_open:
        return RealizedVolMetrics(deribit_hv_15d=deribit_hv_15d, valid_days=0)

    closed = [by_open[ts] for ts in sorted(by_open)]
    # 从尾部向前校验相邻日 K 间距是否满足 1 天 ± 1 小时，遇到缺日即截断。
    min_gap = DAY_MS - DAY_GAP_TOLERANCE_MS
    max_gap = DAY_MS + DAY_GAP_TOLERANCE_MS
    start_idx = len(closed) - 1
    while start_idx > 0:
        gap = closed[start_idx].open_time_ms - closed[start_idx - 1].open_time_ms
        if min_gap <= gap <= max_gap:
            start_idx -= 1
        else:
            break
    contiguous = closed[start_idx:]
    valid_days = len(contiguous)

    with localcontext(prec=128):
        log_returns = [
            log(float(contiguous[i].close / contiguous[i - 1].close))
            for i in range(1, valid_days)
        ]

    def _window_rv(window: int) -> float | None:
        if valid_days < window + 1:
            return None
        return stdev(log_returns[-window:]) * sqrt(365.0)

    parkinson_30d: float | None = None
    if valid_days >= 30:
        with localcontext(prec=128):
            hl_sq_sum = sum(log(float(c.high / c.low)) ** 2 for c in contiguous[-30:])
        parkinson_30d = sqrt((365.0 / (4.0 * 30.0 * log(2.0))) * hl_sq_sum)

    last_candle = contiguous[-1]
    intraday_move_pct: float | None = None
    # 仅当末根已收盘日 K 严格对应 UTC 昨日时才计算日内相对昨收涨跌幅，避免把多日涨跌误作日内涨跌。
    if (
        last_candle.open_time_ms == yesterday_utc_start
        and spot_price is not None
        and spot_price.is_finite()
        and spot_price > 0
    ):
        with localcontext(prec=128):
            intraday_move_pct = float(
                (spot_price - last_candle.close) / last_candle.close * D(100)
            )

    return RealizedVolMetrics(
        rv_7d=_window_rv(7),
        rv_14d=_window_rv(14),
        rv_30d=_window_rv(30),
        rv_60d=_window_rv(60),
        parkinson_30d=parkinson_30d,
        deribit_hv_15d=deribit_hv_15d,
        intraday_move_pct=intraday_move_pct,
        last_close_price=last_candle.close,
        last_close_ms=last_candle.close_time_ms,
        valid_days=valid_days,
    )


def _rank_and_percentile(
    values: Sequence[float],
    current: float,
) -> tuple[float | None, float | None]:
    n = len(values)
    if n < MIN_DVOL_SAMPLES:
        return None, None
    low = min(values)
    high = max(values)
    if high == low:
        iv_rank: float | None = None
    else:
        raw_rank = (current - low) / (high - low) * 100.0
        iv_rank = min(100.0, max(0.0, raw_rank))
    less_cnt = sum(1 for v in values if v < current)
    less_eq_cnt = sum(1 for v in values if v <= current)
    iv_percentile = 50.0 * (less_cnt + less_eq_cnt) / n
    return iv_rank, iv_percentile


def compute_deribit_benchmark(
    dvol_daily: Sequence[DvolCandle],
    dvol_latest: float | None,
    dvol_latest_ms: int | None,
    *,
    now_ms: int | None = None,
) -> DeribitBenchmarkMetrics:
    """基于同源 Deribit DVOL 按日历窗口计算 52W/90D IVR 与中点秩 IVP，并校验时效。"""
    valid_candles = [candle for candle in dvol_daily if _is_valid_dvol_candle(candle)]
    if now_ms is not None:
        effective_now_ms = now_ms
        today_utc_start = (effective_now_ms // DAY_MS) * DAY_MS
    elif dvol_latest_ms is not None and dvol_latest_ms > 0:
        effective_now_ms = dvol_latest_ms
        today_utc_start = (effective_now_ms // DAY_MS) * DAY_MS
    elif valid_candles:
        max_ts = max(candle.ts_ms for candle in valid_candles)
        today_utc_start = (max_ts // DAY_MS + 1) * DAY_MS
        effective_now_ms = today_utc_start
    else:
        return DeribitBenchmarkMetrics(history_days=0)

    # 仅纳入已收盘历史日线（ts_ms < today_utc_start），并按 UTC 自然日去重。
    by_day: dict[int, DvolCandle] = {}
    for candle in valid_candles:
        if candle.ts_ms >= today_utc_start:
            continue
        day_key = candle.ts_ms // DAY_MS
        prev = by_day.get(day_key)
        if prev is None or candle.ts_ms >= prev.ts_ms:
            by_day[day_key] = candle

    window_1y_start = today_utc_start - 365 * DAY_MS
    window_90d_start = today_utc_start - 90 * DAY_MS
    history_1y = [by_day[day] for day in sorted(by_day) if by_day[day].ts_ms >= window_1y_start]
    history_90d = [candle for candle in history_1y if candle.ts_ms >= window_90d_start]
    closes_1y = [c.close for c in history_1y]
    closes_90d = [c.close for c in history_90d]

    if _is_valid_iv(dvol_latest) and _is_dvol_latest_fresh(dvol_latest_ms, effective_now_ms):
        now_val: float | None = dvol_latest
        as_of_ms: int | None = dvol_latest_ms
    elif history_1y and _is_dvol_daily_fresh(history_1y[-1].ts_ms, today_utc_start):
        now_val = history_1y[-1].close
        as_of_ms = history_1y[-1].ts_ms
    else:
        return DeribitBenchmarkMetrics(
            dvol_1y_low=min(closes_1y) if closes_1y else None,
            dvol_1y_high=max(closes_1y) if closes_1y else None,
            history_days=len(history_1y),
        )

    iv_rank_1y, iv_percentile_1y = _rank_and_percentile(closes_1y, now_val)
    iv_rank_90d, iv_percentile_90d = _rank_and_percentile(closes_90d, now_val)
    return DeribitBenchmarkMetrics(
        dvol_now=now_val,
        dvol_as_of_ms=as_of_ms,
        iv_rank_1y=iv_rank_1y,
        iv_percentile_1y=iv_percentile_1y,
        iv_rank_90d=iv_rank_90d,
        iv_percentile_90d=iv_percentile_90d,
        dvol_1y_low=min(closes_1y) if closes_1y else None,
        dvol_1y_high=max(closes_1y) if closes_1y else None,
        history_days=len(history_1y),
    )


def extract_chain_term_ivs(
    snapshot: ChainSnapshot,
    *,
    now_ms: int,
) -> tuple[dict[int, dict[str, float | None]], float | None, bool, float | None]:
    """提取交易所未到期期限 ATM IV、25Δ 偏斜、30D 总方差插值 IV 与近月 7D ATM IV。"""
    grouped: dict[int, list] = defaultdict(list)
    for quote in snapshot.quotes:
        if quote.instrument.expiry_ms > now_ms:
            grouped[quote.instrument.expiry_ms].append(quote)

    per_expiry: dict[int, dict[str, float | None]] = {}
    atm_by_expiry: dict[int, float | None] = {}
    terms_for_30d: list[tuple[float, float, bool]] = []

    for expiry_ms in sorted(grouped):
        chain = grouped[expiry_ms]
        strikes: dict[Decimal, list[float]] = defaultdict(list)
        put_deltas: dict[float, list[float]] = defaultdict(list)
        call_deltas: dict[float, list[float]] = defaultdict(list)
        forwards: list[Decimal] = []

        for quote in chain:
            if quote.forward_price is not None and quote.forward_price > 0:
                forwards.append(quote.forward_price)
            if not _is_valid_iv(quote.mark_iv):
                continue
            assert quote.mark_iv is not None
            strikes[quote.instrument.strike].append(quote.mark_iv)
            if (
                quote.instrument.side == "PUT"
                and quote.delta is not None
                and isfinite(quote.delta)
                and -1.0 <= quote.delta <= 0.0
            ):
                put_deltas[abs(quote.delta)].append(quote.mark_iv)
            elif (
                quote.instrument.side == "CALL"
                and quote.delta is not None
                and isfinite(quote.delta)
                and 0.0 <= quote.delta <= 1.0
            ):
                call_deltas[quote.delta].append(quote.mark_iv)

        anchor_price = median(forwards) if forwards else snapshot.index_price
        atm_iv = (
            interpolate_linear(strikes, anchor_price)
            if strikes and anchor_price is not None and anchor_price > 0
            else None
        )
        put_25d_iv = interpolate_linear(put_deltas, 0.25) if put_deltas else None
        call_25d_iv = interpolate_linear(call_deltas, 0.25) if call_deltas else None
        put_call_skew = (
            _sub_float(put_25d_iv, call_25d_iv)
            if put_25d_iv is not None and call_25d_iv is not None
            else None
        )

        per_expiry[expiry_ms] = {
            "atm_iv": atm_iv,
            "put_25d_iv": put_25d_iv,
            "call_25d_iv": call_25d_iv,
            "put_call_25d_skew": put_call_skew,
        }
        atm_by_expiry[expiry_ms] = atm_iv
        if atm_iv is not None:
            dte_days = (expiry_ms - now_ms) / DAY_MS
            _, _, is_major = classify_expiry(expiry_ms)
            terms_for_30d.append((dte_days, atm_iv, is_major))

    iv_30d, iv_30d_interpolated = interpolate_atm_iv_30d(terms_for_30d)
    if iv_30d is not None and not iv_30d_interpolated:
        # 主力期限未能覆盖 30D 时，回退用全期限再尝试 30D 插值，且未夹值时仅接受 20–45 天近 30D 期限。
        chosen_dtes = [dte for dte, _, is_major in terms_for_30d if is_major] or [
            dte for dte, _, _ in terms_for_30d
        ]
        nearest_dte = min(chosen_dtes, key=lambda dte: abs(dte - 30.0))
        if not (20.0 <= nearest_dte <= 45.0):
            all_terms = [(dte, iv, False) for dte, iv, _ in terms_for_30d]
            iv_30d, iv_30d_interpolated = interpolate_atm_iv_30d(all_terms)
            if iv_30d is not None and not iv_30d_interpolated:
                all_dtes = [dte for dte, _, _ in all_terms]
                if not (20.0 <= min(all_dtes, key=lambda dte: abs(dte - 30.0)) <= 45.0):
                    iv_30d = None
    iv_7d = _select_nearest_7d_iv(atm_by_expiry, now_ms=now_ms)
    return per_expiry, iv_30d, iv_30d_interpolated, iv_7d


def extract_deribit_term_ivs(
    points: Iterable[DeribitSummaryPoint],
    *,
    now_ms: int,
) -> dict[int, float | None]:
    """按到期日分组并以标的价中位数为锚线性插值 Deribit 各期限 ATM IV。"""
    grouped: dict[int, list[DeribitSummaryPoint]] = defaultdict(list)
    for point in points:
        if (
            point.expiry_ms <= now_ms
            or not _is_valid_iv(point.mark_iv)
            or point.strike <= 0
            or point.underlying_price <= 0
        ):
            continue
        grouped[point.expiry_ms].append(point)

    result: dict[int, float | None] = {}
    for expiry_ms in sorted(grouped):
        bucket = grouped[expiry_ms]
        anchor = median(p.underlying_price for p in bucket)
        strikes: dict[Decimal, list[float]] = defaultdict(list)
        for point in bucket:
            strikes[point.strike].append(point.mark_iv)
        result[expiry_ms] = interpolate_linear(strikes, anchor)
    return result


def _merge_warnings(*groups: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    merged: list[str] = []
    for group in groups:
        for item in group:
            if item and item not in seen:
                seen.add(item)
                merged.append(item)
    return merged


def _classify_regime_status(
    *,
    iv_30d_anchor: float | None,
    rv_30d: float | None,
    vrp_30d: float | None,
    iv_rv_ratio_30d: float | None,
    iv_percentile_1y: float | None,
) -> tuple[
    Literal["rich_sell", "favorable_sell", "neutral", "favorable_buy"],
    Literal["sell", "neutral", "buy"],
]:
    if (
        iv_30d_anchor is None
        or rv_30d is None
        or vrp_30d is None
        or iv_rv_ratio_30d is None
    ):
        return "neutral", "neutral"

    ratio = _q(iv_rv_ratio_30d)
    vrp = _q(vrp_30d)
    ivp = _q(iv_percentile_1y) if iv_percentile_1y is not None else None

    if ratio >= D("1.20") and (vrp >= D("0.08") or (ivp is not None and ivp >= D("70"))):
        return "rich_sell", "sell"
    if ratio >= D("1.05") and vrp >= D("0.03"):
        return "favorable_sell", "sell"
    if ratio < D("0.90") or (vrp <= D("-0.05") and (ivp is None or ivp <= D("35"))):
        return "favorable_buy", "buy"
    return "neutral", "neutral"


def build_market_regime(
    *,
    underlying: str,
    now_ms: int,
    benchmark: VolatilityBenchmarkSnapshot,
    binance_chain: ChainSnapshot | None,
    okx_chain: ChainSnapshot | None,
    stale: bool = False,
    extra_warnings: Iterable[str] = (),
) -> MarketRegimeResponse:
    """汇总三所期限结构、RV、Deribit 基准与高优先级风控门禁，输出市场状态响应。"""
    target_underlying = underlying.strip().upper()
    mismatch_warnings: list[str] = []

    if benchmark.underlying.strip().upper() != target_underlying:
        mismatch_warnings.append(
            f"波动率基准标的（{benchmark.underlying}）与请求标的（{target_underlying}）不一致，已忽略"
        )
        effective_benchmark = VolatilityBenchmarkSnapshot(
            underlying=target_underlying,
            as_of_ms=now_ms,
            spot_candles=(),
            dvol_daily=(),
            dvol_latest=None,
            dvol_latest_ms=None,
            deribit_hv_15d=None,
            deribit_summaries=(),
            partial_warnings=(),
        )
    else:
        effective_benchmark = benchmark

    effective_binance_chain = binance_chain
    if (
        binance_chain is not None
        and binance_chain.underlying.strip().upper() != target_underlying
    ):
        mismatch_warnings.append(
            f"Binance 期权链标的（{binance_chain.underlying}）与请求标的（{target_underlying}）不一致，已忽略"
        )
        effective_binance_chain = None

    effective_okx_chain = okx_chain
    if okx_chain is not None and okx_chain.underlying.strip().upper() != target_underlying:
        mismatch_warnings.append(
            f"OKX 期权链标的（{okx_chain.underlying}）与请求标的（{target_underlying}）不一致，已忽略"
        )
        effective_okx_chain = None

    chain_spot: Decimal | None = None
    if effective_binance_chain is not None and effective_binance_chain.index_price > 0:
        chain_spot = effective_binance_chain.index_price
    elif effective_okx_chain is not None and effective_okx_chain.index_price > 0:
        chain_spot = effective_okx_chain.index_price

    realized_vol = compute_realized_vol(
        effective_benchmark.spot_candles,
        chain_spot,
        now_ms=now_ms,
        deribit_hv_15d=effective_benchmark.deribit_hv_15d,
    )
    spot_price = chain_spot if chain_spot is not None else realized_vol.last_close_price

    deribit_metrics = compute_deribit_benchmark(
        effective_benchmark.dvol_daily,
        effective_benchmark.dvol_latest,
        effective_benchmark.dvol_latest_ms,
        now_ms=now_ms,
    )

    if effective_binance_chain is not None:
        bn_terms, bn_30d, bn_30d_interp, bn_7d = extract_chain_term_ivs(
            effective_binance_chain, now_ms=now_ms
        )
    else:
        bn_terms, bn_30d, bn_30d_interp, bn_7d = {}, None, False, None

    if effective_okx_chain is not None:
        okx_terms, okx_30d, okx_30d_interp, okx_7d = extract_chain_term_ivs(
            effective_okx_chain, now_ms=now_ms
        )
    else:
        okx_terms, okx_30d, okx_30d_interp, okx_7d = {}, None, False, None

    drb_terms = extract_deribit_term_ivs(effective_benchmark.deribit_summaries, now_ms=now_ms)
    drb_7d = _select_nearest_7d_iv(drb_terms, now_ms=now_ms)

    # 三所并集到期日对齐；*_vs_deribit_pts 与全站 IV 差统一保持小数制（如 0.02 表示 +2 个百分点）。
    all_expiries = sorted(
        exp for exp in (set(bn_terms) | set(okx_terms) | set(drb_terms)) if exp > now_ms
    )
    term_comparison: list[TermComparePoint] = []
    for expiry_ms in all_expiries:
        expiry_date, expiry_type, is_major = classify_expiry(expiry_ms)
        bn_info = bn_terms.get(expiry_ms, {})
        okx_info = okx_terms.get(expiry_ms, {})
        bn_atm = bn_info.get("atm_iv")
        okx_atm = okx_info.get("atm_iv")
        drb_atm = drb_terms.get(expiry_ms)
        term_comparison.append(
            TermComparePoint(
                expiry_date=expiry_date,
                expiry_ms=expiry_ms,
                expiry_type=expiry_type,
                is_major_expiry=is_major,
                dte_days=(expiry_ms - now_ms) / DAY_MS,
                binance_atm_iv=bn_atm,
                okx_atm_iv=okx_atm,
                deribit_atm_iv=drb_atm,
                binance_vs_deribit_pts=(
                    _sub_float(bn_atm, drb_atm)
                    if bn_atm is not None and drb_atm is not None
                    else None
                ),
                okx_vs_deribit_pts=(
                    _sub_float(okx_atm, drb_atm)
                    if okx_atm is not None and drb_atm is not None
                    else None
                ),
                binance_put_call_25d_skew=bn_info.get("put_call_25d_skew"),
                okx_put_call_25d_skew=okx_info.get("put_call_25d_skew"),
            )
        )

    # 30D IV 主锚优先级：Deribit DVOL -> Binance 30D ATM -> OKX 30D ATM。
    if deribit_metrics.dvol_now is not None:
        iv_30d_anchor: float | None = deribit_metrics.dvol_now
        iv_30d_source: str | None = "deribit_dvol"
        iv_30d_interpolated = False
    elif bn_30d is not None:
        iv_30d_anchor = bn_30d
        iv_30d_source = "binance_30d_atm"
        iv_30d_interpolated = bn_30d_interp
    elif okx_30d is not None:
        iv_30d_anchor = okx_30d
        iv_30d_source = "okx_30d_atm"
        iv_30d_interpolated = okx_30d_interp
    else:
        iv_30d_anchor = None
        iv_30d_source = None
        iv_30d_interpolated = False

    # 近月 7D IV 优先取与 30D 主锚同源的数据，缺失时依次回退（用于 7D VRP 观测）。
    if iv_30d_source == "deribit_dvol":
        iv_7d = next((v for v in (drb_7d, bn_7d, okx_7d) if v is not None), None)
    elif iv_30d_source == "binance_30d_atm":
        iv_7d = next((v for v in (bn_7d, drb_7d, okx_7d) if v is not None), None)
    elif iv_30d_source == "okx_30d_atm":
        iv_7d = next((v for v in (okx_7d, drb_7d, bn_7d) if v is not None), None)
    else:
        iv_7d = next((v for v in (bn_7d, okx_7d, drb_7d) if v is not None), None)

    rv_30d = realized_vol.rv_30d
    rv_7d = realized_vol.rv_7d
    vrp_30d = (
        _sub_float(iv_30d_anchor, rv_30d)
        if iv_30d_anchor is not None and rv_30d is not None
        else None
    )
    iv_rv_ratio_30d = (
        _div_float(iv_30d_anchor, rv_30d)
        if iv_30d_anchor is not None and rv_30d is not None and rv_30d > MIN_RV_FOR_RATIO
        else None
    )
    vrp_7d = (
        _sub_float(iv_7d, rv_7d) if iv_7d is not None and rv_7d is not None else None
    )
    iv_rv_ratio_7d = (
        _div_float(iv_7d, rv_7d)
        if iv_7d is not None and rv_7d is not None and rv_7d > MIN_RV_FOR_RATIO
        else None
    )

    # 7D-30D 期限斜率严格使用同所同口径 ATM IV（优先 Binance 双齐 -> 其次 OKX 双齐），绝不跨所或减 DVOL。
    if bn_7d is not None and bn_30d is not None:
        term_slope_7d_vs_30d: float | None = _sub_float(bn_7d, bn_30d)
        term_slope_source: str | None = "Binance"
    elif okx_7d is not None and okx_30d is not None:
        term_slope_7d_vs_30d = _sub_float(okx_7d, okx_30d)
        term_slope_source = "OKX"
    else:
        term_slope_7d_vs_30d = None
        term_slope_source = None

    # 汇总 DVOL 时效、现货昨日收盘、子槽缺失与门禁输入完整性。
    today_utc_start = (now_ms // DAY_MS) * DAY_MS
    last_close_is_yesterday = realized_vol.last_close_ms == today_utc_start - 1
    benchmark_slot_warnings = tuple(w for w in effective_benchmark.partial_warnings if w)
    dvol_latest_stale = effective_benchmark.dvol_latest is not None and not (
        _is_valid_iv(effective_benchmark.dvol_latest)
        and _is_dvol_latest_fresh(effective_benchmark.dvol_latest_ms, now_ms)
    )
    dvol_daily_stale = (
        effective_benchmark.dvol_latest is None
        and bool(effective_benchmark.dvol_daily)
        and deribit_metrics.dvol_now is None
    )
    dvol_stale = dvol_latest_stale or dvol_daily_stale

    # 高优先级防误导门禁：先于方向偏向输出检查，命中任意项即暂停方向偏向。
    regime_alerts: list[str] = []
    alert_briefs: list[str] = []
    alert_reasons: list[str] = []

    if (
        realized_vol.intraday_move_pct is not None
        and abs(_q(realized_vol.intraday_move_pct)) >= D("5.0")
    ):
        regime_alerts.append("intraday_shock")
        alert_briefs.append("日内现货剧烈波动")
        alert_reasons.append(
            f"暂缓方向偏向：日内现货相对昨收变动 {realized_vol.intraday_move_pct:+.2f}%"
            "（绝对值 >= 5%），历史日线 RV 滞后于实时波动。"
        )
    if term_slope_7d_vs_30d is not None and _q(term_slope_7d_vs_30d) >= D("0.06"):
        regime_alerts.append("term_backwardation")
        alert_briefs.append("近月期限显著倒挂")
        alert_reasons.append(
            f"暂缓方向偏向：{term_slope_source} 近月 7D ATM IV 高于同所 30D ATM IV "
            f"{term_slope_7d_vs_30d * 100:+.2f} 个百分点（>= 6 个百分点），"
            "存在显著事件风险或近端恐慌。"
        )

    degraded_parts: list[str] = []
    if stale:
        degraded_parts.append("部分数据源已降级为历史缓存")
    if mismatch_warnings:
        degraded_parts.append("输入快照标的与请求标的不一致")
    if benchmark_slot_warnings:
        degraded_parts.append("波动率基准部分子槽缺失")
    if dvol_stale:
        degraded_parts.append("Deribit DVOL 时间戳异常或陈旧")
    if iv_30d_anchor is None:
        degraded_parts.append("缺少 30D IV 主锚")
    if rv_30d is None:
        degraded_parts.append("缺少连续 30D 实现波动率")
    if chain_spot is None:
        degraded_parts.append("缺少实时现货指数价")
    if realized_vol.valid_days > 0 and not last_close_is_yesterday:
        degraded_parts.append("现货日 K 缺少 UTC 昨日收盘数据")
    elif chain_spot is not None and realized_vol.intraday_move_pct is None:
        degraded_parts.append("缺少日内现货波动门禁输入")
    if term_slope_7d_vs_30d is None:
        degraded_parts.append("缺少同所 7D/30D ATM IV 期限斜率")

    if degraded_parts:
        regime_alerts.append("degraded_data")
        alert_briefs.append("波动率基准退化或缓存陈旧")
        alert_reasons.append(f"暂缓方向偏向：{'、'.join(degraded_parts)}。")

    status, strategy_bias = _classify_regime_status(
        iv_30d_anchor=iv_30d_anchor,
        rv_30d=rv_30d,
        vrp_30d=vrp_30d,
        iv_rv_ratio_30d=iv_rv_ratio_30d,
        iv_percentile_1y=deribit_metrics.iv_percentile_1y,
    )

    status_titles = {
        "rich_sell": "IV 显著高于实现波动率",
        "favorable_sell": "IV 温和溢价于实现波动率",
        "favorable_buy": "IV 相对实现波动率偏低",
        "neutral": "IV 与实现波动率大致均衡",
    }
    base_headlines = {
        "rich_sell": "IV 显著高于实现波动率，偏向卖方收租",
        "favorable_sell": "IV 温和溢价于实现波动率，略偏卖方策略",
        "favorable_buy": "IV 低于实现波动率，偏向买方布局或买保护",
        "neutral": "IV 与实现波动率大致均衡，维持中性观望",
    }

    insufficient_core_data = (
        iv_30d_anchor is None
        or rv_30d is None
        or vrp_30d is None
        or iv_rv_ratio_30d is None
    )
    reasons: list[str] = []
    if insufficient_core_data:
        strategy_bias = "neutral"
        if regime_alerts:
            headline = f"波动率数据不足，暂缓方向判断（{'、'.join(alert_briefs)}）"
            reasons.extend(alert_reasons)
        else:
            headline = "波动率数据不足，暂缓方向判断"
    elif regime_alerts:
        strategy_bias = "neutral"
        headline = f"{status_titles[status]}，暂缓方向偏向（{'、'.join(alert_briefs)}）"
        reasons.extend(alert_reasons)
    else:
        headline = base_headlines[status]

    if iv_30d_anchor is not None and iv_30d_source is not None:
        source_label = _IV_SOURCE_LABELS.get(iv_30d_source, iv_30d_source)
        interp_tag = "（期限总方差插值）" if iv_30d_interpolated else ""
        reasons.append(f"30D IV 主锚 {iv_30d_anchor * 100:.2f}%，来源 {source_label}{interp_tag}。")
    if rv_30d is not None:
        rv_detail = f"30D Close-to-Close RV 为 {rv_30d * 100:.2f}%"
        if vrp_30d is not None:
            rv_detail += f"，VRP30 为 {vrp_30d * 100:+.2f} 个百分点"
        if iv_rv_ratio_30d is not None:
            rv_detail += f"，IV/RV 比值 {iv_rv_ratio_30d:.2f}x"
        elif rv_30d <= MIN_RV_FOR_RATIO:
            rv_detail += "（RV 接近 0，跳过 IV/RV 比值计算）"
        reasons.append(rv_detail + "。")
    if deribit_metrics.iv_percentile_1y is not None:
        ivr_text = (
            f"、52W IVR {deribit_metrics.iv_rank_1y:.1f}"
            if deribit_metrics.iv_rank_1y is not None
            else ""
        )
        reasons.append(
            f"Deribit DVOL 52W 分位 {deribit_metrics.iv_percentile_1y:.1f}%{ivr_text}。"
        )
    if term_slope_7d_vs_30d is not None:
        reasons.append(
            f"{term_slope_source} 同所近月 7D 相对 30D ATM 期限斜率为 "
            f"{term_slope_7d_vs_30d * 100:+.2f} 个百分点。"
        )

    partial_warnings = _merge_warnings(
        mismatch_warnings,
        effective_benchmark.partial_warnings,
        effective_binance_chain.partial_warnings if effective_binance_chain is not None else (),
        effective_okx_chain.partial_warnings if effective_okx_chain is not None else (),
        extra_warnings,
    )

    summary = MarketRegimeSummary(
        status=status,
        strategy_bias=strategy_bias,
        regime_alerts=regime_alerts,
        headline=headline,
        reasons=reasons,
        iv_30d_anchor=iv_30d_anchor,
        iv_30d_source=iv_30d_source,
        binance_30d_atm_iv=bn_30d,
        okx_30d_atm_iv=okx_30d,
        deribit_30d_iv=deribit_metrics.dvol_now,
        iv_30d_interpolated=iv_30d_interpolated,
        rv_30d=rv_30d,
        rv_7d=rv_7d,
        vrp_30d=vrp_30d,
        iv_rv_ratio_30d=iv_rv_ratio_30d,
        vrp_7d=vrp_7d,
        iv_rv_ratio_7d=iv_rv_ratio_7d,
        term_slope_7d_vs_30d=term_slope_7d_vs_30d,
    )

    return MarketRegimeResponse(
        underlying=target_underlying,
        as_of_ms=now_ms,
        spot_price=spot_price,
        stale=stale,
        partial_warnings=partial_warnings,
        regime=summary,
        realized_vol=realized_vol,
        deribit=deribit_metrics,
        term_comparison=term_comparison,
    )
