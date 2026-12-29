"""#T068 结构埋伏池（A+B 双剧本 + 方向性溢价优势）Pydantic API 契约模型。"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

AmbushCrackKind = Literal["CAP_MISMATCH", "INTERVAL_ASYMMETRY", "MULTI_WAVE_VOLATILE"]
AmbushCapSource = Literal[
    "AUTHORITATIVE",
    "LAST_KNOWN",
    "HL_EMPIRICAL_SOFT_CAP",
    "PROTOCOL_CEILING",
    "MISSING",
]
AmbushLockKind = Literal["announced", "empirical"]
AmbushPremSource = Literal["native", "median_anchor", "unavailable"]
AmbushPlanStatus = Literal[
    "READY",
    "WAIT_FLAT",
    "NEUTRAL_WAIT",
    "PRICED_IN",
    "COST_TOO_HIGH",
    "REGIME_CONFLICT",
    "TOXIC",
    "MUTED_DIRECTION",
    "INVALIDATED",
]
AmbushTierLabel = Literal["T1", "T2", "T3", "A"]
AmbushCloseBasis = Literal["live", "censor_floor", "full_quantile", "plan_a"]
AmbushStage = Literal["flat", "rising", "volcano"]


class AmbushCrackView(BaseModel):
    kind: AmbushCrackKind
    sub_kind: str
    score: float
    badge_text: str


class AmbushLegView(BaseModel):
    exchange: str
    hl_dex: str | None = None
    raw_symbol: str = ""
    interval_h: int | None = None
    cap_pct: float | None = None
    cap_h_pct: float | None = None
    cap_source: AmbushCapSource = "MISSING"
    hl_soft_cap_pct: float | None = None
    premium_pct: float | None = None
    funding_h_pct: float | None = None
    phase: str = "STABLE"
    lock_kind: AmbushLockKind | None = None


class AmbushPairLegsView(BaseModel):
    x: AmbushLegView
    y: AmbushLegView


class AmbushTierView(BaseModel):
    label: AmbushTierLabel
    open_pct: float
    close_pct: float
    close_basis: AmbushCloseBasis
    hit_ratio: float | None = None
    ev_pct: float | None = None


class AmbushStepOpenTier(BaseModel):
    label: Literal["T1", "T2", "T3"]
    open_pct: float
    weight_pct: float


class AmbushStepOpenPrefill(BaseModel):
    tiers: list[AmbushStepOpenTier] = Field(default_factory=list)
    close_pct: float


class AmbushToxicView(BaseModel):
    flag: bool = False
    n: int = 0
    mean_pnl_4h_pct: float | None = None
    mean_mae_4h_pct: float | None = None
    prefill_blocked: bool = False
    alt_safe_route_hint: str | None = None


class AmbushInvalidationView(BaseModel):
    state: Literal["valid", "invalidated"] = "valid"
    reasons: list[str] = Field(default_factory=list)


class AmbushPlanView(BaseModel):
    route_key: str = ""
    buy_token: str = ""
    sell_token: str = ""
    status: AmbushPlanStatus = "NEUTRAL_WAIT"
    executable: bool = False
    prem_edge_pct: float | None = None
    rho: float | None = None
    carry_h_pct: float | None = None
    carry_gain_pct: float | None = None
    score_prem: float = 0.0
    negative_ticket: bool = False
    negative_ticket_warning: str | None = None
    tiers: list[AmbushTierView] = Field(default_factory=list)
    toxic: AmbushToxicView = Field(default_factory=AmbushToxicView)
    invalidation: AmbushInvalidationView = Field(default_factory=AmbushInvalidationView)
    draft_prefill: dict[str, Any] | None = None
    step_open_prefill: AmbushStepOpenPrefill | None = None
    block_reason: str | None = None


class AmbushVolcanoView(BaseModel):
    peak72_pct: float = 0.0
    waves_72h: int = 0
    rev_ratio: float = 0.0
    alpha: float = 0.0
    tau: float | None = None
    sparkline_96: list[float | None] = Field(default_factory=list)


class AmbushIndexView(BaseModel):
    split_pct: float | None = None
    prem_source: AmbushPremSource = "native"


class AmbushPairItem(BaseModel):
    pair_key: str
    symbol: str
    legs: AmbushPairLegsView
    cracks: list[AmbushCrackView] = Field(default_factory=list)
    volcano: AmbushVolcanoView = Field(default_factory=AmbushVolcanoView)
    index: AmbushIndexView = Field(default_factory=AmbushIndexView)
    plan_a: AmbushPlanView = Field(default_factory=AmbushPlanView)
    plan_b: AmbushPlanView = Field(default_factory=AmbushPlanView)
    score: float = 0.0
    current_spread_pct: float | None = None
    stage: AmbushStage = "flat"
    data_degraded: bool = False
    degraded_reasons: list[str] = Field(default_factory=list)
    updated_at_ms: int = 0


class AmbushBoardSummary(BaseModel):
    count: int = 0
    a_ready: int = 0
    b_ready: int = 0
    muted_hidden: int = 0


class AmbushBoardResponse(BaseModel):
    items: list[AmbushPairItem] = Field(default_factory=list)
    summary: AmbushBoardSummary = Field(default_factory=AmbushBoardSummary)
    warming_up: bool = False
    generated_at_ms: int = 0
    schema_version: int = 1
