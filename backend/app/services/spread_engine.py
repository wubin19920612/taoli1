from collections import defaultdict
from collections.abc import Iterator
from datetime import UTC, datetime
from hashlib import sha1
from itertools import combinations, product
import os
from typing import Literal, NamedTuple

from app.models.market import MarketSnapshot, MarketType
from app.models.market_identity import PairValidationResult
from app.models.opportunity import Opportunity, OpportunityType
from app.runtime.cooperative import YieldBudget
from app.services.market_sessions import is_market_snapshot_tradable
from app.services.pair_validation import same_asset_eligible, validate_pair
from app.services.quote_age import market_source_timestamp, market_time_source, quote_age_fields

Mode = Literal["SF", "FF", "SS"]

_OPP_SCHEMA_ORDER = (
    "id", "type", "symbol",
    "buy_exchange", "buy_market_type", "buy_raw_symbol", "buy_dex",
    "buy_price_multiplier", "buy_contract_size_multiplier",
    "buy_timestamp", "buy_local_timestamp", "buy_source_timestamp",
    "buy_age_ms", "buy_source_age_ms", "buy_time_source", "buy_data_source",
    "buy_is_estimated", "buy_estimated_fields",
    "sell_exchange", "sell_market_type", "sell_raw_symbol", "sell_dex",
    "sell_price_multiplier", "sell_contract_size_multiplier",
    "sell_timestamp", "sell_local_timestamp", "sell_source_timestamp",
    "sell_age_ms", "sell_source_age_ms", "sell_time_source", "sell_data_source",
    "sell_is_estimated", "sell_estimated_fields",
    "buy_fee_pct", "sell_fee_pct", "safety_slippage_pct", "fees_are_estimated",
    "open_spread_pct", "close_spread_pct", "fee_adjusted_open_pct", "spread_width_pct",
    "buy_bid", "buy_ask", "sell_bid", "sell_ask",
    "buy_bid_depth_usdt", "buy_ask_depth_usdt", "sell_bid_depth_usdt", "sell_ask_depth_usdt",
    "min_open_depth_usdt", "buy_volume_24h_usdt", "sell_volume_24h_usdt",
    "funding_rate_buy_pct", "funding_rate_sell_pct",
    "funding_next_rate_buy_pct", "funding_next_rate_sell_pct",
    "funding_next_time_buy", "funding_next_time_sell",
    "net_funding_pct", "net_funding_next_pct",
    "buy_funding_interval_hours", "sell_funding_interval_hours",
    "net_funding_hourly_pct", "net_funding_daily_pct",
    "net_funding_next_hourly_pct", "net_funding_next_daily_pct",
    "mark_index_diff_buy_pct", "mark_index_diff_sell_pct",
    "risk_labels", "last_seen_at", "identity_enforced", "validation",
    "comparison_kind", "buy_routes", "sell_routes", "executable",
    "fake_score", "fake_reasons", "fake_flag",
)
_FAST_OPP = (
    tuple(Opportunity.model_fields) == _OPP_SCHEMA_ORDER
    and not Opportunity.__private_attributes__
    and Opportunity.__pydantic_post_init__ is None
    and Opportunity.model_config.get("extra") != "allow"
)
_OPP_IMPLICIT_FIELDS = frozenset((
    "buy_age_ms", "buy_source_age_ms", "sell_age_ms", "sell_source_age_ms",
    "comparison_kind", "buy_routes", "sell_routes", "executable",
    "fake_score", "fake_reasons", "fake_flag",
))
_OPP_EXPLICIT_FIELDS = tuple(
    name for name in _OPP_SCHEMA_ORDER if name not in _OPP_IMPLICIT_FIELDS
)
_OPP_FIELDS_SET = set(_OPP_EXPLICIT_FIELDS)
_OPP_TYPES = {"SF": OpportunityType.SF, "FF": OpportunityType.FF, "SS": OpportunityType.SS}
_OPP_NEW = Opportunity.__new__
_OBJ_SETATTR = object.__setattr__
_CHECKPOINT_SIZE = 64


class _LegData(NamedTuple):
    identity: tuple[str, ...]
    identity_str: str
    dex: str | None
    observed_at: datetime
    source_ts: datetime | None
    time_source: str
    funding: float | None
    next_funding: float | None
    hourly: float | None
    next_hourly: float | None
    bid_depth: float | None
    ask_depth: float | None
    mark_index_diff: float | None
    fast_safe: bool


_LegCache = dict[int, _LegData | datetime]


def _fast_path_enabled() -> bool:
    return (
        os.environ.get("TAOLI_CPU_GC_FAST_PATH", "1") != "0"
        and build_directional_opportunity is _ORIG_BUILD_DIRECTIONAL
    )


