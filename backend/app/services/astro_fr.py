"""taoli1 侧 Astro FR 比率卡唯一权威实现（与 event-radar 共享 fr_golden.json 黄金向量）。

经 2026-12-15 现网 105 张真实 Astro FR 卡片 16 位精度实证：
- s = (P_sell - P_buy) / ((P_sell + P_buy) / 2)
- r = (2 - s) / (2 + s)，逆公式 s = 2 * (1 - r) / (1 + r)
- 严格满足 openPosition < closePosition；反向吃息或负开仓价差强锁 disableClose=True。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
from pathlib import Path
from typing import Any, Literal

from app.services.astro_thresholds import (
    parse_positive_decimal,
    parse_rate_multiply,
    ratio_position,
    strict_close_position,
)

FORMULA_VERSION = "FR-v1"
ASTRO_POSITION_QUANTUM = Decimal("0.000001")
TWO = Decimal("2")
ONE = Decimal("1")
HUNDRED = Decimal("100")

StrategyIntent = Literal["SPREAD_REVERSION", "REVERSE_FUNDING_CAPTURE"]


def _to_dec(value: Decimal | float | int | str, field: str) -> Decimal:
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field} 数值非法: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"{field} 必须为有限数值: {value!r}")
    return dec


def fr_ratio_from_spread_pct(spread_pct: Decimal | float | int | str) -> Decimal:
    """由百分数价差计算 Astro FR 比率 r = (2 - s) / (2 + s)。"""
    s = _to_dec(spread_pct, "spread_pct") / HUNDRED
    denom = TWO + s
    if denom <= 0:
        raise ValueError(f"spread_pct 导致分母非正: {spread_pct}")
    r = (TWO - s) / denom
    if r <= 0:
        raise ValueError(f"FR 比率非正: spread_pct={spread_pct}, r={r}")
    return r


def spread_pct_from_fr_ratio(ratio: Decimal | float | int | str) -> Decimal:
    """由 Astro FR 比率反推百分数价差 s = 2 * (1 - r) / (1 + r) * 100。"""
    r = _to_dec(ratio, "ratio")
    if r <= 0:
        raise ValueError(f"FR 比率必须 > 0: {ratio}")
    return (TWO * (ONE - r) / (ONE + r)) * HUNDRED


def format_fr_position(spread_pct: Decimal | float | int | str) -> str:
    val = fr_ratio_from_spread_pct(spread_pct).quantize(ASTRO_POSITION_QUANTUM, rounding=ROUND_HALF_UP)
    if val <= 0:
        raise ValueError(f"FR 量化后比率必须严格大于 0: spread_pct={spread_pct}, val={val}")
    return f"{val:.6f}"


def strict_fr_close_position(open_position: str, close_position: str) -> tuple[str, bool]:
    """FR 比率卡严格约束 openPosition < closePosition；舍入碰撞时向高值上调一个精度单位。"""
    op = Decimal(open_position)
    cp = Decimal(close_position)
    if cp > op:
        return close_position, False
    return f"{op + ASTRO_POSITION_QUANTUM:.6f}", True


def compute_fr_positions(
    open_spread_pct: Decimal | float | int | str,
    close_spread_pct: Decimal | float | int | str,
    intent: StrategyIntent = "SPREAD_REVERSION",
) -> tuple[str, str, bool]:
    """计算 FR 卡片 (openPosition, closePosition, disableClose)。"""
    s_open = _to_dec(open_spread_pct, "open_spread_pct")
    s_close = _to_dec(close_spread_pct, "close_spread_pct")
    if s_open <= s_close:
        raise ValueError(f"FR 开仓价差必须严格大于平仓价差: open={s_open}%, close={s_close}%")
    op = format_fr_position(s_open)
    cp, _ = strict_fr_close_position(op, format_fr_position(s_close))
    disable_close = (intent == "REVERSE_FUNDING_CAPTURE") or (s_open < 0)
    return op, cp, disable_close


def compute_fr_positions_dynamic(
    open_spread_pct: Decimal | float | int | str,
    close_spread_pct: Decimal | float | int | str,
    intent: StrategyIntent = "SPREAD_REVERSION",
    *,
    regression_value: Any = Decimal("1"),
    rate_multiply: Any = Decimal("1"),
) -> tuple[str, str, bool]:
    """统一 FR 比率卡权威公式：
    - 当 regressionValue==1 且 rateMultiply==1 时严格保持 FR-v1 6 位小数黄金向量契约；
    - 当存在合约倍率/基准缩放（如 1000PEPE-PEPE、rateMultiply='K'）时走动态有效精度量化，防止 1000 倍错价。
    """
    s_open = _to_dec(open_spread_pct, "open_spread_pct")
    s_close = _to_dec(close_spread_pct, "close_spread_pct")
    if s_open <= s_close:
        raise ValueError(f"FR 开仓价差必须严格大于平仓价差: open={s_open}%, close={s_close}%")
    ref = Decimal("1") if regression_value in (None, "") else parse_positive_decimal(regression_value)
    mult = parse_rate_multiply(rate_multiply)
    if ref is None or mult is None:
        raise ValueError(f"FR regressionValue/rateMultiply 无效: ref={regression_value!r}, mult={rate_multiply!r}")
    if ref == ONE and mult == ONE:
        return compute_fr_positions(s_open, s_close, intent)
    op, q_open = ratio_position(s_open, regression_value=ref, rate_multiply=mult)
    cp_raw, q_close = ratio_position(s_close, regression_value=ref, rate_multiply=mult)
    cp, _ = strict_close_position(op, cp_raw, is_ratio=True, quantum=min(q_open, q_close))
    disable_close = (intent == "REVERSE_FUNDING_CAPTURE") or (s_open < 0)
    return op, cp, disable_close


def verify_upstream_fr_cards(
    cards: list[dict[str, Any]],
    *,
    min_samples: int = 3,
    active_only: bool = False,
    soft_if_few: bool = False,
) -> tuple[bool, str]:
    """提交前只读 list() 上游 FR 抽检熔断：任一标准 FR 卡违反 open < close 即拒写。

    - active_only=True 时仅抽检 status is True 的活跃标准 FR 卡，避免被历史废弃暂停测试卡全局误锁；
    - soft_if_few=True 时当活跃样本不足 min_samples 降级为软提醒放行，不死锁正常建卡。
    """
    checked = 0
    violations: list[str] = []
    for card in cards:
        if str(card.get("type", "")).upper() != "FR":
            continue
        if active_only and card.get("status") is not True:
            continue
        if str(card.get("regressionValue", "")) != "1" or str(card.get("rateMultiply", "")) != "1":
            continue
        op_raw = card.get("openPosition")
        cp_raw = card.get("closePosition")
        if op_raw in (None, "0", 0) or cp_raw in (None, "Infinity", "inf"):
            continue
        try:
            op = Decimal(str(op_raw))
            cp = Decimal(str(cp_raw))
        except InvalidOperation:
            continue
        if not (op.is_finite() and cp.is_finite() and op > 0 and cp > 0):
            continue
        checked += 1
        if not (op < cp):
            violations.append(f"{card.get('name')}({op}>={cp})")
    if violations:
        return False, f"上游 FR 契约方向漂移: {', '.join(violations[:5])}"
    if checked < min_samples:
        if soft_if_few:
            return True, f"上游活跃标准 FR 样本较少 ({checked} < {min_samples})，已跳过硬熔断（请核对参数）"
        return False, f"上游可用 FR 抽检样本不足 ({checked} < {min_samples})"
    return True, f"上游 FR 契约核验通过（{checked} 张标准 FR 卡均满足 openPosition < closePosition）"


@dataclass(frozen=True)
class GoldenCheckResult:
    ok: bool
    file_sha256: str
    checked: int
    errors: tuple[str, ...]


def verify_golden_file(path: Path, *, max_abs_error: Decimal = Decimal("0.000001")) -> GoldenCheckResult:
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    doc = json.loads(raw.decode("utf-8"))
    vectors = doc.get("vectors") or []
    errors: list[str] = []
    for vec in vectors:
        vid = vec.get("id", "?")
        s_open = Decimal(str(vec["open_spread_pct"]))
        s_close = Decimal(str(vec["close_spread_pct"]))
        exp_open = Decimal(str(vec["expected_open_position"]))
        exp_close = Decimal(str(vec["expected_close_position"]))
        calc_open = Decimal(format_fr_position(s_open))
        calc_close = Decimal(format_fr_position(s_close))
        if abs(calc_open - exp_open) > max_abs_error:
            errors.append(f"{vid}: open {calc_open} != {exp_open}")
        if abs(calc_close - exp_close) > max_abs_error:
            errors.append(f"{vid}: close {calc_close} != {exp_close}")
        if not (calc_open < calc_close):
            errors.append(f"{vid}: violated open < close")
        back_open = spread_pct_from_fr_ratio(fr_ratio_from_spread_pct(s_open))
        if abs(back_open - s_open) > Decimal("0.0001"):
            errors.append(f"{vid}: roundtrip open {back_open} != {s_open}")
    return GoldenCheckResult(
        ok=(not errors and len(vectors) > 0),
        file_sha256=digest,
        checked=len(vectors),
        errors=tuple(errors),
    )
