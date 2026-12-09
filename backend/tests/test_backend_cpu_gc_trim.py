import asyncio
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import HTTPException
from pydantic import ValidationError
import pytest

from app.api import routes_shadow
from app.models.market import MarketSnapshot, MarketType
from app.runtime.cooperative import YieldBudget
from app.services import spread_engine

FLAG = "TAOLI_CPU_GC_FAST_PATH"
NOW = datetime(2026, 12, 9, tzinfo=UTC)


def market(exchange, kind, price, **overrides):
    values = dict(
        symbol="BTCUSDT", base="BTC", exchange=exchange, market_type=kind,
        raw_symbol="BTCUSDT", bid=price, ask=price + 0.5, bid_size=3, ask_size=5,
        funding_rate_pct=0.08, funding_next_rate_pct=-0.04, funding_interval_hours=4,
        mark_price=102, index_price=100, timestamp=NOW,
        asset_id="btc", identity_enforced=True, identity_checked=True,
        identity_status="verified", unit_status="verified",
        binding_valid_until=NOW + timedelta(days=1),
    )
    return MarketSnapshot(**(values | overrides))


async def test_grouped_spread_fast_path_is_strictly_equivalent(monkeypatch):
    spot, future = MarketType.SPOT, MarketType.FUTURE
    markets = [
        market("binance", spot, 106, funding_interval_hours=None),
        market("bybit", spot, 100, estimated_fields=["volume_24h_usdt"]),
        market("hyperliquid", future, 108, raw_symbol="xyz:BTC", dex=" XYZ ",
               contract_size_multiplier=10, book_timestamp=NOW, quote_time_source="ws"),
        market("hyperliquid", future, 104, raw_symbol="io:BTC",
               upstream_timestamp=(NOW - timedelta(seconds=1)).replace(tzinfo=None),
               funding_interval_hours=0, funding_next_rate_pct=None, bid_size=None),
        market("okx", future, 120, identity_status="conflict"),
    ]
    validate = spread_engine.validate_pair
    calls = []

    def validate_at_fixed_time(buy, sell):
        calls.append((buy.raw_symbol, sell.raw_symbol))
        # One fixed clock makes the production validation result byte-comparable.
        return validate(buy, sell, now=NOW)

    monkeypatch.setattr(spread_engine, "validate_pair", validate_at_fixed_time)
    monkeypatch.setenv(FLAG, "0")
    expected = await spread_engine.build_all_opportunities_async(markets, now=NOW)
    baseline_calls = calls.copy()
    calls.clear()
    prepare_leg = Mock(wraps=spread_engine._prepare_leg)
    monkeypatch.setattr(spread_engine, "_prepare_leg", prepare_leg)
    monkeypatch.setenv(FLAG, "1")
    actual = await spread_engine.build_all_opportunities_async(markets, now=NOW)
    assert calls == baseline_calls
    assert Counter(id(call.args[0]) for call in prepare_leg.call_args_list) == {
        id(row): 1 for row in markets[:4]
    }
    assert {item.type for item in actual} == {"SF", "FF", "SS"}
    assert all(item.validation is not None for item in actual)
    futures = next(item for item in actual if item.type == "FF")
    assert (futures.buy_raw_symbol, futures.sell_raw_symbol) == ("io:BTC", "xyz:BTC")
    assert (futures.buy_dex, futures.sell_dex) == ("io", "xyz")
    assert futures.id == spread_engine.opportunity_id("FF", futures.symbol, markets[3], markets[2])
    assert futures.net_funding_hourly_pct is None
    assert futures.min_open_depth_usdt == min(markets[3].ask * 5, markets[2].bid * 3)
    assert any(item.net_funding_next_hourly_pct == -0.01 for item in actual)

    for rows in (actual, spread_engine.build_all_opportunities(markets, now=NOW)):
        assert rows == expected
        assert [item.model_dump() for item in rows] == [item.model_dump() for item in expected]
        assert [item.model_fields_set for item in rows] == [item.model_fields_set for item in expected]
        assert [item.model_dump_json() for item in rows] == [item.model_dump_json() for item in expected]
    for field in ("buy_estimated_fields", "sell_estimated_fields", "risk_labels",
                  "buy_routes", "sell_routes", "fake_reasons"):
        assert len({id(getattr(item, field)) for item in actual}) == len(actual)
    estimated = next(item for item in actual if item.buy_estimated_fields)
    estimated.buy_estimated_fields.append("added")
    assert markets[1].estimated_fields == ["volume_24h_usdt"]
    actual[0].model_fields_set.discard("id")
    assert "id" in actual[1].model_fields_set
    negative = spread_engine.build_directional_opportunity(markets[2], markets[3], mode="FF")
    assert negative.open_spread_pct < 0


