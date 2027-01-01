"""已开持仓爆仓风险监控与分级提醒（position-liquidation-risk-alerts-v1）离线全量单测。"""
from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
import httpx
import pytest

from auth_helpers import TEST_TOTP_SECRET, session_headers
from app.core.config import Settings
from app.main import create_app
from app.models.account_connection import (
    AccountConnectionExchange,
    AccountConnectionSecretPayload,
    AccountConnectionWrite,
    StoredAccountConnection,
)
from app.models.market import MarketSnapshot, MarketType
from app.models.position_liq_risk import LiqRiskConfigUpdateRequest, LiqRiskMonitorConfig
from app.runtime import cache_census
from app.services.account_connections import AccountConnectionService
from app.services.account_position_providers import (
    CCXT_CLIENTS,
    GateCrossExAccountPositionProvider,
)
from app.services.astro_card_projection import project_web_astro_card
from app.services.feishu import _event_text
from app.services.liq_stress_model import (
    AccountMarginSnapshot,
    VenuePositionRisk,
    compute_card_isolated_spread_limit,
    compute_cross_stress,
    extract_canonical_base_and_multiplier,
)
from app.services.position_liq_fetchers import (
    fetch_bitget_risk,
    fetch_bybit_risk,
    fetch_gate_crossex_risk,
    fetch_gate_native_risk,
    fetch_hyperliquid_risk,
    parse_binance_payloads,
    parse_gate_crossex_payloads,
    parse_gate_native_payloads,
    parse_hyperliquid_clearinghouse,
    parse_okx_payloads,
)
from app.services.position_liq_monitor import (
    ALERT_STATE_MAX_ENTRIES,
    EMPTY_CEX_POLL_INTERVAL_SECONDS,
    EMPTY_HL_POLL_INTERVAL_SECONDS,
    LiquidationRiskMonitorService,
    _format_pingdeck_alert,
)
from app.services.snapshot_store import SnapshotStore
from app.services.trade_availability import TradeAvailabilityService

pytestmark = pytest.mark.usefixtures("legacy_auth_sessions")


# =====================================================================
# 1. 零 ccxt 导入守卫 + slots=True + 128 位签名脱敏 + cache_census 登记
# =====================================================================


def test_zero_ccxt_import_and_slots_guard() -> None:
    app_root = Path(__file__).resolve().parents[1] / "app"
    files = [
        app_root / "models" / "position_liq_risk.py",
        app_root / "services" / "liq_stress_model.py",
        app_root / "services" / "position_liq_fetchers.py",
        app_root / "services" / "position_liq_monitor.py",
        app_root / "api" / "routes_liq_risk.py",
    ]
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("ccxt"), f"{path} 不得导入 ccxt"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("ccxt"), f"{path} 不得导入 ccxt"

    # slots=True 内存红线校验
    snap = AccountMarginSnapshot(connection_id="c1", exchange="gate_crossex", account_label="GC")
    pos = VenuePositionRisk(
        connection_id="c1",
        exchange="gate_crossex",
        sub_exchange="binance",
        raw_symbol="BINANCE_FUTURE_BTC_USDT",
        canonical_base="BTC",
        multiplier=1.0,
        dex=None,
        side="short",
        margin_mode="cross",
        qty=1.0,
    )
    assert not hasattr(snap, "__dict__")
    assert not hasattr(pos, "__dict__")


def test_feishu_redacts_128_hex_sha512_signature() -> None:
    sig_128 = "a1b2c3d4" * 16
    assert len(sig_128) == 128
    redacted = _event_text(f"Gate 请求异常 SIGN={sig_128} raw={sig_128}", ())
    assert sig_128 not in redacted
    assert "[已隐藏]" in redacted


def test_cache_census_registers_all_position_liq_monitor_containers() -> None:
    expected = {
        "position_liq_monitor._account_snapshots",
        "position_liq_monitor._position_risks",
        "position_liq_monitor._stress_results",
        "position_liq_monitor._alert_states",
        "position_liq_monitor._poll_states",
    }
    assert expected.issubset(set(cache_census.SERVICE_PATHS))

    svc = LiquidationRiskMonitorService(account_connection_service=None)
    # 插入超过 maxsize=256 的告警键，验证严格有界
    for i in range(300):
        svc._get_or_create_alert_state(f"pos:c1::SYM{i}:long", float(i + 1))
    assert len(svc._alert_states) == ALERT_STATE_MAX_ENTRIES

    fake_state = SimpleNamespace(position_liq_monitor=svc)
    targets = cache_census.build_census_targets(fake_state)
    target_names = {t.name for t in targets}
    assert expected.issubset(target_names)
    by_name = {t.name: t for t in targets}
    assert len(by_name["position_liq_monitor._alert_states"].getter()) == ALERT_STATE_MAX_ENTRIES


# =====================================================================
# 2. 7 路协议解析、单位自检、Classic/UTA/PM 兼容与 HL 零 metaAndAssetCtxs
# =====================================================================


def test_gate_crossex_unit_check_isolated_deduction_and_non_stable() -> None:
    acct_ok = {
        "account_mode": "CROSS_EXCHANGE",
        "position_mode": "ONE_WAY",
        "margin_balance": "1000.0",
        "maintenance_margin": "250.0",
        "maintenance_margin_rate": "4.0",  # 1000 / 250 = 4.0
        "assets": [
            {"coin": "USDT", "equity": "900", "liability": "0"},
            {"coin": "BTC", "equity": "0.002", "liability": "0"},  # 用 price_lookup=50000 -> 100U
            {"coin": "ETH", "equity": "0", "liability": "0.1", "equity_value": "-200"},
        ],
    }
    positions = [
        {
            "symbol": "BINANCE_FUTURE_1000PEPE_USDT",
            "exchange_type": "BINANCE",
            "position_qty": "-1000",
            "position_side": "SHORT",
            "margin_mode": "CROSS",
            "entry_price": "0.010",
            "mark_price": "0.011",
            "position_value": "2000",
            "upnl": "-100",
            "maintenance_margin": "200",
        },
        {
            "symbol": "OKX_FUTURE_SOL_USDT",
            "exchange_type": "OKX",
            "position_qty": "10",
            "position_side": "LONG",
            "margin_mode": "ISOLATED",
            "entry_price": "100",
            "mark_price": "105",
            "position_value": "1050",
            "isolated_margin": "200",
            "upnl": "50",
            "maintenance_margin": "10.5",
        },
    ]
    snap, pos_list = parse_gate_crossex_payloads(
        "gc1",
        "GC主户",
        acct_ok,
        positions,
        price_lookup=lambda c: 50000.0 if c == "BTC" else None,
    )
    assert snap.status == "ok"
    assert snap.mmr_usage_pct == pytest.approx(25.0)
    # 逐仓锁死剥离：200 + max(0, 50) = 250 -> cross_equity = 1000 - 250 = 750
    assert snap.isolated_reserve_usd == pytest.approx(250.0)
    assert snap.cross_equity_usd == pytest.approx(750.0)
    assert snap.non_stable_net_usd == pytest.approx(-100.0)  # +100 BTC - 200 ETH
    assert snap.has_liabilities is True
    assert snap.has_unpriced_non_stable is False

    cross_pos = next(p for p in pos_list if p.margin_mode == "cross")
    iso_pos = next(p for p in pos_list if p.margin_mode == "isolated")
    assert cross_pos.canonical_base == "PEPE"
    assert cross_pos.multiplier == 1000.0
    assert cross_pos.sub_exchange == "binance"
    assert cross_pos.liq_price is None  # 全仓单腿严禁伪造单仓强平价
    assert cross_pos.position_mmr_pct == pytest.approx(10.0)
    # 逐仓单腿本地解算强平价与距离
    assert iso_pos.liq_price is not None and iso_pos.liq_price < 105.0
    assert iso_pos.liq_dist_pct is not None and iso_pos.liq_dist_pct > 0.0

    # 单位突变偏差 > 1% 必须标 unit_mismatch 绝不静默误报
    acct_bad_unit = dict(acct_ok, maintenance_margin_rate="0.25")
    bad_snap, _ = parse_gate_crossex_payloads("gc1", "GC主户", acct_bad_unit, [])
    assert bad_snap.status == "unit_mismatch"

    # 非 CROSS_EXCHANGE 账户模式标 unsupported_account_mode
    acct_wrong_mode = dict(acct_ok, account_mode="CLASSIC")
    wrong_snap, _ = parse_gate_crossex_payloads("gc1", "GC主户", acct_wrong_mode, [])
    assert wrong_snap.status == "unsupported_account_mode"


def test_binance_classic_and_portfolio_margin_rejection() -> None:
    acct = {
        "totalMarginBalance": "2000.0",
        "totalMaintMargin": "300.0",
        "multiAssetsMargin": True,
        "positions": [
            {"symbol": "BTCUSDT", "positionSide": "BOTH", "maintMargin": "250.0", "leverage": "5", "isolated": False}
        ],
    }
    risks = [
        {
            "symbol": "BTCUSDT",
            "positionSide": "BOTH",
            "positionAmt": "-0.5",
            "entryPrice": "60000",
            "markPrice": "62000",
            "notional": "-31000",
            "unRealizedProfit": "-1000",
            "liquidationPrice": "66000",
            "marginType": "cross",
            "leverage": "5",
        }
    ]
    snap, positions = parse_binance_payloads("bn1", "BN主户", acct, risks)
    assert snap.status == "ok"
    assert snap.mmr_usage_pct == pytest.approx(15.0)
    assert len(positions) == 1
    assert positions[0].side == "short"
    assert positions[0].position_mm_usd == pytest.approx(250.0)
    assert positions[0].liq_dist_pct == pytest.approx((66000 - 62000) / 62000 * 100, abs=0.05)

    # Portfolio Margin / 缺失余额字段必须标 unsupported_account_mode，绝不误报安全
    pm_snap, _ = parse_binance_payloads("bn1", "BN PM", {"code": -4164, "msg": "Portfolio margin not supported"}, [])
    assert pm_snap.status == "unsupported_account_mode"
    pm_missing, _ = parse_binance_payloads("bn1", "BN PM", {"assets": []}, [])
    assert pm_missing.status == "unsupported_account_mode"


