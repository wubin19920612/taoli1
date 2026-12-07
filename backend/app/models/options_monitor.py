"""期权雷达二期 M3（飞书监控告警与买卖持仓提醒）数据契约与校验模型。"""

from __future__ import annotations

import json
import math
import re
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    field_serializer,
    field_validator,
    model_validator,
)

from app.models.options_put import Amount, D

OPTIONS_MONITOR_SETTINGS_KEY = "options_radar_monitor"
MAX_ALERT_RULES = 40
MAX_OPEN_POSITIONS = 100
TEST_NOTIFY_COOLDOWN_SECONDS = 60
MAX_SQLITE_INT64 = (1 << 63) - 1
MAX_EVENT_PAYLOAD_BYTES = 8192
MAX_EVENT_PAYLOAD_DEPTH = 4
MAX_LIST_EVENTS_LIMIT = 100
SUPPORTED_EXCHANGES: tuple[str, ...] = ("binance", "okx")
SUPPORTED_UNDERLYINGS: tuple[str, ...] = ("BTC", "ETH")

SYMBOL_PATTERN = r"^[A-Za-z0-9._-]+$"
_DELIVERY_ERROR_CODE_RE = re.compile(r"^[A-Za-z0-9_.:-]{0,64}$")
_MAX_DECIMAL_TOTAL_DIGITS = 36
_MAX_DECIMAL_INT_DIGITS = 24
_MAX_DECIMAL_FRAC_DIGITS = 18
_MAX_JSON_FLOAT_EXP = 308
_MAX_JSON_INT_CHARS = 310

RuleExchange = Literal["binance", "okx", "both"]
PositionExchange = Literal["binance", "okx"]
Underlying = Literal["BTC", "ETH"]
OptionSide = Literal["PUT", "CALL"]
SettlementType = Literal["linear", "inverse"]
RegimeTarget = Literal["extreme_cheap", "cheap", "normal", "rich", "extreme_rich"]
RuleType = Literal[
    "regime_shift",
    "sell_put",
    "sell_call",
    "arb_cross",
    "arb_parity",
    "arb_calendar",
]
PositionStatus = Literal["open", "closed", "expired"]
PositionSide = Literal["short", "long"]
DeliveryStatus = Literal["shadow", "delivery_unknown", "sent", "failed"]
AlertSeverity = Literal["info", "warn", "critical"]
StateLevel = Literal["", "info", "warn", "critical"]
AlertSourceType = Literal["rule", "position", "test"]
AlertChannel = Literal["live", "shadow"]
FeeCurrency = Literal["USDT", "BTC", "ETH"]
ItmStatus = Literal["otm", "near_strike", "at_strike", "itm", "unknown"]
DteMilestone = int | Literal["expired"]

TimestampMs = Annotated[int, Field(gt=0, le=MAX_SQLITE_INT64)]
NonNegTimestampMs = Annotated[int, Field(ge=0, le=MAX_SQLITE_INT64)]
RevisionInt = Annotated[int, Field(ge=1, le=MAX_SQLITE_INT64)]

_BOTH_EXCHANGE_RULE_TYPES: frozenset[str] = frozenset({"regime_shift", "arb_cross"})
_SEVERITY_RANK: dict[str, int] = {"": 0, "info": 1, "warn": 2, "critical": 3}


def _normalize_lower(value: Any) -> Any:
    return value.strip().lower() if isinstance(value, str) else value


def _normalize_upper(value: Any) -> Any:
    return value.strip().upper() if isinstance(value, str) else value


def severity_rank(level: str) -> int:
    """返回告警严重度排序值（空字符串为 0，info < warn < critical）。"""
    return _SEVERITY_RANK.get(level, 0)


