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

SENTINEL_ALLOWED_EXCHANGES: tuple[str, ...] = (
    "binance",
    "bybit",
    "okx",
    "gate",
    "bitget",
    "hyperliquid",
)
_SENTINEL_ALLOWED_EXCHANGE_SET = frozenset(SENTINEL_ALLOWED_EXCHANGES)
_SENTINEL_CEX_EXCHANGE_SET = frozenset(("binance", "bybit", "okx", "gate", "bitget"))
SENTINEL_ALLOWED_SIGNALS: tuple[str, ...] = ("S1", "S2", "S3", "S4", "S5", "S6")
_SENTINEL_ALLOWED_SIGNAL_SET = frozenset(SENTINEL_ALLOWED_SIGNALS)
MAX_WATCH_CONSTITUENTS = 20
_VALID_CONSTITUENT_KEY_RE = re.compile(r"^[a-z0-9._-]{1,40}$")

# 5 所指数成分来源别名映射（由 models 层单一事实源维护，杜绝 models -> services 循环依赖）
CONSTITUENT_SOURCE_ALIASES: dict[str, str] = {
    "gate.io": "gate",
    "gateio": "gate",
    "gate_io": "gate",
    "huobi": "htx",
    "huobipro": "htx",
    "huobi_pro": "htx",
    "huobi.pro": "htx",
    "okex": "okx",
    "mxc": "mexc",
    "mexc_global": "mexc",
    "coinbasepro": "coinbase",
    "coinbase_pro": "coinbase",
    "cryptocom": "crypto.com",
    "crypto_com": "crypto.com",
    "bitmax": "ascendex",
}
_CONSTITUENT_SPOT_DEX_EXEMPT = frozenset(
    {
        "uniswap",
        "pancakeswap",
        "sushiswap",
        "quickswap",
        "biswap",
        "apeswap",
        "spookyswap",
        "raydium",
        "serum",
    }
)
_CONSTITUENT_DERIV_SUFFIX_RE = re.compile(
    r"(?:[\s\-_.]*(?:futures?|perpetuals?|perps?|swaps?|umcbl|linear|usdtm)|[\s\-_.]+um)$",
    re.IGNORECASE,
)
_CONSTITUENT_SPOT_SUFFIX_RE = re.compile(r"[\s\-_.]*spot$", re.IGNORECASE)


