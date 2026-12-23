"""已开持仓爆仓风险监控与分级提醒数据模型（零 SQLite Schema 迁移，配置存 app_settings）。"""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

LIQ_RISK_CONFIG_SETTINGS_KEY = "liq_risk_monitor_config_v1"

LiqRiskSeverity = Literal["safe", "warn", "danger", "critical", "unknown"]
LiqAccountStatus = Literal[
    "ok",
    "auth_error",
    "unsupported_account_mode",
    "unit_mismatch",
    "rate_limited",
    "error",
]
LiqExposureDirection = Literal[
    "balanced_or_short",
    "net_long",
    "critical_boundary",
    "breached",
    "empty",
]


class LiqRiskMonitorConfig(BaseModel):
    """爆仓风控监控与告警阈值配置（D1/D2 默认值已冻结，可通过 app_settings 覆盖）。"""

    enabled: bool = True
    muted_until: datetime | None = None
    # D2 锁定：未配只读 Key 的理论估模式默认仅 Web 展示标黄/标红，不主动推后台告警
    theoretical_push_enabled: bool = False

    # D1 锁定：GC / 整户 MMR 占用率（maintenance_margin / equity * 100%，越小越安全）
    mmr_p1_pct: float = Field(default=45.0, ge=5.0, le=95.0)
    mmr_p0_pct: float = Field(default=70.0, ge=10.0, le=98.0)
    mmr_critical_pct: float = Field(default=85.0, ge=15.0, le=99.5)

    # D1 锁定：实盘单仓距强平百分比（越小越危险）
    liq_dist_p1_pct: float = Field(default=15.0, ge=2.0, le=80.0)
    liq_dist_p0_pct: float = Field(default=8.0, ge=1.0, le=60.0)
    liq_dist_critical_pct: float = Field(default=4.0, ge=0.5, le=40.0)

    # D1 锁定：GC 情景 A 抗涨 / 抗跌幅度（越小越危险）
    gc_scenario_a_p1_pct: float = Field(default=80.0, ge=5.0, le=500.0)
    gc_scenario_a_p0_pct: float = Field(default=35.0, ge=2.0, le=300.0)
    gc_scenario_a_critical_pct: float = Field(default=15.0, ge=1.0, le=200.0)

    # D1 锁定：GC 情景 B 整户抗价差扩大百分比（越小越危险）
    gc_spread_p1_pct: float = Field(default=15.0, ge=1.0, le=100.0)
    gc_spread_p0_pct: float = Field(default=8.0, ge=0.5, le=80.0)

    @model_validator(mode="after")
    def _validate_monotonic_thresholds(self) -> "LiqRiskMonitorConfig":
        if not (self.mmr_p1_pct < self.mmr_p0_pct < self.mmr_critical_pct):
            raise ValueError("MMR 阈值必须严格满足 P1 < P0 < 极危直通")
        if not (self.liq_dist_critical_pct < self.liq_dist_p0_pct < self.liq_dist_p1_pct):
            raise ValueError("单仓距强平阈值必须严格满足 极危 < P0 < P1")
        if not (self.gc_scenario_a_critical_pct < self.gc_scenario_a_p0_pct < self.gc_scenario_a_p1_pct):
            raise ValueError("GC 情景 A 抗涨/抗跌阈值必须严格满足 极危 < P0 < P1")
        if not (self.gc_spread_p0_pct < self.gc_spread_p1_pct):
            raise ValueError("GC 情景 B 抗扩阈值必须严格满足 P0 < P1")
        return self


class LiqRiskConfigUpdateRequest(BaseModel):
    """PUT /api/liq-risk/config 请求体。"""

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    # 0=取消静音, >0=从当前起静音 N 小时（如 2 / 24）
    mute_hours: float | None = Field(default=None, ge=0.0, le=168.0)
    theoretical_push_enabled: bool | None = None
    mmr_p1_pct: float | None = Field(default=None, ge=5.0, le=95.0)
    mmr_p0_pct: float | None = Field(default=None, ge=10.0, le=98.0)
    mmr_critical_pct: float | None = Field(default=None, ge=15.0, le=99.5)
    liq_dist_p1_pct: float | None = Field(default=None, ge=2.0, le=80.0)
    liq_dist_p0_pct: float | None = Field(default=None, ge=1.0, le=60.0)
    liq_dist_critical_pct: float | None = Field(default=None, ge=0.5, le=40.0)
    gc_scenario_a_p1_pct: float | None = Field(default=None, ge=5.0, le=500.0)
    gc_scenario_a_p0_pct: float | None = Field(default=None, ge=2.0, le=300.0)
    gc_scenario_a_critical_pct: float | None = Field(default=None, ge=1.0, le=200.0)
    gc_spread_p1_pct: float | None = Field(default=None, ge=1.0, le=100.0)
    gc_spread_p0_pct: float | None = Field(default=None, ge=0.5, le=80.0)