def _normalized_hourly_rate(snapshot: MarketSnapshot) -> float | None:
    if snapshot.market_type == MarketType.SPOT:
        return 0.0
    if snapshot.funding_rate_pct is None or snapshot.funding_interval_hours is None:
        return None
    if snapshot.funding_interval_hours <= 0:
        return None
    return snapshot.funding_rate_pct / snapshot.funding_interval_hours


def _normalized_next_rate(snapshot: MarketSnapshot) -> float | None:
    if snapshot.market_type == MarketType.SPOT:
        return 0.0
    if snapshot.funding_next_rate_pct is None or snapshot.funding_interval_hours is None:
        return None
    if snapshot.funding_interval_hours <= 0:
        return None
    return snapshot.funding_next_rate_pct / snapshot.funding_interval_hours


def _funding_rate(snapshot: MarketSnapshot) -> float | None:
    if snapshot.market_type == MarketType.SPOT:
        return 0.0
    return snapshot.funding_rate_pct


def _funding_next_rate(snapshot: MarketSnapshot) -> float | None:
    if snapshot.market_type == MarketType.SPOT:
        return 0.0
    return snapshot.funding_next_rate_pct


def midpoint_spread_pct(buy_leg: MarketSnapshot, sell_leg: MarketSnapshot) -> tuple[float, float]:
    open_spread = 2 * (sell_leg.bid - buy_leg.ask) / (buy_leg.ask + sell_leg.bid) * 100
    close_spread = 2 * (sell_leg.ask - buy_leg.bid) / (buy_leg.bid + sell_leg.ask) * 100
    return open_spread, close_spread


def mark_index_diff_pct(snapshot: MarketSnapshot) -> float | None:
    if not snapshot.mark_price or not snapshot.index_price or snapshot.index_price <= 0:
        return None
    return (snapshot.mark_price - snapshot.index_price) / snapshot.index_price * 100


def _depth_notional_usdt(price: float, size: float | None) -> float | None:
    if size is None or size <= 0:
        return None
    return price * size


def _min_known_depth(*values: float | None) -> float | None:
    known = [value for value in values if value is not None]
    if not known:
        return None
    return min(known)


def _market_dex(snapshot: MarketSnapshot) -> str | None:
    if snapshot.dex:
        return snapshot.dex.strip().lower() or None
    if snapshot.exchange.lower() != "hyperliquid" or snapshot.market_type != MarketType.FUTURE:
        return None
    if ":" in snapshot.raw_symbol:
        return snapshot.raw_symbol.split(":", 1)[0].strip().lower() or "main"
    return "main"


def _market_identity(snapshot: MarketSnapshot) -> tuple[str, ...]:
    return _identity_with_dex(snapshot, _market_dex(snapshot))


def _identity_with_dex(snapshot: MarketSnapshot, dex: str | None) -> tuple[str, ...]:
    identity = (
        snapshot.exchange.lower(),
        snapshot.market_type.value,
        snapshot.raw_symbol,
        dex or "",
        f"{snapshot.symbol_alias_price_multiplier:.12g}",
    )
    if snapshot.contract_size_multiplier is None:
        return identity
    return (*identity, f"{snapshot.contract_size_multiplier:.12g}")


def _market_observed_at(snapshot: MarketSnapshot) -> datetime:
    observed_at = snapshot.upstream_timestamp or snapshot.timestamp
    return observed_at if observed_at.tzinfo is not None else observed_at.replace(tzinfo=UTC)


def _leg_has_exact_types(
    snapshot: MarketSnapshot,
    dex: str | None,
    observed_at: datetime,
    source_ts: datetime | None,
    time_source: str,
    funding: float | None,
    next_funding: float | None,
    hourly: float | None,
    next_hourly: float | None,
    bid_depth: float | None,
    ask_depth: float | None,
    mark_index_diff: float | None,
) -> bool:
    if type(snapshot) is not MarketSnapshot:
        return False
    est = snapshot.estimated_fields
    if type(est) is not list:
        return False
    if est and not all(type(item) is str for item in est):
        return False
    return (
        type(snapshot.symbol) is str
        and type(snapshot.exchange) is str
        and type(snapshot.market_type) is MarketType
        and (snapshot.raw_symbol is None or type(snapshot.raw_symbol) is str)
        and (dex is None or type(dex) is str)
        and type(snapshot.symbol_alias_price_multiplier) is float
        and (snapshot.contract_size_multiplier is None or type(snapshot.contract_size_multiplier) is float)
        and type(observed_at) is datetime
        and type(snapshot.timestamp) is datetime
        and (source_ts is None or type(source_ts) is datetime)
        and (time_source is None or type(time_source) is str)
        and (snapshot.data_source is None or type(snapshot.data_source) is str)
        and type(snapshot.is_estimated) is bool
        and type(snapshot.bid) is float
        and type(snapshot.ask) is float
        and (bid_depth is None or type(bid_depth) is float)
        and (ask_depth is None or type(ask_depth) is float)
        and (snapshot.volume_24h_usdt is None or type(snapshot.volume_24h_usdt) is float)
        and (snapshot.funding_rate_pct is None or type(snapshot.funding_rate_pct) is float)
        and (snapshot.funding_next_rate_pct is None or type(snapshot.funding_next_rate_pct) is float)
        and (snapshot.funding_next_time is None or type(snapshot.funding_next_time) is datetime)
        and (snapshot.funding_interval_hours is None or type(snapshot.funding_interval_hours) is int)
        and (funding is None or type(funding) is float)
        and (next_funding is None or type(next_funding) is float)
        and (hourly is None or type(hourly) is float)
        and (next_hourly is None or type(next_hourly) is float)
        and (mark_index_diff is None or type(mark_index_diff) is float)
        and type(snapshot.identity_enforced) is bool
    )


