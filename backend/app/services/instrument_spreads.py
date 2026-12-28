from datetime import UTC, datetime
from itertools import combinations
from math import exp, isfinite, log
from statistics import median
from typing import Literal

from app.models.instrument import InstrumentOutlierMarket, InstrumentSpreadComparison
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import OpportunityType
from app.services.market_labels import astro_exchange_route_variants
from app.services.pair_validation import same_asset_eligible, validate_pair
from app.services.spread_engine import midpoint_spread_pct

# 归一化价格比 >= 2.0×（对应对称价差 >= 66.67%）判定为量级/面值异常，避免误伤正常极端挤仓（如 +35% ≈ 1.42×）
PRICE_SCALE_ANOMALY_RATIO = 2.0
KNOWN_FACE_VALUE_FACTORS: tuple[int, ...] = (2, 5, 10, 100, 1000)
FACE_VALUE_TOLERANCE = 0.15


def _mid_price(market: MarketSnapshot) -> float:
    return (market.bid + market.ask) / 2


def pair_price_ratio(price_a: float, price_b: float) -> float | None:
    if (
        not isfinite(price_a)
        or not isfinite(price_b)
        or price_a <= 0
        or price_b <= 0
    ):
        return None
    hi = max(price_a, price_b)
    lo = min(price_a, price_b)
    ratio = hi / lo
    return ratio if isfinite(ratio) else None


def is_price_scale_anomaly(
    buy_bid: float,
    buy_ask: float,
    sell_bid: float,
    sell_ask: float,
    *,
    threshold: float = PRICE_SCALE_ANOMALY_RATIO,
) -> tuple[bool, float | None]:
    """按归一化后的双腿中间价判断是否存在 >= 2.0× 量级/面值异常。"""
    buy_mid = (buy_bid + buy_ask) / 2 if isfinite(buy_bid) and isfinite(buy_ask) else 0.0
    sell_mid = (sell_bid + sell_ask) / 2 if isfinite(sell_bid) and isfinite(sell_ask) else 0.0
    ratio = pair_price_ratio(buy_mid, sell_mid)
    if ratio is None:
        return False, None
    return ratio >= threshold, ratio


def classify_scale_factor(ratio: float, *, direction: str | None = None) -> tuple[int | None, str]:
    """将偏离倍率归类为常见面值倍数未对齐或疑似同名不同资产。"""
    matched_factor: int | None = None
    best_rel_err = FACE_VALUE_TOLERANCE + 1.0
    for factor in KNOWN_FACE_VALUE_FACTORS:
        rel_err = abs(ratio - factor) / factor
        if rel_err <= FACE_VALUE_TOLERANCE and rel_err < best_rel_err:
            best_rel_err = rel_err
            matched_factor = factor
    if matched_factor is not None:
        if direction == "low":
            return matched_factor, f"疑似 1/{matched_factor}× 面值/倍率未对齐"
        if direction == "high":
            return matched_factor, f"疑似 {matched_factor}× 面值/倍率未对齐"
        return matched_factor, f"疑似 {matched_factor}× 面值/倍率未对齐"
    return None, f"疑似同名不同资产 / 量级异常（差 {ratio:.2f}×）"


def detect_outlier_markets(
    markets: list[MarketSnapshot],
) -> tuple[float | None, list[InstrumentOutlierMarket], set[str], float | None, float | None]:
    """基于全市场归一化价格对数中位数定位 >= 2.0× 离群市场。

    偶数市场对半分裂（如 2 家 10 vs 2 家 100）时对数中位数为 sqrt(10*100)≈31.6，
    两侧均偏离 >= 2.0×，留存市场未严格过半数，此时按「无共识冲突」返回
    outliers=[] 与 clean_min=clean_max=None，避免误标单边离群或腰斩倍率。
    """
    valid: list[tuple[MarketSnapshot, float]] = []
    for market in markets:
        mid = _mid_price(market)
        if isfinite(mid) and mid > 0:
            valid.append((market, mid))
    if not valid:
        return None, [], set(), None, None
    if len(valid) < 3:
        mids = [mid for _, mid in valid]
        return float(exp(median([log(m) for m in mids]))), [], set(), min(mids), max(mids)

    med_px = float(exp(median([log(mid) for _, mid in valid])))
    outliers: list[InstrumentOutlierMarket] = []
    outlier_ids: set[str] = set()
    clean_mids: list[float] = []
    for market, mid in valid:
        ratio = pair_price_ratio(mid, med_px)
        if ratio is not None and ratio >= PRICE_SCALE_ANOMALY_RATIO:
            direction: Literal["low", "high"] = "low" if mid < med_px else "high"
            expected_factor, diagnosis = classify_scale_factor(ratio, direction=direction)
            mid_id = instrument_market_id(market)
            outlier_ids.add(mid_id)
            outliers.append(
                InstrumentOutlierMarket(
                    market_id=mid_id,
                    exchange=market.exchange,
                    market_type=market.market_type,
                    raw_symbol=market.raw_symbol,
                    dex=_market_dex(market),
                    mid_price=mid,
                    median_price=med_px,
                    ratio=round(ratio, 2),
                    expected_factor=expected_factor,
                    direction=direction,
                    diagnosis=diagnosis,
                )
            )
        else:
            clean_mids.append(mid)
    # 留存市场必须严格过半且内部首尾比 < 2.0×，否则视作多方分裂冲突，不做单方定罪
    if clean_mids and len(clean_mids) > len(valid) / 2:
        clean_ratio = pair_price_ratio(min(clean_mids), max(clean_mids))
        if clean_ratio is None or clean_ratio < PRICE_SCALE_ANOMALY_RATIO:
            return med_px, outliers, outlier_ids, min(clean_mids), max(clean_mids)
    return med_px, [], set(), None, None