def test_okx_multi_ccy_single_ccy_and_all_inst_types() -> None:
    # 单币种模式下顶层 mgnRatio 为空，自动聚合 details[] 最险币种占用率
    bal = {
        "code": "0",
        "data": [
            {
                "totalEq": "5000",
                "adjEq": "",
                "mmr": "",
                "mgnRatio": "",
                "details": [
                    {"ccy": "USDT", "eqUsd": "3000", "mmr": "600", "mgnRatio": "5.0"},   # 20%
                    {"ccy": "BTC", "eqUsd": "2000", "mmr": "1200", "mgnRatio": "1.6667"},  # 60% 最险
                ],
            }
        ],
    }
    pos = {
        "code": "0",
        "data": [
            {
                "instType": "SWAP",
                "instId": "1000PEPE-USDT-SWAP",
                "posSide": "net",
                "pos": "-100",
                "mgnMode": "cross",
                "avgPx": "0.01",
                "markPx": "0.011",
                "notionalUsd": "1100",
                "upl": "-100",
                "lever": "5",
                "liqPx": "0.012",
                "mmr": "55",
            },
            {
                "instType": "OPTION",
                "instId": "BTC-USD-261225-80000-C",
                "posSide": "net",
                "pos": "-2",
                "mgnMode": "cross",
                "avgPx": "0.05",
                "markPx": "0.06",
                "notionalUsd": "500",
                "upl": "-20",
                "liqPx": "",
                "mmr": "80",
            },
        ],
    }
    snap, positions = parse_okx_payloads("okx1", "OKX主户", bal, pos)
    assert snap.status == "ok"
    assert snap.mmr_usage_pct == pytest.approx(60.0, abs=0.1)
    # 囊括 SWAP + OPTION 真实全账户持仓
    assert len(positions) == 2
    assert {p.inst_type for p in positions} == {"SWAP", "OPTION"}
    swap = next(p for p in positions if p.inst_type == "SWAP")
    assert swap.canonical_base == "PEPE"
    assert swap.multiplier == 1000.0
    assert swap.position_mmr_pct == pytest.approx(5.0)


