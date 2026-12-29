from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from app.models.market import MarketType

SUPPORTED_PAIR_SPREAD_EXCHANGES: tuple[str, ...] = (
    "binance",
    "binance_alpha",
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
SUPPORTED_SYMBOL_SPREAD_EXCHANGES: tuple[str, ...] = tuple(
    exchange for exchange in SUPPORTED_PAIR_SPREAD_EXCHANGES if exchange != "binance_alpha"
)
PAIR_SPREAD_MIN_HOURS = 1
PAIR_SPREAD_HOURLY_THRESHOLD_HOURS = 24 * 7
PAIR_SPREAD_DAILY_THRESHOLD_HOURS = 24 * 365
PAIR_SPREAD_HOURLY_INTERVAL_SECONDS = 3_600
PAIR_SPREAD_DAILY_INTERVAL_SECONDS = 86_400
PAIR_SPREAD_INTERVAL_OPTIONS: tuple[int, ...] = (1, 5, 15, 60, 240, 1440)
PAIR_SPREAD_INTERVAL_SECONDS_OPTIONS: tuple[int, ...] = (5, 10, 30, 60, 300, 900, 3_600, 14_400, 86_400)
PAIR_SPREAD_MIN_INTERVAL_SECONDS = 5
PAIR_SPREAD_MAX_INTERVAL_SECONDS = 86_400
PAIR_SPREAD_FUNDING_RECORD_INTERVAL_SECONDS = 60
MAX_PAIR_SPREAD_PRESETS = 24
MAX_PAIR_SPREAD_COMPARE_GROUPS = 24
MIN_PAIR_SPREAD_COMPARE_ITEMS = 2
MAX_PAIR_SPREAD_COMPARE_ITEMS = 6
MAX_PAIR_SPREAD_COMPARE_HOURS = 2160
HYPERLIQUID_MAIN_DEX = "main"


class PairSpreadPriceField(StrEnum):
    MARK_PRICE = "mark_price"
    MID_PRICE = "mid_price"
    INDEX_PRICE = "index_price"
    LAST_PRICE = "last_price"


def normalize_pair_spread_symbol(value: str) -> str:
    normalized = value.strip().upper().replace("_", "-").replace("/", "-")
    if normalized.endswith("-SWAP"):
        normalized = normalized.removesuffix("-SWAP")
    compact = normalized.replace("-", "")
    if not compact:
        raise ValueError("symbol is required")
    return compact if compact.endswith("USDT") else f"{compact}USDT"


def normalize_hyperliquid_dex(value: str | None) -> str | None:
    normalized = value.strip().lower() if isinstance(value, str) else None
    return normalized or None


def split_hyperliquid_symbol(value: str, dex: str | None = None) -> tuple[str | None, str]:
    normalized = value.strip().upper()
    resolved_dex = normalize_hyperliquid_dex(dex)
    if ":" in normalized:
        prefix, symbol = normalized.split(":", 1)
        prefix = prefix.strip().lower()
        if not prefix or not symbol.strip():
            raise ValueError("hyperliquid symbol must use DEX:SYMBOL format")
        if resolved_dex is not None and resolved_dex != prefix:
            raise ValueError(f"hyperliquid symbol DEX {prefix} conflicts with selected DEX {resolved_dex}")
        resolved_dex = prefix
        normalized = symbol
    return resolved_dex, normalize_pair_spread_symbol(normalized)


def normalize_binance_alpha_symbol(value: str) -> str:
    normalized = value.strip().upper().replace("/", "").replace("-", "_")
    if normalized.endswith("_USDT"):
        normalized = f"{normalized.removesuffix('_USDT')}USDT"
    if normalized.isdigit():
        normalized = f"ALPHA_{normalized}"
    if normalized.startswith("ALPHA") and not normalized.startswith("ALPHA_"):
        normalized = f"ALPHA_{normalized.removeprefix('ALPHA')}"
    if not normalized:
        raise ValueError("symbol is required")
    return normalized if normalized.endswith("USDT") else f"{normalized}USDT"


class PairSpreadLegQuery(BaseModel):
    exchange: str
    symbol: str
    market_type: MarketType = MarketType.FUTURE
    dex: str | None = None

    @model_validator(mode="before")
    @classmethod
    def extract_hyperliquid_dex(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        exchange = str(value.get("exchange", "")).strip().lower()
        if exchange != "hyperliquid" or "symbol" not in value:
            return value
        payload = dict(value)
        dex, symbol = split_hyperliquid_symbol(
            str(payload.get("symbol", "")),
            payload.get("dex") if isinstance(payload.get("dex"), str) else None,
        )
        payload["dex"] = dex
        payload["symbol"] = symbol
        return payload

    @field_validator("exchange")
    @classmethod
    def normalize_exchange(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in SUPPORTED_PAIR_SPREAD_EXCHANGES:
            allowed = ", ".join(SUPPORTED_PAIR_SPREAD_EXCHANGES)
            raise ValueError(f"unsupported exchange: {value}; allowed: {allowed}")
        return normalized

    @field_validator("symbol")
    @classmethod
    def normalize_symbol(cls, value: str, info: ValidationInfo) -> str:
        exchange = info.data.get("exchange") if isinstance(info.data, dict) else None
        if exchange == "binance_alpha":
            return normalize_binance_alpha_symbol(value)
        if exchange == "arcus" and value.strip().upper().endswith("-USD"):
            return normalize_pair_spread_symbol(value.strip()[:-4])
        return normalize_pair_spread_symbol(value)

    @field_validator("dex")
    @classmethod
    def normalize_dex(cls, value: str | None) -> str | None:
        normalized = value.strip().lower() if isinstance(value, str) else None
        return normalized or None

    @model_validator(mode="after")
    def validate_market_type(self) -> "PairSpreadLegQuery":
        if self.exchange == "binance_alpha" and self.market_type != MarketType.SPOT:
            raise ValueError("binance_alpha only supports spot pair-spread queries")
        if self.exchange == "arcus" and self.market_type != MarketType.FUTURE:
            raise ValueError("arcus only supports perpetual pair-spread queries; spot RFQ is not integrated")
        if self.dex is not None and self.exchange != "hyperliquid":
            raise ValueError("dex is only supported for hyperliquid pair-spread queries")
        if self.dex is not None and self.market_type != MarketType.FUTURE:
            raise ValueError("hyperliquid DEX is only supported for contract queries")
        return self


class HyperliquidMarketAsset(BaseModel):
    raw_symbol: str
    symbol: str
    base: str
    delisted: bool = False
    canonical_symbol: str | None = None


class HyperliquidDexMarket(BaseModel):
    dex: str
    full_name: str
    assets: list[HyperliquidMarketAsset] = Field(default_factory=list)


class PairSpreadKlinePoint(BaseModel):
    bucket_at: datetime
    close: float = Field(gt=0)
    volume_usdt: float | None = Field(default=None, ge=0)


class PairSpreadPoint(BaseModel):
    bucket_at: datetime
    leg1_close: float
    leg2_close: float
    spread_abs: float
    spread_pct: float


class PairSpreadHourlyVolumePoint(BaseModel):
    bucket_at: datetime
    leg1_volume_usdt: float | None = Field(default=None, ge=0)
    leg2_volume_usdt: float | None = Field(default=None, ge=0)
    total_volume_usdt: float | None = Field(default=None, ge=0)
    volume_diff_usdt: float | None = None
    volume_ratio: float | None = Field(default=None, ge=0)


class PairSpreadOpenInterestPoint(BaseModel):
    bucket_at: datetime
    leg1_open_interest_usdt: float | None = Field(default=None, ge=0)
    leg2_open_interest_usdt: float | None = Field(default=None, ge=0)
    leg1_change_usdt: float | None = None
    leg2_change_usdt: float | None = None
    net_change_usdt: float | None = None
    source: str = "current"
    leg1_source: str = "current"
    leg2_source: str = "current"


class PairSpreadFundingPoint(BaseModel):
    exchange: str
    symbol: str
    funding_time: datetime
    funding_rate_pct: float
    dex: str | None = None


class PairSpreadRealtimeFundingPoint(BaseModel):
    bucket_at: datetime
    left_rate_pct: float | None = None
    right_rate_pct: float | None = None
    net_rate_pct: float | None = None
    source: str = "current"


class PairSpreadFundingRecordRequest(BaseModel):
    leg1: PairSpreadLegQuery
    leg2: PairSpreadLegQuery
    leg2_multiplier: float = Field(default=1.0, gt=0)

    @model_validator(mode="after")
    def require_funding_leg(self) -> "PairSpreadFundingRecordRequest":
        if self.leg1.market_type != MarketType.FUTURE or self.leg2.market_type != MarketType.FUTURE:
            raise ValueError("分钟资金费率记录只支持合约对")
        return self


class PairSpreadFundingWatchItem(BaseModel):
    pair_key: str
    leg1: PairSpreadLegQuery
    leg2: PairSpreadLegQuery
    leg2_multiplier: float = Field(gt=0)
    interval_seconds: int = PAIR_SPREAD_FUNDING_RECORD_INTERVAL_SECONDS
    created_at: datetime
    updated_at: datetime
    sample_count: int = 0
    latest_sample_at: datetime | None = None


class PairSpreadFundingRecordStatus(BaseModel):
    watched: bool
    item: PairSpreadFundingWatchItem | None = None
    samples: list[PairSpreadRealtimeFundingPoint] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class PairSpreadPreset(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(min_length=1, max_length=512)
    leg1_exchange: str = Field(min_length=1, max_length=32)
    leg1_market_type: MarketType = MarketType.FUTURE
    leg1_dex: str = Field(default="", max_length=64)
    leg1_symbol: str = Field(min_length=1, max_length=128)
    leg1_raw_symbol: str | None = Field(default=None, max_length=128)
    leg1_price_multiplier: float = Field(default=1.0, gt=0)
    leg1_contract_size_multiplier: float | None = Field(default=None, gt=0)
    leg2_exchange: str = Field(min_length=1, max_length=32)
    leg2_market_type: MarketType = MarketType.FUTURE
    leg2_dex: str = Field(default="", max_length=64)
    leg2_symbol: str = Field(min_length=1, max_length=128)
    leg2_raw_symbol: str | None = Field(default=None, max_length=128)
    leg2_price_multiplier: float = Field(default=1.0, gt=0)
    leg2_contract_size_multiplier: float | None = Field(default=None, gt=0)
    leg2_multiplier: float = Field(default=1.0, gt=0)
    hours: int = Field(default=4, ge=PAIR_SPREAD_MIN_HOURS)
    interval_seconds: int = Field(
        default=60,
        alias="intervalSeconds",
        ge=PAIR_SPREAD_MIN_INTERVAL_SECONDS,
        le=PAIR_SPREAD_MAX_INTERVAL_SECONDS,
    )
    show_day_compare: bool = Field(default=False, alias="showDayCompare")
    day_compare_days: int = Field(default=3, alias="dayCompareDays", ge=2, le=7)
    day_compare_mode: Literal["query", "custom"] = Field(
        default="query",
        alias="dayCompareMode",
    )
    day_compare_start_time: str = Field(default="", alias="dayCompareStartTime", max_length=5)
    day_compare_end_time: str = Field(default="", alias="dayCompareEndTime", max_length=5)
    saved_at: datetime = Field(alias="savedAt")

    @field_validator("leg1_exchange", "leg2_exchange", mode="before")
    @classmethod
    def normalize_preset_exchange(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("leg1_dex", "leg2_dex", mode="before")
    @classmethod
    def normalize_preset_dex(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("leg1_symbol", "leg2_symbol", mode="before")
    @classmethod
    def normalize_preset_symbol(cls, value: object) -> object:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("leg1_raw_symbol", "leg2_raw_symbol", mode="before")
    @classmethod
    def normalize_preset_raw_symbol(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        normalized = value.strip()
        return normalized or None

    @field_validator("saved_at")
    @classmethod
    def normalize_preset_saved_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class PairSpreadPresetMergeRequest(BaseModel):
    presets: list[PairSpreadPreset] = Field(max_length=MAX_PAIR_SPREAD_PRESETS)


class PairSpreadCompareItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(min_length=1, max_length=512)
    leg1: PairSpreadLegQuery
    leg2: PairSpreadLegQuery
    leg2_multiplier: float = Field(default=1.0, gt=0)
    leg1_raw_symbol: str | None = Field(default=None, max_length=128)
    leg2_raw_symbol: str | None = Field(default=None, max_length=128)
    leg1_price_multiplier: float = Field(default=1.0, gt=0)
    leg2_price_multiplier: float = Field(default=1.0, gt=0)
    leg1_contract_size_multiplier: float | None = Field(default=None, gt=0)
    leg2_contract_size_multiplier: float | None = Field(default=None, gt=0)
    reversed: bool = False
    label: str | None = Field(default=None, max_length=120)

    @field_validator("leg1_raw_symbol", "leg2_raw_symbol", "label", mode="before")
    @classmethod
    def normalize_optional_text(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        cleaned = value.strip()
        return cleaned or None


class PairSpreadCompareGroup(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=60)
    items: list[PairSpreadCompareItem] = Field(
        min_length=MIN_PAIR_SPREAD_COMPARE_ITEMS,
        max_length=MAX_PAIR_SPREAD_COMPARE_ITEMS,
    )
    hours: int = Field(default=24, ge=PAIR_SPREAD_MIN_HOURS, le=MAX_PAIR_SPREAD_COMPARE_HOURS)
    interval_seconds: int = Field(
        default=60,
        alias="intervalSeconds",
        ge=PAIR_SPREAD_MIN_INTERVAL_SECONDS,
        le=PAIR_SPREAD_MAX_INTERVAL_SECONDS,
    )
    layout: Literal["overlay", "grid"] = "overlay"
    scale: Literal["abs", "delta", "demean"] = "abs"
    show_diff_ab: bool = Field(default=False, alias="showDiffAB")
    saved_at: datetime = Field(alias="savedAt")

    @field_validator("id", "name", mode="before")
    @classmethod
    def strip_required_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("saved_at")
    @classmethod
    def normalize_compare_saved_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class PairSpreadCurrentLeg(BaseModel):
    exchange: str
    symbol: str
    market_type: MarketType = MarketType.FUTURE
    dex: str | None = None
    raw_symbol: str
    price_multiplier: float = Field(default=1.0, gt=0)
    contract_size_multiplier: float | None = Field(default=None, gt=0)
    data_source: str | None = None
    upstream_timestamp: datetime | None = None
    age_ms: float | None = None
    source_age_ms: float | None = None
    time_source: str | None = None
    is_estimated: bool = False
    estimated_fields: list[str] = Field(default_factory=list)
    estimated_taker_fee_pct: float | None = Field(default=None, ge=0)
    fee_is_estimated: bool = True
    price: float
    price_field: PairSpreadPriceField
    bid_price: float | None = None
    ask_price: float | None = None
    mark_price: float | None = None
    index_price: float | None = None
    mid_price: float | None = None
    last_price: float | None = None
    volume_24h_usdt: float | None = Field(default=None, ge=0)
    open_interest_usdt: float | None = Field(default=None, ge=0)
    open_interest_contracts: float | None = Field(default=None, ge=0)
    long_account_pct: float | None = Field(default=None, ge=0)
    short_account_pct: float | None = Field(default=None, ge=0)
    long_account_count: float | None = Field(default=None, ge=0)
    short_account_count: float | None = Field(default=None, ge=0)
    long_short_ratio: float | None = Field(default=None, ge=0)
    funding_rate_pct: float | None = None
    funding_next_rate_pct: float | None = None
    funding_next_time: datetime | None = None
    funding_interval_hours: float | None = Field(default=None, gt=0)
    funding_rate_upper_pct: float | None = None
    funding_rate_lower_pct: float | None = None
    timestamp: datetime


class PairSpreadCurrentSnapshot(BaseModel):
    observed_at: datetime
    leg1: PairSpreadCurrentLeg
    leg2: PairSpreadCurrentLeg
    spread_abs: float
    spread_pct: float
    open_spread_abs: float | None = None
    open_spread_pct: float | None = None
    close_spread_abs: float | None = None
    close_spread_pct: float | None = None
    mark_spread_abs: float | None = None
    mark_spread_pct: float | None = None


class PairSpreadValueStats(BaseModel):
    min: float | None = None
    max: float | None = None
    mean: float | None = None
    current: float | None = None


class PairSpreadQueryResult(BaseModel):
    leg1: PairSpreadLegQuery
    leg2: PairSpreadLegQuery
    hours: int
    interval_minutes: int = 1
    interval_seconds: int = 60
    leg2_multiplier: float = 1.0
    observed_at: datetime
    point_count: int
    expected_samples: int | None = None
    actual_samples: int | None = None
    max_gap_ms: float | None = None
    complete: bool | None = None
    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None
    spread_abs: PairSpreadValueStats
    spread_pct: PairSpreadValueStats
    current: PairSpreadCurrentSnapshot | None = None
    points: list[PairSpreadPoint]
    hourly_volume: list[PairSpreadHourlyVolumePoint] = Field(default_factory=list)
    open_interest: list[PairSpreadOpenInterestPoint] = Field(default_factory=list)
    open_interest_source: str = "unavailable"
    open_interest_leg1_source: str = "unavailable"
    open_interest_leg2_source: str = "unavailable"
    funding_history: list[PairSpreadFundingPoint] = Field(default_factory=list)
    funding_anchors: list[PairSpreadFundingPoint] = Field(default_factory=list)
    realtime_funding: list[PairSpreadRealtimeFundingPoint] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class PairSpreadFundingHistoryResult(BaseModel):
    leg1: PairSpreadLegQuery
    leg2: PairSpreadLegQuery
    start_at: datetime
    end_at: datetime
    funding_history: list[PairSpreadFundingPoint] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class SymbolExchangePriceSnapshot(BaseModel):
    exchange: str
    symbol: str
    market_type: MarketType = MarketType.FUTURE
    raw_symbol: str
    price: float
    price_field: PairSpreadPriceField
    funding_rate_pct: float | None = None
    timestamp: datetime


class SymbolSpreadPoint(BaseModel):
    bucket_at: datetime
    base_close: float
    exchange_close: float
    spread_abs: float
    spread_pct: float


class SymbolSpreadSeries(BaseModel):
    exchange: str
    symbol: str
    market_type: MarketType = MarketType.FUTURE
    point_count: int
    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None
    spread_abs: PairSpreadValueStats
    spread_pct: PairSpreadValueStats
    current: SymbolSpreadPoint | None = None
    points: list[SymbolSpreadPoint]


class SymbolSpreadQueryResult(BaseModel):
    symbol: str
    market_type: MarketType = MarketType.FUTURE
    base_exchange: str
    exchanges: list[str]
    hours: int
    interval_minutes: int = 1
    interval_seconds: int = 60
    observed_at: datetime
    point_count: int
    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None
    current_prices: list[SymbolExchangePriceSnapshot] = Field(default_factory=list)
    series: list[SymbolSpreadSeries]
    warnings: list[str] = Field(default_factory=list)


class PairSpreadDiagnosticThresholdRun(BaseModel):
    start_at: datetime | None = None
    end_at: datetime | None = None
    point_count: int = 0
    peak_spread_pct: float | None = None
    peak_at: datetime | None = None


class PairSpreadDiagnosticRule(BaseModel):
    id: str
    name: str
    enabled: bool
    matches_pair_scope: bool
    min_open_spread_pct: float
    min_fee_adjusted_open_pct: float
    consecutive_hits: int
    cooldown_seconds: int
    reasons: list[str] = Field(default_factory=list)


class PairSpreadDiagnosticEvent(BaseModel):
    rule_id: str
    status: str
    created_at: datetime
    message: str


class PairSpreadDiagnosticEventSummary(BaseModel):
    total: int = 0
    sent: int = 0
    muted: int = 0
    failed: int = 0
    latest_status: str | None = None
    latest_at: datetime | None = None
    latest_message: str | None = None
    events: list[PairSpreadDiagnosticEvent] = Field(default_factory=list)


class PairSpreadDiagnosticResult(BaseModel):
    leg1: PairSpreadLegQuery
    leg2: PairSpreadLegQuery
    hours: int
    requested_interval_seconds: int
    interval_seconds: int
    observed_at: datetime
    point_count: int
    threshold_pct: float
    peak_at: datetime | None = None
    peak_spread_pct: float | None = None
    peak_spread_abs: float | None = None
    peak_leg1_close: float | None = None
    peak_leg2_close: float | None = None
    points_over_threshold: int = 0
    first_over_threshold_at: datetime | None = None
    last_over_threshold_at: datetime | None = None
    longest_run: PairSpreadDiagnosticThresholdRun = Field(
        default_factory=PairSpreadDiagnosticThresholdRun
    )
    current_spread_pct: float | None = None
    inferred_type: str
    alert_rules: list[PairSpreadDiagnosticRule] = Field(default_factory=list)
    alert_events: PairSpreadDiagnosticEventSummary = Field(
        default_factory=PairSpreadDiagnosticEventSummary
    )
    suppress_when_card_conditions_fail: bool = False
    notes: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
