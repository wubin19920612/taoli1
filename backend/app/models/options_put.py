"""扫描参数、归一化合约行情与前端展示模型。"""

from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, field_validator, model_validator
from pydantic.dataclasses import dataclass

D = Decimal
# 金额只在 JSON 展示时转为浮点数。
Number = Annotated[Decimal, PlainSerializer(float, return_type=float, when_used="json")]
Amount = Annotated[Decimal, Field(ge=0, max_digits=24, decimal_places=12)]
Basis = Literal["bid", "mid", "mark"]
ExpiryKind = Literal["daily", "weekly", "monthly", "quarterly"]


class ScanParams(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    exchange: str = "binance"
    underlying: str = "BTC"
    price_basis: Basis = "bid"
    target_buy_price: Amount | None = None
    capital_usdt: Amount = D(50000)
    min_dte_days: float = Field(default=5, ge=0)
    max_dte_days: float = Field(default=30, gt=0)
    only_major_expiries: bool = False
    max_spread_pct: Amount = Field(default=D(5), le=100)
    min_premium_usdt: Amount = D(200)
    min_abs_delta: float = Field(default=0.15, ge=0, le=1)
    max_abs_delta: float = Field(default=0.35, ge=0, le=1)
    otm_only: bool = True
    fee_rate: Amount = Field(default=D("0.00024"), le=1)
    fee_cap_ratio: Amount = Field(default=D("0.10"), le=1)
    pyramid_enabled: bool = True
    pyramid_mode: Literal["same_expiry", "staggered_expiry"] = "same_expiry"
    pyramid_weights: str = Field(default="20,30,50", max_length=80)
    force: bool = False

    @field_validator("pyramid_weights")
    @classmethod
    def validate_weights(cls, value: str) -> str:
        parts = [part.strip() for part in value.split(",")]
        if not 2 <= len(parts) <= 5:
            raise ValueError("金字塔需要 2 至 5 层")
        if any(not (p.isascii() and p.isdigit() and 0 < int(p) <= 10000) for p in parts):
            raise ValueError("分层权重须为 1 至 10000 之间的整数")
        return value

    @model_validator(mode="after")
    def validate_ranges(self) -> Self:
        if self.min_dte_days > self.max_dte_days or self.min_abs_delta > self.max_abs_delta:
            raise ValueError("筛选下限不能大于上限")
        if self.capital_usdt <= 0 or self.target_buy_price == 0:
            raise ValueError("资金和目标价须为正数")
        return self


@dataclass(slots=True, frozen=True)
class Instrument:
    symbol: str
    side: Literal["PUT", "CALL"]
    expiry_ms: int
    strike: Decimal
    unit: Decimal
    min_qty: Decimal
    max_qty: Decimal
    step_size: Decimal
    tick_size: Decimal
    settlement_type: Literal["linear", "inverse"] = "linear"
    settle_currency: str = "USDT"
    quote_currency: str = "USDT"
    native_tick_size: Decimal | None = None


@dataclass(slots=True, frozen=True)
class Quote:
    instrument: Instrument
    bid: Decimal | None = None
    ask: Decimal | None = None
    last: Decimal | None = None
    mark: Decimal | None = None
    mark_iv: float | None = None
    bid_iv: float | None = None
    ask_iv: float | None = None
    delta: float | None = None
    theta: float | None = None
    gamma: float | None = None
    vega: float | None = None
    volume: float | None = None
    amount: float | None = None
    trade_count: int | None = None
    open_interest: float | None = None
    open_interest_usd: float | None = None
    native_bid: Decimal | None = None
    native_ask: Decimal | None = None
    native_mark: Decimal | None = None
    forward_price: Decimal | None = None


@dataclass(slots=True, frozen=True)
class ChainSnapshot:
    exchange: str
    underlying: str
    as_of_ms: int
    index_price: Decimal
    index_time_ms: int | None
    quotes: tuple[Quote, ...]
    partial_warnings: tuple[str, ...] = ()


@dataclass(slots=True, frozen=True)
class Book:
    as_of_ms: int
    bids: tuple[tuple[Decimal, Decimal], ...]
    asks: tuple[tuple[Decimal, Decimal], ...]


class ExpiryMetrics(BaseModel):
    expiry_date: str
    expiry_ms: int
    expiry_type: ExpiryKind
    is_major_expiry: bool
    dte_days: float
    atm_iv: float | None
    put_25d_iv: float | None
    term_spread_vs_30d: float | None = None
    structure_signal: Literal["backwardation", "contango", "flat"] | None = None


class MatrixCell(BaseModel):
    symbol: str
    net_apr_pct: Number | None = None
    daily_yield_per_contract: Number | None = None
    capital_daily_yield_usdt: Number | None = None
    mark_iv: float | None
    skew_abs: float | None
    net_breakeven: Number | None = None
    safety_cushion_pct: Number | None = None
    spread_pct: Number | None
    abs_delta: float | None
    score: float = 0
    meets_filter: bool = False
    meets_target_price: bool = False


class PutContract(MatrixCell):
    expiry_date: str
    expiry_ms: int
    expiry_type: ExpiryKind
    is_major_expiry: bool
    dte_days: float
    strike: Number
    unit: Number
    min_qty: Number
    max_qty: Number
    step_size: Number
    tick_size: Number
    bid: Number | None
    ask: Number | None
    mid: Number | None
    mark: Number | None
    last: Number | None
    premium: Number | None
    bid_iv: float | None
    ask_iv: float | None
    atm_iv: float | None
    bid_skew_abs: float | None
    skew_ratio: float | None
    term_spread_vs_30d: float | None
    delta: float | None
    theta: float | None
    gamma: float | None
    vega: float | None
    volume: float | None
    amount: float | None
    trade_count: int | None
    open_interest: float | None
    open_interest_usd: float | None
    collateral_per_contract: Number
    sell_qty: Number
    collateral_used_usdt: Number
    idle_usdt: Number
    fee_per_contract: Number | None = None
    fee_cap_applied: bool | None = None
    fee_drag_pct: Number | None = None
    net_premium_per_contract: Number | None = None
    gross_period_roi_pct: Number | None = None
    net_period_roi_pct: Number | None = None
    gross_apr_pct: Number | None = None
    total_net_premium_usdt: Number | None = None
    gross_breakeven: Number | None = None
    otm_pct: Number
    bid_vs_mark_pct: Number | None
    suggested_limit_price: Number | None
    score_components: dict[str, float] = Field(default_factory=dict)
    flags: list[str] = Field(default_factory=list)
    dual_invest_apr_pct: float | None = None


class Recommendation(BaseModel):
    contract: PutContract | None = None
    fallback_contract: PutContract | None = None
    note: str


class StrikeMatrix(BaseModel):
    expiries: list[str]
    strikes: list[str]
    cells: dict[str, MatrixCell]


class PyramidLayer(BaseModel):
    symbol: str
    expiry_date: str
    strike: Number
    unit: Number
    budget_usdt: Number
    sell_qty: Number
    collateral_used_usdt: Number
    total_net_premium_usdt: Number
    capital_daily_yield_usdt: Number


class PyramidPlan(BaseModel):
    mode: str
    layers: list[PyramidLayer] = Field(default_factory=list)
    collateral_used_usdt: Number = D(0)
    idle_usdt: Number
    total_net_premium_usdt: Number = D(0)
    capital_daily_yield_usdt: Number = D(0)
    notes: list[str] = Field(default_factory=list)


class OptionsPutScanResponse(BaseModel):
    exchange: str
    underlying: str
    as_of_ms: int
    index_time_ms: int | None
    index_price: Number
    price_basis: Basis
    stale: bool
    partial_warnings: list[str]
    anchor_30d_atm_iv: float | None
    term_structure: list[ExpiryMetrics]
    contracts: list[PutContract]
    recommendations: dict[str, Recommendation]
    matrix: StrikeMatrix
    pyramid: PyramidPlan | None


class OptionsOrderBookResponse(BaseModel):
    exchange: str
    underlying: str
    symbol: str
    as_of_ms: int
    bids: list[tuple[Number, Number]]
    asks: list[tuple[Number, Number]]
    sell_qty: Number | None
    fillable_at_bid1: bool | None = None
    filled_qty: Number | None = None
    estimated_fill_vwap: Number | None = None
    depth_coverage_ratio: Number | None = None
