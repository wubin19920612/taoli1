from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any
from urllib.parse import quote

import aiosqlite
import httpx

from app.exchanges.arcus import ARCUS_URL, arcus_float, arcus_market_symbol
from app.exchanges.base import DEFAULT_HEADERS, DEFAULT_LIMITS, ExchangeAdapter, parse_float
from app.exchanges.lighter import lighter_endpoint_profile
from app.models.market import MarketSnapshot, MarketType
from app.models.orderbook import OrderBookSnapshot
from app.models.pair_spread import normalize_pair_spread_symbol
from app.models.trade_availability import (
    ContractIndexComponent,
    ContractIndexComposition,
    MarketTradeAvailability,
    SpotTransferAvailability,
    SpotTransferNetworkStatus,
    TradeActionStatus,
    TradeAvailabilityCoverage,
    TradeAvailabilityResult,
    TradeAvailabilityState,
    TradeAvailabilityWatch,
    TradeAvailabilityWatchEvent,
    TradeDiagnosticEvidence,
    TradeEvidenceScope,
    TradeEvidenceState,
    TransferAvailabilityState,
)
from app.services.exchange_open_gate import (
    CODE_OI_CAP_BLOCKED,
    CODE_PRICE_LIMIT_BLOCKED,
    ContractOpenRule,
    LivePriceLimitSnapshot,
    OPEN_GATE_HARD_BREACH_HEADROOM_PCT,
    OPEN_GATE_MONITOR_RECOVERY_COOLDOWN_SECONDS,
    OPEN_GATE_MONITOR_RECOVERY_HEADROOM_PCT,
    OPEN_GATE_MONITOR_RECOVERY_OI_RATIO_PCT,
    _is_truthy_enabled,
    _normalize_okx_spot_inst_id,
    _safe_price_multiplier,
    evaluate_rule_open_gate,
    parse_aster_open_rule,
    parse_binance_open_rule,
    parse_bitget_open_rule,
    parse_bybit_open_rule,
    parse_gate_open_rule,
    parse_lighter_open_rule,
    parse_okx_open_rule,
)
from app.services.orderbook_validator import evaluate_compliant_liquidity
from app.services.hyperliquid_trade_status import HyperliquidTradeStatusService
from app.services.index_components import (
    BinanceIndexComponentProvider,
    BitgetIndexComponentProvider,
    BybitIndexComponentProvider,
    GateIndexComponentProvider,
    OKXIndexComponentProvider,
)
from app.services.pair_validation import same_asset_eligible
from app.services.snapshot_store import SnapshotStore

logger = logging.getLogger(__name__)

AlertSender = Callable[[str], Awaitable[None]]
CORE_EXCHANGES = ("binance", "okx", "bybit", "gate", "bitget")
TRIAGE_TRANSFER_EXCHANGES = ("binance", "okx", "bybit", "bitget", "gate")
EXCHANGE_ORDER = (*CORE_EXCHANGES, "hyperliquid", "aster", "lighter", "rh-lighter", "arcus")
PUBLIC_TRANSFER_EXCHANGES = {"binance", "gate", "bitget"}
_ASCII_ASSET_RE = re.compile(r"^[A-Z0-9._-]{1,32}$")
_MULTIPLIER_PREFIX_RE = re.compile(r"^(?:1000000|100000|10000|1000|100|10|1M)(?=[A-Z]{2,})")
_EXPLICIT_K_ALIAS_MAP: dict[str, str] = {
    "KPEPE": "PEPE",
    "KBONK": "BONK",
    "KSHIB": "SHIB",
    "KFLOKI": "FLOKI",
    "KLUNC": "LUNC",
    "KNEIRO": "NEIRO",
    "KDOGS": "DOGS",
}
_TRANSFER_AUTH_BACKOFF_SECONDS = 60.0
_BYBIT_AUTH_ERROR_CODES = {"10003", "10004", "10005", "10010", "33004"}


