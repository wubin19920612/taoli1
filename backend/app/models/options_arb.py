"""期权雷达二期 M2 套利扫描入参、永续参考快照与响应契约模型。"""

from decimal import Decimal
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.dataclasses import dataclass

from app.models.options_put import Amount, D, ExpiryKind, Number

Side = Literal["PUT", "CALL"]
SettlementType = Literal["linear", "inverse"]


@dataclass(slots=True, frozen=True, config=ConfigDict(allow_inf_nan=False))
class PerpSnapshot:
    """内部永续参考行情快照（保留无损 Decimal 供压缩缓存使用）。"""

    exchange: str
    underlying: str
    symbol: str
    bid: Decimal | None = None
    ask: Decimal | None = None
    mark_price: Decimal | None = None
    index_price: Decimal | None = None
    bbo_as_of_ms: int | None = None
    funding_rate: float | None = None
    funding_interval_hours: int | None = None
    funding_interval_assumed: bool = False
    funding_apr_pct: float | None = None
    funding_as_of_ms: int | None = None
    next_funding_time_ms: int | None = None
    last_price: Decimal | None = None
    partial_warnings: tuple[str, ...] = ()

    def to_summary(self) -> "PerpLegSummary":
        """转换为对外展示的永续腿摘要模型。"""
        return PerpLegSummary(
            exchange=self.exchange,
            underlying=self.underlying,
            symbol=self.symbol,
            bid=self.bid,
            ask=self.ask,
            mark_price=self.mark_price,
            index_price=self.index_price,
            bbo_as_of_ms=self.bbo_as_of_ms,
            funding_rate=self.funding_rate,
            funding_interval_hours=self.funding_interval_hours,
            funding_interval_assumed=self.funding_interval_assumed,
            funding_apr_pct=self.funding_apr_pct,
            funding_as_of_ms=self.funding_as_of_ms,
            next_funding_time_ms=self.next_funding_time_ms,
        )


class PerpLegSummary(BaseModel):
    """对外展示的永续合约参考盘口与资金费摘要。"""

    model_config = ConfigDict(allow_inf_nan=False)

    exchange: str
    underlying: str
    symbol: str
    bid: Number | None = None
    ask: Number | None = None
    mark_price: Number | None = None
    index_price: Number | None = None
    bbo_as_of_ms: int | None = None
    funding_rate: float | None = None
    funding_interval_hours: int | None = None
    funding_interval_assumed: bool = False
    funding_apr_pct: float | None = None
    funding_as_of_ms: int | None = None
    next_funding_time_ms: int | None = None


