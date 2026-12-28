from dataclasses import dataclass

from app.models.market import MarketSnapshot, MarketType
from app.models.pair_spread import (
    HYPERLIQUID_MAIN_DEX,
    PairSpreadCurrentLeg,
    PairSpreadCurrentSnapshot,
    PairSpreadFundingHistoryResult,
    PairSpreadFundingPoint,
    PairSpreadQueryResult,
    PairSpreadValueStats,
    normalize_pair_spread_symbol,
    split_hyperliquid_symbol,
)
from app.models.premium_index import (
    PremiumIndexCurrentSnapshot,
    PremiumIndexPoint,
    PremiumIndexQueryResult,
)
from app.models.settings import SymbolAlias
from app.runtime.cooperative import YieldBudget

KNOWN_SYMBOL_ALIASES: tuple[SymbolAlias, ...] = (
    SymbolAlias(
        exchange="hyperliquid",
        dex="xyz",
        symbol="SKHX",
        canonical_symbol="SKHYNIX",
        market_type=MarketType.FUTURE,
        price_multiplier=1,
    ),
    SymbolAlias(
        exchange="hyperliquid",
        dex="io",
        symbol="SKHX",
        canonical_symbol="SKHYNIX",
        market_type=MarketType.FUTURE,
        price_multiplier=1,
    ),
    SymbolAlias(
        exchange="hyperliquid",
        dex="io",
        symbol="OAI",
        canonical_symbol="OPENAI",
        market_type=MarketType.FUTURE,
        price_multiplier=1,
    ),
    SymbolAlias(
        exchange="hyperliquid",
        dex="xyz",
        symbol="SMSN",
        canonical_symbol="SAMSUNG",
        market_type=MarketType.FUTURE,
        price_multiplier=1,
    ),
    SymbolAlias(
        exchange="hyperliquid",
        dex="io",
        symbol="ANTH",
        canonical_symbol="ANTHROPIC",
        market_type=MarketType.FUTURE,
    ),
    SymbolAlias(
        exchange="okx",
        symbol="ANTHROPIC",
        canonical_symbol="ANTHROPIC",
        market_type=MarketType.FUTURE,
        price_multiplier=10,
    ),
    SymbolAlias(
        exchange="okx",
        symbol="OPENAI",
        canonical_symbol="OPENAI",
        market_type=MarketType.FUTURE,
        price_multiplier=10,
    ),
)

KNOWN_QUERY_SYMBOL_ALIASES: dict[str, str] = {
    "ANTHUSDT": "ANTHROPICUSDT",
    "OAIUSDT": "OPENAIUSDT",
}

# 该集合中的规范标的在 Hyperliquid 其他 DEX 上存在原生同名合约（如 xyz:OPENAI 与 io:OAI 并存），
# 未显式指定 dex 时严禁将规范名逆解析重路由到单个异名 DEX 覆盖原生合约。
_HYPERLIQUID_AMBIGUOUS_CANONICALS: frozenset[str] = frozenset(
    {
        "OPENAIUSDT",
    }
)


@dataclass(frozen=True)
class ResolvedSymbolAlias:
    exchange: str
    market_type: MarketType
    dex: str | None
    requested_symbol: str
    raw_symbol: str
    canonical_symbol: str
    price_multiplier: float


def _alias_key(alias: SymbolAlias) -> tuple[str, str, str | None, str | None]:
    return (
        alias.exchange.lower(),
        alias.symbol.upper(),
        alias.market_type.value if alias.market_type is not None else None,
        alias.dex,
    )


def _base_from_symbol(symbol: str) -> str:
    return symbol.removesuffix("USDT")


def canonical_query_symbol(symbol: str) -> str:
    normalized = normalize_pair_spread_symbol(symbol)
    return KNOWN_QUERY_SYMBOL_ALIASES.get(normalized, normalized)


