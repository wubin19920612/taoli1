import asyncio
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

import app.services.announcements as announcement_service
from app.db.database import connect_database
from app.db.repositories import AnnouncementRepository, SettingsRepository
from app.db.schema import initialize_schema
from app.models.announcement import AnnouncementKind, AnnouncementSettings, ExchangeAnnouncement
from app.services.announcements import (
    AnnouncementMonitor,
    BinanceAnnouncementProvider,
    BitgetAnnouncementProvider,
    BybitAnnouncementProvider,
    GateAnnouncementProvider,
    HyperliquidAnnouncementProvider,
    MultiAnnouncementProvider,
    OKXAnnouncementProvider,
    build_announcement_alert_message,
    build_announcement_event_reminder_message,
    classify_announcement,
    extract_event_schedule,
    extract_event_time,
    extract_listing_stages,
    infer_market_type,
    infer_symbols,
)


BASE_TIME = datetime(2026, 5, 30, 8, 0, tzinfo=UTC)


@pytest.mark.parametrize(("kind", "heading"), [
    (AnnouncementKind.OTHER, "公告"),
    (AnnouncementKind.LISTING, "上币公告"),
    (AnnouncementKind.DELISTING, "下币公告"),
    (AnnouncementKind.LAUNCHPOOL, "Launchpool公告"),
])
def test_announcement_alert_heading_and_localized_title(kind, heading):
    row = announcement(exchange="gate", kind=kind).model_copy(update={"title_zh": "测试公告"})
    message = build_announcement_alert_message(row)
    assert message.splitlines()[0] == f"[GATE] {heading}"
    assert "标题: 测试公告" in message.splitlines()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,alert_exchanges,expected", [
    (True, [], "sent"), (False, [], "muted"), (False, ["okx"], "sent"),
])
async def test_other_announcement_switch_and_persistent_dedup(enabled, alert_exchanges, expected):
    db = await connect_database(":memory:")
    alerts = []
    try:
        await initialize_schema(db)
        repo = AnnouncementRepository(db)
        await repo.create_if_new(announcement(
            announcement_id="baseline", published_at=BASE_TIME - timedelta(minutes=1),
        ).model_copy(update={"alert_status": "muted"}))
        settings = AnnouncementSettings(other_alerts_enabled=enabled, alert_exchanges=alert_exchanges)
        row = announcement(kind=AnnouncementKind.OTHER, title="Maintenance update", category="maintenance")
        monitor = AnnouncementMonitor(repo, alert_sender=alerts.append, now_fn=lambda: BASE_TIME)
        created = await monitor.process([row, row], settings)
        assert [item.alert_status for item in created] == [expected]
        restarted = AnnouncementMonitor(repo, alert_sender=alerts.append, now_fn=lambda: BASE_TIME)
        assert await restarted.process([row], settings.model_copy(update={"other_alerts_enabled": True})) == []
        assert len(alerts) == (1 if expected == "sent" else 0)
    finally:
        await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["bootstrap", "old", "excluded"])
async def test_other_announcements_respect_history_window_and_record_scope(case):
    db = await connect_database(":memory:")
    alerts = []
    try:
        await initialize_schema(db)
        repo = AnnouncementRepository(db)
        await repo.create_if_new(announcement(
            announcement_id="baseline", published_at=BASE_TIME - timedelta(minutes=60),
        ).model_copy(update={"alert_status": "muted"}))
        settings = AnnouncementSettings(other_alerts_enabled=True, alert_max_age_minutes=30,
                                        record_exchanges=[] if case == "excluded" else ["okx"])
        row = announcement(kind=AnnouncementKind.OTHER, published_at=BASE_TIME - timedelta(minutes=45) if case == "old" else BASE_TIME)
        monitor = AnnouncementMonitor(repo, alert_sender=alerts.append, now_fn=lambda: BASE_TIME)
        created = await monitor.process([row], settings, bootstrap=case == "bootstrap")
        assert alerts == []
        assert [item.alert_status for item in created] == ([] if case == "excluded" else ["muted"])
    finally:
        await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_class", [BinanceAnnouncementProvider, OKXAnnouncementProvider, BybitAnnouncementProvider, BitgetAnnouncementProvider])
async def test_unfiltered_public_feeds_collect_other_announcements(provider_class):
    title = "Scheduled system maintenance"
    stamp = int(BASE_TIME.timestamp() * 1000)

    def handler(request):
        if "/help/" in request.url.path:
            return httpx.Response(200, text="")
        if provider_class is BinanceAnnouncementProvider:
            assert "catalogId" not in request.url.params
            payload = {"data": {"catalogs": [{"catalogId": 157, "catalogName": "Maintenance Updates", "articles": [{"code": "other-1", "title": title, "releaseDate": stamp}]}]}}
        elif provider_class is OKXAnnouncementProvider:
            rows = [] if "annType" in request.url.params else [{"title": title, "url": "https://www.okx.com/help/maintenance", "annType": "announcements-others", "pTime": str(stamp)}]
            payload = {"data": [{"details": rows}]}
        elif provider_class is BybitAnnouncementProvider:
            rows = [] if "type" in request.url.params else [{"title": title, "url": "https://announcements.bybit.com/en-US/article/maintenance", "type": {"key": "latest_bybit_news", "title": "Latest Bybit News"}, "publishTime": stamp}]
            payload = {"result": {"list": rows}}
        else:
            rows = [] if "annType" in request.url.params else [{"annId": "other-1", "annTitle": title, "annUrl": "https://www.bitget.com/support/articles/maintenance", "annType": "latest_news", "cTime": str(stamp)}]
            payload = {"data": rows}
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rows = await provider_class(client=client, now_fn=lambda: BASE_TIME).fetch_headlines()
    assert len(rows) == 1
    assert rows[0].kind == AnnouncementKind.OTHER
    assert rows[0].title == title
    assert rows[0].published_at == BASE_TIME


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_class", [OKXAnnouncementProvider, BybitAnnouncementProvider, BitgetAnnouncementProvider])
async def test_general_feed_failure_does_not_discard_listing_feed(provider_class):
    stamp = int(BASE_TIME.timestamp() * 1000)

    def handler(request):
        if "/help/" in request.url.path:
            return httpx.Response(200, text="")
        if not (request.url.params.get("type") or request.url.params.get("annType")):
            return httpx.Response(503)
        if provider_class is OKXAnnouncementProvider:
            payload = {"data": [{"details": [{"title": "New listing: TEST", "url": "https://www.okx.com/help/test", "pTime": str(stamp)}]}]}
        elif provider_class is BybitAnnouncementProvider:
            payload = {"result": {"list": [{"title": "New listing: TEST", "url": "https://announcements.bybit.com/en-US/article/test", "publishTime": stamp}]}}
        else:
            payload = {"data": [{"annId": "test", "annTitle": "New listing: TEST", "annUrl": "https://www.bitget.com/support/articles/test", "cTime": str(stamp)}]}
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rows = await provider_class(client=client, now_fn=lambda: BASE_TIME).fetch_headlines()
    assert any(row.kind == AnnouncementKind.LISTING for row in rows)


@pytest.mark.parametrize("error_type", [httpx.ConnectTimeout, ValueError])
async def test_additional_json_failure_warns_without_traceback_and_returns_empty(
    monkeypatch, caplog, error_type,
):
    url = "https://source.test/general"
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
        provider = BybitAnnouncementProvider(client=client)
        get_json = AsyncMock(side_effect=error_type("offline fixture"))
        monkeypatch.setattr(provider, "_get_json", get_json)
        caplog.set_level(logging.WARNING, logger=announcement_service.__name__)

        assert await provider._get_additional_json(url) == {}

    get_json.assert_awaited_once_with(url)
    records = [record for record in caplog.records if record.name == announcement_service.__name__]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert records[0].exc_info is None
    assert records[0].exc_text is None
    assert url in records[0].getMessage()
    assert error_type.__name__ in records[0].getMessage()
    assert "Traceback" not in caplog.text


@pytest.mark.parametrize("method", ["fetch", "batches", "headlines"])
@pytest.mark.parametrize("stage", ["fetch", "localize"])
async def test_multi_provider_failure_warns_and_preserves_successful_results(caplog, method, stage):
    good_rows = [announcement()]

    class StubProvider:
        def __init__(self, exchange):
            self.exchange = exchange

        async def fetch(self):
            if self.exchange == "gate" and stage == "fetch":
                raise httpx.ConnectTimeout("offline fixture")
            return good_rows

        async def fetch_headlines(self):
            return await self.fetch()

        async def localize(self, rows):
            if self.exchange == "gate" and stage == "localize":
                raise httpx.ConnectTimeout("offline fixture")
            return rows

    caplog.set_level(logging.WARNING, logger=announcement_service.__name__)
    for providers, expected in (
        ([StubProvider("gate")], []),
        ([StubProvider("gate"), StubProvider("okx")], good_rows),
    ):
        caplog.clear()
        provider = MultiAnnouncementProvider(providers)
        if method == "fetch":
            rows = await provider.fetch({"gate", "okx"})
        else:
            batches = [batch async for batch in provider.fetch_batches(
                {"gate", "okx"}, headlines_only=method == "headlines",
            )]
            assert batches == ([good_rows] if expected else [])
            rows = [row for batch in batches for row in batch]
        assert rows == expected
        records = [record for record in caplog.records if record.name == announcement_service.__name__]
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        assert records[0].exc_info is None
        assert records[0].exc_text is None
        assert "gate" in records[0].getMessage()
        assert "ConnectTimeout" in records[0].getMessage()
        assert "Traceback" not in caplog.text


def test_latest_html_sources_keep_other_announcements():
    row = {"id": "maintenance", "title": "Scheduled system maintenance", "url": "/help/maintenance", "pTime": str(int(BASE_TIME.timestamp() * 1000))}
    html = '<script id="__NEXT_DATA__" type="application/json">' + json.dumps({"props": {"pageProps": {"articles": [row]}}}) + '</script>'
    assert OKXAnnouncementProvider()._parse_latest_page(html, "announcements-latest")[0].kind == AnnouncementKind.OTHER
    row.update({"url": "/announcements/article/maintenance", "release_timestamp": int(BASE_TIME.timestamp())})
    html = '<script id="__NEXT_DATA__" type="application/json">' + json.dumps({"props": {"pageProps": {"listData": {"list": [row]}}}}) + '</script>'
    assert GateAnnouncementProvider()._parse_page(html, "")[0].kind == AnnouncementKind.OTHER
    assert GateAnnouncementProvider()._parse_page(html, "newspotlistings") == []


@pytest.mark.asyncio
async def test_fast_fetch_skips_binance_article_details() -> None:
    provider = BinanceAnnouncementProvider(now_fn=lambda: BASE_TIME)
    detail_calls = 0

    async def get_json(_: str) -> dict:
        return {"data": {"catalogs": [{"articles": [{
            "code": "fast-listing", "title": "Binance Will List TEST (TEST)",
            "releaseDate": int(BASE_TIME.timestamp() * 1000),
        }]}]}}

    async def fetch_detail(_: str) -> str | None:
        nonlocal detail_calls
        detail_calls += 1
        return None

    provider._get_json = get_json
    provider._fetch_article_text = fetch_detail
    try:
        headlines = await provider.fetch_headlines()
        assert headlines
        assert all(item.announcement_id == "fast-listing" for item in headlines)
        assert detail_calls == 0
    finally:
        await provider.aclose()