def test_grouped_spread_validates_snapshot_subclasses_and_pair_results(monkeypatch):
    class CustomSnapshot(MarketSnapshot):
        volume_24h_usdt: str

    buy = market("binance", MarketType.SPOT, 100)
    sell = market("bybit", MarketType.FUTURE, 105)
    invalid = CustomSnapshot(**(buy.model_dump() | {"volume_24h_usdt": "oops"}))
    monkeypatch.setenv(FLAG, "1")
    with pytest.raises(ValidationError, match="buy_volume_24h_usdt"):
        spread_engine.build_opportunities([invalid, sell], "SF", now=NOW)
    monkeypatch.setattr(spread_engine, "validate_pair", lambda *args: {})
    with pytest.raises(ValidationError, match="validation"):
        spread_engine.build_opportunities([buy, sell], "SF", now=NOW)


def test_grouped_spread_normalizes_fees_and_isolates_str_subclasses(monkeypatch):
    class EstimatedField(str):
        pass

    field = EstimatedField("volume_24h_usdt")
    field.notes = []
    buy = market("binance", MarketType.SPOT, 100)
    sell = market("bybit", MarketType.FUTURE, 105)
    monkeypatch.setenv(FLAG, "1")

    def build():
        return spread_engine.build_opportunities([buy, sell], "SF", 0, 1, 0, now=NOW)[0]

    item = build()
    for name in ("buy_fee_pct", "sell_fee_pct", "safety_slippage_pct"):
        assert type(getattr(item, name)) is float
    buy.estimated_fields = [field]
    item = build()
    assert item.buy_estimated_fields == [field]
    assert type(item.buy_estimated_fields[0]) is str
    assert item.buy_estimated_fields[0] is not field


@pytest.mark.parametrize("flag", ["0", "1"])
async def test_grouped_spread_fallback_restores_public_builder_and_checkpoints(monkeypatch, flag):
    buy = market("binance", MarketType.SPOT, 100)
    sell = market("bybit", MarketType.FUTURE, 105)
    real_builder = spread_engine.build_directional_opportunity
    public_builder = Mock(wraps=real_builder)
    prepare = Mock(wraps=spread_engine._prepare_leg)
    budget = SimpleNamespace(checkpoints=0)

    async def checkpoint():
        budget.checkpoints += 1
        if budget.checkpoints == 4:
            buy.ask_size = 10

    budget.maybe_yield = checkpoint
    monkeypatch.setenv(FLAG, flag)
    monkeypatch.setattr(spread_engine, "_prepare_leg", prepare)
    monkeypatch.setattr(spread_engine, "build_directional_opportunity", public_builder)
    if flag == "0":
        monkeypatch.setattr(spread_engine, "_ORIG_BUILD_DIRECTIONAL", public_builder)
    rows = await spread_engine.build_all_opportunities_async([buy, sell], now=NOW, budget=budget)
    assert rows[0].buy_ask_depth_usdt == buy.ask * 10
    assert budget.checkpoints == 7
    public_builder.assert_called_once_with(
        buy, sell, mode="SF", buy_fee_pct=0.1, sell_fee_pct=0.1,
        safety_slippage_pct=0.05, validate_identity=True,
    )
    prepare.assert_not_called()


async def test_grouped_spread_fast_batches_yield_and_refresh_leg_depth(monkeypatch):
    buy = market("binance", MarketType.SPOT, 100)
    sells = [market("bybit", MarketType.FUTURE, 105, raw_symbol=f"BTC-{i}") for i in range(65)]
    monkeypatch.setenv(FLAG, "1")
    budget = YieldBudget(budget_ms=0)
    first_pair = asyncio.Event()
    build = spread_engine._build_directional_opportunity

    def signal_build(*args, **kwargs):
        first_pair.set()
        return build(*args, **kwargs)

    monkeypatch.setattr(spread_engine, "_build_directional_opportunity", signal_build)

    async def heartbeat():
        await first_pair.wait()
        buy.ask_size = 10

    rows, _ = await asyncio.gather(
        spread_engine.build_all_opportunities_async([buy, *sells], now=NOW, budget=budget),
        heartbeat(),
    )
    assert len(rows) == 65
    assert rows[0].buy_ask_depth_usdt == buy.ask * 5
    assert rows[-1].buy_ask_depth_usdt == buy.ask * 10