def _mid_spread_pct(buy_market: MarketSnapshot, sell_market: MarketSnapshot) -> float:
    buy_mid = _mid_price(buy_market)
    sell_mid = _mid_price(sell_market)
    return 2 * (sell_mid - buy_mid) / (buy_mid + sell_mid) * 100


def _opportunity_type(
    buy_market: MarketSnapshot,
    sell_market: MarketSnapshot,
) -> OpportunityType | None:
    if buy_market.market_type == MarketType.FUTURE and sell_market.market_type == MarketType.FUTURE:
        return OpportunityType.FF
    if buy_market.market_type == MarketType.SPOT and sell_market.market_type == MarketType.SPOT:
        return OpportunityType.SS
    if buy_market.market_type == MarketType.SPOT and sell_market.market_type == MarketType.FUTURE:
        return OpportunityType.SF
    return None


def _astro_support(
    opportunity_type: OpportunityType | None,
    executable_spread_pct: float,
    buy_market: MarketSnapshot,
    sell_market: MarketSnapshot,
) -> tuple[bool, str | None]:
    if "lighter" in {buy_market.exchange, sell_market.exchange} and not astro_exchange_route_variants(
        buy_market.exchange, sell_market.exchange
    ):
        return False, "Lighter 仅支持与已知 GC 交易所、Aster 或 Bitget 配对"
    if executable_spread_pct <= 0:
        return False, "当前买一卖一没有正向可成交价差"
    if opportunity_type in {OpportunityType.SF, OpportunityType.FF}:
        return True, None
    if opportunity_type == OpportunityType.SS:
        return False, "Astro 暂不支持现货对现货卡片"
    return False, "Astro 暂不支持买永续、卖现货的反向现永卡片"


def instrument_market_id(market: MarketSnapshot) -> str:
    dex = market.dex or (
        market.raw_symbol.split(":", 1)[0]
        if market.exchange == "hyperliquid" and ":" in market.raw_symbol
        else "main" if market.exchange == "hyperliquid" else ""
    )
    value = (
        f"{market.exchange}:{market.market_type.value}:{dex}:"
        f"{market.raw_symbol}:{market.symbol_alias_price_multiplier:.12g}"
    )
    if market.contract_size_multiplier is not None:
        value = f"{value}:{market.contract_size_multiplier:.12g}"
    return value


def _comparison_id(buy_market: MarketSnapshot, sell_market: MarketSnapshot) -> str:
    return f"{instrument_market_id(buy_market)}->{instrument_market_id(sell_market)}"


def _market_dex(market: MarketSnapshot) -> str | None:
    if market.dex:
        return market.dex
    if market.exchange != "hyperliquid" or market.market_type != MarketType.FUTURE:
        return None
    return market.raw_symbol.split(":", 1)[0] if ":" in market.raw_symbol else "main"


def instrument_market_age_seconds(
    market: MarketSnapshot,
    *,
    now: datetime | None = None,
) -> float:
    current = now or datetime.now(UTC)
    observed_at = market.upstream_timestamp or market.timestamp
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=UTC)
    return max(0.0, (current - observed_at).total_seconds())


def instrument_market_is_fresh(
    market: MarketSnapshot,
    *,
    stale_after_seconds: int,
    now: datetime | None = None,
) -> bool:
    return instrument_market_age_seconds(market, now=now) <= stale_after_seconds


