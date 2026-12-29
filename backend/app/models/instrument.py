from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import OpportunityType

INSTRUMENT_LOOKUP_EXCHANGES: tuple[str, ...] = (
    "binance",
    "okx",
    "bybit",
    "gate",
    "bitget",
    "aster",
    "hyperliquid",
    "lighter",
    "rh-lighter",
    "arcus",
)


class InstrumentExchangeSnapshot(BaseModel):
    exchange: str
    spot: MarketSnapshot | None = None
    future: MarketSnapshot | None = None
    error: str | None = None


class InstrumentMarketCandidate(MarketSnapshot):
    market_id: str | None = None
    data_status: Literal["live", "stale"]
    age_seconds: float = Field(ge=0)
    stale_after_seconds: int = Field(ge=1)
    error: str | None = None


class InstrumentRouteStatus(BaseModel):
    card_id: str | None = None
    card_name: str
    side: Literal["buy", "sell"]
    route: str
    exchange: str | None = None
    market_type: MarketType
    astro_raw_symbol: str
    canonical_symbol: str
    dex: str | None = None
    counterparty_route: str
    status: Literal["live_market", "market_missing", "route_only"]
    live_data_supported: bool = False
    matched_raw_symbol: str | None = None
    source: str = "Astro card response (route discovery only)"
    reason: str


class InstrumentSpreadComparison(BaseModel):
    id: str
    buy_exchange: str
    buy_market_type: MarketType
    buy_raw_symbol: str
    buy_dex: str | None = None
    buy_price_multiplier: float = Field(default=1.0, gt=0)
    buy_contract_size_multiplier: float | None = Field(default=None, gt=0)
    buy_bid: float = Field(gt=0)
    buy_ask: float = Field(gt=0)
    buy_volume_24h_usdt: float | None = Field(default=None, ge=0)
    buy_funding_rate_pct: float | None = None
    buy_funding_interval_hours: int | None = Field(default=None, gt=0)
    buy_timestamp: datetime
    buy_data_source: str | None = None
    buy_is_estimated: bool = False
    sell_exchange: str
    sell_market_type: MarketType
    sell_raw_symbol: str
    sell_dex: str | None = None
    sell_price_multiplier: float = Field(default=1.0, gt=0)
    sell_contract_size_multiplier: float | None = Field(default=None, gt=0)
    sell_bid: float = Field(gt=0)
    sell_ask: float = Field(gt=0)
    sell_volume_24h_usdt: float | None = Field(default=None, ge=0)
    sell_funding_rate_pct: float | None = None
    sell_funding_interval_hours: int | None = Field(default=None, gt=0)
    sell_timestamp: datetime
    sell_data_source: str | None = None
    sell_is_estimated: bool = False
    price_difference: float
    executable_spread_pct: float
    close_spread_pct: float
    mid_spread_pct: float
    opportunity_type: OpportunityType | None = None
    astro_supported: bool = False
    astro_blocker: str | None = None
    reference_only: bool = False
    validation_reasons: list[str] = Field(default_factory=list)
    price_scale_anomaly: bool = False
    price_scale_ratio: float | None = None
    price_scale_reason: str | None = None


class InstrumentOutlierMarket(BaseModel):
    market_id: str
    exchange: str
    market_type: MarketType
    raw_symbol: str
    dex: str | None = None
    mid_price: float = Field(gt=0)
    median_price: float = Field(gt=0)
    ratio: float = Field(ge=1)
    expected_factor: int | None = None
    direction: Literal["low", "high"]
    diagnosis: str


class InstrumentLookupResult(BaseModel):
    query: str
    symbol: str
    base: str
    quote: str = "USDT"
    observed_at: datetime | None = None
    exchange_count: int = Field(default=0, ge=0)
    market_count: int = Field(default=0, ge=0)
    markets: list[InstrumentMarketCandidate] = Field(default_factory=list)
    astro_routes: list[InstrumentRouteStatus] = Field(default_factory=list)
    route_errors: dict[str, str] = Field(default_factory=dict)
    exchanges: list[InstrumentExchangeSnapshot] = Field(default_factory=list)
    spreads: list[InstrumentSpreadComparison] = Field(default_factory=list)
    asset_groups: list[dict[str, object]] = Field(default_factory=list)
    identity_ambiguous: bool = False
    symbol_alias_groups: list[list[str]] = Field(default_factory=list)
    price_scale_median: float | None = None
    outlier_markets: list[InstrumentOutlierMarket] = Field(default_factory=list)
    price_scale_conflict: bool = False
    clean_price_min: float | None = None
    clean_price_max: float | None = None


class InstrumentPriceChangeStats(BaseModel):
    change_1h_pct: float | None = None
    change_24h_pct: float | None = None
    observed_at: datetime | None = None
    source: str = "exchange_1m_close"
    error: str | None = None


class InstrumentSpread24hStats(BaseModel):
    max_spread_pct: float | None = None
    max_at: datetime | None = None
    min_spread_pct: float | None = None
    min_at: datetime | None = None
    point_count: int = Field(default=0, ge=0)
    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None
    complete: bool = False
    is_estimated: bool = True
    source: str = "aligned_1m_close"
    error: str | None = None


class InstrumentStatisticsResult(BaseModel):
    symbol: str
    observed_at: datetime
    markets: dict[str, InstrumentPriceChangeStats] = Field(default_factory=dict)
    spreads: dict[str, InstrumentSpread24hStats] = Field(default_factory=dict)
    pending_count: int = Field(default=0, ge=0)
    pending_markets: list[str] = Field(default_factory=list)


class InstrumentMarketCapCandidate(BaseModel):
    id: str
    name: str
    symbol: str
    market_cap_rank: int | None = None


class InstrumentMarketCapResult(BaseModel):
    base: str
    status: Literal["available", "ambiguous", "not_found", "unavailable", "source_error"]
    candidates: list[InstrumentMarketCapCandidate] = Field(default_factory=list)
    selected_id: str | None = None
    market_cap_usd: float | None = Field(default=None, gt=0)
    updated_at: datetime | None = None
    source: str = "CoinGecko"
