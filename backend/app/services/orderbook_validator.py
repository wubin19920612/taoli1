import asyncio
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import UTC, datetime
import math
from time import monotonic
from typing import Any, Literal, Protocol, Sequence

from app.models.market import MarketType
from app.models.opportunity import Opportunity
from app.models.orderbook import DepthValidationResult, OrderBookLevel, OrderBookSnapshot
from app.models.settings import AstroCardSettings, RiskSettings
from app.services.alert_metrics import funding_edge_pct
from app.services.huice_v23.m03_orderbook_fx_and_mt_router import (
    midpoint_spread_pct,
    resolve_price_fx_rate,
)
from app.services.market_labels import market_leg_label

EPSILON = 1e-9
# 仅合约深度接口以「张数」返回的交易所才允许在适配器未换算时按 opportunity 合约面值兜底换算；
# Bitget sizeMultiplier 为下单步长而非合约面值，绝不可乘算。
CONTRACT_UNIT_FUTURE_EXCHANGES: frozenset[str] = frozenset({"gate", "okx", "htx"})


def _normalize_orderbook_units(
    book: OrderBookSnapshot | None,
    *,
    exchange: str,
    market_type: MarketType,
    contract_size_multiplier: float | None,
    price_multiplier: float = 1.0,
    original_quote_currency: str = "USDT",
    usdc_usdt_fx: float = 1.0,
) -> OrderBookSnapshot | None:
    """统一将订单簿规整到「单币 USDT 报价 + 标的数量」量纲（Top-20 截断 + 张数转币数 + 别名倍率 + 真 USDC FX 折算），防双乘。"""
    if book is None:
        return None
    bids = book.bids[:20]
    asks = book.asks[:20]
    contract_applied = book.contract_size_applied
    price_applied = book.price_multiplier_applied
    changed = (len(bids) != len(book.bids)) or (len(asks) != len(book.asks))

    # Huice v2.3 m03: 真 USDC 定价原始盘口 (BN *USDC / Bybit *PERP) 乘实时 FX；已由 market_validation 折算或 HL/Lighter 永续不重乘
    eff_fx = resolve_price_fx_rate(exchange, original_quote_currency, usdc_usdt_fx)
    if (not price_applied) and math.isfinite(eff_fx) and eff_fx > 0 and abs(eff_fx - 1.0) > EPSILON:
        bids = [
            OrderBookLevel(price=level.price * eff_fx, size=level.size)
            for level in bids
            if math.isfinite(level.price * eff_fx) and level.price * eff_fx > 0
        ]
        asks = [
            OrderBookLevel(price=level.price * eff_fx, size=level.size)
            for level in asks
            if math.isfinite(level.price * eff_fx) and level.price * eff_fx > 0
        ]
        changed = True

    if (
        not contract_applied
        and market_type == MarketType.FUTURE
        and exchange.lower() in CONTRACT_UNIT_FUTURE_EXCHANGES
        and contract_size_multiplier is not None
        and math.isfinite(contract_size_multiplier)
        and contract_size_multiplier > 0
    ):
        if abs(contract_size_multiplier - 1.0) > EPSILON:
            bids = [
                OrderBookLevel(price=level.price, size=level.size * contract_size_multiplier)
                for level in bids
                if math.isfinite(level.size * contract_size_multiplier)
                and level.size * contract_size_multiplier > 0
            ]
            asks = [
                OrderBookLevel(price=level.price, size=level.size * contract_size_multiplier)
                for level in asks
                if math.isfinite(level.size * contract_size_multiplier)
                and level.size * contract_size_multiplier > 0
            ]
        contract_applied = True
        changed = True

    if (
        not price_applied
        and math.isfinite(price_multiplier)
        and price_multiplier > 0
    ):
        if abs(price_multiplier - 1.0) > EPSILON:
            bids = [
                OrderBookLevel(price=level.price * price_multiplier, size=level.size / price_multiplier)
                for level in bids
                if math.isfinite(level.price * price_multiplier)
                and level.price * price_multiplier > 0
                and math.isfinite(level.size / price_multiplier)
                and level.size / price_multiplier > 0
            ]
            asks = [
                OrderBookLevel(price=level.price * price_multiplier, size=level.size / price_multiplier)
                for level in asks
                if math.isfinite(level.price * price_multiplier)
                and level.price * price_multiplier > 0
                and math.isfinite(level.size / price_multiplier)
                and level.size / price_multiplier > 0
            ]
            price_applied = True
            changed = True

    if not changed:
        return book
    return book.model_copy(
        update={
            "bids": bids,
            "asks": asks,
            "contract_size_applied": contract_applied,
            "price_multiplier_applied": price_applied,
        }
    )


class OrderBookAdapter(Protocol):
    name: str

    async def fetch_order_book(
        self,
        symbol: str,
        market_type: MarketType,
        raw_symbol: str,
        limit: int = 20,
    ) -> OrderBookSnapshot | None:
        ...


@dataclass(frozen=True, slots=True)
class CompliantLiquidityLevel:
    price: float
    size: float
    notional_usdt: float
    compliant: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "price": self.price,
            "size": self.size,
            "notional_usdt": round(self.notional_usdt, 2),
            "compliant": self.compliant,
        }


