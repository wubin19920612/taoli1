"""Web Astro 卡片只读投影层（单请求纯内存计算，零额外 HTTP，零 ccxt）。

复用 mobile_summary.py 的底层行情解析与价差纯函数，并扩展：
- 双腿成本/现价名义拆分与单腿口径占用率
- 溢价指数与来源分级
- 实时费率、净小时费率与最近结算倒计时
- 多/空方向逐仓理论强平缓冲估算（显式标「理论估」）
- 市场级 ADL 启发式代理（代入卡面杠杆，显式标「市场代理」）
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from functools import cache, lru_cache
from math import isfinite
from time import monotonic
from types import SimpleNamespace
from typing import Any

from app.api.routes_instruments import _market_age_seconds, _risk_settings
from app.models.funding_arbitrage import FundingArbitrageSettings
from app.models.market import MarketSnapshot, MarketType
from app.models.settings import FeeSettings
from app.models.web_astro_cards import (
    AdlLevel,
    AstroStepTier,
    LiqLegSource,
    LiqLevel,
    PremiumSource,
    WebAstroCard,
    WebAstroCardRiskMetrics,
    WebAstroIntervalTransition,
    WebAstroSpreadRationality,
)
from app.services.liq_stress_model import (
    compute_card_isolated_spread_limit,
    extract_canonical_base_and_multiplier,
)
from app.services.arb_regime_analyzer import (
    RollingPremiumFundingMemory,
    resolve_effective_leg_premium,
)
from app.services.astro_card_core import check_delete_eligibility, config_fingerprint, is_infinity_raw
from app.services.astro_card_live_bbo import SUPPORTED_EXCHANGES as LIVE_BBO_EXCHANGES
from app.services.astro_thresholds import effective_ratio_scale
from app.services.binance_tradfi_schedule import BinanceTradingScheduleSnapshot
from app.services.funding_arbitrage import _adl_level, _adl_risk_score
from app.services.triage_equilibrium import (
    TIMELINE_HORIZON_HOURS,
    _extract_transition_switch_spec,
    _leg_fee_pct,
    _notional_weights,
    compute_spread_rationality,
    project_leg_funding,
)
from app.services.mobile_summary import (
    EXCHANGE_LABELS,
    _card_leg_dex,
    card_amounts,
    condition,
    difference,
    executable_price,
    legs_for,
    market_lookup,
    number,
    positive,
    ratio_mode,
    resolve_step_conditions,
    spread_pct,
    text_field,
)


@lru_cache(maxsize=32)
def _funding_arb_settings_for_leverage(leverage: int) -> FundingArbitrageSettings:
    """缓存按杠杆索引的只读 FundingArbitrageSettings，避免热路径每卡每次轮询重复 Pydantic 校验。"""
    safe_lev = 1 if isinstance(leverage, bool) or leverage < 1 else int(leverage)
    return FundingArbitrageSettings(leverage=safe_lev)


DISPLAY_STALE_GRACE_SECONDS = 180.0
WS_BOOK_UPSTREAM_MAX_AGE_SECONDS = 120.0


def _ensure_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _timestamp_age_seconds(ts: datetime, now_dt: datetime) -> float:
    return max(0.0, (now_dt - _ensure_utc(ts)).total_seconds())


def is_market_display_fresh(
    market: MarketSnapshot,
    now_dt: datetime,
    stale_after: float,
    *,
    max_ws_upstream_age: float = WS_BOOK_UPSTREAM_MAX_AGE_SECONDS,
) -> tuple[bool, float]:
    """展示新鲜度判定（与 routes_triage 同源，严禁用于 Safe Close 等交易写风控门禁）。

    - 核查采集/本地到达时间 received_age <= stale_after（确保连接与采集存活）；
    - 对增量 WS 盘口流（quote_kind == "book" 且存在 upstream_timestamp），放宽
      upstream_age <= max(stale_after, 120.0)，消除清淡盘口 31s-120s 死亡闪烁窗。
    """
    received_age = _timestamp_age_seconds(market.timestamp, now_dt)
    if received_age > stale_after:
        return False, received_age
    if market.upstream_timestamp is not None:
        upstream_age = _timestamp_age_seconds(market.upstream_timestamp, now_dt)
        limit = max(stale_after, max_ws_upstream_age) if market.quote_kind == "book" else stale_after
        if upstream_age > limit:
            return False, upstream_age
    return True, received_age


def _market_display_age_seconds(market: MarketSnapshot, now: datetime) -> float:
    """展示选路新鲜度：已叠加非估算实时 book_timestamp 时参考 min(book_age, upstream_age)。

    严禁用于 Safe Close 等交易写风控门禁；风控与 stale 标记仍以底表 _market_age_seconds 为准。
    """
    upstream_age = _market_age_seconds(market, now)
    if (
        market.book_timestamp is not None
        and not market.is_estimated
        and market.quote_kind == "book"
    ):
        book_age = max(0.0, (now - _ensure_utc(market.book_timestamp)).total_seconds())
        return min(upstream_age, book_age)
    return upstream_age


def _fx_factors_for_overlay(row: MarketSnapshot, current_now: datetime) -> tuple[float, float] | None:
    """严格保真 quote_conversion_bid/ask；非 USDT 计价缺失有效转换源或汇率已过期时 fail-closed 返回 None。"""
    original_quote = (row.original_quote_currency or "").strip().upper()
    requires_fx = original_quote not in ("", "USDT")
    if requires_fx and not row.quote_conversion_source:
        return None
    if row.quote_conversion_source:
        if (
            row.quote_conversion_valid_until is not None
            and _ensure_utc(row.quote_conversion_valid_until) <= current_now
        ):
            return None
        fx_bid = positive(row.quote_conversion_bid)
        fx_ask = positive(row.quote_conversion_ask)
        if fx_bid is None or fx_ask is None or not (0.5 < fx_bid <= fx_ask < 1.5):
            return None
        return fx_bid, fx_ask
    return 1.0, 1.0


def _scaled_overlay_prices(
    row: MarketSnapshot,
    raw_bid: float | None,
    raw_ask: float | None,
    *,
    current_now: datetime,
) -> tuple[float, float, float] | None:
    if (
        raw_bid is None
        or raw_ask is None
        or not isfinite(raw_bid)
        or not isfinite(raw_ask)
        or not (0 < raw_bid < raw_ask)
    ):
        return None
    alias_mult = positive(row.symbol_alias_price_multiplier) or 1.0
    fx = _fx_factors_for_overlay(row, current_now)
    if fx is None:
        return None
    fx_bid, fx_ask = fx
    adj_bid = raw_bid * alias_mult * fx_bid
    adj_ask = raw_ask * alias_mult * fx_ask
    if not (isfinite(adj_bid) and isfinite(adj_ask) and 0 < adj_bid < adj_ask):
        return None
    return adj_bid, adj_ask, alias_mult


def _scaled_overlay_size(raw_size: float | None, *, multiplier: float, alias_mult: float) -> float | None:
    if isinstance(raw_size, bool) or raw_size is None or not isfinite(raw_size) or raw_size <= 0:
        return None
    scaled = raw_size * multiplier / alias_mult
    if not isfinite(scaled) or scaled <= 0:
        return None
    return scaled


def apply_live_bbo_overlay(
    row: MarketSnapshot,
    *,
    app_state: Any,
    now: datetime,
    stale_after: float | None = None,
) -> MarketSnapshot:
    """在 validator.annotate 之后叠加 Layer 1 (Gate/HL WS) 或 Layer 2 (CEX 增量 BBO)。

    铁律：
    - 绝不回写 SnapshotStore，绝不触发 HTTP；
    - 绝不篡改 row.timestamp 与 row.upstream_timestamp（保真底层资费/标价年龄）；
    - 严格保真 symbol_alias_price_multiplier、quote_conversion_bid/ask 与合约乘数；
    - 同源时钟比较防旧数据倒盖；估算/参考快照允许真实可执行 book 直接升级。
    """
    try:
        current_now = _ensure_utc(now)
        # 允许底表处于安全宽限期内且实时 BBO 鲜活时继续叠加盘口，严禁篡改底层 timestamp/upstream_timestamp
        if stale_after is not None:
            overlay_grace_max = max(stale_after * 4.0, DISPLAY_STALE_GRACE_SECONDS)
            if _market_age_seconds(row, current_now) > overlay_grace_max:
                return row

        exchange = (row.exchange or "").strip().lower()
        row_is_estimated = bool(
            row.is_estimated
            or row.quote_kind != "book"
            or row.quote_time_source == "received_batch"
        )
        baseline_book_ts = (
            _ensure_utc(row.book_timestamp)
            if row.book_timestamp is not None
            else (
                _ensure_utc(row.upstream_timestamp)
                if row.upstream_timestamp is not None
                else None
            )
        )
        baseline_local_ts = _ensure_utc(row.timestamp)

        # Layer 1-A: Gate WS 内存直读
        if exchange == "gate":
            gate_rt = getattr(app_state, "gate_bbo_runtime", None)
            get_fresh = getattr(gate_rt, "get_fresh", None)
            if not callable(get_fresh):
                return row
            bbo = get_fresh(row.market_type.value, row.raw_symbol)
            if bbo is None:
                return row
            raw_bid, raw_bid_size, raw_ask, raw_ask_size, stamp_ms, _, _ = bbo
            quote_time = datetime.fromtimestamp(stamp_ms / 1000.0, tz=UTC)
            if stale_after is not None and max(0.0, (current_now - quote_time).total_seconds()) > stale_after:
                return row
            if not row_is_estimated:
                compare_base = baseline_book_ts or baseline_local_ts
                if quote_time <= compare_base:
                    return row
            prices = _scaled_overlay_prices(row, raw_bid, raw_ask, current_now=current_now)
            if prices is None:
                return row
            adj_bid, adj_ask, alias_mult = prices
            if row.market_type == MarketType.FUTURE:
                scale = positive(row.contract_size_multiplier)
                if scale is None:
                    return row  # fail-closed，与 GateAdapter._bbo_fields 保持一致
                allow_unknown_size = True
            else:
                scale = 1.0
                allow_unknown_size = False
            if raw_bid_size is None:
                if not allow_unknown_size:
                    return row
                adj_bid_size = None
            else:
                adj_bid_size = _scaled_overlay_size(raw_bid_size, multiplier=scale, alias_mult=alias_mult)
                if adj_bid_size is None:
                    return row
            if raw_ask_size is None:
                if not allow_unknown_size:
                    return row
                adj_ask_size = None
            else:
                adj_ask_size = _scaled_overlay_size(raw_ask_size, multiplier=scale, alias_mult=alias_mult)
                if adj_ask_size is None:
                    return row
            return row.model_copy(
                update={
                    "bid": adj_bid,
                    "ask": adj_ask,
                    "bid_size": adj_bid_size,
                    "ask_size": adj_ask_size,
                    "book_timestamp": quote_time,
                    "quote_time_source": "ws",
                    "quote_kind": "book",
                    "is_estimated": False,
                    "estimated_fields": [],
                }
            )

        # Layer 1-B: Hyperliquid WS 内存直读（仅永续，严格保留 DEX 与 raw_symbol，零 REST）
        if exchange == "hyperliquid":
            if row.market_type != MarketType.FUTURE or not row.raw_symbol:
                return row
            hl_stream = getattr(app_state, "hyperliquid_bbo_stream", None)
            if hl_stream is not None and getattr(hl_stream, "_connected", None) is False:
                if row.quote_kind == "book" and "WS bbo" in (row.data_source or ""):
                    # WS 断连期间仅降级副本的 quote_kind 以立刻终止增量 WS 保活，不篡改底表时间戳
                    return row.model_copy(update={"quote_kind": "reference"})
                return row
            get_fresh = getattr(hl_stream, "get_fresh", None)
            if not callable(get_fresh):
                return row
            bbo = get_fresh(row.raw_symbol)
            if bbo is None:
                return row
            raw_bid, raw_bid_size, raw_ask, raw_ask_size, exchange_time_ms, _ = bbo
            quote_time = datetime.fromtimestamp(exchange_time_ms / 1000.0, tz=UTC)
            if stale_after is not None:
                hl_ws_limit = max(stale_after, WS_BOOK_UPSTREAM_MAX_AGE_SECONDS)
                if max(0.0, (current_now - quote_time).total_seconds()) > hl_ws_limit:
                    return row
            if not row_is_estimated:
                compare_base = baseline_book_ts or baseline_local_ts
                if quote_time <= compare_base:
                    return row
            prices = _scaled_overlay_prices(row, raw_bid, raw_ask, current_now=current_now)
            if prices is None:
                return row
            adj_bid, adj_ask, alias_mult = prices
            adj_bid_size = _scaled_overlay_size(raw_bid_size, multiplier=1.0, alias_mult=alias_mult)
            adj_ask_size = _scaled_overlay_size(raw_ask_size, multiplier=1.0, alias_mult=alias_mult)
            if adj_bid_size is None or adj_ask_size is None:
                return row
            return row.model_copy(
                update={
                    "bid": adj_bid,
                    "ask": adj_ask,
                    "bid_size": adj_bid_size,
                    "ask_size": adj_ask_size,
                    "book_timestamp": quote_time,
                    "quote_time_source": "upstream",
                    "quote_kind": "book",
                    "is_estimated": False,
                    "estimated_fields": [],
                }
            )

        # Layer 2: 按需轻量 CEX BBO 缓存直读（零 HTTP）
        if exchange in LIVE_BBO_EXCHANGES and row.raw_symbol:
            live_bbo = getattr(app_state, "astro_card_live_bbo", None)
            get_fresh = getattr(live_bbo, "get_fresh", None)
            if not callable(get_fresh):
                return row
            quote = get_fresh(exchange, row.market_type.value, row.raw_symbol)
            if quote is None:
                return row
            overlay_upstream = (
                _ensure_utc(quote.upstream_timestamp)
                if quote.upstream_timestamp is not None
                else None
            )
            overlay_fetched = _ensure_utc(quote.fetched_at)
            overlay_ts = overlay_upstream or overlay_fetched
            if stale_after is not None and max(0.0, (current_now - overlay_ts).total_seconds()) > stale_after:
                return row
            if not row_is_estimated:
                if baseline_book_ts is not None and overlay_upstream is not None:
                    # 双方同为交易所时钟（Binance Future 优先比较 book_timestamp）
                    if overlay_upstream <= baseline_book_ts:
                        return row
                else:
                    # 原快照无交易所盘口时间（Binance Spot/Bybit/Aster）：同属本地时钟比较
                    if overlay_fetched <= baseline_local_ts:
                        return row
            prices = _scaled_overlay_prices(row, quote.bid, quote.ask, current_now=current_now)
            if prices is None:
                return row
            adj_bid, adj_ask, alias_mult = prices
            update: dict[str, Any] = {
                "bid": adj_bid,
                "ask": adj_ask,
                "book_timestamp": overlay_upstream or overlay_fetched,
                "quote_time_source": "upstream" if overlay_upstream is not None else "received",
                "quote_kind": "book",
                "is_estimated": False,
                "estimated_fields": [],
            }
            if quote.bid_size is not None:
                scaled_bs = _scaled_overlay_size(quote.bid_size, multiplier=1.0, alias_mult=alias_mult)
                if scaled_bs is not None:
                    update["bid_size"] = scaled_bs
            if quote.ask_size is not None:
                scaled_as = _scaled_overlay_size(quote.ask_size, multiplier=1.0, alias_mult=alias_mult)
                if scaled_as is not None:
                    update["ask_size"] = scaled_as
            return row.model_copy(update=update)
    except Exception:  # noqa: BLE001 - 任何叠加异常无感回退 SnapshotStore
        return row
    return row


def build_market_lookup_from_state(
    app_state: Any,
    risk_settings: Any,
    *,
    now: datetime | None = None,
    stale_after: float | None = None,
):
    """无需 FastAPI Request 即可构造与 mobile_summary 同源且叠加 Layer 1/2 实时 BBO 的行情查找函数。"""
    store = getattr(app_state, "snapshot_store", None)
    if store is None:
        return lambda _leg: []
    fake_request = SimpleNamespace(app=SimpleNamespace(state=app_state))
    base_lookup = market_lookup(fake_request, risk_settings)
    current_now = now or datetime.now(UTC)
    effective_stale = (
        float(stale_after)
        if stale_after is not None
        else float(getattr(risk_settings, "stale_after_seconds", 120.0) or 120.0)
    )

    @cache
    def lookup_with_overlay(leg):
        rows = base_lookup(leg)
        if not rows:
            return rows
        return [
            apply_live_bbo_overlay(
                row,
                app_state=app_state,
                now=current_now,
                stale_after=effective_stale,
            )
            for row in rows
        ]

    return lookup_with_overlay


async def load_risk_settings_from_state(app_state: Any):
    fake_request = SimpleNamespace(app=SimpleNamespace(state=app_state))
    return await _risk_settings(fake_request)


def _premium_metric_with_denoise(
    market: MarketSnapshot | None,
    *,
    memory: RollingPremiumFundingMemory | None,
    now: datetime,
) -> tuple[float | None, float | None, PremiumSource, bool]:
    """返回 `(effective_pct, raw_pct_if_denoised, premium_source, is_denoised)`。"""
    if market is None:
        return None, None, "missing", False
    if market.market_type == MarketType.SPOT:
        return 0.0, None, "spot_zero", False
    resolved = resolve_effective_leg_premium(
        market,
        memory=memory,
        now=now,
        denoise_instant=True,
    )
    if resolved.source == "exchange_premium":
        src: PremiumSource = "native"
    elif resolved.source == "mark_index":
        src = "mark_index_calc"
    elif resolved.source == "spot":
        src = "spot_zero"
    else:
        src = "missing"
    eff = round(float(resolved.effective_pct), 4) if (resolved.effective_pct is not None and isfinite(resolved.effective_pct)) else None
    raw = (
        round(float(resolved.raw_pct), 4)
        if (resolved.is_denoised and resolved.raw_pct is not None and isfinite(resolved.raw_pct))
        else None
    )
    return eff, raw, src, resolved.is_denoised


def _normalized_base_symbol(market: MarketSnapshot) -> str:
    sym = (market.symbol or "").strip().upper()
    for quote in ("USDT", "USDC", "USD"):
        if sym.endswith(quote) and len(sym) > len(quote):
            sym = sym[: -len(quote)]
            break
    for prefix in ("1000000", "100000", "10000", "1000"):
        if sym.startswith(prefix) and len(sym) > len(prefix):
            return sym[len(prefix) :]
    return sym


def _is_same_underlying_pair(a: MarketSnapshot, b: MarketSnapshot) -> bool:
    """判断两腿是否同底层标的（识别 asset_id 与常见 1000x 等价别名，异币对返回 False）。"""
    if a.asset_id and b.asset_id:
        return a.asset_id == b.asset_id
    if (a.symbol or "").strip().upper() == (b.symbol or "").strip().upper():
        return True
    return _normalized_base_symbol(a) == _normalized_base_symbol(b)


def _aligned_index_diff_pct(
    a: MarketSnapshot,
    b: MarketSnapshot,
    *,
    current_now: datetime,
) -> float | None:
    """同币永续双腿经 FX 同单位对齐后的两所现货指数差（MarketSnapshot.index_price 已含别名倍率）。"""
    if a.market_type != MarketType.FUTURE or b.market_type != MarketType.FUTURE:
        return None
    raw_idx_a = positive(a.index_price)
    raw_idx_b = positive(b.index_price)
    if raw_idx_a is None or raw_idx_b is None:
        return None
    fx_a = _fx_factors_for_overlay(a, current_now)
    fx_b = _fx_factors_for_overlay(b, current_now)
    if fx_a is None or fx_b is None:
        return None
    idx_a = raw_idx_a * 0.5 * (fx_a[0] + fx_a[1])
    idx_b = raw_idx_b * 0.5 * (fx_b[0] + fx_b[1])
    if idx_a <= 0 or idx_b <= 0 or max(idx_a, idx_b) / min(idx_a, idx_b) > 5.0:
        return None
    return 2.0 * (idx_b - idx_a) / (idx_b + idx_a) * 100.0


def _premium_metric(market: MarketSnapshot | None) -> tuple[float | None, PremiumSource]:
    if market is None:
        return None, "missing"
    if market.market_type == MarketType.SPOT:
        return 0.0, "spot_zero"
    if market.premium_index_pct is not None and isfinite(market.premium_index_pct):
        return round(float(market.premium_index_pct), 4), "native"
    mark = positive(market.mark_price)
    index = positive(market.index_price)
    if mark is not None and index is not None:
        return round((mark - index) / index * 100.0, 4), "mark_index_calc"
    return None, "missing"


def _hourly_funding_pct(market: MarketSnapshot | None) -> float | None:
    if market is None:
        return None
    if market.market_type == MarketType.SPOT:
        return 0.0
    rate = market.funding_rate_pct
    interval = market.funding_interval_hours
    if rate is None or not isfinite(rate) or interval is None or interval <= 0:
        return None
    return float(rate) / float(interval)


def _funding_bounds(market: MarketSnapshot | None) -> tuple[float | None, float | None]:
    if market is None or market.market_type == MarketType.SPOT:
        return None, None
    cap = (
        round(float(market.funding_cap_pct), 4)
        if market.funding_cap_pct is not None and isfinite(market.funding_cap_pct) and market.funding_cap_pct > 0
        else None
    )
    floor = (
        round(float(market.funding_floor_pct), 4)
        if market.funding_floor_pct is not None and isfinite(market.funding_floor_pct) and market.funding_floor_pct < 0
        else None
    )
    if cap is not None and floor is None:
        floor = -cap
    elif floor is not None and cap is None:
        cap = abs(floor)
    return cap, floor


def _mark_price(market: MarketSnapshot | None, fallback_side: str) -> float | None:
    if market is None:
        return None
    val = positive(market.mark_price)
    if val is not None:
        return val
    return executable_price(market, fallback_side)


_LIQ_LEVEL_ORDER: dict[LiqLevel, int] = {
    "safe": 0,
    "unknown": 1,
    "warn": 2,
    "danger": 3,
    "breached": 4,
}


def _worse_liq_level(left: LiqLevel, right: LiqLevel) -> LiqLevel:
    return left if _LIQ_LEVEL_ORDER[left] >= _LIQ_LEVEL_ORDER[right] else right


def _level_from_account_mmr_and_stress(
    mmr_pct: float | None,
    *,
    stale: bool,
    is_gc: bool,
    stress: Any = None,
    cfg: Any = None,
) -> LiqLevel:
    """全仓无单仓 liq_price 时严禁伪造安全：完全由实盘账户 MMR 与 GC 双情景（对齐动态配置）决定。"""
    if stale or mmr_pct is None or not isfinite(mmr_pct):
        return "unknown"
    mmr_p1 = float(getattr(cfg, "mmr_p1_pct", 45.0))
    mmr_p0 = float(getattr(cfg, "mmr_p0_pct", 70.0))
    gc_a_p1 = float(getattr(cfg, "gc_scenario_a_p1_pct", 80.0))
    gc_a_p0 = float(getattr(cfg, "gc_scenario_a_p0_pct", 35.0))
    gc_b_p1 = float(getattr(cfg, "gc_spread_p1_pct", 15.0))
    gc_b_p0 = float(getattr(cfg, "gc_spread_p0_pct", 8.0))
    lvl: LiqLevel = "safe"
    if mmr_pct >= 100.0:
        lvl = "breached"
    elif mmr_pct >= mmr_p0:
        lvl = "danger"
    elif mmr_pct >= mmr_p1:
        lvl = "warn"
    if is_gc and stress is not None and getattr(stress, "exposure_direction", "empty") != "empty":
        if stress.exposure_direction == "breached":
            lvl = _worse_liq_level(lvl, "breached")
        else:
            up = getattr(stress, "scenario_a_up_pct", None)
            down = getattr(stress, "scenario_a_down_pct", None)
            sp = getattr(stress, "scenario_b_account_spread_pct", None)
            if up is not None:
                if up < gc_a_p0:
                    lvl = _worse_liq_level(lvl, "danger")
                elif up < gc_a_p1:
                    lvl = _worse_liq_level(lvl, "warn")
            if down is not None:
                d_abs = abs(down)
                if d_abs < gc_a_p0:
                    lvl = _worse_liq_level(lvl, "danger")
                elif d_abs < gc_a_p1:
                    lvl = _worse_liq_level(lvl, "warn")
            if sp is not None:
                if sp < gc_b_p0:
                    lvl = _worse_liq_level(lvl, "danger")
                elif sp < gc_b_p1:
                    lvl = _worse_liq_level(lvl, "warn")
    return lvl


def _level_from_live_dist(dist: float | None, *, stale: bool, cfg: Any = None) -> LiqLevel:
    if stale or dist is None or not isfinite(dist):
        return "unknown"
    p0 = float(getattr(cfg, "liq_dist_p0_pct", 8.0))
    p1 = float(getattr(cfg, "liq_dist_p1_pct", 15.0))
    if dist <= 0.0:
        return "breached"
    if dist <= p0:
        return "danger"
    if dist <= p1:
        return "warn"
    return "safe"


def _market_maintenance_rate_pct(market: MarketSnapshot | None, fallback_pct: float) -> float:
    """零成本复用 SnapshotStore 上已有的 maintenance_rate，缺失回退 est_mmr_pct。"""
    if market is not None:
        raw = getattr(market, "maintenance_rate", None)
        if isinstance(raw, (int, float)) and isfinite(raw) and 0.0 < float(raw) < 1.0:
            return round(float(raw) * 100.0, 4)
    return fallback_pct


def _match_live_leg(
    liq_risk_monitor: Any,
    *,
    raw_ex: str,
    leg: Any,
    market: MarketSnapshot | None,
    dex: str | None,
    side: str,
) -> Any:
    if liq_risk_monitor is None or leg is None:
        return None
    match_fn = getattr(liq_risk_monitor, "match_leg_position", None)
    if not callable(match_fn):
        return None
    raw_ex_low = (raw_ex or "").strip().lower()
    if raw_ex_low.startswith("gc-"):
        ex = "gate_crossex"
        sub_ex = leg.exchange
    else:
        ex = leg.exchange
        sub_ex = leg.exchange
    raw_sym = (market.raw_symbol if market is not None and market.raw_symbol else leg.symbol) or ""
    base, mult = extract_canonical_base_and_multiplier(raw_sym)
    if not base:
        return None
    return match_fn(
        exchange=ex,
        sub_exchange=sub_ex,
        canonical_base=base,
        multiplier=mult,
        side=side,
        dex=dex if sub_ex == "hyperliquid" else None,
    )


def _build_risk_metrics(
    *,
    holding: bool,
    leverage: int | None,
    qty_a: float,
    qty_b: float,
    avg_a: float | None,
    avg_b: float | None,
    mark_a: float | None,
    mark_b: float | None,
    leg_a_is_future: bool,
    leg_b_is_future: bool,
    market_a: MarketSnapshot | None,
    market_b: MarketSnapshot | None,
    open_now: float | None,
    close_now: float | None,
    funding_diff: float | None,
    est_mmr_pct: float,
    buy_ex: str = "",
    sell_ex: str = "",
    leg_a: Any = None,
    leg_b: Any = None,
    dex_a: str | None = None,
    dex_b: str | None = None,
    leg_a_mark_notional: float | None = None,
    leg_b_mark_notional: float | None = None,
    liq_risk_monitor: Any = None,
) -> WebAstroCardRiskMetrics:
    liq_px_a = liq_px_b = None
    liq_dist_a = liq_dist_b = None
    usage_a = usage_b = None
    liq_source_a: LiqLegSource = "spot_exempt" if not leg_a_is_future else "missing"
    liq_source_b: LiqLegSource = "spot_exempt" if not leg_b_is_future else "missing"
    margin_mode_a: str | None = None
    margin_mode_b: str | None = None
    live_mmr_a: float | None = None
    live_mmr_b: float | None = None
    acct_mmr_a: float | None = None
    acct_mmr_b: float | None = None
    acct_label_a: str | None = None
    acct_label_b: str | None = None
    acct_stale_a = False
    acct_stale_b = False
    gc_stress_obj: Any = None
    gc_card_notional = 0.0
    gc_card_short_mmr: float | None = None
    inflation_warn = False
    any_live_hit = False
    any_theoretical_hit = False
    leg_levels: list[LiqLevel] = []

    if holding:
        # 逐腿检查：现货腿豁免；永续持仓腿优先 6 元组实盘叠加，未命中则诚实回退理论估
        leg_specs = (
            ("a", "long", leg_a_is_future, qty_a, avg_a, mark_a, market_a, buy_ex, leg_a, dex_a, leg_a_mark_notional),
            ("b", "short", leg_b_is_future, qty_b, avg_b, mark_b, market_b, sell_ex, leg_b, dex_b, leg_b_mark_notional),
        )
        for tag, side, is_fut, qty, avg_px, mark_px, mkt, raw_ex, leg_obj, dex_val, mark_ntl in leg_specs:
            if not is_fut or qty <= 0.0:
                continue
            matched = _match_live_leg(
                liq_risk_monitor,
                raw_ex=raw_ex,
                leg=leg_obj,
                market=mkt,
                dex=dex_val,
                side=side,
            )
            if matched is not None:
                any_live_hit = True
                pos = matched.position
                acct = matched.account
                is_gc_leg = acct.exchange == "gate_crossex"
                if is_gc_leg and matched.stress is not None:
                    gc_stress_obj = matched.stress
                    gc_card_notional += (pos.notional_usd or mark_ntl or 0.0) if side == "short" else 0.0
                    if side == "short" and pos.position_mmr_pct is not None and pos.position_mmr_pct > 0.0:
                        gc_card_short_mmr = pos.position_mmr_pct / 100.0
                monitor_cfg = getattr(liq_risk_monitor, "config", None)
                if pos.liq_price is not None and pos.liq_dist_pct is not None:
                    src: LiqLegSource = "live"
                    l_px = pos.liq_price
                    l_dist = pos.liq_dist_pct
                    leg_lvl = _level_from_live_dist(l_dist, stale=matched.stale, cfg=monitor_cfg)
                    if pos.margin_mode == "cross":
                        acct_lvl = _level_from_account_mmr_and_stress(
                            acct.mmr_usage_pct,
                            stale=matched.stale,
                            is_gc=is_gc_leg,
                            stress=matched.stress,
                            cfg=monitor_cfg,
                        )
                        leg_lvl = _worse_liq_level(leg_lvl, acct_lvl)
                else:
                    # 全仓无单仓 liq_price：严禁标安全，统一标 live_cross_shared 并绑定所属账户 MMR
                    src = "live_cross_shared"
                    l_px = None
                    l_dist = None
                    leg_lvl = _level_from_account_mmr_and_stress(
                        acct.mmr_usage_pct,
                        stale=matched.stale,
                        is_gc=is_gc_leg,
                        stress=matched.stress,
                        cfg=monitor_cfg,
                    )
                leg_levels.append(leg_lvl)
                # 纯逐仓账户整户全仓 MMR 为 0 时，优先回显单仓实盘 MMR 防误导显示 0.0%
                display_mmr = (
                    pos.position_mmr_pct
                    if (
                        pos.margin_mode == "isolated"
                        and (acct.mmr_usage_pct is None or acct.mmr_usage_pct <= 0.0)
                        and pos.position_mmr_pct is not None
                    )
                    else acct.mmr_usage_pct
                )
                if tag == "a":
                    liq_px_a, liq_dist_a, liq_source_a = l_px, l_dist, src
                    margin_mode_a, live_mmr_a = pos.margin_mode, pos.position_mmr_pct
                    acct_mmr_a, acct_label_a, acct_stale_a = acct.mmr_usage_pct, acct.account_label, matched.stale
                    usage_a = display_mmr
                else:
                    liq_px_b, liq_dist_b, liq_source_b = l_px, l_dist, src
                    margin_mode_b, live_mmr_b = pos.margin_mode, pos.position_mmr_pct
                    acct_mmr_b, acct_label_b, acct_stale_b = acct.mmr_usage_pct, acct.account_label, matched.stale
                    usage_b = display_mmr
                continue

            # 未命中实盘：诚实回退理论估（优先零成本复用 SnapshotStore 已有 maintenance_rate）
            if leverage is not None and leverage >= 1 and avg_px is not None and mark_px is not None:
                any_theoretical_hit = True
                mmr_pct = _market_maintenance_rate_pct(mkt, est_mmr_pct)
                mmr = mmr_pct / 100.0
                denom = max(1.0 / float(leverage) - mmr, 1e-6)
                if side == "long":
                    l_px = max(0.0, avg_px * (1.0 - 1.0 / float(leverage) + mmr))
                    l_dist = round((mark_px - l_px) / mark_px * 100.0, 2)
                    adverse = max(0.0, (avg_px - mark_px) / avg_px)
                    if avg_px / mark_px >= 1.35:
                        inflation_warn = True
                else:
                    l_px = avg_px * (1.0 + 1.0 / float(leverage) - mmr)
                    l_dist = round((l_px - mark_px) / mark_px * 100.0, 2)
                    adverse = max(0.0, (mark_px - avg_px) / avg_px)
                    if mark_px / avg_px >= 1.35:
                        inflation_warn = True
                u_pct = round(min(999.0, max(0.0, adverse / denom * 100.0)), 1)
                monitor_cfg = getattr(liq_risk_monitor, "config", None) if liq_risk_monitor is not None else None
                theo_p0 = float(getattr(monitor_cfg, "liq_dist_p0_pct", 5.0)) if monitor_cfg is not None else 5.0
                theo_p1 = float(getattr(monitor_cfg, "liq_dist_p1_pct", 15.0)) if monitor_cfg is not None else 15.0
                if l_dist <= 0.0:
                    leg_lvl = "breached"
                elif l_dist < theo_p0:
                    leg_lvl = "danger"
                elif l_dist < theo_p1:
                    leg_lvl = "warn"
                else:
                    leg_lvl = "safe"
                leg_levels.append(leg_lvl)
                if tag == "a":
                    liq_px_a, liq_dist_a, usage_a, liq_source_a = l_px, l_dist, u_pct, "theoretical"
                else:
                    liq_px_b, liq_dist_b, usage_b, liq_source_b = l_px, l_dist, u_pct, "theoretical"

        # 若为 GC 路由但未按仓位命中（例如已配 GC Key 但单腿在仓位索引暂未匹配），也透出整户 GC 双情景参考
        if gc_stress_obj is None and liq_risk_monitor is not None:
            if buy_ex.strip().lower().startswith("gc-") or sell_ex.strip().lower().startswith("gc-"):
                get_gc_fn = getattr(liq_risk_monitor, "get_gc_account_for_card", None)
                if callable(get_gc_fn):
                    gc_info = get_gc_fn()
                    if gc_info is not None:
                        _, gc_stress_obj, _ = gc_info

    dists = [d for d in (liq_dist_a, liq_dist_b) if d is not None]
    worst_liq = min(dists) if dists else None
    liq_level: LiqLevel = "unknown"
    if leg_levels:
        liq_level = leg_levels[0]
        for lvl in leg_levels[1:]:
            liq_level = _worse_liq_level(liq_level, lvl)

    gc_up_pct: float | None = None
    gc_up_label: str | None = None
    gc_down_pct: float | None = None
    gc_acct_spread_pct: float | None = None
    gc_card_spread_pct: float | None = None
    if gc_stress_obj is not None and getattr(gc_stress_obj, "exposure_direction", "empty") != "empty":
        gc_up_pct = gc_stress_obj.scenario_a_up_pct
        gc_up_label = gc_stress_obj.scenario_a_up_label
        gc_down_pct = gc_stress_obj.scenario_a_down_pct
        gc_acct_spread_pct = gc_stress_obj.scenario_b_account_spread_pct
        card_ntl_ref = gc_card_notional or max(leg_a_mark_notional or 0.0, leg_b_mark_notional or 0.0)
        if card_ntl_ref > 0.0:
            gc_card_spread_pct = compute_card_isolated_spread_limit(
                gc_stress_obj,
                card_ntl_ref,
                card_short_mmr=gc_card_short_mmr,
            )

    # ADL 市场级代理：调用 funding_arbitrage._adl_risk_score/_adl_level，显式代入卡面杠杆
    adl_score: float | None = None
    adl_level: AdlLevel = "UNKNOWN"
    adl_drivers: list[str] = []
    if market_a is not None and market_b is not None:
        eff_lev = leverage if (leverage is not None and not isinstance(leverage, bool) and leverage >= 1) else 1
        fa_settings = _funding_arb_settings_for_leverage(eff_lev)
        basis_width = (
            abs(close_now - open_now)
            if (open_now is not None and close_now is not None)
            else 0.0
        )
        vols = [
            v
            for v in (positive(market_a.volume_24h_usdt), positive(market_b.volume_24h_usdt))
            if v is not None
        ]
        min_vol = min(vols) if vols else None
        score_raw = _adl_risk_score(
            funding_diff,
            basis_width,
            min_vol,
            market_a,
            market_b,
            fa_settings,
        )
        adl_score = round(float(score_raw), 1)
        adl_level = _adl_level(score_raw, fa_settings)
        # 输出人类可读驱动因子
        if eff_lev >= 5:
            adl_drivers.append(f"卡面杠杆 {eff_lev}x")
        if basis_width >= 1.0:
            adl_drivers.append(f"基差宽 {basis_width:.2f}%")
        if funding_diff is not None and abs(funding_diff) >= 0.2:
            adl_drivers.append(f"费率差 {funding_diff:+.3f}%")
        if min_vol is None or min_vol < fa_settings.min_volume_24h_usdt:
            adl_drivers.append("24h 成交额偏低")
        for label, mkt in (("买腿", market_a), ("卖腿", market_b)):
            mp, ip = positive(mkt.mark_price), positive(mkt.index_price)
            if mp is not None and ip is not None:
                dev = abs(mp - ip) / ip * 100.0
                if dev >= 0.5:
                    adl_drivers.append(f"{label}标指偏离 {dev:.2f}%")

    data_source: Any = "live" if any_live_hit else "theoretical"
    is_estimate = not any_live_hit
    if any_live_hit:
        liq_note = (
            "已接入交易所实盘强平价与整户 MMR；全仓共享腿受同账户全部仓位联动影响，GC 双情景为线性下界（未含阶梯跳档）。"
        )
    else:
        liq_note = (
            f"按单腿逐仓理论估算（假设 MMR≈{est_mmr_pct:.2f}%，不含资金费累计与阶梯 MMR）；"
            "全仓或 gc-* 跨所账户受同账户其他仓位盈亏共享影响，真实强平价可能更高或更低，请以交易所实盘为准。"
        )
    guide_note = (
        "未配置只读 API Key，当前仅作理论估算；建议前往「账户连接」配置只读 Key 获取实盘强平价与整户 MMR。"
        if (holding and any_theoretical_hit)
        else None
    )
    spot_exit_limit_severity: Any = None
    spot_exit_limit_brief: str | None = None
    if holding and liq_risk_monitor is not None:
        match_spot_fn = getattr(liq_risk_monitor, "match_spot_exit_risk", None)
        if callable(match_spot_fn):
            spot_sev_order = {"warn": 1, "danger": 2, "critical": 3}
            for is_fut, qty_leg, raw_ex_leg, leg_obj, mkt_leg, close_side in (
                (leg_a_is_future, qty_a, buy_ex, leg_a, market_a, "sell"),
                (leg_b_is_future, qty_b, sell_ex, leg_b, market_b, "buy"),
            ):
                if is_fut or qty_leg <= 0.0:
                    continue
                ex_arg = raw_ex_leg or (getattr(leg_obj, "exchange", "") if leg_obj is not None else "")
                raw_sym_arg = getattr(mkt_leg, "raw_symbol", None) if mkt_leg is not None else None
                sym_hint = getattr(leg_obj, "symbol", "") if leg_obj is not None else ""
                base_arg, _ = extract_canonical_base_and_multiplier(raw_sym_arg or sym_hint)
                hit = match_spot_fn(
                    exchange=ex_arg,
                    raw_symbol=raw_sym_arg,
                    canonical_base=base_arg,
                    close_side=close_side,
                )
                if hit is not None:
                    sev_val = (
                        "critical"
                        if hit.severity_int >= 3
                        else ("danger" if hit.severity_int == 2 else "warn")
                    )
                    if spot_exit_limit_severity is None or spot_sev_order[sev_val] > spot_sev_order[spot_exit_limit_severity]:
                        spot_exit_limit_severity = sev_val
                        action_zh = "卖出" if hit.close_side == "sell" else "买回"
                        hr_txt = f"{hit.headroom_pct:+.1f}%" if hit.headroom_pct is not None else "--"
                        comp_txt = f"${hit.compliant_depth_usdt:.0f}" if hit.compliant_depth_usdt is not None else "--"
                        spot_exit_limit_brief = f"现货{action_zh}受限 · 余量 {hr_txt} · 合规 {comp_txt}"

    return WebAstroCardRiskMetrics(
        is_estimate=is_estimate,
        data_source=data_source,
        mmr_assumption_pct=est_mmr_pct,
        liq_px_a=round(liq_px_a, 8) if liq_px_a is not None else None,
        liq_px_b=round(liq_px_b, 8) if liq_px_b is not None else None,
        liq_dist_pct_a=liq_dist_a,
        liq_dist_pct_b=liq_dist_b,
        liq_source_a=liq_source_a,
        liq_source_b=liq_source_b,
        margin_mode_a=margin_mode_a,
        margin_mode_b=margin_mode_b,
        live_mmr_pct_a=live_mmr_a,
        live_mmr_pct_b=live_mmr_b,
        account_mmr_pct_a=acct_mmr_a,
        account_mmr_pct_b=acct_mmr_b,
        account_label_a=acct_label_a,
        account_label_b=acct_label_b,
        account_stale_a=acct_stale_a,
        account_stale_b=acct_stale_b,
        gc_stress_up_pct=gc_up_pct,
        gc_stress_up_label=gc_up_label,
        gc_stress_down_pct=gc_down_pct,
        gc_stress_account_spread_pct=gc_acct_spread_pct,
        gc_stress_card_spread_pct=gc_card_spread_pct,
        theoretical_price_inflation_warn=inflation_warn,
        theoretical_guide_note=guide_note,
        est_margin_usage_pct_a=usage_a,
        est_margin_usage_pct_b=usage_b,
        worst_liq_dist_pct=worst_liq,
        liq_level=liq_level,
        liq_note=liq_note,
        adl_proxy_scope="market",
        adl_proxy_score=adl_score,
        adl_proxy_level=adl_level,
        adl_proxy_drivers=adl_drivers,
        spot_exit_limit_severity=spot_exit_limit_severity,
        spot_exit_limit_brief=spot_exit_limit_brief,
    )


_VALID_INTERVAL_TRANSITION_PHASES = frozenset(
    {
        "STABLE",
        "ESCALATING",
        "JUST_ESCALATED",
        "CAP_EXPANDED",
        "REVERTING",
        "JUST_REVERTED",
        "STUCK_1H_LAG_BN",
    }
)
_VALID_INTERVAL_TRANSITION_TONES = frozenset({"default", "blue", "green", "orange", "red", "purple"})


def _resolve_leg_interval_transition(
    leg: MarketSnapshot | None,
    *,
    tracker: Any,
    symbol_index: Mapping[str, Sequence[MarketSnapshot]] | None,
    trading_schedule: BinanceTradingScheduleSnapshot | None,
    current_now: datetime,
    stale_after: float,
) -> Any:
    """按已解析永续腿各自 symbol 查询同源周期切换状态（过滤过期 peer 防污染跨所锚定，异常 fail-open）。"""
    if leg is None or leg.market_type != MarketType.FUTURE or tracker is None:
        return None
    if not getattr(tracker, "enabled", False):
        return None
    get_state = getattr(tracker, "get_leg_state", None)
    if not callable(get_state):
        return None
    try:
        peers: Sequence[MarketSnapshot] = (leg,)
        if symbol_index is not None:
            sym_u = (leg.symbol or "").strip().upper()
            raw_peers = symbol_index.get(sym_u, ()) if sym_u else ()
            fresh_peers = [
                m
                for m in raw_peers
                if m.market_type == MarketType.FUTURE and _market_age_seconds(m, current_now) <= stale_after
            ]
            if fresh_peers:
                peers = fresh_peers
        return get_state(
            leg,
            peer_markets=peers,
            trading_schedule=trading_schedule,
            now=current_now,
        )
    except Exception:  # noqa: BLE001
        return None


def _to_web_interval_transition(state: Any) -> WebAstroIntervalTransition | None:
    """将 LegIntervalTransitionState 裁剪为轻量前端 DTO（STABLE/空徽章/未知态/异常一律 fail-open 返回 None）。"""
    if state is None:
        return None
    try:
        to_dict = getattr(state, "to_dict", None)
        raw = to_dict() if callable(to_dict) else None
        if not isinstance(raw, dict):
            return None
        phase = str(raw.get("phase") or "STABLE")
        badge_text = str(raw.get("badge_text") or "")
        if phase == "STABLE" or not badge_text or phase not in _VALID_INTERVAL_TRANSITION_PHASES:
            return None
        tone_raw = str(raw.get("badge_tone") or "default")
        tone = tone_raw if tone_raw in _VALID_INTERVAL_TRANSITION_TONES else "default"
        return WebAstroIntervalTransition(
            phase=phase,  # type: ignore[arg-type]
            urgency=str(raw.get("urgency") or "none"),
            rule_family=str(raw.get("rule_family") or "default_stable"),
            current_interval_hours=raw.get("current_interval_hours"),
            target_interval_hours=raw.get("target_interval_hours"),
            settled_streak=raw.get("settled_streak"),
            required_streak=raw.get("required_streak"),
            current_bar_qualifies=raw.get("current_bar_qualifies"),
            window_qualified_hours=raw.get("window_qualified_hours"),
            window_required_hours=raw.get("window_required_hours"),
            earliest_switch_cst=raw.get("earliest_switch_cst"),
            earliest_switch_at_ms=(
                int(raw["earliest_switch_at_ms"])
                if isinstance(raw.get("earliest_switch_at_ms"), (int, float))
                and not isinstance(raw.get("earliest_switch_at_ms"), bool)
                else None
            ),
            switch_overdue=bool(raw.get("switch_overdue", False)),
            anchor_exchange=raw.get("anchor_exchange"),
            history_ready=bool(raw.get("history_ready", False)),
            badge_text=badge_text,
            badge_tone=tone,  # type: ignore[arg-type]
            detail_text=str(raw.get("detail_text") or ""),
        )
    except Exception:  # noqa: BLE001
        return None


def project_web_astro_card(
    pair: Mapping[str, Any],
    lookup,
    *,
    now: datetime | None = None,
    stale_after: float = 120.0,
    est_mmr_pct: float = 2.5,
    cache_age_ms: int | None = None,
    unresolved_op_id: str | None = None,
    upstream_order: int | None = None,
    premium_funding_memory: RollingPremiumFundingMemory | None = None,
    trading_schedule: BinanceTradingScheduleSnapshot | None = None,
    fee_settings: FeeSettings | None = None,
    liq_risk_monitor: Any = None,
    interval_transition_tracker: Any = None,
    symbol_index: Mapping[str, Sequence[MarketSnapshot]] | None = None,
) -> WebAstroCard:
    """将单张 Astro pair 与当前内存快照投影为完整 WebAstroCard。"""
    current_now = _ensure_utc(now) if now is not None else datetime.now(UTC)
    legs = legs_for(pair)
    markets: list[MarketSnapshot | None] = []
    fallback_markets: list[MarketSnapshot | None] = []
    ages: list[float | None] = []
    display_ages: list[float | None] = []
    error = "" if legs else "无法从卡片名称识别两腿标的"
    missing_fields: list[str] = []

    grace_limit = max(stale_after, DISPLAY_STALE_GRACE_SECONDS)
    for leg in legs:
        candidates = []
        for row in lookup(leg):
            strict_age = _market_age_seconds(row, current_now)
            disp_age = _market_display_age_seconds(row, current_now)
            ws_fresh, ws_disp_age = is_market_display_fresh(row, current_now, stale_after)
            candidates.append((row, strict_age, disp_age, ws_fresh, ws_disp_age))
        selected_ws = next(
            (item for item in candidates if item[3]),
            None,
        )
        selected_overlay = None if selected_ws is not None else next(
            (item for item in candidates if item[2] <= stale_after),
            None,
        )
        fb_best = min(candidates, key=lambda item: item[1], default=None)
        if selected_ws is not None:
            markets.append(selected_ws[0])
            fallback_markets.append(fb_best[0] if fb_best else selected_ws[0])
            # 严格风控：ages 始终保留底表真实 strict_age（Safe Close >15s 硬拒不变）；展示 stale 认增量 WS 到达新鲜度
            ages.append(selected_ws[1])
            display_ages.append(selected_ws[4])
        elif selected_overlay is not None:
            markets.append(selected_overlay[0])
            fallback_markets.append(fb_best[0] if fb_best else selected_overlay[0])
            # Layer 2 续命仍保底表 strict_age 使 stale=True，不放松 #T057 契约与 Safe Close 门禁
            ages.append(selected_overlay[1])
            display_ages.append(selected_overlay[1])
        elif fb_best is not None and fb_best[1] <= grace_limit:
            # 对齐 #T037 展示宽限窗（<=180s）：继续投影价差与资金费率，ages 保留 >stale_after 使 stale=True
            markets.append(fb_best[0])
            fallback_markets.append(fb_best[0])
            ages.append(fb_best[1])
            display_ages.append(fb_best[1])
        else:
            markets.append(None)
            fallback_markets.append(fb_best[0] if fb_best else None)
            ages.append(fb_best[1] if fb_best else None)
            display_ages.append(fb_best[1] if fb_best else None)
            if not error:
                venue = EXCHANGE_LABELS.get(leg.exchange, leg.exchange)
                mtype = "现货" if leg.market_type == MarketType.SPOT else "永续"
                error = f"未找到 {venue} {mtype}实时行情"

    a, b = (markets[0], markets[1]) if len(markets) == 2 else (None, None)
    fb_a, fb_b = (fallback_markets[0], fallback_markets[1]) if len(fallback_markets) == 2 else (None, None)

    buy_ex = text_field(pair, "buyEx")
    sell_ex = text_field(pair, "sellEx")
    route_variant = (
        "gc"
        if buy_ex.strip().lower().startswith("gc-") or sell_ex.strip().lower().startswith("gc-")
        else "native"
    )
    venue_a = EXCHANGE_LABELS.get(legs[0].exchange, buy_ex) if legs else buy_ex
    venue_b = EXCHANGE_LABELS.get(legs[1].exchange, sell_ex) if len(legs) >= 2 else sell_ex

    qty_a = abs(number(pair.get("aExPosition")) or 0.0)
    qty_b = abs(number(pair.get("bExPosition")) or 0.0)
    avg_a = positive(pair.get("avgOpenAExPrice"))
    avg_b = positive(pair.get("avgOpenBExPrice"))
    holding = bool(qty_a or qty_b)
    leg_a_notional = qty_a * avg_a if avg_a is not None else None
    leg_b_notional = qty_b * avg_b if avg_b is not None else None
    notional = (leg_a_notional or 0.0) + (leg_b_notional or 0.0)
    leg_imbalance = holding and (
        not qty_a
        or not qty_b
        or (
            leg_a_notional is not None
            and leg_b_notional is not None
            and abs(leg_a_notional - leg_b_notional) > 0.2 * max(leg_a_notional, leg_b_notional)
        )
    )

    mark_a = _mark_price(a, "bid")
    mark_b = _mark_price(b, "ask")
    leg_a_mark_notional = qty_a * mark_a if (qty_a > 0 and mark_a is not None) else None
    leg_b_mark_notional = qty_b * mark_b if (qty_b > 0 and mark_b is not None) else None

    amounts = card_amounts(pair)
    max_trade = amounts.get("max_trade_usdt")
    max_single_leg_cost = max(leg_a_notional or 0.0, leg_b_notional or 0.0)
    utilization_pct: float | None = None
    if max_trade is not None and max_trade > 0:
        utilization_pct = round(max_single_leg_cost / max_trade * 100.0, 2)

    open_now = close_now = unrealized = None
    scale_dec = effective_ratio_scale(pair)
    if a and b:
        buy_open, sell_open = executable_price(a, "ask"), executable_price(b, "bid")
        buy_close, sell_close = executable_price(a, "bid"), executable_price(b, "ask")
        if None in (buy_open, sell_open, buy_close, sell_close):
            error = "实时行情缺少有效买卖价"
            missing_fields.append("spread")
        else:
            if scale_dec is not None:
                scale = 1.0
                if ratio_mode(pair):
                    scale = (
                        float(scale_dec)
                        * (positive(a.symbol_alias_price_multiplier) or 1.0)
                        / (positive(b.symbol_alias_price_multiplier) or 1.0)
                    )
                open_now = round(spread_pct(buy_open, sell_open * scale), 4)
                close_now = round(spread_pct(buy_close, sell_close * scale), 4)
            if holding and (not qty_a or avg_a is not None) and (not qty_b or avg_b is not None):
                fee_rate = (0.002, 0.0013, 0.0005)[
                    sum(leg.exchange == "hyperliquid" for leg in legs)
                ]
                unrealized = round(
                    (buy_close - (avg_a or 0.0)) * qty_a
                    + ((avg_b or 0.0) - sell_close) * qty_b
                    - notional * fee_rate,
                    4,
                )
    else:
        missing_fields.append("market_snapshot")

    if scale_dec is None:
        error = "卡片倍率配置异常"

    enabled = bool(pair.get("status"))
    disable_open = bool(pair.get("disableOpen"))
    disable_close = bool(pair.get("disableClose"))
    state: Any = "running"
    if not enabled:
        state = "paused"
    elif disable_close:
        state = "close_disabled"
    elif disable_open:
        state = "open_disabled"

    raw_open = pair.get("openPosition")
    raw_close = pair.get("closePosition")
    step_info = resolve_step_conditions(pair, max_single_leg_cost)
    open_cond = (
        step_info["open_pct"]
        if step_info["has_step_open"]
        else (None if is_infinity_raw(raw_open) else condition(pair, "openPosition"))
    )
    close_cond = (
        step_info["close_pct"]
        if step_info["has_step_close"]
        else (None if is_infinity_raw(raw_close) else condition(pair, "closePosition"))
    )
    open_auto = open_cond is not None and abs(open_cond) < 100
    close_auto = close_cond is not None and abs(close_cond) < 100

    prem_a, prem_raw_a, prem_src_a, denoised_a = _premium_metric_with_denoise(
        a, memory=premium_funding_memory, now=current_now
    )
    prem_b, prem_raw_b, prem_src_b, denoised_b = _premium_metric_with_denoise(
        b, memory=premium_funding_memory, now=current_now
    )
    if prem_src_a == "missing" or prem_src_b == "missing":
        missing_fields.append("premium_index")

    funding_a = a.funding_rate_pct if a else None
    funding_b = b.funding_rate_pct if b else None
    cost_a = 0.0 if a and a.market_type == MarketType.SPOT else funding_a
    income_b = 0.0 if b and b.market_type == MarketType.SPOT else funding_b
    funding_diff = difference(income_b, cost_a)
    if funding_diff is not None:
        funding_diff = round(funding_diff, 5)

    funding_cap_a, funding_floor_a = _funding_bounds(a)
    funding_cap_b, funding_floor_b = _funding_bounds(b)

    hourly_a = _hourly_funding_pct(a)
    hourly_b = _hourly_funding_pct(b)
    net_hourly = round(hourly_b - hourly_a, 6) if (hourly_a is not None and hourly_b is not None) else None

    # 系统化费率推算 + 价差合理性账本 + HL/HIP-3 倒计时 00:00:00 回填（P0-1 / P1-4）
    is_ratio_card = ratio_mode(pair)
    skip_index_and_weight = is_ratio_card or (a is not None and b is not None and not _is_same_underlying_pair(a, b))
    if a is not None and b is not None and not skip_index_and_weight:
        w_a, w_b = _notional_weights(a, b)
    else:
        w_a, w_b = 1.0, 1.0

    proj_a = (
        project_leg_funding(
            a,
            side="long",
            now=current_now,
            notional_weight=w_a,
            trading_schedule=trading_schedule,
            override_premium_pct=prem_a if denoised_a else None,
        )
        if a is not None
        else None
    )
    proj_b = (
        project_leg_funding(
            b,
            side="short",
            now=current_now,
            notional_weight=w_b,
            trading_schedule=trading_schedule,
            override_premium_pct=prem_b if denoised_b else None,
        )
        if b is not None
        else None
    )

    next_at_a = a.funding_next_time if a else None
    next_at_b = b.funding_next_time if b else None
    if a is not None and a.market_type == MarketType.FUTURE and proj_a is not None and proj_a.next_settlement_at is not None:
        if next_at_a is None or _ensure_utc(next_at_a) <= current_now:
            next_at_a = proj_a.next_settlement_at
    if b is not None and b.market_type == MarketType.FUTURE and proj_b is not None and proj_b.next_settlement_at is not None:
        if next_at_b is None or _ensure_utc(next_at_b) <= current_now:
            next_at_b = proj_b.next_settlement_at

    settlement_candidates: list[int] = []
    for dt in (next_at_a, next_at_b):
        if dt is not None:
            dt_utc = _ensure_utc(dt)
            delta = int((dt_utc - current_now).total_seconds())
            if delta >= 0:
                settlement_candidates.append(delta)
    next_settlement_in_s = min(settlement_candidates) if settlement_candidates else None

    tr_a = _resolve_leg_interval_transition(
        a,
        tracker=interval_transition_tracker,
        symbol_index=symbol_index,
        trading_schedule=trading_schedule,
        current_now=current_now,
        stale_after=stale_after,
    )
    tr_b = _resolve_leg_interval_transition(
        b,
        tracker=interval_transition_tracker,
        symbol_index=symbol_index,
        trading_schedule=trading_schedule,
        current_now=current_now,
        stale_after=stale_after,
    )
    web_tr_a = _to_web_interval_transition(tr_a)
    web_tr_b = _to_web_interval_transition(tr_b)

    rationality: WebAstroSpreadRationality | None = None
    if a is not None and b is not None and proj_a is not None and proj_b is not None:
        eff_fees = fee_settings or FeeSettings()
        rt_fee = 2.0 * (
            _leg_fee_pct(eff_fees, a.exchange, a.market_type)
            + _leg_fee_pct(eff_fees, b.exchange, b.market_type)
        )
        idx_diff_pct = (
            None
            if skip_index_and_weight
            else _aligned_index_diff_pct(a, b, current_now=current_now)
        )
        real_open_spread: float | None = None
        if holding and avg_a is not None and avg_b is not None:
            if is_ratio_card:
                if scale_dec is not None:
                    real_open_spread = spread_pct(avg_a, avg_b * float(scale_dec))
            else:
                real_open_spread = spread_pct(avg_a, avg_b)
        holding_unrealized_loss = bool(
            holding
            and (
                (unrealized is not None and unrealized < 0.0)
                or (close_now is not None and real_open_spread is not None and close_now > real_open_spread)
            )
        )
        target_close_ref = close_cond if close_cond is not None else 0.0
        locked_open_net: float | None = (
            round(real_open_spread - target_close_ref - rt_fee, 4)
            if (holding and real_open_spread is not None and isfinite(real_open_spread))
            else None
        )
        # 严守 8h 窗口（TIMELINE_HORIZON_HOURS）与一屏研判同源，防止 0/16h 过早篡改稳态净资费（异常 fail-open）
        horizon_end = current_now + timedelta(hours=TIMELINE_HORIZON_HOURS)
        try:
            buy_sw_spec = (
                _extract_transition_switch_spec(
                    tr_a,
                    now_u=current_now,
                    end_u=horizon_end,
                    current_interval_hours=int(proj_a.interval_hours or 8),
                )
                if (tr_a is not None and a.market_type == MarketType.FUTURE)
                else None
            )
        except Exception:  # noqa: BLE001
            buy_sw_spec = None
        try:
            sell_sw_spec = (
                _extract_transition_switch_spec(
                    tr_b,
                    now_u=current_now,
                    end_u=horizon_end,
                    current_interval_hours=int(proj_b.interval_hours or 8),
                )
                if (tr_b is not None and b.market_type == MarketType.FUTURE)
                else None
            )
        except Exception:  # noqa: BLE001
            sell_sw_spec = None
        rat_report = compute_spread_rationality(
            buy_proj=proj_a,
            sell_proj=proj_b,
            buy_leg=a,
            sell_leg=b,
            now=current_now,
            open_spread_pct=open_now,
            close_spread_pct=close_now,
            round_trip_fee_pct=rt_fee,
            basis="holding_close" if holding else "open_entry",
            close_condition_pct=close_cond,
            holding_unrealized_loss=holding_unrealized_loss,
            leg_imbalance=leg_imbalance,
            index_diff_pct=idx_diff_pct,
            ratio_mode=skip_index_and_weight,
            buy_switch_spec=buy_sw_spec,
            sell_switch_spec=sell_sw_spec,
        )
        rationality = WebAstroSpreadRationality(
            **rat_report.to_dict(),
            locked_open_net_spread_pct=locked_open_net,
        )

    snapshot_age_s = max(ages) if ages and None not in ages else None
    display_age_s = max(display_ages) if display_ages and None not in display_ages else None
    stale = bool(error) or (display_age_s is not None and display_age_s > stale_after)

    dex_a_val = _card_leg_dex(legs[0], a, fb_a) if legs else None
    dex_b_val = _card_leg_dex(legs[1], b, fb_b) if len(legs) >= 2 else None
    risk = _build_risk_metrics(
        holding=holding,
        leverage=amounts.get("leverage"),
        qty_a=qty_a,
        qty_b=qty_b,
        avg_a=avg_a,
        avg_b=avg_b,
        mark_a=mark_a,
        mark_b=mark_b,
        leg_a_is_future=(legs[0].market_type == MarketType.FUTURE) if legs else False,
        leg_b_is_future=(legs[1].market_type == MarketType.FUTURE) if len(legs) >= 2 else False,
        market_a=a,
        market_b=b,
        open_now=open_now,
        close_now=close_now,
        funding_diff=funding_diff,
        est_mmr_pct=est_mmr_pct,
        buy_ex=buy_ex,
        sell_ex=sell_ex,
        leg_a=legs[0] if legs else None,
        leg_b=legs[1] if len(legs) >= 2 else None,
        dex_a=dex_a_val,
        dex_b=dex_b_val,
        leg_a_mark_notional=leg_a_mark_notional,
        leg_b_mark_notional=leg_b_mark_notional,
        liq_risk_monitor=liq_risk_monitor,
    )

    realized = (
        number(pair.get("realizedProfit"))
        if positive(pair.get("avgCloseAExPrice")) and positive(pair.get("avgCloseBExPrice"))
        else None
    )

    delete_ok, _del_code, delete_reason = check_delete_eligibility(pair)
    if delete_ok and unresolved_op_id:
        delete_ok = False
        delete_reason = "该卡片存在未决写操作，请先同步对账"

    return WebAstroCard(
        id=text_field(pair, "id", None),
        name=text_field(pair, "name"),
        type=text_field(pair, "type", "FF"),
        buy_ex=buy_ex,
        sell_ex=sell_ex,
        venue_a=venue_a,
        venue_b=venue_b,
        route_variant=route_variant,
        symbol_a=legs[0].symbol if legs else None,
        symbol_b=legs[1].symbol if len(legs) >= 2 else None,
        raw_symbol_a=a.raw_symbol if a else (fb_a.raw_symbol if fb_a else None),
        raw_symbol_b=b.raw_symbol if b else (fb_b.raw_symbol if fb_b else None),
        dex_a=_card_leg_dex(legs[0], a, fb_a) if legs else None,
        dex_b=_card_leg_dex(legs[1], b, fb_b) if len(legs) >= 2 else None,
        status=enabled,
        disable_open=disable_open,
        disable_close=disable_close,
        state=state,
        holding=holding,
        leg_imbalance=leg_imbalance,
        open_condition_pct=round(open_cond, 4) if open_cond is not None else None,
        close_condition_pct=round(close_cond, 4) if close_cond is not None else None,
        open_auto=open_auto,
        close_auto=close_auto,
        raw_open_position=None if raw_open is None else str(raw_open),
        raw_close_position=None if raw_close is None else str(raw_close),
        ratio_mode=ratio_mode(pair),
        regression_value=None if pair.get("regressionValue") is None else str(pair.get("regressionValue")),
        rate_multiply=None if pair.get("rateMultiply") is None else str(pair.get("rateMultiply")),
        effective_ratio_scale=str(scale_dec) if scale_dec is not None else None,
        has_step_open=step_info["has_step_open"],
        has_step_close=step_info["has_step_close"],
        step_open_tiers=[
            AstroStepTier(
                position_raw=t["position_raw"],
                pct=round(t["pct"], 4) if t["pct"] is not None else None,
                limit_usdt=t["limit_usdt"],
                is_active=t["is_active"],
            )
            for t in step_info["step_open_tiers"]
        ],
        step_close_tiers=[
            AstroStepTier(
                position_raw=t["position_raw"],
                pct=round(t["pct"], 4) if t["pct"] is not None else None,
                limit_usdt=t["limit_usdt"],
                is_active=t["is_active"],
            )
            for t in step_info["step_close_tiers"]
        ],
        step_open_limit_usdt=step_info["step_open_limit_usdt"],
        step_open_capped=step_info["step_open_capped"],
        open_spread_now=open_now,
        close_spread_now=close_now,
        gap_to_open=round(difference(open_now, open_cond), 4)
        if (open_auto and open_now is not None and open_cond is not None)
        else None,
        gap_to_close=round(difference(close_cond, close_now), 4)
        if (close_auto and close_now is not None and close_cond is not None)
        else None,
        qty_a=qty_a,
        qty_b=qty_b,
        avg_open_a=avg_a,
        avg_open_b=avg_b,
        mark_price_a=mark_a,
        mark_price_b=mark_b,
        leg_a_notional=round(leg_a_notional, 2) if leg_a_notional is not None else None,
        leg_b_notional=round(leg_b_notional, 2) if leg_b_notional is not None else None,
        leg_a_mark_notional=round(leg_a_mark_notional, 2) if leg_a_mark_notional is not None else None,
        leg_b_mark_notional=round(leg_b_mark_notional, 2) if leg_b_mark_notional is not None else None,
        notional_usdt=round(notional, 2),
        utilization_pct=utilization_pct,
        max_trade_usdt=max_trade,
        min_notional=amounts.get("min_notional"),
        max_notional=amounts.get("max_notional"),
        leverage=amounts.get("leverage"),
        unrealized_usdt=unrealized,
        astro_profit=number(pair.get("profit")),
        realized_profit=realized,
        premium_pct_a=prem_a,
        premium_pct_b=prem_b,
        premium_raw_pct_a=prem_raw_a,
        premium_raw_pct_b=prem_raw_b,
        premium_source_a=prem_src_a,
        premium_source_b=prem_src_b,
        funding_rate_a=funding_a,
        funding_rate_b=funding_b,
        funding_diff_pct=funding_diff,
        funding_interval_h_a=a.funding_interval_hours if a else None,
        funding_interval_h_b=b.funding_interval_hours if b else None,
        funding_cap_pct_a=funding_cap_a,
        funding_floor_pct_a=funding_floor_a,
        funding_cap_pct_b=funding_cap_b,
        funding_floor_pct_b=funding_floor_b,
        net_funding_hourly_pct=net_hourly,
        next_funding_at_a=next_at_a,
        next_funding_at_b=next_at_b,
        next_settlement_in_s=next_settlement_in_s,
        interval_transition_a=web_tr_a,
        interval_transition_b=web_tr_b,
        rationality=rationality,
        risk=risk,
        config_fingerprint=config_fingerprint(pair),
        has_unresolved_op=bool(unresolved_op_id),
        unresolved_op_id=unresolved_op_id,
        delete_eligible=delete_ok,
        delete_block_reason="" if delete_ok else delete_reason,
        upstream_order=upstream_order,
        snapshot_age_s=round(snapshot_age_s, 1) if snapshot_age_s is not None else None,
        cache_age_ms=cache_age_ms,
        stale=stale,
        metric_error=error,
        missing_fields=missing_fields,
    )


def compute_pairs_cache_age_ms(astro_client: Any) -> int | None:
    cached_at = getattr(astro_client, "_pairs_cached_at", None)
    cache_val = getattr(astro_client, "_pairs_cache", None)
    readonly_val = getattr(astro_client, "_pairs_readonly_cache", None)
    if (
        (cache_val is None and readonly_val is None)
        or not isinstance(cached_at, (int, float))
        or cached_at <= 0
    ):
        return None
    return max(0, int((monotonic() - float(cached_at)) * 1000))