@pytest.mark.asyncio
async def test_fast_provider_batch_is_available_before_slow_exchange_finishes() -> None:
    slow_started = asyncio.Event()
    release_slow = asyncio.Event()

    class StubProvider:
        def __init__(self, exchange: str) -> None:
            self.exchange = exchange

        async def fetch_headlines(self) -> list[ExchangeAnnouncement]:
            if self.exchange == "gate":
                slow_started.set()
                await release_slow.wait()
            return [announcement(exchange=self.exchange)]

        async def fetch(self) -> list[ExchangeAnnouncement]:
            return await self.fetch_headlines()

    provider = MultiAnnouncementProvider([StubProvider("gate"), StubProvider("okx")])
    batches = provider.fetch_batches({"gate", "okx"}, headlines_only=True)
    try:
        first = await asyncio.wait_for(anext(batches), timeout=1)
        assert await asyncio.wait_for(slow_started.wait(), timeout=1)
        assert [item.exchange for item in first] == ["okx"]
    finally:
        await batches.aclose()


def announcement(
    *,
    exchange: str = "okx",
    announcement_id: str = "ann-1",
    kind: AnnouncementKind = AnnouncementKind.LISTING,
    title: str = "OKX to list TEST for spot trading",
    url: str = "https://www.okx.com/help/test",
    source: str = "test-source",
    category: str = "announcements-new-listings",
    published_at: datetime = BASE_TIME,
) -> ExchangeAnnouncement:
    return ExchangeAnnouncement(
        exchange=exchange,
        announcement_id=announcement_id,
        kind=kind,
        title=title,
        url=url,
        source=source,
        category=category,
        symbols=["TEST"],
        market_type="spot",
        event_time=BASE_TIME.replace(hour=9),
        summary="listing: symbols=TEST; market=spot; event_time=2026-05-30T09:00:00+00:00",
        published_at=published_at,
        fetched_at=BASE_TIME,
        event_reminder_status="pending",
    )


def test_classify_announcement_uses_category_and_title_fallbacks() -> None:
    assert (
        classify_announcement("Gate Launchpool Project #363", "newspotlistings")
        == AnnouncementKind.LAUNCHPOOL
    )
    assert (
        classify_announcement("PoolX will launch a new mining pool", "latest_news")
        == AnnouncementKind.LAUNCHPOOL
    )
    assert (
        classify_announcement("New project on LaunchHub", "activities")
        == AnnouncementKind.LAUNCHPOOL
    )
    assert classify_announcement("Something ordinary", "announcements-new-listings") == AnnouncementKind.LISTING
    assert classify_announcement("Delisting of DOGUSDT Perpetual Contract") == AnnouncementKind.DELISTING
    assert classify_announcement("Bitget Spot Cross Margin adds GENIUS/USDT") == AnnouncementKind.LISTING
    assert classify_announcement("Initial Listing: Gate to List QAIT (QAIT) for Spot", "newspotlistings") == AnnouncementKind.LISTING
    assert classify_announcement("Binance Futures Will Launch QNTXUSDT USDⓈ-Margined Perpetual Contract") == AnnouncementKind.LISTING
    assert classify_announcement("DIA、GEN、DNA 新增交易支持公告", "korea") == AnnouncementKind.LISTING
    assert classify_announcement("STABLE、OUSD、FDUSD 新交易支持公告", "korea") == AnnouncementKind.LISTING
    assert classify_announcement("[新增市场] 新增 Neo Soul(DNA) 韩元市场", "korea") == AnnouncementKind.LISTING
    assert classify_announcement("Notice of New Trading Support for Rocket Pool (RPL)", "korea") == AnnouncementKind.LISTING
    assert classify_announcement("Market Support for DIA (KRW, BTC, USDT Market)", "korea") == AnnouncementKind.LISTING
    assert classify_announcement("Notice of Market Support for DIA (KRW)", "korea") == AnnouncementKind.LISTING
    assert classify_announcement("New Trading Support for XYZ (Fee Event Will End Tomorrow)", "korea") == AnnouncementKind.LISTING
    assert classify_announcement("Notice of termination of trading support for AHT (1/18 15:00)", "korea") == AnnouncementKind.DELISTING
    assert classify_announcement("Notice of Termination of Civic (CVC) Trading Support (1/18 15:00)", "korea") == AnnouncementKind.DELISTING
    assert classify_announcement("Trading support for Aha Token (AHT) and Civic (CVC) has ended.", "korea") == AnnouncementKind.DELISTING
    assert classify_announcement("WAVES, MAPO trading support to end", "korea") == AnnouncementKind.DELISTING
    assert classify_announcement("REI trading support termination", "korea") == AnnouncementKind.DELISTING
    assert classify_announcement("Notice of Termination of Market Support for XYZ", "korea") == AnnouncementKind.DELISTING
    assert classify_announcement("Notice of Discontinuation of Market Support for XYZ", "korea") == AnnouncementKind.DELISTING
    assert classify_announcement("Notice of End of Market Support for XYZ", "korea") == AnnouncementKind.DELISTING
    assert classify_announcement("关于更新交易支持规则的公告", "korea") == AnnouncementKind.OTHER
    assert classify_announcement("关于重新交易支持 ETH 的通知", "korea") == AnnouncementKind.OTHER
    assert classify_announcement("Notice of Resumption of Market Support for XYZ", "korea") == AnnouncementKind.OTHER
    assert classify_announcement("Notice of Postponement of Market Support for XYZ", "korea") == AnnouncementKind.OTHER
    assert classify_announcement("[Event] Market Support for XYZ Airdrop", "korea") == AnnouncementKind.OTHER
    assert classify_announcement("Trading Support for XYZ (Temporary Suspension Has Ended)", "korea") == AnnouncementKind.OTHER
    assert classify_announcement("Termination of Caution Designation and Resumption of Trading Support", "korea") == AnnouncementKind.OTHER
    assert classify_announcement("Notice of Temporary Suspension of Deposits, Withdrawals, and Trading Support Due to ClearPool (CPOOL) Rebranding and Token Swap", "korea") == AnnouncementKind.OTHER
    assert classify_announcement("Notice of Temporary Suspension of Market Support for XYZ", "korea") == AnnouncementKind.OTHER
    assert classify_announcement("Bitget CFD copy trading supports Standard+ account mode") == AnnouncementKind.OTHER
    assert classify_announcement("Proof of reserves updated") == AnnouncementKind.OTHER


def test_announcement_metadata_parsers_extract_symbols_market_and_time() -> None:
    title = "Binance Futures Will Launch QNTXUSDT USDⓈ-Margined Perpetual Contract on 2026-05-30 12:00 (UTC)"

    assert infer_symbols(title) == ["QNTXUSDT"]
    assert infer_market_type(title) == "futures"
    assert infer_symbols("Binance Alpha Will Remove DIGI, K, SKI") == ["DIGI", "K", "SKI"]
    assert infer_symbols("Pre-IPO Trading for QNTXUSDT Perpetual Futures (USDT-M)") == ["QNTXUSDT"]
    assert infer_symbols("Pre-Market Trading for QNTXUSDT Perpetual Futures (QNTX)") == ["QNTXUSDT"]
    assert infer_symbols("Gate to List Ondo U.S. Dollar Yield (USDY) for Spot Trading") == ["USDY"]
    assert infer_symbols("Bitget to list Bluwhale AI (BLUAI) in the AI zone") == ["BLUAI"]
    assert infer_symbols("Binance will open trading for XLM/U and XLM/USD1 trading pairs") == ["XLM/U", "XLM/USD1"]
    assert infer_symbols("Binance Futures Will List USDⓈ-M & COIN-M Quarterly 1225 Delivery Contracts") == []
    assert infer_symbols("TradFi stock listing: SPCX CFD is now live on Bybit TradFi!") == ["SPCX"]
    assert infer_market_type("Bitget Spot Cross Margin adds GENIUS/USDT") == "spot margin"
    assert infer_market_type("Gate to List Irys (IRYS) for Spot and Convert Trading", "newfutureslistings") == "spot/convert"
    assert infer_market_type("Binance Will List Re (RE) with Seed Tag Applied") == "spot"
    assert infer_market_type("Initial Listing: Gate Stocks Launches Pre-Market Trading for QNTXUSDT Perpetual Futures (USDT-M)") == "futures/pre-market"
    assert infer_symbols("欧易关于 IRYSUSDT X-合约（X-Perp）正式上线的公告") == ["IRYSUSDT"]
    assert infer_symbols("欧易关于 AMAT、DELL、VRT 股票永续合约正式上线的公告") == ["AMAT", "DELL", "VRT"]
    assert infer_market_type("欧易关于 IRYSUSDT X-合约（X-Perp）正式上线的公告") == "futures"
    assert infer_market_type("欧易关于 AMAT、DELL、VRT 股票永续合约正式上线的公告") == "futures/stock perpetual"
    assert extract_event_time(title) == datetime(2026, 5, 30, 12, 0, tzinfo=UTC)
    assert extract_event_time("Trading starts on May 30, 2026 at 12:05 UTC") == datetime(2026, 5, 30, 12, 5, tzinfo=UTC)
    assert extract_event_time("Spot trading for RE/USDⓈ will start at Jun 18, 2026 15:00 UTC") == datetime(2026, 6, 18, 15, 0, tzinfo=UTC)
    assert extract_event_time("The contracts will be enabled from 09:00 UTC on June 18, 2026.") == datetime(2026, 6, 18, 9, 0, tzinfo=UTC)
    assert extract_event_time("交易将于 2026 年 5 月 29 日 15:00 (UTC+8) 正式上线") == datetime(2026, 5, 29, 7, 0, tzinfo=UTC)
    assert extract_event_time("The subscription period is from 2026-05-11 00:00 UTC to 2026-05-14 00:00 UTC.") is None


def test_event_schedule_parser_extracts_per_symbol_times() -> None:
    english = (
        "SMH/USDT perpetual futures trading will open at 09:00 UTC on June 18, 2026. "
        "EWZ/USDT perpetual futures trading will open at 09:15 UTC on June 18, 2026. "
        "RIVN/USDT perpetual futures trading will open at 09:30 UTC on June 18, 2026."
    )
    chinese = (
        "SMH/USDT 合约交易开盘时间：2026 年 6 月 18 日 17:00 (UTC+8)。"
        "EWZ/USDT 合约交易开盘时间：2026 年 6 月 18 日 17:15 (UTC+8)。"
    )

    english_schedule = extract_event_schedule(english, ["SMH", "EWZ", "RIVN"])
    chinese_schedule = extract_event_schedule(chinese, ["SMH", "EWZ"])

    assert [(item.symbol, item.event_time) for item in english_schedule] == [
        ("SMH", datetime(2026, 6, 18, 9, 0, tzinfo=UTC)),
        ("EWZ", datetime(2026, 6, 18, 9, 15, tzinfo=UTC)),
        ("RIVN", datetime(2026, 6, 18, 9, 30, tzinfo=UTC)),
    ]
    assert [(item.symbol, item.event_time) for item in chinese_schedule] == [
        ("SMH", datetime(2026, 6, 18, 9, 0, tzinfo=UTC)),
        ("EWZ", datetime(2026, 6, 18, 9, 15, tzinfo=UTC)),
    ]


