"""一屏研判（Web + 手机端同源）只读接口：5 所现货指数成分聚合、单位影响拆解与分级 Single-Flight 缓存。

严禁将 MarketCollector 共享的 ExchangeAdapter 交给 MobileQueryLimits.run()，
以免 finally 分支误关全局采集连接池；仅复用 MobileQueryLimits.start() 做会话限频。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from math import isfinite
from typing import Any, Literal

from fastapi import HTTPException

from app.api.mobile_query_utils import MobileQueryLimits, redact_upstream
from app.exchanges.base import normalize_usdt_symbol
from app.models.index_component import (
    IndexComponent,
    IndexComponentChange,
    IndexComponentSnapshot,
    index_watch_symbol,
)
from app.models.market import MarketSnapshot, MarketType
from app.models.mobile import (
    MobileTriageComponentWeightDiff,
    MobileTriageIndexComponentChange,
    MobileTriageIndexComponentItem,
    MobileTriageIndexComponentSnapshot,
    MobileTriageIndexComponentsResponse,
    MobileTriageIndexDivergenceSummary,
)
from app.services.arb_sentinel import _extract_http_status
from app.services.arb_sentinel_radar import (
    _canonical_base_for_market,
    _price_divisor_for_market,
    is_price_ratio_sane,
    normalize_constituent_source,
    normalize_rest_index_price,
    prepare_component_query_market,
)
from app.services.index_components import _component_map

logger = logging.getLogger(__name__)

SUPPORTED_5: tuple[str, ...] = ("binance", "okx", "bybit", "bitget", "gate")
_SUPPORTED_5_SET = frozenset(SUPPORTED_5)
_EXCHANGE_SHORT: dict[str, str] = {
    "binance": "BN",
    "okx": "OKX",
    "bybit": "Bybit",
    "bitget": "Bitget",
    "gate": "Gate",
}
CACHE_MAX_SYMBOLS = 128
NEGATIVE_CACHE_MAX_ENTRIES = 256
FULL_CACHE_TTL_SECONDS = 60.0
TRANSIENT_CACHE_TTL_SECONDS = 10.0
NEGATIVE_CACHE_TTL_SECONDS = 600.0
MARKET_FRESH_MAX_AGE_SECONDS = 30.0
CLAMP_DIFF_THRESHOLD_RATIO = 0.01  # 1.0% 以上差异识别为「被压低」/「被托高」
PER_CALL_TIMEOUT_SECONDS = 3.5
REFRESH_MIN_INTERVAL_SECONDS = 5
CHANGE_LOOKBACK_DAYS = 7
MAX_RECENT_CHANGES = 10
MAX_CONCURRENCY = 5

_RAW_SYMBOL_RE = re.compile(r"^[A-Z0-9._:/-]{1,40}$")
_NORM_SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,40}$")


def _utc_dt(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _log_upstream(message: str) -> None:
    logger.warning("Mobile triage index components upstream: %s", redact_upstream(message))


def normalize_query_symbol(raw: str) -> str:
    cleaned = raw.strip().upper()
    if not _RAW_SYMBOL_RE.fullmatch(cleaned):
        raise HTTPException(422, "币种参数无效")
    try:
        normalized = index_watch_symbol(cleaned)
    except ValueError:
        raise HTTPException(422, "币种参数无效") from None
    if not _NORM_SYMBOL_RE.fullmatch(normalized):
        raise HTTPException(422, "币种参数无效")
    return normalized


def _positive_finite(value: float | None) -> float | None:
    if value is None or not isfinite(value) or value <= 0:
        return None
    return float(value)


def _fmt_price(value: float | None) -> str:
    if value is None or not isfinite(value) or value <= 0:
        return "—"
    if value >= 1000:
        return f"{value:.2f}"
    if value >= 1:
        return f"{value:.4f}"
    if value >= 0.01:
        return f"{value:.5f}"
    return f"{value:.6g}"


def _market_mid_1x(market: MarketSnapshot | None) -> float | None:
    if market is None:
        return None
    bid = _positive_finite(market.bid)
    ask = _positive_finite(market.ask)
    if bid is not None and ask is not None:
        raw = (bid + ask) / 2.0
    else:
        raw = bid or ask or _positive_finite(market.mark_price) or _positive_finite(market.index_price)
    if raw is None:
        return None
    _, prefix_factor = _canonical_base_for_market(market)
    divisor = _price_divisor_for_market(market, prefix_factor)
    scaled = raw / divisor if divisor > 0 else raw
    return _positive_finite(scaled)


def _market_index_1x(market: MarketSnapshot | None) -> float | None:
    if market is None:
        return None
    raw = _positive_finite(market.index_price)
    if raw is None:
        return None
    _, prefix_factor = _canonical_base_for_market(market)
    divisor = _price_divisor_for_market(market, prefix_factor)
    scaled = raw / divisor if divisor > 0 else raw
    return _positive_finite(scaled)


def _scale_component_price_1x(
    raw_price: float | None,
    market: MarketSnapshot | None,
    ref_index_1x: float | None,
) -> float | None:
    """将成分价归一化到 1x 口径，并防呆兼容个别交易所单行已返回 1x 的混合情形。"""
    px = _positive_finite(raw_price)
    if px is None:
        return None
    if market is None:
        return px
    scaled = normalize_rest_index_price(
        px,
        raw_symbol=market.raw_symbol,
        symbol=market.symbol,
        symbol_alias_original_symbol=market.symbol_alias_original_symbol,
        symbol_alias_price_multiplier=market.symbol_alias_price_multiplier,
    )
    if scaled is None:
        return px
    if ref_index_1x is not None and not is_price_ratio_sane(scaled, ref_index_1x, max_ratio=3.0):
        if is_price_ratio_sane(px, ref_index_1x, max_ratio=3.0):
            return px
    return scaled


def _compute_weights_pct(components: list[IndexComponent]) -> dict[str, float | None]:
    """按 arb_sentinel_radar 同一口径把 0..1 / 0..100 / 全 None 权重统一归算至 0~100%。"""
    if not components:
        return {}
    valid: dict[str, float | None] = {}
    non_null: list[float] = []
    for item in components:
        w = item.weight
        if w is not None and (not isfinite(w) or w < 0):
            w = None
        valid[item.identity()] = w
        if w is not None:
            non_null.append(w)

    if not non_null:
        equal_w = round(100.0 / len(components), 2)
        return {key: equal_w for key in valid}

    total_raw = sum(non_null)
    scale = 100.0 if (0.0 < total_raw <= 1.5) else 1.0
    return {
        key: round(w * scale, 2) if w is not None else None
        for key, w in valid.items()
    }


def _collect_reference_markets_1x(
    store: Any,
    norm_sym: str,
    now_dt: datetime,
) -> dict[tuple[str, MarketType], float]:
    """提取内存 snapshot_store 中新鲜（<=30s）的 5 所现货/永续 1x 参考价，用于识别「被压低」/「被托高」。"""
    if store is None:
        return {}
    rows: list[MarketSnapshot] = []
    symbol_index = store.get_instrument_symbol_index() if hasattr(store, "get_instrument_symbol_index") else {}
    indexed = symbol_index.get(norm_sym, ())
    if indexed:
        rows.extend(indexed)
    elif hasattr(store, "get_all_markets"):
        rows.extend(m for m in store.get_all_markets() if m.symbol.upper() == norm_sym)

    best: dict[tuple[str, MarketType], tuple[datetime, bool, float]] = {}
    for market in rows:
        ex = market.exchange.lower()
        if ex not in _SUPPORTED_5_SET:
            continue
        obs = _utc_dt(market.timestamp)
        age_s = (now_dt - obs).total_seconds()
        if age_s > MARKET_FRESH_MAX_AGE_SECONDS or age_s < -30.0:
            continue
        mid = _market_mid_1x(market)
        if mid is None:
            continue
        key = (ex, market.market_type)
        is_usdt = market.quote.upper() == "USDT"
        prev = best.get(key)
        if prev is None or (is_usdt, obs) > (prev[1], prev[0]):
            best[key] = (obs, is_usdt, mid)
    return {key: val[2] for key, val in best.items()}


def _build_component_items_and_metrics(
    components: list[IndexComponent],
    *,
    market: MarketSnapshot | None,
    ref_index_1x: float | None,
    ref_markets_1x: dict[tuple[str, MarketType], float],
    allow_clamp_compare: bool,
) -> tuple[list[MobileTriageIndexComponentItem], float | None, float | None, float | None]:
    """构建成分明细并同步计算现货/永续占比、同拍加权指数基准、拉偏贡献、踢出/恢复冲击与截断大白话。"""
    weights_pct = _compute_weights_pct(components)

    # 先归类现货/永续并提取原始正权重（全 None 时视作均权 1.0）
    raw_weights: list[float | None] = []
    all_none = True
    for item in components:
        w = item.weight
        if w is not None and isfinite(w) and w >= 0:
            all_none = False
            raw_weights.append(float(w))
        else:
            raw_weights.append(None)

    kinds: list[Literal["spot", "perp"]] = []
    norm_sources: list[str] = []
    prices_1x: list[float | None] = []
    effective_w: list[float] = []
    for idx, item in enumerate(components):
        norm_src = normalize_constituent_source(item.source or "", item=item)
        norm_sources.append(norm_src)
        kind: Literal["spot", "perp"] = "perp" if norm_src.endswith("_future") else "spot"
        kinds.append(kind)
        prices_1x.append(_scale_component_price_1x(item.price, market, ref_index_1x))
        w_val = 1.0 if all_none else (raw_weights[idx] if raw_weights[idx] is not None else 0.0)
        effective_w.append(w_val)

    # 1) 现货/永续权重占比（基于全部正权重）
    total_pos_w = sum(w for w in effective_w if w > 0.0)
    spot_weight_pct: float | None = None
    perp_weight_pct: float | None = None
    if total_pos_w > 0.0:
        spot_raw = sum(w for w, k in zip(effective_w, kinds, strict=False) if w > 0.0 and k == "spot")
        spot_weight_pct = round(spot_raw / total_pos_w * 100.0, 2)
        perp_weight_pct = round(100.0 - spot_weight_pct, 2)

    # 2) 同拍加权指数基准 I（严格只在有效正权重且有价子集 A 内归一化，确保 sum(contrib)=0）
    priced_indices = [
        idx
        for idx, (w, p) in enumerate(zip(effective_w, prices_1x, strict=False))
        if w > 0.0 and p is not None and p > 0.0
    ]
    weight_sum_priced = sum(effective_w[idx] for idx in priced_indices)
    reconstructed_idx: float | None = None
    alpha_by_idx: dict[int, float] = {}
    if priced_indices and weight_sum_priced > 0.0:
        for idx in priced_indices:
            alpha_by_idx[idx] = effective_w[idx] / weight_sum_priced
        reconstructed_idx = sum(alpha_by_idx[idx] * (prices_1x[idx] or 0.0) for idx in priced_indices)
        if not isfinite(reconstructed_idx) or reconstructed_idx <= 0.0:
            reconstructed_idx = None

    items: list[MobileTriageIndexComponentItem] = []
    for idx, item in enumerate(components):
        p_1x = prices_1x[idx]
        norm_src = norm_sources[idx]
        kind = kinds[idx]
        dev_pct: float | None = None
        contrib_pct: float | None = None
        drop_impact_pct: float | None = None
        restore_impact_pct: float | None = None

        if reconstructed_idx is not None and p_1x is not None and p_1x > 0.0:
            if idx in alpha_by_idx:
                alpha_i = alpha_by_idx[idx]
                dev_pct = round(((p_1x - reconstructed_idx) / reconstructed_idx) * 100.0, 3)
                contrib_pct = round(alpha_i * ((p_1x - reconstructed_idx) / reconstructed_idx) * 100.0, 3)
                # 单源或 >=99.9% 权重时严禁除零
                if len(priced_indices) > 1 and alpha_i < 0.999:
                    drop_raw = ((-alpha_i * (p_1x - reconstructed_idx)) / ((1.0 - alpha_i) * reconstructed_idx)) * 100.0
                    if isfinite(drop_raw):
                        drop_impact_pct = round(drop_raw, 3)
            elif not all_none and raw_weights[idx] == 0.0 and len(priced_indices) >= 1:
                # 当前权重为 0% 的剔除源：推算按均权 1/(|A|+1) 恢复时的参考冲击
                alpha_new = 1.0 / (len(priced_indices) + 1)
                restore_raw = alpha_new * ((p_1x - reconstructed_idx) / reconstructed_idx) * 100.0
                if isfinite(restore_raw):
                    restore_impact_pct = round(restore_raw, 3)

        market_price_1x: float | None = None
        clamped_dir: Literal["capped", "floored"] | None = None
        clamped_label: Literal["被压低", "被托高"] | None = None
        if allow_clamp_compare and p_1x is not None and p_1x > 0.0:
            venue_key = norm_src.removesuffix("_future")
            if venue_key in _SUPPORTED_5_SET:
                mkt_type = MarketType.FUTURE if kind == "perp" else MarketType.SPOT
                ref_mid = ref_markets_1x.get((venue_key, mkt_type))
                if ref_mid is not None and is_price_ratio_sane(p_1x, ref_mid, max_ratio=3.0):
                    market_price_1x = ref_mid
                    if p_1x <= ref_mid * (1.0 - CLAMP_DIFF_THRESHOLD_RATIO):
                        clamped_dir = "capped"
                        clamped_label = "被压低"
                    elif p_1x >= ref_mid * (1.0 + CLAMP_DIFF_THRESHOLD_RATIO):
                        clamped_dir = "floored"
                        clamped_label = "被托高"

        items.append(
            MobileTriageIndexComponentItem(
                source=item.source,
                symbol=item.symbol,
                weight_pct=weights_pct.get(item.identity()),
                price=_positive_finite(item.price),
                kind=kind,
                price_1x=p_1x,
                market_price_1x=market_price_1x,
                dev_pct=dev_pct,
                contrib_pct=contrib_pct,
                drop_impact_pct=drop_impact_pct,
                restore_impact_pct=restore_impact_pct,
                clamped_direction=clamped_dir,
                clamped_label=clamped_label,
            )
        )

    items.sort(
        key=lambda it: (
            it.weight_pct is not None,
            it.weight_pct if it.weight_pct is not None else 0.0,
        ),
        reverse=True,
    )
    return (
        items,
        spot_weight_pct,
        perp_weight_pct,
        round(reconstructed_idx, 10) if reconstructed_idx is not None else None,
    )


def _build_component_items(components: list[IndexComponent]) -> list[MobileTriageIndexComponentItem]:
    """向后兼容单测/外部调用入口，复用统一影响拆解逻辑。"""
    items, _, _, _ = _build_component_items_and_metrics(
        components,
        market=None,
        ref_index_1x=None,
        ref_markets_1x={},
        allow_clamp_compare=False,
    )
    return items


def _build_divergence_summary(
    snapshots: list[MobileTriageIndexComponentSnapshot],
    *,
    buy_exchange: str | None,
    sell_exchange: str | None,
) -> MobileTriageIndexDivergenceSummary | None:
    """动态基于当次请求的 buy/sell 两所生成大白话归因摘要，严禁存入币种共享缓存。"""
    buy_ex = (buy_exchange or "").strip().lower()
    sell_ex = (sell_exchange or "").strip().lower()
    if buy_ex not in _SUPPORTED_5_SET or sell_ex not in _SUPPORTED_5_SET or buy_ex == sell_ex:
        return None
    by_ex = {snap.exchange.lower(): snap for snap in snapshots}
    buy_snap = by_ex.get(buy_ex)
    sell_snap = by_ex.get(sell_ex)
    if buy_snap is None and sell_snap is None:
        return None

    buy_short = _EXCHANGE_SHORT.get(buy_ex, buy_ex)
    sell_short = _EXCHANGE_SHORT.get(sell_ex, sell_ex)
    buy_idx = _positive_finite(buy_snap.index_price) if buy_snap else None
    sell_idx = _positive_finite(sell_snap.index_price) if sell_snap else None
    if buy_idx is None and buy_snap:
        buy_idx = _positive_finite(buy_snap.reconstructed_index_price)
    if sell_idx is None and sell_snap:
        sell_idx = _positive_finite(sell_snap.reconstructed_index_price)

    diff_pct: float | None = None
    if buy_idx is not None and sell_idx is not None and buy_idx > 0:
        diff_pct = round(((sell_idx - buy_idx) / buy_idx) * 100.0, 2)

    buy_spot = buy_snap.spot_weight_pct if buy_snap else None
    sell_spot = sell_snap.spot_weight_pct if sell_snap else None

    if diff_pct is not None and buy_idx is not None and sell_idx is not None:
        headline = f"{sell_short} 卖 {_fmt_price(sell_idx)} vs {buy_short} 买 {_fmt_price(buy_idx)}（差 {diff_pct:+.2f}%）"
    else:
        headline = f"{sell_short} 卖 vs {buy_short} 买 指数配方对比"

    parts: list[str] = []
    if buy_spot is not None and sell_spot is not None:
        gap_pp = abs(sell_spot - buy_spot)
        if gap_pp >= 20.0:
            parts.append(
                f"两所现货/永续配方明显失衡（{sell_short} {sell_spot:.0f}% 现货 vs {buy_short} {buy_spot:.0f}% 现货）"
            )
        else:
            parts.append(
                f"配方接近（{sell_short} {sell_spot:.0f}% 现货 / {buy_short} {buy_spot:.0f}% 现货）"
            )

    clamped_notes: list[str] = []
    for snap, lbl in ((sell_snap, sell_short), (buy_snap, buy_short)):
        if snap is None:
            continue
        for comp in snap.components:
            if comp.clamped_label and comp.price_1x is not None and comp.market_price_1x is not None:
                clamped_notes.append(
                    f"{lbl} 的 {comp.source} 报价 {_fmt_price(comp.price_1x)}（实 {_fmt_price(comp.market_price_1x)}·{comp.clamped_label}）"
                )
            if len(clamped_notes) >= 2:
                break
        if len(clamped_notes) >= 2:
            break
    if clamped_notes:
        parts.append("；".join(clamped_notes))

    if not parts:
        # 挑最大拉偏单源辅助提示
        pulls = []
        for snap, lbl in ((sell_snap, sell_short), (buy_snap, buy_short)):
            if snap is None:
                continue
            top = max(
                (c for c in snap.components if c.contrib_pct is not None),
                key=lambda c: abs(c.contrib_pct or 0.0),
                default=None,
            )
            if top is not None and top.contrib_pct is not None and abs(top.contrib_pct) >= 0.08:
                action = "拉高" if top.contrib_pct > 0 else "压低"
                pulls.append(f"{lbl} 最大{action}源为 {top.source}（{top.contrib_pct:+.2f}%）")
        parts.extend(pulls)

    note = "，".join(parts) + "。" if parts else "当前两所指数贴合，单源异动对指数影响较有限。"
    return MobileTriageIndexDivergenceSummary(
        buy_exchange=buy_ex,
        sell_exchange=sell_ex,
        buy_index_price=buy_idx,
        sell_index_price=sell_idx,
        diff_pct=diff_pct,
        buy_spot_pct=buy_spot,
        sell_spot_pct=sell_spot,
        headline=headline,
        note=note,
    )


def _select_active_markets(store: Any, norm_sym: str) -> tuple[str, dict[str, MarketSnapshot]]:
    if store is None:
        return norm_sym, {}
    canonical_sym = norm_sym
    candidates: list[MarketSnapshot] = []
    symbol_index = store.get_instrument_symbol_index() if hasattr(store, "get_instrument_symbol_index") else {}
    indexed = symbol_index.get(norm_sym, ())
    if indexed:
        candidates.extend(indexed)
    elif hasattr(store, "get_all_markets"):
        # 回退扫描，兼容 1000PEPEUSDT 等 raw_symbol 或 alias 原符号直查，并归一到规范 market.symbol 补齐其余所
        matched: list[MarketSnapshot] = []
        for market in store.get_all_markets():
            if market.symbol.upper() == norm_sym or market.raw_symbol.upper() == norm_sym or (
                (market.symbol_alias_original_symbol or "").upper() == norm_sym
            ):
                matched.append(market)
        if matched:
            matched.sort(
                key=lambda m: (
                    m.exchange.lower() in _SUPPORTED_5_SET,
                    m.market_type == MarketType.FUTURE,
                    m.quote.upper() == "USDT",
                    _utc_dt(m.timestamp),
                ),
                reverse=True,
            )
            canonical_sym = matched[0].symbol.upper()
            candidates.extend(matched)
            if canonical_sym in symbol_index:
                candidates.extend(symbol_index[canonical_sym])
            else:
                for market in store.get_all_markets():
                    if market.symbol.upper() == canonical_sym:
                        candidates.append(market)

    by_exchange: dict[str, list[MarketSnapshot]] = {}
    seen_ids: set[int] = set()
    for market in candidates:
        if id(market) in seen_ids:
            continue
        seen_ids.add(id(market))
        ex = market.exchange.lower()
        if ex not in _SUPPORTED_5_SET or market.market_type != MarketType.FUTURE:
            continue
        by_exchange.setdefault(ex, []).append(market)

    selected: dict[str, MarketSnapshot] = {}
    for ex, rows in by_exchange.items():
        rows.sort(
            key=lambda m: (
                m.quote.upper() == "USDT",
                m.index_price is not None,
                _utc_dt(m.timestamp),
            ),
            reverse=True,
        )
        selected[ex] = rows[0]
    return canonical_sym, selected


def _candidate_db_symbols(norm_sym: str, selected_markets: dict[str, MarketSnapshot]) -> list[str]:
    symbols: dict[str, None] = {norm_sym: None}
    for market in selected_markets.values():
        for raw in (market.symbol, market.raw_symbol, market.symbol_alias_original_symbol):
            if raw and raw.strip():
                symbols[raw.strip().upper()] = None
        try:
            _, base, quote = normalize_usdt_symbol(market.symbol)
        except ValueError:
            continue
        symbols[f"{base}-{quote}"] = None
        symbols[f"{base}_{quote}"] = None
    return list(symbols)


def _extract_providers(index_component_provider: Any) -> dict[str, Any]:
    if index_component_provider is None:
        return {}
    return {
        str(provider.exchange).strip().lower(): provider
        for provider in getattr(index_component_provider, "providers", ())
        if hasattr(provider, "exchange") and hasattr(provider, "fetch_market_component")
    }


def _to_mobile_change(change: IndexComponentChange, norm_sym: str) -> MobileTriageIndexComponentChange:
    old_map = _component_map(change.old_components)
    new_map = _component_map(change.new_components)
    old_pct = _compute_weights_pct(change.old_components)
    new_pct = _compute_weights_pct(change.new_components)

    added_keys = sorted(new_map.keys() - old_map.keys())
    removed_keys = sorted(old_map.keys() - new_map.keys())
    added_sources = list(dict.fromkeys(new_map[key].source for key in added_keys))
    removed_sources = list(dict.fromkeys(old_map[key].source for key in removed_keys))

    weight_changes: list[MobileTriageComponentWeightDiff] = []
    for key in sorted(old_map.keys() | new_map.keys()):
        old_w = old_pct.get(key)
        new_w = new_pct.get(key)
        if old_w == new_w and key in old_map and key in new_map:
            continue
        comp = new_map.get(key) or old_map[key]
        if old_w == new_w and old_w is None:
            continue
        weight_changes.append(
            MobileTriageComponentWeightDiff(
                source=comp.source,
                symbol=comp.symbol,
                old_weight_pct=old_w,
                new_weight_pct=new_w,
            )
        )

    return MobileTriageIndexComponentChange(
        exchange=change.exchange.lower(),
        symbol=norm_sym,
        created_at=_utc_dt(change.created_at),
        added_sources=added_sources,
        removed_sources=removed_sources,
        weight_changes=weight_changes,
    )


def _response_needs_live_upgrade(response: MobileTriageIndexComponentsResponse, now_dt: datetime) -> bool:
    if not response.snapshots:
        return False
    for snap in response.snapshots:
        if not snap.from_cache:
            continue
        age_s = (now_dt - _utc_dt(snap.observed_at)).total_seconds()
        if age_s > FULL_CACHE_TTL_SECONDS or not snap.components:
            return True
        if any(
            (it.weight_pct is None or it.weight_pct > 0.0) and _positive_finite(it.price_1x or it.price) is None
            for it in snap.components
        ):
            return True
    return False


def _db_snap_is_fresh_and_priced(snap: IndexComponentSnapshot, now_dt: datetime) -> bool:
    if not snap.components:
        return False
    age_s = (now_dt - _utc_dt(snap.observed_at)).total_seconds()
    if age_s > FULL_CACHE_TTL_SECONDS:
        return False
    return all(
        (c.weight is not None and c.weight <= 0.0) or _positive_finite(c.price) is not None
        for c in snap.components
    )


def _project_for_route(
    response: MobileTriageIndexComponentsResponse,
    *,
    buy_exchange: str | None,
    sell_exchange: str | None,
    from_memory_cache: bool,
) -> MobileTriageIndexComponentsResponse:
    priority: dict[str, int] = {}
    buy = (buy_exchange or "").strip().lower()
    sell = (sell_exchange or "").strip().lower()
    if buy in _SUPPORTED_5_SET:
        priority[buy] = 0
    if sell in _SUPPORTED_5_SET and sell not in priority:
        priority[sell] = 1
    order = {ex: idx for idx, ex in enumerate(SUPPORTED_5)}
    snapshots = sorted(
        (
            snap.model_copy(update={"from_cache": True})
            if from_memory_cache and not snap.from_cache
            else snap
            for snap in response.snapshots
        ),
        key=lambda snap: (priority.get(snap.exchange, 2), order.get(snap.exchange, 99)),
    )
    summary = _build_divergence_summary(
        snapshots,
        buy_exchange=buy_exchange,
        sell_exchange=sell_exchange,
    )
    return response.model_copy(update={"snapshots": snapshots, "divergence_summary": summary})


class MobileIndexComponentCache:
    """挂在 app.state.mobile_index_component_cache 的有界分级缓存与 Single-Flight 协调器。"""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        now_fn: Callable[[], datetime] | None = None,
        per_call_timeout: float = PER_CALL_TIMEOUT_SECONDS,
    ) -> None:
        self._clock = clock or time.monotonic
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._per_call_timeout = per_call_timeout
        self._entries: OrderedDict[str, tuple[float, float, int, MobileTriageIndexComponentsResponse]] = OrderedDict()
        self._negative_until: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._inflight: dict[tuple[str, bool, bool], asyncio.Task[MobileTriageIndexComponentsResponse]] = {}
        self._gen_counter = 0
        self._sem = asyncio.Semaphore(MAX_CONCURRENCY)
        self.refresh_limits = MobileQueryLimits(
            set(),
            logger=logger,
            label="指数成分刷新",
            log_upstream=_log_upstream,
            clock=self._clock,
            min_start_interval_seconds=REFRESH_MIN_INTERVAL_SECONDS,
        )

    def _prune_negative(self, now_m: float) -> None:
        expired = [key for key, until in self._negative_until.items() if until <= now_m]
        for key in expired:
            del self._negative_until[key]
        while len(self._negative_until) > NEGATIVE_CACHE_MAX_ENTRIES:
            self._negative_until.popitem(last=False)

    def _mark_negative(self, exchange: str, raw_symbol: str, now_m: float) -> None:
        key = (exchange, raw_symbol)
        self._negative_until[key] = now_m + NEGATIVE_CACHE_TTL_SECONDS
        self._negative_until.move_to_end(key)
        self._prune_negative(now_m)

    def _put_entry(
        self,
        norm_sym: str,
        now_m: float,
        ttl: float,
        gen: int,
        response: MobileTriageIndexComponentsResponse,
    ) -> None:
        existing = self._entries.get(norm_sym)
        if existing is not None and existing[2] > gen:
            # 防止晚完成的旧非刷新任务回写覆盖新实抓缓存
            return
        self._entries[norm_sym] = (now_m, ttl, gen, response)
        self._entries.move_to_end(norm_sym)
        while len(self._entries) > CACHE_MAX_SYMBOLS:
            self._entries.popitem(last=False)

    def _get_entry(self, norm_sym: str, now_m: float) -> MobileTriageIndexComponentsResponse | None:
        cached = self._entries.get(norm_sym)
        if cached is None:
            return None
        fetched_m, ttl, _gen, response = cached
        if now_m - fetched_m >= ttl:
            self._entries.pop(norm_sym, None)
            return None
        self._entries.move_to_end(norm_sym)
        return response

    async def get(
        self,
        state: Any,
        *,
        session_hash: str,
        symbol: str,
        buy_exchange: str | None = None,
        sell_exchange: str | None = None,
        refresh: bool = False,
        live_prices: bool = False,
    ) -> MobileTriageIndexComponentsResponse:
        norm_sym = normalize_query_symbol(symbol)
        if refresh:
            # 仅调用 start() 检查每会话 5s 限频，严禁调用 run() 关闭全局采集连接池
            self.refresh_limits.start(session_hash, "refresh")

        store = getattr(state, "snapshot_store", None)
        canonical_sym, preselected_markets = _select_active_markets(store, norm_sym)

        now_m = self._clock()
        now_dt = _utc_dt(self._now_fn())
        if not refresh:
            cached = self._get_entry(canonical_sym, now_m)
            if cached is not None and (not live_prices or not _response_needs_live_upgrade(cached, now_dt)):
                return _project_for_route(
                    cached,
                    buy_exchange=buy_exchange,
                    sell_exchange=sell_exchange,
                    from_memory_cache=True,
                )

        # 按 (canonical_sym, refresh, live_prices) 隔离 Single-Flight，避免旧 DB 任务串台
        inflight_key = (canonical_sym, bool(refresh), bool(live_prices))
        task = self._inflight.get(inflight_key)
        if not refresh and (task is None or task.done()):
            for alt_key in ((canonical_sym, True, True), (canonical_sym, True, False), (canonical_sym, False, True)):
                live_task = self._inflight.get(alt_key)
                if live_task is not None and not live_task.done():
                    task = live_task
                    inflight_key = alt_key
                    break
        if task is None or task.done():
            if refresh or live_prices:
                self._gen_counter += 1
            req_gen = self._gen_counter
            task = asyncio.create_task(
                self._load_uncached(
                    state,
                    norm_sym=canonical_sym,
                    selected_markets=preselected_markets,
                    refresh=refresh,
                    live_prices=live_prices,
                    req_gen=req_gen,
                )
            )
            self._inflight[inflight_key] = task

            def _cleanup(
                done: asyncio.Task[MobileTriageIndexComponentsResponse],
                key: tuple[str, bool, bool] = inflight_key,
            ) -> None:
                if self._inflight.get(key) is done:
                    self._inflight.pop(key, None)
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(_cleanup)

        base_response = await asyncio.shield(task)
        return _project_for_route(
            base_response,
            buy_exchange=buy_exchange,
            sell_exchange=sell_exchange,
            from_memory_cache=False,
        )

    async def _load_uncached(
        self,
        state: Any,
        *,
        norm_sym: str,
        selected_markets: dict[str, MarketSnapshot],
        refresh: bool,
        live_prices: bool,
        req_gen: int,
    ) -> MobileTriageIndexComponentsResponse:
        now_dt = _utc_dt(self._now_fn())
        now_m = self._clock()
        self._prune_negative(now_m)

        repo = getattr(state, "index_component_repo", None)
        providers = _extract_providers(getattr(state, "index_component_provider", None))
        store = getattr(state, "snapshot_store", None)
        ref_markets_1x = _collect_reference_markets_1x(store, norm_sym, now_dt)

        db_candidates = _candidate_db_symbols(norm_sym, selected_markets)

        db_snapshots_by_ex: dict[str, IndexComponentSnapshot] = {}
        recent_changes: list[MobileTriageIndexComponentChange] = []
        if repo is not None:
            try:
                raw_snaps = await repo.list_snapshots_exact(db_candidates)
                for snap in raw_snaps:
                    ex = snap.exchange.lower()
                    if ex not in _SUPPORTED_5_SET:
                        continue
                    prev = db_snapshots_by_ex.get(ex)
                    if prev is None or _utc_dt(snap.observed_at) > _utc_dt(prev.observed_at):
                        db_snapshots_by_ex[ex] = snap
            except Exception as exc:  # noqa: BLE001
                _log_upstream(f"DB snapshot read failed ({norm_sym}): {type(exc).__name__}: {exc}")

            since_dt = now_dt - timedelta(days=CHANGE_LOOKBACK_DAYS)
            try:
                raw_changes = await repo.list_changes_exact(
                    db_candidates,
                    since_iso=since_dt.isoformat(),
                    limit=MAX_RECENT_CHANGES * 2,
                )
                filtered = [
                    _to_mobile_change(change, norm_sym)
                    for change in raw_changes
                    if change.exchange.lower() in _SUPPORTED_5_SET and _utc_dt(change.created_at) >= since_dt
                ]
                filtered.sort(key=lambda item: item.created_at, reverse=True)
                recent_changes = filtered[:MAX_RECENT_CHANGES]
            except Exception as exc:  # noqa: BLE001
                _log_upstream(f"DB changes read failed ({norm_sym}): {type(exc).__name__}: {exc}")

        to_fetch: list[tuple[str, MarketSnapshot, Any]] = []
        for ex in SUPPORTED_5:
            market = selected_markets.get(ex)
            provider = providers.get(ex)
            if market is None or provider is None:
                continue
            if not refresh and ex in db_snapshots_by_ex:
                if not live_prices or _db_snap_is_fresh_and_priced(db_snapshots_by_ex[ex], now_dt):
                    continue
            if now_m < self._negative_until.get((ex, market.raw_symbol), 0.0):
                continue
            to_fetch.append((ex, market, provider))

        live_snapshots_by_ex: dict[str, MobileTriageIndexComponentSnapshot] = {}
        transient_failure = False

        async def _fetch_one(ex: str, market: MarketSnapshot, provider: Any) -> None:
            nonlocal transient_failure
            query_market = prepare_component_query_market(market)
            async with self._sem:
                try:
                    snap = await asyncio.wait_for(
                        provider.fetch_market_component(query_market),
                        timeout=self._per_call_timeout,
                    )
                except TimeoutError:
                    transient_failure = True
                    _log_upstream(f"{ex} timeout for {norm_sym}")
                    return
                except ValueError as exc:
                    self._mark_negative(ex, market.raw_symbol, self._clock())
                    _log_upstream(f"{ex} value error for {norm_sym}: {exc}")
                    return
                except Exception as exc:  # noqa: BLE001
                    status = _extract_http_status(exc)
                    if status in (400, 404):
                        self._mark_negative(ex, market.raw_symbol, self._clock())
                        _log_upstream(f"{ex} unsupported ({status}) for {norm_sym}")
                    else:
                        transient_failure = True
                        _log_upstream(f"{ex} fetch error for {norm_sym}: {type(exc).__name__}: {exc}")
                    return

            if snap is None or not snap.components:
                return

            normalized_idx = normalize_rest_index_price(
                snap.index_price,
                raw_symbol=market.raw_symbol,
                symbol=market.symbol,
                symbol_alias_original_symbol=market.symbol_alias_original_symbol,
                symbol_alias_price_multiplier=market.symbol_alias_price_multiplier,
            )
            if normalized_idx is None:
                normalized_idx = _market_index_1x(market)

            comp_items, spot_pct, perp_pct, recon_idx = _build_component_items_and_metrics(
                snap.components,
                market=market,
                ref_index_1x=normalized_idx,
                ref_markets_1x=ref_markets_1x,
                allow_clamp_compare=True,
            )
            live_snapshots_by_ex[ex] = MobileTriageIndexComponentSnapshot(
                exchange=ex,
                symbol=norm_sym,
                raw_symbol=market.raw_symbol,
                observed_at=_utc_dt(snap.observed_at),
                index_price=normalized_idx,
                reconstructed_index_price=recon_idx,
                spot_weight_pct=spot_pct,
                perp_weight_pct=perp_pct,
                source=snap.source,
                from_cache=False,
                components=comp_items,
            )

        if to_fetch:
            await asyncio.gather(*(_fetch_one(ex, market, provider) for ex, market, provider in to_fetch))

        final_snapshots: list[MobileTriageIndexComponentSnapshot] = []
        has_db = False
        has_live = False
        present_exchanges: set[str] = set()

        for ex in SUPPORTED_5:
            if ex in live_snapshots_by_ex:
                final_snapshots.append(live_snapshots_by_ex[ex])
                present_exchanges.add(ex)
                has_live = True
            elif ex in db_snapshots_by_ex:
                db_snap = db_snapshots_by_ex[ex]
                market = selected_markets.get(ex)
                # DB 表不存 index_price，统一用活跃合约 1x 指数价回填
                idx_price = _positive_finite(db_snap.index_price)
                if idx_price is None:
                    idx_price = _market_index_1x(market)
                raw_sym = market.raw_symbol if market is not None else (
                    db_snap.symbol if db_snap.symbol.upper() != norm_sym else None
                )
                db_obs = _utc_dt(db_snap.observed_at)
                db_is_fresh = (now_dt - db_obs).total_seconds() <= FULL_CACHE_TTL_SECONDS
                comp_items, spot_pct, perp_pct, recon_idx = _build_component_items_and_metrics(
                    db_snap.components,
                    market=market,
                    ref_index_1x=idx_price,
                    ref_markets_1x=ref_markets_1x,
                    allow_clamp_compare=db_is_fresh,
                )
                final_snapshots.append(
                    MobileTriageIndexComponentSnapshot(
                        exchange=ex,
                        symbol=norm_sym,
                        raw_symbol=raw_sym,
                        observed_at=db_obs,
                        index_price=idx_price,
                        reconstructed_index_price=recon_idx,
                        spot_weight_pct=spot_pct,
                        perp_weight_pct=perp_pct,
                        source=db_snap.source,
                        from_cache=True,
                        components=comp_items,
                    )
                )
                present_exchanges.add(ex)
                has_db = True

        source_mode: Literal["db", "live", "db_plus_live", "empty"]
        if has_db and has_live:
            source_mode = "db_plus_live"
        elif has_live:
            source_mode = "live"
        elif has_db:
            source_mode = "db"
        else:
            source_mode = "empty"

        missing_exchanges = [
            ex for ex in SUPPORTED_5
            if ex in selected_markets and ex not in present_exchanges
        ]

        response = MobileTriageIndexComponentsResponse(
            symbol=norm_sym,
            fetched_at=now_dt,
            source_mode=source_mode,
            supported_exchanges=list(SUPPORTED_5),
            snapshots=final_snapshots,
            recent_changes=recent_changes,
            missing_exchanges=missing_exchanges,
        )
        ttl = TRANSIENT_CACHE_TTL_SECONDS if transient_failure else FULL_CACHE_TTL_SECONDS
        self._put_entry(norm_sym, self._clock(), ttl, req_gen, response)
        return response


def get_mobile_index_component_cache(state: Any) -> MobileIndexComponentCache:
    cache = getattr(state, "mobile_index_component_cache", None)
    if cache is None:
        cache = MobileIndexComponentCache()
        state.mobile_index_component_cache = cache
    return cache
