"""taoli1 原生跨所变盘哨兵（Arb Sentinel）全栈后端单测（覆盖 4 P0 + 4 P1 + 3 P2 + 401/403/200 鉴权）。"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.security import COOKIE_NAME
from app.db.auth import AuthStore, session_hash
from app.db.database import connect_database
from app.db.repositories import SettingsRepository
from app.db.schema import initialize_schema
from app.exchanges.base import ExchangeRequestError
from app.main import create_app
from app.models.arb_sentinel import (
    ArbSentinelConfig,
    ArbSentinelUpsertRequest,
    ArbSentinelWatchItem,
    MAX_ARB_SENTINEL_SYMBOLS,
    normalize_sentinel_symbol,
)
from app.models.index_component import IndexComponent, IndexComponentSnapshot
from app.models.market import MarketSnapshot, MarketType
from app.models.settings import RiskSettings
from app.runtime import cache_census
from app.services.arb_sentinel import (
    ArbSentinelService,
    SentinelAlertEvent,
    SentinelDwVenue,
    SentinelMarketView,
    SentinelPerpQuote,
    SymbolSentinelState,
    extract_symbol_views_batch,
    format_sentinel_alert_text,
    normalize_constituent_weights,
)
from app.services.feishu import FeishuConfig, FeishuNotifier
from app.services.index_components import EmptyIndexComponentProvider, MultiIndexComponentProvider
from app.services.snapshot_store import SnapshotStore


def _mk_market(
    exchange: str,
    *,
    symbol: str = "INITUSDT",
    base: str = "INIT",
    quote: str = "USDT",
    raw_symbol: str | None = None,
    market_type: MarketType = MarketType.FUTURE,
    bid: float = 0.1600,
    ask: float = 0.1604,
    mark_price: float | None = 0.1602,
    index_price: float | None = 0.1600,
    premium_index_pct: float | None = None,
    funding_rate_pct: float | None = -0.5,
    funding_interval_hours: int | None = 1,
    volume_24h_usdt: float = 5_000_000.0,
    timestamp: datetime | None = None,
    dex: str | None = None,
    tradfi_underlying_type: str | None = None,
    asset_id: str | None = "asset:INIT",
    identity_status: str = "verified",
    unit_status: str = "verified",
    identity_collision: bool = False,
    identity_enforced: bool = False,
    symbol_alias_price_multiplier: float = 1.0,
    original_quote_currency: str | None = None,
    quote_conversion_rate: float = 1.0,
    quote_conversion_source: str | None = None,
    contract_kind: str = "linear",
) -> MarketSnapshot:
    ts = timestamp or datetime(2026, 12, 22, 6, 30, 0, tzinfo=UTC)
    return MarketSnapshot(
        symbol=symbol,
        base=base,
        quote=quote,
        exchange=exchange,
        market_type=market_type,
        bid=bid,
        ask=ask,
        volume_24h_usdt=volume_24h_usdt,
        funding_rate_pct=funding_rate_pct,
        funding_interval_hours=funding_interval_hours,
        premium_index_pct=premium_index_pct,
        mark_price=mark_price,
        index_price=index_price,
        timestamp=ts,
        raw_symbol=raw_symbol or symbol,
        dex=dex,
        tradfi_underlying_type=tradfi_underlying_type,
        asset_id=asset_id,
        identity_status=identity_status,
        unit_status=unit_status,
        identity_collision=identity_collision,
        identity_enforced=identity_enforced,
        symbol_alias_price_multiplier=symbol_alias_price_multiplier,
        original_quote_currency=original_quote_currency,
        quote_conversion_rate=quote_conversion_rate,
        quote_conversion_source=quote_conversion_source,
        contract_kind=contract_kind,
    )


def _mk_view(
    symbol: str = "INIT",
    *,
    ts: float = 1_798_000_000.0,
    perps: dict[str, SentinelPerpQuote] | None = None,
    spots: dict[str, float] | None = None,
    dw_venues: dict[str, SentinelDwVenue] | None = None,
) -> SentinelMarketView:
    return SentinelMarketView(
        symbol=symbol,
        ts=ts,
        perps=perps or {},
        spots=spots or {},
        dw_venues=dw_venues or {},
    )


# ---------------------------------------------------------------------------
# P0-1: 跨所行情抽取、防串台、现货 USDT 硬过滤、倍率与 USDC FX 归一
# ---------------------------------------------------------------------------


def test_normalize_sentinel_symbol_and_kava_safety() -> None:
    assert normalize_sentinel_symbol("init") == "INIT"
    assert normalize_sentinel_symbol("INITUSDT") == "INIT"
    assert normalize_sentinel_symbol("INIT-USDT-SWAP") == "INIT"
    assert normalize_sentinel_symbol("1000PEPEUSDT") == "PEPE"
    assert normalize_sentinel_symbol("kPEPE") == "PEPE"
    assert normalize_sentinel_symbol("KAVAUSDT") == "KAVA"
    assert normalize_sentinel_symbol("1INCHUSDT") == "1INCH"
    for bad in ("", "*", "xyz:INIT", "INIT BTC", "USDT"):
        with pytest.raises(ValueError):
            normalize_sentinel_symbol(bad)


def test_p0_1_snapshot_filtering_spot_usdt_only_multiplier_and_usdc_fx() -> None:
    now = datetime(2026, 12, 22, 6, 30, 0, tzinfo=UTC)
    markets = [
        # 主锚定参考永续：Binance INITUSDT
        _mk_market("binance", bid=0.160, ask=0.161, mark_price=0.1605, index_price=0.1600, volume_24h_usdt=20_000_000, timestamp=now),
        # 合法 Gate 现货 USDT
        _mk_market("gate", market_type=MarketType.SPOT, bid=0.240, ask=0.242, mark_price=None, index_price=None, volume_24h_usdt=3_000_000, timestamp=now),
        # 恶意非 USDT 现货（INIT/BTC，高成交量，绝不可覆写 INIT/USDT 现货！）
        _mk_market("gate", symbol="INITBTC", base="INIT", quote="BTC", raw_symbol="INIT_BTC", market_type=MarketType.SPOT, bid=0.000002, ask=0.0000021, volume_24h_usdt=99_000_000, timestamp=now),
        # 过期快照（>30s）应剔除
        _mk_market("bybit", bid=0.190, ask=0.191, timestamp=now - timedelta(seconds=35)),
        # TradFi / identity conflict / collision无asset_id / HL非main DEX / 白名单外交易所 均应剔除
        _mk_market("okx", bid=0.170, ask=0.171, tradfi_underlying_type="stock", timestamp=now),
        _mk_market("bitget", bid=0.170, ask=0.171, identity_status="conflict", timestamp=now),
        _mk_market("hyperliquid", bid=0.155, ask=0.156, dex="xyz", timestamp=now),
        _mk_market("mexc", bid=0.150, ask=0.151, timestamp=now),
        # Hyperliquid main USDC FX 转换快照（bid/ask 已换算 USDT，mark/index 需乘 quote_conversion_rate=1.005，但 prem 保持原始 USDC 口径）
        _mk_market(
            "hyperliquid",
            symbol="INITUSDT",
            raw_symbol="INIT",
            dex="main",
            bid=0.15075,
            ask=0.151755,
            mark_price=0.1500,   # raw USDC
            index_price=0.1600,  # raw USDC -> raw prem = -6.25%
            original_quote_currency="USDC",
            quote_conversion_rate=1.005,
            quote_conversion_source="Binance public USDCUSDT bookTicker",
            timestamp=now,
        ),
        # 同所不同 asset_id 应被 same_asset_eligible 过滤
        _mk_market("gate", bid=0.500, ask=0.505, asset_id="asset:FAKE_INIT", timestamp=now),
        # ignored_exchanges 测试：bitget 有效但被忽略
        _mk_market("bitget", symbol="INITUSDT", bid=0.165, ask=0.166, identity_status="verified", timestamp=now),
    ]

    views, refs, comps = extract_symbol_views_batch(
        markets,
        {"INIT"},
        now_dt=now,
        ignored_exchanges=frozenset({"bitget"}),
    )
    view = views["INIT"]
    assert refs["INIT"] is not None and refs["INIT"].exchange == "binance"
    assert set(view.perps.keys()) == {"binance", "hyperliquid"}
    assert "gate" in view.spots and view.spots["gate"] == pytest.approx(0.241, abs=1e-6)
    hl = view.perps["hyperliquid"]
    assert hl.mark == pytest.approx(0.1500 * 1.005, abs=1e-6)
    assert hl.index == pytest.approx(0.1600 * 1.005, abs=1e-6)
    assert hl.prem_pct == pytest.approx(-6.25, abs=1e-4)
    assert "binance" in comps["INIT"] and "hyperliquid" not in comps["INIT"]

    # 倍率归一（1000PEPE / kPEPE / 已缩放 alias 绝不二次除 / KAVA 不剥 K）
    mult_markets = [
        _mk_market("binance", symbol="1000PEPEUSDT", base="1000PEPE", raw_symbol="1000PEPEUSDT", bid=10.0, ask=10.2, mark_price=10.1, index_price=10.0, asset_id="asset:PEPE", timestamp=now),
        _mk_market("hyperliquid", symbol="KPEPEUSDT", base="KPEPE", raw_symbol="kPEPE", dex="main", bid=10.5, ask=10.6, mark_price=10.55, index_price=10.0, asset_id="asset:PEPE", timestamp=now),
        # 已被 alias 缩放至单币（symbol_alias_price_multiplier=0.001），不可再除 1000
        _mk_market("gate", symbol="PEPEUSDT", base="PEPE", raw_symbol="1000PEPE_USDT", bid=0.0103, ask=0.0104, mark_price=0.01035, index_price=0.0100, symbol_alias_price_multiplier=0.001, asset_id="asset:PEPE", timestamp=now),
        # KAVA 与 AVA 绝不串台
        _mk_market("binance", symbol="KAVAUSDT", base="KAVA", raw_symbol="KAVAUSDT", bid=0.50, ask=0.51, asset_id="asset:KAVA", timestamp=now),
        _mk_market("binance", symbol="AVAUSDT", base="AVA", raw_symbol="AVAUSDT", bid=0.80, ask=0.81, asset_id="asset:AVA", timestamp=now),
    ]
    m_views, _, _ = extract_symbol_views_batch(mult_markets, {"PEPE", "KAVA", "AVA"}, now_dt=now)
    assert m_views["PEPE"].perps["binance"].bid == pytest.approx(0.0100, abs=1e-8)
    assert m_views["PEPE"].perps["hyperliquid"].bid == pytest.approx(0.0105, abs=1e-8)
    assert m_views["PEPE"].perps["gate"].bid == pytest.approx(0.0103, abs=1e-8)
    assert m_views["KAVA"].perps["binance"].bid == pytest.approx(0.50, abs=1e-8)
    assert m_views["AVA"].perps["binance"].bid == pytest.approx(0.80, abs=1e-8)


# ---------------------------------------------------------------------------
# P0-2 + P1-3: PingDeck 卡片格式契约 + send_text_confirmed 失败不提交冷却且可重试
# ---------------------------------------------------------------------------


def test_p0_2_card_format_contract() -> None:
    view = _mk_view(
        "INIT",
        perps={
            "gate": SentinelPerpQuote("gate", "INIT_USDT", bid=0.220, ask=0.221, mark=0.2205, index=0.220, prem_pct=0.23, fr_pct=-0.1, interval_h=4.0, constituents={"gate": 50.0, "okx": 50.0}),
            "hyperliquid": SentinelPerpQuote("hyperliquid", "INIT", bid=0.160, ask=0.161, mark=0.1605, index=0.165, prem_pct=-2.7, fr_pct=-1.8, interval_h=1.0),
        },
        spots={"gate": 0.230},
        dw_venues={
            "binance": SentinelDwVenue("binance", "ok", "disabled", "disabled", True),
            "gate": SentinelDwVenue("gate", "ok", "disabled", "disabled", True),
        },
    )
    st = SymbolSentinelState(symbol="INIT", isolated_spots={"gate": 0.250})
    ev = SentinelAlertEvent(
        code="S1_COMP_GATE",
        title="🚨【P0 变盘】[INIT] Gate 指数成分异动：" + "A" * 200,
        priority="critical",
        detail="详情文本 " + "X" * 2500,
        action="立刻点启【多 HL / 空 Gate】！",
        kind="arb_sentinel",
        level="urgent",
    )
    text = format_sentinel_alert_text(ev, view, st)
    lines = text.splitlines()
    assert len(text) <= 1800
    assert len(lines[0]) <= 160
    # 第 2~5 行满足 <= 4 行 KV 网格契约
    kv_lines = [ln for ln in lines[1:5] if "：" in ln and not ln.startswith("触发详情")]
    assert 1 <= len(kv_lines) <= 4
    for kv in kv_lines:
        k, _, v = kv.partition("：")
        assert " " not in k and len(k) <= 18
        assert len(v) <= 36 and "http://" not in v and "https://" not in v
    assert "**行动指引**：" in text


@pytest.mark.asyncio
async def test_p1_3_feishu_send_text_confirmed_and_retry_without_committing_state() -> None:
    # 1) FeishuNotifier.send_text_confirmed 在 journal_only 下 await 写库并返回布尔结果
    notifier = FeishuNotifier(FeishuConfig(webhook_url="", journal_only=True))
    assert notifier.can_send_text is True
    assert await notifier.send_text_confirmed("no repo", kind="arb_sentinel", level="urgent") is False

    fail_repo = SimpleNamespace(record=AsyncMock(side_effect=RuntimeError("sqlite locked")))
    notifier.event_repo = fail_repo
    assert await notifier.send_text_confirmed("fail write", kind="arb_sentinel", level="urgent") is False

    ok_repo = SimpleNamespace(record=AsyncMock(return_value=1))
    notifier.event_repo = ok_repo
    assert await notifier.send_text_confirmed("ok write", kind="arb_sentinel", symbol="INITUSDT", level="urgent") is True
    ok_repo.record.assert_awaited_once()
    call_kw = ok_repo.record.await_args.kwargs
    assert call_kw["kind"] == "arb_sentinel" and call_kw["level"] == "urgent"

    # 2) 哨兵在 send_text_confirmed 返回 False 时绝不提交冷却与状态跃迁，下一拍自动重试成功
    db = await connect_database(":memory:", uri=False)
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)
        store = SnapshotStore()
        now_dt = datetime(2026, 12, 22, 6, 30, 0, tzinfo=UTC)
        store.set_all_markets([
            _mk_market("binance", bid=0.160, ask=0.161, mark_price=0.1605, index_price=0.1600, timestamp=now_dt),
        ])
        deliver_results = iter([False, True])
        sent_calls: list[dict] = []

        class _FakeNotifier:
            can_send_text = True

            async def send_text_confirmed(self, text: str, **kwargs) -> bool:
                sent_calls.append({"text": text, **kwargs})
                return next(deliver_results)

        svc = ArbSentinelService(
            store=store,
            settings_repo=repo,
            feishu_notifier=_FakeNotifier(),
            now_fn=lambda: now_dt,
        )
        _, saved, prev = await repo.upsert_arb_sentinel_watch(ArbSentinelWatchItem(symbol="INIT"))
        svc.on_watch_upserted(saved, prev_item=prev)

        # 首拍：投递失败 -> pending_startup_alert 保持 True
        await svc.run_once()
        assert len(sent_calls) == 1
        assert sent_calls[0]["kind"] == "price_watch" and sent_calls[0]["level"] == "normal"
        assert svc._states["INIT"].pending_startup_alert is True

        # 次拍：重试投递成功 -> pending_startup_alert 置 False
        await svc.run_once()
        assert len(sent_calls) == 2
        assert svc._states["INIT"].pending_startup_alert is False
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# P0-3 + P0-4: 5 所指数权重归一化、400/404 负缓存、Empty 兼容、5 所充提错峰限额
# ---------------------------------------------------------------------------


def test_p0_3_weight_normalization_and_s1_unconditional_set_change() -> None:
    # 0~1 小数归一化 + 来源别名合并
    w1 = normalize_constituent_weights([
        IndexComponent(source="Gate.io", symbol="INIT_USDT", weight=0.35),
        IndexComponent(source="gateio", symbol="INIT_USDC", weight=0.15),
        IndexComponent(source="HuobiPro", symbol="initusdt", weight=0.50),
    ])
    assert w1 == {"gate": 50.0, "htx": 50.0}

    # 全 None 权重按等权 100 / N
    w2 = normalize_constituent_weights([
        IndexComponent(source="binance", symbol="INITUSDT", weight=None),
        IndexComponent(source="okx", symbol="INIT-USDT", weight=None),
    ])
    assert w2 == {"binance": 50.0, "okx": 50.0}

    # 已是 0~100 百分点不再乘 100
    w3 = normalize_constituent_weights([
        IndexComponent(source="binance", symbol="INITUSDT", weight=60.0),
        IndexComponent(source="okx", symbol="INIT-USDT", weight=40.0),
    ])
    assert w3 == {"binance": 60.0, "okx": 40.0}

    # S1：成分集合增删无条件触发（即使新增权重仅 2% < weight_drop_pct=5%），且须连续 2 轮独立样本确认防单拍抖动
    svc = ArbSentinelService(store=SnapshotStore(), settings_repo=SimpleNamespace())  # type: ignore[arg-type]
    item = ArbSentinelWatchItem(symbol="INIT", config=ArbSentinelConfig(weight_drop_pct=5.0))
    st = SymbolSentinelState(symbol="INIT")
    v1 = _mk_view("INIT", ts=1000.0, perps={
        "binance": SentinelPerpQuote("binance", "INITUSDT", 0.16, 0.161, 0.1605, 0.16, 0.3, -0.1, 4.0, {"gate": 50.0, "okx": 50.0}),
    })
    svc.evaluate_symbol(st, v1, item)

    # 第 1 轮检出新增 htx(2.0%)：进入待确认态，暂不发告警、不覆写 comp_ref
    v2 = _mk_view("INIT", ts=1030.0, perps={
        "binance": SentinelPerpQuote("binance", "INITUSDT", 0.16, 0.161, 0.1605, 0.16, 0.3, -0.1, 4.0, {"gate": 48.0, "okx": 50.0, "htx": 2.0}),
    })
    evs1, _, _ = svc.evaluate_symbol(st, v2, item)
    assert evs1 == []
    assert st.comp_ref["binance"] == {"gate": 50.0, "okx": 50.0}
    assert "binance" in st.comp_pending_diff

    # 非成分轮询拍（fresh_comp_exchanges=frozenset()）：缓存的旧成分绝不得推进第 2 轮确认
    evs_cached, _, _ = svc.evaluate_symbol(st, v2, item, fresh_comp_exchanges=frozenset())
    assert evs_cached == []

    # 第 2 轮独立样本仍检出新增 htx(2.0%)：确认触发 S1 P0
    v3 = _mk_view("INIT", ts=1038.0, perps={
        "binance": SentinelPerpQuote("binance", "INITUSDT", 0.16, 0.161, 0.1605, 0.16, 0.3, -0.1, 4.0, {"gate": 48.0, "okx": 50.0, "htx": 2.0}),
    })
    evs, _, _ = svc.evaluate_symbol(st, v3, item)
    assert len(evs) == 1
    assert evs[0].code == "S1_COMP_BINANCE"
    assert evs[0].kind == "arb_sentinel" and evs[0].level == "urgent"
    assert "+htx(2.0%)" in evs[0].title
    assert evs[0].commit is not None
    evs[0].commit()
    assert st.comp_ref["binance"] == {"gate": 48.0, "okx": 50.0, "htx": 2.0}
    assert "binance" not in st.comp_pending_diff


def test_s1_two_poll_debounce_suppresses_gate_single_drop_jitter_and_unrelated_glitches() -> None:
    """Gate 接口偶发 1 拍丢 bybit_future（16.7%→0%→16.7%）及跨源随机毛刺必须 0 误报，冷却期禁静默覆写 comp_ref。"""
    svc = ArbSentinelService(store=SnapshotStore(), settings_repo=SimpleNamespace())  # type: ignore[arg-type]
    item = ArbSentinelWatchItem(symbol="INIT", config=ArbSentinelConfig(weight_drop_pct=5.0))
    st = SymbolSentinelState(symbol="INIT")
    normal_gate = {"binance": 33.3, "okx": 25.0, "bitget": 25.0, "bybit_future": 16.7}

    # 基线建线
    svc.evaluate_symbol(
        st,
        _mk_view("INIT", ts=2000.0, perps={"gate": SentinelPerpQuote("gate", "INITUSDT", 0.2, 0.201, 0.2, 0.2, 0.0, -0.1, 4.0, normal_gate)}),
        item,
    )
    assert st.comp_ref["gate"] == normal_gate

    # 第 1 拍：Gate 偶发丢 bybit_future -> 挂待确认，0 告警，基线不动
    dropped_gate = {"binance": 40.0, "okx": 30.0, "bitget": 30.0}
    evs1, _, _ = svc.evaluate_symbol(
        st,
        _mk_view("INIT", ts=2025.0, perps={"gate": SentinelPerpQuote("gate", "INITUSDT", 0.2, 0.201, 0.2, 0.2, 0.0, -0.1, 4.0, dropped_gate)}),
        item,
        fresh_comp_exchanges={"gate"},
    )
    assert evs1 == []
    assert st.comp_ref["gate"] == normal_gate

    # 第 2 拍：Gate 恢复正常 -> 清除待确认，全程 0 告警
    evs2, _, _ = svc.evaluate_symbol(
        st,
        _mk_view("INIT", ts=2033.0, perps={"gate": SentinelPerpQuote("gate", "INITUSDT", 0.2, 0.201, 0.2, 0.2, 0.0, -0.1, 4.0, normal_gate)}),
        item,
        fresh_comp_exchanges={"gate"},
    )
    assert evs2 == []
    assert "gate" not in st.comp_pending_diff
    assert st.comp_ref["gate"] == normal_gate

    # 跨源不相关毛刺（严格 100% 归一化样本）：第 1 拍丢 bybit_future(16.7%) 导致 binance/okx/bitget 被动涨 5~6.7%，
    # 第 2 拍 bybit_future 恢复但改为丢 okx(25%) 导致 binance/bitget/bybit_future 被动涨 -> 被动漂移被剔除，签名无交集，重置 streak=1 不误报！
    drop_bybit_norm = {"binance": 40.0, "okx": 30.0, "bitget": 30.0}
    drop_okx_norm = {"binance": 44.4, "bitget": 33.3, "bybit_future": 22.3}
    assert svc.evaluate_symbol(
        st,
        _mk_view("INIT", ts=2060.0, perps={"gate": SentinelPerpQuote("gate", "INITUSDT", 0.2, 0.201, 0.2, 0.2, 0.0, -0.1, 4.0, drop_bybit_norm)}),
        item,
        fresh_comp_exchanges={"gate"},
    )[0] == []
    assert st.comp_pending_diff["gate"][0] == frozenset({"-:bybit_future"})
    assert svc.evaluate_symbol(
        st,
        _mk_view("INIT", ts=2068.0, perps={"gate": SentinelPerpQuote("gate", "INITUSDT", 0.2, 0.201, 0.2, 0.2, 0.0, -0.1, 4.0, drop_okx_norm)}),
        item,
        fresh_comp_exchanges={"gate"},
    )[0] == []
    assert st.comp_pending_diff["gate"][1] == 1
    assert st.comp_pending_diff["gate"][0] == frozenset({"-:okx"})

    # 超过 90s TTL 未复核（即便中途未确认，也按首次观测时间到期）：自动清理 pending
    assert svc.evaluate_symbol(
        st,
        _mk_view("INIT", ts=2200.0, perps={"gate": SentinelPerpQuote("gate", "INITUSDT", 0.2, 0.201, 0.2, 0.2, 0.0, -0.1, 4.0, drop_okx_norm)}),
        item,
        fresh_comp_exchanges=frozenset(),
    )[0] == []
    assert "gate" not in st.comp_pending_diff

    # 真实永久剔除 bybit_future：连 2 轮实锤触发；投递失败时非新鲜重试拍复用 latest_constituents 仍可重试投递且不递增 streak
    assert svc.evaluate_symbol(
        st,
        _mk_view("INIT", ts=2210.0, perps={"gate": SentinelPerpQuote("gate", "INITUSDT", 0.2, 0.201, 0.2, 0.2, 0.0, -0.1, 4.0, dropped_gate)}),
        item,
        fresh_comp_exchanges={"gate"},
    )[0] == []
    evs_real, _, _ = svc.evaluate_symbol(
        st,
        _mk_view("INIT", ts=2218.0, perps={"gate": SentinelPerpQuote("gate", "INITUSDT", 0.2, 0.201, 0.2, 0.2, 0.0, -0.1, 4.0, dropped_gate)}),
        item,
        fresh_comp_exchanges={"gate"},
    )
    assert len(evs_real) == 1 and "-bybit_future(16.7%)" in evs_real[0].title
    # 模拟投递失败未调用 commit：下一拍（非新鲜成分拍）必须仍可重试产出事件，不丢重试链
    evs_retry, _, _ = svc.evaluate_symbol(
        st,
        _mk_view("INIT", ts=2223.0, perps={"gate": SentinelPerpQuote("gate", "INITUSDT", 0.2, 0.201, 0.2, 0.2, 0.0, -0.1, 4.0, dropped_gate)}),
        item,
        fresh_comp_exchanges=frozenset(),
    )
    assert len(evs_retry) == 1 and evs_retry[0].code == "S1_COMP_GATE"
    assert st.comp_pending_diff["gate"][1] == 2  # 重试拍不虚增 streak
    assert evs_retry[0].commit is not None
    evs_retry[0].commit()
    assert st.comp_ref["gate"] == dropped_gate
    assert "gate" not in st.comp_pending_diff

    # 45s 冷却期内连续 2 轮出现新变动（剔除 bitget）：被冷却拦截但不得静默覆写 comp_ref
    drop_bitget = {"binance": 55.0, "okx": 45.0}
    assert svc.evaluate_symbol(
        st,
        _mk_view("INIT", ts=2230.0, perps={"gate": SentinelPerpQuote("gate", "INITUSDT", 0.2, 0.201, 0.2, 0.2, 0.0, -0.1, 4.0, drop_bitget)}),
        item,
        fresh_comp_exchanges={"gate"},
    )[0] == []
    assert svc.evaluate_symbol(
        st,
        _mk_view("INIT", ts=2238.0, perps={"gate": SentinelPerpQuote("gate", "INITUSDT", 0.2, 0.201, 0.2, 0.2, 0.0, -0.1, 4.0, drop_bitget)}),
        item,
        fresh_comp_exchanges={"gate"},
    )[0] == []
    assert st.comp_ref["gate"] == dropped_gate  # 冷却期内绝不静默覆写！
    # 冷却期结束后再次复核即如实补报
    evs_after_cd, _, _ = svc.evaluate_symbol(
        st,
        _mk_view("INIT", ts=2270.0, perps={"gate": SentinelPerpQuote("gate", "INITUSDT", 0.2, 0.201, 0.2, 0.2, 0.0, -0.1, 4.0, drop_bitget)}),
        item,
        fresh_comp_exchanges={"gate"},
    )
    assert len(evs_after_cd) == 1 and "-bitget(30.0%)" in evs_after_cd[0].title


@pytest.mark.asyncio
async def test_p0_3_and_p0_4_negative_cache_empty_provider_and_dw_stagger() -> None:
    db = await connect_database(":memory:", uri=False)
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)
        store = SnapshotStore()
        now_dt = datetime(2026, 12, 22, 6, 30, 0, tzinfo=UTC)
        mono_val = [100.0]

        # 5 个在盯币，测试单拍充提最多调度 3 个、必传 reference_market & cache_seconds=35.0
        symbols = ["AAA", "BBB", "CCC", "DDD", "EEE"]
        mkts = [
            _mk_market("binance", symbol=f"{s}USDT", base=s, raw_symbol=f"{s}USDT", asset_id=f"asset:{s}", timestamp=now_dt)
            for s in symbols
        ]
        store.set_all_markets(mkts)

        # 1) EmptyIndexComponentProvider 兼容不报错
        svc_empty = ArbSentinelService(
            store=store,
            settings_repo=repo,
            index_component_provider=EmptyIndexComponentProvider(),
            now_fn=lambda: now_dt,
            mono_fn=lambda: mono_val[0],
        )
        assert svc_empty._extract_comp_providers() == {}

        # 2) 400/404 负缓存（经 ExchangeRequestError 包装）+ 充提限额 3 币/拍
        comp_calls: list[str] = []

        class _FakeBinanceCompProvider:
            exchange = "binance"

            async def fetch_market_component(self, market: MarketSnapshot) -> IndexComponentSnapshot | None:
                comp_calls.append(market.raw_symbol)
                if market.raw_symbol == "AAAUSDT":
                    req = httpx.Request("GET", "https://fapi.binance.com/fapi/v1/constituents")
                    resp = httpx.Response(404, request=req)
                    err = httpx.HTTPStatusError("404", request=req, response=resp)
                    raise ExchangeRequestError("GET", str(req.url), err) from err
                return IndexComponentSnapshot.from_components(
                    exchange="binance",
                    symbol=market.symbol,
                    components=[IndexComponent(source="Gate.io", symbol=market.symbol, weight=0.6)],
                    source="test",
                    observed_at=now_dt,
                )

        dw_calls: list[dict] = []

        class _FakeTaService:
            async def fetch_spot_transfers_summary(self, symbol: str, **kwargs) -> dict:
                dw_calls.append({"symbol": symbol, **kwargs})
                return {
                    "venues": [
                        {"exchange": "binance", "query_status": "ok", "deposit_state": "disabled", "withdraw_state": "disabled", "has_spot_market": True},
                        {"exchange": "okx", "query_status": "error", "deposit_state": "unknown", "withdraw_state": "unknown", "has_spot_market": False},
                    ]
                }

        svc = ArbSentinelService(
            store=store,
            settings_repo=repo,
            index_component_provider=MultiIndexComponentProvider([_FakeBinanceCompProvider()]),
            trade_availability_service=_FakeTaService(),
            now_fn=lambda: now_dt,
            mono_fn=lambda: mono_val[0],
        )
        for s in symbols:
            _, saved, prev = await repo.upsert_arb_sentinel_watch(ArbSentinelWatchItem(symbol=s))
            svc.on_watch_upserted(saved, prev_item=prev)

        await svc.run_once()
        assert ("binance", "AAAUSDT") in svc._unsupported_comp_until
        assert len(dw_calls) == 3  # 单 8s 拍上限 3 个币种
        for c in dw_calls:
            assert c["cache_seconds"] == 35.0
            assert c["per_exchange_timeout"] == 4.5
            assert c["reference_market"] is not None

        # 26s 后再次轮询：AAAUSDT 仍在 30m 负缓存内不再请求，剩余 2 个币种的充提应在本拍调度
        mono_val[0] += 26.0
        comp_calls.clear()
        dw_calls.clear()
        await svc.run_once()
        assert "AAAUSDT" not in comp_calls
        assert len(dw_calls) == 2
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# P1-1 + P1-2: 6 路状态机边界（S2/S3/S4/S5/S6a/S6b）+ 20币上限 + 修订号防僵尸 + 0拷贝空转
# ---------------------------------------------------------------------------


def test_p1_2_s2_s3_s4_s5_s6_state_machine_rules() -> None:
    svc = ArbSentinelService(store=SnapshotStore(), settings_repo=SimpleNamespace())  # type: ignore[arg-type]
    item = ArbSentinelWatchItem(symbol="INIT")

    # --- S2: 15%->9% 触发 + 15m 重装观察期需 |prem|>=18% 连 6 拍重装 ---
    st_s2 = SymbolSentinelState(symbol="INIT")
    base_ts = 1_798_000_000.0
    svc.evaluate_symbol(st_s2, _mk_view(ts=base_ts, perps={"gate": SentinelPerpQuote("gate", "INIT_USDT", 0.20, 0.201, 0.232, 0.20, 16.0, -0.5, 4.0)}), item)
    evs, _, _ = svc.evaluate_symbol(st_s2, _mk_view(ts=base_ts + 8, perps={"gate": SentinelPerpQuote("gate", "INIT_USDT", 0.20, 0.201, 0.216, 0.20, 8.0, -0.5, 4.0)}), item)
    assert len(evs) == 1 and evs[0].code == "S2_PREM_SNAP_GATE" and evs[0].kind == "arb_sentinel"
    assert evs[0].commit is not None
    evs[0].commit()
    assert "gate" in st_s2.s2_rearm_until

    # 15m 观察期内仅 5 拍 >=18% 后回落不应重装触发
    t = base_ts + 320.0
    for i in range(5):
        evs_obs, _, _ = svc.evaluate_symbol(st_s2, _mk_view(ts=t + i * 8, perps={"gate": SentinelPerpQuote("gate", "INIT_USDT", 0.20, 0.201, 0.24, 0.20, 19.0, -0.5, 4.0)}), item)
        assert evs_obs == []
    evs_drop, _, _ = svc.evaluate_symbol(st_s2, _mk_view(ts=t + 40, perps={"gate": SentinelPerpQuote("gate", "INIT_USDT", 0.20, 0.201, 0.21, 0.20, 4.0, -0.5, 4.0)}), item)
    assert evs_drop == []
    # 连 6 拍 >=18% 完成重装，随后骤缩到 8% 立即再次触发
    for i in range(6):
        evs_obs, _, _ = svc.evaluate_symbol(st_s2, _mk_view(ts=t + 50 + i * 8, perps={"gate": SentinelPerpQuote("gate", "INIT_USDT", 0.20, 0.201, 0.24, 0.20, 18.5, -0.5, 4.0)}), item)
        assert evs_obs == []
    assert "gate" not in st_s2.s2_rearm_until and "gate" in st_s2.deep_prem_venues
    evs_re, _, _ = svc.evaluate_symbol(st_s2, _mk_view(ts=t + 110, perps={"gate": SentinelPerpQuote("gate", "INIT_USDT", 0.20, 0.201, 0.216, 0.20, 8.0, -0.5, 4.0)}), item)
    assert len(evs_re) == 1 and evs_re[0].code == "S2_PREM_SNAP_GATE"

    # --- S3: 严格仅 disabled -> enabled/partial 触发，error/unknown 绝不覆写 dw_prev ---
    st_s3 = SymbolSentinelState(symbol="INIT")
    s3_perps = {"gate": SentinelPerpQuote("gate", "INIT_USDT", 0.20, 0.201, 0.20, 0.20)}
    svc.evaluate_symbol(st_s3, _mk_view(ts=base_ts, perps=s3_perps, dw_venues={"gate": SentinelDwVenue("gate", "ok", "disabled", "disabled", True)}), item)
    # 遭遇查询报错/unknown 不得覆写 dw_prev
    evs_err, _, _ = svc.evaluate_symbol(st_s3, _mk_view(ts=base_ts + 8, perps=s3_perps, dw_venues={"gate": SentinelDwVenue("gate", "error", "unknown", "unknown", True)}), item)
    assert evs_err == [] and st_s3.dw_prev[("gate", "deposit")] == "disabled"
    # disabled -> partial 触发 S3 P0
    evs_reopen, _, _ = svc.evaluate_symbol(st_s3, _mk_view(ts=base_ts + 16, perps=s3_perps, dw_venues={"gate": SentinelDwVenue("gate", "ok", "partial", "disabled", True)}), item)
    assert len(evs_reopen) == 1 and evs_reopen[0].code == "S3_DW_REOPEN" and evs_reopen[0].kind == "arb_sentinel"
    assert evs_reopen[0].commit is not None
    evs_reopen[0].commit()
    assert st_s3.dw_prev[("gate", "deposit")] == "partial"

    # --- S4: >=+15% 连2拍入孤岛 / <+4% 连10拍消解 / 重启陈旧基线不触发假崩盘 ---
    st_s4_restart = SymbolSentinelState(symbol="INIT")
    stale_item = ArbSentinelWatchItem(symbol="INIT", persisted_isolated_spots={"gate": 0.30})
    # 重启首拍已回落至永续附近（0.161 vs 0.160 -> +0.6% < +15%）：应丢弃陈旧基线，不触发 16s 假崩盘
    _, _, removed_stale = svc.evaluate_symbol(
        st_s4_restart,
        _mk_view(ts=base_ts, perps={"binance": SentinelPerpQuote("binance", "INITUSDT", 0.160, 0.160, 0.160, 0.160)}, spots={"gate": 0.161}),
        stale_item,
    )
    assert removed_stale == ["gate"] and "gate" not in st_s4_restart.isolated_spots
    for k in range(3):
        evs_no_crash, _, _ = svc.evaluate_symbol(
            st_s4_restart,
            _mk_view(ts=base_ts + (k + 1) * 8, perps={"binance": SentinelPerpQuote("binance", "INITUSDT", 0.160, 0.160, 0.160, 0.160)}, spots={"gate": 0.161}),
            stale_item,
        )
        assert evs_no_crash == []

    # 正常 2 拍进入孤岛 -> 预警 -> 崩盘 -> 10 拍消解
    st_s4 = SymbolSentinelState(symbol="INIT")
    svc.evaluate_symbol(st_s4, _mk_view(ts=base_ts, perps={"binance": SentinelPerpQuote("binance", "INITUSDT", 0.16, 0.16, 0.16, 0.16)}, spots={"gate": 0.16}), item)
    # 1 拍跳到 +25% 不入孤岛
    _, add1, _ = svc.evaluate_symbol(st_s4, _mk_view(ts=base_ts + 8, perps={"binance": SentinelPerpQuote("binance", "INITUSDT", 0.16, 0.16, 0.16, 0.16)}, spots={"gate": 0.20}), item)
    assert add1 == {} and "gate" not in st_s4.isolated_spots
    # 第 2 拍仍 >=+15% 入孤岛并锚定基线 0.20
    _, add2, _ = svc.evaluate_symbol(st_s4, _mk_view(ts=base_ts + 16, perps={"binance": SentinelPerpQuote("binance", "INITUSDT", 0.16, 0.16, 0.16, 0.16)}, spots={"gate": 0.20}), item)
    assert add2 == {"gate": 0.20} and st_s4.isolated_spots["gate"] == 0.20
    # 连 2 拍跌破 -10% (0.175 -> -12.5%) 发 P1 预警（须避开 5m 暴跌>=10% 的 P0，设 5m 从 0.19 到 0.178 仅 -6.3%，相对基线 -11%）
    st_s4.spot_hist["gate"].clear()
    st_s4.spot_hist["gate"].append((base_ts + 24, 0.185))
    svc.evaluate_symbol(st_s4, _mk_view(ts=base_ts + 32, perps={"binance": SentinelPerpQuote("binance", "INITUSDT", 0.14, 0.14, 0.14, 0.14)}, spots={"gate": 0.178}), item)
    evs_warn, _, _ = svc.evaluate_symbol(st_s4, _mk_view(ts=base_ts + 40, perps={"binance": SentinelPerpQuote("binance", "INITUSDT", 0.14, 0.14, 0.14, 0.14)}, spots={"gate": 0.178}), item)
    assert len(evs_warn) == 1 and evs_warn[0].code == "S4_SPOT_WARN_GATE" and evs_warn[0].kind == "price_watch"
    # 5m 急跌 >=10% 发 P0 崩盘
    evs_crash, _, _ = svc.evaluate_symbol(st_s4, _mk_view(ts=base_ts + 48, perps={"binance": SentinelPerpQuote("binance", "INITUSDT", 0.14, 0.14, 0.14, 0.14)}, spots={"gate": 0.160}), item)
    assert len(evs_crash) == 1 and evs_crash[0].code == "S4_SPOT_CRASH_GATE" and evs_crash[0].kind == "arb_sentinel"
    # 回落 <+4% 连 10 拍自动消解
    removed_final: list[str] = []
    for k in range(10):
        _, _, rem = svc.evaluate_symbol(st_s4, _mk_view(ts=base_ts + 500 + k * 8, perps={"binance": SentinelPerpQuote("binance", "INITUSDT", 0.16, 0.16, 0.16, 0.16)}, spots={"gate": 0.163}), item)
        removed_final.extend(rem)
    assert removed_final == ["gate"] and "gate" not in st_s4.isolated_spots

    # --- S5: 避开 :00:00~:00:25 整点瞬态 + 连2拍间隔>=8s + 低价多腿缩频 P1 / 高价腿缩频 P0 / 扩频 P0 ---
    st_s5 = SymbolSentinelState(symbol="INIT")
    t_normal = datetime(2026, 12, 22, 6, 30, 0, tzinfo=UTC).timestamp()
    svc.evaluate_symbol(st_s5, _mk_view(ts=t_normal, perps={
        "okx": SentinelPerpQuote("okx", "INIT-USDT-SWAP", 0.160, 0.161, 0.1605, 0.160, 0.3, -0.2, 4.0),
        "gate": SentinelPerpQuote("gate", "INIT_USDT", 0.200, 0.201, 0.2005, 0.200, 0.2, -0.2, 4.0),
    }), item)
    # 整点 :00:10 OKX 瞬态不触发
    t_blackout = datetime(2026, 12, 22, 7, 0, 10, tzinfo=UTC).timestamp()
    evs_blk, _, _ = svc.evaluate_symbol(st_s5, _mk_view(ts=t_blackout, perps={
        "okx": SentinelPerpQuote("okx", "INIT-USDT-SWAP", 0.160, 0.161, 0.1605, 0.160, 0.3, -0.2, 1.0),
        "gate": SentinelPerpQuote("gate", "INIT_USDT", 0.200, 0.201, 0.2005, 0.200, 0.2, -0.2, 4.0),
    }), item)
    assert evs_blk == [] and st_s5.interval_ref["okx"] == 4.0
    # 正常时段连 2 拍（间隔 <8s 不触发，>=8s 触发）
    t_ok = datetime(2026, 12, 22, 7, 1, 0, tzinfo=UTC).timestamp()
    # 低价多腿 OKX 缩频 4h -> 1h => P1 利好
    evs1, _, _ = svc.evaluate_symbol(st_s5, _mk_view(ts=t_ok, perps={
        "okx": SentinelPerpQuote("okx", "INIT-USDT-SWAP", 0.160, 0.161, 0.1605, 0.160, 0.3, -0.2, 1.0),
        "gate": SentinelPerpQuote("gate", "INIT_USDT", 0.200, 0.201, 0.2005, 0.200, 0.2, -0.2, 4.0),
    }), item)
    assert evs1 == []
    evs2, _, _ = svc.evaluate_symbol(st_s5, _mk_view(ts=t_ok + 4.0, perps={
        "okx": SentinelPerpQuote("okx", "INIT-USDT-SWAP", 0.160, 0.161, 0.1605, 0.160, 0.3, -0.2, 1.0),
        "gate": SentinelPerpQuote("gate", "INIT_USDT", 0.200, 0.201, 0.2005, 0.200, 0.2, -0.2, 4.0),
    }), item)
    assert evs2 == []  # 间隔仅 4s < 8s
    evs3, _, _ = svc.evaluate_symbol(st_s5, _mk_view(ts=t_ok + 8.5, perps={
        "okx": SentinelPerpQuote("okx", "INIT-USDT-SWAP", 0.160, 0.161, 0.1605, 0.160, 0.3, -0.2, 1.0),
        "gate": SentinelPerpQuote("gate", "INIT_USDT", 0.200, 0.201, 0.2005, 0.200, 0.2, -0.2, 4.0),
    }), item)
    assert len(evs3) == 1 and evs3[0].code == "S5_INT_SHORT_OKX" and evs3[0].kind == "price_watch" and evs3[0].level == "normal"
    assert evs3[0].commit is not None
    evs3[0].commit()

    # 高价腿 Gate 缩频 4h -> 1h => P0 急报；随后 Gate 扩频 1h -> 4h => P0 急报
    evs_hi1, _, _ = svc.evaluate_symbol(st_s5, _mk_view(ts=t_ok + 20.0, perps={
        "okx": SentinelPerpQuote("okx", "INIT-USDT-SWAP", 0.160, 0.161, 0.1605, 0.160, 0.3, -0.2, 1.0),
        "gate": SentinelPerpQuote("gate", "INIT_USDT", 0.200, 0.201, 0.2005, 0.200, 0.2, -0.2, 1.0),
    }), item)
    assert evs_hi1 == []
    evs_hi2, _, _ = svc.evaluate_symbol(st_s5, _mk_view(ts=t_ok + 29.0, perps={
        "okx": SentinelPerpQuote("okx", "INIT-USDT-SWAP", 0.160, 0.161, 0.1605, 0.160, 0.3, -0.2, 1.0),
        "gate": SentinelPerpQuote("gate", "INIT_USDT", 0.200, 0.201, 0.2005, 0.200, 0.2, -0.2, 1.0),
    }), item)
    assert len(evs_hi2) == 1 and evs_hi2[0].code == "S5_INT_SHORT_GATE" and evs_hi2[0].kind == "arb_sentinel" and evs_hi2[0].level == "urgent"
    evs_hi2[0].commit()  # type: ignore[misc]

    # Gate 1h 极端负费率 <= -1.3% -> >= -0.8% => P0 失速急报
    svc.evaluate_symbol(st_s5, _mk_view(ts=t_ok + 40.0, perps={
        "okx": SentinelPerpQuote("okx", "INIT-USDT-SWAP", 0.160, 0.161, 0.1605, 0.160, 0.3, -0.2, 1.0),
        "gate": SentinelPerpQuote("gate", "INIT_USDT", 0.200, 0.201, 0.2005, 0.200, 0.2, -1.6, 1.0),
    }), item)
    evs_fade, _, _ = svc.evaluate_symbol(st_s5, _mk_view(ts=t_ok + 48.0, perps={
        "okx": SentinelPerpQuote("okx", "INIT-USDT-SWAP", 0.160, 0.161, 0.1605, 0.160, 0.3, -0.2, 1.0),
        "gate": SentinelPerpQuote("gate", "INIT_USDT", 0.200, 0.201, 0.2005, 0.200, 0.2, -0.7, 1.0),
    }), item)
    assert len(evs_fade) == 1 and evs_fade[0].code == "S5_FR_FADE_GATE" and evs_fade[0].kind == "arb_sentinel"

    # Gate 扩频 1h -> 4h => P0
    svc.evaluate_symbol(st_s5, _mk_view(ts=t_ok + 60.0, perps={
        "okx": SentinelPerpQuote("okx", "INIT-USDT-SWAP", 0.160, 0.161, 0.1605, 0.160, 0.3, -0.2, 1.0),
        "gate": SentinelPerpQuote("gate", "INIT_USDT", 0.200, 0.201, 0.2005, 0.200, 0.2, -0.2, 4.0),
    }), item)
    evs_lng, _, _ = svc.evaluate_symbol(st_s5, _mk_view(ts=t_ok + 69.0, perps={
        "okx": SentinelPerpQuote("okx", "INIT-USDT-SWAP", 0.160, 0.161, 0.1605, 0.160, 0.3, -0.2, 1.0),
        "gate": SentinelPerpQuote("gate", "INIT_USDT", 0.200, 0.201, 0.2005, 0.200, 0.2, -0.2, 4.0),
    }), item)
    assert len(evs_lng) == 1 and evs_lng[0].code == "S5_INT_LONG_GATE" and evs_lng[0].kind == "arb_sentinel"

    # --- S2 路径 B: 3m 内从 >=11% 急缩 >=8% 至 <=5% ---
    st_s2b = SymbolSentinelState(symbol="INIT")
    svc.evaluate_symbol(st_s2b, _mk_view(ts=base_ts, perps={"bybit": SentinelPerpQuote("bybit", "INITUSDT", 0.18, 0.181, 0.2016, 0.18, 12.0, -0.5, 4.0)}), item)
    evs_s2b, _, _ = svc.evaluate_symbol(st_s2b, _mk_view(ts=base_ts + 60.0, perps={"bybit": SentinelPerpQuote("bybit", "INITUSDT", 0.18, 0.181, 0.1854, 0.18, 3.0, -0.5, 4.0)}), item)
    assert len(evs_s2b) == 1 and evs_s2b[0].code == "S2_PREM_SNAP_BYBIT" and evs_s2b[0].kind == "arb_sentinel"

    # --- S6a Fail-Closed（Huice v2.3 m02 C-03：默认关闭 S6；开启后 1h 窗 :46~:54 放行，:55~:59 硬静默） ---
    t_snipe = datetime(2026, 12, 22, 6, 47, 0, tzinfo=UTC).timestamp()  # :47 在 1h 白名单 :46~:48 内
    snipe_perps = {
        "hyperliquid": SentinelPerpQuote("hyperliquid", "INIT", 0.162, 0.163, 0.1625, 0.165, -1.5, -1.8, 1.0),
        "okx": SentinelPerpQuote("okx", "INIT-USDT-SWAP", 0.160, 0.161, 0.1605, 0.164, -2.1, -0.1, 4.0),
    }
    # 0) 默认开关关闭时，即使条件满足也严禁触发 S6a
    st_s6_off = SymbolSentinelState(symbol="INIT", initialized=True, isolated_spots={"gate": 0.25})
    evs_off, _, _ = svc.evaluate_symbol(st_s6_off, _mk_view(ts=t_snipe, perps=snipe_perps, spots={"gate": 0.245}, dw_venues={
        "binance": SentinelDwVenue("binance", "ok", "disabled", "disabled", True),
        "gate": SentinelDwVenue("gate", "ok", "disabled", "disabled", True),
    }), item)
    assert evs_off == []
    # 开启 S6 特性开关后校验 Fail-Closed 门禁与 :55~:59 硬静默
    svc.settings = SimpleNamespace(enable_s6_pre_hour_snipe=True)
    t_freeze = datetime(2026, 12, 22, 6, 56, 0, tzinfo=UTC).timestamp()  # :56 命中 :55~:59 硬静默
    st_s6_freeze = SymbolSentinelState(symbol="INIT", initialized=True, isolated_spots={"gate": 0.25})
    evs_freeze, _, _ = svc.evaluate_symbol(st_s6_freeze, _mk_view(ts=t_freeze, perps=snipe_perps, spots={"gate": 0.245}, dw_venues={
        "binance": SentinelDwVenue("binance", "ok", "disabled", "disabled", True),
        "gate": SentinelDwVenue("gate", "ok", "disabled", "disabled", True),
    }), item)
    assert evs_freeze == []
    # 1) 空 dw_venues -> Fail-Closed 不发
    st_s6_1 = SymbolSentinelState(symbol="INIT", initialized=True, isolated_spots={"gate": 0.25})
    evs_fc1, _, _ = svc.evaluate_symbol(st_s6_1, _mk_view(ts=t_snipe, perps=snipe_perps, spots={"gate": 0.245}, dw_venues={}), item)
    assert evs_fc1 == []
    # 2) 仅 2 所停但不含孤岛 gate -> Fail-Closed 不发
    st_s6_2 = SymbolSentinelState(symbol="INIT", initialized=True, isolated_spots={"gate": 0.25})
    evs_fc2, _, _ = svc.evaluate_symbol(st_s6_2, _mk_view(ts=t_snipe, perps=snipe_perps, spots={"gate": 0.245}, dw_venues={
        "binance": SentinelDwVenue("binance", "ok", "disabled", "disabled", True),
        "bitget": SentinelDwVenue("bitget", "ok", "disabled", "disabled", True),
    }), item)
    assert evs_fc2 == []
    # 3) 含 gate 且 >=2 所停，但有一所 partial -> S6a 绝不触发
    st_s6_3 = SymbolSentinelState(symbol="INIT", initialized=True, isolated_spots={"gate": 0.25})
    evs_fc3, _, _ = svc.evaluate_symbol(st_s6_3, _mk_view(ts=t_snipe, perps=snipe_perps, spots={"gate": 0.245}, dw_venues={
        "binance": SentinelDwVenue("binance", "ok", "disabled", "disabled", True),
        "gate": SentinelDwVenue("gate", "ok", "disabled", "disabled", True),
        "bitget": SentinelDwVenue("bitget", "ok", "partial", "disabled", True),
    }), item)
    assert evs_fc3 == []
    # 4) 空腿 mark > bid + 2% 应被剔除 -> 不触发 S6a
    st_s6_4 = SymbolSentinelState(symbol="INIT", initialized=True, isolated_spots={"gate": 0.25})
    bad_mark_perps = {
        "hyperliquid": SentinelPerpQuote("hyperliquid", "INIT", 0.162, 0.163, 0.1625, 0.165, -1.5, -1.8, 1.0),
        "okx": SentinelPerpQuote("okx", "INIT-USDT-SWAP", 0.160, 0.161, 0.170, 0.164, 3.6, -0.1, 4.0),  # mark/bid=+6.25% > 2%
    }
    evs_fc4, _, _ = svc.evaluate_symbol(st_s6_4, _mk_view(ts=t_snipe, perps=bad_mark_perps, spots={"gate": 0.245}, dw_venues={
        "binance": SentinelDwVenue("binance", "ok", "disabled", "disabled", True),
        "gate": SentinelDwVenue("gate", "ok", "disabled", "disabled", True),
    }), item)
    assert evs_fc4 == []
    # 5) 全部条件满足 -> 触发 S6a (P1 price_watch/normal)
    st_s6_ok = SymbolSentinelState(symbol="INIT", initialized=True, isolated_spots={"gate": 0.25})
    evs_ok, _, _ = svc.evaluate_symbol(st_s6_ok, _mk_view(ts=t_snipe, perps=snipe_perps, spots={"gate": 0.245}, dw_venues={
        "binance": SentinelDwVenue("binance", "ok", "disabled", "disabled", True),
        "gate": SentinelDwVenue("gate", "ok", "disabled", "disabled", True),
    }), item)
    assert len(evs_ok) == 1 and evs_ok[0].code == "S6_PRE_HOUR_SNIPE" and evs_ok[0].kind == "price_watch"

    # --- S6b: 主回归对 3m 急缩 >= 2.5% -> P1 ---
    st_s6b = SymbolSentinelState(symbol="INIT")
    svc.evaluate_symbol(st_s6b, _mk_view(ts=base_ts, perps={
        "hyperliquid": SentinelPerpQuote("hyperliquid", "INIT", 0.159, 0.160, 0.160, 0.160),
        "gate": SentinelPerpQuote("gate", "INIT_USDT", 0.200, 0.201, 0.200, 0.200),  # +25.0%
    }), item)
    evs_rush, _, _ = svc.evaluate_symbol(st_s6b, _mk_view(ts=base_ts + 90.0, perps={
        "hyperliquid": SentinelPerpQuote("hyperliquid", "INIT", 0.159, 0.160, 0.160, 0.160),
        "gate": SentinelPerpQuote("gate", "INIT_USDT", 0.194, 0.195, 0.194, 0.194),  # +21.25% (-3.75%)
    }), item)
    assert len(evs_rush) == 1 and evs_rush[0].code == "S6_SPREAD_RUSH" and evs_rush[0].kind == "price_watch"


@pytest.mark.asyncio
async def test_p1_1_lock_20_cap_revision_guard_and_zero_copy_idle() -> None:
    db = await connect_database(":memory:", uri=False)
    try:
        await initialize_schema(db)
        repo1 = SettingsRepository(db)
        repo2 = SettingsRepository(db)
        # 连接级锁跨 Repository 实例共享
        assert repo1._arb_sentinel_lock is repo2._arb_sentinel_lock

        # 0 启用哨兵时 0 拷贝纯睡眠：不调用 store.get_all_markets()
        calls = 0

        class _CountingStore(SnapshotStore):
            def get_all_markets(self):
                nonlocal calls
                calls += 1
                return super().get_all_markets()

        c_store = _CountingStore()
        svc_idle = ArbSentinelService(store=c_store, settings_repo=repo1)
        assert await svc_idle.run_once() is True
        assert calls == 0

        # 原子 20 币上限校验
        for i in range(MAX_ARB_SENTINEL_SYMBOLS):
            await repo1.upsert_arb_sentinel_watch(ArbSentinelWatchItem(symbol=f"COIN{i}"))
        with pytest.raises(ValueError, match="最多同时监控 20 个标的"):
            await repo2.upsert_arb_sentinel_watch(ArbSentinelWatchItem(symbol="COIN20"))

        # patch_sentinel_isolated_spots_if_active 绝不复活已删币或覆写新代次
        await repo1.delete_arb_sentinel_watch("COIN0")
        assert await repo1.patch_sentinel_isolated_spots_if_active("COIN0", {"gate": 0.5}) is False
        store_after = await repo1.get_arb_sentinel_store()
        assert "COIN0" not in store_after.items

        # 修订号防在途网络 await 后僵尸写回
        in_flight_started = asyncio.Event()
        release_in_flight = asyncio.Event()

        class _SlowTa:
            async def fetch_spot_transfers_summary(self, symbol: str, **kwargs) -> dict:
                in_flight_started.set()
                await release_in_flight.wait()
                return {"venues": []}

        now_dt = datetime(2026, 12, 22, 6, 30, 0, tzinfo=UTC)
        store_rev = SnapshotStore()
        store_rev.set_all_markets([
            _mk_market("binance", symbol="COIN1USDT", base="COIN1", asset_id="asset:COIN1", timestamp=now_dt),
        ])
        notifier_calls: list[str] = []

        class _RecNotifier:
            can_send_text = True

            async def send_text_confirmed(self, text: str, **kwargs) -> bool:
                notifier_calls.append(text)
                return True

        svc_rev = ArbSentinelService(
            store=store_rev,
            settings_repo=repo1,
            trade_availability_service=_SlowTa(),
            feishu_notifier=_RecNotifier(),
            now_fn=lambda: now_dt,
        )
        # 仅保留 COIN1 启用
        for i in range(1, MAX_ARB_SENTINEL_SYMBOLS):
            if i != 1:
                await repo1.delete_arb_sentinel_watch(f"COIN{i}")
        await svc_rev.load_watch_cache()
        svc_rev._states["COIN1"].pending_startup_alert = True

        task = asyncio.create_task(svc_rev.run_once())
        await asyncio.wait_for(in_flight_started.wait(), timeout=2.0)
        # 网络在途时用户删除 COIN1
        await repo1.delete_arb_sentinel_watch("COIN1")
        svc_rev.on_watch_deleted("COIN1")
        release_in_flight.set()
        await task

        assert "COIN1" not in svc_rev._states
        assert "COIN1" not in svc_rev._watch_cache
        assert notifier_calls == []  # 严禁为已删币投递告警
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# P2-1 + P2-3: 401/403/200 鉴权闭环 + CRUD + cache_census 登记验证
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_1_and_p2_3_routes_auth_401_403_200_and_cache_census(tmp_path) -> None:
    db_file = tmp_path / "sentinel_auth.db"
    settings = Settings(
        database_url=f"sqlite:///{db_file}",
        environment="production",
        dashboard_auth_disabled=False,
        dashboard_password="StrongPassword!123",
        dashboard_totp_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        dashboard_api_token="a" * 64,
        feishu_live_send_enabled=True,
        feishu_webhook_enabled=False,
    )
    app = create_app(settings=settings, start_background_workers=False)

    with TestClient(app) as client:
        # 校验 cache_census 完整登记 3 个容器且无错误
        targets = cache_census.build_census_targets(app.state)
        target_names = {t.name for t in targets}
        assert {
            "arb_sentinel_service._states",
            "arb_sentinel_service._watch_cache",
            "arb_sentinel_service._unsupported_comp_until",
        } <= target_names
        census_res = cache_census.run_census(targets)
        assert not census_res.get("census_errors")

        # 1) 未登录：全部严格 401
        assert client.get("/api/triage/sentinels").status_code == 401
        assert client.post("/api/triage/sentinels", json={"symbol": "INIT"}).status_code == 401
        assert client.delete("/api/triage/sentinels/INIT").status_code == 401

        # 签发真实 mobile_readonly 与 full Cookie
        auth_store: AuthStore = app.state.auth_store
        mobile_tok = "b2" * 32
        full_tok = "f1" * 32
        now_s = time.time()
        await auth_store.db.execute(
            "INSERT INTO auth_sessions (id_hash, created_at, expires_at, last_seen_at, ip, user_agent, scope) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (session_hash(mobile_tok), now_s, now_s + 3600, now_s, "127.0.0.1", "astro-mobile", "mobile_readonly"),
        )
        await auth_store.db.execute(
            "INSERT INTO auth_sessions (id_hash, created_at, expires_at, last_seen_at, ip, user_agent, scope) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (session_hash(full_tok), now_s, now_s + 3600, now_s, "127.0.0.1", "Chrome", "full"),
        )
        await auth_store.db.commit()

        # 2) 手机只读会话：全部严格 403
        client.cookies.set(COOKIE_NAME, mobile_tok)
        for method, path, body in (
            ("get", "/api/triage/sentinels", None),
            ("post", "/api/triage/sentinels", {"symbol": "INIT"}),
            ("delete", "/api/triage/sentinels/INIT", None),
        ):
            r = getattr(client, method)(path, **({"json": body} if body is not None else {}))
            assert r.status_code == 403
            assert r.json() == {"detail": "手机只读会话无权访问"}

        # 3) 完整 Web 会话：200 CRUD + 倍率符号归一 + 参数校验 + 重置基线
        client.cookies.set(COOKIE_NAME, full_tok)
        r_list0 = client.get("/api/triage/sentinels")
        assert r_list0.status_code == 200
        assert r_list0.json()["items"] == [] and r_list0.json()["max_symbols"] == 20

        r_add = client.post("/api/triage/sentinels", json={"symbol": "1000PEPEUSDT", "weight_drop_pct": 4.0})
        assert r_add.status_code == 200, r_add.text
        body_add = r_add.json()
        assert body_add["ok"] is True
        assert body_add["item"]["symbol"] == "PEPE"
        assert body_add["item"]["config"]["weight_drop_pct"] == 4.0
        assert body_add["active_count"] == 1

        # 局部更新不覆写已有 weight_drop_pct=4.0
        r_patch = client.post("/api/triage/sentinels", json={"symbol": "PEPE", "reset_baseline": True})
        assert r_patch.status_code == 200
        assert r_patch.json()["item"]["config"]["weight_drop_pct"] == 4.0
        assert r_patch.json()["item"]["baseline_epoch"] == 1

        # 非法阈值（crash < warn）返回 422
        r_bad = client.post("/api/triage/sentinels", json={"symbol": "INIT", "spot_warn_drop_pct": 20.0, "spot_crash_drop_pct": 10.0})
        assert r_bad.status_code == 422

        # 删除返回 200
        r_del = client.delete("/api/triage/sentinels/1000PEPEUSDT")
        assert r_del.status_code == 200
        assert r_del.json()["removed"] is True and r_del.json()["symbol"] == "PEPE"
        assert r_del.json()["active_count"] == 0


# ---------------------------------------------------------------------------
# Redteam (Carbon High) 4 项回归：P1-1 重启分批采回护基线 / P1-2 S6b 掉线防假收敛 /
# P2-1 S6a 空腿缺失 mark Fail-Closed / P2-2 >3 币顺延 STARTUP 待充提就绪
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_redteam_p1_p2_fixes_regression() -> None:
    svc = ArbSentinelService(store=SnapshotStore(), settings_repo=SimpleNamespace())  # type: ignore[arg-type]
    item = ArbSentinelWatchItem(symbol="INIT", persisted_isolated_spots={"gate": 0.30})
    base_ts = 1_798_000_000.0

    # 1) [P1-1a] 重启首拍该币 perps 为空：绝不提前 initialized，绝不删 persisted_isolated_spots，绝不发「0所」STARTUP 卡
    st_empty = SymbolSentinelState(symbol="INIT", pending_startup_alert=True)
    evs0, _, rem0 = svc.evaluate_symbol(st_empty, _mk_view(ts=base_ts, perps={}, spots={}), item)
    assert st_empty.initialized is False
    assert evs0 == [] and rem0 == []

    # 2) [P1-1b] 首拍仅有永续但 gate 现货尚未采回 (cur_px is None)：暂存 pending_persisted_spots，绝不删库
    evs1, _, rem1 = svc.evaluate_symbol(
        st_empty,
        _mk_view(ts=base_ts + 8, perps={"binance": SentinelPerpQuote("binance", "INITUSDT", 0.16, 0.16, 0.16, 0.16)}, spots={}),
        item,
    )
    assert st_empty.initialized is True
    assert rem1 == [] and "gate" in st_empty.pending_persisted_spots
    assert len(evs1) == 1 and evs1[0].code == "STARTUP"
    evs1[0].commit()  # type: ignore[misc]

    # 次拍 gate 现货采回且仍为孤岛（0.24 vs 0.16 = +50% >= +15%）：应完整恢复原持久化峰值基线 0.30（而非按 0.24 重锚！）
    # 且由于 0.24 较 0.30 已跌 -20% <= -17%，连续 2 拍即正确触发 P0 崩盘告警
    evs2, _, rem2 = svc.evaluate_symbol(
        st_empty,
        _mk_view(ts=base_ts + 16, perps={"binance": SentinelPerpQuote("binance", "INITUSDT", 0.16, 0.16, 0.16, 0.16)}, spots={"gate": 0.24}),
        item,
    )
    assert rem2 == [] and "gate" not in st_empty.pending_persisted_spots
    assert st_empty.isolated_spots["gate"] == pytest.approx(0.30)
    evs3, _, _ = svc.evaluate_symbol(
        st_empty,
        _mk_view(ts=base_ts + 24, perps={"binance": SentinelPerpQuote("binance", "INITUSDT", 0.16, 0.16, 0.16, 0.16)}, spots={"gate": 0.24}),
        item,
    )
    assert any(e.code == "S4_SPOT_CRASH_GATE" for e in evs3)

    # 3) [P1-2] S6b 当原高价空腿 Gate 单拍超时掉线，top_pair 退化到 HL/OKX (+1.25%) 时绝不误发 S6_SPREAD_RUSH
    st_s6b = SymbolSentinelState(symbol="INIT")
    svc.evaluate_symbol(
        st_s6b,
        _mk_view(ts=base_ts, perps={
            "hyperliquid": SentinelPerpQuote("hyperliquid", "INIT", 0.159, 0.160, 0.160, 0.160),
            "okx": SentinelPerpQuote("okx", "INIT-USDT-SWAP", 0.162, 0.163, 0.162, 0.162),
            "gate": SentinelPerpQuote("gate", "INIT_USDT", 0.200, 0.201, 0.200, 0.200),  # +25.0%
        }),
        item,
    )
    # Gate 掉线仅剩 HL & OKX (+1.25%)：严禁跨对误算 -23.75% 触发假抢跑告警
    evs_drop, _, _ = svc.evaluate_symbol(
        st_s6b,
        _mk_view(ts=base_ts + 40, perps={
            "hyperliquid": SentinelPerpQuote("hyperliquid", "INIT", 0.159, 0.160, 0.160, 0.160),
            "okx": SentinelPerpQuote("okx", "INIT-USDT-SWAP", 0.162, 0.163, 0.162, 0.162),
        }),
        item,
    )
    assert evs_drop == []

    # 4) [P2-1] S6a 空腿 mark_price is None 时严格 Fail-Closed 剔除
    t_snipe = datetime(2026, 12, 22, 6, 52, 0, tzinfo=UTC).timestamp()
    st_none_mark = SymbolSentinelState(symbol="INIT", initialized=True, isolated_spots={"gate": 0.25})
    evs_nm, _, _ = svc.evaluate_symbol(
        st_none_mark,
        _mk_view(
            ts=t_snipe,
            perps={
                "hyperliquid": SentinelPerpQuote("hyperliquid", "INIT", 0.162, 0.163, 0.1625, 0.165, -1.5, -1.8, 1.0),
                "okx": SentinelPerpQuote("okx", "INIT-USDT-SWAP", 0.160, 0.161, None, 0.164, -2.1, -0.1, 4.0),
            },
            spots={"gate": 0.245},
            dw_venues={
                "binance": SentinelDwVenue("binance", "ok", "disabled", "disabled", True),
                "gate": SentinelDwVenue("gate", "ok", "disabled", "disabled", True),
            },
        ),
        item,
    )
    assert evs_nm == []

    # 5) [P2-2] 同拍 >3 个新开标的时，第 4 个标的在首拍未调度充提时不提前发残缺 STARTUP，次拍抓齐充提后再发完整卡
    db = await connect_database(":memory:", uri=False)
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)
        store = SnapshotStore()
        now_dt = datetime(2026, 12, 22, 6, 30, 0, tzinfo=UTC)
        mono_val = [100.0]
        syms = ["S1A", "S2B", "S3C", "S4D"]
        store.set_all_markets([
            _mk_market("binance", symbol=f"{s}USDT", base=s, raw_symbol=f"{s}USDT", asset_id=f"asset:{s}", timestamp=now_dt)
            for s in syms
        ])

        class _FakeTa:
            async def fetch_spot_transfers_summary(self, symbol: str, **kwargs) -> dict:
                return {
                    "venues": [
                        {"exchange": "binance", "query_status": "ok", "deposit_state": "disabled", "withdraw_state": "disabled", "has_spot_market": True},
                    ]
                }

        sent: list[tuple[str, str]] = []

        class _FakeNotif:
            can_send_text = True

            async def send_text_confirmed(self, text: str, **kwargs) -> bool:
                sent.append((str(kwargs.get("symbol")), text))
                return True

        svc_multi = ArbSentinelService(
            store=store,
            settings_repo=repo,
            trade_availability_service=_FakeTa(),
            feishu_notifier=_FakeNotif(),
            now_fn=lambda: now_dt,
            mono_fn=lambda: mono_val[0],
        )
        for s in syms:
            _, saved, prev = await repo.upsert_arb_sentinel_watch(ArbSentinelWatchItem(symbol=s))
            svc_multi.on_watch_upserted(saved, prev_item=prev)

        # 第 1 拍：仅前 3 个完成首次充提探测并发完整上线卡（含「5所充提」），第 4 个顺延
        await svc_multi.run_once()
        assert len(sent) == 3
        assert all("5所充提：" in txt for _, txt in sent)
        assert svc_multi._states["S4D"].pending_startup_alert is True

        # 第 2 拍（8s 后）：第 4 个完成充提探测并补发完整上线卡
        mono_val[0] += 8.0
        await svc_multi.run_once()
        assert len(sent) == 4
        assert sent[3][0] == "S4DUSDT" and "5所充提：" in sent[3][1]
        assert svc_multi._states["S4D"].pending_startup_alert is False
    finally:
        await db.close()


def test_recommend_action_for_short_guards_non_positive_spread() -> None:
    svc = ArbSentinelService(store=SnapshotStore(), settings_repo=SimpleNamespace())

    # 1) 现裸价差 < 0：严禁喊「立刻点启」，改为观望/核对盘面
    neg_view = _mk_view(
        "INIT",
        perps={
            "gate": SentinelPerpQuote("gate", "INIT_USDT", bid=0.190, ask=0.191),
            "hyperliquid": SentinelPerpQuote("hyperliquid", "INIT", bid=0.193, ask=0.194),
        },
    )
    neg_action = svc._recommend_action_for_short(neg_view, "gate")
    assert "立刻点启" not in neg_action
    assert "未转正" in neg_action and "暂观望/核对盘面" in neg_action
    assert "【多 HL / 空 Gate】" in neg_action

    # 2) 现裸价差 == 0：同样不喊「立刻点启」
    zero_view = _mk_view(
        "INIT",
        perps={
            "gate": SentinelPerpQuote("gate", "INIT_USDT", bid=0.200, ask=0.201),
            "hyperliquid": SentinelPerpQuote("hyperliquid", "INIT", bid=0.199, ask=0.200),
        },
    )
    zero_action = svc._recommend_action_for_short(zero_view, "gate")
    assert "立刻点启" not in zero_action
    assert "未转正" in zero_action

    # 3) 现裸价差 > 0：保留原有「立刻点启」与清仓提示
    pos_view = _mk_view(
        "INIT",
        perps={
            "gate": SentinelPerpQuote("gate", "INIT_USDT", bid=0.220, ask=0.221),
            "okx": SentinelPerpQuote("okx", "INIT-USDT-SWAP", bid=0.199, ask=0.200),
        },
    )
    pos_action = svc._recommend_action_for_short(pos_view, "gate")
    assert "立刻点启【多 OKX / 空 Gate】" in pos_action
    assert "封顶贴水" in pos_action


# ---------------------------------------------------------------------------
# 精准筛选（定所 / 定信号 / 定 S1 成分源）全量门禁单测（蓝图 §4）
# ---------------------------------------------------------------------------


def test_scope_filter_zero_weight_preserved_across_all_providers() -> None:
    """P1-1：数值 0 / 0.0 / 字符串 '0' 权重在 Gate/OKX/Bybit/Binance/Bitget 全部保留为 0.0，绝不被 or 吞成 None。"""
    from app.services.index_components import (
        BinanceIndexComponentProvider,
        BitgetIndexComponentProvider,
        BybitIndexComponentProvider,
        GateIndexComponentProvider,
        OKXIndexComponentProvider,
    )

    dummy_client = SimpleNamespace()
    mkt_bn = _mk_market("binance", symbol="INITUSDT", raw_symbol="INITUSDT")
    mkt_okx = _mk_market("okx", symbol="INITUSDT", raw_symbol="INIT-USDT-SWAP")
    mkt_by = _mk_market("bybit", symbol="INITUSDT", raw_symbol="INITUSDT")
    mkt_bg = _mk_market("bitget", symbol="INITUSDT", raw_symbol="INITUSDT")
    mkt_gt = _mk_market("gate", symbol="INITUSDT", raw_symbol="INIT_USDT")

    snap_gt = GateIndexComponentProvider(dummy_client)._snapshot_from_payload(  # type: ignore[arg-type]
        mkt_gt,
        {
            "index": "INIT_USDT",
            "constituents": [
                {"exchange": "BinanceFutures", "symbols": ["INITUSDT"], "weight": 0},
                {"exchange": "BitgetFutures", "symbols": ["INITUSDT"], "weight": "0"},
                {"exchange": "BybitFutures", "symbols": ["INITUSDT"], "weight": 0.5},
                {"exchange": "OKXFutures", "symbols": ["INIT-USDT-SWAP"], "weight": 0.5},
            ],
        },
    )
    assert snap_gt is not None
    gt_by_src = {c.source: c.weight for c in snap_gt.components}
    assert gt_by_src["binancefutures"] == 0.0
    assert gt_by_src["bitgetfutures"] == 0.0
    assert normalize_constituent_weights(snap_gt.components) == {
        "binance_future": 0.0,
        "bitget_future": 0.0,
        "bybit_future": 50.0,
        "okx_future": 50.0,
    }

    snap_okx = OKXIndexComponentProvider(dummy_client)._snapshot_from_payload(  # type: ignore[arg-type]
        mkt_okx,
        {
            "data": {
                "components": [
                    {"exch": "Binance", "symbol": "INIT-USDT", "wgt": 0},
                    {"exch": "Gate", "symbol": "INIT-USDT", "wgt": "0"},
                    {"exch": "Bybit", "symbol": "INIT-USDT", "wgt": 1.0},
                ]
            }
        },
    )
    assert snap_okx is not None
    okx_by_src = {c.source: c.weight for c in snap_okx.components}
    assert okx_by_src["binance"] == 0.0
    assert okx_by_src["gate"] == 0.0

    snap_by = BybitIndexComponentProvider(dummy_client)._snapshot_from_payload(  # type: ignore[arg-type]
        mkt_by,
        {
            "result": {
                "components": [
                    {"exchange": "Binance", "symbol": "INITUSDT", "weight": 0.0},
                    {"exchange": "Gate", "symbol": "INITUSDT", "weight": "0"},
                    {"exchange": "OKX", "symbol": "INITUSDT", "weight": 1.0},
                ]
            }
        },
    )
    assert snap_by is not None
    by_by_src = {c.source: c.weight for c in snap_by.components}
    assert by_by_src["binance"] == 0.0
    assert by_by_src["gate"] == 0.0

    snap_bn = BinanceIndexComponentProvider(dummy_client)._snapshot_from_payload(  # type: ignore[arg-type]
        mkt_bn,
        {
            "symbol": "INITUSDT",
            "constituents": [
                {"exchange": "Gate", "symbol": "INITUSDT", "weight": 0},
                {"exchange": "Bybit", "symbol": "INITUSDT", "weight": "0"},
                {"exchange": "Binance", "symbol": "INITUSDT", "weight": 1.0},
            ],
        },
    )
    assert snap_bn is not None
    bn_by_src = {c.source: c.weight for c in snap_bn.components}
    assert bn_by_src["gate"] == 0.0
    assert bn_by_src["bybit"] == 0.0

    snap_bg = BitgetIndexComponentProvider(dummy_client)._snapshot_from_payload(  # type: ignore[arg-type]
        mkt_bg,
        {
            "data": [
                {
                    "components": [
                        {"exchange": "Binance", "symbol": "INITUSDT", "weight": 0},
                        {"exchange": "Gate", "symbol": "INITUSDT", "weight": "0"},
                        {"exchange": "OKX", "symbol": "INITUSDT", "weight": 1.0},
                    ]
                }
            ]
        },
    )
    assert snap_bg is not None
    bg_by_src = {c.source: c.weight for c in snap_bg.components}
    assert bg_by_src["binance"] == 0.0
    assert bg_by_src["gate"] == 0.0


def test_scope_filter_constituent_source_normalization_alignment() -> None:
    """P1-4：与 Position Guardian §3.2 100% 同源归一化，及旧落库 JSON 自动再规范化。"""
    from app.models.arb_sentinel import (
        ArbSentinelWatchStore,
        normalize_constituent_source_key,
    )

    assert normalize_constituent_source_key("BinanceFutures") == "binance_future"
    assert normalize_constituent_source_key("binancefutures") == "binance_future"
    assert normalize_constituent_source_key("binance_future") == "binance_future"
    assert normalize_constituent_source_key("BitgetFutures") == "bitget_future"
    assert normalize_constituent_source_key("OKExSwap") == "okx_future"
    assert normalize_constituent_source_key("GateIoPerp") == "gate_future"
    assert normalize_constituent_source_key("BinanceSpot") == "binance"
    assert normalize_constituent_source_key("bitfinex_perp") == "bitfinex_future"
    assert normalize_constituent_source_key("Gate.io") == "gate"
    assert normalize_constituent_source_key("HuobiPro") == "htx"
    assert normalize_constituent_source_key("OKEx") == "okx"
    assert normalize_constituent_source_key("MXC") == "mexc"
    assert normalize_constituent_source_key("CryptoCom") == "crypto.com"
    assert normalize_constituent_source_key("binance_um") == "binance_future"
    # 红队 P2-1：现货 DEX 来源名与短尾词 um 不得误剥为伪合约键
    assert normalize_constituent_source_key("Raydium") == "raydium"
    assert normalize_constituent_source_key("Serum") == "serum"
    assert normalize_constituent_source_key("Uniswap") == "uniswap"
    assert normalize_constituent_source_key("PancakeSwap") == "pancakeswap"
    assert normalize_constituent_source_key("SushiSwap") == "sushiswap"

    # ArbSentinelConfig 去重且将任意变体归一化为统一键
    cfg = ArbSentinelConfig(
        watch_constituents=["BinanceFutures", "binancefutures", "binance_future", "BitgetFutures"]
    )
    assert cfg.watch_constituents == ["binance_future", "bitget_future"]

    # 旧 JSON（无新字段或含未规范旧名）加载向后兼容并自动规范化
    store_legacy = ArbSentinelWatchStore.model_validate(
        {
            "version": 1,
            "items": {
                "INIT": {
                    "symbol": "INIT",
                    "enabled": True,
                    "config": {"weight_drop_pct": 6.0},
                },
                "SOL": {
                    "symbol": "SOL",
                    "enabled": True,
                    "config": {"watch_constituents": ["BinanceFutures", "OKExSwap"]},
                },
            },
        }
    )
    assert store_legacy.items["INIT"].config.watch_exchanges == []
    assert store_legacy.items["INIT"].config.watch_signals == []
    assert store_legacy.items["INIT"].config.watch_constituents == []
    assert store_legacy.items["INIT"].config.is_scoped() is False
    assert store_legacy.items["SOL"].config.watch_constituents == ["binance_future", "okx_future"]


@pytest.mark.asyncio
async def test_scope_filter_watch_exchanges_and_signals_rest_slim_and_startup() -> None:
    """黄金场景：watch_exchanges=['gate'] + watch_signals=['S1'] + watch_constituents 只拉 Gate、跳 DW、首拍即推上线卡，且告警卡保留全市场价差。"""
    db = await connect_database(":memory:", uri=False)
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)
        now_dt = datetime(2026, 12, 24, 2, 0, 0, tzinfo=UTC)
        now_m = [1000.0]

        store = SnapshotStore()

        def _refresh_markets(
            ts_dt: datetime,
            *,
            gate_index: float = 0.218,
            gate_fr: float = -0.5,
            gate_iv: int = 1,
        ) -> None:
            store.set_all_markets([
                _mk_market("binance", symbol="INITUSDT", base="INIT", bid=0.200, ask=0.201, mark_price=0.2005, index_price=0.200, timestamp=ts_dt),
                _mk_market("bybit", symbol="INITUSDT", base="INIT", bid=0.202, ask=0.203, mark_price=0.2025, index_price=0.201, timestamp=ts_dt),
                _mk_market("okx", symbol="INITUSDT", base="INIT", raw_symbol="INIT-USDT-SWAP", bid=0.203, ask=0.204, mark_price=0.2035, index_price=0.202, timestamp=ts_dt),
                _mk_market("bitget", symbol="INITUSDT", base="INIT", bid=0.204, ask=0.205, mark_price=0.2045, index_price=0.203, timestamp=ts_dt),
                _mk_market(
                    "gate",
                    symbol="INITUSDT",
                    base="INIT",
                    raw_symbol="INIT_USDT",
                    bid=0.220,
                    ask=0.221,
                    mark_price=0.2205,
                    index_price=gate_index,
                    funding_rate_pct=gate_fr,
                    funding_interval_hours=gate_iv,
                    timestamp=ts_dt,
                ),
            ])

        _refresh_markets(now_dt)

        polled_comp_exchanges: list[str] = []
        gate_weights_seq: list[list[IndexComponent]] = [
            # 拍 1：建线（BinanceFutures=0, BitgetFutures=0）
            [
                IndexComponent(source="OKXFutures", symbol="INIT-USDT-SWAP", weight=0.50),
                IndexComponent(source="BybitFutures", symbol="INITUSDT", weight=0.25),
                IndexComponent(source="GateFutures", symbol="INIT_USDT", weight=0.25),
                IndexComponent(source="BinanceFutures", symbol="INITUSDT", weight=0.0),
                IndexComponent(source="BitgetFutures", symbol="INITUSDT", weight=0.0),
            ],
            # 拍 2：BybitFutures 闪跳 25% -> 0%（未关注成分，应 0 告警、0 空签名 8s 死循环）
            [
                IndexComponent(source="OKXFutures", symbol="INIT-USDT-SWAP", weight=0.67),
                IndexComponent(source="BybitFutures", symbol="INITUSDT", weight=0.0),
                IndexComponent(source="GateFutures", symbol="INIT_USDT", weight=0.33),
                IndexComponent(source="BinanceFutures", symbol="INITUSDT", weight=0.0),
                IndexComponent(source="BitgetFutures", symbol="INITUSDT", weight=0.0),
            ],
            # 拍 3：BinanceFutures 恢复 0% -> 20%（第 1 轮待确认，压至 8s 复核）
            [
                IndexComponent(source="OKXFutures", symbol="INIT-USDT-SWAP", weight=0.40),
                IndexComponent(source="BybitFutures", symbol="INITUSDT", weight=0.20),
                IndexComponent(source="GateFutures", symbol="INIT_USDT", weight=0.20),
                IndexComponent(source="BinanceFutures", symbol="INITUSDT", weight=0.20),
                IndexComponent(source="BitgetFutures", symbol="INITUSDT", weight=0.0),
            ],
            # 拍 4：BinanceFutures 连续第 2 轮实锤 20% -> 立即推 P0！
            [
                IndexComponent(source="OKXFutures", symbol="INIT-USDT-SWAP", weight=0.40),
                IndexComponent(source="BybitFutures", symbol="INITUSDT", weight=0.20),
                IndexComponent(source="GateFutures", symbol="INIT_USDT", weight=0.20),
                IndexComponent(source="BinanceFutures", symbol="INITUSDT", weight=0.20),
                IndexComponent(source="BitgetFutures", symbol="INITUSDT", weight=0.0),
            ],
        ]
        gate_idx = [0]

        class _FakeProvider:
            def __init__(self, ex: str) -> None:
                self.exchange = ex

            async def fetch_market_component(self, market: MarketSnapshot) -> IndexComponentSnapshot:
                polled_comp_exchanges.append(self.exchange)
                if self.exchange == "gate":
                    comps = gate_weights_seq[min(gate_idx[0], len(gate_weights_seq) - 1)]
                    gate_idx[0] += 1
                else:
                    comps = [IndexComponent(source=self.exchange, symbol=market.symbol, weight=1.0)]
                return IndexComponentSnapshot.from_components(
                    exchange=self.exchange,
                    symbol=market.symbol,
                    components=comps,
                    source=f"{self.exchange}-test",
                    observed_at=now_dt,
                )

        provider = MultiIndexComponentProvider(
            [_FakeProvider(ex) for ex in ("binance", "bybit", "okx", "bitget", "gate")]
        )
        dw_calls: list[tuple[str, tuple[str, ...]]] = []

        class _CountingTa:
            async def fetch_spot_transfers_summary(self, symbol: str, **kwargs) -> dict:
                dw_calls.append((symbol, tuple(kwargs.get("exchanges") or ())))
                return {"venues": []}

        sent_msgs: list[dict[str, str]] = []

        class _CapNotifier:
            can_send_text = True

            async def send_text_confirmed(self, text: str, **kwargs) -> bool:
                sent_msgs.append({"text": text, "kind": kwargs.get("kind", ""), "level": kwargs.get("level", "")})
                return True

        svc = ArbSentinelService(
            store=store,
            settings_repo=repo,
            index_component_provider=provider,
            trade_availability_service=_CountingTa(),
            feishu_notifier=_CapNotifier(),
            now_fn=lambda: now_dt,
            mono_fn=lambda: now_m[0],
        )
        svc.radar.set_enabled(False)

        req = ArbSentinelUpsertRequest(
            symbol="INIT",
            enabled=True,
            watch_exchanges=["gate"],
            watch_signals=["S1"],
            watch_constituents=["BinanceFutures", "BitgetFutures"],
        )
        _, saved, prev = await repo.upsert_arb_sentinel_watch(req)
        svc.on_watch_upserted(saved, prev_item=prev)

        # 拍 1：只拉 Gate REST、零 D/W 调用、不卡 awaiting_first_dw，首拍即发定向精准上线卡
        await svc.run_once(run_manual=True, run_radar=False)
        assert polled_comp_exchanges == ["gate"]
        assert dw_calls == []
        assert len(sent_msgs) == 1
        assert "定向变盘哨兵已上线（Gate · 仅 S1 · 关注 binance_future/bitget_future）" in sent_msgs[0]["text"]
        assert "多BN/空Gate +9.45%" in sent_msgs[0]["text"]
        # 定向模式下成分输出全部 5 项（含 0% 休眠成分），不截断 Top-3
        assert "binance_future:0%" in sent_msgs[0]["text"]
        assert "bitget_future:0%" in sent_msgs[0]["text"]

        # 拍 2：26s 后 BybitFutures 闪跳 25% -> 0% -> 零告警、零 pending、常规 25s 间隔（绝不卡 8s 死循环）
        now_m[0] += 26.0
        now_dt = now_dt + timedelta(seconds=26)
        _refresh_markets(now_dt)
        await svc.run_once(run_manual=True, run_radar=False)
        assert polled_comp_exchanges == ["gate", "gate"]
        assert dw_calls == []
        assert len(sent_msgs) == 1
        st = svc._states["INIT"]
        assert st.comp_pending_diff == {}
        assert st.next_comp_poll_at == pytest.approx(now_m[0] + 25.0)

        # 拍 3：26s 后 BinanceFutures 0% -> 20% 且 Gate 指数实质回归收窄（保持默认 -0.5%/1h 滞后高负费，仍必须直通 P0 但熔断立刻点启）
        now_m[0] += 26.0
        now_dt = now_dt + timedelta(seconds=26)
        _refresh_markets(now_dt, gate_index=0.202)
        await svc.run_once(run_manual=True, run_radar=False)
        assert len(sent_msgs) == 1
        assert "gate" in st.comp_pending_diff
        assert st.comp_pending_diff["gate"][1] == 1
        assert st.next_comp_poll_at == pytest.approx(now_m[0] + 8.0)

        # 拍 4：9s 后连续第 2 拍实锤 -> 立推 P0 critical，且保留全市场价差、完整 Gate 成分（含 0%）并熔断立刻点启
        now_m[0] += 9.0
        now_dt = now_dt + timedelta(seconds=9)
        _refresh_markets(now_dt, gate_index=0.202)
        await svc.run_once(run_manual=True, run_radar=False)
        assert polled_comp_exchanges == ["gate", "gate", "gate", "gate"]
        assert len(sent_msgs) == 2
        assert sent_msgs[1]["kind"] == "arb_sentinel"
        assert sent_msgs[1]["level"] == "urgent"
        assert "binance_future: 0.0%→20.0%" in sent_msgs[1]["text"]
        assert "多BN/空Gate +9.45%" in sent_msgs[1]["text"]
        assert "bitget_future:0%" in sent_msgs[1]["text"]
        assert "okx_future:40%" in sent_msgs[1]["text"]
        assert "立刻点启" not in sent_msgs[1]["text"]
        assert "高负费" in sent_msgs[1]["text"]
    finally:
        await db.close()


def test_scope_filter_watched_constituents_edge_cases_and_signal_gating() -> None:
    """P0-3 + P1-3：0%↔缺失零误报、活跃集变动被动漂移零误报、屏蔽非目标所 S1 与 S2-S6、保护未监控所 persisted_isolated_spots。"""
    svc = ArbSentinelService(store=SnapshotStore(), settings_repo=SimpleNamespace())  # type: ignore[arg-type]

    # 1) 0% <-> 缺失零误报
    watch_c = frozenset({"binance_future", "bitget_future"})
    diffs_z1, sig_z1 = svc._eval_watched_constituent_diffs(
        {"okx_future": 100.0, "binance_future": 0.0},
        {"okx_future": 100.0},
        5.0,
        watch_c,
    )
    assert diffs_z1 == [] and sig_z1 == frozenset()
    diffs_z2, sig_z2 = svc._eval_watched_constituent_diffs(
        {"okx_future": 100.0},
        {"okx_future": 100.0, "binance_future": 0.0},
        5.0,
        watch_c,
    )
    assert diffs_z2 == [] and sig_z2 == frozenset()

    # 2) 活跃集变动：bybit 退出致 binance 被动 20% -> 25%（相对占比 20/80 == 25/100），零误报且无空签名
    diffs_rel, sig_rel = svc._eval_watched_constituent_diffs(
        {"binance_future": 20.0, "okx_future": 60.0, "bybit_future": 20.0},
        {"binance_future": 25.0, "okx_future": 75.0, "bybit_future": 0.0},
        5.0,
        watch_c,
    )
    assert diffs_rel == [] and sig_rel == frozenset()

    # 3) 活跃集变动下真权重主动下调（20/80=25% -> 10/100=10%，差 15% >= 5%）：同时产出非空 diff 与非空签名
    diffs_real, sig_real = svc._eval_watched_constituent_diffs(
        {"binance_future": 20.0, "okx_future": 60.0, "bybit_future": 20.0},
        {"binance_future": 10.0, "okx_future": 90.0, "bybit_future": 0.0},
        5.0,
        watch_c,
    )
    assert len(diffs_real) == 1 and sig_real == frozenset({"w-:binance_future"})
    assert bool(diffs_real) == bool(sig_real)

    # 3b) 红队 P1-2：len(common_active)==1（100%->5%）与大比例稀释（50%->5%）均不得因相对占比抵消而漏报
    diffs_solo, sig_solo = svc._eval_watched_constituent_diffs(
        {"binance_future": 100.0},
        {"binance_future": 5.0, "gate_future": 95.0},
        5.0,
        watch_c,
    )
    assert len(diffs_solo) == 1 and sig_solo == frozenset({"w-:binance_future"})
    diffs_dilute, sig_dilute = svc._eval_watched_constituent_diffs(
        {"binance_future": 50.0, "okx_future": 50.0},
        {"binance_future": 5.0, "okx_future": 5.0, "gate_future": 90.0},
        5.0,
        watch_c,
    )
    assert len(diffs_dilute) == 1 and sig_dilute == frozenset({"w-:binance_future"})

    # 4) 仅 Gate + 仅 S1：屏蔽 OKX/Bybit S1 与所有 S2-S6，且严禁误删 persisted_isolated_spots
    item = ArbSentinelWatchItem(
        symbol="INIT",
        config=ArbSentinelConfig(watch_exchanges=["gate"], watch_signals=["S1"]),
        persisted_isolated_spots={"okx": 0.30, "gate": 0.30},
    )
    st = SymbolSentinelState(symbol="INIT")
    t0 = datetime(2026, 12, 24, 1, 52, 0, tzinfo=UTC).timestamp()  # UTC+8 09:52，处于 S6a 窗口内
    v1 = _mk_view(
        "INIT",
        ts=t0,
        perps={
            "binance": SentinelPerpQuote("binance", "INITUSDT", 0.20, 0.201, 0.200, 0.200, 0.0, -2.0, 1.0, {"binance": 100.0}),
            "okx": SentinelPerpQuote("okx", "INIT-USDT-SWAP", 0.20, 0.201, 0.240, 0.200, 20.0, -0.5, 4.0, {"okx": 50.0, "gate": 50.0}),
            "gate": SentinelPerpQuote("gate", "INIT_USDT", 0.25, 0.251, 0.245, 0.205, 19.5, -1.5, 1.0, {"okx": 50.0, "gate": 50.0}),
        },
        spots={"okx": 0.205, "gate": 0.205},  # 已回落到合约中位价附近，若跑 S4 会删 persisted_isolated_spots
        dw_venues={
            "binance": SentinelDwVenue("binance", "ok", "disabled", "disabled", True),
            "gate": SentinelDwVenue("gate", "ok", "disabled", "disabled", True),
        },
    )
    evs0, added0, removed0 = svc.evaluate_symbol(st, v1, item)
    assert evs0 == [] and added0 == {} and removed0 == []  # 未删 persisted_isolated_spots

    # 下一拍同时触发：OKX 成分大改(非Gate)、Gate 溢价骤缩(S2)、Gate 充币重开(S3)、Gate 周期变 4h(S5)、S6a/S6b
    v2 = _mk_view(
        "INIT",
        ts=t0 + 20.0,
        perps={
            "binance": SentinelPerpQuote("binance", "INITUSDT", 0.20, 0.201, 0.200, 0.200, 0.0, -2.0, 1.0, {"binance": 100.0}),
            "okx": SentinelPerpQuote("okx", "INIT-USDT-SWAP", 0.20, 0.201, 0.202, 0.200, 1.0, -0.5, 4.0, {"bybit": 100.0}),
            "gate": SentinelPerpQuote("gate", "INIT_USDT", 0.205, 0.206, 0.206, 0.205, 0.5, -0.5, 4.0, {"okx": 50.0, "gate": 50.0}),
        },
        spots={"okx": 0.205, "gate": 0.205},
        dw_venues={
            "binance": SentinelDwVenue("binance", "ok", "disabled", "disabled", True),
            "gate": SentinelDwVenue("gate", "ok", "enabled", "enabled", True),
        },
    )
    evs1, added1, removed1 = svc.evaluate_symbol(st, v2, item)
    evs2, added2, removed2 = svc.evaluate_symbol(st, _mk_view("INIT", ts=t0 + 30.0, perps=v2.perps, spots=v2.spots, dw_venues=v2.dw_venues), item)
    assert evs1 == [] and evs2 == []
    assert added1 == {} and removed1 == [] and added2 == {} and removed2 == []

    # 5) 仅开 S4 + watch_exchanges=['gate']：保护未监控所 okx 的 persisted_isolated_spots 不被淘汰，同时正常淘汰已消解的 gate
    item_s4 = ArbSentinelWatchItem(
        symbol="INIT",
        config=ArbSentinelConfig(watch_exchanges=["gate"], watch_signals=["S4"]),
        persisted_isolated_spots={"okx": 0.30, "gate": 0.30},
    )
    st_s4 = SymbolSentinelState(symbol="INIT")
    _, _, removed_s4 = svc.evaluate_symbol(st_s4, v1, item_s4)
    assert removed_s4 == ["gate"]
    assert "okx" not in removed_s4


@pytest.mark.asyncio
async def test_scope_filter_hot_update_dw_scoping_and_radar_no_swallow() -> None:
    """运行中热改范围（None 保留 vs [] 清空 / 放宽同步 comp_ref 不爆旧账 / 收窄清 pending / 重调度）、S3-only DW 瘦身与雷达不吞精准手动 S1。"""
    db = await connect_database(":memory:", uri=False)
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)
        now_dt = datetime(2026, 12, 24, 3, 0, 0, tzinfo=UTC)
        now_m = [2000.0]

        store = SnapshotStore()
        store.set_all_markets([
            _mk_market("binance", symbol="INITUSDT", base="INIT", bid=0.200, ask=0.201, mark_price=0.200, index_price=0.200, timestamp=now_dt),
            _mk_market("gate", symbol="INITUSDT", base="INIT", raw_symbol="INIT_USDT", bid=0.220, ask=0.221, mark_price=0.220, index_price=0.218, timestamp=now_dt),
        ])

        dw_ex_calls: list[tuple[str, ...]] = []

        class _RecTa:
            async def fetch_spot_transfers_summary(self, symbol: str, **kwargs) -> dict:
                dw_ex_calls.append(tuple(kwargs.get("exchanges") or ()))
                return {"venues": []}

        svc = ArbSentinelService(
            store=store,
            settings_repo=repo,
            trade_availability_service=_RecTa(),
            now_fn=lambda: now_dt,
            mono_fn=lambda: now_m[0],
        )
        svc.radar.set_enabled(False)

        # 1) 初始开启：Gate + S1 + 关注 binance_future
        _, item1, prev1 = await repo.upsert_arb_sentinel_watch(
            ArbSentinelUpsertRequest(
                symbol="INIT",
                enabled=True,
                watch_exchanges=["gate"],
                watch_signals=["S1"],
                watch_constituents=["BinanceFutures"],
            )
        )
        svc.on_watch_upserted(item1, prev_item=prev1)
        st = svc._states["INIT"]
        st.initialized = True
        st.pending_startup_alert = False
        st.comp_ref["gate"] = {"okx_future": 50.0, "bybit_future": 50.0, "binance_future": 0.0}
        st.latest_constituents["gate"] = {"okx_future": 100.0, "bybit_future": 0.0, "binance_future": 0.0}
        st.comp_pending_diff["gate"] = (frozenset({"w+:binance_future"}), 1, 1000.0)
        st.next_comp_poll_at = 2020.0
        st.next_dw_poll_at = 2040.0

        # 2) 仅改阈值不传范围字段（None）：严格保留原范围，不重置 comp_pending_diff
        _, item2, prev2 = await repo.upsert_arb_sentinel_watch(
            ArbSentinelUpsertRequest(symbol="INIT", enabled=True, weight_drop_pct=8.0)
        )
        assert item2.config.watch_exchanges == ["gate"]
        assert item2.config.watch_signals == ["S1"]
        assert item2.config.watch_constituents == ["binance_future"]
        assert item2.config.weight_drop_pct == 8.0
        svc.on_watch_upserted(item2, prev_item=prev2)
        assert "gate" in st.comp_pending_diff

        # 3) 热放宽 watch_constituents=[]（显式清空恢复全成分）：清 pending，并将 latest_constituents 覆盖至 comp_ref 防爆旧账
        _, item3, prev3 = await repo.upsert_arb_sentinel_watch(
            ArbSentinelUpsertRequest(symbol="INIT", enabled=True, watch_constituents=[])
        )
        assert item3.config.watch_constituents == []
        svc.on_watch_upserted(item3, prev_item=prev3)
        assert st.comp_pending_diff == {}
        assert st.comp_ref["gate"] == {"okx_future": 100.0, "bybit_future": 0.0, "binance_future": 0.0}

        # 4) 热切换为仅 S3（不含 S6）+ Gate：重置 next_dw_poll_at=0.0，且 DW 仅拉 ("gate",)
        _, item4, prev4 = await repo.upsert_arb_sentinel_watch(
            ArbSentinelUpsertRequest(symbol="INIT", enabled=True, watch_exchanges=["gate"], watch_signals=["S3"])
        )
        svc.on_watch_upserted(item4, prev_item=prev4)
        assert st.next_dw_poll_at == 0.0
        await svc.run_once(run_manual=True, run_radar=False)
        assert dw_ex_calls == [("gate",)]

        # 5) 热切换加入 S6（仍限定 Gate）：重置 next_dw_poll_at=0.0，且 DW 保持全 5 所满足 S6a Fail-Closed 口径
        _, item5, prev5 = await repo.upsert_arb_sentinel_watch(
            ArbSentinelUpsertRequest(symbol="INIT", enabled=True, watch_exchanges=["gate"], watch_signals=["S3", "S6"])
        )
        svc.on_watch_upserted(item5, prev_item=prev5)
        assert st.next_dw_poll_at == 0.0
        await svc.run_once(run_manual=True, run_radar=False)
        assert len(dw_ex_calls) == 2 and len(dw_ex_calls[1]) == 5

        # 6) 热新增交易所 binance + 开 S1：重置 next_comp_poll_at=0.0，且清理新增所陈旧基线；
        #    同时验证 serialize_item 在 S4 关闭时不透出旧孤岛，重开 S4 时载回 pending_persisted_spots
        st.next_comp_poll_at = 2500.0
        st.comp_ref["binance"] = {"stale_src": 100.0}
        st.dw_prev[("binance", "deposit")] = "disabled"
        st.interval_ref["binance"] = 8.0
        st.isolated_spots["gate"] = 0.25
        await repo.patch_sentinel_isolated_spots_if_active("INIT", {"okx": 0.28})
        _, item6, prev6 = await repo.upsert_arb_sentinel_watch(
            ArbSentinelUpsertRequest(
                symbol="INIT",
                enabled=True,
                watch_exchanges=["gate", "binance"],
                watch_signals=["S1"],
                watch_constituents=["binance_future"],
            )
        )
        svc.on_watch_upserted(item6, prev_item=prev6)
        assert st.next_comp_poll_at == 0.0
        assert "binance" not in st.comp_ref
        assert ("binance", "deposit") not in st.dw_prev
        assert "binance" not in st.interval_ref
        assert svc.serialize_item(item6)["runtime"]["isolated_spots"] == []

        # 热重新开启 S4 + 纳入 okx：将 persisted_isolated_spots["okx"] 载回 pending_persisted_spots
        _, item6b, prev6b = await repo.upsert_arb_sentinel_watch(
            ArbSentinelUpsertRequest(
                symbol="INIT",
                enabled=True,
                watch_exchanges=["gate", "binance", "okx"],
                watch_signals=["S1", "S4"],
                watch_constituents=["binance_future"],
            )
        )
        svc.on_watch_upserted(item6b, prev_item=prev6b)
        assert "okx" in st.pending_persisted_spots
        assert [row["exchange"] for row in svc.serialize_item(item6b)["runtime"]["isolated_spots"]] == ["gate"]

        # 7) P1-2：全市场雷达单飞命中带 watch_constituents 的手动哨兵时，传 on_manual_commit=None，绝不覆写手动 comp_ref / last_fired
        from app.services.arb_sentinel_radar import (
            ArbSentinelRadarEngine,
            FetchedComponentInfo,
            RadarPerpQuote,
            RadarSymbolSnapshot,
            StepJumpCandidate,
        )

        captured_on_manual_commit: list[object] = []

        def _fake_eval_sf(*args, **kwargs):
            captured_on_manual_commit.append(kwargs.get("on_manual_commit"))
            return None

        svc.radar.set_enabled(True)
        svc.radar.scan_and_select = lambda *a, **kw: (  # type: ignore[method-assign]
            [StepJumpCandidate("INIT", "gate", 0.0, 4.0, 4.0, 0.0, 4.0, 4.0, 2)],
            [],
            {"INIT": {"gate": 4.0, "binance": 0.0}},
        )
        svc.radar.evaluate_singleflight_result = _fake_eval_sf  # type: ignore[method-assign]
        st.comp_ref["gate"] = {"okx_future": 100.0, "binance_future": 0.0}
        st.next_comp_poll_at = 9999.0  # 仅跑雷达单飞阶段
        await svc.run_once(run_manual=False, run_radar=True)
        assert captured_on_manual_commit == [None]
        assert st.comp_ref["gate"] == {"okx_future": 100.0, "binance_future": 0.0}
        assert "S1_comp_gate" not in st.last_fired

        # 8) 红队 P1-1：雷达单飞降级为 P1（p0_mode="p1_only"）时，即便手动哨兵未配 watch_constituents 也绝不调用 on_manual_commit 吞手动 P0
        radar_p1 = ArbSentinelRadarEngine()
        radar_p1.set_p0_mode("p1_only")
        manual_commit_called: list[tuple[str, str]] = []
        snap_p1 = RadarSymbolSnapshot(
            symbol="INIT",
            ts=now_dt.timestamp(),
            perps={
                "gate": RadarPerpQuote("gate", "INIT_USDT", "INITUSDT", "USDT", 0.220, 0.221, 0.2205, 0.218, 1.1, -0.5, 4.0),
                "binance": RadarPerpQuote("binance", "INITUSDT", "INITUSDT", "USDT", 0.200, 0.201, 0.2005, 0.200, 0.2, -0.1, 4.0),
            },
        )
        cand_p1 = StepJumpCandidate("INIT", "gate", 0.0, 9.0, 9.0, 0.0, 9.5, 9.0, 2)
        plan_p1 = radar_p1.evaluate_singleflight_result(
            cand_p1,
            snap_p1,
            {"gate": FetchedComponentInfo(weights={"binance_future": 100.0}, pair_sig=frozenset({("binance_future", "INITUSDT")}), raw_index_price=0.218)},
            idx_devs={"gate": 9.0, "binance": 0.0},
            now_dt=now_dt,
            now_m=2100.0,
            manual_comp_ref={"gate": {"okx_future": 100.0}},
            is_manual_active=True,
            on_manual_commit=lambda s, e, w: manual_commit_called.append((s, e)),
        )
        assert plan_p1 is not None and plan_p1.level == "normal"
        plan_p1.commit()
        assert manual_commit_called == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_scope_filter_routes_422_precise_errors_and_roundtrip(tmp_path) -> None:
    """P0-1：HL+仅S1 / 非S1+watch_constituents / 非法交易所 精确透传 HTTP 422 具体中文原因，且合法 scope 往返落库。"""
    db_file = tmp_path / "sentinel_scope_422.db"
    settings = Settings(
        database_url=f"sqlite:///{db_file}",
        environment="production",
        dashboard_auth_disabled=False,
        dashboard_password="StrongPassword!123",
        dashboard_totp_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        dashboard_api_token="a" * 64,
        feishu_live_send_enabled=True,
        feishu_webhook_enabled=False,
    )
    app = create_app(settings=settings, start_background_workers=False)

    with TestClient(app) as client:
        auth_store: AuthStore = app.state.auth_store
        full_tok = "c3" * 32
        now_s = time.time()
        await auth_store.db.execute(
            "INSERT INTO auth_sessions (id_hash, created_at, expires_at, last_seen_at, ip, user_agent, scope) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (session_hash(full_tok), now_s, now_s + 3600, now_s, "127.0.0.1", "Chrome", "full"),
        )
        await auth_store.db.commit()
        client.cookies.set(COOKIE_NAME, full_tok)

        # 1) HL + 仅 S1 -> 精确 422
        r_hl = client.post(
            "/api/triage/sentinels",
            json={"symbol": "INIT", "watch_exchanges": ["hyperliquid"], "watch_signals": ["S1"]},
        )
        assert r_hl.status_code == 422
        assert "Hyperliquid 暂不支持 S1 指数成分监控" in r_hl.json()["detail"]

        # 2) 非 S1 + watch_constituents -> 精确 422
        r_sig = client.post(
            "/api/triage/sentinels",
            json={"symbol": "INIT", "watch_signals": ["S2", "S3"], "watch_constituents": ["BinanceFutures"]},
        )
        assert r_sig.status_code == 422
        assert "配置 S1 重点成分来源时，监控信号必须包含 S1" in r_sig.json()["detail"]

        # 3) 非法交易所 -> 精确 422
        r_ex = client.post(
            "/api/triage/sentinels",
            json={"symbol": "INIT", "watch_exchanges": ["kucoin"]},
        )
        assert r_ex.status_code == 422
        assert "不支持的监控交易所" in r_ex.json()["detail"]

        # 4) 合法精准配置往返落库与清空恢复全量
        r_ok = client.post(
            "/api/triage/sentinels",
            json={
                "symbol": "INIT",
                "enabled": True,
                "watch_exchanges": ["Gate"],
                "watch_signals": ["s1"],
                "watch_constituents": ["BinanceFutures", "BitgetFutures"],
            },
        )
        assert r_ok.status_code == 200
        cfg_saved = r_ok.json()["item"]["config"]
        assert cfg_saved["watch_exchanges"] == ["gate"]
        assert cfg_saved["watch_signals"] == ["S1"]
        assert cfg_saved["watch_constituents"] == ["binance_future", "bitget_future"]

        # 局部更新仅改阈值（未传范围字段），保留原范围
        r_keep = client.post(
            "/api/triage/sentinels",
            json={"symbol": "INIT", "enabled": True, "weight_drop_pct": 7.5},
        )
        assert r_keep.status_code == 200
        assert r_keep.json()["item"]["config"]["watch_exchanges"] == ["gate"]
        assert r_keep.json()["item"]["config"]["watch_constituents"] == ["binance_future", "bitget_future"]

        # 显式传空数组 [] 清空恢复全量
        r_clear = client.post(
            "/api/triage/sentinels",
            json={"symbol": "INIT", "enabled": True, "watch_exchanges": [], "watch_signals": [], "watch_constituents": []},
        )
        assert r_clear.status_code == 200
        cfg_cleared = r_clear.json()["item"]["config"]
        assert cfg_cleared["watch_exchanges"] == []
        assert cfg_cleared["watch_signals"] == []
        assert cfg_cleared["watch_constituents"] == []


# ---------------------------------------------------------------------------
# #T016：手动哨兵 S1 边缘抖动降噪 + 反向偏离标识 + 空腿深负溢价/毒费率硬熔断
# ---------------------------------------------------------------------------


def test_t016_recommend_action_for_short_blocks_toxic_premium_and_funding() -> None:
    svc = ArbSentinelService(store=SnapshotStore(), settings_repo=SimpleNamespace())  # type: ignore[arg-type]

    # 1) 仅深负溢价 (-1.5%) -> 严禁「立刻点启」
    v_prem = _mk_view(
        "INIT",
        perps={
            "binance": SentinelPerpQuote("binance", "INITUSDT", bid=0.170, ask=0.171, index=0.171, prem_pct=-0.1, fr_pct=-0.02, interval_h=4.0),
            "gate": SentinelPerpQuote("gate", "INIT_USDT", bid=0.186, ask=0.187, index=0.186, prem_pct=-1.5, fr_pct=-0.05, interval_h=4.0),
        },
    )
    act_prem = svc._recommend_action_for_short(v_prem, "gate")
    assert "立刻点启" not in act_prem
    assert "深负溢价" in act_prem

    # 2) 按 4h 周期折算 -0.60%/4h = -0.15%/h -> 严禁「立刻点启」
    v_fr4h = _mk_view(
        "INIT",
        perps={
            "binance": SentinelPerpQuote("binance", "INITUSDT", bid=0.170, ask=0.171, index=0.171, prem_pct=-0.1, fr_pct=-0.02, interval_h=4.0),
            "gate": SentinelPerpQuote("gate", "INIT_USDT", bid=0.186, ask=0.187, index=0.186, prem_pct=-0.5, fr_pct=-0.60, interval_h=4.0),
        },
    )
    act_fr4h = svc._recommend_action_for_short(v_fr4h, "gate")
    assert "立刻点启" not in act_fr4h
    assert "高负费" in act_fr4h

    # 3) 按 1h 周期折算 -0.15%/1h = -0.15%/h -> 严禁「立刻点启」
    v_fr1h = _mk_view(
        "INIT",
        perps={
            "binance": SentinelPerpQuote("binance", "INITUSDT", bid=0.170, ask=0.171, index=0.171, prem_pct=-0.1, fr_pct=-0.02, interval_h=4.0),
            "gate": SentinelPerpQuote("gate", "INIT_USDT", bid=0.186, ask=0.187, index=0.186, prem_pct=-0.5, fr_pct=-0.15, interval_h=1.0),
        },
    )
    act_fr1h = svc._recommend_action_for_short(v_fr1h, "gate")
    assert "立刻点启" not in act_fr1h
    assert "高负费" in act_fr1h

    # 4) 临界安全值 (-1.4% 溢价、-0.14%/1h) -> 允许正常「立刻点启」
    v_safe = _mk_view(
        "INIT",
        perps={
            "binance": SentinelPerpQuote("binance", "INITUSDT", bid=0.170, ask=0.171, index=0.171, prem_pct=-0.1, fr_pct=-0.02, interval_h=4.0),
            "gate": SentinelPerpQuote("gate", "INIT_USDT", bid=0.186, ask=0.187, index=0.186, prem_pct=-1.4, fr_pct=-0.14, interval_h=1.0),
        },
    )
    act_safe = svc._recommend_action_for_short(v_safe, "gate")
    assert "立刻点启【多 Binance / 空 Gate】" in act_safe

    # 5) interval_h 缺失但 fr_pct <= -0.15 -> Fail-Closed 熔断
    v_no_iv = _mk_view(
        "INIT",
        perps={
            "binance": SentinelPerpQuote("binance", "INITUSDT", bid=0.170, ask=0.171, index=0.171, prem_pct=-0.1, fr_pct=-0.02, interval_h=4.0),
            "gate": SentinelPerpQuote("gate", "INIT_USDT", bid=0.186, ask=0.187, index=0.186, prem_pct=-0.2, fr_pct=-0.60, interval_h=None),
        },
    )
    act_no_iv = svc._recommend_action_for_short(v_no_iv, "gate")
    assert "立刻点启" not in act_no_iv and "周期未知" in act_no_iv

    # 6) prem_pct 缺失但 (mid - index)/index <= -1.5% -> 兜底熔断
    v_no_prem = _mk_view(
        "INIT",
        perps={
            "binance": SentinelPerpQuote("binance", "INITUSDT", bid=0.170, ask=0.171, index=0.171, prem_pct=-0.1, fr_pct=-0.02, interval_h=4.0),
            "gate": SentinelPerpQuote("gate", "INIT_USDT", bid=0.182, ask=0.183, index=0.186, prem_pct=None, fr_pct=-0.02, interval_h=4.0),
        },
    )
    act_no_prem = svc._recommend_action_for_short(v_no_prem, "gate")
    assert "立刻点启" not in act_no_prem and "深负溢价" in act_no_prem

    # 7) 仅余滞后高负费、无深负溢价 -> 文案区分 TWAP 滞后而非固定写「指数尚未实质回归」
    v_lag_fr = _mk_view(
        "INIT",
        perps={
            "binance": SentinelPerpQuote("binance", "INITUSDT", bid=0.170, ask=0.171, index=0.171, prem_pct=-0.1, fr_pct=-0.02, interval_h=4.0),
            "gate": SentinelPerpQuote("gate", "INIT_USDT", bid=0.186, ask=0.187, index=0.172, prem_pct=-0.2, fr_pct=-0.80, interval_h=4.0),
        },
    )
    act_lag_fr = svc._recommend_action_for_short(v_lag_fr, "gate")
    assert "立刻点启" not in act_lag_fr and "TWAP 滞后" in act_lag_fr and "指数尚未实质回归" not in act_lag_fr


def test_t016_s1_init_1301_edge_jitter_downgrades_p1_and_does_not_block_p0_regression() -> None:
    """复现 2026-12-24 13:01 INIT 实盘误报：HL 25%→0% 边缘抖动自动降 P1 且 300s 冷却，不吞随后真回归 P0。"""
    svc = ArbSentinelService(store=SnapshotStore(), settings_repo=SimpleNamespace())  # type: ignore[arg-type]
    item = ArbSentinelWatchItem(symbol="INIT", config=ArbSentinelConfig(weight_drop_pct=5.0))
    st = SymbolSentinelState(symbol="INIT")

    base_comp = {
        "bybit_future": 25.0,
        "gate_future": 25.0,
        "hyperliquid_future": 25.0,
        "okx_future": 25.0,
        "binance_future": 0.0,
        "bitget_future": 0.0,
    }
    jitter_comp = {
        "bybit_future": 33.3,
        "gate_future": 33.3,
        "hyperliquid_future": 0.0,
        "okx_future": 33.3,
        "binance_future": 0.0,
        "bitget_future": 0.0,
    }

    def _view(ts: float, gate_idx: float, gate_prem: float, gate_fr: float, gate_comp: dict[str, float]) -> SentinelMarketView:
        return _mk_view(
            "INIT",
            ts=ts,
            perps={
                "binance": SentinelPerpQuote("binance", "INITUSDT", bid=0.1700, ask=0.1702, mark=0.1701, index=0.1710, prem_pct=-0.2, fr_pct=-0.02, interval_h=4.0),
                "hyperliquid": SentinelPerpQuote("hyperliquid", "INIT", bid=0.1850, ask=0.1855, mark=0.1852, index=0.1856, prem_pct=-0.3, fr_pct=-0.05, interval_h=1.0),
                "gate": SentinelPerpQuote("gate", "INIT_USDT", bid=0.1858, ask=0.1860, mark=0.1859, index=gate_idx, prem_pct=gate_prem, fr_pct=gate_fr, interval_h=4.0, constituents=gate_comp),
            },
        )

    # 首拍建线
    svc.evaluate_symbol(st, _view(1000.0, 0.18586, -2.60, -1.01, base_comp), item)
    assert st.comp_ref_index_gap["gate"] > 8.0

    # 连续 2 拍确认 HL 25% -> 0%，但 BN/BG 仍 0%、Gate 指数未收窄、溢价 -2.60%、FR -1.01%/4h
    assert svc.evaluate_symbol(st, _view(1025.0, 0.18586, -2.60, -1.01, jitter_comp), item, fresh_comp_exchanges={"gate"})[0] == []
    evs_jit, _, _ = svc.evaluate_symbol(st, _view(1033.0, 0.18586, -2.60, -1.01, jitter_comp), item, fresh_comp_exchanges={"gate"})
    assert len(evs_jit) == 1
    ev = evs_jit[0]
    assert ev.kind == "price_watch" and ev.level == "normal"
    assert "ℹ️【P1 成分抖动】" in ev.title
    assert "立刻点启" not in ev.action
    assert "深负溢价" in ev.action and "高负费" in ev.action
    assert ev.commit is not None
    ev.commit()
    assert "S1_comp_p1_gate" in st.last_fired
    assert "S1_comp_gate" not in st.last_fired

    # 100s 内（< 300s 冷却）再次高价池边缘抖动（HL 恢复 25%）-> 被 P1 冷却抑制且静默推进基线、清 pending
    assert svc.evaluate_symbol(st, _view(1120.0, 0.18586, -2.60, -1.01, base_comp), item, fresh_comp_exchanges={"gate"})[0] == []
    assert svc.evaluate_symbol(st, _view(1128.0, 0.18586, -2.60, -1.01, base_comp), item, fresh_comp_exchanges={"gate"})[0] == []
    assert st.comp_ref["gate"] == base_comp
    assert "gate" not in st.comp_pending_diff

    # 120s 后真回归到来（BN 0% -> 25% 恢复权重、指数骤缩、TWAP 费率仍滞后 -0.80%/4h）-> 不被 P1 冷却吞掉，直通 P0 但熔断立刻点启！
    real_comp = {
        "bybit_future": 25.0,
        "gate_future": 25.0,
        "okx_future": 25.0,
        "binance_future": 25.0,
        "hyperliquid_future": 0.0,
        "bitget_future": 0.0,
    }
    assert svc.evaluate_symbol(st, _view(1150.0, 0.1720, -0.30, -0.80, real_comp), item, fresh_comp_exchanges={"gate"})[0] == []
    evs_p0, _, _ = svc.evaluate_symbol(st, _view(1158.0, 0.1720, -0.30, -0.80, real_comp), item, fresh_comp_exchanges={"gate"})
    assert len(evs_p0) == 1
    assert evs_p0[0].code == "S1_COMP_GATE"
    assert evs_p0[0].priority == "critical" and evs_p0[0].kind == "arb_sentinel" and evs_p0[0].level == "urgent"
    assert "立刻点启" not in evs_p0[0].action and "TWAP 滞后" in evs_p0[0].action


def test_t016_s1_true_regression_and_adverse_deanchor_samples() -> None:
    """真回归样本维持 P0 并输出立刻点启；反向断锚恶化样本标注 ⚠️ 成分反向偏离 且严禁喊立刻点启。"""
    svc = ArbSentinelService(store=SnapshotStore(), settings_repo=SimpleNamespace())  # type: ignore[arg-type]
    item = ArbSentinelWatchItem(symbol="INIT", config=ArbSentinelConfig(weight_drop_pct=5.0))

    # 1) 真回归样本
    st_reg = SymbolSentinelState(symbol="INIT")
    base_reg = {"bybit_future": 33.3, "okx_future": 33.3, "gate_future": 33.4, "binance_future": 0.0}
    next_reg = {"bybit_future": 25.0, "okx_future": 25.0, "gate_future": 25.0, "binance_future": 25.0}
    v_r0 = _mk_view("INIT", ts=100.0, perps={
        "binance": SentinelPerpQuote("binance", "INITUSDT", bid=0.170, ask=0.171, mark=0.1705, index=0.171, prem_pct=-0.1, fr_pct=-0.02, interval_h=4.0),
        "gate": SentinelPerpQuote("gate", "INIT_USDT", bid=0.188, ask=0.189, mark=0.188, index=0.186, prem_pct=-2.2, fr_pct=-0.80, interval_h=4.0, constituents=base_reg),
    })
    v_r1 = _mk_view("INIT", ts=125.0, perps={
        "binance": SentinelPerpQuote("binance", "INITUSDT", bid=0.170, ask=0.171, mark=0.1705, index=0.171, prem_pct=-0.1, fr_pct=-0.02, interval_h=4.0),
        "gate": SentinelPerpQuote("gate", "INIT_USDT", bid=0.188, ask=0.189, mark=0.172, index=0.172, prem_pct=-0.3, fr_pct=-0.05, interval_h=4.0, constituents=next_reg),
    })
    v_r2 = _mk_view("INIT", ts=133.0, perps=v_r1.perps)
    svc.evaluate_symbol(st_reg, v_r0, item)
    assert svc.evaluate_symbol(st_reg, v_r1, item, fresh_comp_exchanges={"gate"})[0] == []
    evs_reg, _, _ = svc.evaluate_symbol(st_reg, v_r2, item, fresh_comp_exchanges={"gate"})
    assert len(evs_reg) == 1
    assert evs_reg[0].code == "S1_COMP_GATE" and evs_reg[0].priority == "critical"
    assert "立刻点启【多 Binance / 空 Gate】" in evs_reg[0].action

    # 2) 反向恶化样本：BN 16.7% -> 0% 被踢出，Gate 指数由 0.180 扩升至 0.188（同行差 +5.26% -> +9.94%）
    st_adv = SymbolSentinelState(symbol="INIT")
    base_adv = {"binance_future": 16.7, "okx_future": 33.3, "bybit_future": 25.0, "gate_future": 25.0}
    next_adv = {"binance_future": 0.0, "okx_future": 40.0, "bybit_future": 30.0, "gate_future": 30.0}
    v_a0 = _mk_view("INIT", ts=200.0, perps={
        "binance": SentinelPerpQuote("binance", "INITUSDT", bid=0.170, ask=0.171, mark=0.1705, index=0.171, prem_pct=-0.1, fr_pct=-0.02, interval_h=4.0),
        "gate": SentinelPerpQuote("gate", "INIT_USDT", bid=0.178, ask=0.179, mark=0.178, index=0.180, prem_pct=-0.8, fr_pct=-0.10, interval_h=4.0, constituents=base_adv),
    })
    v_a1 = _mk_view("INIT", ts=225.0, perps={
        "binance": SentinelPerpQuote("binance", "INITUSDT", bid=0.170, ask=0.171, mark=0.1705, index=0.171, prem_pct=-0.1, fr_pct=-0.02, interval_h=4.0),
        "gate": SentinelPerpQuote("gate", "INIT_USDT", bid=0.184, ask=0.185, mark=0.184, index=0.188, prem_pct=-1.1, fr_pct=-0.12, interval_h=4.0, constituents=next_adv),
    })
    v_a2 = _mk_view("INIT", ts=233.0, perps=v_a1.perps)
    svc.evaluate_symbol(st_adv, v_a0, item)
    assert svc.evaluate_symbol(st_adv, v_a1, item, fresh_comp_exchanges={"gate"})[0] == []
    evs_adv, _, _ = svc.evaluate_symbol(st_adv, v_a2, item, fresh_comp_exchanges={"gate"})
    assert len(evs_adv) == 1
    assert evs_adv[0].code == "S1_COMP_ADVERSE_GATE"
    assert "⚠️" in evs_adv[0].title and "成分反向偏离" in evs_adv[0].title
    assert "立刻点启" not in evs_adv[0].action
    assert "反向偏离" in evs_adv[0].action


def test_format_sentinel_alert_text_full_comp_scoped_zero_and_cap_12() -> None:
    """#T019：去 [:3] 补齐 100%、定所模式保留其他所已有成分且异动/监控所留 0%、超 12 源聚尾为 其他:X%。"""
    # 1) 4 源 (25%x4) 与 6 源常规模式完整输出凑齐 100%，非异动非监控所隐藏 0%
    st = SymbolSentinelState(symbol="INIT")
    st.latest_constituents["okx"] = {
        "binance_future": 20.0,
        "bybit_future": 20.0,
        "okx_future": 18.0,
        "bitget_future": 16.0,
        "gate_future": 14.0,
        "htx_future": 12.0,
        "mexc_future": 0.0,
    }
    view = _mk_view(
        "INIT",
        ts=100.0,
        perps={
            "binance": SentinelPerpQuote(
                "binance", "INITUSDT", bid=0.17, ask=0.171, index=0.171,
                constituents={"binance": 25.0, "okx": 25.0, "bybit": 25.0, "gate": 25.0, "bitget": 0.0},
            ),
            "gate": SentinelPerpQuote(
                "gate", "INIT_USDT", bid=0.188, ask=0.189, index=0.186,
                constituents={"bybit_future": 40.0, "okx_future": 30.0, "gate_future": 30.0, "binance_future": 0.0},
            ),
            "okx": SentinelPerpQuote("okx", "INIT-USDT-SWAP", bid=0.175, ask=0.176, index=0.175),
        },
    )
    ev_gate = SentinelAlertEvent(
        code="S1_COMP_GATE",
        title="🚨【P0 变盘】[INIT] Gate 指数成分异动",
        priority="critical",
        detail="Gate 成分变化",
        action="观望",
        kind="arb_sentinel",
        level="urgent",
    )
    text_reg = format_sentinel_alert_text(ev_gate, view, st)
    comp_line = next(ln for ln in text_reg.splitlines() if ln.startswith("指数成分："))
    assert "BN(binance:25%/bybit:25%/gate:25%/okx:25%)" in comp_line
    assert "bitget:0%" not in comp_line
    assert "OKX(binance_future:20%/bybit_future:20%/okx_future:18%/bitget_future:16%/gate_future:14%/htx_future:12%)" in comp_line
    assert "mexc_future:0%" not in comp_line
    assert "Gate(bybit_future:40%/gate_future:30%/okx_future:30%/binance_future:0%)" in comp_line

    # 2) 定所模式（watch_exchanges=["gate"]）不得抹除 BN/OKX 已有成分，仅监控所/异动所保留 0%
    scoped_cfg = ArbSentinelConfig(watch_exchanges=["gate"], watch_signals=["S1"], watch_constituents=["binance_future"])
    ev_startup = SentinelAlertEvent(
        code="STARTUP",
        title="✅ [INIT] 定向变盘哨兵已上线",
        priority="high",
        detail="上线",
        action="等待",
        kind="price_watch",
        level="normal",
    )
    text_scoped = format_sentinel_alert_text(ev_startup, view, st, item_cfg=scoped_cfg)
    comp_scoped = next(ln for ln in text_scoped.splitlines() if ln.startswith("指数成分："))
    assert "BN(binance:25%/bybit:25%/gate:25%/okx:25%)" in comp_scoped
    assert "bitget:0%" not in comp_scoped
    assert "OKX(binance_future:20%/bybit_future:20%/okx_future:18%/bitget_future:16%/gate_future:14%/htx_future:12%)" in comp_scoped
    assert "Gate(bybit_future:40%/gate_future:30%/okx_future:30%/binance_future:0%)" in comp_scoped

    # 3) 超 12 源聚尾为 其他:X%，且正权重优先、总项严格 <= 12
    many_comps = {f"s{i:02d}": 7.0 for i in range(1, 15)}
    many_comps["z_a"] = 0.0
    many_comps["z_b"] = 0.0
    many_comps["s15"] = 2.0
    view_many = _mk_view(
        "INIT",
        ts=100.0,
        perps={
            "binance": SentinelPerpQuote("binance", "INITUSDT", bid=0.17, ask=0.171, index=0.171, constituents=many_comps),
        },
    )
    ev_radar = SentinelAlertEvent(
        code="RADAR_COMP",
        title="【P0 改表雷达】[INIT] BN 指数骤变",
        priority="critical",
        detail="雷达触发",
        action="观察",
        kind="arb_sentinel",
        level="urgent",
        trigger_exchange="binance",
    )
    text_many = format_sentinel_alert_text(ev_radar, view_many, None)
    comp_many = next(ln for ln in text_many.splitlines() if ln.startswith("指数成分："))
    inner = comp_many.split("BN(", 1)[1].split(")", 1)[0]
    parts = inner.split("/")
    assert len(parts) == 12
    assert parts[-1] == "其他:23%"  # 3 * 7% + 2% = 23%
    assert all(not p.endswith(":0%") for p in parts[:-1])