def _legacy_extract_event_schedule(text: str, symbols: list[str]):
    """Keep the original unfiltered regex loop as an equivalence reference."""
    normalized = announcement_service._clean_text(re.sub(r"\s+", " ", text))
    if not normalized or not symbols:
        return []

    schedule_by_symbol = {}
    symbol_order = {
        announcement_service._normalize_symbol(symbol): index
        for index, symbol in enumerate(symbols)
    }
    for symbol in symbols:
        schedule_symbol = announcement_service._normalize_symbol(symbol)
        if not schedule_symbol:
            continue
        specific_aliases, plain_aliases = announcement_service._schedule_alias_groups(schedule_symbol)
        for aliases in (specific_aliases, plain_aliases):
            found = False
            for alias in aliases:
                pattern = re.compile(rf"(?<![A-Z0-9]){re.escape(alias)}(?![A-Z0-9])", re.IGNORECASE)
                for match in pattern.finditer(normalized):
                    window = normalized[match.start() : min(len(normalized), match.start() + 240)]
                    if not announcement_service._schedule_context_has_time_cue(window):
                        continue
                    candidates = announcement_service._datetime_candidates(window)
                    if not candidates:
                        continue
                    alias_end = match.end() - match.start()
                    after_alias = [candidate for candidate in candidates if candidate[0] >= alias_end - 2]
                    _, _, event_time, _ = min(after_alias or candidates, key=lambda item: (abs(item[0] - alias_end), item[0]))
                    schedule_by_symbol[schedule_symbol] = announcement_service.AnnouncementEventScheduleItem(
                        symbol=schedule_symbol,
                        event_time=event_time,
                    )
                    found = True
                    break
                if found:
                    break
            if found:
                break

    return sorted(
        schedule_by_symbol.values(),
        key=lambda item: (symbol_order.get(item.symbol, len(symbol_order)), item.event_time),
    )


@pytest.mark.parametrize(("text", "symbols", "expected_symbols"), [
    pytest.param(
        "SMH/USDT perpetual futures trading will open at 09:00 UTC on June 18, 2026. "
        "EWZ/USDT perpetual futures trading will open at 09:15 UTC on June 18, 2026. "
        "RIVN/USDT perpetual futures trading will open at 09:30 UTC on June 18, 2026.",
        ["SMH", "EWZ", "RIVN"], ["SMH", "EWZ", "RIVN"], id="existing-english",
    ),
    pytest.param(
        "SMH/USDT 合约交易开盘时间：2026 年 6 月 18 日 17:00 (UTC+8)。"
        "EWZ/USDT 合约交易开盘时间：2026 年 6 月 18 日 17:15 (UTC+8)。",
        ["SMH", "EWZ"], ["SMH", "EWZ"], id="existing-chinese",
    ),
    pytest.param("btc/usdt trading will open at 2026-06-18 09:00 UTC.", ["BTC"], ["BTC"], id="lowercase"),
    pytest.param("Btc Usdt trading will open at 2026-06-18 09:00 UTC.", ["btc"], ["BTC"], id="mixed-case-space"),
    pytest.param("XBTCUSDT trading will open at 2026-06-18 09:00 UTC.", ["BTC"], [], id="letter-prefix"),
    pytest.param("BTCUSDT2 trading will open at 2026-06-18 09:00 UTC.", ["BTC"], [], id="digit-suffix"),
    pytest.param("2BTC trading will open at 2026-06-18 09:00 UTC.", ["BTC"], [], id="digit-prefix"),
    pytest.param("BTCX trading will open at 2026-06-18 09:00 UTC.", ["BTC"], [], id="letter-suffix"),
    pytest.param("BTC/USDⓈ trading will open at 2026-06-18 09:00 UTC.", ["BTC"], ["BTC"], id="usd-circled-s"),
    pytest.param("BTC USD1 trading will open at 2026-06-18 09:00 UTC.", ["BTC"], ["BTC"], id="usd1-space"),
    pytest.param("BTCUSD1 trading will open at 2026-06-18 09:00 UTC.", ["BTC"], ["BTC"], id="usd1-joined"),
    pytest.param("BTC/USDC trading will open at 2026-06-18 09:00 UTC.", ["BTC"], ["BTC"], id="usdc-slash"),
    pytest.param("BTC USD trading will open at 2026-06-18 09:00 UTC.", ["BTC"], ["BTC"], id="usd-space"),
    pytest.param(
        "BTC/USDT has no date. BTC/USDT trading will open at 2026-06-18 09:00 UTC. "
        "BTC/USDT trading will open at 2026-06-19 10:00 UTC.",
        ["BTC", "BTC"], ["BTC"], id="repeated-symbol-and-occurrences",
    ),
    pytest.param(
        "【ＢＴＣ】；BTC/USDT　合约交易开盘时间：2026 年 6 月 18 日 17:00（UTC+8）。",
        ["BTC"], ["BTC"], id="fullwidth-and-chinese-punctuation",
    ),
    pytest.param("ＢＴＣ/ＵＳＤＴ trading will open at 2026-06-18 09:00 UTC.", ["BTC"], [], id="fullwidth-alias-unmatched"),
    pytest.param("ſOL/UſDT trading will open at 2026-06-18 09:00 UTC.", ["SOL"], ["SOL"], id="long-s"),
    pytest.param("KAS/USDT trading will open at 2026-06-18 09:00 UTC.", ["KAS"], ["KAS"], id="kelvin-sign"),
    pytest.param("İOST/USDT trading will open at 2026-06-18 09:00 UTC.", ["IOST"], ["IOST"], id="dotted-i"),
    pytest.param("ıOST/USDT trading will open at 2026-06-18 09:00 UTC.", ["IOST"], ["IOST"], id="dotless-i"),
    pytest.param("BTC trading will open at 2026-06-18 09:00 UTC.", ["BTC"], ["BTC"], id="plain-alias"),
    pytest.param("A/USDT trading will open at 2026-06-18 09:00 UTC.", ["A"], ["A"], id="single-character-pair"),
    pytest.param("A trading will open at 2026-06-18 09:00 UTC.", ["A"], [], id="single-character-no-plain"),
    pytest.param(
        "BTC/USDT trading will open at 2026-06-18 09:00 UTC. "
        "ETH/USDT trading will open at 2026-06-18 10:00 UTC.",
        ["ETH/USD", "BTC/USDT"], ["ETH/USD", "BTC/USDT"], id="pair-symbols-and-input-order",
    ),
    pytest.param("BTC/USDⓈ trading will open at 2026-06-18 09:00 UTC.", ["BTC/USDⓈ"], ["BTC/USDⓈ"], id="non-ascii-symbol"),
    pytest.param("BTC/USDT&#32;trading\nwill\topen at 2026-06-18 09:00 UTC.", ["BTC"], ["BTC"], id="html-and-whitespace"),
    pytest.param("BTC/USDT published at 2026-06-18 09:00 UTC.", ["BTC"], [], id="no-trading-cue"),
    pytest.param("BTC/USDT trading will open soon.", ["BTC"], [], id="no-time"),
    pytest.param("", ["BTC"], [], id="empty-text"),
    pytest.param("BTC/USDT trading will open at 2026-06-18 09:00 UTC.", [], [], id="empty-symbols"),
    pytest.param("BTC/USDT trading will open at 2026-06-18 09:00 UTC.", [" "], [], id="blank-symbol"),
])
def test_event_schedule_prefilter_matches_legacy(text, symbols, expected_symbols) -> None:
    expected = _legacy_extract_event_schedule(text, symbols)
    assert [item.symbol for item in expected] == expected_symbols
    assert extract_event_schedule(text, symbols) == expected


def test_alias_pattern_cache_is_bounded() -> None:
    assert announcement_service._alias_pattern.cache_info().maxsize == 1024


def test_event_schedule_prefilters_non_ascii_aliases_by_ascii_runs(monkeypatch) -> None:
    pattern = announcement_service._alias_pattern
    calls = []

    def pattern_spy(alias):
        calls.append(alias)
        return pattern(alias)

    monkeypatch.setattr(announcement_service, "_alias_pattern", pattern_spy)
    assert extract_event_schedule(
        "BTC/USDT trading will open at 2026-06-18 09:00 UTC.", ["ABSENT"],
    ) == []
    assert calls == []
    assert extract_event_schedule(
        "ABSENT/USDⓈ trading will open at 2026-06-18 09:00 UTC.", ["ABSENT"],
    ) == _legacy_extract_event_schedule(
        "ABSENT/USDⓈ trading will open at 2026-06-18 09:00 UTC.", ["ABSENT"],
    )
    assert calls  # present ASCII runs still reach the regex


def test_event_schedule_prefilter_skips_absent_ascii_aliases(monkeypatch) -> None:
    symbols = [f"TOKEN{index:02}" for index in range(49)] + ["BTC"]
    pattern = announcement_service._alias_pattern
    calls = []

    def pattern_spy(alias):
        calls.append(alias)
        return pattern(alias)

    pattern.cache_clear()
    monkeypatch.setattr(announcement_service, "_alias_pattern", pattern_spy)
    try:
        rows = extract_event_schedule(
            "BTC/USDT trading will open at 2026-06-18 09:00 UTC.", symbols,
        )
        assert [row.symbol for row in rows] == ["BTC"]
        assert [alias for alias in calls if alias.isascii()] == ["BTC/USDT"]
        assert [alias for alias in calls if not alias.isascii()] == []
    finally:
        pattern.cache_clear()


def test_event_schedule_prefilter_limits_compiles_after_non_ascii_warmup(monkeypatch) -> None:
    symbols = [f"TOKEN{index:02}" for index in range(49)] + ["BTC"]
    pattern = announcement_service._alias_pattern
    compile_pattern = re.compile
    calls = []

    def compile_spy(expression, flags=0):
        calls.append((expression, flags))
        return compile_pattern(expression, flags)

    pattern.cache_clear()
    try:
        # Warm only non-ASCII aliases; all ASCII aliases remain cold so this
        # still detects a missing prefilter.
        for symbol in symbols:
            specific, plain = announcement_service._schedule_alias_groups(symbol)
            for alias in specific + plain:
                if not alias.isascii():
                    pattern(alias)
        monkeypatch.setattr(re, "compile", compile_spy)
        rows = extract_event_schedule(
            "BTC/USDT trading will open at 2026-06-18 09:00 UTC.", symbols,
        )
        specific, plain = announcement_service._schedule_alias_groups("BTC")
        assert [row.symbol for row in rows] == ["BTC"]
        assert len(calls) <= len(specific) + len(plain)
        assert calls == [(r"(?<![A-Z0-9])BTC/USDT(?![A-Z0-9])", re.IGNORECASE)]
    finally:
        pattern.cache_clear()


def test_listing_pre_open_range_respects_source_timezone() -> None:
    utc = extract_listing_stages(
        "PONS pre-open will start at 2026-09-15 13:30 UTC to 14:30 UTC. "
        "Spot trading will open at 2026-09-15 14:30 UTC.",
        "PONS", "spot",
    )
    local = extract_listing_stages(
        "PONS pre-open will start at 2026-09-15 21:30 to 22:30 (UTC+8). "
        "PONS 现货交易开盘时间：2026年09月15日 22:30 (UTC+8)",
        "PONS", "spot",
    )
    for schedule in (utc, local):
        assert schedule[0].event_time == datetime(2026, 9, 15, 13, 30, tzinfo=UTC)
        assert schedule[0].note == "提前挂单（至 2026-09-15 22:30 UTC+8）"
        assert schedule[1].note == "现货交易开盘"
        assert schedule[1].event_time == datetime(2026, 9, 15, 14, 30, tzinfo=UTC)


