"""期权雷达二期 M3 纯函数评估引擎（无 I/O、128 位 Decimal、复用 M1/M2 公开计算入口）。"""

from __future__ import annotations

import json
import weakref
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime as dt_datetime
from datetime import timedelta, timezone
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation, localcontext
from functools import partial
from math import isfinite
from typing import Any, Literal

from app.models.options_arb import (
    CalendarArbCandidate,
    CalendarArbParams,
    CrossArbCandidate,
    CrossArbParams,
    ParityArbCandidate,
    ParityArbParams,
    PerpLegSummary,
)
from app.models.options_monitor import (
    MAX_EVENT_PAYLOAD_BYTES,
    AlertSeverity,
    ArbCalendarRuleParams,
    ArbCrossRuleParams,
    ArbParityRuleParams,
    ItmStatus,
    OptionsAlertRuleRecord,
    OptionsPositionRecord,
    OptionsPositionValuation,
    RegimeShiftRuleParams,
    RegimeTarget,
    SellCallRuleParams,
    SellPutRuleParams,
    decimal_to_str,
    validate_event_payload_json,
)
from app.models.options_put import ChainSnapshot, D, PutContract, Quote, ScanParams
from app.models.options_radar import CallContract, MarketRegimeResponse, SellCallScanParams
from app.services.options.analytics import build_scan
from app.services.options.arb_calendar import build_calendar_arb
from app.services.options.arb_cross import build_cross_exchange_arb
from app.services.options.arb_parity import build_parity_perp_arb
from app.services.options.common import resolve_fee_schedule
from app.services.options.providers.volatility import VolatilityBenchmarkSnapshot
from app.services.options.regime import build_market_regime
from app.services.options.sell_call import build_sell_call_scan

HOUR_MS = 3_600_000
DAY_MS = 86_400_000
MAX_CHAIN_AGE_MS = 30_000
MAX_FUTURE_SKEW_MS = 15_000
MAX_FUNDING_AGE_MS = 180_000
BENCHMARK_FUTURE_TOLERANCE_MS = 300_000
BENCHMARK_DAILY_MAX_LAG_MS = 2 * DAY_MS
INVERSE_USD_MAX_DEVIATION = D("0.05")
MAX_FEISHU_MESSAGE_LEN = 1800
_VALUATION_QUANT = D("0.000000000001")
_UTC8 = timezone(timedelta(hours=8))

# 以弱引用按对象 id 绑定未舍入精确 Decimal 盈亏率，对象回收即自动清理，零内存泄漏且不污染 Pydantic 序列化。
_EXACT_PNL_PCT_REGISTRY: dict[int, tuple[weakref.ref[OptionsPositionValuation], Decimal]] = {}


def _register_exact_pnl_pct(
    valuation: OptionsPositionValuation,
    exact_pnl_pct: Decimal | None,
) -> None:
    if exact_pnl_pct is None or not exact_pnl_pct.is_finite():
        return
    obj_id = id(valuation)

    def _cleanup(_ref: weakref.ref[OptionsPositionValuation], key: int = obj_id) -> None:
        _EXACT_PNL_PCT_REGISTRY.pop(key, None)

    _EXACT_PNL_PCT_REGISTRY[obj_id] = (weakref.ref(valuation, _cleanup), exact_pnl_pct)


def _lookup_exact_pnl_pct(valuation: OptionsPositionValuation) -> Decimal | None:
    entry = _EXACT_PNL_PCT_REGISTRY.get(id(valuation))
    if entry is None:
        return None
    ref, exact_val = entry
    if ref() is valuation and exact_val.is_finite():
        return exact_val
    return None

_REGIME_LABELS: dict[RegimeTarget, str] = {
    "extreme_cheap": "极低波动率（极偏便宜）",
    "cheap": "偏低波动率（偏便宜）",
    "normal": "中性波动率（观望）",
    "rich": "偏高波动率（偏贵）",
    "extreme_rich": "极高波动率（极偏贵）",
}

_ITM_STATUS_LABELS: dict[ItmStatus, str] = {
    "itm": "已穿破实值",
    "at_strike": "触及行权价",
    "near_strike": "临近行权价",
    "otm": "虚值安全区间",
    "unknown": "未知",
}

ChainInput = tuple[ChainSnapshot, bool] | ChainSnapshot
BenchmarkInput = tuple[VolatilityBenchmarkSnapshot, bool] | VolatilityBenchmarkSnapshot
PerpInput = (
    tuple[PerpLegSummary, bool, tuple[str, ...]]
    | tuple[PerpLegSummary, bool]
    | PerpLegSummary
)


@dataclass(slots=True)
class FetchRequirements:
    """后台监控本轮最小上游依赖集合。"""

    chains: set[tuple[str, str]] = field(default_factory=set)
    benchmarks: set[str] = field(default_factory=set)
    perps: set[tuple[str, str]] = field(default_factory=set)

    @property
    def is_empty(self) -> bool:
        return not (self.chains or self.benchmarks or self.perps)


@dataclass(slots=True, frozen=True)
class RuleEvalOutcome:
    """单条监控规则纯函数评估结果。"""

    matched: bool
    obs_key: str
    severity: AlertSeverity
    trigger_kind: str
    symbol: str
    title: str
    message_text: str
    digest: str
    payload: dict[str, Any]
    skip_reason: str | None = None
    source_timestamps_ms: tuple[int, ...] = ()
    funding_as_of_ms: int | None = None
    message_renderer: Callable[[int], str] | None = field(default=None, repr=False, compare=False)

    def render_message(self, now_ms: int) -> str:
        """返回最终飞书正文；若评估期采用延迟渲染，则仅在入选发送预算时按需生成。"""
        if self.message_text:
            return self.message_text
        if self.message_renderer is not None:
            return self.message_renderer(now_ms)
        return self.title


@dataclass(slots=True, frozen=True)
class PositionTriggerOutcome:
    """单笔持仓单个行情类风控触发结果。"""

    trigger_kind: str
    severity: AlertSeverity
    obs_key: str
    title: str
    message_text: str
    digest: str
    payload: dict[str, Any]
    message_renderer: Callable[[int], str] | None = field(default=None, repr=False, compare=False)

    def render_message(self, now_ms: int) -> str:
        """返回最终飞书正文；若评估期采用延迟渲染，则仅在入选发送预算时按需生成。"""
        if self.message_text:
            return self.message_text
        if self.message_renderer is not None:
            return self.message_renderer(now_ms)
        return self.title


@dataclass(slots=True, frozen=True)
class PositionExpiryAction:
    """纯本地时钟规划的持仓到期终态或里程碑提醒动作。"""

    kind: Literal["expired", "dte_milestone"]
    milestone_hours: int | None
    notify: bool
    severity: AlertSeverity
    trigger_kind: str
    title: str
    message_text: str
    payload: dict[str, Any]
    message_renderer: Callable[[int], str] | None = field(default=None, repr=False, compare=False)

    def render_message(self, now_ms: int) -> str:
        """返回最终飞书正文；若规划期采用延迟渲染，则仅在入选发送预算时按需生成。"""
        if self.message_text:
            return self.message_text
        if self.message_renderer is not None:
            return self.message_renderer(now_ms)
        return self.title


def _positive(value: Decimal | None) -> Decimal | None:
    return (
        value
        if isinstance(value, Decimal) and value.is_finite() and value > 0
        else None
    )


def _non_negative(value: Decimal | None) -> Decimal | None:
    return (
        value
        if isinstance(value, Decimal) and value.is_finite() and value >= 0
        else None
    )


