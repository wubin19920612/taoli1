from collections.abc import Collection
from datetime import UTC, datetime, timedelta
import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.models.account_position import AccountPositionIdentity
from app.models.astro import AstroCardVariant, AstroFuturesCardType
from app.models.market import MarketType

DEFAULT_HIDDEN_RISK_LABELS = [
    "LOW_VOLUME",
    "STALE_DATA",
    "SAME_TICKER_RISK",
    "MISSING_FUNDING",
    "THIN_ORDER_BOOK",
    "EDGE_AFTER_SLIPPAGE_TOO_SMALL",
    "TRANSIENT_SIGNAL",
]

MAX_FLOATING_WATCH_SYMBOLS = 12
MAX_FLOATING_WATCH_PAIRS = 12
MAX_FLOATING_WATCH_HIDDEN_POSITIONS = 200
MAX_TRIAGE_PINNED_ROUTES = 50
TRIAGE_PINNED_ROUTES_SETTINGS_KEY = "triage_pinned_routes"
_TRIAGE_EXCHANGE_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_TRIAGE_VENUE_KEY_RE = re.compile(r"^(?:[a-z0-9_-]{1,32}|hyperliquid:[a-z0-9_-]{1,32})$")


def is_valid_triage_venue_key(value: str) -> bool:
    """校验研判/屏蔽交易所键：允许整所名（如 gate、hyperliquid）或 HL 子 DEX（如 hyperliquid:xyz）。"""
    return bool(value and _TRIAGE_VENUE_KEY_RE.fullmatch(value))


def effective_leg_hl_dex(
    exchange: str,
    dex: str | None = None,
    raw_symbol: str | None = None,
) -> str | None:
    """提取 Hyperliquid 腿的有效子 DEX（缺省按 main 处理；非 HL 返回 None）。"""
    if (exchange or "").strip().lower() != "hyperliquid":
        return None
    normalized = dex.strip().lower() if isinstance(dex, str) and dex.strip() else ""
    if normalized:
        return normalized
    if isinstance(raw_symbol, str) and ":" in raw_symbol:
        prefix = raw_symbol.split(":", 1)[0].strip().lower()
        if prefix:
            return prefix
    return "main"


def exchange_rule_matches(
    rule_venue: str,
    leg_exchange: str,
    leg_dex: str | None = None,
    leg_raw_symbol: str | None = None,
) -> bool:
    """统一判断屏蔽规则键是否命中目标腿（hyperliquid 挡整所；hyperliquid:xyz 仅挡 xyz DEX）。"""
    rule = (rule_venue or "").strip().lower()
    ex = (leg_exchange or "").strip().lower()
    if not rule or not ex:
        return False
    if rule == "*":
        return True
    if ":" not in rule:
        return rule == ex
    rule_ex, rule_dex = rule.split(":", 1)
    if rule_ex != ex:
        return False
    eff_dex = effective_leg_hl_dex(ex, leg_dex, leg_raw_symbol)
    return eff_dex == rule_dex


def venues_match_any(
    rules: Collection[str],
    leg_exchange: str,
    leg_dex: str | None = None,
    leg_raw_symbol: str | None = None,
) -> bool:
    """快速判断规则集合是否命中指定交易所腿（支持精确子 DEX 键）。"""
    if not rules:
        return False
    ex = (leg_exchange or "").strip().lower()
    if not ex:
        return False
    if ex in rules:
        return True
    eff_dex = effective_leg_hl_dex(ex, leg_dex, leg_raw_symbol)
    if eff_dex is not None and f"{ex}:{eff_dex}" in rules:
        return True
    return False


def _normalize_alias_symbol(value: str) -> str:
    normalized = value.strip().upper().replace("_", "-").replace("/", "-")
    if normalized.endswith("-SWAP"):
        normalized = normalized.removesuffix("-SWAP")
    compact = normalized.replace("-", "")
    if not compact:
        raise ValueError("symbol is required")
    return compact if compact.endswith("USDT") else f"{compact}USDT"