def test_okx_spot_notice_reports_each_stage_and_reminds_on_trading_open() -> None:
    provider = OKXAnnouncementProvider(client=None, now_fn=lambda: datetime(2026, 9, 15, 8, 0, tzinfo=UTC))
    url = "https://www.okx.com/zh-hans/help/okx-to-list-pons-usdt-pons-family-for-spot-trading"
    content = (
        "上线时间 1. PONS 开放 充币 时间：2026年09月15日 16:00 (UTC+8) "
        "2. PONS /USDT 提前挂单 时间段：2026 年 09 月 15 日 21:30 至 22:30 (UTC+8) "
        "3. PONS /USDT 现货交易开盘时间：2026年09月15日 22:30 (UTC+8) "
        "4. PONS 开放 提币 时间：2026年09月16日 00:30 (UTC+8)"
    )
    payload = {"data": [{"details": [{
        "title": "欧易关于上线 PONS/USDT (Pons Family) 现货交易的公告",
        "url": url, "pTime": "1789459209000", "annType": "announcements-new-listings",
        "onlineTime": "2026-09-15T08:00:00Z",
    }]}]}
    rows = provider._parse_payload(payload, "announcements-new-listings", content_by_key={url: content})
    assert len(rows) == 1
    row = rows[0]
    assert row.event_time == datetime(2026, 9, 15, 14, 30, tzinfo=UTC)
    assert [(item.note, item.event_time) for item in row.event_schedule] == [
        ("充币开放", datetime(2026, 9, 15, 8, 0, tzinfo=UTC)),
        ("提前挂单（至 2026-09-15 22:30 UTC+8）", datetime(2026, 9, 15, 13, 30, tzinfo=UTC)),
        ("现货交易开盘", datetime(2026, 9, 15, 14, 30, tzinfo=UTC)),
        ("提币开放", datetime(2026, 9, 15, 16, 30, tzinfo=UTC)),
    ]
    assert row.event_reminder_status == "pending"
    for message in (
        build_announcement_alert_message(row),
        build_announcement_event_reminder_message(
            row, minutes_before=30, now=datetime(2026, 9, 15, 14, 0, tzinfo=UTC)
        ),
    ):
        assert "现货交易开盘: 2026-09-15 22:30:00 UTC+8" in message
        assert "- PONS/USDT 充币开放: 2026-09-15 16:00:00 UTC+8" in message
        assert "- PONS/USDT 提前挂单: 2026-09-15 21:30:00 UTC+8 至 2026-09-15 22:30 UTC+8" in message
        assert "- PONS/USDT 现货交易开盘: 2026-09-15 22:30:00 UTC+8" in message
        assert "- PONS/USDT 提币开放: 2026-09-16 00:30:00 UTC+8" in message


def test_okx_spot_deposit_only_does_not_schedule_trading_reminder() -> None:
    provider = OKXAnnouncementProvider(client=None, now_fn=lambda: datetime(2026, 9, 15, 7, 0, tzinfo=UTC))
    url = "https://www.okx.com/help/okx-to-list-pons-usdt"
    rows = provider._parse_payload(
        {"data": [{"details": [{"title": "OKX to list PONS/USDT for spot trading", "url": url,
                              "onlineTime": "2026-09-15T08:00:00Z"}]}]},
        "announcements-new-listings",
        content_by_key={url: "PONS 开放充币时间：2026年09月15日 16:00 (UTC+8)"},
    )
    assert len(rows) == 1
    assert rows[0].event_time is None
    assert rows[0].event_reminder_status == "not_applicable"


def test_okx_english_article_uses_spot_open_instead_of_deposits() -> None:
    provider = OKXAnnouncementProvider(client=None, now_fn=lambda: datetime(2026, 9, 15, 9, 0, tzinfo=UTC))
    url = "https://www.okx.com/help/okx-to-list-pons-usdt-pons-family-for-spot-trading"
    article = (
        "Listing timeline PONS deposits will open at Sep 15, 2026 08:00 UTC . "
        "PONS /USDT pre-open will take place from from 13:30 to 14:30 UTC on Sep 15, 2026 . "
        "PONS /USDT spot trading will open at Sep 15, 2026 14:30 UTC . "
        "PONS withdrawals will open at Sep 15, 2026 16:30 UTC ."
    )
    rows = provider._parse_payload(
        {"data": [{"details": [{"title": "OKX to list PONS/USDT (Pons Family) for spot trading",
                              "url": url, "annType": "announcements-new-listings"}]}]},
        "announcements-new-listings", content_by_key={url: article},
    )
    assert len(rows) == 1
    assert rows[0].event_time == datetime(2026, 9, 15, 14, 30, tzinfo=UTC)
    assert [(item.note, item.event_time) for item in rows[0].event_schedule] == [
        ("充币开放", datetime(2026, 9, 15, 8, 0, tzinfo=UTC)),
        ("提前挂单（至 2026-09-15 22:30 UTC+8）", datetime(2026, 9, 15, 13, 30, tzinfo=UTC)),
        ("现货交易开盘", datetime(2026, 9, 15, 14, 30, tzinfo=UTC)),
        ("提币开放", datetime(2026, 9, 15, 16, 30, tzinfo=UTC)),
    ]
    assert "现货交易开盘: 2026-09-15 22:30:00 UTC+8" in build_announcement_alert_message(rows[0])


@pytest.mark.asyncio
async def test_okx_fetches_spot_article_even_if_api_contains_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = OKXAnnouncementProvider(client=None)
    url = "https://www.okx.com/help/okx-to-list-pons-usdt"
    payload = {"data": [{"details": [{
        "title": "OKX to list PONS/USDT for spot trading", "url": url,
        "onlineTime": "2026-09-15T08:00:00Z",
    }]}]}

    async def article_text(article_url: str) -> str:
        assert article_url == url
        return "PONS/USDT 现货交易开盘时间：2026年09月15日 22:30 (UTC+8)"

    monkeypatch.setattr(provider, "_fetch_article_text", article_text)
    content = await provider._fetch_detail_content_for_payload(payload, "announcements-new-listings")
    assert content == {url: await article_text(url)}
    assert provider._parse_payload(payload, "announcements-new-listings", content_by_key=content)[0].event_time == (
        datetime(2026, 9, 15, 14, 30, tzinfo=UTC)
    )


def test_announcement_alert_message_is_readable() -> None:
    message = build_announcement_alert_message(
        announcement(
            exchange="bybit",
            title="Delisting of DOGUSDT Perpetual Contract",
            kind=AnnouncementKind.DELISTING,
            category="delistings",
            url="https://announcements.bybit.com/en-US/article/test/",
        )
    )

    assert message == "\n".join(
        [
            "[BYBIT] 下币公告",
            "公告时间: 2026-05-30 16:00:00 UTC+8",
            "币种: TEST",
            "市场: 现货",
            "事件时间: 2026-05-30 17:00:00 UTC+8",
            "标题: Delisting of DOGUSDT Perpetual Contract",
            "分类: delistings",
            "链接: https://announcements.bybit.com/en-US/article/test/",
        ]
    )


def test_announcement_event_reminder_message_is_readable() -> None:
    message = build_announcement_event_reminder_message(
        announcement(),
        minutes_before=60,
        now=BASE_TIME,
    )

    assert message == "\n".join(
        [
            "[OKX] 上币快到时间提醒",
            "提醒窗口: 提前 60 分钟",
            "事件时间: 2026-05-30 17:00:00 UTC+8",
            "剩余: 约 60 分钟",
            "币种: TEST",
            "市场: 现货",
            "标题: OKX to list TEST for spot trading",
            "链接: https://www.okx.com/help/test",
        ]
    )


def test_launchpool_alert_message_uses_launchpool_label() -> None:
    message = build_announcement_alert_message(
        announcement(
            exchange="gate",
            title="Gate Launchpool Project #363",
            kind=AnnouncementKind.LAUNCHPOOL,
            category="newspotlistings",
            url="https://www.gate.com/announcements/article/51430",
        )
    )

    assert "[GATE] Launchpool公告" in message
    assert "标题: Gate Launchpool Project #363" in message