def _prepare_leg(snapshot: MarketSnapshot, observed_at: datetime | None) -> _LegData:
    dex = _market_dex(snapshot)
    identity = _identity_with_dex(snapshot, dex)
    obs = observed_at or _market_observed_at(snapshot)
    source_ts = market_source_timestamp(snapshot)
    time_source = market_time_source(snapshot)
    funding = _funding_rate(snapshot)
    next_funding = _funding_next_rate(snapshot)
    hourly = _normalized_hourly_rate(snapshot)
    next_hourly = _normalized_next_rate(snapshot)
    bid_depth = _depth_notional_usdt(snapshot.bid, snapshot.bid_size)
    ask_depth = _depth_notional_usdt(snapshot.ask, snapshot.ask_size)
    mark_diff = mark_index_diff_pct(snapshot)
    fast_safe = _leg_has_exact_types(
        snapshot, dex, obs, source_ts, time_source,
        funding, next_funding, hourly, next_hourly,
        bid_depth, ask_depth, mark_diff,
    )
    return _LegData(
        identity, ":".join(identity), dex, obs,
        source_ts, time_source,
        funding, next_funding,
        hourly, next_hourly,
        bid_depth, ask_depth, mark_diff, fast_safe,
    )


def _has_executable_book(snapshot: MarketSnapshot) -> bool:
    estimated = {field.strip().lower() for field in snapshot.estimated_fields}
    return snapshot.quote_kind == "book" and "bid" not in estimated and "ask" not in estimated


def opportunity_id(mode: Mode, symbol: str, buy_leg: MarketSnapshot, sell_leg: MarketSnapshot) -> str:
    buy_identity = ":".join(_market_identity(buy_leg))
    sell_identity = ":".join(_market_identity(sell_leg))
    return _opportunity_id(mode, symbol, buy_identity, sell_identity)


def _opportunity_id(mode: Mode, symbol: str, buy_identity: str, sell_identity: str) -> str:
    value = f"{mode}:{symbol}:{buy_identity}->{sell_identity}"
    return sha1(value.encode("utf-8")).hexdigest()[:16]


def pair_allowed(mode: Mode, first: MarketSnapshot, second: MarketSnapshot) -> bool:
    if mode == "SF":
        return first.market_type == MarketType.SPOT and second.market_type == MarketType.FUTURE
    if mode == "FF":
        return first.market_type == MarketType.FUTURE and second.market_type == MarketType.FUTURE
    if mode == "SS":
        return first.market_type == MarketType.SPOT and second.market_type == MarketType.SPOT
    return False


def build_directional_opportunity(
    buy_leg: MarketSnapshot,
    sell_leg: MarketSnapshot,
    *,
    mode: Mode,
    buy_fee_pct: float = 0.1,
    sell_fee_pct: float = 0.1,
    safety_slippage_pct: float = 0.05,
    validate_identity: bool = True,
) -> Opportunity:
    """Build an opportunity for an explicitly selected direction, including a negative spread."""
    return _build_directional_opportunity(
        buy_leg, sell_leg, mode, buy_fee_pct, sell_fee_pct, safety_slippage_pct, validate_identity,
    )


_ORIG_BUILD_DIRECTIONAL = build_directional_opportunity