class CrossArbParams(BaseModel):
    """跨所同合约套利扫描筛选参数。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    underlying: str = "BTC"
    side: Side | None = None
    min_dte_days: float = Field(default=1, ge=0)
    max_dte_days: float = Field(default=180, gt=0)
    only_major_expiries: bool = False
    max_spread_pct: Amount = Field(default=D(15), le=100)
    max_abs_delta: float = Field(default=0.65, gt=0, le=1)
    max_coin_exposure: Amount = Field(default=D("0.25"), le=10)
    min_net_edge_usd: Decimal = Field(
        default=D(0),
        ge=D("-100000"),
        le=D("100000"),
        max_digits=24,
        decimal_places=12,
    )
    spot_hedge_fee_rate: Amount = Field(default=D("0.001"), le=D("0.1"))
    force: bool = False

    @model_validator(mode="after")
    def validate_ranges(self) -> Self:
        if self.min_dte_days > self.max_dte_days:
            raise ValueError("期限下限不能大于上限")
        return self


class CrossArbCandidate(BaseModel):
    """跨所同合约单条套利候选。"""

    model_config = ConfigDict(allow_inf_nan=False)

    expiry_date: str
    expiry_ms: int
    expiry_type: ExpiryKind
    is_major_expiry: bool
    dte_days: float
    strike: Number
    side: Side
    direction: Literal["sell_binance_buy_okx", "sell_okx_buy_binance"]
    sell_exchange: str
    buy_exchange: str
    sell_symbol: str
    buy_symbol: str
    sell_unit: Number
    buy_unit: Number
    sell_bid_usd: Number
    buy_ask_usd: Number
    okx_native_price: Number | None = None
    okx_quote_currency: str
    sell_open_fee_usd: Number
    buy_open_fee_usd: Number
    gross_spread_usd: Number
    net_open_edge_usd: Number
    okx_signed_coin_flow: Number
    spot_1pct_coin_exposure_usd: Number
    spot_fx_hedge_fee_usd: Number
    spot_hedged_edge_usd: Number
    edge_pct_of_spot: Number
    est_ref_apr_pct: Number | None = None
    sell_spread_pct: Number | None = None
    buy_spread_pct: Number | None = None
    bn_mark_iv: float | None = None
    okx_mark_iv: float | None = None
    iv_diff_pts: float | None = None
    abs_delta: float | None = None
    score: float = 0
    executable_flag: bool = False
    risk_notes: list[str] = Field(default_factory=list)


class CrossArbSummary(BaseModel):
    """跨所同合约套利扫描汇总指标与双维度新鲜度状态。"""

    model_config = ConfigDict(allow_inf_nan=False)

    matched_count: int = 0
    positive_open_edge_count: int = 0
    positive_hedged_edge_count: int = 0
    max_spot_hedged_edge_usd: Number | None = None
    binance_as_of_ms: int | None = None
    okx_as_of_ms: int | None = None
    snapshot_gap_ms: int | None = None
    freshness_ok: bool = False
    freshness_reason: str | None = None


class CrossArbResponse(BaseModel):
    """跨所同合约套利扫描接口响应。"""

    model_config = ConfigDict(allow_inf_nan=False)

    underlying: str
    as_of_ms: int
    stale: bool = False
    partial_warnings: list[str] = Field(default_factory=list)
    summary: CrossArbSummary
    opportunities: list[CrossArbCandidate]
    risk_disclaimer: str = (
        "跨所保证金不可抵消，Binance 30 分钟 TWAP USDT 交割与 OKX 币本位指数存在结算价差，"
        "仅按公开盘口与开仓换汇口径估算，不构成无风险锁定收益。"
    )


class ParityArbParams(BaseModel):
    """平价合成永续基差扫描筛选参数。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    exchange: str = "binance"
    underlying: str = "BTC"
    min_dte_days: float = Field(default=1, ge=0)
    max_dte_days: float = Field(default=180, gt=0)
    only_major_expiries: bool = False
    max_moneyness_pct: Amount = Field(default=D(12), gt=0, le=50)
    max_spread_pct: Amount = Field(default=D(10), le=100)
    perp_fee_rate: Amount = Field(default=D("0.0005"), le=D("0.05"))
    fee_rate: Amount | None = Field(default=None, le=1)
    fee_cap_ratio: Amount | None = Field(default=None, le=1)
    force: bool = False

    @model_validator(mode="after")
    def validate_ranges(self) -> Self:
        if self.min_dte_days > self.max_dte_days:
            raise ValueError("期限下限不能大于上限")
        return self


class ParityArbCandidate(BaseModel):
    """平价合成永续单条套利候选。"""

    model_config = ConfigDict(allow_inf_nan=False)

    exchange: str
    settlement_type: SettlementType
    quote_currency: str
    expiry_date: str
    expiry_ms: int
    expiry_type: ExpiryKind
    is_major_expiry: bool
    dte_days: float
    strike: Number
    moneyness_pct: Number
    direction: Literal["short_syn_long_perp", "long_syn_short_perp"]
    call_symbol: str
    put_symbol: str
    option_unit: Number
    call_action: Literal["sell", "buy"]
    put_action: Literal["sell", "buy"]
    perp_action: Literal["buy", "sell"]
    call_price_usd: Number
    put_price_usd: Number
    call_native_price: Number | None = None
    put_native_price: Number | None = None
    perp_price_used: Number
    hedge_perp_qty_per_coin: Number
    synthetic_forward_usd: Number
    official_forward_usd: Number | None = None
    tick_sensitivity_usd: Number | None = None
    gross_basis_usd: Number
    call_open_fee_usd: Number
    put_open_fee_usd: Number
    perp_roundtrip_fee_usd: Number
    total_est_fee_usd: Number
    net_basis_usd: Number
    basis_net_apr_pct: Number
    perp_funding_effect_apr_pct: float | None = None
    combined_ref_apr_pct: float | None = None
    call_spread_pct: Number | None = None
    put_spread_pct: Number | None = None
    score: float = 0
    executable_flag: bool = False
    risk_notes: list[str] = Field(default_factory=list)


class ParityArbSummary(BaseModel):
    """平价合成永续扫描汇总指标与行情新鲜度状态。"""

    model_config = ConfigDict(allow_inf_nan=False)

    evaluated_pairs: int = 0
    positive_basis_count: int = 0
    best_basis_net_apr_pct: Number | None = None
    best_combined_ref_apr_pct: float | None = None
    option_as_of_ms: int | None = None
    perp_bbo_as_of_ms: int | None = None
    perp_funding_as_of_ms: int | None = None
    freshness_ok: bool = False
    freshness_reason: str | None = None


class ParityArbResponse(BaseModel):
    """平价合成永续扫描接口响应。"""

    model_config = ConfigDict(allow_inf_nan=False)

    exchange: str
    underlying: str
    as_of_ms: int
    index_price: Number
    stale: bool = False
    partial_warnings: list[str] = Field(default_factory=list)
    perp: PerpLegSummary | None = None
    summary: ParityArbSummary
    opportunities: list[ParityArbCandidate]
    risk_disclaimer: str = (
        "基差年化已扣期权开仓费与永续开平双边费，未含到期行权费（实值触发另计）；"
        "资金费率为当前单期外推参考且浮动不锁定，USD≈USDT 按 1:1 近似。"
    )


