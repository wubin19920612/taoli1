"""期权雷达的筛选参数与只读行情响应。"""

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.options_put import (
    Amount,
    Basis,
    D,
    ExpiryKind,
    ExpiryMetrics,
    Number,
    OptionsPutScanResponse,
    ScanParams,
)

SettlementType = Literal["linear", "inverse"]
BuyMode = Literal["scenario", "hedge", "debit_spread"]
Direction = Literal["bullish", "bearish"]
BuyBasis = Literal["ask", "mid", "mark"]
Side = Literal["PUT", "CALL"]


class RealizedVolMetrics(BaseModel):
    rv_7d: float | None = None
    rv_14d: float | None = None
    rv_30d: float | None = None
    rv_60d: float | None = None
    parkinson_30d: float | None = None
    deribit_hv_15d: float | None = None
    intraday_move_pct: float | None = None
    last_close_price: Number | None = None
    last_close_ms: int | None = None
    valid_days: int = 0


class DeribitBenchmarkMetrics(BaseModel):
    dvol_now: float | None = None
    dvol_as_of_ms: int | None = None
    iv_rank_1y: float | None = None
    iv_percentile_1y: float | None = None
    iv_rank_90d: float | None = None
    iv_percentile_90d: float | None = None
    dvol_1y_low: float | None = None
    dvol_1y_high: float | None = None
    history_days: int = 0


class TermComparePoint(BaseModel):
    expiry_date: str
    expiry_ms: int
    expiry_type: ExpiryKind
    is_major_expiry: bool
    dte_days: float
    binance_atm_iv: float | None = None
    okx_atm_iv: float | None = None
    deribit_atm_iv: float | None = None
    binance_vs_deribit_pts: float | None = None
    okx_vs_deribit_pts: float | None = None
    binance_put_call_25d_skew: float | None = None
    okx_put_call_25d_skew: float | None = None


class MarketRegimeSummary(BaseModel):
    status: Literal["rich_sell", "favorable_sell", "neutral", "favorable_buy"]
    strategy_bias: Literal["sell", "neutral", "buy"]
    regime_alerts: list[str] = Field(default_factory=list)
    headline: str
    reasons: list[str] = Field(default_factory=list)
    iv_30d_anchor: float | None = None
    iv_30d_source: str | None = None
    binance_30d_atm_iv: float | None = None
    okx_30d_atm_iv: float | None = None
    deribit_30d_iv: float | None = None
    iv_30d_interpolated: bool = False
    rv_30d: float | None = None
    rv_7d: float | None = None
    vrp_30d: float | None = None
    iv_rv_ratio_30d: float | None = None
    vrp_7d: float | None = None
    iv_rv_ratio_7d: float | None = None
    term_slope_7d_vs_30d: float | None = None
    rule_based_disclaimer: str = "状态档位基于公开行情规则判定，仅供参考，不构成投资建议"


class MarketRegimeResponse(BaseModel):
    underlying: str
    as_of_ms: int
    spot_price: Number | None
    stale: bool = False
    partial_warnings: list[str] = Field(default_factory=list)
    regime: MarketRegimeSummary
    realized_vol: RealizedVolMetrics
    deribit: DeribitBenchmarkMetrics
    term_comparison: list[TermComparePoint] = Field(default_factory=list)


class _Settlement(BaseModel):
    settlement_type: SettlementType = "linear"
    settle_currency: str = "USDT"
    quote_currency: str = "USDT"
    settlement_notice: str = ""


class RadarSellPutScanParams(ScanParams):
    fee_rate: Amount | None = Field(default=None, le=1)
    fee_cap_ratio: Amount | None = Field(default=None, le=1)


class RadarSellPutScanResponse(OptionsPutScanResponse, _Settlement):
    fee_rate_used: Number
    fee_cap_ratio_used: Number
    collateral_guarantee_mode: Literal[
        "full_usdt_zero_leverage", "inverse_coin_margined_warning"
    ] = "full_usdt_zero_leverage"
    native_quotes: dict[str, dict[str, float | None]] = Field(default_factory=dict)