class SymbolAliasResolver:
    def __init__(self, aliases: list[SymbolAlias]) -> None:
        self._by_key = {
            _alias_key(alias): alias
            for alias in (*KNOWN_SYMBOL_ALIASES, *aliases)
        }
        # Index unique implicit DEX matches once per resolver. Keep an
        # ambiguous exact-market entry (None) distinct from a missing entry:
        # it must not fall back to a market-agnostic alias.
        self._implicit_dex_aliases: dict[
            tuple[str, str, str | None], SymbolAlias | None
        ] = {}
        for (exchange, symbol, market_type, dex), alias in self._by_key.items():
            if dex is not None:
                key = (exchange, symbol, market_type)
                self._implicit_dex_aliases[key] = (
                    None if key in self._implicit_dex_aliases else alias
                )

    def _direct_alias(
        self,
        *,
        exchange: str,
        symbol: str,
        market_type: str,
        dex: str | None,
    ) -> SymbolAlias | None:
        keys = [
            (exchange, symbol, market_type, dex),
            (exchange, symbol, None, dex),
        ]
        if dex is not None:
            keys.extend(
                [
                    (exchange, symbol, market_type, None),
                    (exchange, symbol, None, None),
                ]
            )
        direct = next((self._by_key[key] for key in keys if key in self._by_key), None)
        if direct is not None or dex is not None:
            return direct

        # A raw HIP-3 ticker can safely imply its DEX only when the configured
        # alias is unique. Multiple DEX matches remain unresolved until the
        # caller supplies an explicit DEX.
        key = (exchange, symbol, market_type)
        if key in self._implicit_dex_aliases:
            return self._implicit_dex_aliases[key]
        return self._implicit_dex_aliases.get((exchange, symbol, None))

    def alias_for(self, market: MarketSnapshot) -> SymbolAlias | None:
        exchange = market.exchange.lower()
        market_type = market.market_type.value
        symbol = market.symbol.upper()
        dex = None
        if exchange == "hyperliquid":
            explicit_dex = (
                market.dex.strip().lower()
                if isinstance(market.dex, str) and market.dex.strip()
                else None
            )
            if ":" in market.raw_symbol:
                raw_dex = market.raw_symbol.split(":", 1)[0].strip().lower() or None
                if explicit_dex is not None and raw_dex is not None and explicit_dex != raw_dex:
                    return None
                dex = raw_dex
            elif explicit_dex is not None:
                dex = explicit_dex
        return self._direct_alias(
            exchange=exchange,
            symbol=symbol,
            market_type=market_type,
            dex=dex,
        )

    def canonical_symbol_for(self, market: MarketSnapshot) -> str:
        alias = self.alias_for(market)
        return alias.canonical_symbol if alias is not None else market.symbol.upper()

    def candidate_canonical_symbols(
        self,
        symbol: str,
        *,
        hyperliquid_dex: str | None = None,
    ) -> list[str]:
        """返回原始/规范代码在当前生效别名表下关联的全部规范标的（含多 DEX 共用异名场景）。"""
        normalized_dex = (
            hyperliquid_dex.strip().lower()
            if isinstance(hyperliquid_dex, str) and hyperliquid_dex.strip()
            else None
        )
        extracted_dex, normalized_symbol = split_hyperliquid_symbol(symbol, normalized_dex)
        out: list[str] = [normalized_symbol]
        mapped_query = canonical_query_symbol(normalized_symbol)
        if mapped_query not in out:
            out.append(mapped_query)
        for alias in self._by_key.values():
            if alias.symbol != normalized_symbol:
                continue
            if (
                alias.exchange == "hyperliquid"
                and extracted_dex is not None
                and alias.dex is not None
                and alias.dex != extracted_dex
            ):
                continue
            if alias.canonical_symbol not in out:
                out.append(alias.canonical_symbol)
        return out

    def resolve(
        self,
        *,
        exchange: str,
        symbol: str,
        market_type: MarketType,
        dex: str | None = None,
    ) -> ResolvedSymbolAlias:
        normalized_exchange = exchange.strip().lower()
        normalized_dex = dex.strip().lower() if isinstance(dex, str) and dex.strip() else None
        if normalized_exchange == "hyperliquid":
            extracted_dex, requested_symbol = split_hyperliquid_symbol(symbol, normalized_dex)
            normalized_dex = extracted_dex
        else:
            requested_symbol = normalize_pair_spread_symbol(symbol)
        market_key = market_type.value
        direct = self._direct_alias(
            exchange=normalized_exchange,
            symbol=requested_symbol,
            market_type=market_key,
            dex=normalized_dex,
        )
        if direct is not None:
            return ResolvedSymbolAlias(
                exchange=normalized_exchange,
                market_type=market_type,
                dex=normalized_dex or direct.dex,
                requested_symbol=requested_symbol,
                raw_symbol=direct.symbol,
                canonical_symbol=direct.canonical_symbol,
                price_multiplier=direct.price_multiplier,
            )

        requested_symbol = canonical_query_symbol(requested_symbol)

        reverse_candidates = [
            alias
            for alias in self._by_key.values()
            if alias.exchange == normalized_exchange
            and alias.canonical_symbol == requested_symbol
            and (alias.market_type is None or alias.market_type == market_type)
            and (
                normalized_dex is None
                or alias.dex is None
                or alias.dex == normalized_dex
            )
        ]
        if normalized_dex is None and (
            len({alias.dex for alias in reverse_candidates}) > 1
            or (
                normalized_exchange == "hyperliquid"
                and requested_symbol in _HYPERLIQUID_AMBIGUOUS_CANONICALS
            )
        ):
            reverse_candidates = []
        for alias in reversed(reverse_candidates):
            return ResolvedSymbolAlias(
                exchange=normalized_exchange,
                market_type=market_type,
                dex=normalized_dex or alias.dex,
                requested_symbol=requested_symbol,
                raw_symbol=alias.symbol,
                canonical_symbol=alias.canonical_symbol,
                price_multiplier=alias.price_multiplier,
            )

        return ResolvedSymbolAlias(
            exchange=normalized_exchange,
            market_type=market_type,
            dex=normalized_dex,
            requested_symbol=requested_symbol,
            raw_symbol=requested_symbol,
            canonical_symbol=requested_symbol,
            price_multiplier=1.0,
        )


