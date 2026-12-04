"""Offline acceptance tests for the independent WP2a monitor."""

import asyncio
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiosqlite
import pytest

from app.db.bn_offhours_funding_repo import (
    BnOffhoursFundingEvent,
    BnOffhoursFundingRepository,
    BnOffhoursFundingState,
)
from app.db.schema import initialize_schema
from app.models.market import MarketSnapshot, MarketType
from app.models.orderbook import OrderBookLevel, OrderBookSnapshot
from app.models.settings import RiskSettings
from app.runtime.supervisor import TaskSupervisor
from app.services.binance_tradfi_schedule import (
    BinanceTradingScheduleCache,
    BinanceTradingScheduleSnapshot,
    TradfiSessionInterval,
)
from app.services.bn_offhours_funding import (
    NAME,
    BnOffhoursFundingConfig,
    BnOffhoursFundingMonitor,
    Funding,
    RejectedBook,
    normalize_book,
    quote_funding,
    settlement_count,
)
from app.services.snapshot_store import SnapshotStore

T = datetime(2026, 12, 5, tzinfo=UTC)  # Saturday
H = timedelta(hours=1)
S = timedelta(seconds=1)
CFG = BnOffhoursFundingConfig()
PAIR = "skhynix:binance:SKHYNIXUSDT:okx::SKHYNIX-USDT-SWAP"


def leg(ex="binance", **changes):
    bn = ex == "binance"
    hl = ex == "hyperliquid"
    raw = {"hyperliquid": "xyz:SKHX", "okx": "SKHYNIX-USDT-SWAP"}.get(ex, "SKHYNIXUSDT")
    return MarketSnapshot(
        **{
            "symbol": "SKHYNIXUSDT",
            "raw_symbol": raw,
            "base": "SKHYNIX",
            "exchange": ex,
            "market_type": MarketType.FUTURE,
            "dex": "xyz" if hl else None,
            "tradfi_underlying_type": "KR_EQUITY" if bn else None,
            "timestamp": T,
            "volume_24h_usdt": 1_000_000,
            "bid": 100 if bn else 100.1,
            "ask": 100.01 if bn else 100.11,
            "funding_rate_pct": 0.025 if bn else (0.05 if hl else 0.35),
            "funding_next_time": None if hl else T + (4 if bn else 8) * H,
            "funding_interval_hours": 4 if bn else (1 if hl else 8),
            "contract_size_multiplier": 10 if ex == "okx" else 1,
            **changes,
        }
    )


def book(m, **changes):
    return OrderBookSnapshot(
        **{
            "exchange": m.exchange,
            "market_type": m.market_type,
            "symbol": m.symbol,
            "raw_symbol": m.raw_symbol,
            "timestamp": m.timestamp,
            "timestamp_source": "upstream",
            "bids": [OrderBookLevel(price=m.bid, size=200)],
            "asks": [OrderBookLevel(price=m.ask, size=200)],
            **changes,
        }
    )


def schedule(now=T, start=T - H, reopen=T + 48 * H, kind="NO_TRADING", market="KR_EQUITY"):
    return BinanceTradingScheduleSnapshot(
        now,
        now,
        {
            market: (
                TradfiSessionInterval(start, reopen, kind),
                TradfiSessionInterval(reopen, reopen + 8 * H, "REGULAR"),
            )
        },
    )


class Harness:
    def __init__(self, db):
        self.repo = BnOffhoursFundingRepository(db)
        self.store = SnapshotStore()
        self.cache = Mock(spec=BinanceTradingScheduleCache)
        self.cache.get_cached.return_value = schedule()
        self.now = T
        self.notifier = SimpleNamespace(send_text=AsyncMock())
        self.legs = [leg(), leg("okx")]
        self.books = {}
        self.calls = []
        self.adapters = {}
        for ex in ("binance", *CFG.peer_exchanges, "gate"):

            async def fetch(symbol, market_type, raw, limit, ex=ex):
                self.calls.append((ex, raw))
                m = next(m for m in self.legs if (m.exchange, m.raw_symbol) == (ex, raw))
                assert (symbol, market_type) == (m.symbol, MarketType.FUTURE)
                return self.books.get(ex, book(m))

            self.adapters[ex] = SimpleNamespace(fetch_order_book=fetch)
        self.start(confirm_hits=1)

    def start(self, live=False, risk=None, **cfg):
        settings = SimpleNamespace(get_risk_settings=AsyncMock(return_value=risk)) if risk else None
        self.monitor = BnOffhoursFundingMonitor(
            self.repo,
            self.store,
            self.adapters,
            self.cache,
            settings_repo=settings,
            notifier=self.notifier,
            notify_enabled=live,
            feishu_live_send_enabled=live,
            config=replace(CFG, **cfg),
            now_fn=lambda: self.now,
        )
        return self.monitor

    async def poll(self, t=T, *, stamp=True):
        self.now = t
        if stamp:
            self.legs = [m.model_copy(update={"timestamp": t}) for m in self.legs]
        self.store.set_markets(self.legs)
        await self.monitor.poll_once()

    async def events(self, kind):
        return [e for e in await self.repo.list_events() if e.event_type == kind]


@pytest.fixture
async def h():
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await initialize_schema(db)
        yield Harness(db)


@pytest.mark.parametrize("bps,passed", [(19.99, False), (20, True)])
async def test_gross_threshold_and_next_rate_priority(h, bps, passed):
    h.legs = [leg(funding_rate_pct=0), leg("okx", funding_next_rate_pct=bps / 100)]
    await h.poll()
    assert bool(await h.events("ALERT")) == passed
    assert len(h.calls) == (2 if passed else 0)


@pytest.mark.parametrize("bn,peer", [(0.251, 1), (0.2, -0.4), (0.2, -0.3), (0.1, 0.2)])
async def test_dividend_guard(h, bn, peer):
    bid = 100 if peer > 2 * bn else 100.5
    h.legs = [leg(funding_rate_pct=bn, bid=bid, ask=bid + 0.01), leg("okx", funding_rate_pct=peer)]
    await h.poll()
    assert h.calls == []