def _build_directional_opportunity(
    buy_leg: MarketSnapshot,
    sell_leg: MarketSnapshot,
    mode: Mode,
    buy_fee_pct: float,
    sell_fee_pct: float,
    safety_slippage_pct: float,
    validate_identity: bool,
    buy_data: _LegData | None = None,
    sell_data: _LegData | None = None,
    spreads: tuple[float, float] | None = None,
) -> Opportunity:
    open_spread_pct, close_spread_pct = spreads or midpoint_spread_pct(buy_leg, sell_leg)
    fee_adjusted = open_spread_pct - buy_fee_pct - sell_fee_pct - safety_slippage_pct
    if buy_data is not None and sell_data is not None:
        buy_funding = buy_data.funding
        sell_funding = sell_data.funding
        buy_next_funding = buy_data.next_funding
        sell_next_funding = sell_data.next_funding
        buy_hourly = buy_data.hourly
        sell_hourly = sell_data.hourly
        buy_next_hourly = buy_data.next_hourly
        sell_next_hourly = sell_data.next_hourly
        buy_bid_depth = buy_data.bid_depth
        buy_ask_depth = buy_data.ask_depth
        sell_bid_depth = sell_data.bid_depth
        sell_ask_depth = sell_data.ask_depth
        buy_observed = buy_data.observed_at
        sell_observed = sell_data.observed_at
        opp_id = _opportunity_id(mode, buy_leg.symbol, buy_data.identity_str, sell_data.identity_str)
        buy_dex = buy_data.dex
        sell_dex = sell_data.dex
        buy_source_ts = buy_data.source_ts
        sell_source_ts = sell_data.source_ts
        buy_time_source = buy_data.time_source
        sell_time_source = sell_data.time_source
        buy_mark_diff = buy_data.mark_index_diff
        sell_mark_diff = sell_data.mark_index_diff
    else:
        buy_funding = buy_data.funding if buy_data else _funding_rate(buy_leg)
        sell_funding = sell_data.funding if sell_data else _funding_rate(sell_leg)
        buy_next_funding = buy_data.next_funding if buy_data else _funding_next_rate(buy_leg)
        sell_next_funding = sell_data.next_funding if sell_data else _funding_next_rate(sell_leg)
        buy_hourly = buy_data.hourly if buy_data else _normalized_hourly_rate(buy_leg)
        sell_hourly = sell_data.hourly if sell_data else _normalized_hourly_rate(sell_leg)
        buy_next_hourly = buy_data.next_hourly if buy_data else _normalized_next_rate(buy_leg)
        sell_next_hourly = sell_data.next_hourly if sell_data else _normalized_next_rate(sell_leg)
        buy_bid_depth = buy_data.bid_depth if buy_data else _depth_notional_usdt(buy_leg.bid, buy_leg.bid_size)
        buy_ask_depth = buy_data.ask_depth if buy_data else _depth_notional_usdt(buy_leg.ask, buy_leg.ask_size)
        sell_bid_depth = sell_data.bid_depth if sell_data else _depth_notional_usdt(sell_leg.bid, sell_leg.bid_size)
        sell_ask_depth = sell_data.ask_depth if sell_data else _depth_notional_usdt(sell_leg.ask, sell_leg.ask_size)
        buy_observed = buy_data.observed_at if buy_data else _market_observed_at(buy_leg)
        sell_observed = sell_data.observed_at if sell_data else _market_observed_at(sell_leg)
        opp_id = opportunity_id(mode, buy_leg.symbol, buy_leg, sell_leg)
        buy_dex = buy_data.dex if buy_data else _market_dex(buy_leg)
        sell_dex = sell_data.dex if sell_data else _market_dex(sell_leg)
        buy_source_ts = buy_data.source_ts if buy_data else market_source_timestamp(buy_leg)
        sell_source_ts = sell_data.source_ts if sell_data else market_source_timestamp(sell_leg)
        buy_time_source = buy_data.time_source if buy_data else market_time_source(buy_leg)
        sell_time_source = sell_data.time_source if sell_data else market_time_source(sell_leg)
        buy_mark_diff = buy_data.mark_index_diff if buy_data else mark_index_diff_pct(buy_leg)
        sell_mark_diff = sell_data.mark_index_diff if sell_data else mark_index_diff_pct(sell_leg)

    net_funding = sell_funding - buy_funding if buy_funding is not None and sell_funding is not None else None
    net_funding_next = (
        sell_next_funding - buy_next_funding
        if buy_next_funding is not None and sell_next_funding is not None else None
    )
    net_funding_hourly = sell_hourly - buy_hourly if buy_hourly is not None and sell_hourly is not None else None
    net_funding_next_hourly = (
        sell_next_hourly - buy_next_hourly
        if buy_next_hourly is not None and sell_next_hourly is not None else None
    )
    if buy_ask_depth is None:
        min_open_depth = sell_bid_depth
    elif sell_bid_depth is None:
        min_open_depth = buy_ask_depth
    else:
        min_open_depth = sell_bid_depth if sell_bid_depth < buy_ask_depth else buy_ask_depth
    identity_enforced = buy_leg.identity_enforced or sell_leg.identity_enforced
    validation = (
        validate_pair(buy_leg, sell_leg)
        if validate_identity and (buy_leg.identity_checked or sell_leg.identity_checked) else None
    )
    last_seen_at = buy_observed if buy_observed <= sell_observed else sell_observed
    net_funding_daily = net_funding_hourly * 24 if net_funding_hourly is not None else None
    net_funding_next_daily = net_funding_next_hourly * 24 if net_funding_next_hourly is not None else None
    spread_width = abs(close_spread_pct - open_spread_pct)

    if (
        _FAST_OPP
        and buy_data is not None and sell_data is not None
        and buy_data.fast_safe and sell_data.fast_safe
        and type(mode) is str and mode in _OPP_TYPES
        and (validation is None or type(validation) is PairValidationResult)
        and (type(buy_fee_pct) is float or type(buy_fee_pct) is int)
        and (type(sell_fee_pct) is float or type(sell_fee_pct) is int)
        and (type(safety_slippage_pct) is float or type(safety_slippage_pct) is int)
        and type(open_spread_pct) is float and type(close_spread_pct) is float
    ):
        opp_dict = {
            "id": opp_id,
            "type": _OPP_TYPES[mode],
            "symbol": buy_leg.symbol,
            "buy_exchange": buy_leg.exchange,
            "buy_market_type": buy_leg.market_type,
            "buy_raw_symbol": buy_leg.raw_symbol,
            "buy_dex": buy_dex,
            "buy_price_multiplier": buy_leg.symbol_alias_price_multiplier,
            "buy_contract_size_multiplier": buy_leg.contract_size_multiplier,
            "buy_timestamp": buy_observed,
            "buy_local_timestamp": buy_leg.timestamp,
            "buy_source_timestamp": buy_source_ts,
            "buy_age_ms": None,
            "buy_source_age_ms": None,
            "buy_time_source": buy_time_source,
            "buy_data_source": buy_leg.data_source,
            "buy_is_estimated": buy_leg.is_estimated,
            "buy_estimated_fields": buy_leg.estimated_fields.copy(),
            "sell_exchange": sell_leg.exchange,
            "sell_market_type": sell_leg.market_type,
            "sell_raw_symbol": sell_leg.raw_symbol,
            "sell_dex": sell_dex,
            "sell_price_multiplier": sell_leg.symbol_alias_price_multiplier,
            "sell_contract_size_multiplier": sell_leg.contract_size_multiplier,
            "sell_timestamp": sell_observed,
            "sell_local_timestamp": sell_leg.timestamp,
            "sell_source_timestamp": sell_source_ts,
            "sell_age_ms": None,
            "sell_source_age_ms": None,
            "sell_time_source": sell_time_source,
            "sell_data_source": sell_leg.data_source,
            "sell_is_estimated": sell_leg.is_estimated,
            "sell_estimated_fields": sell_leg.estimated_fields.copy(),
            "buy_fee_pct": float(buy_fee_pct),
            "sell_fee_pct": float(sell_fee_pct),
            "safety_slippage_pct": float(safety_slippage_pct),
            "fees_are_estimated": True,
            "open_spread_pct": open_spread_pct,
            "close_spread_pct": close_spread_pct,
            "fee_adjusted_open_pct": fee_adjusted,
            "spread_width_pct": spread_width,
            "buy_bid": buy_leg.bid,
            "buy_ask": buy_leg.ask,
            "sell_bid": sell_leg.bid,
            "sell_ask": sell_leg.ask,
            "buy_bid_depth_usdt": buy_bid_depth,
            "buy_ask_depth_usdt": buy_ask_depth,
            "sell_bid_depth_usdt": sell_bid_depth,
            "sell_ask_depth_usdt": sell_ask_depth,
            "min_open_depth_usdt": min_open_depth,
            "buy_volume_24h_usdt": buy_leg.volume_24h_usdt,
            "sell_volume_24h_usdt": sell_leg.volume_24h_usdt,
            "funding_rate_buy_pct": buy_leg.funding_rate_pct,
            "funding_rate_sell_pct": sell_leg.funding_rate_pct,
            "funding_next_rate_buy_pct": buy_leg.funding_next_rate_pct,
            "funding_next_rate_sell_pct": sell_leg.funding_next_rate_pct,
            "funding_next_time_buy": buy_leg.funding_next_time,
            "funding_next_time_sell": sell_leg.funding_next_time,
            "net_funding_pct": net_funding,
            "net_funding_next_pct": net_funding_next,
            "buy_funding_interval_hours": buy_leg.funding_interval_hours,
            "sell_funding_interval_hours": sell_leg.funding_interval_hours,
            "net_funding_hourly_pct": net_funding_hourly,
            "net_funding_daily_pct": net_funding_daily,
            "net_funding_next_hourly_pct": net_funding_next_hourly,
            "net_funding_next_daily_pct": net_funding_next_daily,
            "mark_index_diff_buy_pct": buy_mark_diff,
            "mark_index_diff_sell_pct": sell_mark_diff,
            "risk_labels": [],
            "last_seen_at": last_seen_at,
            "identity_enforced": identity_enforced,
            "validation": validation,
            "comparison_kind": "same_asset",
            "buy_routes": [],
            "sell_routes": [],
            "executable": False,
            "fake_score": None,
            "fake_reasons": [],
            "fake_flag": False,
        }
        item = _OPP_NEW(Opportunity)
        _OBJ_SETATTR(item, "__dict__", opp_dict)
        _OBJ_SETATTR(item, "__pydantic_fields_set__", set(_OPP_EXPLICIT_FIELDS))
        _OBJ_SETATTR(item, "__pydantic_extra__", None)
        _OBJ_SETATTR(item, "__pydantic_private__", None)
        return item

    return Opportunity(
        id=opp_id,
        type=OpportunityType(mode),
        symbol=buy_leg.symbol,
        buy_exchange=buy_leg.exchange,
        buy_market_type=buy_leg.market_type,
        buy_raw_symbol=buy_leg.raw_symbol,
        buy_dex=buy_dex,
        buy_price_multiplier=buy_leg.symbol_alias_price_multiplier,
        buy_contract_size_multiplier=buy_leg.contract_size_multiplier,
        buy_timestamp=buy_observed,
        buy_local_timestamp=buy_leg.timestamp,
        buy_source_timestamp=buy_source_ts,
        buy_time_source=buy_time_source,
        buy_data_source=buy_leg.data_source,
        buy_is_estimated=buy_leg.is_estimated,
        buy_estimated_fields=buy_leg.estimated_fields,
        sell_exchange=sell_leg.exchange,
        sell_market_type=sell_leg.market_type,
        sell_raw_symbol=sell_leg.raw_symbol,
        sell_dex=sell_dex,
        sell_price_multiplier=sell_leg.symbol_alias_price_multiplier,
        sell_contract_size_multiplier=sell_leg.contract_size_multiplier,
        sell_timestamp=sell_observed,
        sell_local_timestamp=sell_leg.timestamp,
        sell_source_timestamp=sell_source_ts,
        sell_time_source=sell_time_source,
        sell_data_source=sell_leg.data_source,
        sell_is_estimated=sell_leg.is_estimated,
        sell_estimated_fields=sell_leg.estimated_fields,
        buy_fee_pct=buy_fee_pct,
        sell_fee_pct=sell_fee_pct,
        safety_slippage_pct=safety_slippage_pct,
        fees_are_estimated=True,
        open_spread_pct=open_spread_pct,
        close_spread_pct=close_spread_pct,
        fee_adjusted_open_pct=fee_adjusted,
        spread_width_pct=spread_width,
        buy_bid=buy_leg.bid,
        buy_ask=buy_leg.ask,
        sell_bid=sell_leg.bid,
        sell_ask=sell_leg.ask,
        buy_bid_depth_usdt=buy_bid_depth,
        buy_ask_depth_usdt=buy_ask_depth,
        sell_bid_depth_usdt=sell_bid_depth,
        sell_ask_depth_usdt=sell_ask_depth,
        min_open_depth_usdt=min_open_depth,
        buy_volume_24h_usdt=buy_leg.volume_24h_usdt,
        sell_volume_24h_usdt=sell_leg.volume_24h_usdt,
        funding_rate_buy_pct=buy_leg.funding_rate_pct,
        funding_rate_sell_pct=sell_leg.funding_rate_pct,
        funding_next_rate_buy_pct=buy_leg.funding_next_rate_pct,
        funding_next_rate_sell_pct=sell_leg.funding_next_rate_pct,
        funding_next_time_buy=buy_leg.funding_next_time,
        funding_next_time_sell=sell_leg.funding_next_time,
        net_funding_pct=net_funding,
        net_funding_next_pct=net_funding_next,
        buy_funding_interval_hours=buy_leg.funding_interval_hours,
        sell_funding_interval_hours=sell_leg.funding_interval_hours,
        net_funding_hourly_pct=net_funding_hourly,
        net_funding_daily_pct=net_funding_daily,
        net_funding_next_hourly_pct=net_funding_next_hourly,
        net_funding_next_daily_pct=net_funding_next_daily,
        mark_index_diff_buy_pct=buy_mark_diff,
        mark_index_diff_sell_pct=sell_mark_diff,
        risk_labels=[],
        last_seen_at=last_seen_at,
        identity_enforced=identity_enforced,
        validation=validation,
    )