def canonicalize_triage_mute_symbol(
    raw_symbol: str,
    aliases: list[SymbolAlias],
    *,
    venue_key: str | None = None,
) -> str:
    """将研判屏蔽标的经当前生效别名表规范化（如 OAI/io:OAI -> OPENAIUSDT），未命中则保持原样。"""
    raw = (raw_symbol or "").strip().upper().replace("-", "").replace("_", "").replace("/", "")
    if not raw or raw == "*":
        return raw
    dex_hint: str | None = None
    ex_hint: str | None = None
    if isinstance(venue_key, str) and venue_key.strip() and venue_key.strip() != "*":
        vk = venue_key.strip().lower()
        if ":" in vk:
            ex_hint, dex_hint = vk.split(":", 1)
        else:
            ex_hint = vk
    tail = raw
    if ":" in raw:
        prefix, rest = raw.split(":", 1)
        prefix_low = prefix.strip().lower()
        # 仅当 prefix 是显式已知别名 DEX 且 rest 命中该 DEX 别名，或调用方明确指定 HL 时剥离 prefix；
        # 否则保留原字符串（如未配 1:1 的 xyz:ANT 不得强行并入 ANTUSDT）。
        candidate_raw = rest if rest.endswith("USDT") else f"{rest}USDT"
        hit_prefixed = any(
            alias.exchange == "hyperliquid"
            and alias.dex == prefix_low
            and alias.symbol == candidate_raw
            for alias in (*KNOWN_SYMBOL_ALIASES, *aliases)
        )
        if not hit_prefixed:
            return raw
        dex_hint = prefix_low
        ex_hint = "hyperliquid"
        tail = rest
    compact = tail if tail.endswith("USDT") else f"{tail}USDT"
    mapped = canonical_query_symbol(compact)
    if mapped != compact:
        return mapped
    resolver = SymbolAliasResolver(aliases)
    if ex_hint:
        for market_type in (MarketType.FUTURE, MarketType.SPOT):
            direct = resolver._direct_alias(
                exchange=ex_hint,
                symbol=compact,
                market_type=market_type.value,
                dex=dex_hint if ex_hint == "hyperliquid" else None,
            )
            if direct is not None:
                return direct.canonical_symbol
        # 显式指定了交易所/DEX 但该所无直配别名时，严禁回退套用其他交易所的专属 SymbolAlias
        # （例如禁止把 binance 的 SKHX 或 bybit 的 EDGEX 篡改为 SKHYNIX / EDGE）。
        return compact
    # 未指定特定交易所时，仅在别名表对该原始名唯一指向同一 canonical 时规范化
    canon_hits = {
        alias.canonical_symbol
        for alias in resolver._by_key.values()
        if alias.symbol == compact
    }
    if len(canon_hits) == 1:
        return next(iter(canon_hits))
    return compact