@pytest.mark.parametrize(
    "ex,changes",
    [
        ("hyperliquid", {"is_estimated": True}),
        ("hyperliquid", {"quote_kind": "reference"}),
        ("okx", {"timestamp": T - 30 * S - timedelta(microseconds=1)}),
        ("bybit", {"timestamp": T + 6 * S}),
        ("bitget", {"volume_24h_usdt": 999_999}),
        ("okx", {"volume_24h_usdt": float("inf")}),
        ("okx", {"funding_next_time": None}),
        ("okx", {"funding_interval_hours": 0}),
        ("okx", {"bid": 100.11}),
        ("okx", {"ask": float("inf")}),
        ("okx", {"funding_next_rate_pct": float("nan")}),
        ("gate", {}),
        ("hyperliquid", {"dex": "flx"}),
        ("okx", {"identity_status": "conflict"}),
        ("okx", {"asset_id": "other"}),
        ("okx", {"symbol": "SKHXUSDT"}),
        ("okx", {"market_type": MarketType.SPOT}),
        ("okx", {"base": "SKHX"}),
    ],
)
async def test_quote_and_routing_rejections(h, ex, changes):
    h.legs = [leg(asset_id="stock"), leg(ex).model_copy(update=changes)]
    await h.poll(stamp=False)
    assert h.calls == []
    assert await h.repo.list_events() == []


async def test_enforced_identity_requires_current_validation(h):
    common = {
        "identity_enforced": True,
        "asset_id": "equity:KR:SK",
        "identity_status": "verified",
        "unit_status": "verified",
        "binding_valid_until": T + H,
    }
    h.legs = [leg(**common), leg("okx", **{**common, "binding_valid_until": T})]
    await h.poll()
    assert h.calls == []
    h.legs[1] = leg("okx", **common)
    await h.poll()
    assert len(await h.events("ALERT")) == 1


@pytest.mark.parametrize(
    "calendar",
    [
        None,
        schedule(now=T - 2 * H),
        schedule(kind="REGULAR"),
        BinanceTradingScheduleSnapshot(
            T, T, {"KR_EQUITY": (TradfiSessionInterval(T - H, T + H, "NO_TRADING"),)}
        ),
        BinanceTradingScheduleSnapshot(
            T,
            T,
            {
                "KR_EQUITY": (
                    TradfiSessionInterval(T - H, T + H, "NO_TRADING"),
                    TradfiSessionInterval(T - H, T + H, "REGULAR"),
                )
            },
        ),
    ],
)
async def test_only_confirmed_offhours_with_known_reopen(h, calendar):
    h.cache.get_cached.return_value = calendar
    await h.poll()
    assert h.calls == []


@pytest.mark.parametrize(
    "risk,mutes",
    [
        (RiskSettings(ignored_exchanges=["OKX"]), ()),
        (RiskSettings(ignored_exchanges=["binance"]), ()),
        (RiskSettings(excluded_symbols=["SKHYNIXUSDT"]), ()),
        (SimpleNamespace(ignored_exchanges=[], ignored_symbols=["skhynix"]), ()),
        (None, ("SKHYNIX",)),
    ],
)
async def test_mutes_before_l2(h, risk, mutes):
    h.start(confirm_hits=1, risk=risk, muted_symbols=mutes)
    await h.poll()
    assert not h.calls


@pytest.mark.parametrize("ex,expected", [("okx", (2, 1, 30)), ("hyperliquid", (2, 8, 35))])
async def test_weekend_exact_cashflows_and_route(h, ex, expected):
    h.legs = [leg(), leg(ex)]
    await h.poll()
    (e,) = await h.events("ALERT")
    p = json.loads(e.payload_json)
    assert (p["bn_count"], p["peer_count"], e.hold_funding_bps) == expected
    assert e.net_edge_maker_bps == pytest.approx(expected[2] - 8 - e.rt_slippage_3k_bps)
    assert e.net_edge_taker_bps == pytest.approx(expected[2] - 18 - e.rt_slippage_3k_bps)
    assert p["entry_basis_bps"] > 0
    assert e.direction == "LONG_BN_SHORT_PEER"
    if ex == "hyperliquid":
        assert (ex, "xyz:SKHX") in h.calls
        assert e.pair_id == "skhynix:binance:SKHYNIXUSDT:hyperliquid:xyz:xyz:SKHX"
        assert p["peer"]["next_time"] == (T + H).isoformat()


async def test_receive_negative_rate_while_long(h):
    h.legs = [leg(bid=101, ask=101.01), leg("hyperliquid", funding_rate_pct=-0.05)]
    await h.poll()
    (e,) = await h.events("ALERT")
    assert (e.direction, e.hold_funding_bps) == ("SHORT_BN_LONG_PEER", 45)


def test_settlement_boundaries():
    f = Funding(10, 1, T)
    assert settlement_count(f, T + H, T + 3 * H, T + 4 * H) == 3
    assert settlement_count(f, T + H, T + 3 * H, T + 3 * H) == 2
    assert settlement_count(f, T + H + S, T + 3 * H, T + 3 * H) == 1


async def test_hong_kong_lunch_excludes_settlement_at_reopen(h):
    noon = datetime(2026, 12, 4, 4, tzinfo=UTC)  # 12:00 Hong Kong
    h.cache.get_cached.return_value = schedule(
        now=noon, start=noon, reopen=noon + H, market="HK_EQUITY"
    )
    market = {"base": "ZHIPU", "symbol": "ZHIPUUSDT", "raw_symbol": "ZHIPUUSDT"}
    h.legs = [
        leg(**market, tradfi_underlying_type="HK_EQUITY", funding_next_time=noon + 4 * H),
        leg(
            "bybit",
            **market,
            funding_rate_pct=0.4,
            funding_interval_hours=1,
            funding_next_time=noon + H,
        ),
    ]
    await h.poll(noon)
    assert not h.calls
    # Moving the receiving settlement one second inside lunch must admit this same pair.
    h.legs[1] = h.legs[1].model_copy(update={"funding_next_time": noon + H - S})
    await h.poll(noon + S)
    assert len(await h.events("ALERT")) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"bid": 99, "ask": 99.01},
        {"funding_next_time": T + 9 * H},
        {"funding_next_time": T + 10 * S},  # one 8h settlement before lead, next beyond horizon
    ],
)
async def test_basis_or_uncollectable_settlement_does_not_spend_budget(h, changes):
    h.legs[1] = leg("okx", **changes)
    await h.poll()
    assert h.calls == []


