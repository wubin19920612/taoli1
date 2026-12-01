from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from app.exchanges.binance import BinanceAdapter
from app.models.market import MarketSnapshot, MarketType
from app.services.feishu import FeishuConfig, FeishuNotifier
from app.services.snapshot_store import SnapshotStore


def _snapshot(
    *,
    exchange: str,
    raw_symbol: str,
    bid: float = 34.1,
    ask: float = 34.11,
    dex: str | None = None,
    market_type: MarketType = MarketType.FUTURE,
) -> MarketSnapshot:
    return MarketSnapshot(
        symbol="GIGADEV/USDT",
        base="GIGADEV",
        quote="USDT",
        exchange=exchange,
        market_type=market_type,
        bid=bid,
        ask=ask,
        timestamp=datetime(2026, 12, 1, 8, 15, tzinfo=UTC),
        raw_symbol=raw_symbol,
        dex=dex,
    )


def test_snapshot_store_find_market_exact_and_cache_refresh():
    store = SnapshotStore()
    bn = _snapshot(exchange="binance", raw_symbol="GIGADEVUSDT")
    hl = _snapshot(exchange="hyperliquid", raw_symbol="xyz:GIGADEV", dex="xyz")
    store.set_markets([bn, hl])

    assert store.find_market("BINANCE", MarketType.FUTURE, "gigadevusdt") is bn
    assert store.find_market("binance", "future", "GIGADEVUSDT") is bn
    assert store.find_market("hyperliquid", MarketType.FUTURE, "XYZ:GIGADEV", dex="XYZ") is hl
    assert store.find_market("hyperliquid", MarketType.FUTURE, "xyz:GIGADEV", dex="main") is None
    assert store.find_market("hyperliquid", MarketType.FUTURE, "xyz:GIGADEV") is hl
    assert store.find_market("okx", MarketType.FUTURE, "GIGADEV-USDT-SWAP") is None

    # 更新全市场快照后索引自动失效并反映新对象
    bn_new = bn.model_copy(update={"bid": 35.0, "ask": 35.02})
    store.set_all_markets([bn_new, hl])
    assert store.find_market("binance", MarketType.FUTURE, "GIGADEVUSDT") is bn_new


@pytest.mark.asyncio
async def test_binance_preserves_book_timestamp_and_depth_exchange_time():
    adapter = BinanceAdapter()
    book_ms = 1_796_112_900_123
    prem_ms = 1_796_112_905_456
    depth_ms = 1_796_112_910_789

    async def fake_get_json(url: str):
        if url.endswith("/fapi/v1/ticker/bookTicker"):
            return [
                {
                    "symbol": "GIGADEVUSDT",
                    "bidPrice": "34.10",
                    "bidQty": "100",
                    "askPrice": "34.11",
                    "askQty": "120",
                    "time": book_ms,
                },
                {
                    "symbol": "BTCUSDT",
                    "bidPrice": "90000",
                    "bidQty": "1",
                    "askPrice": "90001",
                    "askQty": "1",
                },
            ]
        if url.endswith("/fapi/v1/premiumIndex"):
            return [
                {
                    "symbol": "GIGADEVUSDT",
                    "markPrice": "34.105",
                    "indexPrice": "34.12",
                    "lastFundingRate": "0.0001",
                    "nextFundingTime": 1_796_126_400_000,
                    "time": prem_ms,
                }
            ]
        if url.endswith("/fapi/v1/fundingInfo"):
            return [{"symbol": "GIGADEVUSDT", "fundingIntervalHours": 4}]
        if url.endswith("/fapi/v1/ticker/24hr"):
            return [{"symbol": "GIGADEVUSDT", "quoteVolume": "15000000"}]
        if url.endswith("/fapi/v1/exchangeInfo"):
            return {"symbols": [{"symbol": "GIGADEVUSDT", "contractType": "PERPETUAL", "status": "TRADING"}]}
        if "/fapi/v1/depth" in url:
            return {
                "T": depth_ms,
                "E": depth_ms + 5,
                "bids": [["34.10", "50"]],
                "asks": [["34.11", "60"]],
            }
        if "/api/v3/depth" in url:
            return {"bids": [["34.10", "50"]], "asks": [["34.11", "60"]]}
        raise AssertionError(f"unexpected url: {url}")

    adapter.get_json = fake_get_json  # type: ignore[method-assign]

    rows = await adapter.fetch_future_tickers()
    by_raw = {row.raw_symbol: row for row in rows}
    giga = by_raw["GIGADEVUSDT"]
    btc = by_raw["BTCUSDT"]

    assert giga.book_timestamp == datetime.fromtimestamp(book_ms / 1000, tz=UTC)
    assert giga.quote_time_source == "upstream"
    assert giga.upstream_timestamp == datetime.fromtimestamp(prem_ms / 1000, tz=UTC)
    assert btc.book_timestamp is None
    assert btc.quote_time_source == "received"

    fut_book = await adapter.fetch_order_book("GIGADEV/USDT", MarketType.FUTURE, "GIGADEVUSDT")
    assert fut_book is not None
    assert fut_book.timestamp == datetime.fromtimestamp(depth_ms / 1000, tz=UTC)
    assert fut_book.timestamp_source == "upstream"

    spot_book = await adapter.fetch_order_book("GIGADEV/USDT", MarketType.SPOT, "GIGADEVUSDT")
    assert spot_book is not None
    assert spot_book.timestamp_source == "received"
    await adapter.client.aclose()