def build_symbol_alias_groups(aliases: list[SymbolAlias]) -> list[list[str]]:
    """构造当前生效（内置 + 用户自定义）的等价别名词组列表，供前端双向互搜。"""
    parent: dict[str, str] = {}

    def find(token: str) -> str:
        parent.setdefault(token, token)
        while parent[token] != token:
            parent[token] = parent[parent[token]]
            token = parent[token]
        return token

    def union(left: str, right: str) -> None:
        a = left.strip().upper()
        b = right.strip().upper()
        if not a or not b or a == b:
            return
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    for alias in (*KNOWN_SYMBOL_ALIASES, *aliases):
        union(alias.symbol, alias.canonical_symbol)
    for raw_sym, canon_sym in KNOWN_QUERY_SYMBOL_ALIASES.items():
        union(raw_sym, canon_sym)

    buckets: dict[str, set[str]] = {}
    for token in parent:
        buckets.setdefault(find(token), set()).add(token)
    groups = [sorted(tokens) for tokens in buckets.values() if len(tokens) > 1]
    groups.sort(key=lambda items: items[0])
    return groups


def resolve_symbol_alias(
    aliases: list[SymbolAlias],
    *,
    exchange: str,
    symbol: str,
    market_type: MarketType,
    dex: str | None = None,
) -> ResolvedSymbolAlias:
    return SymbolAliasResolver(aliases).resolve(
        exchange=exchange,
        symbol=symbol,
        market_type=market_type,
        dex=dex,
    )


def _scaled(value: float | None, multiplier: float) -> float | None:
    return value * multiplier if value is not None else None


def _scaled_size(value: float | None, multiplier: float) -> float | None:
    return value / multiplier if value is not None else None


def _spread_pct(spread_abs: float, left_price: float, right_price: float) -> float:
    return spread_abs / ((left_price + right_price) / 2) * 100


def _spread_values(
    left_price: float | None,
    right_price: float | None,
) -> tuple[float | None, float | None]:
    if left_price is None or right_price is None or left_price <= 0 or right_price <= 0:
        return None, None
    spread_abs = right_price - left_price
    return spread_abs, _spread_pct(spread_abs, left_price, right_price)


def _stats(values: list[float]) -> PairSpreadValueStats:
    if not values:
        return PairSpreadValueStats()
    return PairSpreadValueStats(
        min=min(values),
        max=max(values),
        mean=sum(values) / len(values),
        current=values[-1],
    )


def _scale_current_leg(
    leg: PairSpreadCurrentLeg,
    alias: ResolvedSymbolAlias,
) -> PairSpreadCurrentLeg:
    multiplier = alias.price_multiplier

    def scale(value: float | None) -> float | None:
        return value * multiplier if value is not None else None

    return leg.model_copy(
        update={
            "symbol": alias.canonical_symbol,
            "price_multiplier": alias.price_multiplier,
            "price": leg.price * multiplier,
            "bid_price": scale(leg.bid_price),
            "ask_price": scale(leg.ask_price),
            "mark_price": scale(leg.mark_price),
            "index_price": scale(leg.index_price),
            "mid_price": scale(leg.mid_price),
            "last_price": scale(leg.last_price),
        }
    )