async def test_zero_slippage_fee_floor_skips_l2(h):
    h.cache.get_cached.return_value = schedule(reopen=T + 3 * H)
    h.legs = [leg(funding_rate_pct=0), leg("hyperliquid", funding_rate_pct=0.05)]
    await h.poll()
    assert not h.calls  # 40 bp/8h, but only 2 x 5 bp collected


async def test_debounce_requires_both_new_timestamps(h):
    h.start()
    await h.poll()
    await h.poll()
    h.legs[0] = h.legs[0].model_copy(update={"timestamp": T + S})
    await h.poll(T + S, stamp=False)
    assert not h.calls
    h.legs[1] = h.legs[1].model_copy(update={"timestamp": T + S})
    await h.poll(T + S, stamp=False)
    assert len(await h.events("ALERT")) == 1


@pytest.mark.parametrize("upstream_offset", [-50, -30, 5, 6])
def test_quote_funding_requires_fresh_upstream_time(upstream_offset):
    upstream = (T + upstream_offset * S).replace(tzinfo=None)
    bn = leg(timestamp=T + S, upstream_timestamp=upstream)
    assert (quote_funding(bn, T, CFG) is not None) == (upstream_offset in (-30, 5))
    # The book timestamp takes precedence over a fresh ticker timestamp.
    bn = leg(timestamp=T + S, book_timestamp=upstream, upstream_timestamp=T)
    assert (quote_funding(bn, T, CFG) is not None) == (upstream_offset in (-30, 5))


@pytest.mark.parametrize(
    "bn_second_offset,peer_first_offset,peer_second_offset",
    [(0, None, None), (0, 0, 0), (1, 0, -1)],
)
async def test_debounce_waits_for_advancing_upstream_time(
    h, bn_second_offset, peer_first_offset, peer_second_offset
):
    first_peer = None if peer_first_offset is None else T + peer_first_offset * S
    second_peer = None if peer_second_offset is None else T + peer_second_offset * S
    h.start()
    h.legs = [leg(upstream_timestamp=T), leg("okx", book_timestamp=first_peer)]
    await h.poll()

    # Local timestamps advance even if the upstream book and ticker are unchanged.
    h.legs = [
        leg(upstream_timestamp=T + bn_second_offset * S),
        leg("okx", book_timestamp=second_peer, upstream_timestamp=second_peer),
    ]
    await h.poll(T + S)
    assert h.calls == []

    h.legs = [leg(upstream_timestamp=T + 2 * S), leg("okx", book_timestamp=first_peer)]
    await h.poll(T + 2 * S)
    assert len(await h.events("ALERT")) == 1


@pytest.mark.parametrize("failure", ["missing_peer", "unknown", "low_edge", "basis", "stale"])
async def test_failed_round_resets_debounce(h, failure):
    h.start()
    await h.poll()
    if failure == "missing_peer":
        h.legs = [leg()]
    elif failure == "unknown":
        h.cache.get_cached.return_value = None
    else:
        changes = {
            "low_edge": {"funding_rate_pct": 0.1},
            "basis": {"bid": 99},
            "stale": {"timestamp": T - 31 * S},
        }[failure]
        h.legs[1] = leg("okx", **changes)
    await h.poll(T + S, stamp=False)
    h.cache.get_cached.return_value = schedule()
    h.legs = [leg(), leg("okx")]
    await h.poll(T + 2 * S)
    assert not h.calls
    await h.poll(T + 3 * S)
    assert len(await h.events("ALERT")) == 1


@pytest.mark.parametrize("ex,mult,size,alias", [("okx", 10, 4, 2), ("bitget", 0.01, 40, 1)])
async def test_contract_and_alias_units_at_all_tiers(h, ex, mult, size, alias):
    peer = leg(ex, contract_size_multiplier=mult, symbol_alias_price_multiplier=alias)
    h.legs[1] = peer
    # Alias prices are already normalized in L1. Native L2 reports raw price and size.
    size *= alias
    raw_book = book(
        peer,
        bids=[OrderBookLevel(price=peer.bid / alias, size=size)],
        asks=[OrderBookLevel(price=peer.ask / alias, size=size)],
    )
    converted = normalize_book(raw_book, peer, T, CFG)
    assert converted.bids[0].price == peer.bid
    assert converted.bids[0].size == 40
    h.books[ex] = raw_book
    await h.poll()
    (e,) = await h.events("ALERT")
    tiers = json.loads(e.payload_json)["tiers"]
    assert [t["filled_full"] for t in tiers] == [True, True, False]
    assert tiers[1]["open_short"] == pytest.approx(peer.bid)
    assert tiers[1]["close_short"] == pytest.approx(peer.ask)
    assert e.rt_slippage_3k_bps == pytest.approx((0.01 / 100.005 + 0.01 / 100.105) * 10000)