@pytest.mark.asyncio
async def test_repository_deduplicates_and_filters_announcements() -> None:
    db = await connect_database(":memory:")
    try:
        await initialize_schema(db)
        repo = AnnouncementRepository(db)
        first = announcement()

        inserted = await repo.create_if_new(first)
        duplicate = await repo.create_if_new(first.model_copy(update={"id": "different"}))

        assert inserted == first
        assert duplicate is None
        rows = await repo.list(exchange="OKX", kind=AnnouncementKind.LISTING, limit=10)
        assert rows == [first]
        assert rows[0].symbols == ["TEST"]
        assert rows[0].market_type == "spot"
        assert rows[0].event_time == BASE_TIME.replace(hour=9)

        await repo.update_alert_status(first.id, "sent")
        rows = await repo.list(limit=10)
        assert rows[0].alert_status == "sent"
        assert await repo.has_any() is True
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_repository_enriches_existing_announcement_metadata() -> None:
    db = await connect_database(":memory:")
    try:
        await initialize_schema(db)
        repo = AnnouncementRepository(db)
        stale = announcement().model_copy(
            update={
                "event_time": None,
                "summary": "listing: symbols=TEST; market=spot",
                "event_reminder_status": "not_applicable",
            }
        )
        enriched = stale.model_copy(
            update={
                "id": "same-announcement-new-metadata",
                "event_time": BASE_TIME.replace(hour=9),
                "event_schedule": [
                    {"symbol": "TEST", "event_time": BASE_TIME.replace(hour=9)},
                ],
                "summary": "listing: symbols=TEST; market=spot; event_time=2026-05-30T09:00:00+00:00",
                "event_reminder_status": "pending",
            }
        )

        inserted = await repo.create_if_new(stale)
        duplicate = await repo.create_if_new(enriched)

        assert inserted == stale
        assert duplicate is None
        rows = await repo.list(exchange="okx", kind=AnnouncementKind.LISTING, limit=10)
        assert len(rows) == 1
        assert rows[0].id == stale.id
        assert rows[0].event_time == BASE_TIME.replace(hour=9)
        assert [(item.symbol, item.event_time) for item in rows[0].event_schedule] == [
            ("TEST", BASE_TIME.replace(hour=9)),
        ]
        assert rows[0].summary == "listing: symbols=TEST; market=spot; event_time=2026-05-30T09:00:00+00:00"
        assert rows[0].event_reminder_status == "pending"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_repository_discards_unverified_bybit_time_without_resending_history() -> None:
    db = await connect_database(":memory:")
    try:
        await initialize_schema(db)
        repo = AnnouncementRepository(db)
        for identity, status in (("pending-time", "pending"), ("sent-time", "sent")):
            previous = announcement(
                exchange="bybit", source="bybit-v5-announcements", announcement_id=identity
            ).model_copy(update={"event_reminder_status": status})
            corrected = previous.model_copy(update={
                "id": f"new-{identity}", "event_time": None,
                "summary": "listing: symbols=TEST; market=spot",
                "event_reminder_status": "not_applicable",
            })
            await repo.create_if_new(previous)
            assert await repo.create_if_new(corrected) is None

        rows = {row.announcement_id: row for row in await repo.list(exchange="bybit", limit=10)}
        assert rows["pending-time"].event_time is None
        assert rows["pending-time"].summary == "listing: symbols=TEST; market=spot"
        assert rows["pending-time"].event_reminder_status == "not_applicable"
        assert rows["sent-time"].event_time is None
        assert rows["sent-time"].event_reminder_status == "sent"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_repository_demotes_baseline_announcements_in_default_list() -> None:
    db = await connect_database(":memory:")
    try:
        await initialize_schema(db)
        repo = AnnouncementRepository(db)
        baseline = announcement(
            exchange="hyperliquid",
            announcement_id="baseline:BTC",
            title="Hyperliquid currently lists BTC perpetual market",
            source="hyperliquid-meta-universe",
            category="meta-universe:baseline",
            published_at=BASE_TIME.replace(hour=10),
        )
        real = announcement(
            exchange="binance",
            announcement_id="binance-listing",
            title="Binance Will List TEST",
            source="binance-announcements",
            published_at=BASE_TIME.replace(hour=8),
        )

        await repo.create_if_new(baseline)
        await repo.create_if_new(real)

        rows = await repo.list(limit=10, demote_baseline=True)
        assert [row.announcement_id for row in rows] == ["binance-listing", "baseline:BTC"]

        hyperliquid_rows = await repo.list(exchange="hyperliquid", limit=10, demote_baseline=False)
        assert [row.announcement_id for row in hyperliquid_rows] == ["baseline:BTC"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_settings_repository_round_trips_announcement_settings() -> None:
    db = await connect_database(":memory:")
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)

        defaults = await repo.get_announcement_settings()
        assert defaults.record_exchanges == [
            "binance", "okx", "bybit", "gate", "bitget", "hyperliquid",
            "upbit", "bithumb", "mexc", "aster",
        ]
        assert defaults.listing_delisting_alerts_enabled is True
        assert defaults.launchpool_alerts_enabled is True
        assert defaults.alert_max_age_minutes == 30
        assert defaults.poll_interval_seconds == 30

        settings = AnnouncementSettings(
            enabled=True,
            poll_interval_seconds=120,
            record_exchanges=["OKX", "okx", "bybit"],
            alert_exchanges=["BYBIT"],
            listing_delisting_alerts_enabled=False,
            launchpool_alerts_enabled=False,
            bootstrap_alerts_enabled=True,
            alert_max_age_minutes=45,
            event_reminders_enabled=False,
            event_reminder_minutes_before=45,
        )
        saved = await repo.set_announcement_settings(settings)
        loaded = await repo.get_announcement_settings()

        assert saved.record_exchanges == ["okx", "bybit"]
        assert loaded.record_exchanges == ["okx", "bybit"]
        assert loaded.alert_exchanges == ["bybit"]
        assert loaded.listing_delisting_alerts_enabled is False
        assert loaded.launchpool_alerts_enabled is False
        assert loaded.bootstrap_alerts_enabled is True
        assert loaded.alert_max_age_minutes == 45
        assert loaded.event_reminders_enabled is False
        assert loaded.event_reminder_minutes_before == 45
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_monitor_records_without_bootstrap_alerts_by_default() -> None:
    db = await connect_database(":memory:")
    alerts: list[str] = []
    try:
        await initialize_schema(db)
        repo = AnnouncementRepository(db)
        monitor = AnnouncementMonitor(repo, alert_sender=alerts.append)
        settings = AnnouncementSettings(record_exchanges=["okx"], alert_exchanges=["okx"])

        created = await monitor.process([announcement()], settings, bootstrap=True)

        assert len(created) == 1
        assert created[0].alert_status == "muted"
        assert alerts == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_monitor_alerts_new_configured_exchange_announcements() -> None:
    db = await connect_database(":memory:")
    alerts: list[str] = []
    try:
        await initialize_schema(db)
        repo = AnnouncementRepository(db)
        monitor = AnnouncementMonitor(repo, alert_sender=alerts.append, now_fn=lambda: BASE_TIME)
        settings = AnnouncementSettings(record_exchanges=["okx"], alert_exchanges=["okx"])
        await repo.create_if_new(
            announcement(
                announcement_id="source-baseline",
                published_at=BASE_TIME - timedelta(minutes=1),
            ).model_copy(update={"alert_status": "muted"})
        )

        created = await monitor.process([announcement()], settings, bootstrap=False)
        duplicate = await monitor.process([announcement()], settings, bootstrap=False)

        assert len(created) == 1
        assert created[0].alert_status == "sent"
        assert duplicate == []
        assert len(alerts) == 1
        assert "[OKX] 上币公告" in alerts[0]
        rows = await repo.list(limit=10)
        assert rows[0].alert_status == "sent"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_monitor_alerts_listing_delisting_announcements_by_default() -> None:
    db = await connect_database(":memory:")
    alerts: list[str] = []
    try:
        await initialize_schema(db)
        repo = AnnouncementRepository(db)
        monitor = AnnouncementMonitor(repo, alert_sender=alerts.append, now_fn=lambda: BASE_TIME)
        settings = AnnouncementSettings(record_exchanges=["okx"], alert_exchanges=[])
        await repo.create_if_new(
            announcement(
                announcement_id="source-baseline",
                published_at=BASE_TIME - timedelta(minutes=1),
            ).model_copy(update={"alert_status": "muted"})
        )

        created = await monitor.process([announcement()], settings, bootstrap=False)

        assert len(created) == 1
        assert created[0].alert_status == "sent"
        assert len(alerts) == 1
        assert "[OKX] 上币公告" in alerts[0]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_monitor_alerts_launchpool_announcements_by_default() -> None:
    db = await connect_database(":memory:")
    alerts: list[str] = []
    try:
        await initialize_schema(db)
        repo = AnnouncementRepository(db)
        monitor = AnnouncementMonitor(repo, alert_sender=alerts.append, now_fn=lambda: BASE_TIME)
        await repo.create_if_new(
            announcement(
                exchange="gate",
                announcement_id="source-baseline",
                published_at=BASE_TIME - timedelta(minutes=1),
            ).model_copy(update={"alert_status": "muted"})
        )
        launchpool = announcement(
            exchange="gate",
            announcement_id="gate-launchpool-363",
            kind=AnnouncementKind.LAUNCHPOOL,
            title="Gate Launchpool Project #363",
            category="newspotlistings",
        ).model_copy(update={"source": "test-source"})

        created = await monitor.process(
            [launchpool],
            AnnouncementSettings(record_exchanges=["gate"], alert_exchanges=[]),
            bootstrap=False,
        )

        assert len(created) == 1
        assert created[0].alert_status == "sent"
        assert len(alerts) == 1
        assert "[GATE] Launchpool公告" in alerts[0]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_monitor_can_mute_launchpool_announcements() -> None:
    db = await connect_database(":memory:")
    alerts: list[str] = []
    try:
        await initialize_schema(db)
        repo = AnnouncementRepository(db)
        monitor = AnnouncementMonitor(repo, alert_sender=alerts.append, now_fn=lambda: BASE_TIME)
        await repo.create_if_new(
            announcement(
                announcement_id="source-baseline",
                published_at=BASE_TIME - timedelta(minutes=1),
            ).model_copy(update={"alert_status": "muted"})
        )
        launchpool = announcement(
            announcement_id="launchpool-muted",
            kind=AnnouncementKind.LAUNCHPOOL,
            title="PoolX launches a new mining pool",
            category="latest_news",
        )

        created = await monitor.process(
            [launchpool],
            AnnouncementSettings(
                record_exchanges=["okx"],
                alert_exchanges=[],
                launchpool_alerts_enabled=False,
            ),
            bootstrap=False,
        )

        assert len(created) == 1
        assert created[0].alert_status == "muted"
        assert alerts == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_monitor_mutes_first_batch_for_a_new_source_in_nonempty_database() -> None:
    db = await connect_database(":memory:")
    alerts: list[str] = []
    try:
        await initialize_schema(db)
        repo = AnnouncementRepository(db)
        await repo.create_if_new(announcement().model_copy(update={"alert_status": "muted"}))
        monitor = AnnouncementMonitor(repo, alert_sender=alerts.append, now_fn=lambda: BASE_TIME)
        bybit = announcement(
            exchange="bybit",
            announcement_id="bybit-first-seen",
            source="bybit-v5-announcements",
            published_at=BASE_TIME,
        )

        created = await monitor.process(
            [bybit],
            AnnouncementSettings(record_exchanges=["okx", "bybit"]),
            bootstrap=False,
        )

        assert len(created) == 1
        assert created[0].alert_status == "muted"
        assert alerts == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_monitor_alerts_unseen_recent_rows_regardless_of_source_watermark() -> None:
    db = await connect_database(":memory:")
    alerts: list[str] = []
    try:
        await initialize_schema(db)
        repo = AnnouncementRepository(db)
        await repo.create_if_new(
            announcement(
                announcement_id="source-watermark",
                published_at=BASE_TIME - timedelta(minutes=5),
            ).model_copy(update={"alert_status": "muted"})
        )
        monitor = AnnouncementMonitor(repo, alert_sender=alerts.append, now_fn=lambda: BASE_TIME)
        historical_gap = announcement(
            announcement_id="historical-gap",
            published_at=BASE_TIME - timedelta(minutes=10),
        )
        recent = announcement(
            announcement_id="recent-row",
            title="OKX to list RECENT for spot trading",
            published_at=BASE_TIME - timedelta(minutes=1),
        )

        created = await monitor.process(
            [historical_gap, recent],
            AnnouncementSettings(record_exchanges=["okx"], alert_max_age_minutes=30),
            bootstrap=False,
        )

        created_by_id = {item.announcement_id: item for item in created}
        assert created_by_id["historical-gap"].alert_status == "sent"
        assert created_by_id["recent-row"].alert_status == "sent"
        assert len(alerts) == 2
        assert "OKX to list RECENT for spot trading" in alerts[0]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_monitor_mutes_stale_catchup_even_when_it_is_above_source_watermark() -> None:
    db = await connect_database(":memory:")
    alerts: list[str] = []
    try:
        await initialize_schema(db)
        repo = AnnouncementRepository(db)
        await repo.create_if_new(
            announcement(
                announcement_id="source-watermark",
                published_at=BASE_TIME - timedelta(days=2),
            ).model_copy(update={"alert_status": "muted"})
        )
        monitor = AnnouncementMonitor(repo, alert_sender=alerts.append, now_fn=lambda: BASE_TIME)

        created = await monitor.process(
            [announcement(announcement_id="stale-catchup", published_at=BASE_TIME - timedelta(hours=2))],
            AnnouncementSettings(record_exchanges=["okx"], alert_max_age_minutes=30),
            bootstrap=False,
        )

        assert created[0].alert_status == "muted"
        assert alerts == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_monitor_sends_due_event_reminders_once() -> None:
    db = await connect_database(":memory:")
    alerts: list[str] = []
    try:
        await initialize_schema(db)
        repo = AnnouncementRepository(db)
        monitor = AnnouncementMonitor(repo, alert_sender=alerts.append, now_fn=lambda: BASE_TIME)
        settings = AnnouncementSettings(
            record_exchanges=["okx"],
            alert_exchanges=["okx"],
            event_reminders_enabled=True,
            event_reminder_minutes_before=60,
            bootstrap_alerts_enabled=True,
        )
        row = announcement()
        await monitor.process([row], settings, bootstrap=False)

        reminded = await monitor.process_due_event_reminders(settings)
        second = await monitor.process_due_event_reminders(settings)

        assert len(reminded) == 1
        assert second == []
        assert any("快到时间提醒" in item for item in alerts)
        rows = await repo.list(limit=10)
        assert rows[0].event_reminder_status == "sent"
        assert rows[0].event_reminder_sent_at == BASE_TIME
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_monitor_records_but_mutes_unalerted_exchanges() -> None:
    db = await connect_database(":memory:")
    alerts: list[str] = []
    try:
        await initialize_schema(db)
        repo = AnnouncementRepository(db)
        monitor = AnnouncementMonitor(repo, alert_sender=alerts.append)
        settings = AnnouncementSettings(
            record_exchanges=["okx"],
            alert_exchanges=["bybit"],
            listing_delisting_alerts_enabled=False,
        )

        created = await monitor.process([announcement()], settings, bootstrap=False)

        assert len(created) == 1
        assert created[0].alert_status == "muted"
        assert alerts == []
    finally:
        await db.close()


