from datetime import UTC, datetime
from threading import RLock

from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity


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
        self._opportunities: list[Opportunity] = []
        self._opportunities_version = 0
        self._exchange_errors: dict[str, str] = {}

    def set_markets(self, markets: list[MarketSnapshot]) -> None:
        with self._lock:
            self._markets = markets
            self.markets_version += 1

    def get_markets(self) -> list[MarketSnapshot]:
        with self._lock:
            return list(self._markets)

    def set_all_markets(self, markets: list[MarketSnapshot]) -> None:
        with self._lock:
            self._all_markets = list(markets)
            self.markets_version += 1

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