class _ExpiryFilter(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    underlying: str = "BTC"
    min_dte_days: float = Field(default=5, ge=0)
    max_dte_days: float = Field(default=30, gt=0)
    only_major_expiries: bool = False
    force: bool = False

    @model_validator(mode="after")
    def validate_expiries(self) -> Self:
        if self.min_dte_days > self.max_dte_days:
            raise ValueError("期限下限不能大于上限")
        return self


class _StrategyParams(_ExpiryFilter):
    exchange: str = "binance"
    holding_qty: Amount = Field(default=D(1), gt=0)
    fee_rate: Amount | None = Field(default=None, le=1)
    fee_cap_ratio: Amount | None = Field(default=None, le=1)
    max_spread_pct: Amount = Field(default=D(5), le=100)
    min_abs_delta: float = Field(default=0, ge=0, le=1)
    max_abs_delta: float = Field(default=1, ge=0, le=1)
    otm_only: bool = True

    @model_validator(mode="after")
    def validate_deltas(self) -> Self:
        if self.min_abs_delta > self.max_abs_delta:
            raise ValueError("绝对 Delta 下限不能大于上限")
        return self


class SellCallScanParams(_StrategyParams):
    price_basis: Basis = "bid"
    target_sell_price: Amount | None = Field(default=None, gt=0)
    cost_basis_price: Amount | None = Field(default=None, gt=0)
    min_premium_usdt: Amount = D(200)
    min_abs_delta: float = Field(default=0.10, ge=0, le=1)
    max_abs_delta: float = Field(default=0.35, ge=0, le=1)


class BuyScanParams(_StrategyParams):
    mode: BuyMode = "scenario"
    direction: Direction = "bullish"
    price_basis: BuyBasis = "ask"
    budget_usdt: Amount = Field(default=D(2000), gt=0)
    target_price: Amount | None = Field(default=None, gt=0)
    horizon_days: float | None = Field(default=None, gt=0)
    min_dte_days: float = Field(default=7, ge=0)
    max_dte_days: float = Field(default=60, gt=0)
    max_spread_pct: Amount = Field(default=D(8), le=100)
    min_abs_delta: float = Field(default=0.10, ge=0, le=1)
    max_abs_delta: float = Field(default=0.65, ge=0, le=1)
    otm_only: bool = False


class _ChainResponse(_Settlement):
    exchange: str
    underlying: str
    as_of_ms: int
    index_time_ms: int | None
    index_price: Number
    stale: bool = False
    partial_warnings: list[str] = Field(default_factory=list)
    fee_rate_used: Number
    fee_cap_ratio_used: Number
    anchor_30d_atm_iv: float | None = None
    term_structure: list[ExpiryMetrics] = Field(default_factory=list)


class _ContractQuote(BaseModel):
    symbol: str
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
    native_tick_size: Number | None = None
    bid: Number | None = None
    ask: Number | None = None
    mark: Number | None = None
    mid: Number | None = None
    last: Number | None = None
    premium: Number | None = None
    native_bid: Number | None = None
    native_ask: Number | None = None
    native_mark: Number | None = None
    native_premium: Number | None = None
    fee_per_contract: Number | None = None
    native_fee: Number | None = None
    fee_cap_applied: bool | None = None
    fee_drag_pct: Number | None = None
    mark_iv: float | None = None
    bid_iv: float | None = None
    ask_iv: float | None = None
    delta: float | None = None
    theta: float | None = None
    gamma: float | None = None
    vega: float | None = None
    volume: float | None = None
    open_interest: float | None = None
    spread_pct: Number | None = None
    abs_delta: float | None = None
    flags: list[str] = Field(default_factory=list)


class CallMatrixCell(BaseModel):
    symbol: str
    static_net_apr_pct: Number | None = None
    exercised_apr_pct: Number | None = None
    effective_sell_price: Number | None = None
    cost_basis_profit_pct: Number | None = None
    upside_room_pct: Number | None = None
    abs_delta: float | None = None
    mark_iv: float | None = None
    spread_pct: Number | None = None
    score: float = 0
    meets_filter: bool = False
    meets_target_price: bool = False


class CallContract(CallMatrixCell, _ContractQuote):
    sell_qty: Number
    covered_underlying_qty: Number
    idle_underlying_qty: Number
    collateral_value_usdt: Number = D(0)
    net_premium_per_contract: Number | None = None
    native_net_premium_per_contract: Number | None = None
    daily_yield_per_contract: Number | None = None
    capital_daily_yield_usdt: Number | None = None
    total_net_premium_usdt: Number | None = None
    effective_upside_pct: Number | None = None
    assign_prob_pct: float | None = None
    atm_iv: float | None = None
    skew_abs: float | None = None
    term_spread_vs_30d: float | None = None
    suggested_limit_price: Number | None = None
    suggested_limit_native: Number | None = None
    score_components: dict[str, float] = Field(default_factory=dict)


class CallRecommendation(BaseModel):
    contract: CallContract | None = None
    fallback_contract: CallContract | None = None
    note: str


class CallStrikeMatrix(BaseModel):
    expiries: list[str]
    strikes: list[str]
    cells: dict[str, CallMatrixCell]


class SellCallScanResponse(_ChainResponse):
    price_basis: Basis
    holding_qty: Number
    target_sell_price: Number | None = None
    cost_basis_price: Number | None = None
    contracts: list[CallContract]
    recommendations: dict[str, CallRecommendation]
    matrix: CallStrikeMatrix


class BuyContract(_ContractQuote):
    side: Side
    buy_qty: Number
    cost_per_contract: Number | None = None
    native_cost_per_contract: Number | None = None
    total_cost_usdt: Number | None = None
    idle_budget_usdt: Number | None = None
    breakeven_price: Number | None = None
    required_move_pct: Number | None = None
    target_payoff_multiple: Number | None = None
    target_roi_pct: Number | None = None
    target_pnl_per_contract: Number | None = None
    target_total_pnl_usdt: Number | None = None
    horizon_option_price: Number | None = None
    horizon_roi_pct: Number | None = None
    horizon_multiple: Number | None = None
    horizon_note: str | None = None
    theta_decay_pct_per_day: float | None = None
    elasticity: float | None = None
    atm_iv: float | None = None
    skew_abs: float | None = None
    covered_underlying_qty: Number | None = None
    coverage_ratio: Number | None = None
    uncovered_underlying_qty: Number | None = None
    insurance_cost_pct: Number | None = None
    insurance_apr_pct: Number | None = None
    deductible_pct: Number | None = None
    floor_price: Number | None = None
    max_protected_drawdown_pct: Number | None = None
    unhedged_pnl_down_20_usdt: Number | None = None
    hedged_pnl_down_20_usdt: Number | None = None
    unhedged_pnl_down_20_pct: Number | None = None
    hedged_pnl_down_20_pct: Number | None = None
    unhedged_pnl_down_30_usdt: Number | None = None
    hedged_pnl_down_30_usdt: Number | None = None
    unhedged_pnl_down_30_pct: Number | None = None
    hedged_pnl_down_30_pct: Number | None = None
    score: float = 0
    score_components: dict[str, float] = Field(default_factory=dict)
    meets_filter: bool = False


class DebitSpreadCandidate(BaseModel):
    long_symbol: str
    short_symbol: str
    expiry_date: str
    expiry_ms: int
    dte_days: float
    side: Side
    long_strike: Number
    short_strike: Number
    unit: Number
    qty: Number
    long_ask: Number
    short_bid: Number
    long_fee_per_contract: Number
    short_fee_per_contract: Number
    native_long_ask: Number | None = None
    native_short_bid: Number | None = None
    native_long_fee: Number | None = None
    native_short_fee: Number | None = None
    native_net_cost_per_contract: Number | None = None
    quote_currency: str = "USDT"
    net_cost_per_contract: Number
    max_loss_per_contract: Number
    max_profit_per_contract: Number
    max_roi_pct: Number
    reward_risk_ratio: Number
    breakeven_price: Number
    required_move_pct: Number
    cost_saving_pct: Number
    total_max_loss_usdt: Number
    total_max_profit_usdt: Number
    scenario_pnl_per_contract: Number | None = None
    target_roi_pct: Number | None = None
    net_delta: float | None = None
    net_theta: float | None = None
    net_vega: float | None = None
    score: float = 0
    notes: list[str] = Field(default_factory=list)


class BuyRecommendation(BaseModel):
    contract: BuyContract | None = None
    spread: DebitSpreadCandidate | None = None
    note: str


class BuyScanResponse(_ChainResponse):
    mode: BuyMode
    direction: Direction
    price_basis: BuyBasis
    target_price_used: Number | None = None
    horizon_days_used: float | None = None
    contracts: list[BuyContract]
    spreads: list[DebitSpreadCandidate]
    recommendations: dict[str, BuyRecommendation]


class CompareScanParams(_ExpiryFilter):
    perspective: Literal["sell", "buy"] = "sell"
    side: Side | None = None
    min_dte_days: float = Field(default=5, ge=0)
    max_dte_days: float = Field(default=60, gt=0)
    max_spread_pct: Amount = Field(default=D(10), le=100)
    min_abs_delta: float = Field(default=0.05, ge=0, le=1)
    max_abs_delta: float = Field(default=0.60, ge=0, le=1)

    @model_validator(mode="after")
    def validate_compare_deltas(self) -> Self:
        if self.min_abs_delta > self.max_abs_delta:
            raise ValueError("绝对 Delta 下限不能大于上限")
        return self


class ExchangeLegSnapshot(_Settlement):
    exchange: str
    symbol: str
    as_of_ms: int
    index_price: Number
    unit: Number
    bid: Number | None = None
    ask: Number | None = None
    mark: Number | None = None
    native_bid: Number | None = None
    native_ask: Number | None = None
    native_mark: Number | None = None
    spread_pct: Number | None = None
    bid_iv: float | None = None
    ask_iv: float | None = None
    mark_iv: float | None = None
    delta: float | None = None
    volume: float | None = None
    open_interest_usd: float | None = None
    fee_rate: Number = D(0)
    fee_cap_ratio: Number = D(0)
    sell_fee_per_unit: Number | None = None
    buy_fee_per_unit: Number | None = None
    net_sell_price_usd: Number | None = None
    net_buy_price_usd: Number | None = None
    sell_net_apr_pct: Number | None = None


class CompareContractRow(BaseModel):
    expiry_ms: int
    expiry_date: str
    expiry_type: ExpiryKind
    is_major_expiry: bool
    dte_days: float
    strike: Number
    side: Side
    binance: ExchangeLegSnapshot | None = None
    okx: ExchangeLegSnapshot | None = None
    deribit_atm_iv: float | None = None
    iv_diff_pts: float | None = None
    best_sell_exchange: str | None = None
    sell_advantage_usdt: Number | None = None
    sell_advantage_pct: Number | None = None
    best_buy_exchange: str | None = None
    buy_saving_usdt: Number | None = None
    buy_saving_pct: Number | None = None
    comparison_notes: list[str] = Field(default_factory=list)


class CompareSummary(BaseModel):
    matched_count: int = 0
    binance_only_count: int = 0
    okx_only_count: int = 0
    snapshot_gap_ms: int | None = None
    binance_better_sell_count: int = 0
    okx_better_sell_count: int = 0
    max_sell_advantage_usdt: Number | None = None
    binance_better_buy_count: int = 0
    okx_better_buy_count: int = 0
    max_buy_saving_usdt: Number | None = None


class CompareScanResponse(BaseModel):
    underlying: str
    as_of_ms: int
    stale: bool = False
    partial_warnings: list[str] = Field(default_factory=list)
    summary: CompareSummary
    rows: list[CompareContractRow]


class RadarDepthLevel(BaseModel):
    price_usd: Number
    native_price: Number
    qty: Number
    covered_underlying_qty: Number
    native_notional: Number
    usd_notional: Number


class RadarDepthResponse(_Settlement):
    exchange: str
    underlying: str
    symbol: str
    side: Side
    as_of_ms: int
    index_price: Number
    unit: Number
    bids: list[RadarDepthLevel]
    asks: list[RadarDepthLevel]
    order_side: Literal["sell", "buy"]
    order_qty: Number | None = None
    fillable_at_top: bool | None = None
    filled_qty: Number | None = None
    remaining_qty: Number | None = None
    covered_underlying_qty: Number | None = None
    estimated_fill_vwap_usd: Number | None = None
    estimated_fill_vwap_native: Number | None = None
    depth_coverage_ratio: Number | None = None
    notes: list[str] = Field(default_factory=list)
