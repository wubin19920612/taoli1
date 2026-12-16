from datetime import datetime

from pydantic import BaseModel, Field

from app.models.market import MarketType


class OrderBookLevel(BaseModel):
    price: float = Field(gt=0)
    size: float = Field(gt=0)


class OrderBookSnapshot(BaseModel):
    exchange: str
    market_type: MarketType
    symbol: str
    raw_symbol: str
    bids: list[OrderBookLevel]
    asks: list[OrderBookLevel]
    timestamp: datetime
    timestamp_source: str = "received"
    contract_size_applied: bool = False
    price_multiplier_applied: bool = False


class DepthValidationResult(BaseModel):
    passed: bool
    target_notional_usdt: float
    required_depth_usdt: float | None = None
    price_band_pct: float | None = None
    buy_depth_usdt: float | None = None
    sell_depth_usdt: float | None = None
    min_depth_usdt: float | None = None
    buy_filled_usdt: float
    sell_filled_usdt: float
    buy_vwap: float | None
    sell_vwap: float | None
    quoted_open_pct: float
    executable_open_pct: float | None
    cost_pct: float | None = None
    funding_edge_pct: float | None = None
    slippage_buffer_pct: float | None = None
    effective_executable_edge_pct: float | None
    slippage_loss_pct: float | None
    blockers: list[str]
    warnings: list[str]