async def test_hyperliquid_l2_converts_quote_currency_and_records_swept_basis(h):
    bid, second_bid, ask = 100.0998, 99.95994, 100.129802
    peer = leg(
        "hyperliquid",
        bid=bid,
        ask=ask,
        symbol_alias_price_multiplier=2,
        quote_conversion_source="USDCUSDT",
        quote_conversion_bid=0.999,
        quote_conversion_ask=0.9991,
    )
    raw_book = book(
        peer,
        bids=[OrderBookLevel(price=50.10, size=20), OrderBookLevel(price=50.03, size=400)],
        asks=[OrderBookLevel(price=50.11, size=400)],
    )
    converted = normalize_book(raw_book, peer, T, CFG)
    assert [level.price for level in converted.bids] == pytest.approx([bid, second_bid])
    assert converted.asks[0].price == pytest.approx(ask)
    assert [level.size for level in converted.bids] == [10, 200]
    assert converted.asks[0].size == 200

    h.legs[1] = peer
    h.books["hyperliquid"] = raw_book
    await h.poll()
    (event,) = await h.events("ALERT")
    payload = json.loads(event.payload_json)
    short_vwap = 3000 / (10 + (3000 - 10 * bid) / second_bid)
    assert payload["tiers"][1]["open_short"] == pytest.approx(short_vwap)
    assert payload["tiers"][1]["close_short"] == pytest.approx(ask)
    assert payload["l2_entry_basis_bps"] == pytest.approx(20000 * (bid - 100.01) / (bid + 100.01))
    assert payload["l2_3k_entry_basis_bps"] == pytest.approx(
        20000 * (short_vwap - 100.01) / (short_vwap + 100.01)
    )
    assert payload["l2_entry_basis_bps"] > 0 > payload["l2_3k_entry_basis_bps"]
    slip = 10000 * (0.01 / 100.005 + (ask - short_vwap) / ((bid + ask) / 2))
    assert event.rt_slippage_3k_bps == pytest.approx(slip)
    assert event.net_edge_maker_bps == pytest.approx(event.hold_funding_bps - 8 - slip)


@pytest.mark.parametrize("bid,ask", [(float("nan"), 1), (1, float("inf")), (0, 1), (1, -1)])
def test_l2_rejects_invalid_quote_conversion(bid, ask):
    peer = leg(
        "hyperliquid",
        quote_conversion_source="USDCUSDT",
        quote_conversion_bid=bid,
        quote_conversion_ask=ask,
    )
    with pytest.raises(RejectedBook, match="^invalid_quote_conversion$"):
        normalize_book(book(peer), peer, T, CFG)


@pytest.mark.parametrize(
    "reason",
    [
        "okx_missing_contract_multiplier",
        "missing_upstream_time",
        "stale_book",
        "book_time_skew",
        "crossed_book",
        "insufficient_depth",
        "rt_slippage",
        "net_edge_maker",
        "l2_entry_basis",
        "book_unavailable",
        "wrong_market",
        "empty_book",
        "invalid_level",
        "unsorted_book",
    ],
)
async def test_l2_rejections_only_write_shadow(h, reason):
    h.start(
        live=True,
        confirm_hits=1,
        max_orderbook_age_seconds=30 if reason == "book_time_skew" else 15,
    )
    b, p = h.legs
    lvl = OrderBookLevel(price=p.bid, size=200)
    if reason == "okx_missing_contract_multiplier":
        h.legs[1] = leg("okx", contract_size_multiplier=None)
    elif reason == "missing_upstream_time":
        h.books["okx"] = book(p, timestamp_source="received")
    elif reason == "stale_book":
        h.books["binance"] = book(b, timestamp=T - 15 * S - timedelta(microseconds=1))
    elif reason == "book_time_skew":
        h.books["binance"] = book(b, timestamp=T - 21 * S)
    elif reason == "crossed_book":
        h.books["okx"] = book(p, bids=[lvl.model_copy(update={"price": p.ask + 1})])
    elif reason == "insufficient_depth":
        # Opening liquidity is plentiful, closing exactly that quantity is impossible.
        h.books["binance"] = book(b, bids=[lvl.model_copy(update={"price": b.bid, "size": 29})])
    elif reason in ("rt_slippage", "net_edge_maker"):
        h.legs = [leg(funding_rate_pct=0), leg("okx", funding_rate_pct=0.20)]
        diff = 0.20 if reason == "rt_slippage" else 0.08
        h.books["binance"] = book(b, bids=[lvl.model_copy(update={"price": b.ask - diff})])
    elif reason == "l2_entry_basis":
        h.books["okx"] = book(p, bids=[lvl.model_copy(update={"price": b.bid})])
    elif reason == "book_unavailable":
        h.adapters["okx"].fetch_order_book = AsyncMock(side_effect=RuntimeError("upstream failed"))
    elif reason == "wrong_market":
        h.books["okx"] = book(p, raw_symbol="OTHER-USDT-SWAP")
    elif reason == "empty_book":
        h.books["okx"] = book(p, bids=[])
    elif reason == "invalid_level":
        h.books["okx"] = book(p, bids=[lvl.model_copy(update={"size": float("nan")})])
    elif reason == "unsorted_book":
        h.books["okx"] = book(p, bids=[lvl, lvl.model_copy(update={"price": p.bid + 1})])
    await h.poll()
    shadow, check = await h.repo.list_events()
    assert (shadow.event_type, shadow.notify_required, shadow.delivery_status) == (
        "SHADOW",
        False,
        "skipped",
    )
    assert json.loads(shadow.payload_json)["reason"] == reason
    assert check.event_type == "L2_CHECK" and json.loads(check.payload_json)["http_attempts"] == 4
    assert await h.repo.get_state(PAIR) is None
    h.notifier.send_text.assert_not_awaited()


async def test_parallel_books_and_timeout_are_charged(h):
    h.start(confirm_hits=1, orderbook_timeout_seconds=0.1)
    started = {ex: asyncio.Event() for ex in ("binance", "okx")}
    both = asyncio.Event()

    async def fetch(ex):
        started[ex].set()
        await started["binance" if ex == "okx" else "okx"].wait()
        both.set()
        await asyncio.Event().wait()

    for ex in started:
        h.adapters[ex].fetch_order_book = lambda *a, ex=ex, **kw: fetch(ex)
    await asyncio.wait_for(h.poll(), timeout=2)
    assert both.is_set()
    assert json.loads((await h.events("SHADOW"))[0].payload_json)["reason"] == "book_unavailable"
    assert await h.repo.count_recent_l2_usage(T - H) == ({PAIR: 1}, 4)