def test_okx_provider_parses_listing_and_delisting_payloads() -> None:
    provider = OKXAnnouncementProvider(client=None)
    futures_url = "https://www.okx.com/help/okx-to-list-perpetual-futures-for-smh-ewz-rivn-dkng-and-rddt-equities"
    spot_url = "https://www.okx.com/help/okx-will-launch-re-usds-for-spot-trading"
    listing_payload = {
        "code": "0",
        "data": [
            {
                "details": [
                    {
                        "title": "OKX to list TRUMP (OFFICIAL TRUMP) for spot trading",
                        "url": "https://www.okx.com/help/okx-to-list-trump-official-trump-for-spot-trading",
                        "pTime": "1737255602487",
                        "annType": "announcements-new-listings",
                    },
                    {
                        "title": "OKX to list perpetual futures for SMH, EWZ, RIVN, DKNG and RDDT equities",
                        "url": futures_url,
                        "pTime": "1781769600000",
                        "annType": "announcements-new-listings",
                    },
                    {
                        "title": "OKX will launch RE/USDⓈ for spot trading",
                        "url": spot_url,
                        "pTime": "1781748010000",
                        "annType": "announcements-new-listings",
                    }
                ]
            }
        ],
    }
    delisting_payload = {
        "code": "0",
        "data": [
            {
                "details": [
                    {
                        "title": "OKX to delist several perpetual futures",
                        "url": "https://www.okx.com/help/okx-to-delist-several-perpetual-futures",
                        "pTime": "1737601200000",
                        "annType": "announcements-delistings",
                    }
                ]
            }
        ],
    }

    rows = [
        *provider._parse_payload(
            listing_payload,
            "announcements-new-listings",
            content_by_key={
                futures_url: (
                    "SMH/USDT perpetual futures trading will open at 09:00 UTC on June 18, 2026. "
                    "EWZ/USDT perpetual futures trading will open at 09:15 UTC on June 18, 2026. "
                    "RIVN/USDT perpetual futures trading will open at 09:30 UTC on June 18, 2026. "
                    "DKNG/USDT perpetual futures trading will open at 09:45 UTC on June 18, 2026. "
                    "RDDT/USDT perpetual futures trading will open at 10:00 UTC on June 18, 2026."
                ),
                spot_url: "OKX is introducing the following USDⓈ trading pairs in our spot trading at Jun 18, 2026 15:00 UTC: RE/USDⓈ.",
            },
        ),
        *provider._parse_payload(delisting_payload, "announcements-delistings"),
    ]

    assert [row.exchange for row in rows] == ["okx", "okx", "okx", "okx"]
    assert [row.kind for row in rows] == [
        AnnouncementKind.LISTING,
        AnnouncementKind.LISTING,
        AnnouncementKind.LISTING,
        AnnouncementKind.DELISTING,
    ]
    assert rows[0].published_at.isoformat() == "2025-01-19T03:00:02.487000+00:00"
    assert rows[1].symbols == ["SMH", "EWZ", "RIVN", "DKNG", "RDDT"]
    assert rows[1].market_type == "futures"
    assert rows[1].event_time == datetime(2026, 6, 18, 9, 0, tzinfo=UTC)
    assert [(item.symbol, item.event_time) for item in rows[1].event_schedule] == [
        ("SMH", datetime(2026, 6, 18, 9, 0, tzinfo=UTC)),
        ("EWZ", datetime(2026, 6, 18, 9, 15, tzinfo=UTC)),
        ("RIVN", datetime(2026, 6, 18, 9, 30, tzinfo=UTC)),
        ("DKNG", datetime(2026, 6, 18, 9, 45, tzinfo=UTC)),
        ("RDDT", datetime(2026, 6, 18, 10, 0, tzinfo=UTC)),
    ]
    assert rows[2].symbols == ["RE/USD"]
    assert rows[2].market_type == "spot"
    assert rows[2].event_time == datetime(2026, 6, 18, 15, 0, tzinfo=UTC)


def test_okx_provider_parses_latest_page_contract_announcements() -> None:
    provider = OKXAnnouncementProvider(client=None, now_fn=lambda: BASE_TIME)
    html = """
    <script id="__NEXT_DATA__" type="application/json">
    {
      "props": {
        "pageProps": {
          "articles": [
            {
              "id": "irys-x-perp",
              "title": "欧易关于 IRYSUSDT X-合约（X-Perp）正式上线的公告",
              "url": "/zh-hans/help/okx-to-list-irysusdt-x-perp",
              "pTime": "1780047600000",
              "summary": "IRYSUSDT X-合约将于 2026 年 5 月 29 日 15:00 (UTC+8) 正式上线"
            },
            {
              "id": "stock-perp",
              "title": "欧易关于 AMAT、DELL、VRT 股票永续合约正式上线的公告",
              "url": "/zh-hans/help/okx-to-list-amat-dell-vrt-stock-perpetual",
              "pTime": "1779961200000",
              "summary": "AMAT、DELL、VRT 股票永续合约将于 2026 年 5 月 28 日 15:00 (UTC+8) 正式上线"
            }
          ]
        }
      }
    }
    </script>
    """

    rows = provider._parse_latest_page(html, "announcements-latest")

    assert [row.kind for row in rows] == [AnnouncementKind.LISTING, AnnouncementKind.LISTING]
    assert rows[0].announcement_id == "irys-x-perp"
    assert rows[0].symbols == ["IRYSUSDT"]
    assert rows[0].market_type == "futures"
    assert rows[0].event_time == datetime(2026, 5, 29, 7, 0, tzinfo=UTC)
    assert rows[0].url == "https://www.okx.com/zh-hans/help/okx-to-list-irysusdt-x-perp"
    assert rows[1].symbols == ["AMAT", "DELL", "VRT"]
    assert rows[1].market_type == "futures/stock perpetual"


def test_binance_provider_parses_listing_and_delisting_catalogs() -> None:
    provider = BinanceAnnouncementProvider(client=None)
    listing_payload = {
        "data": {
            "catalogs": [
                {
                    "catalogName": "New Cryptocurrency Listing",
                    "articles": [
                        {
                            "id": 275489,
                            "code": "3bdaff694bde45ccb443709336c8686d",
                            "title": "Binance Futures Will Launch QNTXUSDT USDⓈ-Margined Perpetual Contract",
                            "releaseDate": 1780038006968,
                        }
                    ],
                }
            ]
        }
    }
    delisting_payload = {
        "data": {
            "catalogs": [
                {
                    "catalogName": "Delisting",
                    "articles": [
                        {
                            "id": 275485,
                            "code": "318ddd21e0ee4e3690633b5ccd5e41d9",
                            "title": "Binance Alpha Will Remove DIGI, K, SKI",
                            "releaseDate": 1780037000000,
                        }
                    ],
                }
            ]
        }
    }

    rows = [
        *provider._parse_payload(listing_payload, "48", "New Cryptocurrency Listing"),
        *provider._parse_payload(delisting_payload, "161", "Delisting"),
    ]

    assert [row.exchange for row in rows] == ["binance", "binance"]
    assert [row.kind for row in rows] == [AnnouncementKind.LISTING, AnnouncementKind.DELISTING]
    assert rows[0].symbols == ["QNTXUSDT"]
    assert rows[0].market_type == "futures"
    assert rows[0].url == "https://www.binance.com/en/support/announcement/3bdaff694bde45ccb443709336c8686d"
    assert rows[0].published_at.isoformat() == "2026-05-29T07:00:06.968000+00:00"

    collateral = provider._announcement_from_row(
        {
            "id": 275492,
            "code": "bstocks-collateral",
            "title": "Binance Will Add 2 bStocks Tokenized Securities as Collateral Asset - 2026-09-09",
            "releaseDate": 1788937216000,
        },
        "48",
        "New Cryptocurrency Listing",
        content=(
            "Binance Cross Margin will add two bStocks tokens — Hims & Hers (HIMSB) "
            "and Salesforce (CRMB) — as eligible collateral assets."
        ),
    )
    assert collateral is not None
    assert collateral.symbols == ["HIMSB", "CRMB"]
    assert collateral.market_type == "margin"

    generic = provider._announcement_from_row(
        {
            "id": 275490,
            "code": "multi-tradfi",
            "title": "Binance Futures Will Launch Multiple USDⓈ-Margined TradFi Perpetual Contracts",
            "releaseDate": 1780038006968,
        },
        "48",
        "New Cryptocurrency Listing",
        content=(
            "Binance Futures will launch LRCXUSDT Perpetual Contract, "
            "KLACUSDT Perpetual Contract and ALABUSDT Perpetual Contract."
        ),
    )
    assert generic is not None
    assert generic.symbols == ["LRCXUSDT", "KLACUSDT", "ALABUSDT"]
    assert generic.market_type == "futures"

    delivery = provider._announcement_from_row(
        {
            "id": 275491,
            "code": "delivery",
            "title": "Binance Futures Will List USDⓈ-M & COIN-M Quarterly 1225 Delivery Contracts",
            "releaseDate": 1780038006968,
        },
        "48",
        "New Cryptocurrency Listing",
        content="USDⓈ-M contracts: BTCUSDT ETHUSDT. COIN-M contracts: BTCUSD ETHUSD.",
    )
    assert delivery is not None
    assert delivery.symbols == ["BTCUSDT", "ETHUSDT", "BTCUSD", "ETHUSD"]


def test_binance_listing_timeline_uses_trading_open_and_shows_other_times() -> None:
    provider = BinanceAnnouncementProvider(client=None, now_fn=lambda: datetime(2026, 9, 15, 7, 0, tzinfo=UTC))
    row = provider._announcement_from_row(
        {"code": "spot-timeline", "title": "Binance Will List PONS (PONS) for Spot Trading",
         "releaseDate": 1789459200000},
        "48", "New Cryptocurrency Listing",
        content=(
            "Deposits will open at 2026-09-15 08:00 (UTC). "
            "Binance will open trading at 2026-09-15 14:30 (UTC). "
            "Withdrawals will open at 2026-09-16 16:30 (UTC)."
        ),
    )
    assert row is not None
    assert row.event_time == datetime(2026, 9, 15, 14, 30, tzinfo=UTC)
    assert [item.note for item in row.event_schedule] == ["充币开放", "现货交易开盘", "提币开放"]
    message = build_announcement_alert_message(row)
    assert "现货交易开盘: 2026-09-15 22:30:00 UTC+8" in message
    assert "- PONS 充币开放: 2026-09-15 16:00:00 UTC+8" in message
    assert "- PONS 提币开放: 2026-09-17 00:30:00 UTC+8" in message