def normalize_constituent_source_key(raw: str) -> str:
    """标准化指数成分来源键（与 Position Guardian §3.2 严格同源）。

    - 小写去空白；
    - 豁免已知现货 DEX 来源名（uniswap/pancakeswap/raydium/serum 等），防止误剥 swap/um；
    - 识别并剥离通用衍生品后缀（futures?/perpetuals?/perps?/swaps?/umcbl/linear/usdtm 及带分隔符 um）标记为衍生品，
      或剥离 spot 后缀；
    - 查 CONSTITUENT_SOURCE_ALIASES 归并别名；
    - 衍生品统一输出 `<norm>_future`。
    """
    text = (raw or "").strip().lower()
    if not text:
        return ""
    if text in _CONSTITUENT_SPOT_DEX_EXEMPT:
        return text
    is_deriv = False
    m_deriv = _CONSTITUENT_DERIV_SUFFIX_RE.search(text)
    if m_deriv and m_deriv.start() > 0:
        candidate = text[: m_deriv.start()].strip()
        if candidate:
            text = candidate
            is_deriv = True
    if not is_deriv:
        m_spot = _CONSTITUENT_SPOT_SUFFIX_RE.search(text)
        if m_spot and m_spot.start() > 0:
            candidate = text[: m_spot.start()].strip()
            if candidate:
                text = candidate
    norm = CONSTITUENT_SOURCE_ALIASES.get(text, text)
    if is_deriv and not norm.endswith("_future"):
        norm = f"{norm}_future"
    return norm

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
    """6 路变盘哨兵可调阈值与可选精准范围配置（向后兼容旧 JSON，空列表即全所 6 路全成分）。"""

    weight_drop_pct: float = Field(default=5.0, ge=0.5, le=50.0, allow_inf_nan=False)
    spot_warn_drop_pct: float = Field(default=10.0, ge=1.0, le=80.0, allow_inf_nan=False)
    spot_crash_drop_pct: float = Field(default=17.0, ge=2.0, le=90.0, allow_inf_nan=False)
    spot_5m_crash_pct: float = Field(default=10.0, ge=1.0, le=80.0, allow_inf_nan=False)
    spot_squeeze_pct: float = Field(default=15.0, ge=2.0, le=200.0, allow_inf_nan=False)
    snipe_max_spread_pct: float = Field(default=4.0, ge=0.2, le=30.0, allow_inf_nan=False)
    spread_rush_3m_pct: float = Field(default=2.5, ge=0.5, le=30.0, allow_inf_nan=False)
    watch_exchanges: list[str] = Field(default_factory=list)
    watch_signals: list[str] = Field(default_factory=list)
    watch_constituents: list[str] = Field(default_factory=list)

    @field_validator("watch_exchanges", mode="before")
    @classmethod
    def _clean_watch_exchanges(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple, set, frozenset)):
            raise ValueError("监控交易所列表格式无效")
        seen: set[str] = set()
        for raw in value:
            if not isinstance(raw, str):
                raise ValueError(f"不支持的监控交易所: {raw!r}")
            ex = raw.strip().lower()
            if not ex or ex not in _SENTINEL_ALLOWED_EXCHANGE_SET:
                raise ValueError(
                    f"不支持的监控交易所: {raw!r}（仅支持 {', '.join(SENTINEL_ALLOWED_EXCHANGES)}）"
                )
            seen.add(ex)
        return [ex for ex in SENTINEL_ALLOWED_EXCHANGES if ex in seen]

    @field_validator("watch_signals", mode="before")
    @classmethod
    def _clean_watch_signals(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple, set, frozenset)):
            raise ValueError("监控信号列表格式无效")
        seen: set[str] = set()
        for raw in value:
            if not isinstance(raw, str):
                raise ValueError(f"不支持的监控信号: {raw!r}")
            sig = raw.strip().upper()
            if not sig or sig not in _SENTINEL_ALLOWED_SIGNAL_SET:
                raise ValueError(
                    f"不支持的监控信号: {raw!r}（仅支持 {', '.join(SENTINEL_ALLOWED_SIGNALS)}）"
                )
            seen.add(sig)
        return [sig for sig in SENTINEL_ALLOWED_SIGNALS if sig in seen]

    @field_validator("watch_constituents", mode="before")
    @classmethod
    def _clean_watch_constituents(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple, set, frozenset)):
            raise ValueError("重点指数成分来源列表格式无效")
        out: list[str] = []
        seen: set[str] = set()
        for raw in value:
            if not isinstance(raw, str):
                raise ValueError(f"非法指数成分来源名: {raw!r}")
            norm = normalize_constituent_source_key(raw)
            if not norm or not _VALID_CONSTITUENT_KEY_RE.fullmatch(norm):
                raise ValueError(f"非法指数成分来源名: {raw!r}")
            if norm not in seen:
                seen.add(norm)
                out.append(norm)
        if len(out) > MAX_WATCH_CONSTITUENTS:
            raise ValueError(f"重点指数成分来源最多配置 {MAX_WATCH_CONSTITUENTS} 个")
        return out

    @model_validator(mode="after")
    def validate_spot_thresholds(self) -> "ArbSentinelConfig":
        if self.spot_crash_drop_pct < self.spot_warn_drop_pct:
            raise ValueError("崩盘回落阈值不能低于预警回落阈值")
        if self.watch_exchanges == ["hyperliquid"] and (
            self.watch_signals == ["S1"] or bool(self.watch_constituents)
        ):
            raise ValueError("Hyperliquid 暂不支持 S1 指数成分监控")
        if self.watch_constituents and self.watch_signals and "S1" not in self.watch_signals:
            raise ValueError("配置 S1 重点成分来源时，监控信号必须包含 S1")
        return self

    def effective_exchanges(self) -> frozenset[str]:
        return frozenset(self.watch_exchanges) if self.watch_exchanges else _SENTINEL_ALLOWED_EXCHANGE_SET

    def effective_signals(self) -> frozenset[str]:
        return frozenset(self.watch_signals) if self.watch_signals else _SENTINEL_ALLOWED_SIGNAL_SET

    def effective_constituents(self) -> frozenset[str] | None:
        return frozenset(self.watch_constituents) if self.watch_constituents else None

    def needs_comp_poll(self) -> bool:
        return "S1" in self.effective_signals() and bool(
            self.effective_exchanges() & _SENTINEL_CEX_EXCHANGE_SET
        )

    def needs_dw_poll(self) -> bool:
        eff_sigs = self.effective_signals()
        if "S6" in eff_sigs:
            return True
        return "S3" in eff_sigs and bool(self.effective_exchanges() & _SENTINEL_CEX_EXCHANGE_SET)

    def is_scoped(self) -> bool:
        return bool(self.watch_exchanges or self.watch_signals or self.watch_constituents)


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
    watch_exchanges: list[str] | None = None
    watch_signals: list[str] | None = None
    watch_constituents: list[str] | None = None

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
            "watch_exchanges",
            "watch_signals",
            "watch_constituents",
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
