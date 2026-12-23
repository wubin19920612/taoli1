"""跨所变盘哨兵（Arb Sentinel）持久化与请求模型。"""
from __future__ import annotations

from datetime import UTC, datetime
import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

MAX_ARB_SENTINEL_SYMBOLS = 20
ARB_SENTINEL_SETTINGS_KEY = "arb_sentinel_watch_v1"
RadarP0Mode = Literal["actionable_only", "p1_only", "all"]
DEFAULT_RADAR_P0_MODE: RadarP0Mode = "actionable_only"
_VALID_RADAR_P0_MODES = frozenset({"actionable_only", "p1_only", "all"})

# 复用与 trade_availability.py 一致的显式倍率规则：严禁裸剥 'K' 防 KAVA → AVA 串台
SENTINEL_MULTIPLIER_PREFIX_RE = re.compile(
    r"^(?:1000000|100000|10000|1000|100|10|1M)(?=[A-Z]{2,})"
)
SENTINEL_EXPLICIT_K_ALIAS_MAP: dict[str, str] = {
    "KPEPE": "PEPE",
    "KBONK": "BONK",
    "KSHIB": "SHIB",
    "KFLOKI": "FLOKI",
    "KLUNC": "LUNC",
    "KNEIRO": "NEIRO",
    "KDOGS": "DOGS",
}
_VALID_SENTINEL_BASE_RE = re.compile(r"^[A-Z0-9]{1,24}$")
_QUOTE_SUFFIXES = (
    "-USDT-SWAP",
    "-USDC-SWAP",
    "_USDT_SWAP",
    "_USDC_SWAP",
    "_USDT",
    "-USDT",
    "/USDT",
    "_USDC",
    "-USDC",
    "/USDC",
    "USDT",
    "USDC",
)
_DISALLOWED_BASES = frozenset({"USDT", "USDC", "USD"})


def extract_multiplier_base(raw_base: str) -> tuple[str, float]:
    """提取单币规范名与价格倍率因子（如 1000PEPE -> ('PEPE', 1000.0)，KAVA -> ('KAVA', 1.0)）。"""
    cleaned = raw_base.strip().upper()
    if not cleaned:
        return "", 1.0
    if cleaned in SENTINEL_EXPLICIT_K_ALIAS_MAP:
        return SENTINEL_EXPLICIT_K_ALIAS_MAP[cleaned], 1000.0
    match = SENTINEL_MULTIPLIER_PREFIX_RE.match(cleaned)
    if match:
        prefix = match.group(0)
        factor = 1_000_000.0 if prefix == "1M" else float(prefix)
        return cleaned[len(prefix) :], factor
    return cleaned, 1.0


def strip_quote_suffix(raw: str) -> str:
    """剥离常见 USDT/USDC 永续或现货报价后缀，保留原始倍率前缀（如 1000PEPE-USDT-SWAP -> 1000PEPE）。"""
    text = raw.strip().upper()
    for sep in _QUOTE_SUFFIXES:
        if text.endswith(sep) and len(text) > len(sep):
            return text[: -len(sep)]
    return text


def normalize_sentinel_symbol(raw: str) -> str:
    """将任意用户输入（如 INIT / INITUSDT / 1000PEPE-USDT-SWAP / kPEPE）归一为单币基础符号。"""
    if not isinstance(raw, str):
        raise ValueError("币种符号必须为字符串")
    text = raw.strip().upper()
    if not text or any(ch in text for ch in ("*", ":", " ", "\t", "\n", "\r")):
        raise ValueError(f"非法币种符号: {raw!r}")
    text = strip_quote_suffix(text)
    # 剥离常见分隔符后若仍含非法字符直接拒收
    if any(ch in text for ch in ("-", "_", "/")):
        raise ValueError(f"非法币种符号: {raw!r}")
    base, _ = extract_multiplier_base(text)
    if not base or base in _DISALLOWED_BASES or not _VALID_SENTINEL_BASE_RE.fullmatch(base):
        raise ValueError(f"非法币种符号: {raw!r}")
    return base