def opportunity_with_ages(opportunity: Opportunity, *, now: datetime) -> Opportunity:
    """Copy request-derived fields without modifying the collector's snapshot.

    Legacy opportunities have no local leg times. Use their existing last_seen_at
    conservatively for both legs so they also expire during a collector stall.
    """
    updates = {}
    for side in ("buy", "sell"):
        local_timestamp = getattr(opportunity, f"{side}_local_timestamp")
        ages = quote_age_fields(
            local_timestamp or opportunity.last_seen_at,
            getattr(opportunity, f"{side}_source_timestamp"),
            now=now,
            time_source=(getattr(opportunity, f"{side}_time_source") if local_timestamp else "legacy"),
        )
        updates.update({f"{side}_{key}": value for key, value in ages.items()})
    return opportunity.model_copy(update=updates)


def orient_pair(mode: Mode, first: MarketSnapshot, second: MarketSnapshot) -> tuple[MarketSnapshot, MarketSnapshot] | None:
    if pair_allowed(mode, first, second):
        return first, second
    if mode in {"FF", "SS"} and pair_allowed(mode, second, first):
        return second, first
    return None


def build_opportunities(
    snapshots: list[MarketSnapshot],
    mode: Mode,
    buy_fee_pct: float = 0.1,
    sell_fee_pct: float = 0.1,
    safety_slippage_pct: float = 0.05,
    now: datetime | None = None,
    stale_after_seconds: int | None = None,
) -> list[Opportunity]:
    current = now or datetime.now(UTC)
    leg_data = {} if _fast_path_enabled() else None
    by_symbol = _group_tradable_markets(snapshots, current, stale_after_seconds, leg_data)
    opportunities = _build_grouped_opportunities(
        by_symbol, mode, buy_fee_pct, sell_fee_pct, safety_slippage_pct, leg_data,
    )
    return sorted(opportunities, key=lambda item: item.open_spread_pct, reverse=True)


