from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request, Response

from app.exchanges.base import utc_now
from app.models.market import MarketType
from app.models.opportunity import Opportunity, OpportunityList, OpportunityType
from app.models.settings import DEFAULT_HIDDEN_RISK_LABELS, RiskSettings
from app.services.data_filters import filter_markets, filter_opportunities
from app.services.risk_labels import has_non_actionable_risk, known_volume_24h_usdt
from app.services.spread_engine import opportunity_with_ages

router = APIRouter()

OpportunitySort = Literal[
    "symbol", "buy_exchange", "sell_exchange", "open_spread_pct",
    "close_spread_pct", "fee_adjusted_open_pct", "buy_volume_24h_usdt",
    "sell_volume_24h_usdt", "net_funding_hourly_pct", "net_funding_next_hourly_pct",
]

_OPPORTUNITY_SYMBOL_SEARCH_ALIASES = {
    "RH": "HOODUSDT",
    "ROBINHOOD": "HOODUSDT",
    "ROBINHOODUSDT": "HOODUSDT",
    "罗宾汉": "HOODUSDT",
}


@dataclass(frozen=True)
class OpportunityQueryPage:
    opportunities: list[Opportunity]
    total: int
    excluded_stale: int


def _parse_csv(value: str | None, default: list[str]) -> list[str]:
    if value is None:
        return default
    return [item.strip() for item in value.split(",") if item.strip()]


def _normalize_opportunity_symbol_query(value: str) -> str:
    normalized = value.strip().upper().replace("-", "").replace("_", "")
    return _OPPORTUNITY_SYMBOL_SEARCH_ALIASES.get(normalized, normalized)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is UTC:
        return value
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _max_quote_age_ms(opportunity: Opportunity, current_utc: datetime) -> float:
    buy_ts = _as_utc(opportunity.buy_local_timestamp or opportunity.last_seen_at)
    sell_ts = _as_utc(opportunity.sell_local_timestamp or opportunity.last_seen_at)
    return max(
        (current_utc - buy_ts).total_seconds() * 1000,
        (current_utc - sell_ts).total_seconds() * 1000,
    )


async def _risk_settings(request: Request) -> RiskSettings:
    repo = getattr(request.app.state, "settings_repo", None)
    if repo is None:
        return RiskSettings()
    return await repo.get_risk_settings()


async def query_opportunities(
    request: Request,
    *,
    type: str | None = None,
    exclude_types: str | None = None,
    symbol: str | None = None,
    exchange: str | None = None,
    min_open_spread_pct: float | None = None,
    include_risky: bool = False,
    hidden_risk_labels: str | None = None,
    min_volume_24h_k: float | None = None,
    limit: int | None = None,
    sort_by: OpportunitySort | None = None,
    sort_order: Literal["asc", "desc"] = "desc",
) -> OpportunityQueryPage:
    settings = await _risk_settings(request)
    opportunities = filter_opportunities(
        request.app.state.snapshot_store.get_opportunities(),
        settings,
    )
    current = utc_now()
    current_utc = _as_utc(current)
    stale_limit_ms = settings.stale_after_seconds * 1000
    fresh: list[Opportunity] = []
    excluded_stale = 0
    for item in opportunities:
        if _max_quote_age_ms(item, current_utc) > stale_limit_ms:
            excluded_stale += 1
        else:
            fresh.append(item)
    opportunities = fresh
    if type:
        opportunities = [item for item in opportunities if item.type == type]
    allowed_types = {item.value for item in OpportunityType}
    excluded_types = {
        item.upper()
        for item in _parse_csv(exclude_types, [])
        if item.upper() in allowed_types
    }
    if excluded_types:
        opportunities = [
            item for item in opportunities if item.type.value not in excluded_types
        ]
    if symbol:
        wanted = _normalize_opportunity_symbol_query(symbol)
        opportunities = [item for item in opportunities if wanted in item.symbol]
    if exchange:
        wanted_exchange = exchange.strip().lower()
        opportunities = [
            item
            for item in opportunities
            if item.buy_exchange.lower() == wanted_exchange
            or item.sell_exchange.lower() == wanted_exchange
        ]
    if min_open_spread_pct is not None:
        opportunities = [
            item for item in opportunities if item.open_spread_pct >= min_open_spread_pct
        ]
    if min_volume_24h_k is not None and min_volume_24h_k > 0:
        min_volume = min_volume_24h_k * 1000

        def has_enough_known_volume(item: Opportunity) -> bool:
            known_volume = known_volume_24h_usdt(item)
            return known_volume is None or known_volume >= min_volume

        opportunities = [
            item
            for item in opportunities
            if has_enough_known_volume(item)
        ]
    if not include_risky:
        hidden_labels = set(_parse_csv(hidden_risk_labels, DEFAULT_HIDDEN_RISK_LABELS))
        opportunities = [
            item for item in opportunities if not has_non_actionable_risk(item, hidden_labels)
        ]
    if sort_by is not None:
        # Sort the full filtered snapshot before limiting. Unknown values stay last
        # in both directions; identity breaks ties without merging distinct routes.
        known = [item for item in opportunities if getattr(item, sort_by) is not None]
        missing = [item for item in opportunities if getattr(item, sort_by) is None]
        known.sort(key=lambda item: item.id)
        known.sort(
            key=lambda item: (
                getattr(item, sort_by).casefold()
                if isinstance(getattr(item, sort_by), str)
                else getattr(item, sort_by)
            ),
            reverse=sort_order == "desc",
        )
        opportunities = known + sorted(missing, key=lambda item: item.id)
    total = len(opportunities)
    if limit is not None:
        opportunities = opportunities[:limit]
    aged_opportunities = [opportunity_with_ages(item, now=current) for item in opportunities]
    return OpportunityQueryPage(
        opportunities=aged_opportunities,
        total=total,
        excluded_stale=excluded_stale,
    )


