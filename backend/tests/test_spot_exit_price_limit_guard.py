"""现货限价保护带、平仓退路门禁、合规盘口深度与持仓期防卡死监控（V1）全链路专项回归测试。

覆盖冻结蓝图 spot-exit-price-limit-guard-v1.md 全部 6 P0 + 5 P1 + 2 P2 验收边界：
1. Bybit/OKX 现货适配器单字典不可变双市场刷新、usdIndexPrice/零请求 _fresh_index_map、stTag=1 不硬封；
2. Bybit 现货 [Index*(1-y), Index*(1-x)] 动态风险区严禁报绿灯、1000x 跨倍率与非 USDT FX 价格空间硬对齐；
3. ExchangeOpenGateIndex 容量 8000、Single-Flight 并发探针合并、OKX INIT-USDT 防 51001、evaluate_close_leg 独立平仓校验；
4. RouteOpenGateReport 对称退路（SF/FS/SS/FF，合约退路 <=0% 仅软提醒绝不 blocked，blocked_legs 纳入现货退路）；
5. OrderBookDepthValidator 轻量 buy_bids_top/sell_asks_top 经 dataclasses.replace 保留、近端 2% 防钓鱼单误杀；
6. TradeAvailabilityService 现货并发 /price-limit 缓存键按 market_type 隔离、现货买卖文案与合规买量核算；
7. SemiSignalEngine 推流拦截、reconcile Semaphore(4) 并发预热、1 拍硬撤旧 / 2 拍防抖撤旧与健康备选接棒；
8. TriageDossierService 门禁前置至 recommend_astro_params 之前、现货退路硬红灯置顶 hard_flags[0] 禁推平衡点；
9. routes_astro 5 入口分级拦截（运行卡 422 / 暂停卡预览高亮不 422 / 暂停卡确认默认 422 或 force_spot_exit_risk_ack=True / 超时 fail-open）；
10. WebAstroCardService 启用暂停卡切向实盘开仓最后防线（preview 升 L3 强确认 + commit 锁内 409 RISK_ESCALATED）；
11. LiquidationRiskMonitorService 独立免密阶段跑 Astro 卡、Bybit UTA 扣借币/Classic 排除、严格配对过滤防屯币误报、
    bid_size 零请求短路、严格单调迟滞带 1.5%/2.5% 与 P1 冷却纪律、4 行 KV 防截断模板、Astro 卡片红标与 cache_census。
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from fastapi import FastAPI, HTTPException
import httpx
import pytest

from app.api import routes_astro
from app.db.database import connect_database
from app.db.schema import initialize_schema
from app.exchanges.bybit import BybitAdapter
from app.exchanges.okx import OKXAdapter
from app.models.account_connection import (
    AccountConnectionExchange,
    AccountConnectionSecretPayload,
    StoredAccountConnection,
)
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.orderbook import OrderBookLevel, OrderBookSnapshot
from app.models.settings import RiskSettings
from app.models.web_astro_cards import (
    WebAstroCardCommitRequest,
    WebAstroCardPreviewRequest,
    WebAstroCardToggleInput,
)
from app.runtime import cache_census
from app.services.astro_card_projection import project_web_astro_card
from app.services.astro_drafts import AstroDraftStore
from app.services.event_intel_context import EventIntelContextReader
from app.services.exchange_open_gate import (
    CODE_CONTRACT_EXIT_PRICE_LIMIT_WARN,
    CODE_SPOT_EXIT_LIQUIDITY_BLOCKED,
    CODE_SPOT_EXIT_PRICE_LIMIT_BLOCKED,
    CODE_SPOT_EXIT_PRICE_LIMIT_TIGHT,
    OPEN_GATE_MAX_RULES,
    ExchangeOpenGateIndex,
    LivePriceLimitSnapshot,
    parse_binance_open_rule,
    parse_bybit_open_rule,
    parse_okx_open_rule,
)
from app.services.liq_stress_model import AccountMarginSnapshot, AccountSpotHolding, VenuePositionRisk
from app.services.orderbook_validator import (
    NotionalLadderResult,
    NotionalTierEvaluation,
    OrderBookDepthValidator,
    _apply_funding_override,
    evaluate_compliant_liquidity,
)
from app.services.position_liq_fetchers import parse_bybit_payloads, parse_okx_payloads
from app.services.position_liq_monitor import (
    LiquidationRiskMonitorService,
    SEVERITY_CRITICAL,
    SEVERITY_P0,
    SEVERITY_P1,
)
from app.services.semi_signal_engine import (
    RollingSpreadBaseline,
    SemiAutoSignalCandidate,
    SemiSignalEngine,
    SemiSignalRepository,
)
from app.services.snapshot_store import SnapshotStore
from app.services.trade_availability import TradeAvailabilityService
from app.services.triage_dossier import DossierRouteSpec, TriageDossierService
from app.services.web_astro_cards import WebAstroCardService, WebAstroConflictError


NOW = datetime(2026, 12, 23, 2, 0, 0, tzinfo=UTC)
NOW_MS = int(NOW.timestamp() * 1000)


def _mk_market(
    exchange: str,
    symbol: str = "INITUSDT",
    *,
    market_type: MarketType = MarketType.SPOT,
    raw_symbol: str | None = None,
    bid: float = 0.1395,
    ask: float = 0.1400,
    bid_size: float | None = 50_000.0,
    ask_size: float | None = 50_000.0,
    mark_price: float | None = None,
    index_price: float | None = 0.185858,
    volume_24h_usdt: float = 5_000_000.0,
    price_multiplier: float = 1.0,
    original_quote_currency: str | None = None,
    quote_conversion_rate: float = 1.0,
) -> MarketSnapshot:
    base = symbol[:-4] if symbol.endswith("USDT") else symbol
    return MarketSnapshot(
        symbol=symbol,
        base=base,
        exchange=exchange,
        market_type=market_type,
        bid=bid,
        ask=ask,
        bid_size=bid_size,
        ask_size=ask_size,
        mark_price=mark_price,
        index_price=index_price,
        volume_24h_usdt=volume_24h_usdt,
        funding_rate_pct=0.01 if market_type == MarketType.FUTURE else None,
        funding_interval_hours=4 if market_type == MarketType.FUTURE else None,
        funding_next_time=(NOW + timedelta(hours=2)) if market_type == MarketType.FUTURE else None,
        timestamp=NOW,
        raw_symbol=raw_symbol or symbol,
        symbol_alias_price_multiplier=price_multiplier,
        original_quote_currency=original_quote_currency,
        quote_conversion_rate=quote_conversion_rate,
    )


def _mk_sf_opp(
    *,
    symbol: str = "INITUSDT",
    buy_ex: str = "bybit",
    sell_ex: str = "bybit",
    buy_bid: float = 0.1395,
    buy_ask: float = 0.1400,
    sell_bid: float = 0.1520,
    sell_ask: float = 0.1525,
    buy_raw: str | None = None,
    sell_raw: str | None = None,
    buy_mult: float = 1.0,
    sell_mult: float = 1.0,
) -> Opportunity:
    open_pct = (sell_bid - buy_ask) / buy_ask * 100.0
    close_pct = (buy_bid - sell_ask) / sell_ask * 100.0
    return Opportunity(
        id=f"SF:{symbol}:{buy_ex}:{sell_ex}",
        type=OpportunityType.SF,
        symbol=symbol,
        buy_exchange=buy_ex,
        buy_market_type=MarketType.SPOT,
        buy_raw_symbol=buy_raw or symbol,
        sell_exchange=sell_ex,
        sell_market_type=MarketType.FUTURE,
        sell_raw_symbol=sell_raw or symbol,
        open_spread_pct=open_pct,
        close_spread_pct=close_pct,
        fee_adjusted_open_pct=open_pct - 0.15,
        spread_width_pct=0.2,
        buy_bid=buy_bid,
        buy_ask=buy_ask,
        sell_bid=sell_bid,
        sell_ask=sell_ask,
        buy_price_multiplier=buy_mult,
        sell_price_multiplier=sell_mult,
        buy_volume_24h_usdt=5_000_000.0,
        sell_volume_24h_usdt=5_000_000.0,
        funding_rate_buy_pct=None,
        funding_rate_sell_pct=0.05,
        net_funding_pct=0.05,
        risk_labels=[],
        last_seen_at=NOW,
        fake_reasons=[],
    )


# ---------------------------------------------------------------------------
# 1. 模块 A：Bybit/OKX 现货规则单字典不可变合并、指数价与防双拉
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bybit_and_okx_spot_rules_single_dict_merge_and_index_price() -> None:
    """Bybit/OKX 现货与合约规则在单一 _open_rules 不可变合并互不覆写；Bybit 读 usdIndexPrice，OKX 防双拉。"""
    def _bybit_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "tickers?category=spot" in url:
            return httpx.Response(
                200,
                json={
                    "retCode": 0,
                    "result": {
                        "list": [
                            {
                                "symbol": "INITUSDT",
                                "bid1Price": "0.1395",
                                "ask1Price": "0.1400",
                                "bid1Size": "33942",
                                "ask1Size": "12000",
                                "usdIndexPrice": "0.185858",
                                "turnover24h": "4500000",
                            }
                        ]
                    },
                },
            )
        if "instruments-info?category=spot" in url:
            return httpx.Response(
                200,
                json={
                    "retCode": 0,
                    "result": {
                        "list": [
                            {
                                "symbol": "INITUSDT",
                                "status": "Trading",
                                "stTag": "1",
                                "riskParameters": {"priceLimitRatioX": "0.1", "priceLimitRatioY": "0.2"},
                            },
                            {"symbol": "INITBTC", "status": "Trading"},
                        ]
                    },
                },
            )
        if "tickers?category=linear" in url:
            return httpx.Response(
                200,
                json={
                    "retCode": 0,
                    "result": {
                        "list": [
                            {
                                "symbol": "INITUSDT",
                                "bid1Price": "0.1520",
                                "ask1Price": "0.1525",
                                "markPrice": "0.1522",
                                "indexPrice": "0.1858",
                                "turnover24h": "8000000",
                                "fundingRate": "-0.01",
                            }
                        ]
                    },
                },
            )
        if "instruments-info?category=linear" in url:
            return httpx.Response(
                200,
                json={
                    "retCode": 0,
                    "result": {
                        "list": [
                            {
                                "symbol": "INITUSDT",
                                "contractType": "LinearPerpetual",
                                "status": "Trading",
                                "riskParameters": {"priceLimitRatioX": "0.05", "priceLimitRatioY": "0.1"},
                            }
                        ]
                    },
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_bybit_handler)) as client:
        adapter = BybitAdapter(client=client)
        spot_snaps = await adapter.fetch_spot_tickers()
        fut_snaps = await adapter.fetch_future_tickers()
        assert len(spot_snaps) == 1 and spot_snaps[0].index_price == pytest.approx(0.185858)
        assert len(fut_snaps) == 1
        assert ("spot", "INITUSDT") in adapter._open_rules
        assert ("future", "INITUSDT") in adapter._open_rules
        assert ("spot", "INITBTC") not in adapter._open_rules
        spot_rule = adapter._open_rules[("spot", "INITUSDT")]
        assert spot_rule.trading is True
        assert spot_rule.price_limit_mode == "bybit_spot_xy"
        assert spot_rule.limit_x == pytest.approx(0.1)
        assert spot_rule.limit_y == pytest.approx(0.2)
        assert any("stTag=1" in r for r in spot_rule.restrictions)

    # OKX：并发调用 _fetch_index_prices 仅打 1 次 HTTP；fetch_spot_tickers 仅零请求复用 _fresh_index_map 且保留双市场规则
    okx_index_calls = 0

    def _okx_handler(req: httpx.Request) -> httpx.Response:
        nonlocal okx_index_calls
        url = str(req.url)
        if "index-tickers" in url:
            okx_index_calls += 1
            return httpx.Response(200, json={"code": "0", "data": [{"instId": "INIT-USDT", "idxPx": "0.186"}]})
        if "tickers?instType=SPOT" in url:
            return httpx.Response(
                200,
                json={"code": "0", "data": [{"instId": "INIT-USDT", "bidPx": "0.140", "askPx": "0.141", "volCcyQuote24h": "1000000"}]},
            )
        if "instruments?instType=SPOT" in url:
            return httpx.Response(
                200,
                json={"code": "0", "data": [{"instId": "INIT-USDT", "state": "live"}, {"instId": "INIT-BTC", "state": "live"}]},
            )
        if "instruments?instType=SWAP" in url:
            return httpx.Response(
                200,
                json={"code": "0", "data": [{"instId": "INIT-USDT-SWAP", "state": "live", "ctVal": "1", "ctMult": "1"}]},
            )
        return httpx.Response(200, json={"code": "0", "data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_okx_handler)) as client:
        okx = OKXAdapter(client=client)
        await asyncio.gather(okx._fetch_index_prices(), okx._fetch_index_prices(), okx._fetch_index_prices())
        assert okx_index_calls == 1
        spot_rows = await okx.fetch_spot_tickers()
        assert okx_index_calls == 1  # 零额外 index-tickers 请求
        assert len(spot_rows) == 1 and spot_rows[0].index_price == pytest.approx(0.186)
        await okx._fetch_contract_multipliers()
        assert ("spot", "INIT-USDT") in okx._open_rules
        assert ("future", "INIT-USDT-SWAP") in okx._open_rules
        assert okx._open_rules[("spot", "INIT-USDT")].price_limit_mode == ""


# ---------------------------------------------------------------------------
# 2. 模块 A：Bybit 动态限价风险区、Single-Flight 探针、evaluate_close_leg、1000x + FX
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bybit_spot_dynamic_risk_zone_single_flight_and_1000x_fx_space() -> None:
    """验证 P0-1/P0-2/P1-3：动态风险区禁报绿灯、单飞合并探针、OKX INIT-USDT、1000x + FX 对齐。"""
    assert OPEN_GATE_MAX_RULES == 8_000

    rule = parse_bybit_open_rule(
        {
            "symbol": "INITUSDT",
            "status": "Trading",
            "riskParameters": {"priceLimitRatioX": "0.1", "priceLimitRatioY": "0.2"},
        },
        market_type=MarketType.SPOT,
        now_ms=NOW_MS,
    )
    assert rule is not None and rule.price_limit_mode == "bybit_spot_xy"

    idx = ExchangeOpenGateIndex()
    idx.upsert_rules([rule])

    # 1) 落入 [Index*(1-y), Index*(1-x)] = [0.80, 0.90] 且无权威探针 -> 严禁报 available 绿灯，必须标 tight！
    v_dyn = idx.evaluate_close_leg(
        exchange="bybit",
        market_type=MarketType.SPOT,
        raw_symbol="INITUSDT",
        close_side="sell",
        reference_price=0.85,
        index_price=1.0,
        spot_mid_price=0.85,
        now=NOW,
    )
    assert v_dyn.state == "tight"
    assert v_dyn.reason_code == CODE_SPOT_EXIT_PRICE_LIMIT_TIGHT
    assert "动态限价风险区" in v_dyn.detail

    # 2) 跌穿外层绝对地板 Index*(1-y)=0.80 -> 近似公式粗拦 blocked
    v_floor = idx.evaluate_close_leg(
        exchange="bybit",
        market_type=MarketType.SPOT,
        raw_symbol="INITUSDT",
        close_side="sell",
        reference_price=0.79,
        index_price=1.0,
        spot_mid_price=0.79,
        now=NOW,
    )
    assert v_floor.state == "blocked"
    assert v_floor.reason_code == CODE_SPOT_EXIT_PRICE_LIMIT_BLOCKED

    # 3) Single-Flight 并发合并探针 + OKX 现货无连字符自动转 INIT-USDT 且跳过 open-interest
    http_calls: list[str] = []

    def _probe_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        http_calls.append(url)
        if "bybit.com/v5/market/price-limit" in url:
            assert "category=spot" in url
            return httpx.Response(200, json={"retCode": 0, "result": {"buyLmt": "0.22", "sellLmt": "0.14162"}})
        if "okx.com/api/v5/public/price-limit" in url:
            assert "instId=INIT-USDT" in url
            return httpx.Response(
                200,
                json={"code": "0", "data": [{"instId": "INIT-USDT", "instType": "MARGIN", "enabled": True, "buyLmt": "0.21", "sellLmt": "0.142"}]},
            )
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_probe_handler)) as client:
        p_idx = ExchangeOpenGateIndex(http_client=client)
        r1, r2, r3 = await asyncio.gather(
            p_idx.probe_leg_live("bybit", MarketType.SPOT, "INITUSDT", now=NOW),
            p_idx.probe_leg_live("bybit", MarketType.SPOT, "INITUSDT", now=NOW),
            p_idx.probe_leg_live("bybit", MarketType.SPOT, "INITUSDT", now=NOW),
        )
        assert r1 is not None and r2 is not None and r3 is not None
        assert r1.sell_limit == pytest.approx(0.14162)
        assert sum(1 for u in http_calls if "bybit.com" in u) == 1  # Single-Flight 仅发 1 次 HTTP

        okx_p = await p_idx.probe_leg_live("okx", MarketType.SPOT, "INITUSDT", now=NOW)
        assert okx_p is not None and okx_p.sell_limit == pytest.approx(0.142)
        assert not any("open-interest" in u for u in http_calls)

    # 4) evaluate_close_leg 完全忽略 force_reduce_only / buy_open_blocked / delist_cutoff_ms
    bn_ro = parse_binance_open_rule(
        {
            "symbol": "INITUSDT",
            "status": "TRADING",
            "deliveryDate": NOW_MS + 10 * 60 * 1000,
            "filters": [{"filterType": "POSITION_RISK_CONTROL", "positionControlSide": "BOTH"}],
        },
        market_type=MarketType.FUTURE,
        now_ms=NOW_MS,
    )
    idx.upsert_rules([bn_ro])
    v_close_fut = idx.evaluate_close_leg(
        exchange="binance",
        market_type=MarketType.FUTURE,
        raw_symbol="INITUSDT",
        close_side="sell",
        reference_price=1.0,
        mark_price=1.0,
        now=NOW,
    )
    assert v_close_fut.state == "available"

    # 5) 1000x 倍率 + 非 USDT FX 价格空间对齐：buy_market.symbol_alias_price_multiplier=1.0 但 opp.buy_price_multiplier=1000.0
    raw_probe = LivePriceLimitSnapshot(
        buy_limit=0.00020,
        sell_limit=0.00014162,  # 乘 1000 * 1.001 (USDC FX) = 0.14176162
        oi_ratio_pct=None,
        at_oi_cap=None,
        source="Bybit spot price-limit",
        observed_at_ms=NOW_MS,
        authoritative=True,
    )
    unscaled_mkt = _mk_market(
        "bybit",
        "1000PEPEUSDT",
        market_type=MarketType.SPOT,
        raw_symbol="PEPEUSDT",
        bid=0.0001395,
        ask=0.0001400,
        index_price=0.0001858,
        price_multiplier=1.0,
        original_quote_currency="USDC",
        quote_conversion_rate=1.001,
    )
    report = idx.evaluate_route(
        buy_exchange="bybit",
        buy_market_type=MarketType.SPOT,
        buy_raw_symbol="PEPEUSDT",
        buy_ask=0.14014,
        buy_bid=0.13964,  # 归一化空间 < 0.14176162 -> 必须准确命中阻断
        sell_exchange="binance",
        sell_market_type=MarketType.FUTURE,
        sell_raw_symbol="1000PEPEUSDT",
        sell_bid=0.1520,
        sell_ask=0.1525,
        buy_market=unscaled_mkt,
        buy_probe=raw_probe,
        buy_price_multiplier=1000.0,
        sell_price_multiplier=1.0,
        now=NOW,
    )
    assert report.spot_exit_blocked is True
    assert report.is_blocked is True
    assert report.is_price_limit_blocked is True
    assert report.is_hard_price_breach is True
    assert ("bybit", "spot") in report.blocked_legs
    assert report.buy_exit_leg is not None
    assert report.buy_exit_leg.limit_price == pytest.approx(0.00014162 * 1000.0 * 1.001)

    # 6) 合约腿平仓退路 <= 0% 仅生成软预警 CODE_CONTRACT_EXIT_PRICE_LIMIT_WARN，绝不置 blocked
    fut_probe = LivePriceLimitSnapshot(
        buy_limit=0.150,
        sell_limit=0.130,
        oi_ratio_pct=None,
        at_oi_cap=None,
        source="Bybit price-limit",
        observed_at_ms=NOW_MS,
        authoritative=True,
    )
    ff_report = ExchangeOpenGateIndex().evaluate_route(
        buy_exchange="binance",
        buy_market_type=MarketType.FUTURE,
        buy_raw_symbol="INITUSDT",
        buy_ask=0.140,
        buy_bid=0.139,
        sell_exchange="bybit",
        sell_market_type=MarketType.FUTURE,
        sell_raw_symbol="INITUSDT",
        sell_bid=0.151,
        sell_ask=0.152,  # 平空买回 0.152 > buyLmt 0.150 -> headroom < 0%
        sell_probe=fut_probe,
        now=NOW,
    )
    assert ff_report.is_blocked is False
    assert ff_report.sell_exit_leg is not None
    assert ff_report.sell_exit_leg.state == "tight"
    assert ff_report.sell_exit_leg.reason_code == CODE_CONTRACT_EXIT_PRICE_LIMIT_WARN


# ---------------------------------------------------------------------------
# 3. 模块 C：合规盘口深度、近端 2% 防钓鱼单误杀、dataclasses.replace 与 TradeAvailability
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_compliant_liquidity_anti_fishing_dataclasses_replace_and_trade_availability() -> None:
    """验证 P1-1 与 P1-5：远端钓鱼单不误杀、贴墙近端假买盘硬拦、funding override 保留退路元组、单币查询缓存隔离。"""
    # 1) 远端钓鱼单（距顶档 5%，在限价下方）+ 顶档充裕（headroom +3%）：绝不误杀
    liq_far = evaluate_compliant_liquidity(
        [(0.150, 2000.0), (0.140, 50_000.0)],
        side="bid",
        limit_price=0.145,
        band_pct=2.0,
    )
    assert liq_far is not None
    assert liq_far.near_raw_depth_usdt == pytest.approx(300.0)
    assert liq_far.near_compliant_depth_usdt == pytest.approx(300.0)
    assert liq_far.blocked_levels_count == 1

    # 2) 贴墙（headroom +1.0% < 2.0%）且近端原始买盘 >= 200U 但合规买盘 < 200U -> 升级 CODE_SPOT_EXIT_LIQUIDITY_BLOCKED
    idx = ExchangeOpenGateIndex()
    probe = LivePriceLimitSnapshot(
        buy_limit=0.20,
        sell_limit=0.14162,
        oi_ratio_pct=None,
        at_oi_cap=None,
        source="Bybit spot price-limit",
        observed_at_ms=NOW_MS,
        authoritative=True,
    )
    rep_liq = idx.evaluate_route(
        buy_exchange="bybit",
        buy_market_type=MarketType.SPOT,
        buy_raw_symbol="INITUSDT",
        buy_ask=0.1435,
        buy_bid=0.1430,  # headroom = +0.965% (>0.5%, <2.0%)
        sell_exchange="binance",
        sell_market_type=MarketType.FUTURE,
        sell_raw_symbol="INITUSDT",
        sell_bid=0.1520,
        sell_ask=0.1525,
        buy_probe=probe,
        buy_exit_levels=[
            (0.1430, 300.0),    # $42.90 合规
            (0.1410, 10_000.0), # $1,410 在近端 2% 内但 < sellLmt 不合规
        ],
        now=NOW,
    )
    assert rep_liq.spot_exit_blocked is True
    assert rep_liq.buy_exit_leg is not None
    assert rep_liq.buy_exit_leg.reason_code == CODE_SPOT_EXIT_LIQUIDITY_BLOCKED
    assert rep_liq.buy_exit_leg.compliant_depth_usdt == pytest.approx(42.9, rel=1e-3)
    assert rep_liq.buy_exit_leg.blocked_levels_count == 1
    assert len(rep_liq.buy_exit_leg.levels_preview) == 2

    # 3) _apply_funding_override 使用 dataclasses.replace 必须保留 buy_bids_top / sell_asks_top
    ladder = NotionalLadderResult(
        ok=True,
        fetched_at_ms=NOW_MS,
        price_band_pct=0.5,
        buy_depth_usdt=1000.0,
        sell_depth_usdt=1000.0,
        min_depth_usdt=1000.0,
        buy_book_age_ms=50,
        sell_book_age_ms=50,
        max_positive_edge_usdt=500.0,
        tiers=(
            NotionalTierEvaluation(
                notional_usdt=500.0,
                buy_filled_usdt=500.0,
                sell_filled_usdt=500.0,
                fully_filled=True,
                buy_vwap=0.140,
                sell_vwap=0.152,
                executable_open_pct=8.57,
                slippage_loss_pct=0.02,
                cost_pct=0.15,
                funding_edge_pct=0.0,
                net_edge_pct=8.42,
                spread_net_edge_pct=8.42,
            ),
        ),
        buy_bids_top=((0.1395, 33942.0),),
        sell_asks_top=((0.1525, 10000.0),),
    )
    overridden = _apply_funding_override(ladder, 0.25)
    assert overridden.buy_bids_top == ((0.1395, 33942.0),)
    assert overridden.sell_asks_top == ((0.1525, 10000.0),)

    # 4) TradeAvailabilityService：Bybit 现货与合约同 symbol 缓存键隔离 + 现货文案为「买入/卖出」+ 合规买量核算
    pl_urls: list[str] = []

    def _ta_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "instruments-info?category=spot" in url:
            return httpx.Response(200, json={"retCode": 0, "result": {"list": [{"symbol": "INITUSDT", "status": "Trading"}]}})
        if "instruments-info?category=linear" in url:
            return httpx.Response(200, json={"retCode": 0, "result": {"list": [{"symbol": "INITUSDT", "contractType": "LinearPerpetual", "status": "Trading"}]}})
        if "price-limit?category=spot" in url:
            pl_urls.append(url)
            return httpx.Response(200, json={"retCode": 0, "result": {"buyLmt": "0.22", "sellLmt": "0.14162"}})
        if "price-limit?category=linear" in url:
            pl_urls.append(url)
            return httpx.Response(200, json={"retCode": 0, "result": {"buyLmt": "0.20", "sellLmt": "0.13000"}})
        return httpx.Response(404)

    class _MockAdapter:
        name = "bybit"

        async def fetch_order_book(self, symbol: str, market_type: MarketType, raw_symbol: str, limit: int = 20) -> OrderBookSnapshot:
            return OrderBookSnapshot(
                exchange="bybit",
                market_type=market_type,
                symbol=symbol,
                raw_symbol=raw_symbol,
                bids=[OrderBookLevel(price=0.1395, size=33942.0), OrderBookLevel(price=0.1390, size=10000.0)],
                asks=[OrderBookLevel(price=0.1400, size=20000.0)],
                timestamp=NOW,
            )

    store = SnapshotStore()
    store.set_markets([
        _mk_market("bybit", "INITUSDT", market_type=MarketType.SPOT, bid=0.1395, ask=0.1400),
        _mk_market("bybit", "INITUSDT", market_type=MarketType.FUTURE, bid=0.1520, ask=0.1525, mark_price=0.1522),
    ])
    async with httpx.AsyncClient(transport=httpx.MockTransport(_ta_handler)) as client:
        ta_svc = TradeAvailabilityService(
            store=store,
            adapters=[_MockAdapter()],
            hyperliquid_service=AsyncMock(),
            client=client,
        )
        res = await ta_svc.fetch_status("INITUSDT")

    by_mt = {m.market_type: m for m in res.markets}
    spot_m = by_mt[MarketType.SPOT]
    fut_m = by_mt[MarketType.FUTURE]
    assert spot_m.sell_limit_price == pytest.approx(0.14162)
    assert fut_m.sell_limit_price == pytest.approx(0.13000)  # 同所现/合不串缓存！
    assert spot_m.compliant_sell_depth_usdt == pytest.approx(0.0)
    assert spot_m.blocked_bid_levels_count == 2
    assert any(r.startswith("卖出：") for r in spot_m.public_restrictions)
    assert not any(r.startswith("开空：") for r in spot_m.public_restrictions)


# ---------------------------------------------------------------------------
# 4. 模块 B：SemiSignalEngine 并发预热撤旧、TriageDossier 置顶、建卡 5 入口与启卡最后防线
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_semi_reconcile_concurrent_prewarm_and_triage_dossier_spot_exit_hard_flag() -> None:
    """验证 reconcile 并发预热去重 + 现货退路 1 拍硬撤 + TriageDossier 现货退路置顶 hard_flags[0]。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        open_gate = ExchangeOpenGateIndex()
        probe_calls = 0

        async def _counting_probe_route(**kwargs: Any) -> tuple[LivePriceLimitSnapshot | None, LivePriceLimitSnapshot | None]:
            nonlocal probe_calls
            probe_calls += 1
            await asyncio.sleep(0.01)
            return (
                LivePriceLimitSnapshot(
                    buy_limit=0.22,
                    sell_limit=0.14162,
                    oi_ratio_pct=None,
                    at_oi_cap=None,
                    source="Bybit spot price-limit",
                    observed_at_ms=NOW_MS,
                    authoritative=True,
                ),
                None,
            )

        open_gate.probe_route_live = AsyncMock(side_effect=_counting_probe_route)

        cand = SemiAutoSignalCandidate(
            signal_id="sig-init-sf",
            signal_key="semi:spread_reversion:INITUSDT:SF:bybit:spot:main:bybit:future:main",
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="INITUSDT",
            pair_type="SF",
            route={
                "symbol": "INITUSDT",
                "pair_type": "SF",
                "buy_exchange": "bybit",
                "buy_market_type": "spot",
                "buy_raw_symbol": "INITUSDT",
                "sell_exchange": "bybit",
                "sell_market_type": "future",
                "sell_raw_symbol": "INITUSDT",
            },
            metrics={"open_spread_pct": 8.5, "net_edge_pct": 8.0, "max_positive_edge_usdt": 1000.0},
            red_flags=(),
            score=90.0,
            expires_at_ms=NOW_MS + 180_000,
            created_at_ms=NOW_MS,
        )
        await repo.upsert_actionable(cand, now_ms=NOW_MS)

        eng = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(None),
            repo=repo,
            open_gate_index=open_gate,
        )
        mkts = [
            _mk_market("bybit", "INITUSDT", market_type=MarketType.SPOT, bid=0.1395, ask=0.1400),
            _mk_market("bybit", "INITUSDT", market_type=MarketType.FUTURE, bid=0.1520, ask=0.1525, mark_price=0.1522),
        ]
        dismissed = await eng.reconcile_active_signals(
            [_mk_sf_opp()],
            markets=mkts,
            risk_settings=RiskSettings(),
            now=NOW + timedelta(seconds=5),
        )
        assert dismissed == 1  # 现货买一 0.1395 < sellLmt 0.14162 -> 1 拍硬撤！
        assert probe_calls == 1  # 循环前并发预热一次，循环内零重复调用！

        # TriageDossierService：现货退路硬红灯必须置顶 hard_flags[0] 且顶栏 RED_BLOCKED
        store = SnapshotStore()
        store.set_markets(mkts)
        store.set_opportunities([_mk_sf_opp()])
        depth_val = AsyncMock()
        depth_val.evaluate_notional_ladder = AsyncMock(
            return_value=NotionalLadderResult(
                ok=True,
                fetched_at_ms=NOW_MS,
                price_band_pct=0.5,
                buy_depth_usdt=5000.0,
                sell_depth_usdt=5000.0,
                min_depth_usdt=5000.0,
                buy_book_age_ms=80,
                sell_book_age_ms=80,
                max_positive_edge_usdt=1000.0,
                tiers=(),
                top_open_pct=8.57,
                top_buy_ask=0.1400,
                top_sell_bid=0.1520,
                reverse_top_buy_ask=0.1525,
                reverse_top_sell_bid=0.1395,
                buy_bids_top=((0.1395, 33942.0), (0.1390, 20000.0)),
                sell_asks_top=((0.1525, 10000.0),),
            )
        )
        dummy_state = SimpleNamespace(
            snapshot_store=store,
            orderbook_validator=depth_val,
            settings=SimpleNamespace(mobile_max_leverage=10),
            semi_signal_repo=None,
            astro_draft_store=None,
            astro_client=None,
            history_repo=None,
            announcement_repo=None,
            settings_repo=None,
            trading_schedule=None,
            excluded_signal_exchanges=set(),
        )
        triage_svc = TriageDossierService(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(None),
            open_gate_index=open_gate,
        )
        dossier = await triage_svc.build_dossier(
            app_state=dummy_state,
            spec=DossierRouteSpec(
                symbol="INITUSDT",
                pair_type="SF",
                buy_exchange="bybit",
                buy_market_type=MarketType.SPOT,
                sell_exchange="bybit",
                sell_market_type=MarketType.FUTURE,
                buy_raw_symbol="INITUSDT",
                sell_raw_symbol="INITUSDT",
            ),
            now=NOW,
        )
        assert dossier["verdict"]["level"] == "RED_BLOCKED"
        assert dossier["verdict"]["hard_flags"][0]["code"] == CODE_SPOT_EXIT_PRICE_LIMIT_BLOCKED
        assert dossier["open_gate"]["spot_exit_blocked"] is True
        assert dossier["open_gate"]["buy_exit_leg"]["compliant_depth_usdt"] == pytest.approx(0.0)
        assert dossier["open_gate"]["buy_exit_leg"]["blocked_levels_count"] == 2
        assert len(dossier["open_gate"]["buy_exit_leg"]["levels_preview"]) == 2
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_routes_astro_spot_exit_gates_and_web_astro_enable_live_guard(tmp_path: Any) -> None:
    """验证建卡分级门禁（运行卡 422 / 暂停卡预览高亮 / 确认默认 422 或 force_spot_exit_risk_ack=True）与启卡最后防线。"""
    open_gate = ExchangeOpenGateIndex()
    blocked_probe = LivePriceLimitSnapshot(
        buy_limit=0.22,
        sell_limit=0.14162,
        oi_ratio_pct=None,
        at_oi_cap=None,
        source="Bybit spot price-limit",
        observed_at_ms=NOW_MS,
        authoritative=True,
    )
    open_gate.probe_route_live = AsyncMock(return_value=(blocked_probe, None))
    open_gate.probe_leg_live = AsyncMock(return_value=blocked_probe)

    store = SnapshotStore()
    store.set_markets([
        _mk_market("bybit", "INITUSDT", market_type=MarketType.SPOT, bid=0.1395, ask=0.1400),
        _mk_market("bybit", "INITUSDT", market_type=MarketType.FUTURE, bid=0.1520, ask=0.1525, mark_price=0.1522),
    ])
    store.set_opportunities([_mk_sf_opp()])

    astro_client = AsyncMock()
    astro_client.list_pairs = AsyncMock(return_value=[])
    astro_client.list_pairs_cached = AsyncMock(return_value=[])
    astro_client.add_pair = AsyncMock(return_value={"id": "card-init-1"})
    astro_client.update_pair = AsyncMock(return_value={"ok": True})

    attempts_mock = AsyncMock()
    attempts_mock.get = AsyncMock(return_value=None)
    attempts_mock.mark_pending = AsyncMock()
    attempts_mock.mark = AsyncMock()

    pair_locks: dict[str, asyncio.Lock] = {}
    astro_alert_svc = SimpleNamespace(
        attempts=attempts_mock,
        pair_lock=lambda k: pair_locks.setdefault(k, asyncio.Lock()),
        handle_manual_create=AsyncMock(),
    )

    app = FastAPI()
    app.state.settings = SimpleNamespace(
        mobile_max_leverage=10,
        astro_manual_card_create=True,
        astro_dry_run_only=False,
        astro_draft_hmac_secret="",
        dashboard_password="test-password",
        web_astro_card_control_enabled=True,
        web_astro_card_control_dry_run_only=False,
        web_astro_card_control_max_writes_per_min=60,
        web_astro_allow_enable_live=True,
        web_astro_large_cap_usdt=5000.0,
        effective_web_astro_max_leverage=10,
        web_astro_est_mmr_pct=1.0,
        web_astro_write_enabled=True,
        web_astro_allow_delete_card=False,
    )
    app.state.snapshot_store = store
    app.state.exchange_open_gate = open_gate
    app.state.astro_client = astro_client
    app.state.astro_alert_service = astro_alert_svc
    app.state.astro_draft_store = AstroDraftStore(db=None)
    req = SimpleNamespace(app=app)

    # 1) 直接创建运行卡（_create_astro_card_reviewed）：无条件 422
    with pytest.raises(HTTPException) as exc_live:
        await routes_astro._create_astro_card_reviewed(
            req,  # type: ignore[arg-type]
            _mk_sf_opp(),
            None,
            None,
            routes_astro.ManualReview(),
        )
    assert exc_live.value.status_code == 422
    assert "现货平仓退路受限" in str(exc_live.value.detail)

    # 2) 暂停卡预览（preview_paused_draft）：绝不抛 422，warnings 置顶且 spot_exit_blocked=True
    preview_body = routes_astro.AstroDraftPreviewRequest(
        symbol="INITUSDT",
        pair_type="SF",
        pair_name="INIT",
        buy_exchange="bybit",
        sell_exchange="bybit",
        open_spread_pct=5.0,
        close_spread_pct=0.5,
        max_trade_usdt=500.0,
        min_notional=10.0,
        max_notional=100.0,
        leverage=2,
        buy_raw_symbol="INITUSDT",
        sell_raw_symbol="INITUSDT",
    )
    preview_out = await routes_astro.preview_paused_draft(
        req,  # type: ignore[arg-type]
        preview_body,
        source="web_session",
    )
    assert preview_out["spot_exit_blocked"] is True
    assert preview_out["warnings"] and "现货平仓退路受限" in preview_out["warnings"][0]
    draft_id = preview_out["draft_id"]

    # 3) 暂停卡确认提交（execute_confirm_paused_draft）：未勾选 ack -> HTTP 422
    with pytest.raises(HTTPException) as exc_confirm:
        await routes_astro.execute_confirm_paused_draft(
            req,  # type: ignore[arg-type]
            draft_id,
            routes_astro.AstroDraftConfirmRequest(confirm_pair_name="INIT"),
            allowed_sources=frozenset({"web_session"}),
        )
    assert exc_confirm.value.status_code == 422

    # 显式 force_spot_exit_risk_ack=True -> 放行写入暂停卡
    confirmed = await routes_astro.execute_confirm_paused_draft(
        req,  # type: ignore[arg-type]
        draft_id,
        routes_astro.AstroDraftConfirmRequest(confirm_pair_name="INIT", force_spot_exit_risk_ack=True),
        allowed_sources=frozenset({"web_session"}),
    )
    assert confirmed["ok"] is True

    # 4) WebAstroCardService：启用暂停 SF 卡切向实盘开仓（preview 升 L3 强确认 + 锁内跌穿触发 409 RISK_ESCALATED）
    db = await connect_database(str(tmp_path / "web_astro.db"))
    await initialize_schema(db)
    try:
        paused_sf_pair = {
            "id": "card-sf-1",
            "name": "INIT",
            "type": "SF",
            "buyEx": "bybit",
            "sellEx": "bybit",
            "status": False,
            "disableOpen": False,
            "disableClose": False,
            "openPosition": "0.05",
            "closePosition": "0.005",
            "maxTradeUSDT": "500",
            "minNotional": "10",
            "maxNotional": "100",
            "leverage": "2",
            "aExPosition": "0",
            "bExPosition": "0",
        }
        astro_client.list_pairs_cached = AsyncMock(return_value=[paused_sf_pair])
        astro_client.list_pairs = AsyncMock(return_value=[paused_sf_pair])
        app.state.db = db
        web_svc = WebAstroCardService(db, app.state)
        await web_svc.initialize()
        await web_svc.set_runtime_switch(
            True,
            source="test",
            session_hash="sess-1",
            client_ip="127.0.0.1",
            browser_label="pytest",
            confirm=True,
        )

        # 4a) 盘口已跌穿 sellLmt 时预览启用 -> 强制 L3 + SPOT_EXIT_PRICE_LIMIT_BLOCKED + requires_ack + requires_card_name
        prev_blocked = await web_svc.preview(
            "card-sf-1",
            WebAstroCardPreviewRequest(kind="control", toggle=WebAstroCardToggleInput(field="status", value=True)),
            session_hash="sess-1",
        )
        assert prev_blocked.risk_level == "L3"
        assert "SPOT_EXIT_PRICE_LIMIT_BLOCKED" in prev_blocked.risk_flag_codes
        assert prev_blocked.requires_ack is True
        assert prev_blocked.requires_card_name is True

        # 4b) 预览时盘口健康，提交时锁内跌穿 sellLmt -> 强制 409 RISK_ESCALATED 拦截！
        healthy_probe = LivePriceLimitSnapshot(
            buy_limit=0.22,
            sell_limit=0.1000,
            oi_ratio_pct=None,
            at_oi_cap=None,
            source="Bybit spot price-limit",
            observed_at_ms=NOW_MS,
            authoritative=True,
        )
        open_gate.probe_leg_live = AsyncMock(return_value=healthy_probe)
        prev_ok = await web_svc.preview(
            "card-sf-1",
            WebAstroCardPreviewRequest(kind="control", toggle=WebAstroCardToggleInput(field="status", value=True)),
            session_hash="sess-1",
        )
        assert "SPOT_EXIT_PRICE_LIMIT_BLOCKED" not in prev_ok.risk_flag_codes
        assert prev_ok.preview_token is not None

        # 切换为跌穿 sellLmt，锁内复核必须拦截 409 RISK_ESCALATED
        open_gate.probe_leg_live = AsyncMock(return_value=blocked_probe)
        with pytest.raises(WebAstroConflictError) as exc_esc:
            await web_svc.commit(
                "card-sf-1",
                WebAstroCardCommitRequest(
                    kind="control",
                    toggle=WebAstroCardToggleInput(field="status", value=True),
                    preview_token=prev_ok.preview_token,
                    idempotency_key="idem-spot-esc-1",
                    confirm_ack=True,
                    confirm_card_name="INIT",
                ),
                session_hash="sess-1",
                client_ip="127.0.0.1",
                browser_label="test",
            )
        assert exc_esc.value.status_code == 409
        assert exc_esc.value.code == "RISK_ESCALATED"
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 5. 模块 D：持仓现货防卡死监控（免密 Astro / Bybit UTA 扣借币 / 零请求短路 / 单调迟滞与冷却）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_liq_monitor_bybit_uta_okx_balance_extraction_and_classic_exclusion() -> None:
    """验证 P0-5：Bybit 仅 UNIFIED 提取并扣借币（严禁 Classic CONTRACT），OKX 需 eq>0 & cashBal>0 & eqUsd>=50。"""
    uta_wallet = {
        "retCode": 0,
        "result": {
            "list": [
                {
                    "totalMarginBalance": "5000",
                    "totalMaintenanceMargin": "100",
                    "accountMMRate": "0.02",
                    "coin": [
                        {"coin": "USDT", "equity": "4000", "borrowAmount": "0", "usdValue": "4000"},
                        {"coin": "INIT", "equity": "10000", "borrowAmount": "2000", "usdValue": "1000"},  # 净 8000 / $800
                        {"coin": "BORROWED", "equity": "500", "borrowAmount": "500", "usdValue": "500"},  # 净 0 -> 排除
                        {"coin": "DUST", "equity": "10", "borrowAmount": "0", "usdValue": "12"},  # <$50 -> 排除
                    ],
                }
            ]
        },
    }
    snap_uta, _ = parse_bybit_payloads("c1", "bybit-main", uta_wallet, [], account_type_used="UNIFIED")
    assert len(snap_uta.spot_holdings) == 1
    assert snap_uta.spot_holdings[0].coin == "INIT"
    assert snap_uta.spot_holdings[0].net_qty == pytest.approx(8000.0)
    assert snap_uta.spot_holdings[0].usd_value == pytest.approx(800.0)

    snap_classic, _ = parse_bybit_payloads("c1", "bybit-classic", uta_wallet, [], account_type_used="CONTRACT")
    assert snap_classic.spot_holdings == ()

    okx_bal = {
        "code": "0",
        "data": [
            {
                "totalEq": "5000",
                "adjEq": "5000",
                "mmr": "100",
                "mgnRatio": "50",
                "details": [
                    {"ccy": "USDT", "eq": "4000", "cashBal": "4000", "eqUsd": "4000"},
                    {"ccy": "PROMPT", "eq": "2000", "cashBal": "2000", "eqUsd": "600"},
                    {"ccy": "MARGIN_DEBT", "eq": "100", "cashBal": "0", "eqUsd": "300"},  # cashBal=0 -> 排除
                ],
            }
        ],
    }
    snap_okx, _ = parse_okx_payloads("c2", "okx-main", okx_bal, {"code": "0", "data": []})
    assert len(snap_okx.spot_holdings) == 1
    assert snap_okx.spot_holdings[0].coin == "PROMPT"
    assert snap_okx.spot_holdings[0].usd_value == pytest.approx(600.0)