def build_all_opportunities(
    snapshots: list[MarketSnapshot],
    *,
    spot_fee_pct: float = 0.1,
    future_fee_pct: float = 0.1,
    safety_slippage_pct: float = 0.05,
    now: datetime | None = None,
    stale_after_seconds: int | None = None,
) -> list[Opportunity]:
    """Build the SF/FF/SS snapshot using one shared eligibility pass.

    Preserve mode order for tied spreads, as in the collector's three calls
    followed by a stable global sort. Every returned opportunity is newly owned.
    """
    current = now or datetime.now(UTC)
    leg_data = {} if _fast_path_enabled() else None
    by_symbol = _group_tradable_markets(snapshots, current, stale_after_seconds, leg_data)
    opportunities: list[Opportunity] = []
    for mode, buy_fee, sell_fee in (
        ("SF", spot_fee_pct, future_fee_pct),
        ("FF", future_fee_pct, future_fee_pct),
        ("SS", spot_fee_pct, spot_fee_pct),
    ):
        opportunities.extend(_build_grouped_opportunities(
            by_symbol, mode, buy_fee, sell_fee, safety_slippage_pct, leg_data,
        ))
    opportunities.sort(key=lambda item: item.open_spread_pct, reverse=True)
    return opportunities


def _group_tradable_markets(
    snapshots: list[MarketSnapshot],
    current: datetime,
    stale_after_seconds: int | None,
    leg_data: _LegCache | None = None,
) -> dict[str, list[MarketSnapshot]]:
    by_symbol: dict[str, list[MarketSnapshot]] = defaultdict(list)
    for snapshot in snapshots:
        key = _tradable_group_key(snapshot, current, stale_after_seconds, leg_data)
        if key is not None:
            by_symbol[key].append(snapshot)
    return by_symbol