@pytest.mark.parametrize("reason", ["book_unavailable", "rt_slippage"])
async def test_l2_rejection_requires_two_new_observations(h, reason):
    h.start(live=True)
    if reason == "book_unavailable":
        h.books["okx"] = None
    else:
        h.books["binance"] = book(h.legs[0], bids=[OrderBookLevel(price=99.81, size=200)])

    await h.poll()
    assert h.calls == []
    await h.poll(T + S)
    (shadow,) = await h.events("SHADOW")
    assert json.loads(shadow.payload_json)["reason"] == reason
    assert len(h.calls) == 2
    h.notifier.send_text.assert_not_awaited()

    h.books.clear()
    await h.poll(T + 2 * S)
    assert len(h.calls) == 2
    await h.poll(T + 3 * S)
    assert len(h.calls) == 4
    assert len(await h.events("ALERT")) == 1
    h.notifier.send_text.assert_awaited_once()


async def test_message_three_tiers_pressure_and_no_mobile(h):
    h.start(live=True, confirm_hits=1)
    # Executable VWAP changes with notional on both entry and exit.
    h.books["binance"] = book(
        h.legs[0],
        bids=[OrderBookLevel(price=100, size=11), OrderBookLevel(price=99.99, size=150)],
        asks=[OrderBookLevel(price=100.01, size=11), OrderBookLevel(price=100.02, size=150)],
    )
    await h.poll()
    (e,) = await h.events("ALERT")
    assert (e.notify_required, e.delivery_status, e.delivery_attempts, e.delivered_at) == (
        True,
        "sent",
        1,
        T,
    )
    args = h.notifier.send_text.await_args
    assert args.kwargs == {
        "record_mobile": False,
        "kind": "bn_offhours_funding",
        "symbol": "SKHYNIXUSDT",
        "level": "normal",
    }
    (text,) = args.args
    tiers = json.loads(e.payload_json)["tiers"]
    assert tiers[0]["rt_slippage_bps"] < tiers[1]["rt_slippage_bps"] < tiers[2]["rt_slippage_bps"]
    for k, tier in zip((1, 3, 10), tiers, strict=True):
        assert f"{k}k U 往返滑点 {tier['rt_slippage_bps']:.2f} bp" in text
    assert f"挂单/混合净收益 {e.net_edge_maker_bps:.2f} bp" in text
    assert f"全 Taker 压力情景 {e.net_edge_taker_bps:.2f} bp" in text


@pytest.mark.parametrize(
    "notify,live,notifier",
    [
        (False, False, True),
        (True, False, True),
        (False, True, True),
        (True, True, False),
    ],
)
async def test_shadow_delivery_requires_all_three_flags(h, notify, live, notifier):
    h.monitor.notify_enabled = notify
    h.monitor.feishu_live_send_enabled = live
    if not notifier:
        h.monitor.notifier = None
    await h.poll()
    (e,) = await h.events("ALERT")
    assert (e.notify_required, e.delivery_status, e.delivery_attempts) == (False, "skipped", 0)
    assert not (await h.repo.get_state(PAIR)).armed
    h.notifier.send_text.assert_not_awaited()


async def test_network_error_locked_on_restart(h, monkeypatch):
    h.start(live=True, confirm_hits=1)
    save = AsyncMock(wraps=h.repo.save_state_and_event)
    claim = AsyncMock(wraps=h.repo.claim_delivery_attempt)
    monkeypatch.setattr(h.repo, "save_state_and_event", save)
    monkeypatch.setattr(h.repo, "claim_delivery_attempt", claim)
    before_send = []

    async def fail_send(*args, **kwargs):
        (event,) = await h.events("ALERT")
        before_send.append((await h.repo.get_state(PAIR), event))
        raise RuntimeError("token=secret-123")

    h.notifier.send_text.side_effect = fail_send
    await h.poll()
    h.start(live=True, confirm_hits=1)
    await h.poll(T + S)
    save.assert_awaited_once()
    claim.assert_not_awaited()
    saved_state, saved_event = save.await_args.args
    assert save.await_args.kwargs == {"expected_state": None}
    ((committed_state, committed_event),) = before_send
    assert committed_state == saved_state and not saved_state.armed
    assert committed_event.event_key == saved_event.event_key
    for event in (saved_event, committed_event):
        assert (
            event.notify_required,
            event.delivery_status,
            event.delivery_attempts,
            event.delivery_error,
        ) == (True, "delivery_unknown", 1, "in_flight")
    (e,) = await h.events("ALERT")
    assert (e.delivery_status, e.delivery_attempts, e.delivery_error) == (
        "delivery_unknown",
        1,
        "RuntimeError",
    )
    assert all("secret-123" not in repr(event) for event in await h.repo.list_events())
    assert not await h.repo.claim_delivery_attempt(e.event_key, expected_attempts=1)
    assert len(h.calls) == 2
    h.notifier.send_text.assert_awaited_once()


async def test_highest_gross_only_and_one_pair_per_round(h):
    h.legs += [leg("bybit", funding_rate_pct=0.55)]
    await h.poll()
    assert sorted(h.calls) == [("binance", "SKHYNIXUSDT"), ("bybit", "SKHYNIXUSDT")]
    (e,) = await h.events("ALERT")
    assert e.gross_edge_8h_bps == pytest.approx(50)


async def test_pair_budget_restored_then_expires(h):
    h.books["okx"] = None
    for t in (T, T + S, T + 2 * S):
        h.start(confirm_hits=1)
        await h.poll(t)
    assert len(h.calls) == 4
    assert await h.repo.count_recent_l2_usage(T) == ({PAIR: 2}, 8)
    h.cache.get_cached.return_value = schedule(now=T + H)
    await h.poll(T + H)
    assert len(h.calls) == 4  # inclusive cutoff
    await h.poll(T + H + S)
    assert len(h.calls) == 6