def insert_trade(db, trade_id):
    db.execute("INSERT INTO shadow_trades (payload, id, closed_at) VALUES (?, ?, NULL)", (
        json.dumps({"id": trade_id, "nested": {"items": [1]}, "tracking": {"private": True}}),
        trade_id,
    ))
    db.commit()


def create_ledger(path, trade_id, *, wal=False):
    with closing(sqlite3.connect(path)) as db:
        if wal:
            db.execute("PRAGMA journal_mode=WAL").close()
        db.execute("CREATE TABLE shadow_trades (payload, id, closed_at, opened_at DEFAULT 0)")
        db.execute(
            "INSERT INTO shadow_trades (payload, id, closed_at) VALUES (?, ?, NULL)",
            (json.dumps({"id": trade_id, "nested": {"items": [1]}}), trade_id),
        )
        db.commit()


@pytest.fixture
def shadow_read(tmp_path, monkeypatch):
    path = tmp_path / "ledger.db"
    create_ledger(path, "first", wal=True)
    runtime = SimpleNamespace(
        status=lambda: {"ready": True}, settings=SimpleNamespace(sqlite_path=path),
        error=Mock(),
    )
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(shadow_runtime=runtime)))
    cache = routes_shadow._CommittedReadCache()
    monkeypatch.setattr(routes_shadow, "_READ_CACHE", cache)
    monkeypatch.setenv(FLAG, "1")
    try:
        yield path, request, cache
    finally:
        cache.clear()


async def test_shadow_hits_copies_lru_and_reads_external_commit(shadow_read, monkeypatch):
    path, request, cache = shadow_read
    read = Mock(wraps=routes_shadow._read_from_db)
    monkeypatch.setattr(routes_shadow, "_read_from_db", read)
    query = routes_shadow.read_committed
    first = await query(request, "list_trades", 200, "open")
    first[0]["nested"]["items"].append(2)
    assert (await query(request, "list_trades", 200, "open"))[0]["nested"]["items"] == [1]
    assert read.call_count == 1
    previous_version = cache.version[0]
    with closing(sqlite3.connect(path)) as writer:
        insert_trade(writer, "second")
        rows = await query(request, "list_trades", 200, "open")
        assert {row["id"] for row in rows} == {"first", "second"}
        assert all("tracking" not in row for row in rows)
        assert cache.version[0] != previous_version
        assert read.call_count == 2
        await asyncio.gather(*(query(request, "list_trades", i, "open") for i in range(1, 17)))
        assert len(cache.results) == 16
        assert ("list_trades", (200, "open")) not in cache.results
        assert all(call.args[0] is cache.db for call in read.call_args_list)


async def test_shadow_reopens_replaced_file_and_clears_failed_cache(shadow_read, monkeypatch):
    path, request, cache = shadow_read
    query = routes_shadow.read_committed
    assert (await query(request, "list_trades", 200, "open"))[0]["id"] == "first"
    db, original_key = cache.db, cache.file_key
    replacement = path.with_name("replacement.db")
    create_ledger(replacement, "replacement")
    try:
        replacement.replace(path)
    except PermissionError:
        # The Windows SQLite VFS can prevent replacing a database while it is open.
        stat = type(path).stat

        def missing_ledger(self, *args, **kwargs):
            if self == path:
                raise FileNotFoundError(self)
            return stat(self, *args, **kwargs)

        with monkeypatch.context() as missing:
            missing.setattr(type(path), "stat", missing_ledger)
            with pytest.raises(HTTPException) as error:
                await query(request, "list_trades", 200, "open")
            assert error.value.status_code == 503
        assert cache.db is None
        routes_shadow.runtime(request).error.reset_mock()
        replacement.replace(path)
    assert (await query(request, "list_trades", 200, "open"))[0]["id"] == "replacement"
    assert cache.file_key != original_key
    assert cache.db is not db
    with pytest.raises(sqlite3.ProgrammingError):
        db.execute("PRAGMA data_version")
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("DROP TABLE shadow_trades")
        writer.commit()
    with pytest.raises(HTTPException) as error:
        await query(request, "list_trades", 200, "open")
    assert error.value.status_code == 503
    routes_shadow.runtime(request).error.assert_called_once_with("read_list_trades")
    assert cache.db is None and not cache.results