def _tradable_group_key(snapshot, current, stale_after_seconds, leg_data=None) -> str | None:
    if not is_market_snapshot_tradable(snapshot, current):
        return None
    if not _has_executable_book(snapshot):
        return None
    if leg_data is None or stale_after_seconds is not None:
        observed_at = leg_data.get(id(snapshot)) if leg_data is not None else None
        if observed_at is None:
            observed_at = _market_observed_at(snapshot)
        if stale_after_seconds is not None:
            if (current - observed_at).total_seconds() > stale_after_seconds:
                return None
            if leg_data is not None:
                leg_data[id(snapshot)] = observed_at
    return snapshot.asset_id if snapshot.identity_enforced and snapshot.asset_id else snapshot.symbol


def _build_grouped_opportunities(
    by_symbol: dict[str, list[MarketSnapshot]],
    mode: Mode,
    buy_fee_pct: float,
    sell_fee_pct: float,
    safety_slippage_pct: float,
    leg_data: _LegCache | None = None,
) -> list[Opportunity]:
    return [
        item for item in _iter_grouped_opportunities(
            by_symbol, mode, buy_fee_pct, sell_fee_pct, safety_slippage_pct, leg_data,
        ) if item is not None
    ]


def _iter_grouped_opportunities(
    by_symbol: dict[str, list[MarketSnapshot]],
    mode: Mode,
    buy_fee_pct: float,
    sell_fee_pct: float,
    safety_slippage_pct: float,
    leg_data: _LegCache | None = None,
) -> Iterator[Opportunity | None]:
    fast_path = _fast_path_enabled()
    if not fast_path:
        leg_data = None
    elif leg_data is None:
        leg_data = {}

    def prepared_leg(leg):
        if leg_data is None or type(leg) is not MarketSnapshot:
            return None
        key = id(leg)
        data = leg_data.get(key)
        if not isinstance(data, _LegData):
            leg_data[key] = data = _prepare_leg(leg, data)
        return data

    def pair_leg(leg):
        if leg_data is not None and type(leg) is MarketSnapshot:
            data = leg_data.get(id(leg))
            if isinstance(data, _LegData):
                return leg, data.identity
        return leg, _market_identity(leg)

    pair_checks = 0
    for group_index, legs in enumerate(by_symbol.values(), 1):
        if not fast_path or group_index % _CHECKPOINT_SIZE == 0:
            yield None
        if len(legs) < 2:
            continue
        # Preserve the old traversal's first encounter and stable tie ordering,
        # but only enumerate eligible pairs, once per unordered FF/SS pair.
        if mode == "SF":
            spots = [leg for leg in legs if leg.market_type == MarketType.SPOT]
            futures = [leg for leg in legs if leg.market_type == MarketType.FUTURE]
            if not spots or not futures:
                continue
            pairs = product(
                [pair_leg(leg) for leg in spots],
                [pair_leg(leg) for leg in futures],
            )
        elif mode in {"FF", "SS"}:
            market_type = MarketType.FUTURE if mode == "FF" else MarketType.SPOT
            eligible = [leg for leg in legs if leg.market_type == market_type]
            if len(eligible) < 2:
                continue
            pairs = combinations([pair_leg(leg) for leg in eligible], 2)
        else:
            continue

        # Symbol and mode are constant within this group. Release dedupe keys
        # after each symbol instead of retaining the whole market's pair graph.
        seen: set[tuple[tuple[str, ...], tuple[str, ...]]] = set()
        for (buy_leg, buy_identity), (sell_leg, sell_identity) in pairs:
            pair_checks += 1
            if not fast_path or pair_checks % _CHECKPOINT_SIZE == 0:
                yield None
            if not same_asset_eligible(buy_leg, sell_leg):
                continue
            # Equal models necessarily have equal identities; only duplicates
            # need the expensive full-model comparison. Different books with
            # the same identity still follow the original first-pair behavior.
            if buy_identity == sell_identity and buy_leg == sell_leg:
                continue
            pair_key = (
                (buy_identity, sell_identity)
                if buy_identity <= sell_identity else (sell_identity, buy_identity)
            )
            if pair_key in seen:
                continue
            seen.add(pair_key)

            spreads = midpoint_spread_pct(buy_leg, sell_leg)
            open_spread_pct, close_spread_pct = spreads
            if mode in {"FF", "SS"} and open_spread_pct < 0 and close_spread_pct < 0:
                buy_leg, sell_leg = sell_leg, buy_leg
                spreads = midpoint_spread_pct(buy_leg, sell_leg)
                open_spread_pct, _ = spreads
            if open_spread_pct <= 0:
                continue

            validate_identity = buy_leg.identity_enforced or sell_leg.identity_enforced
            if fast_path:
                yield _build_directional_opportunity(
                    buy_leg, sell_leg, mode, buy_fee_pct, sell_fee_pct, safety_slippage_pct,
                    validate_identity, prepared_leg(buy_leg), prepared_leg(sell_leg), spreads,
                )
            else:
                yield build_directional_opportunity(
                    buy_leg, sell_leg, mode=mode, buy_fee_pct=buy_fee_pct, sell_fee_pct=sell_fee_pct,
                    safety_slippage_pct=safety_slippage_pct, validate_identity=validate_identity,
                )


