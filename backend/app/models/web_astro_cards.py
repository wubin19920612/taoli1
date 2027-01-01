"""Web / Desktop Astro 卡片观看、修改与控制面严格数据模型。"""
from __future__ import annotations

from datetime import datetime
from math import isfinite
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from app.models.position_guardian import WebAstroGuardianBadge

CardToggleField = Literal["status", "disableOpen", "disableClose"]
CardRiskLevel = Literal["L0", "L1", "L2", "L3"]
CardState = Literal["running", "open_disabled", "close_disabled", "paused"]
PremiumSource = Literal["native", "mark_index_calc", "spot_zero", "missing"]
LiqLevel = Literal["safe", "warn", "danger", "breached", "unknown"]
LiqLegSource = Literal["live", "live_cross_shared", "theoretical", "spot_exempt", "missing"]
AdlLevel = Literal["LOW", "MEDIUM", "HIGH", "BLOCKED", "UNKNOWN"]
RationalityBasis = Literal["open_entry", "holding_close"]
FundingRegime = Literal["TAILWIND", "TURNING_TAILWIND", "TURNING_HEADWIND", "HEADWIND", "NEUTRAL"]
IndexDivergenceDir = Literal["none", "positive", "negative", "spot_basis"]
RationalityVerdictCode = Literal[
    "DOUBLE_POSITIVE",
    "TAILWIND",
    "NEUTRAL_SAFE",
    "BUFFER_AMPLE",
    "BUFFER_MODERATE",
    "BUFFER_THIN",
    "BREAKEVEN_FIRST_SETTLE",
    "NEGATIVE_NET_SPREAD",
    "TARGET_CLOSE_REACHED",
    "UNAVAILABLE",
]
RationalityVerdictTone = Literal["green", "blue", "orange", "red", "default"]
OpStatus = Literal[
    "submitting",
    "confirmed",
    "confirmed_by_recheck",
    "failed",
    "unknown",
    "not_applied",
    "diverged",
]
OpKind = Literal["control", "params", "switch", "reconcile", "delete", "safe_close"]
OpSource = Literal["web", "web_l0", "mobile_kill"]
ConditionInput = float | Literal["Infinity", "-Infinity"]
GateSeverity = Literal["ok", "warning", "blocked", "unknown"]
GateLayer2State = Literal[
    "ok",
    "unconfigured",
    "auth_error",
    "ambiguous_account",
    "misconfigured",
    "error",
]
GateLookupStatus = Literal["matched", "unmatched", "unsupported_venue", "not_applicable", "error"]


class WebAstroCardGateIssue(BaseModel):
    """单条已建 Astro 卡片门禁或 CrossEx 实盘体检异常项。"""

    code: str
    severity: Literal["warning", "blocked"]
    layer: Literal["L1_EXCHANGE", "L1_CROSSEX", "L2_CROSSEX_LIVE"]
    scope: Literal["open", "close", "holding", "account"]
    leg: Literal["A", "B", "ACCOUNT"]
    title: str
    detail: str
    action_hint: str = ""


class WebAstroCardLegGate(BaseModel):
    """单腿门禁与 Gate CrossEx 实盘只读体检明细。"""

    leg: Literal["A", "B"]
    exchange: str = ""
    route_exchange: str = ""
    market_type: str = "future"
    raw_symbol: str | None = None
    is_gc: bool = False
    open_side: Literal["buy", "sell"] = "buy"
    open_state: GateSeverity = "unknown"
    open_reason_code: str = ""
    open_title: str = ""
    open_headroom_pct: float | None = None
    open_limit_price: float | None = None
    close_side: Literal["buy", "sell"] = "sell"
    close_state: GateSeverity = "unknown"
    close_reason_code: str = ""
    close_headroom_pct: float | None = None
    close_limit_price: float | None = None
    oi_ratio_pct: float | None = None
    native_max_leverage: int | None = None
    gc_lookup_status: GateLookupStatus = "not_applicable"
    gc_symbol: str | None = None
    gc_state: str | None = None
    gc_support_cross: bool | None = None
    gc_delist_time_ms: int | None = None
    gc_default_leverage: int | None = None
    gc_tier1_leverage_max: int | None = None
    gc_effective_tier: int | None = None
    gc_effective_leverage_max: int | None = None
    gc_effective_mmr_pct: float | None = None
    gc_max_risk_limit_usdt: float | None = None
    gc_target_notional_usdt: float | None = None
    gc_account_leverage: int | None = None
    gc_account_leverage_source: Literal["explicit", "default", "position", "unknown"] = "unknown"
    gc_margin_mode: str | None = None
    gc_position_qty: float | None = None
    gc_position_notional_usdt: float | None = None
    gc_position_liq_price: float | None = None
    issues: list[WebAstroCardGateIssue] = Field(default_factory=list)


