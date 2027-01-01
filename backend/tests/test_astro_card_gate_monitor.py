"""已建 Astro 卡片自动开仓门禁与 Gate CrossEx 实盘只读体检巡检测试套件。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
import hmac
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.main import create_app
from app.models.account_connection import (
    AccountConnectionExchange,
    AccountConnectionSecretPayload,
    StoredAccountConnection,
)
from app.models.market import MarketSnapshot, MarketType
from app.models.web_astro_cards import WebAstroCard
from app.runtime.cache_census import SERVICE_PATHS, _path
from app.services.astro_card_gate_monitor import (
    AstroCardGateMonitor,
    CROSSEX_ACCOUNTS_PATH,
    CROSSEX_LEVERAGE_PATH,
    CROSSEX_MARGIN_MODE_PATH,
    CROSSEX_POSITIONS_PATH,
    CROSSEX_RISK_LIMITS_PATH,
    CROSSEX_SYMBOLS_PATH,
    GateCrossExClientError,
    format_card_gate_alert_message,
    gate_v4_sign,
    resolve_crossex_symbol_candidates,
    snapshot_key_for_pair,
)
from app.services.exchange_open_gate import (
    CODE_PRICE_LIMIT_BLOCKED,
    CODE_PUBLIC_AVAILABLE,
    CODE_PUBLIC_RESTRICTED,
    ContractOpenRule,
    ExchangeOpenGateIndex,
    LivePriceLimitSnapshot,
    evaluate_rule_close_gate,
)
from app.services.feishu import FeishuConfig, FeishuNotifier, _event_text
from app.services.mobile_summary import Leg
from app.services.snapshot_store import SnapshotStore
from auth_helpers import TEST_TOTP_SECRET, seed_sessions, session_headers

pytestmark = pytest.mark.anyio


def _mk_market(
    exchange: str,
    symbol: str,
    raw_symbol: str,
    *,
    market_type: MarketType = MarketType.FUTURE,
    bid: float = 0.11,
    ask: float = 0.1102,
    mark: float | None = None,
    index: float | None = None,
    dex: str | None = None,
    mult: float = 1.0,
    orig_quote: str | None = None,
    fx_rate: float = 1.0,
    fx_src: str | None = None,
) -> MarketSnapshot:
    now = datetime.now(UTC)
    return MarketSnapshot(
        exchange=exchange,
        market_type=market_type,
        symbol=symbol,
        raw_symbol=raw_symbol,
        base=symbol.removesuffix("USDT").removesuffix("USDC"),
        quote="USDT",
        bid=bid,
        ask=ask,
        mark_price=mark if mark is not None else (bid + ask) / 2.0,
        index_price=index if index is not None else (bid + ask) / 2.0,
        dex=dex,
        symbol_alias_price_multiplier=mult,
        original_quote_currency=orig_quote,
        quote_conversion_rate=fx_rate,
        quote_conversion_source=fx_src,
        timestamp=now,
    )


def _mk_pair(
    *,
    card_id: str = "card-1",
    name: str = "INIT",
    pair_type: str = "FF",
    buy_ex: str = "gc-okx",
    sell_ex: str = "gc-bybit",
    status: bool = True,
    disable_open: bool = False,
    disable_close: bool = False,
    open_position: str = "0.02",
    close_position: str = "0.005",
    leverage: str = "1",
    max_trade: str = "3000",
    max_notional: str = "30",
    qty_a: float = 0.0,
    qty_b: float = 0.0,
    a_hl_dex: str | None = None,
    b_hl_dex: str | None = None,
) -> dict:
    pair: dict = {
        "id": card_id,
        "name": name,
        "type": pair_type,
        "buyEx": buy_ex,
        "sellEx": sell_ex,
        "status": status,
        "disableOpen": disable_open,
        "disableClose": disable_close,
        "openPosition": open_position,
        "closePosition": close_position,
        "leverage": leverage,
        "maxTradeUSDT": max_trade,
        "minNotional": "20",
        "maxNotional": max_notional,
        "aExPosition": str(qty_a),
        "bExPosition": str(qty_b),
        "avgOpenAExPrice": "0.11" if qty_a else "0",
        "avgOpenBExPrice": "0.12" if qty_b else "0",
    }
    if a_hl_dex:
        pair["aHlDex"] = a_hl_dex
    if b_hl_dex:
        pair["bHlDex"] = b_hl_dex
    return pair


def _mk_state(
    *,
    pairs: list[dict],
    markets: list[MarketSnapshot],
    settings: Settings | None = None,
    open_gate: ExchangeOpenGateIndex | None = None,
    notifier: Any | None = None,
    account_connection_service: Any | None = None,
) -> SimpleNamespace:
    store = SnapshotStore()
    store.set_markets(markets)
    astro_client = SimpleNamespace(
        configured=True,
        list_pairs_cached=AsyncMock(return_value=pairs),
    )
    return SimpleNamespace(
        settings=settings or Settings(),
        snapshot_store=store,
        astro_client=astro_client,
        exchange_open_gate=open_gate or ExchangeOpenGateIndex(),
        feishu_notifier=notifier,
        account_connection_service=account_connection_service,
        settings_repo=None,
    )


def _mk_notifier() -> SimpleNamespace:
    sent: list[dict] = []

    async def _send(text: str, *, kind=None, symbol=None, level="normal", record_timeout=3.0) -> bool:
        sent.append({"text": text, "kind": kind, "symbol": symbol, "level": level})
        return True

    return SimpleNamespace(can_send_text=True, send_text_confirmed=AsyncMock(side_effect=_send), sent=sent)


def test_gate_v4_sign_and_128_char_hex_redaction():
    """验证 Gate v4 HMAC-SHA512 精确向量与 128 位签名脱敏。"""
    secret = "test-gate-secret-xyz"
    ts = "1797923600"
    sig = gate_v4_sign(secret, "GET", CROSSEX_LEVERAGE_PATH, "symbols=OKX_FUTURE_INIT_USDT", "", ts)
    body_hash = hashlib.sha512(b"").hexdigest()
    expected = hmac.new(
        secret.encode(),
        f"GET\n{CROSSEX_LEVERAGE_PATH}\nsymbols=OKX_FUTURE_INIT_USDT\n{body_hash}\n{ts}".encode(),
        hashlib.sha512,
    ).hexdigest()
    assert sig == expected
    assert len(sig) == 128

    redacted = _event_text(f"调试签名 {sig} 和密钥 {secret}", (secret,))
    assert sig not in redacted
    assert secret not in redacted
    assert "[已隐藏]" in redacted


def test_resolve_crossex_symbol_candidates_heterogeneous_formats():
    """验证 P0-1：各所异构 raw_symbol 剥离、1000x 保留、HL HIP-3 tag 与未知交易所处理。"""
    okx_m = _mk_market("okx", "INITUSDT", "INIT-USDT-SWAP")
    st, cands, dex = resolve_crossex_symbol_candidates(Leg("okx", MarketType.FUTURE, "INIT", ""), okx_m)
    assert st == "ok" and cands == ["OKX_FUTURE_INIT_USDT"] and dex is None

    okx_spot = _mk_market("okx", "INITUSDT", "INIT-USDT", market_type=MarketType.SPOT)
    st, cands, _ = resolve_crossex_symbol_candidates(Leg("okx", MarketType.SPOT, "INIT", ""), okx_spot)
    assert st == "ok" and cands == ["OKX_SPOT_INIT_USDT"]

    gate_m = _mk_market("gate", "INITUSDT", "INIT_USDT")
    st, cands, _ = resolve_crossex_symbol_candidates(Leg("gate", MarketType.FUTURE, "INIT", ""), gate_m)
    assert st == "ok" and cands == ["GATE_FUTURE_INIT_USDT"]

    bn_1000 = _mk_market("binance", "PEPEUSDT", "1000PEPEUSDT", mult=0.001)
    st, cands, _ = resolve_crossex_symbol_candidates(Leg("binance", MarketType.FUTURE, "PEPE", ""), bn_1000)
    assert st == "ok" and cands == ["BINANCE_FUTURE_1000PEPE_USDT"]

    hl_hip3 = _mk_market("hyperliquid", "TSLAUSDT", "xyz:TSLA", dex="xyz")
    st, cands, dex = resolve_crossex_symbol_candidates(Leg("hyperliquid", MarketType.FUTURE, "TSLA", "xyz"), hl_hip3)
    assert st == "ok" and dex == "xyz"
    assert cands[0] == "HYPERLIQUID_FUTURE_xyz:TSLA_USDC"
    assert "HYPERLIQUID_FUTURE_TSLA_USDC" in cands

    st, cands, _ = resolve_crossex_symbol_candidates(Leg("bitget", MarketType.FUTURE, "INIT", ""), None)
    assert st == "unsupported_venue" and cands == []

    # P1-3 回归：market=None 时 legs_for(pair) 的 leg.symbol 已带 USDT/USDC 后缀，严禁拼双后缀
    st, cands, _ = resolve_crossex_symbol_candidates(Leg("okx", MarketType.FUTURE, "INITUSDT", ""), None)
    assert st == "ok" and cands == ["OKX_FUTURE_INIT_USDT"]
    st, cands, dex = resolve_crossex_symbol_candidates(Leg("hyperliquid", MarketType.FUTURE, "TSLAUSDT", "xyz"), None)
    assert st == "ok" and dex == "xyz" and cands[0] == "HYPERLIQUID_FUTURE_xyz:TSLA_USDC"


def test_evaluate_close_leg_allows_reduce_only_and_checks_price_limit_with_multiplier():
    """验证 P0-4：平仓专用门禁绝不把 force_reduce_only/OI触顶 反报成禁平仓，且 1000x 空间精确。"""
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    reduce_only_rule = ContractOpenRule(
        exchange="okx",
        market_type="future",
        raw_symbol="1000PEPE-USDT-SWAP",
        status="live",
        trading=True,
        buy_allowed=True,
        sell_allowed=True,
        source="OKX",
        observed_at_ms=now_ms,
        force_reduce_only=True,
        at_oi_cap=True,
        delist_cutoff_ms=now_ms + 30 * 60 * 1000,
    )
    # 1000x 币：原始盘口 10.0，归一化 0.01，sellLmt 原始 9.5 -> 归一化 0.0095，余量 5% 安全
    safe_probe = LivePriceLimitSnapshot(
        buy_limit=11.0,
        sell_limit=9.5,
        oi_ratio_pct=99.5,
        at_oi_cap=True,
        source="OKX price-limit",
        observed_at_ms=now_ms,
        authoritative=True,
    )
    verdict_ok = evaluate_rule_close_gate(
        exchange="okx",
        market_type=MarketType.FUTURE,
        raw_symbol="1000PEPE-USDT-SWAP",
        side="sell",
        rule=reduce_only_rule,
        reference_price=0.01,
        live_probe=safe_probe,
        price_multiplier=0.001,
        now_ms=now_ms,
    )
    assert verdict_ok.state == "available"
    assert verdict_ok.reason_code == CODE_PUBLIC_AVAILABLE
    assert verdict_ok.headroom_pct == pytest.approx(5.0, abs=0.05)

    # 同一张 reduce_only 持仓卡若平仓方向撞 sellLmt 墙（余量 0.2% <= 0.5%），仍准确阻断
    wall_probe = LivePriceLimitSnapshot(
        buy_limit=11.0,
        sell_limit=9.98,
        oi_ratio_pct=99.5,
        at_oi_cap=True,
        source="OKX price-limit",
        observed_at_ms=now_ms,
        authoritative=True,
    )
    verdict_wall = evaluate_rule_close_gate(
        exchange="okx",
        market_type=MarketType.FUTURE,
        raw_symbol="1000PEPE-USDT-SWAP",
        side="sell",
        rule=reduce_only_rule,
        reference_price=0.01,
        live_probe=wall_probe,
        price_multiplier=0.001,
        now_ms=now_ms,
    )
    assert verdict_wall.state == "blocked"
    assert verdict_wall.reason_code == CODE_PRICE_LIMIT_BLOCKED

    # 合约彻底停盘（trading=False）则准确报 CODE_PUBLIC_RESTRICTED
    halted_rule = ContractOpenRule(
        exchange="okx",
        market_type="future",
        raw_symbol="1000PEPE-USDT-SWAP",
        status="suspend",
        trading=False,
        buy_allowed=False,
        sell_allowed=False,
        source="OKX",
        observed_at_ms=now_ms,
    )
    verdict_halt = evaluate_rule_close_gate(
        exchange="okx",
        market_type=MarketType.FUTURE,
        raw_symbol="1000PEPE-USDT-SWAP",
        side="sell",
        rule=halted_rule,
        reference_price=0.01,
        now_ms=now_ms,
    )
    assert verdict_halt.state == "blocked"
    assert verdict_halt.reason_code == CODE_PUBLIC_RESTRICTED


async def test_real_init_incident_l1_l2_live_checkup_and_multi_tier_limits():
    """复现今日实盘 OKX_FUTURE_INIT_USDT 案例 + 验证多档位 risk_limits + 4 个实盘只读体检接口。"""
    t = [100.0]  # 越过 45s 冷启动期
    seen_queries: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        qs = str(request.url.query, "utf-8") if isinstance(request.url.query, bytes) else str(request.url.query)
        seen_queries.append((path, qs))
        if path == CROSSEX_SYMBOLS_PATH:
            return httpx.Response(
                200,
                json=[
                    {
                        "symbol": "OKX_FUTURE_INIT_USDT",
                        "exchange_type": "OKX",
                        "business_type": "FUTURE",
                        "state": "live",
                        "support_cross": "true",
                        "default_leverage": "2",
                        "delist_time": "0",
                        "tag": "",
                    },
                    {
                        "symbol": "BYBIT_FUTURE_INIT_USDT",
                        "exchange_type": "BYBIT",
                        "business_type": "FUTURE",
                        "state": "live",
                        "support_cross": "true",
                        "default_leverage": "2",
                        "delist_time": "0",
                        "tag": "",
                    },
                ],
            )
        if path == CROSSEX_RISK_LIMITS_PATH:
            return httpx.Response(
                200,
                json=[
                    {
                        "symbol": "OKX_FUTURE_INIT_USDT",
                        "tiers": [
                            {
                                "tier": "1",
                                "min_risk_limit_value": "0",
                                "max_risk_limit_value": "252877",
                                "leverage_max": "2",
                                "maintenance_rate": "0.285",
                            }
                        ],
                    },
                    {
                        "symbol": "BYBIT_FUTURE_INIT_USDT",
                        "tiers": [
                            {
                                "tier": "1",
                                "min_risk_limit_value": "0",
                                "max_risk_limit_value": "10000",
                                "leverage_max": "10",
                                "maintenance_rate": "0.02",
                            },
                            {
                                "tier": "2",
                                "min_risk_limit_value": "10000",
                                "max_risk_limit_value": "50000",
                                "leverage_max": "5",
                                "maintenance_rate": "0.05",
                            },
                        ],
                    },
                ],
            )
        if path == CROSSEX_ACCOUNTS_PATH:
            assert request.headers.get("KEY") == "my-ro-key-1234"
            assert len(request.headers.get("SIGN", "")) == 128
            return httpx.Response(
                200,
                json={
                    "account_mode": "CROSS_EXCHANGE",
                    "position_mode": "DUAL",
                    "margin_balance": "1200.00",
                    "maintenance_margin": "1000.00",
                    "maintenance_margin_rate": "1.20",
                    "available_margin": "200.00",
                },
            )
        if path == CROSSEX_POSITIONS_PATH:
            return httpx.Response(
                200,
                json=[
                    {
                        "symbol": "BYBIT_FUTURE_INIT_USDT",
                        "position_side": "SHORT",
                        "position_qty": "200000",
                        "mark_price": "0.12",
                        "leverage": "6",
                        "margin_mode": "ISOLATED",
                        "liq_price": "0.18",
                        "upnl": "-12.5",
                    }
                ],
            )
        if path == CROSSEX_LEVERAGE_PATH:
            assert "symbols=" in qs
            return httpx.Response(200, json={"OKX_FUTURE_INIT_USDT": "5", "BYBIT_FUTURE_INIT_USDT": "6"})
        if path == CROSSEX_MARGIN_MODE_PATH:
            return httpx.Response(200, json={"OKX_FUTURE_INIT_USDT": "CROSS"})
        return httpx.Response(404)

    pair = _mk_pair(card_id="init-card", name="INIT", leverage="1", max_trade="3000")
    markets = [
        _mk_market("okx", "INITUSDT", "INIT-USDT-SWAP", bid=0.11, ask=0.1102),
        _mk_market("bybit", "INITUSDT", "INITUSDT", bid=0.124, ask=0.1242),
    ]
    notifier = _mk_notifier()
    settings = Settings(
        gate_crossex_readonly_api_key="my-ro-key-1234",
        gate_crossex_readonly_api_secret="my-ro-secret-9999",
    )
    open_gate = ExchangeOpenGateIndex()
    open_gate.probe_leg_live = create_autospec(open_gate.probe_leg_live, side_effect=AsyncMock(return_value=None))
    state = _mk_state(pairs=[pair], markets=markets, settings=settings, open_gate=open_gate, notifier=notifier)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monitor = AstroCardGateMonitor(state, settings=settings, client=client, clock=lambda: t[0])
    monitor._started_at_mono = 0.0

    try:
        status = await monitor.run_once(force_refresh=True, send_alerts=True)
        assert status.layer2_state == "ok"
        assert status.layer2_source == "env"
        assert status.layer2_credential_hint == "****1234"
        assert status.blocked_cards == 1
        assert status.crossex_account is not None
        assert status.crossex_account.maintenance_margin_rate == pytest.approx(1.20)
        assert any(i.code == "GC_ACCOUNT_MMR_CRITICAL" for i in status.account_issues)

        # 验证实盘体检：A 腿 OKX 账户残留杠杆 5x > 平台上限 2x 必报 P0 + MMR 28.5%
        health = monitor.build_health_response()
        assert len(health.cards) == 1
        og = health.cards[0].open_gate
        assert og.overall_state == "blocked"
        assert og.leg_a is not None
        assert og.leg_a.gc_symbol == "OKX_FUTURE_INIT_USDT"
        assert og.leg_a.gc_account_leverage == 5
        assert og.leg_a.gc_effective_leverage_max == 2
        assert og.leg_a.gc_effective_mmr_pct == pytest.approx(28.5)
        assert any(i.code == "GC_ACCOUNT_LEVERAGE_EXCEEDS_CAP" and i.leg == "A" for i in og.issues)

        # 验证 P0-2：B 腿实盘持仓 200000 * 0.12 = 24000 U 推入 Tier-2（max 50000, lev_max 5x），
        # 账户杠杆 6x > Tier-2 5x 被捕获为 P0，且最高档 50000 >= 24000 绝不误报风险限额不足！
        assert og.leg_b is not None
        assert og.leg_b.gc_effective_tier == 2
        assert og.leg_b.gc_effective_leverage_max == 5
        assert og.leg_b.gc_margin_mode == "ISOLATED"
        assert any(i.code == "GC_ACCOUNT_LEVERAGE_EXCEEDS_CAP" and i.leg == "B" for i in og.issues)
        assert not any(i.code == "GC_RISK_LIMIT_BELOW_CARD_CAP" and i.leg == "B" for i in og.issues)
        assert any(i.code == "GC_MARGIN_MODE_ISOLATED" and i.leg == "B" for i in og.issues)

        # 验证 PingDeck 推送：单卡聚合 1 条 + 账户危急 1 条，全部走 astro_card_gate / urgent
        assert len(notifier.sent) == 2
        assert all(m["kind"] == "astro_card_gate" and m["level"] == "urgent" for m in notifier.sent)
        card_msg = next(m["text"] for m in notifier.sent if m["symbol"] == "INIT")
        lines = card_msg.splitlines()
        assert lines[1].startswith("卡片：")
        assert lines[2].startswith("路由：")
        assert lines[3].startswith("状态：")
        assert lines[4].startswith("级别：")
        assert len(card_msg) <= 1800
    finally:
        await client.aclose()


async def test_multi_gate_accounts_refuse_guess_and_hl_zero_info_weight():
    """验证 P0-6 多 Gate 账号防串号 + P0-7 HL 零额外 probe_leg_live 权重 + HL HIP-3 tag 严格匹配。"""
    now = datetime.now(UTC)
    c1 = StoredAccountConnection(
        id="gate-1",
        exchange=AccountConnectionExchange.GATE,
        account_label="Gate主号",
        enabled=True,
        include_spot=True,
        include_futures=True,
        credential_hint="****1111",
        encrypted_credentials="enc1",
        created_at=now,
        updated_at=now,
    )
    c2 = StoredAccountConnection(
        id="gate-2",
        exchange=AccountConnectionExchange.GATE,
        account_label="Gate子号CrossEx",
        enabled=True,
        include_spot=False,
        include_futures=True,
        credential_hint="****2222",
        encrypted_credentials="enc2",
        created_at=now,
        updated_at=now,
    )
    acct_svc = SimpleNamespace(
        storage_ready=True,
        repository=SimpleNamespace(list=AsyncMock(return_value=[c1, c2])),
        cipher=SimpleNamespace(decrypt=lambda tok: AccountConnectionSecretPayload(api_key="k2222", api_secret="s2222")),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == CROSSEX_SYMBOLS_PATH:
            # 故意同时返回 main(tag="") 与 xyz(tag="xyz")，验证严格匹配 tag="xyz"
            return httpx.Response(
                200,
                json=[
                    {
                        "symbol": "HYPERLIQUID_FUTURE_TSLA_USDC",
                        "exchange_type": "HYPERLIQUID",
                        "business_type": "FUTURE",
                        "state": "live",
                        "support_cross": "true",
                        "default_leverage": "5",
                        "delist_time": "0",
                        "tag": "",
                    },
                    {
                        "symbol": "HYPERLIQUID_FUTURE_xyz:TSLA_USDC",
                        "exchange_type": "HYPERLIQUID",
                        "business_type": "FUTURE",
                        "state": "suspend",
                        "support_cross": "true",
                        "default_leverage": "3",
                        "delist_time": "0",
                        "tag": "xyz",
                    },
                ],
            )
        return httpx.Response(200, json=[])

    pair = _mk_pair(
        card_id="hl-card",
        name="TSLA",
        buy_ex="gc-hl",
        sell_ex="okx",
        a_hl_dex="xyz",
        leverage="2",
    )
    markets = [
        _mk_market("hyperliquid", "TSLAUSDT", "xyz:TSLA", dex="xyz", bid=250.0, ask=250.5),
        _mk_market("okx", "TSLAUSDT", "TSLA-USDT-SWAP", bid=251.0, ask=251.5),
    ]
    open_gate = ExchangeOpenGateIndex()
    probe_mock = create_autospec(open_gate.probe_leg_live, side_effect=AsyncMock(return_value=None))
    open_gate.probe_leg_live = probe_mock
    state = _mk_state(
        pairs=[pair],
        markets=markets,
        open_gate=open_gate,
        account_connection_service=acct_svc,
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monitor = AstroCardGateMonitor(state, client=client, clock=lambda: 100.0)
    try:
        status = await monitor.run_once(force_refresh=True, send_alerts=False)
        # 多 Gate 账号未指定 ID 时必须拒绝猜测
        assert status.layer2_state == "ambiguous_account"
        assert status.layer2_configured is False
        # probe_leg_live 仅允许调用 okx/bybit，绝不调用 hyperliquid
        probed_exchanges = [call.args[0] for call in probe_mock.await_args_list]
        assert "hyperliquid" not in probed_exchanges
        assert "okx" in probed_exchanges
        # HIP-3 精确命中 tag="xyz" 的 suspend 行而非 main 的 live 行
        og = monitor.build_health_response().cards[0].open_gate
        assert og.leg_a is not None
        assert og.leg_a.gc_symbol == "HYPERLIQUID_FUTURE_xyz:TSLA_USDC"
        assert og.leg_a.gc_state == "suspend"
        assert any(i.code == "GC_SYMBOL_SUSPENDED" for i in og.issues)
    finally:
        await client.aclose()


async def test_intent_gating_disable_open_suppresses_open_p0_and_instant_reeval_after_edit():
    """验证 P0-5 刹车卡防轰炸 + 现货腿零杠杆误检 + P1-2 改卡即时纯内存重算消滞。"""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == CROSSEX_SYMBOLS_PATH:
            return httpx.Response(
                200,
                json=[
                    {
                        "symbol": "OKX_FUTURE_INIT_USDT",
                        "exchange_type": "OKX",
                        "business_type": "FUTURE",
                        "state": "live",
                        "support_cross": "false",
                        "default_leverage": "2",
                        "delist_time": "0",
                        "tag": "",
                    }
                ],
            )
        if request.url.path == CROSSEX_RISK_LIMITS_PATH:
            return httpx.Response(
                200,
                json=[
                    {
                        "symbol": "OKX_FUTURE_INIT_USDT",
                        "tiers": [
                            {
                                "tier": "1",
                                "min_risk_limit_value": "0",
                                "max_risk_limit_value": "50000",
                                "leverage_max": "2",
                                "maintenance_rate": "0.05",
                            }
                        ],
                    }
                ],
            )
        return httpx.Response(200, json=[])

    # SF 期现卡（A 腿现货，B 腿 gc-okx 永续），已点单卡禁开 disableOpen=True 且有持仓
    sf_pair = _mk_pair(
        card_id="sf-brake",
        name="INIT",
        pair_type="SF",
        buy_ex="okx",
        sell_ex="gc-okx",
        status=True,
        disable_open=True,
        leverage="5",
        qty_a=100.0,
        qty_b=100.0,
    )
    markets = [
        _mk_market("okx", "INITUSDT", "INIT-USDT", market_type=MarketType.SPOT, bid=0.11, ask=0.111),
        _mk_market("okx", "INITUSDT", "INIT-USDT-SWAP", market_type=MarketType.FUTURE, bid=0.12, ask=0.121),
    ]
    notifier = _mk_notifier()
    open_gate = ExchangeOpenGateIndex()
    open_gate.probe_leg_live = create_autospec(open_gate.probe_leg_live, side_effect=AsyncMock(return_value=None))
    state = _mk_state(pairs=[sf_pair], markets=markets, open_gate=open_gate, notifier=notifier)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monitor = AstroCardGateMonitor(state, client=client, clock=lambda: 100.0)
    monitor._started_at_mono = 0.0
    try:
        await monitor.run_once(force_refresh=True, send_alerts=True)
        # disableOpen=True 已刹车：UI 显示问题，但绝不推送开仓类 P0 到 PingDeck
        assert len(notifier.sent) == 0
        og = monitor.build_health_response().cards[0].open_gate
        assert og.leg_a is not None and not any("LEVERAGE" in i.code for i in og.leg_a.issues)
        assert og.leg_b is not None and any(i.code == "GC_SYMBOL_SUSPENDED" for i in og.leg_b.issues)
        assert any(i.code == "LEVERAGE_EXCEEDS_CAP" for i in og.leg_b.issues)

        # P1-2：用户刚在 Web 把卡片杠杆从 5x 调低到 2x，热路径投影立即 O(1) 消除 LEVERAGE_EXCEEDS_CAP
        edited_card = WebAstroCard(
            id="sf-brake",
            name="INIT",
            type="SF",
            buy_ex="okx",
            sell_ex="gc-okx",
            status=True,
            disable_open=True,
            state="open_disabled",
            holding=True,
            open_auto=True,
            leverage=2,
            max_trade_usdt=3000.0,
            max_notional=30.0,
        )
        recomputed = monitor.get_projected_open_gate(sf_pair, edited_card)
        assert recomputed is not None
        assert not any(i.code == "LEVERAGE_EXCEEDS_CAP" for i in recomputed.issues)
        assert monitor._wakeup_event.is_set()
    finally:
        await client.aclose()


async def test_cooldown_reset_on_recovery_and_downgrade_notice():
    """验证 P1-3：P0 恢复但 P1 尚存发降级卡 + 恢复后冷却立即清零（复发不吞） + 投递失败重试。"""
    t = [100.0]
    acct_lev = ["5"]
    mmr_val = ["0.285"]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == CROSSEX_SYMBOLS_PATH:
            return httpx.Response(
                200,
                json=[
                    {
                        "symbol": "OKX_FUTURE_INIT_USDT",
                        "exchange_type": "OKX",
                        "business_type": "FUTURE",
                        "state": "live",
                        "support_cross": "true",
                        "default_leverage": "2",
                        "delist_time": "0",
                        "tag": "",
                    }
                ],
            )
        if request.url.path == CROSSEX_RISK_LIMITS_PATH:
            return httpx.Response(
                200,
                json=[
                    {
                        "symbol": "OKX_FUTURE_INIT_USDT",
                        "tiers": [
                            {
                                "tier": "1",
                                "min_risk_limit_value": "0",
                                "max_risk_limit_value": "100000",
                                "leverage_max": "2",
                                "maintenance_rate": mmr_val[0],
                            }
                        ],
                    }
                ],
            )
        if request.url.path == CROSSEX_ACCOUNTS_PATH:
            return httpx.Response(
                200,
                json={
                    "account_mode": "CROSS_EXCHANGE",
                    "position_mode": "DUAL",
                    "margin_balance": "5000",
                    "maintenance_margin": "100",
                    "maintenance_margin_rate": "50",
                },
            )
        if request.url.path == CROSSEX_POSITIONS_PATH:
            return httpx.Response(200, json=[])
        if request.url.path == CROSSEX_LEVERAGE_PATH:
            return httpx.Response(200, json={"OKX_FUTURE_INIT_USDT": acct_lev[0]})
        if request.url.path == CROSSEX_MARGIN_MODE_PATH:
            return httpx.Response(200, json={"OKX_FUTURE_INIT_USDT": "CROSS"})
        return httpx.Response(200, json=[])

    pair = _mk_pair(card_id="rec-1", name="INIT", buy_ex="gc-okx", sell_ex="bybit", leverage="1")
    markets = [
        _mk_market("okx", "INITUSDT", "INIT-USDT-SWAP"),
        _mk_market("bybit", "INITUSDT", "INITUSDT"),
    ]
    fail_first = [True]
    sent: list[dict] = []

    async def _send(text: str, *, kind=None, symbol=None, level="normal", record_timeout=3.0) -> bool:
        if fail_first[0]:
            fail_first[0] = False
            return False
        sent.append({"text": text, "kind": kind, "symbol": symbol, "level": level})
        return True

    notifier = SimpleNamespace(can_send_text=True, send_text_confirmed=AsyncMock(side_effect=_send))
    settings = Settings(gate_crossex_readonly_api_key="k1", gate_crossex_readonly_api_secret="s1")
    open_gate = ExchangeOpenGateIndex()
    open_gate.probe_leg_live = create_autospec(open_gate.probe_leg_live, side_effect=AsyncMock(return_value=None))
    state = _mk_state(pairs=[pair], markets=markets, settings=settings, open_gate=open_gate, notifier=notifier)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monitor = AstroCardGateMonitor(state, settings=settings, client=client, clock=lambda: t[0])
    monitor._started_at_mono = 0.0

    try:
        # 拍 1：投递失败不提交状态，下拍必须重试
        await monitor.run_once(force_refresh=True, send_alerts=True)
        assert len(sent) == 0

        # 拍 2：重试成功，发出 P0 阻断（此时 MMR 也达 2 拍确认）
        t[0] += 20.0
        await monitor.run_once(force_refresh=True, send_alerts=True)
        assert len(sent) == 1
        assert sent[0]["kind"] == "astro_card_gate" and sent[0]["level"] == "urgent"

        # 拍 3：用户把杠杆重设为 1x（P0 解除），但 MMR 仍 28.5% -> 应发【门禁解除·保留预警】并清零 P0 冷却
        acct_lev[0] = "1"
        t[0] += 20.0
        await monitor.run_once(force_refresh=True, send_alerts=True)
        assert len(sent) == 2
        assert "【门禁解除·保留预警】" in sent[1]["text"]
        assert sent[1]["kind"] == "price_watch"

        # 拍 4：仅过 30s（远小于 600s 冷却），账户杠杆再次超限 -> 因冷却已清零，必须立即再发 P0！
        acct_lev[0] = "5"
        t[0] += 30.0
        await monitor.run_once(force_refresh=True, send_alerts=True)
        assert len(sent) == 3
        assert sent[2]["kind"] == "astro_card_gate" and sent[2]["level"] == "urgent"
    finally:
        await client.aclose()


async def test_auth_error_backoff_and_exception_chain_redacted():
    """验证 HTTP 401/INVALID_KEY 触发 600s 退避且彻底斩断 httpx 请求头异常链。"""
    calls = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == CROSSEX_ACCOUNTS_PATH:
            calls[0] += 1
            return httpx.Response(401, json={"label": "INVALID_KEY", "message": "Invalid key"})
        return httpx.Response(200, json=[])

    pair = _mk_pair(card_id="auth-1", name="INIT")
    markets = [
        _mk_market("okx", "INITUSDT", "INIT-USDT-SWAP"),
        _mk_market("bybit", "INITUSDT", "INITUSDT"),
    ]
    settings = Settings(gate_crossex_readonly_api_key="secret-key-9999", gate_crossex_readonly_api_secret="super-secret-xyz")
    open_gate = ExchangeOpenGateIndex()
    open_gate.probe_leg_live = create_autospec(open_gate.probe_leg_live, side_effect=AsyncMock(return_value=None))
    state = _mk_state(pairs=[pair], markets=markets, settings=settings, open_gate=open_gate)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monitor = AstroCardGateMonitor(state, settings=settings, client=client, clock=lambda: 100.0)
    try:
        st1 = await monitor.run_once(force_refresh=False, send_alerts=False)
        assert st1.layer2_state == "auth_error"
        assert "secret-key-9999" not in st1.layer2_message
        assert "super-secret-xyz" not in st1.layer2_message
        assert calls[0] == 1

        # 退避期内即使 force_refresh=True 也不穿透未到期的 600s 鉴权退避（P1-1）
        st2 = await monitor.run_once(force_refresh=True, send_alerts=False)
        assert st2.layer2_state == "auth_error"
        assert calls[0] == 1

        # 验证内部异常斩断 __cause__ 与 __context__
        creds = await monitor._resolve_layer2_credentials()
        with pytest.raises(GateCrossExClientError) as exc_info:
            await monitor._gate_private_get(creds, CROSSEX_ACCOUNTS_PATH)
        assert exc_info.value.__cause__ is None
        assert exc_info.value.is_auth_error is True
    finally:
        await client.aclose()


async def test_live_readonly_gate_health_and_refresh_http_routes_and_cache_census(tmp_path):
    """验证实盘只读体检 HTTP 端点（鉴权/CSRF/5s 节流/state=gate_issue 筛选）及 cache_census 路径全命中。"""
    db_file = tmp_path / "gate_monitor_api.db"
    settings = Settings(
        database_url=f"sqlite:///{db_file.as_posix()}",
        dashboard_password="test-password",
        dashboard_totp_secret=TEST_TOTP_SECRET,
        dashboard_auth_disabled=False,
        astro_sdk_base_url="https://astro.example.local",
        astro_admin_prefix="/admin",
        astro_api_key="astro-key",
    )
    app = create_app(settings=settings, start_background_workers=False)

    # P1-5：验证 cache_census.py:SERVICE_PATHS 中全部 astro_card_gate_monitor 属性在 create_app 后即真实存在
    gate_paths = [p for p in SERVICE_PATHS if p.startswith("astro_card_gate_monitor.")]
    assert len(gate_paths) == 6
    for path in gate_paths:
        assert _path(app.state, path) is not None, f"missing cache_census path: {path}"

    async with app.router.lifespan_context(app):
        await seed_sessions(app.state.auth_store)
        pair = _mk_pair(card_id="c-init", name="INIT", leverage="5")
        app.state.astro_client.list_pairs_cached = AsyncMock(return_value=[pair])
        app.state.astro_client.list_pairs_cached_readonly = AsyncMock(return_value=[pair])
        app.state.snapshot_store.set_markets(
            [
                _mk_market("okx", "INITUSDT", "INIT-USDT-SWAP"),
                _mk_market("bybit", "INITUSDT", "INITUSDT"),
            ]
        )
        app.state.exchange_open_gate.probe_leg_live = create_autospec(
            app.state.exchange_open_gate.probe_leg_live,
            side_effect=AsyncMock(return_value=None),
        )
        app.state.astro_card_gate_monitor._gate_public_get = AsyncMock(
            side_effect=lambda path, params: (
                [
                    {
                        "symbol": "OKX_FUTURE_INIT_USDT",
                        "exchange_type": "OKX",
                        "business_type": "FUTURE",
                        "state": "live",
                        "support_cross": "true",
                        "default_leverage": "2",
                        "delist_time": "0",
                        "tag": "",
                    },
                    {
                        "symbol": "BYBIT_FUTURE_INIT_USDT",
                        "exchange_type": "BYBIT",
                        "business_type": "FUTURE",
                        "state": "live",
                        "support_cross": "true",
                        "default_leverage": "2",
                        "delist_time": "0",
                        "tag": "",
                    },
                ]
                if path == CROSSEX_SYMBOLS_PATH
                else [
                    {
                        "symbol": "OKX_FUTURE_INIT_USDT",
                        "tiers": [
                            {
                                "tier": "1",
                                "min_risk_limit_value": "0",
                                "max_risk_limit_value": "252877",
                                "leverage_max": "2",
                                "maintenance_rate": "0.285",
                            }
                        ],
                    }
                ]
            )
        )

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as http_client:
            # 1. 未鉴权 401
            r_unauth = await http_client.get("/api/astro/cards/gate-health")
            assert r_unauth.status_code == 401

            headers = session_headers("test-password")

            # 2. POST /gate-refresh 缺意图头 403
            r_csrf = await http_client.post("/api/astro/cards/gate-refresh", headers=headers, json={})
            assert r_csrf.status_code == 403

            # 3. POST /gate-refresh 合法头 200 并返回真实体检结果
            write_headers = {
                **headers,
                "X-Taoli-Intent": "astro-card-write",
                "Origin": "http://testserver",
            }
            r_ref = await http_client.post("/api/astro/cards/gate-refresh", headers=write_headers, json={})
            assert r_ref.status_code == 200
            body = r_ref.json()
            assert body["refreshed"] is True
            assert body["monitor_status"]["blocked_cards"] == 1
            assert body["cards"][0]["open_gate"]["overall_state"] == "blocked"

            # 4. 5s 内再次 POST /gate-refresh 触发 429 节流
            r_429 = await http_client.post("/api/astro/cards/gate-refresh", headers=write_headers, json={})
            assert r_429.status_code == 429

            # 5. GET /gate-health 返回最新实盘体检汇总
            r_health = await http_client.get("/api/astro/cards/gate-health", headers=headers)
            assert r_health.status_code == 200
            assert r_health.json()["monitor_status"]["blocked_cards"] == 1

            # 6. GET /api/astro/cards?state=gate_issue 命中异常卡片并附带 gate_monitor_status
            r_list = await http_client.get("/api/astro/cards?state=gate_issue", headers=headers)
            assert r_list.status_code == 200
            list_body = r_list.json()
            assert list_body["filtered_count"] == 1
            assert list_body["gate_monitor_status"]["blocked_cards"] == 1
            assert list_body["cards"][0]["open_gate"]["overall_state"] == "blocked"


async def test_redteam_p0_and_p1_regressions_complete():
    """红队全项回归：P0-1/P0-2/P0-3 + P1-1/P1-2/P1-3 + P2-1。"""
    now = datetime.now(UTC)
    now_ms = int(now.timestamp() * 1000)

    # P0-1 + P0-2：注入真实 L1 底层门禁（blocked/tight/max_leverage），并用 create_autospec 校验 probe_leg_live 精确签名
    open_gate = ExchangeOpenGateIndex()
    open_gate.upsert_rules(
        [
            ContractOpenRule(
                exchange="okx",
                market_type="future",
                raw_symbol="INIT-USDT-SWAP",
                status="suspend",
                trading=False,
                buy_allowed=False,
                sell_allowed=False,
                source="OKX",
                observed_at_ms=now_ms,
                max_leverage=2,
            ),
            ContractOpenRule(
                exchange="bybit",
                market_type="future",
                raw_symbol="INITUSDT",
                status="live",
                trading=True,
                buy_allowed=True,
                sell_allowed=True,
                source="Bybit",
                observed_at_ms=now_ms,
                max_leverage=3,
            ),
        ]
    )
    autospec_probe = create_autospec(
        open_gate.probe_leg_live,
        side_effect=AsyncMock(
            return_value=LivePriceLimitSnapshot(
                buy_limit=0.13,
                sell_limit=0.123,
                oi_ratio_pct=50.0,
                at_oi_cap=False,
                source="Bybit price-limit",
                observed_at_ms=now_ms,
                authoritative=True,
            )
        ),
    )
    open_gate.probe_leg_live = autospec_probe

    # P0-3：同路由两张卡（旧持仓刹车卡 disableOpen=True + 新建运行可开卡）隔离追踪，绝不互清状态或重复轰炸
    pair_brake = _mk_pair(
        card_id="same-route-brake",
        name="INIT",
        buy_ex="okx",
        sell_ex="bybit",
        status=True,
        disable_open=True,
        qty_a=100.0,
        qty_b=100.0,
        leverage="5",
    )
    pair_open = _mk_pair(
        card_id="same-route-open",
        name="INIT",
        buy_ex="okx",
        sell_ex="bybit",
        status=True,
        disable_open=False,
        leverage="5",
    )
    markets = [
        _mk_market("okx", "INITUSDT", "INIT-USDT-SWAP", bid=0.11, ask=0.1102),
        _mk_market("bybit", "INITUSDT", "INITUSDT", bid=0.124, ask=0.1242),
    ]
    notifier = _mk_notifier()
    state = _mk_state(pairs=[pair_brake, pair_open], markets=markets, open_gate=open_gate, notifier=notifier)
    t = [100.0]
    monitor = AstroCardGateMonitor(state, clock=lambda: t[0])
    monitor._started_at_mono = 0.0
    try:
        status = await monitor.run_once(force_refresh=True, send_alerts=True)
        assert status.blocked_cards == 2
        # P0-2 验证 probe_leg_live 确实按精确签名 force_refresh=True 被调用成功（未抛 TypeError）
        assert autospec_probe.await_count >= 2
        assert all("force_refresh" in call.kwargs for call in autospec_probe.await_args_list)
        # P0-1 验证 L1 底层 blocked/close_blocked/native_max_leverage 全部正常产出零 AttributeError
        health = monitor.build_health_response()
        by_id = {c.card_id: c.open_gate for c in health.cards}
        assert any(i.code == "EXCHANGE_CLOSE_BLOCKED" for i in by_id["same-route-brake"].issues)
        assert any(i.code == "LEVERAGE_EXCEEDS_CAP" for i in by_id["same-route-open"].issues)

        # P0-3：第 2 拍同状态绝不重复轰炸，且删卡后清理对应 _issue_states
        sent_after_tick1 = len(notifier.sent)
        assert sent_after_tick1 == 2
        t[0] += 20.0
        await monitor.run_once(force_refresh=False, send_alerts=True)
        assert len(notifier.sent) == sent_after_tick1

        state.astro_client.list_pairs_cached = AsyncMock(return_value=[pair_open])
        t[0] += 20.0
        await monitor.run_once(force_refresh=False, send_alerts=True)
        assert not any(k[0] == "id:same-route-brake" for k in monitor._issue_states)

        # P1-1：禁用开关时 run_once 与 refresh_now 均短路零外网调用
        disabled_settings = Settings(astro_card_gate_monitor_enabled=False)
        monitor._explicit_settings = disabled_settings
        autospec_probe.reset_mock()
        resp_dis, limited = await monitor.refresh_now(enforce_min_interval=False)
        assert limited is False
        assert resp_dis.refreshed is False
        assert resp_dis.monitor_status.enabled is False
        assert autospec_probe.await_count == 0
    finally:
        await monitor.aclose()


async def test_redteam_cold_start_p1_suppression_stale_market_and_repr_redaction():
    """验证 P1-2 冷启动 2 拍 P1 抑制 + 短运行时间(<600s) P1 正常外发 + P1-3 超龄行情置空价格 + P2-1 凭据 repr 脱敏。"""
    t = [10.0]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == CROSSEX_SYMBOLS_PATH:
            return httpx.Response(
                200,
                json=[
                    {
                        "symbol": "OKX_FUTURE_INIT_USDT",
                        "exchange_type": "OKX",
                        "business_type": "FUTURE",
                        "state": "live",
                        "support_cross": "true",
                        "default_leverage": "2",
                        "delist_time": "0",
                        "tag": "",
                    }
                ],
            )
        if request.url.path == CROSSEX_RISK_LIMITS_PATH:
            return httpx.Response(
                200,
                json=[
                    {
                        "symbol": "OKX_FUTURE_INIT_USDT",
                        "tiers": [
                            {
                                "tier": "1",
                                "min_risk_limit_value": "0",
                                "max_risk_limit_value": "100000",
                                "leverage_max": "2",
                                "maintenance_rate": "0.285",
                            }
                        ],
                    }
                ],
            )
        if request.url.path == CROSSEX_ACCOUNTS_PATH:
            return httpx.Response(
                200,
                json={
                    "account_mode": "CROSS_EXCHANGE",
                    "position_mode": "DUAL",
                    "margin_balance": "1400",
                    "maintenance_margin": "1000",
                    "maintenance_margin_rate": "1.40",
                },
            )
        if request.url.path == CROSSEX_POSITIONS_PATH:
            return httpx.Response(200, json=[])
        if request.url.path == CROSSEX_LEVERAGE_PATH:
            return httpx.Response(200, json={"OKX_FUTURE_INIT_USDT": "1"})
        if request.url.path == CROSSEX_MARGIN_MODE_PATH:
            return httpx.Response(200, json={"OKX_FUTURE_INIT_USDT": "CROSS"})
        return httpx.Response(200, json=[])

    pair = _mk_pair(card_id="cs-1", name="INIT", buy_ex="gc-okx", sell_ex="bybit", leverage="1")
    markets = [
        _mk_market("okx", "INITUSDT", "INIT-USDT-SWAP"),
        _mk_market("bybit", "INITUSDT", "INITUSDT"),
    ]
    notifier = _mk_notifier()
    settings = Settings(gate_crossex_readonly_api_key="env-secret-key-abcd", gate_crossex_readonly_api_secret="env-secret-val-9999")
    open_gate = ExchangeOpenGateIndex()
    open_gate.probe_leg_live = create_autospec(open_gate.probe_leg_live, side_effect=AsyncMock(return_value=None))
    state = _mk_state(pairs=[pair], markets=markets, settings=settings, open_gate=open_gate, notifier=notifier)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monitor = AstroCardGateMonitor(state, settings=settings, client=client, clock=lambda: t[0])
    try:
        # P2-1：验证凭据对象 repr 绝不暴露明文 Key/Secret
        creds = await monitor._resolve_layer2_credentials()
        assert "env-secret-key-abcd" not in repr(creds)
        assert "env-secret-val-9999" not in repr(creds)

        # 冷启动宽限期内（t=10s, t=30s <= 45s）2 拍存量 P1（GC_MMR_SPIKE + GC_ACCOUNT_MMR_LOW）均静默建基线不炸群
        await monitor.run_once(force_refresh=True, send_alerts=True)
        t[0] = 30.0
        await monitor.run_once(force_refresh=True, send_alerts=True)
        assert len(notifier.sent) == 0

        # 越过冷启动后（t=60s < 600s！）新卡出现 2 拍 P1，必须正常外发而不被 0.0 默认冷却吞掉
        pair2 = _mk_pair(card_id="cs-2", name="INIT", buy_ex="gc-okx", sell_ex="bybit", leverage="1")
        state.astro_client.list_pairs_cached = AsyncMock(return_value=[pair, pair2])
        t[0] = 60.0
        await monitor.run_once(force_refresh=True, send_alerts=True)
        t[0] = 80.0
        await monitor.run_once(force_refresh=True, send_alerts=True)
        assert len(notifier.sent) == 1
        assert notifier.sent[0]["kind"] == "price_watch"

        # P1-3：超龄行情（5 分钟前）不与实时限价探针混算，价格参考置 None 且不触发误报
        stale_ts = datetime.now(UTC) - timedelta(minutes=10)
        stale_okx = _mk_market("okx", "INITUSDT", "INIT-USDT-SWAP", bid=0.05, ask=0.0501).model_copy(update={"timestamp": stale_ts})
        state.snapshot_store.set_markets([stale_okx, _mk_market("bybit", "INITUSDT", "INITUSDT")])
        t[0] = 120.0
        await monitor.run_once(force_refresh=True, send_alerts=True)
        og = monitor.build_health_response().cards[0].open_gate
        assert og.leg_a is not None
        assert og.leg_a.open_headroom_pct is None
        assert og.leg_a.gc_symbol == "OKX_FUTURE_INIT_USDT"
    finally:
        await client.aclose()


async def test_layer2_prefers_unique_gate_crossex_connection_and_rejects_multi_gc():
    """验证 GC 实盘体检识别 account_connections 中的 GATE_CROSSEX 只读连接（优先于普通 GATE），多 GC 连接仍防串号。"""
    now = datetime.now(UTC)
    gc1 = StoredAccountConnection(
        id="gc-1",
        exchange=AccountConnectionExchange.GATE_CROSSEX,
        account_label="GC只读主号",
        enabled=True,
        include_spot=False,
        include_futures=True,
        credential_hint="****gc01",
        encrypted_credentials="enc_gc1",
        created_at=now,
        updated_at=now,
    )
    gc2 = StoredAccountConnection(
        id="gc-2",
        exchange=AccountConnectionExchange.GATE_CROSSEX,
        account_label="GC只读二号",
        enabled=True,
        include_spot=False,
        include_futures=True,
        credential_hint="****gc02",
        encrypted_credentials="enc_gc2",
        created_at=now,
        updated_at=now,
    )
    gate_direct = StoredAccountConnection(
        id="gate-direct",
        exchange=AccountConnectionExchange.GATE,
        account_label="Gate直连号",
        enabled=True,
        include_spot=True,
        include_futures=True,
        credential_hint="****gt01",
        encrypted_credentials="enc_gate",
        created_at=now,
        updated_at=now,
    )
    secrets = {
        "enc_gc1": AccountConnectionSecretPayload(api_key="gc_key_1", api_secret="gc_sec_1"),
        "enc_gc2": AccountConnectionSecretPayload(api_key="gc_key_2", api_secret="gc_sec_2"),
        "enc_gate": AccountConnectionSecretPayload(api_key="gt_key_1", api_secret="gt_sec_1"),
    }

    def _make_acct_svc(conns: list[StoredAccountConnection]):
        return SimpleNamespace(
            storage_ready=True,
            repository=SimpleNamespace(list=AsyncMock(return_value=conns)),
            cipher=SimpleNamespace(decrypt=lambda enc: secrets[enc]),
        )

    # 1) 1 个 GATE_CROSSEX + 1 个普通 GATE 并存时，优先精准命中唯一 GATE_CROSSEX 连接
    state1 = _mk_state(pairs=[], markets=[], account_connection_service=_make_acct_svc([gate_direct, gc1]))
    mon1 = AstroCardGateMonitor(state1)
    creds1 = await mon1._resolve_layer2_credentials()
    assert creds1.state == "ok"
    assert creds1.account_label == "GC只读主号"
    assert creds1.api_key == "gc_key_1"

    # 2) 2 个 GATE_CROSSEX 且未指定 ID -> 防串号 ambiguous_account
    state2 = _mk_state(pairs=[], markets=[], account_connection_service=_make_acct_svc([gc1, gc2]))
    mon2 = AstroCardGateMonitor(state2)
    creds2 = await mon2._resolve_layer2_credentials()
    assert creds2.state == "ambiguous_account"

    # 3) 显式指定 gate_crossex_account_connection_id 命中指定 GATE_CROSSEX 连接
    settings3 = Settings(gate_crossex_account_connection_id="gc-2")
    state3 = _mk_state(pairs=[], markets=[], settings=settings3, account_connection_service=_make_acct_svc([gc1, gc2]))
    mon3 = AstroCardGateMonitor(state3, settings=settings3)
    creds3 = await mon3._resolve_layer2_credentials()
    assert creds3.state == "ok"
    assert creds3.account_label == "GC只读二号"
    assert creds3.api_key == "gc_key_2"