async def build_all_opportunities_async(
    snapshots: list[MarketSnapshot],
    *,
    spot_fee_pct: float = 0.1,
    future_fee_pct: float = 0.1,
    safety_slippage_pct: float = 0.05,
    now: datetime | None = None,
    stale_after_seconds: int | None = None,
    budget: YieldBudget | None = None,
) -> list[Opportunity]:
    """Use the synchronous eligibility and pair traversal with timed checkpoints."""
    budget = budget or YieldBudget()
    fast_path = _fast_path_enabled()
    leg_data = {} if fast_path else None
    current = now or datetime.now(UTC)
    by_symbol: dict[str, list[MarketSnapshot]] = defaultdict(list)
    for snapshot in snapshots:
        await budget.maybe_yield()
        key = _tradable_group_key(snapshot, current, stale_after_seconds)
        if key is not None:
            by_symbol[key].append(snapshot)
    opportunities = []
    for mode, buy_fee, sell_fee in (
        ("SF", spot_fee_pct, future_fee_pct),
        ("FF", future_fee_pct, future_fee_pct),
        ("SS", spot_fee_pct, spot_fee_pct),
    ):
        items = _iter_grouped_opportunities(
            by_symbol, mode, buy_fee, sell_fee, safety_slippage_pct, leg_data,
        )
        for step, item in enumerate(items, 1):
            if not fast_path or item is None or step % _CHECKPOINT_SIZE == 0:
                await budget.maybe_yield()
                if leg_data is not None:
                    # The event loop may have updated a leg while we yielded.
                    leg_data.clear()
            if item is not None:
                opportunities.append(item)
    opportunities.sort(key=lambda item: item.open_spread_pct, reverse=True)
    return opportunities