class _HttpStatusError(RuntimeError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
INDEX_PROVIDER_CLASSES = {
    "binance": BinanceIndexComponentProvider,
    "okx": OKXIndexComponentProvider,
    "bybit": BybitIndexComponentProvider,
    "gate": GateIndexComponentProvider,
    "bitget": BitgetIndexComponentProvider,
}
INDEX_SOURCE_LABELS = {
    "binance": "Binance fapi constituents",
    "okx": "OKX index-components",
    "bybit": "Bybit index-price-components",
    "gate": "Gate index_constituents",
    "bitget": "Bitget index-components",
    "aster": "Aster premiumIndex",
    "hyperliquid": "Hyperliquid metaAndAssetCtxs",
    "lighter": "Lighter orderBookDetails",
    "rh-lighter": "Robinhood Lighter orderBookDetails",
    "arcus": "Arcus markets + feetiers",
}


@dataclass
class _PublicMarketInfo:
    trading: bool | None
    buy_allowed: bool | None
    sell_allowed: bool | None
    status_code: str
    source: str
    restrictions: list[str] = field(default_factory=list)
    force_reduce_only: bool = False
    buy_open_blocked: bool = False
    sell_open_blocked: bool = False
    open_block_reason_code: str = ""
    open_block_reason: str = ""
    open_rule: ContractOpenRule | None = None
    live_probe: LivePriceLimitSnapshot | None = None
    maker_fee_pct: float | None = None
    taker_fee_pct: float | None = None
    contract_size_multiplier: float = 1.0
    volume_24h_usdt: float | None = None
    funding_rate_pct: float | None = None
    funding_interval_hours: int | None = None
    mark_price: float | None = None
    index_price: float | None = None


def _coverage_tier(exchange: str) -> str:
    if exchange in CORE_EXCHANGES:
        return "core"
    if exchange == "hyperliquid":
        return "existing"
    return "evaluated"


def _coverage() -> list[TradeAvailabilityCoverage]:
    notes = {
        "binance": "exchangeInfo + 实时深度 + 匿名公开逐链充提状态",
        "okx": "public instruments + 实时深度；充提状态官方接口需 API Key",
        "bybit": "instruments-info + 实时深度；充提状态官方接口需 API Key",
        "gate": "现货方向/永续状态 + 实时深度 + 匿名公开逐链充提状态",
        "bitget": "symbols/contracts + 实时深度 + 匿名公开逐链充提状态",
        "hyperliquid": "DEX 原始市场、OI cap 与 l2Book",
        "aster": "已验证 Binance 兼容交易与深度接口；未验证匿名公开充提接口",
        "lighter": "已验证 active/frozen/force_reduce_only 与 WebSocket 深度",
        "rh-lighter": "独立 RH 实例的 active/frozen/force_reduce_only 与 WebSocket 深度；未验证匿名公开充提接口",
        "arcus": "独立 Arcus 永续 markets ONLINE/OFFLINE、原始 USD 市场及 L2 深度；未接入现货 RFQ",
    }
    return [
        TradeAvailabilityCoverage(
            exchange=exchange,
            tier=_coverage_tier(exchange),
            public_status_supported=True,
            orderbook_supported=True,
            note=notes[exchange],
        )
        for exchange in EXCHANGE_ORDER
    ]


def _diagnostics(info: _PublicMarketInfo, error: str | None) -> list[TradeDiagnosticEvidence]:
    public_message = (
        f"公开状态 {info.status_code}"
        if not info.restrictions
        else "；".join(info.restrictions)
    )
    return [
        TradeDiagnosticEvidence(
            scope=TradeEvidenceScope.PUBLIC_MARKET,
            state=TradeEvidenceState.ERROR if error else TradeEvidenceState.CONFIRMED,
            reason_code="PUBLIC_METADATA_ERROR" if error else "PUBLIC_STATUS_OBSERVED",
            message=error or public_message,
            source=info.source,
        ),
        TradeDiagnosticEvidence(
            scope=TradeEvidenceScope.ACCOUNT,
            state=TradeEvidenceState.NOT_CHECKED,
            reason_code="ACCOUNT_NOT_AUTHORIZED",
            message="未接入账户私有权限；余额、仓位、保证金、地区与风控限制未核验",
        ),
        TradeDiagnosticEvidence(
            scope=TradeEvidenceScope.ORDER_ERROR,
            state=TradeEvidenceState.NOT_PROVIDED,
            reason_code="ORDER_ERROR_NOT_PROVIDED",
            message="没有发送探测订单，也没有本次真实订单原始错误",
        ),
    ]


def _blocked(reason_code: str, reason: str) -> TradeActionStatus:
    return TradeActionStatus(
        state=TradeAvailabilityState.BLOCKED,
        reason_code=reason_code,
        reason=reason,
        scope=TradeEvidenceScope.PUBLIC_MARKET,
    )


def _open_action(
    *,
    side: str,
    info: _PublicMarketInfo,
    price: float | None,
    depth: float | None,
    gate_verdict: Any | None = None,
) -> TradeActionStatus:
    allowed = info.buy_allowed if side == "buy" else info.sell_allowed
    if info.trading is False or allowed is False:
        return _blocked(
            "PUBLIC_MARKET_RESTRICTED",
            "；".join(info.restrictions) or f"公开状态 {info.status_code} 不允许该方向交易",
        )
    dir_blocked = info.buy_open_blocked if side == "buy" else info.sell_open_blocked
    if info.force_reduce_only:
        return _blocked(
            info.open_block_reason_code or "FORCE_REDUCE_ONLY",
            info.open_block_reason or "公开市场配置为仅减仓；普通订单不能新开或增加仓位",
        )
    if dir_blocked:
        return _blocked(
            info.open_block_reason_code or "DIRECTIONAL_REDUCE_ONLY",
            info.open_block_reason or "公开风控限制该方向新开仓（仅允许 Reduce Only 平仓）",
        )
    if gate_verdict is not None and gate_verdict.state == "blocked":
        return _blocked(
            gate_verdict.reason_code,
            gate_verdict.detail or gate_verdict.title,
        )
    if info.trading is None or allowed is None:
        return TradeActionStatus(
            state=TradeAvailabilityState.UNKNOWN,
            reason_code="PUBLIC_STATUS_UNKNOWN",
            reason="公开市场状态未确认，不能仅凭聚合报价判断可交易",
            scope=TradeEvidenceScope.PUBLIC_MARKET,
        )
    if price is None:
        return TradeActionStatus(
            state=TradeAvailabilityState.UNKNOWN,
            reason_code="LIVE_ORDERBOOK_UNAVAILABLE",
            reason="公开状态允许交易，但未取得该方向实时订单簿",
            scope=TradeEvidenceScope.PUBLIC_MARKET,
        )
    return TradeActionStatus(
        state=TradeAvailabilityState.AVAILABLE,
        reason_code="PUBLIC_MARKET_AVAILABLE",
        reason="公开市场状态允许且实时盘口有报价；账户级订单仍可能被拒绝",
        scope=TradeEvidenceScope.PUBLIC_MARKET,
        executable_price=price,
        depth_1pct_usdt=depth,
    )


def _reduce_action(
    *,
    market_type: MarketType,
    side: str,
    closes: str,
    info: _PublicMarketInfo,
    price: float | None,
    depth: float | None,
) -> TradeActionStatus:
    if market_type == MarketType.SPOT:
        return TradeActionStatus(
            state=TradeAvailabilityState.NOT_APPLICABLE,
            reason_code="REDUCE_ONLY_NOT_SUPPORTED_FOR_SPOT",
            reason="现货市场没有 Reduce Only 持仓语义",
            scope=TradeEvidenceScope.PLATFORM_CAPABILITY,
        )
    allowed = info.buy_allowed if side == "buy" else info.sell_allowed
    if info.force_reduce_only:
        if price is None:
            return TradeActionStatus(
                state=TradeAvailabilityState.UNKNOWN,
                reason_code="LIVE_ORDERBOOK_UNAVAILABLE",
                reason=f"公开规则允许 Reduce Only，但未取得平{closes}方向实时盘口",
                scope=TradeEvidenceScope.PUBLIC_MARKET,
            )
        return TradeActionStatus(
            state=TradeAvailabilityState.AVAILABLE,
            reason_code="REDUCE_ONLY_AVAILABLE",
            reason=f"公开规则明确只限制增仓；已有对应{closes}仓时允许 Reduce Only 减仓",
            scope=TradeEvidenceScope.PUBLIC_MARKET,
            executable_price=price,
            depth_1pct_usdt=depth,
        )
    if info.trading is False or allowed is False:
        return _blocked(
            "PUBLIC_MARKET_RESTRICTED",
            f"公开合约状态不允许平{closes}方向交易",
        )
    if info.trading is None or allowed is None:
        return TradeActionStatus(
            state=TradeAvailabilityState.UNKNOWN,
            reason_code="PUBLIC_STATUS_UNKNOWN",
            reason=f"公开市场状态未确认，无法判断 Reduce Only 平{closes}",
            scope=TradeEvidenceScope.PUBLIC_MARKET,
        )
    if price is None:
        return TradeActionStatus(
            state=TradeAvailabilityState.UNKNOWN,
            reason_code="LIVE_ORDERBOOK_UNAVAILABLE",
            reason=f"未取得实时盘口，无法确认 Reduce Only 平{closes}的可成交价格",
            scope=TradeEvidenceScope.PUBLIC_MARKET,
        )
    return TradeActionStatus(
        state=TradeAvailabilityState.AVAILABLE,
        reason_code="REDUCE_ONLY_AVAILABLE",
        reason=f"公开市场允许；已有对应{closes}仓时可使用 Reduce Only 平仓",
        scope=TradeEvidenceScope.PUBLIC_MARKET,
        executable_price=price,
        depth_1pct_usdt=depth,
    )


def _book_metrics(
    book: OrderBookSnapshot | None,
    *,
    contract_size_multiplier: float,
) -> tuple[
    float | None,
    float | None,
    float | None,
    float | None,
    float | None,
    float | None,
]:
    if book is None:
        return None, None, None, None, None, None
    bids = sorted(book.bids, key=lambda row: row.price, reverse=True)
    asks = sorted(book.asks, key=lambda row: row.price)
    best_bid = bids[0].price if bids else None
    best_ask = asks[0].price if asks else None
    bid_floor_01 = best_bid * 0.999 if best_bid is not None else None
    ask_ceiling_01 = best_ask * 1.001 if best_ask is not None else None
    bid_floor_1 = best_bid * 0.99 if best_bid is not None else None
    ask_ceiling_1 = best_ask * 1.01 if best_ask is not None else None
    size_scale = 1.0 if book.contract_size_applied else contract_size_multiplier
    bid_depth_01 = (
        sum(row.price * row.size * size_scale for row in bids if row.price >= bid_floor_01)
        if bid_floor_01 is not None
        else None
    )
    ask_depth_01 = (
        sum(row.price * row.size * size_scale for row in asks if row.price <= ask_ceiling_01)
        if ask_ceiling_01 is not None
        else None
    )
    bid_depth_1 = (
        sum(
            row.price * row.size * size_scale
            for row in bids
            if row.price >= bid_floor_1
        )
        if bid_floor_1 is not None
        else None
    )
    ask_depth_1 = (
        sum(row.price * row.size * size_scale for row in asks if row.price <= ask_ceiling_1)
        if ask_ceiling_1 is not None
        else None
    )
    return best_bid, best_ask, bid_depth_01, ask_depth_01, bid_depth_1, ask_depth_1


def _optional_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized == "true":
            return True
        if normalized == "false":
            return False
    return None


def _optional_tri_bool(value: Any) -> bool | None:
    """三态开关解析（兼容 Bybit "1"/"0"、布尔与空串未知，严禁把 "" 误判为 False）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value == 1:
            return True
        if value == 0:
            return False
        return None
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1"}:
            return True
        if normalized in {"false", "0"}:
            return False
    return None


def _strip_spot_multiplier_base(raw_base: str) -> str:
    """安全剥离合约倍率前缀（禁用泛型 ^K 防 KAVA→AVA 串台，K 前缀仅走显式白名单）。"""
    cleaned = raw_base.strip().upper().split(":")[-1]
    if cleaned in _EXPLICIT_K_ALIAS_MAP:
        return _EXPLICIT_K_ALIAS_MAP[cleaned]
    return _MULTIPLIER_PREFIX_RE.sub("", cleaned, count=1)


def _extract_symbol_base_candidates(symbol: str) -> tuple[str, list[str]]:
    """从交易对提取展示基币与按优先序排列的现货资产候选列表。"""
    tail = symbol.strip().upper().split(":")[-1]
    raw = tail.replace("_", "-").replace("/", "-")
    if "-" in raw:
        parts = [p for p in raw.split("-") if p and p != "SWAP"]
        raw_base = parts[0] if parts else tail
    else:
        raw_base = tail
        for quote_suffix in ("USDT", "USDC", "FDUSD", "BUSD", "USD"):
            if raw_base.endswith(quote_suffix) and len(raw_base) > len(quote_suffix):
                raw_base = raw_base[: -len(quote_suffix)]
                break
    stripped = _strip_spot_multiplier_base(raw_base)
    candidates: list[str] = []
    for item in (raw_base, stripped):
        if item and item not in candidates:
            candidates.append(item)
    display_asset = stripped or raw_base
    return display_asset, candidates


def _transfer_state(
    networks: list[SpotTransferNetworkStatus],
    field_name: str,
) -> TransferAvailabilityState:
    values = [getattr(network, field_name) for network in networks]
    if not values or any(value is None for value in values):
        return TransferAvailabilityState.UNKNOWN
    if all(values):
        return TransferAvailabilityState.ENABLED
    if any(values):
        return TransferAvailabilityState.PARTIAL
    return TransferAvailabilityState.DISABLED


def _spot_asset(market: MarketSnapshot) -> str:
    raw = market.raw_symbol.strip().upper()
    for separator in ("-", "_"):
        parts = raw.split(separator)
        if len(parts) > 1 and parts[-1] == market.quote.upper():
            return separator.join(parts[:-1])
    quote_asset = market.quote.upper()
    if raw.endswith(quote_asset) and len(raw) > len(quote_asset):
        return raw[: -len(quote_asset)]
    return market.base.upper()


def _spot_transfer_status(
    *,
    asset: str,
    source: str,
    networks: list[SpotTransferNetworkStatus],
    publicly_queryable: bool = True,
    note: str = "",
    error: str | None = None,
    observed_at: datetime | None = None,
) -> SpotTransferAvailability:
    deposit_state = _transfer_state(networks, "deposit_enabled")
    withdraw_state = _transfer_state(networks, "withdraw_enabled")
    states = {deposit_state, withdraw_state}
    if states == {TransferAvailabilityState.ENABLED}:
        all_enabled = True
    elif states & {TransferAvailabilityState.PARTIAL, TransferAvailabilityState.DISABLED}:
        all_enabled = False
    else:
        all_enabled = None
    return SpotTransferAvailability(
        asset=asset,
        deposit_state=deposit_state,
        withdraw_state=withdraw_state,
        all_enabled=all_enabled,
        publicly_queryable=publicly_queryable,
        source=source,
        observed_at=observed_at,
        networks=networks,
        note=note,
        error=error,
    )


class TradeAvailabilityService:
    def __init__(
        self,
        store: SnapshotStore,
        adapters: list[ExchangeAdapter],
        hyperliquid_service: HyperliquidTradeStatusService,
        client: httpx.AsyncClient | None = None,
        *,
        max_entries: int = 128,
        retention_seconds: float = 120,
        status_cache_seconds: float = 60.0,
        status_cache_max_entries: int = 128,
        per_market_timeout_seconds: float = 4.5,
        per_index_timeout_seconds: float = 4.5,
        account_connection_service: Any | None = None,
    ) -> None:
        self.store = store
        self.adapters = {adapter.name.lower(): adapter for adapter in adapters}
        self.index_component_providers = {
            exchange: INDEX_PROVIDER_CLASSES[exchange](adapter)
            for exchange, adapter in self.adapters.items()
            if exchange in INDEX_PROVIDER_CLASSES
        }
        self.hyperliquid_service = hyperliquid_service
        self.account_connection_service = account_connection_service
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(12.0, connect=5.0, read=10.0, write=5.0, pool=8.0),
            headers=DEFAULT_HEADERS,
            follow_redirects=True,
            limits=DEFAULT_LIMITS,
            http2=False,
            trust_env=True,
        )
        self._owns_client = client is None
        self._cache: OrderedDict[str, tuple[datetime, datetime, Any]] = OrderedDict()
        self._cache_max_entries = max_entries
        self._cache_retention_seconds = retention_seconds
        self._cache_lock = asyncio.Lock()
        self._in_flight: dict[str, asyncio.Task[Any]] = {}
        self._status_cache: OrderedDict[
            tuple[str, str | None, str | None, str | None, str | None],
            tuple[datetime, TradeAvailabilityResult],
        ] = OrderedDict()
        self._status_cache_seconds = status_cache_seconds
        self._status_cache_max_entries = status_cache_max_entries
        self._status_in_flight: dict[
            tuple[str, str | None, str | None, str | None, str | None],
            asyncio.Task[TradeAvailabilityResult],
        ] = {}
        self._per_market_timeout_seconds = per_market_timeout_seconds
        self._per_index_timeout_seconds = per_index_timeout_seconds
        self._auth_backoff_until: dict[tuple[str, str], float] = {}

    async def aclose(self) -> None:
        pending_status = list(self._status_in_flight.values())
        for task in pending_status:
            task.cancel()
        if pending_status:
            await asyncio.gather(*pending_status, return_exceptions=True)
        if self._owns_client and not self._client.is_closed:
            await self._client.aclose()
        # Shared adapters may already be closed by MarketCollector.close() during shutdown.
        for adapter in self.adapters.values():
            client = getattr(adapter, "client", None)
            if client is not None and not client.is_closed:
                await client.aclose()

    async def _get_json(
        self,
        url: str,
        *,
        cache_key: str | None = None,
        cache_seconds: float = 20,
    ) -> Any:
        now = datetime.now(UTC)
        key = cache_key or url
        async with self._cache_lock:
            cached = self._cache.get(key)
            # Reader TTL controls freshness; expires_at is only a retention deadline.
            if cached and now - cached[0] < timedelta(seconds=cache_seconds):
                self._cache.move_to_end(key)
                return cached[2]
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                response = await self._client.get(url)
                response.raise_for_status()
                payload = response.json()
                async with self._cache_lock:
                    stored_at = datetime.now(UTC)
                    expires_at = stored_at + timedelta(
                        seconds=max(cache_seconds, self._cache_retention_seconds),
                    )
                    self._cache[key] = (stored_at, expires_at, payload)
                    self._cache.move_to_end(key)
                    self._prune(stored_at)
                return payload
            except httpx.HTTPStatusError as exc:
                last_error = exc
                status_code = exc.response.status_code
                if 400 <= status_code < 500 and status_code != 429:
                    raise _HttpStatusError(
                        status_code,
                        f"HTTPStatusError: HTTP {status_code}",
                    ) from None
                if attempt == 0:
                    await asyncio.sleep(0.2)
            except (httpx.HTTPError, ValueError) as exc:
                last_error = exc
                if attempt == 0:
                    await asyncio.sleep(0.2)
        detail = f"{last_error.__class__.__name__}: {last_error}" if last_error else "unknown error"
        raise RuntimeError(detail) from last_error

    async def _cached_single_flight(
        self,
        key: str,
        *,
        cache_seconds: float,
        loader: Callable[[], Awaitable[Any]],
    ) -> Any:
        """带 asyncio.shield 的并发合并缓存：网络 I/O 期间绝不持 _cache_lock，单路超时取消不连坐共享任务。"""
        now = datetime.now(UTC)
        async with self._cache_lock:
            cached = self._cache.get(key)
            if cached and now - cached[0] < timedelta(seconds=cache_seconds):
                self._cache.move_to_end(key)
                return cached[2]
            task = self._in_flight.get(key)
            if task is None or task.done():
                async def _run() -> Any:
                    try:
                        value = await loader()
                        async with self._cache_lock:
                            stored_at = datetime.now(UTC)
                            expires_at = stored_at + timedelta(
                                seconds=max(cache_seconds, self._cache_retention_seconds),
                            )
                            self._cache[key] = (stored_at, expires_at, value)
                            self._cache.move_to_end(key)
                            self._prune(stored_at)
                        return value
                    finally:
                        async with self._cache_lock:
                            if self._in_flight.get(key) is asyncio.current_task():
                                self._in_flight.pop(key, None)

                task = asyncio.create_task(_run())
                task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
                self._in_flight[key] = task
        return await asyncio.shield(task)

    def _prune(self, now: datetime) -> None:
        """Prune retention expiry, then LRU overflow; caller holds _cache_lock."""
        expired = [key for key, (_, expires_at, _) in self._cache.items() if expires_at <= now]
        for key in expired:
            del self._cache[key]
        while self._cache and len(self._cache) > self._cache_max_entries:
            self._cache.popitem(last=False)

    def cache_stats(self) -> dict[str, Any]:
        """Read resident counts on the service event loop without exposing raw keys.

        This synchronous method and locked cache mutations do not suspend, so
        another coroutine cannot mutate the cache during this read.
        """
        counts: dict[str, int] = {}
        for key in self._cache:
            prefix, separator, _ = key.partition(":")
            if separator and prefix in EXCHANGE_ORDER:
                category = f"{prefix}:"
            elif key.startswith(("https://", "http://")):
                category = "url"
            else:
                category = "other"
            counts[category] = counts.get(category, 0) + 1
        return {
            "entries": len(self._cache),
            "keys_sample": [
                {"prefix": prefix, "count": count} for prefix, count in sorted(counts.items())
            ],
        }

    def _prune_status_cache(self, now: datetime) -> None:
        ttl = timedelta(seconds=self._status_cache_seconds)
        expired = [
            key
            for key, (stored_at, _) in self._status_cache.items()
            if now - stored_at >= ttl or stored_at > now
        ]
        for key in expired:
            del self._status_cache[key]
        while self._status_cache and len(self._status_cache) > self._status_cache_max_entries:
            self._status_cache.popitem(last=False)

    async def _compute_status(
        self,
        symbol: str,
        *,
        normalized: str,
        selected_exchange: str | None,
        market_type: MarketType | None,
        selected_raw: str | None,
        selected_dex: str | None,
    ) -> TradeAvailabilityResult:
        candidates = self._matching_markets(
            normalized,
            exchange=selected_exchange,
            market_type=market_type,
            raw_symbol=selected_raw,
            dex=selected_dex,
        )
        future_candidates = [
            snapshot for snapshot in candidates if snapshot.market_type == MarketType.FUTURE
        ]

        async def _guarded_diagnose(
            snapshot: MarketSnapshot,
        ) -> tuple[MarketTradeAvailability, str | None]:
            return await asyncio.wait_for(
                self._diagnose_market(snapshot),
                timeout=self._per_market_timeout_seconds,
            )

        # 诊断与指数成分仅依赖 snapshot 基础字段，单轮并发消除第二段整批串行等待。
        all_results = await asyncio.gather(
            *(_guarded_diagnose(market) for market in candidates),
            *(self._index_composition_for_snapshot(market) for market in future_candidates),
            return_exceptions=True,
        )
        diag_results = all_results[: len(candidates)]
        comp_results = all_results[len(candidates) :]

        markets: list[MarketTradeAvailability] = []
        market_by_identity: dict[tuple[str, MarketType, str, str], MarketTradeAvailability] = {}
        errors: dict[str, str] = {}
        for snapshot, result in zip(candidates, diag_results, strict=True):
            key = self._market_key(snapshot)
            if isinstance(result, TimeoutError):
                errors[key] = (
                    f"TimeoutError: 单市场诊断超时（>{self._per_market_timeout_seconds:.1f}s）"
                )
            elif isinstance(result, BaseException):
                errors[key] = f"{result.__class__.__name__}: {result}"
            else:
                market, market_error = result
                markets.append(market)
                market_by_identity[
                    (
                        market.exchange,
                        market.market_type,
                        market.raw_symbol.upper(),
                        market.dex or "",
                    )
                ] = market
                if market_error:
                    errors[key] = market_error
        order = {name: index for index, name in enumerate(EXCHANGE_ORDER)}
        markets.sort(
            key=lambda item: (
                order.get(item.exchange, len(order)),
                0 if item.market_type == MarketType.SPOT else 1,
                item.dex or "",
                item.raw_symbol,
            )
        )

        comp_by_identity: dict[tuple[str, MarketType, str, str], ContractIndexComposition] = {}
        for snapshot, comp_result in zip(future_candidates, comp_results, strict=True):
            identity = (
                snapshot.exchange.lower(),
                snapshot.market_type,
                snapshot.raw_symbol.upper(),
                self._dex(snapshot) or "",
            )
            if isinstance(comp_result, BaseException):
                comp_by_identity[identity] = ContractIndexComposition(
                    exchange=snapshot.exchange.lower(),
                    market_type=snapshot.market_type,
                    symbol=snapshot.symbol,
                    raw_symbol=snapshot.raw_symbol,
                    dex=self._dex(snapshot),
                    status="error",
                    source=INDEX_SOURCE_LABELS.get(
                        snapshot.exchange.lower(), f"{snapshot.exchange.lower()} 官方指数接口"
                    ),
                    index_price=snapshot.index_price,
                    observed_at=snapshot.timestamp,
                    note="官方指数成分接口本次查询失败，未使用其他行情推测成分",
                    error=f"{comp_result.__class__.__name__}: {comp_result}",
                )
            else:
                comp_by_identity[identity] = comp_result

        index_compositions: list[ContractIndexComposition] = []
        for market in markets:
            if market.market_type != MarketType.FUTURE:
                continue
            identity = (
                market.exchange,
                market.market_type,
                market.raw_symbol.upper(),
                market.dex or "",
            )
            comp = comp_by_identity.get(identity)
            if comp is None:
                continue
            if comp.index_price is None and market.index_price is not None and (
                comp.status != "not_returned"
                or comp.exchange in {"aster", "lighter", "rh-lighter", "arcus"}
                or self.index_component_providers.get(comp.exchange) is not None
            ):
                comp = comp.model_copy(update={"index_price": market.index_price})
            index_compositions.append(comp)

        observed_at = max((item.observed_at for item in markets), default=datetime.now(UTC))
        return TradeAvailabilityResult(
            query=symbol,
            observed_at=observed_at,
            markets=markets,
            index_compositions=index_compositions,
            coverage=_coverage(),
            errors=errors,
            limitations=[
                "公开状态不等于账户可下单：余额、仓位、保证金、地区、权限和风控需要私有账户或真实订单错误才能确认。",
                "系统不发送探测订单；平仓状态回答已有对应仓位时公开市场是否允许 Reduce Only，未知不会推断为可用。",
                "0.1% 与 1% 深度为本次订单簿快照且手续费未计入，不构成成交保证。",
                "现货充提按公开逐链开关汇总；未知不等于关闭，账户、地区、地址与维护提示仍可能影响实际充提。",
            ],
        )

    async def fetch_status(
        self,
        symbol: str,
        *,
        exchange: str | None = None,
        market_type: MarketType | None = None,
        raw_symbol: str | None = None,
        dex: str | None = None,
        use_cache: bool = True,
    ) -> TradeAvailabilityResult:
        normalized = normalize_pair_spread_symbol(symbol)
        selected_exchange = exchange.strip().lower() if exchange else None
        selected_raw = raw_symbol.strip().upper() if raw_symbol else None
        selected_dex = dex.strip().lower() if dex and dex.strip() else None
        if not use_cache or self._status_cache_seconds <= 0 or self._status_cache_max_entries <= 0:
            return await self._compute_status(
                symbol,
                normalized=normalized,
                selected_exchange=selected_exchange,
                market_type=market_type,
                selected_raw=selected_raw,
                selected_dex=selected_dex,
            )
        cache_key = (
            normalized,
            selected_exchange,
            market_type.value if market_type is not None else None,
            selected_raw,
            selected_dex,
        )
        now = datetime.now(UTC)
        cached = self._status_cache.get(cache_key)
        if cached is not None and timedelta(0) <= now - cached[0] < timedelta(
            seconds=self._status_cache_seconds
        ):
            self._status_cache.move_to_end(cache_key)
            hit = cached[1]
            return hit.model_copy(update={"query": symbol}) if hit.query != symbol else hit
        task = self._status_in_flight.get(cache_key)
        if task is None or task.done():
            async def _run() -> TradeAvailabilityResult:
                try:
                    value = await self._compute_status(
                        symbol,
                        normalized=normalized,
                        selected_exchange=selected_exchange,
                        market_type=market_type,
                        selected_raw=selected_raw,
                        selected_dex=selected_dex,
                    )
                    # 仅缓存非空且无错误/指数报错的完整结果，避免冷启动空盘或瞬态超时被冻结 60s。
                    if value.markets and not value.errors and not any(
                        comp.status == "error" for comp in value.index_compositions
                    ):
                        stored_at = datetime.now(UTC)
                        self._status_cache[cache_key] = (stored_at, value)
                        self._status_cache.move_to_end(cache_key)
                        self._prune_status_cache(stored_at)
                    return value
                finally:
                    if self._status_in_flight.get(cache_key) is asyncio.current_task():
                        self._status_in_flight.pop(cache_key, None)

            task = asyncio.create_task(_run())
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            self._status_in_flight[cache_key] = task
        result = await asyncio.shield(task)
        return result.model_copy(update={"query": symbol}) if result.query != symbol else result

    async def _index_composition(
        self,
        snapshot: MarketSnapshot,
        market: MarketTradeAvailability,
    ) -> ContractIndexComposition:
        return await self._index_composition_for_snapshot(
            snapshot,
            index_price=market.index_price,
            observed_at=market.market_data_updated_at,
        )

    async def _index_composition_for_snapshot(
        self,
        snapshot: MarketSnapshot,
        *,
        index_price: float | None = None,
        observed_at: datetime | None = None,
    ) -> ContractIndexComposition:
        exchange = snapshot.exchange.lower()
        dex = self._dex(snapshot)
        fallback_index = index_price if index_price is not None else snapshot.index_price
        fallback_time = observed_at or snapshot.timestamp
        source = INDEX_SOURCE_LABELS.get(exchange, f"{exchange} 官方指数接口")
        provider = self.index_component_providers.get(exchange)
        if provider is None:
            notes = {
                "aster": "官方 premiumIndex 仅返回指数价格，未返回成分、来源交易所和权重",
                "hyperliquid": (
                    "官方 metaAndAssetCtxs 返回 oraclePx，但未返回可核验的加权指数成分与权重"
                ),
                "lighter": "官方 orderBookDetails 返回 index_price，但未返回成分、来源交易所和权重",
                "rh-lighter": "官方 orderBookDetails 返回 index_price，但未返回成分、来源交易所和权重",
                "arcus": "官方 markets 返回 oraclePrice，但未返回可核验的加权指数成分与权重",
            }
            return ContractIndexComposition(
                exchange=exchange,
                market_type=snapshot.market_type,
                symbol=snapshot.symbol,
                raw_symbol=snapshot.raw_symbol,
                dex=dex,
                status="not_returned",
                source=source,
                index_price=fallback_index if exchange in {"aster", "lighter", "rh-lighter", "arcus"} else None,
                observed_at=fallback_time,
                note=notes.get(exchange, "官方公开接口未返回指数成分、价格和权重"),
            )
        try:
            component_snapshot = await asyncio.wait_for(
                provider.fetch_market_component(snapshot),
                timeout=self._per_index_timeout_seconds,
            )
        except TimeoutError:
            return ContractIndexComposition(
                exchange=exchange,
                market_type=snapshot.market_type,
                symbol=snapshot.symbol,
                raw_symbol=snapshot.raw_symbol,
                dex=dex,
                status="error",
                source=source,
                index_price=fallback_index,
                observed_at=fallback_time,
                note="官方指数成分接口本次查询超时，未使用其他行情推测成分",
                error=f"TimeoutError: 指数成分查询超时（>{self._per_index_timeout_seconds:.1f}s）",
            )
        except Exception as exc:  # noqa: BLE001 - index data must not drop trade diagnostics.
            return ContractIndexComposition(
                exchange=exchange,
                market_type=snapshot.market_type,
                symbol=snapshot.symbol,
                raw_symbol=snapshot.raw_symbol,
                dex=dex,
                status="error",
                source=source,
                index_price=fallback_index,
                observed_at=fallback_time,
                note="官方指数成分接口本次查询失败，未使用其他行情推测成分",
                error=f"{exc.__class__.__name__}: {exc}",
            )
        if component_snapshot is None or not component_snapshot.components:
            return ContractIndexComposition(
                exchange=exchange,
                market_type=snapshot.market_type,
                symbol=snapshot.symbol,
                raw_symbol=snapshot.raw_symbol,
                dex=dex,
                status="not_returned",
                source=source,
                index_price=fallback_index,
                observed_at=fallback_time,
                note="官方指数成分接口未返回成分列表，未使用其他行情推测成分",
            )
        components = [
            ContractIndexComponent(
                source_exchange=item.source,
                market_type=MarketType.SPOT,
                raw_symbol=item.symbol,
                weight=item.weight,
                price=item.price,
            )
            for item in component_snapshot.components
        ]
        weights = [item.weight for item in components]
        return ContractIndexComposition(
            exchange=exchange,
            market_type=snapshot.market_type,
            symbol=snapshot.symbol,
            raw_symbol=snapshot.raw_symbol,
            dex=dex,
            status="available",
            source=source,
            index_price=component_snapshot.index_price or fallback_index,
            observed_at=component_snapshot.observed_at,
            weight_total=(
                sum(weight for weight in weights if weight is not None)
                if weights and all(weight is not None for weight in weights)
                else None
            ),
            components=components,
            note="仅展示官方指数成分接口原始返回；未补算缺失价格或权重",
        )

    async def fetch_transfer_status(
        self,
        symbol: str,
        *,
        exchange: str,
        raw_symbol: str | None = None,
    ) -> SpotTransferAvailability:
        normalized = normalize_pair_spread_symbol(symbol)
        selected_exchange = exchange.strip().lower()
        candidates = self._matching_markets(
            normalized,
            exchange=selected_exchange,
            market_type=None,
            raw_symbol=None,
            dex=None,
        )
        if not candidates:
            raise ValueError(f"未找到 {selected_exchange} {symbol} 的资产参考市场")
        expected_asset = normalized.removesuffix("USDT")
        preferred = next(
            (
                market
                for market in candidates
                if market.market_type == MarketType.SPOT
                and _spot_asset(market) == expected_asset
            ),
            None,
        )
        selected_raw = raw_symbol.strip().upper() if raw_symbol else None
        if preferred is None and selected_raw:
            preferred = next(
                (market for market in candidates if market.raw_symbol.upper() == selected_raw),
                None,
            )
        reference = preferred or max(candidates, key=lambda market: market.timestamp)
        return await self._spot_transfer_info(reference)

    def _matching_markets(
        self,
        symbol: str,
        *,
        exchange: str | None,
        market_type: MarketType | None,
        raw_symbol: str | None,
        dex: str | None,
    ) -> list[MarketSnapshot]:
        latest: dict[tuple[str, MarketType, str, str], MarketSnapshot] = {}
        for market in self.store.get_all_markets():
            market_exchange = market.exchange.lower()
            market_dex = self._dex(market)
            if market.symbol.upper() != symbol:
                continue
            if exchange and market_exchange != exchange:
                continue
            if market_type and market.market_type != market_type:
                continue
            if raw_symbol and market.raw_symbol.upper() != raw_symbol:
                continue
            if dex and market_dex != dex:
                continue
            key = (market_exchange, market.market_type, market.raw_symbol.upper(), market_dex or "")
            previous = latest.get(key)
            if previous is None or market.timestamp > previous.timestamp:
                latest[key] = market
        return list(latest.values())

    @staticmethod
    def _dex(market: MarketSnapshot) -> str | None:
        if market.exchange.lower() != "hyperliquid":
            return None
        if ":" not in market.raw_symbol:
            return "main"
        return market.raw_symbol.split(":", 1)[0].strip().lower() or "main"

    def _market_key(self, market: MarketSnapshot) -> str:
        dex = self._dex(market)
        return ":".join(
            part
            for part in (
                market.exchange.lower(),
                market.market_type.value,
                dex,
                market.raw_symbol,
            )
            if part
        )

    async def _diagnose_market(
        self,
        market: MarketSnapshot,
    ) -> tuple[MarketTradeAvailability, str | None]:
        if market.exchange.lower() == "hyperliquid":
            return await self._diagnose_hyperliquid(market), None
        requests = [self._public_market_info(market), self._fetch_book(market)]
        if market.market_type == MarketType.SPOT:
            requests.append(self._spot_transfer_info(market))
        results = await asyncio.gather(
            *requests,
            return_exceptions=True,
        )
        info_result, book_result = results[:2]
        metadata_error = None
        if isinstance(info_result, BaseException):
            metadata_error = f"公开状态请求失败：{info_result.__class__.__name__}: {info_result}"
            info = _PublicMarketInfo(
                trading=None,
                buy_allowed=None,
                sell_allowed=None,
                status_code="UNKNOWN",
                source="公开市场元数据",
                restrictions=[metadata_error],
            )
        else:
            info = info_result
        book_error = None
        book: OrderBookSnapshot | None
        if isinstance(book_result, BaseException):
            book_error = f"实时订单簿请求失败：{book_result.__class__.__name__}: {book_result}"
            book = None
        else:
            book = book_result
            if book is None:
                book_error = "实时订单簿接口未返回该原始市场"

        transfer_error = None
        spot_transfer: SpotTransferAvailability | None = None
        if market.market_type == MarketType.SPOT:
            transfer_result = results[2]
            if isinstance(transfer_result, BaseException):
                transfer_error = (
                    "现货充提状态请求失败："
                    f"{transfer_result.__class__.__name__}: {transfer_result}"
                )
                spot_transfer = self._unknown_spot_transfer(
                    market,
                    error=transfer_error,
                )
            else:
                spot_transfer = transfer_result

        best_bid, best_ask, bid_depth_01, ask_depth_01, bid_depth, ask_depth = _book_metrics(
            book,
            contract_size_multiplier=info.contract_size_multiplier,
        )
        # 原始报价空间契约：_fetch_book 返回原始价，若回退至 SnapshotStore 缩放价需先除以 price_multiplier 还原
        mult = _safe_price_multiplier(market.symbol_alias_price_multiplier)
        raw_fallback_bid = market.bid / mult if market.bid else None
        raw_fallback_ask = market.ask / mult if market.ask else None
        raw_mark = (
            info.mark_price
            if info.mark_price is not None
            else (market.mark_price / mult if market.mark_price else None)
        )
        raw_index = (
            info.index_price
            if info.index_price is not None
            else (market.index_price / mult if market.index_price else None)
        )
        display_bid = best_bid if best_bid is not None else raw_fallback_bid
        display_ask = best_ask if best_ask is not None else raw_fallback_ask
        restrictions = list(info.restrictions)
        if book_error:
            restrictions.append(f"{book_error}；买一卖一回退为聚合行情快照")
        now = datetime.now(UTC)
        now_ms = int(now.timestamp() * 1000)

        buy_gate = None
        sell_gate = None
        spot_mid = (
            (display_bid + display_ask) * 0.5
            if (
                market.market_type == MarketType.SPOT
                and display_bid is not None
                and display_ask is not None
                and display_bid > 0
                and display_ask > 0
            )
            else (display_bid or display_ask if market.market_type == MarketType.SPOT else None)
        )
        if info.open_rule is not None or info.live_probe is not None:
            buy_gate = evaluate_rule_open_gate(
                exchange=market.exchange.lower(),
                market_type=market.market_type,
                raw_symbol=market.raw_symbol,
                side="buy",
                rule=info.open_rule,
                reference_price=display_ask,
                mark_price=raw_mark,
                index_price=raw_index,
                spot_mid_price=spot_mid,
                live_probe=info.live_probe,
                price_multiplier=1.0,
                now_ms=now_ms,
                block_headroom_pct=OPEN_GATE_HARD_BREACH_HEADROOM_PCT,
                approx_block_headroom_pct=OPEN_GATE_HARD_BREACH_HEADROOM_PCT,
                include_volatile_warning=False,
            )
            sell_gate = evaluate_rule_open_gate(
                exchange=market.exchange.lower(),
                market_type=market.market_type,
                raw_symbol=market.raw_symbol,
                side="sell",
                rule=info.open_rule,
                reference_price=display_bid,
                mark_price=raw_mark,
                index_price=raw_index,
                spot_mid_price=spot_mid,
                live_probe=info.live_probe,
                price_multiplier=1.0,
                now_ms=now_ms,
                block_headroom_pct=OPEN_GATE_HARD_BREACH_HEADROOM_PCT,
                approx_block_headroom_pct=OPEN_GATE_HARD_BREACH_HEADROOM_PCT,
                include_volatile_warning=False,
            )
            side_labels = (
                (("买入", buy_gate), ("卖出", sell_gate))
                if market.market_type == MarketType.SPOT
                else (("开多", buy_gate), ("开空", sell_gate))
            )
            for label, gv in side_labels:
                if gv.state in {"tight", "blocked"} and gv.detail and gv.detail not in restrictions:
                    restrictions.append(f"{label}：{gv.detail}")

        buy_limit_price = buy_gate.limit_price if buy_gate is not None else None
        sell_limit_price = sell_gate.limit_price if sell_gate is not None else None
        compliant_sell_depth_usdt: float | None = None
        blocked_bid_levels_count: int | None = None
        if book is not None and book.bids and sell_limit_price is not None and sell_limit_price > 0:
            size_scale = 1.0 if book.contract_size_applied else info.contract_size_multiplier
            sell_liq = evaluate_compliant_liquidity(
                book.bids,
                side="bid",
                limit_price=sell_limit_price,
                size_scale=size_scale,
            )
            if sell_liq is not None:
                compliant_sell_depth_usdt = round(sell_liq.compliant_depth_usdt, 2)
                blocked_bid_levels_count = sell_liq.blocked_levels_count
        buy_limit_headroom = (
            round(buy_gate.headroom_pct, 3)
            if (buy_gate is not None and buy_gate.headroom_pct is not None)
            else None
        )
        sell_limit_headroom = (
            round(sell_gate.headroom_pct, 3)
            if (sell_gate is not None and sell_gate.headroom_pct is not None)
            else None
        )
        price_limit_source = (
            (buy_gate.source if (buy_gate is not None and buy_gate.limit_price is not None) else None)
            or (sell_gate.source if (sell_gate is not None and sell_gate.limit_price is not None) else None)
        )
        oi_ratio = (
            (buy_gate.oi_ratio_pct if (buy_gate is not None and buy_gate.oi_ratio_pct is not None) else None)
            or (sell_gate.oi_ratio_pct if (sell_gate is not None and sell_gate.oi_ratio_pct is not None) else None)
        )
        combined_error = "；".join(
            item for item in (metadata_error, book_error, transfer_error) if item
        ) or None
        result = MarketTradeAvailability(
            exchange=market.exchange.lower(),
            market_type=market.market_type,
            symbol=market.symbol,
            raw_symbol=market.raw_symbol,
            dex=self._dex(market),
            coverage_tier=_coverage_tier(market.exchange.lower()),
            observed_at=now,
            market_data_updated_at=market.timestamp,
            orderbook_updated_at=book.timestamp if book is not None else market.timestamp,
            orderbook_source="实时订单簿" if book is not None else "聚合行情回退",
            public_status_code=info.status_code,
            public_status_source=info.source,
            public_restrictions=restrictions,
            diagnostics=_diagnostics(info, metadata_error),
            best_bid=display_bid,
            best_ask=display_ask,
            bid_depth_01pct_usdt=bid_depth_01,
            ask_depth_01pct_usdt=ask_depth_01,
            bid_depth_1pct_usdt=bid_depth,
            ask_depth_1pct_usdt=ask_depth,
            volume_24h_usdt=market.volume_24h_usdt or info.volume_24h_usdt,
            funding_rate_pct=(
                market.funding_rate_pct
                if market.funding_rate_pct is not None
                else info.funding_rate_pct
            ),
            funding_next_rate_pct=market.funding_next_rate_pct,
            funding_interval_hours=market.funding_interval_hours or info.funding_interval_hours,
            funding_next_time=market.funding_next_time,
            mark_price=raw_mark,
            index_price=raw_index,
            maker_fee_pct=info.maker_fee_pct,
            taker_fee_pct=info.taker_fee_pct,
            market_multiplier=market.symbol_alias_price_multiplier,
            contract_size_multiplier=info.contract_size_multiplier,
            buy_limit_price=buy_limit_price,
            sell_limit_price=sell_limit_price,
            buy_limit_headroom_pct=buy_limit_headroom,
            sell_limit_headroom_pct=sell_limit_headroom,
            price_limit_source=price_limit_source,
            open_interest_ratio_pct=round(oi_ratio, 1) if oi_ratio is not None else None,
            compliant_sell_depth_usdt=compliant_sell_depth_usdt,
            blocked_bid_levels_count=blocked_bid_levels_count,
            spot_transfer=spot_transfer,
            buy_open=_open_action(
                side="buy",
                info=info,
                price=best_ask,
                depth=ask_depth,
                gate_verdict=buy_gate,
            ),
            sell_open=_open_action(
                side="sell",
                info=info,
                price=best_bid,
                depth=bid_depth,
                gate_verdict=sell_gate,
            ),
            buy_reduce_only=_reduce_action(
                market_type=market.market_type,
                side="buy",
                closes="空",
                info=info,
                price=best_ask,
                depth=ask_depth,
            ),
            sell_reduce_only=_reduce_action(
                market_type=market.market_type,
                side="sell",
                closes="多",
                info=info,
                price=best_bid,
                depth=bid_depth,
            ),
        )
        return result, combined_error

    async def _fetch_book(self, market: MarketSnapshot) -> OrderBookSnapshot | None:
        adapter = self.adapters.get(market.exchange.lower())
        if adapter is None:
            raise RuntimeError("没有对应交易所订单簿适配器")
        return await adapter.fetch_order_book(
            market.symbol_alias_original_symbol or market.symbol,
            market.market_type,
            market.raw_symbol,
            limit=100,
        )

    async def _diagnose_hyperliquid(self, snapshot: MarketSnapshot) -> MarketTradeAvailability:
        dex = self._dex(snapshot) or "main"
        result = await self.hyperliquid_service.fetch_status(
            snapshot.symbol,
            dex=dex,
            raw_symbol=snapshot.raw_symbol,
        )
        source = next(
            (
                item
                for item in result.markets
                if item.dex == dex and item.raw_symbol.upper() == snapshot.raw_symbol.upper()
            ),
            None,
        )
        if source is None:
            raise RuntimeError("Hyperliquid 公开接口未返回指定 DEX 原始市场")

        def action(value: Any) -> TradeActionStatus:
            state = TradeAvailabilityState(value.state.value)
            if state == TradeAvailabilityState.CONDITIONAL:
                state = TradeAvailabilityState.AVAILABLE
            return TradeActionStatus(
                state=state,
                reason_code=(
                    "REDUCE_ONLY_AVAILABLE"
                    if value.state.value == "conditional"
                    else value.reason_code
                ),
                reason=(
                    "公开规则允许已有对应仓位使用 Reduce Only 减仓"
                    if value.state.value == "conditional"
                    else value.reason
                ),
                scope=TradeEvidenceScope.PUBLIC_MARKET,
                executable_price=value.executable_price,
                depth_1pct_usdt=value.depth_1pct_usdt,
            )

        restrictions: list[str] = []
        if source.at_open_interest_cap is True:
            restrictions.append("官方 OI 已达上限，普通增仓受限")
        if source.is_delisted:
            restrictions.append("官方元数据标记已下架")
        info = _PublicMarketInfo(
            trading=not source.is_delisted,
            buy_allowed=not source.is_delisted and source.at_open_interest_cap is False,
            sell_allowed=not source.is_delisted and source.at_open_interest_cap is False,
            status_code=(
                "DELISTED"
                if source.is_delisted
                else "OPEN_INTEREST_CAP"
                if source.at_open_interest_cap is True
                else "TRADING"
                if source.at_open_interest_cap is False
                else "CAP_UNKNOWN"
            ),
            source="Hyperliquid public info API",
            restrictions=restrictions,
            force_reduce_only=source.at_open_interest_cap is True,
        )
        return MarketTradeAvailability(
            exchange="hyperliquid",
            market_type=MarketType.FUTURE,
            symbol=source.symbol,
            raw_symbol=source.raw_symbol,
            dex=source.dex,
            coverage_tier="existing",
            observed_at=source.observed_at,
            market_data_updated_at=snapshot.timestamp,
            orderbook_updated_at=source.observed_at,
            orderbook_source="Hyperliquid l2Book",
            public_status_code=info.status_code,
            public_status_source=info.source,
            public_restrictions=restrictions,
            diagnostics=_diagnostics(info, None),
            best_bid=source.best_bid,
            best_ask=source.best_ask,
            bid_depth_01pct_usdt=source.bid_depth_01pct_usdt,
            ask_depth_01pct_usdt=source.ask_depth_01pct_usdt,
            bid_depth_1pct_usdt=source.bid_depth_1pct_usdt,
            ask_depth_1pct_usdt=source.ask_depth_1pct_usdt,
            volume_24h_usdt=source.volume_24h_usdt,
            funding_rate_pct=source.funding_rate_pct,
            funding_interval_hours=source.funding_interval_hours,
            mark_price=source.mark_price,
            index_price=source.oracle_price,
            market_multiplier=snapshot.symbol_alias_price_multiplier,
            buy_open=action(source.buy_open),
            sell_open=action(source.sell_open),
            buy_reduce_only=action(source.buy_reduce_only),
            sell_reduce_only=action(source.sell_reduce_only),
        )

    def _unknown_spot_transfer(
        self,
        market: MarketSnapshot,
        *,
        error: str | None = None,
        note: str | None = None,
    ) -> SpotTransferAvailability:
        exchange = market.exchange.lower()
        sources = {
            "binance": "Binance public asset service",
            "okx": "OKX asset currencies（需 API Key）",
            "bybit": "Bybit coin info（需 API Key）",
            "gate": "Gate spot currencies",
            "bitget": "Bitget spot public coins",
            "aster": "Aster 公开接口",
            "lighter": "Lighter 公开接口",
        }
        unsupported_notes = {
            "okx": "官方充提币种接口需要 API Key；当前未接入账户凭据，不能公开核验",
            "bybit": "官方充提币种接口需要 API Key；当前未接入账户凭据，不能公开核验",
            "aster": "尚未找到已验证、可匿名访问的官方逐币充提状态接口",
            "lighter": "尚未接入可按现货币种核验的公开充提状态接口",
        }
        return _spot_transfer_status(
            asset=_spot_asset(market),
            source=sources.get(exchange, f"{market.exchange} 公开接口"),
            networks=[],
            publicly_queryable=exchange in PUBLIC_TRANSFER_EXCHANGES,
            note=note or unsupported_notes.get(exchange, "公开接口未返回可核验的逐链充提状态"),
            error=error,
        )

    async def _spot_transfer_info(self, market: MarketSnapshot) -> SpotTransferAvailability:
        exchange = market.exchange.lower()
        handler = getattr(self, f"_transfer_{exchange}", None)
        if handler is None:
            return self._unknown_spot_transfer(market)
        return await handler(market)

    def _prune_auth_backoff(self, now_mono: float | None = None) -> None:
        now_m = monotonic() if now_mono is None else now_mono
        expired = [k for k, until in self._auth_backoff_until.items() if until <= now_m]
        for k in expired:
            self._auth_backoff_until.pop(k, None)

    def _set_auth_backoff(self, exchange: str, ver_key: str) -> None:
        now_m = monotonic()
        self._prune_auth_backoff(now_m)
        self._auth_backoff_until[(exchange, ver_key)] = now_m + _TRANSFER_AUTH_BACKOFF_SECONDS

    async def _get_readonly_credential_candidates(
        self,
        exchange: str,
    ) -> list[tuple[str, Any]]:
        if exchange.strip().lower() == "gate_crossex":
            return []
        cred_service = self.account_connection_service
        if cred_service is None:
            return []
        list_fn = getattr(cred_service, "list_readonly_credentials", None)
        if callable(list_fn):
            return list(await list_fn(exchange))
        get_fn = getattr(cred_service, "get_readonly_credentials", None)
        if callable(get_fn):
            single = await get_fn(exchange)
            return [single] if single is not None else []
        return []

    async def _fetch_public_json(self, url: str) -> Any:
        """无缓存公开 GET（供 _cached_single_flight loader 直调，避免与 _get_json 同 key 双写 _cache）。"""
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                response = await self._client.get(url)
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code
                if 400 <= status_code < 500 and status_code != 429:
                    raise _HttpStatusError(status_code, f"HTTPStatusError: HTTP {status_code}") from None
                last_error = exc
                if attempt == 0:
                    await asyncio.sleep(0.2)
            except (httpx.HTTPError, ValueError) as exc:
                last_error = exc
                if attempt == 0:
                    await asyncio.sleep(0.2)
        detail = f"{last_error.__class__.__name__}: {last_error}" if last_error else "unknown error"
        raise RuntimeError(detail) from last_error

    async def _fetch_signed_json(
        self,
        url: str,
        *,
        headers: dict[str, str],
    ) -> tuple[int, Any]:
        """执行带鉴权头的轻量只读 GET 请求；全异常强制剥离 request/headers，绝不向日志、栈帧或响应泄漏凭据。"""
        try:
            response = await self._client.get(url, headers=headers)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 涵盖 UnicodeEncodeError/InvalidURL/SSLError/RuntimeError，彻底剥离明文头
            raise RuntimeError(f"TransferSignedRequestError: {type(exc).__name__}") from None
        status_code = response.status_code
        try:
            payload = response.json()
        except Exception:  # noqa: BLE001
            payload = None
        if status_code >= 500:
            raise RuntimeError(f"HTTPStatusError: HTTP {status_code}") from None
        return status_code, payload

    async def _get_binance_transfer_map(
        self,
        *,
        cache_seconds: float = 60.0,
    ) -> dict[str, tuple[tuple[SpotTransferNetworkStatus, ...], bool | None, bool | None, bool | None]]:
        """拉取并仅缓存精简后的 Binance 现货充提索引，立即释放数 MB 原始 JSON 保护 1.9G 内存。"""
        async def _load() -> dict[
            str, tuple[tuple[SpotTransferNetworkStatus, ...], bool | None, bool | None, bool | None]
        ]:
            last_error: Exception | None = None
            payload: Any = None
            url = "https://www.binance.com/bapi/capital/v1/public/capital/getNetworkCoinAll"
            for attempt in range(2):
                try:
                    response = await self._client.get(url)
                    response.raise_for_status()
                    payload = response.json()
                    break
                except httpx.HTTPStatusError as exc:
                    status_code = exc.response.status_code
                    if 400 <= status_code < 500 and status_code != 429:
                        raise _HttpStatusError(status_code, f"HTTPStatusError: HTTP {status_code}") from None
                    last_error = exc
                    if attempt == 0:
                        await asyncio.sleep(0.2)
                except (httpx.HTTPError, ValueError) as exc:
                    last_error = exc
                    if attempt == 0:
                        await asyncio.sleep(0.2)
            else:
                detail = f"{last_error.__class__.__name__}: {last_error}" if last_error else "unknown error"
                raise RuntimeError(detail) from last_error

            if not isinstance(payload, dict) or str(payload.get("code")) != "000000":
                raise RuntimeError("Binance public asset service 返回异常")
            compact: dict[
                str, tuple[tuple[SpotTransferNetworkStatus, ...], bool | None, bool | None, bool | None]
            ] = {}
            for row in payload.get("data", []) if isinstance(payload.get("data"), list) else ():
                if not isinstance(row, dict):
                    continue
                coin = str(row.get("coin") or "").strip().upper()
                if not coin:
                    continue
                networks = tuple(
                    SpotTransferNetworkStatus(
                        network=str(item.get("networkDisplay") or item.get("network") or "UNKNOWN"),
                        deposit_enabled=_optional_bool(item.get("depositEnable")),
                        withdraw_enabled=_optional_bool(item.get("withdrawEnable")),
                    )
                    for item in (row.get("networkList") if isinstance(row.get("networkList"), list) else ())
                    if isinstance(item, dict)
                )
                compact[coin] = (
                    networks,
                    _optional_bool(row.get("depositAllEnable")),
                    _optional_bool(row.get("withdrawAllEnable")),
                    _optional_bool(row.get("trading")),
                )
            return compact

        return await self._cached_single_flight(
            "binance:spot:transfer-assets",
            cache_seconds=cache_seconds,
            loader=_load,
        )

    async def _query_binance_asset(
        self,
        asset: str,
        *,
        has_spot_market: bool,
        cache_seconds: float = 60.0,
    ) -> tuple[str, SpotTransferAvailability]:
        asset_up = asset.strip().upper()
        transfer_map = await self._get_binance_transfer_map(cache_seconds=cache_seconds)
        entry = transfer_map.get(asset_up)
        if entry is None:
            status = "no_spot" if not has_spot_market else "ok"
            note = (
                "Binance 未上线该现货币种"
                if not has_spot_market
                else "Binance 公开币种列表未返回该现货资产"
            )
            return status, _spot_transfer_status(
                asset=asset_up,
                source="Binance public asset service",
                networks=[],
                publicly_queryable=True,
                note=note,
            )
        networks_tuple, dep_all, wd_all, trading = entry
        if trading is False and not has_spot_market:
            return "no_spot", _spot_transfer_status(
                asset=asset_up,
                source="Binance public asset service",
                networks=[],
                publicly_queryable=True,
                note="Binance 该资产当前未开启现货交易",
            )
        networks = list(networks_tuple)
        if not networks:
            networks = [
                SpotTransferNetworkStatus(
                    network="全部网络",
                    deposit_enabled=dep_all,
                    withdraw_enabled=wd_all,
                )
            ]
        return "ok", _spot_transfer_status(
            asset=asset_up,
            source="Binance public asset service",
            networks=networks,
            publicly_queryable=True,
            note="按公开返回的逐链开关汇总；账户、地区和地址限制未核验",
            observed_at=datetime.now(UTC),
        )

    async def _query_gate_asset(
        self,
        asset: str,
        *,
        has_spot_market: bool,
        cache_seconds: float = 60.0,
    ) -> tuple[str, SpotTransferAvailability]:
        asset_up = asset.strip().upper()
        if not _ASCII_ASSET_RE.fullmatch(asset_up) and not has_spot_market:
            return "no_spot", _spot_transfer_status(
                asset=asset_up,
                source="Gate spot currencies",
                networks=[],
                publicly_queryable=True,
                note="非标准现货资产名，跳过 Gate 充提查询",
            )
        encoded = quote(asset_up, safe="")
        url = f"https://api.gateio.ws/api/v4/spot/currencies/{encoded}"

        async def _load_gate() -> tuple[str, dict[str, Any] | None]:
            try:
                raw = await self._fetch_public_json(url)
            except _HttpStatusError as exc:
                if exc.status_code in {400, 404}:
                    return "missing", None
                raise
            if not isinstance(raw, dict):
                raise TypeError("Gate spot currencies 返回异常")
            return "found", raw

        kind, payload = await self._cached_single_flight(
            f"gate:spot:transfer:{asset_up}",
            cache_seconds=cache_seconds,
            loader=_load_gate,
        )
        if kind == "missing" or payload is None:
            if not has_spot_market:
                return "no_spot", _spot_transfer_status(
                    asset=asset_up,
                    source="Gate spot currencies",
                    networks=[],
                    publicly_queryable=True,
                    note="Gate 未上线该现货币种",
                )
            return "ok", _spot_transfer_status(
                asset=asset_up,
                source="Gate spot currencies",
                networks=[],
                publicly_queryable=True,
                note="Gate 公开币种接口未返回该现货资产",
            )
        if (
            not has_spot_market
            and (
                _optional_bool(payload.get("delisted")) is True
                or _optional_bool(payload.get("trade_disabled")) is True
            )
        ):
            return "no_spot", _spot_transfer_status(
                asset=asset_up,
                source="Gate spot currencies",
                networks=[],
                publicly_queryable=True,
                note="Gate 该现货币种已下线或未开启现货交易",
            )
        networks = [
            SpotTransferNetworkStatus(
                network=str(item.get("name") or "UNKNOWN"),
                deposit_enabled=(
                    None
                    if _optional_bool(item.get("deposit_disabled")) is None
                    else not bool(_optional_bool(item.get("deposit_disabled")))
                ),
                withdraw_enabled=(
                    None
                    if _optional_bool(item.get("withdraw_disabled")) is None
                    else not bool(_optional_bool(item.get("withdraw_disabled")))
                ),
            )
            for item in (payload.get("chains") if isinstance(payload.get("chains"), list) else ())
            if isinstance(item, dict)
        ]
        if not networks:
            deposit_disabled = _optional_bool(payload.get("deposit_disabled"))
            withdraw_disabled = _optional_bool(payload.get("withdraw_disabled"))
            networks = [
                SpotTransferNetworkStatus(
                    network=str(payload.get("chain") or "默认网络"),
                    deposit_enabled=None if deposit_disabled is None else not deposit_disabled,
                    withdraw_enabled=None if withdraw_disabled is None else not withdraw_disabled,
                )
            ]
        return "ok", _spot_transfer_status(
            asset=asset_up,
            source="Gate spot currencies",
            networks=networks,
            publicly_queryable=True,
            note="按公开返回的逐链开关汇总；延迟提现仍按开放处理并需结合平台提示",
            observed_at=datetime.now(UTC),
        )

    async def _query_bitget_asset(
        self,
        asset: str,
        *,
        has_spot_market: bool,
        cache_seconds: float = 60.0,
    ) -> tuple[str, SpotTransferAvailability]:
        asset_up = asset.strip().upper()
        if not _ASCII_ASSET_RE.fullmatch(asset_up) and not has_spot_market:
            return "no_spot", _spot_transfer_status(
                asset=asset_up,
                source="Bitget spot public coins",
                networks=[],
                publicly_queryable=True,
                note="非标准现货资产名，跳过 Bitget 充提查询",
            )
        encoded = quote(asset_up, safe="")
        payload = await self._cached_single_flight(
            f"bitget:spot:transfer:{asset_up}",
            cache_seconds=cache_seconds,
            loader=lambda: self._fetch_public_json(
                f"https://api.bitget.com/api/v2/spot/public/coins?coin={encoded}"
            ),
        )
        if not isinstance(payload, dict) or str(payload.get("code")) != "00000":
            raise RuntimeError("Bitget spot public coins 返回异常")
        row = self._find(payload.get("data", []), "coin", asset_up)
        if row is None:
            status = "no_spot" if not has_spot_market else "ok"
            note = (
                "Bitget 未上线该现货币种"
                if not has_spot_market
                else "Bitget 公开币种列表未返回该现货资产"
            )
            return status, _spot_transfer_status(
                asset=asset_up,
                source="Bitget spot public coins",
                networks=[],
                publicly_queryable=True,
                note=note,
            )
        networks = [
            SpotTransferNetworkStatus(
                network=str(item.get("chain") or "UNKNOWN"),
                deposit_enabled=_optional_bool(item.get("rechargeable")),
                withdraw_enabled=_optional_bool(item.get("withdrawable")),
            )
            for item in (row.get("chains") if isinstance(row.get("chains"), list) else ())
            if isinstance(item, dict)
        ]
        return "ok", _spot_transfer_status(
            asset=asset_up,
            source="Bitget spot public coins",
            networks=networks,
            publicly_queryable=True,
            note="按公开返回的逐链 rechargeable / withdrawable 开关汇总",
            observed_at=datetime.now(UTC),
        )

    async def _query_okx_asset(
        self,
        asset: str,
        *,
        has_spot_market: bool,
        cache_seconds: float = 60.0,
    ) -> tuple[str, SpotTransferAvailability]:
        asset_up = asset.strip().upper()
        if not _ASCII_ASSET_RE.fullmatch(asset_up) and not has_spot_market:
            return "no_spot", _spot_transfer_status(
                asset=asset_up,
                source="OKX asset currencies（需 API Key）",
                networks=[],
                publicly_queryable=False,
                note="非标准现货资产名，跳过 OKX 充提查询",
            )
        cred_candidates = await self._get_readonly_credential_candidates("okx")
        if not cred_candidates:
            return "needs_key", _spot_transfer_status(
                asset=asset_up,
                source="OKX asset currencies（需 API Key）",
                networks=[],
                publicly_queryable=False,
                note="官方充提币种接口需要 API Key；当前未接入账户凭据，不能公开核验",
            )
        now_m = monotonic()
        self._prune_auth_backoff(now_m)
        qs = f"ccy={quote(asset_up, safe='')}"
        request_path = f"/api/v5/asset/currencies?{qs}"
        url = f"https://www.okx.com{request_path}"

        saw_auth_error = False
        for ver_key, creds in cred_candidates:
            backoff_key = ("okx", ver_key)
            if now_m < self._auth_backoff_until.get(backoff_key, 0.0):
                saw_auth_error = True
                continue

            async def _load_okx(
                _creds: Any = creds,
                _ver_key: str = ver_key,
            ) -> tuple[str, list[SpotTransferNetworkStatus], str]:
                ts = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
                sign_raw = f"{ts}GET{request_path}".encode("utf-8")
                sig = base64.b64encode(
                    hmac.new(_creds.api_secret.encode("utf-8"), sign_raw, hashlib.sha256).digest()
                ).decode("ascii")
                headers = {
                    "OK-ACCESS-KEY": _creds.api_key,
                    "OK-ACCESS-SIGN": sig,
                    "OK-ACCESS-TIMESTAMP": ts,
                    "OK-ACCESS-PASSPHRASE": _creds.passphrase,
                }
                status_code, payload = await self._fetch_signed_json(url, headers=headers)
                code = str(payload.get("code", "")) if isinstance(payload, dict) else ""
                if status_code in {401, 403} or code.startswith("501"):
                    self._set_auth_backoff("okx", _ver_key)
                    raise PermissionError(f"OKX 鉴权失败 (code={code or status_code})")
                if code == "51000":
                    return "missing", [], "OKX 未返回该现货币种"
                if status_code >= 400 or not isinstance(payload, dict) or code != "0":
                    raise RuntimeError(f"OKX asset currencies 返回异常 (code={code or status_code})")
                rows = payload.get("data")
                if not isinstance(rows, list) or not rows:
                    return "missing", [], "OKX 未返回该现货币种"
                prefix = f"{asset_up}-"
                networks: list[SpotTransferNetworkStatus] = []
                for item in rows:
                    if not isinstance(item, dict):
                        continue
                    raw_chain = str(item.get("chain") or "UNKNOWN").strip()
                    display_chain = (
                        raw_chain[len(prefix):]
                        if raw_chain.upper().startswith(prefix) and len(raw_chain) > len(prefix)
                        else raw_chain
                    )
                    networks.append(
                        SpotTransferNetworkStatus(
                            network=display_chain or "UNKNOWN",
                            deposit_enabled=_optional_bool(item.get("canDep")),
                            withdraw_enabled=_optional_bool(item.get("canWd")),
                        )
                    )
                return "found", networks, "按 OKX 只读 API 返回的逐链 canDep / canWd 开关汇总"

            try:
                kind, networks, note = await self._cached_single_flight(
                    f"okx:spot:transfer:{ver_key}:{asset_up}",
                    cache_seconds=cache_seconds,
                    loader=_load_okx,
                )
            except PermissionError:
                saw_auth_error = True
                continue
            if kind == "missing":
                status = "no_spot" if not has_spot_market else "ok"
                return status, _spot_transfer_status(
                    asset=asset_up,
                    source="OKX asset currencies（只读 API）",
                    networks=[],
                    publicly_queryable=False,
                    note="OKX 未上线该现货币种" if not has_spot_market else note,
                )
            return "ok", _spot_transfer_status(
                asset=asset_up,
                source="OKX asset currencies（只读 API）",
                networks=networks,
                publicly_queryable=False,
                note=note,
                observed_at=datetime.now(UTC),
            )
        return ("auth_error" if saw_auth_error else "needs_key"), _spot_transfer_status(
            asset=asset_up,
            source="OKX asset currencies（只读 API）",
            networks=[],
            publicly_queryable=False,
            note="OKX 只读 API Key 鉴权或权限校验失败，请在「账户连接」核对 Key/Passphrase/IP 白名单",
        )

    async def _query_bybit_asset(
        self,
        asset: str,
        *,
        has_spot_market: bool,
        cache_seconds: float = 60.0,
    ) -> tuple[str, SpotTransferAvailability]:
        asset_up = asset.strip().upper()
        if not _ASCII_ASSET_RE.fullmatch(asset_up) and not has_spot_market:
            return "no_spot", _spot_transfer_status(
                asset=asset_up,
                source="Bybit coin info（需 API Key）",
                networks=[],
                publicly_queryable=False,
                note="非标准现货资产名，跳过 Bybit 充提查询",
            )
        cred_candidates = await self._get_readonly_credential_candidates("bybit")
        if not cred_candidates:
            return "needs_key", _spot_transfer_status(
                asset=asset_up,
                source="Bybit coin info（需 API Key）",
                networks=[],
                publicly_queryable=False,
                note="官方充提币种接口需要 API Key；当前未接入账户凭据，不能公开核验",
            )
        now_m = monotonic()
        self._prune_auth_backoff(now_m)
        qs = f"coin={quote(asset_up, safe='')}"
        url = f"https://api.bybit.com/v5/asset/coin/query-info?{qs}"

        saw_auth_error = False
        for ver_key, creds in cred_candidates:
            backoff_key = ("bybit", ver_key)
            if now_m < self._auth_backoff_until.get(backoff_key, 0.0):
                saw_auth_error = True
                continue

            async def _load_bybit(
                _creds: Any = creds,
                _ver_key: str = ver_key,
            ) -> tuple[str, list[SpotTransferNetworkStatus], str]:
                ts = str(int(datetime.now(UTC).timestamp() * 1000))
                recv_window = "5000"
                sign_raw = f"{ts}{_creds.api_key}{recv_window}{qs}".encode("utf-8")
                sig = hmac.new(_creds.api_secret.encode("utf-8"), sign_raw, hashlib.sha256).hexdigest()
                headers = {
                    "X-BAPI-API-KEY": _creds.api_key,
                    "X-BAPI-SIGN": sig,
                    "X-BAPI-TIMESTAMP": ts,
                    "X-BAPI-RECV-WINDOW": recv_window,
                }
                status_code, payload = await self._fetch_signed_json(url, headers=headers)
                ret_code = str(payload.get("retCode", "")) if isinstance(payload, dict) else ""
                if status_code in {401, 403} or ret_code in _BYBIT_AUTH_ERROR_CODES:
                    self._set_auth_backoff("bybit", _ver_key)
                    raise PermissionError(f"Bybit 鉴权失败 (retCode={ret_code or status_code})")
                if ret_code == "10001":
                    return "missing", [], "Bybit 未返回该现货币种"
                if status_code >= 400 or not isinstance(payload, dict) or ret_code != "0":
                    raise RuntimeError(f"Bybit coin info 返回异常 (retCode={ret_code or status_code})")
                result_obj = payload.get("result")
                rows = result_obj.get("rows") if isinstance(result_obj, dict) else None
                row = self._find(rows, "coin", asset_up)
                if row is None:
                    return "missing", [], "Bybit 未返回该现货币种"
                chains = row.get("chains") if isinstance(row.get("chains"), list) else ()
                networks = [
                    SpotTransferNetworkStatus(
                        network=str(item.get("chainType") or item.get("chain") or "UNKNOWN"),
                        deposit_enabled=_optional_tri_bool(item.get("chainDeposit")),
                        withdraw_enabled=_optional_tri_bool(item.get("chainWithdraw")),
                    )
                    for item in chains
                    if isinstance(item, dict)
                ]
                return "found", networks, "按 Bybit 只读 API 返回的逐链 chainDeposit / chainWithdraw 开关汇总"

            try:
                kind, networks, note = await self._cached_single_flight(
                    f"bybit:spot:transfer:{ver_key}:{asset_up}",
                    cache_seconds=cache_seconds,
                    loader=_load_bybit,
                )
            except PermissionError:
                saw_auth_error = True
                continue
            if kind == "missing":
                status = "no_spot" if not has_spot_market else "ok"
                return status, _spot_transfer_status(
                    asset=asset_up,
                    source="Bybit coin info（只读 API）",
                    networks=[],
                    publicly_queryable=False,
                    note="Bybit 未上线该现货币种" if not has_spot_market else note,
                )
            return "ok", _spot_transfer_status(
                asset=asset_up,
                source="Bybit coin info（只读 API）",
                networks=networks,
                publicly_queryable=False,
                note=note,
                observed_at=datetime.now(UTC),
            )
        return ("auth_error" if saw_auth_error else "needs_key"), _spot_transfer_status(
            asset=asset_up,
            source="Bybit coin info（只读 API）",
            networks=[],
            publicly_queryable=False,
            note="Bybit 只读 API Key 鉴权或权限校验失败，请在「账户连接」核对 Key/IP 白名单",
        )

    async def _transfer_binance(self, market: MarketSnapshot) -> SpotTransferAvailability:
        _, status_obj = await self._query_binance_asset(_spot_asset(market), has_spot_market=True)
        return status_obj

    async def _transfer_gate(self, market: MarketSnapshot) -> SpotTransferAvailability:
        _, status_obj = await self._query_gate_asset(_spot_asset(market), has_spot_market=True)
        return status_obj

    async def _transfer_bitget(self, market: MarketSnapshot) -> SpotTransferAvailability:
        _, status_obj = await self._query_bitget_asset(_spot_asset(market), has_spot_market=True)
        return status_obj

    async def _transfer_okx(self, market: MarketSnapshot) -> SpotTransferAvailability:
        _, status_obj = await self._query_okx_asset(_spot_asset(market), has_spot_market=True)
        return status_obj

    async def _transfer_bybit(self, market: MarketSnapshot) -> SpotTransferAvailability:
        _, status_obj = await self._query_bybit_asset(_spot_asset(market), has_spot_market=True)
        return status_obj

    @staticmethod
    def _is_non_crypto_or_custom_dex(market: MarketSnapshot | None) -> bool:
        if market is None:
            return False
        if getattr(market, "tradfi_underlying_type", None):
            return True
        dex = (getattr(market, "dex", None) or "").strip().lower()
        return bool(dex and dex != "main")

    def _resolve_venue_spot_candidates(
        self,
        *,
        exchange: str,
        symbol: str,
        display_asset: str,
        base_candidates: list[str],
        all_markets: list[MarketSnapshot],
        reference_market: MarketSnapshot | None,
    ) -> tuple[bool, list[str]]:
        """按交易所独立解析是否已上同源现货及待查币种候选列表（防 KAVA→AVA 串台与 TradFi/HIP-3 碰撞）。"""
        ex_low = exchange.lower()
        sym_up = symbol.strip().upper()
        matched_spots: list[MarketSnapshot] = []
        for m in all_markets:
            if m.exchange.lower() != ex_low or m.market_type != MarketType.SPOT:
                continue
            spot_asset = _spot_asset(m)
            if (
                m.symbol.upper() != sym_up
                and spot_asset not in base_candidates
                and _strip_spot_multiplier_base(spot_asset) != display_asset
            ):
                continue
            if reference_market is not None and not same_asset_eligible(reference_market, m):
                continue
            matched_spots.append(m)
        if matched_spots:
            matched_spots.sort(
                key=lambda item: (
                    item.quote.upper() == "USDT",
                    item.symbol.upper() == sym_up,
                    item.timestamp,
                ),
                reverse=True,
            )
            primary = _spot_asset(matched_spots[0])
            cands = [primary]
            for c in base_candidates:
                if c not in cands:
                    cands.append(c)
            return True, cands
        if self._is_non_crypto_or_custom_dex(reference_market):
            return False, []
        return False, list(base_candidates)

    async def fetch_spot_transfers_summary(
        self,
        symbol: str,
        *,
        exchanges: tuple[str, ...] = TRIAGE_TRANSFER_EXCHANGES,
        reference_market: MarketSnapshot | None = None,
        per_exchange_timeout: float = 1.1,
        cache_seconds: float = 60.0,
    ) -> dict[str, Any]:
        """并发聚合多所现货逐链充提状态（供一屏研判跨所对照与停充提软提醒使用，单所超时/失败独立降级）。"""
        now = datetime.now(UTC)
        now_ms = int(now.timestamp() * 1000)
        display_asset, base_candidates = _extract_symbol_base_candidates(symbol)
        all_markets = self.store.get_all_markets()

        query_handlers: dict[
            str, Callable[..., Awaitable[tuple[str, SpotTransferAvailability]]]
        ] = {
            "binance": self._query_binance_asset,
            "okx": self._query_okx_asset,
            "bybit": self._query_bybit_asset,
            "bitget": self._query_bitget_asset,
            "gate": self._query_gate_asset,
        }

        async def _query_one(
            exchange: str,
            *,
            has_spot: bool,
            candidates: list[str],
        ) -> dict[str, Any]:
            ex_low = exchange.lower()
            if not candidates:
                return {
                    "exchange": ex_low,
                    "asset": display_asset,
                    "has_spot_market": False,
                    "query_status": "no_spot",
                    "deposit_state": TransferAvailabilityState.UNKNOWN.value,
                    "withdraw_state": TransferAvailabilityState.UNKNOWN.value,
                    "enabled_deposit_chains": 0,
                    "enabled_withdraw_chains": 0,
                    "total_chains": 0,
                    "networks": [],
                    "source": f"{ex_low} spot check",
                    "note": "该标的为非加密/专有 DEX 衍生品，该所无同源现货",
                    "observed_at": None,
                }
            handler = query_handlers.get(ex_low)
            if handler is None:
                return {
                    "exchange": ex_low,
                    "asset": candidates[0],
                    "has_spot_market": has_spot,
                    "query_status": "error",
                    "deposit_state": TransferAvailabilityState.UNKNOWN.value,
                    "withdraw_state": TransferAvailabilityState.UNKNOWN.value,
                    "enabled_deposit_chains": 0,
                    "enabled_withdraw_chains": 0,
                    "total_chains": 0,
                    "networks": [],
                    "source": f"{ex_low} spot",
                    "note": "未实现该所充提查询器",
                    "observed_at": None,
                }
            last_qstatus = "no_spot"
            last_obj: SpotTransferAvailability | None = None
            # P1-4：先统一按 has_spot_market=False 探测全部候选（避免首候选未命中钱包名时因 has_spot=True 提前 break/报错导致次候选沦为死代码）
            for cand in candidates:
                qstatus, obj = await handler(
                    cand, has_spot_market=False, cache_seconds=cache_seconds,
                )
                last_qstatus, last_obj = qstatus, obj
                if qstatus != "no_spot":
                    break
            if last_qstatus == "no_spot" and has_spot:
                last_qstatus, last_obj = await handler(
                    candidates[0], has_spot_market=True, cache_seconds=cache_seconds,
                )
            assert last_obj is not None
            nets = list(last_obj.networks)
            en_dep = sum(1 for n in nets if n.deposit_enabled is True)
            en_wd = sum(1 for n in nets if n.withdraw_enabled is True)
            return {
                "exchange": ex_low,
                "asset": last_obj.asset,
                "has_spot_market": has_spot,
                "query_status": last_qstatus,
                "deposit_state": last_obj.deposit_state.value,
                "withdraw_state": last_obj.withdraw_state.value,
                "enabled_deposit_chains": en_dep,
                "enabled_withdraw_chains": en_wd,
                "total_chains": len(nets),
                "networks": [
                    {
                        "network": n.network,
                        "deposit_enabled": n.deposit_enabled,
                        "withdraw_enabled": n.withdraw_enabled,
                    }
                    for n in nets
                ],
                "source": last_obj.source,
                "note": last_obj.note,
                "observed_at": last_obj.observed_at.isoformat() if last_obj.observed_at else None,
            }

        async def _guarded(exchange: str) -> dict[str, Any]:
            ex_low = exchange.lower()
            has_spot, candidates = self._resolve_venue_spot_candidates(
                exchange=ex_low,
                symbol=symbol,
                display_asset=display_asset,
                base_candidates=base_candidates,
                all_markets=all_markets,
                reference_market=reference_market,
            )
            fallback_asset = candidates[0] if candidates else display_asset
            try:
                return await asyncio.wait_for(
                    _query_one(ex_low, has_spot=has_spot, candidates=candidates),
                    timeout=max(0.2, per_exchange_timeout),
                )
            except TimeoutError:
                return {
                    "exchange": ex_low,
                    "asset": fallback_asset,
                    "has_spot_market": has_spot,
                    "query_status": "error",
                    "deposit_state": TransferAvailabilityState.UNKNOWN.value,
                    "withdraw_state": TransferAvailabilityState.UNKNOWN.value,
                    "enabled_deposit_chains": 0,
                    "enabled_withdraw_chains": 0,
                    "total_chains": 0,
                    "networks": [],
                    "source": f"{ex_low} spot transfer",
                    "note": f"查询超时 ({per_exchange_timeout:.1f}s)",
                    "observed_at": None,
                }
            except Exception as exc:  # noqa: BLE001 - 单所异常独立降级
                return {
                    "exchange": ex_low,
                    "asset": fallback_asset,
                    "has_spot_market": has_spot,
                    "query_status": "error",
                    "deposit_state": TransferAvailabilityState.UNKNOWN.value,
                    "withdraw_state": TransferAvailabilityState.UNKNOWN.value,
                    "enabled_deposit_chains": 0,
                    "enabled_withdraw_chains": 0,
                    "total_chains": 0,
                    "networks": [],
                    "source": f"{ex_low} spot transfer",
                    "note": f"查询降级: {type(exc).__name__}",
                    "observed_at": None,
                }

        venues = list(await asyncio.gather(*(_guarded(ex) for ex in exchanges)))
        suspended_exchanges = [
            v["exchange"]
            for v in venues
            if v["query_status"] == "ok"
            and v["has_spot_market"] is True
            and (
                v["deposit_state"] == TransferAvailabilityState.DISABLED.value
                or v["withdraw_state"] == TransferAvailabilityState.DISABLED.value
            )
        ]
        err_count = sum(1 for v in venues if v["query_status"] == "error")
        if err_count == 0:
            overall_status = "ok"
        elif err_count < len(venues):
            overall_status = "degraded"
        else:
            overall_status = "unavailable"
        return {
            "status": overall_status,
            "asset": display_asset,
            "fetched_at_ms": now_ms,
            "error": "" if err_count == 0 else f"{err_count} 家交易所充提查询降级",
            "any_suspended": bool(suspended_exchanges),
            "suspended_exchanges": suspended_exchanges,
            "venues": venues,
        }

    async def _public_market_info(self, market: MarketSnapshot) -> _PublicMarketInfo:
        exchange = market.exchange.lower()
        handler = self._info_lighter if exchange == "rh-lighter" else getattr(self, f"_info_{exchange}", None)
        if handler is None:
            raise RuntimeError("该交易所尚无公开状态诊断器")
        return await handler(market)

    @staticmethod
    def _find(rows: Any, field_name: str, value: str) -> dict[str, Any] | None:
        for item in rows if isinstance(rows, list) else []:
            if isinstance(item, dict) and str(item.get(field_name, "")).upper() == value.upper():
                return item
        return None

    @staticmethod
    def _info_from_rule(
        rule: ContractOpenRule,
        *,
        live_probe: LivePriceLimitSnapshot | None = None,
        maker_fee_pct: float | None = None,
        taker_fee_pct: float | None = None,
        contract_size_multiplier: float = 1.0,
        volume_24h_usdt: float | None = None,
        funding_rate_pct: float | None = None,
        funding_interval_hours: int | None = None,
        mark_price: float | None = None,
        index_price: float | None = None,
    ) -> _PublicMarketInfo:
        return _PublicMarketInfo(
            trading=rule.trading,
            buy_allowed=rule.buy_allowed,
            sell_allowed=rule.sell_allowed,
            status_code=rule.status,
            source=rule.source,
            restrictions=list(rule.restrictions),
            force_reduce_only=rule.force_reduce_only,
            buy_open_blocked=rule.buy_open_blocked,
            sell_open_blocked=rule.sell_open_blocked,
            open_block_reason_code=rule.open_block_reason_code,
            open_block_reason=rule.open_block_reason,
            open_rule=rule,
            live_probe=live_probe,
            maker_fee_pct=maker_fee_pct,
            taker_fee_pct=taker_fee_pct,
            contract_size_multiplier=contract_size_multiplier,
            volume_24h_usdt=volume_24h_usdt,
            funding_rate_pct=funding_rate_pct,
            funding_interval_hours=funding_interval_hours,
            mark_price=mark_price,
            index_price=index_price,
        )

    async def _info_binance(self, market: MarketSnapshot) -> _PublicMarketInfo:
        volume_24h = None
        if market.market_type == MarketType.SPOT:
            url = f"https://data-api.binance.vision/api/v3/exchangeInfo?symbol={quote(market.raw_symbol)}"
            volume_url = f"https://data-api.binance.vision/api/v3/ticker/24hr?symbol={quote(market.raw_symbol)}"
            payload = await self._get_json(url)
            try:
                ticker = await self._get_json(volume_url)
            except RuntimeError:
                ticker = None
            if isinstance(ticker, dict):
                volume_24h = parse_float(ticker.get("quoteVolume"))
            row = self._find(payload.get("symbols", []), "symbol", market.raw_symbol)
            source = "Binance spot exchangeInfo"
        else:
            url = "https://fapi.binance.com/fapi/v1/exchangeInfo"
            payload = await self._get_json(url, cache_key="binance:future:exchangeInfo", cache_seconds=10)
            row = self._find(payload.get("symbols", []), "symbol", market.raw_symbol)
            source = "Binance futures exchangeInfo"
        if row is None:
            return _PublicMarketInfo(False, False, False, "NOT_FOUND", source, ["公开元数据不存在该原始市场"])
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        rule = parse_binance_open_rule(row, market_type=market.market_type, now_ms=now_ms)
        return self._info_from_rule(rule, volume_24h_usdt=volume_24h)

    async def _info_okx(self, market: MarketSnapshot) -> _PublicMarketInfo:
        is_spot = market.market_type == MarketType.SPOT
        inst_type = "SPOT" if is_spot else "SWAP"
        inst_id = _normalize_okx_spot_inst_id(market.raw_symbol) if is_spot else market.raw_symbol
        url = (
            "https://www.okx.com/api/v5/public/instruments"
            f"?instType={inst_type}&instId={quote(inst_id)}"
        )
        pl_url = f"https://www.okx.com/api/v5/public/price-limit?instId={quote(inst_id)}"
        pl_cache_key = f"okx:price-limit:{market.market_type.value}:{inst_id.upper()}"
        if not is_spot:
            oi_url = f"https://www.okx.com/api/v5/public/open-interest?instType=SWAP&instId={quote(inst_id)}"
            results = await asyncio.gather(
                self._get_json(url),
                self._get_json(pl_url, cache_key=pl_cache_key, cache_seconds=5),
                self._get_json(oi_url, cache_key=f"okx:open-interest:{inst_id.upper()}", cache_seconds=10),
                return_exceptions=True,
            )
            if isinstance(results[0], BaseException):
                raise results[0]
            payload = results[0]
            pl_payload = results[1] if isinstance(results[1], dict) else None
            oi_payload = results[2] if isinstance(results[2], dict) else None
        else:
            results = await asyncio.gather(
                self._get_json(url),
                self._get_json(pl_url, cache_key=pl_cache_key, cache_seconds=5),
                return_exceptions=True,
            )
            if isinstance(results[0], BaseException):
                raise results[0]
            payload = results[0]
            pl_payload = results[1] if isinstance(results[1], dict) else None
            oi_payload = None

        row = self._find(payload.get("data", []), "instId", inst_id)
        source = "OKX public instruments"
        if row is None:
            return _PublicMarketInfo(False, False, False, "NOT_FOUND", source, ["公开元数据不存在该原始市场"])

        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        oi_usd: float | None = None
        if oi_payload is not None and str(oi_payload.get("code", "")) == "0":
            oi_rows = oi_payload.get("data")
            if isinstance(oi_rows, list) and oi_rows and isinstance(oi_rows[0], dict):
                oi_usd = parse_float(oi_rows[0].get("oiUsd"))

        rule = parse_okx_open_rule(row, market_type=market.market_type, now_ms=now_ms, oi_usd=oi_usd)
        live_probe: LivePriceLimitSnapshot | None = None
        if pl_payload is not None and str(pl_payload.get("code", "")) == "0":
            pl_rows = pl_payload.get("data")
            pl_row = pl_rows[0] if isinstance(pl_rows, list) and pl_rows and isinstance(pl_rows[0], dict) else None
            if pl_row is not None and _is_truthy_enabled(pl_row.get("enabled")):
                row_type = str(pl_row.get("instType", "")).strip().upper()
                if (not is_spot) or (not row_type) or (row_type in {"SPOT", "MARGIN"}):
                    b_lmt = parse_float(pl_row.get("buyLmt"))
                    s_lmt = parse_float(pl_row.get("sellLmt"))
                    buy_v = b_lmt if (b_lmt is not None and b_lmt > 0) else None
                    sell_v = s_lmt if (s_lmt is not None and s_lmt > 0) else None
                    if buy_v is not None or sell_v is not None:
                        live_probe = LivePriceLimitSnapshot(
                            buy_limit=buy_v,
                            sell_limit=sell_v,
                            oi_ratio_pct=rule.oi_ratio_pct,
                            at_oi_cap=None,
                            source="OKX spot price-limit" if is_spot else "OKX price-limit",
                            observed_at_ms=now_ms,
                            authoritative=True,
                        )

        contract_size = 1.0
        if market.market_type == MarketType.FUTURE:
            ct_val = parse_float(row.get("ctVal"))
            ct_mult = parse_float(row.get("ctMult")) or 1.0
            if ct_val is not None and ct_val > 0:
                contract_size = ct_val * ct_mult
        return self._info_from_rule(
            rule,
            live_probe=live_probe,
            contract_size_multiplier=contract_size,
        )

    async def _info_bybit(self, market: MarketSnapshot) -> _PublicMarketInfo:
        is_spot = market.market_type == MarketType.SPOT
        category = "spot" if is_spot else "linear"
        url = (
            "https://api.bybit.com/v5/market/instruments-info"
            f"?category={category}&symbol={quote(market.raw_symbol)}"
        )
        pl_url = (
            "https://api.bybit.com/v5/market/price-limit"
            f"?category={category}&symbol={quote(market.raw_symbol)}"
        )
        pl_cache_key = f"bybit:price-limit:{market.market_type.value}:{market.raw_symbol.upper()}"
        results = await asyncio.gather(
            self._get_json(url),
            self._get_json(pl_url, cache_key=pl_cache_key, cache_seconds=5),
            return_exceptions=True,
        )
        if isinstance(results[0], BaseException):
            raise results[0]
        payload = results[0]
        pl_payload = results[1] if isinstance(results[1], dict) else None

        rows = payload.get("result", {}).get("list", []) if isinstance(payload, dict) else []
        row = self._find(rows, "symbol", market.raw_symbol)
        source = "Bybit instruments-info"
        if row is None:
            return _PublicMarketInfo(False, False, False, "NOT_FOUND", source, ["公开元数据不存在该原始市场"])

        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        rule = parse_bybit_open_rule(
            row,
            market_type=market.market_type,
            now_ms=now_ms,
            allow_non_perpetual=True,
        )
        assert rule is not None
        live_probe: LivePriceLimitSnapshot | None = None
        if pl_payload is not None and pl_payload.get("retCode") in (0, "0"):
            pl_res = pl_payload.get("result")
            if isinstance(pl_res, dict):
                b_lmt = parse_float(pl_res.get("buyLmt"))
                s_lmt = parse_float(pl_res.get("sellLmt"))
                buy_v = b_lmt if (b_lmt is not None and b_lmt > 0) else None
                sell_v = s_lmt if (s_lmt is not None and s_lmt > 0) else None
                if buy_v is not None or sell_v is not None:
                    live_probe = LivePriceLimitSnapshot(
                        buy_limit=buy_v,
                        sell_limit=sell_v,
                        oi_ratio_pct=None,
                        at_oi_cap=None,
                        source="Bybit spot price-limit" if is_spot else "Bybit price-limit",
                        observed_at_ms=now_ms,
                        authoritative=True,
                    )
        return self._info_from_rule(rule, live_probe=live_probe)

    async def _info_gate(self, market: MarketSnapshot) -> _PublicMarketInfo:
        raw = market.raw_symbol.replace("-", "_")
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        if market.market_type == MarketType.SPOT:
            url = f"https://api.gateio.ws/api/v4/spot/currency_pairs/{quote(raw)}"
            row = await self._get_json(url)
            rule = parse_gate_open_rule(row if isinstance(row, dict) else {}, market_type=MarketType.SPOT, now_ms=now_ms)
            fee = parse_float(row.get("fee")) if isinstance(row, dict) else None
            return self._info_from_rule(rule, maker_fee_pct=fee, taker_fee_pct=fee)
        url = f"https://api.gateio.ws/api/v4/futures/usdt/contracts/{quote(raw)}"
        row = await self._get_json(url)
        row_dict = row if isinstance(row, dict) else {}
        rule = parse_gate_open_rule(row_dict, market_type=MarketType.FUTURE, now_ms=now_ms)
        contract_size = parse_float(row_dict.get("quanto_multiplier")) or 1.0
        maker = parse_float(row_dict.get("maker_fee_rate"))
        taker = parse_float(row_dict.get("taker_fee_rate"))
        return self._info_from_rule(
            rule,
            maker_fee_pct=maker * 100 if maker is not None else None,
            taker_fee_pct=taker * 100 if taker is not None else None,
            contract_size_multiplier=contract_size,
            mark_price=parse_float(row_dict.get("mark_price")),
            index_price=parse_float(row_dict.get("index_price")),
        )

    async def _info_bitget(self, market: MarketSnapshot) -> _PublicMarketInfo:
        if market.market_type == MarketType.SPOT:
            url = f"https://api.bitget.com/api/v2/spot/public/symbols?symbol={quote(market.raw_symbol)}"
            payload = await self._get_json(url)
            row = self._find(payload.get("data", []), "symbol", market.raw_symbol)
            source = "Bitget spot symbols"
        else:
            url = (
                "https://api.bitget.com/api/v2/mix/market/contracts"
                f"?productType=USDT-FUTURES&symbol={quote(market.raw_symbol)}"
            )
            payload = await self._get_json(url)
            row = self._find(payload.get("data", []), "symbol", market.raw_symbol)
            source = "Bitget futures contracts"
        if row is None:
            return _PublicMarketInfo(False, False, False, "NOT_FOUND", source, ["公开元数据不存在该原始市场"])
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        rule = parse_bitget_open_rule(row, market_type=market.market_type, now_ms=now_ms)
        maker = parse_float(row.get("makerFeeRate"))
        taker = parse_float(row.get("takerFeeRate"))
        return self._info_from_rule(
            rule,
            maker_fee_pct=maker * 100 if maker is not None else None,
            taker_fee_pct=taker * 100 if taker is not None else None,
        )

    async def _info_aster(self, market: MarketSnapshot) -> _PublicMarketInfo:
        if market.market_type == MarketType.SPOT:
            url = "https://sapi.asterdex.com/api/v1/exchangeInfo"
            key = "aster:spot:exchangeInfo"
            source = "Aster spot exchangeInfo"
            ticker_url = (
                "https://sapi.asterdex.com/api/v1/ticker/24hr"
                f"?symbol={quote(market.raw_symbol)}"
            )
            payload = await self._get_json(url, cache_key=key)
            ticker = await asyncio.gather(
                self._get_json(ticker_url),
                return_exceptions=True,
            )
            ticker = ticker[0] if isinstance(ticker[0], dict) else None
            premium: dict[str, Any] = {}
        else:
            url = "https://fapi.asterdex.com/fapi/v1/exchangeInfo"
            key = "aster:future:exchangeInfo"
            source = "Aster futures exchangeInfo"
            ticker_url = (
                "https://fapi.asterdex.com/fapi/v1/ticker/24hr"
                f"?symbol={quote(market.raw_symbol)}"
            )
            premium_url = (
                "https://fapi.asterdex.com/fapi/v1/premiumIndex"
                f"?symbol={quote(market.raw_symbol)}"
            )
            payload = await self._get_json(url, cache_key=key)
            optional = await asyncio.gather(
                self._get_json(ticker_url),
                self._get_json(premium_url),
                return_exceptions=True,
            )
            ticker = optional[0] if isinstance(optional[0], dict) else None
            premium_payload = optional[1]
            premium = premium_payload if isinstance(premium_payload, dict) else {}
        row = self._find(payload.get("symbols", []), "symbol", market.raw_symbol)
        if row is None:
            return _PublicMarketInfo(False, False, False, "NOT_FOUND", source, ["公开元数据不存在该原始市场"])
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        rule = parse_aster_open_rule(row, market_type=market.market_type, now_ms=now_ms)
        volume = parse_float(ticker.get("quoteVolume")) if isinstance(ticker, dict) else None
        funding = parse_float(premium.get("lastFundingRate"))
        interval = parse_float(row.get("fundingIntervalHours"))
        return self._info_from_rule(
            rule,
            volume_24h_usdt=volume,
            funding_rate_pct=funding * 100 if funding is not None else None,
            funding_interval_hours=(
                int(interval)
                if interval is not None and interval > 0
                else 8 if market.market_type == MarketType.FUTURE else None
            ),
            mark_price=parse_float(premium.get("markPrice")),
            index_price=parse_float(premium.get("indexPrice")),
        )

    async def _info_arcus(self, market: MarketSnapshot) -> _PublicMarketInfo:
        payload = await self._get_json(f"{ARCUS_URL}/markets", cache_key="arcus:markets")
        if not isinstance(payload, dict) or not isinstance(payload.get("markets"), list):
            raise RuntimeError("invalid Arcus markets response")
        row = self._find(payload["markets"], "marketDisplayName", market.raw_symbol)
        source = INDEX_SOURCE_LABELS["arcus"]
        if row is None or arcus_market_symbol(row) is None or market.market_type != MarketType.FUTURE:
            return _PublicMarketInfo(False, False, False, "NOT_FOUND", source, ["公开元数据不存在该原始永续市场"])
        status = str(row.get("status", "unknown"))
        trading = status == "ONLINE"
        restrictions = [] if trading else [f"公开状态为 {status}"]
        maker_fee = taker_fee = None
        try:
            tiers = await self._get_json(f"{ARCUS_URL}/feetiers", cache_key="arcus:feetiers")
            tier_rows = tiers.get("tiers") if isinstance(tiers, dict) else None
            base_tier = next((
                item for item in tier_rows
                if isinstance(item, dict) and item.get("level") == 0
            ), {}) if isinstance(tier_rows, list) else {}
            maker_fee = arcus_float(base_tier.get("maker_fee_ppm"))
            taker_fee = arcus_float(base_tier.get("taker_fee_ppm"))
            if base_tier:
                restrictions.append("手续费为公开 Base 档位，不代表账户实际费率；地区、账户及场外交易时段价格限制仍需核实")
        except RuntimeError:
            restrictions.append("公开手续费档位暂不可用")
        funding = arcus_float(row.get("fundingRate"))
        return _PublicMarketInfo(
            trading, trading, trading, status, source, restrictions,
            maker_fee_pct=maker_fee / 10_000 if maker_fee is not None else None,
            taker_fee_pct=taker_fee / 10_000 if taker_fee is not None else None,
            contract_size_multiplier=1,
            volume_24h_usdt=arcus_float(row.get("volume24hNotional")),
            funding_rate_pct=funding * 100 if funding is not None else None,
            funding_interval_hours=1, mark_price=arcus_float(row.get("markPrice")),
            index_price=arcus_float(row.get("oraclePrice")),
        )

    async def _info_lighter(self, market: MarketSnapshot) -> _PublicMarketInfo:
        profile = lighter_endpoint_profile(market.exchange)
        url = f"{profile.api_url}/orderBookDetails"
        payload = await self._get_json(url, cache_key=f"{profile.exchange}:orderBookDetails")
        key = "spot_order_book_details" if market.market_type == MarketType.SPOT else "order_book_details"
        if not isinstance(payload, dict) or payload.get("code") != 200 or not isinstance(payload.get(key), list):
            raise RuntimeError("invalid Lighter orderBookDetails response")
        row = self._find(payload.get(key, []), "symbol", market.raw_symbol)
        source = INDEX_SOURCE_LABELS[profile.exchange]
        if row is None:
            return _PublicMarketInfo(False, False, False, "NOT_FOUND", source, ["公开元数据不存在该原始市场"])
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        rule = parse_lighter_open_rule(
            row,
            exchange=profile.exchange,
            market_type=market.market_type,
            now_ms=now_ms,
        )
        maker = parse_float(row.get("maker_fee")) if row.get("is_maker_fee_enabled") is not False else 0.0
        taker = parse_float(row.get("taker_fee")) if row.get("is_taker_fee_enabled") is not False else 0.0
        contract_size = parse_float(row.get("multiplier")) or 1.0
        return self._info_from_rule(
            rule,
            maker_fee_pct=maker * 100 if maker is not None else None,
            taker_fee_pct=taker * 100 if taker is not None else None,
            contract_size_multiplier=contract_size,
            mark_price=parse_float(row.get("mark_price")),
            index_price=parse_float(row.get("index_price")),
        )


class TradeAvailabilityWatchRepository:
    def __init__(self, db: aiosqlite.Connection) -> None:
        self.db = db

    async def list(self) -> list[TradeAvailabilityWatch]:
        cursor = await self.db.execute(
            "SELECT payload FROM trade_availability_watchlist ORDER BY created_at DESC"
        )
        rows = await cursor.fetchall()
        return [TradeAvailabilityWatch.model_validate_json(row["payload"]) for row in rows]

    async def upsert(self, watch: TradeAvailabilityWatch) -> TradeAvailabilityWatch:
        await self.db.execute(
            """
            INSERT INTO trade_availability_watchlist (
              id, exchange, market_type, raw_symbol, dex, payload, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
              exchange = excluded.exchange,
              market_type = excluded.market_type,
              raw_symbol = excluded.raw_symbol,
              dex = excluded.dex,
              payload = excluded.payload,
              updated_at = excluded.updated_at
            """,
            (
                watch.id,
                watch.exchange,
                watch.market_type.value,
                watch.raw_symbol,
                watch.dex or "",
                watch.model_dump_json(),
                watch.created_at.isoformat(),
                watch.updated_at.isoformat(),
            ),
        )
        await self.db.commit()
        return watch

    async def delete(self, watch_id: str) -> None:
        await self.db.execute("DELETE FROM trade_availability_watchlist WHERE id = ?", (watch_id,))
        await self.db.commit()


def build_trade_recovery_message(event: TradeAvailabilityWatchEvent) -> str:
    market = event.market
    action_labels = {
        "buy_open": "买入" if market.market_type == MarketType.SPOT else "开多",
        "sell_open": "卖出" if market.market_type == MarketType.SPOT else "开空",
        "buy_reduce_only": "平空（Reduce Only Buy）",
        "sell_reduce_only": "平多（Reduce Only Sell）",
    }
    recovered_actions = event.recovered_actions or [
        "buy_open" if side == "buy" else "sell_open" for side in event.recovered_sides
    ]
    recovered = "、".join(action_labels[action] for action in recovered_actions)
    dex_text = f" / DEX {market.dex}" if market.dex else ""
    state_labels = {
        TradeAvailabilityState.AVAILABLE: "可用",
        TradeAvailabilityState.BLOCKED: "受限",
        TradeAvailabilityState.CONDITIONAL: "未知",
        TradeAvailabilityState.UNKNOWN: "未知",
        TradeAvailabilityState.NOT_APPLICABLE: "不适用",
    }
    if market.market_type == MarketType.SPOT:
        action_line = (
            f"买入 {state_labels[market.buy_open.state]}；"
            f"卖出 {state_labels[market.sell_open.state]}"
        )
    else:
        action_line = (
            f"开多 {state_labels[market.buy_open.state]}；"
            f"开空 {state_labels[market.sell_open.state]}；"
            f"平空 {state_labels[market.buy_reduce_only.state]}；"
            f"平多 {state_labels[market.sell_reduce_only.state]}"
        )
    transfer = event.spot_transfer
    transfer_labels = {
        TransferAvailabilityState.ENABLED: "开启",
        TransferAvailabilityState.PARTIAL: "部分网络开启",
        TransferAvailabilityState.DISABLED: "暂停",
        TransferAvailabilityState.UNKNOWN: "未知",
    }
    if transfer is None:
        transfer_lines = ["充提状态：充币 未知；提币 未知（本次未取得公开充提状态）"]
    else:
        transfer_lines = [
            (
                "充提状态："
                f"充币 {transfer_labels[transfer.deposit_state]}；"
                f"提币 {transfer_labels[transfer.withdraw_state]}；来源 {transfer.source}"
            )
        ]
        transfer_lines.extend(
            f"- {network.network}：充币 "
            f"{'开启' if network.deposit_enabled is True else '暂停' if network.deposit_enabled is False else '未知'}；"
            f"提币 {'开启' if network.withdraw_enabled is True else '暂停' if network.withdraw_enabled is False else '未知'}"
            for network in transfer.networks
        )
        if not transfer.networks:
            transfer_lines.append("- 未返回链列表：充币 未知；提币 未知")
    return "\n".join([
        f"[交易可用性恢复] {market.exchange} / {market.market_type.value}{dex_text} / {market.raw_symbol}",
        f"恢复动作：{recovered}",
        f"公开状态：{market.public_status_code}（{market.public_status_source}）",
        f"交易动作：{action_line}",
        *transfer_lines,
        f"诊断时间：{market.observed_at.isoformat()}",
        "说明：未发送探测订单；这是公开市场恢复信号，不代表特定账户订单已经通过。",
    ])


class TradeAvailabilityMonitor:
    def __init__(
        self,
        repository: TradeAvailabilityWatchRepository,
        status_service: TradeAvailabilityService,
        alert_sender: AlertSender | None = None,
    ) -> None:
        self.repository = repository
        self.status_service = status_service
        self.alert_sender = alert_sender

    async def check_once(self) -> list[TradeAvailabilityWatchEvent]:
        events: list[TradeAvailabilityWatchEvent] = []
        for watch in await self.repository.list():
            if not watch.enabled:
                continue
            now = datetime.now(UTC)
            try:
                result = await self.status_service.fetch_status(
                    watch.symbol,
                    exchange=watch.exchange,
                    market_type=watch.market_type,
                    raw_symbol=watch.raw_symbol,
                    dex=watch.dex,
                    use_cache=False,
                )
                market = next(
                    (
                        item
                        for item in result.markets
                        if item.exchange == watch.exchange
                        and item.market_type == watch.market_type
                        and item.raw_symbol.upper() == watch.raw_symbol.upper()
                        and (item.dex or "") == (watch.dex or "")
                    ),
                    None,
                )
                if market is None:
                    message = "聚合行情中未找到指定原始市场"
                    if result.errors:
                        diagnostic = result.errors[min(result.errors)][:200]
                        message += f"；诊断：{diagnostic}"
                    raise RuntimeError(message)
                recovered: list[str] = []
                recovered_actions: list[str] = []
                next_buy_state = market.buy_open.state
                next_sell_state = market.sell_open.state
                next_buy_block_reason = (
                    market.buy_open.reason_code
                    if market.buy_open.state == TradeAvailabilityState.BLOCKED
                    else None
                )
                next_sell_block_reason = (
                    market.sell_open.reason_code
                    if market.sell_open.state == TradeAvailabilityState.BLOCKED
                    else None
                )
                in_dynamic_cooldown = (
                    watch.last_notified_at is not None
                    and (now - watch.last_notified_at).total_seconds() < OPEN_GATE_MONITOR_RECOVERY_COOLDOWN_SECONDS
                )

                def _dynamic_recovery_ready(prev_reason: str | None, headroom: float | None) -> bool:
                    if prev_reason == CODE_PRICE_LIMIT_BLOCKED:
                        if headroom is not None and headroom < OPEN_GATE_MONITOR_RECOVERY_HEADROOM_PCT:
                            return False
                        return not in_dynamic_cooldown
                    if prev_reason in {CODE_OI_CAP_BLOCKED, "OPEN_INTEREST_CAP"}:
                        if (
                            market.open_interest_ratio_pct is not None
                            and market.open_interest_ratio_pct > OPEN_GATE_MONITOR_RECOVERY_OI_RATIO_PCT
                        ):
                            return False
                        return not in_dynamic_cooldown
                    return True

                if (
                    watch.monitor_buy
                    and watch.last_buy_state is not None
                    and watch.last_buy_state != TradeAvailabilityState.AVAILABLE
                    and market.buy_open.state == TradeAvailabilityState.AVAILABLE
                ):
                    if _dynamic_recovery_ready(watch.last_buy_block_reason, market.buy_limit_headroom_pct):
                        recovered.append("buy")
                        recovered_actions.append("buy_open")
                    else:
                        # 仍在限价/OI 恢复迟滞带或 600s 冷却内：保留原 BLOCKED 态与原因，避免临界震荡刷屏
                        next_buy_state = watch.last_buy_state
                        next_buy_block_reason = watch.last_buy_block_reason
                if (
                    watch.monitor_sell
                    and watch.last_sell_state is not None
                    and watch.last_sell_state != TradeAvailabilityState.AVAILABLE
                    and market.sell_open.state == TradeAvailabilityState.AVAILABLE
                ):
                    if _dynamic_recovery_ready(watch.last_sell_block_reason, market.sell_limit_headroom_pct):
                        recovered.append("sell")
                        recovered_actions.append("sell_open")
                    else:
                        next_sell_state = watch.last_sell_state
                        next_sell_block_reason = watch.last_sell_block_reason
                if (
                    watch.market_type == MarketType.FUTURE
                    and watch.last_buy_reduce_only_state is not None
                    and watch.last_buy_reduce_only_state != TradeAvailabilityState.AVAILABLE
                    and market.buy_reduce_only.state == TradeAvailabilityState.AVAILABLE
                ):
                    recovered_actions.append("buy_reduce_only")
                if (
                    watch.market_type == MarketType.FUTURE
                    and watch.last_sell_reduce_only_state is not None
                    and watch.last_sell_reduce_only_state != TradeAvailabilityState.AVAILABLE
                    and market.sell_reduce_only.state == TradeAvailabilityState.AVAILABLE
                ):
                    recovered_actions.append("sell_reduce_only")
                transfer = None
                if recovered_actions:
                    try:
                        transfer_result = await self.status_service.fetch_transfer_status(
                            watch.symbol,
                            exchange=watch.exchange,
                            raw_symbol=watch.raw_symbol,
                        )
                        if isinstance(transfer_result, SpotTransferAvailability):
                            transfer = transfer_result
                    except Exception:
                        logger.exception("trade recovery transfer status failed id=%s", watch.id)
                event = (
                    TradeAvailabilityWatchEvent(
                        watch_id=watch.id,
                        recovered_sides=recovered,
                        recovered_actions=recovered_actions,
                        market=market,
                        spot_transfer=transfer,
                    )
                    if recovered_actions
                    else None
                )
                updated = watch.model_copy(
                    update={
                        "last_buy_state": next_buy_state,
                        "last_sell_state": next_sell_state,
                        "last_buy_reduce_only_state": market.buy_reduce_only.state,
                        "last_sell_reduce_only_state": market.sell_reduce_only.state,
                        "last_buy_block_reason": next_buy_block_reason,
                        "last_sell_block_reason": next_sell_block_reason,
                        "last_checked_at": now,
                        "last_notified_at": now if event else watch.last_notified_at,
                        "last_error": None,
                        "updated_at": now,
                    }
                )
                await self.repository.upsert(updated)
                if event is not None:
                    if self.alert_sender is not None:
                        await self.alert_sender(build_trade_recovery_message(event))
                    events.append(event)
            except Exception as exc:
                error = f"{exc.__class__.__name__}: {exc}"
                if error != watch.last_error:
                    if isinstance(exc, RuntimeError) and (
                        str(exc) == "聚合行情中未找到指定原始市场"
                        or str(exc).startswith("聚合行情中未找到指定原始市场；诊断：")
                    ):
                        logger.warning(
                            "trade availability watch failed id=%s error=%s", watch.id,
                            error.replace("\r", r"\r").replace("\n", r"\n"),
                        )
                    else:
                        logger.exception("trade availability watch failed id=%s", watch.id)
                else:
                    logger.debug(
                        "trade availability watch still failing id=%s error=%s", watch.id, error,
                    )
                await self.repository.upsert(
                    watch.model_copy(
                        update={
                            "last_checked_at": now,
                            "last_error": error,
                            "updated_at": now,
                        }
                    )
                )
            else:
                if watch.last_error is not None:
                    logger.info("trade availability watch 已恢复 id=%s", watch.id)
        return events

    async def run(self, stop_event: asyncio.Event, interval_seconds: float = 20.0) -> None:
        while not stop_event.is_set():
            await self.check_once()
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
            except TimeoutError:
                continue