@pytest.mark.asyncio
async def test_liq_monitor_zero_key_astro_spot_short_circuit_hysteresis_and_cooldown() -> None:
    """验证 P0-3/P0-4/P0-5/P2-1/YAGNI-2：零 Key 跑 Astro 现货、OKX INIT-USDT 兜底、零请求短路、1.5%/2.5% 迟滞与 P1 不破冷却。"""
    now_mono = [10_000.0]
    sent_messages: list[dict[str, Any]] = []

    class _FakeNotifier:
        can_send_text = True

        async def send_text_confirmed(self, text: str, **kwargs: Any) -> bool:
            sent_messages.append({"text": text, **kwargs})
            return True

    store = SnapshotStore()
    store.set_markets([
        _mk_market("bybit", "INITUSDT", market_type=MarketType.SPOT, bid=0.1395, ask=0.1400, bid_size=33942.0),
    ])

    astro_pairs = [
        {
            "id": "astro-init-sf",
            "name": "INIT",
            "type": "SF",
            "buyEx": "bybit",
            "sellEx": "bybit",
            "status": True,
            "aExPosition": "6000",
            "bExPosition": "-6000",
            "avgOpenAExPrice": "0.1417",
            "avgOpenBExPrice": "0.1600",
        },
        {
            "id": "astro-okx-sf",
            "name": "PROMPT",
            "type": "SF",
            "buyEx": "okx",
            "sellEx": "binance",
            "status": True,
            "aExPosition": "1000",
            "bExPosition": "-1000",
            "avgOpenAExPrice": "0.50",
        },
    ]
    astro_client = SimpleNamespace(
        config=SimpleNamespace(configured=True),
        _pairs_cache=astro_pairs,
    )

    probed_symbols: list[tuple[str, str]] = []
    current_sell_limit = [0.14162]

    class _FakeOpenGate(ExchangeOpenGateIndex):
        async def probe_leg_live(self, exchange: str, market_type: Any, raw_symbol: str | None, **kwargs: Any) -> LivePriceLimitSnapshot | None:
            probed_symbols.append((exchange, str(raw_symbol)))
            if exchange == "bybit" and raw_symbol == "INITUSDT":
                return LivePriceLimitSnapshot(
                    buy_limit=0.22,
                    sell_limit=current_sell_limit[0],
                    oi_ratio_pct=None,
                    at_oi_cap=None,
                    source="Bybit spot price-limit",
                    observed_at_ms=NOW_MS,
                    authoritative=True,
                )
            return None

    book_fetch_calls = 0

    async def _book_fetcher(ex: str, sym: str, mt: MarketType, raw: str, limit: int = 5) -> OrderBookSnapshot | None:
        nonlocal book_fetch_calls
        book_fetch_calls += 1
        return OrderBookSnapshot(
            exchange=ex,
            market_type=mt,
            symbol=sym,
            raw_symbol=raw,
            bids=[OrderBookLevel(price=0.1420, size=500.0)],  # $71 < $200
            asks=[OrderBookLevel(price=0.1430, size=500.0)],
            timestamp=NOW,
        )

    conn_svc = SimpleNamespace(list_enabled_connections_with_credentials=AsyncMock(return_value=[]))
    monitor = LiquidationRiskMonitorService(
        account_connection_service=conn_svc,
        snapshot_store=store,
        astro_client=astro_client,
        feishu_notifier=_FakeNotifier(),
        open_gate_index=_FakeOpenGate(),
        order_book_fetcher=_book_fetcher,
        clock=lambda: now_mono[0],
        now_fn=lambda: NOW,
    )

    # 1) 零 API Key（enabled_pairs=[]）下依然独立执行 Astro 现货探针；OKX 快照缺失时自动兜底 PROMPT-USDT
    # bid1=0.1395 < sellLmt=0.14162 -> 数学恒等 $0（0 次盘口请求），CRITICAL 1 拍直通 taoli-critical
    await monitor.run_once()
    assert ("okx", "PROMPT-USDT") in probed_symbols
    assert book_fetch_calls == 0
    assert len(sent_messages) == 1
    msg0 = sent_messages[0]
    assert msg0["kind"] == "card_control" and msg0["level"] == "urgent"
    assert "[现货卖出受限]" in msg0["text"]
    assert "切勿先平合约空单" in msg0["text"]
    assert "合规可吃 $0" in msg0["text"]
    # 验证 4 行 KV「盘口」值不截断百分比
    book_line = next(line for line in msg0["text"].splitlines() if line.startswith("盘口："))
    assert "%" in book_line and len(book_line.split("：", 1)[1]) <= 32

    # 校验 build_overview 与 Astro 卡片投影叠加
    ov = monitor.build_overview()
    assert ov.summary.highest_level == "critical"
    assert ov.summary.spot_exit_risk_count == 1
    assert len(ov.spot_exit_risks) == 2
    assert ov.spot_exit_risks[0].raw_symbol == "INITUSDT"
    assert ov.spot_exit_risks[0].risk_level == "critical"

    proj_card = project_web_astro_card(
        astro_pairs[0],
        lambda _leg: [],
        now=NOW,
        liq_risk_monitor=monitor,
    )
    assert proj_card.risk.spot_exit_limit_severity == "critical"
    assert proj_card.risk.spot_exit_limit_brief is not None and "现货卖出受限" in proj_card.risk.spot_exit_limit_brief

    # 2) 回弹至 2.0%（落在 [1.5%, 2.5%) 迟滞缓冲带）连续 4 拍 -> 不告警且绝不消警！
    current_sell_limit[0] = 0.13671  # (0.1395 - 0.13671)/0.1395 = +2.00%
    for _ in range(4):
        now_mono[0] += 20.0
        await monitor.run_once()
    assert len(sent_messages) == 1  # 未发假消警

    # 3) 回弹至 >= 2.5% 连续 3 拍 -> 发消警，但保留 last_sent_mono
    current_sell_limit[0] = 0.1350  # +3.23%
    for _ in range(3):
        now_mono[0] += 20.0
        await monitor.run_once()
    assert len(sent_messages) == 2
    assert "[现货卖出恢复]" in sent_messages[1]["text"]

    # 4) 立即跌回 P1 区 (1.0%) 连续 2 拍：因处于 1800s 冷却内且仅 P1（非 P0 升级），严禁刷屏！
    current_sell_limit[0] = 0.138105  # +1.00%
    for _ in range(2):
        now_mono[0] += 20.0
        await monitor.run_once()
    assert len(sent_messages) == 2  # 被 P1 1800s 冷却严格拦截！

    # 5) 快进 1850s 后再测 P1 -> 正常发出 P1，随后恢复满 3 拍静默清零（不发恢复通知且不重置冷却）
    now_mono[0] += 1850.0
    await monitor.run_once()
    now_mono[0] += 20.0
    await monitor.run_once()
    assert len(sent_messages) == 3
    assert sent_messages[2]["kind"] == "price_watch" and sent_messages[2]["level"] == "normal"

    current_sell_limit[0] = 0.1350  # >= 2.5% 恢复
    for _ in range(3):
        now_mono[0] += 20.0
        await monitor.run_once()
    assert len(sent_messages) == 3  # P1 恢复静默，不发消警

    # 6) P1 恢复后 60s 内再次跌入 P1 -> 严禁穿透 1800s 冷却！但升级到 P0 连续 2 拍立刻突破冷却！
    current_sell_limit[0] = 0.138105  # +1.0% P1
    for _ in range(2):
        now_mono[0] += 20.0
        await monitor.run_once()
    assert len(sent_messages) == 3  # 仍被 P1 冷却拦截

    # 买一变薄且压线 +0.8% -> 触发按需 5 档拉取，合规深度 $71 < $200 升级 P0 -> 2 拍确认并突破冷却！
    store.set_markets([
        _mk_market("bybit", "INITUSDT", market_type=MarketType.SPOT, bid=0.1420, ask=0.1425, bid_size=100.0),
    ])
    current_sell_limit[0] = 0.140864  # +0.8%
    now_mono[0] += 20.0
    await monitor.run_once()
    now_mono[0] += 20.0
    await monitor.run_once()
    assert book_fetch_calls >= 1
    assert len(sent_messages) == 4
    assert sent_messages[3]["kind"] == "card_control" and sent_messages[3]["level"] == "urgent"

    # 7) cache_census 登记核验
    assert "position_liq_monitor._spot_exit_risks" in cache_census.SERVICE_PATHS