def build_instrument_spreads(
    markets: list[MarketSnapshot],
    *,
    stale_after_seconds: int = 30,
    now: datetime | None = None,
    require_fresh_quotes: bool = True,
) -> list[InstrumentSpreadComparison]:
    current = now or datetime.now(UTC)
    candidate_markets = [
        market
        for market in markets
        if not require_fresh_quotes or instrument_market_is_fresh(
            market,
            stale_after_seconds=stale_after_seconds,
            now=current,
        )
    ]
    comparisons: list[InstrumentSpreadComparison] = []
    for first, second in combinations(candidate_markets, 2):
        if not same_asset_eligible(first, second):
            continue
        directions = ((first, second), (second, first))
        buy_market, sell_market = max(
            directions,
            key=lambda pair: midpoint_spread_pct(pair[0], pair[1])[0],
        )
        executable_spread_pct, close_spread_pct = midpoint_spread_pct(buy_market, sell_market)
        opportunity_type = _opportunity_type(buy_market, sell_market)
        astro_supported, astro_blocker = _astro_support(
            opportunity_type,
            executable_spread_pct,
            buy_market,
            sell_market,
        )
        blocker_messages: list[str] = []
        if buy_market.identity_checked or sell_market.identity_checked:
            validation = validate_pair(buy_market, sell_market, now=current, stale_after_seconds=stale_after_seconds)
            blocker_messages = list(dict.fromkeys(issue.message for issue in validation.blockers))
            mandatory = set(validation.reason_codes) - {"ASSET_IDENTITY_UNVERIFIED", "UNIT_UNVERIFIED"}
            if not validation.capabilities.manual_card and (buy_market.identity_enforced or sell_market.identity_enforced or mandatory):
                astro_supported = False
                astro_blocker = "；".join(blocker_messages)
        scale_anomaly, scale_ratio = is_price_scale_anomaly(
            buy_market.bid,
            buy_market.ask,
            sell_market.bid,
            sell_market.ask,
        )
        scale_reason: str | None = None
        if scale_anomaly and scale_ratio is not None:
            buy_mid = _mid_price(buy_market)
            sell_mid = _mid_price(sell_market)
            _, diag = classify_scale_factor(
                scale_ratio,
                direction="low" if buy_mid < sell_mid else "high",
            )
            scale_reason = f"双腿归一化价格差 {scale_ratio:.2f}×（{diag}），已禁建卡防错仓"
            if scale_reason not in blocker_messages:
                blocker_messages.append(scale_reason)
            astro_supported = False
            astro_blocker = scale_reason
        comparisons.append(
            InstrumentSpreadComparison(
                id=_comparison_id(buy_market, sell_market),
                reference_only=buy_market.quote_kind != "book" or sell_market.quote_kind != "book",
                validation_reasons=blocker_messages if not astro_supported else [],
                price_scale_anomaly=scale_anomaly,
                price_scale_ratio=round(scale_ratio, 2) if scale_anomaly and scale_ratio is not None else None,
                price_scale_reason=scale_reason,
                buy_exchange=buy_market.exchange,
                buy_market_type=buy_market.market_type,
                buy_raw_symbol=buy_market.raw_symbol,
                buy_dex=_market_dex(buy_market),
                buy_price_multiplier=buy_market.symbol_alias_price_multiplier,
                buy_contract_size_multiplier=buy_market.contract_size_multiplier,
                buy_bid=buy_market.bid,
                buy_ask=buy_market.ask,
                buy_volume_24h_usdt=buy_market.volume_24h_usdt,
                buy_funding_rate_pct=buy_market.funding_rate_pct,
                buy_funding_interval_hours=buy_market.funding_interval_hours,
                buy_timestamp=buy_market.upstream_timestamp or buy_market.timestamp,
                buy_data_source=buy_market.data_source,
                buy_is_estimated=buy_market.is_estimated,
                sell_exchange=sell_market.exchange,
                sell_market_type=sell_market.market_type,
                sell_raw_symbol=sell_market.raw_symbol,
                sell_dex=_market_dex(sell_market),
                sell_price_multiplier=sell_market.symbol_alias_price_multiplier,
                sell_contract_size_multiplier=sell_market.contract_size_multiplier,
                sell_bid=sell_market.bid,
                sell_ask=sell_market.ask,
                sell_volume_24h_usdt=sell_market.volume_24h_usdt,
                sell_funding_rate_pct=sell_market.funding_rate_pct,
                sell_funding_interval_hours=sell_market.funding_interval_hours,
                sell_timestamp=sell_market.upstream_timestamp or sell_market.timestamp,
                sell_data_source=sell_market.data_source,
                sell_is_estimated=sell_market.is_estimated,
                price_difference=sell_market.bid - buy_market.ask,
                executable_spread_pct=executable_spread_pct,
                close_spread_pct=close_spread_pct,
                mid_spread_pct=_mid_spread_pct(buy_market, sell_market),
                opportunity_type=opportunity_type,
                astro_supported=astro_supported,
                astro_blocker=astro_blocker,
            )
        )
    return sorted(
        comparisons,
        key=lambda item: (-item.executable_spread_pct, item.id),
    )
