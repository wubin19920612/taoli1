from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from app.models.market import MarketType

AstroCardVariant = Literal["both", "non_gc", "gc"]
AstroFuturesCardType = Literal["FR", "FF"]
CardTarget = Literal["astro", "arb_paper", "arb_live"]


class AstroCardRouteVariant(BaseModel):
    card_variant: Literal["non_gc", "gc"]
    buy_exchange: str
    sell_exchange: str


class AstroFieldAssumption(BaseModel):
    field: str
    source: str
    assumed_value: str
    note: str
    needs_verification: bool = True


class AstroPairPlan(BaseModel):
    futures_card_type: AstroFuturesCardType | None = None
    can_use_ff: bool = False
    opportunity_id: str
    symbol: str
    source_open_spread_pct: float | None = None
    quoted_at: datetime | None = None
    mode: Literal["dry_run"] = "dry_run"
    can_submit: bool
    pair: dict[str, Any] | None = None
    sdk_payload: dict[str, Any] | None = None
    card_variant: AstroCardVariant = "both"
    exchange_max_leverage: int | None = None
    route_variants: list[AstroCardRouteVariant] = Field(default_factory=list)
    blockers: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    assumptions: list[AstroFieldAssumption] = Field(default_factory=list)


class AstroSdkStatus(BaseModel):
    configured: bool
    dry_run_only: bool
    base_url: str
    admin_prefix: str
    api_key_configured: bool
    verify_tls: bool = True
    ca_bundle_configured: bool = False
    list_path: str
    pair_path: str
    message_path: str
    message: str | None = None


class AstroThresholdOverrides(BaseModel):
    open_spread_pct: float | None = Field(default=None, ge=-50, le=50, allow_inf_nan=False)
    close_spread_pct: float | None = Field(default=None, ge=-50, le=50, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_thresholds(self):
        if (self.open_spread_pct is None) != (self.close_spread_pct is None):
            raise ValueError("开仓和平仓阈值必须同时提供")
        if self.open_spread_pct is not None and self.open_spread_pct <= self.close_spread_pct:
            raise ValueError("开仓阈值必须大于平仓阈值")
        return self


class AstroCardCreateRequest(AstroThresholdOverrides):
    futures_card_type: AstroFuturesCardType | None = None
    confirm_paused_ff_override: bool = False
    target: CardTarget = "astro"
    max_trade_usdt: float | None = Field(default=None, gt=0)
    leverage: int | None = Field(default=None, ge=1)
    min_notional: float | None = Field(default=None, ge=0)
    max_notional: float | None = Field(default=None, gt=0)
    open_enabled: bool | None = None
    card_variant: AstroCardVariant | None = None
    save_as_default: bool = False


class AstroInstrumentRouteRequest(BaseModel):
    symbol: str = Field(min_length=1)
    buy_exchange: str = Field(min_length=1)
    buy_market_type: MarketType
    sell_exchange: str = Field(min_length=1)
    sell_market_type: MarketType
    buy_raw_symbol: str | None = Field(default=None, max_length=160)
    sell_raw_symbol: str | None = Field(default=None, max_length=160)
    buy_dex: str | None = Field(default=None, max_length=64)
    sell_dex: str | None = Field(default=None, max_length=64)
    comparison_kind: Literal["same_asset", "custom_cross_asset"] = "same_asset"

    @model_validator(mode="after")
    def cross_asset_requires_exact_legs(self):
        if self.comparison_kind == "custom_cross_asset" and not (self.buy_raw_symbol and self.sell_raw_symbol):
            raise ValueError("custom cross-asset routes require both exact raw markets")
        return self


class AstroInstrumentCardCreateRequest(BaseModel):
    route: AstroInstrumentRouteRequest
    card: AstroCardCreateRequest = Field(default_factory=AstroCardCreateRequest)
    expected_open_spread_pct: float


class AstroInstrumentPreviewRequest(AstroInstrumentRouteRequest, AstroThresholdOverrides):
    futures_card_type: AstroFuturesCardType | None = None


class AstroInstrumentCardUpdateRequest(AstroThresholdOverrides):
    card_id: str | None = None
    route: AstroInstrumentRouteRequest
    open_spread_pct: float = Field(ge=-50, le=50, allow_inf_nan=False)
    close_spread_pct: float = Field(ge=-50, le=50, allow_inf_nan=False)
    expected_open_position: str | None = None
    expected_close_position: str | None = None


class AstroAlertActionResult(BaseModel):
    enabled: bool
    status: Literal["disabled", "skipped", "created", "updated", "failed"]
    action: str
    message: str
    pair_name: str | None = None
    pair_type: str | None = None
    warnings: list[str] = Field(default_factory=list)

    def format_message(self) -> str:
        return f"Astro: {self.message}"