class LiqStressView(BaseModel):
    cross_equity_usd: float
    cross_mm_usd: float
    isolated_reserve_usd: float
    long_notional_usd: float
    short_notional_usd: float
    non_stable_net_usd: float
    net_exposure_usd: float
    exposure_direction: LiqExposureDirection
    scenario_a_up_pct: float | None = None
    scenario_a_up_label: str = "—"
    scenario_a_down_pct: float | None = None
    scenario_b_account_spread_pct: float | None = None
    weighted_short_mmr_pct: float
    effective_one_side_notional_usd: float
    has_unpriced_non_stable: bool = False
    has_liabilities: bool = False
    caveat_note: str


class AccountMarginView(BaseModel):
    connection_id: str
    exchange: str
    account_label: str
    dex: str | None = None
    account_mode: str = ""
    equity_usd: float | None = None
    cross_equity_usd: float | None = None
    maintenance_margin_usd: float | None = None
    cross_mm_usd: float | None = None
    mmr_usage_pct: float | None = None
    isolated_reserve_usd: float = 0.0
    non_stable_net_usd: float = 0.0
    has_unpriced_non_stable: bool = False
    has_liabilities: bool = False
    status: LiqAccountStatus = "ok"
    stale: bool = False
    age_seconds: float | None = None
    error_message: str = ""
    position_count: int = 0
    risk_level: LiqRiskSeverity = "unknown"
    stress: LiqStressView | None = None
    fetched_at: datetime | None = None


class VenuePositionRiskView(BaseModel):
    connection_id: str
    exchange: str
    sub_exchange: str
    account_label: str = ""
    raw_symbol: str
    canonical_base: str
    multiplier: float = 1.0
    dex: str | None = None
    side: Literal["long", "short"]
    margin_mode: Literal["cross", "isolated"]
    qty: float
    entry_price: float | None = None
    mark_price: float | None = None
    notional_usd: float | None = None
    unrealized_pnl_usd: float | None = None
    leverage: float | None = None
    liq_price: float | None = None
    liq_dist_pct: float | None = None
    position_mm_usd: float | None = None
    position_mmr_pct: float | None = None
    account_mmr_pct: float | None = None
    risk_level: LiqRiskSeverity = "unknown"
    stale: bool = False


class SpotExitLimitRiskView(BaseModel):
    key: str
    exchange: str
    raw_symbol: str
    canonical_base: str
    close_side: Literal["sell", "buy"] = "sell"
    source_kind: Literal["astro_card", "account_balance", "both"] = "astro_card"
    related_label: str = ""
    holding_usd: float | None = None
    reference_price: float | None = None
    limit_price: float | None = None
    headroom_pct: float | None = None
    compliant_depth_usdt: float | None = None
    min_required_depth_usdt: float | None = None
    risk_level: LiqRiskSeverity = "safe"
    reason: str = ""
    updated_at: datetime | None = None


class LiqRiskSummaryView(BaseModel):
    has_configured_accounts: bool = False
    account_count: int = 0
    total_positions: int = 0
    stale_count: int = 0
    spot_exit_risk_count: int = 0
    highest_level: LiqRiskSeverity = "safe"
    gc_account: AccountMarginView | None = None
    worst_other_account: AccountMarginView | None = None
    worst_position: VenuePositionRiskView | None = None


class LiqRiskOverviewResponse(BaseModel):
    enabled: bool
    is_muted: bool
    muted_until: datetime | None = None
    config: LiqRiskMonitorConfig
    summary: LiqRiskSummaryView
    accounts: list[AccountMarginView] = Field(default_factory=list)
    risky_positions: list[VenuePositionRiskView] = Field(default_factory=list)
    spot_exit_risks: list[SpotExitLimitRiskView] = Field(default_factory=list)
    updated_at: datetime