def _safe_float(value: Decimal | float | None) -> float | None:
    """将 Decimal 或 float 安全转换为有限 float，溢出或非有限时返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (OverflowError, ValueError, ArithmeticError, InvalidOperation):
        return None
    return num if isfinite(num) else None


def _clean_decimal(value: Decimal | None) -> Decimal | None:
    """收敛小数位至 12 位，满足 DecimalStr 序列化位数上限且避免 -0 与溢出异常。"""
    if value is None or not isinstance(value, Decimal) or not value.is_finite():
        return None
    try:
        q = value.quantize(_VALUATION_QUANT, rounding=ROUND_HALF_EVEN)
        cleaned = D(0) if q == 0 else q
        # 复核满足 DecimalStr 整数/总位数上限，避免超大有限数在序列化或落库时抛错。
        decimal_to_str(cleaned)
    except (InvalidOperation, ArithmeticError, ValueError):
        return None
    return cleaned


def _fmt_dec(value: Decimal | None, digits: int = 2) -> str:
    if value is None or not isinstance(value, Decimal) or not value.is_finite():
        return "-"
    try:
        q = D(10) ** (-digits)
        rounded = value.quantize(q, rounding=ROUND_HALF_EVEN)
        if rounded == 0:
            rounded = D(0)
        return f"{rounded:,.{digits}f}"
    except (InvalidOperation, ArithmeticError, ValueError):
        return "-"


def _fmt_dec_plain(value: Decimal | None, digits: int = 4) -> str:
    if value is None or not isinstance(value, Decimal) or not value.is_finite():
        return "-"
    try:
        q = D(10) ** (-digits)
        rounded = value.quantize(q, rounding=ROUND_HALF_EVEN)
        if rounded == 0:
            rounded = D(0)
        text = format(rounded, "f")
    except (InvalidOperation, ArithmeticError, ValueError):
        return "-"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def parse_obs_timestamps(obs_key: str) -> dict[str, int]:
    """解析单源或多源观察指纹中的时间戳映射（兼容 `src:ts` 与 `src=ts` 格式）。"""
    if not obs_key:
        return {}
    parsed: dict[str, int] = {}
    for raw_part in obs_key.split("|"):
        part = raw_part.strip()
        if not part:
            continue
        src, sep, tail = part.rpartition(":")
        if sep and src and tail.isdigit():
            parsed[src] = int(tail)
            continue
        src_eq, sep_eq, tail_eq = part.rpartition("=")
        if sep_eq and src_eq and tail_eq.isdigit():
            parsed[src_eq] = int(tail_eq)
    return parsed


def format_obs_watermarks(watermarks: Mapping[str, int]) -> str:
    """将各源高水位时间戳稳定序列化为观察指纹串。"""
    if not watermarks:
        return ""
    return "|".join(f"{src}:{watermarks[src]}" for src in sorted(watermarks))


def advance_obs_watermark(
    prev_watermarks: Mapping[str, int],
    new_obs_key: str,
) -> tuple[bool, dict[str, int]]:
    """校验多源观察指纹单调推进：至少一源严格前进且所有同源未回退时才允许递增。"""
    new_ts = parse_obs_timestamps(new_obs_key)
    prev_copy = dict(prev_watermarks)
    if not new_ts:
        return bool(new_obs_key), prev_copy
    if not prev_copy:
        return True, dict(new_ts)

    # 任意同源时间戳回退即拒绝递增，杜绝缓存 A->B->A 伪造连续命中。
    for src, ts in new_ts.items():
        prev_ts = prev_copy.get(src)
        if prev_ts is not None and ts < prev_ts:
            return False, prev_copy

    common_keys = [src for src in new_ts if src in prev_copy]
    if common_keys:
        advanced = any(new_ts[src] > prev_copy[src] for src in common_keys)
    else:
        advanced = True

    if not advanced:
        return False, prev_copy

    merged = dict(prev_copy)
    for src, ts in new_ts.items():
        merged[src] = max(merged.get(src, 0), ts)
    return True, merged


def _fmt_float(value: float | None, digits: int = 2, *, signed: bool = False) -> str:
    if value is None or not isfinite(value):
        return "-"
    fmt = f"+.{digits}f" if signed else f".{digits}f"
    return format(value, fmt)


def _format_utc8_time(ts_ms: int) -> str:
    dt = dt_datetime.fromtimestamp(ts_ms / 1000, tz=_UTC8)
    return dt.strftime("%Y-%m-%d %H:%M UTC+8")


def _truncate_message(text: str, limit: int = MAX_FEISHU_MESSAGE_LEN) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    suffix = "\n…（内容过长已截断）"
    return cleaned[: max(1, limit - len(suffix))].rstrip() + suffix


def _settlement_footnote(exchange: str, settlement_type: str | None = None) -> str:
    ex = exchange.strip().lower()
    if settlement_type == "inverse" or ex == "okx":
        return (
            "结算口径：OKX 币本位反向结算（原币赔付呈非线性，USD 金额按当前指数折算）；"
            "按一档最优价估算、整仓深度未知、未含平仓/交割费，不构成无风险收益。"
        )
    if settlement_type == "linear" or ex == "binance":
        return (
            "结算口径：Binance USDT 正向现金交割（到期日 15:30-16:00 UTC+8 指数 TWAP）；"
            "按一档最优价估算、整仓深度未知、未含平仓/交割费，不构成无风险收益。"
        )
    return (
        "结算口径：Binance USDT 正向 15:30-16:00 UTC+8 TWAP 现金交割 vs OKX 币本位反向非线性赔付；"
        "按公开盘口一档最优价估算、深度未知、未含平仓/交割费，不构成无风险收益。"
    )


def _sanitize_payload_value(value: Any, *, depth: int = 1) -> Any:
    if depth > 4:
        return None
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, Decimal):
        cleaned = _clean_decimal(value)
        return decimal_to_str(cleaned) if cleaned is not None else None
    if isinstance(value, float):
        return round(value, 6) if isfinite(value) else None
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                continue
            sanitized = _sanitize_payload_value(v, depth=depth + 1)
            if sanitized is not None:
                result[k] = sanitized
        return result
    if isinstance(value, (list, tuple)):
        return [
            item
            for item in (_sanitize_payload_value(v, depth=depth + 1) for v in value)
            if item is not None
        ]
    return str(value)


def encode_event_payload(payload: Mapping[str, Any]) -> str:
    """将事件上下文负载规范化并校验为受限字节与深度的合法 JSON 字符串。"""
    sanitized = _sanitize_payload_value(dict(payload), depth=1)
    if not isinstance(sanitized, dict):
        sanitized = {}
    raw = json.dumps(
        sanitized,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    if len(raw.encode("utf-8")) > MAX_EVENT_PAYLOAD_BYTES:
        fallback = {"truncated": True}
        raw = json.dumps(fallback, separators=(",", ":"))
    return validate_event_payload_json(raw)


def _unpack_chain(entry: ChainInput | None) -> tuple[ChainSnapshot | None, bool]:
    if entry is None:
        return None, False
    if isinstance(entry, tuple):
        return entry[0], bool(entry[1])
    return entry, False


def _unpack_benchmark(
    entry: BenchmarkInput | None,
) -> tuple[VolatilityBenchmarkSnapshot | None, bool]:
    if entry is None:
        return None, False
    if isinstance(entry, tuple):
        return entry[0], bool(entry[1])
    return entry, False


def _unpack_perp(
    entry: PerpInput | None,
) -> tuple[PerpLegSummary | None, bool, tuple[str, ...]]:
    if entry is None:
        return None, False, ()
    if isinstance(entry, tuple):
        if len(entry) >= 3:
            return entry[0], bool(entry[1]), tuple(entry[2])
        return entry[0], bool(entry[1]), ()
    return entry, False, ()


def _check_chain_freshness(
    chain: ChainSnapshot | None,
    *,
    chain_stale: bool,
    expected_exchange: str,
    expected_underlying: str,
    now_ms: int,
    max_future_skew_ms: int = 0,
) -> str | None:
    """校验单所期权链存在性、身份匹配、指数有效性与 30 秒新鲜度；通过返回 None。"""
    if chain is None:
        return f"缺少 {expected_exchange.upper()} {expected_underlying} 期权链快照"
    if (
        chain.exchange.strip().lower() != expected_exchange.lower()
        or chain.underlying.strip().upper() != expected_underlying.upper()
    ):
        return "期权链快照与规则交易所/标的不一致"
    if _positive(chain.index_price) is None:
        return "期权链现货指数价无效"
    if chain_stale:
        return "期权链快照来自陈旧降级缓存"
    if chain.as_of_ms <= 0:
        return "期权链快照时间戳无效"
    age_ms = now_ms - chain.as_of_ms
    if age_ms > MAX_CHAIN_AGE_MS:
        return f"期权链快照已滞后 {age_ms / 1000:.1f} 秒（上限 30 秒）"
    if age_ms < -max_future_skew_ms:
        return f"期权链快照时间戳超前当前时间 {-age_ms / 1000:.1f} 秒"
    return None


def _skip_rule(rule: OptionsAlertRuleRecord, reason: str) -> RuleEvalOutcome:
    return RuleEvalOutcome(
        matched=False,
        obs_key="",
        severity="info",
        trigger_kind=rule.rule_type,
        symbol="",
        title="",
        message_text="",
        digest="",
        payload={},
        skip_reason=reason,
    )


def _unmatched_rule(
    rule: OptionsAlertRuleRecord,
    *,
    obs_key: str,
    digest: str = "",
) -> RuleEvalOutcome:
    return RuleEvalOutcome(
        matched=False,
        obs_key=obs_key,
        severity="info",
        trigger_kind=rule.rule_type,
        symbol="",
        title="",
        message_text="",
        digest=digest,
        payload={},
        skip_reason=None,
    )


def position_requires_market_data(pos: OptionsPositionRecord) -> bool:
    """判断单笔持仓在后台监控中是否需要拉取期权链（纯到期或未核验合约零外呼）。"""
    if pos.status != "open" or not pos.alerts_enabled or pos.alerts_config_corrupted:
        return False
    if not pos.contract_verified:
        return False
    return any(
        val is not None
        for val in (
            pos.take_profit_pct,
            pos.stop_loss_pct,
            pos.itm_alert_buffer_pct,
            pos.max_abs_delta_alert,
        )
    )


def plan_fetch_requirements(
    rules: Sequence[OptionsAlertRuleRecord],
    open_positions: Sequence[OptionsPositionRecord],
) -> FetchRequirements:
    """根据启用规则与需盯市活跃持仓规划本轮最小上游拉取并集。"""
    reqs = FetchRequirements()
    for rule in rules:
        if not rule.enabled:
            continue
        und = rule.underlying.strip().upper()
        ex = rule.exchange.strip().lower()
        if rule.rule_type == "regime_shift":
            reqs.benchmarks.add(und)
            reqs.chains.add(("binance", und))
            reqs.chains.add(("okx", und))
        elif rule.rule_type == "arb_cross":
            reqs.chains.add(("binance", und))
            reqs.chains.add(("okx", und))
        elif rule.rule_type == "arb_parity":
            reqs.chains.add((ex, und))
            reqs.perps.add((ex, und))
        elif rule.rule_type in ("sell_put", "sell_call", "arb_calendar"):
            reqs.chains.add((ex, und))

    for pos in open_positions:
        if position_requires_market_data(pos):
            reqs.chains.add((pos.exchange.strip().lower(), pos.underlying.strip().upper()))

    return reqs


def _classify_regime_bucket(resp: MarketRegimeResponse) -> RegimeTarget:
    """将市场状态摘要映射为 5 档规则目标，并严格尊重防误导门禁。"""
    regime = resp.regime
    # 高优先级防误导门禁：暴跌/倒挂/退化导致方向偏向暂停时，强制归为中性档位。
    if regime.strategy_bias == "neutral":
        return "normal"

    ivr = resp.deribit.iv_rank_1y
    ivp = resp.deribit.iv_percentile_1y
    ratio = regime.iv_rv_ratio_30d

    if regime.status == "rich_sell":
        if (
            (ivr is not None and ivr >= 80.0)
            or (ivp is not None and ivp >= 85.0)
            or (ratio is not None and ratio >= 1.35)
        ):
            return "extreme_rich"
        return "rich"
    if regime.status == "favorable_sell":
        return "rich"
    if regime.status == "favorable_buy":
        if (
            (ivr is not None and ivr <= 20.0)
            or (ivp is not None and ivp <= 15.0)
            or (ratio is not None and ratio <= 0.75)
        ):
            return "extreme_cheap"
        return "cheap"
    return "normal"


def _render_regime_shift_message(
    now_ms: int,
    *,
    title: str,
    rule_name: str,
    bucket_label: str,
    bias_text: str,
    headline: str,
    iv_30d_anchor: float,
    rv_30d: float,
    iv_rv_ratio_30d: float | None,
    ivr: float | None,
    ivp: float | None,
    regime_alerts: tuple[str, ...],
) -> str:
    lines = [
        f"{title}",
        f"规则：{rule_name}",
        f"时间：{_format_utc8_time(now_ms)}",
        f"当前档位：{bucket_label} | 方向口径：{bias_text}",
        f"结论摘要：{headline}",
        (
            f"30D IV 主锚：{_fmt_float(iv_30d_anchor * 100.0)}% | "
            f"30D RV：{_fmt_float(rv_30d * 100.0)}% | "
            f"IV/RV：{_fmt_float(iv_rv_ratio_30d)}x"
        ),
        (
            f"Deribit 52W IVR：{_fmt_float(ivr, 1)} | "
            f"52W IVP：{_fmt_float(ivp, 1)}%"
        ),
    ]
    if regime_alerts:
        lines.append(f"风控门禁提示：{', '.join(regime_alerts)}（已暂停方向偏好建议）")
    lines.append("说明：市场状态档位基于公开行情规则判定，仅供参考，不构成投资建议。")
    return _truncate_message("\n".join(lines))


def _render_sell_put_message(
    now_ms: int,
    *,
    title: str,
    rule_name: str,
    hits_count: int,
    index_price: Decimal,
    symbol: str,
    strike: Decimal,
    dte_days: float,
    expiry_date: str,
    bid: Decimal | None,
    net_apr_pct: Decimal | None,
    net_breakeven: Decimal | None,
    abs_delta: float | None,
    spread_pct: Decimal | None,
    sell_qty: Decimal | None,
    ex: str,
    settlement_type: str,
) -> str:
    lines = [
        title,
        f"规则：{rule_name} | 命中候选：{hits_count} 个",
        f"时间：{_format_utc8_time(now_ms)} | 现货指数：${_fmt_dec(index_price)}",
        (
            f"合约：{symbol} | 行权价：${_fmt_dec(strike)} | "
            f"剩余：{_fmt_float(dte_days, 1)} 天（{expiry_date}）"
        ),
        (
            f"一档买价：${_fmt_dec(bid)} | 净年化：{_fmt_dec(net_apr_pct)}% | "
            f"净盈亏平衡：${_fmt_dec(net_breakeven)}"
        ),
        (
            f"|Delta|：{_fmt_float(abs_delta, 3)} | 点差：{_fmt_dec(spread_pct)}% | "
            f"建议卖张：{decimal_to_str(_clean_decimal(sell_qty) or D(0))}"
        ),
        _settlement_footnote(ex, settlement_type),
    ]
    return _truncate_message("\n".join(lines))


def _render_sell_call_message(
    now_ms: int,
    *,
    title: str,
    rule_name: str,
    hits_count: int,
    index_price: Decimal,
    symbol: str,
    strike: Decimal,
    dte_days: float,
    expiry_date: str,
    bid: Decimal | None,
    static_net_apr_pct: Decimal | None,
    effective_sell_price: Decimal | None,
    abs_delta: float | None,
    spread_pct: Decimal | None,
    upside_room_pct: Decimal | None,
    ex: str,
    settlement_type: str,
) -> str:
    lines = [
        title,
        f"规则：{rule_name} | 命中候选：{hits_count} 个",
        f"时间：{_format_utc8_time(now_ms)} | 现货指数：${_fmt_dec(index_price)}",
        (
            f"合约：{symbol} | 行权价：${_fmt_dec(strike)} | "
            f"剩余：{_fmt_float(dte_days, 1)} 天（{expiry_date}）"
        ),
        (
            f"一档买价：${_fmt_dec(bid)} | 静态净年化：{_fmt_dec(static_net_apr_pct)}% | "
            f"有效卖价：${_fmt_dec(effective_sell_price)}"
        ),
        (
            f"|Delta|：{_fmt_float(abs_delta, 3)} | 点差：{_fmt_dec(spread_pct)}% | "
            f"上行空间：{_fmt_dec(upside_room_pct)}%"
        ),
        _settlement_footnote(ex, settlement_type),
    ]
    return _truncate_message("\n".join(lines))


def _render_arb_cross_message(
    now_ms: int,
    *,
    title: str,
    rule_name: str,
    hits_count: int,
    dir_label: str,
    sell_exchange: str,
    sell_symbol: str,
    sell_bid_usd: Decimal,
    buy_exchange: str,
    buy_symbol: str,
    buy_ask_usd: Decimal,
    gross_spread_usd: Decimal,
    net_open_edge_usd: Decimal,
    spot_hedged_edge_usd: Decimal,
    okx_signed_coin_flow: Decimal,
    und: str,
    est_ref_apr_pct: Decimal | None,
) -> str:
    lines = [
        title,
        f"规则：{rule_name} | 命中候选：{hits_count} 个",
        f"时间：{_format_utc8_time(now_ms)} | 方向：{dir_label}",
        (
            f"卖腿：{sell_exchange.upper()} {sell_symbol}（Bid ${_fmt_dec(sell_bid_usd)}）\n"
            f"买腿：{buy_exchange.upper()} {buy_symbol}（Ask ${_fmt_dec(buy_ask_usd)}）"
        ),
        (
            f"毛价差：${_fmt_dec(gross_spread_usd)} | "
            f"扣开仓费：${_fmt_dec(net_open_edge_usd)} | "
            f"锁汇净边际：${_fmt_dec(spot_hedged_edge_usd)}/币"
        ),
        (
            f"OKX 币本位现金流：{_fmt_dec_plain(okx_signed_coin_flow, 5)} {und}/币 | "
            f"参考年化：{_fmt_dec(est_ref_apr_pct)}%"
        ),
        "风控提示：跨所保证金不可互抵，需防范结算指数差异与临近行权针风险，非自动下单。",
        _settlement_footnote("both"),
    ]
    return _truncate_message("\n".join(lines))


def _render_arb_parity_message(
    now_ms: int,
    *,
    title: str,
    rule_name: str,
    hits_count: int,
    expiry_date: str,
    dte_days: float,
    call_symbol: str,
    put_symbol: str,
    strike: Decimal,
    basis_net_apr_pct: Decimal,
    combined_ref_apr_pct: float | None,
    perp_price_used: Decimal,
    hedge_perp_qty_per_coin: Decimal,
    und: str,
    ex: str,
    settlement_type: str,
) -> str:
    combined_text = (
        f"{_fmt_float(combined_ref_apr_pct)}%"
        if combined_ref_apr_pct is not None
        else "资金费暂缺（未折算）"
    )
    lines = [
        title,
        f"规则：{rule_name} | 命中候选：{hits_count} 个",
        f"时间：{_format_utc8_time(now_ms)} | 到期：{expiry_date}（{_fmt_float(dte_days, 1)} 天）",
        f"组合：Call {call_symbol} / Put {put_symbol} | 行权价：${_fmt_dec(strike)}",
        (
            f"基差净年化：{_fmt_dec(basis_net_apr_pct)}% | "
            f"含资金费合并参考年化：{combined_text}"
        ),
        (
            f"永续参考价：${_fmt_dec(perp_price_used)} | "
            f"每币配对永续：{_fmt_dec_plain(hedge_perp_qty_per_coin, 4)} {und}"
        ),
        "风控提示：资金费率为当前单期外推且后续浮动不锁定，未含实值到期行权费与退出滑点。",
        _settlement_footnote(ex, settlement_type),
    ]
    return _truncate_message("\n".join(lines))


def _render_arb_calendar_message(
    now_ms: int,
    *,
    title: str,
    rule_name: str,
    hits_count: int,
    strike: Decimal,
    side: str,
    near_symbol: str,
    near_expiry_date: str,
    far_symbol: str,
    far_expiry_date: str,
    iv_pts: float | None,
    entry_credit: bool,
    net_debit_per_contract_usd: Decimal,
    scenario_base_usd: Decimal | None,
    scenario_dn5_usd: Decimal | None,
    scenario_dn10_usd: Decimal | None,
    ex: str,
    settlement_type: str,
) -> str:
    credit_label = "开仓净收款" if entry_credit else "开仓净支出"
    lines = [
        title,
        f"规则：{rule_name} | 命中候选：{hits_count} 个",
        f"时间：{_format_utc8_time(now_ms)} | 行权价：${_fmt_dec(strike)}（{side}）",
        f"卖近月：{near_symbol}（{near_expiry_date}）\n买远月：{far_symbol}（{far_expiry_date}）",
        (
            f"近-远 IV 差：{_fmt_float(iv_pts, 2)} 个百分点 | "
            f"{credit_label}：${_fmt_dec(abs(net_debit_per_contract_usd))}/张"
        ),
        (
            f"T1 情景估值@K（远月 IV 不变 / -5pp / -10pp）："
            f"${_fmt_dec(scenario_base_usd)} / "
            f"${_fmt_dec(scenario_dn5_usd)} / "
            f"${_fmt_dec(scenario_dn10_usd)}"
        ),
        (
            "Vol Crush 风险提示：日历价差属于波动率结构交易，并非锁利策略；"
            "事件落地后远月 IV 可能同步剧烈回落（Vol Crush），且标的偏离行权价亦会导致亏损。"
        ),
        _settlement_footnote(ex, settlement_type),
    ]
    return _truncate_message("\n".join(lines))


def _evaluate_regime_shift(
    rule: OptionsAlertRuleRecord,
    params: RegimeShiftRuleParams,
    *,
    chains: Mapping[tuple[str, str], ChainInput],
    benchmarks: Mapping[str, BenchmarkInput],
    now_ms: int,
    last_digest: str,
    render_message: bool = True,
) -> RuleEvalOutcome:
    und = rule.underlying.upper()
    benchmark, bench_stale = _unpack_benchmark(benchmarks.get(und))
    bn_chain, bn_stale = _unpack_chain(chains.get(("binance", und)))
    okx_chain, okx_stale = _unpack_chain(chains.get(("okx", und)))

    if benchmark is None:
        return _skip_rule(rule, "缺少波动率基准快照")
    if bench_stale:
        return _skip_rule(rule, "波动率基准快照已陈旧")
    if benchmark.underlying.strip().upper() != und:
        return _skip_rule(rule, "波动率基准快照与规则标的不一致")
    if benchmark.as_of_ms <= 0 or benchmark.as_of_ms > now_ms + BENCHMARK_FUTURE_TOLERANCE_MS:
        return _skip_rule(rule, "波动率基准快照时间戳无效或异常超前")

    if bn_chain is not None:
        bn_err = _check_chain_freshness(
            bn_chain,
            chain_stale=bn_stale,
            expected_exchange="binance",
            expected_underlying=und,
            now_ms=now_ms,
        )
        if bn_err is not None:
            return _skip_rule(rule, f"Binance 期权链不可用：{bn_err}")
    if okx_chain is not None:
        okx_err = _check_chain_freshness(
            okx_chain,
            chain_stale=okx_stale,
            expected_exchange="okx",
            expected_underlying=und,
            now_ms=now_ms,
        )
        if okx_err is not None:
            return _skip_rule(rule, f"OKX 期权链不可用：{okx_err}")
    if bn_chain is None and okx_chain is None:
        return _skip_rule(rule, "Binance 与 OKX 期权链均不可用")

    resp = build_market_regime(
        underlying=und,
        now_ms=now_ms,
        benchmark=benchmark,
        binance_chain=bn_chain,
        okx_chain=okx_chain,
        stale=False,
    )

    # 严格核验核心指标有限性与各自来源新鲜度，显式 degraded_data 一律阻断触发（含仅配 IVR 规则）。
    iv_anchor = resp.regime.iv_30d_anchor
    rv_30d = resp.regime.rv_30d
    if (
        iv_anchor is None
        or not isfinite(iv_anchor)
        or iv_anchor <= 0
        or rv_30d is None
        or not isfinite(rv_30d)
        or rv_30d <= 0
    ):
        return _skip_rule(rule, "波动率核心指标（30D IV/RV）不足或非有限")
    if resp.regime.iv_rv_ratio_30d is not None and not isfinite(resp.regime.iv_rv_ratio_30d):
        return _skip_rule(rule, "波动率 IV/RV 比值非有限")

    rv_ts = resp.realized_vol.last_close_ms
    if rv_ts is None or rv_ts <= 0 or rv_ts > now_ms or (now_ms - rv_ts) > BENCHMARK_DAILY_MAX_LAG_MS:
        return _skip_rule(rule, "实现波动率来源时间戳缺失或已过期")

    dvol_ts = resp.deribit.dvol_as_of_ms
    dvol_now = resp.deribit.dvol_now
    ivr = resp.deribit.iv_rank_1y
    needs_ivr = params.min_ivr_pct is not None or params.max_ivr_pct is not None
    needs_dvol = needs_ivr or resp.regime.iv_30d_source == "deribit_dvol"
    if needs_dvol and (
        dvol_now is None
        or not isfinite(dvol_now)
        or dvol_now <= 0
        or dvol_ts is None
        or dvol_ts <= 0
        or dvol_ts > now_ms + BENCHMARK_FUTURE_TOLERANCE_MS
        or (now_ms - dvol_ts) > BENCHMARK_DAILY_MAX_LAG_MS
    ):
        return _skip_rule(rule, "Deribit DVOL 指标缺失、非有限或来源时间戳过期")
    if needs_ivr and (ivr is None or not isfinite(ivr)):
        return _skip_rule(rule, "Deribit 52W IVR 指标缺失或非有限")

    if "degraded_data" in resp.regime.regime_alerts:
        return _skip_rule(rule, "波动率基准处于退化状态，暂缓规则触发")

    obs_parts: list[str] = []
    if dvol_ts is not None and dvol_ts > 0:
        obs_parts.append(f"dvol:{dvol_ts}")
    obs_parts.append(f"rv:{rv_ts}")
    live_source_ts: list[int] = []
    if bn_chain is not None:
        obs_parts.append(f"bn:{bn_chain.as_of_ms}")
        live_source_ts.append(bn_chain.as_of_ms)
    if okx_chain is not None:
        obs_parts.append(f"okx:{okx_chain.as_of_ms}")
        live_source_ts.append(okx_chain.as_of_ms)
    obs_key = "|".join(obs_parts)

    gate_paused = resp.regime.strategy_bias == "neutral" and bool(resp.regime.regime_alerts)
    bucket = _classify_regime_bucket(resp)

    ivr_matched = True
    if params.min_ivr_pct is not None:
        ivr_matched = ivr is not None and isfinite(ivr) and ivr >= params.min_ivr_pct
    if ivr_matched and params.max_ivr_pct is not None:
        ivr_matched = ivr is not None and isfinite(ivr) and ivr <= params.max_ivr_pct

    # 复合摘要显式纳入 ivr_ok 状态，避免同档位内 IVR 从未达标转为达标被旧摘要压制。
    digest = f"{bucket}|{resp.regime.status}|{resp.regime.strategy_bias}|ivr_ok={int(ivr_matched)}"

    # 仅在全部已配置门槛均满足时命中；若防误导门禁暂停方向偏向，绝不匹配偏买/偏卖目标档位。
    matched = True
    if params.target_regimes:
        if gate_paused and bucket == "normal":
            matched = "normal" in params.target_regimes
        else:
            matched = bucket in params.target_regimes
    if matched:
        matched = ivr_matched
    if matched and params.trigger_on_change_only and last_digest and digest == last_digest:
        matched = False

    if not matched:
        return _unmatched_rule(rule, obs_key=obs_key, digest=digest)

    severity: AlertSeverity = (
        "warn" if (bucket in ("extreme_rich", "extreme_cheap") or gate_paused) else "info"
    )
    bucket_label = _REGIME_LABELS[bucket]
    bias_text = (
        "中性观望（防误导门禁生效，暂缓方向偏向）"
        if gate_paused
        else {"sell": "偏向卖方环境", "buy": "偏向买方环境", "neutral": "中性观望"}[
            resp.regime.strategy_bias
        ]
    )
    title = f"【期权雷达·波动率档位】{und} {bucket_label}"
    renderer = partial(
        _render_regime_shift_message,
        title=title,
        rule_name=rule.name,
        bucket_label=bucket_label,
        bias_text=bias_text,
        headline=resp.regime.headline,
        iv_30d_anchor=iv_anchor,
        rv_30d=rv_30d,
        iv_rv_ratio_30d=resp.regime.iv_rv_ratio_30d,
        ivr=ivr,
        ivp=resp.deribit.iv_percentile_1y,
        regime_alerts=tuple(resp.regime.regime_alerts),
    )

    return RuleEvalOutcome(
        matched=True,
        obs_key=obs_key,
        severity=severity,
        trigger_kind="regime_shift",
        symbol=und,
        title=title[:200],
        message_text=renderer(now_ms) if render_message else "",
        digest=digest,
        payload={
            "rule_type": "regime_shift",
            "underlying": und,
            "bucket": bucket,
            "status": resp.regime.status,
            "strategy_bias": resp.regime.strategy_bias,
            "regime_alerts": list(resp.regime.regime_alerts),
            "ivr_1y": ivr,
            "ivp_1y": resp.deribit.iv_percentile_1y,
            "iv_30d_anchor": iv_anchor,
            "rv_30d": rv_30d,
        },
        source_timestamps_ms=tuple(live_source_ts),
        message_renderer=renderer,
    )


def _evaluate_sell_put(
    rule: OptionsAlertRuleRecord,
    params: SellPutRuleParams,
    *,
    chains: Mapping[tuple[str, str], ChainInput],
    now_ms: int,
    render_message: bool = True,
) -> RuleEvalOutcome:
    ex = rule.exchange.lower()
    und = rule.underlying.upper()
    chain, chain_stale = _unpack_chain(chains.get((ex, und)))
    fresh_err = _check_chain_freshness(
        chain,
        chain_stale=chain_stale,
        expected_exchange=ex,
        expected_underlying=und,
        now_ms=now_ms,
    )
    if fresh_err is not None or chain is None:
        return _skip_rule(rule, fresh_err or "期权链快照不可用")

    fee_rate, fee_cap = resolve_fee_schedule(ex)
    scan_params = ScanParams(
        exchange=ex,
        underlying=und,
        price_basis="bid",
        target_buy_price=params.target_buy_price,
        capital_usdt=params.capital_usdt,
        min_dte_days=params.min_dte_days,
        max_dte_days=params.max_dte_days,
        max_spread_pct=params.max_spread_pct,
        min_premium_usdt=D(0),
        min_abs_delta=params.min_abs_delta,
        max_abs_delta=params.max_abs_delta,
        otm_only=params.otm_only,
        fee_rate=fee_rate,
        fee_cap_ratio=fee_cap,
        pyramid_enabled=False,
    )
    resp = build_scan(chain, scan_params, now_ms=now_ms, stale=False)
    obs_key = f"{ex}:{und}:{chain.as_of_ms}"

    hits: list[PutContract] = [
        c
        for c in resp.contracts
        if c.meets_filter
        and c.net_apr_pct is not None
        and c.net_apr_pct >= params.min_net_apr_pct
    ]
    if not hits:
        return _unmatched_rule(rule, obs_key=obs_key)

    best = max(
        hits,
        key=lambda c: (c.score, c.net_apr_pct or D(0), -c.expiry_ms, c.strike),
    )
    settlement_type = "inverse" if ex == "okx" else "linear"
    title = f"【期权雷达·卖 Put】{ex.upper()} {best.symbol} 净年化 {_fmt_dec(best.net_apr_pct)}%"
    renderer = partial(
        _render_sell_put_message,
        title=title,
        rule_name=rule.name,
        hits_count=len(hits),
        index_price=chain.index_price,
        symbol=best.symbol,
        strike=best.strike,
        dte_days=best.dte_days,
        expiry_date=best.expiry_date,
        bid=best.bid,
        net_apr_pct=best.net_apr_pct,
        net_breakeven=best.net_breakeven,
        abs_delta=best.abs_delta,
        spread_pct=best.spread_pct,
        sell_qty=best.sell_qty,
        ex=ex,
        settlement_type=settlement_type,
    )
    digest = f"{best.symbol}|{best.expiry_ms}|{decimal_to_str(best.strike)}"
    return RuleEvalOutcome(
        matched=True,
        obs_key=obs_key,
        severity="info",
        trigger_kind="sell_put",
        symbol=best.symbol[:80],
        title=title[:200],
        message_text=renderer(now_ms) if render_message else "",
        digest=digest,
        payload={
            "rule_type": "sell_put",
            "exchange": ex,
            "underlying": und,
            "symbol": best.symbol,
            "strike": best.strike,
            "expiry_ms": best.expiry_ms,
            "net_apr_pct": best.net_apr_pct,
            "bid": best.bid,
            "abs_delta": best.abs_delta,
            "hits_count": len(hits),
        },
        source_timestamps_ms=(chain.as_of_ms,),
        message_renderer=renderer,
    )


def _evaluate_sell_call(
    rule: OptionsAlertRuleRecord,
    params: SellCallRuleParams,
    *,
    chains: Mapping[tuple[str, str], ChainInput],
    now_ms: int,
    render_message: bool = True,
) -> RuleEvalOutcome:
    ex = rule.exchange.lower()
    und = rule.underlying.upper()
    chain, chain_stale = _unpack_chain(chains.get((ex, und)))
    fresh_err = _check_chain_freshness(
        chain,
        chain_stale=chain_stale,
        expected_exchange=ex,
        expected_underlying=und,
        now_ms=now_ms,
    )
    if fresh_err is not None or chain is None:
        return _skip_rule(rule, fresh_err or "期权链快照不可用")

    scan_params = SellCallScanParams(
        exchange=ex,
        underlying=und,
        price_basis="bid",
        holding_qty=params.holding_coin_qty,
        cost_basis_price=params.holding_cost_usd,
        min_dte_days=params.min_dte_days,
        max_dte_days=params.max_dte_days,
        min_abs_delta=params.min_abs_delta,
        max_abs_delta=params.max_abs_delta,
        max_spread_pct=params.max_spread_pct,
        otm_only=params.otm_only,
        min_premium_usdt=D(0),
    )
    resp = build_sell_call_scan(chain, scan_params, now_ms=now_ms, stale=False)
    obs_key = f"{ex}:{und}:{chain.as_of_ms}"

    hits: list[CallContract] = [
        c
        for c in resp.contracts
        if c.meets_filter
        and c.static_net_apr_pct is not None
        and c.static_net_apr_pct >= params.min_net_apr_pct
    ]
    if not hits:
        return _unmatched_rule(rule, obs_key=obs_key)

    best = max(
        hits,
        key=lambda c: (c.score, c.static_net_apr_pct or D(0), -c.expiry_ms, c.strike),
    )
    title = (
        f"【期权雷达·备兑卖 Call】{ex.upper()} {best.symbol} "
        f"静态净年化 {_fmt_dec(best.static_net_apr_pct)}%"
    )
    renderer = partial(
        _render_sell_call_message,
        title=title,
        rule_name=rule.name,
        hits_count=len(hits),
        index_price=chain.index_price,
        symbol=best.symbol,
        strike=best.strike,
        dte_days=best.dte_days,
        expiry_date=best.expiry_date,
        bid=best.bid,
        static_net_apr_pct=best.static_net_apr_pct,
        effective_sell_price=best.effective_sell_price,
        abs_delta=best.abs_delta,
        spread_pct=best.spread_pct,
        upside_room_pct=best.upside_room_pct,
        ex=ex,
        settlement_type=resp.settlement_type,
    )
    digest = f"{best.symbol}|{best.expiry_ms}|{decimal_to_str(best.strike)}"
    return RuleEvalOutcome(
        matched=True,
        obs_key=obs_key,
        severity="info",
        trigger_kind="sell_call",
        symbol=best.symbol[:80],
        title=title[:200],
        message_text=renderer(now_ms) if render_message else "",
        digest=digest,
        payload={
            "rule_type": "sell_call",
            "exchange": ex,
            "underlying": und,
            "symbol": best.symbol,
            "strike": best.strike,
            "expiry_ms": best.expiry_ms,
            "static_net_apr_pct": best.static_net_apr_pct,
            "bid": best.bid,
            "abs_delta": best.abs_delta,
            "hits_count": len(hits),
        },
        source_timestamps_ms=(chain.as_of_ms,),
        message_renderer=renderer,
    )


def _evaluate_arb_cross(
    rule: OptionsAlertRuleRecord,
    params: ArbCrossRuleParams,
    *,
    chains: Mapping[tuple[str, str], ChainInput],
    now_ms: int,
    render_message: bool = True,
) -> RuleEvalOutcome:
    und = rule.underlying.upper()
    bn_chain, bn_stale = _unpack_chain(chains.get(("binance", und)))
    okx_chain, okx_stale = _unpack_chain(chains.get(("okx", und)))
    if bn_chain is None or okx_chain is None:
        return _skip_rule(rule, "缺少 Binance 或 OKX 期权链快照")

    arb_params = CrossArbParams(
        underlying=und,
        side=params.side,
        min_dte_days=params.min_dte_days,
        max_dte_days=params.max_dte_days,
        max_spread_pct=params.max_spread_pct,
        max_abs_delta=params.max_abs_delta,
        max_coin_exposure=params.max_coin_exposure,
        min_net_edge_usd=params.min_spot_hedged_edge_usd,
    )
    resp = build_cross_exchange_arb(
        underlying=und,
        params=arb_params,
        binance_chain=bn_chain,
        okx_chain=okx_chain,
        now_ms=now_ms,
        stale=bn_stale or okx_stale,
    )
    if not resp.summary.freshness_ok:
        return _skip_rule(
            rule, resp.summary.freshness_reason or "跨所套利双所新鲜度门禁未通过"
        )

    obs_key = f"bn:{bn_chain.as_of_ms}|okx:{okx_chain.as_of_ms}"
    hits: list[CrossArbCandidate] = [
        c
        for c in resp.opportunities
        if c.executable_flag
        and (params.direction == "both" or c.direction == params.direction)
        and c.spot_hedged_edge_usd >= params.min_spot_hedged_edge_usd
    ]
    if not hits:
        return _unmatched_rule(rule, obs_key=obs_key)

    best = hits[0]
    dir_label = (
        "卖 Binance / 买 OKX"
        if best.direction == "sell_binance_buy_okx"
        else "卖 OKX / 买 Binance"
    )
    pair_symbol = f"{best.sell_symbol}/{best.buy_symbol}"[:80]
    title = (
        f"【期权雷达·跨所套利】{und} {dir_label} "
        f"锁汇净边际 ${_fmt_dec(best.spot_hedged_edge_usd)}"
    )
    renderer = partial(
        _render_arb_cross_message,
        title=title,
        rule_name=rule.name,
        hits_count=len(hits),
        dir_label=dir_label,
        sell_exchange=best.sell_exchange,
        sell_symbol=best.sell_symbol,
        sell_bid_usd=best.sell_bid_usd,
        buy_exchange=best.buy_exchange,
        buy_symbol=best.buy_symbol,
        buy_ask_usd=best.buy_ask_usd,
        gross_spread_usd=best.gross_spread_usd,
        net_open_edge_usd=best.net_open_edge_usd,
        spot_hedged_edge_usd=best.spot_hedged_edge_usd,
        okx_signed_coin_flow=best.okx_signed_coin_flow,
        und=und,
        est_ref_apr_pct=best.est_ref_apr_pct,
    )
    digest = f"{best.direction}|{best.expiry_ms}|{decimal_to_str(best.strike)}|{best.side}"
    return RuleEvalOutcome(
        matched=True,
        obs_key=obs_key,
        severity="info",
        trigger_kind="arb_cross",
        symbol=pair_symbol,
        title=title[:200],
        message_text=renderer(now_ms) if render_message else "",
        digest=digest,
        payload={
            "rule_type": "arb_cross",
            "underlying": und,
            "direction": best.direction,
            "sell_symbol": best.sell_symbol,
            "buy_symbol": best.buy_symbol,
            "spot_hedged_edge_usd": best.spot_hedged_edge_usd,
            "okx_signed_coin_flow": best.okx_signed_coin_flow,
            "hits_count": len(hits),
        },
        source_timestamps_ms=(bn_chain.as_of_ms, okx_chain.as_of_ms),
        message_renderer=renderer,
    )


def _evaluate_arb_parity(
    rule: OptionsAlertRuleRecord,
    params: ArbParityRuleParams,
    *,
    chains: Mapping[tuple[str, str], ChainInput],
    perps: Mapping[tuple[str, str], PerpInput],
    now_ms: int,
    render_message: bool = True,
) -> RuleEvalOutcome:
    ex = rule.exchange.lower()
    und = rule.underlying.upper()
    chain, chain_stale = _unpack_chain(chains.get((ex, und)))
    perp, perp_stale, perp_warnings = _unpack_perp(perps.get((ex, und)))
    if chain is None or perp is None:
        return _skip_rule(rule, "缺少期权链或永续参考快照")

    arb_params = ParityArbParams(
        exchange=ex,
        underlying=und,
        min_dte_days=params.min_dte_days,
        max_dte_days=params.max_dte_days,
        max_moneyness_pct=params.max_moneyness_pct,
        max_spread_pct=params.max_spread_pct,
    )
    resp = build_parity_perp_arb(
        snapshot=chain,
        perp=perp,
        params=arb_params,
        now_ms=now_ms,
        stale=chain_stale,
        perp_stale=perp_stale,
        extra_warnings=perp_warnings,
    )
    if not resp.summary.freshness_ok:
        return _skip_rule(
            rule, resp.summary.freshness_reason or "平价合成永续新鲜度门禁未通过"
        )

    obs_parts = [
        f"opt:{resp.summary.option_as_of_ms}",
        f"perp:{resp.summary.perp_bbo_as_of_ms}",
    ]
    if resp.summary.perp_funding_as_of_ms is not None:
        obs_parts.append(f"fund:{resp.summary.perp_funding_as_of_ms}")
    obs_key = f"{ex}:{und}|" + "|".join(obs_parts)

    hits: list[ParityArbCandidate] = []
    for cand in resp.opportunities:
        if not cand.executable_flag:
            continue
        checks: list[bool] = []
        if params.min_basis_net_apr_pct is not None:
            checks.append(cand.basis_net_apr_pct >= params.min_basis_net_apr_pct)
        if params.min_combined_ref_apr_pct is not None:
            # combined_ref_apr_pct 缺失时绝不填 0，严格视为未满足该门槛。
            checks.append(
                cand.combined_ref_apr_pct is not None
                and isfinite(cand.combined_ref_apr_pct)
                and cand.combined_ref_apr_pct >= params.min_combined_ref_apr_pct
            )
        if not checks:
            continue
        passed = all(checks) if params.match_mode == "all" else any(checks)
        if passed:
            hits.append(cand)

    if not hits:
        return _unmatched_rule(rule, obs_key=obs_key)

    best = hits[0]
    dir_label = (
        "空合成多头 / 多永续"
        if best.direction == "short_syn_long_perp"
        else "多合成多头 / 空永续"
    )
    pair_symbol = f"{best.call_symbol}/{best.put_symbol}"[:80]
    title = (
        f"【期权雷达·平价基差】{ex.upper()} {und} {dir_label} "
        f"基差净年化 {_fmt_dec(best.basis_net_apr_pct)}%"
    )
    renderer = partial(
        _render_arb_parity_message,
        title=title,
        rule_name=rule.name,
        hits_count=len(hits),
        expiry_date=best.expiry_date,
        dte_days=best.dte_days,
        call_symbol=best.call_symbol,
        put_symbol=best.put_symbol,
        strike=best.strike,
        basis_net_apr_pct=best.basis_net_apr_pct,
        combined_ref_apr_pct=best.combined_ref_apr_pct,
        perp_price_used=best.perp_price_used,
        hedge_perp_qty_per_coin=best.hedge_perp_qty_per_coin,
        und=und,
        ex=ex,
        settlement_type=best.settlement_type,
    )
    live_ts = [resp.summary.option_as_of_ms]
    if resp.summary.perp_bbo_as_of_ms is not None:
        live_ts.append(resp.summary.perp_bbo_as_of_ms)
    funding_ts = (
        resp.summary.perp_funding_as_of_ms
        if (
            params.min_combined_ref_apr_pct is not None
            and best.combined_ref_apr_pct is not None
            and resp.summary.perp_funding_as_of_ms is not None
        )
        else None
    )
    digest = f"{best.direction}|{best.expiry_ms}|{decimal_to_str(best.strike)}"
    return RuleEvalOutcome(
        matched=True,
        obs_key=obs_key,
        severity="info",
        trigger_kind="arb_parity",
        symbol=pair_symbol,
        title=title[:200],
        message_text=renderer(now_ms) if render_message else "",
        digest=digest,
        payload={
            "rule_type": "arb_parity",
            "exchange": ex,
            "underlying": und,
            "direction": best.direction,
            "call_symbol": best.call_symbol,
            "put_symbol": best.put_symbol,
            "basis_net_apr_pct": best.basis_net_apr_pct,
            "combined_ref_apr_pct": best.combined_ref_apr_pct,
            "hits_count": len(hits),
        },
        source_timestamps_ms=tuple(live_ts),
        funding_as_of_ms=funding_ts,
        message_renderer=renderer,
    )


def _evaluate_arb_calendar(
    rule: OptionsAlertRuleRecord,
    params: ArbCalendarRuleParams,
    *,
    chains: Mapping[tuple[str, str], ChainInput],
    now_ms: int,
    render_message: bool = True,
) -> RuleEvalOutcome:
    ex = rule.exchange.lower()
    und = rule.underlying.upper()
    chain, chain_stale = _unpack_chain(chains.get((ex, und)))
    if chain is None:
        return _skip_rule(rule, "缺少期权链快照")

    arb_params = CalendarArbParams(
        exchange=ex,
        underlying=und,
        side=params.side,
        near_min_dte_days=params.near_min_dte_days,
        near_max_dte_days=params.near_max_dte_days,
        far_min_dte_days=params.far_min_dte_days,
        far_max_dte_days=params.far_max_dte_days,
        min_dte_gap_days=params.min_dte_gap_days,
        max_moneyness_pct=params.max_moneyness_pct,
        max_spread_pct=params.max_spread_pct,
        min_iv_spread_pts=params.min_iv_spread_pts,
    )
    resp = build_calendar_arb(
        snapshot=chain,
        params=arb_params,
        now_ms=now_ms,
        stale=chain_stale,
    )
    if not resp.summary.freshness_ok:
        return _skip_rule(
            rule, resp.summary.freshness_reason or "日历倒挂新鲜度门禁未通过"
        )

    obs_key = f"{ex}:{und}:{chain.as_of_ms}"
    hits: list[CalendarArbCandidate] = []
    for cand in resp.opportunities:
        if (
            cand.iv_spread_pts is None
            or not isfinite(cand.iv_spread_pts)
            or cand.iv_spread_pts < params.min_iv_spread_pts
        ):
            continue
        if params.require_entry_credit and not cand.entry_credit:
            continue
        if params.min_vol_crush_dn5_usd is not None and (
            cand.scenario_pnl_at_k_iv_down_5_usd is None
            or cand.scenario_pnl_at_k_iv_down_5_usd < params.min_vol_crush_dn5_usd
        ):
            continue
        hits.append(cand)

    if not hits:
        return _unmatched_rule(rule, obs_key=obs_key)

    best = hits[0]
    iv_pts = best.iv_spread_pts * 100.0 if best.iv_spread_pts is not None else None
    pair_symbol = f"{best.near_symbol}/{best.far_symbol}"[:80]
    title = (
        f"【期权雷达·日历倒挂】{ex.upper()} {und} {best.side} "
        f"IV 倒挂 {_fmt_float(iv_pts, 2)}pp"
    )
    renderer = partial(
        _render_arb_calendar_message,
        title=title,
        rule_name=rule.name,
        hits_count=len(hits),
        strike=best.strike,
        side=best.side,
        near_symbol=best.near_symbol,
        near_expiry_date=best.near_expiry_date,
        far_symbol=best.far_symbol,
        far_expiry_date=best.far_expiry_date,
        iv_pts=iv_pts,
        entry_credit=best.entry_credit,
        net_debit_per_contract_usd=best.net_debit_per_contract_usd,
        scenario_base_usd=best.scenario_pnl_at_k_base_usd,
        scenario_dn5_usd=best.scenario_pnl_at_k_iv_down_5_usd,
        scenario_dn10_usd=best.scenario_pnl_at_k_iv_down_10_usd,
        ex=ex,
        settlement_type=best.settlement_type,
    )
    digest = f"{best.near_symbol}|{best.far_symbol}"
    return RuleEvalOutcome(
        matched=True,
        obs_key=obs_key,
        severity="info",
        trigger_kind="arb_calendar",
        symbol=pair_symbol,
        title=title[:200],
        message_text=renderer(now_ms) if render_message else "",
        digest=digest,
        payload={
            "rule_type": "arb_calendar",
            "exchange": ex,
            "underlying": und,
            "near_symbol": best.near_symbol,
            "far_symbol": best.far_symbol,
            "iv_spread_pts": best.iv_spread_pts,
            "entry_credit": best.entry_credit,
            "scenario_pnl_at_k_iv_down_5_usd": best.scenario_pnl_at_k_iv_down_5_usd,
            "hits_count": len(hits),
        },
        source_timestamps_ms=(chain.as_of_ms,),
        message_renderer=renderer,
    )


def evaluate_rule(
    rule: OptionsAlertRuleRecord,
    *,
    chains: Mapping[tuple[str, str], ChainInput],
    benchmarks: Mapping[str, BenchmarkInput],
    perps: Mapping[tuple[str, str], PerpInput],
    now_ms: int,
    last_digest: str = "",
    render_message: bool = True,
) -> RuleEvalOutcome:
    """统一评估单条期权雷达监控规则（无 I/O、128 位 Decimal）。"""
    if not rule.enabled:
        return _skip_rule(rule, "规则未启用")

    if rule.rule_type == "regime_shift" and isinstance(rule.params, RegimeShiftRuleParams):
        return _evaluate_regime_shift(
            rule,
            rule.params,
            chains=chains,
            benchmarks=benchmarks,
            now_ms=now_ms,
            last_digest=last_digest,
            render_message=render_message,
        )
    if rule.rule_type == "sell_put" and isinstance(rule.params, SellPutRuleParams):
        return _evaluate_sell_put(
            rule,
            rule.params,
            chains=chains,
            now_ms=now_ms,
            render_message=render_message,
        )
    if rule.rule_type == "sell_call" and isinstance(rule.params, SellCallRuleParams):
        return _evaluate_sell_call(
            rule,
            rule.params,
            chains=chains,
            now_ms=now_ms,
            render_message=render_message,
        )
    if rule.rule_type == "arb_cross" and isinstance(rule.params, ArbCrossRuleParams):
        return _evaluate_arb_cross(
            rule,
            rule.params,
            chains=chains,
            now_ms=now_ms,
            render_message=render_message,
        )
    if rule.rule_type == "arb_parity" and isinstance(rule.params, ArbParityRuleParams):
        return _evaluate_arb_parity(
            rule,
            rule.params,
            chains=chains,
            perps=perps,
            now_ms=now_ms,
            render_message=render_message,
        )
    if rule.rule_type == "arb_calendar" and isinstance(rule.params, ArbCalendarRuleParams):
        return _evaluate_arb_calendar(
            rule,
            rule.params,
            chains=chains,
            now_ms=now_ms,
            render_message=render_message,
        )
    return _skip_rule(rule, f"不支持的规则类型或参数不匹配: {rule.rule_type}")


def _base_pnl_currency(pos: OptionsPositionRecord) -> str:
    if pos.settlement_type == "linear":
        return "USDT"
    if _positive(pos.entry_native_price) is not None:
        return pos.underlying.upper()
    return "unknown"


def _parse_optional_size(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() and raw >= 0 else None
    try:
        dec = D(str(raw))
    except (InvalidOperation, ValueError):
        return None
    return dec if dec.is_finite() and dec >= 0 else None


def _extract_abs_delta(quote: Quote, side: Literal["PUT", "CALL"]) -> float | None:
    delta = quote.delta
    if delta is None or not isfinite(delta):
        return None
    if side == "PUT" and -1.0 <= delta <= 0.0:
        return abs(delta)
    if side == "CALL" and 0.0 <= delta <= 1.0:
        return abs(delta)
    return None


def _compute_itm_status(
    *,
    side: Literal["PUT", "CALL"],
    spot: Decimal,
    strike: Decimal,
    buffer_pct: Decimal | None,
) -> tuple[ItmStatus, float | None]:
    """按精确三态边界计算实值状态（Put S<K / Call S>K 为 itm，S==K 为 at_strike）。"""
    if _positive(spot) is None or _positive(strike) is None:
        return "unknown", None
    valid_buffer = _non_negative(buffer_pct) if buffer_pct is not None else None
    try:
        if side == "PUT":
            dist_dec = (spot - strike) / strike * D(100)
            if spot < strike:
                status: ItmStatus = "itm"
            elif spot == strike:
                status = "at_strike"
            elif valid_buffer is not None and D(0) < dist_dec <= valid_buffer:
                status = "near_strike"
            else:
                status = "otm"
        else:
            dist_dec = (strike - spot) / strike * D(100)
            if spot > strike:
                status = "itm"
            elif spot == strike:
                status = "at_strike"
            elif valid_buffer is not None and D(0) < dist_dec <= valid_buffer:
                status = "near_strike"
            else:
                status = "otm"
    except (ArithmeticError, InvalidOperation, ValueError):
        return "unknown", None
    dist_float = _safe_float(dist_dec)
    if dist_float is None:
        return "unknown", None
    return status, dist_float


def valuate_position_with_exact(
    pos: OptionsPositionRecord,
    *,
    chain: ChainSnapshot | None,
    chain_stale: bool,
    now_ms: int,
) -> tuple[OptionsPositionValuation, Decimal | None]:
    """对单笔持仓进行一档最优价盯市估值，并返回 `(估值模型, 未舍入精确 Decimal 盈亏率)`。"""
    raw_dte_hours = (pos.expiry_ms - now_ms) / HOUR_MS
    dte_hours = max(0.0, raw_dte_hours) if isfinite(raw_dte_hours) else 0.0
    warnings: list[str] = []
    if not pos.contract_verified:
        warnings.append("该持仓合约未经实时期权链核验，已停用价格止盈/止损与行情类触发")

    strike_pos = _positive(pos.strike)
    unit_pos = _positive(pos.unit)
    qty_pos = _positive(pos.quantity_contracts)
    fee_non_neg = _non_negative(pos.entry_fee_amount)
    if strike_pos is None or unit_pos is None or qty_pos is None or fee_non_neg is None:
        warnings.append("持仓合约规格（行权价/乘数/数量/手续费）无效，已停用实时估值与价格触发")
        quote_ts = chain.as_of_ms if chain is not None and chain.as_of_ms > 0 else None
        return (
            OptionsPositionValuation(
                quote_available=False,
                valuation_basis="unavailable",
                pnl_basis_currency="unknown",
                dte_hours=dte_hours,
                itm_status="unknown",
                quote_as_of_ms=quote_ts,
                stale=bool(chain is None or chain_stale),
                warnings=warnings,
            ),
            None,
        )

    pnl_basis_currency = _base_pnl_currency(pos)
    if pos.settlement_type == "inverse" and _positive(pos.entry_native_price) is None:
        warnings.append(
            "OKX 反向持仓缺少原币入场价（原币成本未知），已停用价格止盈/止损提醒"
        )

    fresh_err = _check_chain_freshness(
        chain,
        chain_stale=chain_stale,
        expected_exchange=pos.exchange,
        expected_underlying=pos.underlying,
        now_ms=now_ms,
    )
    if fresh_err is not None or chain is None:
        warnings.append(f"实时盯市暂不可用：{fresh_err or '期权链快照缺失'}")
        quote_ts = chain.as_of_ms if chain is not None and chain.as_of_ms > 0 else None
        return (
            OptionsPositionValuation(
                quote_available=False,
                valuation_basis="unavailable",
                pnl_basis_currency=pnl_basis_currency,
                dte_hours=dte_hours,
                itm_status="unknown",
                quote_as_of_ms=quote_ts,
                stale=True,
                warnings=warnings,
            ),
            None,
        )

    with localcontext() as ctx:
        ctx.prec = 128
        spot = chain.index_price
        clean_spot = _clean_decimal(spot)
        if clean_spot is None:
            warnings.append("现货指数数值超出可序列化范围，已跳过实时估值")
            return (
                OptionsPositionValuation(
                    quote_available=False,
                    valuation_basis="unavailable",
                    pnl_basis_currency="unknown",
                    dte_hours=dte_hours,
                    itm_status="unknown",
                    quote_as_of_ms=chain.as_of_ms if chain.as_of_ms > 0 else None,
                    stale=False,
                    warnings=warnings,
                ),
                None,
            )

        itm_status, dist_pct = _compute_itm_status(
            side=pos.side,
            spot=spot,
            strike=strike_pos,
            buffer_pct=pos.itm_alert_buffer_pct,
        )
        quote_ts = chain.as_of_ms if chain.as_of_ms > 0 else None
        quote = next((q for q in chain.quotes if q.instrument.symbol == pos.symbol), None)
        if quote is None:
            warnings.append(f"期权链中未找到合约 {pos.symbol}，无法获取可成交盘口价")
            return (
                OptionsPositionValuation(
                    quote_available=False,
                    valuation_basis="unavailable",
                    pnl_basis_currency=pnl_basis_currency,
                    index_price_usd=clean_spot,
                    dte_hours=dte_hours,
                    distance_to_strike_pct=dist_pct,
                    itm_status=itm_status,
                    quote_as_of_ms=quote_ts,
                    stale=False,
                    warnings=warnings,
                ),
                None,
            )

        abs_delta = _extract_abs_delta(quote, pos.side)
        try:
            coin_qty = qty_pos * unit_pos
        except (ArithmeticError, InvalidOperation):
            coin_qty = D("NaN")
        if _positive(coin_qty) is None:
            warnings.append("持仓标的数量计算溢出或无效，已跳过实时价格估值")
            return (
                OptionsPositionValuation(
                    quote_available=False,
                    valuation_basis="unavailable",
                    pnl_basis_currency="unknown",
                    index_price_usd=clean_spot,
                    dte_hours=dte_hours,
                    distance_to_strike_pct=dist_pct,
                    itm_status=itm_status,
                    abs_delta=abs_delta,
                    quote_as_of_ms=quote_ts,
                    stale=False,
                    warnings=warnings,
                ),
                None,
            )

        valuation_basis = (
            "ask_l1_depth_unknown" if pos.position_side == "short" else "bid_l1_depth_unknown"
        )

        # 检查可选的一档盘口挂单张数，小于持仓张数时提示滑点风险。
        size_attr = "ask_size" if pos.position_side == "short" else "bid_size"
        l1_size = _parse_optional_size(getattr(quote, size_attr, None))
        if l1_size is not None and l1_size < qty_pos:
            clean_l1 = _clean_decimal(l1_size)
            l1_text = decimal_to_str(clean_l1) if clean_l1 is not None else _fmt_dec_plain(l1_size)
            warnings.append(
                f"平仓方向一档挂单量（{l1_text} 张）"
                f"小于持仓张数（{_fmt_dec_plain(qty_pos)} 张），整仓平仓可能产生滑点"
            )

        if pos.settlement_type == "inverse":
            nbid = _positive(quote.native_bid)
            nask = _positive(quote.native_ask)
            if nbid is None or nask is None or nbid > nask:
                warnings.append("OKX 反向合约原币买卖盘口缺失或倒挂，已跳过实时价格估值")
                return (
                    OptionsPositionValuation(
                        quote_available=False,
                        valuation_basis="unavailable",
                        pnl_basis_currency=pnl_basis_currency,
                        index_price_usd=clean_spot,
                        dte_hours=dte_hours,
                        distance_to_strike_pct=dist_pct,
                        itm_status=itm_status,
                        abs_delta=abs_delta,
                        quote_as_of_ms=quote_ts,
                        stale=False,
                        warnings=warnings,
                    ),
                    None,
                )

            try:
                bid_usd = _positive(nbid * spot)
                ask_usd = _positive(nask * spot)
            except (ArithmeticError, InvalidOperation):
                bid_usd = None
                ask_usd = None
            if bid_usd is None or ask_usd is None:
                warnings.append("OKX 反向合约原币折算 USD 报价无效，已跳过实时价格估值")
                return (
                    OptionsPositionValuation(
                        quote_available=False,
                        valuation_basis="unavailable",
                        pnl_basis_currency=pnl_basis_currency,
                        index_price_usd=clean_spot,
                        dte_hours=dte_hours,
                        distance_to_strike_pct=dist_pct,
                        itm_status=itm_status,
                        abs_delta=abs_delta,
                        quote_as_of_ms=quote_ts,
                        stale=False,
                        warnings=warnings,
                    ),
                    None,
                )

            raw_bid: Decimal | None = None
            raw_ask: Decimal | None = None
            usd_check_failed = False
            try:
                if quote.bid is not None:
                    raw_bid = _positive(quote.bid)
                    if (
                        raw_bid is None
                        or abs(raw_bid - bid_usd) / bid_usd > INVERSE_USD_MAX_DEVIATION
                    ):
                        usd_check_failed = True
                if quote.ask is not None:
                    raw_ask = _positive(quote.ask)
                    if (
                        raw_ask is None
                        or abs(raw_ask - ask_usd) / ask_usd > INVERSE_USD_MAX_DEVIATION
                    ):
                        usd_check_failed = True
                if raw_bid is not None and raw_ask is not None and raw_bid > raw_ask:
                    usd_check_failed = True
            except (ArithmeticError, InvalidOperation):
                usd_check_failed = True

            if usd_check_failed:
                warnings.append("OKX 反向合约原始 USD 盘口倒挂或与原币折算偏差超 5%，已跳过估值")
                return (
                    OptionsPositionValuation(
                        quote_available=False,
                        valuation_basis="unavailable",
                        pnl_basis_currency=pnl_basis_currency,
                        index_price_usd=clean_spot,
                        dte_hours=dte_hours,
                        distance_to_strike_pct=dist_pct,
                        itm_status=itm_status,
                        abs_delta=abs_delta,
                        quote_as_of_ms=quote_ts,
                        stale=False,
                        warnings=warnings,
                    ),
                    None,
                )

            close_native = nask if pos.position_side == "short" else nbid
            close_usd = ask_usd if pos.position_side == "short" else bid_usd
            clean_close_native = _clean_decimal(close_native)
            clean_close_usd = _clean_decimal(close_usd)
            if clean_close_native is None or clean_close_usd is None:
                warnings.append("OKX 反向合约平仓报价超出可序列化范围，已跳过估值")
                return (
                    OptionsPositionValuation(
                        quote_available=False,
                        valuation_basis="unavailable",
                        pnl_basis_currency="unknown",
                        index_price_usd=clean_spot,
                        dte_hours=dte_hours,
                        distance_to_strike_pct=dist_pct,
                        itm_status=itm_status,
                        abs_delta=abs_delta,
                        quote_as_of_ms=quote_ts,
                        stale=False,
                        warnings=warnings,
                    ),
                    None,
                )

            unrealized_pnl_native: Decimal | None = None
            unrealized_pnl_usd: Decimal | None = None
            pnl_pct: float | None = None
            exact_pnl_pct: Decimal | None = None

            entry_native_pos = _positive(pos.entry_native_price)
            if entry_native_pos is not None:
                fee_conversion_failed = False
                entry_fee_native = D(0)
                if fee_non_neg > 0:
                    if pos.entry_fee_currency == pos.underlying.upper():
                        entry_fee_native = fee_non_neg
                    elif pos.entry_fee_currency == "USDT":
                        # 按入场可审计隐含汇率（entry_price_usd / entry_native_price）换算原币手续费，绝不静默置零。
                        entry_usd_pos = _positive(pos.entry_price_usd)
                        if entry_usd_pos is None:
                            fee_conversion_failed = True
                        else:
                            try:
                                entry_implied_spot = entry_usd_pos / entry_native_pos
                                if _positive(entry_implied_spot) is None:
                                    fee_conversion_failed = True
                                else:
                                    converted_fee = fee_non_neg / entry_implied_spot
                                    if _non_negative(converted_fee) is None:
                                        fee_conversion_failed = True
                                    else:
                                        entry_fee_native = converted_fee
                                        warnings.append(
                                            f"开仓手续费以 USDT 记录（{_fmt_dec_plain(fee_non_neg)} USDT），"
                                            f"已按入场隐含汇率（1 {pos.underlying} = ${_fmt_dec(entry_implied_spot)}）"
                                            f"换算为 {_fmt_dec_plain(entry_fee_native, 8)} {pos.underlying} 计入原币净盈亏"
                                        )
                            except (ArithmeticError, InvalidOperation, ValueError):
                                fee_conversion_failed = True
                    else:
                        fee_conversion_failed = True

                if fee_conversion_failed:
                    pnl_basis_currency = "unknown"
                    warnings.append(
                        f"OKX 反向持仓 {pos.entry_fee_currency} 开仓手续费无法按入场隐含汇率换算为原币，"
                        "已停用价格止盈/止损触发"
                    )
                else:
                    try:
                        if pos.position_side == "short":
                            entry_notional_native = entry_native_pos * coin_qty
                            if _positive(entry_notional_native) is None:
                                raise ArithmeticError("invalid entry_notional_native")
                            raw_pnl_native = (
                                entry_notional_native - close_native * coin_qty - entry_fee_native
                            )
                            raw_pct_dec = raw_pnl_native / entry_notional_native * D(100)
                        else:
                            entry_cost_native = entry_native_pos * coin_qty + entry_fee_native
                            if _positive(entry_cost_native) is None:
                                raise ArithmeticError("invalid entry_cost_native")
                            raw_pnl_native = close_native * coin_qty - entry_cost_native
                            raw_pct_dec = raw_pnl_native / entry_cost_native * D(100)

                        raw_pnl_usd = raw_pnl_native * spot
                        clean_pnl_native = _clean_decimal(raw_pnl_native)
                        clean_pnl_usd = _clean_decimal(raw_pnl_usd)
                        raw_pct_float = _safe_float(raw_pct_dec) if raw_pct_dec.is_finite() else None
                        if (
                            clean_pnl_native is None
                            or clean_pnl_usd is None
                            or raw_pct_float is None
                        ):
                            pnl_basis_currency = "unknown"
                            warnings.append("OKX 反向持仓盈亏计算超出可序列化范围，已停用价格止盈/止损触发")
                        else:
                            unrealized_pnl_native = clean_pnl_native
                            unrealized_pnl_usd = clean_pnl_usd
                            pnl_pct = raw_pct_float
                            exact_pnl_pct = raw_pct_dec
                            warnings.append(
                                f"OKX 反向持仓盈亏以原币（{pos.underlying}）为真源，"
                                "USD 金额按当前指数折算（一档最优价、未含平仓/交割费）"
                            )
                    except (ArithmeticError, InvalidOperation, ValueError):
                        pnl_basis_currency = "unknown"
                        warnings.append("OKX 反向持仓盈亏算术异常，已停用价格止盈/止损触发")

            valuation = OptionsPositionValuation(
                quote_available=True,
                valuation_basis=valuation_basis,
                pnl_basis_currency=pnl_basis_currency,
                close_price_usd=clean_close_usd,
                close_native_price=clean_close_native,
                index_price_usd=clean_spot,
                unrealized_pnl_usd=unrealized_pnl_usd,
                unrealized_pnl_native=unrealized_pnl_native,
                pnl_pct=pnl_pct,
                dte_hours=dte_hours,
                distance_to_strike_pct=dist_pct,
                itm_status=itm_status,
                abs_delta=abs_delta,
                quote_as_of_ms=quote_ts,
                stale=False,
                warnings=warnings,
            )
            return valuation, exact_pnl_pct

        # Binance linear（正向 USDT 结算）
        bid_usd = _positive(quote.bid)
        ask_usd = _positive(quote.ask)
        if bid_usd is None or ask_usd is None or bid_usd > ask_usd:
            warnings.append("合约买卖盘口缺失或倒挂，已跳过实时价格估值")
            return (
                OptionsPositionValuation(
                    quote_available=False,
                    valuation_basis="unavailable",
                    pnl_basis_currency="USDT",
                    index_price_usd=clean_spot,
                    dte_hours=dte_hours,
                    distance_to_strike_pct=dist_pct,
                    itm_status=itm_status,
                    abs_delta=abs_delta,
                    quote_as_of_ms=quote_ts,
                    stale=False,
                    warnings=warnings,
                ),
                None,
            )

        close_usd = ask_usd if pos.position_side == "short" else bid_usd
        clean_close_usd = _clean_decimal(close_usd)
        if clean_close_usd is None:
            warnings.append("合约平仓报价超出可序列化范围，已跳过实时价格估值")
            return (
                OptionsPositionValuation(
                    quote_available=False,
                    valuation_basis="unavailable",
                    pnl_basis_currency="unknown",
                    index_price_usd=clean_spot,
                    dte_hours=dte_hours,
                    distance_to_strike_pct=dist_pct,
                    itm_status=itm_status,
                    abs_delta=abs_delta,
                    quote_as_of_ms=quote_ts,
                    stale=False,
                    warnings=warnings,
                ),
                None,
            )

        entry_usd_pos = _positive(pos.entry_price_usd)
        if entry_usd_pos is None:
            warnings.append("持仓入场价无效，已停用价格止盈/止损触发")
            return (
                OptionsPositionValuation(
                    quote_available=True,
                    valuation_basis=valuation_basis,
                    pnl_basis_currency="unknown",
                    close_price_usd=clean_close_usd,
                    close_native_price=None,
                    index_price_usd=clean_spot,
                    unrealized_pnl_usd=None,
                    unrealized_pnl_native=None,
                    pnl_pct=None,
                    dte_hours=dte_hours,
                    distance_to_strike_pct=dist_pct,
                    itm_status=itm_status,
                    abs_delta=abs_delta,
                    quote_as_of_ms=quote_ts,
                    stale=False,
                    warnings=warnings,
                ),
                None,
            )

        linear_pnl_currency = "USDT"
        unrealized_pnl_usd_out: Decimal | None = None
        pnl_pct_out: float | None = None
        exact_pnl_pct_out: Decimal | None = None
        try:
            if pos.position_side == "short":
                entry_notional = entry_usd_pos * coin_qty
                if _positive(entry_notional) is None:
                    raise ArithmeticError("invalid entry_notional")
                raw_pnl_usd = entry_notional - close_usd * coin_qty - fee_non_neg
                raw_pct_dec = raw_pnl_usd / entry_notional * D(100)
            else:
                entry_cost = entry_usd_pos * coin_qty + fee_non_neg
                if _positive(entry_cost) is None:
                    raise ArithmeticError("invalid entry_cost")
                raw_pnl_usd = close_usd * coin_qty - entry_cost
                raw_pct_dec = raw_pnl_usd / entry_cost * D(100)

            clean_pnl_usd = _clean_decimal(raw_pnl_usd)
            raw_pct_float = _safe_float(raw_pct_dec) if raw_pct_dec.is_finite() else None
            if clean_pnl_usd is None or raw_pct_float is None:
                linear_pnl_currency = "unknown"
                warnings.append("持仓盈亏计算超出可序列化范围，已停用价格止盈/止损触发")
            else:
                unrealized_pnl_usd_out = clean_pnl_usd
                pnl_pct_out = raw_pct_float
                exact_pnl_pct_out = raw_pct_dec
        except (ArithmeticError, InvalidOperation, ValueError):
            linear_pnl_currency = "unknown"
            warnings.append("持仓盈亏算术异常，已停用价格止盈/止损触发")

        valuation = OptionsPositionValuation(
            quote_available=True,
            valuation_basis=valuation_basis,
            pnl_basis_currency=linear_pnl_currency,
            close_price_usd=clean_close_usd,
            close_native_price=None,
            index_price_usd=clean_spot,
            unrealized_pnl_usd=unrealized_pnl_usd_out,
            unrealized_pnl_native=None,
            pnl_pct=pnl_pct_out,
            dte_hours=dte_hours,
            distance_to_strike_pct=dist_pct,
            itm_status=itm_status,
            abs_delta=abs_delta,
            quote_as_of_ms=quote_ts,
            stale=False,
            warnings=warnings,
        )
        return valuation, exact_pnl_pct_out


def valuate_position(
    pos: OptionsPositionRecord,
    *,
    chain: ChainSnapshot | None,
    chain_stale: bool,
    now_ms: int,
) -> OptionsPositionValuation:
    """对单笔持仓进行一档最优价盯市估值、盈亏核算与实值/Delta 诊断（128 位 Decimal）。"""
    valuation, exact_pnl_pct = valuate_position_with_exact(
        pos,
        chain=chain,
        chain_stale=chain_stale,
        now_ms=now_ms,
    )
    _register_exact_pnl_pct(valuation, exact_pnl_pct)
    return valuation


def _position_direction_label(pos: OptionsPositionRecord) -> str:
    side_cn = "买" if pos.position_side == "long" else "卖"
    opt_cn = "Put" if pos.side == "PUT" else "Call"
    return f"{side_cn} {opt_cn}"


def _format_position_pnl_summary(
    pos: OptionsPositionRecord,
    val: OptionsPositionValuation,
) -> str:
    pct_basis = "占入场权利金" if pos.position_side == "short" else "占入场成本"
    pct_text = f"{_fmt_float(val.pnl_pct, 2, signed=True)}%（{pct_basis}）"
    if pos.settlement_type == "inverse":
        return (
            f"原币浮盈亏：{_fmt_dec_plain(val.unrealized_pnl_native, 6)} {pos.underlying} | "
            f"盈亏率：{pct_text} | 按当前指数折算：${_fmt_dec(val.unrealized_pnl_usd)}"
        )
    return f"浮盈亏：${_fmt_dec(val.unrealized_pnl_usd)} USDT | 盈亏率：{pct_text}"


def _render_position_pnl_trigger_message(
    _now_ms: int,
    *,
    title: str,
    dir_label: str,
    qty_text: str,
    unit_text: str,
    threshold_line: str,
    pnl_summary: str,
    close_price_usd: Decimal | None,
    close_dir_label: str,
    index_price_usd: Decimal | None,
    dte_hours: float,
    exchange: str,
    settlement_type: str,
) -> str:
    lines = [
        title,
        f"持仓：{dir_label} | 数量：{qty_text} 张（乘数 {unit_text}）",
        threshold_line,
        pnl_summary,
        (
            f"平仓估值参考：${_fmt_dec(close_price_usd)}（{close_dir_label}）| "
            f"现货指数：${_fmt_dec(index_price_usd)}"
        ),
        f"剩余到期：{_fmt_float(dte_hours, 1)} 小时",
        _settlement_footnote(exchange, settlement_type),
    ]
    return _truncate_message("\n".join(lines))


def _render_position_itm_message(
    _now_ms: int,
    *,
    title: str,
    dir_label: str,
    strike: Decimal,
    index_price_usd: Decimal | None,
    status_cn: str,
    distance_to_strike_pct: float | None,
    buffer_pct: Decimal,
    dte_hours: float,
    exchange: str,
    settlement_type: str,
) -> str:
    lines = [
        title,
        f"持仓：{dir_label} | 行权价：${_fmt_dec(strike)} | 现价指数：${_fmt_dec(index_price_usd)}",
        (
            f"实值状态：{status_cn} | 距行权价：{_fmt_float(distance_to_strike_pct, 2, signed=True)}% | "
            f"预警缓冲：{_fmt_dec(buffer_pct)}%"
        ),
        f"剩余到期：{_fmt_float(dte_hours, 1)} 小时",
        _settlement_footnote(exchange, settlement_type),
    ]
    return _truncate_message("\n".join(lines))


def _render_position_delta_message(
    _now_ms: int,
    *,
    title: str,
    dir_label: str,
    strike: Decimal,
    index_price_usd: Decimal | None,
    abs_delta: float,
    threshold: float,
    dte_hours: float,
    exchange: str,
    settlement_type: str,
) -> str:
    lines = [
        title,
        f"持仓：{dir_label} | 行权价：${_fmt_dec(strike)} | 现价指数：${_fmt_dec(index_price_usd)}",
        (
            f"当前 |Delta|：{_fmt_float(abs_delta, 3)} | "
            f"告警阈值：>= {_fmt_float(threshold, 3)}"
        ),
        f"剩余到期：{_fmt_float(dte_hours, 1)} 小时",
        _settlement_footnote(exchange, settlement_type),
    ]
    return _truncate_message("\n".join(lines))


def _render_position_expired_message(
    _now_ms: int,
    *,
    title: str,
    dir_label: str,
    strike: Decimal,
    qty_text: str,
    expiry_str: str,
    exchange: str,
    settlement_type: str,
) -> str:
    lines = [
        title,
        f"持仓：{dir_label} | 行权价：${_fmt_dec(strike)} | 数量：{qty_text} 张",
        f"到期时间：{expiry_str}（系统已自动标记为已到期状态）",
        "说明：请以交易所账户实际交割与结算记录为准。",
        _settlement_footnote(exchange, settlement_type),
    ]
    return _truncate_message("\n".join(lines))


def _render_position_dte_message(
    now_ms: int,
    *,
    title: str,
    dir_label: str,
    strike: Decimal,
    qty_text: str,
    expiry_ms: int,
    min_h: int,
    expiry_str: str,
    exchange: str,
    settlement_type: str,
) -> str:
    rem_hours = max(0.0, (expiry_ms - now_ms) / HOUR_MS)
    lines = [
        title,
        f"持仓：{dir_label} | 行权价：${_fmt_dec(strike)} | 数量：{qty_text} 张",
        f"剩余到期：约 {_fmt_float(rem_hours, 1)} 小时（触发 {min_h}h 提醒档位）",
        f"到期时间：{expiry_str}",
        "说明：本提醒基于本地时钟独立触发，不受行情接口波动影响；请提前评估展期、平仓或交割准备。",
        _settlement_footnote(exchange, settlement_type),
    ]
    return _truncate_message("\n".join(lines))


def evaluate_position_market_triggers(
    pos: OptionsPositionRecord,
    valuation: OptionsPositionValuation,
    *,
    chain_as_of_ms: int,
    exact_pnl_pct: Decimal | None = None,
    render_message: bool = True,
) -> list[PositionTriggerOutcome]:
    """基于实时估值评估单笔持仓的止盈、止损、实值风险与高 Delta 触发事件。"""
    if (
        pos.status != "open"
        or not pos.contract_verified
        or pos.alerts_config_corrupted
        or not pos.alerts_enabled
        or valuation.stale
    ):
        return []

    obs_key = f"{pos.exchange}:{pos.underlying}:{chain_as_of_ms}"
    dir_label = _position_direction_label(pos)
    close_dir_label = (
        "一档卖价（Ask，整仓深度未知）"
        if pos.position_side == "short"
        else "一档买价（Bid，整仓深度未知）"
    )
    qty_text = _fmt_dec_plain(pos.quantity_contracts)
    unit_text = _fmt_dec_plain(pos.unit)
    outcomes: list[PositionTriggerOutcome] = []

    price_ready = (
        valuation.quote_available
        and valuation.pnl_pct is not None
        and isfinite(valuation.pnl_pct)
        and valuation.pnl_basis_currency != "unknown"
    )
    # 优先使用 128 位未舍入精确 Decimal 盈亏率做阈值比较，杜绝 Decimal -> float -> Decimal 临界舍入偏差。
    pnl_pct_dec: Decimal | None = None
    if price_ready:
        if exact_pnl_pct is not None and isinstance(exact_pnl_pct, Decimal) and exact_pnl_pct.is_finite():
            pnl_pct_dec = exact_pnl_pct
        else:
            cached_exact = _lookup_exact_pnl_pct(valuation)
            if cached_exact is not None:
                pnl_pct_dec = cached_exact
            elif valuation.pnl_pct is not None:
                pnl_pct_dec = D(str(valuation.pnl_pct))

    # 1. 止盈（info）
    if (
        price_ready
        and pnl_pct_dec is not None
        and pos.take_profit_pct is not None
        and pos.take_profit_pct.is_finite()
        and pnl_pct_dec >= pos.take_profit_pct
    ):
        title = (
            f"【期权持仓·止盈】{pos.exchange.upper()} {pos.symbol} "
            f"盈亏率 {_fmt_float(valuation.pnl_pct, 2, signed=True)}%"
        )
        renderer = partial(
            _render_position_pnl_trigger_message,
            title=title,
            dir_label=dir_label,
            qty_text=qty_text,
            unit_text=unit_text,
            threshold_line=f"触发阈值：止盈 >= +{_fmt_dec(pos.take_profit_pct)}%",
            pnl_summary=_format_position_pnl_summary(pos, valuation),
            close_price_usd=valuation.close_price_usd,
            close_dir_label=close_dir_label,
            index_price_usd=valuation.index_price_usd,
            dte_hours=valuation.dte_hours,
            exchange=pos.exchange,
            settlement_type=pos.settlement_type,
        )
        outcomes.append(
            PositionTriggerOutcome(
                trigger_kind="take_profit",
                severity="info",
                obs_key=obs_key,
                title=title[:200],
                message_text=renderer(chain_as_of_ms) if render_message else "",
                digest=f"tp|{pos.symbol}|{_fmt_float(valuation.pnl_pct, 1)}",
                payload={
                    "trigger_kind": "take_profit",
                    "symbol": pos.symbol,
                    "pnl_pct": valuation.pnl_pct,
                    "pnl_basis_currency": valuation.pnl_basis_currency,
                    "unrealized_pnl_usd": valuation.unrealized_pnl_usd,
                    "unrealized_pnl_native": valuation.unrealized_pnl_native,
                    "threshold_pct": pos.take_profit_pct,
                },
                message_renderer=renderer,
            )
        )

    # 2. 止损（critical）
    if (
        price_ready
        and pnl_pct_dec is not None
        and pos.stop_loss_pct is not None
        and pos.stop_loss_pct.is_finite()
        and pnl_pct_dec <= -pos.stop_loss_pct
    ):
        title = (
            f"【期权持仓·止损告警】{pos.exchange.upper()} {pos.symbol} "
            f"盈亏率 {_fmt_float(valuation.pnl_pct, 2, signed=True)}%"
        )
        renderer = partial(
            _render_position_pnl_trigger_message,
            title=title,
            dir_label=dir_label,
            qty_text=qty_text,
            unit_text=unit_text,
            threshold_line=f"触发阈值：止损 <= -{_fmt_dec(pos.stop_loss_pct)}%",
            pnl_summary=_format_position_pnl_summary(pos, valuation),
            close_price_usd=valuation.close_price_usd,
            close_dir_label=close_dir_label,
            index_price_usd=valuation.index_price_usd,
            dte_hours=valuation.dte_hours,
            exchange=pos.exchange,
            settlement_type=pos.settlement_type,
        )
        outcomes.append(
            PositionTriggerOutcome(
                trigger_kind="stop_loss",
                severity="critical",
                obs_key=obs_key,
                title=title[:200],
                message_text=renderer(chain_as_of_ms) if render_message else "",
                digest=f"sl|{pos.symbol}|{_fmt_float(valuation.pnl_pct, 1)}",
                payload={
                    "trigger_kind": "stop_loss",
                    "symbol": pos.symbol,
                    "pnl_pct": valuation.pnl_pct,
                    "pnl_basis_currency": valuation.pnl_basis_currency,
                    "unrealized_pnl_usd": valuation.unrealized_pnl_usd,
                    "unrealized_pnl_native": valuation.unrealized_pnl_native,
                    "threshold_pct": pos.stop_loss_pct,
                },
                message_renderer=renderer,
            )
        )

    # 3. 实值 / 行权价临界风险（itm -> critical；at_strike / near_strike -> warn）
    if (
        pos.itm_alert_buffer_pct is not None
        and valuation.index_price_usd is not None
        and valuation.itm_status in ("itm", "at_strike", "near_strike")
    ):
        itm_severity: AlertSeverity = "critical" if valuation.itm_status == "itm" else "warn"
        status_cn = _ITM_STATUS_LABELS[valuation.itm_status]
        title = f"【期权持仓·实值风险】{pos.exchange.upper()} {pos.symbol} {status_cn}"
        renderer = partial(
            _render_position_itm_message,
            title=title,
            dir_label=dir_label,
            strike=pos.strike,
            index_price_usd=valuation.index_price_usd,
            status_cn=status_cn,
            distance_to_strike_pct=valuation.distance_to_strike_pct,
            buffer_pct=pos.itm_alert_buffer_pct,
            dte_hours=valuation.dte_hours,
            exchange=pos.exchange,
            settlement_type=pos.settlement_type,
        )
        outcomes.append(
            PositionTriggerOutcome(
                trigger_kind="itm_risk",
                severity=itm_severity,
                obs_key=obs_key,
                title=title[:200],
                message_text=renderer(chain_as_of_ms) if render_message else "",
                digest=f"itm|{pos.symbol}|{valuation.itm_status}",
                payload={
                    "trigger_kind": "itm_risk",
                    "symbol": pos.symbol,
                    "itm_status": valuation.itm_status,
                    "index_price_usd": valuation.index_price_usd,
                    "strike": pos.strike,
                    "distance_to_strike_pct": valuation.distance_to_strike_pct,
                    "buffer_pct": pos.itm_alert_buffer_pct,
                },
                message_renderer=renderer,
            )
        )

    # 4. 高 Delta 风险（warn）
    if (
        pos.max_abs_delta_alert is not None
        and valuation.abs_delta is not None
        and isfinite(valuation.abs_delta)
        and valuation.abs_delta >= pos.max_abs_delta_alert
    ):
        title = (
            f"【期权持仓·高 Delta】{pos.exchange.upper()} {pos.symbol} "
            f"|Delta|={_fmt_float(valuation.abs_delta, 3)}"
        )
        renderer = partial(
            _render_position_delta_message,
            title=title,
            dir_label=dir_label,
            strike=pos.strike,
            index_price_usd=valuation.index_price_usd,
            abs_delta=valuation.abs_delta,
            threshold=pos.max_abs_delta_alert,
            dte_hours=valuation.dte_hours,
            exchange=pos.exchange,
            settlement_type=pos.settlement_type,
        )
        outcomes.append(
            PositionTriggerOutcome(
                trigger_kind="high_delta",
                severity="warn",
                obs_key=obs_key,
                title=title[:200],
                message_text=renderer(chain_as_of_ms) if render_message else "",
                digest=f"delta|{pos.symbol}|{_fmt_float(valuation.abs_delta, 2)}",
                payload={
                    "trigger_kind": "high_delta",
                    "symbol": pos.symbol,
                    "abs_delta": valuation.abs_delta,
                    "threshold": pos.max_abs_delta_alert,
                },
                message_renderer=renderer,
            )
        )

    return outcomes


def plan_position_expiry_action(
    pos: OptionsPositionRecord,
    *,
    now_ms: int,
    render_message: bool = True,
) -> PositionExpiryAction | None:
    """纯本地时钟规划持仓到期终态或最紧迫到期里程碑提醒（零网络依赖）。"""
    if pos.status != "open":
        return None

    dir_label = _position_direction_label(pos)
    expiry_str = _format_utc8_time(pos.expiry_ms)
    qty_text = _fmt_dec_plain(pos.quantity_contracts)

    # 已过到期时刻：仅推进终态并按需发一次 expired，绝不补发历史 24h/4h 档位。
    if pos.expiry_ms <= now_ms:
        can_notify = (
            pos.alerts_enabled
            and not pos.alerts_config_corrupted
            and "expired" not in pos.dte_notified_hours
        )
        title = f"【期权持仓·已到期】{pos.exchange.upper()} {pos.symbol}"
        renderer = partial(
            _render_position_expired_message,
            title=title,
            dir_label=dir_label,
            strike=pos.strike,
            qty_text=qty_text,
            expiry_str=expiry_str,
            exchange=pos.exchange,
            settlement_type=pos.settlement_type,
        )
        return PositionExpiryAction(
            kind="expired",
            milestone_hours=None,
            notify=can_notify,
            severity="critical",
            trigger_kind="expired",
            title=title[:200],
            message_text=renderer(now_ms) if render_message else "",
            payload={
                "trigger_kind": "expired",
                "symbol": pos.symbol,
                "expiry_ms": pos.expiry_ms,
                "now_ms": now_ms,
            },
            message_renderer=renderer,
        )

    # 未到期：仅在开启提醒且配置完好时，选择当前已触达的最紧迫（最小小时）档位，防停机恢复补发轰炸。
    if (
        not pos.alerts_enabled
        or pos.alerts_config_corrupted
        or "expired" in pos.dte_notified_hours
        or not pos.remind_dte_hours
    ):
        return None

    remaining_ms = pos.expiry_ms - now_ms
    reached = [h for h in pos.remind_dte_hours if remaining_ms <= h * HOUR_MS]
    if not reached:
        return None

    min_h = min(reached)
    if min_h in pos.dte_notified_hours:
        return None

    rem_hours = remaining_ms / HOUR_MS
    severity: AlertSeverity = "critical" if min_h <= 4 else "warn"
    trigger_kind = f"dte_{min_h}h"
    title = f"【期权持仓·临近到期 {min_h}h】{pos.exchange.upper()} {pos.symbol}"
    renderer = partial(
        _render_position_dte_message,
        title=title,
        dir_label=dir_label,
        strike=pos.strike,
        qty_text=qty_text,
        expiry_ms=pos.expiry_ms,
        min_h=min_h,
        expiry_str=expiry_str,
        exchange=pos.exchange,
        settlement_type=pos.settlement_type,
    )
    return PositionExpiryAction(
        kind="dte_milestone",
        milestone_hours=min_h,
        notify=True,
        severity=severity,
        trigger_kind=trigger_kind,
        title=title[:200],
        message_text=renderer(now_ms) if render_message else "",
        payload={
            "trigger_kind": trigger_kind,
            "milestone_hours": min_h,
            "remaining_hours": round(rem_hours, 2),
            "symbol": pos.symbol,
            "expiry_ms": pos.expiry_ms,
        },
        message_renderer=renderer,
    )
