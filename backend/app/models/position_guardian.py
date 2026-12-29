"""持仓事件保镖（Position Guardian）Pydantic 契约模型。"""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

GuardianVerdict = Literal[
    "EXIT_NOW",
    "WATCH_REDUCE",
    "FAVORABLE_HOLD",
    "NEUTRAL_HOLD",
    "DATA_INCOMPLETE",
]
GuardianWatchRole = Literal["holding", "ambush_open"]
GuardianSeverity = Literal["red", "yellow", "green", "neutral", "incomplete"]
GuardianEvidenceSeverity = Literal["red", "yellow", "green", "info"]
GuardianHitScope = Literal[
    "LONG_LEG",
    "SHORT_LEG",
    "BOTH_LEGS",
    "ANCHOR_CONSTITUENT_VENUE",
    "EXTERNAL_INFO",
]
GuardianMatchQuality = Literal["EXACT_SYMBOL", "BASE_WITH_CONTEXT", "BASE_ONLY"]
ConstituentLegStatus = Literal[
    "ok",
    "exempt_spot",
    "exempt_hl",
    "unsupported_404",
    "missing_or_stale",
]
SourceHealthStatus = Literal["ok", "exempt", "unsupported", "stale", "missing"]
SafeCloseTrackStatus = Literal["none", "closing", "completed_hygiene", "residual_warn"]


class GuardianEvidenceItem(BaseModel):
    """单条可追溯证据链条目（零持有原始行情对象）。"""

    rule_code: str
    category: str
    severity: GuardianEvidenceSeverity
    title: str
    detail: str
    source: str
    hit_scope: GuardianHitScope | None = None
    match_quality: GuardianMatchQuality | None = None
    venue: str | None = None
    observed_at: datetime | None = None
    event_time: datetime | None = None
    url: str | None = None
    dedup_key: str | None = None
    pushable: bool = True


class GuardianLegConstituentView(BaseModel):
    """单腿指数成分权重视图（区分有效权重与显式归零来源）。"""

    leg: Literal["A", "B"]
    side: Literal["long", "short"]
    raw_exchange: str
    canonical_exchange: str
    is_gc_route: bool = False
    symbol: str = ""
    status: ConstituentLegStatus
    source_origin: str = ""
    active_weights: dict[str, float] = Field(default_factory=dict)
    zeroed_sources: list[str] = Field(default_factory=list)
    self_future_weight_pct: float = 0.0
    total_deriv_weight_pct: float = 0.0
    dominant_source: str | None = None
    observed_age_s: float | None = None


class GuardianAccountingView(BaseModel):
    """持仓价差偏离、24h 资费流血与剩余回本跑道算账明细。"""

    close_spread_now: float | None = None
    real_open_spread: float | None = None
    adverse_dev_pct: float | None = None
    target_close_pct: float | None = None
    f24_pct: float | None = None
    bleed_24h_usdt: float | None = None
    remaining_gross_usdt: float | None = None
    runway_h: float | None = None
    runway_infinite: bool = False
    notional_a_usdt: float | None = None
    notional_b_usdt: float | None = None
    notional_imbalance_pct: float | None = None
    anchor_overlap_pct: float | None = None
    book_width_pct: float | None = None
    recommended_slippage_buffer_pct: float = 0.50


class GuardianSourceHealth(BaseModel):
    """单项数据源健康度（区分 critical 阻断源与 non-critical 降级标注源）。"""

    source: str
    critical: bool
    status: SourceHealthStatus
    age_s: float | None = None
    detail: str = ""


class GuardianSafeCloseHint(BaseModel):
    """一键安全平仓前端可用性提示与平仓后卫生横幅状态。"""

    eligible: bool = False
    block_code: str = ""
    block_reason: str = ""
    recommended_buffer_pct: float = 0.50
    max_buffer_pct: float = 3.0
    active_safe_close_status: SafeCloseTrackStatus = "none"
    hygiene_message: str = ""


class WebAstroGuardianBadge(BaseModel):
    """挂在 GET /api/astro/cards 每张卡片上的轻量标量胶囊（热路径 O(1) 只读）。"""

    verdict: GuardianVerdict
    severity: GuardianSeverity
    label: str = ""
    primary_rule: str = ""
    primary_reason: str = ""
    bleed_24h_usdt: float | None = None
    f24_pct: float | None = None
    adverse_dev_pct: float | None = None
    data_degraded: bool = False
    evidence_count: int = 0
    post_close_hygiene: bool = False
    hygiene_message: str = ""
    evaluated_at_ms: int = 0
    watch_role: GuardianWatchRole = "holding"
    ambush_rule: str = ""


class WebAstroGuardianDossier(BaseModel):
    """GET /api/astro/cards/{id}/guardian 纯内存只读体检报告。"""

    card_id: str
    card_name: str
    holding: bool
    verdict: GuardianVerdict
    severity: GuardianSeverity
    action_headline: str
    action_detail: str
    primary_rule: str = ""
    primary_reason: str = ""
    data_degraded: bool = False
    degraded_reasons: list[str] = Field(default_factory=list)
    leg_a_constituents: GuardianLegConstituentView | None = None
    leg_b_constituents: GuardianLegConstituentView | None = None
    anchor_severed: bool = False
    anchor_severed_reasons: list[str] = Field(default_factory=list)
    accounting: GuardianAccountingView = Field(default_factory=GuardianAccountingView)
    evidences: list[GuardianEvidenceItem] = Field(default_factory=list)
    source_health: list[GuardianSourceHealth] = Field(default_factory=list)
    safe_close: GuardianSafeCloseHint = Field(default_factory=GuardianSafeCloseHint)
    evaluated_at_ms: int = 0
    watch_role: GuardianWatchRole = "holding"
    ambush_rule: str = ""
