from datetime import UTC, datetime
from threading import RLock
from types import MappingProxyType

from app.models.instrument import INSTRUMENT_LOOKUP_EXCHANGES
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity

_INSTRUMENT_LOOKUP_EXCHANGE_SET = frozenset(INSTRUMENT_LOOKUP_EXCHANGES)


def _snapshot_leg_quote(m: MarketSnapshot) -> str:
    raw_q = (m.original_quote_currency or "").strip().upper()
    if raw_q:
        return raw_q
    if m.exchange.strip().lower() in {"hyperliquid", "lighter"}:
        return "USDC"
    return (m.quote or "USDT").strip().upper() or "USDT"


V23MarketLookupBundle = tuple[
    MappingProxyType[tuple[str, str, str, str], MarketSnapshot],
    MappingProxyType[tuple[str, str, str], MarketSnapshot],
    MappingProxyType[tuple[str, str, str], MarketSnapshot],
    tuple[int, int, int],
]


def build_v23_market_lookup_bundle(markets: list[MarketSnapshot]) -> V23MarketLookupBundle:
    exact_index: dict[tuple[str, str, str, str], MarketSnapshot] = {}
    raw_index: dict[tuple[str, str, str], MarketSnapshot] = {}
    sym_index: dict[tuple[str, str, str], MarketSnapshot] = {}
    bybit_perp_count = 0
    binance_usdc_count = 0
    lighter_count = 0
    for m in markets:
        ex_l = m.exchange.lower()
        mt_l = m.market_type.value.lower() if isinstance(m.market_type, MarketType) else str(m.market_type).lower()
        raw_l = m.raw_symbol.lower()
        dex_l = (m.dex or ("main" if ex_l == "hyperliquid" else "")).lower()
        exact_index[(ex_l, mt_l, raw_l, dex_l)] = m
        raw_index[(ex_l, mt_l, raw_l)] = m
        sym_key = (ex_l, mt_l, m.symbol.upper())
        if sym_key not in sym_index or _snapshot_leg_quote(m) == "USDT":
            sym_index[sym_key] = m
        if ex_l == "bybit" and m.market_type == MarketType.FUTURE and m.raw_symbol.upper().endswith("PERP"):
            bybit_perp_count += 1
        if ex_l == "binance" and m.market_type == MarketType.FUTURE and m.raw_symbol.upper().endswith("USDC"):
            binance_usdc_count += 1
        if ex_l == "lighter":
            lighter_count += 1
    return (
        MappingProxyType(exact_index),
        MappingProxyType(raw_index),
        MappingProxyType(sym_index),
        (bybit_perp_count, binance_usdc_count, lighter_count),
    )