class WebAstroCardOpenGate(BaseModel):
    """单张 Astro 卡片门禁与 CrossEx 实盘只读体检汇总。"""

    overall_state: GateSeverity = "unknown"
    open_blocked: bool = False
    close_blocked: bool = False
    wants_auto_open: bool = False
    summary: str = ""
    action_hint: str = ""
    checked_at: datetime | None = None
    leg_a: WebAstroCardLegGate | None = None
    leg_b: WebAstroCardLegGate | None = None
    issues: list[WebAstroCardGateIssue] = Field(default_factory=list)


class WebAstroCrossExAccountHealth(BaseModel):
    """Gate CrossEx 实盘账户体检摘要（只读 GET /crossex/accounts + /crossex/positions）。"""

    account_mode: str | None = None
    position_mode: str | None = None
    margin_balance_usdt: float | None = None
    maintenance_margin_usdt: float | None = None
    maintenance_margin_rate: float | None = None
    available_margin_usdt: float | None = None
    active_positions_count: int = 0
    checked_at: datetime | None = None


class WebAstroGateMonitorStatus(BaseModel):
    """Astro 卡片门禁巡检与第二层 Gate CrossEx 实盘只读体检运行态摘要（零密钥泄漏）。"""

    enabled: bool = True
    last_checked_at: datetime | None = None
    poll_seconds: float = 20.0
    layer2_configured: bool = False
    layer2_source: Literal["env", "account_connection", "none"] = "none"
    layer2_state: GateLayer2State = "unconfigured"
    layer2_message: str = ""
    layer2_account_label: str = ""
    layer2_credential_hint: str = ""
    total_cards: int = 0
    blocked_cards: int = 0
    warning_cards: int = 0
    ok_cards: int = 0
    gc_cards: int = 0
    crossex_account: WebAstroCrossExAccountHealth | None = None
    account_issues: list[WebAstroCardGateIssue] = Field(default_factory=list)


class WebAstroGateHealthCardItem(BaseModel):
    """实盘只读体检汇总接口中的单卡条目。"""

    card_id: str | None = None
    snapshot_key: str
    name: str
    type: str
    buy_ex: str
    sell_ex: str
    state: CardState
    holding: bool
    wants_auto_open: bool
    leverage: int | None = None
    max_trade_usdt: float | None = None
    open_gate: WebAstroCardOpenGate


class WebAstroGateHealthResponse(BaseModel):
    """实盘只读体检响应（GET /api/astro/cards/gate-health 与 POST /api/astro/cards/gate-refresh）。"""

    fetched_at_ms: int
    refreshed: bool = False
    monitor_status: WebAstroGateMonitorStatus
    cards: list[WebAstroGateHealthCardItem] = Field(default_factory=list)


class WebAstroCardRiskMetrics(BaseModel):
    """强平缓冲（优先实盘真相源，未配 Key 回退逐仓理论估算）与市场级 ADL 启发式代理。"""

    is_estimate: bool = True
    data_source: Literal["live", "theoretical"] = "theoretical"
    mmr_assumption_pct: float = 1.0
    liq_px_a: float | None = None
    liq_px_b: float | None = None
    liq_dist_pct_a: float | None = None
    liq_dist_pct_b: float | None = None
    liq_source_a: LiqLegSource = "missing"
    liq_source_b: LiqLegSource = "missing"
    margin_mode_a: str | None = None
    margin_mode_b: str | None = None
    live_mmr_pct_a: float | None = None
    live_mmr_pct_b: float | None = None
    account_mmr_pct_a: float | None = None
    account_mmr_pct_b: float | None = None
    account_label_a: str | None = None
    account_label_b: str | None = None
    account_stale_a: bool = False
    account_stale_b: bool = False
    gc_stress_up_pct: float | None = None
    gc_stress_up_label: str | None = None
    gc_stress_down_pct: float | None = None
    gc_stress_account_spread_pct: float | None = None
    gc_stress_card_spread_pct: float | None = None
    theoretical_price_inflation_warn: bool = False
    theoretical_guide_note: str | None = None
    est_margin_usage_pct_a: float | None = None
    est_margin_usage_pct_b: float | None = None
    worst_liq_dist_pct: float | None = None
    liq_level: LiqLevel = "unknown"
    liq_note: str = (
        "按单腿逐仓理论估算（假设 MMR≈1%，不含资金费累计与阶梯 MMR）；"
        "全仓或 gc-* 跨所账户受同账户其他仓位盈亏共享影响，真实强平价可能更高或更低，请以交易所实盘为准。"
    )
    adl_proxy_scope: Literal["market"] = "market"
    adl_proxy_score: float | None = None
    adl_proxy_level: AdlLevel = "UNKNOWN"
    adl_proxy_drivers: list[str] = Field(default_factory=list)
    adl_proxy_note: str = "市场级被减仓风险启发式（代入卡面杠杆），非交易所账户实际 ADL 队列档位。"
    spot_exit_limit_severity: Literal["warn", "danger", "critical"] | None = None
    spot_exit_limit_brief: str | None = None