@dataclass(frozen=True, slots=True)
class CompliantLiquidityResult:
    side: Literal["bid", "ask"]
    limit_price: float
    band_pct: float
    raw_depth_usdt: float
    compliant_depth_usdt: float
    compliant_base_qty: float
    near_raw_depth_usdt: float
    near_compliant_depth_usdt: float
    blocked_levels_count: int
    total_levels_count: int
    levels_preview: tuple[CompliantLiquidityLevel, ...] = ()

    def preview_dicts(self) -> tuple[dict[str, Any], ...]:
        return tuple(lvl.to_dict() for lvl in self.levels_preview)


def evaluate_compliant_liquidity(
    levels: Sequence[OrderBookLevel | tuple[float, float]],
    *,
    side: Literal["bid", "ask"],
    limit_price: float | None,
    band_pct: float = 2.0,
    size_scale: float = 1.0,
    preview_limit: int = 8,
) -> CompliantLiquidityResult | None:
    """过滤落在交易所限价红线之外的不可成交假流动性，同时计算全量与近端价格带合规深度。"""
    if (
        limit_price is None
        or not math.isfinite(limit_price)
        or limit_price <= 0
        or not math.isfinite(size_scale)
        or size_scale <= 0
    ):
        return None

    parsed: list[tuple[float, float]] = []
    for item in levels:
        if isinstance(item, OrderBookLevel):
            px, sz = item.price, item.size
        else:
            px, sz = item[0], item[1]
        if math.isfinite(px) and px > 0 and math.isfinite(sz) and sz > 0:
            parsed.append((float(px), float(sz)))

    eff_band_pct = max(float(band_pct) if math.isfinite(band_pct) else 2.0, 2.0)
    if not parsed:
        return CompliantLiquidityResult(
            side=side,
            limit_price=float(limit_price),
            band_pct=eff_band_pct,
            raw_depth_usdt=0.0,
            compliant_depth_usdt=0.0,
            compliant_base_qty=0.0,
            near_raw_depth_usdt=0.0,
            near_compliant_depth_usdt=0.0,
            blocked_levels_count=0,
            total_levels_count=0,
            levels_preview=(),
        )

    parsed.sort(key=lambda pair: pair[0], reverse=(side == "bid"))
    top_px = parsed[0][0]
    lim = float(limit_price)
    scale = float(size_scale)
    max_preview = max(0, int(preview_limit))

    raw_depth = 0.0
    compliant_depth = 0.0
    compliant_qty = 0.0
    near_raw_depth = 0.0
    near_compliant_depth = 0.0
    blocked_count = 0
    preview: list[CompliantLiquidityLevel] = []

    for px, sz in parsed:
        eff_qty = sz * scale
        notional = px * eff_qty
        if side == "bid":
            compliant = px >= lim - EPSILON
            in_near = px >= top_px * (1.0 - eff_band_pct / 100.0) - EPSILON
        else:
            compliant = px <= lim + EPSILON
            in_near = px <= top_px * (1.0 + eff_band_pct / 100.0) + EPSILON

        raw_depth += notional
        if compliant:
            compliant_depth += notional
            compliant_qty += eff_qty
        else:
            blocked_count += 1
        if in_near:
            near_raw_depth += notional
            if compliant:
                near_compliant_depth += notional
        if len(preview) < max_preview:
            preview.append(
                CompliantLiquidityLevel(
                    price=px,
                    size=eff_qty,
                    notional_usdt=notional,
                    compliant=compliant,
                )
            )

    return CompliantLiquidityResult(
        side=side,
        limit_price=lim,
        band_pct=eff_band_pct,
        raw_depth_usdt=raw_depth,
        compliant_depth_usdt=compliant_depth,
        compliant_base_qty=compliant_qty,
        near_raw_depth_usdt=near_raw_depth,
        near_compliant_depth_usdt=near_compliant_depth,
        blocked_levels_count=blocked_count,
        total_levels_count=len(parsed),
        levels_preview=tuple(preview),
    )


@dataclass(frozen=True)
class FillResult:
    depth_usdt: float
    filled_usdt: float
    base_size: float
    vwap: float | None


@dataclass(frozen=True)
class NotionalTierEvaluation:
    notional_usdt: float
    buy_filled_usdt: float
    sell_filled_usdt: float
    fully_filled: bool
    buy_vwap: float | None
    sell_vwap: float | None
    executable_open_pct: float | None
    slippage_loss_pct: float | None
    cost_pct: float
    funding_edge_pct: float
    net_edge_pct: float | None
    spread_net_edge_pct: float | None = None


@dataclass(frozen=True)
class NotionalLadderResult:
    ok: bool
    fetched_at_ms: int
    price_band_pct: float
    buy_depth_usdt: float | None
    sell_depth_usdt: float | None
    min_depth_usdt: float | None
    buy_book_age_ms: int | None
    sell_book_age_ms: int | None
    max_positive_edge_usdt: float
    tiers: tuple[NotionalTierEvaluation, ...]
    blockers: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    # 零额外网络开销顺手计算的反向 500U 档真实盘口（买原卖腿 asks，卖原买腿 bids），供反手滑点与流动性评估使用
    reverse_ref_notional_usdt: float | None = None
    reverse_buy_vwap: float | None = None
    reverse_sell_vwap: float | None = None
    reverse_fully_filled: bool = False
    reverse_min_depth_usdt: float | None = None
    top_open_pct: float | None = None
    # 同一次 depth20 快照的顶档买卖价（供平衡点引擎用同快照中点分母精确计算滑点，杜绝跨快照行情波动污染）
    top_buy_ask: float | None = None
    top_sell_bid: float | None = None
    reverse_top_buy_ask: float | None = None
    reverse_top_sell_bid: float | None = None
    # 退路盘口前 20 档（已归一报价与标的数量空间）：买腿买盘（买现货平仓卖盘）与卖腿卖盘（卖现货平仓买盘）
    buy_bids_top: tuple[tuple[float, float], ...] = ()
    sell_asks_top: tuple[tuple[float, float], ...] = ()


