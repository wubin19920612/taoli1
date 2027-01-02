"""Request-local projection of the Astro floating panel and its instrument snapshots."""

import hashlib
import logging
from collections import OrderedDict, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from functools import cache
from math import isfinite
from sys import int_info
from time import monotonic
from types import SimpleNamespace

from fastapi.responses import Response

from app.runtime.cache_epochs import (
    build_json_or_304_response,
    compute_weak_etag,
    current_astro_cards_epoch,
    current_astro_drafts_epoch,
    current_mobile_pins_epoch,
)
from app.runtime.perf_flags import perf_mobile_summary_ttl_ms

from app.api.routes_instruments import (
    _astro_pair_bases,
    _best_symbol,
    _candidate_symbols,
    _market_age_seconds,
    _market_hyperliquid_dex,
    _market_identity,
    _matches_hyperliquid_dex,
    _risk_settings,
)
from app.models.instrument import INSTRUMENT_LOOKUP_EXCHANGES
from app.models.market import MarketSnapshot, MarketType
from app.models.mobile import MobileCard, MobileStepTier, MobileSummary
from app.models.pair_spread import normalize_pair_spread_symbol
from app.services.astro_thresholds import effective_ratio_scale, is_ratio_pair_type, position_to_pct
from app.services.symbol_aliases import SymbolAliasResolver

logger = logging.getLogger(__name__)

EXCHANGE_LABELS = {
    "aster": "Aster",
    "binance": "Binance",
    "binance_alpha": "Binance Alpha",
    "bitget": "Bitget",
    "bybit": "Bybit",
    "gate": "Gate",
    "hyperliquid": "Hyperliquid",
    "lighter": "Lighter",
    "rh-lighter": "RH Lighter",
    "arcus": "Arcus",
    "okx": "OKX",
}


def number(value):
    if isinstance(value, bool) or not isinstance(value, (str, float, int)):
        return None
    try:
        parsed = float(value)
    except (ValueError, OverflowError):
        return None
    return parsed if isfinite(parsed) else None