@pytest.mark.parametrize("fallback", ["flag", "connect", "repository", "method"])
async def test_shadow_fallback_owns_a_connection_per_request(shadow_read, monkeypatch, fallback):
    _, request, cache = shadow_read
    seen = []
    read = routes_shadow._read_from_db

    def capture(db, method, args):
        seen.append(db)
        return read(db, method, args)

    monkeypatch.setattr(routes_shadow, "_read_from_db", capture)
    if fallback == "flag":
        monkeypatch.setenv(FLAG, "0")
    elif fallback == "connect":
        connect = Mock(wraps=sqlite3.connect)
        monkeypatch.setattr(sqlite3, "connect", connect)
    elif fallback == "repository":
        monkeypatch.setattr(routes_shadow, "ShadowTradeRepository",
                            Mock(wraps=routes_shadow.ShadowTradeRepository))
    else:
        list_trades = routes_shadow.ShadowTradeRepository.list_trades

        async def patched(self, *args):
            return await list_trades(self, *args)

        monkeypatch.setattr(routes_shadow.ShadowTradeRepository, "list_trades", patched)
    for _ in range(2):
        rows = await routes_shadow.read_committed(request, "list_trades", 200, "open")
        assert rows[0]["id"] == "first"
    assert len(seen) == 2 and seen[0] is not seen[1]
    assert cache.db is None
    for db in seen:
        with pytest.raises(sqlite3.ProgrammingError):
            db.execute("PRAGMA data_version")


@pytest.mark.parametrize("cleanup", ["flag", "shutdown"])
async def test_shadow_cleanup_closes_warm_connection(shadow_read, monkeypatch, cleanup):
    _, request, cache = shadow_read
    args = request, "list_trades", 200, "open"
    await routes_shadow.read_committed(*args)
    db = cache.db
    assert db is not None and cache.results
    if cleanup == "flag":
        monkeypatch.setenv(FLAG, "0")
        assert (await routes_shadow.read_committed(*args))[0]["id"] == "first"
    else:
        assert routes_shadow.router.on_shutdown
        for handler in routes_shadow.router.on_shutdown:
            await handler()
    assert cache.db is None and not cache.results and cache.file_key is None
    with pytest.raises(sqlite3.ProgrammingError):
        db.execute("SELECT 1")


async def test_shadow_cache_does_not_hide_injected_execute_error(shadow_read, monkeypatch):
    _, request, cache = shadow_read
    args = request, "list_trades", 200, "open"
    await routes_shadow.read_committed(*args)
    assert cache.results
    fail = Mock(side_effect=sqlite3.OperationalError("injected read error"))
    monkeypatch.setattr(routes_shadow._SyncReadOnlyDb, "execute", fail)
    with pytest.raises(HTTPException) as error:
        await routes_shadow.read_committed(*args)
    assert error.value.status_code == 503
    assert cache.db is None and not cache.results
    fail.assert_called_once()
    routes_shadow.runtime(request).error.assert_called_once_with("read_list_trades")


def test_skipped_malformed_leg_does_not_abort_fast_path(monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    bad = market("binance", MarketType.SPOT, 105)
    bad.ask_size = "bad"  # type: ignore[assignment]
    other = market("okx", MarketType.FUTURE, 101)
    assert spread_engine.build_all_opportunities([bad, other], now=NOW) == []


def test_shadow_read_pragmas_allow_cursorless_connection():
    db = SimpleNamespace(execute=Mock(side_effect=[None, object(), None]))
    routes_shadow._configure_read_only(db)
    assert db.row_factory is sqlite3.Row and db.execute.call_count == 3


async def test_shadow_discards_connection_when_file_changes_during_open(shadow_read, monkeypatch):
    path, request, cache = shadow_read
    replacement = path.with_name("replacement.db")
    create_ledger(replacement, "replacement")
    connect = sqlite3.connect
    opened = []

    def connect_during_replacement(*args, **kwargs):
        if not opened:
            # Simulate SQLite opening B while A is back in place by the next stat.
            db = connect(replacement.as_uri() + "?mode=ro", **kwargs)
            marker = path.with_suffix(".replaced")
            marker.touch()
            marker.unlink()
        else:
            db = connect(*args, **kwargs)
        opened.append(db)
        return db

    monkeypatch.setattr(sqlite3, "connect", connect_during_replacement)
    monkeypatch.setattr(routes_shadow, "_ORIGINAL_CONNECT", connect_during_replacement)
    rows = await routes_shadow.read_committed(request, "list_trades", 200, "open")
    assert rows[0]["id"] == "first"
    assert len(opened) == 2 and cache.db is None
    for db in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            db.execute("SELECT 1")