class SnapshotStore:
    def __init__(self) -> None:
        self._lock = RLock()
        self.generation = 0
        self.markets_version = 0
        self.published_at: datetime | None = None
        self._markets: list[MarketSnapshot] = []
        self._all_markets: list[MarketSnapshot] | None = None
        self._spot_index_version = -1
        self._spot_by_base: dict[str, list[MarketSnapshot]] = {}
        self._exact_index_version = -1
        self._market_by_exact_key: dict[tuple[str, str, str, str], MarketSnapshot] = {}
        self._market_by_raw_key: dict[tuple[str, str, str], MarketSnapshot] = {}
        self._instrument_index_key: tuple[int, int, int] | None = None
        self._instrument_index_source: list[MarketSnapshot] | None = None
        self._instrument_by_symbol: dict[str, tuple[MarketSnapshot, ...]] = {}
        self._instrument_by_symbol_view: MappingProxyType[str, tuple[MarketSnapshot, ...]] | None = None
        self._v23_lookup_key: tuple[int, int, int] | None = None
        self._v23_lookup_source: list[MarketSnapshot] | None = None
        self._v23_lookup_cache: V23MarketLookupBundle | None = None
        self._opportunities: list[Opportunity] = []
        self._opportunities_version = 0
        self._exchange_errors: dict[str, str] = {}

    def _clear_instrument_index(self) -> None:
        self._instrument_index_key = None
        self._instrument_index_source = None
        self._instrument_by_symbol = {}
        self._instrument_by_symbol_view = None
        self._v23_lookup_key = None
        self._v23_lookup_source = None
        self._v23_lookup_cache = None

    def set_markets(self, markets: list[MarketSnapshot]) -> None:
        with self._lock:
            self._markets = markets
            self.markets_version += 1
            self._clear_instrument_index()

    def get_markets(self) -> list[MarketSnapshot]:
        with self._lock:
            return list(self._markets)

    def set_all_markets(self, markets: list[MarketSnapshot]) -> None:
        with self._lock:
            self._all_markets = list(markets)
            self.markets_version += 1
            self._clear_instrument_index()

    def get_all_markets(self) -> list[MarketSnapshot]:
        with self._lock:
            markets = self._all_markets if self._all_markets is not None else self._markets
            return list(markets)

    def spot_markets_for(self, symbols: list[str]) -> list[MarketSnapshot]:
        if not symbols:
            return []
        with self._lock:
            if self._spot_index_version != self.markets_version:
                markets = self._all_markets if self._all_markets is not None else self._markets
                index: dict[str, list[MarketSnapshot]] = {}
                for market in markets:
                    if market.market_type == "spot":
                        index.setdefault(market.base, []).append(market)
                self._spot_by_base = index
                self._spot_index_version = self.markets_version
            return [market for symbol in symbols for market in self._spot_by_base.get(symbol, ())]

    def find_market(
        self,
        exchange: str,
        market_type: MarketType | str,
        raw_symbol: str,
        *,
        dex: str | None = None,
    ) -> MarketSnapshot | None:
        """按交易所、合约类型与原始代码做 O(1) 缓存精确查找，避免复制全市场列表。"""
        ex_key = exchange.strip().lower()
        mt_key = (market_type.value if isinstance(market_type, MarketType) else str(market_type)).strip().lower()
        raw_key = raw_symbol.strip().lower()
        if not ex_key or not mt_key or not raw_key:
            return None
        dex_key = dex.strip().lower() if dex is not None else None
        with self._lock:
            if self._exact_index_version != self.markets_version:
                markets = self._all_markets if self._all_markets is not None else self._markets
                by_exact: dict[tuple[str, str, str, str], MarketSnapshot] = {}
                by_raw: dict[tuple[str, str, str], MarketSnapshot] = {}
                for market in markets:
                    m_ex = market.exchange.lower()
                    m_mt = (
                        market.market_type.value.lower()
                        if isinstance(market.market_type, MarketType)
                        else str(market.market_type).lower()
                    )
                    m_raw = market.raw_symbol.lower()
                    m_dex = (market.dex or "").lower()
                    by_exact.setdefault((m_ex, m_mt, m_dex, m_raw), market)
                    by_raw.setdefault((m_ex, m_mt, m_raw), market)
                self._market_by_exact_key = by_exact
                self._market_by_raw_key = by_raw
                self._exact_index_version = self.markets_version
            if dex_key is not None:
                return self._market_by_exact_key.get((ex_key, mt_key, dex_key, raw_key))
            return self._market_by_raw_key.get((ex_key, mt_key, raw_key))

    def get_instrument_symbol_index(self) -> MappingProxyType[str, tuple[MarketSnapshot, ...]]:
        """按 generation/markets_version 缓存仪表盘/卡片只读浅索引，避免高频轮询全表扫描。"""
        with self._lock:
            raw_markets = self._all_markets if self._all_markets is not None else self._markets
            cache_key = (self.generation, self.markets_version, len(raw_markets))
            if (
                self._instrument_index_key == cache_key
                and self._instrument_index_source is raw_markets
                and self._instrument_by_symbol_view is not None
            ):
                return self._instrument_by_symbol_view
            markets = self.get_all_markets()
            grouped: dict[str, list[MarketSnapshot]] = {}
            for market in markets:
                if market.exchange in _INSTRUMENT_LOOKUP_EXCHANGE_SET:
                    grouped.setdefault(market.symbol.upper(), []).append(market)
            frozen = {symbol: tuple(rows) for symbol, rows in grouped.items()}
            view = MappingProxyType(frozen)
            self._instrument_by_symbol = frozen
            self._instrument_by_symbol_view = view
            self._instrument_index_source = raw_markets
            self._instrument_index_key = cache_key
            return view

    def get_v23_market_lookup(self) -> V23MarketLookupBundle:
        """按 markets_version 懒构建只读共享查找索引，避免影子/评估循环每拍重建 3 个 9,600+ 项字典。"""
        with self._lock:
            raw_markets = self._all_markets if self._all_markets is not None else self._markets
            cache_key = (self.generation, self.markets_version, len(raw_markets))
            if (
                self._v23_lookup_key == cache_key
                and self._v23_lookup_source is raw_markets
                and self._v23_lookup_cache is not None
            ):
                return self._v23_lookup_cache
            bundle = build_v23_market_lookup_bundle(raw_markets)
            self._v23_lookup_cache = bundle
            self._v23_lookup_source = raw_markets
            self._v23_lookup_key = cache_key
            return bundle

    def get_all_markets_with_v23_lookup(self) -> tuple[list[MarketSnapshot], V23MarketLookupBundle]:
        """在同一把锁内原子返回全量市场副本与同版本共享查找索引。"""
        with self._lock:
            raw_markets = self._all_markets if self._all_markets is not None else self._markets
            markets_copy = list(raw_markets)
            bundle = self.get_v23_market_lookup()
            return markets_copy, bundle

    def set_opportunities(self, opportunities: list[Opportunity]) -> None:
        with self._lock:
            self._opportunities = opportunities
            self._opportunities_version += 1

    @property
    def opportunities_version(self) -> int:
        with self._lock:
            return self._opportunities_version

    def set_opportunities_if_version(
        self, opportunities: list[Opportunity], expected_version: int,
    ) -> bool:
        """Publish annotations only while their source list is still current."""
        with self._lock:
            if self._opportunities_version != expected_version:
                return False
            # Use the same setter so shadow publications advance the version too.
            self.set_opportunities(opportunities)
            return True

    def get_opportunities(self) -> list[Opportunity]:
        with self._lock:
            return list(self._opportunities)

    def sizes(self) -> dict[str, int]:
        """Read lengths under the lock without copying or retaining the lists."""
        with self._lock:
            markets = self._all_markets if self._all_markets is not None else self._markets
            return {
                "markets": len(self._markets),
                "all_markets": len(markets),
                "opportunities": len(self._opportunities),
            }

    def set_exchange_errors(self, errors: dict[str, str]) -> None:
        with self._lock:
            self._exchange_errors = dict(errors)

    def get_exchange_errors(self) -> dict[str, str]:
        with self._lock:
            return dict(self._exchange_errors)

    def mark_published(self, published_at: datetime | None = None) -> None:
        """Mark a complete collector publication without changing any setter."""
        with self._lock:
            self.generation += 1
            self.published_at = published_at or datetime.now(UTC)