def decimal_number(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    try:
        parsed = Decimal(str(value)) if isinstance(value, float) else Decimal(value)
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() else None


def malformed(value, *, allow_infinity=True):
    # Astro uses infinity as an inactive position threshold.
    if value in (None, "") or number(value) is not None:
        return False
    if not allow_infinity:
        return True
    try:
        return not (isinstance(value, (str, float, int)) and not isinstance(value, bool)
                    and float(value) in (float("inf"), float("-inf")))
    except (ValueError, OverflowError):
        return True


def positive(value):
    parsed = number(value)
    return parsed if parsed is not None and parsed > 0 else None


def text_field(pair, key, default=""):
    value = pair.get(key)
    return value if isinstance(value, str) and value else default


def spread_pct(left, right):
    return (right - left) / ((left + right) / 2) * 100


def ratio_mode(pair):
    return is_ratio_pair_type(pair.get("type"))


def condition(pair, field):
    value = number(pair.get(field))
    if ratio_mode(pair):
        try:
            return position_to_pct(
                value, pair["type"], regression_value=pair.get("regressionValue"),
                rate_multiply=pair.get("rateMultiply"),
            )
        except (ValueError, ArithmeticError):
            return None
    return value * 100 if value is not None else None


def _is_inf_raw(raw) -> bool:
    if isinstance(raw, bool) or raw is None:
        return False
    if isinstance(raw, (int, float)):
        return not isfinite(float(raw)) and raw in (float("inf"), float("-inf"))
    if isinstance(raw, str):
        return raw.strip().lower() in ("infinity", "+infinity", "-infinity", "inf", "+inf", "-inf")
    return False


def _position_value_to_pct(pair, raw_pos):
    if _is_inf_raw(raw_pos):
        return None
    value = number(raw_pos)
    if value is None:
        return None
    if ratio_mode(pair):
        try:
            return position_to_pct(
                value, pair["type"], regression_value=pair.get("regressionValue"),
                rate_multiply=pair.get("rateMultiply"),
            )
        except (ValueError, ArithmeticError):
            return None
    return value * 100


def parse_step_tiers(pair, field: str, *, descending: bool = False) -> list[dict]:
    """解析 Astro stepOpen / stepClose 原始数组为规范化档位字典列表（纯只读，无副作用）。"""
    raw = pair.get(field)
    if not isinstance(raw, (list, tuple)) or not raw:
        return []
    tiers: list[dict] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        limit_val = number(item.get("limit"))
        if limit_val is None or limit_val < 0:
            continue
        raw_pos = item.get("position")
        if raw_pos is None or (isinstance(raw_pos, str) and not raw_pos.strip()):
            continue
        if not _is_inf_raw(raw_pos) and number(raw_pos) is None:
            continue
        pct_val = _position_value_to_pct(pair, raw_pos)
        tiers.append({
            "position_raw": str(raw_pos).strip(),
            "pct": pct_val,
            "limit_usdt": float(limit_val),
            "is_active": False,
        })
    if not tiers:
        return []
    tiers.sort(key=lambda t: t["limit_usdt"], reverse=descending)
    return tiers


def has_active_step_tiers(pair, field: str) -> bool:
    """判断卡片是否配置了至少一档有效的梯度开清（stepOpen / stepClose）。"""
    return bool(parse_step_tiers(pair, field))


def resolve_step_conditions(pair, current_single_leg_notional: float) -> dict:
    """按 Astro 官方 Docs/STEP.md 口径计算当前生效的梯度开清条件与限额。

    - stepOpen：按 limit 升序，匹配首个 limit > current_notional 的档位；已满梯取末档并标 capped=True。
    - stepClose：按 limit 降序，持仓 > 0 时匹配首个 limit < current_notional 的档位；空仓优先取 limit == 0 档（缺则取末档）。
    """
    cur_ntl = max(0.0, float(current_single_leg_notional or 0.0))
    open_tiers = parse_step_tiers(pair, "stepOpen", descending=False)
    close_tiers = parse_step_tiers(pair, "stepClose", descending=True)

    has_step_open = bool(open_tiers)
    step_open_limit_usdt = None
    step_open_capped = False
    open_pct = None
    if has_step_open:
        active_idx = next((i for i, t in enumerate(open_tiers) if t["limit_usdt"] > cur_ntl), None)
        if active_idx is None:
            active_idx = len(open_tiers) - 1
            step_open_capped = True
        open_tiers[active_idx]["is_active"] = True
        open_pct = open_tiers[active_idx]["pct"]
        step_open_limit_usdt = open_tiers[active_idx]["limit_usdt"]

    has_step_close = bool(close_tiers)
    close_pct = None
    if has_step_close:
        if cur_ntl > 0:
            active_idx = next((i for i, t in enumerate(close_tiers) if t["limit_usdt"] < cur_ntl), len(close_tiers) - 1)
        else:
            active_idx = next((i for i, t in enumerate(close_tiers) if t["limit_usdt"] == 0.0), len(close_tiers) - 1)
        close_tiers[active_idx]["is_active"] = True
        close_pct = close_tiers[active_idx]["pct"]

    return {
        "has_step_open": has_step_open,
        "has_step_close": has_step_close,
        "step_open_tiers": open_tiers,
        "step_close_tiers": close_tiers,
        "step_open_limit_usdt": step_open_limit_usdt,
        "step_open_capped": step_open_capped,
        "open_pct": open_pct,
        "close_pct": close_pct,
    }


CONDITION_FIELDS = {"open_condition_pct": "openPosition", "close_condition_pct": "closePosition"}
AMOUNT_FIELDS = {"max_trade_usdt": "maxTradeUSDT", "min_notional": "minNotional", "max_notional": "maxNotional"}


def card_amounts(pair):
    values = {key: number(pair.get(field)) for key, field in AMOUNT_FIELDS.items()}
    raw_leverage = pair.get("leverage")
    leverage = decimal_number(raw_leverage) if number(raw_leverage) is not None else None
    values["leverage"] = int(leverage) if leverage is not None and leverage == leverage.to_integral_value() else None
    return values


def _param_values(pair: dict) -> dict:
    return {key: condition(pair, field) for key, field in CONDITION_FIELDS.items()} | card_amounts(pair)


def _compact_number(value: Decimal | float | int) -> str:
    exact = Decimal(str(value)) if isinstance(value, float) else Decimal(value)
    if exact.is_zero():
        return "0"
    # Avoid expanding an upstream exponent into thousands of zeroes just to hash it.
    notation = "e" if abs(exact.adjusted()) > int_info.default_max_str_digits else "f"
    digits, marker, exponent = format(exact, notation).partition("e")
    if "." in digits:
        digits = digits.rstrip("0").rstrip(".")
    return digits + marker + exponent


def card_params_version(pair: dict) -> str:
    values = {key: condition(pair, field) for key, field in CONDITION_FIELDS.items()}
    values.update({key: decimal_number(pair.get(field)) for key, field in AMOUNT_FIELDS.items()})
    values["leverage"] = decimal_number(pair.get("leverage"))
    parts = []
    for key, value in sorted(values.items()):
        canonical = "null" if value is None else _compact_number(value)
        parts.append(f"{key}={canonical}")
    return hashlib.sha256("|".join(parts).encode("ascii")).hexdigest()[:32]


@dataclass(frozen=True)
class Leg:
    exchange: str
    market_type: MarketType
    symbol: str
    dex: str


def legs_for(pair):
    bases = _astro_pair_bases(pair)
    if bases is None:
        return ()
    kind = text_field(pair, "type", "FF").upper()
    legs = []
    for index, (base, side, prefix) in enumerate(zip(bases, ("buyEx", "sellEx"), ("a", "b"))):
        venue = text_field(pair, side).strip().lower().removeprefix("gc-")
        exchange = {"hl": "hyperliquid", "bitgetr": "bitget"}.get(venue, venue)
        symbol = base.strip().upper().translate(str.maketrans("", "", "-_/"))
        if not symbol.endswith(("USDT", "USDC", "USD")):
            symbol += "USDT"
        dex = (
            (text_field(pair, prefix + "EffectiveHlDex") or text_field(pair, prefix + "HlDex"))
            .strip()
            .lower()
        )
        legs.append(
            Leg(
                exchange,
                MarketType.SPOT if kind[index : index + 1] == "S" else MarketType.FUTURE,
                symbol,
                dex if exchange == "hyperliquid" else "",
            )
        )
    return tuple(legs)


def select_default_hyperliquid_dex(available_dexes) -> str:
    """Astro 缺省 HlDex 回退规则：主站优先，其次 xyz，再次唯一非下架子 DEX。"""
    normalized = {
        (dex.strip().lower() or "main")
        for dex in available_dexes
        if isinstance(dex, str)
    }
    if not normalized or "main" in normalized:
        return "main"
    if "xyz" in normalized:
        return "xyz"
    if len(normalized) == 1:
        return next(iter(normalized))
    return "main"


def infer_hyperliquid_card_dex_from_store(request, settings, resolver, leg) -> tuple[str, bool]:
    """从内存行情快照推断卡片缺省 Hyperliquid DEX；返回 (dex, authoritative)。"""
    requested = normalize_pair_spread_symbol(leg.symbol)
    scope = resolver.resolve(
        exchange="hyperliquid",
        symbol=requested,
        market_type=leg.market_type,
    ).dex
    if scope is not None:
        return "main", True
    store = getattr(request.app.state, "snapshot_store", None)
    if store is None:
        return "main", False
    candidates = _candidate_symbols(requested, settings, None)
    candidate_set = set(candidates)
    index_getter = getattr(store, "get_instrument_symbol_index", None)
    if callable(index_getter):
        by_symbol = index_getter()
        rows = [
            row
            for sym in dict.fromkeys(candidates)
            for row in by_symbol.get(sym, ())
            if row.exchange == "hyperliquid" and row.market_type == leg.market_type
        ]
    else:
        rows = [
            row
            for row in store.get_all_markets()
            if row.exchange == "hyperliquid"
            and row.market_type == leg.market_type
            and row.symbol.upper() in candidate_set
        ]
    if not rows:
        return "main", False
    best = _best_symbol(candidates, rows)
    dexes = [_market_hyperliquid_dex(row) for row in rows if row.symbol.upper() == best]
    if not dexes:
        return "main", False
    return select_default_hyperliquid_dex(dexes), True


def market_lookup(request, settings):
    # Index the same collector publication once. The instrument page selects
    # its canonical candidate within the requested DEX, then the latest row per
    # exact raw identity. Avoid building unrelated spreads or fetching routes.
    store = request.app.state.snapshot_store
    index_getter = getattr(store, "get_instrument_symbol_index", None)
    if callable(index_getter):
        by_symbol = index_getter()
    else:
        by_symbol = defaultdict(list)
        for market in store.get_all_markets():
            if market.exchange in INSTRUMENT_LOOKUP_EXCHANGES:
                by_symbol[market.symbol.upper()].append(market)
    resolver = SymbolAliasResolver(settings.symbol_aliases)
    validator = getattr(request.app.state, "market_validation", None)
    by_query = {}

    @cache
    def lookup(leg):
        # The instrument query resolves aliases when the card omits its DEX.
        # astroMarket then requires main within that query's returned markets.
        dex = leg.dex or None
        key = (leg.symbol, dex)
        if key not in by_query:
            requested = normalize_pair_spread_symbol(leg.symbol)
            scope = (
                dex
                or resolver.resolve(
                    exchange="hyperliquid", symbol=requested, market_type=MarketType.FUTURE
                ).dex
            )
            candidates = _candidate_symbols(requested, settings, scope)
            rows = [
                row
                for symbol in dict.fromkeys(candidates)
                for row in by_symbol.get(symbol, ())
                if _matches_hyperliquid_dex(row, scope)
            ]
            best = _best_symbol(candidates, rows)
            latest = {}
            for row in rows:
                if row.symbol.upper() == best:
                    identity = _market_identity(row)
                    if identity not in latest or row.timestamp > latest[identity].timestamp:
                        latest[identity] = row
            by_query[key] = (scope, sorted(latest.values(), key=lambda row: row.raw_symbol))
        scope, candidate_rows = by_query[key]
        annotated_rows = []
        for row in candidate_rows:
            if row.exchange != leg.exchange or row.market_type != leg.market_type:
                continue
            row = validator.annotate(row) if validator else row
            market_dex = row.dex
            if not market_dex and leg.exchange == "hyperliquid":
                prefix, separator, _ = row.raw_symbol.partition(":")
                market_dex = (prefix if separator else "") or "main"
            annotated_rows.append(((market_dex or "").lower(), row))
        if leg.exchange == "hyperliquid":
            if leg.dex:
                requested_dex = leg.dex
            elif scope is not None:
                requested_dex = "main"
            else:
                requested_dex = select_default_hyperliquid_dex(
                    [market_dex for market_dex, _ in annotated_rows]
                )
        else:
            requested_dex = ""
        return [row for market_dex, row in annotated_rows if market_dex == requested_dex]

    return lookup


def executable_price(market: MarketSnapshot, side: str):
    value = positive(getattr(market, side))
    if value is not None:
        return value
    if market.bid is not None and market.ask is not None:
        return positive((market.bid + market.ask) / 2)
    for fallback in (market.mark_price, market.bid, market.ask):
        if fallback is not None:
            return positive(fallback)
    return None


def difference(left, right):
    return left - right if left is not None and right is not None else None


def _card_leg_dex(leg, selected_market: MarketSnapshot | None, fallback_market: MarketSnapshot | None) -> str | None:
    if leg.exchange != "hyperliquid":
        return None
    if leg.dex:
        return leg.dex
    matched = selected_market or fallback_market
    if matched is not None:
        return _market_hyperliquid_dex(matched)
    return "main"


def _touch_mobile_holding_bbo_sources(app_state, cards: list[MobileCard]) -> None:
    """非阻塞为手机端持仓卡保活 Gate/HL WS 置顶与 Layer 2 CEX BBO（replace=False，绝不冲掉 Web 目标）。"""
    holding = [card for card in cards if card.holding]
    if not holding:
        return
    try:
        from app.services.astro_card_live_bbo import extract_live_bbo_targets

        proxies = [
            SimpleNamespace(
                holding=card.holding,
                state=card.state,
                upstream_order=idx,
                type=card.type,
                buy_ex=card.buy_ex,
                sell_ex=card.sell_ex,
                raw_symbol_a=card.raw_symbol_a,
                raw_symbol_b=card.raw_symbol_b,
            )
            for idx, card in enumerate(holding)
        ]
        gate_pins, cex_targets = extract_live_bbo_targets(proxies)
    except Exception:  # noqa: BLE001 - 任何保活异常不得拖挂手机汇总主链路
        logger.debug("mobile holding extract_live_bbo_targets failed", exc_info=False)
        return

    gate_rt = getattr(app_state, "gate_bbo_runtime", None)
    pin_fn = getattr(gate_rt, "pin_subscriptions", None)
    if callable(pin_fn):
        try:
            pin_fn(gate_pins, replace=False)
        except Exception:  # noqa: BLE001
            logger.debug("Gate BBO pin_subscriptions (mobile) failed", exc_info=False)

    hl_stream = getattr(app_state, "hyperliquid_bbo_stream", None)
    hl_pin_fn = getattr(hl_stream, "pin_coins", None)
    if callable(hl_pin_fn):
        try:
            hl_pins: list[str] = []
            hl_seen: set[str] = set()
            for card in holding:
                ctype = (card.type or "FF").strip().upper()
                for ex, is_spot, raw_sym in (
                    (card.buy_ex, ctype[0:1] == "S", card.raw_symbol_a),
                    (card.sell_ex, ctype[1:2] == "S", card.raw_symbol_b),
                ):
                    norm_ex = (ex or "").strip().lower().removeprefix("gc-")
                    if norm_ex not in ("hyperliquid", "hl", "hyper") or is_spot:
                        continue
                    cleaned = (raw_sym or "").strip()
                    if cleaned and not cleaned.startswith("@") and "/" not in cleaned and cleaned not in hl_seen:
                        hl_seen.add(cleaned)
                        hl_pins.append(cleaned)
            if hl_pins:
                hl_pin_fn(hl_pins, replace=False, source="astro")
        except Exception:  # noqa: BLE001
            logger.debug("Hyperliquid BBO pin_coins (mobile) failed", exc_info=False)

    live_bbo = getattr(app_state, "astro_card_live_bbo", None)
    touch_fn = getattr(live_bbo, "touch", None)
    if callable(touch_fn):
        try:
            touch_fn(cex_targets, replace=False)
        except Exception:  # noqa: BLE001
            logger.debug("AstroCardLiveBbo touch (mobile) failed", exc_info=False)


def build_card(pair, legs, lookup, now, stale_after, *, grace_seconds: float | None = None):
    # 懒加载共享展示新鲜度与宽限窗常量，避免与 astro_card_projection 产生顶层循环导入
    from app.services.astro_card_projection import (
        DISPLAY_STALE_GRACE_SECONDS,
        _market_display_age_seconds,
        is_market_display_fresh,
    )

    grace_limit = max(
        stale_after,
        DISPLAY_STALE_GRACE_SECONDS if grace_seconds is None else grace_seconds,
    )
    markets, fallback_markets, ages, stale_ages = [], [], [], []
    error = "" if legs else "无法从卡片名称识别两腿标的"
    for leg in legs:
        candidates = []
        for row in lookup(leg):
            strict_age = _market_age_seconds(row, now)
            disp_age = _market_display_age_seconds(row, now)
            ws_fresh, _ws_disp_age = is_market_display_fresh(row, now, stale_after)
            candidates.append((row, strict_age, disp_age, ws_fresh))
        selected_ws = next((item for item in candidates if item[3]), None)
        selected_overlay = None if selected_ws is not None else next(
            (item for item in candidates if item[2] <= stale_after),
            None,
        )
        fb_best = min(candidates, key=lambda item: item[1], default=None)
        if selected_ws is not None:
            markets.append(selected_ws[0])
            fallback_markets.append(fb_best[0] if fb_best else selected_ws[0])
            ages.append(selected_ws[1])
        elif selected_overlay is not None:
            # Layer 2 实时 BBO 鲜活续命：展示态正常实时不标暂滞（写操作风控门禁独立不受影响）
            markets.append(selected_overlay[0])
            fallback_markets.append(fb_best[0] if fb_best else selected_overlay[0])
            ages.append(selected_overlay[2])
        elif fb_best is not None and fb_best[1] <= grace_limit:
            # 30s~180s 展示宽限窗：保留回退价差/盈亏/费率，仅轻标暂滞
            markets.append(fb_best[0])
            fallback_markets.append(fb_best[0])
            ages.append(fb_best[1])
            stale_ages.append(fb_best[1])
        else:
            markets.append(None)
            fallback_markets.append(fb_best[0] if fb_best else None)
            ages.append(fb_best[1] if fb_best else None)
            if not error:
                venue = EXCHANGE_LABELS.get(leg.exchange, leg.exchange)
                market_type = "现货" if leg.market_type == MarketType.SPOT else "永续"
                error = f"未找到 {venue} {market_type}实时行情"

    a, b = markets or (None, None)
    fallback_a, fallback_b = fallback_markets or (None, None)
    qty_a, qty_b = (abs(number(pair.get(k)) or 0) for k in ("aExPosition", "bExPosition"))
    avg_a, avg_b = (positive(pair.get(k)) for k in ("avgOpenAExPrice", "avgOpenBExPrice"))
    holding = bool(qty_a or qty_b)
    leg_a_notional = qty_a * avg_a if avg_a is not None else None
    leg_b_notional = qty_b * avg_b if avg_b is not None else None
    notional = (leg_a_notional or 0) + (leg_b_notional or 0)
    leg_imbalance = holding and (
        not qty_a or not qty_b or (
            leg_a_notional is not None
            and leg_b_notional is not None
            and abs(leg_a_notional - leg_b_notional) > 0.2 * max(leg_a_notional, leg_b_notional)
        )
    )
    open_now = close_now = profit = None
    scale_dec = effective_ratio_scale(pair)
    if a and b:
        buy_open, sell_open = executable_price(a, "ask"), executable_price(b, "bid")
        buy_close, sell_close = executable_price(a, "bid"), executable_price(b, "ask")
        if None in (buy_open, sell_open, buy_close, sell_close):
            error = "实时行情缺少有效买卖价"
        else:
            if scale_dec is not None:
                scale = 1.0
                if ratio_mode(pair):
                    scale = (
                        float(scale_dec) * (positive(a.symbol_alias_price_multiplier) or 1)
                        / (positive(b.symbol_alias_price_multiplier) or 1)
                    )
                open_now = spread_pct(buy_open, sell_open * scale)
                close_now = spread_pct(buy_close, sell_close * scale)
            if holding and (not qty_a or avg_a is not None) and (not qty_b or avg_b is not None):
                fee_rate = (0.002, 0.0013, 0.0005)[
                    sum(leg.exchange == "hyperliquid" for leg in legs)
                ]
                profit = (
                    (buy_close - (avg_a or 0)) * qty_a
                    + ((avg_b or 0) - sell_close) * qty_b
                    - notional * fee_rate
                )

    if scale_dec is None:
        error = "卡片倍率配置异常"
    enabled = bool(pair.get("status"))
    disable_open, disable_close = bool(pair.get("disableOpen")), bool(pair.get("disableClose"))
    state = "running"
    if not enabled:
        state = "paused"
    elif disable_close:
        state = "close_disabled"
    elif disable_open:
        state = "open_disabled"
    max_single_leg_cost = max(leg_a_notional or 0.0, leg_b_notional or 0.0)
    step_info = resolve_step_conditions(pair, max_single_leg_cost)
    open_condition = (
        step_info["open_pct"]
        if step_info["has_step_open"]
        else condition(pair, "openPosition")
    )
    close_condition = (
        step_info["close_pct"]
        if step_info["has_step_close"]
        else condition(pair, "closePosition")
    )
    open_auto = open_condition is not None and abs(open_condition) < 100
    close_auto = close_condition is not None and abs(close_condition) < 100
    funding_a, funding_b = (row.funding_rate_pct if row else None for row in (a, b))
    # A spot leg has no funding payment. A missing futures rate is unknown.
    cost_a = 0 if a and a.market_type == MarketType.SPOT else funding_a
    income_b = 0 if b and b.market_type == MarketType.SPOT else funding_b
    quote_stale = bool(stale_ages) and not error
    quote_stale_age_s = round(max(stale_ages), 1) if quote_stale else None
    return MobileCard(
        id=text_field(pair, "id", None),
        name=text_field(pair, "name"),
        type=text_field(pair, "type", "FF"),
        buy_ex=text_field(pair, "buyEx"),
        sell_ex=text_field(pair, "sellEx"),
        symbol_a=legs[0].symbol if legs else None,
        symbol_b=legs[1].symbol if legs else None,
        raw_symbol_a=a.raw_symbol if a else (fallback_a.raw_symbol if fallback_a else None),
        raw_symbol_b=b.raw_symbol if b else (fallback_b.raw_symbol if fallback_b else None),
        dex_a=_card_leg_dex(legs[0], a, fallback_a) if legs else None,
        dex_b=_card_leg_dex(legs[1], b, fallback_b) if legs else None,
        enabled=enabled,
        disable_open=disable_open,
        disable_close=disable_close,
        state=state,
        holding=holding,
        open_spread_now=open_now,
        close_spread_now=close_now,
        open_condition=open_condition,
        close_condition=close_condition,
        **card_amounts(pair),
        params_version=card_params_version(pair),
        open_auto=open_auto,
        close_auto=close_auto,
        ratio_mode=ratio_mode(pair),
        effective_ratio_scale=str(scale_dec) if scale_dec is not None else None,
        has_step_open=step_info["has_step_open"],
        has_step_close=step_info["has_step_close"],
        step_open_tiers=[MobileStepTier(**t) for t in step_info["step_open_tiers"]],
        step_close_tiers=[MobileStepTier(**t) for t in step_info["step_close_tiers"]],
        step_open_limit_usdt=step_info["step_open_limit_usdt"],
        step_open_capped=step_info["step_open_capped"],
        gap_to_open=difference(open_now, open_condition) if open_auto else None,
        gap_to_close=difference(close_condition, close_now) if close_auto else None,
        qty_a=qty_a,
        qty_b=qty_b,
        avg_open_a=avg_a,
        avg_open_b=avg_b,
        leg_a_notional=leg_a_notional,
        leg_b_notional=leg_b_notional,
        leg_imbalance=leg_imbalance,
        notional_usdt=notional,
        unrealized_usdt=profit,
        astro_profit=number(pair.get("profit")),
        realized_profit=number(pair.get("realizedProfit"))
        if positive(pair.get("avgCloseAExPrice")) and positive(pair.get("avgCloseBExPrice"))
        else None,
        funding_a=funding_a,
        funding_b=funding_b,
        funding_diff=difference(income_b, cost_a),
        funding_interval_h_a=a.funding_interval_hours if a else None,
        funding_interval_h_b=b.funding_interval_hours if b else None,
        next_funding_at_a=a.funding_next_time if a else None,
        next_funding_at_b=b.funding_next_time if b else None,
        metric_error=error,
        quote_age_s=max(ages) if ages and None not in ages else None,
        quote_stale=quote_stale,
        quote_stale_age_s=quote_stale_age_s,
    )


def _attach_card_time_meta_readonly(
    app_state,
    cards: list[MobileCard],
    total_pairs_count: int,
) -> None:
    """零 I/O 只读复用 web_astro_card_service 已有内存时间元数据与 #T032 单调后缀包络。

    - 绝不触发 SQL 查询，绝不调用 move_to_end() 等可变操作；
    - 仅在 cards 与原始 pairs 顺序一一对应时计算仅基于 created_at_ms 的单调后缀包络；
    - 服务未初始化或单卡无记录时优雅保持 None，确保主链路零阻塞。
    """
    web_svc = getattr(app_state, "web_astro_card_service", None)
    seen_times = getattr(web_svc, "_seen_times", None) if web_svc is not None else None
    time_cache = getattr(web_svc, "_time_meta_cache", None) if web_svc is not None else None
    mobile_touches = getattr(web_svc, "_mobile_touches", None) if web_svc is not None else None

    draft_created = (
        time_cache[1]
        if isinstance(time_cache, tuple) and len(time_cache) >= 3 and isinstance(time_cache[1], Mapping)
        else (
            getattr(web_svc, "_last_draft_created_ro", None)
            if isinstance(getattr(web_svc, "_last_draft_created_ro", None), Mapping)
            else {}
        )
    )
    latest_touch = (
        time_cache[2]
        if isinstance(time_cache, tuple) and len(time_cache) >= 3 and isinstance(time_cache[2], Mapping)
        else {}
    )
    has_seen = isinstance(seen_times, Mapping)
    has_touches = isinstance(mobile_touches, Mapping)

    for idx, card in enumerate(cards):
        card.upstream_order = idx
        cid = (card.id or "").strip()
        if not cid or web_svc is None:
            continue
        seen_entry = seen_times.get(cid) if has_seen else None
        first_seen_ms = (
            int(seen_entry[0])
            if isinstance(seen_entry, tuple) and len(seen_entry) >= 2 and seen_entry[0] is not None
            else None
        )
        is_bootstrap = (
            int(seen_entry[1])
            if isinstance(seen_entry, tuple) and len(seen_entry) >= 2 and seen_entry[1] is not None
            else 1
        )
        touch_mem = mobile_touches.get(cid) if has_touches else None
        mem_created_ms: int | None = None
        if isinstance(touch_mem, tuple):
            if len(touch_mem) >= 3 and touch_mem[2]:
                mem_created_ms = int(touch_mem[2])
            elif len(touch_mem) >= 2 and touch_mem[1] == "created" and touch_mem[0]:
                mem_created_ms = int(touch_mem[0])

        raw_created = draft_created.get(cid)
        created_ms: int | None = int(raw_created) if raw_created else None
        claimed_created = created_ms is not None
        if created_ms is None and mem_created_ms is not None:
            created_ms = mem_created_ms
            claimed_created = True
        if created_ms is None and is_bootstrap == 0 and first_seen_ms is not None and first_seen_ms > 0:
            created_ms = first_seen_ms

        touch = latest_touch.get(cid)
        last_touched_ms = int(touch[0]) if isinstance(touch, tuple) and len(touch) >= 2 and touch[0] else None
        last_touch_kind = str(touch[1]) if isinstance(touch, tuple) and len(touch) >= 2 and touch[1] else None
        if isinstance(touch_mem, tuple) and len(touch_mem) >= 2 and touch_mem[0]:
            m_ts = int(touch_mem[0])
            if last_touched_ms is None or m_ts >= last_touched_ms:
                last_touched_ms = m_ts
                last_touch_kind = str(touch_mem[1]) if touch_mem[1] else last_touch_kind

        if created_ms is not None and (last_touched_ms is None or created_ms > last_touched_ms):
            last_touch_kind = "created" if claimed_created else "seen"
        if last_touch_kind is None and is_bootstrap == 0 and first_seen_ms is not None and first_seen_ms > 0:
            last_touch_kind = "seen"

        card.created_at_ms = created_ms
        card.last_touch_kind = last_touch_kind

    if len(cards) == total_pairs_count:
        env_created = 0
        for idx in range(len(cards) - 1, -1, -1):
            c_ms = cards[idx].created_at_ms or 0
            if c_ms > env_created:
                env_created = c_ms
            cards[idx].sort_created_key_ms = env_created if env_created > 0 else None


def _card_order(card):
    if card.holding:
        return (0 if card.leg_imbalance else 1, card.state == "running", 0)
    return (3 if card.state == "paused" else 2, card.gap_to_open is None, -(card.gap_to_open or 0))


async def summary(request, pairs):
    now = datetime.now(UTC)
    # Astro stores its cache timestamp on the monotonic clock.
    cached_at = getattr(request.app.state.astro_client, "_pairs_cached_at", None)
    age = max(0.0, monotonic() - cached_at) if cached_at is not None else None
    from app.services.astro_card_projection import apply_live_bbo_overlay

    settings = await _risk_settings(request)
    base_lookup = market_lookup(request, settings)
    app_state = request.app.state
    stale_after = settings.stale_after_seconds

    @cache
    def lookup(leg):
        rows = base_lookup(leg)
        if not rows:
            return rows
        return [
            apply_live_bbo_overlay(
                row,
                app_state=app_state,
                now=now,
                stale_after=stale_after,
            )
            for row in rows
        ]

    try:
        pins = await request.app.state.mobile_pins_repo.list()
    except Exception:
        logger.warning("Failed to read mobile card pins", exc_info=True)
        pins = {}
    cards = []
    for pair in pairs:
        try:
            malformed_text = not isinstance(pair.get("name"), str) or any(
                pair.get(key) is not None and not isinstance(pair[key], str)
                for key in ("type", "buyEx", "sellEx", "aEffectiveHlDex", "aHlDex",
                            "bEffectiveHlDex", "bHlDex")
            )
            legs = () if malformed_text else legs_for(pair)
            card = build_card(pair, legs, lookup, now, stale_after)
            malformed_number = legs and any(
                malformed(pair.get(key), allow_infinity=key in CONDITION_FIELDS.values())
                for key in ("openPosition", "closePosition", "regressionValue",
                            "aExPosition", "bExPosition", "avgOpenAExPrice", "avgOpenBExPrice",
                            "avgCloseAExPrice", "avgCloseBExPrice", "profit", "realizedProfit")
            )
            if malformed_text or malformed_number or effective_ratio_scale(pair) is None:
                card.metric_error = "卡片数据格式异常"
        except Exception:  # noqa: BLE001 - isolate malformed cards from the rest of the summary.
            card = build_card(pair if isinstance(pair, Mapping) else {}, (), lookup, now,
                              stale_after)
            card.metric_error = "卡片数据格式异常"
        card.pinned_at = pins.get(card.id)
        cards.append(card)
    # 必须在 _card_order 重排之前赋值 upstream_order 并计算 #T032 单调后缀包络
    _attach_card_time_meta_readonly(app_state, cards, len(pairs))
    cards.sort(key=_card_order)
    _touch_mobile_holding_bbo_sources(app_state, cards)
    stale = (
        age is None
        or age > 60
        or any(
            card.holding
            and (
                bool(card.metric_error)
                or card.open_spread_now is None
                or card.close_spread_now is None
            )
            for card in cards
        )
    )
    return MobileSummary(updated_at=now, astro_cache_age_s=age, stale=stale, cards=cards)


SUMMARY_CACHE_MAX_BUCKETS = 2
SUMMARY_CACHE_MAX_ITEM_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class _CachedSummaryBucket:
    created_mono: float
    raw_json_bytes: bytes
    etag: str
    holding_cards: tuple[MobileCard, ...]


class MobileSummaryCache:
    """GET /api/mobile/summary 有界预序列化短缓存（上限 2 桶、单项 <= 2 MiB，登记 cache_census.py）。"""

    def __init__(self) -> None:
        self._cache: OrderedDict[tuple, _CachedSummaryBucket] = OrderedDict()

    def clear(self) -> None:
        self._cache.clear()

    @staticmethod
    def _build_key(app_state, pairs) -> tuple | None:
        # 仅对深度不可变 tuple[MappingProxyType, ...] 启用缓存，防止可变 list 漏判或外部原地修改。
        if not isinstance(pairs, tuple):
            return None
        client = getattr(app_state, "astro_client", None)
        cached_at = float(getattr(client, "_pairs_cached_at", 0.0) or 0.0)
        store = getattr(app_state, "snapshot_store", None)
        settings_repo = getattr(app_state, "settings_repo", None)
        web_svc = getattr(app_state, "web_astro_card_service", None)
        return (
            ("ro", id(pairs), cached_at, len(pairs)),
            int(getattr(store, "generation", 0) or 0),
            int(getattr(store, "markets_version", 0) or 0),
            int(getattr(settings_repo, "risk_epoch", 0) or 0),
            int(getattr(web_svc, "_time_meta_seq", 0) or 0),
            current_astro_cards_epoch(),
            current_astro_drafts_epoch(),
            current_mobile_pins_epoch(),
        )

    @staticmethod
    def _epoch_snapshot(app_state) -> tuple[int, int, int, int, int]:
        settings_repo = getattr(app_state, "settings_repo", None)
        web_svc = getattr(app_state, "web_astro_card_service", None)
        return (
            current_astro_cards_epoch(),
            current_astro_drafts_epoch(),
            current_mobile_pins_epoch(),
            int(getattr(settings_repo, "risk_epoch", 0) or 0),
            int(getattr(web_svc, "_time_meta_seq", 0) or 0),
        )

    async def get_http_response(
        self,
        request,
        pairs,
        *,
        if_none_match: str | None = None,
    ) -> Response:
        app_state = request.app.state
        ttl_ms = perf_mobile_summary_ttl_ms()
        cache_key = self._build_key(app_state, pairs) if ttl_ms > 0 else None
        epoch_snap = self._epoch_snapshot(app_state) if cache_key is not None else None
        if cache_key is not None:
            now_mono = monotonic()
            hit = self._cache.get(cache_key)
            if hit is not None and (now_mono - hit.created_mono) * 1000.0 < float(ttl_ms):
                self._cache.move_to_end(cache_key)
                # 保活铁律：缓存命中与 304 返回前必同步续期持仓卡 BBO/WS 订阅。
                _touch_mobile_holding_bbo_sources(app_state, list(hit.holding_cards))
                return build_json_or_304_response(
                    hit.raw_json_bytes,
                    etag=hit.etag,
                    if_none_match=if_none_match,
                )

        result = await summary(request, pairs)
        raw_bytes = result.model_dump_json().encode("utf-8")
        etag = compute_weak_etag(raw_bytes)
        if (
            cache_key is not None
            and epoch_snap is not None
            and len(raw_bytes) <= SUMMARY_CACHE_MAX_ITEM_BYTES
            and self._epoch_snapshot(app_state) == epoch_snap
        ):
            holding_tuple = tuple(card for card in result.cards if card.holding)
            self._cache[cache_key] = _CachedSummaryBucket(
                created_mono=monotonic(),
                raw_json_bytes=raw_bytes,
                etag=etag,
                holding_cards=holding_tuple,
            )
            self._cache.move_to_end(cache_key)
            while len(self._cache) > SUMMARY_CACHE_MAX_BUCKETS:
                self._cache.popitem(last=False)

        return build_json_or_304_response(
            raw_bytes,
            etag=etag,
            if_none_match=if_none_match,
        )


def get_mobile_summary_cache(app_state) -> MobileSummaryCache:
    cache_obj = getattr(app_state, "mobile_summary_cache", None)
    if cache_obj is None:
        cache_obj = MobileSummaryCache()
        app_state.mobile_summary_cache = cache_obj
    return cache_obj