class WebAstroSpreadRationality(BaseModel):
    """Web / Desktop Astro 卡片系统化费率推算与价差合理性账本（与 SpreadRationalityReport 同构）。"""

    status: Literal["ok", "unavailable"]
    basis: RationalityBasis
    funding_regime: FundingRegime
    projected_funding_rate_a: float | None = None
    projected_funding_rate_b: float | None = None
    steady_funding_rate_a: float | None = None
    steady_funding_rate_b: float | None = None
    projected_net_hourly_pct: float | None = None
    steady_net_hourly_pct: float | None = None
    funding_drift_warning: bool = False
    next_settlement_net_cf_pct: float | None = None
    next_settlement_minutes: float | None = None
    open_spread_pct: float | None = None
    close_spread_pct: float | None = None
    target_close_pct: float | None = None
    book_width_pct: float = 0.0
    round_trip_fee_pct: float = 0.0
    net_tradable_spread_pct: float | None = None
    holding_unrealized_loss: bool = False
    locked_open_net_spread_pct: float | None = None
    index_diff_pct: float | None = None
    index_divergence_dir: IndexDivergenceDir = "none"
    pure_contract_net_spread_pct: float | None = None
    runway_hours: float | None = None
    runway_capped: bool = False
    runway_settlements: int | None = None
    runway_pure_hours: float | None = None
    runway_pure_capped: bool = False
    includes_interval_switch: bool = False
    interval_switch_note: str = ""
    verdict_code: RationalityVerdictCode = "UNAVAILABLE"
    verdict_label: str = ""
    verdict_tone: RationalityVerdictTone = "default"


IntervalTransitionPhase = Literal[
    "STABLE",
    "ESCALATING",
    "JUST_ESCALATED",
    "CAP_EXPANDED",
    "REVERTING",
    "JUST_REVERTED",
    "STUCK_1H_LAG_BN",
]
IntervalTransitionBadgeTone = Literal["default", "blue", "green", "orange", "red", "purple"]


class WebAstroIntervalTransition(BaseModel):
    """单腿资费周期切换进度轻量视图（与一屏研判同源，STABLE 时省略为 None）。"""

    phase: IntervalTransitionPhase = "STABLE"
    urgency: str = "none"
    rule_family: str = "default_stable"
    current_interval_hours: int | None = None
    target_interval_hours: int | None = None
    settled_streak: int | None = None
    required_streak: int | None = None
    current_bar_qualifies: bool | None = None
    window_qualified_hours: float | None = None
    window_required_hours: float | None = None
    earliest_switch_cst: str | None = None
    earliest_switch_at_ms: int | None = None
    switch_overdue: bool = False
    anchor_exchange: str | None = None
    history_ready: bool = False
    badge_text: str = ""
    badge_tone: IntervalTransitionBadgeTone = "default"
    detail_text: str = ""


class AstroStepTier(BaseModel):
    """Astro 梯度开清（stepOpen / stepClose）单档只读投影。"""

    position_raw: str = ""
    pct: float | None = None
    limit_usdt: float
    is_active: bool = False


