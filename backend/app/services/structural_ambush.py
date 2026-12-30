"""#T068 结构埋伏池（A+B 双剧本 + 方向性溢价优势 + 双重删失建模 + 有界增量调度）。

核心硬约束（严格对齐冻结蓝图 §§2–7 & §10）：
- 零 DB 迁移、零新增外部 REST 采集权重、零自动改卡、默认零推送；
- 息差 C_h 一律采用实测 funding_rate_pct / funding_next_rate_pct ÷ funding_interval_hours，严禁由溢价推导资费；
- 全部 6 个有界容器显式登记于 app.runtime.cache_census:SERVICE_PATHS，禁持 MarketSnapshot / PublishedSnapshot 引用；
- 历史水合使用 (id) 键集分页 + NOT EXISTS(market_invalid_opportunities) 作废过滤，直连 app.state.db，严禁事件循环 JSON 解析；
- 所有 executable 剧本在产出前必经 build_authoritative_paused_pair() dry-run 后置断言；
- 剧本 A 支持已拍板负门票（-0.65% <= S_exec,A < 0 -> disable_close=True + REVERSE_FUNDING_CAPTURE）；
- 剧本 B 支持同路线 3 档 stepOpen（30/30/40 且严禁 stepClose），朝向仅取自历史波峰方向、不看 s_now 符号。
"""
from __future__ import annotations

from array import array
import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import logging
import math
from math import isfinite, log2, tanh
import re
import time
from typing import Any, Literal

from app.models.market import MarketSnapshot, MarketType
from app.models.structural_ambush import (
    AmbushBoardResponse,
    AmbushBoardSummary,
    AmbushCapSource,
    AmbushCloseBasis,
    AmbushCrackView,
    AmbushIndexView,
    AmbushInvalidationView,
    AmbushLegView,
    AmbushLockKind,
    AmbushPairItem,
    AmbushPairLegsView,
    AmbushPlanStatus,
    AmbushPlanView,
    AmbushPremSource,
    AmbushStage,
    AmbushStepOpenPrefill,
    AmbushStepOpenTier,
    AmbushTierView,
    AmbushToxicView,
    AmbushVolcanoView,
)
from app.runtime.supervisor import beat
from app.services.arb_regime_analyzer import (
    _market_pf_key,
    resolve_leg_premium_pct,
)
from app.services.astro_drafts import build_authoritative_paused_pair
from app.services.liq_stress_model import extract_canonical_base_and_multiplier
from app.services.triage_equilibrium import _formula_unclamped_steady_rate_pct
from app.models.settings import canonical_triage_route_key

logger = logging.getLogger(__name__)

STRUCTURAL_AMBUSH_TASK_NAME = "structural-ambush-loop"

# 桶与容量上限（严格遵守 1 GiB 宿主机 <= 5.8 MiB 满载硬顶）
BUCKET_SECONDS = 300  # 5m
WINDOW_BUCKETS = 864  # 72h / 5m
LIVE_RING_BUCKETS = 288  # 24h / 5m
HISTORY_RETENTION_HOURS = 72
HISTORY_PAGE_LIMIT = 2000
PERCENT_SCALE = 10_000.0
Q01_SCALE = 100  # 0.01% 量化（array('H') 支持 0..655.35%）

MAX_TRACKED_ROUTES = 768
MAX_LIVE_RINGS = 160  # 80 对 × 2 方向
MAX_OUTCOME_STATS = 1024
MAX_OPP_ROUTE_MAP = 8192
MAX_AMBUSH_POOL_ITEMS = 80
MAX_CRACKS_BY_ROUTE = 512
MAX_PEAKS_PER_ROUTE = 64
MAX_HL_SAMPLES_PER_LEG = 96

DEFAULT_HYDRATE_DELAY_SECONDS = 45.0
DEFAULT_POLL_INTERVAL_SECONDS = 60.0
DEFAULT_POLL_OFFSET_SECONDS = 23.0
DEFAULT_KEEP_TOP_N = 100
DEFAULT_MIN_OPEN_SPREAD_PCT = 0.50

MIN_VOLUME_CRYPTO_USDT = 1_000_000.0
MIN_VOLUME_HIP3_USDT = 500_000.0
MAX_HIP3_BOOK_SPREAD_PCT = 0.35

DEFAULT_FEE_FF_PCT = 0.18
DEFAULT_FEE_SF_PCT = 0.24
DEFAULT_SLIPPAGE_FALLBACK_PCT = 0.06
DEFAULT_AMBUSH_NOTIONAL_USDT = 500.0
DEFAULT_DRAFT_MAX_TRADE_USDT = 300.0
DEFAULT_DRAFT_MIN_NOTIONAL = 15.0
DEFAULT_DRAFT_MAX_NOTIONAL = 50.0
DEFAULT_DRAFT_LEVERAGE = 3

NEGATIVE_TICKET_WARNING = "⚠️ 负门票建卡：自动禁自动平仓，拉阔后需手动平仓/解禁"

_HL_EXPLICIT_DEX_RE = re.compile(r"(?:^|[:|])([a-z0-9_-]{2,16}):([A-Za-z0-9_-]+)(?:$|[:|])")
_FEE_TABLE_ROUNDTRIP_PCT: dict[str, float] = {
    "binance": 0.08,
    "bybit": 0.10,
    "okx": 0.08,
    "gate": 0.10,
    "bitget": 0.10,
    "aster": 0.08,
    "hyperliquid": 0.09,
    "lighter": 0.04,
}


def sat(x: float, lo: float, hi: float) -> float:
    if hi <= lo:
        return 1.0 if x >= hi else 0.0
    return max(0.0, min(1.0, (x - lo) / (hi - lo)))


def floor_step(val: float, step: float = 0.05) -> float:
    return round(math.floor(val / step + 1e-9) * step, 4)