@pytest.mark.asyncio
async def test_liq_monitor_paired_spot_balance_filter_ignores_unpaired_spot() -> None:
    """验证 P0-5 严格配对过滤：孤立屯币 BTC 不监控，与 GC/Bybit 空单配对的 INIT 纳入监控且保持 20s 轮询。"""
    monitor = LiquidationRiskMonitorService(
        account_connection_service=None,
        snapshot_store=SnapshotStore(),
        open_gate_index=ExchangeOpenGateIndex(),
        clock=lambda: 1000.0,
    )
    monitor._account_snapshots[("bybit-1", "")] = AccountMarginSnapshot(
        connection_id="bybit-1",
        exchange="bybit",
        account_label="bybit-uta",
        account_mode="UNIFIED",
        equity_usd=10_000.0,
        mmr_usage_pct=5.0,
        status="ok",
        fetched_at=1000.0,
        fetched_mono=1000.0,
        spot_holdings=(
            AccountSpotHolding(coin="BTC", net_qty=0.1, usd_value=9000.0, account_mode="UNIFIED"),
            AccountSpotHolding(coin="INIT", net_qty=5000.0, usd_value=750.0, account_mode="UNIFIED"),
        ),
    )
    monitor._account_snapshots[("gc-1", "")] = AccountMarginSnapshot(
        connection_id="gc-1",
        exchange="gate_crossex",
        account_label="gc-main",
        account_mode="CROSS_EXCHANGE",
        equity_usd=10_000.0,
        mmr_usage_pct=5.0,
        status="ok",
        fetched_at=1000.0,
        fetched_mono=1000.0,
    )
    monitor._position_risks[("gc-1", "")] = [
        VenuePositionRisk(
            connection_id="gc-1",
            exchange="gate_crossex",
            sub_exchange="binance",
            raw_symbol="BINANCE_FUTURE_INIT_USDT",
            canonical_base="INIT",
            multiplier=1.0,
            dex=None,
            side="short",
            margin_mode="cross",
            qty=5000.0,
            notional_usd=750.0,
        )
    ]

    targets = monitor._collect_spot_exit_targets(1000.0)
    bases = {t["canonical_base"] for t in targets}
    assert bases == {"INIT"}
    assert "BTC" not in bases
    assert "GC(BN)空单" in targets[0]["related_label"]


