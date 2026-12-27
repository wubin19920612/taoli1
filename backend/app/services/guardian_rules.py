"""持仓事件保镖（Position Guardian）确定性方向规则引擎（纯函数，零 I/O，100% 可单测）。

冻结坐标与规则契约：
- 方向恒定：A 腿（buyEx）= 多头（平仓卖出），B 腿（sellEx）= 空头（平仓买回），无反向卡；
- 价差坐标系：close_spread_now = (B - A) / mid * 100；越大越逆向，>= +2% 表示 B 偏贵（A 偏贱），<= -2% 表示 A 偏贵（B 偏贱）；
- 规则族：R0（Fail-Closed）、R1（断锚结构态 + 第二把钥匙）、R2（资费流血/跑道/顺风）、R3（硬事件 D3 直判 🔴）、
  R4（充提方向效应 + 实时验真）、R5（爆仓/单腿归零/名义失衡/现货退路墙）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from math import isfinite
import re
from typing import Literal

from app.models.market import MarketType
from app.models.position_guardian import (
    GuardianAccountingView,
    GuardianEvidenceItem,
    GuardianHitScope,
    GuardianLegConstituentView,
    GuardianMatchQuality,
    GuardianSafeCloseHint,
    GuardianSeverity,
    GuardianSourceHealth,
    GuardianVerdict,
    SafeCloseTrackStatus,
    WebAstroGuardianBadge,
    WebAstroGuardianDossier,
)
from app.services.announcement_relevance import is_arbitrage_relevant_announcement
from app.services.delisting_context import (
    _COIN_MARGINED_KEYWORDS,
    _EQUITY_PERP_KEYWORDS,
    _LEVERAGED_TOKEN_SYMBOL_RE,
    _LEVERAGED_TOKEN_TITLE_KEYWORDS,
    _LENDING_COLLATERAL_ONLY_TITLE_KEYWORDS,
    _POSTPONED_KEYWORDS,
    _expand_base_keys,
)
from app.services.liq_stress_model import extract_canonical_base_and_multiplier
from app.services.shared_constituent_sampler import (
    LegConstituentProfile,
    canonical_exchange_name,
)

# Tier-1 主锚交易所：任一腿指数将其显式归零（weight == 0.0）均视为结构性断锚
TIER1_ANCHOR_EXCHANGES: frozenset[str] = frozenset({"binance", "okx", "bybit"})
TIER1_ANCHOR_KEYS: frozenset[str] = frozenset(
    {"binance", "binance_future", "okx", "okx_future", "bybit", "bybit_future"}
)

# 常用短词与美股 Ticker 黑名单：无精确合约符号且无合约语境词时一律降级 BASE_ONLY（封顶 🟡）
AMBIGUOUS_BASE_BLACKLIST: frozenset[str] = frozenset(
    {
        "AI", "ALL", "AND", "APE", "ARB", "ART", "BIG", "BIT", "BOX", "BUY",
        "CAT", "COIN", "CORE", "DATA", "DOG", "DOT", "FOR", "FUN", "GAS", "GMT",
        "GO", "HIGH", "HOME", "HOT", "ICE", "ID", "KEY", "LET", "LINE", "LINK",
        "MAN", "MAX", "MEME", "MOVE", "NET", "NEW", "NOT", "NOW", "ONE", "ON",
        "OPEN", "OR", "OUT", "PEOPLE", "PLAY", "PRO", "RAY", "RED", "RUN", "SAFE",
        "SUN", "THE", "TIME", "TON", "TOP", "WIN", "WOO", "X", "YOU",
        "NVDA", "TSLA", "AAPL", "MSFT", "META", "AMZN", "GOOGL", "AMD", "MSTR",
        "PLTR", "SPY", "QQQ", "IWM", "GLD", "SLV", "USO", "TLT", "EWY", "EWT",
    }
)

_CONTRACT_CONTEXT_RE = re.compile(
    r"(?:\b(?:usdt|usdc|perp|perpetual|swap|futures?|spot|contract|trading pair|margin|delist\w*|funding|deposit|withdraw\w*|split|rebrand|token swap)\b|"
    r"永续|合约|现货|交易对|下架|充提|充值|充币|提币|提现|资金费|资费|拆股|合股|换币|指数)",
    re.IGNORECASE,
)
_DELIST_KEYWORDS_RE = re.compile(
    r"(?:\b(?:delist\w*|removal|cease trading|terminate|stop trading)\b|下架|停止交易|移除交易对|终止交易)",
    re.IGNORECASE,
)
_SPLIT_SWAP_KEYWORDS_RE = re.compile(
    r"(?:\b(?:stock split|reverse split|split adjustment|stock consolidation|share capital adjustment|"
    r"token swap|rebrand\w*|ticker change|renam(?:e|es|ed|ing)|contract multiplier|redenominat\w*|rebase)\b|"
    r"拆股|合股|股票分割|份额合并|换币|更名|代币置换|代币合并|倍率调整|乘数调整|面值调整)",
    re.IGNORECASE,
)
_CORRIDOR_SUSPEND_RE = re.compile(
    r"(?:(?:\b(?:deposits?|withdraw(?:al)?s?)\b.*\b(?:suspend\w*|halt\w*|clos(?:e|es|ed|ing)|disabl\w*|paus\w*)\b)|"
    r"(?:\b(?:suspend\w*|halt\w*|clos(?:e|es|ed|ing)|disabl\w*|paus\w*)\b.*\b(?:deposits?|withdraw(?:al)?s?)\b)|"
    r"(?:(?:充值|充币|提币|提现|充提).*(?:暂停|关闭|停止|维护))|"
    r"(?:(?:暂停|关闭|停止).*(?:充值|充币|提币|提现|充提)))",
    re.IGNORECASE,
)
_CORRIDOR_RESUME_RE = re.compile(
    r"(?:(?:\b(?:deposits?|withdraw(?:al)?s?)\b.*\b(?:resum\w*|reopen\w*|open(?:s|ed|ing)?|enabl\w*|restor\w*)\b)|"
    r"(?:\b(?:resum\w*|reopen\w*|open(?:s|ed|ing)?|enabl\w*|restor\w*)\b.*\b(?:deposits?|withdraw(?:al)?s?)\b)|"
    r"(?:(?:充值|充币|提币|提现|充提).*(?:恢复|开放|开启|重启))|"
    r"(?:(?:恢复|开放|开启|重启).*(?:充值|充币|提币|提现|充提)))",
    re.IGNORECASE,
)
_DEPOSIT_MENTION_RE = re.compile(r"(?:\bdeposits?\b|充值|充币|充提)", re.IGNORECASE)
_WITHDRAW_MENTION_RE = re.compile(r"(?:\bwithdraw(?:al)?s?\b|提币|提现|充提)", re.IGNORECASE)
_FUNDING_RULE_RE = re.compile(
    r"(?:\b(?:funding (?:rate|fee|interval|cap)s?|settlement interval)\b|资金费率|资金费用|结算周期|费率上限)",
    re.IGNORECASE,
)
_INDEX_CHANGE_RE = re.compile(
    r"(?:\b(?:index price|index constituent|index component|futures index|contract index)\b|指数(?:价格)?(?:成分|权重|临时)?调整|合约指数)",
    re.IGNORECASE,
)
_FUTURES_SCOPE_RE = re.compile(r"(?:\b(?:perpetual|futures?|swap|usdⓈ-m|usdt-m)\b|永续|合约|期货)", re.IGNORECASE)
_SPOT_SCOPE_RE = re.compile(r"(?:\b(?:spot trading pair|spot pair|spot market|spot)\b|现货交易对|现货币对|现货)", re.IGNORECASE)
_PAIR_EXACT_RE = re.compile(
    r"(?:[-_/]?(?:USDT|USDC|USD)(?:[-_/](?:SWAP|PERP|UMCBL))?|[-_/](?:SWAP|PERP|UMCBL))$",
    re.IGNORECASE,
)


def canonical_venue(raw: str | None) -> tuple[str, bool]:
    """剥离 gc- 前缀并查交易所别名表，返回 (canonical_exchange, is_gc_route)。"""
    text = (raw or "").strip().lower()
    is_gc = text.startswith("gc-")
    return canonical_exchange_name(text), is_gc


def compute_recommended_slippage_buffer(book_width_pct: float | None) -> tuple[float, bool]:
    """自适应滑点保护带：clamp(round(0.25 + 0.5 * book_width_pct, 2), 0.25, 1.50)；缺失回退 0.50 并标 warning。"""
    if book_width_pct is None or isinstance(book_width_pct, bool) or not isfinite(book_width_pct) or book_width_pct < 0:
        return 0.50, True
    raw = round(0.25 + 0.5 * float(book_width_pct), 2)
    return max(0.25, min(1.50, raw)), False


@dataclass(frozen=True, slots=True)
class DwVenueInput:
    """单腿充提状态纯标量输入。"""

    exchange: str
    query_status: str  # "ok" | "no_spot" | "needs_key" | "auth_error" | "error"
    deposit_state: str  # "enabled" | "partial" | "disabled" | "unknown"
    withdraw_state: str  # "enabled" | "partial" | "disabled" | "unknown"
    deposit_just_resumed: bool = False
    withdraw_just_resumed: bool = False


@dataclass(frozen=True, slots=True)
class EventIntelFlagInput:
    """Event-Intel 单条防雷标记纯标量输入。"""

    code: str  # DEPEG_FREEZE | HIP3_GUARDRAIL_HIT | CORRIDOR_SUSPENDED | FUNDING_CAP_CHANGE | CORP_ACTION_DIVIDEND
    severity: str  # "hard" | "warning"
    title: str
    detail: str
    venue: str = ""
    asset: str = ""
    state: str = ""  # e.g. HIT/LOCKED/HALTED/NEAR/WARNING for HIP-3
    expires_at_ms: int | None = None


@dataclass(frozen=True, slots=True)
class AnnouncementInput:
    """已索引交易所公告纯标量输入（零 DB 游标/大对象引用）。"""

    id: str
    exchange: str
    kind: str  # "delisting" | "listing" | "other"
    title: str
    title_zh: str | None = None
    category: str | None = None
    symbols: tuple[str, ...] = ()
    market_type: str | None = None
    published_at: datetime | None = None
    event_time: datetime | None = None
    url: str | None = None
    source: str = ""


@dataclass(frozen=True, slots=True)
class GuardianEvalInput:
    """单张持仓卡单拍体检纯函数入参（全标量，严禁持有 MarketSnapshot/OrderBookSnapshot）。"""

    card_id: str
    card_name: str
    pair_type: str
    ratio_mode: bool
    buy_ex: str
    sell_ex: str
    symbol_a: str | None
    symbol_b: str | None
    raw_symbol_a: str | None
    raw_symbol_b: str | None
    dex_a: str | None
    dex_b: str | None
    status: bool
    disable_open: bool
    disable_close: bool
    holding: bool
    qty_a: float
    qty_b: float
    avg_open_a: float | None
    avg_open_b: float | None
    leg_a_notional: float | None
    leg_b_notional: float | None
    close_spread_now: float | None
    real_open_spread: float | None
    open_condition_pct: float | None
    close_condition_pct: float | None
    book_width_pct: float | None
    stale: bool
    snapshot_age_s: float | None
    projection_error: str = ""

    # 资金费率与 8h 内缩频切换
    funding_rate_a: float | None = None
    funding_interval_h_a: float | None = None
    projected_funding_rate_a: float | None = None
    funding_rate_b: float | None = None
    funding_interval_h_b: float | None = None
    projected_funding_rate_b: float | None = None
    interval_transition_a_phase: str | None = None
    interval_transition_a_target_h: int | None = None
    interval_transition_a_within_8h: bool = False
    interval_transition_b_phase: str | None = None
    interval_transition_b_target_h: int | None = None
    interval_transition_b_within_8h: bool = False

    # 双腿指数成分画像
    leg_a_constituents: LegConstituentProfile | None = None
    leg_b_constituents: LegConstituentProfile | None = None

    # 实时充提状态
    dw_a: DwVenueInput | None = None
    dw_b: DwVenueInput | None = None
    dw_stale: bool = False

    # Event-Intel 防雷上下文
    event_intel_configured: bool = False
    event_intel_stale: bool = False
    event_intel_age_s: float | None = None
    event_intel_flags: tuple[EventIntelFlagInput, ...] = ()

    # 时间窗公告索引
    announcements: tuple[AnnouncementInput, ...] = ()
    announcements_age_s: float | None = None

    # 爆仓与现货退路墙（由 LiquidationRiskMonitorService 只读提供）
    liq_level: str = "unknown"
    worst_liq_dist_pct: float | None = None
    spot_exit_limit_severity: str | None = None
    spot_exit_limit_brief: str | None = None

    # 纯标量状态上下文
    now: datetime = field(default_factory=lambda: datetime.now(UTC))
    imbalance_streak: int = 0
    anchor_restored_streak: int = 0
    prev_close_spread: float | None = None
    safe_close_max_buffer_pct: float = 3.0
    hard_event_always_red: bool = True  # D3 冻结：一律直判 🔴
    safe_close_eligible: bool = False
    safe_close_block_code: str = ""
    safe_close_block_reason: str = ""
    active_safe_close_status: SafeCloseTrackStatus = "none"
    hygiene_message: str = ""

    # Huice v2.3 m09 / m01 持仓护航扩展字段（全标量、可选默认以兼容旧调用方）
    opened_at_ms: int | None = None
    locked_first_settle_ms: int | None = None
    open_signal_strategy: str | None = None
    open_signal_trigger_mode: str | None = None
    interval_transition_a_switch_at_ms: int | None = None
    interval_transition_b_switch_at_ms: int | None = None
    adverse_60m_min_pct: float | None = None
    adverse_60m_peak_pct: float | None = None
    adverse_60m_span_minutes: float = 0.0
    peak_hourly_net_fr_pct: float | None = None
    hours_to_route_perp_delist: float | None = None


@dataclass(frozen=True, slots=True)
class GuardianEvalOutput:
    """确定性规则引擎输出结果（全标量，可直接生成 Badge / Dossier 与推进告警状态机）。"""

    card_id: str
    card_name: str
    holding: bool
    verdict: GuardianVerdict
    severity: GuardianSeverity
    action_headline: str
    action_detail: str
    primary_rule: str
    primary_reason: str
    data_degraded: bool
    degraded_reasons: tuple[str, ...]
    anchor_severed: bool
    anchor_severed_reasons: tuple[str, ...]
    leg_a_view: GuardianLegConstituentView | None
    leg_b_view: GuardianLegConstituentView | None
    accounting: GuardianAccountingView
    evidences: tuple[GuardianEvidenceItem, ...]
    source_health: tuple[GuardianSourceHealth, ...]
    safe_close: GuardianSafeCloseHint
    fast_pass_red: bool
    pushable_verdict: GuardianVerdict
    hard_event_keys: tuple[str, ...]
    evaluated_at_ms: int

    def to_badge(self) -> WebAstroGuardianBadge:
        label_map: dict[GuardianVerdict, str] = {
            "EXIT_NOW": "建议平仓",
            "WATCH_REDUCE": "警戒",
            "FAVORABLE_HOLD": "利好",
            "NEUTRAL_HOLD": "",
            "DATA_INCOMPLETE": "信息不全",
        }
        return WebAstroGuardianBadge(
            verdict=self.verdict,
            severity=self.severity,
            label=label_map[self.verdict],
            primary_rule=self.primary_rule,
            primary_reason=self.primary_reason,
            bleed_24h_usdt=self.accounting.bleed_24h_usdt,
            f24_pct=self.accounting.f24_pct,
            adverse_dev_pct=self.accounting.adverse_dev_pct,
            data_degraded=self.data_degraded,
            evidence_count=len(self.evidences),
            post_close_hygiene=(self.safe_close.active_safe_close_status == "completed_hygiene"),
            hygiene_message=self.safe_close.hygiene_message,
            evaluated_at_ms=self.evaluated_at_ms,
        )

    def to_dossier(self) -> WebAstroGuardianDossier:
        return WebAstroGuardianDossier(
            card_id=self.card_id,
            card_name=self.card_name,
            holding=self.holding,
            verdict=self.verdict,
            severity=self.severity,
            action_headline=self.action_headline,
            action_detail=self.action_detail,
            primary_rule=self.primary_rule,
            primary_reason=self.primary_reason,
            data_degraded=self.data_degraded,
            degraded_reasons=list(self.degraded_reasons),
            leg_a_constituents=self.leg_a_view,
            leg_b_constituents=self.leg_b_view,
            anchor_severed=self.anchor_severed,
            anchor_severed_reasons=list(self.anchor_severed_reasons),
            accounting=self.accounting,
            evidences=list(self.evidences),
            source_health=list(self.source_health),
            safe_close=self.safe_close,
            evaluated_at_ms=self.evaluated_at_ms,
        )


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _leg_market_types(pair_type: str) -> tuple[MarketType, MarketType]:
    pt = (pair_type or "FF").strip().upper()
    if pt == "SF":
        return MarketType.SPOT, MarketType.FUTURE
    if pt == "FS":
        return MarketType.FUTURE, MarketType.SPOT
    if pt == "SS":
        return MarketType.SPOT, MarketType.SPOT
    return MarketType.FUTURE, MarketType.FUTURE


def _is_hip3_or_equity_leg(
    dex: str | None,
    raw_symbol: str | None,
    symbol: str | None,
) -> bool:
    if dex and str(dex).strip().lower() not in ("", "main"):
        return True
    for s in (raw_symbol, symbol):
        txt = str(s or "").strip().upper()
        if ":" in txt or "STOCK" in txt:
            return True
    return False


def _extract_leg_base_and_mult(raw_symbol: str | None, symbol: str | None, fallback_name: str) -> tuple[str, float]:
    for cand in (raw_symbol, symbol):
        if cand and str(cand).strip():
            base, mult = extract_canonical_base_and_multiplier(str(cand))
            if base:
                return base, mult
    if fallback_name:
        token = fallback_name.split("-", 1)[0].strip()
        if token:
            return extract_canonical_base_and_multiplier(token)
    return "", 1.0


def _hourly_rate_from_leg(
    *,
    is_spot: bool,
    rate_pct: float | None,
    interval_h: float | None,
) -> float | None:
    if is_spot:
        return 0.0
    if rate_pct is None or not isfinite(rate_pct) or interval_h is None or not isfinite(interval_h) or interval_h <= 0:
        return None
    return float(rate_pct) / float(interval_h)


def _compute_funding_accounting(
    inp: GuardianEvalInput,
    mt_a: MarketType,
    mt_b: MarketType,
) -> tuple[float | None, float | None, float | None, float | None, bool]:
    """计算 (F24_pct, bleed_24h_usdt, remaining_gross_usdt, runway_h, runway_infinite)。

    - F24_pct = 24 * (hourly_b - hourly_a)，负值代表流血，实时与预计（含 8h 内付费腿缩频）取更差者；
    - bleed_24h_usdt = 24 * (hourly_b/100 * notional_b - hourly_a/100 * notional_a)，实时与预计取更差者。
    """
    is_spot_a = mt_a == MarketType.SPOT
    is_spot_b = mt_b == MarketType.SPOT

    h_a_live = _hourly_rate_from_leg(is_spot=is_spot_a, rate_pct=inp.funding_rate_a, interval_h=inp.funding_interval_h_a)
    h_b_live = _hourly_rate_from_leg(is_spot=is_spot_b, rate_pct=inp.funding_rate_b, interval_h=inp.funding_interval_h_b)

    # 计算预计小时费率（付费腿 8h 内缩频按新周期折算）
    eff_iv_a = inp.funding_interval_h_a
    if (
        not is_spot_a
        and inp.interval_transition_a_within_8h
        and inp.interval_transition_a_phase in ("ESCALATING", "JUST_ESCALATED")
        and inp.interval_transition_a_target_h is not None
        and inp.interval_transition_a_target_h > 0
        and eff_iv_a is not None
        and inp.interval_transition_a_target_h < eff_iv_a
    ):
        # A 为多头，正费率时 A 为付费腿
        rate_a_ref = inp.projected_funding_rate_a if inp.projected_funding_rate_a is not None else inp.funding_rate_a
        if rate_a_ref is not None and rate_a_ref > 0:
            eff_iv_a = float(inp.interval_transition_a_target_h)

    eff_iv_b = inp.funding_interval_h_b
    if (
        not is_spot_b
        and inp.interval_transition_b_within_8h
        and inp.interval_transition_b_phase in ("ESCALATING", "JUST_ESCALATED")
        and inp.interval_transition_b_target_h is not None
        and inp.interval_transition_b_target_h > 0
        and eff_iv_b is not None
        and inp.interval_transition_b_target_h < eff_iv_b
    ):
        # B 为空头，负费率时 B 为付费腿
        rate_b_ref = inp.projected_funding_rate_b if inp.projected_funding_rate_b is not None else inp.funding_rate_b
        if rate_b_ref is not None and rate_b_ref < 0:
            eff_iv_b = float(inp.interval_transition_b_target_h)

    h_a_proj = _hourly_rate_from_leg(
        is_spot=is_spot_a,
        rate_pct=(inp.projected_funding_rate_a if inp.projected_funding_rate_a is not None else inp.funding_rate_a),
        interval_h=eff_iv_a,
    )
    h_b_proj = _hourly_rate_from_leg(
        is_spot=is_spot_b,
        rate_pct=(inp.projected_funding_rate_b if inp.projected_funding_rate_b is not None else inp.funding_rate_b),
        interval_h=eff_iv_b,
    )

    net_candidates: list[float] = []
    if h_a_live is not None and h_b_live is not None:
        net_candidates.append(h_b_live - h_a_live)
    if h_a_proj is not None and h_b_proj is not None:
        net_candidates.append(h_b_proj - h_a_proj)
    worst_net_h = min(net_candidates) if net_candidates else None
    f24_pct = round(worst_net_h * 24.0, 4) if worst_net_h is not None else None

    n_a = inp.leg_a_notional if (inp.leg_a_notional is not None and inp.leg_a_notional > 0) else 0.0
    n_b = inp.leg_b_notional if (inp.leg_b_notional is not None and inp.leg_b_notional > 0) else 0.0
    has_notional = (n_a > 0.0) or (n_b > 0.0)

    bleed_candidates: list[float] = []
    if has_notional:
        if h_a_live is not None and h_b_live is not None:
            bleed_candidates.append(24.0 * ((h_b_live / 100.0) * n_b - (h_a_live / 100.0) * n_a))
        if h_a_proj is not None and h_b_proj is not None:
            bleed_candidates.append(24.0 * ((h_b_proj / 100.0) * n_b - (h_a_proj / 100.0) * n_a))
    bleed_24h_usdt = round(min(bleed_candidates), 2) if bleed_candidates else None

    target_close = inp.close_condition_pct if inp.close_condition_pct is not None else 0.0
    one_side_notional = (
        (n_a + n_b) / 2.0
        if (n_a > 0.0 and n_b > 0.0)
        else max(n_a, n_b)
    )
    remaining_gross_usdt: float | None = None
    if inp.close_spread_now is not None and one_side_notional > 0.0:
        remaining_gross_usdt = round(
            max(0.0, float(inp.close_spread_now) - float(target_close)) / 100.0 * one_side_notional,
            2,
        )

    runway_h: float | None = None
    runway_infinite = False
    if bleed_24h_usdt is not None:
        if bleed_24h_usdt < -1e-9:
            hourly_bleed = (-bleed_24h_usdt) / 24.0
            if remaining_gross_usdt is not None and hourly_bleed > 1e-9:
                runway_h = round(remaining_gross_usdt / hourly_bleed, 2)
        else:
            runway_infinite = True
    elif worst_net_h is not None:
        if worst_net_h < -1e-9 and inp.close_spread_now is not None:
            runway_h = round(max(0.0, float(inp.close_spread_now) - float(target_close)) / (-worst_net_h), 2)
        elif worst_net_h >= -1e-9:
            runway_infinite = True

    return f24_pct, bleed_24h_usdt, remaining_gross_usdt, runway_h, runway_infinite


def _build_leg_constituent_view(
    *,
    leg: Literal["A", "B"],
    side: Literal["long", "short"],
    raw_exchange: str,
    canon_exchange: str,
    is_gc_route: bool,
    symbol: str,
    profile: LegConstituentProfile | None,
) -> GuardianLegConstituentView | None:
    if profile is None:
        return None
    return GuardianLegConstituentView(
        leg=leg,
        side=side,
        raw_exchange=raw_exchange,
        canonical_exchange=canon_exchange,
        is_gc_route=is_gc_route,
        symbol=symbol,
        status=profile.status,
        source_origin=profile.source_origin,
        active_weights=profile.active_weights_dict(),
        zeroed_sources=list(profile.zeroed_sources),
        self_future_weight_pct=profile.self_future_weight_pct,
        total_deriv_weight_pct=profile.total_deriv_weight_pct,
        dominant_source=profile.dominant_source,
        observed_age_s=profile.observed_age_s,
    )


def _compute_anchor_overlap_pct(
    *,
    is_same_underlying: bool,
    mt_a: MarketType,
    mt_b: MarketType,
    canon_a: str,
    canon_b: str,
    prof_a: LegConstituentProfile | None,
    prof_b: LegConstituentProfile | None,
) -> float | None:
    if not is_same_underlying:
        return None
    if mt_a == MarketType.FUTURE and mt_b == MarketType.FUTURE:
        if prof_a is None or prof_b is None or prof_a.status != "ok" or prof_b.status != "ok":
            return None
        wa = prof_a.active_weights_dict()
        wb = prof_b.active_weights_dict()
        all_keys = set(wa) | set(wb)
        return round(sum(min(wa.get(k, 0.0), wb.get(k, 0.0)) for k in all_keys), 2)
    if mt_a == MarketType.SPOT and mt_b == MarketType.FUTURE:
        if prof_b is None or prof_b.status != "ok":
            return None
        return round(prof_b.active_weights_dict().get(canon_a, 0.0), 2)
    if mt_a == MarketType.FUTURE and mt_b == MarketType.SPOT:
        if prof_a is None or prof_a.status != "ok":
            return None
        return round(prof_a.active_weights_dict().get(canon_b, 0.0), 2)
    return None


def _check_anchor_severed(
    *,
    is_same_underlying: bool,
    mt_a: MarketType,
    mt_b: MarketType,
    canon_a: str,
    canon_b: str,
    prof_a: LegConstituentProfile | None,
    prof_b: LegConstituentProfile | None,
    anchor_overlap_pct: float | None,
) -> tuple[bool, list[str]]:
    reasons: list[str] = []

    for label, my_ex, other_ex, mt, prof in (
        ("多腿(A)", canon_a, canon_b, mt_a, prof_a),
        ("空腿(B)", canon_b, canon_a, mt_b, prof_b),
    ):
        if mt != MarketType.FUTURE or prof is None or prof.status != "ok":
            continue
        if prof.self_future_weight_pct >= 80.0:
            reasons.append(
                f"{label} {my_ex} 指数自引合约权重达 {prof.self_future_weight_pct:.0f}%（LPP 自引断锚）"
            )
        if prof.zeroed_sources:
            other_keys = {other_ex, f"{other_ex}_future"}
            hit_other = sorted(k for k in prof.zeroed_sources if k in other_keys)
            hit_tier1 = sorted(k for k in prof.zeroed_sources if k in TIER1_ANCHOR_KEYS)
            if hit_other:
                reasons.append(
                    f"{label} {my_ex} 指数将对侧所 {', '.join(hit_other)} 权重显式归零(0%)"
                )
            elif hit_tier1:
                reasons.append(
                    f"{label} {my_ex} 指数将主锚所 {', '.join(hit_tier1)} 权重显式归零(0%)"
                )

    if is_same_underlying and anchor_overlap_pct is not None and anchor_overlap_pct < 25.0:
        reasons.append(f"同标的跨腿指数重叠度仅 {anchor_overlap_pct:.1f}%（<25% 断锚）")

    return bool(reasons), reasons


def _announcement_text(ann: AnnouncementInput) -> str:
    return " ".join(part for part in (ann.title or "", ann.title_zh or "", ann.category or "") if part)


def _announcement_market_scope(ann: AnnouncementInput) -> str:
    """识别公告适用市场范围：futures | spot | both | unknown。"""
    text = _announcement_text(ann).lower()
    mt = (ann.market_type or "").strip().lower().replace("spot margin", "")
    has_fut = ("future" in mt) or ("perp" in mt) or bool(_FUTURES_SCOPE_RE.search(text))
    has_spot = ("spot" in mt) or bool(_SPOT_SCOPE_RE.search(text))
    if has_fut and has_spot:
        return "both"
    if has_fut:
        return "futures"
    if has_spot:
        return "spot"
    return "unknown"


def _scope_matches_market_type(scope: str, market_type: MarketType) -> bool:
    if scope in ("both", "unknown"):
        return True
    if market_type == MarketType.FUTURE:
        return scope == "futures"
    return scope == "spot"


def _is_announcement_filtered_noise(ann: AnnouncementInput) -> bool:
    """门禁③：排除活动/暂缓下架/杠杆代币/币本位/纯借贷/无关联公告。"""
    text = _announcement_text(ann)
    low = text.lower()
    if any(kw in low for kw in _POSTPONED_KEYWORDS):
        return True
    if any(kw in low for kw in _LEVERAGED_TOKEN_TITLE_KEYWORDS):
        return True
    if any(kw in low for kw in _LENDING_COLLATERAL_ONLY_TITLE_KEYWORDS) and not any(
        kw in low for kw in ("perpetual", "永续", "现货交易对", "spot trading pair")
    ):
        return True
    has_usd_m = any(
        kw in low
        for kw in ("usdⓈ-m", "usdt-m", "usdc-m", "u本位", "usdt永续", "usdt perpetual", "linear perpetual")
    )
    if any(kw in low for kw in _COIN_MARGINED_KEYWORDS) and not has_usd_m:
        return True
    # 全部为杠杆代币符号时剔除
    if ann.symbols and all(
        _LEVERAGED_TOKEN_SYMBOL_RE.fullmatch(str(s).strip().upper().split("/", 1)[0].removesuffix("USDT"))
        for s in ann.symbols
        if str(s).strip()
    ):
        return True
    if ann.kind.lower() != "delisting":
        if not is_arbitrage_relevant_announcement(ann.title, ann.title_zh, ann.category):
            return True
    return False


def classify_announcement_category(ann: AnnouncementInput) -> str | None:
    """将通过门禁③的公告归类至确定性事件类别。"""
    text = _announcement_text(ann)
    if ann.kind.lower() == "delisting" or _DELIST_KEYWORDS_RE.search(text):
        return "delisting"
    if _SPLIT_SWAP_KEYWORDS_RE.search(text):
        return "split_swap"
    if _CORRIDOR_RESUME_RE.search(text):
        return "corridor_resume"
    if _CORRIDOR_SUSPEND_RE.search(text):
        return "corridor_suspend"
    if _FUNDING_RULE_RE.search(text):
        return "funding_rule"
    if _INDEX_CHANGE_RE.search(text):
        return "index_change"
    return None


def _match_announcement_to_leg(
    ann: AnnouncementInput,
    *,
    leg_base: str,
    leg_mult: float,
    leg_raw_symbol: str | None,
    leg_symbol: str | None,
    leg_is_hip3_equity: bool,
) -> GuardianMatchQuality | None:
    """执行门禁①（HIP-3/美股隔离）、门禁②（倍率对齐）、门禁④（匹配质量枚举）。"""
    if not leg_base:
        return None
    text = _announcement_text(ann)
    low = text.lower()
    ann_is_equity = any(kw in low for kw in _EQUITY_PERP_KEYWORDS) or any(
        ":" in str(s) for s in ann.symbols
    )
    # 门禁①：HIP-3 / 美股 与 常规加密严格隔离
    if leg_is_hip3_equity != ann_is_equity:
        # 仅当公告 symbols 精确包含带冒号的同一 HIP-3 符号时放行
        raw_up = (leg_raw_symbol or "").strip().upper()
        if not (raw_up and any(str(s).strip().upper() == raw_up for s in ann.symbols)):
            return None

    target_keys = set(_expand_base_keys(leg_base))
    target_exact_syms = {
        str(s).strip().upper()
        for s in (leg_raw_symbol, leg_symbol, f"{leg_base}USDT", f"{leg_base}-USDT", f"{leg_base}_USDT", f"{leg_base}-USDT-SWAP")
        if s and str(s).strip()
    }

    exact_hit = False
    base_hit_in_symbols = False
    for raw_sym in ann.symbols:
        tok = str(raw_sym or "").strip().upper()
        if not tok:
            continue
        if _LEVERAGED_TOKEN_SYMBOL_RE.fullmatch(tok.split("/", 1)[0].removesuffix("USDT")):
            continue
        if tok in target_exact_syms:
            exact_hit = True
            break
        sym_base, sym_mult = extract_canonical_base_and_multiplier(tok)
        if not sym_base:
            continue
        if sym_base in target_keys:
            # 门禁②：倍率不同（非 1x/1000x 显式拆合/倍率变更公告）需核对
            if abs(sym_mult - leg_mult) > 1e-6 and not _SPLIT_SWAP_KEYWORDS_RE.search(text):
                # 1000PEPE vs PEPE 仍视为同币，但若带不同倍率且非标准 1000x 扩展则跳过
                if sym_base != leg_base and leg_base not in _expand_base_keys(sym_base):
                    continue
            if _PAIR_EXACT_RE.search(tok):
                exact_hit = True
                break
            base_hit_in_symbols = True

    if not exact_hit and not base_hit_in_symbols:
        # 兜底：标题精确独立词命中
        pat = re.compile(rf"(?<![A-Za-z0-9]){re.escape(leg_base)}(?![A-Za-z0-9])", re.IGNORECASE)
        if not pat.search(text):
            return None

    is_ambiguous = (len(leg_base) <= 3) or (leg_base in AMBIGUOUS_BASE_BLACKLIST)
    has_context = bool(_CONTRACT_CONTEXT_RE.search(text))

    if exact_hit:
        return "EXACT_SYMBOL"
    if base_hit_in_symbols and not is_ambiguous:
        return "EXACT_SYMBOL" if has_context else "BASE_WITH_CONTEXT"
    if has_context and not is_ambiguous:
        return "BASE_WITH_CONTEXT"
    if base_hit_in_symbols and has_context:
        # 歧义短词若出现在 structured symbols 且有明确合约语境词，升为 BASE_WITH_CONTEXT
        return "BASE_WITH_CONTEXT"
    return "BASE_ONLY"


def _constituent_venue_weight(
    venue: str,
    prof_a: LegConstituentProfile | None,
    prof_b: LegConstituentProfile | None,
) -> float:
    v = canonical_exchange_name(venue)
    if not v:
        return 0.0
    keys = (v, f"{v}_future")
    best = 0.0
    for prof in (prof_a, prof_b):
        if prof is None or prof.status != "ok":
            continue
        w = prof.active_weights_dict()
        total = sum(w.get(k, 0.0) for k in keys)
        if total > best:
            best = total
    return best


def _resolve_hit_scope(
    *,
    event_venue: str,
    matches_a: bool,
    matches_b: bool,
    canon_a: str,
    canon_b: str,
    prof_a: LegConstituentProfile | None,
    prof_b: LegConstituentProfile | None,
) -> GuardianHitScope:
    ev = canonical_exchange_name(event_venue)
    hit_a = matches_a and (not ev or ev == "all" or ev == canon_a)
    hit_b = matches_b and (not ev or ev == "all" or ev == canon_b)
    if hit_a and hit_b:
        return "BOTH_LEGS"
    if hit_a:
        return "LONG_LEG"
    if hit_b:
        return "SHORT_LEG"
    if ev and _constituent_venue_weight(ev, prof_a, prof_b) >= 20.0:
        return "ANCHOR_CONSTITUENT_VENUE"
    return "EXTERNAL_INFO"


def _is_paying_leg(
    *,
    leg: Literal["A", "B"],
    is_spot: bool,
    rate_pct: float | None,
    proj_rate_pct: float | None,
) -> Literal["paying", "receiving", "neutral"]:
    if is_spot:
        return "neutral"
    val = proj_rate_pct if proj_rate_pct is not None else rate_pct
    if val is None or not isfinite(val) or abs(val) < 1e-9:
        return "neutral"
    if leg == "A":
        return "paying" if val > 0 else "receiving"
    return "paying" if val < 0 else "receiving"


def _sev_rank(sev: str) -> int:
    return {"red": 3, "yellow": 2, "green": 1, "info": 0}.get(sev, 0)


def evaluate_position_guardian(inp: GuardianEvalInput) -> GuardianEvalOutput:
    """持仓事件保镖主评估纯函数：输入全标量上下文，输出确定性定级、证据链与行动建议。"""
    now_u = _as_utc(inp.now) or datetime.now(UTC)
    now_ms = int(now_u.timestamp() * 1000)

    mt_a, mt_b = _leg_market_types(inp.pair_type)
    canon_a, is_gc_a = canonical_venue(inp.buy_ex)
    canon_b, is_gc_b = canonical_venue(inp.sell_ex)
    base_a, mult_a = _extract_leg_base_and_mult(inp.raw_symbol_a, inp.symbol_a, inp.card_name)
    base_b, mult_b = _extract_leg_base_and_mult(inp.raw_symbol_b, inp.symbol_b, inp.card_name)
    is_same_underlying = (not inp.ratio_mode) and bool(base_a) and (base_a == base_b)
    hip3_a = _is_hip3_or_equity_leg(inp.dex_a, inp.raw_symbol_a, inp.symbol_a)
    hip3_b = _is_hip3_or_equity_leg(inp.dex_b, inp.raw_symbol_b, inp.symbol_b)

    # 1. 价差偏离与资费算账（§3.1）
    ref_open_spread = inp.real_open_spread if inp.real_open_spread is not None else inp.open_condition_pct
    adverse_dev: float | None = None
    if inp.close_spread_now is not None and ref_open_spread is not None:
        adverse_dev = round(float(inp.close_spread_now) - float(ref_open_spread), 4)

    f24_pct, bleed_24h_usdt, remaining_gross_usdt, runway_h, runway_infinite = _compute_funding_accounting(
        inp, mt_a, mt_b
    )
    rec_buf, _ = compute_recommended_slippage_buffer(inp.book_width_pct)

    notional_imbalance_pct: float | None = None
    if inp.leg_a_notional is not None and inp.leg_b_notional is not None:
        max_n = max(inp.leg_a_notional, inp.leg_b_notional)
        if max_n > 0:
            notional_imbalance_pct = round(abs(inp.leg_a_notional - inp.leg_b_notional) / max_n * 100.0, 2)

    anchor_overlap_pct = _compute_anchor_overlap_pct(
        is_same_underlying=is_same_underlying,
        mt_a=mt_a,
        mt_b=mt_b,
        canon_a=canon_a,
        canon_b=canon_b,
        prof_a=inp.leg_a_constituents,
        prof_b=inp.leg_b_constituents,
    )

    accounting = GuardianAccountingView(
        close_spread_now=round(inp.close_spread_now, 4) if inp.close_spread_now is not None else None,
        real_open_spread=round(ref_open_spread, 4) if ref_open_spread is not None else None,
        adverse_dev_pct=adverse_dev,
        target_close_pct=round(inp.close_condition_pct, 4) if inp.close_condition_pct is not None else None,
        f24_pct=f24_pct,
        bleed_24h_usdt=bleed_24h_usdt,
        remaining_gross_usdt=remaining_gross_usdt,
        runway_h=runway_h,
        runway_infinite=runway_infinite,
        notional_a_usdt=round(inp.leg_a_notional, 2) if inp.leg_a_notional is not None else None,
        notional_b_usdt=round(inp.leg_b_notional, 2) if inp.leg_b_notional is not None else None,
        notional_imbalance_pct=notional_imbalance_pct,
        anchor_overlap_pct=anchor_overlap_pct,
        book_width_pct=round(inp.book_width_pct, 4) if inp.book_width_pct is not None else None,
        recommended_slippage_buffer_pct=rec_buf,
    )

    # 2. R0 数据源健康度（critical vs non-critical）
    source_health: list[GuardianSourceHealth] = []
    critical_degraded_reasons: list[str] = []
    non_critical_degraded_reasons: list[str] = []

    proj_missing_dir = (inp.real_open_spread is None) and (inp.open_condition_pct is None)
    if inp.stale or inp.close_spread_now is None or proj_missing_dir:
        proj_detail = (
            inp.projection_error
            or ("缺少实时平仓价差" if inp.close_spread_now is None else "")
            or ("缺少开仓均价与开仓条件（无法计算逆向偏离）" if proj_missing_dir else "行情投影已陈旧")
        )
        source_health.append(
            GuardianSourceHealth(
                source="projection",
                critical=True,
                status="stale" if inp.stale else "missing",
                age_s=inp.snapshot_age_s,
                detail=proj_detail,
            )
        )
        critical_degraded_reasons.append(f"行情投影异常：{proj_detail}")
    else:
        source_health.append(
            GuardianSourceHealth(
                source="projection",
                critical=True,
                status="ok",
                age_s=inp.snapshot_age_s,
                detail="实时行情投影正常",
            )
        )

    for src_name, mt, canon_ex, prof in (
        ("constituent_a", mt_a, canon_a, inp.leg_a_constituents),
        ("constituent_b", mt_b, canon_b, inp.leg_b_constituents),
    ):
        if mt == MarketType.SPOT or (prof is not None and prof.status == "exempt_spot"):
            source_health.append(
                GuardianSourceHealth(source=src_name, critical=False, status="exempt", detail=f"{canon_ex} 现货腿豁免成分采样")
            )
        elif prof is not None and prof.status == "exempt_hl":
            source_health.append(
                GuardianSourceHealth(source=src_name, critical=False, status="exempt", detail=f"{canon_ex} HL/HIP-3 豁免成分采样")
            )
        elif prof is not None and prof.status == "unsupported_404":
            source_health.append(
                GuardianSourceHealth(source=src_name, critical=False, status="unsupported", detail=f"{canon_ex} 该合约不支持成分接口")
            )
        elif prof is not None and prof.status == "ok":
            source_health.append(
                GuardianSourceHealth(
                    source=src_name,
                    critical=True,
                    status="ok",
                    age_s=prof.observed_age_s,
                    detail=f"来源 {prof.source_origin}",
                )
            )
        else:
            age_s = prof.observed_age_s if prof is not None else None
            # 永续腿成分缺失或陈旧 >120s 计入 critical R0
            is_crit_stale = (age_s is None) or (age_s > 120.0)
            detail = f"{canon_ex} 指数成分缺失或陈旧" + (f"（{int(age_s)}s）" if age_s is not None else "")
            source_health.append(
                GuardianSourceHealth(
                    source=src_name,
                    critical=True,
                    status="stale" if age_s is not None else "missing",
                    age_s=age_s,
                    detail=detail,
                )
            )
            if is_crit_stale:
                critical_degraded_reasons.append(detail)

    if inp.event_intel_configured:
        if inp.event_intel_stale:
            source_health.append(
                GuardianSourceHealth(
                    source="event_intel",
                    critical=False,
                    status="stale",
                    age_s=inp.event_intel_age_s,
                    detail="Event-Intel 防雷快照陈旧（>30s）",
                )
            )
            non_critical_degraded_reasons.append("Event-Intel 防雷快照陈旧")
        else:
            source_health.append(
                GuardianSourceHealth(
                    source="event_intel",
                    critical=False,
                    status="ok",
                    age_s=inp.event_intel_age_s,
                    detail="Event-Intel 防雷正常",
                )
            )

    if inp.announcements_age_s is not None and inp.announcements_age_s > 180.0:
        source_health.append(
            GuardianSourceHealth(
                source="announcements",
                critical=False,
                status="stale",
                age_s=inp.announcements_age_s,
                detail=f"公告索引陈旧（{int(inp.announcements_age_s)}s）",
            )
        )
        non_critical_degraded_reasons.append("公告索引陈旧")
    else:
        source_health.append(
            GuardianSourceHealth(
                source="announcements",
                critical=False,
                status="ok",
                age_s=inp.announcements_age_s,
                detail="公告时间窗索引正常",
            )
        )

    if inp.dw_stale:
        source_health.append(
            GuardianSourceHealth(source="dw", critical=False, status="stale", detail="充提状态缓存缺失或未刷新")
        )
        non_critical_degraded_reasons.append("充提状态未刷新")
    else:
        source_health.append(
            GuardianSourceHealth(source="dw", critical=False, status="ok", detail="充提状态正常")
        )

    critical_incomplete = bool(critical_degraded_reasons)

    evidences: list[GuardianEvidenceItem] = []
    fast_pass_red = False
    hard_event_keys: set[str] = set()

    # 3. R1 断锚结构态 + 第二把钥匙
    anchor_severed, anchor_reasons = _check_anchor_severed(
        is_same_underlying=is_same_underlying,
        mt_a=mt_a,
        mt_b=mt_b,
        canon_a=canon_a,
        canon_b=canon_b,
        prof_a=inp.leg_a_constituents,
        prof_b=inp.leg_b_constituents,
        anchor_overlap_pct=anchor_overlap_pct,
    )
    if anchor_severed:
        has_second_key = (
            (adverse_dev is not None and adverse_dev >= 2.0)
            or (f24_pct is not None and f24_pct <= -0.80)
        )
        reason_text = "；".join(anchor_reasons)
        if has_second_key:
            key_bits: list[str] = []
            if adverse_dev is not None and adverse_dev >= 2.0:
                key_bits.append(f"逆向偏离 {adverse_dev:+.2f}%")
            if f24_pct is not None and f24_pct <= -0.80:
                key_bits.append(f"24h 净费率 {f24_pct:+.2f}%")
            evidences.append(
                GuardianEvidenceItem(
                    rule_code="R1-A",
                    category="anchor",
                    severity="red",
                    title="跨所指数断锚叠加逆风扩大",
                    detail=f"{reason_text}；且触发第二把钥匙（{'，'.join(key_bits)}）",
                    source="constituent",
                    hit_scope="BOTH_LEGS",
                    observed_at=now_u,
                )
            )
            if (adverse_dev is not None and adverse_dev >= 5.0) or (f24_pct is not None and f24_pct <= -2.0):
                fast_pass_red = True
        else:
            tailwind_hint = ""
            if (adverse_dev is not None and adverse_dev <= -0.5) or (f24_pct is not None and f24_pct >= 0.30):
                tailwind_hint = "（当前顺风，可借顺风止盈）"
            evidences.append(
                GuardianEvidenceItem(
                    rule_code="R1-B",
                    category="anchor",
                    severity="yellow",
                    title="跨所指数结构断锚（潜伏观察）",
                    detail=f"{reason_text}{tailwind_hint}",
                    source="constituent",
                    hit_scope="BOTH_LEGS",
                    observed_at=now_u,
                )
            )
    else:
        # R1-C：断锚连 2 拍恢复且价差回落
        if (
            inp.anchor_restored_streak >= 2
            and inp.close_spread_now is not None
            and (inp.prev_close_spread is None or inp.close_spread_now < inp.prev_close_spread)
        ):
            evidences.append(
                GuardianEvidenceItem(
                    rule_code="R1-C",
                    category="anchor",
                    severity="green",
                    title="指数锚定已恢复且价差回落",
                    detail=f"断锚态连续解除且当前平仓价差回落至 {inp.close_spread_now:+.2f}%",
                    source="constituent",
                    hit_scope="BOTH_LEGS",
                    observed_at=now_u,
                )
            )
        # R1-C：接近目标平仓价差
        if (
            inp.close_spread_now is not None
            and inp.close_condition_pct is not None
            and inp.close_spread_now <= inp.close_condition_pct + 0.15
            and not (adverse_dev is not None and adverse_dev >= 2.0)
        ):
            evidences.append(
                GuardianEvidenceItem(
                    rule_code="R1-C",
                    category="anchor",
                    severity="green",
                    title="逼近目标清仓价差",
                    detail=f"当前平仓价差 {inp.close_spread_now:+.2f}% 逼近目标 {inp.close_condition_pct:+.2f}%",
                    source="projection",
                    hit_scope="BOTH_LEGS",
                    observed_at=now_u,
                )
            )

    # 4. R2 资费流血 / 逆风 / 顺风
    if f24_pct is not None:
        r2a = (f24_pct <= -1.50) or (
            f24_pct <= -0.80
            and ((runway_h is not None and runway_h < 18.0) or (adverse_dev is not None and adverse_dev > 0.0))
        )
        if r2a:
            bleed_txt = f"日流血 {bleed_24h_usdt:+.1f} U" if bleed_24h_usdt is not None else ""
            runway_txt = f"，剩余毛利跑道仅 {runway_h:.1f}h" if runway_h is not None else ""
            evidences.append(
                GuardianEvidenceItem(
                    rule_code="R2-A",
                    category="funding",
                    severity="red",
                    title="资费严重流血",
                    detail=f"24h 净费率 {f24_pct:+.2f}%（{bleed_txt}{runway_txt}）".strip("（）"),
                    source="funding",
                    hit_scope="BOTH_LEGS",
                    observed_at=now_u,
                )
            )
        elif (-1.50 < f24_pct <= -0.40) or (runway_h is not None and 18.0 <= runway_h < 36.0):
            bleed_txt = f"日流血 {bleed_24h_usdt:+.1f} U" if bleed_24h_usdt is not None else ""
            runway_txt = f"，跑道 {runway_h:.1f}h" if runway_h is not None else ""
            evidences.append(
                GuardianEvidenceItem(
                    rule_code="R2-B",
                    category="funding",
                    severity="yellow",
                    title="资费持续逆风",
                    detail=f"24h 净费率 {f24_pct:+.2f}% {bleed_txt}{runway_txt}".strip(),
                    source="funding",
                    hit_scope="BOTH_LEGS",
                    observed_at=now_u,
                )
            )
        elif f24_pct >= 0.30:
            earn_txt = f"日净收息 {bleed_24h_usdt:+.1f} U" if bleed_24h_usdt is not None else ""
            evidences.append(
                GuardianEvidenceItem(
                    rule_code="R2-C",
                    category="funding",
                    severity="green",
                    title="资费顺风收息",
                    detail=f"24h 净费率 {f24_pct:+.2f}% {earn_txt}".strip(),
                    source="funding",
                    hit_scope="BOTH_LEGS",
                    observed_at=now_u,
                )
            )

    # 5. 双源去重合并（Event-Intel + 交易所公告）处理 R3 / R2-B(资费规则) / R4(通道公告)
    dedup_evidences: dict[str, GuardianEvidenceItem] = {}

    def _merge_dedup_evidence(ev: GuardianEvidenceItem) -> None:
        key = ev.dedup_key
        if not key:
            evidences.append(ev)
            return
        prev = dedup_evidences.get(key)
        if prev is None:
            dedup_evidences[key] = ev
            return
        merged_src = (
            "event_intel+announcement"
            if {prev.source, ev.source} >= {"event_intel", "announcement"}
            or ("event_intel" in prev.source and "announcement" in ev.source)
            or ("announcement" in prev.source and "event_intel" in ev.source)
            else prev.source
        )
        winner = ev if _sev_rank(ev.severity) > _sev_rank(prev.severity) else prev
        other = prev if winner is ev else ev
        merged = winner.model_copy(
            update={
                "source": merged_src,
                "url": winner.url or other.url,
                "event_time": winner.event_time or other.event_time,
                "detail": winner.detail if winner.detail == other.detail else f"{winner.detail}；{other.detail}"[:360],
                "pushable": winner.pushable or other.pushable,
            }
        )
        dedup_evidences[key] = merged

    pay_state_a = _is_paying_leg(
        leg="A",
        is_spot=(mt_a == MarketType.SPOT),
        rate_pct=inp.funding_rate_a,
        proj_rate_pct=inp.projected_funding_rate_a,
    )
    pay_state_b = _is_paying_leg(
        leg="B",
        is_spot=(mt_b == MarketType.SPOT),
        rate_pct=inp.funding_rate_b,
        proj_rate_pct=inp.projected_funding_rate_b,
    )

    # 实时充提状态索引（用于 R4-⑤ 交叉验真与实时 R4 判定）
    dw_by_leg = {"A": inp.dw_a, "B": inp.dw_b}
    corridor_suspended_a_ei = False
    corridor_suspended_b_ei = False
    corridor_suspended_a_ann = False
    corridor_suspended_b_ann = False
    corridor_resumed_a_by_ann = False
    corridor_resumed_b_by_ann = False
    corridor_ann_meta: dict[str, tuple[str, str, str | None, datetime | None]] = {}

    # 5a. Event-Intel 标记
    for flag in inp.event_intel_flags:
        if flag.code == "EVENT_INTEL_STALE":
            continue
        ev_base = extract_canonical_base_and_multiplier(flag.asset)[0] if flag.asset else base_a
        matches_a = bool(base_a and (not flag.asset or ev_base in _expand_base_keys(base_a)))
        matches_b = bool(base_b and (not flag.asset or ev_base in _expand_base_keys(base_b)))
        if not matches_a and not matches_b:
            continue
        scope = _resolve_hit_scope(
            event_venue=flag.venue,
            matches_a=matches_a,
            matches_b=matches_b,
            canon_a=canon_a,
            canon_b=canon_b,
            prof_a=inp.leg_a_constituents,
            prof_b=inp.leg_b_constituents,
        )
        ev_venue = canonical_exchange_name(flag.venue) or "ALL"
        if flag.code == "DEPEG_FREEZE":
            if scope in ("LONG_LEG", "SHORT_LEG", "BOTH_LEGS"):
                dk = f"{ev_venue}|{ev_base}|depeg_freeze"
                hard_event_keys.add(dk)
                fast_pass_red = True
                _merge_dedup_evidence(
                    GuardianEvidenceItem(
                        rule_code="R3",
                        category="hard_event",
                        severity="red",
                        title=flag.title or "脱锚风控冻结",
                        detail=flag.detail,
                        source="event_intel",
                        hit_scope=scope,
                        match_quality="EXACT_SYMBOL",
                        venue=ev_venue,
                        observed_at=now_u,
                        dedup_key=dk,
                    )
                )
        elif flag.code == "HIP3_GUARDRAIL_HIT":
            # 仅在涉及 HL 腿时生效
            hl_hit_a = (canon_a == "hyperliquid") and matches_a
            hl_hit_b = (canon_b == "hyperliquid") and matches_b
            if hl_hit_a or hl_hit_b:
                hl_scope: GuardianHitScope = (
                    "BOTH_LEGS" if (hl_hit_a and hl_hit_b) else ("LONG_LEG" if hl_hit_a else "SHORT_LEG")
                )
                state_up = (flag.state or ("HIT" if flag.severity == "hard" else "WARNING")).upper()
                is_hard = state_up in ("HIT", "LOCKED", "HALTED") or flag.severity == "hard"
                dk = f"hyperliquid|{ev_base}|hip3_guardrail"
                if is_hard:
                    hard_event_keys.add(dk)
                    fast_pass_red = True
                _merge_dedup_evidence(
                    GuardianEvidenceItem(
                        rule_code="R3" if is_hard else "R3-W",
                        category="hard_event",
                        severity="red" if is_hard else "yellow",
                        title=flag.title or f"HL HIP-3 护栏 ({state_up})",
                        detail=flag.detail,
                        source="event_intel",
                        hit_scope=hl_scope,
                        match_quality="EXACT_SYMBOL",
                        venue="hyperliquid",
                        observed_at=now_u,
                        dedup_key=dk,
                    )
                )
        elif flag.code == "CORRIDOR_SUSPENDED":
            if scope in ("LONG_LEG", "BOTH_LEGS"):
                corridor_suspended_a_ei = True
                corridor_ann_meta.setdefault(
                    "A_suspend",
                    (flag.title or "A 腿通道受限", flag.detail, None, now_u),
                )
            if scope in ("SHORT_LEG", "BOTH_LEGS"):
                corridor_suspended_b_ei = True
                corridor_ann_meta.setdefault(
                    "B_suspend",
                    (flag.title or "B 腿通道受限", flag.detail, None, now_u),
                )
        elif flag.code == "FUNDING_CAP_CHANGE":
            if scope in ("LONG_LEG", "SHORT_LEG", "BOTH_LEGS"):
                hits_paying = (
                    (scope in ("LONG_LEG", "BOTH_LEGS") and pay_state_a == "paying")
                    or (scope in ("SHORT_LEG", "BOTH_LEGS") and pay_state_b == "paying")
                )
                hits_receiving_only = (
                    not hits_paying
                    and (
                        (scope == "LONG_LEG" and pay_state_a == "receiving")
                        or (scope == "SHORT_LEG" and pay_state_b == "receiving")
                        or (scope == "BOTH_LEGS" and pay_state_a == "receiving" and pay_state_b == "receiving")
                    )
                )
                dk = f"{ev_venue}|{ev_base}|funding_rule"
                _merge_dedup_evidence(
                    GuardianEvidenceItem(
                        rule_code="R2-B" if not hits_receiving_only else "R2-INFO",
                        category="funding",
                        severity="green" if hits_receiving_only else "yellow",
                        title=flag.title or "资费参数异动",
                        detail=flag.detail,
                        source="event_intel",
                        hit_scope=scope,
                        match_quality="EXACT_SYMBOL",
                        venue=ev_venue,
                        observed_at=now_u,
                        dedup_key=dk,
                        pushable=not hits_receiving_only,
                    )
                )
        elif flag.code == "CORP_ACTION_DIVIDEND":
            if scope in ("LONG_LEG", "SHORT_LEG", "BOTH_LEGS"):
                is_split = bool(_SPLIT_SWAP_KEYWORDS_RE.search(f"{flag.title} {flag.detail}"))
                dk = f"{ev_venue}|{ev_base}|{'split_swap' if is_split else 'corp_action'}"
                if is_split:
                    hard_event_keys.add(dk)
                    fast_pass_red = True
                _merge_dedup_evidence(
                    GuardianEvidenceItem(
                        rule_code="R3" if is_split else "R3-W",
                        category="hard_event",
                        severity="red" if is_split else "yellow",
                        title=flag.title or "公司行动窗口",
                        detail=flag.detail,
                        source="event_intel",
                        hit_scope=scope,
                        match_quality="EXACT_SYMBOL",
                        venue=ev_venue,
                        observed_at=now_u,
                        dedup_key=dk,
                    )
                )

    # 5b. 交易所公告四重防噪 + 时间衰减 + 双源去重
    for ann in inp.announcements:
        if _is_announcement_filtered_noise(ann):
            continue
        cat = classify_announcement_category(ann)
        if cat is None:
            continue

        # 时间衰减（§3.4）
        ev_dt = _as_utc(ann.event_time)
        pub_dt = _as_utc(ann.published_at)
        residual_only = False
        if ev_dt is not None:
            after_s = (now_u - ev_dt).total_seconds()
            if after_s > 72 * 3600:
                continue
            if after_s > 24 * 3600:
                residual_only = True
        elif pub_dt is not None:
            age_s = (now_u - pub_dt).total_seconds()
            if age_s > 48 * 3600:
                continue

        mq_a = _match_announcement_to_leg(
            ann,
            leg_base=base_a,
            leg_mult=mult_a,
            leg_raw_symbol=inp.raw_symbol_a,
            leg_symbol=inp.symbol_a,
            leg_is_hip3_equity=hip3_a,
        )
        mq_b = _match_announcement_to_leg(
            ann,
            leg_base=base_b,
            leg_mult=mult_b,
            leg_raw_symbol=inp.raw_symbol_b,
            leg_symbol=inp.symbol_b,
            leg_is_hip3_equity=hip3_b,
        )
        if mq_a is None and mq_b is None:
            continue

        # 市场 scope 校核（仅对 delisting 严格按现货/合约隔离；其余事件按标的/所生效）
        ann_scope = _announcement_market_scope(ann)
        matches_a = mq_a is not None and (cat != "delisting" or _scope_matches_market_type(ann_scope, mt_a))
        matches_b = mq_b is not None and (cat != "delisting" or _scope_matches_market_type(ann_scope, mt_b))
        if not matches_a and not matches_b:
            # 若仅因 scope 不匹配（如持仓是合约、公告是现货下架），检查是否命中主锚成分所
            ev_ex = canonical_exchange_name(ann.exchange)
            if cat == "delisting" and ev_ex and _constituent_venue_weight(ev_ex, inp.leg_a_constituents, inp.leg_b_constituents) >= 20.0:
                hit_scope: GuardianHitScope = "ANCHOR_CONSTITUENT_VENUE"
            else:
                continue
        else:
            hit_scope = _resolve_hit_scope(
                event_venue=ann.exchange,
                matches_a=matches_a,
                matches_b=matches_b,
                canon_a=canon_a,
                canon_b=canon_b,
                prof_a=inp.leg_a_constituents,
                prof_b=inp.leg_b_constituents,
            )

        mq_order = {"EXACT_SYMBOL": 3, "BASE_WITH_CONTEXT": 2, "BASE_ONLY": 1}
        matched_mqs = [m for m, ok in ((mq_a, matches_a), (mq_b, matches_b)) if m is not None and ok]
        if not matched_mqs:
            matched_mqs = [m for m in (mq_a, mq_b) if m is not None]
        best_mq: GuardianMatchQuality = max(matched_mqs, key=lambda x: mq_order[x])
        matched_base = base_a if matches_a else base_b
        ev_venue = canonical_exchange_name(ann.exchange) or "ALL"
        title_show = (ann.title_zh or ann.title or "").strip()[:120]

        if hit_scope == "EXTERNAL_INFO":
            _merge_dedup_evidence(
                GuardianEvidenceItem(
                    rule_code="INFO",
                    category=cat,
                    severity="info",
                    title=f"[外所参考] {title_show}",
                    detail=f"{ann.exchange} 外部公告（零评分参考）",
                    source="announcement",
                    hit_scope="EXTERNAL_INFO",
                    match_quality=best_mq,
                    venue=ev_venue,
                    observed_at=pub_dt,
                    event_time=ev_dt,
                    url=ann.url,
                    dedup_key=f"{ev_venue}|{matched_base}|{cat}|ext",
                    pushable=False,
                )
            )
            continue

        if cat in ("delisting", "split_swap"):
            dk = f"{ev_venue}|{matched_base}|{cat}"
            if hit_scope == "ANCHOR_CONSTITUENT_VENUE":
                _merge_dedup_evidence(
                    GuardianEvidenceItem(
                        rule_code="R3-W",
                        category="hard_event",
                        severity="yellow",
                        title=f"主锚成分所硬事件：{title_show}",
                        detail=f"权重 ≥20% 成分所 {ev_venue} 发布{('下架' if cat == 'delisting' else '拆合/换币')}公告",
                        source="announcement",
                        hit_scope="ANCHOR_CONSTITUENT_VENUE",
                        match_quality=best_mq,
                        venue=ev_venue,
                        observed_at=pub_dt,
                        event_time=ev_dt,
                        url=ann.url,
                        dedup_key=dk,
                    )
                )
            elif best_mq == "BASE_ONLY" or residual_only:
                reason_tag = "模糊匹配封顶🟡" if best_mq == "BASE_ONLY" else "生效后残余观察"
                _merge_dedup_evidence(
                    GuardianEvidenceItem(
                        rule_code="R3-W",
                        category="hard_event",
                        severity="yellow",
                        title=title_show,
                        detail=f"{ev_venue} 公告命中持仓腿（{reason_tag}）",
                        source="announcement",
                        hit_scope=hit_scope,
                        match_quality=best_mq,
                        venue=ev_venue,
                        observed_at=pub_dt,
                        event_time=ev_dt,
                        url=ann.url,
                        dedup_key=dk,
                    )
                )
            else:
                # D3 冻结：不论距生效多久一律直判 🔴（若显式设 hard_event_always_red=False 且 >=48h 才降 🟡）
                is_red = inp.hard_event_always_red or (
                    ev_dt is None or (ev_dt - now_u).total_seconds() < 48 * 3600
                )
                if is_red:
                    hard_event_keys.add(dk)
                    fast_pass_red = True
                _merge_dedup_evidence(
                    GuardianEvidenceItem(
                        rule_code="R3" if is_red else "R3-W",
                        category="hard_event",
                        severity="red" if is_red else "yellow",
                        title=title_show,
                        detail=f"{ev_venue} {'下架' if cat == 'delisting' else '拆合股/换币'}硬公告直击持仓腿",
                        source="announcement",
                        hit_scope=hit_scope,
                        match_quality=best_mq,
                        venue=ev_venue,
                        observed_at=pub_dt,
                        event_time=ev_dt,
                        url=ann.url,
                        dedup_key=dk,
                    )
                )
        elif cat == "funding_rule" and hit_scope in ("LONG_LEG", "SHORT_LEG", "BOTH_LEGS"):
            hits_paying = (
                (hit_scope in ("LONG_LEG", "BOTH_LEGS") and pay_state_a == "paying")
                or (hit_scope in ("SHORT_LEG", "BOTH_LEGS") and pay_state_b == "paying")
            )
            hits_receiving_only = (
                not hits_paying
                and (
                    (hit_scope == "LONG_LEG" and pay_state_a == "receiving")
                    or (hit_scope == "SHORT_LEG" and pay_state_b == "receiving")
                    or (hit_scope == "BOTH_LEGS" and pay_state_a == "receiving" and pay_state_b == "receiving")
                )
            )
            dk = f"{ev_venue}|{matched_base}|funding_rule"
            _merge_dedup_evidence(
                GuardianEvidenceItem(
                    rule_code="R2-B" if not hits_receiving_only else "R2-INFO",
                    category="funding",
                    severity="green" if hits_receiving_only else "yellow",
                    title=title_show,
                    detail=f"{ev_venue} 资费规则公告命中{'收费腿（顺风参考）' if hits_receiving_only else '付费腿'}",
                    source="announcement",
                    hit_scope=hit_scope,
                    match_quality=best_mq,
                    venue=ev_venue,
                    observed_at=pub_dt,
                    event_time=ev_dt,
                    url=ann.url,
                    dedup_key=dk,
                    pushable=not hits_receiving_only,
                )
            )
        elif cat == "corridor_suspend" and hit_scope in ("LONG_LEG", "SHORT_LEG", "BOTH_LEGS"):
            text_all = _announcement_text(ann)
            mentions_dep = bool(_DEPOSIT_MENTION_RE.search(text_all))
            mentions_wdr = bool(_WITHDRAW_MENTION_RE.search(text_all))
            if not mentions_dep and not mentions_wdr:
                mentions_dep = mentions_wdr = True
            older_6h = pub_dt is not None and (now_u - pub_dt).total_seconds() > 6 * 3600

            for leg_key, scoped, check_dep, check_wdr in (
                ("A", hit_scope in ("LONG_LEG", "BOTH_LEGS"), False, mentions_wdr),
                ("B", hit_scope in ("SHORT_LEG", "BOTH_LEGS"), mentions_dep, False),
            ):
                if not scoped or (not check_dep and not check_wdr):
                    continue
                dw_live = dw_by_leg[leg_key]
                # R4-⑤：公告暂停但实时 API 已确认恢复且发布 >6h -> 降为历史参考
                live_restored = (
                    older_6h
                    and dw_live is not None
                    and dw_live.query_status == "ok"
                    and (
                        (check_dep and dw_live.deposit_state == "enabled")
                        or (check_wdr and dw_live.withdraw_state == "enabled")
                    )
                )
                if live_restored:
                    _merge_dedup_evidence(
                        GuardianEvidenceItem(
                            rule_code="R4-HIST",
                            category="corridor",
                            severity="info",
                            title=f"[历史参考] {title_show}",
                            detail=f"公告发布已超 6h，且实时充提 API 已确认 {ev_venue} 恢复正常",
                            source="announcement",
                            hit_scope="LONG_LEG" if leg_key == "A" else "SHORT_LEG",
                            match_quality=best_mq,
                            venue=ev_venue,
                            observed_at=pub_dt,
                            url=ann.url,
                            dedup_key=f"{ev_venue}|{matched_base}|corridor_hist_{leg_key}",
                            pushable=False,
                        )
                    )
                else:
                    if leg_key == "A":
                        corridor_suspended_a_ann = True
                        corridor_ann_meta["A_suspend"] = (title_show, f"{ev_venue} 暂停充提公告", ann.url, pub_dt)
                    else:
                        corridor_suspended_b_ann = True
                        corridor_ann_meta["B_suspend"] = (title_show, f"{ev_venue} 暂停充提公告", ann.url, pub_dt)
        elif cat == "corridor_resume" and hit_scope in ("LONG_LEG", "SHORT_LEG", "BOTH_LEGS"):
            text_all = _announcement_text(ann)
            if _DEPOSIT_MENTION_RE.search(text_all) or not _WITHDRAW_MENTION_RE.search(text_all):
                if hit_scope in ("LONG_LEG", "BOTH_LEGS"):
                    corridor_resumed_a_by_ann = True
                    corridor_ann_meta["A_resume"] = (title_show, f"{ev_venue} 恢复充币公告", ann.url, pub_dt)
                if hit_scope in ("SHORT_LEG", "BOTH_LEGS"):
                    corridor_resumed_b_by_ann = True
                    corridor_ann_meta["B_resume"] = (title_show, f"{ev_venue} 恢复充币公告", ann.url, pub_dt)
        elif cat == "index_change" and hit_scope in ("LONG_LEG", "SHORT_LEG", "BOTH_LEGS"):
            _merge_dedup_evidence(
                GuardianEvidenceItem(
                    rule_code="INFO",
                    category="index_change",
                    severity="yellow" if best_mq != "BASE_ONLY" else "info",
                    title=title_show,
                    detail=f"{ev_venue} 指数成分/价格调整公告",
                    source="announcement",
                    hit_scope=hit_scope,
                    match_quality=best_mq,
                    venue=ev_venue,
                    observed_at=pub_dt,
                    event_time=ev_dt,
                    url=ann.url,
                    dedup_key=f"{ev_venue}|{matched_base}|index_change",
                    pushable=(best_mq != "BASE_ONLY"),
                )
            )

    # 6. R4 充提方向效应（综合实时 DW + Event-Intel + 公告，按物理坐标系方向判定）
    dw_a_ok = inp.dw_a is not None and inp.dw_a.query_status == "ok"
    dw_b_ok = inp.dw_b is not None and inp.dw_b.query_status == "ok"

    b_deposit_closed = (
        (dw_b_ok and inp.dw_b.deposit_state == "disabled")  # type: ignore[union-attr]
        or corridor_suspended_b_ei
        or corridor_suspended_b_ann
    )
    a_withdraw_closed = (mt_a == MarketType.SPOT) and (
        (dw_a_ok and inp.dw_a.withdraw_state == "disabled")  # type: ignore[union-attr]
        or corridor_suspended_a_ei
        or corridor_suspended_a_ann
    )
    b_deposit_resumed = (dw_b_ok and inp.dw_b.deposit_just_resumed) or corridor_resumed_b_by_ann  # type: ignore[union-attr]
    a_deposit_resumed = (dw_a_ok and inp.dw_a.deposit_just_resumed) or corridor_resumed_a_by_ann  # type: ignore[union-attr]

    # R4-①：B 充币关 且 B 偏贵 >= +2%
    if b_deposit_closed and inp.close_spread_now is not None and inp.close_spread_now >= 2.0:
        sev_r4_1: Literal["red", "yellow"] = "red" if (adverse_dev is not None and adverse_dev >= 2.0) else "yellow"
        meta = corridor_ann_meta.get("B_suspend")
        if corridor_suspended_b_ei and corridor_suspended_b_ann:
            src = "event_intel+announcement"
        elif dw_b_ok and inp.dw_b.deposit_state == "disabled":  # type: ignore[union-attr]
            src = "dw_live"
        elif corridor_suspended_b_ei:
            src = "event_intel"
        else:
            src = "announcement"
        _merge_dedup_evidence(
            GuardianEvidenceItem(
                rule_code="R4",
                category="corridor",
                severity=sev_r4_1,
                title=f"空腿 {canon_b} 充币关闭且处于高溢价",
                detail=f"B 腿偏贵 {inp.close_spread_now:+.2f}% 且 {canon_b} 充币关闭，外部现货无法搬砖压价（逆向偏离 {adverse_dev if adverse_dev is not None else 0.0:+.2f}%）",
                source=src,
                hit_scope="SHORT_LEG",
                venue=canon_b,
                observed_at=meta[3] if meta else now_u,
                url=meta[2] if meta else None,
                dedup_key=f"{canon_b}|{base_b}|corridor",
            )
        )

    # R4-②：A(现货) 提币关 且 A 偏贱（A < B 即 close_spread_now >= +2%）
    if a_withdraw_closed and inp.close_spread_now is not None and inp.close_spread_now >= 2.0:
        sev_r4_2: Literal["red", "yellow"] = "red" if (adverse_dev is not None and adverse_dev >= 2.0) else "yellow"
        meta = corridor_ann_meta.get("A_suspend")
        if corridor_suspended_a_ei and corridor_suspended_a_ann:
            src = "event_intel+announcement"
        elif dw_a_ok and inp.dw_a.withdraw_state == "disabled":  # type: ignore[union-attr]
            src = "dw_live"
        elif corridor_suspended_a_ei:
            src = "event_intel"
        else:
            src = "announcement"
        _merge_dedup_evidence(
            GuardianEvidenceItem(
                rule_code="R4",
                category="corridor",
                severity=sev_r4_2,
                title=f"多腿现货 {canon_a} 提币关闭且偏贱",
                detail=f"A 腿相对偏贱（平仓价差 {inp.close_spread_now:+.2f}%）且 {canon_a} 提币关闭，搬砖筹码受阻",
                source=src,
                hit_scope="LONG_LEG",
                venue=canon_a,
                observed_at=meta[3] if meta else now_u,
                url=meta[2] if meta else None,
                dedup_key=f"{canon_a}|{base_a}|corridor_wdr",
            )
        )

    # R4-③：B 偏贵 >= +3% 时 B 充币恢复 -> 🟢
    if b_deposit_resumed and inp.close_spread_now is not None and inp.close_spread_now >= 3.0:
        meta = corridor_ann_meta.get("B_resume")
        _merge_dedup_evidence(
            GuardianEvidenceItem(
                rule_code="R4",
                category="corridor",
                severity="green",
                title=f"空腿 {canon_b} 充币恢复（利好价差收敛）",
                detail=f"B 腿高溢价 {inp.close_spread_now:+.2f}% 下 {canon_b} 恢复充币，搬砖盘将压低 B 腿溢价",
                source="dw_live" if (dw_b_ok and inp.dw_b.deposit_just_resumed) else "announcement",  # type: ignore[union-attr]
                hit_scope="SHORT_LEG",
                venue=canon_b,
                observed_at=meta[3] if meta else now_u,
                url=meta[2] if meta else None,
                dedup_key=f"{canon_b}|{base_b}|corridor_resume",
            )
        )

    # R4-④：A 偏贵 >= 3%（close_spread_now <= -3%）时 A 充币恢复 -> 🔴（单拍直通）
    if a_deposit_resumed and inp.close_spread_now is not None and inp.close_spread_now <= -3.0:
        meta = corridor_ann_meta.get("A_resume")
        fast_pass_red = True
        _merge_dedup_evidence(
            GuardianEvidenceItem(
                rule_code="R4",
                category="corridor",
                severity="red",
                title=f"多腿 {canon_a} 高溢价下充币恢复（砸盘逆风）",
                detail=f"A 腿偏贵（平仓价差 {inp.close_spread_now:+.2f}%）下 {canon_a} 恢复充币，多腿溢价将遭集中抛压砸穿",
                source="dw_live" if (dw_a_ok and inp.dw_a.deposit_just_resumed) else "announcement",  # type: ignore[union-attr]
                hit_scope="LONG_LEG",
                venue=canon_a,
                observed_at=meta[3] if meta else now_u,
                url=meta[2] if meta else None,
                dedup_key=f"{canon_a}|{base_a}|corridor_resume",
            )
        )

    evidences.extend(dedup_evidences.values())

    # 7. R5 执行防线（爆仓、单腿归零、名义失衡、现货退路墙）
    liq_lvl = (inp.liq_level or "unknown").strip().lower()
    if liq_lvl in ("danger", "breached", "critical"):
        dist_txt = f"距强平 {inp.worst_liq_dist_pct:.1f}%" if inp.worst_liq_dist_pct is not None else f"档位 {liq_lvl}"
        evidences.append(
            GuardianEvidenceItem(
                rule_code="R5",
                category="exec_guard",
                severity="red",
                title="强平缓冲告警（LiqRisk 联防）",
                detail=f"爆仓风险监控处于 {liq_lvl}（{dist_txt}），推送由 LiqRisk 独立负责防双响",
                source="liq_risk",
                hit_scope="BOTH_LEGS",
                observed_at=now_u,
                pushable=False,
            )
        )
    elif liq_lvl == "warn":
        dist_txt = f"距强平 {inp.worst_liq_dist_pct:.1f}%" if inp.worst_liq_dist_pct is not None else "warn"
        evidences.append(
            GuardianEvidenceItem(
                rule_code="R5",
                category="exec_guard",
                severity="yellow",
                title="强平缓冲预警（LiqRisk 联防）",
                detail=f"爆仓风险监控处于 warn（{dist_txt}），推送由 LiqRisk 独立负责防双响",
                source="liq_risk",
                hit_scope="BOTH_LEGS",
                observed_at=now_u,
                pushable=False,
            )
        )

    # R5-②：单腿归零 / 名义失衡
    has_a = inp.qty_a > 0.0
    has_b = inp.qty_b > 0.0
    if inp.holding and (has_a != has_b):
        zero_leg = "A(多腿)" if not has_a else "B(空腿)"
        evidences.append(
            GuardianEvidenceItem(
                rule_code="R5",
                category="exec_guard",
                severity="red",
                title="单腿裸敞口（另一腿持仓归零）",
                detail=f"{zero_leg} 持仓为 0，仅剩单边裸敞口，禁止一键平仓，请立即人工核查交易所实盘！",
                source="projection",
                hit_scope="LONG_LEG" if has_a else "SHORT_LEG",
                observed_at=now_u,
                pushable=True,
            )
        )
    elif inp.holding and has_a and has_b and notional_imbalance_pct is not None and notional_imbalance_pct > 20.0:
        eff_streak = inp.imbalance_streak + 1
        sev_imb: Literal["red", "yellow"] = "red" if eff_streak >= 2 else "yellow"
        evidences.append(
            GuardianEvidenceItem(
                rule_code="R5",
                category="exec_guard",
                severity=sev_imb,
                title=f"双腿名义严重失衡（差 {notional_imbalance_pct:.1f}%）",
                detail=f"多腿 {inp.leg_a_notional:.1f}U vs 空腿 {inp.leg_b_notional:.1f}U（连续第 {eff_streak} 拍 >20%）",
                source="projection",
                hit_scope="BOTH_LEGS",
                observed_at=now_u,
                pushable=True,
            )
        )

    # R5-③：现货退路限价墙
    spot_sev = (inp.spot_exit_limit_severity or "").strip().lower()
    if spot_sev in ("danger", "critical"):
        evidences.append(
            GuardianEvidenceItem(
                rule_code="R5",
                category="exec_guard",
                severity="red",
                title="现货平仓退路触及限价墙",
                detail=inp.spot_exit_limit_brief or f"现货退路限价风险处于 {spot_sev}，请勿先平合约单",
                source="liq_risk",
                hit_scope="LONG_LEG" if mt_a == MarketType.SPOT else "SHORT_LEG",
                observed_at=now_u,
                pushable=False,
            )
        )
    elif spot_sev == "warn":
        evidences.append(
            GuardianEvidenceItem(
                rule_code="R5",
                category="exec_guard",
                severity="yellow",
                title="现货平仓退路逼近限价墙",
                detail=inp.spot_exit_limit_brief or "现货退路限价余量收窄",
                source="liq_risk",
                hit_scope="LONG_LEG" if mt_a == MarketType.SPOT else "SHORT_LEG",
                observed_at=now_u,
                pushable=False,
            )
        )

    # 7.1 Huice v2.3 m01 持仓永续腿 <= 12h 下架无条件清仓红警
    if (
        inp.holding
        and inp.hours_to_route_perp_delist is not None
        and isfinite(inp.hours_to_route_perp_delist)
    ):
        from app.services.huice_v23.m01_delisting_and_micro_event_guard import (
            evaluate_delisting_route_policy,
        )

        delist_v = evaluate_delisting_route_policy(
            delist_kind="TRUE_PERP_DELIST",
            on_route_leg=True,
            hit_exchanges={canon_a, canon_b},
            hours_to_delist=float(inp.hours_to_route_perp_delist),
            minutes_since_notice=60.0,
            idx_div_bp=0.0,
            abs_initial_spread_bp=0.0,
            has_holding=True,
        )
        if delist_v.code == "FORCE_EXIT_PRE_DELIST_12H":
            fast_pass_red = True
            hard_event_keys.add("FORCE_EXIT_PRE_DELIST_12H")
            evidences.append(
                GuardianEvidenceItem(
                    rule_code="R1-DELIST-12H",
                    category="delisting",
                    severity="red",
                    title="持仓永续腿距下架 ≤12h（无条件清仓）",
                    detail=delist_v.detail,
                    source="announcement",
                    hit_scope="BOTH_LEGS",
                    observed_at=now_u,
                    pushable=True,
                )
            )

    # 7.2 Huice v2.3 m09 持仓退出护栏：R6-MODE2-FADE / R7-MODE3-SLOWLEG / R8-S4-CAP / R8-S2B-SQUEEZE
    if inp.holding:
        from app.services.huice_v23.m09_guardian_r6_r7_r8_and_feedback_loop import (
            GuardianEvalInputV23,
            evaluate_v23_post_entry_exit_rules,
        )

        v23_items, v23_fast_red = evaluate_v23_post_entry_exit_rules(
            inp=GuardianEvalInputV23(
                holding=inp.holding,
                pair_type=inp.pair_type,
                is_spot_a=(mt_a == MarketType.SPOT),
                is_spot_b=(mt_b == MarketType.SPOT),
                canon_a=canon_a,
                canon_b=canon_b,
                funding_interval_h_a=inp.funding_interval_h_a,
                funding_interval_h_b=inp.funding_interval_h_b,
                opened_at_ms=inp.opened_at_ms,
                locked_first_settle_ms=inp.locked_first_settle_ms,
                open_signal_strategy=inp.open_signal_strategy,
                open_signal_trigger_mode=inp.open_signal_trigger_mode,
                interval_transition_a_phase=inp.interval_transition_a_phase,
                interval_transition_a_switch_at_ms=inp.interval_transition_a_switch_at_ms,
                interval_transition_b_phase=inp.interval_transition_b_phase,
                interval_transition_b_switch_at_ms=inp.interval_transition_b_switch_at_ms,
                adverse_60m_min_pct=inp.adverse_60m_min_pct,
                adverse_60m_peak_pct=inp.adverse_60m_peak_pct,
                adverse_60m_span_minutes=inp.adverse_60m_span_minutes,
                peak_hourly_net_fr_pct=inp.peak_hourly_net_fr_pct,
            ),
            f24_pct=f24_pct,
            adverse_dev=adverse_dev,
            now_ms=now_ms,
        )
        if v23_fast_red:
            fast_pass_red = True
        for v_item in v23_items:
            if v_item.severity == "red":
                hard_event_keys.add(v_item.rule_code)
            evidences.append(
                GuardianEvidenceItem(
                    rule_code=v_item.rule_code,
                    category="funding" if v_item.rule_code.startswith(("R6", "R7")) else "exec_guard",
                    severity="red" if v_item.severity == "red" else "yellow",
                    title=v_item.title,
                    detail=v_item.detail,
                    source="huice_v23_m09",
                    hit_scope="BOTH_LEGS",
                    observed_at=now_u,
                    pushable=True,
                )
            )

    # 8. 排序证据链 & 聚合结论（§3.4 Fail-Closed）
    evidences.sort(key=lambda e: (-_sev_rank(e.severity), e.rule_code, e.title))
    scored = [e for e in evidences if e.hit_scope != "EXTERNAL_INFO" and e.severity != "info"]
    has_red = any(e.severity == "red" for e in scored)
    has_yellow = any(e.severity == "yellow" for e in scored)
    has_green = any(e.severity == "green" for e in scored)

    if has_red:
        verdict: GuardianVerdict = "EXIT_NOW"
        severity: GuardianSeverity = "red"
        data_degraded = critical_incomplete
    elif has_yellow:
        verdict = "WATCH_REDUCE"
        severity = "yellow"
        data_degraded = critical_incomplete
    elif critical_incomplete:
        verdict = "DATA_INCOMPLETE"
        severity = "incomplete"
        data_degraded = True
    elif has_green:
        verdict = "FAVORABLE_HOLD"
        severity = "green"
        data_degraded = False
    else:
        verdict = "NEUTRAL_HOLD"
        severity = "neutral"
        data_degraded = False

    # 区分仅展示 vs 可推送定级（防止 R5 liq_risk / spot_exit_limit 与 LiqRisk 双响）
    pushable_scored = [e for e in scored if e.pushable]
    if any(e.severity == "red" for e in pushable_scored):
        pushable_verdict: GuardianVerdict = "EXIT_NOW"
    elif any(e.severity == "yellow" for e in pushable_scored):
        pushable_verdict = "WATCH_REDUCE"
    elif critical_incomplete and not has_red and not has_yellow:
        pushable_verdict = "DATA_INCOMPLETE"
    elif has_green and not has_red and not has_yellow:
        pushable_verdict = "FAVORABLE_HOLD"
    else:
        pushable_verdict = "NEUTRAL_HOLD"

    primary_ev = scored[0] if scored else None
    primary_rule = primary_ev.rule_code if primary_ev is not None else ("R0" if critical_incomplete else "")
    primary_reason = (
        primary_ev.title
        if primary_ev is not None
        else (critical_degraded_reasons[0] if critical_degraded_reasons else "双腿指数、资费与事件均平稳")
    )

    headline_map: dict[GuardianVerdict, str] = {
        "EXIT_NOW": "🔴 建议立即安全平仓撤离",
        "WATCH_REDUCE": "🟡 警戒观察 / 择机减仓止盈",
        "FAVORABLE_HOLD": "🟢 顺风利好，可继续持有",
        "NEUTRAL_HOLD": "⚪ 暂无显著事件，常规持有",
        "DATA_INCOMPLETE": "⚪ 关键数据源缺失/陈旧（Fail-Closed）",
    }
    if verdict == "EXIT_NOW":
        action_detail = f"主因[{primary_rule}]：{primary_ev.detail if primary_ev else primary_reason}。建议核对盘口后使用「一键安全平仓」锁禁开并清仓。"
    elif verdict == "WATCH_REDUCE":
        action_detail = f"主因[{primary_rule}]：{primary_ev.detail if primary_ev else primary_reason}。请密切关注价差与资费变化，必要时提前减仓。"
    elif verdict == "DATA_INCOMPLETE":
        action_detail = "；".join(critical_degraded_reasons) + "。关键数据未齐全前不给出安全持有结论。"
    elif verdict == "FAVORABLE_HOLD":
        action_detail = f"{primary_ev.detail if primary_ev else '当前处于顺风窗口'}，可按既定目标清仓条件等待止盈。"
    else:
        action_detail = "指数成分、资金费率、公告及执行防线均未检出异常。"

    all_degraded = tuple([*critical_degraded_reasons, *non_critical_degraded_reasons])

    leg_a_view = _build_leg_constituent_view(
        leg="A",
        side="long",
        raw_exchange=inp.buy_ex,
        canon_exchange=canon_a,
        is_gc_route=is_gc_a,
        symbol=inp.raw_symbol_a or inp.symbol_a or "",
        profile=inp.leg_a_constituents,
    )
    leg_b_view = _build_leg_constituent_view(
        leg="B",
        side="short",
        raw_exchange=inp.sell_ex,
        canon_exchange=canon_b,
        is_gc_route=is_gc_b,
        symbol=inp.raw_symbol_b or inp.symbol_b or "",
        profile=inp.leg_b_constituents,
    )

    safe_close_hint = GuardianSafeCloseHint(
        eligible=inp.safe_close_eligible,
        block_code=inp.safe_close_block_code,
        block_reason=inp.safe_close_block_reason,
        recommended_buffer_pct=rec_buf,
        max_buffer_pct=float(inp.safe_close_max_buffer_pct),
        active_safe_close_status=inp.active_safe_close_status,
        hygiene_message=inp.hygiene_message,
    )

    return GuardianEvalOutput(
        card_id=inp.card_id,
        card_name=inp.card_name,
        holding=inp.holding,
        verdict=verdict,
        severity=severity,
        action_headline=headline_map[verdict],
        action_detail=action_detail,
        primary_rule=primary_rule,
        primary_reason=primary_reason,
        data_degraded=data_degraded,
        degraded_reasons=all_degraded,
        anchor_severed=anchor_severed,
        anchor_severed_reasons=tuple(anchor_reasons),
        leg_a_view=leg_a_view,
        leg_b_view=leg_b_view,
        accounting=accounting,
        evidences=tuple(evidences),
        source_health=tuple(source_health),
        safe_close=safe_close_hint,
        fast_pass_red=fast_pass_red,
        pushable_verdict=pushable_verdict,
        hard_event_keys=tuple(sorted(hard_event_keys)),
        evaluated_at_ms=now_ms,
    )