@pytest.mark.asyncio
async def test_feishu_send_text_forwards_optional_kind_and_symbol():
    notifier = FeishuNotifier(FeishuConfig(webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/test"))
    mock_resp = type("Resp", (), {"status_code": 200, "is_error": False, "raise_for_status": lambda self: None, "json": lambda self: {"code": 0}})()
    notifier._post = AsyncMock(return_value=mock_resp)  # type: ignore[method-assign]

    recorded: list[dict] = []

    class FakeEventRepo:
        async def record(self, **kwargs):
            recorded.append(kwargs)

    pushed: list[tuple] = []

    class FakeMobilePush:
        def queue_feishu(self, kind, title, body, *, urgent=False):
            pushed.append((kind, title, body, urgent))

    notifier.event_repo = FakeEventRepo()
    notifier.mobile_push = FakeMobilePush()

    await notifier.send_text("【休市错位】GIGADEV\n测试正文", kind="spread", symbol="GIGADEV")
    await notifier.aclose()

    assert len(recorded) == 1
    assert recorded[0]["kind"] == "spread"
    assert recorded[0]["symbol"] == "GIGADEV"
    assert recorded[0]["level"] == "normal"
    assert len(pushed) == 1
    assert pushed[0][0] == "spread"


@pytest.mark.asyncio
async def test_hyperliquid_priority_order_book_falls_back_to_l2_for_xyz_gigadev():
    from time import monotonic
    from app.exchanges.hyperliquid import HyperliquidAdapter
    from app.exchanges.hyperliquid_bbo import HyperliquidBboStream

    assert "xyz:GIGADEV" in HyperliquidAdapter.priority_order_book_markets
    assert "io:ANTH" in HyperliquidAdapter.priority_order_book_markets

    # 构造真实的 HyperliquidBboStream，但令 xyz:GIGADEV 报价静默超时 >120s，验证实际过期判定 + REST l2Book 回退链路
    bbo_stream = HyperliquidBboStream()
    now_mono = monotonic()
    bbo_stream._connected = True
    bbo_stream._last_message_at = now_mono
    bbo_stream._coins.add("xyz:GIGADEV")
    bbo_stream._quotes["xyz:GIGADEV"] = (36.90, 10.0, 36.95, 10.0, 1_796_124_000_000, now_mono - 130.0)
    assert bbo_stream.get_fresh("xyz:GIGADEV") is None

    adapter = HyperliquidAdapter(bbo_stream=bbo_stream)
    book_ms = 1_796_124_300_000
    book_ts = datetime.fromtimestamp(book_ms / 1000, tz=UTC)
    posted_payloads: list[tuple[str, dict]] = []

    async def _fake_post_json(url: str, payload: dict):
        posted_payloads.append((url, payload))
        return {
            "coin": "xyz:GIGADEV",
            "time": book_ms,
            "levels": [
                [{"px": "36.88", "sz": "50.0", "n": 2}],
                [{"px": "36.98", "sz": "40.0", "n": 1}],
            ],
        }

    adapter.post_json = _fake_post_json  # type: ignore[method-assign]
    est_row = _snapshot(
        exchange="hyperliquid",
        raw_symbol="xyz:GIGADEV",
        bid=36.93,
        ask=36.93,
        dex="xyz",
    ).model_copy(update={"is_estimated": True, "estimated_fields": ["bid", "ask"], "quote_kind": "reference"})

    enriched = await adapter._attach_priority_order_books([est_row])
    await adapter.client.aclose()

    assert posted_payloads == [(adapter.info_url, {"type": "l2Book", "coin": "xyz:GIGADEV"})]
    assert len(enriched) == 1
    out = enriched[0]
    assert out.is_estimated is False
    assert out.estimated_fields == []
    assert out.quote_kind == "book"
    assert out.quote_time_source == "upstream"
    assert out.book_timestamp == book_ts
    assert out.bid == pytest.approx(36.88)
    assert out.ask == pytest.approx(36.98)