@router.get("/opportunities", response_model=list[Opportunity] | OpportunityList)
async def list_opportunities(
    request: Request,
    response: Response,
    type: str | None = Query(default=None),
    exclude_types: str | None = Query(default=None),
    symbol: str | None = Query(default=None),
    exchange: str | None = Query(default=None),
    min_open_spread_pct: float | None = Query(default=None),
    include_risky: bool = Query(default=False),
    hidden_risk_labels: str | None = Query(default=None),
    min_volume_24h_k: float | None = Query(default=None, ge=0),
    limit: int | None = Query(default=None, ge=1, le=1000),
    sort_by: Annotated[OpportunitySort | None, Query()] = None,
    sort_order: Literal["asc", "desc"] = Query(default="desc"),
    include_metadata: bool = Query(default=False),
) -> list[Opportunity] | OpportunityList:
    page = await query_opportunities(
        request,
        type=type,
        exclude_types=exclude_types,
        symbol=symbol,
        exchange=exchange,
        min_open_spread_pct=min_open_spread_pct,
        include_risky=include_risky,
        hidden_risk_labels=hidden_risk_labels,
        min_volume_24h_k=min_volume_24h_k,
        limit=limit,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    # Keep the existing array contract, including for empty results. Clients that
    # need JSON metadata can explicitly request the additive envelope.
    response.headers["X-Excluded-Stale"] = str(page.excluded_stale)
    if include_metadata:
        return OpportunityList(
            opportunities=page.opportunities,
            excluded_stale=page.excluded_stale,
        )
    return page.opportunities


@router.get("/markets")
async def list_markets(
    request: Request,
    market_type: MarketType | None = Query(default=None),
    exchange: str | None = Query(default=None),
    symbol: str | None = Query(default=None),
) -> list[dict]:
    settings = await _risk_settings(request)
    markets = filter_markets(request.app.state.snapshot_store.get_markets(), settings)
    if market_type:
        markets = [item for item in markets if item.market_type == market_type]
    if exchange:
        wanted_exchange = exchange.lower()
        markets = [item for item in markets if item.exchange.lower() == wanted_exchange]
    if symbol:
        wanted_symbol = symbol.upper().replace("-", "").replace("_", "")
        markets = [item for item in markets if wanted_symbol in item.symbol]
    return [item.model_dump(mode="json") for item in markets]
