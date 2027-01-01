"""Astro 安全暂停卡 Draft v2 服务（SQLite 持久化、统一 pair_lock、动态 FF/SF/FR 公式、全状态空仓指纹与路线冲突查重）。

核心安全不变量：
1. 强制 status=False、disableOpen=True，绝不允许任何入口创建直接自动开仓的卡片；
2. 严禁自建独立内存锁：统一复用 astro_alert_service.pair_lock 与 AstroCardAttemptRepository SQLite 账本；
3. 持久化至 SQLite astro_drafts 表（保留 7 天/最多 2000 条），服务重启自动将遗留 submitting 标为 unknown（Fail-Closed）；
4. 同路线查重复用 astro_alerts._same_logical_route（覆盖 aEffectiveHlDex / gc-* / FF-FR 跨型冲突），
   UPDATE_PAUSED_EMPTY 必须核验 card_id + _is_verified_paused_empty + 全状态指纹（含开关与持仓）并继承原卡 regressionValue/rateMultiply。
"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from decimal import Decimal
import hashlib
import json
import logging
import time
from typing import Any, Literal
from uuid import uuid4

import aiosqlite

from app.services.astro_alerts import (
    _is_verified_paused_empty,
    _same_futures_bases,
    _same_hl_markets,
    _same_logical_exchange_route,
    _same_logical_route,
)
from app.services.astro_card_attempts import route_key as attempt_route_key
from app.services.astro_fr import FORMULA_VERSION, compute_fr_positions_dynamic, format_fr_position
from app.services.astro_planner import (
    _raw_base_name,
    find_unsupported_astro_cex_non_usdt_perp_blockers,
)
from app.services.astro_thresholds import (
    ASTRO_POSITION_QUANTUM,
    canonical_pair_lock_key,
    compact_decimal,
    decimal_position,
    is_ratio_pair_type,
    parse_finite_decimal,
    parse_positive_decimal,
    parse_rate_multiply,
    ratio_position,
    strict_close_position,
)
from app.services.market_labels import astro_exchange_id, astro_pair_route_variants
from app.tools.astro_pause_card import validate_and_recompute_plan

logger = logging.getLogger(__name__)

MAX_DRAFT_PAYLOAD_BYTES = 32_768
DEFAULT_PREVIEW_TTL_MS = 120_000
MAX_PERSISTED_DRAFTS = 2_000
DRAFT_RETENTION_MS = 7 * 86_400_000

DraftSource = Literal["event_intel_hmac", "web_session", "mobile_p256", "mobile_session_direct"]
DraftAction = Literal["CREATE_PAUSED", "UPDATE_PAUSED_EMPTY", "BLOCKED_ACTIVE_OR_HOLDING"]

_WHITELIST_PLAN_KEYS = frozenset({
    "symbol",
    "event_id",
    "revision",
    "pair_type",
    "pair_name",
    "strategy_intent",
    "buy_exchange",
    "buy_raw_symbol",
    "sell_exchange",
    "sell_raw_symbol",
    "open_spread_pct",
    "close_spread_pct",
    "open_position",
    "close_position",
    "status",
    "disable_open",
    "disable_close",
    "formula_version",
    "max_trade_usdt",
    "leverage",
    "min_notional",
    "max_notional",
    "buy_hl_dex",
    "sell_hl_dex",
    "expires_at_ms",
    "draft_hash",
    "draft_sig",
    "card_variant",
    "regression_value",
    "rate_multiply",
    "signal_id",
    "deadline_ms",
})


def _norm_num_str(value: Any, default: str = "") -> str:
    if value is None or value == "":
        return default
    dec = parse_finite_decimal(value)
    if dec is None:
        return str(value).strip()
    return compact_decimal(dec)


def _effective_dex(pair: dict[str, Any], exchange_key: str, dex_key: str, eff_key: str) -> str:
    if str(pair.get(exchange_key) or "").strip().lower() not in {"hl", "gc-hl"}:
        return ""
    raw = pair.get(eff_key) or pair.get(dex_key) or "main"
    return str(raw).strip().lower()


def card_full_state_fingerprint(pair: dict[str, Any]) -> str:
    """计算 Astro 卡片完整安全指纹（强制覆盖开关、持仓、阈值、倍率与限额，防并发开启/建仓被覆盖）。"""
    canonical = {
        "id": str(pair.get("id") or ""),
        "name": str(pair.get("name") or "").strip().upper(),
        "type": str(pair.get("type") or "").strip().upper(),
        "buyEx": str(pair.get("buyEx") or "").strip().lower(),
        "sellEx": str(pair.get("sellEx") or "").strip().lower(),
        "aHlDex": _effective_dex(pair, "buyEx", "aHlDex", "aEffectiveHlDex"),
        "bHlDex": _effective_dex(pair, "sellEx", "bHlDex", "bEffectiveHlDex"),
        "status": pair.get("status") is True,
        "disableOpen": pair.get("disableOpen") is True,
        "disableClose": pair.get("disableClose") is True,
        "openPosition": _norm_num_str(pair.get("openPosition")),
        "closePosition": _norm_num_str(pair.get("closePosition")),
        "regressionValue": _norm_num_str(pair.get("regressionValue"), "1"),
        "rateMultiply": str(pair.get("rateMultiply") or "1").strip(),
        "maxTradeUSDT": _norm_num_str(pair.get("maxTradeUSDT")),
        "leverage": _norm_num_str(pair.get("leverage")),
        "minNotional": _norm_num_str(pair.get("minNotional")),
        "maxNotional": _norm_num_str(pair.get("maxNotional")),
        "aExPosition": _norm_num_str(pair.get("aExPosition"), "0"),
        "bExPosition": _norm_num_str(pair.get("bExPosition"), "0"),
    }
    raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def compute_pair_diff(existing: dict[str, Any], planned: dict[str, Any]) -> list[dict[str, Any]]:
    """计算已有空仓暂停卡与新计划参数的逐项差异（旧值 -> 新值）。"""
    fields = (
        ("openPosition", "开仓阈值"),
        ("closePosition", "清仓阈值"),
        ("disableClose", "禁止清仓"),
        ("maxTradeUSDT", "总仓位上限(U)"),
        ("minNotional", "单笔最小额(U)"),
        ("maxNotional", "单笔最大额(U)"),
        ("leverage", "杠杆"),
    )
    diffs: list[dict[str, Any]] = []
    for key, label in fields:
        old_val = existing.get(key)
        new_val = planned.get(key)
        if isinstance(new_val, bool):
            if bool(old_val) != new_val:
                diffs.append({"field": key, "label": label, "old": bool(old_val), "new": new_val})
        else:
            o_norm = _norm_num_str(old_val)
            n_norm = _norm_num_str(new_val)
            if o_norm != n_norm:
                diffs.append({"field": key, "label": label, "old": o_norm or "—", "new": n_norm})

    # 阶梯开仓 stepOpen 变化必显式透出（覆盖更新切回单档时会清空旧 stepOpen）
    old_steps = existing.get("stepOpen") if isinstance(existing.get("stepOpen"), list) else []
    new_steps = planned.get("stepOpen") if isinstance(planned.get("stepOpen"), list) else []
    def _fmt_steps(steps: list[Any]) -> str:
        if not steps:
            return "无(单档)"
        parts = []
        for s in steps:
            if isinstance(s, Mapping):
                parts.append(f"{s.get('position', '?')}@{s.get('limit', '?')}U")
        return f"{len(steps)}档({', '.join(parts)})" if parts else f"{len(steps)}档"
    old_s_str = _fmt_steps(old_steps)
    new_s_str = _fmt_steps(new_steps)
    if old_s_str != new_s_str:
        diffs.append({"field": "stepOpen", "label": "阶梯开仓(stepOpen)", "old": old_s_str, "new": new_s_str})
    return diffs


def build_equivalent_bases(
    pair_name: str,
    *,
    symbol: str | None = None,
    buy_raw_symbol: str | None = None,
    sell_raw_symbol: str | None = None,
) -> frozenset[tuple[str, str]]:
    """构造 FF/FR 跨类型查重与加锁所需的等效基础标的集合。"""
    bases: set[tuple[str, str]] = set()
    clean_name = str(pair_name or "").strip().upper()
    if "-" in clean_name:
        left, right = (p.strip() for p in clean_name.split("-", 1))
        if left and right:
            bases.add((left, right))
            if left == right:
                bases.add((left, left))
            c_left = _raw_base_name(left) or left
            c_right = _raw_base_name(right) or right
            if c_left and c_right:
                bases.add((c_left, c_right))
    elif clean_name:
        bases.add((clean_name, clean_name))
        c_single = _raw_base_name(clean_name)
        if c_single:
            bases.add((c_single, c_single))
    if symbol:
        sym_base = symbol.strip().upper()
        for suffix in ("USDT", "USDC", "USD"):
            if sym_base.endswith(suffix) and len(sym_base) > len(suffix):
                sym_base = sym_base[: -len(suffix)]
                break
        if sym_base:
            bases.add((sym_base, sym_base))
    if buy_raw_symbol and sell_raw_symbol:
        def _clean_raw(raw: str) -> str:
            return _raw_base_name(raw) or ""

        b1, b2 = _clean_raw(buy_raw_symbol), _clean_raw(sell_raw_symbol)
        if b1 and b2:
            bases.add((b1, b2))
    return frozenset(bases)


@dataclass(frozen=True)
class ConflictResolution:
    action: DraftAction
    existing_card: dict[str, Any] | None
    expected_card_id: str | None
    expected_state_fingerprint: str | None
    reason: str


def _strip_gc_prefix(exchange: Any) -> str:
    val = str(exchange or "").strip().lower()
    return val[3:] if val.startswith("gc-") else val


def _same_underlying_exchange_route(
    existing: dict[str, Any],
    planned: dict[str, Any],
    equivalent_bases: frozenset[tuple[str, str]] = frozenset(),
) -> bool:
    """判定两张卡片是否映射至同一底层交易所对（忽略 gc- 前缀，覆盖跨变体双倍敞口与异 HL 子 DEX 冲突）。"""
    same_identity = (
        (existing.get("name") == planned.get("name") and existing.get("type") == planned.get("type"))
        or _same_futures_bases(existing, planned, equivalent_bases)
    )
    if not same_identity:
        return False
    return (
        _strip_gc_prefix(existing.get("buyEx")) == _strip_gc_prefix(planned.get("buyEx"))
        and _strip_gc_prefix(existing.get("sellEx")) == _strip_gc_prefix(planned.get("sellEx"))
    )


def classify_route_conflict(
    existing_pairs: list[dict[str, Any]],
    planned_pair: dict[str, Any],
    *,
    equivalent_bases: frozenset[tuple[str, str]] = frozenset(),
) -> ConflictResolution:
    """统一复用 astro_alerts 路线查重（覆盖同变体、跨 gc/non_gc 双倍敞口、异 HL 子 DEX 与 FF-FR 跨型冲突）。"""
    # 1) 同底层交易所但 HL 子 DEX 不同：直接阻断防误覆盖或双建（对齐 astro_alerts.py:601-621）
    hl_dex_conflicts = [
        card
        for card in existing_pairs
        if (
            _same_logical_exchange_route(card, planned_pair, equivalent_bases)
            or _same_underlying_exchange_route(card, planned_pair, equivalent_bases)
        )
        and not _same_hl_markets(card, planned_pair)
    ]
    if hl_dex_conflicts:
        first = hl_dex_conflicts[0]
        return ConflictResolution(
            action="BLOCKED_ACTIVE_OR_HOLDING",
            existing_card=first,
            expected_card_id=str(first.get("id") or "") or None,
            expected_state_fingerprint=card_full_state_fingerprint(first),
            reason=(
                f"Astro 已存在同名同交易所但不同 Hyperliquid 子 DEX 的卡片（{first.get('name')} "
                f"{first.get('buyEx')}->{first.get('sellEx')}），已阻断防误操作"
            ),
        )

    # 2) 同底层交易所跨变体（gc-* vs non_gc）存在现存卡：严禁双建导致双倍敞口
    cross_variant_matches = [
        card
        for card in existing_pairs
        if not _same_logical_route(card, planned_pair, equivalent_bases)
        and _same_underlying_exchange_route(card, planned_pair, equivalent_bases)
        and _same_hl_markets(card, planned_pair)
    ]
    if cross_variant_matches:
        first = cross_variant_matches[0]
        return ConflictResolution(
            action="BLOCKED_ACTIVE_OR_HOLDING",
            existing_card=first,
            expected_card_id=str(first.get("id") or "") or None,
            expected_state_fingerprint=card_full_state_fingerprint(first),
            reason=(
                f"Astro 已存在同标的同交易所跨变体卡片（{first.get('name')} "
                f"{first.get('buyEx')}->{first.get('sellEx')}），禁止跨 GC/非GC 双建防双倍敞口"
            ),
        )

    matches = [
        card
        for card in existing_pairs
        if _same_logical_route(card, planned_pair, equivalent_bases)
    ]
    if not matches:
        return ConflictResolution(
            action="CREATE_PAUSED",
            existing_card=None,
            expected_card_id=None,
            expected_state_fingerprint=None,
            reason="无同路线现存卡片，将新建暂停态卡片",
        )
    if len(matches) > 1:
        return ConflictResolution(
            action="BLOCKED_ACTIVE_OR_HOLDING",
            existing_card=matches[0],
            expected_card_id=str(matches[0].get("id") or "") or None,
            expected_state_fingerprint=None,
            reason=f"远端存在 {len(matches)} 张同路线冲突卡片，已阻断建卡/覆盖，请人工清理后再操作",
        )
    existing = matches[0]
    existing_id = str(existing.get("id") or "").strip()
    existing_type = str(existing.get("type") or "").strip().upper()
    planned_type = str(planned_pair.get("type") or "").strip().upper()
    if existing_type != planned_type:
        return ConflictResolution(
            action="BLOCKED_ACTIVE_OR_HOLDING",
            existing_card=existing,
            expected_card_id=existing_id or None,
            expected_state_fingerprint=card_full_state_fingerprint(existing),
            reason=f"已存在同路线 {existing_type} 卡片（{existing.get('name')}），与本次 {planned_type} 类型不同，已阻断防双建",
        )
    if not _is_verified_paused_empty(existing):
        return ConflictResolution(
            action="BLOCKED_ACTIVE_OR_HOLDING",
            existing_card=existing,
            expected_card_id=existing_id or None,
            expected_state_fingerprint=card_full_state_fingerprint(existing),
            reason=f"已存在同路线运行中或有持仓卡片（{existing.get('name')}），禁止覆盖，请前往卡片详情页操作",
        )
    if not existing_id:
        return ConflictResolution(
            action="BLOCKED_ACTIVE_OR_HOLDING",
            existing_card=existing,
            expected_card_id=None,
            expected_state_fingerprint=card_full_state_fingerprint(existing),
            reason=f"已存在同路线暂停卡（{existing.get('name')}）但缺少卡片 ID，无法安全原地更新",
        )
    return ConflictResolution(
        action="UPDATE_PAUSED_EMPTY",
        existing_card=existing,
        expected_card_id=existing_id,
        expected_state_fingerprint=card_full_state_fingerprint(existing),
        reason=f"命中同路线空仓暂停卡（{existing.get('name')}），将走原地更新（免触发 Astro 重载）",
    )


def build_authoritative_paused_pair(
    *,
    pair_type: str,
    pair_name: str,
    buy_exchange: str,
    sell_exchange: str,
    card_variant: str,
    open_spread_pct: float | Decimal | str,
    close_spread_pct: float | Decimal | str,
    max_trade_usdt: float | Decimal | str,
    min_notional: float | Decimal | str,
    max_notional: float | Decimal | str,
    leverage: int,
    disable_close: bool = False,
    strategy_intent: str = "SPREAD_REVERSION",
    buy_raw_symbol: str | None = None,
    sell_raw_symbol: str | None = None,
    buy_hl_dex: str | None = None,
    sell_hl_dex: str | None = None,
    regression_value: Any = "1",
    rate_multiply: Any = "1",
    max_leverage: int = 10,
    hl_gc_supported: bool = True,
    step_open: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[dict[str, Any] | None, tuple[str, ...]]:
    """使用唯一权威公式构建强制暂停态 Astro 卡片（支持 FF / SF / 动态倍率 FR，严禁 both 与自动开仓）。"""
    errors: list[str] = []
    ptype = str(pair_type or "").strip().upper()
    if ptype not in {"FF", "SF", "FR"}:
        errors.append(f"不支持的 Astro 卡片类型: {pair_type}（仅支持 FF / SF / FR）")

    variant = str(card_variant or "non_gc").strip().lower()
    if variant not in {"non_gc", "gc"}:
        errors.append("半自动草案严禁 card_variant=both，必须明确选择 non_gc 或 gc")

    name = str(pair_name or "").strip().upper()
    if not name:
        errors.append("卡片名称不能为空")
    if ptype == "FR" and "-" not in name:
        name = f"{name}-{name}"

    # 校验并规范交易所代码（支持原始名 binance/hyperliquid 或已编码名 gc-binance/hl，100% 复用 astro_pair_route_variants）
    buy_mt = "spot" if ptype == "SF" else "future"
    sell_mt = "future"
    name_left, name_right = (
        tuple(p.strip() for p in name.split("-", 1)) if "-" in name else (name, name)
    )
    errors.extend(
        find_unsupported_astro_cex_non_usdt_perp_blockers(
            buy_exchange=buy_exchange,
            buy_market_type=buy_mt,
            buy_raw_symbol=buy_raw_symbol or name_left,
            sell_exchange=sell_exchange,
            sell_market_type=sell_mt,
            sell_raw_symbol=sell_raw_symbol or name_right,
        )
    )

    def _base_ex(raw_ex: str, side: str, mt: str, raw_sym: str | None) -> str:
        low = str(raw_ex or "").strip().lower()
        if not low:
            errors.append(f"{side}侧交易所不能为空")
            return ""
        if low.startswith("gc-") or low == "hl":
            if low == "gc-hl" and not hl_gc_supported:
                errors.append(f"{side}侧当前子 DEX 不支持 gc-hl 路线")
            return low
        return astro_exchange_id(low, mt, raw_sym)

    raw_buy_ex = _base_ex(buy_exchange, "买入", buy_mt, buy_raw_symbol)
    raw_sell_ex = _base_ex(sell_exchange, "卖出", sell_mt, sell_raw_symbol)
    buy_ex = raw_buy_ex
    sell_ex = raw_sell_ex
    if raw_buy_ex and raw_sell_ex and variant in {"non_gc", "gc"}:
        if raw_buy_ex.startswith("gc-") or raw_sell_ex.startswith("gc-"):
            buy_ex, sell_ex = raw_buy_ex, raw_sell_ex
        else:
            routes = astro_pair_route_variants(
                {"buyEx": raw_buy_ex, "sellEx": raw_sell_ex},
                variant,  # type: ignore[arg-type]
                hl_gc_supported=hl_gc_supported,
            )
            if not routes:
                errors.append(f"当前交易所组合 ({raw_buy_ex}->{raw_sell_ex}) 不支持 {variant} 变体")
            else:
                buy_ex, sell_ex = routes[0]

    # HL DEX 一致性绑定校验
    b_dex = str(buy_hl_dex or "").strip().lower() or None
    s_dex = str(sell_hl_dex or "").strip().lower() or None
    for label, ex_val, raw_sym, dex_val in (
        ("买入", buy_ex, buy_raw_symbol, b_dex),
        ("卖出", sell_ex, sell_raw_symbol, s_dex),
    ):
        if ex_val in {"hl", "gc-hl"} and raw_sym and ":" in raw_sym:
            prefix = raw_sym.split(":", 1)[0].strip().lower()
            if prefix and dex_val != prefix:
                errors.append(f"{label}侧 Hyperliquid 原始标的 {raw_sym} 必须显式绑定 DEX={prefix}")

    # 阈值合法性
    s_open = parse_finite_decimal(open_spread_pct)
    s_close = parse_finite_decimal(close_spread_pct)
    if s_open is None or s_close is None:
        errors.append("开仓/清仓价差必须为有限数字")
    else:
        if not (-50 <= s_open <= 50 and -50 <= s_close <= 50):
            errors.append("开仓/清仓价差必须在 -50% 至 50% 之间")
        if s_open <= s_close:
            errors.append(f"开仓价差({s_open}%)必须严格大于清仓价差({s_close}%)")

    # 金额与杠杆
    lev = int(leverage) if not isinstance(leverage, bool) else -1
    if not (1 <= lev <= max(1, int(max_leverage))):
        errors.append(f"杠杆必须是 1 至 {max_leverage} 的整数")
    mt = parse_positive_decimal(max_trade_usdt)
    mn = parse_positive_decimal(min_notional)
    mx = parse_positive_decimal(max_notional)
    if mt is None or mn is None or mx is None:
        errors.append("总仓位上限、单笔最小额、单笔最大额必须为正有限数")
    else:
        if mn > mx:
            errors.append("单笔最小额不能大于单笔最大额")
        if mx > mt:
            errors.append("单笔最大额不能大于总仓位上限")

    ref_dec = Decimal("1") if regression_value in (None, "") else parse_positive_decimal(regression_value)
    mult_dec = parse_rate_multiply(rate_multiply)
    if ref_dec is None or mult_dec is None:
        errors.append("regressionValue 或 rateMultiply 无效")

    if errors:
        return None, tuple(errors)

    assert s_open is not None and s_close is not None
    assert mt is not None and mn is not None and mx is not None
    assert ref_dec is not None and mult_dec is not None

    effective_disable_close = bool(disable_close) or (s_open < 0) or (strategy_intent == "REVERSE_FUNDING_CAPTURE")
    if ptype == "FR":
        try:
            op, cp, derived_dc = compute_fr_positions_dynamic(
                s_open,
                s_close,
                "REVERSE_FUNDING_CAPTURE" if effective_disable_close else "SPREAD_REVERSION",
                regression_value=ref_dec,
                rate_multiply=mult_dec,
            )
            effective_disable_close = bool(disable_close) or derived_dc
        except ValueError as exc:
            return None, (str(exc),)
    else:
        op = decimal_position(s_open)
        cp_raw = decimal_position(s_close)
        cp, _ = strict_close_position(op, cp_raw, is_ratio=False, quantum=ASTRO_POSITION_QUANTUM)

    pair: dict[str, Any] = {
        "name": name,
        "status": False,
        "type": ptype,
        "openPosition": op,
        "disableOpen": True,
        "closePosition": cp,
        "disableClose": effective_disable_close,
        "maxTradeUSDT": compact_decimal(mt),
        "leverage": str(lev),
        "buyEx": buy_ex,
        "sellEx": sell_ex,
        "startTime": "0",
        "minNotional": compact_decimal(mn),
        "maxNotional": compact_decimal(mx),
    }
    if ptype == "FR":
        pair["regressionValue"] = str(regression_value if regression_value not in (None, "") else "1")
        pair["rateMultiply"] = str(rate_multiply if rate_multiply not in (None, "") else "1")
    if b_dex and b_dex != "main" and buy_ex in {"hl", "gc-hl"}:
        pair["aHlDex"] = b_dex
    if s_dex and s_dex != "main" and sell_ex in {"hl", "gc-hl"}:
        pair["bHlDex"] = s_dex

    # 受控 stepOpen 透传（#T068 剧本 B 同路线 3 档铺网）：严格保住单路线单卡锁且绝不产出非空 stepClose（保住 Safe Close）
    if step_open is not None and len(step_open) > 0:
        if ptype == "FR" and mult_dec != Decimal("1"):
            return None, ("FR 自定义倍率(rateMultiply!=1) 禁止启用 stepOpen 梯度开仓",)
        if not (2 <= len(step_open) <= 3):
            return None, ("stepOpen 梯档数量必须在 2 至 3 档之间",)
        parsed_tiers: list[tuple[Decimal, Decimal]] = []
        weight_sum = Decimal("0")
        for idx, tier in enumerate(step_open):
            if not isinstance(tier, Mapping):
                return None, (f"stepOpen 第 {idx + 1} 档格式非法",)
            t_open = parse_finite_decimal(tier.get("open_pct"))
            t_weight = parse_positive_decimal(tier.get("weight_pct"))
            if t_open is None or t_weight is None:
                return None, (f"stepOpen 第 {idx + 1} 档 open_pct/weight_pct 必须为有效数值",)
            if not (Decimal("0") < t_open <= Decimal("50")):
                return None, (f"stepOpen 第 {idx + 1} 档开仓价差({t_open}%)必须为 (0%, 50%] 正值（stepOpen 仅限正向剧本 B）",)
            if t_open <= s_close:
                return None, (f"stepOpen 第 {idx + 1} 档开仓价差({t_open}%)必须严格大于清仓价差({s_close}%)",)
            if parsed_tiers and t_open <= parsed_tiers[-1][0]:
                return None, ("stepOpen 各档开仓价差必须严格递增 (T1 < T2 < T3)",)
            parsed_tiers.append((t_open, t_weight))
            weight_sum += t_weight
        if abs(parsed_tiers[0][0] - s_open) > Decimal("0.01"):
            return None, (f"stepOpen 首档开仓价差({parsed_tiers[0][0]}%)必须与 open_spread_pct({s_open}%) 一致",)
        if abs(weight_sum - Decimal("100")) > Decimal("0.05"):
            return None, (f"stepOpen 仓位权重和必须为 100%，当前为 {weight_sum}%",)
        encoded_step_open: list[dict[str, Any]] = []
        cum_weight = Decimal("0")
        prev_limit = 0
        for idx, (t_open, t_weight) in enumerate(parsed_tiers):
            cum_weight += t_weight
            if idx == len(parsed_tiers) - 1:
                limit_val = int(round(float(mt)))
            else:
                limit_val = int(round(float(mt) * float(cum_weight) / 100.0))
            if limit_val <= prev_limit:
                return None, ("stepOpen 各档累计限额必须严格递增，请调大总仓位上限",)
            prev_limit = limit_val
            if ptype == "FR":
                if ref_dec == Decimal("1") and mult_dec == Decimal("1"):
                    pos_str = format_fr_position(t_open)
                else:
                    pos_str, _ = ratio_position(t_open, regression_value=ref_dec, rate_multiply=mult_dec)
            else:
                pos_str = decimal_position(t_open)
            encoded_step_open.append({"position": pos_str, "limit": limit_val})
        pair["stepOpen"] = encoded_step_open
        pair["stepClose"] = []
    return pair, ()


def lock_keys_for_pair(
    pair: dict[str, Any],
    *,
    equivalent_bases: frozenset[tuple[str, str]] = frozenset(),
) -> list[str]:
    """生成与 AstroAlertService.pair_lock 完全一致的多键排序锁清单。"""
    keys: set[str] = {canonical_pair_lock_key(pair)}
    name = str(pair.get("name") or "").strip().upper()
    if "-" in name:
        left, right = (p.strip() for p in name.split("-", 1))
        if left:
            keys.add(canonical_pair_lock_key(left))
        if right:
            keys.add(canonical_pair_lock_key(right))
    for left, right in equivalent_bases:
        if left == right:
            keys.add(canonical_pair_lock_key(left))
        else:
            keys.add(canonical_pair_lock_key(f"{left}-{right}"))
            keys.add(canonical_pair_lock_key(left))
            keys.add(canonical_pair_lock_key(right))
    return sorted(k for k in keys if k)


@dataclass
class AstroDraftRecord:
    draft_id: str
    plan: dict[str, Any]
    authoritative_pair: dict[str, Any]
    created_at_ms: int
    expires_at_ms: int
    source: DraftSource = "event_intel_hmac"
    expected_action: Literal["CREATE_PAUSED", "UPDATE_PAUSED_EMPTY"] = "CREATE_PAUSED"
    expected_card_id: str | None = None
    expected_state_fingerprint: str | None = None
    diff: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    status: str = "pending"  # pending | submitting | confirmed | failed | unknown | expired
    result_message: str = ""
    confirmed_at_ms: int | None = None
    in_flight_refs: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    @property
    def is_protected(self) -> bool:
        return self.in_flight_refs > 0 or self.status in ("submitting", "unknown")

    def is_expired(self, now_ms: int | None = None) -> bool:
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        return self.expires_at_ms <= ts

    def to_public_dict(self, *, now_ms: int | None = None) -> dict[str, Any]:
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        expired = self.is_expired(ts)
        effective_status = "expired" if (self.status == "pending" and expired) else self.status
        return {
            "draft_id": self.draft_id,
            "source": self.source,
            "event_id": self.plan.get("event_id"),
            "signal_id": self.plan.get("signal_id"),
            "revision": self.plan.get("revision"),
            "pair_name": self.authoritative_pair.get("name"),
            "pair_type": self.authoritative_pair.get("type"),
            "expected_action": self.expected_action,
            "expected_card_id": self.expected_card_id,
            "buy_raw_symbol": self.plan.get("buy_raw_symbol"),
            "sell_raw_symbol": self.plan.get("sell_raw_symbol"),
            "buy_hl_dex": self.plan.get("buy_hl_dex"),
            "sell_hl_dex": self.plan.get("sell_hl_dex"),
            "strategy_intent": self.plan.get("strategy_intent"),
            "open_spread_pct": str(self.plan.get("open_spread_pct")),
            "close_spread_pct": str(self.plan.get("close_spread_pct")),
            "authoritative_pair": dict(self.authoritative_pair),
            "diff": list(self.diff),
            "warnings": list(self.warnings),
            "created_at_ms": self.created_at_ms,
            "expires_at_ms": self.expires_at_ms,
            "remaining_sec": max(0, int((self.expires_at_ms - ts) / 1000)),
            "expired": expired,
            "status": effective_status,
            "result_message": self.result_message,
            "confirmed_at_ms": self.confirmed_at_ms,
            "spot_exit_blocked": bool(self.plan.get("spot_exit_blocked", False)),
            "spot_exit_block_detail": self.plan.get("spot_exit_block_detail"),
        }


class AstroDraftStore:
    """持久化短 TTL Astro 草案池（统一锁、重启 submitting->unknown 保护、支持静态与动态微调草案）。"""

    def __init__(
        self,
        *,
        db: aiosqlite.Connection | None = None,
        max_items: int = MAX_PERSISTED_DRAFTS,
        max_ttl_ms: int = 3_600_000,
    ) -> None:
        self._db = db
        self._db_lock = asyncio.Lock()
        self._max_items = max(16, max_items)
        self._max_ttl_ms = max(60_000, max_ttl_ms)
        self._items: dict[str, AstroDraftRecord] = {}
        # 仅在无 AstroAlertService 的隔离单测环境下兜底，生产态强制使用 astro_alert_service.pair_lock
        self._fallback_pair_locks: dict[str, asyncio.Lock] = {}

    @asynccontextmanager
    async def unified_pair_locks(
        self,
        astro_alert_service: Any,
        pair: dict[str, Any],
        *,
        equivalent_bases: frozenset[tuple[str, str]] = frozenset(),
    ):
        """统一获取与 AstroAlertService / MobileCardControl 互斥的排序锁集合。"""
        keys = lock_keys_for_pair(pair, equivalent_bases=equivalent_bases)
        get_lock = (
            astro_alert_service.pair_lock
            if (astro_alert_service is not None and hasattr(astro_alert_service, "pair_lock"))
            else (lambda k: self._fallback_pair_locks.setdefault(k, asyncio.Lock()))
        )
        async with AsyncExitStack() as stack:
            for key in keys:
                await stack.enter_async_context(get_lock(key))
            yield

    async def initialize_from_db(self, *, now_ms: int | None = None) -> int:
        """启动恢复：将遗留 submitting 标为 unknown（Fail-Closed 防盲重）并加载保护态/近期草案。"""
        if self._db is None:
            return 0
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        cutoff = ts - DRAFT_RETENTION_MS
        async with self._db_lock:
            await self._db.execute(
                """
                UPDATE astro_drafts
                SET status='unknown',
                    result_message=CASE
                      WHEN result_message='' THEN '进程重启前处于 submitting 状态，结果未明禁止盲重试'
                      ELSE result_message
                    END,
                    updated_at_ms=?
                WHERE status='submitting'
                """,
                (ts,),
            )
            await self._db.execute(
                "DELETE FROM astro_drafts WHERE status NOT IN ('submitting','unknown') AND updated_at_ms < ?",
                (cutoff,),
            )
            await self._db.commit()
            async with self._db.execute(
                "SELECT * FROM astro_drafts ORDER BY created_at_ms DESC LIMIT ?",
                (self._max_items,),
            ) as cur:
                rows = await cur.fetchall()

        loaded = 0
        for row in rows:
            rec = self._row_to_record(row)
            self._items[rec.draft_id] = rec
            loaded += 1
        return loaded

    @staticmethod
    def _row_to_record(row: Any) -> AstroDraftRecord:
        plan = json.loads(row["plan_json"])
        raw_source = row["source"]
        if raw_source == "mobile_p256" and isinstance(plan, dict) and plan.get("auth_source") == "mobile_session_direct":
            restored_source: DraftSource = "mobile_session_direct"
        else:
            restored_source = raw_source
        return AstroDraftRecord(
            draft_id=row["draft_id"],
            plan=plan,
            authoritative_pair=json.loads(row["authoritative_pair_json"]),
            created_at_ms=int(row["created_at_ms"]),
            expires_at_ms=int(row["expires_at_ms"]),
            source=restored_source,
            expected_action=row["expected_action"],
            expected_card_id=row["expected_card_id"],
            expected_state_fingerprint=row["expected_state_fingerprint"],
            diff=json.loads(row["diff_json"]),
            warnings=json.loads(row["warnings_json"]),
            status=row["status"],
            result_message=row["result_message"],
            confirmed_at_ms=int(row["confirmed_at_ms"]) if row["confirmed_at_ms"] is not None else None,
        )

    async def persist(self, rec: AstroDraftRecord, *, now_ms: int | None = None) -> None:
        from app.runtime.cache_epochs import astro_drafts_write_guard

        if self._db is None:
            from app.runtime.cache_epochs import bump_astro_drafts_epoch

            bump_astro_drafts_epoch()
            return
        with astro_drafts_write_guard():
            await self._persist_inner(rec, now_ms=now_ms)

    async def _persist_inner(self, rec: AstroDraftRecord, *, now_ms: int | None = None) -> None:
        if self._db is None:
            return
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        rk = attempt_route_key(rec.authoritative_pair)
        # 零 DB 迁移兼容生产旧 CHECK(source IN ('event_intel_hmac','web_session','mobile_p256'))：
        # DB 列存 'mobile_p256' 并在 plan_json 记录 auth_source='mobile_session_direct'，读回时还原真实来源。
        db_source = "mobile_p256" if rec.source == "mobile_session_direct" else rec.source
        plan_to_save = (
            {**rec.plan, "auth_source": "mobile_session_direct"}
            if rec.source == "mobile_session_direct"
            else rec.plan
        )
        async with self._db_lock:
            try:
                await self._db.execute(
                    """
                    INSERT INTO astro_drafts (
                      draft_id, source, route_key, pair_name, pair_type,
                      expected_action, expected_card_id, expected_state_fingerprint,
                      plan_json, authoritative_pair_json, diff_json, warnings_json,
                      status, result_message, created_at_ms, expires_at_ms,
                      confirmed_at_ms, updated_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(draft_id) DO UPDATE SET
                      expected_card_id=COALESCE(excluded.expected_card_id, astro_drafts.expected_card_id),
                      status=excluded.status,
                      result_message=excluded.result_message,
                      confirmed_at_ms=excluded.confirmed_at_ms,
                      updated_at_ms=excluded.updated_at_ms
                    """,
                    (
                        rec.draft_id,
                        db_source,
                        rk,
                        str(rec.authoritative_pair.get("name", "")),
                        str(rec.authoritative_pair.get("type", "")),
                        rec.expected_action,
                        rec.expected_card_id,
                        rec.expected_state_fingerprint,
                        json.dumps(plan_to_save, ensure_ascii=False),
                        json.dumps(rec.authoritative_pair, ensure_ascii=False),
                        json.dumps(rec.diff, ensure_ascii=False),
                        json.dumps(rec.warnings, ensure_ascii=False),
                        rec.status,
                        rec.result_message[:400],
                        rec.created_at_ms,
                        rec.expires_at_ms,
                        rec.confirmed_at_ms,
                        ts,
                    ),
                )
                await self._db.execute(
                    """
                    DELETE FROM astro_drafts
                    WHERE draft_id IN (
                      SELECT draft_id FROM astro_drafts
                      WHERE status NOT IN ('submitting','unknown')
                      ORDER BY created_at_ms DESC
                      LIMIT -1 OFFSET ?
                    )
                    """,
                    (self._max_items,),
                )
                await self._db.commit()
            except BaseException:
                await self._db.rollback()
                raise

    def _evict_if_needed(self, now_ms: int) -> bool:
        expired_ids = [
            did
            for did, rec in self._items.items()
            if not rec.is_protected and rec.expires_at_ms + 300_000 <= now_ms
        ]
        for did in expired_ids:
            self._items.pop(did, None)
        while len(self._items) >= self._max_items:
            evictable = [r for r in self._items.values() if not r.is_protected]
            if not evictable:
                return False
            oldest = min(evictable, key=lambda r: r.created_at_ms)
            self._items.pop(oldest.draft_id, None)
        return True

    def create(
        self,
        plan: dict[str, Any],
        *,
        now_ms: int | None = None,
        hmac_secret: str = "",
        source: DraftSource = "event_intel_hmac",
    ) -> tuple[AstroDraftRecord | None, tuple[str, ...]]:
        """接收 Event-Intel 静态 FR 草案并权威校验重算（向后兼容旧签名）。"""
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        raw_bytes = len(json.dumps(plan, ensure_ascii=False, default=str).encode("utf-8"))
        if raw_bytes > MAX_DRAFT_PAYLOAD_BYTES:
            return None, (f"草案载荷超过大小上限 ({raw_bytes} > {MAX_DRAFT_PAYLOAD_BYTES} bytes)",)

        clean_plan = {k: plan[k] for k in _WHITELIST_PLAN_KEYS if k in plan}
        outcome = validate_and_recompute_plan(clean_plan, now_ms=ts, hmac_secret=hmac_secret)
        if not outcome.ok or outcome.authoritative_pair is None:
            return None, outcome.errors

        exp = int(clean_plan["expires_at_ms"])
        if exp - ts > self._max_ttl_ms:
            return None, (f"草案有效期超限（最大允许 {self._max_ttl_ms // 1000}s）",)

        if not self._evict_if_needed(ts):
            return None, ("草案池已满且全部记录均处于提交/未明保护态，请稍后重试",)

        draft_id = uuid4().hex[:16]
        rec = AstroDraftRecord(
            draft_id=draft_id,
            plan=clean_plan,
            authoritative_pair=dict(outcome.authoritative_pair),
            created_at_ms=ts,
            expires_at_ms=exp,
            source=source,
            expected_action="CREATE_PAUSED",
        )
        from app.runtime.cache_epochs import bump_astro_drafts_epoch

        bump_astro_drafts_epoch()
        self._items[draft_id] = rec
        bump_astro_drafts_epoch()
        return rec, ()

    def create_preview_draft(
        self,
        *,
        source: Literal["web_session", "mobile_p256", "mobile_session_direct"],
        plan: dict[str, Any],
        authoritative_pair: dict[str, Any],
        expected_action: Literal["CREATE_PAUSED", "UPDATE_PAUSED_EMPTY"],
        expected_card_id: str | None = None,
        expected_state_fingerprint: str | None = None,
        diff: list[dict[str, Any]] | None = None,
        warnings: list[str] | None = None,
        ttl_ms: int = DEFAULT_PREVIEW_TTL_MS,
        now_ms: int | None = None,
    ) -> tuple[AstroDraftRecord | None, tuple[str, ...]]:
        """为 Web/手机端人工微调预审创建短 TTL 权威暂停卡草案（强制锁定暂停态）。"""
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        if authoritative_pair.get("status") is not False or authoritative_pair.get("disableOpen") is not True:
            return None, ("安全红线违规：暂停卡草案必须强制 status=False 且 disableOpen=True",)
        if not self._evict_if_needed(ts):
            return None, ("草案池已满且全部记录均处于提交/未明保护态，请稍后重试",)

        clamped_ttl = max(30_000, min(int(ttl_ms), self._max_ttl_ms))
        draft_id = uuid4().hex[:16]
        rec = AstroDraftRecord(
            draft_id=draft_id,
            plan=dict(plan),
            authoritative_pair=dict(authoritative_pair),
            created_at_ms=ts,
            expires_at_ms=ts + clamped_ttl,
            source=source,
            expected_action=expected_action,
            expected_card_id=expected_card_id,
            expected_state_fingerprint=expected_state_fingerprint,
            diff=list(diff or ()),
            warnings=list(warnings or ()),
        )
        from app.runtime.cache_epochs import bump_astro_drafts_epoch

        bump_astro_drafts_epoch()
        self._items[draft_id] = rec
        bump_astro_drafts_epoch()
        return rec, ()

    def get(self, draft_id: str) -> AstroDraftRecord | None:
        return self._items.get(draft_id)

    async def get_async(self, draft_id: str) -> AstroDraftRecord | None:
        rec = self._items.get(draft_id)
        if rec is not None or self._db is None:
            return rec
        async with self._db_lock, self._db.execute(
            "SELECT * FROM astro_drafts WHERE draft_id = ?", (draft_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        rec = self._row_to_record(row)
        self._items[draft_id] = rec
        return rec

    def list_recent(self, *, limit: int = 50, now_ms: int | None = None) -> list[dict[str, Any]]:
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        ordered = sorted(self._items.values(), key=lambda r: r.created_at_ms, reverse=True)
        return [r.to_public_dict(now_ms=ts) for r in ordered[: max(1, min(limit, 200))]]

    async def clear_finished(self, *, now_ms: int | None = None) -> dict[str, int]:
        """安全清空已完结或已过期草案，严格保护未过期 pending、submitting、unknown 及在途请求。"""
        from app.runtime.cache_epochs import astro_drafts_write_guard

        with astro_drafts_write_guard():
            return await self._clear_finished_inner(now_ms=now_ms)

    async def _clear_finished_inner(self, *, now_ms: int | None = None) -> dict[str, int]:
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        deleted_db = 0
        async with self._db_lock:
            protected_ids = [did for did, rec in self._items.items() if rec.is_protected]
            if self._db is not None:
                try:
                    sql = (
                        "DELETE FROM astro_drafts "
                        "WHERE status NOT IN ('submitting', 'unknown') "
                        "AND (status IN ('confirmed', 'failed', 'expired') "
                        "OR (status = 'pending' AND expires_at_ms <= ?))"
                    )
                    params: list[Any] = [ts]
                    if protected_ids:
                        placeholders = ",".join("?" for _ in protected_ids)
                        sql += f" AND draft_id NOT IN ({placeholders})"
                        params.extend(protected_ids)
                    cur = await self._db.execute(sql, tuple(params))
                    deleted_db = int(cur.rowcount or 0)
                    await self._db.commit()
                except BaseException:
                    await self._db.rollback()
                    raise

            removable_mem = [
                did
                for did, rec in self._items.items()
                if (not rec.is_protected)
                and (
                    rec.status in ("confirmed", "failed", "expired")
                    or (rec.status == "pending" and rec.expires_at_ms <= ts)
                )
            ]
            for did in removable_mem:
                self._items.pop(did, None)
            kept_mem = len(self._items)
        return {"deleted": max(deleted_db, len(removable_mem)), "remaining": kept_mem}