def test_binance_deposit_without_trading_time_does_not_create_reminder() -> None:
    provider = BinanceAnnouncementProvider(client=None, now_fn=lambda: datetime(2026, 9, 15, 7, 0, tzinfo=UTC))
    row = provider._announcement_from_row(
        {"code": "deposit-only", "title": "Binance Will List PONS (PONS) for Spot Trading"},
        "48", "New Cryptocurrency Listing",
        content="Deposits will open at 2026-09-15 08:00 (UTC).",
    )
    assert row is not None
    assert row.event_time is None
    assert row.event_reminder_status == "not_applicable"
    assert row.event_schedule[0].note == "充币开放"
    assert "交易开盘: 当前未确认明确时间" in build_announcement_alert_message(row)

    ambiguous = provider._announcement_from_row(
        {"code": "deposit-availability", "title": "Binance Will List PONS (PONS) for Spot Trading"},
        "48", "New Cryptocurrency Listing",
        content="PONS deposit availability: 2026-09-15 08:00 (UTC).",
    )
    assert ambiguous is not None
    assert ambiguous.event_time is None
    assert ambiguous.event_reminder_status == "not_applicable"


def test_bybit_provider_parses_announcement_payload() -> None:
    provider = BybitAnnouncementProvider(client=None)
    listing_payload = {
        "retCode": 0,
        "result": {
            "list": [
                {
                    "title": "New listing: WDCUSDT Perpetual Contract, with up to 10x leverage",
                    "url": "https://announcements.bybit.com/en-US/article/new-listing/",
                    "publishTime": 1779962014000,
                    "startDateTimestamp": 1779958110000,
                }
            ]
        },
    }
    delisting_payload = {
        "retCode": 0,
        "result": {
            "list": [
                {
                    "title": "Delisting of DOGUSDT Perpetual Contract",
                    "url": "https://announcements.bybit.com/en-US/article/delisting/",
                    "type": {"key": "delistings", "title": "Delistings"},
                    "publishTime": 1779952014000,
                    "endDateTimestamp": 1779951114000,
                },
            ]
        },
    }

    rows = [
        *provider._parse_payload(listing_payload, "new_crypto"),
        *provider._parse_payload(delisting_payload, "delistings"),
    ]

    assert [row.exchange for row in rows] == ["bybit", "bybit"]
    assert [row.kind for row in rows] == [AnnouncementKind.LISTING, AnnouncementKind.DELISTING]
    assert rows[0].announcement_id == "new-listing"
    assert rows[0].event_time == datetime(2026, 5, 28, 8, 48, 30, tzinfo=UTC)
    assert rows[1].event_time == datetime(2026, 5, 28, 6, 51, 54, tzinfo=UTC)
    assert rows[1].category == "Delistings"


def test_bybit_provider_tolerates_alternate_article_fields() -> None:
    provider = BybitAnnouncementProvider(client=None)
    payload = {
        "result": {
            "list": [
                {
                    "id": "alt-new",
                    "name": "Bybit will add support for ALTUSDT Perpetual Contract",
                    "articleUrl": "https://announcements.bybit.com/en/article/alt-new/",
                    "dateTimestamp": 1779962014000,
                    "tag": "new_crypto",
                }
            ]
        }
    }

    rows = provider._parse_payload(payload, "new_crypto")

    assert len(rows) == 1
    assert rows[0].kind == AnnouncementKind.LISTING
    assert rows[0].symbols == ["ALTUSDT"]
    assert rows[0].market_type == "futures"
    assert rows[0].url == "https://announcements.bybit.com/en/article/alt-new/"


def test_bybit_uses_description_stages_and_ignores_copied_list_timestamp() -> None:
    provider = BybitAnnouncementProvider(client=None, now_fn=lambda: datetime(2026, 9, 15, 7, 0, tzinfo=UTC))
    url = "https://announcements.bybit.com/en-US/article/test-listing/"
    row = {
        "title": "New listing: WDCUSDT Perpetual Contract", "url": url,
        "dateTimestamp": 1789459200000, "startDateTimestamp": 1789459200000,
        "endDateTimestamp": 1789459200000, "publishTime": 1789462800000,
        "description": "WDCUSDT Futures trading will open at 2026-09-15 14:30 (UTC).",
    }
    parsed = provider._parse_payload({"result": {"list": [row]}}, "new_crypto")[0]
    assert parsed.event_time == datetime(2026, 9, 15, 14, 30, tzinfo=UTC)
    assert parsed.event_schedule[0].note == "合约交易开盘"
    assert "合约交易开盘: 2026-09-15 22:30:00 UTC+8" in build_announcement_alert_message(parsed)

    row["description"] = ""
    without_schedule = provider._parse_payload({"result": {"list": [row]}}, "new_crypto")[0]
    assert without_schedule.event_time is None
    assert without_schedule.event_reminder_status == "not_applicable"