def apply_pair_spread_symbol_aliases(
    result: PairSpreadQueryResult,
    *,
    leg1_alias: ResolvedSymbolAlias,
    leg2_alias: ResolvedSymbolAlias,
) -> PairSpreadQueryResult:
    scales_prices = (
        abs(leg1_alias.price_multiplier - 1.0) > 1e-12
        or abs(leg2_alias.price_multiplier - 1.0) > 1e-12
    )
    points = result.points
    if scales_prices:
        points = []
        for point in result.points:
            leg1_close = point.leg1_close * leg1_alias.price_multiplier
            leg2_close = point.leg2_close * leg2_alias.price_multiplier
            spread_abs = leg2_close - leg1_close
            points.append(
                point.model_copy(
                    update={
                        "leg1_close": leg1_close,
                        "leg2_close": leg2_close,
                        "spread_abs": spread_abs,
                        "spread_pct": _spread_pct(spread_abs, leg1_close, leg2_close),
                    }
                )
            )

    current: PairSpreadCurrentSnapshot | None = None
    if result.current is not None:
        leg1 = _scale_current_leg(result.current.leg1, leg1_alias)
        leg2 = _scale_current_leg(result.current.leg2, leg2_alias)
        if scales_prices:
            spread_abs = leg2.price - leg1.price
            open_spread_abs, open_spread_pct = _spread_values(
                leg1.ask_price,
                leg2.bid_price,
            )
            close_spread_abs, close_spread_pct = _spread_values(
                leg1.bid_price,
                leg2.ask_price,
            )
            mark_spread_abs, mark_spread_pct = _spread_values(
                leg1.mark_price,
                leg2.mark_price,
            )
            current = result.current.model_copy(
                update={
                    "leg1": leg1,
                    "leg2": leg2,
                    "spread_abs": spread_abs,
                    "spread_pct": _spread_pct(spread_abs, leg1.price, leg2.price),
                    "open_spread_abs": open_spread_abs,
                    "open_spread_pct": open_spread_pct,
                    "close_spread_abs": close_spread_abs,
                    "close_spread_pct": close_spread_pct,
                    "mark_spread_abs": mark_spread_abs,
                    "mark_spread_pct": mark_spread_pct,
                }
            )
        else:
            current = result.current.model_copy(update={"leg1": leg1, "leg2": leg2})

    funding_history = [
        point.model_copy(update={"symbol": _funding_symbol(point, leg1_alias, leg2_alias)})
        for point in result.funding_history
    ]
    funding_anchors = [
        point.model_copy(update={"symbol": _funding_symbol(point, leg1_alias, leg2_alias)})
        for point in result.funding_anchors
    ]
    return result.model_copy(
        update={
            "leg1": result.leg1.model_copy(update={"symbol": leg1_alias.canonical_symbol}),
            "leg2": result.leg2.model_copy(update={"symbol": leg2_alias.canonical_symbol}),
            "points": points,
            "spread_abs": _stats([point.spread_abs for point in points])
            if scales_prices
            else result.spread_abs,
            "spread_pct": _stats([point.spread_pct for point in points])
            if scales_prices
            else result.spread_pct,
            "current": current,
            "funding_history": funding_history,
            "funding_anchors": funding_anchors,
        }
    )


def _funding_symbol(
    point: PairSpreadFundingPoint,
    leg1_alias: ResolvedSymbolAlias,
    leg2_alias: ResolvedSymbolAlias,
) -> str:
    normalized_symbol = normalize_pair_spread_symbol(point.symbol)
    for alias in (leg1_alias, leg2_alias):
        dex_matches = point.dex is None or point.dex == alias.dex
        if point.dex is not None and alias.exchange == "hyperliquid":
            dex_matches = point.dex == (alias.dex or HYPERLIQUID_MAIN_DEX)
        if (
            point.exchange == alias.exchange
            and normalized_symbol == alias.raw_symbol
            and dex_matches
        ):
            return alias.canonical_symbol
    return point.symbol