class WebAstroCard(BaseModel):
    """Web / Desktop Astro 卡片完整投影模型。"""

    id: str | None = None
    name: str = ""
    type: str = "FF"
    buy_ex: str = ""
    sell_ex: str = ""
    venue_a: str = ""
    venue_b: str = ""
    route_variant: Literal["gc", "native"] = "native"
    symbol_a: str | None = None
    symbol_b: str | None = None
    raw_symbol_a: str | None = None
    raw_symbol_b: str | None = None
    dex_a: str | None = None
    dex_b: str | None = None

    # 开关与状态
    status: bool = False
    disable_open: bool = False
    disable_close: bool = False
    state: CardState = "paused"
    holding: bool = False
    leg_imbalance: bool = False

    # 开清条件与原始编码（含比值换算元数据）
    open_condition_pct: float | None = None
    close_condition_pct: float | None = None
    open_auto: bool = False
    close_auto: bool = False
    raw_open_position: str | None = None
    raw_close_position: str | None = None
    ratio_mode: bool = False
    regression_value: str | None = None
    rate_multiply: str | None = None
    effective_ratio_scale: str | None = None
    has_step_open: bool = False
    has_step_close: bool = False
    step_open_tiers: list[AstroStepTier] = Field(default_factory=list)
    step_close_tiers: list[AstroStepTier] = Field(default_factory=list)
    step_open_limit_usdt: float | None = None
    step_open_capped: bool = False

    # 实开实清与触发距离
    open_spread_now: float | None = None
    close_spread_now: float | None = None
    gap_to_open: float | None = None
    gap_to_close: float | None = None

    # 仓位、均价、双腿成本与现价名义、占用率
    qty_a: float = 0.0
    qty_b: float = 0.0
    avg_open_a: float | None = None
    avg_open_b: float | None = None
    mark_price_a: float | None = None
    mark_price_b: float | None = None
    leg_a_notional: float | None = None
    leg_b_notional: float | None = None
    leg_a_mark_notional: float | None = None
    leg_b_mark_notional: float | None = None
    notional_usdt: float = 0.0
    utilization_pct: float | None = None

    # 额度与杠杆（Web 权威语义：maxTradeUSDT=总仓位上限, min/maxNotional=单笔下单范围）
    max_trade_usdt: float | None = None
    min_notional: float | None = None
    max_notional: float | None = None
    leverage: int | None = None

    # 盈亏
    unrealized_usdt: float | None = None
    astro_profit: float | None = None
    realized_profit: float | None = None

    # 溢价指数（premium_pct_a/b 直接输出去噪有效值，raw 仅在该腿降噪生效时非 None）
    premium_pct_a: float | None = None
    premium_pct_b: float | None = None
    premium_raw_pct_a: float | None = None
    premium_raw_pct_b: float | None = None
    premium_source_a: PremiumSource = "missing"
    premium_source_b: PremiumSource = "missing"

    # 实时费率与倒计时
    funding_rate_a: float | None = None
    funding_rate_b: float | None = None
    funding_diff_pct: float | None = None
    funding_interval_h_a: int | None = None
    funding_interval_h_b: int | None = None
    funding_cap_pct_a: float | None = None
    funding_floor_pct_a: float | None = None
    funding_cap_pct_b: float | None = None
    funding_floor_pct_b: float | None = None
    net_funding_hourly_pct: float | None = None
    next_funding_at_a: datetime | None = None
    next_funding_at_b: datetime | None = None
    next_settlement_in_s: int | None = None
    interval_transition_a: WebAstroIntervalTransition | None = None
    interval_transition_b: WebAstroIntervalTransition | None = None
    rationality: WebAstroSpreadRationality | None = None

    # 风险与并发状态
    risk: WebAstroCardRiskMetrics = Field(default_factory=WebAstroCardRiskMetrics)
    open_gate: WebAstroCardOpenGate | None = None
    config_fingerprint: str = ""
    has_unresolved_op: bool = False
    unresolved_op_id: str | None = None
    delete_eligible: bool = False
    delete_block_reason: str = ""
    guardian: WebAstroGuardianBadge | None = None

    # 数据质量
    upstream_order: int | None = None
    created_at_ms: int | None = None
    last_touched_at_ms: int | None = None
    last_touch_kind: Literal["created", "draft_updated", "params", "control", "safe_close", "seen"] | None = None
    sort_created_key_ms: int | None = None
    snapshot_age_s: float | None = None
    cache_age_ms: int | None = None
    stale: bool = False
    metric_error: str = ""
    missing_fields: list[str] = Field(default_factory=list)


class WebAstroSwitchStatus(BaseModel):
    effective: bool
    env_enabled: bool
    runtime_enabled: bool
    dry_run_only: bool
    single_worker_ok: bool
    allow_enable_live: bool
    allow_delete_card: bool = False
    delete_effective: bool = False
    allow_safe_close: bool = True
    safe_close_effective: bool = False
    safe_close_max_buffer_pct: float = 3.0
    confirm_delete: bool = True
    confirm_toggle: bool = True
    max_leverage: int
    large_cap_usdt: float
    est_mmr_pct: float
    changed_at: float | None = None
    changed_by: str = ""
    write_generation: int = 0
    reason: str = ""