def _apply_funding_override(
    result: NotionalLadderResult,
    funding_edge_override_pct: float | None,
) -> NotionalLadderResult:
    """在命中纯盘口缓存之后叠加周期对齐的保守资费边际，不污染盘口缓存键，并完整保留反向 500U 盘口与顶档基准。"""
    if funding_edge_override_pct is None or not result.tiers:
        return result
    override = float(funding_edge_override_pct)
    updated_tiers: list[NotionalTierEvaluation] = []
    for t in result.tiers:
        spread_net = (
            t.spread_net_edge_pct
            if t.spread_net_edge_pct is not None
            else (t.executable_open_pct - t.cost_pct if t.executable_open_pct is not None else None)
        )
        net_edge = (spread_net + override) if spread_net is not None else None
        updated_tiers.append(
            NotionalTierEvaluation(
                notional_usdt=t.notional_usdt,
                buy_filled_usdt=t.buy_filled_usdt,
                sell_filled_usdt=t.sell_filled_usdt,
                fully_filled=t.fully_filled,
                buy_vwap=t.buy_vwap,
                sell_vwap=t.sell_vwap,
                executable_open_pct=t.executable_open_pct,
                slippage_loss_pct=t.slippage_loss_pct,
                cost_pct=t.cost_pct,
                funding_edge_pct=override,
                net_edge_pct=net_edge,
                spread_net_edge_pct=spread_net,
            )
        )
    return replace(result, tiers=tuple(updated_tiers))


DEFAULT_LADDER_NOTIONALS: tuple[float, ...] = (200.0, 500.0, 1000.0, 3000.0)
_LADDER_CACHE_MAX_ENTRIES = 256


def _max_positive_edge_notional(
    buy_asks: list[OrderBookLevel],
    sell_bids: list[OrderBookLevel],
    *,
    band_pct: float,
    cost_pct: float,
) -> float:
    """在指定价格带内计算扣除双边费用后仍保持正开仓边际的最大可吃名义额（单调二分精确解）。"""
    if not buy_asks or not sell_bids:
        return 0.0
    top_ask = buy_asks[0].price
    top_bid = sell_bids[0].price
    if top_ask <= 0 or top_bid <= 0:
        return 0.0
    if ((top_bid - top_ask) / top_ask * 100.0 - cost_pct) <= EPSILON:
        return 0.0
    buy_probe = _fill_quote_notional(buy_asks, float("inf"), side="ask", band_pct=band_pct)
    sell_probe = _fill_quote_notional(sell_bids, float("inf"), side="bid", band_pct=band_pct)
    max_q = min(buy_probe.depth_usdt, sell_probe.depth_usdt)
    if max_q <= EPSILON:
        return 0.0

    def _edge_at(notional: float) -> float:
        bf = _fill_quote_notional(buy_asks, notional, side="ask", band_pct=band_pct)
        sf = _fill_quote_notional(sell_bids, notional, side="bid", band_pct=band_pct)
        if bf.vwap is None or sf.vwap is None or bf.vwap <= 0:
            return -1e9
        if bf.filled_usdt + EPSILON < notional or sf.filled_usdt + EPSILON < notional:
            return -1e9
        return (sf.vwap - bf.vwap) / bf.vwap * 100.0 - cost_pct

    if _edge_at(max_q) > EPSILON:
        return round(max_q, 2)

    lo, hi = 0.0, max_q
    for _ in range(24):
        mid = (lo + hi) * 0.5
        if _edge_at(mid) > EPSILON:
            lo = mid
        else:
            hi = mid
    return round(lo, 2)


def _is_level_inside_band(
    level: OrderBookLevel,
    *,
    side: str,
    reference_price: float,
    band_pct: float,
) -> bool:
    if band_pct < 0:
        return False
    if side == "ask":
        return level.price <= reference_price * (1 + band_pct / 100) + EPSILON
    return level.price >= reference_price * (1 - band_pct / 100) - EPSILON


def _fill_quote_notional(
    levels: list[OrderBookLevel],
    target_notional: float,
    *,
    side: str,
    band_pct: float,
) -> FillResult:
    if not levels:
        return FillResult(depth_usdt=0.0, filled_usdt=0.0, base_size=0.0, vwap=None)
    reference_price = levels[0].price
    band_levels = [
        level
        for level in levels
        if _is_level_inside_band(
            level,
            side=side,
            reference_price=reference_price,
            band_pct=band_pct,
        )
    ]
    depth = sum(level.price * level.size for level in band_levels)
    remaining = target_notional
    filled = 0.0
    base_size = 0.0
    for level in band_levels:
        level_notional = level.price * level.size
        take_notional = min(level_notional, remaining)
        if take_notional <= 0:
            continue
        filled += take_notional
        base_size += take_notional / level.price
        remaining -= take_notional
        if remaining <= EPSILON:
            break
    if base_size <= 0:
        return FillResult(depth_usdt=depth, filled_usdt=filled, base_size=base_size, vwap=None)
    return FillResult(depth_usdt=depth, filled_usdt=filled, base_size=base_size, vwap=filled / base_size)


def _cost_pct(opportunity: Opportunity) -> float:
    return opportunity.open_spread_pct - opportunity.fee_adjusted_open_pct


