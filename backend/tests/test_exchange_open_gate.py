"""全所方向性开仓门禁与限价保护带（8 所 9 路，不含 HTX）综合回归测试。

覆盖蓝图 §6 全部硬性验收项：
1. 8 家交易所纯函数解析器与实盘边界用例（Bybit NOTUSDT 30209 Index*(1-y)、Binance -4518、OKX enabled=false、
   Bitget limit_open / limitOpenTime / -1、Gate enable_circuit_breaker 不误杀 / in_delisting 保留减仓、
   Hyperliquid isDelisted + HIP-3 OI cap、Lighter 基币 OI 占比与 2^56 哨兵、Aster PERCENT_PRICE）；
2. 适配器批量采集与异常静默降级（Bybit LinearFutures 过滤、OKX mark-price + open-interest、Binance 非 TRADING 规则保留）；
3. 价格空间一致性（symbol_alias_price_multiplier = 10x，归一化空间 vs 原始报价空间均无双乘/漏除）；
4. 规则 600s 单向超龄守卫、5s LRU 探针缓存与权威限价覆盖；
5. TradeAvailabilityService 保留 reduce_only 平仓 + TradeAvailabilityMonitor 恢复迟滞与 600s 冷却防刷屏；
6. SemiSignalEngine 预筛拦推、Top-K 权威限价二次核验、PingDeck other_flags[:3] 优先级、
   1 拍离散硬撤旧 vs 2 拍限价防抖撤旧、健康备选绕过 repush_cooldown 接棒与 SF 现货腿豁免；
7. TriageDossierService 并发探针合并、depth20 顶档二次核算、反手撞墙禁用与探针超时优雅降级。
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from app.db.database import connect_database
from app.db.schema import initialize_schema
from app.exchanges.aster import AsterAdapter
from app.exchanges.binance import BinanceAdapter
from app.exchanges.bybit import BybitAdapter
from app.exchanges.hyperliquid import HyperliquidAdapter
from app.exchanges.okx import OKXAdapter
from app.models.funding_arbitrage import FundingArbitrageCandidate
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.orderbook import OrderBookLevel, OrderBookSnapshot
from app.models.settings import AstroCardSettings, RiskSettings
from app.models.trade_availability import (
    MarketTradeAvailability,
    TradeActionStatus,
    TradeAvailabilityResult,
    TradeAvailabilityState,
    TradeAvailabilityWatch,
)
from app.services.event_intel_context import EventIntelContextReader
from app.services.exchange_open_gate import (
    CODE_DELISTING_OPEN_CUTOFF,
    CODE_DELISTING_UPCOMING,
    CODE_DIRECTIONAL_REDUCE_ONLY,
    CODE_FORCE_REDUCE_ONLY,
    CODE_OI_CAP_BLOCKED,
    CODE_OI_CAP_TIGHT,
    CODE_PRICE_LIMIT_BLOCKED,
    CODE_PRICE_LIMIT_TIGHT,
    CODE_PUBLIC_AVAILABLE,
    CODE_PUBLIC_RESTRICTED,
    CODE_VOLATILE_DYNAMIC_RISK,
    ContractOpenRule,
    ExchangeOpenGateIndex,
    LivePriceLimitSnapshot,
    _parse_valid_future_epoch_ms,
    compute_bybit_formula_limits,
    compute_price_headroom_pct,
    evaluate_rule_open_gate,
    parse_aster_open_rule,
    parse_binance_open_rule,
    parse_bitget_open_rule,
    parse_bybit_open_rule,
    parse_gate_open_rule,
    parse_hyperliquid_open_rule,
    parse_lighter_open_rule,
    parse_okx_open_rule,
)
from app.services.orderbook_validator import NotionalLadderResult, NotionalTierEvaluation
from app.services.semi_signal_engine import (
    RollingSpreadBaseline,
    SemiAutoSignalCandidate,
    SemiSignalEngine,
    SemiSignalRepository,
    SemiSignalThresholds,
    render_semi_signal_pingdeck_payload,
)
from app.services.snapshot_store import SnapshotStore
from app.services.trade_availability import (
    TradeAvailabilityMonitor,
    TradeAvailabilityService,
    TradeAvailabilityWatchRepository,
)
from app.services.triage_dossier import DossierRouteSpec, TriageDossierService


NOW = datetime(2026, 12, 17, 4, 0, 0, tzinfo=UTC)
NOW_MS = int(NOW.timestamp() * 1000)


def _mk_market(
    exchange: str,
    symbol: str = "NOTUSDT",
    *,
    market_type: MarketType = MarketType.FUTURE,
    raw_symbol: str | None = None,
    bid: float = 0.000400,
    ask: float = 0.000402,
    mark_price: float | None = 0.000401,
    index_price: float | None = 0.0004353,
    volume_24h_usdt: float = 2_000_000.0,
    funding_rate_pct: float | None = -0.5,
    funding_interval_hours: int | None = 4,
    price_multiplier: float = 1.0,
    dex: str | None = None,
    now: datetime = NOW,
) -> MarketSnapshot:
    base = symbol[:-4] if symbol.endswith("USDT") else symbol
    return MarketSnapshot(
        symbol=symbol,
        base=base,
        exchange=exchange,
        market_type=market_type,
        bid=bid,
        ask=ask,
        mark_price=mark_price if market_type == MarketType.FUTURE else None,
        index_price=index_price if market_type == MarketType.FUTURE else None,
        volume_24h_usdt=volume_24h_usdt,
        funding_rate_pct=funding_rate_pct if market_type == MarketType.FUTURE else None,
        funding_next_rate_pct=funding_rate_pct if market_type == MarketType.FUTURE else None,
        funding_interval_hours=funding_interval_hours if market_type == MarketType.FUTURE else None,
        funding_next_time=(now + timedelta(hours=2)) if market_type == MarketType.FUTURE else None,
        timestamp=now,
        raw_symbol=raw_symbol or symbol,
        symbol_alias_price_multiplier=price_multiplier,
        dex=dex,
    )


def _mk_opp(
    *,
    symbol: str = "NOTUSDT",
    buy_ex: str = "binance",
    sell_ex: str = "bybit",
    opp_type: OpportunityType = OpportunityType.FF,
    buy_mt: MarketType = MarketType.FUTURE,
    sell_mt: MarketType = MarketType.FUTURE,
    buy_ask: float = 0.000402,
    sell_bid: float = 0.000412,
    open_pct: float = 2.48,
    close_pct: float = 0.2,
    fee_adj_pct: float = 2.3,
    buy_raw: str | None = None,
    sell_raw: str | None = None,
    now: datetime = NOW,
) -> Opportunity:
    return Opportunity(
        id=f"{opp_type.value}:{symbol}:{buy_ex}:{sell_ex}",
        type=opp_type,
        symbol=symbol,
        buy_exchange=buy_ex,
        buy_market_type=buy_mt,
        buy_raw_symbol=buy_raw or symbol,
        sell_exchange=sell_ex,
        sell_market_type=sell_mt,
        sell_raw_symbol=sell_raw or symbol,
        open_spread_pct=open_pct,
        close_spread_pct=close_pct,
        fee_adjusted_open_pct=fee_adj_pct,
        spread_width_pct=0.2,
        buy_bid=buy_ask * 0.999,
        buy_ask=buy_ask,
        sell_bid=sell_bid,
        sell_ask=sell_bid * 1.001,
        buy_volume_24h_usdt=5_000_000.0,
        sell_volume_24h_usdt=5_000_000.0,
        funding_rate_buy_pct=-0.01,
        funding_rate_sell_pct=0.01,
        net_funding_pct=0.02,
        risk_labels=[],
        last_seen_at=now,
        fake_reasons=[],
    )


# ---------------------------------------------------------------------------
# 1. 纯函数解析器与 8 所边界用例
# ---------------------------------------------------------------------------


def test_bybit_notusdt_30209_index_outer_floor_and_delivery_windows() -> None:
    """复现实盘 NOTUSDT 30209：外层地板严格锚定 Index*(1-y)，绝不用 Mark*(1-y)。"""
    index_px = 0.0004353
    mark_px = index_px * (1.0 - 0.065)  # -6.5% 负溢价
    buy_lmt, sell_lmt = compute_bybit_formula_limits(
        mark_price=mark_px,
        index_price=index_px,
        x=0.05,
        y=0.10,
    )
    assert sell_lmt == pytest.approx(index_px * 0.90, rel=1e-9)  # 0.00039177，匹配实盘 0.0003918
    assert sell_lmt > mark_px * 0.90
    assert buy_lmt == pytest.approx(index_px, rel=1e-9)

    rule = parse_bybit_open_rule(
        {
            "symbol": "NOTUSDT",
            "contractType": "LinearPerpetual",
            "status": "Trading",
            "deliveryTime": "0",
            "riskParameters": {"priceLimitRatioX": "0.05", "priceLimitRatioY": "0.1"},
        },
        market_type=MarketType.FUTURE,
        now_ms=NOW_MS,
    )
    assert rule is not None and rule.delist_cutoff_ms is None

    # 近似公式默认 approx_block_headroom_pct=0.0：已跌穿 sellLmt 时直接硬拦
    v_breach = evaluate_rule_open_gate(
        exchange="bybit",
        market_type=MarketType.FUTURE,
        raw_symbol="NOTUSDT",
        side="sell",
        rule=rule,
        reference_price=0.0003910,
        mark_price=mark_px,
        index_price=index_px,
        now_ms=NOW_MS,
    )
    assert v_breach.state == "blocked"
    assert v_breach.reason_code == CODE_PRICE_LIMIT_BLOCKED
    assert v_breach.headroom_pct is not None and v_breach.headroom_pct < 0

    # 权威实时探针（/v5/market/price-limit）生效：<= 0.5% 硬拦，< 2.0% 贴墙预警
    probe = LivePriceLimitSnapshot(
        buy_limit=0.0004353,
        sell_limit=0.0003918,
        oi_ratio_pct=None,
        at_oi_cap=None,
        source="Bybit price-limit",
        observed_at_ms=NOW_MS,
        authoritative=True,
    )
    v_auth_block = evaluate_rule_open_gate(
        exchange="bybit",
        market_type=MarketType.FUTURE,
        raw_symbol="NOTUSDT",
        side="sell",
        rule=rule,
        reference_price=0.0003930,  # 余量 +0.305% <= 0.5%
        live_probe=probe,
        now_ms=NOW_MS,
    )
    assert v_auth_block.state == "blocked"
    assert v_auth_block.authoritative is True
    assert v_auth_block.limit_price == pytest.approx(0.0003918)

    v_auth_tight = evaluate_rule_open_gate(
        exchange="bybit",
        market_type=MarketType.FUTURE,
        raw_symbol="NOTUSDT",
        side="sell",
        rule=rule,
        reference_price=0.0003965,  # 余量 +1.185% < 2.0%
        live_probe=probe,
        now_ms=NOW_MS,
    )
    assert v_auth_tight.state == "tight"
    assert v_auth_tight.reason_code == CODE_PRICE_LIMIT_TIGHT

    # LinearFutures 应返回 None；60m 内 deliveryTime 阻开，12h 内预警
    assert parse_bybit_open_rule(
        {"symbol": "BTC-28MAR26", "contractType": "LinearFutures", "status": "Trading"},
        market_type=MarketType.FUTURE,
        now_ms=NOW_MS,
    ) is None

    rule_delist_30m = parse_bybit_open_rule(
        {
            "symbol": "OLDUSDT",
            "contractType": "LinearPerpetual",
            "status": "Trading",
            "deliveryTime": str(NOW_MS + 30 * 60 * 1000),
        },
        market_type=MarketType.FUTURE,
        now_ms=NOW_MS,
    )
    assert rule_delist_30m is not None
    v_delist = evaluate_rule_open_gate(
        exchange="bybit",
        market_type=MarketType.FUTURE,
        raw_symbol="OLDUSDT",
        side="buy",
        rule=rule_delist_30m,
        reference_price=1.0,
        now_ms=NOW_MS,
    )
    assert v_delist.state == "blocked" and v_delist.reason_code == CODE_DELISTING_OPEN_CUTOFF


def test_binance_position_risk_control_percent_price_and_sentinel() -> None:
    """Binance -4518 单边风控仅阻对应开仓方向；忽略 marketTakeBound 与 4133404800000 占位。"""
    row = {
        "symbol": "NOTUSDT",
        "status": "TRADING",
        "deliveryDate": 4133404800000,
        "filters": [
            {"filterType": "POSITION_RISK_CONTROL", "positionControlSide": "LONG"},
            {
                "filterType": "PERCENT_PRICE",
                "multiplierUp": "1.05",
                "multiplierDown": "0.95",
                "marketTakeBound": "0.02",
            },
        ],
    }
    rule = parse_binance_open_rule(row, market_type=MarketType.FUTURE, now_ms=NOW_MS)
    assert rule.delist_cutoff_ms is None
    assert rule.buy_open_blocked is True
    assert rule.sell_open_blocked is False
    assert rule.buy_mult == pytest.approx(1.05)
    assert rule.sell_mult == pytest.approx(0.95)

    # 开多被阻，开空放行（且不受 marketTakeBound=2% 误伤，mark=100 下 sell=97.5 余量 2.56% 正常）
    v_buy = evaluate_rule_open_gate(
        exchange="binance",
        market_type=MarketType.FUTURE,
        raw_symbol="NOTUSDT",
        side="buy",
        rule=rule,
        reference_price=100.0,
        mark_price=100.0,
        now_ms=NOW_MS,
    )
    assert v_buy.state == "blocked"
    assert v_buy.reason_code == CODE_DIRECTIONAL_REDUCE_ONLY
    assert v_buy.is_reduce_only_only is True

    v_sell = evaluate_rule_open_gate(
        exchange="binance",
        market_type=MarketType.FUTURE,
        raw_symbol="NOTUSDT",
        side="sell",
        rule=rule,
        reference_price=97.5,
        mark_price=100.0,
        now_ms=NOW_MS,
    )
    assert v_sell.state == "available"

    # BOTH 双向禁开
    row_both = {
        "symbol": "LYNUSDT",
        "status": "TRADING",
        "filters": [{"filterType": "POSITION_RISK_CONTROL", "positionControlSide": "BOTH"}],
    }
    rule_both = parse_binance_open_rule(row_both, market_type=MarketType.FUTURE, now_ms=NOW_MS)
    assert rule_both.force_reduce_only is True
    assert evaluate_rule_open_gate(
        exchange="binance",
        market_type=MarketType.FUTURE,
        raw_symbol="LYNUSDT",
        side="sell",
        rule=rule_both,
        reference_price=1.0,
        now_ms=NOW_MS,
    ).reason_code == CODE_FORCE_REDUCE_ONLY


@pytest.mark.asyncio
async def test_okx_enabled_false_zero_safety_oi_cap_and_adapter_mark_price() -> None:
    """OKX enabled=false 零值绝不误杀；OI 占比 >=85% 预警 / >=98% 硬拦；适配器补齐 mark_price。"""
    rule_tight = parse_okx_open_rule(
        {"instId": "BTC-USDT-SWAP", "state": "live", "maxPlatOILmt": "1000000", "expTime": ""},
        market_type=MarketType.FUTURE,
        now_ms=NOW_MS,
        oi_usd=900_000.0,
    )
    assert rule_tight.oi_ratio_pct == pytest.approx(90.0)
    v_tight = evaluate_rule_open_gate(
        exchange="okx",
        market_type=MarketType.FUTURE,
        raw_symbol="BTC-USDT-SWAP",
        side="buy",
        rule=rule_tight,
        reference_price=100.0,
        now_ms=NOW_MS,
    )
    assert v_tight.state == "tight" and v_tight.reason_code == CODE_OI_CAP_TIGHT

    rule_cap = parse_okx_open_rule(
        {"instId": "BTC-USDT-SWAP", "state": "live", "maxPlatOILmt": "1000000"},
        market_type=MarketType.FUTURE,
        now_ms=NOW_MS,
        oi_usd=990_000.0,
    )
    v_cap = evaluate_rule_open_gate(
        exchange="okx",
        market_type=MarketType.FUTURE,
        raw_symbol="BTC-USDT-SWAP",
        side="sell",
        rule=rule_cap,
        reference_price=100.0,
        now_ms=NOW_MS,
    )
    assert v_cap.state == "blocked" and v_cap.reason_code == CODE_OI_CAP_BLOCKED

    # 探针 enabled="false" 时 buyLmt="0" / sellLmt="" 返回 None，不触发误拦截
    def _okx_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "price-limit" in url:
            return httpx.Response(200, json={"code": "0", "data": [{"instId": "ETH-USDT-SWAP", "enabled": "false", "buyLmt": "0", "sellLmt": ""}]})
        if "open-interest" in url:
            return httpx.Response(200, json={"code": "0", "data": [{"instId": "ETH-USDT-SWAP", "oiUsd": "100000"}]})
        if "mark-price" in url:
            return httpx.Response(200, json={"code": "0", "data": [{"instId": "ETH-USDT-SWAP", "markPx": "2501.5"}]})
        if "market/tickers" in url:
            return httpx.Response(200, json={"code": "0", "data": [{"instId": "ETH-USDT-SWAP", "bidPx": "2500", "askPx": "2501", "volCcy24h": "10000"}]})
        if "public/instruments" in url:
            return httpx.Response(200, json={"code": "0", "data": [{"instId": "ETH-USDT-SWAP", "state": "live", "ctVal": "0.1", "ctMult": "1", "maxPlatOILmt": "1000000"}]})
        return httpx.Response(200, json={"code": "0", "data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_okx_handler)) as client:
        idx = ExchangeOpenGateIndex(http_client=client)
        probe = await idx.probe_leg_live("okx", MarketType.FUTURE, "ETH-USDT-SWAP", now=NOW)
        assert probe is None  # enabled=false 且无 rule.max_platform_oi_usd 时安全返回 None

        adapter = OKXAdapter(client=client)
        snaps = await adapter.fetch_future_tickers()
        assert len(snaps) == 1
        assert snaps[0].mark_price == pytest.approx(2501.5)
        rule = adapter._open_rules.get(("future", "ETH-USDT-SWAP"))
        assert rule is not None and rule.oi_ratio_pct == pytest.approx(10.0)


def test_bitget_gate_hyperliquid_lighter_aster_parsers() -> None:
    """集中覆盖 Bitget / Gate / Hyperliquid / Lighter / Aster 全部关键规则边界。"""
    # 1) Bitget: limit_open 保留减仓、-1 哨兵忽略、limitOpenTime 精确停开、buy/sellLimitPriceRatio
    bg_limit = parse_bitget_open_rule(
        {
            "symbol": "FOOUSDT",
            "symbolStatus": "limit_open",
            "limitOpenTime": "-1",
            "offTime": "-1",
            "buyLimitPriceRatio": "0.05",
            "sellLimitPriceRatio": "0.05",
        },
        market_type=MarketType.FUTURE,
        now_ms=NOW_MS,
    )
    assert bg_limit.force_reduce_only is True
    assert bg_limit.open_cutoff_ms is None
    assert bg_limit.buy_mult == pytest.approx(1.05) and bg_limit.sell_mult == pytest.approx(0.95)

    bg_cutoff_passed = parse_bitget_open_rule(
        {"symbol": "BARUSDT", "symbolStatus": "normal", "limitOpenTime": str(NOW_MS - 1000)},
        market_type=MarketType.FUTURE,
        now_ms=NOW_MS,
    )
    assert evaluate_rule_open_gate(
        exchange="bitget",
        market_type=MarketType.FUTURE,
        raw_symbol="BARUSDT",
        side="buy",
        rule=bg_cutoff_passed,
        reference_price=1.0,
        now_ms=NOW_MS,
    ).reason_code == CODE_DELISTING_OPEN_CUTOFF

    # 2) Gate: enable_circuit_breaker=True 绝不误拦；in_delisting=True 为 force_reduce_only
    gate_normal = parse_gate_open_rule(
        {
            "name": "BTC_USDT",
            "status": "trading",
            "enable_circuit_breaker": True,
            "in_delisting": False,
            "order_price_deviate": "0.05",
        },
        market_type=MarketType.FUTURE,
        now_ms=NOW_MS,
    )
    assert gate_normal.force_reduce_only is False and gate_normal.trading is True
    v_gate_ok = evaluate_rule_open_gate(
        exchange="gate",
        market_type=MarketType.FUTURE,
        raw_symbol="BTC_USDT",
        side="buy",
        rule=gate_normal,
        reference_price=100.0,
        mark_price=100.0,
        now_ms=NOW_MS,
    )
    assert v_gate_ok.state == "available"

    gate_delisting = parse_gate_open_rule(
        {"name": "OLD_USDT", "status": "trading", "in_delisting": True},
        market_type=MarketType.FUTURE,
        now_ms=NOW_MS,
    )
    assert gate_delisting.force_reduce_only is True
    assert gate_delisting.buy_allowed is True and gate_delisting.sell_allowed is True

    # 3) Hyperliquid: isDelisted + HIP-3 OI cap 大小写与前缀匹配
    hl_delisted = parse_hyperliquid_open_rule(
        raw_symbol="vntl:OLD",
        dex="vntl",
        is_delisted=True,
        at_oi_cap=False,
        now_ms=NOW_MS,
    )
    assert evaluate_rule_open_gate(
        exchange="hyperliquid",
        market_type=MarketType.FUTURE,
        raw_symbol="vntl:OLD",
        side="buy",
        rule=hl_delisted,
        reference_price=10.0,
        now_ms=NOW_MS,
    ).reason_code == CODE_PUBLIC_RESTRICTED

    hl_cap = parse_hyperliquid_open_rule(
        raw_symbol="xyz:NVDA",
        dex="xyz",
        is_delisted=False,
        at_oi_cap=True,
        now_ms=NOW_MS,
    )
    idx = ExchangeOpenGateIndex()
    idx.upsert_rules([hl_cap])
    assert idx.get_rule("hyperliquid", MarketType.FUTURE, "NVDA", dex="xyz") is not None
    v_hl_cap = idx.evaluate_leg(
        exchange="hyperliquid",
        market_type=MarketType.FUTURE,
        raw_symbol="NVDA",
        dex="xyz",
        side="buy",
        reference_price=120.0,
        now=NOW,
    )
    assert v_hl_cap.state == "blocked" and v_hl_cap.reason_code == CODE_OI_CAP_BLOCKED

    # 4) Lighter: 基币 OI 占比 + 2^56 无上限哨兵忽略 + 秒级 end_timestamp + force_reduce_only
    lit_unlim = parse_lighter_open_rule(
        {
            "symbol": "ETH",
            "status": "active",
            "open_interest": "5000",
            "open_interest_limit": str(2**56),
            "end_timestamp": 0,
        },
        exchange="lighter",
        market_type=MarketType.FUTURE,
        now_ms=NOW_MS,
    )
    assert lit_unlim.oi_ratio_pct is None and lit_unlim.delist_cutoff_ms is None

    lit_cap = parse_lighter_open_rule(
        {
            "symbol": "QQQ",
            "status": "active",
            "open_interest": "990",
            "open_interest_limit": "1000",
            "end_timestamp": int(NOW.timestamp()) + 1800,  # Unix 秒级 30 分钟后
        },
        exchange="rh-lighter",
        market_type=MarketType.FUTURE,
        now_ms=NOW_MS,
    )
    assert lit_cap.oi_ratio_pct == pytest.approx(99.0)
    assert lit_cap.delist_cutoff_ms == (int(NOW.timestamp()) + 1800) * 1000
    assert evaluate_rule_open_gate(
        exchange="rh-lighter",
        market_type=MarketType.FUTURE,
        raw_symbol="QQQ",
        side="buy",
        rule=lit_cap,
        reference_price=500.0,
        now_ms=NOW_MS,
    ).state == "blocked"

    # 5) Aster: PERCENT_PRICE 忽略 ltMultiplier* 与 marketTakeBound
    aster_rule = parse_aster_open_rule(
        {
            "symbol": "SOLUSDT",
            "status": "TRADING",
            "filters": [
                {
                    "filterType": "PERCENT_PRICE",
                    "multiplierUp": "1.05",
                    "multiplierDown": "0.95",
                    "ltMultiplierUp": "1.01",
                    "ltMultiplierDown": "0.99",
                    "marketTakeBound": "0.01",
                }
            ],
        },
        market_type=MarketType.FUTURE,
        now_ms=NOW_MS,
    )
    assert aster_rule.buy_mult == pytest.approx(1.05) and aster_rule.sell_mult == pytest.approx(0.95)
    assert _parse_valid_future_epoch_ms(4133404800000) is None


# ---------------------------------------------------------------------------
# 2. 跨倍率价格空间一致性 + 规则 600s 超龄守卫 + 适配器异常静默
# ---------------------------------------------------------------------------


def test_cross_multiplier_price_space_and_stale_rule_guard() -> None:
    """10x 别名倍率下：归一化空间中 live_probe 乘 10x，公式不二次乘；规则 >600s 自动失效防误锁。"""
    rule = parse_bybit_open_rule(
        {
            "symbol": "1000PEPEUSDT",
            "contractType": "LinearPerpetual",
            "status": "Trading",
            "riskParameters": {"priceLimitRatioX": "0.05", "priceLimitRatioY": "0.10"},
        },
        market_type=MarketType.FUTURE,
        now_ms=NOW_MS,
    )
    assert rule is not None
    # 原始 1000PEPE 报价 0.0100，归一化乘 10x 后为 0.1000；raw sellLmt = 0.00995 -> 归一化后 0.0995
    probe_raw = LivePriceLimitSnapshot(
        buy_limit=0.0105,
        sell_limit=0.00995,
        oi_ratio_pct=None,
        at_oi_cap=None,
        source="Bybit price-limit",
        observed_at_ms=NOW_MS,
        authoritative=True,
    )
    v = evaluate_rule_open_gate(
        exchange="bybit",
        market_type=MarketType.FUTURE,
        raw_symbol="1000PEPEUSDT",
        side="sell",
        rule=rule,
        reference_price=0.0998,  # 归一化空间卖一价，距 0.0995 余量 +0.3006% <= 0.5%
        mark_price=0.1000,
        index_price=0.1000,
        live_probe=probe_raw,
        price_multiplier=10.0,
        now_ms=NOW_MS,
    )
    assert v.state == "blocked"
    assert v.limit_price == pytest.approx(0.0995)
    assert v.headroom_pct == pytest.approx((0.0998 - 0.0995) / 0.0998 * 100.0)

    # 无探针时按已归一化 mark/index 公式算：0.1000*(1-0.05)=0.095，绝不变成 0.95！
    v_formula = evaluate_rule_open_gate(
        exchange="bybit",
        market_type=MarketType.FUTURE,
        raw_symbol="1000PEPEUSDT",
        side="sell",
        rule=rule,
        reference_price=0.0998,
        mark_price=0.1000,
        index_price=0.1000,
        price_multiplier=10.0,
        now_ms=NOW_MS,
    )
    assert v_formula.state == "available"
    assert v_formula.limit_price == pytest.approx(0.095)

    # 单向超龄守卫：规则停在 601s 前应降级失效，不再误杀
    old_block_rule = parse_binance_open_rule(
        {
            "symbol": "NOTUSDT",
            "status": "TRADING",
            "filters": [{"filterType": "POSITION_RISK_CONTROL", "positionControlSide": "LONG"}],
        },
        market_type=MarketType.FUTURE,
        now_ms=NOW_MS - 601_000,
    )
    v_stale = evaluate_rule_open_gate(
        exchange="binance",
        market_type=MarketType.FUTURE,
        raw_symbol="NOTUSDT",
        side="buy",
        rule=old_block_rule,
        reference_price=1.0,
        now_ms=NOW_MS,
    )
    assert v_stale.state == "available"


@pytest.mark.asyncio
async def test_bybit_adapter_instruments_failure_does_not_break_tickers_and_binance_keeps_settling() -> None:
    """Bybit instruments-info 报错静默降级；Binance 非 TRADING 合约依然落入 _open_rules。"""
    def _bybit_handler(req: httpx.Request) -> httpx.Response:
        if "instruments-info" in str(req.url):
            return httpx.Response(503, json={"retCode": 10006})
        return httpx.Response(
            200,
            json={
                "retCode": 0,
                "result": {
                    "list": [
                        {
                            "symbol": "NOTUSDT",
                            "bid1Price": "0.00040",
                            "ask1Price": "0.00041",
                            "markPrice": "0.000405",
                            "indexPrice": "0.000435",
                            "turnover24h": "5000000",
                            "fundingRate": "-0.005",
                        }
                    ]
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_bybit_handler)) as client:
        adapter = BybitAdapter(client=client)
        snaps = await adapter.fetch_future_tickers()
        assert len(snaps) == 1 and snaps[0].symbol == "NOTUSDT"

    def _bn_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "symbols": [
                    {"symbol": "DEADUSDT", "status": "SETTLING", "contractType": "PERPETUAL", "quoteAsset": "USDT"},
                    {
                        "symbol": "NOTUSDT",
                        "status": "TRADING",
                        "contractType": "PERPETUAL",
                        "quoteAsset": "USDT",
                        "filters": [{"filterType": "POSITION_RISK_CONTROL", "positionControlSide": "LONG"}],
                    },
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_bn_handler)) as client:
        bn = BinanceAdapter(client=client)
        await bn._fetch_contract_multipliers()
        assert ("future", "DEADUSDT") in bn._open_rules
        assert bn._open_rules[("future", "DEADUSDT")].trading is False
        assert bn._open_rules[("future", "NOTUSDT")].buy_open_blocked is True


# ---------------------------------------------------------------------------
# 3. TradeAvailabilityService 保留 reduce_only + Monitor 迟滞与冷却防刷屏
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_trade_availability_preserves_reduce_only_and_raw_multiplier_space() -> None:
    """Binance 单边禁开多、Gate in_delisting、Bybit raw 报价空间限价均保留 reduce_only 平仓。"""
    def _handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "fapi.binance.com/fapi/v1/exchangeInfo" in url:
            return httpx.Response(
                200,
                json={
                    "symbols": [
                        {
                            "symbol": "NOTUSDT",
                            "status": "TRADING",
                            "filters": [{"filterType": "POSITION_RISK_CONTROL", "positionControlSide": "LONG"}],
                        }
                    ]
                },
            )
        if "gateio.ws/api/v4/futures/usdt/contracts" in url:
            return httpx.Response(
                200,
                json={"name": "NOT_USDT", "status": "trading", "in_delisting": True, "enable_circuit_breaker": True},
            )
        if "api.bybit.com/v5/market/instruments-info" in url:
            return httpx.Response(
                200,
                json={
                    "retCode": 0,
                    "result": {
                        "list": [
                            {
                                "symbol": "1000NOTUSDT",
                                "contractType": "LinearPerpetual",
                                "status": "Trading",
                                "riskParameters": {"priceLimitRatioX": "0.05", "priceLimitRatioY": "0.10"},
                            }
                        ]
                    },
                },
            )
        if "api.bybit.com/v5/market/price-limit" in url:
            # 原始 1000NOT 空间 sellLmt = 0.400，下面市场 bid 在归一化空间乘了 10x = 4.02 -> 原始空间 = 0.402（余量 +0.50%，>0% 正常可开）
            return httpx.Response(200, json={"retCode": 0, "result": {"buyLmt": "0.450", "sellLmt": "0.400"}})
        return httpx.Response(404)

    class _MockBookAdapter:
        def __init__(self, name: str, *, bid: float | None = None, ask: float | None = None) -> None:
            self.name = name
            self._bid = bid
            self._ask = ask

        async def fetch_order_book(
            self, symbol: str, market_type: MarketType, raw_symbol: str, limit: int = 20
        ) -> OrderBookSnapshot | None:
            if self._bid is None or self._ask is None:
                return None
            return OrderBookSnapshot(
                exchange=self.name,
                market_type=market_type,
                symbol=symbol,
                raw_symbol=raw_symbol,
                bids=[OrderBookLevel(price=self._bid, size=5_000_000)],
                asks=[OrderBookLevel(price=self._ask, size=5_000_000)],
                timestamp=NOW,
            )

    store = SnapshotStore()
    store.set_markets(
        [
            _mk_market("binance", "NOTUSDT", raw_symbol="NOTUSDT", bid=0.00040, ask=0.00041),
            _mk_market("gate", "NOTUSDT", raw_symbol="NOT_USDT", bid=0.00040, ask=0.00041),
            _mk_market(
                "bybit",
                "NOTUSDT",
                raw_symbol="1000NOTUSDT",
                bid=4.02,
                ask=4.03,
                mark_price=4.05,
                index_price=4.10,
                price_multiplier=10.0,
            ),
        ]
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        svc = TradeAvailabilityService(
            store=store,
            adapters=[
                _MockBookAdapter("binance", bid=0.00040, ask=0.00041),
                _MockBookAdapter("gate", bid=0.00040, ask=0.00041),
                _MockBookAdapter("bybit"),  # 无盘口时回退 SnapshotStore 10x 归一化价，校验正确除以 10
            ],
            hyperliquid_service=AsyncMock(),
            client=client,
        )
        res = await svc.fetch_status("NOTUSDT")

    by_ex = {m.exchange: m for m in res.markets}
    # Binance: 开多 BLOCKED，开空/平空/平多全部 AVAILABLE
    bn = by_ex["binance"]
    assert bn.buy_open.state == TradeAvailabilityState.BLOCKED
    assert bn.sell_open.state == TradeAvailabilityState.AVAILABLE
    assert bn.buy_reduce_only.state == TradeAvailabilityState.AVAILABLE
    assert bn.sell_reduce_only.state == TradeAvailabilityState.AVAILABLE

    # Gate in_delisting: 双边开仓 BLOCKED，但平空/平多仍 AVAILABLE
    gt = by_ex["gate"]
    assert gt.buy_open.state == TradeAvailabilityState.BLOCKED
    assert gt.sell_open.state == TradeAvailabilityState.BLOCKED
    assert gt.buy_reduce_only.state == TradeAvailabilityState.AVAILABLE
    assert gt.sell_reduce_only.state == TradeAvailabilityState.AVAILABLE

    # Bybit 10x 别名倍率：无盘口回退快照价格已除以 10 -> raw bid=0.402 vs sellLmt=0.400 -> 余量 ≈ +0.4975%，不误判跌穿！
    by = by_ex["bybit"]
    assert by.sell_limit_price == pytest.approx(0.400)
    assert by.sell_limit_headroom_pct is not None and by.sell_limit_headroom_pct > 0.0
    assert by.sell_open.state != TradeAvailabilityState.BLOCKED


@pytest.mark.asyncio
async def test_trade_availability_monitor_recovery_hysteresis_and_cooldown() -> None:
    """限价/OI 恢复通知需跨过迟滞带（headroom>=1.2% / oi<=95%）且受 600s 冷却约束。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = TradeAvailabilityWatchRepository(db)
        live_now = datetime.now(UTC)
        watch = TradeAvailabilityWatch(
            id="w-not-bybit",
            symbol="NOTUSDT",
            exchange="bybit",
            market_type=MarketType.FUTURE,
            raw_symbol="NOTUSDT",
            last_buy_state=TradeAvailabilityState.AVAILABLE,
            last_sell_state=TradeAvailabilityState.BLOCKED,
            last_sell_block_reason=CODE_PRICE_LIMIT_BLOCKED,
            created_at=live_now - timedelta(minutes=20),
            updated_at=live_now - timedelta(minutes=20),
        )
        await repo.upsert(watch)

        def _make_avail(sell_state: TradeAvailabilityState, headroom: float, reason_code: str = CODE_PUBLIC_AVAILABLE) -> TradeAvailabilityResult:
            return TradeAvailabilityResult(
                query="NOTUSDT",
                symbol="NOTUSDT",
                observed_at=live_now,
                markets=[
                    MarketTradeAvailability(
                        exchange="bybit",
                        market_type=MarketType.FUTURE,
                        symbol="NOTUSDT",
                        raw_symbol="NOTUSDT",
                        coverage_tier="core",
                        observed_at=live_now,
                        market_data_updated_at=live_now,
                        orderbook_source="live",
                        public_status_code="Trading",
                        public_status_source="Bybit instruments-info",
                        sell_limit_price=0.0003918,
                        sell_limit_headroom_pct=headroom,
                        buy_open=TradeActionStatus(state=TradeAvailabilityState.AVAILABLE, reason_code=CODE_PUBLIC_AVAILABLE, reason="ok"),
                        sell_open=TradeActionStatus(state=sell_state, reason_code=reason_code, reason="limit"),
                        buy_reduce_only=TradeActionStatus(state=TradeAvailabilityState.AVAILABLE, reason_code=CODE_PUBLIC_AVAILABLE, reason="ok"),
                        sell_reduce_only=TradeActionStatus(state=TradeAvailabilityState.AVAILABLE, reason_code=CODE_PUBLIC_AVAILABLE, reason="ok"),
                    )
                ],
            )

        svc = AsyncMock()
        svc.fetch_transfer_status = AsyncMock(return_value=None)
        sent_alerts: list[str] = []

        async def _send_alert(msg: str) -> None:
            sent_alerts.append(msg)

        monitor = TradeAvailabilityMonitor(
            repository=repo,
            status_service=svc,
            alert_sender=_send_alert,
        )

        # 1) 余量仅回弹至 0.8%（< 1.2% 迟滞带）-> 仍视作未恢复，不推送
        svc.fetch_status.return_value = _make_avail(TradeAvailabilityState.AVAILABLE, headroom=0.8)
        events_1 = await monitor.check_once()
        assert len(events_1) == 0 and len(sent_alerts) == 0

        # 2) 余量回弹至 1.5%（>= 1.2%）-> 正常触发恢复通知
        svc.fetch_status.return_value = _make_avail(TradeAvailabilityState.AVAILABLE, headroom=1.5)
        events_2 = await monitor.check_once()
        assert len(events_2) == 1 and len(sent_alerts) == 1

        # 3) 冷却窗口（600s）内再次撞墙并很快恢复 -> 抑制重复刷屏
        svc.fetch_status.return_value = _make_avail(TradeAvailabilityState.BLOCKED, headroom=-0.2, reason_code=CODE_PRICE_LIMIT_BLOCKED)
        await monitor.check_once()
        svc.fetch_status.return_value = _make_avail(TradeAvailabilityState.AVAILABLE, headroom=2.5)
        events_3 = await monitor.check_once()
        assert len(events_3) == 0 and len(sent_alerts) == 1
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 4. SemiSignalEngine：拦推、贴墙优先级、1 拍/2 拍撤旧、健康备选接棒、SF 现货豁免
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_semi_signal_engine_prescreen_live_probe_pingdeck_priority_and_reconcile() -> None:
    """验证 SemiSignalEngine 全链路：拦推、Top-K 权威限价、PingDeck 优先级、撤旧与健康备选接棒。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        baseline = RollingSpreadBaseline()
        # 喂足 24h 基线样本（15 分钟分桶，常态 0.1%），使当前 2.48% 显著高于 P90
        now_s = int(NOW.timestamp())
        for i in range(40):
            ts_s = now_s - (40 - i) * 900
            baseline.observe("FF:NOTUSDT:binance:future:bybit:future", 0.1, ts_s)
            baseline.observe("FF:NOTUSDT:okx:future:gate:future", 0.1, ts_s)

        open_gate = ExchangeOpenGateIndex()
        # 1) Binance LONG 风控 -> binance 买腿预筛直接拦推
        open_gate.upsert_rules([
            parse_binance_open_rule(
                {
                    "symbol": "NOTUSDT",
                    "status": "TRADING",
                    "filters": [{"filterType": "POSITION_RISK_CONTROL", "positionControlSide": "LONG"}],
                },
                market_type=MarketType.FUTURE,
                now_ms=NOW_MS,
            ),
            parse_bybit_open_rule(
                {
                    "symbol": "NOTUSDT",
                    "contractType": "LinearPerpetual",
                    "status": "Trading",
                    "riskParameters": {"priceLimitRatioX": "0.05", "priceLimitRatioY": "0.10"},
                },
                market_type=MarketType.FUTURE,
                now_ms=NOW_MS,
            ),
        ])

        async def _fake_ladder(*args: Any, **kwargs: Any) -> NotionalLadderResult:
            return NotionalLadderResult(
                ok=True,
                fetched_at_ms=NOW_MS,
                price_band_pct=0.5,
                buy_depth_usdt=10_000.0,
                sell_depth_usdt=10_000.0,
                min_depth_usdt=10_000.0,
                buy_book_age_ms=100,
                sell_book_age_ms=100,
                max_positive_edge_usdt=2_000.0,
                tiers=(
                    NotionalTierEvaluation(
                        notional_usdt=500.0,
                        buy_filled_usdt=500.0,
                        sell_filled_usdt=500.0,
                        fully_filled=True,
                        buy_vwap=0.000402,
                        sell_vwap=0.000412,
                        executable_open_pct=2.48,
                        slippage_loss_pct=0.01,
                        cost_pct=0.14,
                        funding_edge_pct=0.0,
                        net_edge_pct=2.34,
                        spread_net_edge_pct=2.34,
                    ),
                ),
                top_open_pct=2.48,
                top_buy_ask=0.000402,
                top_sell_bid=0.000412,
            )

        depth_validator = AsyncMock()
        depth_validator.evaluate_notional_ladder = AsyncMock(side_effect=_fake_ladder)

        engine = SemiSignalEngine(
            baseline=baseline,
            event_intel=EventIntelContextReader(None),
            orderbook_validator=depth_validator,
            repo=repo,
            thresholds=SemiSignalThresholds(min_net_edge_pct=0.20),
            open_gate_index=open_gate,
        )

        # 构造全市场报价（至少 3 所健康参考价，零逆风资费，确保价差脉冲可入围）
        markets = [
            _mk_market("binance", "NOTUSDT", bid=0.000401, ask=0.000402, mark_price=0.000402, index_price=0.000402, funding_rate_pct=0.01),
            _mk_market("bybit", "NOTUSDT", bid=0.000412, ask=0.000413, mark_price=0.000408, index_price=0.000408, funding_rate_pct=0.01),
            _mk_market("okx", "NOTUSDT", bid=0.000401, ask=0.000402, mark_price=0.000402, index_price=0.000402, funding_rate_pct=0.01),
            _mk_market("gate", "NOTUSDT", bid=0.000412, ask=0.000413, mark_price=0.000412, index_price=0.000412, funding_rate_pct=0.01),
        ]
        opp_bn_by = _mk_opp(buy_ex="binance", sell_ex="bybit", buy_ask=0.000402, sell_bid=0.000412)
        cands_blocked = await engine.evaluate_spread_opportunities(
            [opp_bn_by],
            markets,
            RiskSettings(),
            now=NOW,
        )
        assert cands_blocked == []

        # 2) 移除 binance 风控，但模拟 Bybit 权威探针给出贴墙余量 1.0% (<2.0%) -> 放行并置顶 PRICE_LIMIT_TIGHT
        open_gate._rules.pop(("binance", "future", "NOTUSDT"), None)
        tight_probe = LivePriceLimitSnapshot(
            buy_limit=0.000440,
            sell_limit=0.00040788,  # (0.000412 - 0.00040788) / 0.000412 = +1.0%
            oi_ratio_pct=None,
            at_oi_cap=None,
            source="Bybit price-limit",
            observed_at_ms=NOW_MS,
            authoritative=True,
        )
        open_gate.probe_route_live = AsyncMock(return_value=(None, tight_probe))
        cands_tight = await engine.evaluate_spread_opportunities(
            [opp_bn_by],
            markets,
            RiskSettings(),
            now=NOW,
        )
        assert len(cands_tight) == 1
        flags = cands_tight[0].red_flags
        assert any(f.get("code") == CODE_PRICE_LIMIT_TIGHT for f in flags)

        # 验证 PingDeck other_flags[:3] 不会把 PRICE_LIMIT_TIGHT 挤掉
        payload = render_semi_signal_pingdeck_payload(
            {
                "signal_id": cands_tight[0].signal_id,
                "signal_key": cands_tight[0].signal_key,
                "strategy_type": "SPREAD_REVERSION",
                "symbol": "NOTUSDT",
                "pair_type": "FF",
                "route": cands_tight[0].route,
                "metrics": cands_tight[0].metrics,
                "red_flags": [
                    flags[0],
                    {"code": "F1", "severity": "warning", "title": "普通提醒1"},
                    {"code": "F2", "severity": "warning", "title": "普通提醒2"},
                    {"code": "F3", "severity": "warning", "title": "普通提醒3"},
                ],
                "source_version": 1,
                "expires_at_ms": NOW_MS + 120_000,
            },
            is_dismiss=False,
        )
        card_fields_text = " ".join(str(item.get("value") or "") for item in payload["card"]["fields"])
        assert "限价" in card_fields_text or "贴近" in card_fields_text

        # 3) 标记活跃在位信号已送达，验证撤旧状态机
        await repo.record_delivery_outcome(
            cands_tight[0].signal_id, expected_state="pending_push", ok=True, retryable=False, now_ms=NOW_MS
        )

        # 3a) 精确公式限价（Bitget mark_multiplier）落在连续近墙带 (0.0%, 0.25%]：第 1 拍不撤，第 2 拍确认撤旧
        open_gate.probe_route_live = AsyncMock(return_value=(None, None))
        cand_bitget = SemiAutoSignalCandidate(
            signal_id="sig-bg-near",
            signal_key="semi:spread_reversion:SOLUSDT:FF:okx:future:main:bitget:future:main",
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="SOLUSDT",
            pair_type="FF",
            route={
                "symbol": "SOLUSDT",
                "pair_type": "FF",
                "buy_exchange": "okx",
                "buy_market_type": "future",
                "buy_raw_symbol": "SOLUSDT",
                "sell_exchange": "bitget",
                "sell_market_type": "future",
                "sell_raw_symbol": "SOLUSDT",
            },
            metrics={"open_spread_pct": 1.2, "net_edge_pct": 1.0, "max_positive_edge_usdt": 2000.0},
            red_flags=(),
            score=80.0,
            expires_at_ms=NOW_MS + 180_000,
            created_at_ms=NOW_MS,
        )
        await repo.upsert_actionable(cand_bitget, now_ms=NOW_MS)
        open_gate.upsert_rules([
            parse_bitget_open_rule(
                {
                    "symbol": "SOLUSDT",
                    "symbolStatus": "normal",
                    "buyLimitPriceRatio": "0.05",
                    "sellLimitPriceRatio": "0.05",
                },
                market_type=MarketType.FUTURE,
                now_ms=NOW_MS,
            ),
        ])
        # mark=100 -> sellLmt=95.0；当前 bid=95.15 -> headroom=(95.15-95.0)/95.15=+0.1576% 落在 (0.0%, 0.25%]
        sol_markets = [
            _mk_market("okx", "SOLUSDT", bid=94.0, ask=94.05, mark_price=94.05, index_price=94.05, funding_rate_pct=0.01),
            _mk_market("bitget", "SOLUSDT", bid=95.15, ask=95.20, mark_price=100.0, index_price=100.0, funding_rate_pct=0.01),
        ]
        opp_sol = _mk_opp(symbol="SOLUSDT", buy_ex="okx", sell_ex="bitget", buy_ask=94.05, sell_bid=95.15, open_pct=1.17)
        dismissed_t1 = await engine.reconcile_active_signals(
            [opp_bn_by, opp_sol],
            markets=[*markets, *sol_markets],
            risk_settings=RiskSettings(),
            now=NOW + timedelta(seconds=5),
        )
        assert dismissed_t1 == 0  # 第 1 拍防抖保留

        dismissed_t2 = await engine.reconcile_active_signals(
            [opp_bn_by, opp_sol],
            markets=[*markets, *sol_markets],
            risk_settings=RiskSettings(),
            now=NOW + timedelta(seconds=10),
        )
        assert dismissed_t2 == 1  # 第 2 拍确认撤旧

        # 3b) 离散阻断（Binance LONG 风控）1 拍立刻硬撤，且健康备选 okx->gate 在 300s 冷却内立即绕过 repush_cooldown 接棒！
        open_gate.upsert_rules([
            parse_binance_open_rule(
                {
                    "symbol": "NOTUSDT",
                    "status": "TRADING",
                    "filters": [{"filterType": "POSITION_RISK_CONTROL", "positionControlSide": "LONG"}],
                },
                market_type=MarketType.FUTURE,
                now_ms=NOW_MS + 15_000,
            )
        ])
        dismissed_discrete = await engine.reconcile_active_signals(
            [opp_bn_by],
            markets=markets,
            risk_settings=RiskSettings(),
            now=NOW + timedelta(seconds=15),
        )
        assert dismissed_discrete == 1

        # 紧接着 5s 后（远小于 300s repush_cooldown），同币健康备选 okx->gate 触发：不触碰被阻断腿 binance，应立刻放行接棒！
        open_gate.probe_route_live = AsyncMock(return_value=(None, None))
        opp_okx_gate = _mk_opp(buy_ex="okx", sell_ex="gate", buy_ask=0.000402, sell_bid=0.000412)
        cands_takeover = await engine.evaluate_spread_opportunities(
            [opp_okx_gate],
            markets,
            RiskSettings(),
            now=NOW + timedelta(seconds=20),
        )
        assert len(cands_takeover) == 1
        assert cands_takeover[0].route["buy_exchange"] == "okx"
        assert cands_takeover[0].route["sell_exchange"] == "gate"

        # 4) FUNDING_CARRY SF 现货腿豁免合约限价带/风控检查（binance 合约有 LONG 风控，但现货腿无风控 -> SF 正常放行）
        sf_markets = [
            _mk_market("binance", "NOTUSDT", market_type=MarketType.SPOT, bid=0.000399, ask=0.000400, volume_24h_usdt=5_000_000.0),
            _mk_market(
                "bybit",
                "NOTUSDT",
                market_type=MarketType.FUTURE,
                bid=0.000403,
                ask=0.000404,
                mark_price=0.000403,
                index_price=0.000403,
                funding_rate_pct=0.60,
                funding_interval_hours=4,
                volume_24h_usdt=5_000_000.0,
                now=NOW,
            ),
        ]
        # 设置即将结算（25 分钟后）以通过近端结算校验
        sf_markets[1] = sf_markets[1].model_copy(update={"funding_next_time": NOW + timedelta(minutes=25)})
        fc_out = await engine.evaluate_funding_opportunities(
            sf_markets,
            RiskSettings(),
            now=NOW,
        )
        assert any(c.pair_type == "SF" and c.route["buy_exchange"] == "binance" for c in fc_out)
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 5. TriageDossierService：并发探针、顶档二次核算、反手禁用、暴走预警与超时降级
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_triage_dossier_open_gate_integration_reverse_block_and_timeout_degrade() -> None:
    """研判台聚合 open_gate、合入 hard_flags、反手撞墙置 can_recommend=False，且超时优雅降级。"""
    open_gate = ExchangeOpenGateIndex()
    open_gate.upsert_rules([
        parse_binance_open_rule(
            {
                "symbol": "NOTUSDT",
                "status": "TRADING",
                "filters": [{"filterType": "POSITION_RISK_CONTROL", "positionControlSide": "LONG"}],
            },
            market_type=MarketType.FUTURE,
            now_ms=NOW_MS,
        ),
        parse_bybit_open_rule(
            {
                "symbol": "NOTUSDT",
                "contractType": "LinearPerpetual",
                "status": "Trading",
                "riskParameters": {"priceLimitRatioX": "0.05", "priceLimitRatioY": "0.10"},
            },
            market_type=MarketType.FUTURE,
            now_ms=NOW_MS,
        ),
    ])

    bybit_probe = LivePriceLimitSnapshot(
        buy_limit=0.0004353,
        sell_limit=0.0003918,
        oi_ratio_pct=None,
        at_oi_cap=None,
        source="Bybit price-limit",
        observed_at_ms=NOW_MS,
        authoritative=True,
    )
    open_gate.probe_route_live = AsyncMock(return_value=(None, bybit_probe))

    store = SnapshotStore()
    opp = _mk_opp(
        symbol="NOTUSDT",
        buy_ex="binance",
        sell_ex="bybit",
        buy_ask=0.000398,
        sell_bid=0.000392,
        open_pct=-1.5,
        close_pct=1.6,
    )
    store.set_markets(
        [
            _mk_market("binance", "NOTUSDT", bid=0.000397, ask=0.000398, mark_price=0.000398, index_price=0.0004353),
            _mk_market("bybit", "NOTUSDT", bid=0.000392, ask=0.000393, mark_price=0.000407, index_price=0.0004353),
            _mk_market("okx", "NOTUSDT", bid=0.000405, ask=0.000406, mark_price=0.000405, index_price=0.0004353),
        ]
    )
    store.set_opportunities([opp])

    depth_validator = AsyncMock()
    depth_validator.evaluate_notional_ladder = AsyncMock(
        return_value=NotionalLadderResult(
            ok=True,
            fetched_at_ms=NOW_MS,
            price_band_pct=0.5,
            buy_depth_usdt=5000.0,
            sell_depth_usdt=5000.0,
            min_depth_usdt=5000.0,
            buy_book_age_ms=100,
            sell_book_age_ms=100,
            max_positive_edge_usdt=1000.0,
            tiers=(),
            top_open_pct=-1.5,
            top_buy_ask=0.000398,
            top_sell_bid=0.0003915,  # 顶档卖一价直接跌穿 0.0003918
            reverse_top_buy_ask=0.0004340,  # 反手时买腿=bybit，ask=0.0004340 距 buyLmt=0.0004353 余量 +0.30% <= 0.5% 撞墙！
            reverse_top_sell_bid=0.0003970,
        )
    )

    class _DummyState:
        snapshot_store = store
        orderbook_validator = depth_validator
        settings = type("S", (), {"mobile_max_leverage": 10})()
        semi_signal_repo = None
        astro_draft_store = None
        astro_client = None
        history_repo = None
        announcement_repo = None
        settings_repo = None
        trading_schedule = None
        excluded_signal_exchanges: set[str] = set()

    svc = TriageDossierService(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(None),
        open_gate_index=open_gate,
    )
    spec = DossierRouteSpec(
        symbol="NOTUSDT",
        pair_type="FF",
        buy_exchange="binance",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit",
        sell_market_type=MarketType.FUTURE,
        buy_raw_symbol="NOTUSDT",
        sell_raw_symbol="NOTUSDT",
    )
    dossier = await svc.build_dossier(
        app_state=_DummyState(),
        spec=spec,
        now=NOW,
    )

    assert dossier["verdict"]["level"] == "RED_BLOCKED"
    hard_codes = {f["code"] for f in dossier["verdict"]["hard_flags"]}
    assert CODE_DIRECTIONAL_REDUCE_ONLY in hard_codes
    assert CODE_PRICE_LIMIT_BLOCKED in hard_codes
    assert dossier["open_gate"] is not None
    assert dossier["open_gate"]["blocked"] is True
    assert dossier["open_gate"]["sell_leg"]["authoritative"] is True
    assert dossier["open_gate"]["sell_leg"]["limit_price"] == pytest.approx(0.0003918)
    # 若存在 reverse_evaluation，反手撞墙必须将其 can_recommend 锁定为 False
    rev_eval = (dossier.get("equilibrium_analysis") or {}).get("reverse_evaluation")
    if isinstance(rev_eval, dict):
        assert rev_eval.get("can_recommend") is False

    # 探针抛异常时优雅降级，不拖垮研判台
    open_gate.probe_route_live = AsyncMock(side_effect=TimeoutError("probe timeout"))
    dossier_degraded = await svc.build_dossier(
        app_state=_DummyState(),
        spec=spec,
        now=NOW + timedelta(seconds=1),
        force_refresh=True,
    )
    assert dossier_degraded["open_gate"]["status"] == "degraded"
    assert dossier_degraded["verdict"]["level"] == "RED_BLOCKED"  # 缓存 Binance 规则 + Bybit 近似公式仍生效

    # 验证单腿暴走溢价软预警（从 regime.*.premium_pct 传入，绝不升硬红灯）
    v_volatile = evaluate_rule_open_gate(
        exchange="binance",
        market_type=MarketType.FUTURE,
        raw_symbol="NOTUSDT",
        side="buy",
        rule=None,
        reference_price=0.000400,
        premium_pct=-7.6,
        now_ms=NOW_MS,
    )
    assert v_volatile.state == "tight"
    assert v_volatile.reason_code == CODE_VOLATILE_DYNAMIC_RISK


@pytest.mark.asyncio
async def test_redteam_p1_p2_fixes_watch_route_stale_oi_hip3_isolation_backoff_and_okx_live_probe() -> None:
    """锁定 Carbon 红队盲审 5 项修复：watch reason 写入、OI 超龄不洗白、失败退避、HIP-3 去串台与 OKX 资费/在位探针。"""
    from time import monotonic

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import routes_trade_availability

    # 1) P1-1: POST /trade-status/watches 写入 last_*_block_reason 并保留重订阅 last_notified_at，且 OPEN_INTEREST_CAP 纳入冷却
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = TradeAvailabilityWatchRepository(db)
        live_now = datetime.now(UTC)
        blocked_avail = TradeAvailabilityResult(
            query="NOTUSDT",
            symbol="NOTUSDT",
            observed_at=live_now,
            markets=[
                MarketTradeAvailability(
                    exchange="bybit",
                    market_type=MarketType.FUTURE,
                    symbol="NOTUSDT",
                    raw_symbol="NOTUSDT",
                    coverage_tier="core",
                    observed_at=live_now,
                    market_data_updated_at=live_now,
                    orderbook_source="live",
                    public_status_code="Trading",
                    public_status_source="Bybit instruments-info",
                    sell_limit_price=0.0003918,
                    sell_limit_headroom_pct=-0.2,
                    buy_open=TradeActionStatus(state=TradeAvailabilityState.AVAILABLE, reason_code=CODE_PUBLIC_AVAILABLE, reason="ok"),
                    sell_open=TradeActionStatus(state=TradeAvailabilityState.BLOCKED, reason_code=CODE_PRICE_LIMIT_BLOCKED, reason="limit"),
                    buy_reduce_only=TradeActionStatus(state=TradeAvailabilityState.AVAILABLE, reason_code=CODE_PUBLIC_AVAILABLE, reason="ok"),
                    sell_reduce_only=TradeActionStatus(state=TradeAvailabilityState.AVAILABLE, reason_code=CODE_PUBLIC_AVAILABLE, reason="ok"),
                )
            ],
        )
        svc = AsyncMock()
        svc.fetch_status = AsyncMock(return_value=blocked_avail)
        app = FastAPI()
        app.include_router(routes_trade_availability.router)
        app.state.trade_availability_service = svc
        app.state.trade_availability_watch_repo = repo

        with TestClient(app) as client:
            r1 = client.post(
                "/trade-status/watches",
                json={"symbol": "NOTUSDT", "exchange": "bybit", "market_type": "future", "raw_symbol": "NOTUSDT"},
            )
            assert r1.status_code == 200
            data1 = r1.json()
            assert data1["last_sell_block_reason"] == CODE_PRICE_LIMIT_BLOCKED
            assert data1["last_buy_block_reason"] is None

        # 模拟已有 last_notified_at，重订阅时必须保留防冷却清零
        stored = (await repo.list())[0]
        prev_notified = live_now - timedelta(seconds=60)
        await repo.upsert(stored.model_copy(update={"last_notified_at": prev_notified}))
        with TestClient(app) as client:
            r2 = client.post(
                "/trade-status/watches",
                json={"symbol": "NOTUSDT", "exchange": "bybit", "market_type": "future", "raw_symbol": "NOTUSDT"},
            )
            assert r2.status_code == 200
            assert r2.json()["last_notified_at"] is not None

        # Hyperliquid OPEN_INTEREST_CAP 同样受 600s 恢复冷却约束
        hl_watch = TradeAvailabilityWatch(
            id="w-hl-cap",
            symbol="HYPEUSDT",
            exchange="hyperliquid",
            market_type=MarketType.FUTURE,
            raw_symbol="HYPE",
            dex="main",
            last_buy_state=TradeAvailabilityState.BLOCKED,
            last_buy_block_reason="OPEN_INTEREST_CAP",
            last_notified_at=live_now - timedelta(seconds=30),
            created_at=live_now - timedelta(minutes=10),
            updated_at=live_now - timedelta(minutes=10),
        )
        await repo.upsert(hl_watch)
        hl_avail = TradeAvailabilityResult(
            query="HYPEUSDT",
            symbol="HYPEUSDT",
            observed_at=live_now,
            markets=[
                MarketTradeAvailability(
                    exchange="hyperliquid",
                    market_type=MarketType.FUTURE,
                    symbol="HYPEUSDT",
                    raw_symbol="HYPE",
                    dex="main",
                    coverage_tier="existing",
                    observed_at=live_now,
                    market_data_updated_at=live_now,
                    orderbook_source="live",
                    public_status_code="ACTIVE",
                    public_status_source="Hyperliquid",
                    buy_open=TradeActionStatus(state=TradeAvailabilityState.AVAILABLE, reason_code=CODE_PUBLIC_AVAILABLE, reason="ok"),
                    sell_open=TradeActionStatus(state=TradeAvailabilityState.AVAILABLE, reason_code=CODE_PUBLIC_AVAILABLE, reason="ok"),
                    buy_reduce_only=TradeActionStatus(state=TradeAvailabilityState.AVAILABLE, reason_code=CODE_PUBLIC_AVAILABLE, reason="ok"),
                    sell_reduce_only=TradeActionStatus(state=TradeAvailabilityState.AVAILABLE, reason_code=CODE_PUBLIC_AVAILABLE, reason="ok"),
                )
            ],
        )
        hl_svc = AsyncMock()
        hl_svc.fetch_status = AsyncMock(side_effect=lambda sym, **kw: hl_avail if sym == "HYPEUSDT" else blocked_avail)
        hl_svc.fetch_transfer_status = AsyncMock(return_value=None)
        alerts: list[str] = []
        monitor = TradeAvailabilityMonitor(repository=repo, status_service=hl_svc, alert_sender=AsyncMock(side_effect=alerts.append))
        events = await monitor.check_once()
        assert len(events) == 0 and alerts == []
    finally:
        await db.close()

    # 2) P1-2 & P2-2: Hyperliquid 单 DEX OI >600s 超龄不洗白 + OKX OI >600s 超龄失效 + 失败 20s 退避
    hl_adapter = HyperliquidAdapter()
    hl_adapter._perp_universe_flags = {"BTC": ("main", False), "XYZ:TSLA": ("xyz", False)}
    hl_adapter._oi_cap_by_dex = {
        "main": (monotonic() - 650.0, {"BTC"}),  # >600s 陈旧 OI cap
        "xyz": (monotonic() - 10.0, {"XYZ:TSLA"}),  # 新鲜 OI cap
    }
    hl_adapter._rebuild_open_rules()
    assert hl_adapter._open_rules[("future", "BTC")].at_oi_cap is False  # 陈旧 OI 绝不被 now_ms 洗白！
    assert hl_adapter._open_rules[("future", "XYZ:TSLA")].at_oi_cap is True

    okx_calls = 0

    def _okx_fail_handler(req: httpx.Request) -> httpx.Response:
        nonlocal okx_calls
        if "open-interest" in str(req.url):
            okx_calls += 1
            return httpx.Response(429)
        return httpx.Response(200, json={"code": "0", "data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_okx_fail_handler)) as client:
        okx = OKXAdapter(client=client)
        okx._oi_usd_by_inst = {"BTC-USDT-SWAP": 999_999.0}
        okx._oi_refreshed_at = monotonic() - 650.0  # >600s 陈旧
        oi1 = await okx._fetch_open_interest_usd()
        calls_after_first = okx_calls
        oi2 = await okx._fetch_open_interest_usd()
        assert oi1 == {} and oi2 == {}  # 陈旧 OI 被丢弃
        assert calls_after_first >= 1 and okx_calls == calls_after_first  # 失败 20s 退避生效，第 2 次直接跳过不连撞 429

    # 3) P2-1: Hyperliquid 多 HIP-3 DEX 跨 DEX 零串台（get_rule 与 probe_leg_live 缓存）
    hl_idx = ExchangeOpenGateIndex()
    hl_idx.upsert_rules([
        parse_hyperliquid_open_rule(raw_symbol="TSLA", dex="main", is_delisted=False, at_oi_cap=True, now_ms=NOW_MS),
        parse_hyperliquid_open_rule(raw_symbol="xyz:TSLA", dex="xyz", is_delisted=False, at_oi_cap=False, now_ms=NOW_MS),
    ])
    assert hl_idx.get_rule("hyperliquid", MarketType.FUTURE, "TSLA", dex="main").at_oi_cap is True  # type: ignore[union-attr]
    assert hl_idx.get_rule("hyperliquid", MarketType.FUTURE, "TSLA", dex="xyz").at_oi_cap is False  # type: ignore[union-attr]
    assert hl_idx.get_rule("hyperliquid", MarketType.FUTURE, "cash:TSLA", dex="cash") is None  # 绝不跨 DEX 回退到 main TSLA！

    hl_posts: list[dict[str, Any]] = []

    def _hl_probe_handler(req: httpx.Request) -> httpx.Response:
        import json as _json

        body = _json.loads(req.content.decode("utf-8"))
        hl_posts.append(body)
        if body.get("dex") == "xyz":
            return httpx.Response(200, json=["xyz:TSLA"])
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(_hl_probe_handler)) as client:
        probe_idx = ExchangeOpenGateIndex(http_client=client)
        p_main = await probe_idx.probe_leg_live("hyperliquid", MarketType.FUTURE, "TSLA", dex="main", now=NOW)
        p_xyz = await probe_idx.probe_leg_live("hyperliquid", MarketType.FUTURE, "TSLA", dex="xyz", now=NOW)
        assert p_main is not None and p_main.at_oi_cap is False
        assert p_xyz is not None and p_xyz.at_oi_cap is True
        assert len(hl_posts) == 2  # 不同 DEX 独立缓存键，不串台

        # P1-3: evaluate_leg 自动复用有效 5s _probe_cache（不显式传 live_probe 也能命中）
        v_cached = probe_idx.evaluate_leg(
            exchange="hyperliquid",
            market_type=MarketType.FUTURE,
            raw_symbol="TSLA",
            dex="xyz",
            side="buy",
            reference_price=400.0,
            now=NOW,
        )
        assert v_cached.state == "blocked" and v_cached.reason_code == CODE_OI_CAP_BLOCKED

    # 4) P1-3: OKX 无静态公式合约在 FUNDING_CARRY 与 reconcile_active_signals 中均通过权威实时探针拦截/撤旧
    db2 = await connect_database(":memory:")
    await initialize_schema(db2)
    try:
        repo2 = SemiSignalRepository(db2)
        okx_gate = ExchangeOpenGateIndex()
        okx_breach_probe = LivePriceLimitSnapshot(
            buy_limit=0.000430,
            sell_limit=0.000405,  # 卖价 0.000403 已跌穿 sellLmt 0.000405 -> 余量 -0.50% 硬拦！
            oi_ratio_pct=None,
            at_oi_cap=None,
            source="OKX price-limit",
            observed_at_ms=NOW_MS,
            authoritative=True,
        )
        okx_gate.probe_route_live = AsyncMock(return_value=(None, okx_breach_probe))
        eng2 = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(None),
            repo=repo2,
            open_gate_index=okx_gate,
        )
        # FUNDING_CARRY 入围候选（okx 卖腿触及 sellLmt）必须被拦推
        fc_markets = [
            _mk_market("binance", "NOTUSDT", market_type=MarketType.SPOT, bid=0.000399, ask=0.000400, volume_24h_usdt=5_000_000.0),
            _mk_market(
                "okx",
                "NOTUSDT",
                market_type=MarketType.FUTURE,
                raw_symbol="NOT-USDT-SWAP",
                bid=0.000403,
                ask=0.000404,
                mark_price=0.000403,
                index_price=0.000403,
                funding_rate_pct=0.60,
                funding_interval_hours=4,
                volume_24h_usdt=5_000_000.0,
                now=NOW,
            ).model_copy(update={"funding_next_time": NOW + timedelta(minutes=25)}),
        ]
        fc_blocked = await eng2.evaluate_funding_opportunities(fc_markets, RiskSettings(), now=NOW)
        assert fc_blocked == []

        # reconcile_active_signals 巡检在位 OKX 信号：实时探针返回跌穿 sellLmt -> 1 拍立刻硬撤旧
        cand_okx = SemiAutoSignalCandidate(
            signal_id="sig-okx-active",
            signal_key="semi:spread_reversion:NOTUSDT:FF:binance:future:main:okx:future:main",
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="NOTUSDT",
            pair_type="FF",
            route={
                "symbol": "NOTUSDT",
                "pair_type": "FF",
                "buy_exchange": "binance",
                "buy_market_type": "future",
                "buy_raw_symbol": "NOTUSDT",
                "sell_exchange": "okx",
                "sell_market_type": "future",
                "sell_raw_symbol": "NOT-USDT-SWAP",
            },
            metrics={"open_spread_pct": 1.0, "net_edge_pct": 0.8},
            red_flags=(),
            score=80.0,
            expires_at_ms=NOW_MS + 180_000,
            created_at_ms=NOW_MS,
        )
        await repo2.upsert_actionable(cand_okx, now_ms=NOW_MS)
        dismissed_okx = await eng2.reconcile_active_signals(
            [],
            markets=[
                _mk_market("binance", "NOTUSDT", bid=0.000399, ask=0.000400, funding_rate_pct=0.01),
                fc_markets[1],
            ],
            risk_settings=RiskSettings(),
            now=NOW + timedelta(seconds=5),
        )
        assert dismissed_okx == 1
    finally:
        await db2.close()