class WebAstroCardsListResponse(BaseModel):
    cards: list[WebAstroCard]
    total_count: int
    filtered_count: int
    fetched_at_ms: int
    cache_age_ms: int | None = None
    switch: WebAstroSwitchStatus
    unknown_card_ids: list[str] = Field(default_factory=list)
    gate_monitor_status: WebAstroGateMonitorStatus | None = None


class WebAstroCardDetailResponse(BaseModel):
    card: WebAstroCard
    fetched_at_ms: int
    fresh: bool = False
    switch: WebAstroSwitchStatus


class WebAstroCardToggleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: CardToggleField
    value: bool


class WebAstroCardParamChangesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    open_condition_pct: ConditionInput | None = None
    close_condition_pct: ConditionInput | None = None
    max_trade_usdt: float | None = None
    min_notional: float | None = None
    max_notional: float | None = None
    leverage: int | None = None

    @field_validator("open_condition_pct", "close_condition_pct", mode="before")
    @classmethod
    def _reject_bool_condition(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("条件参数不能为布尔值")
        return value

    @field_validator("max_trade_usdt", "min_notional", "max_notional", "leverage", mode="before")
    @classmethod
    def _reject_bool_number(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("数值参数不能为布尔值")
        return value


class WebAstroCardSafeCloseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slippage_buffer_pct: float | None = None

    @field_validator("slippage_buffer_pct", mode="before")
    @classmethod
    def _reject_invalid_buffer(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError("滑点保护带不能为布尔值")
        if isinstance(value, (int, float)) and not isfinite(float(value)):
            raise ValueError("滑点保护带必须是有限数值")
        return value


class WebAstroSafeClosePreviewMeta(BaseModel):
    close_spread_now: float
    target_close_pct: float
    slippage_buffer_pct: float
    recommended_buffer_pct: float
    max_buffer_pct: float
    book_width_pct: float | None = None
    worst_extra_slippage_usdt: float | None = None
    bleed_24h_usdt: float | None = None
    notional_usdt: float = 0.0
    leg_imbalance: bool = False
    spot_exit_probe_unknown: bool = False
    ratio_mode: bool = False
    raw_close_target: str = ""
    ttl_seconds: int = 45


class WebAstroDiffItem(BaseModel):
    field: str
    astro_key: str
    label: str
    before: str
    after: str
    raw_before: str | None = None
    raw_after: str | None = None
    ratio_multiplier: float | None = None
    unit: str = ""
    direction: Literal["tighten", "loosen", "neutral", "enable", "disable", "delete"] = "neutral"


class WebAstroCardPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["control", "params", "delete", "safe_close"]
    toggle: WebAstroCardToggleInput | None = None
    changes: WebAstroCardParamChangesInput | None = None
    safe_close: WebAstroCardSafeCloseInput | None = None

    @model_validator(mode="after")
    def _validate_kind_fields(self) -> "WebAstroCardPreviewRequest":
        if self.kind == "delete":
            if self.toggle is not None or self.changes is not None or self.safe_close is not None:
                raise ValueError("删除卡片预览不得携带 toggle、changes 或 safe_close 参数")
        elif self.kind == "safe_close":
            if self.toggle is not None or self.changes is not None:
                raise ValueError("一键安全平仓预览不得携带 toggle 或 changes 参数")
        elif self.kind == "control":
            if self.toggle is None or self.changes is not None or self.safe_close is not None:
                raise ValueError("开关控制预览必须携带 toggle 且不得携带 changes 或 safe_close")
        elif self.kind == "params":
            if self.changes is None or self.toggle is not None or self.safe_close is not None:
                raise ValueError("参数修改预览必须携带 changes 且不得携带 toggle 或 safe_close")
        return self


class WebAstroCardPreviewResponse(BaseModel):
    card_id: str
    card_name: str
    kind: Literal["control", "params", "delete", "safe_close"]
    changed: bool
    diff: list[WebAstroDiffItem] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    risk_level: CardRiskLevel
    risk_flag_codes: list[str] = Field(default_factory=list)
    risk_reasons: list[str] = Field(default_factory=list)
    summary_bullets: list[str] = Field(default_factory=list)
    immediate_exec_warning: str | None = None
    cooldown_seconds: int = 0
    requires_ack: bool = False
    requires_card_name: bool = False
    requires_immediate_exec_ack: bool = False
    allow_enable_live_blocked: bool = False
    allow_delete_card_blocked: bool = False
    allow_safe_close_blocked: bool = False
    is_l0_brake: bool = False
    preview_token: str | None = None
    token_issued_at_ms: int | None = None
    token_expires_at_ms: int | None = None
    safe_close_meta: WebAstroSafeClosePreviewMeta | None = None
    card: WebAstroCard


class WebAstroCardCommitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["control", "params", "delete", "safe_close"]
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    preview_token: str | None = Field(default=None, max_length=2048)
    toggle: WebAstroCardToggleInput | None = None
    expected_value: bool | None = None
    changes: WebAstroCardParamChangesInput | None = None
    safe_close: WebAstroCardSafeCloseInput | None = None
    confirm_card_name: str | None = Field(default=None, max_length=160)
    confirm_ack: bool = False
    immediate_exec_ack: bool = False

    @model_validator(mode="after")
    def _validate_kind_fields(self) -> "WebAstroCardCommitRequest":
        if self.kind == "delete":
            if (
                self.toggle is not None
                or self.changes is not None
                or self.expected_value is not None
                or self.safe_close is not None
            ):
                raise ValueError("删除卡片提交不得携带 toggle、changes、safe_close 或 expected_value")
            if not isinstance(self.preview_token, str) or not self.preview_token.strip():
                raise ValueError("删除卡片提交必须携带 preview_token")
        elif self.kind == "safe_close":
            if self.toggle is not None or self.changes is not None or self.expected_value is not None:
                raise ValueError("一键安全平仓提交不得携带 toggle、changes 或 expected_value")
            if not isinstance(self.preview_token, str) or not self.preview_token.strip():
                raise ValueError("一键安全平仓提交必须携带 preview_token")
        elif self.kind == "control":
            if self.toggle is None or self.changes is not None or self.safe_close is not None:
                raise ValueError("开关控制提交必须携带 toggle 且不得携带 changes 或 safe_close")
        elif self.kind == "params":
            if (
                self.changes is None
                or self.toggle is not None
                or self.expected_value is not None
                or self.safe_close is not None
            ):
                raise ValueError("参数修改提交必须携带 changes 且不得携带 toggle、safe_close 或 expected_value")
            if not isinstance(self.preview_token, str) or not self.preview_token.strip():
                raise ValueError("参数修改提交必须携带 preview_token")
        return self


class WebAstroCardCommitResponse(BaseModel):
    ok: bool = True
    replayed: bool = False
    op_id: str
    status: OpStatus
    warning: str | None = None
    card: WebAstroCard | None = None
    deleted: bool = False
    deleted_card_id: str | None = None


class WebAstroCardOpRecord(BaseModel):
    id: str
    idempotency_key: str
    created_at_ms: int
    updated_at_ms: int
    source: OpSource
    session_hash_prefix: str
    client_ip: str
    browser_label: str
    card_id: str
    card_name: str
    pair_type: str
    kind: OpKind
    risk_level: str
    risk_flag_codes: list[str] = Field(default_factory=list)
    holding_at_write: bool
    diff: list[dict] = Field(default_factory=list)
    before_fp: str
    after_fp: str
    status: OpStatus
    error_code: str = ""
    message: str = ""


class WebAstroCardOpsResponse(BaseModel):
    ops: list[WebAstroCardOpRecord]
    total_returned: int


class WebAstroCardReconcileResponse(BaseModel):
    op_id: str
    card_id: str
    status: Literal["confirmed", "not_applied", "diverged"]
    message: str
    card: WebAstroCard | None = None
    deleted: bool = False


class WebAstroSwitchUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    confirm: bool = False


class WebAstroPreferencesUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm_delete: StrictBool | None = None
    confirm_toggle: StrictBool | None = None

    @model_validator(mode="after")
    def _require_at_least_one_field(self) -> "WebAstroPreferencesUpdateRequest":
        if self.confirm_delete is None and self.confirm_toggle is None:
            raise ValueError("至少需要提供 confirm_delete 或 confirm_toggle 中的一项")
        return self


AstroTradeRoundStatus = Literal["OPEN", "CLOSED", "CLOSED_DISAPPEARED"]
AstroTradeOpenSource = Literal["LIVE_OPEN", "RECOVERED_ON_STARTUP"]
AstroTradeReconcileStatus = Literal["ESTIMATED", "PARTIAL", "SHARED_LEG", "VERIFIED"]
AstroTradeFillEventType = Literal[
    "OPEN",
    "ADD",
    "REDUCE",
    "CLOSE",
    "REBALANCE",
    "RECOVERED_OPEN",
    "CLOSE_DISAPPEARED",
]


class AstroTradeFillEventItem(BaseModel):
    event_id: str
    round_id: str
    card_id: str
    event_type: AstroTradeFillEventType
    observed_at_ms: int
    qty_a_before: float
    qty_b_before: float
    qty_a_after: float
    qty_b_after: float
    delta_a: float
    delta_b: float
    avg_open_a: float | None = None
    avg_open_b: float | None = None
    notional_after: float
    unrealized_usdt: float | None = None
    open_spread_pct: float | None = None
    close_spread_pct: float | None = None
    leg_imbalance: bool = False
    card_state: str = ""
    snapshot: dict = Field(default_factory=dict)


class AstroTradeRoundItem(BaseModel):
    round_id: str
    card_id: str
    card_name: str
    pair_type: str
    buy_ex: str
    sell_ex: str
    symbol_a: str | None = None
    symbol_b: str | None = None
    status: AstroTradeRoundStatus
    open_source: AstroTradeOpenSource
    opened_at_ms: int
    closed_at_ms: int | None = None
    close_reason: str | None = None
    duration_s: float | None = None
    fill_count: int
    add_count: int
    reduce_count: int
    open_signal_id: str | None = None
    open_snapshot_id: int | None = None
    open_signal_strategy: str | None = None
    open_signal_trigger_mode: str | None = None
    open_avg_a: float | None = None
    open_avg_b: float | None = None
    peak_notional_usdt: float
    last_qty_a: float
    last_qty_b: float
    last_avg_open_a: float | None = None
    last_avg_open_b: float | None = None
    last_notional_usdt: float
    last_unrealized_usdt: float | None = None
    max_unrealized_usdt: float | None = None
    min_unrealized_usdt: float | None = None
    open_spread_pct: float | None = None
    close_spread_pct: float | None = None
    close_realized_profit: float | None = None
    est_pnl_usdt: float | None = None
    est_spread_capture_pct: float | None = None
    reconcile_status: AstroTradeReconcileStatus = "ESTIMATED"
    reconciled_at_ms: int | None = None
    reconcile_error: str | None = None
    actual_open_avg_a: float | None = None
    actual_open_avg_b: float | None = None
    actual_close_avg_a: float | None = None
    actual_close_avg_b: float | None = None
    actual_open_spread_pct: float | None = None
    actual_close_spread_pct: float | None = None
    actual_spread_capture_pct: float | None = None
    actual_trade_pnl_usdt: float | None = None
    actual_funding_usdt: float | None = None
    actual_fee_usdt: float | None = None
    actual_net_pnl_usdt: float | None = None
    actual_trade_count: int | None = None
    actual_funding_count: int | None = None
    reconcile_meta: dict = Field(default_factory=dict)
    open_snapshot: dict = Field(default_factory=dict)
    close_snapshot: dict | None = None
    updated_at_ms: int
    events: list[AstroTradeFillEventItem] = Field(default_factory=list)


class AstroTradeJournalSummary(BaseModel):
    key_configured: bool = False
    verified_count: int = 0
    shared_count: int = 0
    partial_count: int = 0
    estimated_count: int = 0
    backfill_count: int = 0
    verified_net_pnl_usdt: float = 0.0
    verified_trade_pnl_usdt: float = 0.0
    verified_funding_usdt: float = 0.0
    verified_fee_usdt: float = 0.0
    open_settled_net_pnl_usdt: float = 0.0
    total_est_pnl_usdt: float = 0.0
    combined_pnl_usdt: float = 0.0
    last_reconciled_at_ms: int | None = None


class AstroTradeJournalResponse(BaseModel):
    total: int
    open_count: int
    closed_count: int
    disappeared_count: int
    summary: AstroTradeJournalSummary | None = None
    items: list[AstroTradeRoundItem] = Field(default_factory=list)


class AstroTradeJournalReconcileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    round_id: str | None = Field(default=None, max_length=64)
    mode: Literal["unreconciled", "all", "open"] = "unreconciled"
    force: bool = False


class AstroTradeJournalReconcileResponse(BaseModel):
    ok: bool
    key_configured: bool
    account_label: str = ""
    status: str = "ok"
    message: str = ""
    checked_count: int = 0
    verified_count: int = 0
    shared_count: int = 0
    partial_count: int = 0
    estimated_count: int = 0
    failed_count: int = 0
    updated_round_ids: list[str] = Field(default_factory=list)
    errors: list[dict] = Field(default_factory=list)


class AstroTradeJournalBackfillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    days: int = Field(default=90, ge=1, le=180)


class AstroTradeJournalBackfillResponse(BaseModel):
    ok: bool
    key_configured: bool
    account_label: str = ""
    status: str = "ok"
    message: str = ""
    effective_days: int = 90
    scanned_count: int = 0
    excluded_live_overlap_count: int = 0
    matched_pairs_count: int = 0
    inserted_count: int = 0
    already_existed_count: int = 0
    unmatched_count: int = 0


class AstroJournalAnalyticsTradeExtreme(BaseModel):
    round_id: str
    card_name: str
    net_pnl_usdt: float


class AstroJournalAnalyticsCounts(BaseModel):
    total: int = 0
    closed_verified_count: int = 0
    closed_shared_count: int = 0
    closed_clean_count: int = 0
    open_count: int = 0
    partial_count: int = 0
    estimated_closed_count: int = 0
    backfill_count: int = 0
    live_count: int = 0


class AstroJournalAnalyticsKpi(BaseModel):
    net_pnl_usdt: float = 0.0
    trade_pnl_usdt: float = 0.0
    funding_usdt: float = 0.0
    fee_usdt: float = 0.0
    open_settled_net_pnl_usdt: float = 0.0
    open_funding_usdt: float = 0.0
    open_fee_usdt: float = 0.0
    partial_net_pnl_usdt: float = 0.0
    estimated_pnl_usdt: float = 0.0
    win_count: int = 0
    loss_count: int = 0
    flat_count: int = 0
    win_rate_pct: float = 0.0
    profit_factor: float | None = None
    profit_factor_infinite: bool = False
    avg_win_usdt: float | None = None
    avg_loss_usdt: float | None = None
    best_trade: AstroJournalAnalyticsTradeExtreme | None = None
    worst_trade: AstroJournalAnalyticsTradeExtreme | None = None
    avg_roi_pct: float | None = None
    fee_drag_pct: float | None = None
    fee_bps_on_notional: float | None = None
    median_duration_h: float | None = None
    net_pnl_per_hour_usdt: float | None = None
    avg_single_leg_notional_usdt: float | None = None
    net_yield_bps_per_leg_notional: float | None = None
    avg_spread_capture_pct: float | None = None
    max_drawdown_usdt: float = 0.0


class AstroJournalAnalyticsDailyPoint(BaseModel):
    day: str
    label: str
    count: int
    trade_pnl_usdt: float
    funding_usdt: float
    fee_usdt: float
    net_pnl_usdt: float
    cumulative_net_pnl_usdt: float


class AstroJournalAnalyticsBreakdownItem(BaseModel):
    key: str
    label: str
    count: int
    win_count: int
    win_rate_pct: float
    net_pnl_usdt: float
    trade_pnl_usdt: float
    funding_usdt: float
    fee_usdt: float
    avg_duration_h: float


class AstroJournalAnalyticsBreakdowns(BaseModel):
    by_strategy: list[AstroJournalAnalyticsBreakdownItem] = Field(default_factory=list)
    by_route: list[AstroJournalAnalyticsBreakdownItem] = Field(default_factory=list)
    by_symbol: list[AstroJournalAnalyticsBreakdownItem] = Field(default_factory=list)
    by_duration: list[AstroJournalAnalyticsBreakdownItem] = Field(default_factory=list)


class AstroJournalAnalyticsDiagnostic(BaseModel):
    key: str
    tone: Literal["success", "warning", "info"] = "info"
    title: str
    body: str


class AstroTradeJournalAnalyticsResponse(BaseModel):
    timezone: str = "Asia/Shanghai"
    filters: dict = Field(default_factory=dict)
    counts: AstroJournalAnalyticsCounts = Field(default_factory=AstroJournalAnalyticsCounts)
    kpi: AstroJournalAnalyticsKpi = Field(default_factory=AstroJournalAnalyticsKpi)
    daily_series: list[AstroJournalAnalyticsDailyPoint] = Field(default_factory=list)
    breakdowns: AstroJournalAnalyticsBreakdowns = Field(default_factory=AstroJournalAnalyticsBreakdowns)
    diagnostics: list[AstroJournalAnalyticsDiagnostic] = Field(default_factory=list)