@pytest.mark.asyncio
async def test_redteam_findings_regression(tmp_path: Any) -> None:
    """回归锁死红队盲审检出的全部 1 P0 + 3 P1 + 1 P2 缺陷。"""
    # 1) [P2] _rule_key 对 OKX 现货统一规范化：INITUSDT 可命中按 INIT-USDT 落库的停牌规则
    idx = ExchangeOpenGateIndex()
    okx_susp = parse_okx_open_rule(
        {"instId": "INIT-USDT", "state": "suspend"},
        market_type=MarketType.SPOT,
        now_ms=NOW_MS,
    )
    assert okx_susp is not None
    idx.upsert_rules([okx_susp])
    assert idx.get_rule("okx", MarketType.SPOT, "INITUSDT") is not None
    assert idx.get_rule("okx", MarketType.SPOT, "INIT-USDT") is not None

    # 2) [P0] Bybit 动态限价风险区探针超时降级：严禁误判 SEVERITY_SAFE 假绿灯或推进 3 拍发假消警
    bybit_xy = parse_bybit_open_rule(
        {
            "symbol": "INITUSDT",
            "status": "Trading",
            "riskParameters": {"priceLimitRatioX": "0.1", "priceLimitRatioY": "0.2"},
        },
        market_type=MarketType.SPOT,
        now_ms=NOW_MS,
    )
    assert bybit_xy is not None

    probe_mode = ["critical"]

    class _DegradingOpenGate(ExchangeOpenGateIndex):
        async def probe_leg_live(self, exchange: str, market_type: Any, raw_symbol: str | None, **kwargs: Any) -> LivePriceLimitSnapshot | None:
            if probe_mode[0] == "critical":
                return LivePriceLimitSnapshot(
                    buy_limit=1.20,
                    sell_limit=0.90,
                    oi_ratio_pct=None,
                    at_oi_cap=None,
                    source="Bybit spot price-limit",
                    observed_at_ms=NOW_MS,
                    authoritative=True,
                )
            return None  # 模拟探针超时降级

    deg_gate = _DegradingOpenGate()
    deg_gate.upsert_rules([bybit_xy])
    store_p0 = SnapshotStore()
    store_p0.set_markets([
        _mk_market("bybit", "INITUSDT", market_type=MarketType.SPOT, bid=0.85, ask=0.852, index_price=1.0, bid_size=5000.0),
    ])
    sent_p0: list[dict[str, Any]] = []

    class _P0Notifier:
        can_send_text = True

        async def send_text_confirmed(self, text: str, **kwargs: Any) -> bool:
            sent_p0.append({"text": text, **kwargs})
            return True

    astro_p0 = SimpleNamespace(
        config=SimpleNamespace(configured=True),
        _pairs_cache=[
            {
                "id": "card-p0",
                "name": "INIT",
                "type": "SF",
                "buyEx": "bybit",
                "sellEx": "bybit",
                "status": True,
                "aExPosition": "5000",
                "bExPosition": "-5000",
                "avgOpenAExPrice": "0.85",
            }
        ],
    )
    mono_p0 = [10_000.0]
    mon_p0 = LiquidationRiskMonitorService(
        account_connection_service=SimpleNamespace(list_enabled_connections_with_credentials=AsyncMock(return_value=[])),
        snapshot_store=store_p0,
        astro_client=astro_p0,
        feishu_notifier=_P0Notifier(),
        open_gate_index=deg_gate,
        clock=lambda: mono_p0[0],
        now_fn=lambda: NOW,
    )
    await mon_p0.run_once()
    assert len(sent_p0) == 1 and "[现货卖出受限]" in sent_p0[0]["text"]

    # 切探针超时降级连跑 4 拍：bid=0.85 在 [0.80, 0.90] 动态风险区（外层地板估算 headroom=+5.88%）
    # 必须至少维持 SEVERITY_P1，绝不误发「✅ 现货卖出恢复」假消警！
    probe_mode[0] = "degraded"
    for _ in range(4):
        mono_p0[0] += 25.0
        await mon_p0.run_once()
    snap_after = next(iter(mon_p0._spot_exit_risks.values()))
    assert snap_after.severity_int >= SEVERITY_P1
    assert not any("恢复" in m["text"] for m in sent_p0)

    # 3) [P1] get_all_markets() + OKX 无连字符 raw_symbol 匹配 + dry_run/to_public_dict 保留 spot_exit_blocked
    okx_blocked_probe = LivePriceLimitSnapshot(
        buy_limit=0.22,
        sell_limit=0.142,
        oi_ratio_pct=None,
        at_oi_cap=None,
        source="OKX spot price-limit",
        observed_at_ms=NOW_MS,
        authoritative=True,
    )
    gate_p1 = ExchangeOpenGateIndex()
    gate_p1.probe_route_live = AsyncMock(return_value=(okx_blocked_probe, None))
    gate_p1.probe_leg_live = AsyncMock(return_value=okx_blocked_probe)

    # 仅塞入 all_markets（filtered markets 为空，模拟全局黑名单 excluded_symbols 屏蔽场景）
    store_p1 = SnapshotStore()
    store_p1.set_all_markets([
        _mk_market("okx", "INITUSDT", market_type=MarketType.SPOT, raw_symbol="INIT-USDT", bid=0.1395, ask=0.1400),
        _mk_market("okx", "INITUSDT", market_type=MarketType.FUTURE, raw_symbol="INIT-USDT-SWAP", bid=0.1520, ask=0.1525, mark_price=0.1522),
    ])
    store_p1.set_markets([])

    astro_p1 = AsyncMock()
    astro_p1.list_pairs = AsyncMock(return_value=[])
    astro_p1.list_pairs_cached = AsyncMock(return_value=[])
    astro_p1.add_pair = AsyncMock(return_value={"id": "card-okx-1"})
    attempts_p1 = AsyncMock()
    attempts_p1.get = AsyncMock(return_value=None)
    attempts_p1.mark_pending = AsyncMock()
    attempts_p1.mark = AsyncMock()
    locks_p1: dict[str, asyncio.Lock] = {}
    app_p1 = FastAPI()
    app_p1.state.settings = SimpleNamespace(
        mobile_max_leverage=10,
        astro_manual_card_create=True,
        astro_dry_run_only=False,
        astro_draft_hmac_secret="",
        dashboard_password="test-password",
        web_astro_card_control_enabled=True,
        web_astro_card_control_dry_run_only=False,
        web_astro_card_control_max_writes_per_min=60,
        web_astro_allow_enable_live=True,
        web_astro_large_cap_usdt=5000.0,
        effective_web_astro_max_leverage=10,
        web_astro_est_mmr_pct=1.0,
        web_astro_write_enabled=True,
        web_astro_allow_delete_card=False,
    )
    app_p1.state.snapshot_store = store_p1
    app_p1.state.exchange_open_gate = gate_p1
    app_p1.state.astro_client = astro_p1
    app_p1.state.astro_alert_service = SimpleNamespace(
        attempts=attempts_p1,
        pair_lock=lambda k: locks_p1.setdefault(k, asyncio.Lock()),
        handle_manual_create=AsyncMock(),
    )
    app_p1.state.astro_draft_store = AstroDraftStore(db=None)
    req_p1 = SimpleNamespace(app=app_p1)

    prev_okx = await routes_astro.preview_paused_draft(
        req_p1,  # type: ignore[arg-type]
        routes_astro.AstroDraftPreviewRequest(
            symbol="INITUSDT",
            pair_type="SF",
            pair_name="INIT",
            buy_exchange="okx",
            sell_exchange="okx",
            open_spread_pct=5.0,
            close_spread_pct=0.5,
            max_trade_usdt=500.0,
            min_notional=10.0,
            max_notional=100.0,
            leverage=2,
            buy_raw_symbol="INITUSDT",  # 故意传无连字符，验证先规范化再匹配 INIT-USDT
            sell_raw_symbol="INIT-USDT-SWAP",
        ),
        source="web_session",
    )
    assert prev_okx["spot_exit_blocked"] is True
    # to_public_dict() 持久化保留 spot_exit_blocked（GET /drafts 恢复不丢）
    rec_p1 = await app_p1.state.astro_draft_store.get_async(prev_okx["draft_id"])
    assert rec_p1 is not None
    assert rec_p1.to_public_dict()["spot_exit_blocked"] is True

    # dry_run=True 必须保留实时复检后的 spot_exit_blocked，不洗掉前端勾选框
    dry_out = await routes_astro.execute_confirm_paused_draft(
        req_p1,  # type: ignore[arg-type]
        prev_okx["draft_id"],
        routes_astro.AstroDraftConfirmRequest(confirm_pair_name="INIT", dry_run=True),
        allowed_sources=frozenset({"web_session"}),
    )
    assert dry_out["ok"] is True
    assert dry_out["draft"]["spot_exit_blocked"] is True

    # 启卡最后防线：在仅 all_markets 有快照且缺参考价时均严禁假绿灯
    db_p1 = await connect_database(str(tmp_path / "web_p1.db"))
    await initialize_schema(db_p1)
    try:
        paused_okx_sf = {
            "id": "card-okx-sf",
            "name": "INIT",
            "type": "SF",
            "buyEx": "okx",
            "sellEx": "okx",
            "status": False,
            "disableOpen": False,
            "disableClose": False,
            "openPosition": "0.05",
            "closePosition": "0.005",
            "maxTradeUSDT": "500",
            "minNotional": "10",
            "maxNotional": "100",
            "leverage": "2",
            "aExPosition": "0",
            "bExPosition": "0",
        }
        astro_p1.list_pairs_cached = AsyncMock(return_value=[paused_okx_sf])
        astro_p1.list_pairs = AsyncMock(return_value=[paused_okx_sf])
        web_p1 = WebAstroCardService(db_p1, app_p1.state)
        await web_p1.initialize()
        prev_l3 = await web_p1.preview(
            "card-okx-sf",
            WebAstroCardPreviewRequest(kind="control", toggle=WebAstroCardToggleInput(field="status", value=True)),
            session_hash="sess-p1",
        )
        assert prev_l3.risk_level == "L3"
        assert "SPOT_EXIT_PRICE_LIMIT_BLOCKED" in prev_l3.risk_flag_codes

        # 彻底清空快照但权威探针有 sellLmt -> 缺参考价也严禁假绿灯，必须升级 L3
        store_p1.set_all_markets([])
        prev_no_mkt = await web_p1.preview(
            "card-okx-sf",
            WebAstroCardPreviewRequest(kind="control", toggle=WebAstroCardToggleInput(field="status", value=True)),
            session_hash="sess-p1",
        )
        assert prev_no_mkt.risk_level == "L3"
        assert "SPOT_EXIT_PRICE_LIMIT_BLOCKED" in prev_no_mkt.risk_flag_codes
    finally:
        await db_p1.close()

    # 4) [P1] TriageDossier PRICED_IN_FUNDING_TRAP 控制流互斥不穿透生成 FUNDING_MISMATCH 软警告
    store_trap = SnapshotStore()
    store_trap.set_markets([
        MarketSnapshot(
            exchange="binance",
            symbol="TRAPUSDT",
            base="TRAP",
            quote="USDT",
            raw_symbol="TRAPUSDT",
            market_type=MarketType.FUTURE,
            bid=1.00,
            ask=1.001,
            mark_price=1.00,
            index_price=1.00,
            funding_rate_pct=0.50,
            funding_interval_hours=1,
            funding_next_time=NOW + timedelta(minutes=20),
            volume_24h_usdt=10_000_000.0,
            timestamp=NOW,
        ),
        MarketSnapshot(
            exchange="bybit",
            symbol="TRAPUSDT",
            base="TRAP",
            quote="USDT",
            raw_symbol="TRAPUSDT",
            market_type=MarketType.FUTURE,
            bid=1.04,
            ask=1.041,
            mark_price=1.04,
            index_price=1.00,
            funding_rate_pct=-0.50,
            funding_interval_hours=1,
            funding_next_time=NOW + timedelta(minutes=20),
            volume_24h_usdt=10_000_000.0,
            timestamp=NOW,
        ),
    ])
    dummy_trap_state = SimpleNamespace(
        snapshot_store=store_trap,
        orderbook_validator=None,
        settings=SimpleNamespace(mobile_max_leverage=10),
        semi_signal_repo=None,
        astro_draft_store=None,
        astro_client=None,
        history_repo=None,
        announcement_repo=None,
        settings_repo=None,
        trading_schedule=None,
        excluded_signal_exchanges=set(),
    )
    trap_open_gate = ExchangeOpenGateIndex()
    trap_open_gate.probe_route_live = AsyncMock(return_value=(None, None))
    trap_dossier = await TriageDossierService(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(None),
        open_gate_index=trap_open_gate,
    ).build_dossier(
        app_state=dummy_trap_state,
        spec=DossierRouteSpec(
            symbol="TRAPUSDT",
            pair_type="FF",
            buy_exchange="binance",
            buy_market_type=MarketType.FUTURE,
            sell_exchange="bybit",
            sell_market_type=MarketType.FUTURE,
            buy_raw_symbol="TRAPUSDT",
            sell_raw_symbol="TRAPUSDT",
        ),
        now=NOW,
    )
    assert trap_dossier["regime_analysis"]["code"] == "PRICED_IN_FUNDING_TRAP"
    warn_codes = {w.get("code") for w in trap_dossier["verdict"]["soft_warnings"]}
    assert "FUNDING_MISMATCH" not in warn_codes
    assert "FUNDING_RESET" not in warn_codes