@pytest.mark.asyncio
async def test_bybit_unified_and_classic_fallback_and_usdc_positions() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "accountType=UNIFIED" in url:
            return httpx.Response(200, json={"retCode": 10001, "result": {"list": []}})
        if "accountType=CONTRACT" in url:
            return httpx.Response(
                200,
                json={
                    "retCode": 0,
                    "result": {
                        "list": [
                            {
                                "totalMarginBalance": "1000",
                                "totalMaintenanceMargin": "500",
                                "accountMMRate": "",
                            }
                        ]
                    },
                },
            )
        if "settleCoin=USDC" in url:
            return httpx.Response(
                200,
                json={
                    "retCode": 0,
                    "result": {
                        "list": [
                            {
                                "symbol": "ETHPERP",
                                "side": "Sell",
                                "size": "1",
                                "avgPrice": "3000",
                                "markPrice": "3100",
                                "positionValue": "3100",
                                "unrealisedPnl": "-100",
                                "liqPrice": "3410",
                                "positionMM": "31",
                                "tradeMode": 0,
                                "leverage": "5",
                            }
                        ]
                    },
                },
            )
        return httpx.Response(200, json={"retCode": 0, "result": {"list": []}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        snap, positions = await fetch_bybit_risk(
            client,
            connection_id="byb1",
            account_label="Bybit旧户",
            creds=AccountConnectionSecretPayload(api_key="k", api_secret="s"),
        )
    assert snap.status == "ok"
    assert snap.account_mode == "CONTRACT"
    assert snap.mmr_usage_pct == pytest.approx(50.0)
    assert len(positions) == 1
    assert positions[0].raw_symbol == "ETHPERP"
    assert positions[0].liq_dist_pct == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_bitget_uta_fallback_to_classic_v2() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/api/v3/"):
            return httpx.Response(400, json={"code": "45110", "msg": "not unified account"})
        if path == "/api/v2/mix/account/accounts":
            return httpx.Response(
                200,
                json={
                    "code": "00000",
                    "data": [{"accountEquity": "1000", "crossedRiskRate": "0.42"}],
                },
            )
        if path == "/api/v2/mix/position/all-position":
            return httpx.Response(
                200,
                json={
                    "code": "00000",
                    "data": [
                        {
                            "symbol": "SOLUSDT",
                            "holdSide": "short",
                            "marginMode": "crossed",
                            "total": "20",
                            "openPriceAvg": "100",
                            "markPrice": "110",
                            "unrealizedPL": "-200",
                            "liquidationPrice": "121",
                            "keepMarginRate": "0.02",
                            "leverage": "5",
                        }
                    ],
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        snap, positions = await fetch_bitget_risk(
            client,
            connection_id="bg1",
            account_label="Bitget Classic",
            creds=AccountConnectionSecretPayload(api_key="k", api_secret="s", passphrase="p"),
        )
    assert snap.status == "ok"
    assert snap.account_mode == "CLASSIC_V2"
    assert snap.mmr_usage_pct == pytest.approx(42.0)
    assert len(positions) == 1
    assert positions[0].liq_dist_pct == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_gate_native_detects_unified_account() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v4/futures/usdt/accounts":
            return httpx.Response(200, json={"total": "0", "enable_evolved_classic": True})
        if path == "/api/v4/futures/usdt/positions":
            return httpx.Response(
                200,
                json=[
                    {
                        "contract": "BTC_USDT",
                        "size": -10,
                        "mode": "single",
                        "leverage": "0",  # 全仓
                        "cross_leverage_limit": "5",
                        "entry_price": "60000",
                        "mark_price": "61000",
                        "value": "6100",
                        "unrealised_pnl": "-100",
                        "liq_price": "67100",
                        "maintenance_rate": "0.01",
                    }
                ],
            )
        if path == "/api/v4/unified/accounts":
            return httpx.Response(
                200,
                json={
                    "total_margin_balance": "1000",
                    "total_maintenance_margin": "400",
                    "total_maintenance_margin_rate": "2.5",
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        snap, positions = await fetch_gate_native_risk(
            client,
            connection_id="gt1",
            account_label="Gate统一户",
            creds=AccountConnectionSecretPayload(api_key="k", api_secret="s"),
        )
    assert snap.status == "ok"
    assert snap.account_mode == "UNIFIED"
    assert snap.mmr_usage_pct == pytest.approx(40.0)
    assert len(positions) == 1
    assert positions[0].margin_mode == "cross"
    assert positions[0].liq_dist_pct == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_hyperliquid_never_calls_meta_and_handles_isolated_zero_cross_and_429() -> None:
    called_types: list[str] = []
    rate_limit_hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read().decode("utf-8")
        assert "metaAndAssetCtxs" not in body
        if "xyz" in body:
            called_types.append("xyz")
            return httpx.Response(429, json={"error": "rate limited"})
        called_types.append("main")
        return httpx.Response(
            200,
            json={
                "marginSummary": {"accountValue": "500"},
                "crossMarginSummary": {"accountValue": "0"},  # 纯逐仓全仓权益=0，严禁除零！
                "crossMaintenanceMarginUsed": "0",
                "assetPositions": [
                    {
                        "position": {
                            "coin": "kPEPE",
                            "szi": "-1000",
                            "entryPx": "0.010",
                            "positionValue": "11.0",
                            "unrealizedPnl": "-1.0",
                            "liquidationPx": "0.0121",
                            "leverage": {"type": "isolated", "value": 5},
                            "marginUsed": "3.0",
                            "maxLeverage": 10,
                        }
                    }
                ],
            },
        )

    def _on_429() -> None:
        nonlocal rate_limit_hits
        rate_limit_hits += 1

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        snap, positions = await fetch_hyperliquid_risk(
            client,
            connection_id="hl1",
            account_label="HL主户",
            public_address="0x111111111111111111111111111111111111abcd",
            dex="main",
            hl_mark_lookup=lambda dex, coin: 0.011 if coin == "kPEPE" else None,
            on_rate_limit=_on_429,
        )
        snap_429, _ = await fetch_hyperliquid_risk(
            client,
            connection_id="hl1",
            account_label="HL主户",
            public_address="0x111111111111111111111111111111111111abcd",
            dex="xyz",
            on_rate_limit=_on_429,
        )

    assert snap.status == "ok"
    assert snap.mmr_usage_pct == 0.0
    assert len(positions) == 1
    assert positions[0].canonical_base == "PEPE"
    assert positions[0].multiplier == 1000.0
    assert positions[0].margin_mode == "isolated"
    assert positions[0].liq_dist_pct == pytest.approx(10.0)
    assert snap_429.status == "rate_limited"
    assert rate_limit_hits == 1


# =====================================================================
# 3. GC 双情景无奇点分流与情景 B (1 + m_short) 膨胀修正
# =====================================================================


def test_gc_stress_model_all_branches_and_scenario_b_inflation() -> None:
    def _pos(side: str, notional: float, mm_usd: float | None = None, mode: str = "cross") -> VenuePositionRisk:
        return VenuePositionRisk(
            connection_id="gc1",
            exchange="gate_crossex",
            sub_exchange="binance",
            raw_symbol="BINANCE_FUTURE_BTC_USDT",
            canonical_base="BTC",
            multiplier=1.0,
            dex=None,
            side=side,
            margin_mode=mode,
            qty=1.0,
            notional_usd=notional,
            position_mm_usd=mm_usd,
        )

    # 1) 完全对冲 Net=0：E=1000, MM=350 -> k_up = 1000/350 = 2.857 -> 抗涨 +185.71%
    # 情景 B：N_denom=10000, m_short=2000/10000=0.20 -> (1000-350) / (10000 * 1.2) = 5.42%
    acct = AccountMarginSnapshot(
        connection_id="gc1",
        exchange="gate_crossex",
        account_label="GC",
        equity_usd=1000.0,
        cross_equity_usd=1000.0,
        maintenance_margin_usd=350.0,
        cross_mm_usd=350.0,
    )
    res_bal = compute_cross_stress(acct, [_pos("long", 10000.0, 150.0), _pos("short", 10000.0, 2000.0)])
    assert res_bal.exposure_direction == "balanced_or_short"
    # Huice v2.3 m08: k_up_raw=1000/350=2.857 > 1.5 -> 按 1.5x 跳档 MMR 重估: 1000/(350*1.5) - 1 = 90.48%
    assert res_bal.scenario_a_up_pct == pytest.approx(90.48, abs=0.05)
    res_bal_linear = compute_cross_stress(
        acct, [_pos("long", 10000.0, 150.0), _pos("short", 10000.0, 2000.0)], tier_jump_mmr_mult=1.0
    )
    assert res_bal_linear.scenario_a_up_pct == pytest.approx(185.71, abs=0.05)
    assert res_bal.scenario_a_down_pct is None
    assert res_bal.weighted_short_mmr == pytest.approx(0.20)
    assert res_bal.scenario_b_account_spread_pct == pytest.approx(650.0 / (10000.0 * 1.2) * 100.0, abs=0.02)

    # 情景 B 缺失空腿 MMR 保守兜底 0.25；整户 vs 单卡分离
    res_fallback = compute_cross_stress(acct, [_pos("long", 10000.0), _pos("short", 10000.0)])
    assert res_fallback.weighted_short_mmr == pytest.approx(0.25)
    assert res_fallback.scenario_b_account_spread_pct == pytest.approx(650.0 / (10000.0 * 1.25) * 100.0, abs=0.02)
    card_spread = compute_card_isolated_spread_limit(res_fallback, 2000.0)
    assert card_spread == pytest.approx(650.0 / (2000.0 * 1.25) * 100.0, abs=0.02)
    assert card_spread > res_fallback.scenario_b_account_spread_pct  # 整户防多卡虚高

    # 2) 重净多头 Net > MM：E=1000, MM=200, Net=2000 -> k_down = (2000-1000)/(2000-200) = 1000/1800 = 0.5556 -> 抗跌 -44.44%
    acct_long = AccountMarginSnapshot(
        connection_id="gc1",
        exchange="gate_crossex",
        account_label="GC",
        equity_usd=1000.0,
        cross_equity_usd=1000.0,
        maintenance_margin_usd=200.0,
        cross_mm_usd=200.0,
    )
    res_long = compute_cross_stress(acct_long, [_pos("long", 3000.0), _pos("short", 1000.0)])
    assert res_long.exposure_direction == "net_long"
    assert res_long.scenario_a_up_pct is None
    assert res_long.scenario_a_up_label == "净多头(防跳档)"
    assert res_long.scenario_a_down_pct == pytest.approx(-(1.0 - 1000.0 / 1800.0) * 100.0, abs=0.05)

    # 3) 临界态 Net == MM：严禁除零，返回 None
    acct_crit = AccountMarginSnapshot(
        connection_id="gc1",
        exchange="gate_crossex",
        account_label="GC",
        equity_usd=1000.0,
        cross_equity_usd=1000.0,
        maintenance_margin_usd=500.0,
        cross_mm_usd=500.0,
    )
    res_crit = compute_cross_stress(acct_crit, [_pos("long", 1500.0), _pos("short", 1000.0)])
    assert res_crit.exposure_direction == "critical_boundary"
    assert res_crit.scenario_a_up_pct is None
    assert res_crit.scenario_a_down_pct is None

    # 4) E <= MM 已临强平 -> 0%
    acct_breached = AccountMarginSnapshot(
        connection_id="gc1",
        exchange="gate_crossex",
        account_label="GC",
        equity_usd=300.0,
        cross_equity_usd=300.0,
        maintenance_margin_usd=350.0,
        cross_mm_usd=350.0,
    )
    res_breached = compute_cross_stress(acct_breached, [_pos("long", 1000.0), _pos("short", 1000.0)])
    assert res_breached.exposure_direction == "breached"
    assert res_breached.scenario_a_up_pct == 0.0
    assert res_breached.scenario_b_account_spread_pct == 0.0


# =====================================================================
# 4. 状态机：极危单拍直通、2 拍确认、3 拍迟滞、平仓消失消警、降频与秒醒
# =====================================================================


class _FakeNotifier:
    can_send_text = True

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_text_confirmed(
        self,
        text: str,
        *,
        kind: str | None = None,
        symbol: str | None = None,
        level: str = "normal",
        record_timeout: float = 3.0,
    ) -> bool:
        # 严格校验 PingDeck「1 行标题 + <=4 行 KV（值 <= 36 字符）」契约
        lines = [ln for ln in text.splitlines() if ln.strip()]
        assert 1 <= len(lines) <= 5
        for kv_line in lines[1:]:
            assert "：" in kv_line
            k, v = kv_line.split("：", 1)
            assert " " not in k and len(k) <= 18
            assert len(v) <= 36
        self.sent.append({"text": text, "kind": kind, "symbol": symbol, "level": level})
        return True


def _stored_conn(
    conn_id: str,
    exchange: AccountConnectionExchange,
    label: str,
    *,
    dex: str | None = None,
) -> tuple[StoredAccountConnection, AccountConnectionSecretPayload]:
    now = datetime.now(UTC)
    conn = StoredAccountConnection(
        id=conn_id,
        exchange=exchange,
        account_label=label,
        enabled=True,
        include_spot=False,
        include_futures=True,
        dex=dex,
        credential_hint="****test",
        encrypted_credentials="enc",
        created_at=now,
        updated_at=now,
    )
    creds = (
        AccountConnectionSecretPayload(public_address="0x111111111111111111111111111111111111abcd")
        if exchange == AccountConnectionExchange.HYPERLIQUID
        else AccountConnectionSecretPayload(api_key="k", api_secret="s", passphrase="p")
    )
    return conn, creds


@pytest.mark.asyncio
async def test_state_machine_critical_bypass_2tick_confirm_3tick_recovery_and_closed_position_clear() -> None:
    now_mono = [1000.0]
    notifier = _FakeNotifier()
    conn_pair = _stored_conn("bn1", AccountConnectionExchange.BINANCE, "BN主户")

    class _ConnSvc:
        async def list_enabled_connections_with_credentials(self):
            return [conn_pair]

    # 驱动每拍返回的快照序列（单仓手工单：不依赖任何 Astro 卡片）
    script: list[tuple[AccountMarginSnapshot, list[VenuePositionRisk]]] = []

    def _mk(mmr: float, dist: float | None, *, status: str = "ok", include_pos: bool = True) -> tuple[AccountMarginSnapshot, list[VenuePositionRisk]]:
        snap = AccountMarginSnapshot(
            connection_id="bn1",
            exchange="binance",
            account_label="BN主户",
            equity_usd=1000.0,
            cross_equity_usd=1000.0,
            maintenance_margin_usd=mmr * 10.0,
            cross_mm_usd=mmr * 10.0,
            mmr_usage_pct=mmr,
            status=status,
            fetched_at=1_700_000_000.0,
            fetched_mono=now_mono[0],
        )
        pos_list: list[VenuePositionRisk] = []
        if include_pos and dist is not None:
            pos_list.append(
                VenuePositionRisk(
                    connection_id="bn1",
                    exchange="binance",
                    sub_exchange="binance",
                    raw_symbol="ETHUSDT",
                    canonical_base="ETH",
                    multiplier=1.0,
                    dex=None,
                    side="short",
                    margin_mode="isolated",
                    qty=1.0,
                    mark_price=3000.0,
                    liq_price=3000.0 * (1.0 + dist / 100.0),
                    liq_dist_pct=dist,
                    notional_usd=3000.0,
                    account_label="BN主户",
                )
            )
        return snap, pos_list

    svc = LiquidationRiskMonitorService(
        account_connection_service=_ConnSvc(),
        feishu_notifier=notifier,
        clock=lambda: now_mono[0],
    )

    async def _fake_poll(conn, creds, *, dex_override=None):
        return script.pop(0)

    svc._poll_single_target = _fake_poll  # type: ignore[method-assign]

    # Tick 1: P0 单拍（dist=7.0% <= 8%）-> 未满 2 拍不发！
    script.append(_mk(20.0, 7.0))
    await svc.run_once(force_all=True)
    assert len(notifier.sent) == 0

    # Tick 2: 第 2 拍仍 P0 -> 确认发出标准 P0（card_control + urgent）
    now_mono[0] += 20.0
    script.append(_mk(20.0, 6.5))
    await svc.run_once(force_all=True)
    assert len(notifier.sent) == 1
    assert notifier.sent[-1]["kind"] == "card_control"
    assert notifier.sent[-1]["level"] == "urgent"
    assert "P0 单仓强平" in notifier.sent[-1]["text"]

    # Tick 3: 仅过 20s（仍在 P0 10m 冷却内），突然插针到极危 3.5% <= 4% -> 单拍直通突破冷却！
    now_mono[0] += 20.0
    script.append(_mk(20.0, 3.5))
    await svc.run_once(force_all=True)
    assert len(notifier.sent) == 2
    assert notifier.sent[-1]["kind"] == "card_control"
    assert notifier.sent[-1]["level"] == "urgent"
    assert "极危直通" in notifier.sent[-1]["text"]

    # Tick 4: 账户接口报错（status="error"），仓位列表为空 -> 绝不误消警！
    now_mono[0] += 20.0
    script.append(_mk(20.0, None, status="error", include_pos=False))
    await svc.run_once(force_all=True)
    assert len(notifier.sent) == 2

    # Tick 5~7: 账户恢复 ok 且该手工仓已平仓归零消失 -> 满 3 拍发 1 次消警并清状态（P0-5）
    for step in range(3):
        now_mono[0] += 20.0
        script.append(_mk(0.0, None, status="ok", include_pos=False))
        await svc.run_once(force_all=True)
        if step < 2:
            assert len(notifier.sent) == 2
        else:
            assert len(notifier.sent) == 3
            assert notifier.sent[-1]["kind"] == "price_watch"
            assert notifier.sent[-1]["level"] == "normal"
            assert "强平消警" in notifier.sent[-1]["text"]
            assert "已平仓归零" in notifier.sent[-1]["text"]


@pytest.mark.asyncio
async def test_empty_slowdown_and_astro_holding_wakeup_plus_hl_serial_gap() -> None:
    now_mono = [500.0]
    sleeps: list[float] = []
    cex_conn = _stored_conn("bn1", AccountConnectionExchange.BINANCE, "BN")
    hl_conn = _stored_conn("hl1", AccountConnectionExchange.HYPERLIQUID, "HL", dex="main")

    class _ConnSvc:
        async def list_enabled_connections_with_credentials(self):
            return [cex_conn, hl_conn]

    astro_pairs: list[dict[str, Any]] = []
    fake_astro = SimpleNamespace(
        config=SimpleNamespace(configured=True),
        _pairs_cache=astro_pairs,
    )

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    svc = LiquidationRiskMonitorService(
        account_connection_service=_ConnSvc(),
        astro_client=fake_astro,
        clock=lambda: now_mono[0],
        sleep_fn=_fake_sleep,
    )

    polled_log: list[tuple[str, str | None]] = []

    async def _empty_poll(conn, creds, *, dex_override=None):
        polled_log.append((conn.exchange.value, dex_override))
        return (
            AccountMarginSnapshot(
                connection_id=conn.id,
                exchange=conn.exchange.value,
                account_label=conn.account_label,
                dex=dex_override,
                equity_usd=1000.0,
                cross_equity_usd=1000.0,
                maintenance_margin_usd=0.0,
                cross_mm_usd=0.0,
                mmr_usage_pct=0.0,
                status="ok",
                fetched_at=1_700_000_000.0,
                fetched_mono=now_mono[0],
            ),
            [],
        )

    svc._poll_single_target = _empty_poll  # type: ignore[method-assign]

    # 连续 3 拍空仓 -> CEX 切 120s，HL 切 180s
    for _ in range(3):
        await svc.run_once()
        now_mono[0] += 25.0

    bn_sched = svc._poll_states[("bn1", "")]
    hl_sched = svc._poll_states[("hl1", "main")]
    assert bn_sched.consecutive_empty_ticks == 3
    assert hl_sched.consecutive_empty_ticks == 3
    # 最近一次轮询时间 = now_mono[0] - 25.0
    last_t = now_mono[0] - 25.0
    assert bn_sched.next_poll_mono == pytest.approx(last_t + EMPTY_CEX_POLL_INTERVAL_SECONDS)
    assert hl_sched.next_poll_mono == pytest.approx(last_t + EMPTY_HL_POLL_INTERVAL_SECONDS)

    # 下一拍（仅过 25s < 120s）无持仓卡 -> 不触发网络请求
    polled_log.clear()
    await svc.run_once()
    assert polled_log == []

    # 一旦 Astro 出现 Binance + HL(xyz) 新持仓卡 -> 下一拍立刻唤醒回 20s，且 HL main 与 xyz 串行间隔 >= 1.5s
    astro_pairs.append(
        {
            "id": "card-hl-xyz",
            "name": "NVDA-NVDA",
            "type": "FF",
            "buyEx": "binance",
            "sellEx": "hl",
            "bHlDex": "xyz",
            "aExPosition": "10",
            "bExPosition": "10",
        }
    )
    sleeps.clear()
    await svc.run_once()
    assert ("binance", None) in polled_log
    assert ("hyperliquid", "xyz") in polled_log
    # 若同时查了多个 HL DEX，确认存在 >=1.5s 串行间隔（xyz 是新发现 DEX，main 仍在降频；强制查全部时 main+xyz 触发 1.5s 间隔）
    sleeps.clear()
    await svc.run_once(force_all=True)
    assert any(s >= 1.5 for s in sleeps)


# =====================================================================
# 5. Astro 卡片 6 元组实盘叠加、多账号取最险、SF 豁免、全仓禁标安全与理论回退
# =====================================================================


def _mk_market(exchange: str, symbol: str, raw_symbol: str, mark: float, *, market_type: MarketType = MarketType.FUTURE, dex: str | None = None) -> MarketSnapshot:
    return MarketSnapshot(
        symbol=symbol,
        base=symbol.replace("USDT", ""),
        exchange=exchange,
        market_type=market_type,
        bid=mark * 0.999,
        ask=mark * 1.001,
        mark_price=mark,
        index_price=mark,
        raw_symbol=raw_symbol,
        dex=dex,
        timestamp=datetime.now(UTC),
    )


def test_astro_card_projection_6tuple_live_multi_account_sf_exempt_and_theoretical_fallback() -> None:
    svc = LiquidationRiskMonitorService(account_connection_service=None)
    now_m = svc._clock()
    # 两个 Binance 账号同币同向：子户更险 (liq_dist=6.2%)，主户安全 (liq_dist=25%) -> 卡片必须命中子户！
    acct_safe = AccountMarginSnapshot(
        connection_id="bn_main", exchange="binance", account_label="BN主户",
        equity_usd=5000.0, cross_equity_usd=5000.0, maintenance_margin_usd=200.0, cross_mm_usd=200.0,
        mmr_usage_pct=4.0, status="ok", fetched_at=1_700_000_000.0, fetched_mono=now_m,
    )
    acct_risky = AccountMarginSnapshot(
        connection_id="bn_sub", exchange="binance", account_label="BN子户",
        equity_usd=1000.0, cross_equity_usd=1000.0, maintenance_margin_usd=300.0, cross_mm_usd=300.0,
        mmr_usage_pct=30.0, status="ok", fetched_at=1_700_000_000.0, fetched_mono=now_m,
    )
    acct_gc = AccountMarginSnapshot(
        connection_id="gc_main", exchange="gate_crossex", account_label="GC跨所主户",
        equity_usd=1000.0, cross_equity_usd=1000.0, maintenance_margin_usd=720.0, cross_mm_usd=720.0,
        mmr_usage_pct=72.0, status="ok", fetched_at=1_700_000_000.0, fetched_mono=now_m,
    )
    pos_bn_main = VenuePositionRisk(
        connection_id="bn_main", exchange="binance", sub_exchange="binance",
        raw_symbol="1000PEPEUSDT", canonical_base="PEPE", multiplier=1000.0, dex=None,
        side="long", margin_mode="isolated", qty=1000.0, mark_price=0.01, liq_price=0.0075,
        liq_dist_pct=25.0, notional_usd=1000.0, position_mmr_pct=2.0, account_label="BN主户",
    )
    pos_bn_sub = VenuePositionRisk(
        connection_id="bn_sub", exchange="binance", sub_exchange="binance",
        raw_symbol="1000PEPEUSDT", canonical_base="PEPE", multiplier=1000.0, dex=None,
        side="long", margin_mode="isolated", qty=1000.0, mark_price=0.01, liq_price=0.00938,
        liq_dist_pct=6.2, notional_usd=1000.0, position_mmr_pct=22.5, account_label="BN子户",
    )
    pos_gc_short = VenuePositionRisk(
        connection_id="gc_main", exchange="gate_crossex", sub_exchange="okx",
        raw_symbol="OKX_FUTURE_PEPE_USDT", canonical_base="PEPE", multiplier=1.0, dex=None,
        side="short", margin_mode="cross", qty=100000.0, mark_price=0.00001, liq_price=None,
        liq_dist_pct=None, notional_usd=1000.0, position_mmr_pct=25.0, account_label="GC跨所主户",
    )
    svc._account_snapshots = {("bn_main", ""): acct_safe, ("bn_sub", ""): acct_risky, ("gc_main", ""): acct_gc}
    svc._position_risks = {("bn_main", ""): [pos_bn_main], ("bn_sub", ""): [pos_bn_sub], ("gc_main", ""): [pos_gc_short]}
    svc._stress_results = {("gc_main", ""): compute_cross_stress(acct_gc, [pos_gc_short])}
    svc._rebuild_leg_index()

    mkt_a = _mk_market("binance", "1000PEPEUSDT", "1000PEPEUSDT", 0.01)
    mkt_b = _mk_market("okx", "PEPEUSDT", "PEPE-USDT-SWAP", 0.00001)
    pair = {
        "id": "c-pepe",
        "name": "1000PEPE-PEPE",
        "type": "FF",
        "buyEx": "binance",
        "sellEx": "gc-okx",
        "aExPosition": "1000",
        "bExPosition": "100000",
        "avgOpenAExPrice": "0.01",
        "avgOpenBExPrice": "0.00001",
        "leverage": "5",
        "status": True,
    }
    card = project_web_astro_card(
        pair,
        lambda leg: [mkt_a] if leg.exchange == "binance" else [mkt_b],
        liq_risk_monitor=svc,
    )
    assert card.risk.is_estimate is False
    assert card.risk.data_source == "live"
    assert card.risk.account_label_a == "BN子户"
    assert card.risk.liq_dist_pct_a == pytest.approx(6.2)
    assert card.risk.live_mmr_pct_a == pytest.approx(22.5)
    # 腿 B 是 GC 全仓共享无单仓强平价，绝不标 safe，由账户 MMR 72% 判 danger
    assert card.risk.liq_source_b == "live_cross_shared"
    assert card.risk.liq_px_b is None
    assert card.risk.account_mmr_pct_b == pytest.approx(72.0)
    assert card.risk.liq_level == "danger"
    assert card.risk.gc_stress_account_spread_pct is not None

    # SF 期现卡：买腿现货豁免，卖腿理论估暴涨 1.5x 触发膨胀警示与只读 Key 引导
    sf_spot = _mk_market("binance", "SOLUSDT", "SOLUSDT", 150.0, market_type=MarketType.SPOT)
    sf_fut = _mk_market("bybit", "SOLUSDT", "SOLUSDT", 150.0, market_type=MarketType.FUTURE)
    sf_pair = {
        "id": "c-sf",
        "name": "SOL-SOL",
        "type": "SF",
        "buyEx": "binance",
        "sellEx": "bybit",
        "aExPosition": "10",
        "bExPosition": "10",
        "avgOpenAExPrice": "100",
        "avgOpenBExPrice": "100",  # mark 150 / avg 100 = 1.5 >= 1.35
        "leverage": "3",
        "status": True,
    }
    sf_card = project_web_astro_card(
        sf_pair,
        lambda leg: [sf_spot] if leg.market_type == MarketType.SPOT else [sf_fut],
        liq_risk_monitor=svc,
    )
    assert sf_card.risk.liq_source_a == "spot_exempt"
    assert sf_card.risk.liq_px_a is None
    assert sf_card.risk.liq_source_b == "theoretical"
    assert sf_card.risk.is_estimate is True
    assert sf_card.risk.theoretical_price_inflation_warn is True
    assert sf_card.risk.theoretical_guide_note is not None


# =====================================================================
# 6. gate_crossex 非 CCXT provider + trade_availability 跳过 + API 零迁移测试
# =====================================================================


@pytest.mark.asyncio
async def test_gate_crossex_uses_non_ccxt_provider_and_trade_availability_skips() -> None:
    assert ("gate_crossex", MarketType.FUTURE) not in CCXT_CLIENTS
    assert ("gate_crossex", MarketType.SPOT) not in CCXT_CLIENTS

    with pytest.raises(ValueError, match="Gate CrossEx"):
        AccountConnectionWrite(
            exchange=AccountConnectionExchange.GATE_CROSSEX,
            account_label="GC",
            include_spot=True,
            include_futures=True,
            api_key="k",
            api_secret="s",
        )

    conn_svc = AccountConnectionService(
        repository=None,  # type: ignore[arg-type]
        master_key=Fernet.generate_key().decode(),
        dashboard_password="secret",
    )
    stored, creds = _stored_conn("gc_1", AccountConnectionExchange.GATE_CROSSEX, "GC主户")
    providers = conn_svc._build_providers(stored, creds)
    assert len(providers) == 1
    assert isinstance(providers[0], GateCrossExAccountPositionProvider)

    # trade_availability 显式跳过 gate_crossex
    ta_svc = TradeAvailabilityService(
        SnapshotStore(),
        [],
        None,  # type: ignore[arg-type]
        account_connection_service=conn_svc,
    )
    assert await ta_svc._get_readonly_credential_candidates("gate_crossex") == []
    await ta_svc.aclose()


def test_liq_risk_api_and_gate_crossex_connection_endpoints(tmp_path) -> None:
    app_settings = Settings(
        dashboard_totp_secret=TEST_TOTP_SECRET,
        dashboard_password="secret",
        dashboard_auth_disabled=False,
        account_credentials_master_key=Fernet.generate_key().decode(),
        database_url=f"sqlite:///{(tmp_path / 'liq_risk.db').as_posix()}",
    )
    hdrs = session_headers("secret")
    with TestClient(create_app(settings=app_settings, start_background_workers=False)) as client:
        # 1) 未鉴权 401
        assert client.get("/api/liq-risk/overview").status_code == 401
        assert client.put("/api/liq-risk/config", json={"enabled": False}).status_code == 401

        # 2) 创建 Gate CrossEx 连接
        created = client.post(
            "/api/account-connections",
            headers=hdrs,
            json={
                "exchange": "gate_crossex",
                "account_label": "GC实盘只读",
                "enabled": True,
                "include_spot": False,
                "include_futures": True,
                "api_key": "gc-key-1234",
                "api_secret": "gc-sec-5678",
            },
        )
        assert created.status_code == 201
        assert created.json()["exchange"] == "gate_crossex"
        assert "gc-sec-5678" not in created.text

        # 3) 初始 overview 默认配置对齐 D1 / D2
        ov = client.get("/api/liq-risk/overview", headers=hdrs)
        assert ov.status_code == 200
        body = ov.json()
        assert body["enabled"] is True
        assert body["is_muted"] is False
        assert body["config"]["theoretical_push_enabled"] is False
        assert body["config"]["mmr_p1_pct"] == 45.0
        assert body["config"]["mmr_p0_pct"] == 70.0
        assert body["config"]["mmr_critical_pct"] == 85.0

        # 4) 更新配置：一键静音 2h + 阈值非法 422 拦截
        bad = client.put("/api/liq-risk/config", headers=hdrs, json={"mmr_p1_pct": 80.0, "mmr_p0_pct": 70.0})
        assert bad.status_code == 422

        muted = client.put("/api/liq-risk/config", headers=hdrs, json={"mute_hours": 2})
        assert muted.status_code == 200
        assert muted.json()["is_muted"] is True

        unmuted = client.put("/api/liq-risk/config", headers=hdrs, json={"mute_hours": 0, "enabled": False})
        assert unmuted.status_code == 200
        assert unmuted.json()["is_muted"] is False
        assert unmuted.json()["enabled"] is False

    # 重启后验证 app_settings 零迁移持久化生效
    with TestClient(create_app(settings=app_settings, start_background_workers=False)) as client:
        ov2 = client.get("/api/liq-risk/overview", headers=hdrs)
        assert ov2.status_code == 200
        assert ov2.json()["enabled"] is False


def test_canonical_base_and_multiplier_aliases() -> None:
    assert extract_canonical_base_and_multiplier("BINANCE_FUTURE_1000PEPE_USDT") == ("PEPE", 1000.0)
    assert extract_canonical_base_and_multiplier("1000PEPEUSDT") == ("PEPE", 1000.0)
    assert extract_canonical_base_and_multiplier("kPEPE") == ("PEPE", 1000.0)
    assert extract_canonical_base_and_multiplier("1000PEPE-USDT-SWAP") == ("PEPE", 1000.0)
    assert extract_canonical_base_and_multiplier("HYPERLIQUID_FUTURE_xyz:NVDA_USDC") == ("NVDA", 1.0)
    assert extract_canonical_base_and_multiplier("1MPEPEUSDT") == ("PEPE", 1_000_000.0)


@pytest.mark.asyncio
async def test_stale_3tick_failure_sends_p1_interruption_notice_and_crossex_provider_reports_mmr() -> None:
    now_mono = [2000.0]
    notifier = _FakeNotifier()
    conn_pair = _stored_conn("gc_fail", AccountConnectionExchange.GATE_CROSSEX, "GC主户")

    class _ConnSvc:
        async def list_enabled_connections_with_credentials(self):
            return [conn_pair]

    svc = LiquidationRiskMonitorService(
        account_connection_service=_ConnSvc(),
        feishu_notifier=notifier,
        clock=lambda: now_mono[0],
    )

    async def _fail_poll(conn, creds, *, dex_override=None):
        return (
            AccountMarginSnapshot(
                connection_id=conn.id,
                exchange="gate_crossex",
                account_label=conn.account_label,
                status="error",
                error_message="模拟网络超时",
                fetched_at=1_700_000_000.0,
                fetched_mono=now_mono[0],
            ),
            [],
        )

    svc._poll_single_target = _fail_poll  # type: ignore[method-assign]

    # 连续 3 拍失败 -> 第 3 拍发出 1 次 P1 数据中断提醒
    for step in range(3):
        await svc.run_once(force_all=True)
        now_mono[0] += 20.0
        if step < 2:
            assert len(notifier.sent) == 0
        else:
            assert len(notifier.sent) == 1
            assert notifier.sent[-1]["kind"] == "price_watch"
            assert notifier.sent[-1]["level"] == "normal"
            assert "监控中断" in notifier.sent[-1]["text"]

    # GateCrossExAccountPositionProvider 直接通过纯 httpx 返回整户 MMR 与持仓
    def gc_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v4/crossex/accounts":
            return httpx.Response(
                200,
                json={
                    "account_mode": "CROSS_EXCHANGE",
                    "margin_balance": "1000",
                    "maintenance_margin": "350",
                    "maintenance_margin_rate": "2.8571",
                },
            )
        if request.url.path == "/api/v4/crossex/positions":
            return httpx.Response(
                200,
                json=[
                    {
                        "symbol": "BINANCE_FUTURE_BTC_USDT",
                        "exchange_type": "BINANCE",
                        "position_qty": "-0.1",
                        "position_side": "SHORT",
                        "margin_mode": "CROSS",
                        "entry_price": "60000",
                        "mark_price": "61000",
                        "position_value": "6100",
                        "upnl": "-100",
                    },
                    {
                        "symbol": "HYPERLIQUID_FUTURE_IO:OAI_USDC",
                        "exchange_type": "HYPERLIQUID",
                        "position_qty": "2.5",
                        "position_side": "LONG",
                        "margin_mode": "CROSS",
                        "entry_price": "1400",
                        "mark_price": "1410",
                        "position_value": "3525",
                        "upnl": "25",
                    },
                ],
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(gc_handler)) as client:
        provider = GateCrossExAccountPositionProvider(
            account_id="gate_crossex:gc1",
            account_label="GC只读",
            api_key="k",
            api_secret="s",
            client=client,
        )
        positions = await provider.fetch_positions()
        assert len(positions) == 2
        by_raw = {item.raw_symbol: item for item in positions}
        assert by_raw["BINANCE_FUTURE_BTC_USDT"].symbol == "BTCUSDT"
        assert by_raw["BINANCE_FUTURE_BTC_USDT"].dex is None
        assert by_raw["HYPERLIQUID_FUTURE_IO:OAI_USDC"].dex == "io"
        assert provider.last_test_summary is not None
        assert "35.0%" in provider.last_test_summary


# =====================================================================
# 7. 红队审计回归用例（P0-1 ~ P0-3, P1-1 ~ P1-3, P2-1）
# =====================================================================


@pytest.mark.asyncio
async def test_redteam_p0_1_position_subendpoint_errors_never_return_ok_empty() -> None:
    """P0-1: 任意交易所持仓子接口失败/非零业务码/非列表响应，绝不得伪装成 status='ok' + positions=[]。"""
    # 1) Bybit: USDT 持仓正常，但 USDC 持仓返回限频业务码 -> 整体必须判 rate_limited
    def bybit_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "wallet-balance" in url:
            return httpx.Response(200, json={"retCode": 0, "result": {"list": [{"totalMarginBalance": "1000", "totalMaintenanceMargin": "100", "accountMMRate": "0.1"}]}})
        if "settleCoin=USDC" in url:
            return httpx.Response(200, json={"retCode": 10006, "retMsg": "Too many visits"})
        return httpx.Response(200, json={"retCode": 0, "result": {"list": []}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(bybit_handler)) as client:
        snap, pos = await fetch_bybit_risk(
            client,
            connection_id="byb_err",
            account_label="Bybit",
            creds=AccountConnectionSecretPayload(api_key="k", api_secret="s"),
        )
    assert snap.status == "rate_limited"
    assert pos == []

    # 2) Bitget UTA: 账户成功但 UTA 持仓返回 HTTP 500 -> 必须报 error，严禁错误回退 Classic
    called_classic = False

    def bitget_handler(request: httpx.Request) -> httpx.Response:
        nonlocal called_classic
        if request.url.path == "/api/v3/account/assets":
            return httpx.Response(200, json={"code": "00000", "data": {"effEquity": "1000", "mmr": "100"}})
        if request.url.path == "/api/v3/position/current-position":
            return httpx.Response(500, json={"code": "50000", "msg": "internal error"})
        if request.url.path.startswith("/api/v2/"):
            called_classic = True
        return httpx.Response(200, json={"code": "00000", "data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(bitget_handler)) as client:
        snap_bg, pos_bg = await fetch_bitget_risk(
            client,
            connection_id="bg_uta_err",
            account_label="Bitget UTA",
            creds=AccountConnectionSecretPayload(api_key="k", api_secret="s", passphrase="p"),
        )
    assert snap_bg.status == "error"
    assert pos_bg == []
    assert called_classic is False

    # 3) OKX / Binance / Gate CrossEx / Hyperliquid 解析层非列表或错误码均返回非 ok
    okx_snap, _ = parse_okx_payloads(
        "okx1",
        "OKX",
        {"code": "0", "data": [{"totalEq": "1000", "mmr": "100", "mgnRatio": "10"}]},
        {"code": "50011", "msg": "rate limit", "data": []},
    )
    assert okx_snap.status == "rate_limited"

    bn_snap, _ = parse_binance_payloads(
        "bn1",
        "BN",
        {"totalMarginBalance": "1000", "totalMaintMargin": "100"},
        {"code": -1003, "msg": "too many requests"},
    )
    assert bn_snap.status == "rate_limited"

    gc_snap, _ = parse_gate_crossex_payloads(
        "gc1",
        "GC",
        {"account_mode": "CROSS_EXCHANGE", "margin_balance": "1000", "maintenance_margin": "100", "maintenance_margin_rate": "10"},
        {"error": "bad payload"},
    )
    assert gc_snap.status == "error"

    hl_snap, _ = parse_hyperliquid_clearinghouse(
        "hl1",
        "HL",
        "main",
        {"marginSummary": {"accountValue": "1000"}, "crossMarginSummary": {"accountValue": "1000"}},
    )
    assert hl_snap.status == "error"


@pytest.mark.asyncio
async def test_redteam_p0_2_and_p2_1_gate_unified_no_classic_fallback_and_classic_no_double_deduction() -> None:
    """P0-2: Gate 统一账户 /unified/accounts 失败严禁回退 CLASSIC_FUTURES 伪造 100% 极危；P2-1: 经典负浮亏不双扣。"""
    def unified_fail_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v4/futures/usdt/accounts":
            return httpx.Response(200, json={"total": "0", "enable_evolved_classic": True})
        if request.url.path == "/api/v4/futures/usdt/positions":
            return httpx.Response(
                200,
                json=[
                    {
                        "contract": "ETH_USDT",
                        "size": -10,
                        "margin_mode": "cross",
                        "leverage": "5",
                        "entry_price": "3000",
                        "mark_price": "3000",
                        "value": "3000",
                        "maintenance_rate": "0.01",
                    }
                ],
            )
        if request.url.path == "/api/v4/unified/accounts":
            return httpx.Response(503, json={"label": "SERVICE_UNAVAILABLE"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(unified_fail_handler)) as client:
        snap, pos = await fetch_gate_native_risk(
            client,
            connection_id="gt_u_fail",
            account_label="Gate统一户",
            creds=AccountConnectionSecretPayload(api_key="k", api_secret="s"),
        )
    assert snap.status == "error"
    assert snap.account_mode == "UNIFIED"
    assert pos == []

    # 显式 margin_mode='cross' 优先于 leverage='5'；经典合约逐仓负浮亏不双扣
    snap_cls, pos_cls = parse_gate_native_payloads(
        "gt_cls",
        "Gate经典",
        {"total": "1000", "unrealised_pnl": "-40"},  # margin_bal = 960（已扣逐仓 -40 浮亏）
        [
            {
                "contract": "BTC_USDT",
                "size": 10,
                "margin_mode": "cross",
                "leverage": "5",
                "mark_price": "60000",
                "value": "5000",
                "unrealised_pnl": "0",
                "maintenance_rate": "0.01",
            },
            {
                "contract": "SOL_USDT",
                "size": 10,
                "margin_mode": "isolated",
                "leverage": "5",
                "margin": "100",
                "mark_price": "100",
                "value": "500",
                "unrealised_pnl": "-40",  # 逐仓剩余权益 = 100 - 40 = 60
                "maintenance_rate": "0.01",
            },
        ],
    )
    assert snap_cls.status == "ok"
    assert snap_cls.isolated_reserve_usd == pytest.approx(60.0)
    # 960 - 60 = 900（而非错误双扣 960 - 100 = 860）
    assert snap_cls.cross_equity_usd == pytest.approx(900.0)
    btc_pos = next(p for p in pos_cls if p.raw_symbol == "BTC_USDT")
    assert btc_pos.margin_mode == "cross"


def test_redteam_p0_3_and_p1_1_gc_bankruptcy_dimensionless_iso_and_short_mmr_zero_fallback() -> None:
    """P0-3: GC 穿仓 margin_balance<=0 不误判 unit_mismatch；逐仓兜底无量纲+空头 1+mmr；P1-1: 新子所前缀与 0 MM 兜底。"""
    # 1) 穿仓态 margin_balance <= 0：必须返回 status="ok" + mmr_usage_pct=100.0 触发极危 P0
    snap_bankrupt, _ = parse_gate_crossex_payloads(
        "gc_b",
        "GC穿仓",
        {
            "account_mode": "CROSS_EXCHANGE",
            "margin_balance": "-50.0",
            "maintenance_margin": "200.0",
            "maintenance_margin_rate": "0",
        },
        [],
    )
    assert snap_bankrupt.status == "ok"
    assert snap_bankrupt.mmr_usage_pct == pytest.approx(100.0)

    # 2) 无量纲逐仓空头强平解算（ctVal=100 -> qty=10, mark=10, notional=10000，避免 buffer/qty 爆表）
    #    margin=1000, upnl=0, mm=1000 (mmr=0.1) -> buffer=0? 取 margin=1500, mm=500 (mmr=0.05) -> buffer=1000
    #    delta_ratio = 1000 / (10000 * 1.05) = 9.5238% -> liq_px = 10 * 1.095238 = 10.95238
    _, pos_list = parse_gate_crossex_payloads(
        "gc_iso",
        "GC逐仓",
        {
            "account_mode": "CROSS_EXCHANGE",
            "margin_balance": "3000.0",
            "maintenance_margin": "500.0",
            "maintenance_margin_rate": "6.0",
        },
        [
            {
                "symbol": "ASTER_FUTURE_ETH_USDT",
                "exchange_type": "ASTER",
                "position_qty": "-10",  # 张数 != 名义/mark
                "position_side": "SHORT",
                "margin_mode": "ISOLATED",
                "mark_price": "10.0",
                "position_value": "10000.0",
                "isolated_margin": "1500.0",
                "upnl": "0.0",
                "maintenance_margin": "500.0",
            },
            {
                "symbol": "HYPERLIQUID_FUTURE_NVDA_USDC",
                "exchange_type": "HYPERLIQUID",
                "tag": "xyz",
                "position_qty": "-5",
                "position_side": "SHORT",
                "margin_mode": "CROSS",
                "mark_price": "100.0",
                "position_value": "500.0",
                "maintenance_margin": "0",  # 模拟 0 占位
            },
        ],
    )
    aster_pos = next(p for p in pos_list if p.sub_exchange == "aster")
    assert aster_pos.canonical_base == "ETH"
    assert aster_pos.liq_dist_pct == pytest.approx(1000.0 / (10000.0 * 1.05) * 100.0, abs=0.02)
    assert aster_pos.liq_price == pytest.approx(10.0 * (1.0 + 1000.0 / (10000.0 * 1.05)), abs=0.002)

    hl_pos = next(p for p in pos_list if p.sub_exchange == "hyperliquid")
    assert hl_pos.dex == "xyz"
    assert hl_pos.canonical_base == "NVDA"

    # P1-1: 额外前缀提取 & position_mm_usd=0.0 必须回退保守 0.25 而非压成 0.0
    assert extract_canonical_base_and_multiplier("LIGHTER_FUTURE_SOL_USDT") == ("SOL", 1.0)
    assert extract_canonical_base_and_multiplier("RH_LIGHTER_FUTURE_BTC_USDT") == ("BTC", 1.0)
    acct = AccountMarginSnapshot(
        connection_id="gc_z",
        exchange="gate_crossex",
        account_label="GC",
        equity_usd=1000.0,
        cross_equity_usd=1000.0,
        maintenance_margin_usd=200.0,
        cross_mm_usd=200.0,
    )
    stress = compute_cross_stress(acct, [hl_pos])
    assert stress.weighted_short_mmr == pytest.approx(0.25)


@pytest.mark.asyncio
async def test_redteam_p1_2_hl_dex_infer_muted_recovery_exception_isolation_and_manual_refresh() -> None:
    """P1-2: HL 未填 HlDex 自动推断 xyz；静音期间恢复态静默提交；单账号异常隔离；manual_refresh 节流且不推进告警拍。"""
    now_mono = [3000.0]
    notifier = _FakeNotifier()
    bn_good = _stored_conn("bn_ok", AccountConnectionExchange.BINANCE, "BN正常")
    okx_boom = _stored_conn("okx_boom", AccountConnectionExchange.OKX, "OKX抛错")
    hl_conn = _stored_conn("hl_auto", AccountConnectionExchange.HYPERLIQUID, "HL主户", dex="main")

    class _ConnSvc:
        async def list_enabled_connections_with_credentials(self):
            return [bn_good, okx_boom, hl_conn]

    # SnapshotStore 里只有 xyz DEX 的 NVDAUSDT 合约，Astro 卡片未填 bHlDex
    store = SnapshotStore()
    store.set_markets([_mk_market("hyperliquid", "NVDAUSDT", "xyz:NVDA", 120.0, dex="xyz")])
    astro_pairs = [
        {
            "id": "card-no-hldex",
            "name": "NVDA",
            "type": "FF",
            "buyEx": "binance",
            "sellEx": "hl",
            "aExPosition": "10",
            "bExPosition": "10",
        }
    ]
    fake_astro = SimpleNamespace(config=SimpleNamespace(configured=True), _pairs_cache=astro_pairs)

    svc = LiquidationRiskMonitorService(
        account_connection_service=_ConnSvc(),
        snapshot_store=store,
        astro_client=fake_astro,
        feishu_notifier=notifier,
        clock=lambda: now_mono[0],
        hl_dex_gap_seconds=0.0,
    )

    poll_calls: list[tuple[str, str | None]] = []
    bn_dist = [6.0]  # P0 危险

    async def _poll(conn, creds, *, dex_override=None):
        poll_calls.append((conn.id, dex_override))
        if conn.id == "okx_boom":
            raise RuntimeError("boom unexpected")
        snap = AccountMarginSnapshot(
            connection_id=conn.id,
            exchange=conn.exchange.value,
            account_label=conn.account_label,
            dex=dex_override,
            equity_usd=1000.0,
            cross_equity_usd=1000.0,
            maintenance_margin_usd=100.0,
            cross_mm_usd=100.0,
            mmr_usage_pct=10.0,
            status="ok",
            fetched_at=1_700_000_000.0,
            fetched_mono=now_mono[0],
        )
        pos: list[VenuePositionRisk] = []
        if conn.id == "bn_ok":
            pos.append(
                VenuePositionRisk(
                    connection_id="bn_ok",
                    exchange="binance",
                    sub_exchange="binance",
                    raw_symbol="NVDAUSDT",
                    canonical_base="NVDA",
                    multiplier=1.0,
                    dex=None,
                    side="long",
                    margin_mode="isolated",
                    qty=10.0,
                    mark_price=120.0,
                    liq_price=120.0 * (1.0 - bn_dist[0] / 100.0),
                    liq_dist_pct=bn_dist[0],
                    notional_usd=1200.0,
                    account_label="BN正常",
                )
            )
        return snap, pos

    svc._poll_single_target = _poll  # type: ignore[method-assign]

    # 1) 单账号抛错隔离 + HL 未填 bHlDex 仍成功发现并轮询 xyz
    await svc.run_once(force_all=True)
    assert ("hl_auto", "xyz") in poll_calls
    assert svc._account_snapshots[("okx_boom", "")].status == "error"
    assert svc._account_snapshots[("bn_ok", "")].status == "ok"
    assert len(notifier.sent) == 0  # 第 1 拍 P0 未确认

    # 2) manual_refresh() 不推进告警拍数，且 5s 内节流不重复请求
    poll_calls.clear()
    await svc.manual_refresh()
    assert len(poll_calls) >= 1
    assert len(notifier.sent) == 0  # 严禁因手动刷新推进告警确认拍！
    poll_calls.clear()
    now_mono[0] += 2.0  # < 5s 节流窗
    await svc.manual_refresh()
    assert poll_calls == []

    # 3) 429 退避中的账户在 manual_refresh() 下不被穿透
    svc._account_snapshots[("okx_boom", "")] = AccountMarginSnapshot(
        connection_id="okx_boom",
        exchange="okx",
        account_label="OKX",
        status="rate_limited",
        fetched_at=1_700_000_000.0,
        fetched_mono=now_mono[0],
    )
    svc._poll_states[("okx_boom", "")].next_poll_mono = now_mono[0] + 60.0
    now_mono[0] += 10.0
    poll_calls.clear()
    await svc.manual_refresh()
    assert all(cid != "okx_boom" for cid, _ in poll_calls)

    # 4) 第 2 拍正式 run_once 发出 BN P0，随后开启静音 + 连续 3 拍恢复 -> 静默清零 active_level，解禁后不发假消警
    now_mono[0] += 20.0
    await svc.run_once(force_all=True)
    assert any("NVDAUSDT" in m["text"] and m["level"] == "urgent" for m in notifier.sent)
    sent_before_mute = len(notifier.sent)
    pos_key = "pos:bn_ok::NVDAUSDT:long"
    assert svc._alert_states[pos_key].active_level == 2

    await svc.update_config(LiqRiskConfigUpdateRequest(mute_hours=2.0))
    bn_dist[0] = 30.0  # 恢复安全
    for _ in range(3):
        now_mono[0] += 20.0
        await svc.run_once(force_all=True)
    assert len(notifier.sent) == sent_before_mute  # 静音期间不推消息
    assert svc._alert_states[pos_key].active_level == 0  # 恢复态已静默提交清零

    # 解除静音后再跑 1 拍安全 -> 不会诈尸发送历史消警（okx_boom 持续报错可正常发监控中断，但 NVDAUSDT 绝不发消警）
    await svc.update_config(LiqRiskConfigUpdateRequest(mute_hours=0.0))
    now_mono[0] += 20.0
    await svc.run_once(force_all=True)
    assert not any("消警" in m["text"] for m in notifier.sent)


@pytest.mark.asyncio
async def test_redteam_p1_3_dynamic_thresholds_isolated_mmr_fallback_and_theoretical_push_toggle() -> None:
    """P1-3: 卡片投影对齐动态配置阈值 + 纯逐仓回显单仓 MMR + theoretical_push_enabled 开关真实生效。"""
    now_mono = [4000.0]
    notifier = _FakeNotifier()
    store = SnapshotStore()
    mkt_a = _mk_market("binance", "SOLUSDT", "SOLUSDT", 100.0)
    mkt_b = _mk_market("bybit", "SOLUSDT", "SOLUSDT", 114.0)  # avg 100, lev 5 -> short liq=119, dist=(119-114)/114=4.39% (P0)
    store.set_markets([mkt_a, mkt_b])

    pair = {
        "id": "card-sol",
        "name": "SOL",
        "type": "FF",
        "buyEx": "binance",
        "sellEx": "bybit",
        "aExPosition": "10",
        "bExPosition": "10",
        "avgOpenAExPrice": "100",
        "avgOpenBExPrice": "100",
        "leverage": "5",
        "status": True,
    }
    fake_astro = SimpleNamespace(config=SimpleNamespace(configured=True), _pairs_cache=[pair])
    svc = LiquidationRiskMonitorService(
        account_connection_service=None,
        snapshot_store=store,
        astro_client=fake_astro,
        feishu_notifier=notifier,
        clock=lambda: now_mono[0],
    )

    # 1) 默认 theoretical_push_enabled=False -> 连续 3 拍理论危险均不推送
    for _ in range(3):
        await svc.run_once(force_all=True)
        now_mono[0] += 20.0
    assert len(notifier.sent) == 0

    # 2) 用户显式开启 theoretical_push_enabled=True -> 连续 2 拍确认发出理论 P0 提醒
    await svc.update_config(LiqRiskConfigUpdateRequest(theoretical_push_enabled=True))
    await svc.run_once(force_all=True)
    assert len(notifier.sent) == 0  # 第 1 拍未确认
    now_mono[0] += 20.0
    await svc.run_once(force_all=True)
    assert len(notifier.sent) == 1
    assert notifier.sent[-1]["kind"] == "card_control"
    assert notifier.sent[-1]["level"] == "urgent"
    assert "理论强平" in notifier.sent[-1]["text"]

    # 3) 卡片投影：纯逐仓账户 acct.mmr_usage_pct=0.0 时应回显单仓 MMR，且动态配置阈值生效
    await svc.update_config(
        LiqRiskConfigUpdateRequest(liq_dist_critical_pct=5.0, liq_dist_p0_pct=12.0, liq_dist_p1_pct=20.0)
    )
    acct_iso_hl = AccountMarginSnapshot(
        connection_id="hl_iso",
        exchange="binance",
        account_label="纯逐仓户",
        equity_usd=500.0,
        cross_equity_usd=0.0,
        maintenance_margin_usd=0.0,
        cross_mm_usd=0.0,
        mmr_usage_pct=0.0,
        status="ok",
        fetched_at=1_700_000_000.0,
        fetched_mono=now_mono[0],
    )
    pos_iso = VenuePositionRisk(
        connection_id="hl_iso",
        exchange="binance",
        sub_exchange="binance",
        raw_symbol="SOLUSDT",
        canonical_base="SOL",
        multiplier=1.0,
        dex=None,
        side="long",
        margin_mode="isolated",
        qty=10.0,
        mark_price=100.0,
        liq_price=89.0,
        liq_dist_pct=11.0,  # 默认阈值 8% 下仅 warn，但在自定义 liq_dist_p0_pct=12% 下应判 danger！
        notional_usd=1000.0,
        position_mmr_pct=21.5,
        account_label="纯逐仓户",
    )
    svc._account_snapshots = {("hl_iso", ""): acct_iso_hl}
    svc._position_risks = {("hl_iso", ""): [pos_iso]}
    svc._rebuild_leg_index()

    card = project_web_astro_card(
        pair,
        lambda leg: [mkt_a] if leg.exchange == "binance" else [mkt_b],
        liq_risk_monitor=svc,
    )
    assert card.risk.liq_source_a == "live"
    assert card.risk.est_margin_usage_pct_a == pytest.approx(21.5)  # 纯逐仓回显单仓 MMR 而非 0.0%
    assert card.risk.liq_level == "danger"  # 命中动态 liq_dist_p0_pct=12%
    # 理论回退腿 B（dist=4.39%）同样对齐动态 monitor.config 阈值，且 card_short_mmr=0.0 不绕过 0.25 兜底
    acct_gc_z = AccountMarginSnapshot(
        connection_id="gc_z2",
        exchange="gate_crossex",
        account_label="GC",
        equity_usd=1000.0,
        cross_equity_usd=1000.0,
        maintenance_margin_usd=200.0,
        cross_mm_usd=200.0,
    )
    stress_z = compute_cross_stress(
        acct_gc_z,
        [
            VenuePositionRisk(
                connection_id="gc_z2",
                exchange="gate_crossex",
                sub_exchange="binance",
                raw_symbol="BINANCE_FUTURE_SOL_USDT",
                canonical_base="SOL",
                multiplier=1.0,
                dex=None,
                side="short",
                margin_mode="cross",
                qty=10.0,
                notional_usd=1000.0,
                position_mm_usd=0.0,
                position_mmr_pct=0.0,
            )
        ],
    )
    assert compute_card_isolated_spread_limit(stress_z, 1000.0, card_short_mmr=0.0) == pytest.approx(
        800.0 / (1000.0 * 1.25) * 100.0, abs=0.02
    )


@pytest.mark.asyncio
async def test_redteam_r2_bitget_bybit_fallbacks_manual_refresh_starvation_hl_retention_and_theo_handoff() -> None:
    """第 2 轮红队复核回归：Bitget/Bybit 错误禁回退空账户、manual_refresh 不饿死告警、HL 残仓/消警留存与理论推送无假消警。"""
    # 1) Bitget UTA 返回 HTTP 500 或 40005 鉴权码严禁回退 Classic v2
    classic_called = False

    def bg_500_handler(request: httpx.Request) -> httpx.Response:
        nonlocal classic_called
        if request.url.path.startswith("/api/v2/"):
            classic_called = True
            return httpx.Response(200, json={"code": "00000", "data": []})
        return httpx.Response(500, json={"code": "50000", "msg": "server error"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(bg_500_handler)) as client:
        snap_bg, _ = await fetch_bitget_risk(
            client,
            connection_id="bg500",
            account_label="Bitget",
            creds=AccountConnectionSecretPayload(api_key="k", api_secret="s", passphrase="p"),
        )
    assert snap_bg.status == "error"
    assert classic_called is False

    # 2) Bybit UNIFIED 500 禁回退 CONTRACT；UNIFIED 空列表 + CONTRACT 空列表返回 error 而非 status="ok", mmr=None
    def byb_empty_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"retCode": 0, "result": {"list": []}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(byb_empty_handler)) as client:
        snap_byb, _ = await fetch_bybit_risk(
            client,
            connection_id="byb_empty",
            account_label="Bybit",
            creds=AccountConnectionSecretPayload(api_key="k", api_secret="s"),
        )
    assert snap_byb.status == "error"

    # 3) manual_refresh() 在单调时钟 < 5s 首次即可执行，且不推迟 next_poll_mono 饿死后台告警
    now_mono = [1.0]
    notifier = _FakeNotifier()
    bn_conn = _stored_conn("bn_starve", AccountConnectionExchange.BINANCE, "BN")
    hl_conn = _stored_conn("hl_ret", AccountConnectionExchange.HYPERLIQUID, "HL", dex="main")

    class _ConnSvc:
        async def list_enabled_connections_with_credentials(self):
            return [bn_conn, hl_conn]

    store = SnapshotStore()
    store.set_markets([_mk_market("hyperliquid", "NVDAUSDT", "xyz:NVDA", 100.0, dex="xyz")])
    astro_pairs: list[dict[str, Any]] = [
        {
            "id": "card-hl-ret",
            "name": "NVDA",
            "type": "FF",
            "buyEx": "binance",
            "sellEx": "hl",
            "aExPosition": "10",
            "bExPosition": "10",
        }
    ]
    fake_astro = SimpleNamespace(config=SimpleNamespace(configured=True), _pairs_cache=astro_pairs)
    svc = LiquidationRiskMonitorService(
        account_connection_service=_ConnSvc(),
        snapshot_store=store,
        astro_client=fake_astro,
        feishu_notifier=notifier,
        clock=lambda: now_mono[0],
        hl_dex_gap_seconds=0.0,
    )

    hl_xyz_has_pos = [True]
    hl_xyz_dist = [3.0]  # 极危直通 P0
    polled_dexes: list[str | None] = []

    async def _poll(conn, creds, *, dex_override=None):
        if conn.id == "hl_ret":
            polled_dexes.append(dex_override)
        snap = AccountMarginSnapshot(
            connection_id=conn.id,
            exchange=conn.exchange.value,
            account_label=conn.account_label,
            dex=dex_override,
            equity_usd=1000.0,
            cross_equity_usd=1000.0,
            maintenance_margin_usd=100.0,
            cross_mm_usd=100.0,
            mmr_usage_pct=10.0,
            status="ok",
            fetched_at=1_700_000_000.0,
            fetched_mono=now_mono[0],
        )
        pos: list[VenuePositionRisk] = []
        if conn.id == "hl_ret" and dex_override == "xyz" and hl_xyz_has_pos[0]:
            pos.append(
                VenuePositionRisk(
                    connection_id="hl_ret",
                    exchange="hyperliquid",
                    sub_exchange="hyperliquid",
                    raw_symbol="xyz:NVDA",
                    canonical_base="NVDA",
                    multiplier=1.0,
                    dex="xyz",
                    side="short",
                    margin_mode="isolated",
                    qty=10.0,
                    mark_price=100.0,
                    liq_price=100.0 * (1.0 + hl_xyz_dist[0] / 100.0),
                    liq_dist_pct=hl_xyz_dist[0],
                    notional_usd=1000.0,
                    account_label="HL",
                )
            )
        return snap, pos

    svc._poll_single_target = _poll  # type: ignore[method-assign]

    # 3a) 首次 manual_refresh 在 clock=1.0 放行，且不推迟 next_poll_mono（后台下一拍立即评估极危直通 P0）
    await svc.manual_refresh()
    assert len(notifier.sent) == 0
    assert svc._poll_states[("hl_ret", "xyz")].next_poll_mono == 0.0
    now_mono[0] += 1.0
    await svc.run_once()  # 后台常规 run_once（非 force_all）未被饿死，立刻命中极危直通 P0！
    assert len(notifier.sent) == 1
    assert "极危直通" in notifier.sent[-1]["text"]

    # 3b) 删除 Astro 卡片后，只要 HL xyz 仍有残仓或活跃 P0 未消警，必须继续轮询 xyz 并走完 3 拍消警
    astro_pairs.clear()
    now_mono[0] += 25.0
    polled_dexes.clear()
    await svc.run_once()
    assert "xyz" in polled_dexes  # 残仓仍在，严禁失明

    # 平仓归零后仍保留 xyz 走完 3 拍消警
    hl_xyz_has_pos[0] = False
    for _ in range(3):
        now_mono[0] += 25.0
        await svc.run_once()
    assert any("已平仓归零" in m["text"] for m in notifier.sent)

    # 4) 理论推送：缺行情不误消警、新绑实盘静默移交不发假“已平仓归零”、删光最后一张卡正常 3 拍消警
    theo_notifier = _FakeNotifier()
    theo_store = SnapshotStore()
    theo_store.set_markets([_mk_market("bybit", "SOLUSDT", "SOLUSDT", 115.0)])  # dist=(119-115)/115=3.48% 极危
    theo_pairs: list[dict[str, Any]] = [
        {
            "id": "card-t1",
            "name": "SOL",
            "type": "FF",
            "buyEx": "binance",
            "sellEx": "bybit",
            "aExPosition": "0",
            "bExPosition": "10",
            "avgOpenBExPrice": "100",
            "leverage": "5",
        }
    ]
    theo_svc = LiquidationRiskMonitorService(
        account_connection_service=None,
        snapshot_store=theo_store,
        astro_client=SimpleNamespace(config=SimpleNamespace(configured=True), _pairs_cache=theo_pairs),
        feishu_notifier=theo_notifier,
        clock=lambda: now_mono[0],
    )
    await theo_svc.update_config(LiqRiskConfigUpdateRequest(theoretical_push_enabled=True))
    await theo_svc.run_once(force_all=True)
    assert len(theo_notifier.sent) == 1
    assert "极危理论估" in theo_notifier.sent[-1]["text"]

    # 4a) 临时缺行情 4 拍 -> 严禁发“已平仓归零”假消警
    theo_store.set_markets([])
    for _ in range(4):
        now_mono[0] += 25.0
        await theo_svc.run_once(force_all=True)
    assert len(theo_notifier.sent) == 1

    # 4b) 删光最后一张卡（_latest_astro_pairs=[]）-> 3 拍后正常发理论消警
    theo_pairs.clear()
    for _ in range(3):
        now_mono[0] += 25.0
        await theo_svc.run_once(force_all=True)
    assert len(theo_notifier.sent) == 2
    assert "已平仓归零" in theo_notifier.sent[-1]["text"]