def usage_event(key, pair, t, attempts=None):
    return BnOffhoursFundingEvent(
        key,
        pair,
        "SKHYNIXUSDT",
        "L2_CHECK",
        created_at=t,
        payload_json=json.dumps({} if attempts is None else {"http_attempts": attempts}),
    )


async def test_global_budget_24_across_restarts_and_legacy_default(h):
    for i in range(5):
        await h.repo.insert_event(usage_event(str(i), "other", T - S, None if i == 0 else 4))
    await h.repo.insert_event(usage_event("expired", "other", T - H - S, 4))
    h.books["okx"] = None
    h.start(confirm_hits=1)
    await h.poll()
    assert await h.repo.count_recent_l2_usage(T - H) == ({"other": 5, PAIR: 1}, 24)
    h.start(confirm_hits=1)
    await h.poll(T + S)
    assert len(h.calls) == 2
    assert len(await h.events("L2_CHECK")) == 7


async def test_escalation_once_at_exact_step(h):
    h.start(live=True, confirm_hits=1, max_l2_checks_per_pair_per_hour=10)
    await h.poll()
    for i, rate in enumerate((0.4499, 0.45, 0.7), 1):
        h.legs[1] = leg("okx", funding_rate_pct=rate)
        await h.poll(T + i * S)
        assert len(h.calls) == (2 if i == 1 else 4)
    (e,) = await h.events("ESCALATION")
    assert e.event_key.endswith("|tier1")
    assert e.gross_edge_8h_bps == 40
    assert (await h.repo.get_state(PAIR)).escalation_tier == 1
    assert h.notifier.send_text.await_count == 2


async def test_rearm_hysteresis_cooldown_and_same_event_key_on_restart(h):
    h.start(live=True, confirm_hits=1)
    await h.poll()
    (first,) = await h.events("ALERT")
    assert (
        first.event_key
        == f"{PAIR}|LONG_BN_SHORT_PEER|{(T + 48 * H).isoformat()}|{(T + 4 * H).isoformat()}|tier0"
    )
    h.legs[1] = leg("okx", funding_rate_pct=0.20)  # exactly 15 bp
    await h.poll(T + S)
    assert not (await h.repo.get_state(PAIR)).armed
    h.legs[1] = leg("okx", funding_rate_pct=0.1999)
    await h.poll(T + 2 * S)
    state = await h.repo.get_state(PAIR)
    assert state.armed and state.escalation_tier == 0 and state.cooldown_until == T + H
    h.legs[1] = leg("okx")
    h.start(live=True, confirm_hits=1)
    h.cache.get_cached.return_value = schedule(now=T + H)
    h.legs[0] = leg(funding_next_time=T + 5 * H)
    await h.poll(T + H - S)
    assert len(h.calls) == 2
    h.legs[0] = leg()
    await h.poll(T + H)
    assert len(h.calls) == 2  # same persisted key despite rearm and expired cooldown
    h.legs[0] = leg(funding_next_time=T + 5 * H)
    await h.poll(T + H + S)
    assert len(await h.events("ALERT")) == 2
    assert h.notifier.send_text.await_count == 2


async def test_hysteresis_in_same_settlement_allows_only_one_escalation(h):
    h.start(live=True, confirm_hits=1, max_l2_checks_per_pair_per_hour=10)
    await h.poll()
    (first,) = await h.events("ALERT")
    h.legs[1] = leg("okx", funding_rate_pct=0.1999)
    await h.poll(T + S)
    state = await h.repo.get_state(PAIR)
    assert state.armed and state.escalation_tier == 0

    h.cache.get_cached.return_value = schedule(now=T + H)
    h.legs[1] = leg("okx", funding_rate_pct=0.45)
    await h.poll(T + H)
    (second,) = await h.events("ESCALATION")
    assert second.event_key == first.event_key.removesuffix("tier0") + "tier1"
    assert second.gross_edge_8h_bps == first.gross_edge_8h_bps + 10

    h.legs[1] = leg("okx", funding_rate_pct=0.1999)
    await h.poll(T + H + S)
    state = await h.repo.get_state(PAIR)
    assert state.armed and state.escalation_tier == 1
    h.cache.get_cached.return_value = schedule(now=T + 2 * H)
    h.legs[1] = leg("okx", funding_rate_pct=0.60)
    await h.poll(T + 2 * H)
    assert await h.events("ALERT") == [first]
    assert await h.events("ESCALATION") == [second]
    assert len(h.calls) == 4
    assert h.notifier.send_text.await_count == 2


async def test_adjacent_closed_slices_share_reopen_key(h):
    h.start(live=True, confirm_hits=1)
    split, reopen = T + H, T + 48 * H
    calendar = replace(
        schedule(),
        schedules_by_market={
            "KR_EQUITY": (
                TradfiSessionInterval(T - H, split, "NO_TRADING"),
                TradfiSessionInterval(split, reopen, "NO_TRADING"),
                TradfiSessionInterval(reopen, reopen + H, "REGULAR"),
            )
        },
    )
    h.cache.get_cached.return_value = calendar
    await h.poll()
    (alert,) = await h.events("ALERT")
    state = await h.repo.get_state(PAIR)
    assert state.last_session_start_utc == alert.session_start_utc == reopen
    assert alert.next_reopen_utc == reopen
    h.cache.get_cached.return_value = replace(calendar, fetched_at_utc=split)
    await h.poll(split + S)
    assert await h.repo.get_state(PAIR) == state
    assert await h.events("ALERT") == [alert]
    h.notifier.send_text.assert_awaited_once()