def _target_notional(risk_settings: RiskSettings) -> float:
    return risk_settings.signal_validation_notional_usdt


def _required_depth_usdt(risk_settings: RiskSettings) -> float:
    return max(
        risk_settings.min_top_of_book_depth_usdt,
        _target_notional(risk_settings) * risk_settings.orderbook_depth_safety_multiple,
    )


def _exception_message(exc: BaseException) -> str:
    text = str(exc).strip()
    return text if text else exc.__class__.__name__


class OrderBookDepthValidator:
    def __init__(
        self,
        adapters: list[OrderBookAdapter],
        limit: int = 20,
        *,
        leg_timeout_seconds: float = 10.0,
        ladder_cache_ttl_seconds: float = 3.0,
        market_validation: Any = None,
    ) -> None:
        self.adapters = {adapter.name.lower(): adapter for adapter in adapters}
        self.limit = limit
        self.leg_timeout_seconds = leg_timeout_seconds
        self.ladder_cache_ttl_seconds = ladder_cache_ttl_seconds
        self.market_validation = market_validation
        self._ladder_cache: OrderedDict[tuple[object, ...], tuple[float, NotionalLadderResult]] = OrderedDict()
        self._ladder_flights: dict[tuple[object, ...], asyncio.Task[NotionalLadderResult]] = {}

    def _resolve_leg_orderbook_fx(
        self,
        exchange: str,
        raw_symbol: str | None,
        *,
        now_dt: datetime,
    ) -> tuple[str, float, str | None]:
        """解析订单簿单腿结算币种与实时 FX：HL/Lighter 恒 1.0；真 USDC 合约缺/过期 FX 时 fail-closed 拦截。"""
        ex = (exchange or "").strip().lower()
        raw = (raw_symbol or "").strip().upper()
        if ex in {"hyperliquid", "hl", "lighter", "gc-lighter"}:
            return "USDC", 1.0, None
        is_cex_usdc = raw.endswith("USDC") or raw.endswith("PERP")
        if not is_cex_usdc:
            return "USDT", 1.0, None
        fx_tuple = getattr(self.market_validation, "fx", None) if self.market_validation is not None else None
        if not isinstance(fx_tuple, tuple) or len(fx_tuple) < 4:
            return "USDC", 0.0, f"{exchange}:{raw} 为真 USDC 盘口但实时 USDC/USDT 汇率未就绪（fail-closed 拦截）"
        fx_bid, fx_ask, _obs, fx_exp = fx_tuple[0], fx_tuple[1], fx_tuple[2], fx_tuple[3]
        if not (isinstance(fx_exp, datetime) and fx_exp > now_dt):
            return "USDC", 0.0, f"{exchange}:{raw} 实时 USDC/USDT 汇率已过期（fail-closed 拦截）"
        fx_mid = 0.5 * (float(fx_bid) + float(fx_ask))
        if not (math.isfinite(fx_mid) and 0.5 < fx_mid < 1.5):
            return "USDC", 0.0, f"{exchange}:{raw} 实时 USDC/USDT 汇率异常（fail-closed 拦截）"
        return "USDC", fx_mid, None

    async def _fetch_leg_book(
        self,
        adapter: OrderBookAdapter,
        symbol: str,
        market_type: MarketType,
        raw_symbol: str,
        timeout_seconds: float,
    ) -> OrderBookSnapshot | None:
        coro = adapter.fetch_order_book(symbol, market_type, raw_symbol, self.limit)
        if timeout_seconds > 0:
            return await asyncio.wait_for(coro, timeout=timeout_seconds)
        return await coro

    async def _fetch_both_books(
        self,
        opportunity: Opportunity,
        buy_adapter: OrderBookAdapter,
        sell_adapter: OrderBookAdapter,
        *,
        timeout_seconds: float,
    ) -> tuple[OrderBookSnapshot | BaseException | None, OrderBookSnapshot | BaseException | None]:
        """并发拉取买卖双腿深度，彻底消除原有串行 await 带来的双倍延迟。"""
        buy_raw_symbol = opportunity.buy_raw_symbol or opportunity.symbol
        sell_raw_symbol = opportunity.sell_raw_symbol or opportunity.symbol
        buy_res, sell_res = await asyncio.gather(
            self._fetch_leg_book(
                buy_adapter, opportunity.symbol, opportunity.buy_market_type, buy_raw_symbol, timeout_seconds
            ),
            self._fetch_leg_book(
                sell_adapter, opportunity.symbol, opportunity.sell_market_type, sell_raw_symbol, timeout_seconds
            ),
            return_exceptions=True,
        )
        return buy_res, sell_res

    async def evaluate_notional_ladder(
        self,
        opportunity: Opportunity,
        risk_settings: RiskSettings,
        *,
        notionals: Sequence[float] = DEFAULT_LADDER_NOTIONALS,
        leg_timeout_seconds: float = 2.0,
        force_refresh: bool = False,
        funding_edge_override_pct: float | None = None,
    ) -> NotionalLadderResult:
        """单次并发抓回双腿 depth20，并在内存一次计算多档名义额的 VWAP、净收益与最大正边际容量。"""
        normalized_notionals = tuple(float(n) for n in notionals if float(n) > 0)
        if not normalized_notionals:
            normalized_notionals = DEFAULT_LADDER_NOTIONALS
        band_pct = risk_settings.orderbook_depth_band_pct
        opp_cost_pct = round(_cost_pct(opportunity), 6)
        cache_key = (
            opportunity.symbol,
            opportunity.buy_exchange.lower(),
            opportunity.buy_market_type.value,
            opportunity.buy_raw_symbol or opportunity.symbol,
            opportunity.buy_contract_size_multiplier,
            opportunity.buy_price_multiplier,
            opportunity.sell_exchange.lower(),
            opportunity.sell_market_type.value,
            opportunity.sell_raw_symbol or opportunity.symbol,
            opportunity.sell_contract_size_multiplier,
            opportunity.sell_price_multiplier,
            round(band_pct, 6),
            opp_cost_pct,
            normalized_notionals,
        )
        now_mono = monotonic()
        if not force_refresh and self.ladder_cache_ttl_seconds > 0:
            cached = self._ladder_cache.get(cache_key)
            if cached is not None and now_mono - cached[0] < self.ladder_cache_ttl_seconds:
                self._ladder_cache.move_to_end(cache_key)
                return _apply_funding_override(cached[1], funding_edge_override_pct)
            inflight = self._ladder_flights.get(cache_key)
            if inflight is not None and not inflight.done():
                return _apply_funding_override(await asyncio.shield(inflight), funding_edge_override_pct)

        async def _compute() -> NotionalLadderResult:
            fetched_at_ms = int(datetime.now(UTC).timestamp() * 1000)
            blockers: list[str] = []
            warnings: list[str] = []
            buy_adapter = self.adapters.get(opportunity.buy_exchange.lower())
            sell_adapter = self.adapters.get(opportunity.sell_exchange.lower())
            if buy_adapter is None:
                blockers.append(f"{opportunity.buy_exchange} 订单簿适配器不可用")
            if sell_adapter is None:
                blockers.append(f"{opportunity.sell_exchange} 订单簿适配器不可用")
            if blockers:
                return NotionalLadderResult(
                    ok=False,
                    fetched_at_ms=fetched_at_ms,
                    price_band_pct=band_pct,
                    buy_depth_usdt=None,
                    sell_depth_usdt=None,
                    min_depth_usdt=None,
                    buy_book_age_ms=None,
                    sell_book_age_ms=None,
                    max_positive_edge_usdt=0.0,
                    tiers=(),
                    blockers=tuple(blockers),
                    warnings=tuple(warnings),
                )

            assert buy_adapter is not None and sell_adapter is not None
            buy_raw_symbol = opportunity.buy_raw_symbol or opportunity.symbol
            sell_raw_symbol = opportunity.sell_raw_symbol or opportunity.symbol
            buy_leg = market_leg_label(
                opportunity.buy_exchange, opportunity.buy_market_type, buy_raw_symbol, opportunity.symbol
            )
            sell_leg = market_leg_label(
                opportunity.sell_exchange, opportunity.sell_market_type, sell_raw_symbol, opportunity.symbol
            )
            buy_res, sell_res = await self._fetch_both_books(
                opportunity, buy_adapter, sell_adapter, timeout_seconds=leg_timeout_seconds
            )
            now_fx_dt = datetime.now(UTC)
            buy_already_norm = isinstance(buy_res, OrderBookSnapshot) and bool(buy_res.price_multiplier_applied)
            sell_already_norm = isinstance(sell_res, OrderBookSnapshot) and bool(sell_res.price_multiplier_applied)
            if buy_already_norm:
                buy_quote_ccy, buy_fx_rate, buy_fx_err = "USDT", 1.0, None
            else:
                buy_quote_ccy, buy_fx_rate, buy_fx_err = self._resolve_leg_orderbook_fx(
                    opportunity.buy_exchange, buy_raw_symbol, now_dt=now_fx_dt
                )
            if sell_already_norm:
                sell_quote_ccy, sell_fx_rate, sell_fx_err = "USDT", 1.0, None
            else:
                sell_quote_ccy, sell_fx_rate, sell_fx_err = self._resolve_leg_orderbook_fx(
                    opportunity.sell_exchange, sell_raw_symbol, now_dt=now_fx_dt
                )
            if buy_fx_err:
                blockers.append(buy_fx_err)
            if sell_fx_err:
                blockers.append(sell_fx_err)
            if isinstance(buy_res, BaseException):
                if not isinstance(buy_res, Exception):
                    raise buy_res
                blockers.append(f"买入侧订单簿请求失败：{buy_leg}，{_exception_message(buy_res)}")
                buy_book = None
            elif buy_fx_err:
                buy_book = None
            else:
                buy_book = _normalize_orderbook_units(
                    buy_res,
                    exchange=opportunity.buy_exchange,
                    market_type=opportunity.buy_market_type,
                    contract_size_multiplier=opportunity.buy_contract_size_multiplier,
                    price_multiplier=opportunity.buy_price_multiplier,
                    original_quote_currency=buy_quote_ccy,
                    usdc_usdt_fx=buy_fx_rate,
                )
            if isinstance(sell_res, BaseException):
                if not isinstance(sell_res, Exception):
                    raise sell_res
                blockers.append(f"卖出侧订单簿请求失败：{sell_leg}，{_exception_message(sell_res)}")
                sell_book = None
            elif sell_fx_err:
                sell_book = None
            else:
                sell_book = _normalize_orderbook_units(
                    sell_res,
                    exchange=opportunity.sell_exchange,
                    market_type=opportunity.sell_market_type,
                    contract_size_multiplier=opportunity.sell_contract_size_multiplier,
                    price_multiplier=opportunity.sell_price_multiplier,
                    original_quote_currency=sell_quote_ccy,
                    usdc_usdt_fx=sell_fx_rate,
                )

            if not blockers:
                if buy_book is None or not buy_book.asks:
                    blockers.append(f"买入侧订单簿不可用：{buy_leg}")
                if sell_book is None or not sell_book.bids:
                    blockers.append(f"卖出侧订单簿不可用：{sell_leg}")
            if blockers or buy_book is None or sell_book is None or not buy_book.asks or not sell_book.bids:
                return NotionalLadderResult(
                    ok=False,
                    fetched_at_ms=fetched_at_ms,
                    price_band_pct=band_pct,
                    buy_depth_usdt=None,
                    sell_depth_usdt=None,
                    min_depth_usdt=None,
                    buy_book_age_ms=None,
                    sell_book_age_ms=None,
                    max_positive_edge_usdt=0.0,
                    tiers=(),
                    blockers=tuple(blockers),
                    warnings=tuple(warnings),
                    top_open_pct=None,
                )

            now_dt = datetime.now(UTC)
            fetched_at_ms = int(now_dt.timestamp() * 1000)
            buy_age_ms = max(0, int((now_dt - buy_book.timestamp).total_seconds() * 1000))
            sell_age_ms = max(0, int((now_dt - sell_book.timestamp).total_seconds() * 1000))
            cost = _cost_pct(opportunity)
            funding_edge = funding_edge_pct(opportunity)
            # 同一次 depth20 顶档作为严格零滑点基准，采用中点分母与 spread_engine 严格对齐（消除买侧分母正偏）
            top_buy_ask = buy_book.asks[0].price
            top_sell_bid = sell_book.bids[0].price
            top_open_pct = (
                midpoint_spread_pct(top_buy_ask, top_sell_bid)
                if top_buy_ask > 0 and top_sell_bid > 0
                else None
            )
            tiers: list[NotionalTierEvaluation] = []
            buy_depth_usdt = 0.0
            sell_depth_usdt = 0.0
            for notional in normalized_notionals:
                buy_fill = _fill_quote_notional(buy_book.asks, notional, side="ask", band_pct=band_pct)
                sell_fill = _fill_quote_notional(sell_book.bids, notional, side="bid", band_pct=band_pct)
                buy_depth_usdt = buy_fill.depth_usdt
                sell_depth_usdt = sell_fill.depth_usdt
                fully_filled = (
                    buy_fill.filled_usdt + EPSILON >= notional
                    and sell_fill.filled_usdt + EPSILON >= notional
                )
                exec_open: float | None = None
                slip_loss: float | None = None
                spread_net_edge: float | None = None
                net_edge: float | None = None
                if buy_fill.vwap is not None and sell_fill.vwap is not None and buy_fill.vwap > 0:
                    exec_open = midpoint_spread_pct(buy_fill.vwap, sell_fill.vwap)
                    slip_loss = max(0.0, top_open_pct - exec_open) if top_open_pct is not None else 0.0
                    spread_net_edge = exec_open - cost
                    net_edge = spread_net_edge + funding_edge
                tiers.append(
                    NotionalTierEvaluation(
                        notional_usdt=notional,
                        buy_filled_usdt=buy_fill.filled_usdt,
                        sell_filled_usdt=sell_fill.filled_usdt,
                        fully_filled=fully_filled,
                        buy_vwap=buy_fill.vwap,
                        sell_vwap=sell_fill.vwap,
                        executable_open_pct=exec_open,
                        slippage_loss_pct=slip_loss,
                        cost_pct=cost,
                        funding_edge_pct=funding_edge,
                        net_edge_pct=net_edge,
                        spread_net_edge_pct=spread_net_edge,
                    )
                )
            max_pos_usdt = _max_positive_edge_notional(
                buy_book.asks, sell_book.bids, band_pct=band_pct, cost_pct=cost
            )
            # 复用同一次获取的双腿完整盘口，免费计算反向 500U 档（买原卖腿 asks / 卖原买腿 bids）
            rev_ref_notional = min(normalized_notionals, key=lambda n: abs(n - 500.0)) if normalized_notionals else 500.0
            rev_buy_fill = _fill_quote_notional(sell_book.asks, rev_ref_notional, side="ask", band_pct=band_pct)
            rev_sell_fill = _fill_quote_notional(buy_book.bids, rev_ref_notional, side="bid", band_pct=band_pct)
            rev_fully_filled = (
                rev_buy_fill.filled_usdt + EPSILON >= rev_ref_notional
                and rev_sell_fill.filled_usdt + EPSILON >= rev_ref_notional
                and rev_buy_fill.vwap is not None
                and rev_sell_fill.vwap is not None
                and rev_buy_fill.vwap > 0
                and rev_sell_fill.vwap > 0
            )
            rev_min_depth = min(rev_buy_fill.depth_usdt, rev_sell_fill.depth_usdt)
            rev_top_buy_ask = sell_book.asks[0].price if (sell_book.asks and sell_book.asks[0].price > 0) else None
            rev_top_sell_bid = buy_book.bids[0].price if (buy_book.bids and buy_book.bids[0].price > 0) else None
            buy_bids_top = tuple(
                (lvl.price, lvl.size)
                for lvl in sorted(buy_book.bids, key=lambda x: x.price, reverse=True)[:20]
                if math.isfinite(lvl.price) and lvl.price > 0 and math.isfinite(lvl.size) and lvl.size > 0
            )
            sell_asks_top = tuple(
                (lvl.price, lvl.size)
                for lvl in sorted(sell_book.asks, key=lambda x: x.price)[:20]
                if math.isfinite(lvl.price) and lvl.price > 0 and math.isfinite(lvl.size) and lvl.size > 0
            )
            result = NotionalLadderResult(
                ok=True,
                fetched_at_ms=fetched_at_ms,
                price_band_pct=band_pct,
                buy_depth_usdt=buy_depth_usdt,
                sell_depth_usdt=sell_depth_usdt,
                min_depth_usdt=min(buy_depth_usdt, sell_depth_usdt),
                buy_book_age_ms=buy_age_ms,
                sell_book_age_ms=sell_age_ms,
                max_positive_edge_usdt=max_pos_usdt,
                tiers=tuple(tiers),
                blockers=(),
                warnings=tuple(warnings),
                reverse_ref_notional_usdt=rev_ref_notional,
                reverse_buy_vwap=rev_buy_fill.vwap,
                reverse_sell_vwap=rev_sell_fill.vwap,
                reverse_fully_filled=rev_fully_filled,
                reverse_min_depth_usdt=rev_min_depth,
                top_open_pct=round(top_open_pct, 4) if top_open_pct is not None else None,
                top_buy_ask=top_buy_ask if top_buy_ask > 0 else None,
                top_sell_bid=top_sell_bid if top_sell_bid > 0 else None,
                reverse_top_buy_ask=rev_top_buy_ask,
                reverse_top_sell_bid=rev_top_sell_bid,
                buy_bids_top=buy_bids_top,
                sell_asks_top=sell_asks_top,
            )
            if self.ladder_cache_ttl_seconds > 0:
                self._ladder_cache[cache_key] = (monotonic(), result)
                self._ladder_cache.move_to_end(cache_key)
                while len(self._ladder_cache) > _LADDER_CACHE_MAX_ENTRIES:
                    self._ladder_cache.popitem(last=False)
            return result

        if force_refresh:
            return _apply_funding_override(await _compute(), funding_edge_override_pct)

        task = asyncio.create_task(_compute())
        task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        self._ladder_flights[cache_key] = task
        try:
            return _apply_funding_override(await asyncio.shield(task), funding_edge_override_pct)
        finally:
            if self._ladder_flights.get(cache_key) is task:
                self._ladder_flights.pop(cache_key, None)

    async def validate(
        self,
        opportunity: Opportunity,
        risk_settings: RiskSettings,
        card_settings: AstroCardSettings | None = None,
        override_notional_usdt: float | None = None,
    ) -> DepthValidationResult:
        target = _target_notional(risk_settings)
        required_depth = _required_depth_usdt(risk_settings)
        band_pct = risk_settings.orderbook_depth_band_pct
        blockers: list[str] = []
        warnings: list[str] = []
        buy_adapter = self.adapters.get(opportunity.buy_exchange.lower())
        sell_adapter = self.adapters.get(opportunity.sell_exchange.lower())
        if buy_adapter is None:
            blockers.append(f"{opportunity.buy_exchange} 订单簿适配器不可用")
        if sell_adapter is None:
            blockers.append(f"{opportunity.sell_exchange} 订单簿适配器不可用")
        if blockers:
            return self._result(
                opportunity,
                target,
                required_depth,
                band_pct,
                blockers=blockers,
                warnings=warnings,
            )

        buy_book = None
        sell_book = None
        buy_raw_symbol = opportunity.buy_raw_symbol or opportunity.symbol
        sell_raw_symbol = opportunity.sell_raw_symbol or opportunity.symbol
        buy_leg = market_leg_label(
            opportunity.buy_exchange,
            opportunity.buy_market_type,
            buy_raw_symbol,
            opportunity.symbol,
        )
        sell_leg = market_leg_label(
            opportunity.sell_exchange,
            opportunity.sell_market_type,
            sell_raw_symbol,
            opportunity.symbol,
        )
        buy_res, sell_res = await self._fetch_both_books(
            opportunity, buy_adapter, sell_adapter, timeout_seconds=self.leg_timeout_seconds
        )
        now_fx_dt = datetime.now(UTC)
        buy_already_norm = isinstance(buy_res, OrderBookSnapshot) and bool(buy_res.price_multiplier_applied)
        sell_already_norm = isinstance(sell_res, OrderBookSnapshot) and bool(sell_res.price_multiplier_applied)
        if buy_already_norm:
            buy_quote_ccy, buy_fx_rate, buy_fx_err = "USDT", 1.0, None
        else:
            buy_quote_ccy, buy_fx_rate, buy_fx_err = self._resolve_leg_orderbook_fx(
                opportunity.buy_exchange, buy_raw_symbol, now_dt=now_fx_dt
            )
        if sell_already_norm:
            sell_quote_ccy, sell_fx_rate, sell_fx_err = "USDT", 1.0, None
        else:
            sell_quote_ccy, sell_fx_rate, sell_fx_err = self._resolve_leg_orderbook_fx(
                opportunity.sell_exchange, sell_raw_symbol, now_dt=now_fx_dt
            )
        if buy_fx_err:
            blockers.append(buy_fx_err)
        if sell_fx_err:
            blockers.append(sell_fx_err)
        if isinstance(buy_res, BaseException):
            if not isinstance(buy_res, Exception):
                raise buy_res
            blockers.append(
                f"买入侧订单簿请求失败："
                f"{buy_leg}，{_exception_message(buy_res)}"
            )
        elif not buy_fx_err:
            buy_book = _normalize_orderbook_units(
                buy_res,
                exchange=opportunity.buy_exchange,
                market_type=opportunity.buy_market_type,
                contract_size_multiplier=opportunity.buy_contract_size_multiplier,
                price_multiplier=opportunity.buy_price_multiplier,
                original_quote_currency=buy_quote_ccy,
                usdc_usdt_fx=buy_fx_rate,
            )
        if isinstance(sell_res, BaseException):
            if not isinstance(sell_res, Exception):
                raise sell_res
            blockers.append(
                f"卖出侧订单簿请求失败："
                f"{sell_leg}，{_exception_message(sell_res)}"
            )
        elif not sell_fx_err:
            sell_book = _normalize_orderbook_units(
                sell_res,
                exchange=opportunity.sell_exchange,
                market_type=opportunity.sell_market_type,
                contract_size_multiplier=opportunity.sell_contract_size_multiplier,
                price_multiplier=opportunity.sell_price_multiplier,
                original_quote_currency=sell_quote_ccy,
                usdc_usdt_fx=sell_fx_rate,
            )
        if blockers:
            return self._result(
                opportunity,
                target,
                required_depth,
                band_pct,
                blockers=blockers,
                warnings=warnings,
            )

        if buy_book is None:
            blockers.append(f"买入侧订单簿不可用：{buy_leg}")
        if sell_book is None:
            blockers.append(f"卖出侧订单簿不可用：{sell_leg}")
        if blockers:
            return self._result(
                opportunity,
                target,
                required_depth,
                band_pct,
                blockers=blockers,
                warnings=warnings,
            )

        buy_fill = _fill_quote_notional(
            buy_book.asks,
            target,
            side="ask",
            band_pct=band_pct,
        )
        sell_fill = _fill_quote_notional(
            sell_book.bids,
            target,
            side="bid",
            band_pct=band_pct,
        )
        min_depth = min(buy_fill.depth_usdt, sell_fill.depth_usdt)
        if required_depth > 0 and buy_fill.depth_usdt + EPSILON < required_depth:
            blockers.append(
                f"买入侧 {band_pct:.3f}% 价格带深度不足："
                f"{buy_fill.depth_usdt:.2f}/{required_depth:.2f} USDT"
            )
        if required_depth > 0 and sell_fill.depth_usdt + EPSILON < required_depth:
            blockers.append(
                f"卖出侧 {band_pct:.3f}% 价格带深度不足："
                f"{sell_fill.depth_usdt:.2f}/{required_depth:.2f} USDT"
            )
        if buy_fill.filled_usdt + EPSILON < target:
            blockers.append(
                f"买入侧 {band_pct:.3f}% 价格带内可成交金额不足："
                f"{buy_fill.filled_usdt:.2f}/{target:.2f} USDT"
            )
        if sell_fill.filled_usdt + EPSILON < target:
            blockers.append(
                f"卖出侧 {band_pct:.3f}% 价格带内可成交金额不足："
                f"{sell_fill.filled_usdt:.2f}/{target:.2f} USDT"
            )

        executable_open = None
        effective_edge = None
        slippage_loss = None
        cost = None
        funding_edge = None
        slippage_buffer = None
        if buy_fill.vwap is not None and sell_fill.vwap is not None:
            executable_open = midpoint_spread_pct(buy_fill.vwap, sell_fill.vwap)
            cost = _cost_pct(opportunity)
            funding_edge = funding_edge_pct(opportunity)
            slippage_buffer = risk_settings.signal_slippage_buffer_pct
            effective_edge = (
                executable_open
                - cost
                + funding_edge
                - slippage_buffer
            )
            slippage_loss = opportunity.open_spread_pct - executable_open
            if effective_edge + EPSILON < risk_settings.min_effective_open_pct:
                blockers.append(
                    f"实际可成交有效收益 {effective_edge:.3f}% "
                    f"低于最低要求 {risk_settings.min_effective_open_pct:.3f}%"
                )

        return DepthValidationResult(
            passed=not blockers,
            target_notional_usdt=target,
            required_depth_usdt=required_depth,
            price_band_pct=band_pct,
            buy_depth_usdt=buy_fill.depth_usdt,
            sell_depth_usdt=sell_fill.depth_usdt,
            min_depth_usdt=min_depth,
            buy_filled_usdt=buy_fill.filled_usdt,
            sell_filled_usdt=sell_fill.filled_usdt,
            buy_vwap=buy_fill.vwap,
            sell_vwap=sell_fill.vwap,
            quoted_open_pct=opportunity.open_spread_pct,
            executable_open_pct=executable_open,
            cost_pct=cost,
            funding_edge_pct=funding_edge,
            slippage_buffer_pct=slippage_buffer,
            effective_executable_edge_pct=effective_edge,
            slippage_loss_pct=slippage_loss,
            blockers=blockers,
            warnings=warnings,
        )

    def _result(
        self,
        opportunity: Opportunity,
        target: float,
        required_depth: float,
        band_pct: float,
        blockers: list[str],
        warnings: list[str],
    ) -> DepthValidationResult:
        return DepthValidationResult(
            passed=False,
            target_notional_usdt=target,
            required_depth_usdt=required_depth,
            price_band_pct=band_pct,
            buy_depth_usdt=None,
            sell_depth_usdt=None,
            min_depth_usdt=None,
            buy_filled_usdt=0,
            sell_filled_usdt=0,
            buy_vwap=None,
            sell_vwap=None,
            quoted_open_pct=opportunity.open_spread_pct,
            executable_open_pct=None,
            effective_executable_edge_pct=None,
            slippage_loss_pct=None,
            blockers=blockers,
            warnings=warnings,
        )