class FloatingWatchSettings(BaseModel):
    symbols: list[str] = Field(default_factory=list, max_length=MAX_FLOATING_WATCH_SYMBOLS)
    pair_ids: list[str] = Field(default_factory=list, max_length=MAX_FLOATING_WATCH_PAIRS)
    hidden_positions: list[AccountPositionIdentity] = Field(
        default_factory=list,
        max_length=MAX_FLOATING_WATCH_HIDDEN_POSITIONS,
    )

    @field_validator("symbols", mode="before")
    @classmethod
    def normalize_symbols(cls, value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        normalized: list[str] = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                continue
            symbol = _normalize_alias_symbol(item)
            if symbol not in normalized:
                normalized.append(symbol)
        return normalized

    @field_validator("pair_ids", mode="before")
    @classmethod
    def normalize_pair_ids(cls, value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        normalized: list[str] = []
        for item in value:
            pair_id = item.strip() if isinstance(item, str) else ""
            if len(pair_id) > 512:
                raise ValueError("pair id must not exceed 512 characters")
            if pair_id and pair_id not in normalized:
                normalized.append(pair_id)
        return normalized

    @field_validator("hidden_positions", mode="before")
    @classmethod
    def normalize_hidden_positions(cls, value: Any) -> list[Any]:
        if not isinstance(value, list):
            return []
        normalized: list[Any] = []
        seen_ids: set[str] = set()
        for item in value:
            position_id = item.get("id") if isinstance(item, dict) else getattr(item, "id", None)
            if not isinstance(position_id, str) or position_id in seen_ids:
                continue
            normalized.append(item)
            seen_ids.add(position_id)
        return normalized


class FloatingWatchMutation(BaseModel):
    action: Literal["add", "remove"]
    item_type: Literal["symbol", "pair"]
    value: str = Field(min_length=1, max_length=512)

    @model_validator(mode="after")
    def normalize_value(self) -> "FloatingWatchMutation":
        normalized = (
            _normalize_alias_symbol(self.value)
            if self.item_type == "symbol"
            else self.value.strip()
        )
        if not normalized:
            raise ValueError("watch item value is required")
        if self.item_type == "symbol" and len(normalized) > 128:
            raise ValueError("symbol must not exceed 128 characters")
        self.value = normalized
        return self


class FloatingWatchPositionMutation(BaseModel):
    action: Literal["add", "remove"]
    position: AccountPositionIdentity


class SymbolAlias(BaseModel):
    exchange: str
    symbol: str
    canonical_symbol: str
    market_type: MarketType | None = None
    dex: str | None = None
    price_multiplier: float = Field(default=1.0, gt=0)

    @field_validator("exchange")
    @classmethod
    def normalize_exchange(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not normalized:
            raise ValueError("exchange is required")
        return normalized

    @field_validator("symbol", "canonical_symbol")
    @classmethod
    def normalize_symbol(cls, value: str) -> str:
        return _normalize_alias_symbol(value)

    @field_validator("dex")
    @classmethod
    def normalize_dex(cls, value: str | None) -> str | None:
        normalized = value.strip().lower() if isinstance(value, str) else None
        return normalized or None

    @model_validator(mode="after")
    def validate_dex_scope(self) -> "SymbolAlias":
        if self.dex is not None and self.exchange != "hyperliquid":
            raise ValueError("dex is only supported for hyperliquid symbol aliases")
        if self.dex is not None and self.market_type not in {None, MarketType.FUTURE}:
            raise ValueError("hyperliquid DEX aliases only support contract markets")
        return self


def default_symbol_aliases() -> list[SymbolAlias]:
    return [
        SymbolAlias(
            exchange="gate",
            symbol="EDGEXUSDT",
            canonical_symbol="EDGEUSDT",
            price_multiplier=1,
        )
    ]


def normalize_mute_symbol(value: str) -> str:
    return value.strip().upper().replace("-", "").replace("_", "").replace("/", "")


class BigSpreadMuteRoute(BaseModel):
    model_config = {"extra": "forbid"}

    symbol: str = Field(min_length=1, max_length=128)
    buy_exchange: str = Field(min_length=1, max_length=64)
    sell_exchange: str = Field(min_length=1, max_length=64)

    @field_validator("symbol", mode="before")
    @classmethod
    def normalize_symbol(cls, value: Any) -> Any:
        return normalize_mute_symbol(value) if isinstance(value, str) else value

    @field_validator("buy_exchange", "sell_exchange", mode="before")
    @classmethod
    def normalize_exchange(cls, value: Any) -> Any:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("symbol", "buy_exchange", "sell_exchange")
    @classmethod
    def validate_identity(cls, value: str) -> str:
        if any(char.isspace() for char in value) or ("*" in value and value != "*"):
            raise ValueError("identity must be a single value; only a complete * wildcard is supported")
        return value

    @field_validator("symbol")
    @classmethod
    def disallow_symbol_wildcard(cls, value: str) -> str:
        if value == "*":
            raise ValueError("symbol must be exact")
        return value

    @property
    def route_key(self) -> tuple[str, str, str]:
        return self.symbol, self.buy_exchange, self.sell_exchange


class BigSpreadMute(BigSpreadMuteRoute):
    until: datetime | None = None
    note: str = Field(default="", max_length=1000)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    both_directions: bool = True

    @field_validator("until", "created_at")
    @classmethod
    def utc_datetime(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

    def is_active(self, now: datetime) -> bool:
        return self.until is None or self.until > now


class BigSpreadMuteCreate(BigSpreadMute):
    duration_hours: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def resolve_expiry(self) -> "BigSpreadMuteCreate":
        now = datetime.now(UTC)
        if self.duration_hours is not None:
            if self.until is not None:
                raise ValueError("use either duration_hours or until")
            try:
                self.until = now + timedelta(hours=self.duration_hours)
            except OverflowError as exc:
                raise ValueError("duration_hours is too large") from exc
        if self.until is not None and self.until <= now:
            raise ValueError("until must be in the future")
        return self


class RiskSettings(BaseModel):
    big_spread_alert_enabled: bool = True
    big_spread_alert_pct: float = Field(default=3.0, ge=0.1, le=100, allow_inf_nan=False)
    big_spread_alert_hits: int = Field(default=2, ge=1, le=20)
    big_spread_alert_cooldown_seconds: int = Field(default=600, ge=0, le=604800)
    big_spread_alert_symbol_cooldown_seconds: int = Field(default=1800, ge=0, le=604800)
    big_spread_alert_auto_create: bool = True
    big_spread_phone_enabled: bool = False
    big_spread_phone_start_hour: int = Field(default=0, ge=0, le=23)
    big_spread_phone_end_hour: int = Field(default=7, ge=0, le=23)
    big_spread_phone_min_spread_pct: float = Field(default=5.0, gt=0, le=100, allow_inf_nan=False)
    big_spread_phone_max_per_night: int = Field(default=3, ge=0, le=20)
    big_spread_phone_new_symbol_days: int = Field(default=7, ge=0, le=90)
    big_spread_alert_mutes: list[BigSpreadMute] = Field(default_factory=list, max_length=500)
    triage_muted_exchanges: list[str] = Field(default_factory=list, max_length=64)
    triage_disfavored_exchanges: list[str] = Field(default_factory=list, max_length=64)
    triage_watched_symbols: list[str] = Field(default_factory=list, max_length=128)
    triage_j_digest_enabled: bool = False
    min_volume_24h_usdt: float = Field(default=1_000_000, ge=0)
    stale_after_seconds: int = Field(default=30, ge=5)
    huge_spread_pct: float = Field(default=10.0, ge=0)
    wide_spread_pct: float = Field(default=3.0, ge=0)
    mark_index_deviation_pct: float = Field(default=1.0, ge=0)
    multi_exchange_premium_alert_enabled: bool = True
    multi_exchange_premium_threshold_pct: float = Field(default=2.0, gt=0, allow_inf_nan=False)
    multi_exchange_premium_cooldown_seconds: int = Field(default=900, ge=60)
    funding_against_pct: float = Field(default=0.01, ge=0)
    signal_slippage_buffer_pct: float = Field(default=0.05, ge=0)
    min_effective_open_pct: float = 0.05
    max_open_spread_decay_pct: float = Field(default=60.0, ge=0, le=100)
    signal_validation_notional_usdt: float = Field(default=1000, ge=0)
    orderbook_depth_safety_multiple: float = Field(default=2, ge=0)
    orderbook_depth_band_pct: float = Field(default=0.60, ge=0)
    min_top_of_book_depth_usdt: float = Field(default=0, ge=0)
    signal_strategy_notes: str = ""
    ticker_collision_symbols: list[str] = Field(
        default_factory=lambda: [
            "AIUSDT", "UPUSDT", "LABUSDT", "STXUSDT", "BBUSDT",
            "ONUSDT", "DRVUSDT", "UUSDT", "PRLUSDT", "HUSDT",
        ]
    )
    excluded_symbols: list[str] = Field(default_factory=list)
    ignored_exchanges: list[str] = Field(default_factory=list)
    symbol_aliases: list[SymbolAlias] = Field(default_factory=default_symbol_aliases)

    @field_validator("big_spread_alert_mutes", mode="before")
    @classmethod
    def clean_expired_mutes(cls, value: Any) -> Any:
        if not isinstance(value, list):
            return value
        now = datetime.now(UTC)
        mutes = [BigSpreadMute.model_validate(item) for item in value]
        return [item for item in mutes if item.is_active(now)]

    @field_validator("triage_muted_exchanges", mode="before")
    @classmethod
    def normalize_triage_muted_exchanges(cls, value: Any) -> Any:
        if not isinstance(value, list):
            return value
        seen: set[str] = set()
        out: list[str] = []
        for raw in value:
            if not isinstance(raw, str):
                raise ValueError("exchange must be a string")
            ex = raw.strip().lower()
            if not is_valid_triage_venue_key(ex):
                raise ValueError("invalid muted exchange name")
            if ex not in seen:
                seen.add(ex)
                out.append(ex)
        return out


class AlertMessageTemplateSettings(BaseModel):
    format: Literal["compact", "detailed"] = "compact"
    include_trigger_summary: bool = True
    include_rule_details: bool = True
    include_pair: bool = True
    include_spread: bool = True
    include_funding: bool = True
    include_volume: bool = True
    include_risk: bool = True
    include_observations: bool = True
    include_dashboard_link: bool = True
    suppress_when_card_conditions_fail: bool = False
    observation_limit: int = Field(default=5, ge=1, le=20)


class AstroCardSettings(BaseModel):
    futures_card_type: AstroFuturesCardType = "FR"
    max_trade_usdt: float = Field(default=10, gt=0)
    leverage: int = Field(default=1, ge=1)
    min_notional: float = Field(default=10, ge=0)
    max_notional: float = Field(default=10, gt=0)
    open_enabled: bool = False
    card_variant: AstroCardVariant = "both"
    close_position_buffer_pct: float = Field(default=0.1, ge=0)
    unfavorable_funding_weight: float = Field(default=1, ge=0)
    close_position_floor_pct: float = Field(default=0, ge=0)


class AstroAutomationSettings(BaseModel):
    alert_auto_create: bool = False
    allow_same_name_variants: bool = False


class OpportunityFilterSettings(BaseModel):
    include_risky: bool = False
    hidden_risk_labels: list[str] = Field(default_factory=lambda: DEFAULT_HIDDEN_RISK_LABELS.copy())
    min_volume_24h_k: float = Field(default=0, ge=0)

    @property
    def min_volume_24h_usdt(self) -> float:
        return self.min_volume_24h_k * 1000


class FeeSettings(BaseModel):
    spot_fee_pct: float = 0.1
    future_fee_pct: float = 0.05
    safety_slippage_pct: float = 0.05


class HistorySettings(BaseModel):
    enabled: bool = True
    sample_seconds: int = Field(default=120, ge=10)
    retention_days: int = Field(default=3, ge=1)
    keep_top_n: int = Field(default=100, ge=1, le=1000)
    min_open_spread_pct: float = Field(default=0.5, ge=0)
    min_volume_24h_k: float = Field(default=100, ge=0)
    vacuum_interval_seconds: int = Field(default=86_400, ge=60)

    @property
    def min_volume_24h_usdt(self) -> float:
        return self.min_volume_24h_k * 1000


def normalize_triage_hl_dex(exchange: str, hl_dex: str | None, raw_symbol: str | None = None) -> str | None:
    """规范化 Hyperliquid 子 DEX（兼容 HIP-3 `dex:coin` 前缀推断）；非 HL 交易所返回 None。"""
    ex_low = (exchange or "").strip().lower()
    if ex_low != "hyperliquid":
        return None
    dex_clean = (hl_dex or "").strip().lower()
    if dex_clean:
        return dex_clean
    raw_clean = (raw_symbol or "").strip()
    if ":" in raw_clean:
        prefix = raw_clean.partition(":")[0].strip().lower()
        if prefix:
            return prefix
    return "main"


def canonical_triage_route_key(
    *,
    symbol: str,
    buy_exchange: str,
    buy_market_type: str = "future",
    buy_raw_symbol: str | None = None,
    buy_hl_dex: str | None = None,
    sell_exchange: str,
    sell_market_type: str = "future",
    sell_raw_symbol: str | None = None,
    sell_hl_dex: str | None = None,
) -> str:
    """生成跨队列/跨端幂等去重的精准路线键（兼容 1000x 异名合约与 Hyperliquid HIP-3 子 DEX）。"""
    sym_u = (symbol or "").strip().upper()
    b_ex = (buy_exchange or "").strip().lower()
    s_ex = (sell_exchange or "").strip().lower()
    b_mt = (buy_market_type or "future").strip().lower()
    s_mt = (sell_market_type or "future").strip().lower()
    b_raw = (buy_raw_symbol or "").strip().upper()
    s_raw = (sell_raw_symbol or "").strip().upper()
    b_dex = normalize_triage_hl_dex(b_ex, buy_hl_dex, buy_raw_symbol) or ""
    s_dex = normalize_triage_hl_dex(s_ex, sell_hl_dex, sell_raw_symbol) or ""
    return f"{sym_u}:{b_ex}:{b_mt}:{b_dex}:{b_raw}->{s_ex}:{s_mt}:{s_dex}:{s_raw}"


class TriagePinnedRoute(BaseModel):
    route_key: str = Field(default="", max_length=400)
    symbol: str = Field(..., min_length=1, max_length=40)
    pair_type: str = Field(default="FF", min_length=2, max_length=8)
    buy_exchange: str = Field(..., min_length=1, max_length=32)
    buy_market_type: Literal["spot", "future"] = "future"
    buy_raw_symbol: str | None = Field(default=None, max_length=80)
    buy_hl_dex: str | None = Field(default=None, max_length=40)
    sell_exchange: str = Field(..., min_length=1, max_length=32)
    sell_market_type: Literal["spot", "future"] = "future"
    sell_raw_symbol: str | None = Field(default=None, max_length=80)
    sell_hl_dex: str | None = Field(default=None, max_length=40)
    pinned_at_ms: int = Field(default=0, ge=0)

    @field_validator("symbol", mode="before")
    @classmethod
    def _norm_symbol(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("symbol must be a string")
        cleaned = value.strip().upper()
        if not cleaned or cleaned == "*":
            raise ValueError("标的符号无效")
        return cleaned

    @field_validator("pair_type", mode="before")
    @classmethod
    def _norm_pair_type(cls, value: Any) -> str:
        if value is None or value == "":
            return "FF"
        if not isinstance(value, str):
            raise ValueError("pair_type must be a string")
        return value.strip().upper()

    @field_validator("buy_exchange", "sell_exchange", mode="before")
    @classmethod
    def _norm_exchange(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("exchange must be a string")
        cleaned = value.strip().lower()
        if not cleaned or not _TRIAGE_EXCHANGE_RE.fullmatch(cleaned):
            raise ValueError("交易所名称无效")
        return cleaned

    @field_validator("buy_market_type", "sell_market_type", mode="before")
    @classmethod
    def _norm_market_type(cls, value: Any) -> str:
        if value is None or value == "":
            return "future"
        if not isinstance(value, str):
            raise ValueError("market_type must be a string")
        cleaned = value.strip().lower()
        if cleaned not in {"spot", "future"}:
            raise ValueError("market_type 仅支持 spot 或 future")
        return cleaned

    @field_validator("buy_raw_symbol", "sell_raw_symbol", mode="before")
    @classmethod
    def _norm_raw_symbol(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("raw_symbol must be a string")
        cleaned = value.strip()
        return cleaned or None

    @field_validator("buy_hl_dex", "sell_hl_dex", mode="before")
    @classmethod
    def _norm_hl_dex_input(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("hl_dex must be a string")
        cleaned = value.strip().lower()
        if cleaned and (":" in cleaned or "->" in cleaned):
            raise ValueError("hl_dex 不能包含分隔符")
        return cleaned or None

    @model_validator(mode="after")
    def _finalize_key_and_dex(self) -> "TriagePinnedRoute":
        self.buy_hl_dex = normalize_triage_hl_dex(self.buy_exchange, self.buy_hl_dex, self.buy_raw_symbol)
        self.sell_hl_dex = normalize_triage_hl_dex(self.sell_exchange, self.sell_hl_dex, self.sell_raw_symbol)
        self.route_key = canonical_triage_route_key(
            symbol=self.symbol,
            buy_exchange=self.buy_exchange,
            buy_market_type=self.buy_market_type,
            buy_raw_symbol=self.buy_raw_symbol,
            buy_hl_dex=self.buy_hl_dex,
            sell_exchange=self.sell_exchange,
            sell_market_type=self.sell_market_type,
            sell_raw_symbol=self.sell_raw_symbol,
            sell_hl_dex=self.sell_hl_dex,
        )
        return self


class TriagePinnedRoutesSettings(BaseModel):
    routes: list[TriagePinnedRoute] = Field(default_factory=list, max_length=MAX_TRIAGE_PINNED_ROUTES)

    @field_validator("routes", mode="after")
    @classmethod
    def _dedupe_routes(cls, value: list[TriagePinnedRoute]) -> list[TriagePinnedRoute]:
        seen: set[str] = set()
        out: list[TriagePinnedRoute] = []
        for item in value:
            if item.route_key not in seen:
                seen.add(item.route_key)
                out.append(item)
        return out