@pytest.mark.parametrize("kind", ["ACTIVE_SESSION", "new_window", "unknown", "missing_reopen"])
async def test_session_rearm(h, kind):
    await h.poll()
    state = replace(await h.repo.get_state(PAIR), escalation_tier=1)
    await h.repo.save_state(state)
    if kind == "ACTIVE_SESSION":
        h.cache.get_cached.return_value = schedule(kind="REGULAR")
    elif kind == "new_window":
        h.cache.get_cached.return_value = schedule(start=T + S, reopen=T + 49 * H)
    elif kind == "missing_reopen":
        h.cache.get_cached.return_value = BinanceTradingScheduleSnapshot(
            T, T, {"KR_EQUITY": (TradfiSessionInterval(T + S, T + H, "NO_TRADING"),)}
        )
    else:
        h.cache.get_cached.return_value = None
    await h.poll(T + S)
    expected = state
    if kind in ("ACTIVE_SESSION", "new_window"):
        expected = replace(state, armed=True, escalation_tier=0, updated_at=T + S)
    assert await h.repo.get_state(PAIR) == expected
    assert len(h.calls) == 2


async def test_repo_cutoff_and_schema_idempotence(h):
    await initialize_schema(h.repo.conn)
    cutoff = T - 30 * 24 * H
    for i, t in enumerate([cutoff - S, cutoff, T]):
        await h.repo.insert_event(usage_event(str(i), "p", t, 2))
    assert await h.repo.prune_old_events(cutoff) == 1
    assert [e.event_key for e in await h.repo.list_events("p", limit=1)] == ["2"]
    assert await h.repo.count_recent_l2_usage(cutoff) == ({"p": 2}, 4)


async def test_independent_sqlite_connections_duplicate_and_delivery_race(tmp_path):
    path = tmp_path / "funding.db"
    async with aiosqlite.connect(path) as db1, aiosqlite.connect(path) as db2:
        db1.row_factory = db2.row_factory = aiosqlite.Row
        await initialize_schema(db1)
        a, b = BnOffhoursFundingRepository(db1), BnOffhoursFundingRepository(db2)
        e = BnOffhoursFundingEvent(
            "k", "p", "XUSDT", "ALERT", notify_required=True, delivery_status="pending"
        )
        states = [BnOffhoursFundingState("p", last_direction=d) for d in ("a", "b")]
        won = await asyncio.gather(
            a.save_state_and_event(states[0], e), b.save_state_and_event(states[1], e)
        )
        assert sorted(won) == [False, True]
        assert await a.get_state("p") == states[won.index(True)]
        assert not await b.insert_event(e)
        assert sorted(
            await asyncio.gather(a.claim_delivery_attempt("k"), b.claim_delivery_attempt("k"))
        ) == [False, True]
        (claimed,) = await b.list_events()
        assert (claimed.delivery_status, claimed.delivery_error, claimed.delivery_attempts) == (
            "delivery_unknown",
            "in_flight",
            1,
        )
        await b.mark_delivered("k", delivered_at=T)
        assert not await a.claim_delivery_attempt("k", expected_attempts=1)
        # A state constraint failure must roll back the inserted event too.
        with pytest.raises(sqlite3.IntegrityError):
            await b.save_state_and_event(
                replace(states[0], updated_at=None), replace(e, event_key="rollback")
            )
        assert [row.event_key for row in await a.list_events()] == ["k"]

        # Different markets racing for the last four HTTP attempts cannot both reserve.
        async def reserve(repo, key):
            return await repo.reserve_l2_check(
                usage_event(key, key, T, 4),
                alert_key="new" + key,
                expected_state=None,
                attempts=4,
                pair_limit=2,
                http_limit=4,
            )

        assert sorted(await asyncio.gather(reserve(a, "a"), reserve(b, "b"))) == [False, True]
        assert (await a.count_recent_l2_usage(T))[1] == 4


async def test_real_supervisor_error_then_success_and_graceful_stop(h):
    monitor = h.start(confirm_hits=1, poll_interval_seconds=0.001)
    h.store.set_markets(h.legs)
    await h.repo.insert_event(usage_event("old", "unused", T - 31 * 24 * H))

    def calendar_read():
        if h.cache.get_cached.call_count == 1:
            raise RuntimeError("temporary")
        return schedule()

    h.cache.get_cached.side_effect = calendar_read
    stop = asyncio.Event()
    supervisor = TaskSupervisor()
    reports = []
    original = supervisor.beat

    def observe(name, ok):
        original(name, ok)
        reports.append((name, ok))
        if len(reports) == 3:
            stop.set()

    supervisor.beat = observe
    prune = AsyncMock(wraps=h.repo.prune_old_events)
    h.repo.prune_old_events = prune
    task = supervisor.start(NAME, lambda: monitor.run(stop), restart=True, critical=False)
    try:
        await asyncio.wait_for(task, 3)
        assert reports == [(NAME, False), (NAME, True), (NAME, True)]
        status = supervisor.statuses[NAME]
        assert status.state == "stopped" and status.restarts == 0 and status.last_ok_at is not None
        assert status.iterations == 3 and len(await h.events("ALERT")) == 1
        prune.assert_awaited_once_with(T - 30 * 24 * H)
        assert await h.repo.list_events("unused") == []
    finally:
        await supervisor.stop()


async def test_shared_schedule_fetcher_uses_cache(h, monkeypatch):
    from app.services import binance_tradfi_schedule as calendar

    monkeypatch.setattr(calendar, "utc_now", lambda: T)
    h.monitor.schedule_cache = BinanceTradingScheduleCache()

    def interval(start, end, kind):
        return {
            "startTime": int(start.timestamp() * 1000),
            "endTime": int(end.timestamp() * 1000),
            "type": kind,
        }

    fetch = AsyncMock(
        return_value={
            "marketSchedules": {
                "KR_EQUITY": {
                    "sessions": [
                        interval(T - H, T + 48 * H, "NO_TRADING"),
                        interval(T + 48 * H, T + 49 * H, "REGULAR"),
                    ]
                }
            }
        }
    )
    h.monitor.schedule_fetcher = fetch
    await h.poll()
    await h.poll(T + S)
    fetch.assert_awaited_once()
    assert len(await h.events("ALERT")) == 1