def decimal_to_str(val: Decimal) -> str:
    """校验有限性与位数/指数边界后，无损格式化为无科学计数法的十进制字符串。

    绝不调用受 Decimal 上下文精度影响的 `.normalize()`，也不产生科学计数法。
    """
    if not isinstance(val, Decimal) or not val.is_finite():
        raise ValueError("不允许非有限 Decimal")
    if val == 0:
        return "0"
    tup = val.as_tuple()
    assert isinstance(tup.exponent, int)
    digits = tup.digits
    exp = tup.exponent
    start = 0
    while start < len(digits) and digits[start] == 0:
        start += 1
    end = len(digits)
    while end > start and digits[end - 1] == 0:
        end -= 1
        exp += 1
    sig_len = end - start
    if sig_len == 0:
        return "0"
    int_digits = sig_len + exp
    frac_digits = max(0, -exp)
    if (
        sig_len > _MAX_DECIMAL_TOTAL_DIGITS
        or int_digits > _MAX_DECIMAL_INT_DIGITS
        or frac_digits > _MAX_DECIMAL_FRAC_DIGITS
    ):
        raise ValueError("Decimal 数值超出允许的位数或指数范围")
    text = format(val, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


_decimal_to_str = decimal_to_str
DecimalStr = Annotated[
    Decimal,
    PlainSerializer(decimal_to_str, return_type=str, when_used="json"),
]


def _assert_finite_tree(value: Any) -> None:
    """递归拒绝任意层级的 NaN / Inf，防止非有限浮点数混入动态字典。"""
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("参数中不允许包含 NaN 或 Inf")
    elif isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("参数中不允许包含非有限 Decimal")
    elif isinstance(value, dict):
        for v in value.values():
            _assert_finite_tree(v)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _assert_finite_tree(item)


def _assert_bounded_depth_and_finite(value: Any, *, depth: int) -> None:
    if depth > MAX_EVENT_PAYLOAD_DEPTH:
        raise ValueError(f"payload_json 嵌套深度不能超过 {MAX_EVENT_PAYLOAD_DEPTH} 层")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("payload_json 不允许包含 NaN 或 Inf")
    elif isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("payload_json 不允许包含非有限数值")
        if value != 0:
            adj = value.adjusted()
            if adj > _MAX_JSON_FLOAT_EXP or adj < -_MAX_JSON_FLOAT_EXP:
                raise ValueError("payload_json 数值指数超出允许范围")
            if not math.isfinite(float(value)):
                raise ValueError("payload_json 数值溢出为非有限浮点")
    elif isinstance(value, dict):
        for v in value.values():
            if isinstance(v, (dict, list)):
                _assert_bounded_depth_and_finite(v, depth=depth + 1)
            else:
                _assert_bounded_depth_and_finite(v, depth=depth)
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                _assert_bounded_depth_and_finite(item, depth=depth + 1)
            else:
                _assert_bounded_depth_and_finite(item, depth=depth)


def validate_event_payload_json(value: str) -> str:
    """限长、限深、有界 Decimal 解析并校验告警事件 payload_json（拦截 1e999/NaN/Inf）。"""
    if not isinstance(value, str):
        raise ValueError("payload_json 必须为字符串")  # noqa: TRY004
    if len(value.encode("utf-8")) > MAX_EVENT_PAYLOAD_BYTES:
        raise ValueError(f"payload_json UTF-8 字节数不能超过 {MAX_EVENT_PAYLOAD_BYTES}")

    def _reject_constant(token: str) -> Any:
        raise ValueError(f"payload_json 不允许包含非法常量: {token}")

    def _parse_bounded_float(token: str) -> Decimal:
        try:
            dec = Decimal(token)
        except InvalidOperation as exc:
            raise ValueError("payload_json 包含非法浮点字面量") from exc
        if not dec.is_finite():
            raise ValueError("payload_json 包含非有限数值")
        if dec != 0:
            adj = dec.adjusted()
            if adj > _MAX_JSON_FLOAT_EXP or adj < -_MAX_JSON_FLOAT_EXP:
                raise ValueError("payload_json 数值指数超出允许范围")
            if not math.isfinite(float(dec)):
                raise ValueError("payload_json 数值溢出为非有限浮点")
        return dec

    def _parse_bounded_int(token: str) -> int:
        digits_part = token.removeprefix("-")
        if len(digits_part) > _MAX_JSON_INT_CHARS:
            raise ValueError("payload_json 整数位数超出允许范围")
        return int(token)

    try:
        parsed = json.loads(
            value,
            parse_float=_parse_bounded_float,
            parse_int=_parse_bounded_int,
            parse_constant=_reject_constant,
        )
    except json.JSONDecodeError as exc:
        raise ValueError("payload_json 必须为合法 JSON 字符串") from exc
    if not isinstance(parsed, dict):
        raise ValueError("payload_json 根节点必须为 JSON 对象")  # noqa: TRY004
    _assert_bounded_depth_and_finite(parsed, depth=1)
    return value


def sanitize_delivery_error(raw: str) -> str:
    """将投递错误收敛为受控错误码，防止 webhook 密钥或原始响应落库。"""
    if not isinstance(raw, str):
        return "sanitized_error"
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if _DELIVERY_ERROR_CODE_RE.fullmatch(cleaned):
        return cleaned
    return "sanitized_error"


def _normalize_remind_dte_hours(value: Any) -> list[int]:
    if not isinstance(value, list):
        raise ValueError("remind_dte_hours 必须为整数列表")  # noqa: TRY004
    hours: set[int] = set()
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ValueError("到期提醒小时档位必须为整数")  # noqa: TRY004
        if not 1 <= item <= 720:
            raise ValueError("到期提醒小时档位须在 1 至 720 之间")
        hours.add(item)
    if len(hours) > 5:
        raise ValueError("到期提醒档位最多设置 5 档")
    return sorted(hours, reverse=True)


def validate_rule_exchange(rule_type: Any, exchange: RuleExchange) -> None:
    """校验规则类型与交易所范围的合法搭配。"""
    if not isinstance(rule_type, str):
        raise ValueError("rule_type 必须为字符串")  # noqa: TRY004
    if rule_type in _BOTH_EXCHANGE_RULE_TYPES:
        if exchange != "both":
            raise ValueError(f"规则类型 {rule_type} 必须使用 exchange='both'")
        return
    if exchange not in SUPPORTED_EXCHANGES:
        raise ValueError(f"规则类型 {rule_type} 仅支持单所 exchange ('binance' 或 'okx')")


def validate_position_settlement(exchange: PositionExchange, settlement_type: SettlementType) -> None:
    """校验交易所与结算类型搭配（Binance 仅 linear，OKX 仅 inverse）。"""
    if exchange == "binance" and settlement_type != "linear":
        raise ValueError("Binance 持仓必须使用 settlement_type='linear'")
    if exchange == "okx" and settlement_type != "inverse":
        raise ValueError("OKX 持仓必须使用 settlement_type='inverse'")


def validate_position_currency(
    exchange: PositionExchange,
    underlying: Underlying,
    currency: FeeCurrency,
    *,
    field_name: str = "entry_fee_currency",
) -> None:
    """校验持仓费用或平仓计价币种是否匹配交易所与标的。"""
    if exchange == "binance":
        if currency != "USDT":
            raise ValueError(f"Binance 持仓 {field_name} 必须为 'USDT'")
        return
    if currency not in ("USDT", underlying):
        raise ValueError(f"OKX {underlying} 持仓 {field_name} 仅支持 'USDT' 或 '{underlying}'")


def validate_position_pricing_and_currency(
    exchange: PositionExchange,
    settlement_type: SettlementType,
    underlying: Underlying,
    *,
    entry_native_price: Decimal | None,
    entry_fee_currency: FeeCurrency,
    close_price_currency: FeeCurrency | None = None,
) -> None:
    """统一校验持仓结算类型、原生价与费用/平仓计价币种约束（创建与 PATCH 共用）。"""
    validate_position_settlement(exchange, settlement_type)
    if exchange == "binance" and entry_native_price is not None:
        raise ValueError("Binance 线性持仓不允许填写 entry_native_price")
    validate_position_currency(
        exchange,
        underlying,
        entry_fee_currency,
        field_name="entry_fee_currency",
    )
    if close_price_currency is not None:
        validate_position_currency(
            exchange,
            underlying,
            close_price_currency,
            field_name="close_price_currency",
        )


def validate_take_profit_pct(
    position_side: PositionSide,
    take_profit_pct: Decimal | None,
) -> None:
    """校验止盈百分比上限（卖方占入场权利金上限 100%，买方上限 10000%）。"""
    if take_profit_pct is None:
        return
    if take_profit_pct <= 0:
        raise ValueError("take_profit_pct 须大于 0")
    if position_side == "short" and take_profit_pct > D(100):
        raise ValueError("卖方持仓 take_profit_pct 不能超过 100")
    if take_profit_pct > D(10000):
        raise ValueError("take_profit_pct 不能超过 10000")


def _decimal_to_json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return decimal_to_str(value)
    if isinstance(value, dict):
        return {k: _decimal_to_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decimal_to_json_value(v) for v in value]
    return value


class OptionsMonitorSettings(BaseModel):
    """期权雷达监控全局配置（持久化于 app_settings['options_radar_monitor']）。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    enabled: bool = True
    poll_interval_seconds: int = Field(default=60, ge=30, le=600)
    default_cooldown_minutes: int = Field(default=60, ge=5, le=1440)
    quiet_hours_enabled: bool = False
    quiet_start_hour_utc8: int = Field(default=0, ge=0, le=23)
    quiet_end_hour_utc8: int = Field(default=8, ge=0, le=23)
    quiet_allow_critical: bool = True
    max_notifications_per_cycle: int = Field(default=5, ge=1, le=20)
    retention_days: int = Field(default=30, ge=7, le=90)
    record_mobile: bool = True

    @model_validator(mode="after")
    def validate_quiet_hours(self) -> Self:
        if self.quiet_hours_enabled and self.quiet_start_hour_utc8 == self.quiet_end_hour_utc8:
            raise ValueError("静默起止小时不能相同")
        return self


def is_in_quiet_hours_utc8(settings: OptionsMonitorSettings, now_ms: int) -> bool:
    """判断给定毫秒时间戳是否落在 UTC+8 静默时段 `[start, end)` 内（支持跨午夜）。"""
    if not settings.quiet_hours_enabled:
        return False
    start = settings.quiet_start_hour_utc8
    end = settings.quiet_end_hour_utc8
    if start == end:
        return False
    utc8_hour = int(((now_ms // 1000) + 8 * 3600) % 86400 // 3600)
    if start < end:
        return start <= utc8_hour < end
    return utc8_hour >= start or utc8_hour < end


class RegimeShiftRuleParams(BaseModel):
    """市场波动率档位 / IVR 异动规则参数。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    target_regimes: list[RegimeTarget] = Field(default_factory=list)
    min_ivr_pct: float | None = Field(default=None, ge=0, le=100)
    max_ivr_pct: float | None = Field(default=None, ge=0, le=100)
    trigger_on_change_only: bool = False

    @field_validator("target_regimes")
    @classmethod
    def deduplicate_regimes(cls, value: list[RegimeTarget]) -> list[RegimeTarget]:
        return list(dict.fromkeys(value))

    @model_validator(mode="after")
    def validate_conditions(self) -> Self:
        if not self.target_regimes and self.min_ivr_pct is None and self.max_ivr_pct is None:
            raise ValueError("至少需要设置 target_regimes、min_ivr_pct 或 max_ivr_pct 中的一项")
        if (
            self.min_ivr_pct is not None
            and self.max_ivr_pct is not None
            and self.min_ivr_pct > self.max_ivr_pct
        ):
            raise ValueError("min_ivr_pct 不能大于 max_ivr_pct")
        return self


class SellPutRuleParams(BaseModel):
    """卖 Put 机会监控规则参数。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    target_buy_price: Amount | None = None
    min_net_apr_pct: Amount = Field(default=D(15), le=10000)
    min_dte_days: float = Field(default=5, ge=0, le=3650)
    max_dte_days: float = Field(default=45, gt=0, le=3650)
    min_abs_delta: float = Field(default=0.10, ge=0, le=1)
    max_abs_delta: float = Field(default=0.35, ge=0, le=1)
    max_spread_pct: Amount = Field(default=D(8), le=100)
    otm_only: bool = True
    capital_usdt: Amount = Field(default=D(50000), gt=0)

    @model_validator(mode="after")
    def validate_ranges(self) -> Self:
        if self.min_dte_days > self.max_dte_days:
            raise ValueError("期限下限不能大于上限")
        if self.min_abs_delta > self.max_abs_delta:
            raise ValueError("绝对 Delta 下限不能大于上限")
        if self.target_buy_price is not None and self.target_buy_price <= 0:
            raise ValueError("target_buy_price 须为正数")
        return self


class SellCallRuleParams(BaseModel):
    """备兑卖 Call 机会监控规则参数。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    holding_cost_usd: Amount | None = None
    min_net_apr_pct: Amount = Field(default=D(12), le=10000)
    min_dte_days: float = Field(default=5, ge=0, le=3650)
    max_dte_days: float = Field(default=45, gt=0, le=3650)
    min_abs_delta: float = Field(default=0.10, ge=0, le=1)
    max_abs_delta: float = Field(default=0.35, ge=0, le=1)
    max_spread_pct: Amount = Field(default=D(8), le=100)
    otm_only: bool = True
    holding_coin_qty: Amount = Field(default=D(1), gt=0)

    @model_validator(mode="after")
    def validate_ranges(self) -> Self:
        if self.min_dte_days > self.max_dte_days:
            raise ValueError("期限下限不能大于上限")
        if self.min_abs_delta > self.max_abs_delta:
            raise ValueError("绝对 Delta 下限不能大于上限")
        if self.holding_cost_usd is not None and self.holding_cost_usd <= 0:
            raise ValueError("holding_cost_usd 须为正数")
        return self


class ArbCrossRuleParams(BaseModel):
    """跨所同合约套利监控规则参数。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    side: OptionSide | None = None
    direction: Literal["both", "sell_binance_buy_okx", "sell_okx_buy_binance"] = "both"
    min_spot_hedged_edge_usd: Decimal = Field(
        default=D(10),
        gt=0,
        le=D(100000),
        max_digits=24,
        decimal_places=12,
    )
    max_coin_exposure: Amount = Field(default=D("0.25"), le=10)
    max_abs_delta: float = Field(default=0.65, gt=0, le=1)
    max_spread_pct: Amount = Field(default=D(15), le=100)
    min_dte_days: float = Field(default=1, ge=0, le=3650)
    max_dte_days: float = Field(default=180, gt=0, le=3650)

    @field_validator("side", mode="before")
    @classmethod
    def normalize_side(cls, value: Any) -> Any:
        return _normalize_upper(value) if value is not None else None

    @model_validator(mode="after")
    def validate_ranges(self) -> Self:
        if self.min_dte_days > self.max_dte_days:
            raise ValueError("期限下限不能大于上限")
        return self


class ArbParityRuleParams(BaseModel):
    """平价合成永续基差监控规则参数。

    `match_mode="all"` 表示所有已填写门槛须同时满足；
    `match_mode="any"` 表示任意一个已填写门槛满足即触发。
    """

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    min_basis_net_apr_pct: Decimal | None = Field(
        default=D(5),
        ge=D("-100"),
        le=D(1000),
        max_digits=24,
        decimal_places=12,
    )
    min_combined_ref_apr_pct: float | None = Field(default=None, ge=-100, le=1000)
    match_mode: Literal["all", "any"] = "all"
    min_dte_days: float = Field(default=1, ge=0, le=3650)
    max_dte_days: float = Field(default=180, gt=0, le=3650)
    max_moneyness_pct: Amount = Field(default=D(12), gt=0, le=50)
    max_spread_pct: Amount = Field(default=D(10), le=100)

    @model_validator(mode="after")
    def validate_thresholds(self) -> Self:
        if self.min_basis_net_apr_pct is None and self.min_combined_ref_apr_pct is None:
            raise ValueError(
                "min_basis_net_apr_pct 与 min_combined_ref_apr_pct 至少需要设置一个门槛"
            )
        if self.min_dte_days > self.max_dte_days:
            raise ValueError("期限下限不能大于上限")
        return self


class ArbCalendarRuleParams(BaseModel):
    """日历倒挂监控规则参数。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    side: OptionSide | None = None
    min_iv_spread_pts: float = Field(default=0.05, ge=0, le=5)
    require_entry_credit: bool = False
    min_vol_crush_dn5_usd: Decimal | None = Field(
        default=None,
        ge=D("-100000"),
        le=D(100000),
        max_digits=24,
        decimal_places=12,
    )
    near_min_dte_days: float = Field(default=2, ge=0, le=3650)
    near_max_dte_days: float = Field(default=21, gt=0, le=3650)
    far_min_dte_days: float = Field(default=14, gt=0, le=3650)
    far_max_dte_days: float = Field(default=90, gt=0, le=3650)
    min_dte_gap_days: float = Field(default=7, gt=0, le=3650)
    max_moneyness_pct: Amount = Field(default=D(15), gt=0, le=50)
    max_spread_pct: Amount = Field(default=D(12), le=100)

    @field_validator("side", mode="before")
    @classmethod
    def normalize_side(cls, value: Any) -> Any:
        return _normalize_upper(value) if value is not None else None

    @model_validator(mode="after")
    def validate_ranges(self) -> Self:
        if self.near_min_dte_days > self.near_max_dte_days:
            raise ValueError("近月期限下限不能大于上限")
        if self.far_min_dte_days > self.far_max_dte_days:
            raise ValueError("远月期限下限不能大于上限")
        if self.far_max_dte_days - self.near_min_dte_days < self.min_dte_gap_days:
            raise ValueError("远月期限上限与近月期限下限之差不能小于最小期限间隔")
        return self


RuleParams = (
    RegimeShiftRuleParams
    | SellPutRuleParams
    | SellCallRuleParams
    | ArbCrossRuleParams
    | ArbParityRuleParams
    | ArbCalendarRuleParams
)

RULE_PARAMS_MODEL_MAP: dict[RuleType, type[BaseModel]] = {
    "regime_shift": RegimeShiftRuleParams,
    "sell_put": SellPutRuleParams,
    "sell_call": SellCallRuleParams,
    "arb_cross": ArbCrossRuleParams,
    "arb_parity": ArbParityRuleParams,
    "arb_calendar": ArbCalendarRuleParams,
}


def parse_rule_params(rule_type: Any, raw: dict[str, Any] | BaseModel) -> RuleParams:
    """按规则类型解析并强校验对应参数模型，拒绝无关或矛盾字段。"""
    if not isinstance(rule_type, str):
        raise ValueError("rule_type 必须为字符串")  # noqa: TRY004
    model_cls = RULE_PARAMS_MODEL_MAP.get(rule_type)  # type: ignore[arg-type]
    if model_cls is None:
        raise ValueError(f"不支持的规则类型: {rule_type}")
    if isinstance(raw, BaseModel):
        if not isinstance(raw, model_cls):
            raise ValueError(  # noqa: TRY004
                f"规则类型 {rule_type} 需要 {model_cls.__name__}，实际为 {type(raw).__name__}"
            )
        return model_cls.model_validate(raw.model_dump())  # type: ignore[return-value]
    if not isinstance(raw, dict):
        raise ValueError("规则参数必须为字典对象")  # noqa: TRY004
    _assert_finite_tree(raw)
    return model_cls.model_validate(raw)  # type: ignore[return-value]


class OptionsAlertRuleCreate(BaseModel):
    """新建期权监控规则入参。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    name: str = Field(min_length=1, max_length=80)
    rule_type: RuleType
    enabled: bool = True
    exchange: RuleExchange
    underlying: Underlying
    params: RuleParams
    cooldown_minutes: int = Field(default=60, ge=5, le=1440)
    confirm_hits: int = Field(default=2, ge=1, le=10)

    @model_validator(mode="before")
    @classmethod
    def prepare_typed_params(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        rule_type = data.get("rule_type")
        if not isinstance(rule_type, str) or rule_type not in RULE_PARAMS_MODEL_MAP:
            return data
        copied = dict(data)
        raw_params = copied.get("params", {}) if "params" in copied else {}
        if raw_params is None:
            raise ValueError("params 不能为空")
        copied["params"] = parse_rule_params(rule_type, raw_params)
        return copied

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("规则名称不能为空")
        return cleaned

    @field_validator("exchange", mode="before")
    @classmethod
    def normalize_exchange(cls, value: Any) -> Any:
        return _normalize_lower(value)

    @field_validator("underlying", mode="before")
    @classmethod
    def normalize_underlying(cls, value: Any) -> Any:
        return _normalize_upper(value)

    @model_validator(mode="after")
    def validate_rule_consistency(self) -> Self:
        validate_rule_exchange(self.rule_type, self.exchange)
        expected_cls = RULE_PARAMS_MODEL_MAP[self.rule_type]
        if not isinstance(self.params, expected_cls):
            raise ValueError(f"规则类型 {self.rule_type} 与参数类型不匹配")  # noqa: TRY004
        return self


class OptionsAlertRuleUpdate(BaseModel):
    """局部更新期权监控规则入参（rule_type 创建后不可变更）。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    expected_revision: RevisionInt | None = None
    name: str | None = Field(default=None, min_length=1, max_length=80)
    enabled: bool | None = None
    exchange: RuleExchange | None = None
    underlying: Underlying | None = None
    params: dict[str, Any] | RuleParams | None = None
    cooldown_minutes: int | None = Field(default=None, ge=5, le=1440)
    confirm_hits: int | None = Field(default=None, ge=1, le=10)

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("规则名称不能为空")
        return cleaned

    @field_validator("exchange", mode="before")
    @classmethod
    def normalize_exchange(cls, value: Any) -> Any:
        return _normalize_lower(value) if value is not None else None

    @field_validator("underlying", mode="before")
    @classmethod
    def normalize_underlying(cls, value: Any) -> Any:
        return _normalize_upper(value) if value is not None else None

    @field_validator("params")
    @classmethod
    def validate_params_finite(cls, value: dict[str, Any] | RuleParams | None) -> Any:
        if isinstance(value, dict):
            _assert_finite_tree(value)
        return value


class OptionsAlertRuleRecord(BaseModel):
    """持久化与接口展示的期权监控规则记录。"""

    model_config = ConfigDict(allow_inf_nan=False)

    id: str
    name: str
    rule_type: RuleType
    enabled: bool
    exchange: RuleExchange
    underlying: Underlying
    params: RuleParams
    cooldown_minutes: int
    confirm_hits: int
    revision: RevisionInt
    created_at_ms: TimestampMs
    updated_at_ms: TimestampMs

    @model_validator(mode="before")
    @classmethod
    def coerce_typed_params(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        rule_type = data.get("rule_type")
        if isinstance(rule_type, str) and rule_type in RULE_PARAMS_MODEL_MAP and "params" in data:
            copied = dict(data)
            copied["params"] = parse_rule_params(rule_type, copied["params"])
            return copied
        return data

    @field_serializer("params", when_used="json")
    def serialize_params_json(self, value: RuleParams) -> dict[str, Any]:
        return _decimal_to_json_value(value.model_dump())


class OptionsPositionCreate(BaseModel):
    """新建手工登记期权持仓入参。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    exchange: PositionExchange
    underlying: Underlying
    symbol: Annotated[str, Field(min_length=1, max_length=80, pattern=SYMBOL_PATTERN)]
    side: OptionSide
    position_side: PositionSide
    strike: Amount = Field(gt=0)
    expiry_ms: TimestampMs
    unit: Amount = Field(gt=0)
    settlement_type: SettlementType
    quantity_contracts: Amount = Field(gt=0)
    entry_price_usd: Amount = Field(gt=0)
    entry_native_price: Amount | None = Field(default=None, gt=0)
    entry_fee_amount: Amount = D(0)
    entry_fee_currency: FeeCurrency = "USDT"
    opened_at_ms: TimestampMs | None = None
    notes: str = Field(default="", max_length=500)
    alerts_enabled: bool = True
    cooldown_minutes: int = Field(default=120, ge=5, le=1440)
    remind_dte_hours: list[int] = Field(default_factory=lambda: [24, 4])
    take_profit_pct: Amount | None = Field(default=None, gt=0, le=10000)
    stop_loss_pct: Amount | None = Field(default=None, gt=0, le=10000)
    itm_alert_buffer_pct: Amount | None = Field(default=None, ge=0, le=50)
    max_abs_delta_alert: float | None = Field(default=None, gt=0, le=1)

    @model_validator(mode="before")
    @classmethod
    def infer_default_settlement(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        copied = dict(data)
        if copied.get("settlement_type") is None and isinstance(copied.get("exchange"), str):
            ex = copied["exchange"].strip().lower()
            if ex == "binance":
                copied["settlement_type"] = "linear"
            elif ex == "okx":
                copied["settlement_type"] = "inverse"
        return copied

    @field_validator("exchange", "position_side", "settlement_type", mode="before")
    @classmethod
    def normalize_lower_fields(cls, value: Any) -> Any:
        return _normalize_lower(value)

    @field_validator("underlying", "side", "entry_fee_currency", mode="before")
    @classmethod
    def normalize_upper_fields(cls, value: Any) -> Any:
        return _normalize_upper(value)

    @field_validator("remind_dte_hours", mode="before")
    @classmethod
    def validate_remind_hours(cls, value: Any) -> list[int]:
        return _normalize_remind_dte_hours(value)

    @model_validator(mode="after")
    def validate_cross_fields(self) -> Self:
        validate_position_pricing_and_currency(
            self.exchange,
            self.settlement_type,
            self.underlying,
            entry_native_price=self.entry_native_price,
            entry_fee_currency=self.entry_fee_currency,
        )
        validate_take_profit_pct(self.position_side, self.take_profit_pct)
        if self.opened_at_ms is not None and self.opened_at_ms > self.expiry_ms:
            raise ValueError("opened_at_ms 不能晚于 expiry_ms")
        return self


class OptionsPositionUpdate(BaseModel):
    """局部更新活跃持仓入参（仅支持 status='open' 的持仓）。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    expected_revision: RevisionInt | None = None
    quantity_contracts: Amount | None = Field(default=None, gt=0)
    entry_price_usd: Amount | None = Field(default=None, gt=0)
    entry_native_price: Amount | None = Field(default=None, gt=0)
    entry_fee_amount: Amount | None = None
    entry_fee_currency: FeeCurrency | None = None
    notes: str | None = Field(default=None, max_length=500)
    alerts_enabled: bool | None = None
    cooldown_minutes: int | None = Field(default=None, ge=5, le=1440)
    remind_dte_hours: list[int] | None = None
    take_profit_pct: Amount | None = Field(default=None, gt=0, le=10000)
    stop_loss_pct: Amount | None = Field(default=None, gt=0, le=10000)
    itm_alert_buffer_pct: Amount | None = Field(default=None, ge=0, le=50)
    max_abs_delta_alert: float | None = Field(default=None, gt=0, le=1)

    @field_validator("entry_fee_currency", mode="before")
    @classmethod
    def normalize_currency(cls, value: Any) -> Any:
        return _normalize_upper(value) if value is not None else None

    @field_validator("remind_dte_hours", mode="before")
    @classmethod
    def validate_remind_hours(cls, value: Any) -> list[int] | None:
        if value is None:
            return None
        return _normalize_remind_dte_hours(value)


class OptionsPositionCloseRequest(BaseModel):
    """整笔手动平仓请求入参（支持归零作废平仓，同参数重试幂等）。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    expected_revision: RevisionInt | None = None
    close_price: Amount
    close_price_currency: FeeCurrency
    close_fee_amount: Amount | None = None
    close_fee_known: bool = False
    closed_at_ms: TimestampMs | None = None
    notes: str | None = Field(default=None, max_length=500)

    @field_validator("close_price_currency", mode="before")
    @classmethod
    def normalize_currency(cls, value: Any) -> Any:
        return _normalize_upper(value)

    @model_validator(mode="after")
    def validate_close_fee_combination(self) -> Self:
        if self.close_fee_known and self.close_fee_amount is None:
            raise ValueError("close_fee_known 为 True 时必须提供 close_fee_amount")
        if not self.close_fee_known and self.close_fee_amount is not None:
            raise ValueError("close_fee_known 为 False 时 close_fee_amount 必须为空")
        return self


class OptionsPositionValuation(BaseModel):
    """单笔持仓实时盯市与风控估值结果（一档最优价口径，整仓深度未知）。"""

    model_config = ConfigDict(allow_inf_nan=False)

    quote_available: bool = False
    valuation_basis: str = "unavailable"
    pnl_basis_currency: str = "unknown"
    close_price_usd: DecimalStr | None = None
    close_native_price: DecimalStr | None = None
    index_price_usd: DecimalStr | None = None
    unrealized_pnl_usd: DecimalStr | None = None
    unrealized_pnl_native: DecimalStr | None = None
    pnl_pct: float | None = None
    dte_hours: float
    distance_to_strike_pct: float | None = None
    itm_status: ItmStatus = "unknown"
    abs_delta: float | None = None
    quote_as_of_ms: TimestampMs | None = None
    stale: bool = False
    warnings: list[str] = Field(default_factory=list)


class OptionsPositionRecord(BaseModel):
    """持久化与接口展示的期权持仓记录。"""

    model_config = ConfigDict(allow_inf_nan=False)

    id: str
    status: PositionStatus
    exchange: PositionExchange
    underlying: Underlying
    symbol: str
    side: OptionSide
    position_side: PositionSide
    strike: DecimalStr
    expiry_ms: TimestampMs
    unit: DecimalStr
    settlement_type: SettlementType
    contract_verified: bool
    quantity_contracts: DecimalStr
    entry_price_usd: DecimalStr
    entry_native_price: DecimalStr | None = None
    entry_fee_amount: DecimalStr = D(0)
    entry_fee_currency: FeeCurrency = "USDT"
    opened_at_ms: TimestampMs
    notes: str = ""
    alerts_enabled: bool = True
    alerts_config_corrupted: bool = False
    cooldown_minutes: int = 120
    remind_dte_hours: list[int] = Field(default_factory=lambda: [24, 4])
    dte_notified_hours: list[DteMilestone] = Field(default_factory=list)
    take_profit_pct: DecimalStr | None = None
    stop_loss_pct: DecimalStr | None = None
    itm_alert_buffer_pct: DecimalStr | None = None
    max_abs_delta_alert: float | None = None
    closed_at_ms: TimestampMs | None = None
    close_price: DecimalStr | None = None
    close_price_currency: FeeCurrency | None = None
    close_fee_amount: DecimalStr | None = None
    close_fee_known: bool = False
    revision: RevisionInt = 1
    created_at_ms: TimestampMs
    updated_at_ms: TimestampMs
    valuation: OptionsPositionValuation | None = None


class OptionsMonitorStateRecord(BaseModel):
    """防抖命中、观察指纹与双冷却（live / shadow）状态记录。"""

    model_config = ConfigDict(allow_inf_nan=False, frozen=True)

    state_key: str
    hit_streak: int = Field(default=0, ge=0)
    last_obs_key: str = ""
    last_level: StateLevel = ""
    last_digest: str = ""
    last_live_at_ms: NonNegTimestampMs = 0
    live_cooldown_until_ms: NonNegTimestampMs = 0
    last_shadow_at_ms: NonNegTimestampMs = 0
    shadow_cooldown_until_ms: NonNegTimestampMs = 0
    state_version: RevisionInt = 1
    updated_at_ms: NonNegTimestampMs = 0


class OptionsAlertEventCreate(BaseModel):
    """待幂等写入 options_alert_events 的告警事件入参。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    event_key: str = Field(min_length=1, max_length=256)
    source_type: AlertSourceType
    source_id: str = Field(min_length=1, max_length=128)
    trigger_kind: str = Field(min_length=1, max_length=64)
    severity: AlertSeverity
    exchange: str = Field(default="", max_length=32)
    underlying: str = Field(default="", max_length=16)
    symbol: str = Field(default="", max_length=80)
    title: str = Field(min_length=1, max_length=200)
    message_text: str = Field(min_length=1, max_length=4000)
    payload_json: str = "{}"
    delivery_status: DeliveryStatus
    delivery_error: str = ""
    created_at_ms: TimestampMs
    delivered_at_ms: TimestampMs | None = None

    @field_validator("payload_json")
    @classmethod
    def validate_payload(cls, value: str) -> str:
        return validate_event_payload_json(value)

    @field_validator("delivery_error")
    @classmethod
    def sanitize_error_code(cls, value: str) -> str:
        return sanitize_delivery_error(value)

    @model_validator(mode="after")
    def validate_delivery_state_combination(self) -> Self:
        if self.delivery_status == "shadow":
            if self.delivery_error != "" or self.delivered_at_ms is not None:
                raise ValueError("shadow 事件必须满足 delivery_error='' 且 delivered_at_ms=None")
        elif self.delivery_status == "delivery_unknown":
            if self.delivered_at_ms is not None:
                raise ValueError("delivery_unknown 事件不允许填写 delivered_at_ms")
        elif self.delivery_status == "sent":
            if self.delivered_at_ms is None or self.delivery_error != "":
                raise ValueError("sent 事件必须填写 delivered_at_ms 且 delivery_error=''")
        elif self.delivery_status == "failed" and (
            self.delivery_error == "" or self.delivered_at_ms is not None
        ):
            raise ValueError("failed 事件必须填写非空 delivery_error 且 delivered_at_ms=None")
        return self


class OptionsAlertEventRecord(BaseModel):
    """持久化与接口展示的期权监控告警事件记录。"""

    model_config = ConfigDict(allow_inf_nan=False)

    id: int
    event_key: str
    source_type: AlertSourceType
    source_id: str
    trigger_kind: str
    severity: AlertSeverity
    exchange: str = ""
    underlying: str = ""
    symbol: str = ""
    title: str
    message_text: str
    payload_json: str = "{}"
    delivery_status: DeliveryStatus
    delivery_error: str = ""
    created_at_ms: TimestampMs
    delivered_at_ms: TimestampMs | None = None

    @field_validator("payload_json")
    @classmethod
    def validate_payload(cls, value: str) -> str:
        return validate_event_payload_json(value)


class OptionsMonitorStatusResponse(BaseModel):
    """期权雷达监控总览与投递健康状态响应。"""

    model_config = ConfigDict(allow_inf_nan=False)

    env_monitor_enabled: bool = False
    env_notify_enabled: bool = False
    feishu_live_send_enabled: bool = False
    feishu_webhook_configured: bool = False
    effective_mode: Literal["disabled", "shadow", "live"] = "disabled"
    running: bool = False
    in_quiet_hours: bool = False
    settings: OptionsMonitorSettings = Field(default_factory=OptionsMonitorSettings)
    rules_total: int = 0
    rules_enabled: int = 0
    positions_open: int = 0
    positions_total: int = 0
    delivery_unknown_count: int = 0
    last_sent_at_ms: TimestampMs | None = None
    last_cycle_started_at_ms: TimestampMs | None = None
    last_cycle_finished_at_ms: TimestampMs | None = None
    last_cycle_ok: bool | None = None
    last_cycle_error: str | None = None
    test_notify_cooldown_remaining_seconds: int = 0


class OptionsTestNotifyResponse(BaseModel):
    """手动触发飞书测试通知接口响应。"""

    model_config = ConfigDict(allow_inf_nan=False)

    ok: bool
    delivery_status: DeliveryStatus
    event_id: int | None = None
    message: str = ""
    cooldown_remaining_seconds: int = 0