def apply_pair_spread_funding_aliases(
    result: PairSpreadFundingHistoryResult,
    *,
    leg1_alias: ResolvedSymbolAlias,
    leg2_alias: ResolvedSymbolAlias,
) -> PairSpreadFundingHistoryResult:
    return result.model_copy(
        update={
            "leg1": result.leg1.model_copy(update={"symbol": leg1_alias.canonical_symbol}),
            "leg2": result.leg2.model_copy(update={"symbol": leg2_alias.canonical_symbol}),
            "funding_history": [
                point.model_copy(update={"symbol": _funding_symbol(point, leg1_alias, leg2_alias)})
                for point in result.funding_history
            ],
        }
    )


def apply_premium_index_symbol_alias(
    result: PremiumIndexQueryResult,
    *,
    alias: ResolvedSymbolAlias,
) -> PremiumIndexQueryResult:
    multiplier = alias.price_multiplier

    def scale_point(point: PremiumIndexPoint) -> PremiumIndexPoint:
        return point.model_copy(
            update={
                "mark_price": _scaled(point.mark_price, multiplier),
                "index_price": _scaled(point.index_price, multiplier),
            }
        )

    current: PremiumIndexCurrentSnapshot | None = None
    if result.current is not None:
        current = result.current.model_copy(
            update={
                "symbol": alias.canonical_symbol,
                "mark_price": _scaled(result.current.mark_price, multiplier),
                "index_price": _scaled(result.current.index_price, multiplier),
                "mid_price": _scaled(result.current.mid_price, multiplier),
                "last_price": _scaled(result.current.last_price, multiplier),
            }
        )
    return result.model_copy(
        update={
            "symbol": alias.canonical_symbol,
            "current": current,
            "points": [scale_point(point) for point in result.points],
        }
    )


def apply_premium_index_current_alias(
    current: PremiumIndexCurrentSnapshot,
    *,
    alias: ResolvedSymbolAlias,
) -> PremiumIndexCurrentSnapshot:
    multiplier = alias.price_multiplier
    return current.model_copy(
        update={
            "symbol": alias.canonical_symbol,
            "mark_price": _scaled(current.mark_price, multiplier),
            "index_price": _scaled(current.index_price, multiplier),
            "mid_price": _scaled(current.mid_price, multiplier),
            "last_price": _scaled(current.last_price, multiplier),
        }
    )


def apply_symbol_aliases(
    markets: list[MarketSnapshot],
    aliases: list[SymbolAlias],
) -> list[MarketSnapshot]:
    resolver = SymbolAliasResolver(aliases)
    return [_apply_symbol_alias(market, resolver) for market in markets]


async def apply_symbol_aliases_async(
    markets: list[MarketSnapshot],
    aliases: list[SymbolAlias],
    *,
    budget: YieldBudget | None = None,
) -> list[MarketSnapshot]:
    budget = budget or YieldBudget()
    resolver = SymbolAliasResolver(aliases)
    normalized = []
    for market in markets:
        await budget.maybe_yield()
        normalized.append(_apply_symbol_alias(market, resolver))
    return normalized


def _apply_symbol_alias(market: MarketSnapshot, resolver: SymbolAliasResolver) -> MarketSnapshot:
    alias = resolver.alias_for(market)
    if alias is None:
        return market
    multiplier = alias.price_multiplier
    canonical = alias.canonical_symbol
    if canonical == market.symbol and multiplier == 1:
        return market
    return market.model_copy(
        update={
            "symbol": canonical,
            "base": _base_from_symbol(canonical),
            "bid": market.bid * multiplier,
            "ask": market.ask * multiplier,
            "bid_size": _scaled_size(market.bid_size, multiplier),
            "ask_size": _scaled_size(market.ask_size, multiplier),
            "mark_price": _scaled(market.mark_price, multiplier),
            "index_price": _scaled(market.index_price, multiplier),
            "symbol_alias_original_symbol": market.symbol,
            "symbol_alias_price_multiplier": multiplier,
        }
    )