@pytest.mark.asyncio
async def test_bybit_fetches_article_when_available_and_falls_back_on_403() -> None:
    url = "https://announcements.bybit.com/en-US/article/wdc-listing/"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "announcements.bybit.com":
            return httpx.Response(200, text="<article>WDCUSDT Futures trading will open at 2026-09-15 14:30 (UTC).</article>")
        if request.url.params.get("type") in ("delistings", None):
            return httpx.Response(200, json={"result": {"list": []}})
        return httpx.Response(200, json={"result": {"list": [{
            "title": "New listing: WDCUSDT Perpetual Contract", "url": url,
            "dateTimestamp": 1789459200000, "startDateTimestamp": 1789459200000,
            "description": "",
        }]}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = BybitAnnouncementProvider(client=client, now_fn=lambda: datetime(2026, 9, 15, 7, 0, tzinfo=UTC))
        rows = await provider.fetch()
    assert len(rows) == 1
    assert rows[0].event_time == datetime(2026, 9, 15, 14, 30, tzinfo=UTC)
    assert rows[0].event_schedule[0].note == "合约交易开盘"

    def blocked(request: httpx.Request) -> httpx.Response:
        if request.url.host == "announcements.bybit.com":
            return httpx.Response(403)
        return handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(blocked)) as client:
        rows = await BybitAnnouncementProvider(client=client).fetch()
    assert rows[0].event_time is None
    assert "交易开盘: 当前未确认明确时间" in build_announcement_alert_message(rows[0])


def test_bitget_provider_parses_and_classifies_payload() -> None:
    provider = BitgetAnnouncementProvider(client=None)
    payload = {
        "code": "00000",
        "data": [
            {
                "annId": "12560603884670",
                "annTitle": "Bitget Spot Cross Margin adds FARTCOIN/USDT",
                "annUrl": "https://www.bitget.com/en/support/articles/12560603884670",
                "cTime": "1780052400000",
                "annType": "coin_listings",
                "annSubType": "margin",
            },
            {
                "annId": "12560603884671",
                "annTitle": "Bitget will delist TEST/USDT",
                "annUrl": "https://www.bitget.com/en/support/articles/12560603884671",
                "cTime": "1780052400000",
                "annType": "symbol_delisting",
            },
        ],
    }

    rows = provider._parse_payload(payload, "coin_listings")

    assert [row.exchange for row in rows] == ["bitget", "bitget"]
    assert [row.kind for row in rows] == [AnnouncementKind.LISTING, AnnouncementKind.DELISTING]
    assert rows[0].category == "coin_listings:margin"

    launchpool_payload = {
        "code": "00000",
        "data": [
            {
                "annId": "12560603884672",
                "annTitle": "Bitget Launchpool: stake BGB to mine SOMI",
                "annUrl": "https://www.bitget.com/en/support/articles/12560603884672",
                "cTime": "1780052400000",
                "annType": "latest_news",
            },
            {
                "annId": "12560603884673",
                "annTitle": "Bitget publishes monthly proof of reserves",
                "annUrl": "https://www.bitget.com/en/support/articles/12560603884673",
                "cTime": "1780052400000",
                "annType": "latest_news",
            },
        ],
    }
    launchpool_rows = provider._parse_payload(launchpool_payload, "latest_news")
    assert [row.kind for row in launchpool_rows] == [
        AnnouncementKind.LAUNCHPOOL,
        AnnouncementKind.OTHER,
    ]
    assert "latest_news" in provider.ann_types

    generic_payload = {
        "data": [
            {
                "annId": "12560603886243",
                "annTitle": "14 New Trading Pairs for Bitget Spot Margin Trading",
                "annUrl": "https://www.bitget.com/en/support/articles/12560603886243",
                "cTime": "1781937745000",
                "annType": "coin_listings",
                "annSubType": "margin",
            }
        ]
    }
    generic_rows = provider._parse_payload(
        generic_payload,
        "coin_listings",
        content_by_key={
            "12560603886243": (
                "Bitget has launched isolated spot margin trading for RE/USDT, "
                "UAI/USDT, PUMPBTC/USDT, AEVO/USDT, STABLE/USDT."
            )
        },
    )
    assert generic_rows[0].symbols == ["RE/USDT", "UAI/USDT", "PUMPBTC/USDT", "AEVO/USDT", "STABLE/USDT"]
    assert generic_rows[0].market_type == "spot margin"


def test_bitget_spot_listing_distinguishes_trading_withdrawal_and_earn() -> None:
    provider = BitgetAnnouncementProvider(client=None, now_fn=lambda: datetime(2026, 9, 7, 0, 0, tzinfo=UTC))
    url = "https://www.bitget.com/en/support/articles/12560603894378"
    parsed = provider._parse_payload(
        {"data": [{"annId": "pons", "annTitle": "Bitget to list Pons (PONS)",
                   "annUrl": url, "annType": "coin_listings"}]},
        "coin_listings", content_by_key={"pons": (
            "Pons will be listed in the spot market. Deposit: Open "
            "Trading: Opens on September 7, 2026, 14:00 (UTC) "
            "Withdrawal: Opens on September 8, 2026, 15:00 (UTC) "
            "Simple Earn: Opens on September 7, 2026, 15:00 (UTC)."
        )},
    )[0]
    assert parsed.event_time == datetime(2026, 9, 7, 14, 0, tzinfo=UTC)
    assert [item.note for item in parsed.event_schedule] == ["现货交易开盘", "提币开放"]
    assert "提币开放: 2026-09-08 23:00:00 UTC+8" in build_announcement_alert_message(parsed)


@pytest.mark.asyncio
async def test_bitget_fetches_detail_for_named_spot_listings(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = BitgetAnnouncementProvider(client=None)
    url = "https://www.bitget.com/en/support/articles/12560603894378"
    payload = {"data": [{"annId": "pons", "annTitle": "Bitget to list Pons (PONS)",
                         "annUrl": url, "annType": "coin_listings"}]}
    requested: list[str] = []

    async def article_text(article_url: str) -> str:
        requested.append(article_url)
        return "Trading: Opens on September 7, 2026, 14:00 (UTC)"

    monkeypatch.setattr(provider, "_fetch_article_text", article_text)
    contents = await provider._fetch_detail_content_for_payload(payload, "coin_listings")
    assert requested == [url]
    assert contents == {"pons": await article_text(url)}


def test_bitget_provider_tolerates_alternate_article_fields() -> None:
    provider = BitgetAnnouncementProvider(client=None)
    payload = {
        "data": [
            {
                "id": "bitget-alt",
                "title": "Bitget will add support for BGBUSDT futures trading",
                "url": "https://www.bitget.com/support/articles/bitget-alt",
                "publishTime": "1780052400000",
                "type": "coin_listings",
            }
        ]
    }

    rows = provider._parse_payload(payload, "coin_listings")

    assert len(rows) == 1
    assert rows[0].kind == AnnouncementKind.LISTING
    assert rows[0].symbols == ["BGBUSDT"]
    assert rows[0].market_type == "futures"


@pytest.mark.asyncio
async def test_bitget_fetches_launchpool_and_other_latest_news() -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if request.url.params.get("annType") == "latest_news":
            return httpx.Response(
                200,
                json={
                    "code": "00000",
                    "data": [
                        {
                            "annId": "launchpool-1",
                            "annTitle": "Bitget Launchpool: stake BGB to mine SOMI",
                            "annUrl": "https://www.bitget.com/en/support/articles/launchpool-1",
                            "cTime": "1780052400000",
                            "annType": "latest_news",
                        },
                        {
                            "annId": "ordinary-news-1",
                            "annTitle": "Bitget publishes monthly proof of reserves",
                            "annUrl": "https://www.bitget.com/en/support/articles/ordinary-news-1",
                            "cTime": "1780052400000",
                            "annType": "latest_news",
                        },
                    ],
                },
            )
        return httpx.Response(200, json={"code": "00000", "data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rows = await BitgetAnnouncementProvider(client=client).fetch()

    assert [row.announcement_id for row in rows] == ["launchpool-1", "ordinary-news-1"]
    assert rows[0].kind == AnnouncementKind.LAUNCHPOOL
    assert rows[1].kind == AnnouncementKind.OTHER
    assert any("annType=latest_news" in url for url in requested_urls)


def test_gate_provider_parses_next_data_listing_and_delisting_pages() -> None:
    provider = GateAnnouncementProvider(client=None)
    listing_html = """
    <script id="__NEXT_DATA__" type="application/json" crossorigin="anonymous">
    {"props":{"pageProps":{"listData":{"list":[
      {"id":51434,"title":"Initial Listing: Gate to List QAIT (QAIT) for Spot and Convert Trading","brief":"QAIT Spot Trading Start Time: May 28, 2026, 15:20 (UTC)","tags":"QAIT","url":"/announcements/article/51434","release_timestamp":"1779980455"},
      {"id":51430,"title":"Gate Launchpool Project #363","url":"/announcements/article/51430","release_timestamp":"1779980000"}
    ]}}}}
    </script>
    """
    delisting_html = """
    <script id="__NEXT_DATA__" type="application/json" crossorigin="anonymous">
    {"props":{"pageProps":{"listData":{"list":[
      {"id":51413,"title":"Gate Completes Delisting and Buyback of 15 Coins, Including GOVI and MISSION","url":"/announcements/article/51413","release_timestamp":"1779880455"}
    ]}}}}
    </script>
    """

    rows = [
        *provider._parse_page(listing_html, "newspotlistings"),
        *provider._parse_page(delisting_html, "delisted"),
    ]

    assert [row.exchange for row in rows] == ["gate", "gate", "gate"]
    assert [row.kind for row in rows] == [
        AnnouncementKind.LISTING,
        AnnouncementKind.LAUNCHPOOL,
        AnnouncementKind.DELISTING,
    ]
    assert rows[0].symbols == ["QAIT"]
    assert rows[0].market_type == "spot/convert"
    assert rows[0].url == "https://www.gate.com/announcements/article/51434"
    assert rows[0].published_at.isoformat() == "2026-05-28T15:00:55+00:00"
    assert rows[0].event_time.isoformat() == "2026-05-28T15:20:00+00:00"
    assert rows[0].event_schedule[0].note == "现货交易开盘"
    assert "现货交易开盘: 2026-05-28 23:20:00 UTC+8" in build_announcement_alert_message(rows[0])
    assert rows[1].title == "Gate Launchpool Project #363"


def test_gate_provider_finds_nested_article_lists() -> None:
    provider = GateAnnouncementProvider(client=None)
    html = """
    <script id="__NEXT_DATA__" type="application/json">
    {"props":{"pageProps":{"fallback":{"articles":[
      {"id":60001,"title":"Gate New Listing: Gate to List NEST (NEST) for Spot Trading","brief":"NEST Trading Start Time: May 30, 2026, 10:00 (UTC)","url":"/announcements/article/60001","release_timestamp":"1780134000"}
    ]}}}}
    </script>
    """

    rows = provider._parse_page(html, "newspotlistings")

    assert len(rows) == 1
    assert rows[0].kind == AnnouncementKind.LISTING
    assert rows[0].symbols == ["NEST"]
    assert rows[0].market_type == "spot"
    assert rows[0].event_time == datetime(2026, 5, 30, 10, 0, tzinfo=UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize(("include_details", "detail_content"), [
    (False, ""),
    (True, ""),
    (True, "NEST/USDT trading will open at 2026-05-30 11:00 UTC."),
])
async def test_gate_reuses_page_rows_unless_details_are_available(
    monkeypatch, include_details, detail_content,
) -> None:
    page = '<script id="__NEXT_DATA__" type="application/json">' + json.dumps({
        "props": {"pageProps": {"listData": {"list": [{
            "id": "60001", "title": "Gate to List NEST (NEST) for Spot Trading",
            "brief": "NEST/USDT trading will open at 2026-05-30 10:00 UTC.",
            "url": "/announcements/article/60001", "release_timestamp": "1780134000",
        }]}}},
    }) + '</script>'
    detail_requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/announcements/article/60001":
            detail_requests.append(str(request.url))
            return httpx.Response(200, text=detail_content)
        assert request.url.host == "apim.gateapi.io"
        return httpx.Response(200, text=page)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GateAnnouncementProvider(client=client, now_fn=lambda: BASE_TIME)
        parse_page = provider._parse_page
        parsed = []

        def parse_spy(html, category, *, content_by_key=None):
            rows = parse_page(html, category, content_by_key=content_by_key)
            parsed.append((category, content_by_key, rows))
            return rows

        monkeypatch.setattr(provider, "_parse_page", parse_spy)
        rows = await provider.fetch(include_details=include_details)

    expected_rows = []
    for category in provider.categories:
        calls = [call for call in parsed if call[0] == category]
        # Detail fetches await, so the second parse keeps its fresh clock even
        # when every detail fails; only the headline path reuses the first parse.
        assert len(calls) == (2 if include_details else 1)
        assert calls[0][1] is None
        if include_details:
            has_details = bool(detail_content) and bool(calls[0][2])
            assert calls[1][1] == ({"60001": detail_content} if has_details else {})
        expected_rows.extend(calls[-1][2])
    assert len(rows) == len(provider.categories)
    assert all(row is expected for row, expected in zip(rows, expected_rows, strict=True))
    assert all(row.event_time == datetime(
        2026, 5, 30, 11 if include_details and detail_content else 10, tzinfo=UTC,
    ) for row in rows)
    assert len(detail_requests) == (len(provider.categories) if include_details else 0)


@pytest.mark.asyncio
async def test_gate_fetches_article_and_continues_if_other_category_fails() -> None:
    url = "https://www.gate.com/announcements/article/60001"
    page = """<script id="__NEXT_DATA__" type="application/json">
    {"props":{"pageProps":{"listData":{"list":[
      {"id":60001,"title":"Gate to List NEST (NEST) for Spot Trading",
       "brief":"NEST Spot Trading Start Time: May 30, 2026, 10:00 (UTC)",
       "url":"/announcements/article/60001","release_timestamp":"1780134000"}
    ]}}}}</script>"""

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == url:
            return httpx.Response(200, text=(
                "<article>Deposits will open at May 30, 2026 08:00 (UTC). "
                "Spot trading will open at May 30, 2026 10:00 (UTC). "
                "Withdrawals will open at May 31, 2026 10:00 (UTC).</article>"
            ))
        if str(request.url).endswith("/newspotlistings"):
            return httpx.Response(200, text=page)
        return httpx.Response(567)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rows = await GateAnnouncementProvider(client=client, now_fn=lambda: datetime(2026, 5, 30, 7, 0, tzinfo=UTC)).fetch()
    assert len(rows) == 1
    assert [item.note for item in rows[0].event_schedule] == ["充币开放", "现货交易开盘", "提币开放"]
    assert rows[0].event_time == datetime(2026, 5, 30, 10, 0, tzinfo=UTC)


def test_hyperliquid_state_change_notification_uses_observation_time() -> None:
    row = announcement(exchange="hyperliquid", source="hyperliquid-meta-universe")
    message = build_announcement_alert_message(row)
    assert "监测时间: 2026-05-30 16:00:00 UTC+8" in message
    assert "公告时间:" not in message


@pytest.mark.asyncio
async def test_hyperliquid_provider_records_meta_universe_changes() -> None:
    db = await connect_database(":memory:")
    try:
        await initialize_schema(db)
        repo = AnnouncementRepository(db)
        await repo.set_provider_state(
            "hyperliquid:meta-universe",
            {"symbols": {"BTC": False, "OLD": False, "DOGE": False}},
        )
        await repo.create_if_new(
            ExchangeAnnouncement(
                exchange="hyperliquid",
                announcement_id="baseline:BTC",
                kind=AnnouncementKind.LISTING,
                title="Hyperliquid currently lists BTC perpetual market",
                url="https://hyperliquid.gitbook.io/hyperliquid-docs",
                source="hyperliquid-meta-universe",
                category="meta-universe:baseline",
                symbols=["BTC"],
                market_type="futures",
                published_at=BASE_TIME,
                fetched_at=BASE_TIME,
            )
        )
        provider = HyperliquidAnnouncementProvider(
            client=None,
            repository=repo,
            now_fn=lambda: BASE_TIME,
        )

        rows = await provider._parse_payload(
            {
                "universe": [
                    {"name": "BTC"},
                    {"name": "NEW"},
                    {"name": "DOGE", "isDelisted": True},
                ]
            }
        )

        assert [(row.kind, row.title) for row in rows] == [
            (AnnouncementKind.LISTING, "Hyperliquid listed NEW perpetual market"),
            (AnnouncementKind.DELISTING, "Hyperliquid delisted DOGE perpetual market"),
            (AnnouncementKind.DELISTING, "Hyperliquid delisted OLD perpetual market"),
        ]
        state = await repo.get_provider_state("hyperliquid:meta-universe")
        assert state == {"symbols": {"BTC": False, "DOGE": True, "NEW": False}}
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_hyperliquid_provider_emits_initial_baseline_records() -> None:
    db = await connect_database(":memory:")
    try:
        await initialize_schema(db)
        repo = AnnouncementRepository(db)
        provider = HyperliquidAnnouncementProvider(
            client=None,
            repository=repo,
            now_fn=lambda: BASE_TIME,
        )

        rows = await provider._parse_payload(
            {
                "universe": [
                    {"name": "BTC"},
                    {"name": "ETH"},
                    {"name": "OLD", "isDelisted": True},
                ]
            }
        )

        assert [(row.announcement_id, row.title) for row in rows] == [
            ("baseline:BTC", "Hyperliquid currently lists BTC perpetual market"),
            ("baseline:ETH", "Hyperliquid currently lists ETH perpetual market"),
        ]
        assert all(row.category == "meta-universe:baseline" for row in rows)
        assert all(row.market_type == "futures" for row in rows)
    finally:
        await db.close()