class CalendarArbParams(BaseModel):
    """日历倒挂机会扫描筛选参数。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    exchange: str = "binance"
    underlying: str = "BTC"
    side: Side | None = None
    near_min_dte_days: float = Field(default=2, ge=0)
    near_max_dte_days: float = Field(default=21, gt=0)
    far_min_dte_days: float = Field(default=14, gt=0)
    far_max_dte_days: float = Field(default=90, gt=0)
    min_dte_gap_days: float = Field(default=7, gt=0)
    max_moneyness_pct: Amount = Field(default=D(15), gt=0, le=50)
    max_spread_pct: Amount = Field(default=D(12), le=100)
    min_iv_spread_pts: float = Field(default=0.03, ge=-1, le=5)
    fee_rate: Amount | None = Field(default=None, le=1)
    fee_cap_ratio: Amount | None = Field(default=None, le=1)
    force: bool = False

    @model_validator(mode="after")
    def validate_ranges(self) -> Self:
        if self.near_min_dte_days > self.near_max_dte_days:
            raise ValueError("近月期限下限不能大于上限")
        if self.far_min_dte_days > self.far_max_dte_days:
            raise ValueError("远月期限下限不能大于上限")
        if self.far_max_dte_days - self.near_min_dte_days < self.min_dte_gap_days:
            raise ValueError("远月期限上限与近月期限下限之差不能小于最小期限间隔")
        return self


class CalendarArbCandidate(BaseModel):
    """日历倒挂单条套利候选与近月到期情景估值。"""

    model_config = ConfigDict(allow_inf_nan=False)

    exchange: str
    settlement_type: SettlementType
    quote_currency: str
    side: Side
    strike: Number
    moneyness_pct: Number
    unit: Number
    near_symbol: str
    far_symbol: str
    near_expiry_date: str
    far_expiry_date: str
    near_expiry_ms: int
    far_expiry_ms: int
    near_dte_days: float
    far_dte_days: float
    dte_gap_days: float
    near_bid_usd: Number
    far_ask_usd: Number
    near_native_bid: Number | None = None
    far_native_ask: Number | None = None
    near_open_fee_usd: Number
    far_open_fee_usd: Number
    net_debit_per_contract_usd: Number
    native_net_debit_per_contract: Number | None = None
    entry_credit: bool
    near_bid_iv: float | None = None
    far_ask_iv: float | None = None
    far_mark_iv: float | None = None
    iv_spread_pts: float | None = None
    base_far_iv_used: float | None = None
    scenario_pnl_at_k_base_usd: Number | None = None
    scenario_pnl_at_k_iv_down_5_usd: Number | None = None
    scenario_pnl_at_k_iv_down_10_usd: Number | None = None
    base_roi_pct: Number | None = None
    breakeven_low_usd: Number | None = None
    breakeven_high_usd: Number | None = None
    profit_zone_width_pct: Number | None = None
    breakeven_status: str
    net_theta: float | None = None
    net_vega: float | None = None
    net_delta: float | None = None
    near_spread_pct: Number | None = None
    far_spread_pct: Number | None = None
    score: float = 0
    risk_notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_entry_credit_consistency(self) -> Self:
        expected_credit = self.net_debit_per_contract_usd <= D(0)
        if self.entry_credit != expected_credit:
            raise ValueError("entry_credit 必须与 net_debit_per_contract_usd <= 0 保持一致")
        return self


class CalendarArbSummary(BaseModel):
    """日历倒挂扫描汇总指标与行情新鲜度状态。"""

    model_config = ConfigDict(allow_inf_nan=False)

    evaluated_pairs: int = 0
    entry_credit_count: int = 0
    positive_iv_spread_count: int = 0
    max_iv_spread_pts: float | None = None
    as_of_ms: int | None = None
    freshness_ok: bool = False
    freshness_reason: str | None = None


class CalendarArbResponse(BaseModel):
    """日历倒挂扫描接口响应。"""

    model_config = ConfigDict(allow_inf_nan=False)

    exchange: str
    underlying: str
    as_of_ms: int
    index_price: Number
    stale: bool = False
    partial_warnings: list[str] = Field(default_factory=list)
    summary: CalendarArbSummary
    opportunities: list[CalendarArbCandidate]
    risk_disclaimer: str = (
        "开仓收款（entry_credit）不等于无风险套利：不同到期远期基差差异下近月到期交割仍可能亏损；"
        "情景盈亏基于近月到期日远月 BS 理论估值且未扣退出/交割费，事件结束后远月 IV 可能同步回落。"
    )