def _as_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(UTC)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _parse_iso_ts(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return _as_utc(raw).timestamp()
    if isinstance(raw, (int, float)) and isfinite(float(raw)):
        v = float(raw)
        return v / 1000.0 if v > 1e12 else v
    text = str(raw).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return _as_utc(dt).timestamp()
    except ValueError:
        return None


def _quantize_001(pct: float) -> int:
    if not isfinite(pct) or pct <= 0.0:
        return 0
    return min(65_535, max(0, int(round(pct * Q01_SCALE))))


def _dequantize_001(q: int) -> float:
    return q / float(Q01_SCALE)


def exchange_route_token(
    exchange: str,
    *,
    hl_dex: str | None = None,
    raw_symbol: str | None = None,
) -> str:
    """规范化单腿路线 token：普通所为小写所名，Hyperliquid 为 hl:<dex>（主站为 hl:），对齐 #T064。"""
    ex = (exchange or "").strip().lower().removeprefix("gc-")
    if ex in ("hyperliquid", "hl"):
        dex = (hl_dex or "").strip().lower()
        if not dex and raw_symbol and ":" in raw_symbol:
            dex = raw_symbol.split(":", 1)[0].strip().lower()
        if dex in ("", "main"):
            return "hl:"
        return f"hl:{dex}"
    return ex


def build_directed_route_key(
    symbol: str,
    buy_token: str,
    buy_mt: str,
    sell_token: str,
    sell_mt: str,
    pair_type: str = "FF",
) -> str:
    return f"{symbol.strip().upper()}|{buy_token}:{buy_mt.lower()}->{sell_token}:{sell_mt.lower()}|{pair_type.upper()}"


def build_canonical_triage_route_key(
    symbol: str,
    *,
    pair_type: str,
    buy_exchange: str,
    sell_exchange: str,
    buy_market_type: str = "future",
    sell_market_type: str = "future",
    buy_raw_symbol: str | None = None,
    sell_raw_symbol: str | None = None,
    buy_hl_dex: str | None = None,
    sell_hl_dex: str | None = None,
) -> str:
    """与 routes_triage._canonical_route_key_from_dict 100% 同源的 O(1) 微标索引键。"""
    _ = pair_type
    return canonical_triage_route_key(
        symbol=symbol,
        buy_exchange=buy_exchange,
        buy_market_type=buy_market_type,
        buy_raw_symbol=buy_raw_symbol,
        buy_hl_dex=buy_hl_dex,
        sell_exchange=sell_exchange,
        sell_market_type=sell_market_type,
        sell_raw_symbol=sell_raw_symbol,
        sell_hl_dex=sell_hl_dex,
    )


def _is_hip3_stock_leg(exchange: str, hl_dex: str | None, raw_symbol: str | None) -> bool:
    ex = (exchange or "").strip().lower().removeprefix("gc-")
    if ex in ("hyperliquid", "hl"):
        dex = (hl_dex or "").strip().lower()
        if not dex and raw_symbol and ":" in raw_symbol:
            dex = raw_symbol.split(":", 1)[0].strip().lower()
        return bool(dex) and dex != "main"
    raw_u = (raw_symbol or "").strip().upper()
    return "STOCK" in raw_u


def _estimate_cost_rt_pct(
    *,
    pair_type: str,
    buy_exchange: str,
    sell_exchange: str,
    buy_bid: float | None = None,
    buy_ask: float | None = None,
    sell_bid: float | None = None,
    sell_ask: float | None = None,
) -> float:
    b_ex = (buy_exchange or "").strip().lower().removeprefix("gc-")
    s_ex = (sell_exchange or "").strip().lower().removeprefix("gc-")
    b_fee = _FEE_TABLE_ROUNDTRIP_PCT.get(b_ex)
    s_fee = _FEE_TABLE_ROUNDTRIP_PCT.get(s_ex)
    if b_fee is not None and s_fee is not None:
        fee_pct = b_fee + s_fee + (0.06 if pair_type.upper() == "SF" else 0.0)
    else:
        fee_pct = DEFAULT_FEE_SF_PCT if pair_type.upper() == "SF" else DEFAULT_FEE_FF_PCT

    slip = 0.0
    have_book = False
    for bid, ask in ((buy_bid, buy_ask), (sell_bid, sell_ask)):
        if bid is not None and ask is not None and bid > 0 and ask >= bid:
            mid = (bid + ask) * 0.5
            if mid > 0:
                slip += ((ask - bid) / mid * 100.0) * 0.5
                have_book = True
    if not have_book:
        slip = DEFAULT_SLIPPAGE_FALLBACK_PCT
    return round(fee_pct + min(slip, 0.40), 4)


# ======================================================================
# §2.1 HL 实证软封顶侦测（HL_EMPIRICAL_SOFT_CAP）
# ======================================================================


def detect_hl_empirical_soft_cap(
    samples: Sequence[tuple[int, float, float]],
) -> tuple[bool, float | None]:
    """侦测 Hyperliquid 隐式软封顶（如协议报 4%/1h 但实盘钉死 ±0.50%/1h）。

    输入 samples: [(hour_bucket_or_minute_slot, premium_pct, funding_rate_pct), ...]
    条件（蓝图 §2.1）：
    - 至少 ≥2 个不同结算小时（或跨整点连续样本）满足：
      |f_unclamped(p_HL)| >= 1.35 * |rate_HL| 且 0.10% <= |rate_HL| < 3.90%
    - 命中样本的 |rate_HL| 极差 <= 0.015%（典型 0.50% ± 0.015%）
    """
    pinned_rates: list[float] = []
    pinned_hours: set[int] = set()
    for ts_bucket, prem_pct, rate_pct in samples:
        if not (isfinite(prem_pct) and isfinite(rate_pct)):
            continue
        abs_r = abs(float(rate_pct))
        if not (0.10 <= abs_r < 3.90):
            continue
        unclamped = _formula_unclamped_steady_rate_pct(
            "hyperliquid",
            premium_pct=float(prem_pct),
            interval_hours=1,
        )
        if abs(unclamped) >= 1.35 * abs_r:
            pinned_rates.append(abs_r)
            pinned_hours.add(int(ts_bucket))
    if len(pinned_hours) < 2 or len(pinned_rates) < 2:
        return False, None
    pinned_rates.sort()
    if (pinned_rates[-1] - pinned_rates[0]) > 0.015:
        return False, None
    mid_idx = len(pinned_rates) // 2
    med = (
        pinned_rates[mid_idx]
        if len(pinned_rates) % 2 == 1
        else (pinned_rates[mid_idx - 1] + pinned_rates[mid_idx]) * 0.5
    )
    return True, round(med, 4)


# ======================================================================
# §2.1 CAP_MISMATCH 与 §2.2 INTERVAL_ASYMMETRY 纯函数
# ======================================================================


@dataclass(frozen=True, slots=True)
class LegCrackContext:
    exchange: str
    hl_dex: str | None = None
    raw_symbol: str = ""
    market_type: str = "future"
    interval_h: int | None = None
    cap_pct: float | None = None
    floor_pct: float | None = None
    cap_source: AmbushCapSource = "AUTHORITATIVE"
    cap_age_hours: float = 0.0
    funding_rate_pct: float | None = None
    funding_next_rate_pct: float | None = None
    peak6h_abs_rate_pct: float | None = None
    peak72h_abs_hourly_pct: float | None = None
    bound_hit_72h: bool = False  # 72h 内 |f| >= 0.75*cap 至少 1 次
    high_bind_settles_72h: int = 0  # 72h 内 |f| >= 0.90*cap 结算次数（Gate 实证锁用）
    phase: str = "STABLE"
    urgency: str = "none"
    rule_family: str = ""
    target_interval_h: int | None = None
    cap_expanded: bool = False
    cap_raise_announced_72h: bool = False
    ever_escalated_72h: bool = False
    hl_soft_cap_samples: tuple[tuple[int, float, float], ...] = ()


def _stress_cap_pct(leg: LegCrackContext, stress_sign: int) -> float | None:
    if leg.market_type == "spot":
        return None
    if stress_sign < 0 and leg.floor_pct is not None and isfinite(leg.floor_pct) and leg.floor_pct < 0:
        return abs(float(leg.floor_pct))
    if leg.cap_pct is not None and isfinite(leg.cap_pct) and leg.cap_pct > 0:
        return abs(float(leg.cap_pct))
    if leg.floor_pct is not None and isfinite(leg.floor_pct) and leg.floor_pct != 0:
        return abs(float(leg.floor_pct))
    return None


def _resolve_leg_cap(leg: LegCrackContext, stress_sign: int) -> tuple[float | None, float | None, AmbushCapSource, float | None, float]:
    """返回 (cap_pct, cap_h_pct, cap_source, hl_soft_cap_pct, w_src)。"""
    ex = leg.exchange.strip().lower().removeprefix("gc-")
    if leg.market_type == "spot" or ex in ("lighter", "rh-lighter"):
        return None, None, "MISSING", None, 0.0
    iv = int(leg.interval_h) if (leg.interval_h and leg.interval_h > 0) else None
    if ex in ("hyperliquid", "hl"):
        iv = iv or 1
        hit_soft, soft_val = detect_hl_empirical_soft_cap(leg.hl_soft_cap_samples)
        if hit_soft and soft_val is not None:
            return soft_val, round(soft_val / iv, 4), "HL_EMPIRICAL_SOFT_CAP", soft_val, 1.0
        return 4.0, round(4.0 / iv, 4), "PROTOCOL_CEILING", None, 0.8

    cap_val = _stress_cap_pct(leg, stress_sign)
    if cap_val is None or iv is None or iv <= 0:
        return None, None, "MISSING", None, 0.0
    src = leg.cap_source
    if src == "LAST_KNOWN":
        w_src = 0.8 if leg.cap_age_hours <= 24.0 else 0.5
    elif src == "AUTHORITATIVE":
        w_src = 1.0
    elif src == "MISSING":
        return None, None, "MISSING", None, 0.0
    else:
        w_src = 0.8
    return cap_val, round(cap_val / iv, 4), src, None, w_src


def evaluate_cap_mismatch(
    leg_x: LegCrackContext,
    leg_y: LegCrackContext,
    *,
    stress_sign: int = -1,
) -> tuple[AmbushCrackView | None, dict[str, Any]]:
    """§2.1 CAP_MISMATCH 等效小时上限不对称量化（含 HL 实证软顶 & PROTOCOL_CEILING 守卫）。"""
    cap_x, ch_x, src_x, soft_x, wsrc_x = _resolve_leg_cap(leg_x, stress_sign)
    cap_y, ch_y, src_y, soft_y, wsrc_y = _resolve_leg_cap(leg_y, stress_sign)

    meta: dict[str, Any] = {
        "x_cap_pct": cap_x,
        "x_cap_h_pct": ch_x,
        "x_cap_source": src_x,
        "x_hl_soft_cap_pct": soft_x,
        "y_cap_pct": cap_y,
        "y_cap_h_pct": ch_y,
        "y_cap_source": src_y,
        "y_hl_soft_cap_pct": soft_y,
        "slow_side": None,
        "fast_side": None,
        "ratio": None,
        "w_bind": 0.4,
        "hl_stress_cap_h": None,
        "data_degraded": (src_x == "LAST_KNOWN" and leg_x.cap_age_hours > 24.0) or (src_y == "LAST_KNOWN" and leg_y.cap_age_hours > 24.0),
    }

    if ch_x is None or ch_y is None or src_x == "MISSING" or src_y == "MISSING":
        return None, meta

    # 情形 1：其中一腿为未命中软封顶的 HL PROTOCOL_CEILING
    if (src_x == "PROTOCOL_CEILING") != (src_y == "PROTOCOL_CEILING"):
        if src_x == "PROTOCOL_CEILING":
            hl_side, cex_side = "x", "y"
            hl_leg, cex_leg = leg_x, leg_y
            cex_cap, cex_ch, cex_wsrc = cap_y, ch_y, wsrc_y
        else:
            hl_side, cex_side = "y", "x"
            hl_leg, cex_leg = leg_y, leg_x
            cex_cap, cex_ch, cex_wsrc = cap_x, ch_x, wsrc_x

        assert cex_cap is not None and cex_ch is not None
        cur_f = abs(float(cex_leg.funding_rate_pct or 0.0))
        pk6_f = abs(float(cex_leg.peak6h_abs_rate_pct or 0.0))
        cex_pinned = (cur_f >= 0.75 * cex_cap) or (pk6_f >= 0.85 * cex_cap)
        if not (cex_pinned and 4.0 * cex_ch <= 2.50):
            return None, meta

        # 保守 HL 压力估算封顶：若 72h 未突破 0.55%/h，以 max(0.50, peak72) 封顶，绝不按 4%/h 虚算
        hl_pk72 = abs(float(hl_leg.peak72h_abs_hourly_pct or 0.0))
        hl_stress_ch = 4.0 if hl_pk72 > 0.55 else max(0.50, hl_pk72)
        meta["hl_stress_cap_h"] = round(hl_stress_ch, 4)

        if cex_ch <= 0.0:
            return None, meta
        ratio = hl_stress_ch / cex_ch
        if ratio < 1.5 or 4.0 * (hl_stress_ch - cex_ch) < 0.80:
            return None, meta

        w_relax = _compute_w_relax(slow_leg=cex_leg, fast_leg=hl_leg, fast_ch=hl_stress_ch, slow_cap=cex_cap)
        if w_relax <= 0.0:
            return None, meta
        score = min(25.0, round(25.0 * sat(log2(ratio), 0.58, 3.0) * min(0.8, cex_wsrc) * 1.0 * w_relax, 2))
        if score <= 0.0:
            return None, meta
        meta.update({"slow_side": cex_side, "fast_side": hl_side, "ratio": round(ratio, 3), "w_bind": 1.0})
        return (
            AmbushCrackView(
                kind="CAP_MISMATCH",
                sub_kind="HL_UNCAPPED_VS_CEX_PINNED",
                score=score,
                badge_text=f"⚡ 上限差 HL vs {cex_leg.exchange}({cex_ch:.2f}%/h)",
            ),
            meta,
        )

    if src_x == "PROTOCOL_CEILING" and src_y == "PROTOCOL_CEILING":
        return None, meta

    # 情形 2：标准等效小时比值（包含 CEX↔CEX 以及 HL_EMPIRICAL_SOFT_CAP ↔ CEX）
    if abs(ch_x - ch_y) < 0.05:
        return None, meta

    if ch_x < ch_y:
        slow_side, fast_side = "x", "y"
        slow_leg, fast_leg = leg_x, leg_y
        slow_cap, slow_ch, slow_src = cap_x, ch_x, src_x
        fast_ch, fast_src = ch_y, src_y
        w_src = min(wsrc_x, wsrc_y)
    else:
        slow_side, fast_side = "y", "x"
        slow_leg, fast_leg = leg_y, leg_x
        slow_cap, slow_ch, slow_src = cap_y, ch_y, src_y
        fast_ch, fast_src = ch_x, src_x
        w_src = min(wsrc_x, wsrc_y)

    assert slow_cap is not None
    if slow_ch <= 0.0:
        return None, meta
    ratio = fast_ch / slow_ch
    if not (ratio >= 1.5 and 4.0 * (fast_ch - slow_ch) >= 0.80 and slow_ch <= 0.50):
        return None, meta

    # 休眠折扣 w_bind
    cur_slow_f = abs(float(slow_leg.funding_rate_pct or 0.0))
    slow_bound = slow_leg.bound_hit_72h or (cur_slow_f >= 0.75 * slow_cap)
    w_bind = 1.0 if slow_bound else 0.4
    w_relax = _compute_w_relax(slow_leg=slow_leg, fast_leg=fast_leg, fast_ch=fast_ch, slow_cap=slow_cap)
    if w_relax <= 0.0:
        return None, meta

    score = min(25.0, round(25.0 * sat(log2(ratio), 0.58, 3.0) * w_src * w_bind * w_relax, 2))
    if score <= 0.0:
        return None, meta

    if slow_src == "HL_EMPIRICAL_SOFT_CAP":
        sub_kind = "HL_SOFT_CAP_PINNED_VS_CEX"
        badge = f"⚡ HL软顶±{slow_ch:.2f}%/h vs {fast_leg.exchange}±{fast_ch:.2f}%/h"
    elif fast_src == "HL_EMPIRICAL_SOFT_CAP":
        sub_kind = "HL_SOFT_CAP_VS_TIGHT_CEX"
        badge = f"⚡ 上限差 HL软顶±{fast_ch:.2f}%/h vs {slow_leg.exchange}±{slow_ch:.2f}%/h"
    else:
        sub_kind = "CEX_HOURLY_CAP_SPLIT"
        badge = f"⚡ 上限差 {fast_ch:.2f}% vs {slow_ch:.2f}%/h"

    meta.update({"slow_side": slow_side, "fast_side": fast_side, "ratio": round(ratio, 3), "w_bind": w_bind})
    return AmbushCrackView(kind="CAP_MISMATCH", sub_kind=sub_kind, score=score, badge_text=badge), meta


def _compute_w_relax(
    *,
    slow_leg: LegCrackContext,
    fast_leg: LegCrackContext,
    fast_ch: float,
    slow_cap: float,
) -> float:
    # 慢腿即将升频致 R' < 1.5 -> 0（裂纹即将弥合）
    if (
        slow_leg.phase in ("ESCALATING", "JUST_ESCALATED")
        and slow_leg.target_interval_h is not None
        and slow_leg.target_interval_h > 0
    ):
        next_slow_ch = slow_cap / float(slow_leg.target_interval_h)
        if next_slow_ch > 0 and (fast_ch / next_slow_ch) < 1.5:
            return 0.0
    if slow_leg.cap_expanded or slow_leg.cap_raise_announced_72h:
        return 0.5
    if fast_leg.cap_expanded:
        return 1.2
    return 1.0


def evaluate_interval_asymmetry(
    leg_x: LegCrackContext,
    leg_y: LegCrackContext,
    *,
    symbol: str,
    w_bind_slow: float = 0.4,
    waves_72h: int = 0,
    funding_rule_index: Any = None,
    now: datetime | None = None,
) -> tuple[AmbushCrackView | None, dict[str, Any]]:
    """§2.2 INTERVAL_ASYMMETRY（只认活不对称；Gate 公告锁强制关键字调用 match_symbol）。"""
    current = _as_utc(now)
    meta: dict[str, Any] = {"x_lock_kind": None, "y_lock_kind": None, "fast_side": None, "slow_side": None}

    if leg_x.market_type == "spot" or leg_y.market_type == "spot":
        return None, meta
    hx = int(leg_x.interval_h) if (leg_x.interval_h and leg_x.interval_h > 0) else 0
    hy = int(leg_y.interval_h) if (leg_y.interval_h and leg_y.interval_h > 0) else 0
    if hx <= 0 or hy <= 0:
        return None, meta

    if hx < hy:
        meta["fast_side"], meta["slow_side"] = "x", "y"
    elif hy < hx:
        meta["fast_side"], meta["slow_side"] = "y", "x"

    # 1) ASTER_STUCK_1H (20)
    if leg_x.phase == "STUCK_1H_LAG_BN" or leg_y.phase == "STUCK_1H_LAG_BN":
        return (
            AmbushCrackView(
                kind="INTERVAL_ASYMMETRY",
                sub_kind="ASTER_STUCK_1H",
                score=20.0,
                badge_text="⚡ Aster卡1h滞后",
            ),
            meta,
        )

    # 2) GATE_LOCKED_4H_VS_FAST (18)
    for g_side, g_leg, p_leg, g_h, p_h in (
        ("x", leg_x, leg_y, hx, hy),
        ("y", leg_y, leg_x, hy, hx),
    ):
        g_ex = g_leg.exchange.strip().lower().removeprefix("gc-")
        if g_ex == "gate" and g_h == 4 and p_h in (1, 2):
            # 解除条件：Gate 进入 ESCALATING / JUST_ESCALATED -> 立即失效
            if g_leg.phase in ("ESCALATING", "JUST_ESCALATED"):
                continue
            lock_kind: AmbushLockKind | None = None
            if funding_rule_index is not None and hasattr(funding_rule_index, "match_symbol"):
                try:
                    hits = funding_rule_index.match_symbol(
                        symbol,
                        buy_exchange="gate",
                        sell_exchange=p_leg.exchange.strip().lower().removeprefix("gc-"),
                        buy_raw_symbol=g_leg.raw_symbol or None,
                        sell_raw_symbol=p_leg.raw_symbol or None,
                        now=current,
                    )
                    for h_ev in hits or ():
                        target_h = getattr(h_ev, "target_interval_hours", None)
                        ev_ex = str(getattr(h_ev, "exchange", "") or "").strip().lower()
                        if ev_ex == "gate" and target_h == 4:
                            lock_kind = "announced"
                            break
                except Exception:  # noqa: BLE001
                    pass
            if lock_kind is None and g_leg.high_bind_settles_72h >= 2 and not g_leg.ever_escalated_72h:
                lock_kind = "empirical"
            if lock_kind is not None:
                meta[f"{g_side}_lock_kind"] = lock_kind
                return (
                    AmbushCrackView(
                        kind="INTERVAL_ASYMMETRY",
                        sub_kind="GATE_LOCKED_4H_VS_FAST",
                        score=18.0,
                        badge_text=f"⚡ 周期锁死 {p_h}h↔4h",
                    ),
                    meta,
                )

    # 3) ESCALATING_SPLIT (15)
    active_urg = {"locked_imminent", "imminent", "likely"}
    for a_leg, b_leg in ((leg_x, leg_y), (leg_y, leg_x)):
        if a_leg.phase in ("ESCALATING", "JUST_ESCALATED") and a_leg.urgency in active_urg and b_leg.phase == "STABLE":
            return (
                AmbushCrackView(
                    kind="INTERVAL_ASYMMETRY",
                    sub_kind="ESCALATING_SPLIT",
                    score=15.0,
                    badge_text=f"⚡ {a_leg.exchange}升频劈叉",
                ),
                meta,
            )

    # 4) OKX_DYNAMIC_SHIFT (12)
    for a_leg, b_leg, b_h in ((leg_x, leg_y, hy), (leg_y, leg_x, hx)):
        if a_leg.rule_family in ("okx_12h_020_window", "okx_next_period_locked"):
            tgt = a_leg.target_interval_h or a_leg.interval_h
            if tgt is not None and tgt != b_h:
                return (
                    AmbushCrackView(
                        kind="INTERVAL_ASYMMETRY",
                        sub_kind="OKX_DYNAMIC_SHIFT",
                        score=12.0,
                        badge_text=f"⚡ OKX切频→{tgt}h vs {b_h}h",
                    ),
                    meta,
                )

    # 5) STATIC_FAST_SPLIT (8，需活证据)
    if min(hx, hy) in (1, 2) and hx != hy and leg_x.phase == "STABLE" and leg_y.phase == "STABLE":
        if w_bind_slow >= 0.99 or waves_72h >= 3:
            return (
                AmbushCrackView(
                    kind="INTERVAL_ASYMMETRY",
                    sub_kind="STATIC_FAST_SPLIT",
                    score=8.0,
                    badge_text=f"⚡ 快慢频 {min(hx, hy)}h↔{max(hx, hy)}h",
                ),
                meta,
            )

    # 死鱼（min >= 4h 且双腿 STABLE，或无活证据）
    return None, meta


# ======================================================================
# §2.3 & §5.1–§5.2 多波滞回、双重删失、时间分位反演与 3 档梯度
# ======================================================================


@dataclass(frozen=True, slots=True)
class MultiWaveStats:
    waves_72h: int
    rev_ratio: float
    peak72_pct: float
    alpha: float
    tau: float | None
    floor_rising_veto: bool
    score_wave: float
    peaks: tuple[tuple[int, float], ...]  # (bucket_idx, peak_pct)
    cond_spreads: tuple[float, ...]
    sparkline_96: tuple[float | None, ...]


_EMPTY_WAVE = MultiWaveStats(
    waves_72h=0,
    rev_ratio=0.0,
    peak72_pct=0.0,
    alpha=0.0,
    tau=None,
    floor_rising_veto=False,
    score_wave=0.0,
    peaks=(),
    cond_spreads=(),
    sparkline_96=(None,) * 96,
)


def kendall_tau_series(values: Sequence[float]) -> float | None:
    n = len(values)
    if n < 3:
        return None
    conc = 0
    disc = 0
    for i in range(n):
        for j in range(i + 1, n):
            diff = values[j] - values[i]
            if diff > 1e-9:
                conc += 1
            elif diff < -1e-9:
                disc += 1
    denom = conc + disc
    if denom == 0:
        return 0.0
    return round((conc - disc) / float(denom), 4)


def weighted_quantile(values: Sequence[float], weights: Sequence[float], q: float) -> float | None:
    if not values or len(values) != len(weights):
        return None
    pairs = sorted((float(v), max(0.0, float(w))) for v, w in zip(values, weights) if isfinite(v) and isfinite(w) and w > 0)
    if not pairs:
        return None
    total_w = sum(w for _, w in pairs)
    if total_w <= 0:
        return None
    target = max(0.0, min(1.0, float(q))) * total_w
    acc = 0.0
    for idx, (v, w) in enumerate(pairs):
        prev_acc = acc
        acc += w
        if acc >= target:
            if idx == 0 or w <= 0:
                return v
            prev_v = pairs[idx - 1][0]
            frac = (target - prev_acc) / w
            return prev_v + frac * (v - prev_v)
    return pairs[-1][0]


def full_time_quantile(
    cond_values: Sequence[float],
    alpha: float,
    p: float,
) -> tuple[float | None, bool]:
    """§5.1 时间分位反演：p <= 1 - alpha 返回 (None, True) 表示删失 ≤0.50%，否则反演条件分位。"""
    a = max(0.0, min(1.0, float(alpha)))
    if a <= 1e-9 or p <= (1.0 - a) + 1e-12:
        return None, True
    if not cond_values:
        return None, True
    p_cond = max(0.0, min(1.0, (p - (1.0 - a)) / a))
    vals = sorted(float(v) for v in cond_values if isfinite(v))
    if not vals:
        return None, True
    if len(vals) == 1:
        return round(vals[0], 4), False
    pos = p_cond * (len(vals) - 1)
    lo = int(math.floor(pos))
    hi = min(len(vals) - 1, lo + 1)
    frac = pos - lo
    return round(vals[lo] + frac * (vals[hi] - vals[lo]), 4), False


def analyze_multi_wave_and_censoring(
    *,
    route_buckets: Mapping[int, tuple[float, int]],  # slot [0..863] -> (max_spread_pct, cnt)
    global_online: Sequence[int],  # V[0..863]
    global_ticks: Sequence[int],  # N_glob[0..863]
    global_theta_pct: Sequence[float],  # theta_b[0..863]
    cost_rt_pct: float = 0.20,
    total_slots: int = WINDOW_BUCKETS,
) -> MultiWaveStats:
    """§2.3 & §5.1 多波滞回 + 双重删失驻留率 + 单边地板抬升否决。"""
    theta_hi = max(1.0, 2.0 * float(cost_rt_pct))
    theta_lo = 0.50

    online_count = 0
    alpha_num = 0.0
    cond_spreads: list[float] = []
    peak72 = 0.0

    # 24h 末段驻留与最小值
    start_24h = max(0, total_slots - 288)
    online_24h = 0
    alpha_24h_num = 0.0
    min_24h_definite_below = False
    min_24h_obs: float | None = None

    for b in range(total_slots):
        v_b = int(global_online[b]) if b < len(global_online) else 0
        n_b = int(global_ticks[b]) if b < len(global_ticks) else 0
        th_b = float(global_theta_pct[b]) if b < len(global_theta_pct) else 0.50
        rb = route_buckets.get(b)

        if v_b > 0:
            online_count += 1
            if b >= start_24h:
                online_24h += 1
            if rb is not None:
                mx_s, cnt_s = rb
                cond_spreads.append(mx_s)
                if mx_s > peak72:
                    peak72 = mx_s
                frac = min(1.0, cnt_s / float(n_b)) if n_b > 0 else 1.0
                alpha_num += frac
                if b >= start_24h:
                    alpha_24h_num += frac
                    min_24h_obs = mx_s if min_24h_obs is None else min(min_24h_obs, mx_s)
                    if mx_s < theta_lo:
                        min_24h_definite_below = True
            else:
                if b >= start_24h and th_b <= theta_lo + 1e-9:
                    min_24h_definite_below = True
        elif rb is not None:
            mx_s, _ = rb
            if mx_s > peak72:
                peak72 = mx_s

    alpha = round(alpha_num / float(online_count), 4) if online_count > 0 else 0.0
    alpha_24h = (alpha_24h_num / float(online_24h)) if online_24h > 0 else 0.0

    # 多波滞回状态机：只有「确定 < θ_lo（V=1, 无行或值<θ_lo, 且 θ_b<=θ_lo）」才能打开/闭合一波
    armed_from_floor = True
    in_wave = False
    cur_peak_val = 0.0
    cur_peak_slot = -999
    last_wave_peak_slot = -999
    waves: list[tuple[int, float, bool]] = []  # (peak_slot, peak_val, reverted_within_12h)

    for b in range(total_slots):
        v_b = int(global_online[b]) if b < len(global_online) else 0
        th_b = float(global_theta_pct[b]) if b < len(global_theta_pct) else 0.50
        rb = route_buckets.get(b)
        val = rb[0] if rb is not None else None

        definite_below = (
            v_b > 0
            and th_b <= theta_lo + 1e-9
            and (val is None or val < theta_lo)
        )

        if not in_wave:
            if definite_below:
                armed_from_floor = True
            elif armed_from_floor and val is not None and val >= theta_hi:
                if (b - last_wave_peak_slot) >= 3:  # 峰间距 >= 15m (3 桶)
                    in_wave = True
                    cur_peak_val = val
                    cur_peak_slot = b
        else:
            if val is not None and val > cur_peak_val:
                cur_peak_val = val
                cur_peak_slot = b
            elif definite_below:
                reverted_12h = (b - cur_peak_slot) <= 144
                waves.append((cur_peak_slot, cur_peak_val, reverted_12h))
                last_wave_peak_slot = cur_peak_slot
                in_wave = False
                armed_from_floor = True
            # 离线 (v_b==0) 或 Top-100 挤占 (th_b > theta_lo) 为“未知”，严禁闭合波

    # 末波未闭合若已持续上冲，保留峰值但不计入已回归
    if in_wave and (total_slots - cur_peak_slot) >= 1:
        waves.append((cur_peak_slot, cur_peak_val, False))

    n_waves = len(waves)
    reverted_cnt = sum(1 for _, _, rev in waves if rev)
    rev_ratio = round(reverted_cnt / float(n_waves), 4) if n_waves > 0 else 0.0
    peaks = tuple((slot, round(v, 4)) for slot, v in ((w[0], w[1]) for w in waves[-MAX_PEAKS_PER_ROUTE:]))
    tau = kendall_tau_series([v for _, v in peaks])

    # 地板抬升一票否决（§2.3）：
    # ① 最近 3 个 12h 窗最小值严格递增且末窗 >= 1.0%
    floor_rising = False
    win_mins: list[float] = []
    for k in range(3):
        w_start = max(0, total_slots - (3 - k) * 144)
        w_end = max(0, total_slots - (2 - k) * 144)
        w_online = 0
        w_def_below = False
        w_min_obs: float | None = None
        for b in range(w_start, w_end):
            v_b = int(global_online[b]) if b < len(global_online) else 0
            th_b = float(global_theta_pct[b]) if b < len(global_theta_pct) else 0.50
            rb = route_buckets.get(b)
            if v_b > 0:
                w_online += 1
                if rb is not None:
                    w_min_obs = rb[0] if w_min_obs is None else min(w_min_obs, rb[0])
                    if rb[0] < theta_lo:
                        w_def_below = True
                elif th_b <= theta_lo + 1e-9:
                    w_def_below = True
        if w_online >= 12:
            if w_def_below:
                win_mins.append(0.45)
            elif w_min_obs is not None:
                win_mins.append(w_min_obs)
    if len(win_mins) == 3 and win_mins[0] < win_mins[1] < win_mins[2] and win_mins[2] >= 1.0:
        floor_rising = True

    # ② 24h 在线驻留 >= 0.85 且 min_24h >= 1.2%
    if online_24h >= 24 and alpha_24h >= 0.85 and (not min_24h_definite_below) and (min_24h_obs is not None and min_24h_obs >= 1.2):
        floor_rising = True

    # ③ Kendall tau >= 0.6 且 rev_ratio < 0.5
    if tau is not None and tau >= 0.6 and rev_ratio < 0.5:
        floor_rising = True

    score_wave = 0.0
    if n_waves >= 3 and rev_ratio >= 0.6 and not floor_rising:
        score_wave = round(15.0 * sat(float(n_waves), 3.0, 20.0) * rev_ratio, 2)

    # 96 点 sparkline（每 9 个 5m 桶 = 45m 聚合最大值）
    spark: list[float | None] = []
    step = max(1, total_slots // 96)
    for i in range(96):
        s0 = i * step
        s1 = min(total_slots, s0 + step)
        mx: float | None = None
        any_on = False
        for b in range(s0, s1):
            if b < len(global_online) and global_online[b] > 0:
                any_on = True
            rb = route_buckets.get(b)
            if rb is not None:
                mx = rb[0] if mx is None else max(mx, rb[0])
        if mx is not None:
            spark.append(round(mx, 3))
        elif any_on:
            spark.append(0.0)
        else:
            spark.append(None)

    return MultiWaveStats(
        waves_72h=n_waves,
        rev_ratio=rev_ratio,
        peak72_pct=round(peak72, 4),
        alpha=alpha,
        tau=tau,
        floor_rising_veto=floor_rising,
        score_wave=score_wave,
        peaks=peaks,
        cond_spreads=tuple(cond_spreads),
        sparkline_96=tuple(spark),
    )


def compute_plan_b_tiers_and_close(
    *,
    peaks: Sequence[tuple[int, float]],  # (bucket_slot, peak_pct)
    cond_spreads: Sequence[float],
    alpha: float,
    tau: float | None,
    cost_rt_pct: float,
    carry_gain_b_pct: float,
    live_troughs: Sequence[float] = (),
    live_ring_hours: float = 0.0,
    total_slots: int = WINDOW_BUCKETS,
) -> tuple[list[AmbushTierView], float, AmbushCloseBasis, AmbushStepOpenPrefill | None]:
    """§5.2 剧本 B 3 档梯度与清仓位计算（Winsorize + 24h 半衰期分位 + 3 分支清仓位）。"""
    n_peaks = len(peaks)
    if n_peaks < 3:
        return [], 0.50, "censor_floor", None

    # Winsorize 最大孤立针：W_(K) <- min(W_(K), 1.6 * W_(K-1))
    raw_vals = [float(v) for _, v in peaks if isfinite(v) and v > 0]
    if len(raw_vals) < 3:
        return [], 0.50, "censor_floor", None
    sorted_vals = sorted(raw_vals)
    cap_max_peak = min(sorted_vals[-1], 1.6 * sorted_vals[-2])

    # 24h 半衰期加权（288 个 5m 桶 = 24h）
    w_vals: list[float] = []
    w_weights: list[float] = []
    for slot, v in peaks:
        if not (isfinite(v) and v > 0):
            continue
        wv = min(float(v), cap_max_peak)
        age_buckets = max(0, total_slots - 1 - int(slot))
        weight = 0.5 ** (age_buckets / 288.0)
        w_vals.append(wv)
        w_weights.append(weight)

    q25 = weighted_quantile(w_vals, w_weights, 0.25) or 1.20
    q50 = weighted_quantile(w_vals, w_weights, 0.50) or 1.50
    q75 = weighted_quantile(w_vals, w_weights, 0.75) or 2.00

    t1 = max(1.20, q25)
    t2 = max(t1 + 0.25, q50)
    t3 = max(t2 + 0.35, q75)

    # 退潮折减
    if tau is not None and tau <= -0.40:
        t1 *= 0.85
        t2 *= 0.85
        t3 *= 0.85

    t1 = round(min(t1, cap_max_peak), 2)
    t2 = round(min(t2, cap_max_peak), 2)
    t3 = round(min(t3, cap_max_peak), 2)

    # 清仓位三分支（§5.2）
    if live_ring_hours >= 24.0 and len(live_troughs) >= 12:
        lt_sorted = sorted(float(x) for x in live_troughs if isfinite(x))
        q60 = weighted_quantile(lt_sorted, [1.0] * len(lt_sorted), 0.60) or 0.40
        close_val = round(max(0.15, min(0.60, q60)), 2)
        close_basis: AmbushCloseBasis = "live"
    elif (1.0 - alpha) >= 0.35:
        close_val = 0.50
        close_basis = "censor_floor"
    else:
        q35, censored = full_time_quantile(cond_spreads, alpha, 0.35)
        raw_c = 0.50 if (censored or q35 is None) else q35
        close_val = round(min(raw_c, t2 - max(0.80, 0.35 * t2)), 2)
        close_basis = "full_quantile"

    # 净值门槛与单调过滤
    net_floor = float(cost_rt_pct) + max(0.0, -float(carry_gain_b_pct)) + 0.30
    if n_peaks >= 6:
        raw_tiers: list[tuple[Literal["T1", "T2", "T3"], float]] = [("T1", t1), ("T2", t2), ("T3", t3)]
    else:
        raw_tiers = [("T2", t2)]

    tiers: list[AmbushTierView] = []
    seen_open: set[float] = set()
    for lbl, op in raw_tiers:
        if op <= close_val:
            continue
        if (op - close_val) < net_floor:
            continue
        if op in seen_open:
            continue
        seen_open.add(op)
        hit_cnt = sum(1 for v in w_vals if v >= op - 1e-9)
        hit_ratio = round(hit_cnt / float(len(w_vals)), 3) if w_vals else None
        ev = round((op - close_val) - float(cost_rt_pct) + min(0.0, float(carry_gain_b_pct)), 3)
        tiers.append(
            AmbushTierView(
                label=lbl,
                open_pct=op,
                close_pct=close_val,
                close_basis=close_basis,
                hit_ratio=hit_ratio,
                ev_pct=ev,
            )
        )

    step_open_prefill: AmbushStepOpenPrefill | None = None
    if len(tiers) == 3 and tiers[0].open_pct < tiers[1].open_pct < tiers[2].open_pct:
        step_open_prefill = AmbushStepOpenPrefill(
            tiers=[
                AmbushStepOpenTier(label="T1", open_pct=tiers[0].open_pct, weight_pct=30.0),
                AmbushStepOpenTier(label="T2", open_pct=tiers[1].open_pct, weight_pct=30.0),
                AmbushStepOpenTier(label="T3", open_pct=tiers[2].open_pct, weight_pct=40.0),
            ],
            close_pct=close_val,
        )
    return tiers, close_val, close_basis, step_open_prefill


# ======================================================================
# §3 方向性溢价优势模型 & 指数劈叉降级（绝不从溢价推资费）
# ======================================================================


def resolve_index_split_and_premiums(
    *,
    prem_l: float | None,
    prem_s: float | None,
    index_l: float | None,
    index_s: float | None,
    mark_l: float | None = None,
    mark_s: float | None = None,
    mult_l: float = 1.0,
    mult_s: float = 1.0,
    peer_cex_norm_indices: Sequence[float] = (),
) -> tuple[float | None, float | None, float | None, AmbushPremSource, bool]:
    """§3.5 指数劈叉与缺失降级：返回 (p_L, p_S, delta_idx_pct, prem_source, anchor_severed)。"""
    norm_l = (index_l / mult_l) if (index_l and index_l > 0 and mult_l > 0) else None
    norm_s = (index_s / mult_s) if (index_s and index_s > 0 and mult_s > 0) else None

    if norm_l is not None and norm_s is not None:
        mid_i = (norm_l + norm_s) * 0.5
        delta_idx = round(abs(norm_l - norm_s) / mid_i * 100.0, 4) if mid_i > 0 else None
        if delta_idx is not None and delta_idx >= 0.80:
            return prem_l, prem_s, delta_idx, "native", True
        if prem_l is not None and prem_s is not None:
            return prem_l, prem_s, delta_idx, "native", False

    # index_price 缺失时尝试中位锚降级（≥2 家 CEX 指数且 MAD <= 0.25%）
    valid_peers = sorted(float(v) for v in peer_cex_norm_indices if isfinite(v) and v > 0)
    if len(valid_peers) >= 2:
        med = valid_peers[len(valid_peers) // 2] if len(valid_peers) % 2 == 1 else (valid_peers[len(valid_peers) // 2 - 1] + valid_peers[len(valid_peers) // 2]) * 0.5
        # 剔除 2× 异币离群
        filtered = [v for v in valid_peers if 0.5 * med < v < 2.0 * med]
        if len(filtered) >= 2:
            med = filtered[len(filtered) // 2] if len(filtered) % 2 == 1 else (filtered[len(filtered) // 2 - 1] + filtered[len(filtered) // 2]) * 0.5
            devs = sorted(abs(v - med) / med * 100.0 for v in filtered)
            mad = devs[len(devs) // 2]
            if mad <= 0.25 and mark_l and mark_l > 0 and mark_s and mark_s > 0:
                p_l_med = ((mark_l / mult_l) - med) / med * 100.0
                p_s_med = ((mark_s / mult_s) - med) / med * 100.0
                return round(p_l_med, 4), round(p_s_med, 4), None, "median_anchor", False

    if prem_l is not None and prem_s is not None and (norm_l is not None or norm_s is not None):
        return prem_l, prem_s, None, "native", False
    return None, None, None, "unavailable", False


def shrink_prem_edge(prem_edge: float, delta_idx_pct: float | None) -> tuple[float, bool]:
    """按 §3.5 指数劈叉三区收缩 prem_edge，返回 (e_eff, zeroed_by_split)。"""
    if delta_idx_pct is None or delta_idx_pct <= 0.20:
        return prem_edge, False
    if delta_idx_pct >= 0.50:
        return 0.0, True
    sign = 1.0 if prem_edge >= 0 else -1.0
    return round(sign * max(0.0, abs(prem_edge) - float(delta_idx_pct)), 4), False


def compute_plan_a_prem_score(
    *,
    prem_edge_pct: float,
    delta_idx_pct: float | None,
    gamma: float,
    g_a_stress_pct: float,
    prem_source: AmbushPremSource = "native",
) -> float:
    """§3.4 剧本 A 有界溢价分 S_prem,A ∈ [-25, +20]。"""
    if prem_source == "unavailable":
        return 0.0
    e_eff, zeroed = shrink_prem_edge(prem_edge_pct, delta_idx_pct)
    if zeroed:
        return 0.0
    if e_eff >= 0.0:
        fa = 20.0 * tanh(e_eff / 0.60)
    elif e_eff >= -0.35:
        fa = 10.0 * e_eff
    else:
        fa = -3.5 - 21.5 * min(1.0, (abs(e_eff) - 0.35) / 1.15)

    g = max(0.0, min(1.0, float(gamma)))
    term_prem = (g * fa) if e_eff >= -0.35 else fa
    term_carry = g * 6.0 * tanh(float(g_a_stress_pct) / 0.50)
    raw = term_prem + term_carry
    if prem_source == "median_anchor" and raw > 0.0:
        raw *= 0.7
    return round(max(-25.0, min(20.0, raw)), 2)


def compute_plan_b_prem_score(
    *,
    prem_edge_pct: float,
    current_spread_pct: float | None,
    delta_idx_pct: float | None,
    t2_pct: float,
    close_pct: float,
    s_peak_6h: float | None,
    carry_gain_b_pct: float,
    prem_source: AmbushPremSource = "native",
) -> tuple[float, float | None, bool, str | None]:
    """§3.4 剧本 B 有界溢价分 S_prem,B ∈ [-15, +20] 与硬否决（ρ<0.4 或 G_B <= -0.5*(T2-close)）。"""
    if prem_source == "unavailable":
        return 0.0, None, False, None

    e_eff, zeroed = shrink_prem_edge(prem_edge_pct, delta_idx_pct)
    rho: float | None = None
    if current_spread_pct is not None and current_spread_pct > 1e-6:
        rho = round(max(0.0, min(1.0, prem_edge_pct / float(current_spread_pct))), 4)

    # 硬否决 1：解释度 ρ < 0.4（当当前价差明显拉开时，溢价解释不了价差说明是劈叉）
    if rho is not None and current_spread_pct is not None and current_spread_pct >= 0.50 and rho < 0.40:
        return -15.0, rho, True, f"指数劈叉主导价差(ρ={rho:.2f}<0.40)"

    # 硬否决 2：B 息差否决（慢腿封顶致实测息差逆风吞噬一半以上空间）
    edge_room = max(0.30, float(t2_pct) - float(close_pct))
    if carry_gain_b_pct <= -0.5 * edge_room:
        return -15.0, rho, True, f"慢腿封顶逆风吃息(G_B={carry_gain_b_pct:+.2f}% ≤ -{0.5 * edge_room:.2f}%)"

    if zeroed:
        return 0.0, rho, False, None

    denom = max(1.20, float(t2_pct))
    u = e_eff / denom
    if e_eff < 0.0:
        c_b = -10.0 * min(1.0, abs(e_eff) / 1.00)
    elif u <= 0.75:
        c_b = 16.0 * (u / 0.75)
    else:
        c_b = 16.0 - 6.0 * min(1.0, (u - 0.75) / 0.50)

    d_fr = 0.0
    if s_peak_6h is not None and current_spread_pct is not None and s_peak_6h > close_pct + 0.10:
        d_fr = max(0.0, min(1.0, (s_peak_6h - current_spread_pct) / max(s_peak_6h - close_pct, 1e-6)))

    rho_eff = rho if rho is not None else 1.0
    raw = rho_eff * c_b * (1.0 - d_fr) + 8.0 * tanh(float(carry_gain_b_pct) / 0.50)
    if prem_source == "median_anchor" and raw > 0.0:
        raw *= 0.7
    return round(max(-15.0, min(20.0, raw)), 2), rho, False, None


# ======================================================================
# §4 剧本 A 完整评估 & §5.5 预填 dry-run 校验
# ======================================================================


def measured_hourly_funding(
    *,
    market_type: str,
    funding_rate_pct: float | None,
    funding_next_rate_pct: float | None,
    interval_h: int | None,
    adverse_for_side: Literal["long", "short"],
) -> float | None:
    """实测等效小时资费（取当期与下期预测中更不利者，严禁由溢价推导）。"""
    if market_type == "spot":
        return 0.0
    if interval_h is None or interval_h <= 0:
        return None
    vals = [
        float(v)
        for v in (funding_rate_pct, funding_next_rate_pct)
        if v is not None and isfinite(float(v))
    ]
    if not vals:
        return None
    # 多腿怕正费率取 max；空腿怕负费率取 min
    worst_rate = max(vals) if adverse_for_side == "long" else min(vals)
    return worst_rate / float(interval_h)


def evaluate_plan_a_core(
    *,
    symbol: str,
    has_structural_crack: bool,
    fast_leg: LegCrackContext | None,
    slow_leg: LegCrackContext | None,
    fast_cap_h: float | None,
    slow_cap_h: float | None,
    fast_prem: float | None,
    slow_prem: float | None,
    delta_idx_pct: float | None,
    prem_source: AmbushPremSource,
    bid_s: float | None,
    ask_l: float | None,
    cost_rt_pct: float,
    peaks_pct: Sequence[float],
    carry_h_a: float | None,
    hl_stress_cap_h: float | None = None,
    # 失效判定上下文 (§4.4)
    polarity_reversed_3m: bool = False,
    crack_healed: bool = False,
    delta_idx_jump_pct: float = 0.0,
    time_stop_hit: bool = False,
    current_s_a_pct: float | None = None,
) -> dict[str, Any]:
    """§4 剧本 A 选边护栏、负门票（-0.65%..0）、成本账 EV 与 5 类失效纯函数。"""
    if not has_structural_crack or fast_leg is None or slow_leg is None:
        return {"status": "NEUTRAL_WAIT", "executable": False, "score_prem": 0.0, "block_reason": "纯多波震荡无裂纹，不出剧本 A"}
    if prem_source == "unavailable" or fast_prem is None or slow_prem is None:
        return {"status": "NEUTRAL_WAIT", "executable": False, "score_prem": 0.0, "block_reason": "溢价/指数源不可用"}

    m = (fast_prem + slow_prem) * 0.5
    sigma = 1 if m > 0 else (-1 if m < 0 else 0)
    # σ<0：多 fast / 空 slow；σ>0 镜像：多 slow / 空 fast
    if sigma < 0:
        buy_leg, sell_leg = fast_leg, slow_leg
        p_l, p_s = fast_prem, slow_prem
    else:
        buy_leg, sell_leg = slow_leg, fast_leg
        p_l, p_s = slow_prem, fast_prem

    prem_edge = round(p_s - p_l, 4)

    # 强弱腿冲突校验 (§4.1)
    h_f = fast_leg.interval_h or 8
    h_s = slow_leg.interval_h or 8
    if h_f < h_s and fast_cap_h is not None and slow_cap_h is not None and fast_cap_h < 0.85 * slow_cap_h:
        return {
            "status": "REGIME_CONFLICT",
            "executable": False,
            "prem_edge_pct": prem_edge,
            "score_prem": 0.0,
            "buy_leg": buy_leg,
            "sell_leg": sell_leg,
            "block_reason": "快腿等效上限低于慢腿 0.85×，存在快腿先封顶风险",
        }
    if fast_leg.cap_pct is not None and abs(m) >= 0.80 * abs(fast_leg.cap_pct):
        return {
            "status": "REGIME_CONFLICT",
            "executable": False,
            "prem_edge_pct": prem_edge,
            "score_prem": 0.0,
            "buy_leg": buy_leg,
            "sell_leg": sell_leg,
            "block_reason": "共模应力已逼近快腿上限 80%，停用剧本 A",
        }

    # 中性区三条门禁 (§4.1)
    neutral_reasons: list[str] = []
    if abs(m) < 0.15:
        neutral_reasons.append(f"共模溢价 |m|={abs(m):.2f}% < 0.15%")
    if sigma != 0 and min(p_l * sigma, p_s * sigma) < -0.10:
        neutral_reasons.append("双腿溢价异号抵消")
    if carry_h_a is not None and carry_h_a < -0.02:
        neutral_reasons.append(f"A 朝向实测净息差 {carry_h_a:+.3f}%/h < -0.02%/h")

    gamma = 0.0 if neutral_reasons else min(1.0, (abs(m) - 0.15) / 0.30)

    # 压力收息估算 G_A,stress
    eff_fast_ch = hl_stress_cap_h if hl_stress_cap_h is not None else (fast_cap_h or 0.0)
    pk_fast_h = abs(float(fast_leg.peak72h_abs_hourly_pct or eff_fast_ch))
    g_a_stress = (min(eff_fast_ch, pk_fast_h) - (slow_cap_h or 0.0)) * 8.0

    score_prem = compute_plan_a_prem_score(
        prem_edge_pct=prem_edge,
        delta_idx_pct=delta_idx_pct,
        gamma=gamma,
        g_a_stress_pct=g_a_stress,
        prem_source=prem_source,
    )

    # 5 类只读失效判定 (§4.4)
    inv_reasons: list[str] = []
    if polarity_reversed_3m:
        inv_reasons.append("共模极性反转持续 ≥3min")
    if carry_h_a is not None and carry_h_a <= -0.05:
        inv_reasons.append(f"A 朝向实测息差恶化至 {carry_h_a:+.3f}%/h (≤-0.05%/h)")
    if crack_healed:
        inv_reasons.append("结构裂纹已弥合（慢腿升频/扩顶/锁解除）")
    if delta_idx_jump_pct > 0.30:
        inv_reasons.append(f"跨所指数劈叉新增 {delta_idx_jump_pct:.2f}% (>0.30%)")
    if time_stop_hit:
        inv_reasons.append("超过 2 个慢腿周期未拉开且无正息差")

    if neutral_reasons:
        return {
            "status": "NEUTRAL_WAIT",
            "executable": False,
            "prem_edge_pct": prem_edge,
            "score_prem": score_prem,
            "gamma": gamma,
            "carry_h_pct": carry_h_a,
            "carry_gain_pct": round(g_a_stress, 4),
            "buy_leg": buy_leg,
            "sell_leg": sell_leg,
            "invalidation": AmbushInvalidationView(
                state="invalidated" if inv_reasons else "valid",
                reasons=inv_reasons,
            ),
            "block_reason": "；".join(neutral_reasons),
        }

    # 已抢跑判定
    if prem_edge <= -0.80:
        return {
            "status": "PRICED_IN",
            "executable": False,
            "prem_edge_pct": prem_edge,
            "score_prem": score_prem,
            "gamma": gamma,
            "carry_h_pct": carry_h_a,
            "carry_gain_pct": round(g_a_stress, 4),
            "buy_leg": buy_leg,
            "sell_leg": sell_leg,
            "invalidation": AmbushInvalidationView(
                state="invalidated" if inv_reasons else "valid",
                reasons=inv_reasons,
            ),
            "block_reason": f"价差已被抢跑 (prem_edge={prem_edge:+.2f}%)，建议改看剧本 B",
        }

    # BBO 可执行口径 (§4.2)
    if bid_s is None or ask_l is None or ask_l <= 0 or bid_s <= 0:
        return {
            "status": "WAIT_FLAT",
            "executable": False,
            "prem_edge_pct": prem_edge,
            "score_prem": score_prem,
            "buy_leg": buy_leg,
            "sell_leg": sell_leg,
            "block_reason": "缺少双腿 BBO 报价",
        }
    s_exec_a = round((bid_s - ask_l) / ask_l * 100.0, 4)

    # §4.3 拍板冻结：允许负门票 (-0.65% <= S_exec,A < 0)
    if s_exec_a < -0.65:
        return {
            "status": "COST_TOO_HIGH",
            "executable": False,
            "prem_edge_pct": prem_edge,
            "score_prem": score_prem,
            "gamma": gamma,
            "carry_h_pct": carry_h_a,
            "carry_gain_pct": round(g_a_stress, 4),
            "buy_leg": buy_leg,
            "sell_leg": sell_leg,
            "block_reason": f"可执行价差 {s_exec_a:+.2f}% < -0.65%，门票成本过高禁追",
        }

    open_a = floor_step(s_exec_a - 0.05, 0.05)
    negative_ticket = open_a < 0.0
    disable_close = negative_ticket
    strategy_intent = "REVERSE_FUNDING_CAPTURE" if negative_ticket else "SPREAD_REVERSION"

    # 目标清仓位 close_A = -round(0.6 * Qw_peak(0.5), 2)
    valid_peaks = [float(p) for p in peaks_pct if isfinite(p) and p > 0]
    med_peak = weighted_quantile(valid_peaks, [1.0] * len(valid_peaks), 0.50) if valid_peaks else 2.50
    close_a = -round(0.6 * (med_peak or 2.50), 2)

    min_room = max(0.80, float(cost_rt_pct))
    if not (close_a < open_a - min_room):
        return {
            "status": "COST_TOO_HIGH",
            "executable": False,
            "prem_edge_pct": prem_edge,
            "score_prem": score_prem,
            "gamma": gamma,
            "carry_h_pct": carry_h_a,
            "carry_gain_pct": round(g_a_stress, 4),
            "buy_leg": buy_leg,
            "sell_leg": sell_leg,
            "block_reason": f"毛价差空间 {open_a - close_a:.2f}% 不足最小门槛 {min_room:.2f}%",
        }

    # EV 核算 (§4.2，自动扣负门票)
    gross_a = open_a - close_a
    stop_a = max(0.80, 1.5 * float(cost_rt_pct))
    h_wait = 2.0 * float(slow_leg.interval_h or 4)
    if valid_peaks:
        p_hit = sum(1 for p in valid_peaks if p >= abs(close_a)) / float(len(valid_peaks))
    else:
        p_hit = 0.55
    p_hit = max(0.0, min(1.0, p_hit))
    adverse_carry = max(0.0, -(carry_h_a or 0.0)) * h_wait
    ev_a = round(p_hit * gross_a - (1.0 - p_hit) * stop_a - float(cost_rt_pct) - adverse_carry, 4)

    # 逆向价差止损校验 (§4.4 #3)
    if current_s_a_pct is not None and current_s_a_pct >= open_a + stop_a:
        inv_reasons.append(f"当前价差 {current_s_a_pct:+.2f}% 触及逆向止损线 {open_a + stop_a:+.2f}%")

    if inv_reasons:
        return {
            "status": "INVALIDATED",
            "executable": False,
            "prem_edge_pct": prem_edge,
            "score_prem": score_prem,
            "gamma": gamma,
            "carry_h_pct": carry_h_a,
            "carry_gain_pct": round(g_a_stress, 4),
            "buy_leg": buy_leg,
            "sell_leg": sell_leg,
            "open_a": open_a,
            "close_a": close_a,
            "ev_a": ev_a,
            "negative_ticket": negative_ticket,
            "disable_close": disable_close,
            "strategy_intent": strategy_intent,
            "invalidation": AmbushInvalidationView(state="invalidated", reasons=inv_reasons),
            "block_reason": "；".join(inv_reasons),
        }

    if ev_a < 0.30:
        return {
            "status": "COST_TOO_HIGH",
            "executable": False,
            "prem_edge_pct": prem_edge,
            "score_prem": score_prem,
            "gamma": gamma,
            "carry_h_pct": carry_h_a,
            "carry_gain_pct": round(g_a_stress, 4),
            "buy_leg": buy_leg,
            "sell_leg": sell_leg,
            "open_a": open_a,
            "close_a": close_a,
            "ev_a": ev_a,
            "negative_ticket": negative_ticket,
            "disable_close": disable_close,
            "strategy_intent": strategy_intent,
            "block_reason": f"期望净值 EV={ev_a:+.2f}% < +0.30% 门槛",
        }

    return {
        "status": "READY",
        "executable": True,
        "prem_edge_pct": prem_edge,
        "score_prem": score_prem,
        "gamma": gamma,
        "carry_h_pct": carry_h_a,
        "carry_gain_pct": round(g_a_stress, 4),
        "buy_leg": buy_leg,
        "sell_leg": sell_leg,
        "open_a": open_a,
        "close_a": close_a,
        "p_hit": round(p_hit, 3),
        "ev_a": ev_a,
        "negative_ticket": negative_ticket,
        "negative_ticket_warning": NEGATIVE_TICKET_WARNING if negative_ticket else None,
        "disable_close": disable_close,
        "strategy_intent": strategy_intent,
        "invalidation": AmbushInvalidationView(state="valid", reasons=[]),
        "block_reason": None,
    }


def validate_and_build_draft_prefill(
    *,
    symbol: str,
    plan_kind: Literal["A", "B"],
    buy_exchange: str,
    sell_exchange: str,
    buy_market_type: str,
    sell_market_type: str,
    buy_raw_symbol: str | None,
    sell_raw_symbol: str | None,
    buy_hl_dex: str | None,
    sell_hl_dex: str | None,
    open_spread_pct: float,
    close_spread_pct: float,
    disable_close: bool,
    strategy_intent: Literal["SPREAD_REVERSION", "REVERSE_FUNDING_CAPTURE"],
    buy_price_multiplier: float = 1.0,
    sell_price_multiplier: float = 1.0,
    leverage: int = DEFAULT_DRAFT_LEVERAGE,
    max_leverage: int = 10,
    max_trade_usdt: float = DEFAULT_DRAFT_MAX_TRADE_USDT,
    min_notional: float = DEFAULT_DRAFT_MIN_NOTIONAL,
    max_notional: float = DEFAULT_DRAFT_MAX_NOTIONAL,
    hl_gc_supported: bool = True,
    step_open_prefill: AmbushStepOpenPrefill | None = None,
    max_peak_pct: float | None = None,
    toxic_blocked: bool = False,
    prem_source: AmbushPremSource = "native",
) -> tuple[dict[str, Any] | None, AmbushStepOpenPrefill | None, str | None]:
    """§5.5 预填契约与 build_authoritative_paused_pair() dry-run 强校验。"""
    # 前置拦截
    if sell_market_type == "spot":
        return None, None, "卖腿为现货，禁止生成暂停卡预填"
    if (buy_hl_dex or "").strip() == "?" or (sell_hl_dex or "").strip() == "?":
        return None, None, "HL 子 DEX 未确认 (hl:?)，禁止生成预填"
    if toxic_blocked:
        return None, None, "毒路线近 72h 4h 均亏 ≤-1.00%，已拦截一键预填"
    if plan_kind == "B" and prem_source == "unavailable":
        return None, None, "溢价/指数源不可用，剧本 B 仅展示分位不提供预填"
    if plan_kind == "B" and open_spread_pct < 0:
        return None, None, "剧本 B 严禁负开仓价差"
    if open_spread_pct <= close_spread_pct:
        return None, None, f"开仓价差({open_spread_pct}%)必须严格大于清仓价差({close_spread_pct}%)"
    if plan_kind == "B" and max_peak_pct is not None and max_peak_pct > 0 and open_spread_pct > 1.2 * max_peak_pct + 1e-6:
        return None, None, f"挂单档位({open_spread_pct}%)超出 1.2×历史最大峰({max_peak_pct:.2f}%)"

    # 强制剧本 A 负门票与 builder 契约对齐
    eff_disable_close = bool(disable_close)
    eff_intent = strategy_intent
    if plan_kind == "A" and open_spread_pct < 0:
        eff_disable_close = True
        eff_intent = "REVERSE_FUNDING_CAPTURE"

    sym_clean = symbol.strip().upper()
    base_name = sym_clean
    for suf in ("USDT", "USDC", "USD"):
        if base_name.endswith(suf) and len(base_name) > len(suf):
            base_name = base_name[: -len(suf)]
            break

    b_base, b_mult = extract_canonical_base_and_multiplier(buy_raw_symbol or sym_clean)
    s_base, s_mult = extract_canonical_base_and_multiplier(sell_raw_symbol or sym_clean)
    eff_b_mult = (b_mult or 1.0) * (buy_price_multiplier or 1.0)
    eff_s_mult = (s_mult or 1.0) * (sell_price_multiplier or 1.0)
    cross_mult = abs(eff_b_mult - eff_s_mult) > 1e-6 or (bool(b_base) and bool(s_base) and b_base != s_base)

    if buy_market_type == "spot":
        pair_type: Literal["FF", "SF", "FR"] = "SF"
        pair_name = base_name
        reg_val = "1"
        rate_mult = "1"
    elif cross_mult:
        pair_type = "FR"
        left_n = (buy_raw_symbol or base_name).split(":", 1)[-1].upper().removesuffix("USDT").removesuffix("-USDT-SWAP").removesuffix("_USDT")
        right_n = (sell_raw_symbol or base_name).split(":", 1)[-1].upper().removesuffix("USDT").removesuffix("-USDT-SWAP").removesuffix("_USDT")
        pair_name = f"{left_n or base_name}-{right_n or base_name}"
        reg_val = "1"
        ratio_m = eff_s_mult / eff_b_mult if eff_b_mult > 0 else 1.0
        rate_mult = f"{ratio_m:g}"
    else:
        pair_type = "FF"
        pair_name = base_name
        reg_val = "1"
        rate_mult = "1"

    eff_b_dex = (buy_hl_dex or "").strip().lower() or (
        buy_raw_symbol.split(":", 1)[0].strip().lower()
        if (buy_raw_symbol and ":" in buy_raw_symbol)
        else None
    )
    eff_s_dex = (sell_hl_dex or "").strip().lower() or (
        sell_raw_symbol.split(":", 1)[0].strip().lower()
        if (sell_raw_symbol and ":" in sell_raw_symbol)
        else None
    )
    eff_max_lev = min(max(1, int(max_leverage)), 10)
    eff_lev = max(1, min(int(leverage), eff_max_lev))

    # Dry-run 1：单档校验
    pair, errs = build_authoritative_paused_pair(
        pair_type=pair_type,
        pair_name=pair_name,
        buy_exchange=buy_exchange,
        sell_exchange=sell_exchange,
        card_variant="non_gc",
        open_spread_pct=open_spread_pct,
        close_spread_pct=close_spread_pct,
        max_trade_usdt=max_trade_usdt,
        min_notional=min_notional,
        max_notional=max_notional,
        leverage=eff_lev,
        disable_close=eff_disable_close,
        strategy_intent=eff_intent,
        buy_raw_symbol=buy_raw_symbol,
        sell_raw_symbol=sell_raw_symbol,
        buy_hl_dex=eff_b_dex,
        sell_hl_dex=eff_s_dex,
        regression_value=reg_val,
        rate_multiply=rate_mult,
        max_leverage=eff_max_lev,
        hl_gc_supported=hl_gc_supported,
    )
    if errs or pair is None:
        logger.warning("structural_ambush dry-run failed sym=%s plan=%s errs=%s", symbol, plan_kind, errs)
        return None, None, f"预填 dry-run 失败: {'; '.join(errs)}"

    # 后置硬断言 (§5.5)
    if pair.get("status") is not False or pair.get("disableOpen") is not True:
        return None, None, "安全锁断言失败 (status/disableOpen)"
    if open_spread_pct >= 0 and pair.get("disableClose") is not False:
        return None, None, "正开仓断言失败 (disableClose 应为 False)"
    if open_spread_pct < 0:
        if plan_kind != "A" or pair.get("disableClose") is not True or eff_intent != "REVERSE_FUNDING_CAPTURE":
            return None, None, "负门票断言失败 (必须仅限剧本 A 且 disableClose=True + REVERSE_FUNDING_CAPTURE)"

    # Dry-run 2：若剧本 B 含 3 档 stepOpen，额外校验 stepOpen 负载且严格禁 stepClose
    validated_step_open: AmbushStepOpenPrefill | None = None
    if plan_kind == "B" and step_open_prefill is not None and len(step_open_prefill.tiers) == 3:
        t_list = [t.model_dump() for t in step_open_prefill.tiers]
        s_pair, s_errs = build_authoritative_paused_pair(
            pair_type=pair_type,
            pair_name=pair_name,
            buy_exchange=buy_exchange,
            sell_exchange=sell_exchange,
            card_variant="non_gc",
            open_spread_pct=step_open_prefill.tiers[0].open_pct,
            close_spread_pct=step_open_prefill.close_pct,
            max_trade_usdt=max_trade_usdt,
            min_notional=min_notional,
            max_notional=max_notional,
            leverage=eff_lev,
            disable_close=False,
            strategy_intent="SPREAD_REVERSION",
            buy_raw_symbol=buy_raw_symbol,
            sell_raw_symbol=sell_raw_symbol,
            buy_hl_dex=eff_b_dex,
            sell_hl_dex=eff_s_dex,
            regression_value=reg_val,
            rate_multiply=rate_mult,
            max_leverage=eff_max_lev,
            hl_gc_supported=hl_gc_supported,
            step_open=t_list,
        )
        if (
            not s_errs
            and s_pair is not None
            and s_pair.get("status") is False
            and s_pair.get("disableOpen") is True
            and s_pair.get("disableClose") is False
            and isinstance(s_pair.get("stepOpen"), list)
            and len(s_pair["stepOpen"]) == 3
            and not s_pair.get("stepClose")
        ):
            validated_step_open = step_open_prefill

    prefill: dict[str, Any] = {
        "symbol": sym_clean,
        "pair_type": pair_type,
        "pair_name": pair_name,
        "buy_exchange": buy_exchange.strip().lower(),
        "sell_exchange": sell_exchange.strip().lower(),
        "card_variant": "non_gc",
        "open_spread_pct": open_spread_pct,
        "close_spread_pct": close_spread_pct,
        "max_trade_usdt": max_trade_usdt,
        "min_notional": min_notional,
        "max_notional": max_notional,
        "leverage": eff_lev,
        "disable_close": eff_disable_close,
        "strategy_intent": eff_intent,
        "buy_raw_symbol": buy_raw_symbol,
        "sell_raw_symbol": sell_raw_symbol,
        "buy_market_type": buy_market_type,
        "sell_market_type": sell_market_type,
        "buy_hl_dex": eff_b_dex,
        "sell_hl_dex": eff_s_dex,
        "regression_value": reg_val,
        "rate_multiply": rate_mult,
        "max_leverage": eff_max_lev,
        "hl_gc_supported": hl_gc_supported,
    }
    return prefill, validated_step_open, None


# ======================================================================
# §6.1 有界数据结构（slots=True + array('H'/'f')，零 MarketSnapshot 引用）
# ======================================================================


class _GlobalBucketGrid:
    """864 个 5m 桶全局在线位图、全局拍数与 Top-100 删失阈（总计 ~4.3 KiB）。"""

    __slots__ = ("head_bucket", "online", "ticks", "theta_q")

    def __init__(self, head_bucket: int = 0) -> None:
        self.head_bucket = int(head_bucket)
        self.online = bytearray(WINDOW_BUCKETS)
        self.ticks = array("H", [0] * WINDOW_BUCKETS)
        self.theta_q = array("H", [50] * WINDOW_BUCKETS)  # 50 = 0.50%

    def advance_to(self, bucket_id: int) -> None:
        if self.head_bucket == 0:
            self.head_bucket = bucket_id
            return
        if bucket_id <= self.head_bucket:
            return
        shift = bucket_id - self.head_bucket
        if shift >= WINDOW_BUCKETS:
            self.online = bytearray(WINDOW_BUCKETS)
            self.ticks = array("H", [0] * WINDOW_BUCKETS)
            self.theta_q = array("H", [50] * WINDOW_BUCKETS)
        else:
            for step in range(1, shift + 1):
                slot = (self.head_bucket + step) % WINDOW_BUCKETS
                self.online[slot] = 0
                self.ticks[slot] = 0
                self.theta_q[slot] = 50
        self.head_bucket = bucket_id

    def mark_online(self, bucket_id: int) -> None:
        """实时快照仅置在线位 V[b]=1，不累加历史采样计数 ticks（防 alpha 低估）。"""
        if self.head_bucket == 0:
            self.head_bucket = bucket_id
        elif bucket_id > self.head_bucket:
            self.advance_to(bucket_id)
        if bucket_id <= self.head_bucket - WINDOW_BUCKETS:
            return
        slot = bucket_id % WINDOW_BUCKETS
        self.online[slot] = 1

    def record_tick(self, bucket_id: int, *, tick_theta_pct: float = 0.50) -> None:
        if self.head_bucket == 0:
            self.head_bucket = bucket_id
        elif bucket_id > self.head_bucket:
            self.advance_to(bucket_id)
        if bucket_id <= self.head_bucket - WINDOW_BUCKETS:
            return
        slot = bucket_id % WINDOW_BUCKETS
        self.online[slot] = 1
        if self.ticks[slot] < 65_535:
            self.ticks[slot] += 1
        tq = max(50, _quantize_001(tick_theta_pct))
        if tq > self.theta_q[slot]:
            self.theta_q[slot] = tq

    def chronological_arrays(self) -> tuple[list[int], list[int], list[float], int]:
        start_bucket = self.head_bucket - WINDOW_BUCKETS + 1
        v_out: list[int] = [0] * WINDOW_BUCKETS
        n_out: list[int] = [0] * WINDOW_BUCKETS
        th_out: list[float] = [0.50] * WINDOW_BUCKETS
        for i in range(WINDOW_BUCKETS):
            slot = (start_bucket + i) % WINDOW_BUCKETS
            v_out[i] = self.online[slot]
            n_out[i] = self.ticks[slot]
            th_out[i] = _dequantize_001(self.theta_q[slot])
        return v_out, n_out, th_out, start_bucket


class _RouteRolling:
    """单条有向路线 72h 稀疏 5m 桶与资费/HL 软顶统计（slots=True，array('H') 6B/桶）。"""

    __slots__ = (
        "route_key",
        "symbol",
        "pair_type",
        "buy_token",
        "buy_mt",
        "sell_token",
        "sell_mt",
        "bucket_ids",
        "max_q",
        "cnt",
        "peak_6h_q",
        "peak_6h_bucket",
        "max_abs_buy_funding_h",
        "max_abs_sell_funding_h",
        "last_bucket",
        "approx_waves",
        "total_cnt",
        "cached_wave_key",
        "cached_wave",
        "cached_pk6",
    )

    def __init__(
        self,
        route_key: str,
        symbol: str,
        pair_type: str,
        buy_token: str,
        buy_mt: str,
        sell_token: str,
        sell_mt: str,
    ) -> None:
        self.route_key = route_key
        self.symbol = symbol
        self.pair_type = pair_type
        self.buy_token = buy_token
        self.buy_mt = buy_mt
        self.sell_token = sell_token
        self.sell_mt = sell_mt
        self.bucket_ids = array("I")
        self.max_q = array("H")
        self.cnt = array("H")
        self.peak_6h_q = 0
        self.peak_6h_bucket = 0
        self.max_abs_buy_funding_h = 0.0
        self.max_abs_sell_funding_h = 0.0
        self.last_bucket = 0
        self.approx_waves = 0
        self.total_cnt = 0
        self.cached_wave_key: tuple[int, int, int, int, float] | None = None
        self.cached_wave: MultiWaveStats | None = None
        self.cached_pk6: float | None = None

    def observe(
        self,
        bucket_id: int,
        open_spread_pct: float,
        *,
        buy_funding_pct: float | None = None,
        sell_funding_pct: float | None = None,
        buy_iv: int | None = None,
        sell_iv: int | None = None,
    ) -> None:
        q = _quantize_001(open_spread_pct)
        self.total_cnt += 1
        if bucket_id > self.last_bucket:
            self.last_bucket = bucket_id
        if self.bucket_ids and self.bucket_ids[-1] == bucket_id:
            if q > self.max_q[-1]:
                self.max_q[-1] = q
            if self.cnt[-1] < 65_535:
                self.cnt[-1] += 1
        elif not self.bucket_ids or bucket_id > self.bucket_ids[-1]:
            self.bucket_ids.append(bucket_id)
            self.max_q.append(q)
            self.cnt.append(1)
            if q >= 100 and (len(self.bucket_ids) == 1 or self.max_q[-2] < 50):
                self.approx_waves += 1
        else:
            # 乱序补写：仅在少量尾桶中线性回填
            for idx in range(len(self.bucket_ids) - 1, max(-1, len(self.bucket_ids) - 32), -1):
                if self.bucket_ids[idx] == bucket_id:
                    if q > self.max_q[idx]:
                        self.max_q[idx] = q
                    if self.cnt[idx] < 65_535:
                        self.cnt[idx] += 1
                    break

        if buy_funding_pct is not None and buy_iv and buy_iv > 0:
            fh = abs(buy_funding_pct) / float(buy_iv)
            if fh > self.max_abs_buy_funding_h:
                self.max_abs_buy_funding_h = fh
        if sell_funding_pct is not None and sell_iv and sell_iv > 0:
            fh = abs(sell_funding_pct) / float(sell_iv)
            if fh > self.max_abs_sell_funding_h:
                self.max_abs_sell_funding_h = fh

        # 维护窗口上界（<= 864）
        cutoff = max(0, self.last_bucket - WINDOW_BUCKETS + 1)
        drop = 0
        n = len(self.bucket_ids)
        while drop < n and self.bucket_ids[drop] < cutoff:
            drop += 1
        if drop > 0:
            del self.bucket_ids[:drop]
            del self.max_q[:drop]
            del self.cnt[:drop]

    def to_slot_map(self, start_bucket: int) -> tuple[dict[int, tuple[float, int]], float | None]:
        out: dict[int, tuple[float, int]] = {}
        pk_6h: float | None = None
        cutoff_6h = start_bucket + WINDOW_BUCKETS - 72
        for b_id, mq, c in zip(self.bucket_ids, self.max_q, self.cnt):
            offset = int(b_id) - start_bucket
            if 0 <= offset < WINDOW_BUCKETS:
                val = _dequantize_001(mq)
                out[offset] = (val, int(c))
                if b_id >= cutoff_6h:
                    pk_6h = val if pk_6h is None else max(pk_6h, val)
        return out, pk_6h

    def get_wave_and_pk6(
        self,
        *,
        start_bucket: int,
        global_grid_rev: int,
        v_arr: Sequence[int],
        n_arr: Sequence[int],
        th_arr: Sequence[float],
        cost_rt_pct: float,
    ) -> tuple[MultiWaveStats, float | None]:
        """按路由桶版本与全局网格版本缓存多波分析，避免每拍对未变化路由重复跑 864 桶 4 遍迭代。"""
        if not self.bucket_ids:
            return _EMPTY_WAVE, None
        cache_key = (start_bucket, global_grid_rev, self.last_bucket, self.total_cnt, round(cost_rt_pct, 3))
        if self.cached_wave is not None and self.cached_wave_key == cache_key:
            return self.cached_wave, self.cached_pk6
        slot_map, pk6 = self.to_slot_map(start_bucket)
        if not slot_map:
            wave = _EMPTY_WAVE
        else:
            wave = analyze_multi_wave_and_censoring(
                route_buckets=slot_map,
                global_online=v_arr,
                global_ticks=n_arr,
                global_theta_pct=th_arr,
                cost_rt_pct=cost_rt_pct,
            )
        self.cached_wave_key = cache_key
        self.cached_wave = wave
        self.cached_pk6 = pk6
        return wave, pk6


class _LiveTroughRing:
    """入池对实时 24h 5m 谷值环（array('f', 288)，~1.15 KiB）。"""

    __slots__ = ("head_bucket", "first_bucket", "mins")

    def __init__(self) -> None:
        self.head_bucket = 0
        self.first_bucket = 0
        self.mins = array("f", [float("nan")] * LIVE_RING_BUCKETS)

    def observe(self, bucket_id: int, spread_pct: float) -> None:
        if not isfinite(spread_pct):
            return
        if self.first_bucket == 0:
            self.first_bucket = bucket_id
            self.head_bucket = bucket_id
        elif bucket_id > self.head_bucket:
            shift = bucket_id - self.head_bucket
            if shift >= LIVE_RING_BUCKETS:
                for i in range(LIVE_RING_BUCKETS):
                    self.mins[i] = float("nan")
            else:
                for s in range(1, shift + 1):
                    self.mins[(self.head_bucket + s) % LIVE_RING_BUCKETS] = float("nan")
            self.head_bucket = bucket_id
        if bucket_id <= self.head_bucket - LIVE_RING_BUCKETS:
            return
        slot = bucket_id % LIVE_RING_BUCKETS
        cur = self.mins[slot]
        if math.isnan(cur) or spread_pct < cur:
            self.mins[slot] = float(spread_pct)

    def coverage_hours_and_values(self) -> tuple[float, list[float]]:
        if self.first_bucket == 0:
            return 0.0, []
        vals = [float(v) for v in self.mins if not math.isnan(v)]
        span_h = (self.head_bucket - self.first_bucket + 1) * (BUCKET_SECONDS / 3600.0)
        return min(24.0, span_h), vals


class _OutcomeRolling:
    """§5.4 毒路线与健康兄弟路线 72h 4h-horizon 聚合标量（slots=True，~130 B）。"""

    __slots__ = (
        "route_key",
        "symbol",
        "n_eff",
        "sum_pnl",
        "sum_mae",
        "sum_mfe",
        "sum_funding",
        "last_pnl_1",
        "last_pnl_2",
        "last_mfe_1",
        "last_mfe_2",
    )

    def __init__(self, route_key: str, symbol: str) -> None:
        self.route_key = route_key
        self.symbol = symbol
        self.n_eff = 0.0
        self.sum_pnl = 0.0
        self.sum_mae = 0.0
        self.sum_mfe = 0.0
        self.sum_funding = 0.0
        self.last_pnl_1: float | None = None
        self.last_pnl_2: float | None = None
        self.last_mfe_1: float | None = None
        self.last_mfe_2: float | None = None

    def observe(
        self,
        *,
        pnl_end: float | None,
        mae_pct: float | None,
        mfe_pct: float | None,
        funding_realized: float | None,
        approx: int,
        late_s: float,
    ) -> None:
        if approx == 1 and late_s > 900.0:
            return
        if pnl_end is None or not isfinite(pnl_end):
            return
        w = 0.5 if approx == 1 else 1.0
        self.n_eff += w
        self.sum_pnl += w * float(pnl_end)
        if mae_pct is not None and isfinite(mae_pct):
            self.sum_mae += w * float(mae_pct)
        if mfe_pct is not None and isfinite(mfe_pct):
            self.sum_mfe += w * float(mfe_pct)
        if funding_realized is not None and isfinite(funding_realized):
            self.sum_funding += w * float(funding_realized)
        self.last_pnl_2 = self.last_pnl_1
        self.last_pnl_1 = float(pnl_end)
        self.last_mfe_2 = self.last_mfe_1
        self.last_mfe_1 = float(mfe_pct) if (mfe_pct is not None and isfinite(mfe_pct)) else None

    def evaluate_toxic(self, alt_safe_hint: str | None = None) -> tuple[AmbushToxicView, float | None]:
        if self.n_eff <= 0:
            return AmbushToxicView(alt_safe_route_hint=alt_safe_hint), None
        mean_pnl = round(self.sum_pnl / self.n_eff, 4)
        mean_mae = round(self.sum_mae / self.n_eff, 4)
        mean_funding = round(self.sum_funding / self.n_eff, 4)
        recent_bad = (
            self.last_pnl_1 is not None
            and self.last_pnl_2 is not None
            and self.last_mfe_1 is not None
            and self.last_mfe_2 is not None
            and self.last_pnl_1 <= -0.50
            and self.last_pnl_2 <= -0.50
            and self.last_mfe_1 < 0.40
            and self.last_mfe_2 < 0.40
        )
        is_toxic = self.n_eff >= 3.0 and (mean_pnl <= -0.80 or mean_mae <= -1.80 or recent_bad)
        prefill_blocked = self.n_eff >= 3.0 and mean_pnl <= -1.00
        return (
            AmbushToxicView(
                flag=is_toxic,
                n=int(round(self.n_eff)),
                mean_pnl_4h_pct=mean_pnl,
                mean_mae_4h_pct=mean_mae,
                prefill_blocked=prefill_blocked,
                alt_safe_route_hint=alt_safe_hint,
            ),
            mean_funding,
        )


# ======================================================================
# §6 主调度服务 StructuralAmbushService
# ======================================================================


class StructuralAmbushService:
    """#T068 结构埋伏池后台单例服务（全容器有界并登记 cache_census.py）。"""

    def __init__(
        self,
        *,
        app_state: Any,
        enabled: bool = True,
        hydrate_delay_seconds: float = DEFAULT_HYDRATE_DELAY_SECONDS,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        keep_top_n: int = DEFAULT_KEEP_TOP_N,
        min_volume_crypto_usdt: float = MIN_VOLUME_CRYPTO_USDT,
        min_volume_hip3_usdt: float = MIN_VOLUME_HIP3_USDT,
        hip3_max_book_spread_pct: float = MAX_HIP3_BOOK_SPREAD_PCT,
        now_fn: Callable[[], datetime] | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.state = app_state
        self.enabled = bool(enabled)
        self.hydrate_delay_seconds = max(0.0, float(hydrate_delay_seconds))
        self.poll_interval_seconds = max(5.0, float(poll_interval_seconds))
        self.keep_top_n = max(1, int(keep_top_n))
        self.min_volume_crypto_usdt = float(min_volume_crypto_usdt)
        self.min_volume_hip3_usdt = float(min_volume_hip3_usdt)
        self.hip3_max_book_spread_pct = float(hip3_max_book_spread_pct)
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._sleep_fn = sleep_fn or asyncio.sleep

        # 以下 6 个容器全部显式登记于 app.runtime.cache_census:SERVICE_PATHS
        self._route_stats: OrderedDict[str, _RouteRolling] = OrderedDict()
        self._live_rings: OrderedDict[str, _LiveTroughRing] = OrderedDict()
        self._outcome_stats: OrderedDict[str, _OutcomeRolling] = OrderedDict()
        self._opp_route_map: OrderedDict[str, str] = OrderedDict()
        self._board: tuple[AmbushPairItem, ...] = ()
        self._cracks_by_route: dict[str, tuple[dict[str, Any], ...]] = {}

        self._global_grid = _GlobalBucketGrid()
        self._last_opp_id: int = 0
        self._last_outcome_snap_id: int = 0
        self._hydrated: bool = False
        self._generated_at_ms: int = 0

    # ------------------------------------------------------------------
    # O(1) 热路径只读接口（零 SQL）
    # ------------------------------------------------------------------

    def get_cracks_for_route(self, canonical_route_key: str) -> list[dict[str, Any]] | None:
        hit = self._cracks_by_route.get(canonical_route_key)
        return list(hit) if hit else None

    def get_board(
        self,
        *,
        filter_mode: str = "all",
        limit: int = 60,
        risk_settings: Any = None,
        now_dt: datetime | None = None,
    ) -> AmbushBoardResponse:
        """请求时 O(80) 纯内存过滤 + #T064 按剧本方向逐一判定（零 SQL）。"""
        from app.api.routes_triage import _is_dict_route_muted

        now_u = _as_utc(now_dt or self._now_fn())
        flt = (filter_mode or "all").strip().lower()
        lim = max(1, min(int(limit), MAX_AMBUSH_POOL_ITEMS))

        items_out: list[AmbushPairItem] = []
        muted_hidden = 0
        a_ready = 0
        b_ready = 0

        for item in self._board:
            pa = item.plan_a
            pb = item.plan_b
            if risk_settings is not None:
                a_has_dir = bool(pa.buy_token and pa.sell_token)
                b_has_dir = bool(pb.buy_token and pb.sell_token)
                a_route_dict = _plan_to_mute_route_dict(item.symbol, pa, item.legs) if a_has_dir else _pair_leg_route_dict(item.symbol, item.legs.x, item.legs.y)
                b_route_dict = _plan_to_mute_route_dict(item.symbol, pb, item.legs) if b_has_dir else _pair_leg_route_dict(item.symbol, item.legs.y, item.legs.x)
                a_muted = _is_dict_route_muted(
                    a_route_dict, fallback_symbol=item.symbol, risk_settings=risk_settings, now_dt=now_u
                )
                b_muted = _is_dict_route_muted(
                    b_route_dict, fallback_symbol=item.symbol, risk_settings=risk_settings, now_dt=now_u
                )
                if (a_muted and b_muted) or (not a_has_dir and b_muted) or (not b_has_dir and a_muted):
                    muted_hidden += 1
                    continue
                if a_has_dir and a_muted:
                    pa = pa.model_copy(
                        update={
                            "status": "MUTED_DIRECTION",
                            "executable": False,
                            "draft_prefill": None,
                            "step_open_prefill": None,
                            "block_reason": "该方向已被 #T064 静音屏蔽",
                        }
                    )
                if b_has_dir and b_muted:
                    pb = pb.model_copy(
                        update={
                            "status": "MUTED_DIRECTION",
                            "executable": False,
                            "draft_prefill": None,
                            "step_open_prefill": None,
                            "block_reason": "该方向已被 #T064 静音屏蔽",
                        }
                    )
                if (a_has_dir and a_muted) or (b_has_dir and b_muted):
                    item = item.model_copy(update={"plan_a": pa, "plan_b": pb})

            if flt == "flat" and item.stage != "flat":
                continue
            if flt == "rising" and item.stage != "rising":
                continue
            if flt == "volcano" and item.volcano.waves_72h < 3:
                continue

            if item.plan_a.status == "READY" and item.plan_a.executable:
                a_ready += 1
            if item.plan_b.status == "READY" and item.plan_b.executable:
                b_ready += 1
            items_out.append(item)

        return AmbushBoardResponse(
            items=items_out[:lim],
            summary=AmbushBoardSummary(
                count=len(items_out),
                a_ready=a_ready,
                b_ready=b_ready,
                muted_hidden=muted_hidden,
            ),
            warming_up=not self._hydrated,
            generated_at_ms=self._generated_at_ms or int(now_u.timestamp() * 1000),
            schema_version=1,
        )

    def get_summary_count(self, *, risk_settings: Any = None, now_dt: datetime | None = None) -> int:
        return self.get_board(filter_mode="all", limit=MAX_AMBUSH_POOL_ITEMS, risk_settings=risk_settings, now_dt=now_dt).summary.count

    # ------------------------------------------------------------------
    # 实时快照登记（维护 _opp_route_map、_live_rings 与在线位图 V[b]）
    # ------------------------------------------------------------------

    def observe_live_snapshot(self, now: datetime | None = None) -> None:
        store = getattr(self.state, "snapshot_store", None)
        if store is None:
            return
        now_u = _as_utc(now or self._now_fn())
        bucket_id = int(now_u.timestamp()) // BUCKET_SECONDS
        opps = store.get_opportunities() if hasattr(store, "get_opportunities") else ()
        if opps:
            self._global_grid.mark_online(bucket_id)
        active_ring_keys = set(self._live_rings.keys())
        for opp in opps:
            b_tok = exchange_route_token(opp.buy_exchange, hl_dex=opp.buy_dex, raw_symbol=opp.buy_raw_symbol)
            s_tok = exchange_route_token(opp.sell_exchange, hl_dex=opp.sell_dex, raw_symbol=opp.sell_raw_symbol)
            rk = build_directed_route_key(
                opp.symbol, b_tok, opp.buy_market_type.value, s_tok, opp.sell_market_type.value, opp.type.value
            )
            if opp.id:
                self._opp_route_map[opp.id] = rk
                self._opp_route_map.move_to_end(opp.id)
                while len(self._opp_route_map) > MAX_OPP_ROUTE_MAP:
                    self._opp_route_map.popitem(last=False)
            if rk in active_ring_keys:
                self._live_rings[rk].observe(bucket_id, float(opp.open_spread_pct))

    # ------------------------------------------------------------------
    # 历史水合与 60s 增量扫描（§6.2：直连 app.state.db，严禁 JSON 解析与阻塞）
    # ------------------------------------------------------------------

    def _resolve_history_route_key(
        self,
        *,
        opp_id: str,
        symbol: str,
        pair_type: str,
        buy_ex: str,
        buy_mt: str,
        sell_ex: str,
        sell_mt: str,
    ) -> tuple[str, str, str] | None:
        """§5.3 缺 hl_dex 列防串路：含 HL 查内存映射或显式前缀，无法唯一确认则丢弃。"""
        b_l = (buy_ex or "").strip().lower().removeprefix("gc-")
        s_l = (sell_ex or "").strip().lower().removeprefix("gc-")
        has_hl = b_l in ("hyperliquid", "hl") or s_l in ("hyperliquid", "hl")
        if not has_hl:
            rk = build_directed_route_key(symbol, b_l, buy_mt, s_l, sell_mt, pair_type)
            return rk, b_l, s_l

        mapped = self._opp_route_map.get(opp_id)
        if mapped:
            parts = mapped.split("|")
            if len(parts) == 3 and "->" in parts[1]:
                lhs, rhs = parts[1].split("->", 1)
                b_tok = lhs.rsplit(":", 1)[0]
                s_tok = rhs.rsplit(":", 1)[0]
                if b_tok != "hl:?" and s_tok != "hl:?":
                    return mapped, b_tok, s_tok

        # 若 opp_id 自身携带显式 <dex>:<coin> 前缀（非纯 16 位 sha1），允许解析
        m = _HL_EXPLICIT_DEX_RE.search(opp_id or "")
        if m:
            dex = m.group(1).strip().lower()
            if dex and dex != "?":
                b_tok = f"hl:{'' if dex == 'main' else dex}" if b_l in ("hyperliquid", "hl") else b_l
                s_tok = f"hl:{'' if dex == 'main' else dex}" if s_l in ("hyperliquid", "hl") else s_l
                rk = build_directed_route_key(symbol, b_tok, buy_mt, s_tok, sell_mt, pair_type)
                return rk, b_tok, s_tok

        # 宁缺毋滥：无法唯一确定 HL dex，直接丢弃该行防串路
        return None

    def _get_or_create_route_rolling(
        self,
        rk: str,
        symbol: str,
        pair_type: str,
        buy_token: str,
        buy_mt: str,
        sell_token: str,
        sell_mt: str,
    ) -> _RouteRolling:
        rr = self._route_stats.get(rk)
        if rr is not None:
            self._route_stats.move_to_end(rk)
            return rr
        if len(self._route_stats) >= MAX_TRACKED_ROUTES:
            # 优先淘汰 n72 < 3 的冷路线
            victim = next((k for k, v in self._route_stats.items() if v.approx_waves < 3), None)
            if victim is not None:
                self._route_stats.pop(victim, None)
            else:
                self._route_stats.popitem(last=False)
        rr = _RouteRolling(rk, symbol, pair_type, buy_token, buy_mt, sell_token, sell_mt)
        self._route_stats[rk] = rr
        return rr

    async def hydrate_from_db(self, *, now: datetime | None = None) -> int:
        """冷启动 72h 水合：keyset id 分页 + NOT EXISTS(market_invalid_opportunities) + 每页 sleep(0.02)。"""
        db = getattr(self.state, "db", None)
        if db is None:
            self._hydrated = True
            return 0

        self.observe_live_snapshot(now=now)
        now_u = _as_utc(now or self._now_fn())
        since_iso = (now_u - timedelta(hours=HISTORY_RETENTION_HOURS)).isoformat()

        try:
            async with db.execute(
                "SELECT MIN(id) AS min_id FROM opportunity_history WHERE observed_at >= ?",
                (since_iso,),
            ) as cursor:
                row = await cursor.fetchone()
            min_id = int(row["min_id"]) if (row is not None and row["min_id"] is not None) else 0
        except Exception as exc:  # noqa: BLE001
            logger.debug("structural_ambush hydrate min_id skipped: %s", type(exc).__name__)
            self._hydrated = True
            return 0

        cur_id = max(min_id - 1, self._last_opp_id) if min_id > 0 else self._last_opp_id
        total_rows = 0
        if min_id > 0:
            total_rows = await self._scan_history_pages(db, cur_id=cur_id, yield_between_pages=True)

        await self._scan_outcomes_incremental(db, now_u=now_u)
        self._hydrated = True
        return total_rows

    async def _scan_history_pages(self, db: Any, *, cur_id: int, yield_between_pages: bool) -> int:
        processed = 0
        pending_tick_ts: str | None = None
        pending_tick_bucket: int = 0
        pending_tick_rows: int = 0
        pending_tick_min_spread: float = 999.0

        def _flush_tick() -> None:
            nonlocal pending_tick_ts, pending_tick_rows, pending_tick_min_spread
            if pending_tick_ts is None:
                return
            theta = (
                max(DEFAULT_MIN_OPEN_SPREAD_PCT, pending_tick_min_spread)
                if pending_tick_rows >= self.keep_top_n
                else DEFAULT_MIN_OPEN_SPREAD_PCT
            )
            self._global_grid.record_tick(pending_tick_bucket, tick_theta_pct=theta)
            pending_tick_ts = None
            pending_tick_rows = 0
            pending_tick_min_spread = 999.0

        while True:
            try:
                async with db.execute(
                    """
                    SELECT h.id, h.observed_at, h.opportunity_id, h.type, h.symbol,
                           h.buy_exchange, h.buy_market_type, h.sell_exchange, h.sell_market_type,
                           h.open_spread_scaled,
                           h.funding_rate_buy_scaled, h.funding_rate_sell_scaled,
                           h.buy_funding_interval_hours, h.sell_funding_interval_hours
                    FROM opportunity_history h
                    WHERE h.id > ?
                      AND NOT EXISTS (
                        SELECT 1 FROM market_invalid_opportunities inv
                        WHERE inv.opportunity_id = h.opportunity_id
                          AND h.observed_at <= inv.observed_at
                      )
                    ORDER BY h.id ASC
                    LIMIT ?
                    """,
                    (cur_id, HISTORY_PAGE_LIMIT),
                ) as cursor:
                    rows = await cursor.fetchall()
            except Exception as exc:  # noqa: BLE001
                logger.debug("structural_ambush history scan failed: %s", type(exc).__name__)
                break

            if not rows:
                break

            for r in rows:
                row_id = int(r["id"])
                if row_id > cur_id:
                    cur_id = row_id
                obs_str = str(r["observed_at"] or "")
                ts_s = _parse_iso_ts(obs_str)
                if ts_s is None:
                    continue
                bucket_id = int(ts_s) // BUCKET_SECONDS
                open_sp = float(r["open_spread_scaled"]) / PERCENT_SCALE

                if pending_tick_ts != obs_str:
                    _flush_tick()
                    pending_tick_ts = obs_str
                    pending_tick_bucket = bucket_id
                    pending_tick_rows = 0
                    pending_tick_min_spread = 999.0
                pending_tick_rows += 1
                if open_sp < pending_tick_min_spread:
                    pending_tick_min_spread = open_sp

                resolved = self._resolve_history_route_key(
                    opp_id=str(r["opportunity_id"] or ""),
                    symbol=str(r["symbol"] or ""),
                    pair_type=str(r["type"] or "FF"),
                    buy_ex=str(r["buy_exchange"] or ""),
                    buy_mt=str(r["buy_market_type"] or "future"),
                    sell_ex=str(r["sell_exchange"] or ""),
                    sell_mt=str(r["sell_market_type"] or "future"),
                )
                if resolved is None:
                    continue
                rk, b_tok, s_tok = resolved
                rr = self._get_or_create_route_rolling(
                    rk,
                    str(r["symbol"] or "").upper(),
                    str(r["type"] or "FF").upper(),
                    b_tok,
                    str(r["buy_market_type"] or "future").lower(),
                    s_tok,
                    str(r["sell_market_type"] or "future").lower(),
                )
                bf = (float(r["funding_rate_buy_scaled"]) / PERCENT_SCALE) if r["funding_rate_buy_scaled"] is not None else None
                sf = (float(r["funding_rate_sell_scaled"]) / PERCENT_SCALE) if r["funding_rate_sell_scaled"] is not None else None
                b_iv = int(r["buy_funding_interval_hours"]) if r["buy_funding_interval_hours"] else None
                s_iv = int(r["sell_funding_interval_hours"]) if r["sell_funding_interval_hours"] else None
                rr.observe(
                    bucket_id,
                    open_sp,
                    buy_funding_pct=bf,
                    sell_funding_pct=sf,
                    buy_iv=b_iv,
                    sell_iv=s_iv,
                )
                processed += 1

            self._last_opp_id = max(self._last_opp_id, cur_id)
            if len(rows) < HISTORY_PAGE_LIMIT:
                break
            if yield_between_pages:
                await self._sleep_fn(0.02)

        _flush_tick()
        return processed

    async def _scan_outcomes_incremental(self, db: Any, *, now_u: datetime) -> int:
        since_ms = int((now_u - timedelta(hours=HISTORY_RETENTION_HOURS)).timestamp() * 1000)
        try:
            async with db.execute(
                """
                SELECT s.id AS snap_id, s.symbol, s.primary_route_key,
                       o.pnl_end, o.mae_pct, o.mfe_pct, o.funding_realized, o.approx, o.late_s
                FROM semi_snapshots s
                JOIN semi_outcomes o ON o.snapshot_id = s.id
                WHERE o.horizon_m = 240
                  AND s.ts_ms >= ?
                  AND s.id > ?
                ORDER BY s.id ASC
                LIMIT 2000
                """,
                (since_ms, self._last_outcome_snap_id),
            ) as cursor:
                rows = await cursor.fetchall()
        except Exception:  # noqa: BLE001 - 测试最小 DB 可能未建 semi_snapshots 表
            return 0

        cnt = 0
        for r in rows:
            sid = int(r["snap_id"])
            if sid > self._last_outcome_snap_id:
                self._last_outcome_snap_id = sid
            rk = str(r["primary_route_key"] or "").strip()
            sym = str(r["symbol"] or "").strip().upper()
            if not rk or not sym:
                continue
            st = self._outcome_stats.get(rk)
            if st is None:
                while len(self._outcome_stats) >= MAX_OUTCOME_STATS:
                    self._outcome_stats.popitem(last=False)
                st = _OutcomeRolling(rk, sym)
                self._outcome_stats[rk] = st
            else:
                self._outcome_stats.move_to_end(rk)
            st.observe(
                pnl_end=r["pnl_end"],
                mae_pct=r["mae_pct"],
                mfe_pct=r["mfe_pct"],
                funding_realized=r["funding_realized"],
                approx=int(r["approx"] or 0),
                late_s=float(r["late_s"] or 0.0),
            )
            cnt += 1
        return cnt

    # ------------------------------------------------------------------
    # 评分重建（每 150 路线 yield sleep(0)，O(K) K<=768）
    # ------------------------------------------------------------------

    async def rebuild_board(self, *, now: datetime | None = None) -> tuple[AmbushPairItem, ...]:
        now_u = _as_utc(now or self._now_fn())
        now_ms = int(now_u.timestamp() * 1000)
        now_s = int(now_u.timestamp())

        store = getattr(self.state, "snapshot_store", None)
        if store is None:
            self._board = ()
            self._cracks_by_route = {}
            self._generated_at_ms = now_ms
            return self._board

        all_markets: Sequence[MarketSnapshot] = (
            store.get_all_markets() if hasattr(store, "get_all_markets") else ()
        )
        if not all_markets:
            self._board = ()
            self._cracks_by_route = {}
            self._generated_at_ms = now_ms
            return self._board

        # 索引新鲜市场：按 canonical symbol 分组（仅作本轮局部引用，函数返回即销毁）
        by_symbol: dict[str, list[MarketSnapshot]] = {}
        cex_indices_by_base: dict[str, list[float]] = {}
        for m in all_markets:
            age_s = (now_u - _as_utc(m.timestamp)).total_seconds()
            if age_s > 180.0:
                continue
            sym_u = m.symbol.strip().upper()
            by_symbol.setdefault(sym_u, []).append(m)
            if m.market_type == MarketType.FUTURE and m.index_price and m.index_price > 0:
                ex_l = m.exchange.strip().lower()
                if ex_l not in ("hyperliquid", "hl", "lighter", "rh-lighter"):
                    base, mult = extract_canonical_base_and_multiplier(m.raw_symbol or sym_u)
                    eff_m = (mult or 1.0) * (m.symbol_alias_price_multiplier or 1.0)
                    if base and eff_m > 0:
                        cex_indices_by_base.setdefault(base, []).append(m.index_price / eff_m)

        # 预先按 symbol 收集历史路线，供快速查找（每个无向对合并两个方向）
        v_arr, n_arr, th_arr, start_bucket = self._global_grid.chronological_arrays()
        pf_mem = getattr(self.state, "premium_funding_memory", None)
        iv_tracker = getattr(self.state, "interval_transition_tracker", None)
        rule_idx = getattr(self.state, "funding_rule_index", None)
        delist_ctx = getattr(self.state, "delisting_context", None)
        div_ctx = getattr(self.state, "dividend_context", None)
        open_gate = getattr(self.state, "exchange_open_gate", None)

        # 按 symbol 汇总健康兄弟路线（用于毒路线 alt_safe_route_hint）
        healthy_sibling_by_sym: dict[str, str] = {}
        for ost in self._outcome_stats.values():
            if ost.n_eff >= 3.0 and (ost.sum_mfe / ost.n_eff) >= 1.20 and (ost.sum_pnl / ost.n_eff) > 0.0:
                healthy_sibling_by_sym.setdefault(ost.symbol, ost.route_key)

        items: list[AmbushPairItem] = []
        new_cracks_by_route: dict[str, tuple[dict[str, Any], ...]] = {}
        global_grid_rev = sum(n_arr)
        slice_start = time.perf_counter()

        # 按币种预聚合每条腿历史最大绝对小时费率，避免在 O(L^2) 内层循环重复扫描
        hist_fh_by_sym_tok: dict[tuple[str, str], float] = {}
        for rr in self._route_stats.values():
            kb = (rr.symbol, rr.buy_token)
            if rr.max_abs_buy_funding_h > hist_fh_by_sym_tok.get(kb, 0.0):
                hist_fh_by_sym_tok[kb] = rr.max_abs_buy_funding_h
            ks = (rr.symbol, rr.sell_token)
            if rr.max_abs_sell_funding_h > hist_fh_by_sym_tok.get(ks, 0.0):
                hist_fh_by_sym_tok[ks] = rr.max_abs_sell_funding_h

        for sym_u, sym_markets in by_symbol.items():
            if (time.perf_counter() - slice_start) >= 0.008:
                await self._sleep_fn(0.0)
                slice_start = time.perf_counter()

            # 筛选符合成交额/点差准入的腿（§2.4 含 HIP-3）
            eligible_legs: list[MarketSnapshot] = []
            for m in sym_markets:
                if m.bid <= 0 or m.ask <= 0:
                    continue
                is_hip3 = _is_hip3_stock_leg(m.exchange, m.dex, m.raw_symbol)
                vol = m.volume_24h_usdt
                min_v = self.min_volume_hip3_usdt if is_hip3 else self.min_volume_crypto_usdt
                if vol is None or vol < min_v:
                    continue
                if is_hip3:
                    mid = (m.bid + m.ask) * 0.5
                    book_sp = (m.ask - m.bid) / mid * 100.0 if mid > 0 else 99.0
                    if book_sp > self.hip3_max_book_spread_pct:
                        continue
                eligible_legs.append(m)

            if len(eligible_legs) < 2:
                continue

            # 限制单币种组合上限防爆炸
            eligible_legs.sort(key=lambda x: -(x.volume_24h_usdt or 0.0))
            eligible_legs = eligible_legs[:10]

            # 单币每腿只构造 1 次 token / eff_mult / LegCrackContext（O(L) 替代 O(L^2)）
            leg_meta: list[tuple[MarketSnapshot, str, float, float, LegCrackContext]] = []
            for m in eligible_legs:
                tok = exchange_route_token(m.exchange, hl_dex=m.dex, raw_symbol=m.raw_symbol)
                _, m_mult = extract_canonical_base_and_multiplier(m.raw_symbol or sym_u)
                eff_m = (m_mult or 1.0) * (m.symbol_alias_price_multiplier or 1.0)
                mid_norm = ((m.bid + m.ask) * 0.5) / eff_m if eff_m > 0 else 0.0
                ctx = self._build_leg_crack_ctx(
                    m,
                    sym_markets=sym_markets,
                    pf_mem=pf_mem,
                    iv_tracker=iv_tracker,
                    hist_max_fh=hist_fh_by_sym_tok.get((sym_u, tok), 0.0),
                    now_u=now_u,
                )
                leg_meta.append((m, tok, eff_m, mid_norm, ctx))

            for i in range(len(leg_meta)):
                for j in range(i + 1, len(leg_meta)):
                    if (time.perf_counter() - slice_start) >= 0.008:
                        await self._sleep_fn(0.0)
                        slice_start = time.perf_counter()

                    mx, tok_x, eff_mx, mid_x, ctx_x = leg_meta[i]
                    my, tok_y, eff_my, mid_y, ctx_y = leg_meta[j]
                    if mx.market_type == MarketType.SPOT and my.market_type == MarketType.SPOT:
                        continue
                    if tok_x == tok_y and mx.market_type == my.market_type:
                        continue
                    # 统一无向排序键
                    if (tok_x, mx.market_type.value) > (tok_y, my.market_type.value):
                        mx, my = my, mx
                        tok_x, tok_y = tok_y, tok_x
                        eff_mx, eff_my = eff_my, eff_mx
                        mid_x, mid_y = mid_y, mid_x
                        ctx_x, ctx_y = ctx_y, ctx_x

                    # 异币碰撞拦截：除倍率中间价比 >= 2× 直接排除 (§2.4)
                    if mid_x <= 0 or mid_y <= 0 or max(mid_x, mid_y) / min(mid_x, mid_y) >= 2.0:
                        continue

                    item = self._evaluate_undirected_pair(
                        symbol=sym_u,
                        mx=mx,
                        my=my,
                        tok_x=tok_x,
                        tok_y=tok_y,
                        eff_mx=eff_mx,
                        eff_my=eff_my,
                        ctx_x=ctx_x,
                        ctx_y=ctx_y,
                        sym_markets=sym_markets,
                        peer_cex_indices=cex_indices_by_base.get(
                            extract_canonical_base_and_multiplier(mx.raw_symbol or sym_u)[0], ()
                        ),
                        v_arr=v_arr,
                        n_arr=n_arr,
                        th_arr=th_arr,
                        start_bucket=start_bucket,
                        global_grid_rev=global_grid_rev,
                        pf_mem=pf_mem,
                        rule_idx=rule_idx,
                        delist_ctx=delist_ctx,
                        div_ctx=div_ctx,
                        open_gate=open_gate,
                        healthy_sibling_hint=healthy_sibling_by_sym.get(sym_u),
                        now_u=now_u,
                        now_s=now_s,
                        now_ms=now_ms,
                    )
                    if item is not None:
                        items.append(item)
                        if len(new_cracks_by_route) < MAX_CRACKS_BY_ROUTE and item.cracks:
                            crack_dicts = tuple(c.model_dump() for c in item.cracks)
                            for b_m, s_m in ((mx, my), (my, mx)):
                                if s_m.market_type == MarketType.SPOT:
                                    continue
                                pt = "SF" if b_m.market_type == MarketType.SPOT else "FF"
                                ck = build_canonical_triage_route_key(
                                    sym_u,
                                    pair_type=pt,
                                    buy_exchange=b_m.exchange,
                                    sell_exchange=s_m.exchange,
                                    buy_market_type=b_m.market_type.value,
                                    sell_market_type=s_m.market_type.value,
                                    buy_raw_symbol=b_m.raw_symbol,
                                    sell_raw_symbol=s_m.raw_symbol,
                                    buy_hl_dex=b_m.dex,
                                    sell_hl_dex=s_m.dex,
                                )
                                new_cracks_by_route[ck] = crack_dicts

        items.sort(key=lambda it: (-it.score, -it.volcano.peak72_pct, it.pair_key))
        top_items = tuple(items[:MAX_AMBUSH_POOL_ITEMS])

        # 为入池对维护实时 24h 谷值环（上限 160 = 80×2）
        desired_rings: set[str] = set()
        for it in top_items:
            if it.plan_a.route_key:
                desired_rings.add(it.plan_a.route_key)
            if it.plan_b.route_key:
                desired_rings.add(it.plan_b.route_key)
        for rk in list(self._live_rings.keys()):
            if rk not in desired_rings:
                self._live_rings.pop(rk, None)
        for rk in desired_rings:
            if rk not in self._live_rings and len(self._live_rings) < MAX_LIVE_RINGS:
                self._live_rings[rk] = _LiveTroughRing()

        self._board = top_items
        self._cracks_by_route = new_cracks_by_route
        self._generated_at_ms = now_ms
        return top_items

    def _extract_hl_soft_cap_samples(
        self,
        mkt: MarketSnapshot,
        pf_mem: Any,
        iv_tracker: Any,
    ) -> tuple[tuple[int, float, float], ...]:
        """提取时间严格对齐的 (hour_bucket, premium_pct, funding_rate_pct) 样本（统一小时键，绝不混拼当前 premium）。"""
        if mkt.exchange.strip().lower() not in ("hyperliquid", "hl"):
            return ()
        samples: list[tuple[int, float, float]] = []
        if pf_mem is not None and hasattr(pf_mem, "_lookup_ring"):
            pf_key = _market_pf_key(mkt.exchange, mkt.market_type, mkt.symbol, mkt.raw_symbol, mkt.dex)
            ring = pf_mem._lookup_ring(pf_key)
            if ring is not None:
                for b_min, p_val, f_val in zip(ring.buckets, ring.premiums, ring.fundings):
                    if not (math.isnan(p_val) or math.isnan(f_val)):
                        # 桶键统一折算至小时（b_min // 60），与 detect_hl_empirical_soft_cap 的不同结算小时语义严格对齐
                        samples.append((int(b_min) // 60, float(p_val), float(f_val)))
        return tuple(samples[-MAX_HL_SAMPLES_PER_LEG:])

    def _build_leg_crack_ctx(
        self,
        mkt: MarketSnapshot,
        *,
        sym_markets: Sequence[MarketSnapshot],
        pf_mem: Any,
        iv_tracker: Any,
        hist_max_fh: float,
        now_u: datetime,
    ) -> LegCrackContext:
        phase = "STABLE"
        urgency = "none"
        rule_family = ""
        target_iv: int | None = None
        if iv_tracker is not None and hasattr(iv_tracker, "get_leg_state") and mkt.market_type == MarketType.FUTURE:
            try:
                ls = iv_tracker.get_leg_state(mkt, peer_markets=sym_markets, now=now_u)
                phase = str(getattr(ls, "phase", "STABLE") or "STABLE")
                urgency = str(getattr(ls, "urgency", "none") or "none")
                rule_family = str(getattr(ls, "rule_family", "") or "")
                target_iv = getattr(ls, "target_interval_hours", None)
            except Exception:  # noqa: BLE001
                pass

        cap_pct = mkt.funding_cap_pct
        floor_pct = mkt.funding_floor_pct
        ex_l = mkt.exchange.strip().lower()
        cap_src: AmbushCapSource = "AUTHORITATIVE"
        if mkt.market_type == MarketType.SPOT or ex_l in ("lighter", "rh-lighter"):
            cap_src = "MISSING"
        elif ex_l in ("hyperliquid", "hl"):
            cap_src = "PROTOCOL_CEILING"
        elif cap_pct is None:
            cap_src = "MISSING"

        cap_expanded = False
        bound_hit_72h = False
        high_bind_settles = 0
        if pf_mem is not None and hasattr(pf_mem, "_lookup_ring") and mkt.market_type == MarketType.FUTURE:
            pf_key = _market_pf_key(mkt.exchange, mkt.market_type, mkt.symbol, mkt.raw_symbol, mkt.dex)
            ring = pf_mem._lookup_ring(pf_key)
            if ring is not None:
                if getattr(ring, "last_cap_jump", None) is not None:
                    cap_expanded = True
                if cap_pct and cap_pct > 0:
                    seen_h: set[int] = set()
                    for b_min, f_val in zip(ring.buckets, ring.fundings):
                        if not math.isnan(f_val):
                            if abs(f_val) >= 0.75 * abs(cap_pct):
                                bound_hit_72h = True
                            if abs(f_val) >= 0.90 * abs(cap_pct):
                                seen_h.add(int(b_min) // 60)
                    high_bind_settles = len(seen_h)

        if cap_pct and cap_pct > 0 and mkt.funding_interval_hours and hist_max_fh >= 0.75 * (abs(cap_pct) / mkt.funding_interval_hours):
            bound_hit_72h = True

        return LegCrackContext(
            exchange=ex_l,
            hl_dex=mkt.dex,
            raw_symbol=mkt.raw_symbol,
            market_type=mkt.market_type.value,
            interval_h=mkt.funding_interval_hours,
            cap_pct=cap_pct,
            floor_pct=floor_pct,
            cap_source=cap_src,
            funding_rate_pct=mkt.funding_rate_pct,
            funding_next_rate_pct=mkt.funding_next_rate_pct,
            peak72h_abs_hourly_pct=hist_max_fh if hist_max_fh > 0 else None,
            bound_hit_72h=bound_hit_72h,
            high_bind_settles_72h=high_bind_settles,
            phase=phase,
            urgency=urgency,
            rule_family=rule_family,
            target_interval_h=target_iv,
            cap_expanded=cap_expanded,
            hl_soft_cap_samples=self._extract_hl_soft_cap_samples(mkt, pf_mem, iv_tracker),
        )

    def _evaluate_undirected_pair(
        self,
        *,
        symbol: str,
        mx: MarketSnapshot,
        my: MarketSnapshot,
        tok_x: str,
        tok_y: str,
        eff_mx: float,
        eff_my: float,
        ctx_x: LegCrackContext,
        ctx_y: LegCrackContext,
        sym_markets: Sequence[MarketSnapshot],
        peer_cex_indices: Sequence[float],
        v_arr: Sequence[int],
        n_arr: Sequence[int],
        th_arr: Sequence[float],
        start_bucket: int,
        global_grid_rev: int,
        pf_mem: Any,
        rule_idx: Any,
        delist_ctx: Any,
        div_ctx: Any,
        open_gate: Any,
        healthy_sibling_hint: str | None,
        now_u: datetime,
        now_s: int,
        now_ms: int,
    ) -> AmbushPairItem | None:
        # 1) 廉价前置：先查双方向历史路由是否存在，再做轻量裂纹预判，彻底跳过无历史且无活裂纹的冷对
        pt_xy = "SF" if mx.market_type == MarketType.SPOT else "FF"
        pt_yx = "SF" if my.market_type == MarketType.SPOT else "FF"
        rk_xy = build_directed_route_key(symbol, tok_x, mx.market_type.value, tok_y, my.market_type.value, pt_xy)
        rk_yx = build_directed_route_key(symbol, tok_y, my.market_type.value, tok_x, mx.market_type.value, pt_yx)
        rr_xy = self._route_stats.get(rk_xy)
        rr_yx = self._route_stats.get(rk_yx)
        has_history = (rr_xy is not None and bool(rr_xy.bucket_ids)) or (rr_yx is not None and bool(rr_yx.bucket_ids))

        # 毒路线双方向均严重亏 -> 整对出池 (§2.3 ③)
        ost_xy = self._outcome_stats.get(rk_xy)
        ost_yx = self._outcome_stats.get(rk_yx)
        if (
            ost_xy is not None and ost_yx is not None
            and ost_xy.n_eff >= 3.0 and ost_yx.n_eff >= 3.0
            and (ost_xy.sum_pnl / ost_xy.n_eff) <= -0.80
            and (ost_yx.sum_pnl / ost_yx.n_eff) <= -0.80
        ):
            return None

        # 无历史时快速验证是否可能触发结构裂纹且满足 w_bind=1（否则必然被准入闸门 1/2 淘汰，直接跳过）
        if not has_history:
            quick_sign = -1 if ((mx.premium_index_pct or 0.0) + (my.premium_index_pct or 0.0)) <= 0 else 1
            q_cap, q_meta = evaluate_cap_mismatch(ctx_x, ctx_y, stress_sign=quick_sign)
            if q_cap is None or float(q_meta.get("w_bind", 0.4)) < 0.99:
                return None

        # 2) 排雷：下架硬雷 (§2.4；派息排雷移至去噪溢价就绪后统一执行，传入完整溢价/费率与 72h 冷却窗)
        for b_m, s_m in ((mx, my), (my, mx)):
            if s_m.market_type == MarketType.SPOT:
                continue
            if delist_ctx is not None and hasattr(delist_ctx, "build_red_flag"):
                try:
                    dflag = delist_ctx.build_red_flag(
                        symbol,
                        buy_exchange=b_m.exchange.lower(),
                        buy_market_type=b_m.market_type.value,
                        sell_exchange=s_m.exchange.lower(),
                        sell_market_type=s_m.market_type.value,
                        buy_raw_symbol=b_m.raw_symbol,
                        sell_raw_symbol=s_m.raw_symbol,
                        now=now_u,
                    )
                    if isinstance(dflag, dict) and dflag.get("severity") == "hard" and dflag.get("on_route_leg"):
                        return None
                except Exception:  # noqa: BLE001
                    pass

        cost_xy = _estimate_cost_rt_pct(
            pair_type=pt_xy, buy_exchange=mx.exchange, sell_exchange=my.exchange,
            buy_bid=mx.bid, buy_ask=mx.ask, sell_bid=my.bid, sell_ask=my.ask,
        )
        cost_yx = _estimate_cost_rt_pct(
            pair_type=pt_yx, buy_exchange=my.exchange, sell_exchange=mx.exchange,
            buy_bid=my.bid, buy_ask=my.ask, sell_bid=mx.bid, sell_ask=mx.ask,
        )

        # 按路由缓存 wave 分析结果（桶或全局网格未变时 O(1) 复用；空路由直接返 _EMPTY_WAVE 零循环）
        wave_xy, pk6_xy = (
            rr_xy.get_wave_and_pk6(
                start_bucket=start_bucket,
                global_grid_rev=global_grid_rev,
                v_arr=v_arr,
                n_arr=n_arr,
                th_arr=th_arr,
                cost_rt_pct=cost_xy,
            )
            if rr_xy is not None
            else (_EMPTY_WAVE, None)
        )
        wave_yx, pk6_yx = (
            rr_yx.get_wave_and_pk6(
                start_bucket=start_bucket,
                global_grid_rev=global_grid_rev,
                v_arr=v_arr,
                n_arr=n_arr,
                th_arr=th_arr,
                cost_rt_pct=cost_yx,
            )
            if rr_yx is not None
            else (_EMPTY_WAVE, None)
        )

        # 剧本 B 方向严格取自历史波峰主方向（不看 s_now 符号！§5.5 P2-1）
        xy_valid_b = my.market_type != MarketType.SPOT
        yx_valid_b = mx.market_type != MarketType.SPOT
        if xy_valid_b and yx_valid_b:
            b_is_xy = (wave_xy.peak72_pct, wave_xy.waves_72h) >= (wave_yx.peak72_pct, wave_yx.waves_72h)
        elif xy_valid_b:
            b_is_xy = True
        elif yx_valid_b:
            b_is_xy = False
        else:
            return None

        b_wave = wave_xy if b_is_xy else wave_yx
        b_pk6 = pk6_xy if b_is_xy else pk6_yx
        b_rk = rk_xy if b_is_xy else rk_yx
        b_cost = cost_xy if b_is_xy else cost_yx
        b_buy_m, b_sell_m = (mx, my) if b_is_xy else (my, mx)
        b_buy_tok, b_sell_tok = (tok_x, tok_y) if b_is_xy else (tok_y, tok_x)
        b_eff_buy, b_eff_sell = (eff_mx, eff_my) if b_is_xy else (eff_my, eff_mx)

        # 单边断锚一票否决 (§2.3)
        if b_wave.floor_rising_veto:
            return None

        # 双腿去噪溢价与指数劈叉 (§3.1 & §3.5)
        raw_px, _ = resolve_leg_premium_pct(mx)
        raw_py, _ = resolve_leg_premium_pct(my)
        if pf_mem is not None and hasattr(pf_mem, "denoised_premium_pct"):
            if mx.market_type == MarketType.FUTURE:
                px_d, _, _ = pf_mem.denoised_premium_pct(
                    _market_pf_key(mx.exchange, mx.market_type, mx.symbol, mx.raw_symbol, mx.dex),
                    now_s=now_s, current_premium_pct=raw_px,
                )
                raw_px = px_d if px_d is not None else raw_px
            if my.market_type == MarketType.FUTURE:
                py_d, _, _ = pf_mem.denoised_premium_pct(
                    _market_pf_key(my.exchange, my.market_type, my.symbol, my.raw_symbol, my.dex),
                    now_s=now_s, current_premium_pct=raw_py,
                )
                raw_py = py_d if py_d is not None else raw_py

        px, py, delta_idx, prem_source, anchor_sev = resolve_index_split_and_premiums(
            prem_l=raw_px,
            prem_s=raw_py,
            index_l=mx.index_price,
            index_s=my.index_price,
            mark_l=mx.mark_price or ((mx.bid + mx.ask) * 0.5),
            mark_s=my.mark_price or ((my.bid + my.ask) * 0.5),
            mult_l=eff_mx,
            mult_s=eff_my,
            peer_cex_norm_indices=peer_cex_indices,
        )
        if anchor_sev:
            return None

        # 2b) 派息排雷（#T073）：层 ① 实锤公告/Event-Intel + 层 ② 无公告疑似派息抢跑；
        # 埋伏池显式传 post_ex_grace_hours=72 覆盖 72h 假波峰回看窗，命中 triggered 一律剔除
        if div_ctx is not None and hasattr(div_ctx, "evaluate_route"):
            for b_m, s_m, b_prem, s_prem, eff_b, eff_s in (
                (mx, my, px, py, eff_mx, eff_my),
                (my, mx, py, px, eff_my, eff_mx),
            ):
                if s_m.market_type == MarketType.SPOT:
                    continue
                open_sp: float | None = None
                if b_m.ask > 0 and s_m.bid > 0 and eff_b > 0 and eff_s > 0:
                    norm_ask_b = b_m.ask / eff_b
                    norm_bid_s = s_m.bid / eff_s
                    if norm_ask_b > 0:
                        open_sp = (norm_bid_s - norm_ask_b) / norm_ask_b * 100.0
                ref_px = s_m.mark_price if (s_m.mark_price and s_m.mark_price > 0) else (
                    ((s_m.bid + s_m.ask) * 0.5) if (s_m.bid > 0 and s_m.ask > 0) else None
                )
                try:
                    dres = div_ctx.evaluate_route(
                        symbol,
                        buy_exchange=b_m.exchange.lower(),
                        buy_market_type=b_m.market_type.value,
                        buy_raw_symbol=b_m.raw_symbol,
                        buy_hl_dex=b_m.dex,
                        sell_exchange=s_m.exchange.lower(),
                        sell_market_type=s_m.market_type.value,
                        sell_raw_symbol=s_m.raw_symbol,
                        sell_hl_dex=s_m.dex,
                        buy_premium_pct=b_prem,
                        sell_premium_pct=s_prem,
                        buy_funding_rate_pct=b_m.funding_rate_pct,
                        sell_funding_rate_pct=s_m.funding_rate_pct,
                        buy_funding_interval_hours=b_m.funding_interval_hours,
                        sell_funding_interval_hours=s_m.funding_interval_hours,
                        open_spread_pct=open_sp,
                        ref_price=ref_px,
                        ref_price_multiplier=eff_s if eff_s > 0 else 1.0,
                        now=now_u,
                        post_ex_grace_hours=72.0,
                    )
                    if getattr(dres, "triggered", False):
                        return None
                    # evaluate_route 对层 ①/② 均对称评估双腿，首条有效方向即可覆盖整对
                    break
                except Exception:  # noqa: BLE001
                    pass

        stress_sign = -1 if ((px or 0.0) + (py or 0.0)) <= 0 else 1
        cap_crack, cap_meta = evaluate_cap_mismatch(ctx_x, ctx_y, stress_sign=stress_sign)
        int_crack, int_meta = evaluate_interval_asymmetry(
            ctx_x,
            ctx_y,
            symbol=symbol,
            w_bind_slow=float(cap_meta.get("w_bind", 0.4)),
            waves_72h=max(wave_xy.waves_72h, wave_yx.waves_72h),
            funding_rule_index=rule_idx,
            now=now_u,
        )

        cracks: list[AmbushCrackView] = []
        if cap_crack is not None:
            cracks.append(cap_crack)
        if int_crack is not None:
            cracks.append(int_crack)
        if b_wave.score_wave > 0.0:
            cracks.append(
                AmbushCrackView(
                    kind="MULTI_WAVE_VOLATILE",
                    sub_kind="MULTI_WAVE_REVERTING",
                    score=b_wave.score_wave,
                    badge_text=f"⚡ 72h {b_wave.waves_72h}波",
                )
            )

        # 准入闸门 1 & 2 (§2.4)：至少一项裂纹 > 0，且活火山（peak72 >= 1.5% 或 慢腿 w_bind=1）
        if not cracks:
            return None
        peak72_any = max(wave_xy.peak72_pct, wave_yx.peak72_pct)
        if peak72_any < 1.50 and float(cap_meta.get("w_bind", 0.4)) < 0.99:
            return None

        # 识别强弱腿（供剧本 A）
        has_struct_crack = (cap_crack is not None) or (int_crack is not None)
        fast_side = cap_meta.get("fast_side") or int_meta.get("fast_side")
        slow_side = cap_meta.get("slow_side") or int_meta.get("slow_side")
        if fast_side == "x" and slow_side == "y":
            fast_ctx, slow_ctx = ctx_x, ctx_y
            fast_m, slow_m = mx, my
            eff_fast, eff_slow = eff_mx, eff_my
            fast_ch, slow_ch = cap_meta["x_cap_h_pct"], cap_meta["y_cap_h_pct"]
            fast_p, slow_p = px, py
        elif fast_side == "y" and slow_side == "x":
            fast_ctx, slow_ctx = ctx_y, ctx_x
            fast_m, slow_m = my, mx
            eff_fast, eff_slow = eff_my, eff_mx
            fast_ch, slow_ch = cap_meta["y_cap_h_pct"], cap_meta["x_cap_h_pct"]
            fast_p, slow_p = py, px
        else:
            fast_ctx = slow_ctx = None
            fast_m = slow_m = None
            eff_fast = eff_slow = 1.0
            fast_ch = slow_ch = fast_p = slow_p = None

        # 计算剧本 A
        plan_a = self._assemble_plan_a(
            symbol=symbol,
            has_struct_crack=has_struct_crack,
            fast_ctx=fast_ctx,
            slow_ctx=slow_ctx,
            fast_m=fast_m,
            slow_m=slow_m,
            eff_fast=eff_fast,
            eff_slow=eff_slow,
            fast_ch=fast_ch,
            slow_ch=slow_ch,
            fast_p=fast_p,
            slow_p=slow_p,
            delta_idx=delta_idx,
            prem_source=prem_source,
            hl_stress_cap_h=cap_meta.get("hl_stress_cap_h"),
            b_wave=b_wave,
            open_gate=open_gate,
            now_u=now_u,
        )

        # 计算剧本 B
        plan_b = self._assemble_plan_b(
            symbol=symbol,
            b_rk=b_rk,
            b_buy_m=b_buy_m,
            b_sell_m=b_sell_m,
            b_eff_buy=b_eff_buy,
            b_eff_sell=b_eff_sell,
            b_buy_tok=b_buy_tok,
            b_sell_tok=b_sell_tok,
            b_prem_l=px if b_is_xy else py,
            b_prem_s=py if b_is_xy else px,
            delta_idx=delta_idx,
            prem_source=prem_source,
            b_wave=b_wave,
            b_pk6=b_pk6,
            b_cost=b_cost,
            healthy_sibling_hint=healthy_sibling_hint,
            open_gate=open_gate,
        )

        # 当前 B 方向实时价差与总分 (§2.4 & §3.4)
        cur_s_b: float | None = None
        if b_buy_m.ask > 0 and b_sell_m.bid > 0:
            norm_ask = b_buy_m.ask / (eff_mx if b_is_xy else eff_my)
            norm_bid = b_sell_m.bid / (eff_my if b_is_xy else eff_mx)
            mid_bs = (norm_ask + norm_bid) * 0.5
            if mid_bs > 0:
                cur_s_b = round((norm_bid - norm_ask) / mid_bs * 100.0, 4)

        s_cap = cap_crack.score if cap_crack is not None else 0.0
        s_int = int_crack.score if int_crack is not None else 0.0
        s_crack = min(35.0, s_cap + s_int)
        s_volcano = round(10.0 * sat(peak72_any, 1.5, 8.0), 2)
        is_flat = cur_s_b is not None and abs(cur_s_b) <= 0.60
        if is_flat:
            s_prem_main = max(plan_a.score_prem, 0.8 * plan_b.score_prem)
            s_window = 20.0 if plan_a.status == "READY" else 14.0
            stage: AmbushStage = "flat"
        elif plan_a.status == "PRICED_IN":
            s_prem_main = plan_b.score_prem
            s_window = 15.0 if plan_b.status == "READY" else 8.0
            stage = "rising"
        else:
            s_prem_main = max(plan_a.score_prem, plan_b.score_prem)
            s_window = 14.0 if (plan_b.status == "READY" or plan_a.status == "READY") else 8.0
            stage = "volcano" if b_wave.waves_72h >= 6 and (cur_s_b is not None and cur_s_b >= 1.20) else "rising"

        toxic_penalty = -30.0 if plan_b.toxic.flag else 0.0
        s_total = round(max(0.0, min(100.0, s_crack + b_wave.score_wave + s_volcano + s_window + s_prem_main + toxic_penalty)), 2)

        fh_x = measured_hourly_funding(
            market_type=mx.market_type.value, funding_rate_pct=mx.funding_rate_pct,
            funding_next_rate_pct=mx.funding_next_rate_pct, interval_h=mx.funding_interval_hours, adverse_for_side="long",
        )
        fh_y = measured_hourly_funding(
            market_type=my.market_type.value, funding_rate_pct=my.funding_rate_pct,
            funding_next_rate_pct=my.funding_next_rate_pct, interval_h=my.funding_interval_hours, adverse_for_side="long",
        )
        degraded_reasons: list[str] = []
        if cap_meta.get("data_degraded"):
            degraded_reasons.append("费率上限来自超过 24h 的缓存回退")
        if prem_source != "native":
            degraded_reasons.append(f"溢价来源降级: {prem_source}")

        pair_key = f"{symbol}|{tok_x}:{mx.market_type.value}--{tok_y}:{my.market_type.value}"
        return AmbushPairItem(
            pair_key=pair_key,
            symbol=symbol,
            legs=AmbushPairLegsView(
                x=AmbushLegView(
                    exchange=mx.exchange.lower(),
                    hl_dex=mx.dex,
                    raw_symbol=mx.raw_symbol,
                    interval_h=mx.funding_interval_hours,
                    cap_pct=cap_meta["x_cap_pct"],
                    cap_h_pct=cap_meta["x_cap_h_pct"],
                    cap_source=cap_meta["x_cap_source"],
                    hl_soft_cap_pct=cap_meta["x_hl_soft_cap_pct"],
                    premium_pct=round(px, 4) if px is not None else None,
                    funding_h_pct=round(fh_x, 4) if fh_x is not None else None,
                    phase=ctx_x.phase,
                    lock_kind=int_meta["x_lock_kind"],
                ),
                y=AmbushLegView(
                    exchange=my.exchange.lower(),
                    hl_dex=my.dex,
                    raw_symbol=my.raw_symbol,
                    interval_h=my.funding_interval_hours,
                    cap_pct=cap_meta["y_cap_pct"],
                    cap_h_pct=cap_meta["y_cap_h_pct"],
                    cap_source=cap_meta["y_cap_source"],
                    hl_soft_cap_pct=cap_meta["y_hl_soft_cap_pct"],
                    premium_pct=round(py, 4) if py is not None else None,
                    funding_h_pct=round(fh_y, 4) if fh_y is not None else None,
                    phase=ctx_y.phase,
                    lock_kind=int_meta["y_lock_kind"],
                ),
            ),
            cracks=cracks,
            volcano=AmbushVolcanoView(
                peak72_pct=b_wave.peak72_pct,
                waves_72h=b_wave.waves_72h,
                rev_ratio=b_wave.rev_ratio,
                alpha=b_wave.alpha,
                tau=b_wave.tau,
                sparkline_96=list(b_wave.sparkline_96),
            ),
            index=AmbushIndexView(split_pct=delta_idx, prem_source=prem_source),
            plan_a=plan_a,
            plan_b=plan_b,
            score=s_total,
            current_spread_pct=cur_s_b,
            stage=stage,
            data_degraded=bool(degraded_reasons),
            degraded_reasons=degraded_reasons,
            updated_at_ms=now_ms,
        )

    def _assemble_plan_a(
        self,
        *,
        symbol: str,
        has_struct_crack: bool,
        fast_ctx: LegCrackContext | None,
        slow_ctx: LegCrackContext | None,
        fast_m: MarketSnapshot | None,
        slow_m: MarketSnapshot | None,
        eff_fast: float = 1.0,
        eff_slow: float = 1.0,
        fast_ch: float | None,
        slow_ch: float | None,
        fast_p: float | None,
        slow_p: float | None,
        delta_idx: float | None,
        prem_source: AmbushPremSource,
        hl_stress_cap_h: float | None,
        b_wave: MultiWaveStats,
        open_gate: Any,
        now_u: datetime,
    ) -> AmbushPlanView:
        if not has_struct_crack or fast_ctx is None or slow_ctx is None or fast_m is None or slow_m is None:
            return AmbushPlanView(status="NEUTRAL_WAIT", executable=False, block_reason="无结构裂纹，不出剧本 A")

        m_val = ((fast_p or 0.0) + (slow_p or 0.0)) * 0.5
        if m_val <= 0:
            buy_m, sell_m = fast_m, slow_m
            eff_buy, eff_sell = (eff_fast or 1.0), (eff_slow or 1.0)
        else:
            buy_m, sell_m = slow_m, fast_m
            eff_buy, eff_sell = (eff_slow or 1.0), (eff_fast or 1.0)

        fh_l = measured_hourly_funding(
            market_type=buy_m.market_type.value, funding_rate_pct=buy_m.funding_rate_pct,
            funding_next_rate_pct=buy_m.funding_next_rate_pct, interval_h=buy_m.funding_interval_hours, adverse_for_side="long",
        )
        fh_s = measured_hourly_funding(
            market_type=sell_m.market_type.value, funding_rate_pct=sell_m.funding_rate_pct,
            funding_next_rate_pct=sell_m.funding_next_rate_pct, interval_h=sell_m.funding_interval_hours, adverse_for_side="short",
        )
        carry_h_a = round(fh_s - fh_l, 4) if (fh_l is not None and fh_s is not None) else None

        pt_a = "SF" if buy_m.market_type == MarketType.SPOT else "FF"
        cost_a = _estimate_cost_rt_pct(
            pair_type=pt_a, buy_exchange=buy_m.exchange, sell_exchange=sell_m.exchange,
            buy_bid=buy_m.bid, buy_ask=buy_m.ask, sell_bid=sell_m.bid, sell_ask=sell_m.ask,
        )
        res = evaluate_plan_a_core(
            symbol=symbol,
            has_structural_crack=True,
            fast_leg=fast_ctx,
            slow_leg=slow_ctx,
            fast_cap_h=fast_ch,
            slow_cap_h=slow_ch,
            fast_prem=fast_p,
            slow_prem=slow_p,
            delta_idx_pct=delta_idx,
            prem_source=prem_source,
            bid_s=sell_m.bid / eff_sell,
            ask_l=buy_m.ask / eff_buy,
            cost_rt_pct=cost_a,
            peaks_pct=[v for _, v in b_wave.peaks],
            carry_h_a=carry_h_a,
            hl_stress_cap_h=hl_stress_cap_h,
        )

        b_tok = exchange_route_token(buy_m.exchange, hl_dex=buy_m.dex, raw_symbol=buy_m.raw_symbol)
        s_tok = exchange_route_token(sell_m.exchange, hl_dex=sell_m.dex, raw_symbol=sell_m.raw_symbol)
        rk_a = build_directed_route_key(symbol, b_tok, buy_m.market_type.value, s_tok, sell_m.market_type.value, pt_a)

        status: AmbushPlanStatus = res["status"]
        executable = bool(res.get("executable"))
        draft_prefill: dict[str, Any] | None = None
        block_reason: str | None = res.get("block_reason")
        tiers: list[AmbushTierView] = []

        if res.get("open_a") is not None and res.get("close_a") is not None:
            tiers.append(
                AmbushTierView(
                    label="A",
                    open_pct=float(res["open_a"]),
                    close_pct=float(res["close_a"]),
                    close_basis="plan_a",
                    hit_ratio=res.get("p_hit"),
                    ev_pct=res.get("ev_a"),
                )
            )
        if executable and res.get("open_a") is not None and res.get("close_a") is not None:
            max_lev = self._resolve_route_max_lev(open_gate, buy_m, sell_m)
            draft_prefill, _, err_msg = validate_and_build_draft_prefill(
                symbol=symbol,
                plan_kind="A",
                buy_exchange=buy_m.exchange,
                sell_exchange=sell_m.exchange,
                buy_market_type=buy_m.market_type.value,
                sell_market_type=sell_m.market_type.value,
                buy_raw_symbol=buy_m.raw_symbol,
                sell_raw_symbol=sell_m.raw_symbol,
                buy_hl_dex=buy_m.dex,
                sell_hl_dex=sell_m.dex,
                open_spread_pct=float(res["open_a"]),
                close_spread_pct=float(res["close_a"]),
                disable_close=bool(res.get("disable_close", False)),
                strategy_intent=res.get("strategy_intent", "SPREAD_REVERSION"),
                buy_price_multiplier=buy_m.symbol_alias_price_multiplier,
                sell_price_multiplier=sell_m.symbol_alias_price_multiplier,
                leverage=min(DEFAULT_DRAFT_LEVERAGE, max_lev),
                max_leverage=max_lev,
                prem_source=prem_source,
            )
            if draft_prefill is None:
                executable = False
                block_reason = err_msg

        return AmbushPlanView(
            route_key=rk_a,
            buy_token=b_tok,
            sell_token=s_tok,
            status=status,
            executable=executable,
            prem_edge_pct=res.get("prem_edge_pct"),
            carry_h_pct=res.get("carry_h_pct"),
            carry_gain_pct=res.get("carry_gain_pct"),
            score_prem=float(res.get("score_prem", 0.0)),
            negative_ticket=bool(res.get("negative_ticket", False)),
            negative_ticket_warning=res.get("negative_ticket_warning"),
            tiers=tiers,
            invalidation=res.get("invalidation") or AmbushInvalidationView(),
            draft_prefill=draft_prefill,
            block_reason=block_reason,
        )

    def _assemble_plan_b(
        self,
        *,
        symbol: str,
        b_rk: str,
        b_buy_m: MarketSnapshot,
        b_sell_m: MarketSnapshot,
        b_eff_buy: float = 1.0,
        b_eff_sell: float = 1.0,
        b_buy_tok: str,
        b_sell_tok: str,
        b_prem_l: float | None,
        b_prem_s: float | None,
        delta_idx: float | None,
        prem_source: AmbushPremSource,
        b_wave: MultiWaveStats,
        b_pk6: float | None,
        b_cost: float,
        healthy_sibling_hint: str | None,
        open_gate: Any,
    ) -> AmbushPlanView:
        fh_l = measured_hourly_funding(
            market_type=b_buy_m.market_type.value, funding_rate_pct=b_buy_m.funding_rate_pct,
            funding_next_rate_pct=b_buy_m.funding_next_rate_pct, interval_h=b_buy_m.funding_interval_hours, adverse_for_side="long",
        )
        fh_s = measured_hourly_funding(
            market_type=b_sell_m.market_type.value, funding_rate_pct=b_sell_m.funding_rate_pct,
            funding_next_rate_pct=b_sell_m.funding_next_rate_pct, interval_h=b_sell_m.funding_interval_hours, adverse_for_side="short",
        )
        carry_h_b = round(fh_s - fh_l, 4) if (fh_l is not None and fh_s is not None) else None

        # 毒路线统计
        ost = self._outcome_stats.get(b_rk)
        alt_hint = healthy_sibling_hint if (healthy_sibling_hint and healthy_sibling_hint != b_rk) else None
        if ost is not None:
            toxic_view, realized_funding_4h = ost.evaluate_toxic(alt_safe_hint=alt_hint)
        else:
            toxic_view, realized_funding_4h = AmbushToxicView(alt_safe_route_hint=alt_hint), None

        # 实时价差（按 eff_buy/eff_sell 归一化，避免跨倍率 FR 误算）与 24h 实时谷值环
        cur_s_b: float | None = None
        if b_buy_m.ask > 0 and b_sell_m.bid > 0:
            norm_ask = b_buy_m.ask / (b_eff_buy or 1.0)
            norm_bid = b_sell_m.bid / (b_eff_sell or 1.0)
            mid = (norm_ask + norm_bid) * 0.5
            if mid > 0:
                cur_s_b = round((norm_bid - norm_ask) / mid * 100.0, 4)
        ring = self._live_rings.get(b_rk)
        live_h, live_vals = ring.coverage_hours_and_values() if ring is not None else (0.0, [])

        # 初算实测息差收益 G_B（取实时 4h 与历史 4h realized 更不利者，缺项忽略）
        cands_gb: list[float] = []
        if carry_h_b is not None:
            cands_gb.append(carry_h_b * 4.0)
        if realized_funding_4h is not None and ost is not None and ost.n_eff >= 3.0:
            cands_gb.append(realized_funding_4h)
        carry_gain_b = round(min(cands_gb), 4) if cands_gb else 0.0

        tiers, close_b, _, step_open_raw = compute_plan_b_tiers_and_close(
            peaks=b_wave.peaks,
            cond_spreads=b_wave.cond_spreads,
            alpha=b_wave.alpha,
            tau=b_wave.tau,
            cost_rt_pct=b_cost,
            carry_gain_b_pct=carry_gain_b,
            live_troughs=live_vals,
            live_ring_hours=live_h,
        )

        # 定位 T2（默认主档位）
        t2_tier = next((t for t in tiers if t.label == "T2"), tiers[0] if tiers else None)
        t2_open = t2_tier.open_pct if t2_tier is not None else max(1.50, b_wave.peak72_pct * 0.65)

        prem_edge_b = round(b_prem_s - b_prem_l, 4) if (b_prem_l is not None and b_prem_s is not None) else None
        if prem_edge_b is not None:
            score_prem_b, rho_b, veto_b, veto_reason = compute_plan_b_prem_score(
                prem_edge_pct=prem_edge_b,
                current_spread_pct=cur_s_b,
                delta_idx_pct=delta_idx,
                t2_pct=t2_open,
                close_pct=close_b,
                s_peak_6h=b_pk6,
                carry_gain_b_pct=carry_gain_b,
                prem_source=prem_source,
            )
        else:
            score_prem_b, rho_b, veto_b, veto_reason = 0.0, None, False, None

        status: AmbushPlanStatus
        executable = False
        draft_prefill: dict[str, Any] | None = None
        step_open_validated: AmbushStepOpenPrefill | None = None
        block_reason: str | None = None

        if veto_b:
            status = "COST_TOO_HIGH"
            block_reason = veto_reason
        elif toxic_view.prefill_blocked:
            status = "TOXIC"
            block_reason = "毒路线 4h 均亏 ≤-1.00%，已拦截预填"
        elif not tiers or t2_tier is None:
            status = "WAIT_FLAT"
            block_reason = "有效波峰不足或扣成本后无净空间"
        else:
            status = "TOXIC" if toxic_view.flag else "READY"
            max_lev = self._resolve_route_max_lev(open_gate, b_buy_m, b_sell_m)
            draft_prefill, step_open_validated, err_msg = validate_and_build_draft_prefill(
                symbol=symbol,
                plan_kind="B",
                buy_exchange=b_buy_m.exchange,
                sell_exchange=b_sell_m.exchange,
                buy_market_type=b_buy_m.market_type.value,
                sell_market_type=b_sell_m.market_type.value,
                buy_raw_symbol=b_buy_m.raw_symbol,
                sell_raw_symbol=b_sell_m.raw_symbol,
                buy_hl_dex=b_buy_m.dex,
                sell_hl_dex=b_sell_m.dex,
                open_spread_pct=t2_tier.open_pct,
                close_spread_pct=t2_tier.close_pct,
                disable_close=False,
                strategy_intent="SPREAD_REVERSION",
                buy_price_multiplier=b_buy_m.symbol_alias_price_multiplier,
                sell_price_multiplier=b_sell_m.symbol_alias_price_multiplier,
                leverage=min(DEFAULT_DRAFT_LEVERAGE, max_lev),
                max_leverage=max_lev,
                step_open_prefill=step_open_raw,
                max_peak_pct=b_wave.peak72_pct if b_wave.peak72_pct > 0 else None,
                toxic_blocked=toxic_view.prefill_blocked,
                prem_source=prem_source,
            )
            executable = draft_prefill is not None
            block_reason = err_msg

        return AmbushPlanView(
            route_key=b_rk,
            buy_token=b_buy_tok,
            sell_token=b_sell_tok,
            status=status,
            executable=executable,
            prem_edge_pct=prem_edge_b,
            rho=rho_b,
            carry_h_pct=carry_h_b,
            carry_gain_pct=carry_gain_b,
            score_prem=score_prem_b,
            tiers=tiers,
            toxic=toxic_view,
            draft_prefill=draft_prefill,
            step_open_prefill=step_open_validated,
            block_reason=block_reason,
        )

    @staticmethod
    def _resolve_route_max_lev(open_gate: Any, buy_m: MarketSnapshot, sell_m: MarketSnapshot) -> int:
        if open_gate is None or not hasattr(open_gate, "resolve_route_max_leverage"):
            return 10
        try:
            rm = open_gate.resolve_route_max_leverage(
                buy_exchange=buy_m.exchange.lower(),
                buy_market_type=buy_m.market_type,
                buy_raw_symbol=buy_m.raw_symbol,
                sell_exchange=sell_m.exchange.lower(),
                sell_market_type=sell_m.market_type,
                sell_raw_symbol=sell_m.raw_symbol,
                buy_dex=buy_m.dex,
                sell_dex=sell_m.dex,
            )
            cap = getattr(rm, "effective_max_leverage", None)
            if cap is not None and int(cap) >= 1:
                return min(10, int(cap))
        except Exception:  # noqa: BLE001
            pass
        return 10

    # ------------------------------------------------------------------
    # 单拍增量刷新 & 后台主循环
    # ------------------------------------------------------------------

    async def run_once(self, *, now: datetime | None = None) -> bool:
        if not self.enabled:
            return True
        now_u = _as_utc(now or self._now_fn())
        self.observe_live_snapshot(now=now_u)
        db = getattr(self.state, "db", None)
        hydrate_ok = True
        if db is not None:
            try:
                if not self._hydrated:
                    await asyncio.wait_for(self.hydrate_from_db(now=now_u), timeout=20.0)
                else:
                    await asyncio.wait_for(
                        self._scan_history_pages(db, cur_id=self._last_opp_id, yield_between_pages=False),
                        timeout=15.0,
                    )
                    await asyncio.wait_for(self._scan_outcomes_incremental(db, now_u=now_u), timeout=10.0)
            except TimeoutError:
                hydrate_ok = False
                logger.warning("structural-ambush-loop db scan timed out; publishing partial board from _last_opp_id=%s", self._last_opp_id)
        else:
            self._hydrated = True
        await asyncio.wait_for(self.rebuild_board(now=now_u), timeout=15.0)
        return hydrate_ok

    async def run_loop(self, stop_event: asyncio.Event) -> None:
        """后台调度循环：启动 +45s 冷水合，随后 60s 错峰增量刷新（水合与重建分立超时）。"""
        if self.hydrate_delay_seconds > 0 and not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self.hydrate_delay_seconds)
                return
            except TimeoutError:
                pass

        while not stop_event.is_set():
            ok = True
            try:
                ok = await self.run_once()
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                ok = False
                logger.warning("structural-ambush-loop rebuild timed out (>15s)")
            except Exception:  # noqa: BLE001
                ok = False
                logger.exception("structural-ambush-loop tick failed")
            beat(STRUCTURAL_AMBUSH_TASK_NAME, ok)

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self.poll_interval_seconds)
                return
            except TimeoutError:
                pass


def _plan_to_mute_route_dict(
    symbol: str,
    plan: AmbushPlanView,
    legs: AmbushPairLegsView,
) -> dict[str, Any]:
    """将剧本方向还原为 _is_dict_route_muted 所需的标准路由字典（精确携带 hl:<dex>）。"""
    def _parse_tok(tok: str) -> tuple[str, str | None]:
        t = (tok or "").strip().lower()
        if t.startswith("hl:"):
            dex = t[3:] or "main"
            return "hyperliquid", dex
        return t, None

    b_ex, b_dex = _parse_tok(plan.buy_token)
    s_ex, s_dex = _parse_tok(plan.sell_token)
    b_raw = None
    s_raw = None
    for leg in (legs.x, legs.y):
        lt = exchange_route_token(leg.exchange, hl_dex=leg.hl_dex, raw_symbol=leg.raw_symbol)
        if lt == plan.buy_token and b_raw is None:
            b_raw = leg.raw_symbol or None
        if lt == plan.sell_token and s_raw is None:
            s_raw = leg.raw_symbol or None
    return {
        "symbol": symbol,
        "buy_exchange": b_ex,
        "sell_exchange": s_ex,
        "buy_hl_dex": b_dex,
        "sell_hl_dex": s_dex,
        "buy_raw_symbol": b_raw,
        "sell_raw_symbol": s_raw,
    }


def _pair_leg_route_dict(symbol: str, leg_buy: AmbushLegView, leg_sell: AmbushLegView) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "buy_exchange": leg_buy.exchange.lower(),
        "sell_exchange": leg_sell.exchange.lower(),
        "buy_hl_dex": leg_buy.hl_dex,
        "sell_hl_dex": leg_sell.hl_dex,
        "buy_raw_symbol": leg_buy.raw_symbol or None,
        "sell_raw_symbol": leg_sell.raw_symbol or None,
    }