async def test_calendar_lost_while_books_in_flight(h):
    h.start(live=True, confirm_hits=1)
    h.cache.get_cached.side_effect = [schedule(), None]
    await h.poll()
    (shadow,) = await h.events("SHADOW")
    assert json.loads(shadow.payload_json)["reason"] == "quote_or_session_expired"
    assert await h.repo.get_state(PAIR) is None
    h.notifier.send_text.assert_not_awaited()


@pytest.mark.parametrize(
    "bn_updates,peer_updates,reason",
    [
        ({}, {"funding_rate_pct": 0}, "funding_changed_in_flight"),
        (
            {},
            {"funding_rate_pct": -0.35, "bid": 99.90, "ask": 99.91},
            "funding_changed_in_flight",
        ),
        ({"funding_next_time": T + 5 * H}, {}, "funding_changed_in_flight"),
        ({}, None, "quote_or_session_expired"),
        ({}, {"identity_status": "conflict"}, "quote_or_session_expired"),
        ({}, {"upstream_timestamp": T - 50 * S}, "quote_or_session_expired"),
        ({"tradfi_underlying_type": None}, {}, "quote_or_session_expired"),
    ],
)
async def test_l2_revalidates_latest_snapshots_before_delivery(h, bn_updates, peer_updates, reason):
    h.start(live=True)
    await h.poll()
    raw_fetch = h.adapters["okx"].fetch_order_book

    async def fetch(*args, **kwargs):
        snapshot = await raw_fetch(*args, **kwargs)
        bn, peer = h.legs
        latest = [bn.model_copy(update=bn_updates)]
        if peer_updates is not None:
            latest.append(peer.model_copy(update=peer_updates))
        h.store.set_markets(latest)
        return snapshot

    h.adapters["okx"].fetch_order_book = fetch
    await h.poll(T + S)
    (shadow,) = await h.events("SHADOW")
    assert json.loads(shadow.payload_json)["reason"] == reason
    assert await h.events("ALERT") == []
    assert await h.repo.get_state(PAIR) is None
    h.notifier.send_text.assert_not_awaited()

    h.adapters["okx"].fetch_order_book = raw_fetch
    await h.poll(T + 2 * S)
    assert len(h.calls) == 2
    await h.poll(T + 3 * S)
    assert len(await h.events("ALERT")) == 1
    h.notifier.send_text.assert_awaited_once()


async def test_delivery_uses_latest_funding_after_l2(h):
    h.start(live=True, confirm_hits=1)
    raw_fetch = h.adapters["okx"].fetch_order_book

    async def fetch(*args, **kwargs):
        snapshot = await raw_fetch(*args, **kwargs)
        bn, peer = h.legs
        h.store.set_markets([bn, peer.model_copy(update={"funding_rate_pct": 0.44})])
        return snapshot

    h.adapters["okx"].fetch_order_book = fetch
    await h.poll()
    (alert,) = await h.events("ALERT")
    payload = json.loads(alert.payload_json)
    assert alert.gross_edge_8h_bps == alert.hold_funding_bps == 39
    assert payload["gross_edge_8h_bps"] == 39 and payload["peer"]["rate_bps"] == 44
    assert (await h.repo.get_state(PAIR)).last_alert_gross_edge_8h_bps == 39
    assert "费率 44 bp/8h" in h.notifier.send_text.await_args.args[0]


async def test_closed_and_reopened_database_preserves_budget_state_and_delivery(tmp_path):
    path = tmp_path / "restart.sqlite"
    async with aiosqlite.connect(path) as db:
        db.row_factory = aiosqlite.Row
        await initialize_schema(db)
        before = Harness(db)
        before.start(live=True, confirm_hits=1)
        await before.poll()
        before.legs[1] = leg("okx", funding_rate_pct=0.45)
        await before.poll(T + S)
        assert before.notifier.send_text.await_count == 2
    async with aiosqlite.connect(path) as reopened:
        after = Harness(reopened)
        after.start(live=True, confirm_hits=1)
        after.legs[1] = leg("okx", funding_rate_pct=0.75)
        await after.poll(T + 2 * S)
        assert after.calls == []
        after.notifier.send_text.assert_not_awaited()
        state = await after.repo.get_state(PAIR)
        assert not state.armed and state.escalation_tier == 1
        assert state.last_alert_at == T + S
        assert await after.repo.count_recent_l2_usage(T - H) == ({PAIR: 2}, 8)
        alerts = await after.events("ALERT") + await after.events("ESCALATION")
        assert len(alerts) == 2
        assert all(e.delivery_status == "sent" and e.delivery_attempts == 1 for e in alerts)


@pytest.mark.parametrize(
    "status,notify,attempts",
    [
        ("failed", True, 0),
        ("pending", False, 0),
        ("pending", True, 1),
        ("skipped", False, 0),
        ("sent", True, 0),
        ("delivery_unknown", True, 0),
    ],
)
async def test_only_expected_pending_notifications_can_be_claimed(h, status, notify, attempts):
    e = BnOffhoursFundingEvent(
        "claim",
        PAIR,
        "SKHYNIXUSDT",
        "ALERT",
        notify_required=notify,
        delivery_status=status,
        delivery_attempts=attempts,
    )
    assert await h.repo.insert_event(e)
    assert not await h.repo.claim_delivery_attempt("claim")
    (row,) = await h.repo.list_events(PAIR)
    assert (row.delivery_status, row.delivery_attempts) == (status, attempts)


async def test_changed_direction_needs_two_new_observations(h):
    h.start()
    await h.poll()
    h.legs = [leg(bid=101, ask=101.01), leg("okx", funding_rate_pct=-0.35)]
    await h.poll(T + S)
    assert h.calls == []
    await h.poll(T + 2 * S)
    (event,) = await h.events("ALERT")
    assert event.direction == "SHORT_BN_LONG_PEER"