class ArbSentinelConfig(BaseModel):
    """6 路变盘哨兵可调阈值配置（全字段有限数护栏）。"""

    weight_drop_pct: float = Field(default=5.0, ge=0.5, le=50.0, allow_inf_nan=False)
    spot_warn_drop_pct: float = Field(default=10.0, ge=1.0, le=80.0, allow_inf_nan=False)
    spot_crash_drop_pct: float = Field(default=17.0, ge=2.0, le=90.0, allow_inf_nan=False)
    spot_5m_crash_pct: float = Field(default=10.0, ge=1.0, le=80.0, allow_inf_nan=False)
    spot_squeeze_pct: float = Field(default=15.0, ge=2.0, le=200.0, allow_inf_nan=False)
    snipe_max_spread_pct: float = Field(default=4.0, ge=0.2, le=30.0, allow_inf_nan=False)
    spread_rush_3m_pct: float = Field(default=2.5, ge=0.5, le=30.0, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_spot_thresholds(self) -> "ArbSentinelConfig":
        if self.spot_crash_drop_pct < self.spot_warn_drop_pct:
            raise ValueError("崩盘回落阈值不能低于预警回落阈值")
        return self


class ArbSentinelWatchItem(BaseModel):
    """单币种持久化盯盘配置与孤岛基线。"""

    symbol: str
    enabled: bool = True
    config: ArbSentinelConfig = Field(default_factory=ArbSentinelConfig)
    persisted_isolated_spots: dict[str, float] = Field(default_factory=dict)
    baseline_epoch: int = Field(default=0, ge=0)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("symbol", mode="before")
    @classmethod
    def _norm_symbol(cls, value: Any) -> str:
        return normalize_sentinel_symbol(value)

    @field_validator("persisted_isolated_spots", mode="before")
    @classmethod
    def _clean_isolated_spots(cls, value: Any) -> dict[str, float]:
        if not isinstance(value, dict):
            return {}
        out: dict[str, float] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                continue
            ex = k.strip().lower()
            if not ex:
                continue
            try:
                px = float(v)
            except (TypeError, ValueError):
                continue
            if px > 0 and px == px and px != float("inf"):
                out[ex] = px
        return out

    @field_validator("created_at", "updated_at")
    @classmethod
    def _ensure_utc(cls, value: datetime) -> datetime:
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class ArbSentinelWatchStore(BaseModel):
    """落库于 app_settings['arb_sentinel_watch_v1'] 的全部哨兵盯盘集合（向后兼容 v1 JSON）。"""

    version: int = 1
    radar_enabled: bool = True
    radar_p0_mode: RadarP0Mode = DEFAULT_RADAR_P0_MODE
    items: dict[str, ArbSentinelWatchItem] = Field(default_factory=dict)

    @field_validator("radar_p0_mode", mode="before")
    @classmethod
    def _clean_radar_p0_mode(cls, value: Any) -> RadarP0Mode:
        if isinstance(value, str):
            norm = value.strip().lower()
            if norm in _VALID_RADAR_P0_MODES:
                return norm  # type: ignore[return-value]
        return DEFAULT_RADAR_P0_MODE

    @field_validator("items", mode="before")
    @classmethod
    def _norm_items(cls, value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            return {}
        normalized: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                continue
            try:
                sym = normalize_sentinel_symbol(k)
            except ValueError:
                continue
            if isinstance(v, dict):
                item = dict(v)
                item["symbol"] = sym
                normalized[sym] = item
            elif isinstance(v, ArbSentinelWatchItem):
                normalized[sym] = v
        return normalized


class ArbSentinelUpsertRequest(BaseModel):
    """POST /api/triage/sentinels 请求体（支持全量或局部阈值覆盖与基线重置）。"""

    symbol: str = Field(min_length=1, max_length=40)
    enabled: bool = True
    reset_baseline: bool = False
    weight_drop_pct: float | None = Field(default=None, ge=0.5, le=50.0, allow_inf_nan=False)
    spot_warn_drop_pct: float | None = Field(default=None, ge=1.0, le=80.0, allow_inf_nan=False)
    spot_crash_drop_pct: float | None = Field(default=None, ge=2.0, le=90.0, allow_inf_nan=False)
    spot_5m_crash_pct: float | None = Field(default=None, ge=1.0, le=80.0, allow_inf_nan=False)
    spot_squeeze_pct: float | None = Field(default=None, ge=2.0, le=200.0, allow_inf_nan=False)
    snipe_max_spread_pct: float | None = Field(default=None, ge=0.2, le=30.0, allow_inf_nan=False)
    spread_rush_3m_pct: float | None = Field(default=None, ge=0.5, le=30.0, allow_inf_nan=False)

    def build_config(self, existing: ArbSentinelConfig | None = None) -> ArbSentinelConfig:
        base = existing.model_dump() if existing is not None else ArbSentinelConfig().model_dump()
        for field_name in (
            "weight_drop_pct",
            "spot_warn_drop_pct",
            "spot_crash_drop_pct",
            "spot_5m_crash_pct",
            "spot_squeeze_pct",
            "snipe_max_spread_pct",
            "spread_rush_3m_pct",
        ):
            val = getattr(self, field_name)
            if val is not None:
                base[field_name] = val
        return ArbSentinelConfig.model_validate(base)


class ArbSentinelRadarSettingsRequest(BaseModel):
    """POST /api/triage/sentinels/radar/settings 请求体（向后兼容仅传 enabled）。"""

    enabled: bool | None = None
    p0_mode: RadarP0Mode | None = None

    @model_validator(mode="after")
    def _require_any_field(self) -> "ArbSentinelRadarSettingsRequest":
        if self.enabled is None and self.p0_mode is None:
            raise ValueError("enabled 与 p0_mode 不能同时为空")
        return self
