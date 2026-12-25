"""Web Astro 卡片纯函数核心：Web 权威标签、编解码、范围校验、全配置指纹与 L0–L3 风险分级。

独立于 mobile_card_control.py（零改动 Android 历史反向标签与契约）。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import logging
from math import isclose, isfinite
from typing import Any

from fastapi import HTTPException

from app.models.web_astro_cards import (
    CardRiskLevel,
    CardToggleField,
    WebAstroCard,
    WebAstroCardParamChangesInput,
    WebAstroCardToggleInput,
    WebAstroDiffItem,
)
from app.services.astro_thresholds import (
    parse_finite_decimal,
    parse_positive_decimal,
    parse_rate_multiply,
    position_to_pct,
)
from app.services.mobile_summary import (
    _compact_number,
    condition,
    decimal_number,
    has_active_step_tiers,
    number,
    positive,
    ratio_mode,
    resolve_step_conditions,
)

# 权威 Web 语义标签（与 astro_drafts.py / semi_param_recommender.py 对齐）
WEB_PARAM_LABELS: dict[str, str] = {
    "open_condition_pct": "开仓条件",
    "close_condition_pct": "清仓条件",
    "max_trade_usdt": "总仓位上限(U)",
    "min_notional": "单笔最小下单额(U)",
    "max_notional": "单笔最大下单额(U)",
    "leverage": "杠杆倍数",
}

WEB_TOGGLE_LABELS: dict[CardToggleField, str] = {
    "status": "总开关(启用卡片)",
    "disableOpen": "禁止开仓",
    "disableClose": "禁止平仓",
}

CONDITION_FIELDS: dict[str, str] = {
    "open_condition_pct": "openPosition",
    "close_condition_pct": "closePosition",
}

AMOUNT_FIELDS: dict[str, str] = {
    "max_trade_usdt": "maxTradeUSDT",
    "min_notional": "minNotional",
    "max_notional": "maxNotional",
}

PARAM_FIELDS: dict[str, str] = {
    **CONDITION_FIELDS,
    **AMOUNT_FIELDS,
    "leverage": "leverage",
}

CONDITION_TOLERANCE = Decimal("0.0001")

# 纳入 config_fingerprint 的完整配置与身份字段（不含持仓/盈亏等高频运行时字段）
_FINGERPRINT_STR_FIELDS = (
    "id",
    "name",
    "type",
    "buyEx",
    "sellEx",
    "aHlDex",
    "bHlDex",
    "rateMultiply",
)
_FINGERPRINT_BOOL_FIELDS = ("status", "disableOpen", "disableClose")
_FINGERPRINT_NUM_FIELDS = (
    "openPosition",
    "closePosition",
    "regressionValue",
    "maxTradeUSDT",
    "leverage",
    "minNotional",
    "maxNotional",
)

RISK_ORDER: dict[CardRiskLevel, int] = {"L0": 0, "L1": 1, "L2": 2, "L3": 3}
audit_logger = logging.getLogger("app.web_astro_cards")


def _canonical_num_token(value: Any) -> str:
    if value is None or value == "":
        return "null"
    if isinstance(value, bool):
        return "invalid"
    if isinstance(value, str):
        stripped = value.strip()
        low = stripped.lower()
        if low in ("infinity", "+infinity", "inf", "+inf"):
            return "Infinity"
        if low in ("-infinity", "-inf"):
            return "-Infinity"
    if isinstance(value, (int, float)):
        if value == float("inf"):
            return "Infinity"
        if value == float("-inf"):
            return "-Infinity"
    dec = decimal_number(value)
    if dec is not None:
        return _compact_number(dec)
    return f"raw:{str(value).strip()}"


def is_infinity_raw(value: Any) -> bool:
    return _canonical_num_token(value) in ("Infinity", "-Infinity")


# 官方 SDK-API.md §5 明确要求以字符串传递的数值字段（保留 Infinity / -Infinity）
ASTRO_STRING_NUMERIC_FIELDS: tuple[str, ...] = (
    "openPosition",
    "closePosition",
    "maxTradeUSDT",
    "leverage",
    "startTime",
    "minNotional",
    "maxNotional",
    "stopLoss",
    "independentLeverage",
    "regressionValue",
)

# 仅剥离明确属于运行时只读状态的字段，严防误删任何配置字段
ASTRO_READONLY_RUNTIME_FIELDS: frozenset[str] = frozenset({
    "aExPosition",
    "bExPosition",
    "aMaxPos",
    "bMaxPos",
    "realizedProfit",
    "aEffectiveHlDex",
    "bEffectiveHlDex",
})


def _is_readonly_runtime_key(key: str) -> bool:
    return key in ASTRO_READONLY_RUNTIME_FIELDS or key.startswith(("avgOpen", "avgClose"))


def _stringify_astro_numeric(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        norm = _canonical_num_token(value)
        if norm in ("Infinity", "-Infinity"):
            return norm
        return value
    if isinstance(value, (int, float, Decimal)):
        norm = _canonical_num_token(value)
        if norm in ("Infinity", "-Infinity"):
            return norm
        dec = decimal_number(value)
        if dec is not None:
            return _compact_number(dec)
    return value


def normalize_astro_update_payload(pair: Mapping[str, Any]) -> dict[str, Any]:
    """按官方 Astro SDK-API.md §5 规范化 update_pair 出参。

    - 剥离明确只读运行时字段（持仓、开平均价、最大仓位、已实现盈亏、EffectiveHlDex）；
    - 字符串化数值阈值/额度字段（保留 Infinity / -Infinity，避免科学计数法）；
    - 完整保留 id/name/type/buyEx/sellEx/aHlDex/bHlDex/independentLeverage*/
      *MarketSymbol/stepOpen/stepClose/adjustParams 等全部既有配置字段。
    """
    out: dict[str, Any] = {}
    for key, value in pair.items():
        if _is_readonly_runtime_key(key):
            continue
        if key in ASTRO_STRING_NUMERIC_FIELDS:
            out[key] = _stringify_astro_numeric(value)
        else:
            out[key] = value
    return out


_MISMATCH_FIELD_LABELS: dict[str, str] = {
    "status": "总开关(启用卡片)",
    "disableOpen": "禁止开仓",
    "disableClose": "禁止平仓",
    "openPosition": "开仓阈值",
    "closePosition": "清仓阈值",
    "regressionValue": "回归基准",
    "maxTradeUSDT": "总仓位上限(U)",
    "leverage": "杠杆倍数",
    "minNotional": "单笔最小额(U)",
    "maxNotional": "单笔最大额(U)",
    "aHlDex": "买腿 HL DEX",
    "bHlDex": "卖腿 HL DEX",
    "rateMultiply": "倍率",
}


_FLOAT64_ROUNDTRIP_FIELDS = frozenset({"openPosition", "closePosition", "regressionValue"})


def _recheck_numeric_equal(key: str, expected: Any, remote: Any) -> bool:
    """写后回查数值等价判定：兼容 Astro JSON number IEEE-754 float64 往返，大额/杠杆字段保持精确十进制一致。"""
    exp_t = _canonical_num_token(expected)
    rem_t = _canonical_num_token(remote)
    if exp_t == rem_t:
        return True
    if key not in _FLOAT64_ROUNDTRIP_FIELDS:
        return False
    if exp_t in ("null", "invalid", "Infinity", "-Infinity") or rem_t in ("null", "invalid", "Infinity", "-Infinity"):
        return False
    exp_dec = decimal_number(expected)
    rem_dec = decimal_number(remote)
    if exp_dec is None or rem_dec is None:
        return False
    exp_f = float(exp_dec)
    rem_f = float(rem_dec)
    if not (isfinite(exp_f) and isfinite(rem_f)):
        return False
    return exp_f == rem_f or isclose(exp_f, rem_f, rel_tol=1e-12, abs_tol=0.0)


def find_astro_update_mismatches(
    expected_pair: Mapping[str, Any],
    remote_pair: Mapping[str, Any],
    target_keys: Sequence[str] = (),
) -> list[str]:
    """比对写前预期与写后无缓存 list_pairs() 真实远端快照，识别未生效或被上游副作用压停的字段。"""
    mismatches: list[str] = []
    seen: set[str] = set()
    ordered_keys = list(target_keys) + list(_FINGERPRINT_BOOL_FIELDS) + list(_FINGERPRINT_NUM_FIELDS) + list(_FINGERPRINT_STR_FIELDS)
    for key in ordered_keys:
        if key in seen:
            continue
        seen.add(key)
        label = _MISMATCH_FIELD_LABELS.get(key, key)
        if key in _FINGERPRINT_BOOL_FIELDS:
            exp_b = bool(expected_pair.get(key))
            rem_b = bool(remote_pair.get(key))
            if exp_b != rem_b:
                if key == "status" and exp_b and not rem_b:
                    mismatches.append("总开关被上游重置为暂停（期望 开启，实际 暂停）")
                else:
                    exp_txt = "开启" if exp_b else "关闭"
                    rem_txt = "开启" if rem_b else "关闭"
                    mismatches.append(f"{label}（期望 {exp_txt}，实际 {rem_txt}）")
        elif key in _FINGERPRINT_NUM_FIELDS:
            if not _recheck_numeric_equal(key, expected_pair.get(key), remote_pair.get(key)):
                exp_t = _canonical_num_token(expected_pair.get(key))
                rem_t = _canonical_num_token(remote_pair.get(key))
                mismatches.append(f"{label}（期望 {exp_t}，实际 {rem_t}）")
        elif key in _FINGERPRINT_STR_FIELDS:
            exp_s = expected_pair.get(key).strip() if isinstance(expected_pair.get(key), str) else ""
            rem_s = remote_pair.get(key).strip() if isinstance(remote_pair.get(key), str) else ""
            if exp_s != rem_s:
                mismatches.append(f"{label}（期望 {exp_s or '空'}，实际 {rem_s or '空'}）")
    return mismatches


def config_fingerprint(pair: dict[str, Any]) -> str:
    """计算覆盖全部卡片身份、三开关与参数的稳定 32 位指纹（不含实时持仓/盈亏）。"""
    parts: list[str] = []
    for key in _FINGERPRINT_STR_FIELDS:
        raw = pair.get(key)
        text = raw.strip() if isinstance(raw, str) else ""
        parts.append(f"{key}={text}")
    for key in _FINGERPRINT_BOOL_FIELDS:
        parts.append(f"{key}={'1' if bool(pair.get(key)) else '0'}")
    for key in _FINGERPRINT_NUM_FIELDS:
        parts.append(f"{key}={_canonical_num_token(pair.get(key))}")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:32]


def pair_holding_and_imbalance(pair: dict[str, Any]) -> tuple[bool, bool, float]:
    """与 mobile_summary.py 同源的持仓/单腿失衡判定；返回 (holding, leg_imbalance, total_cost_notional)。"""
    qty_a = abs(number(pair.get("aExPosition")) or 0.0)
    qty_b = abs(number(pair.get("bExPosition")) or 0.0)
    avg_a = positive(pair.get("avgOpenAExPrice"))
    avg_b = positive(pair.get("avgOpenBExPrice"))
    holding = bool(qty_a or qty_b)
    leg_a = qty_a * avg_a if avg_a is not None else None
    leg_b = qty_b * avg_b if avg_b is not None else None
    notional = (leg_a or 0.0) + (leg_b or 0.0)
    leg_imbalance = holding and (
        not qty_a
        or not qty_b
        or (
            leg_a is not None
            and leg_b is not None
            and abs(leg_a - leg_b) > 0.2 * max(leg_a, leg_b)
        )
    )
    return holding, leg_imbalance, notional


_DELETE_RESIDUE_ORDER_KEYS: tuple[str, ...] = (
    "aExOpenOrders",
    "bExOpenOrders",
    "openOrders",
    "openOrderCount",
    "pendingOrders",
)
_DELETE_RESIDUE_BOOL_KEYS: tuple[str, ...] = ("hasPendingOrder", "inFlight")
_DELETE_RESIDUE_UPROFIT_KEYS: tuple[str, ...] = ("unrealizedProfit", "uProfit")


def verify_strict_zero_position(pair: dict[str, Any]) -> bool:
    """严格 Fail-Closed 核验双腿持仓显式存在且均为有限 Decimal(0)。"""
    for pos_key in ("aExPosition", "bExPosition"):
        if pos_key not in pair:
            return False
        parsed = parse_finite_decimal(pair.get(pos_key))
        if parsed is None or parsed != Decimal("0"):
            return False
    return True


def check_safe_close_eligibility(
    pair: Mapping[str, Any],
    *,
    mark_price_a: float | None = None,
    mark_price_b: float | None = None,
) -> tuple[bool, str, str, bool]:
    """一键安全平仓物理资格单一真相源（严格 Fail-Closed）。

    返回 (eligible, code, reason, leg_imbalance)：
    - aExPosition/bExPosition 任一缺失或非有限数值 -> 409 POSITION_DATA_UNVERIFIED
    - 双腿均为 0 -> 409 CARD_HAS_NO_POSITION
    - 任一腿为 0（纯单腿残留） -> 409 SINGLE_LEG_RESIDUE_MANUAL_REQUIRED（硬拒绝，不可放行）
    - 双腿均 > 0 且名义差 > 20%（优先开仓均价，缺则回退标记价，全缺按 Fail-Closed 保守判失衡）-> 按 D4 允许但标 leg_imbalance=True（强制 L3）
    """
    card_id = pair.get("id")
    if not isinstance(card_id, str) or not card_id.strip():
        return False, "MISSING_CARD_ID", "卡片缺少有效 ID，无法执行一键安全平仓", False

    card_name = pair.get("name")
    if not isinstance(card_name, str) or not card_name.strip():
        return False, "INVALID_CARD_NAME", "卡片名称缺失或无效，无法执行一键安全平仓", False

    if has_active_step_tiers(pair, "stepClose"):
        return (
            False,
            "STEP_CLOSE_UNSUPPORTED",
            "当前卡片已启用 Astro 梯度清仓（stepClose），一键安全平仓写入基础 closePosition 可能不生效，请前往 Astro 后台调整梯档或手工平仓",
            False,
        )

    decs: list[Decimal] = []
    for pos_key in ("aExPosition", "bExPosition"):
        if pos_key not in pair:
            return False, "POSITION_DATA_UNVERIFIED", "持仓数据未核实（字段缺失），禁止一键安全平仓", False
        parsed = parse_finite_decimal(pair.get(pos_key))
        if parsed is None:
            return False, "POSITION_DATA_UNVERIFIED", "持仓数据未核实（为空或非有限数值），禁止一键安全平仓", False
        decs.append(abs(parsed))

    qty_a_dec, qty_b_dec = decs[0], decs[1]
    if qty_a_dec == Decimal("0") and qty_b_dec == Decimal("0"):
        return False, "CARD_HAS_NO_POSITION", "卡片双腿持仓均为 0，无需平仓", False

    if (qty_a_dec == Decimal("0")) != (qty_b_dec == Decimal("0")):
        return (
            False,
            "SINGLE_LEG_RESIDUE_MANUAL_REQUIRED",
            "检测到纯单腿残留持仓（另一腿数量为 0），禁止一键安全平仓，请前往交易所人工核实处理",
            True,
        )

    avg_a = positive(pair.get("avgOpenAExPrice"))
    avg_b = positive(pair.get("avgOpenBExPrice"))
    price_a = avg_a if avg_a is not None else positive(mark_price_a)
    price_b = avg_b if avg_b is not None else positive(mark_price_b)
    leg_imbalance = False
    if price_a is not None and price_b is not None:
        leg_a_ntl = float(qty_a_dec) * price_a
        leg_b_ntl = float(qty_b_dec) * price_b
        max_ntl = max(leg_a_ntl, leg_b_ntl)
        if max_ntl > 0 and abs(leg_a_ntl - leg_b_ntl) > 0.2 * max_ntl:
            leg_imbalance = True
    else:
        # Fail-Closed：双腿开仓均价与标记价均缺失无法验证名义对称性时，保守判失衡强升 L3
        leg_imbalance = True
    return True, "", "", leg_imbalance


def check_delete_eligibility(pair: dict[str, Any]) -> tuple[bool, str, str]:
    """物理可删资格单一真相源（严格 Fail-Closed，短路返回 (eligible, code, reason)）。

    绝不复用 Fail-Open 的 pair_holding_and_imbalance，也不对 *Position 做后缀扫描，
    避免误伤 openPosition / closePosition 阈值及历史统计字段。
    """
    card_id = pair.get("id")
    if not isinstance(card_id, str) or not card_id.strip():
        return False, "MISSING_CARD_ID", "卡片缺少有效 ID，无法安全删除"

    card_name = pair.get("name")
    if not isinstance(card_name, str) or not card_name.strip():
        return False, "INVALID_CARD_NAME", "卡片名称缺失或无效，无法安全删除"

    if type(pair.get("status")) is not bool or type(pair.get("disableOpen")) is not bool:
        return False, "SWITCH_STATE_UNVERIFIED", "卡片开关状态未核实，已拒绝删卡"
    if "disableClose" in pair and type(pair.get("disableClose")) is not bool:
        return False, "SWITCH_STATE_UNVERIFIED", "卡片禁平开关状态未核实，已拒绝删卡"

    if pair["status"] is not False:
        return False, "CARD_NOT_PAUSED", "卡片尚未暂停（总开关仍为开启），请先关闭总开关后再删卡"

    for pos_key in ("aExPosition", "bExPosition"):
        if pos_key not in pair:
            return False, "POSITION_DATA_UNVERIFIED", "持仓数据未核实（字段缺失），请前往 Astro 后台核实后再处理"
        parsed = parse_finite_decimal(pair.get(pos_key))
        if parsed is None:
            return False, "POSITION_DATA_UNVERIFIED", "持仓数据未核实（为空或非有限数值），请前往 Astro 后台核实后再处理"
        if parsed != Decimal("0"):
            return False, "CARD_HAS_POSITION", "卡片当前存在持仓，严禁删除"

    # 纵深防御：仅当对应运行时残留键显式存在时拦截
    for key in _DELETE_RESIDUE_ORDER_KEYS:
        if key not in pair:
            continue
        raw = pair.get(key)
        if raw is None or raw == "":
            continue
        if isinstance(raw, bool):
            if raw is True:
                return False, "ACTIVE_RUNTIME_RESIDUE", "检测到活跃挂单或在途订单残留，严禁删卡"
            continue
        if isinstance(raw, (Mapping, list, tuple, set, frozenset)):
            if len(raw) > 0:
                return False, "ACTIVE_RUNTIME_RESIDUE", "检测到活跃挂单或在途订单残留，严禁删卡"
            continue
        dec = parse_finite_decimal(raw)
        if dec is None or dec != Decimal("0"):
            return False, "ACTIVE_RUNTIME_RESIDUE", "检测到活跃挂单或在途订单残留，严禁删卡"

    for key in _DELETE_RESIDUE_BOOL_KEYS:
        if key in pair and pair.get(key) is True:
            return False, "ACTIVE_RUNTIME_RESIDUE", "检测到在途挂单或执行中标记，严禁删卡"

    for key in _DELETE_RESIDUE_UPROFIT_KEYS:
        if key not in pair:
            continue
        raw = pair.get(key)
        if raw is None or raw == "":
            continue
        dec = parse_finite_decimal(raw)
        if dec is not None and dec != Decimal("0"):
            return False, "ACTIVE_RUNTIME_RESIDUE", "检测到未实现浮盈残留（可能仍有未平敞口），严禁删卡"

    return True, "", ""


def collect_delete_warnings(pair: dict[str, Any]) -> list[str]:
    """删卡非阻断温和提示（进入 preview.warnings）。"""
    warnings: list[str] = []
    if pair.get("disableOpen") is False:
        warnings.append("该卡总开关已关但「禁止开仓」未单独开启，请确认不再重新启用")
    if (
        parse_positive_decimal(pair.get("avgOpenAExPrice")) is not None
        or parse_positive_decimal(pair.get("avgOpenBExPrice")) is not None
    ):
        warnings.append("该卡存在历史开仓均价记录，当前双腿持仓已核验为 0")
    return warnings


def is_live_switches_open(pair: dict[str, Any]) -> bool:
    """开关层面是否处于启用且未禁开状态。"""
    return bool(pair.get("status")) and not bool(pair.get("disableOpen"))


def _max_single_leg_cost(pair: dict[str, Any]) -> float:
    qty_a = abs(number(pair.get("aExPosition")) or 0.0)
    qty_b = abs(number(pair.get("bExPosition")) or 0.0)
    avg_a = positive(pair.get("avgOpenAExPrice"))
    avg_b = positive(pair.get("avgOpenBExPrice"))
    leg_a = qty_a * avg_a if avg_a is not None else 0.0
    leg_b = qty_b * avg_b if avg_b is not None else 0.0
    return max(leg_a, leg_b)


def is_live_openable(pair: dict[str, Any]) -> bool:
    """卡片当前是否处于实际允许自动新开仓的实盘态（开关可开 且 开仓条件为有限有效阈值）。"""
    if not is_live_switches_open(pair):
        return False
    if has_active_step_tiers(pair, "stepOpen"):
        step_info = resolve_step_conditions(pair, _max_single_leg_cost(pair))
        pct = step_info["open_pct"]
        return pct is not None and abs(pct) < 100
    raw_open = pair.get("openPosition")
    if is_infinity_raw(raw_open):
        return False
    pct = condition(pair, "openPosition")
    return pct is not None and abs(pct) < 100


def is_l0_brake(
    pair: dict[str, Any],
    kind: str,
    toggle: WebAstroCardToggleInput | None,
) -> bool:
    """判定是否为 L0 降风险刹车通道：单卡禁开，或空仓卡关闭总开关。"""
    if kind != "control" or toggle is None:
        return False
    if toggle.field == "disableOpen" and not bool(pair.get("disableOpen")) and toggle.value is True:
        return True
    if toggle.field == "status" and bool(pair.get("status")) and toggle.value is False:
        holding, _, _ = pair_holding_and_imbalance(pair)
        return not holding
    return False


def _format_pct_display(val: float | None, raw: Any = None) -> str:
    if is_infinity_raw(raw):
        return "不自动"
    if val is None or not isfinite(val) or abs(val) >= 100:
        return "不自动"
    whole, frac = f"{val:.4f}".split(".")
    frac_trimmed = frac.rstrip("0").ljust(2, "0")
    return f"{whole}.{frac_trimmed}%"


def _format_amount_display(val: Any) -> str:
    dec = decimal_number(val)
    if dec is None:
        return "未设置"
    return _compact_number(dec)


def _condition_matches(current: float | None, target: float) -> bool:
    if current is None or not isfinite(current):
        return False
    return abs(Decimal(str(current)) - Decimal(str(target))) <= CONDITION_TOLERANCE


def encode_web_param(pair: dict[str, Any], key: str, value: Any, max_leverage: int) -> str:
    """将 Web 输入参数按 Astro 权威公式编码为字符串。"""
    label = WEB_PARAM_LABELS[key]
    if key in CONDITION_FIELDS:
        if isinstance(value, str):
            norm = _canonical_num_token(value)
            if norm in ("Infinity", "-Infinity"):
                return norm
            raise HTTPException(422, f"{label}格式无效")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
            raise HTTPException(422, f"{label}必须是有限数值或选择「不自动」")
        if not -50.0 <= float(value) <= 50.0:
            raise HTTPException(422, f"{label}必须在 -50% 至 50% 之间")
        pct = Decimal(str(value))
        if ratio_mode(pair):
            ref = parse_positive_decimal(pair.get("regressionValue"))
            if ref is None:
                raise HTTPException(422, f"比值卡缺少有效回归基准，无法修改{label}")
            mult = parse_rate_multiply(pair.get("rateMultiply"))
            if mult is None:
                raise HTTPException(422, f"比值卡倍率配置无效，无法修改{label}")
            raw = ref * (Decimal(200) - pct) / (Decimal(200) + pct) / mult
        else:
            raw = pct / Decimal(100)
        encoded = _compact_number(raw)
        field = CONDITION_FIELDS[key]
        roundtrip = condition(dict(pair, **{field: encoded}), field)
        if not _condition_matches(roundtrip, float(value)):
            raise HTTPException(422, f"{label}换算往返误差超限，已拒绝写入")
        return encoded

    if key == "leverage":
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= max_leverage:
            raise HTTPException(422, f"{label}必须是 1 至 {max_leverage} 的整数")
        return str(value)

    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        raise HTTPException(422, f"{label}必须是有限数字")
    if float(value) <= 0:
        raise HTTPException(422, f"{label}必须大于 0")
    return _compact_number(value)


def validate_web_final_params(
    updated: dict[str, Any],
    *,
    check_spread_order: bool = True,
) -> list[str]:
    """校验合并后的最终卡片参数，返回温和提醒列表（违规直接抛 422）。"""
    warnings: list[str] = []
    if check_spread_order:
        step_info = resolve_step_conditions(updated, _max_single_leg_cost(updated))
        open_raw = updated.get("openPosition")
        close_raw = updated.get("closePosition")
        open_pct = (
            step_info["open_pct"]
            if step_info["has_step_open"]
            else (None if is_infinity_raw(open_raw) else condition(updated, "openPosition"))
        )
        close_pct = (
            step_info["close_pct"]
            if step_info["has_step_close"]
            else (None if is_infinity_raw(close_raw) else condition(updated, "closePosition"))
        )
        if (
            open_pct is not None
            and abs(open_pct) < 100
            and close_pct is not None
            and abs(close_pct) < 100
            and open_pct <= close_pct
        ):
            raise HTTPException(422, "开仓条件必须大于清仓条件")

    amounts = {k: decimal_number(updated.get(f)) for k, f in AMOUNT_FIELDS.items()}
    for key, val in amounts.items():
        if val is not None and val <= 0:
            raise HTTPException(422, f"{WEB_PARAM_LABELS[key]}必须大于 0")

    cap = amounts["max_trade_usdt"]
    min_n = amounts["min_notional"]
    max_n = amounts["max_notional"]
    if min_n is not None and max_n is not None and min_n > max_n:
        raise HTTPException(
            422,
            f"{WEB_PARAM_LABELS['min_notional']}不能大于{WEB_PARAM_LABELS['max_notional']}",
        )
    if min_n is not None and cap is not None and min_n > cap:
        raise HTTPException(
            422,
            f"{WEB_PARAM_LABELS['min_notional']}不能大于{WEB_PARAM_LABELS['max_trade_usdt']}",
        )
    if max_n is not None and cap is not None and max_n > cap:
        warnings.append(
            f"{WEB_PARAM_LABELS['max_notional']}({ _compact_number(max_n) }) 大于 "
            f"{WEB_PARAM_LABELS['max_trade_usdt']}({ _compact_number(cap) })，"
            "Astro 执行时将按剩余可用仓位上限自动截断。"
        )
    return warnings


def _extract_changes_dict(changes: WebAstroCardParamChangesInput | None) -> dict[str, Any]:
    if changes is None:
        return {}
    selected: dict[str, Any] = {}
    for field_name in changes.model_fields_set:
        val = getattr(changes, field_name)
        if val is not None:
            selected[field_name] = val
    return selected


def prepare_web_mutation(
    pair: dict[str, Any],
    kind: str,
    *,
    toggle: WebAstroCardToggleInput | None = None,
    changes: WebAstroCardParamChangesInput | None = None,
    target_close_pct: float | None = None,
    max_leverage: int = 10,
) -> tuple[dict[str, Any], list[WebAstroDiffItem], list[str]]:
    """构造仅修改目标字段的完整 updated pair（保留 id 及全部原字段与存量 Infinity）。"""
    updated = dict(pair)
    diff: list[WebAstroDiffItem] = []
    warnings: list[str] = []

    if kind == "safe_close":
        if target_close_pct is None or isinstance(target_close_pct, bool) or not isfinite(target_close_pct):
            raise HTTPException(422, "一键安全平仓缺少有效的目标清仓价差")
        is_ratio = ratio_mode(pair)
        encoded_close = encode_web_param(pair, "close_condition_pct", float(target_close_pct), max_leverage)

        # 单次原子写入 5 项：disableOpen=True + openPosition="Infinity" + disableClose=False + status=True + closePosition=encoded
        before_disable_open = bool(pair.get("disableOpen"))
        before_open_raw = pair.get("openPosition")
        before_open_pct = None if is_infinity_raw(before_open_raw) else condition(pair, "openPosition")
        before_disable_close = bool(pair.get("disableClose"))
        before_status = bool(pair.get("status"))
        before_close_raw = pair.get("closePosition")
        before_close_pct = None if is_infinity_raw(before_close_raw) else condition(pair, "closePosition")

        updated["disableOpen"] = True
        updated["openPosition"] = "Infinity"
        updated["disableClose"] = False
        updated["status"] = True
        updated["closePosition"] = encoded_close

        # 硬断言（蓝图 §4.2）：确保进入仅清仓模式绝不可能自动新开仓
        if not (
            is_infinity_raw(updated.get("openPosition"))
            and (not is_live_switches_open(updated))
            and (not is_live_openable(updated))
        ):
            audit_logger.critical(
                "safe_close_hard_assertion_failed card_id=%s openPosition=%r status=%r disableOpen=%r",
                pair.get("id"),
                updated.get("openPosition"),
                updated.get("status"),
                updated.get("disableOpen"),
            )
            raise HTTPException(500, "安全平仓禁开不变量断言失败，已中止写入并记入审计日志")

        def _fmt_cond_dual(pct_val: float | None, raw_val: Any) -> str:
            base_txt = _format_pct_display(pct_val, raw_val)
            if is_ratio and raw_val is not None and not is_infinity_raw(raw_val):
                return f"{base_txt} (比值 {raw_val})"
            return base_txt

        diff.extend(
            [
                WebAstroDiffItem(
                    field="disableOpen",
                    astro_key="disableOpen",
                    label=WEB_TOGGLE_LABELS["disableOpen"],
                    before="开启" if before_disable_open else "关闭",
                    after="开启",
                    raw_before=str(before_disable_open).lower(),
                    raw_after="true",
                    direction="tighten",
                ),
                WebAstroDiffItem(
                    field="open_condition_pct",
                    astro_key="openPosition",
                    label=WEB_PARAM_LABELS["open_condition_pct"],
                    before=_fmt_cond_dual(before_open_pct, before_open_raw),
                    after="不自动 (Infinity)",
                    raw_before=None if before_open_raw is None else str(before_open_raw),
                    raw_after="Infinity",
                    unit="%",
                    direction="tighten",
                ),
                WebAstroDiffItem(
                    field="disableClose",
                    astro_key="disableClose",
                    label=WEB_TOGGLE_LABELS["disableClose"],
                    before="开启" if before_disable_close else "关闭",
                    after="关闭",
                    raw_before=str(before_disable_close).lower(),
                    raw_after="false",
                    direction="tighten",
                ),
                WebAstroDiffItem(
                    field="status",
                    astro_key="status",
                    label=WEB_TOGGLE_LABELS["status"],
                    before="开启" if before_status else "关闭",
                    after="开启（仅清仓）",
                    raw_before=str(before_status).lower(),
                    raw_after="true",
                    direction="enable",
                ),
                WebAstroDiffItem(
                    field="close_condition_pct",
                    astro_key="closePosition",
                    label=WEB_PARAM_LABELS["close_condition_pct"],
                    before=_fmt_cond_dual(before_close_pct, before_close_raw),
                    after=_fmt_cond_dual(float(target_close_pct), encoded_close),
                    raw_before=None if before_close_raw is None else str(before_close_raw),
                    raw_after=encoded_close,
                    unit="%",
                    direction="loosen",
                ),
            ]
        )
        warnings = validate_web_final_params(updated, check_spread_order=False)
        return updated, diff, warnings

    if kind == "control":
        if toggle is None:
            raise HTTPException(422, "控制操作缺少目标开关")
        cur_val = bool(pair.get(toggle.field))
        if cur_val != toggle.value:
            updated[toggle.field] = toggle.value
            if is_live_openable(updated) and (not is_live_openable(pair)):
                validate_web_final_params(updated)
            direction: Any = "enable" if toggle.value else "disable"
            if toggle.field == "disableOpen":
                direction = "tighten" if toggle.value else "loosen"
            elif toggle.field == "disableClose":
                direction = "loosen" if toggle.value else "tighten"
            diff.append(
                WebAstroDiffItem(
                    field=toggle.field,
                    astro_key=toggle.field,
                    label=WEB_TOGGLE_LABELS[toggle.field],
                    before="开启" if cur_val else "关闭",
                    after="开启" if toggle.value else "关闭",
                    raw_before=str(cur_val).lower(),
                    raw_after=str(toggle.value).lower(),
                    direction=direction,
                )
            )
        return updated, diff, warnings

    if kind != "params":
        raise HTTPException(422, "不支持的操作类型")

    req_changes = _extract_changes_dict(changes)
    if not req_changes:
        raise HTTPException(422, "未提供任何待修改参数")

    for key, value in req_changes.items():
        if key == "open_condition_pct" and has_active_step_tiers(pair, "stepOpen"):
            raise HTTPException(422, "当前卡片已启用梯度开仓（stepOpen），基础开仓阈值由梯度接管，请前往 Astro 后台调整梯档")
        if key == "close_condition_pct" and has_active_step_tiers(pair, "stepClose"):
            raise HTTPException(422, "当前卡片已启用梯度清仓（stepClose），基础清仓阈值由梯度接管，请前往 Astro 后台调整梯档")
        astro_key = PARAM_FIELDS[key]
        raw_before_val = pair.get(astro_key)
        raw_before_str = None if raw_before_val is None else str(raw_before_val)
        encoded = encode_web_param(pair, key, value, max_leverage)

        if key in CONDITION_FIELDS:
            cur_is_inf = is_infinity_raw(raw_before_val)
            new_is_inf = encoded in ("Infinity", "-Infinity")
            cur_pct = None if cur_is_inf else condition(pair, astro_key)
            if cur_is_inf and new_is_inf and _canonical_num_token(raw_before_val) == encoded:
                continue
            if not cur_is_inf and not new_is_inf and _condition_matches(cur_pct, float(value)):
                continue
            updated[astro_key] = encoded
            new_pct = None if new_is_inf else float(value)
            direction = "neutral"
            if key == "open_condition_pct":
                if new_is_inf:
                    direction = "tighten"
                elif cur_is_inf:
                    direction = "loosen"
                elif cur_pct is not None and new_pct is not None:
                    direction = "tighten" if new_pct > cur_pct else "loosen"
            elif key == "close_condition_pct":
                if new_is_inf:
                    direction = "loosen"
                elif cur_is_inf:
                    direction = "tighten"
                elif cur_pct is not None and new_pct is not None:
                    direction = "tighten" if new_pct > cur_pct else "loosen"
            diff.append(
                WebAstroDiffItem(
                    field=key,
                    astro_key=astro_key,
                    label=WEB_PARAM_LABELS[key],
                    before=_format_pct_display(cur_pct, raw_before_val),
                    after=_format_pct_display(new_pct, encoded),
                    raw_before=raw_before_str,
                    raw_after=encoded,
                    unit="%",
                    direction=direction,
                )
            )
        else:
            cur_dec = decimal_number(raw_before_val)
            new_dec = Decimal(encoded)
            if cur_dec is not None and cur_dec == new_dec:
                continue
            updated[astro_key] = encoded
            ratio_mult: float | None = None
            direction = "neutral"
            if cur_dec is not None and cur_dec > 0:
                ratio_mult = round(float(new_dec / cur_dec), 3)
                direction = "loosen" if new_dec > cur_dec else "tighten"
            unit = "倍" if key == "leverage" else "U"
            diff.append(
                WebAstroDiffItem(
                    field=key,
                    astro_key=astro_key,
                    label=WEB_PARAM_LABELS[key],
                    before=_format_amount_display(raw_before_val),
                    after=encoded,
                    raw_before=raw_before_str,
                    raw_after=encoded,
                    ratio_multiplier=ratio_mult,
                    unit=unit,
                    direction=direction,
                )
            )

    warnings = validate_web_final_params(updated)
    return updated, diff, warnings


@dataclass(frozen=True)
class RiskEvaluation:
    risk_level: CardRiskLevel
    risk_flag_codes: tuple[str, ...]
    risk_reasons: tuple[str, ...]
    summary_bullets: tuple[str, ...]
    immediate_exec_warning: str | None
    cooldown_seconds: int
    requires_ack: bool
    requires_card_name: bool
    requires_immediate_exec_ack: bool
    allow_enable_live_blocked: bool
    is_l0_brake: bool


def evaluate_web_risk(
    pair: dict[str, Any],
    updated: dict[str, Any],
    projected_card: WebAstroCard,
    kind: str,
    diff: list[WebAstroDiffItem],
    *,
    toggle: WebAstroCardToggleInput | None = None,
    large_cap_usdt: float = 5000.0,
    allow_enable_live: bool = False,
    slippage_buffer_pct: float | None = None,
    safe_close_leg_imbalance: bool | None = None,
    spot_exit_probe_unknown: bool = False,
    spot_exit_probe_reason: str = "",
) -> RiskEvaluation:
    """服务端权威风险分级（L0–L3），输出稳定排序的 risk_flag_codes 供 preview_token 签名。"""
    if kind == "safe_close":
        holding, pair_imb, cost_notional = pair_holding_and_imbalance(pair)
        mark_notional = (
            (projected_card.leg_a_mark_notional or 0.0)
            + (projected_card.leg_b_mark_notional or 0.0)
        )
        eff_notional = max(cost_notional, mark_notional, float(projected_card.notional_usdt or 0.0))
        leg_imbalance = bool(pair_imb or projected_card.leg_imbalance or safe_close_leg_imbalance)
        buf = float(slippage_buffer_pct or 0.0)
        is_ratio = ratio_mode(pair)

        flags: set[str] = {"SAFE_CLOSE_ATOMIC_5"}
        if holding:
            flags.add("HOLDING")
        reasons: list[str] = [
            "单次原子提交 5 项（已双重锁禁开 disableOpen=True + openPosition=\"Infinity\"），仅执行清仓不新开仓"
        ]
        bullets: list[str] = [
            f"仅清仓模式：同步锁定禁止开仓 + openPosition=Infinity，打开清仓保护带（+{buf:.2f}%）",
            f"当前持仓名义约 {eff_notional:.1f} U",
        ]
        level: CardRiskLevel = "L2"

        if buf > 1.5:
            level = "L3"
            flags.add("SAFE_CLOSE_WIDE_SLIPPAGE")
            reasons.append(f"滑点保护带 +{buf:.2f}% 超过 1.50% 常规阈值，强制 L3 强确认")
            bullets.append(f"⚠ 滑点带偏宽（+{buf:.2f}%），请核对最坏额外滑点成本")
        if eff_notional > large_cap_usdt:
            level = "L3"
            flags.add("SAFE_CLOSE_LARGE_NOTIONAL")
            reasons.append(f"持仓名义约 {eff_notional:.1f} U 超过大额警戒线 {large_cap_usdt:.0f} U，强制 L3 强确认")
            bullets.append(f"⚠ 大额持仓平仓（>{large_cap_usdt:.0f} U）")
        if leg_imbalance:
            level = "L3"
            flags.add("SAFE_CLOSE_LEG_IMBALANCE")
            reasons.append("双腿名义失衡 >20%（D4 允许平仓但强制 L3 确认；配对平完后可能残留少量单边尾仓须人工核查）")
            bullets.append("⚠ 失衡卡平仓：完成后请核对可能残留的单边尾仓")
        if is_ratio:
            level = "L3"
            flags.add("SAFE_CLOSE_RATIO_CARD")
            reasons.append("FR 比值卡按回归基准与倍率换算清仓条件，强制 L3 复核双口径")
            bullets.append("⚠ FR 比值卡：请核对百分比与原始比值双口径")
        if spot_exit_probe_unknown:
            level = "L3"
            flags.add("SAFE_CLOSE_SPOT_PROBE_UNKNOWN")
            reasons.append(
                spot_exit_probe_reason or "现货平仓退路限价墙探针超时或未知，无法确认退路畅通，强制 L3 强确认"
            )
            bullets.append("⚠ 现货退路探针未知，请人工确认交易所现货买一/卖一未卡限价")

        cooldown = 3 if level == "L3" else 2
        return RiskEvaluation(
            risk_level=level,
            risk_flag_codes=tuple(sorted(flags)),
            risk_reasons=tuple(reasons),
            summary_bullets=tuple(bullets),
            immediate_exec_warning=None,
            cooldown_seconds=cooldown,
            requires_ack=True,
            requires_card_name=(level == "L3"),
            requires_immediate_exec_ack=False,
            allow_enable_live_blocked=False,
            is_l0_brake=False,
        )

    holding, leg_imbalance, notional = pair_holding_and_imbalance(pair)
    was_live_switches = is_live_switches_open(pair)
    will_live_switches = is_live_switches_open(updated)
    was_live = is_live_openable(pair)
    will_live = is_live_openable(updated)
    l0 = is_l0_brake(pair, kind, toggle)

    flags: set[str] = set()
    reasons: list[str] = []
    bullets: list[str] = []
    level: CardRiskLevel = "L0" if l0 else "L1"

    def elevate(target: CardRiskLevel, code: str, reason: str) -> None:
        nonlocal level
        flags.add(code)
        if reason not in reasons:
            reasons.append(reason)
        if RISK_ORDER[target] > RISK_ORDER[level]:
            level = target

    if holding:
        flags.add("HOLDING")
        bullets.append(f"⚠ 影响当前持仓（成本名义约 {notional:.1f} U）")
    if leg_imbalance:
        flags.add("LEG_IMBALANCE")
        bullets.append("⚠ 当前存在单腿失衡，请谨慎核对两腿持仓")

    # 1. 进入可开仓实盘态：无论通过开关切入，还是将 openPosition 从「不自动(Infinity)」改为有限阈值
    entering_live = ((not was_live) and will_live) or ((not was_live_switches) and will_live_switches)
    allow_enable_live_blocked = False
    if entering_live:
        elevate("L3", "ENTER_LIVE_OPEN", "本操作将使卡片进入「运行且允许自动开仓」实盘态")
        bullets.append("▶ 将允许自动新开仓")
        if not allow_enable_live:
            allow_enable_live_blocked = True
            flags.add("ENABLE_LIVE_BLOCKED")
            reasons.append("当前未开启 WEB_ASTRO_ALLOW_ENABLE_LIVE 子开关，禁止从网页开启实盘开仓")

    # 2. 开关专项评估
    if kind == "control" and toggle is not None and diff:
        if toggle.field == "status" and toggle.value is False and holding:
            elevate(
                "L3",
                "HOLDING_STOP_CARD",
                "卡片当前有持仓，关闭总开关会同时停止自动平仓；如仅需停止加仓请优先开启「禁止开仓」",
            )
            bullets.append("⏸ 将停止自动平仓（含持仓风险）")
        elif toggle.field == "disableClose" and toggle.value is True:
            if holding:
                elevate(
                    "L3",
                    "HOLDING_DISABLE_CLOSE",
                    "卡片当前有持仓，开启「禁止平仓」将阻止自动平仓；如仅需停止加仓请优先改用「禁止开仓」",
                )
            else:
                flags.add("DISABLE_CLOSE_EMPTY")
            bullets.append("⏸ 将停止自动平仓")
        elif toggle.field == "disableOpen" and toggle.value is True:
            flags.add("L0_BRAKE_DISABLE_OPEN")
            bullets.append("🛡 仅禁止新开仓，不影响既有持仓自动平仓")
        elif toggle.field == "status" and toggle.value is False and not holding:
            flags.add("L0_BRAKE_STOP_EMPTY")
            bullets.append("🛡 空仓卡片停用")

    # 3. 参数变更专项评估
    has_scale_or_loosen = False
    has_reduce_risk_only = bool(diff) and kind == "params"
    for item in diff:
        if item.direction != "tighten":
            has_reduce_risk_only = False
        if item.field in ("max_trade_usdt", "min_notional", "max_notional"):
            new_dec = decimal_number(item.raw_after)
            old_dec = decimal_number(item.raw_before)
            is_increase = old_dec is None or (new_dec is not None and new_dec > old_dec)
            if is_increase:
                has_scale_or_loosen = True
                if item.ratio_multiplier is not None and item.ratio_multiplier >= 3.0:
                    elevate("L3", "CAP_SCALE_3X", f"{item.label}放大达到 {item.ratio_multiplier:.2f}x（≥3x）")
                if new_dec is not None and float(new_dec) > large_cap_usdt:
                    elevate(
                        "L3",
                        "CAP_OVER_LARGE",
                        f"{item.label}新值 {item.after} U 超过大额警戒线 {large_cap_usdt:.0f} U",
                    )
        elif item.field == "leverage":
            new_dec = decimal_number(item.raw_after)
            old_dec = decimal_number(item.raw_before)
            if old_dec is None or (new_dec is not None and new_dec > old_dec):
                has_scale_or_loosen = True
                elevate("L3", "LEVERAGE_UP", f"杠杆上调至 {item.after}x，强平缓冲缩小")
        elif item.field == "open_condition_pct":
            if item.raw_after in ("Infinity", "-Infinity"):
                flags.add("SET_OPEN_INFINITY")
                bullets.append("🛡 开仓条件设为「不自动」")
            else:
                new_open = condition(updated, "openPosition")
                if item.direction == "loosen":
                    has_scale_or_loosen = True
                if new_open is not None and new_open < 0:
                    elevate("L3", "OPEN_COND_NEGATIVE", f"开仓条件为负值（{new_open:.2f}%），存在负价差直接吃单风险")
        elif item.field == "close_condition_pct":
            if item.raw_after in ("Infinity", "-Infinity"):
                has_scale_or_loosen = True
                flags.add("SET_CLOSE_INFINITY")
                bullets.append("⏸ 清仓条件设为「不自动」")
                if holding:
                    elevate("L3", "HOLDING_DISABLE_CLOSE", "有持仓时将清仓条件设为「不自动」会阻止自动平仓")
            elif item.direction == "loosen":
                has_scale_or_loosen = True

    if kind == "params" and diff:
        if holding:
            if has_reduce_risk_only:
                elevate("L1", "HOLDING_REDUCE_RISK", "有持仓卡降风险调参（收紧/缩额/降杠杆），需复核差异与 2 秒冷却")
            else:
                elevate("L3", "HOLDING_WIDEN_OR_SCALE", "有持仓卡涉及放宽/放大类参数变更，强制 L3 确认")
        elif will_live:
            if has_scale_or_loosen:
                elevate("L3", "RUNNING_LOOSEN_OR_SCALE", "运行可开仓态卡片放宽开仓条件或放大额度")
            else:
                elevate("L2", "RUNNING_TIGHTEN", "卡片处于运行可开仓态，收紧类参数修改需确认运行态")

    # 4. 低理论强平缓冲（<5%）叠加任何放大/放宽 → L3
    worst_liq = projected_card.risk.worst_liq_dist_pct
    if worst_liq is not None and worst_liq < 5.0 and (has_scale_or_loosen or entering_live):
        elevate(
            "L3",
            "LOW_LIQ_BUFFER_SCALE",
            f"当前理论强平缓冲仅 {worst_liq:.2f}%（<5%），禁止低门槛放大或开启新仓",
        )

    # 5. 立即成交预警：变更后处于可开仓态，且当前实开价差 >= 新开仓条件（梯度卡使用生效档位）
    immediate_warning: str | None = None
    step_after = resolve_step_conditions(updated, _max_single_leg_cost(updated))
    new_open_raw = updated.get("openPosition")
    new_open_pct = (
        step_after["open_pct"]
        if step_after["has_step_open"]
        else (None if is_infinity_raw(new_open_raw) else condition(updated, "openPosition"))
    )
    if (
        will_live
        and new_open_pct is not None
        and abs(new_open_pct) < 100
        and projected_card.open_spread_now is not None
        and projected_card.open_spread_now >= new_open_pct
    ):
        immediate_warning = (
            f"⚡ 立即成交预警：当前实开价差 {projected_card.open_spread_now:.2f}% "
            f"已 ≥ 目标开仓条件 {new_open_pct:.2f}%，提交后 Astro 可能立即下实盘单！"
        )
        elevate("L3", "IMMEDIATE_EXEC", immediate_warning)
        bullets.append("⚡ 满足立即开仓条件，可能即时成交")

    # 若 maxNotional > maxTradeUSDT 也写入只读标记但不升级风险
    cap_d = decimal_number(updated.get("maxTradeUSDT"))
    max_n_d = decimal_number(updated.get("maxNotional"))
    if cap_d is not None and max_n_d is not None and max_n_d > cap_d:
        flags.add("MAX_NOTIONAL_GT_CAP")

    is_control = kind == "control"
    cooldown = 0
    if not is_control:
        if level == "L3":
            cooldown = 5
        elif level == "L2":
            cooldown = 2
        elif level == "L1" and holding:
            cooldown = 2

    return RiskEvaluation(
        risk_level=level,
        risk_flag_codes=tuple(sorted(flags)),
        risk_reasons=tuple(reasons),
        summary_bullets=tuple(bullets),
        immediate_exec_warning=immediate_warning,
        cooldown_seconds=cooldown,
        requires_ack=(not is_control) and (level == "L2"),
        requires_card_name=(not is_control) and (level == "L3"),
        requires_immediate_exec_ack=(not is_control) and (immediate_warning is not None),
        allow_enable_live_blocked=allow_enable_live_blocked,
        is_l0_brake=l0,
    )


def compute_diff_hash(
    kind: str,
    toggle: WebAstroCardToggleInput | None,
    changes: WebAstroCardParamChangesInput | None,
    *,
    target_close_pct: float | None = None,
    slippage_buffer_pct: float | None = None,
) -> str:
    """对前端意图载荷做规范化哈希，绑定到 preview_token 防止预览与提交错位。"""
    parts = [f"kind={kind}"]
    if kind == "control" and toggle is not None:
        parts.append(f"toggle={toggle.field}:{'1' if toggle.value else '0'}")
    elif kind == "params":
        for key, value in sorted(_extract_changes_dict(changes).items()):
            parts.append(f"{key}={_canonical_num_token(value)}")
    elif kind == "safe_close":
        parts.append(f"target_close_pct={_canonical_num_token(target_close_pct)}")
        parts.append(f"slippage_buffer_pct={_canonical_num_token(slippage_buffer_pct)}")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:32]
