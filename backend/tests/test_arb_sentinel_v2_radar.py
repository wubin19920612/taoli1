"""Arb Sentinel v2（全市场指数改表自动捕手）全链路后端单测。

覆盖：
- INITUSDT 10:44 前半场起爆完整端到端复现（5s 纯内存阶跃 -> 1s 单飞实锤 -> P0 推送 + 热池晋升）
- P0-1：exchange_errors 精确粒度匹配、新鲜度、USDC FX、TradFi/HIP-3、现货流动性底线
- P0-2：1000PEPE（未缩放 & 已 Alias 缩放 0.001）REST index_price 归一、Alias 只读副本、USDC ValueError 负缓存
- P0-3：关雷达非空库严格 0 次 get_all_markets、run_loop 5s/8s 分频
- P0-4：起爆型三道硬门禁（Taker 吃单成本 / 溢价符号 / 对冲腿负费率）与终结型 b75984a 护栏
- P1-1：OKX 10s 缓存滞后 REST 否决、3 所含 OKX 防连累、2 所主动跳变方归并
- P1-2：okex->okx 来源别名、SWAP/PERP 衍生品自动归类 _future、pair_sig 换对感知
- P1-3 / YAGNI-3：研判台黑名单/静音即时联动移出热池与总开关原子落库
- P1-5：手动哨兵 S1 双向互斥、投递失败不提交状态、[转固定] 零盲窗继承热池成分基线
- P2-1 / P2-2 / P2-3：专属 4 行 KV 网格、单飞动态礼让热池配额、两阶段交易所风暴熔断
- 401/403/200 路由鉴权 + cache_census 5 个雷达容器登记
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.security import COOKIE_NAME
from app.db.auth import AuthStore, session_hash
from app.db.database import connect_database
from app.db.repositories import SettingsRepository
from app.db.schema import initialize_schema
from app.main import create_app
from app.models.arb_sentinel import ArbSentinelWatchItem
from app.models.index_component import IndexComponent, IndexComponentSnapshot
from app.models.market import MarketSnapshot, MarketType
from app.models.settings import BigSpreadMute, RiskSettings
from app.runtime import cache_census
from app.services.arb_sentinel import (
    ArbSentinelService,
    format_sentinel_alert_text,
    normalize_constituent_weights,
)
from app.services.arb_sentinel_radar import (
    HOTLIST_EXIT_HOLD_SECONDS,
    HOTLIST_MIN_RESIDENCY_SECONDS,
    MAX_AUTO_HOTLIST_SYMBOLS,
    RadarPerpQuote,
    RadarSymbolSnapshot,
    classify_index_change_direction,
    extract_constituent_pair_signature,
    extract_radar_market_snapshots,
    has_cold_constituent_anomaly,
    normalize_constituent_source,
    normalize_rest_index_price,
    prepare_component_query_market,
)
from app.services.index_components import MultiIndexComponentProvider
from app.services.snapshot_store import SnapshotStore


def _mk_market(
    exchange: str,
    *,
    symbol: str = "INITUSDT",
    base: str = "INIT",
    quote: str = "USDT",
    raw_symbol: str | None = None,
    market_type: MarketType = MarketType.FUTURE,
    bid: float = 0.1570,
    ask: float = 0.1572,
    mark_price: float | None = 0.1571,
    index_price: float | None = 0.1570,
    premium_index_pct: float | None = None,
    funding_rate_pct: float | None = -0.05,
    funding_interval_hours: int | None = 8,
    volume_24h_usdt: float | None = 5_000_000.0,
    timestamp: datetime | None = None,
    dex: str | None = None,
    tradfi_underlying_type: str | None = None,
    original_quote_currency: str | None = None,
    quote_conversion_rate: float = 1.0,
    quote_conversion_source: str | None = None,
    quote_conversion_valid_until: datetime | None = None,
    symbol_alias_original_symbol: str | None = None,
    symbol_alias_price_multiplier: float = 1.0,
    asset_id: str | None = None,
) -> MarketSnapshot:
    now = timestamp or datetime(2026, 12, 22, 2, 44, 0, tzinfo=UTC)
    return MarketSnapshot(
        symbol=symbol,
        base=base,
        quote=quote,
        exchange=exchange,
        market_type=market_type,
        bid=bid,
        ask=ask,
        mark_price=mark_price,
        index_price=index_price,
        premium_index_pct=premium_index_pct,
        funding_rate_pct=funding_rate_pct,
        funding_interval_hours=funding_interval_hours,
        volume_24h_usdt=volume_24h_usdt,
        timestamp=now,
        raw_symbol=raw_symbol or symbol,
        dex=dex,
        tradfi_underlying_type=tradfi_underlying_type,
        original_quote_currency=original_quote_currency,
        quote_conversion_rate=quote_conversion_rate,
        quote_conversion_source=quote_conversion_source,
        quote_conversion_valid_until=quote_conversion_valid_until,
        symbol_alias_original_symbol=symbol_alias_original_symbol,
        symbol_alias_price_multiplier=symbol_alias_price_multiplier,
        asset_id=asset_id,
    )


class _StubNotifier:
    def __init__(self, *, succeed: bool = True) -> None:
        self.can_send_text = True
        self.succeed = succeed
        self.sent: list[dict] = []

    async def send_text_confirmed(
        self,
        text: str,
        *,
        kind: str | None = None,
        symbol: str | None = None,
        level: str = "normal",
        record_timeout: float = 3.0,
    ) -> bool:
        self.sent.append({"text": text, "kind": kind, "symbol": symbol, "level": level})
        return self.succeed


class _StubCompProvider:
    def __init__(self, exchange: str, handler) -> None:
        self.exchange = exchange
        self._handler = handler
        self.calls: list[MarketSnapshot] = []

    async def fetch_market_component(self, market: MarketSnapshot) -> IndexComponentSnapshot | None:
        self.calls.append(market)
        res = self._handler(market)
        if isinstance(res, Exception):
            raise res
        return res


def _comp_snap(
    exchange: str,
    symbol: str,
    rows: list[tuple[str, str, float]],
    *,
    index_price: float | None = None,
) -> IndexComponentSnapshot:
    return IndexComponentSnapshot.from_components(
        exchange=exchange,
        symbol=symbol,
        components=[
            IndexComponent(source=src, symbol=sym, weight=w) for src, sym, w in rows
        ],
        source=f"{exchange}-test",
        observed_at=datetime(2026, 12, 22, 2, 44, 30, tzinfo=UTC),
        index_price=index_price,
    )


# ---------------------------------------------------------------------------
# 1. INITUSDT 10:44 前半场起爆端到端复现（5s 阶跃 -> 1s 单飞实锤 -> P0 + 热池晋升）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_initusdt_1044_ignition_up_end_to_end() -> None:
    db = await connect_database(":memory:", uri=False)
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)
        store = SnapshotStore()
        notifier = _StubNotifier(succeed=True)

        t0 = datetime(2026, 12, 22, 2, 43, 0, tzinfo=UTC)
        cur_dt = [t0]
        cur_mono = [1000.0]

        bn_prov = _StubCompProvider(
            "binance",
            lambda m: _comp_snap(
                "binance",
                m.symbol,
                [("binance", "INITUSDT", 0.5), ("binance_future", "INITUSDT", 0.5)],
                index_price=0.1796,
            ),
        )
        okx_prov = _StubCompProvider(
            "okx",
            lambda m: _comp_snap(
                "okx",
                m.symbol,
                [("okx", "INIT-USDT", 0.34), ("bybit", "INITUSDT", 0.33), ("gate", "INIT_USDT", 0.33)],
                index_price=0.1570,
            ),
        )
        ic = MultiIndexComponentProvider([bn_prov, okx_prov])

        svc = ArbSentinelService(
            store=store,
            settings_repo=repo,
            index_component_provider=ic,
            feishu_notifier=notifier,
            now_fn=lambda: cur_dt[0],
            mono_fn=lambda: cur_mono[0],
        )

        # 前 4 拍（0s, 5s, 10s, 15s）：全所指数正常对齐 0.1570
        for step in range(4):
            cur_dt[0] = t0 + timedelta(seconds=step * 5)
            cur_mono[0] = 1000.0 + step * 5.0
            store.set_all_markets(
                [
                    _mk_market("binance", index_price=0.1570, mark_price=0.1570, bid=0.1569, ask=0.1571, timestamp=cur_dt[0]),
                    _mk_market("okx", index_price=0.1570, mark_price=0.1570, bid=0.1569, ask=0.1571, timestamp=cur_dt[0]),
                    _mk_market("bybit", index_price=0.1570, mark_price=0.1570, bid=0.1569, ask=0.1571, timestamp=cur_dt[0]),
                    _mk_market("gate", index_price=0.1570, mark_price=0.1570, bid=0.1569, ask=0.1571, timestamp=cur_dt[0]),
                ]
            )
            await svc.run_once()
        assert len(notifier.sent) == 0
        assert len(bn_prov.calls) == 0

        # 第 5 拍（+20s）：币安无公告硬切指数暴跳 +14.4% -> 0.1796，但合约盘口尚未拉开（0.1575/0.1578）
        # 首拍仅计数 step_streak=1，尚未达到连 2 拍确认
        for jump_idx in range(2):
            cur_dt[0] = t0 + timedelta(seconds=20 + jump_idx * 5)
            cur_mono[0] = 1020.0 + jump_idx * 5.0
            store.set_all_markets(
                [
                    _mk_market(
                        "binance",
                        index_price=0.1796,
                        mark_price=0.1590,
                        bid=0.1575,
                        ask=0.1578,
                        funding_rate_pct=-0.8,
                        funding_interval_hours=4,
                        timestamp=cur_dt[0],
                    ),
                    _mk_market("okx", index_price=0.1570, mark_price=0.1570, bid=0.1570, ask=0.1572, funding_rate_pct=-0.05, funding_interval_hours=8, timestamp=cur_dt[0]),
                    _mk_market("bybit", index_price=0.1570, mark_price=0.1570, bid=0.1569, ask=0.1571, funding_rate_pct=-0.05, funding_interval_hours=8, timestamp=cur_dt[0]),
                    _mk_market("gate", index_price=0.1570, mark_price=0.1570, bid=0.1568, ask=0.1570, funding_rate_pct=-0.05, funding_interval_hours=8, timestamp=cur_dt[0]),
                ]
            )
            await svc.run_once()
            if jump_idx == 0:
                assert len(notifier.sent) == 0

        # 连 2 拍确认后立即单飞补拉并直推 P0 起爆型强响铃
        assert len(bn_prov.calls) == 1
        assert len(notifier.sent) == 1
        msg = notifier.sent[0]
        assert msg["kind"] == "arb_sentinel"
        assert msg["level"] == "urgent"
        assert msg["symbol"] == "INITUSDT"
        assert "🚀 起爆型·前半场" in msg["text"]
        assert "多 Binance / 空 OKX" in msg["text"]
        assert "binance_future" in msg["text"]
        # P2-1：专属 4 行 KV 网格，严禁印出反向「回归Top1」
        assert "跳变指数：" in msg["text"]
        assert "建议路线：" in msg["text"]
        assert "回归Top1" not in msg["text"]
        # 自动晋升热池并留底成分
        assert "INIT" in svc.radar._hotlist
        assert "binance" in svc.radar._hotlist["INIT"].comp_ref
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 2. P0-4 起爆型三道硬门禁 + 终结型 b75984a 护栏
# ---------------------------------------------------------------------------


def test_p0_4_direction_classifier_ignition_gates_and_termination_guard() -> None:
    # 1) 起爆型·盘口已追高（Taker 成本 +2.1% > 1.2% 上限）-> 禁止喊追多
    snap_late = RadarSymbolSnapshot(
        symbol="INIT",
        ts=1000.0,
        perps={
            "binance": RadarPerpQuote("binance", "INITUSDT", "INITUSDT", "USDT", bid=0.1600, ask=0.1605, mark=0.1602, index=0.1800, prem_pct=-11.0, fr_pct=-0.5, interval_h=4),
            "okx": RadarPerpQuote("okx", "INIT-USDT-SWAP", "INITUSDT", "USDT", bid=0.1570, ask=0.1572, mark=0.1571, index=0.1570, prem_pct=0.05, fr_pct=-0.02, interval_h=8),
        },
    )
    v_late = classify_index_change_direction(
        jump_ex="binance",
        snap=snap_late,
        idx_devs={"binance": 14.6, "okx": 0.0},
        pre_idx_dev=0.0,
        post_idx_dev=14.6,
        delta_idx=14.6,
        pre_perp_dev=0.0,
        post_perp_dev=2.0,
    )
    assert v_late.regime == "IGNITION_UP_LATE"
    assert "优先考虑【多" not in v_late.action
    assert "吃单成本" in v_late.action

    # 2) 起爆型·改表所仍为正溢价 -> 禁止喊吃负费率
    snap_pos_prem = RadarSymbolSnapshot(
        symbol="INIT",
        ts=1000.0,
        perps={
            "binance": RadarPerpQuote("binance", "INITUSDT", "INITUSDT", "USDT", bid=0.1570, ask=0.1572, mark=0.1810, index=0.1800, prem_pct=0.55, fr_pct=0.05, interval_h=8),
            "okx": RadarPerpQuote("okx", "INIT-USDT-SWAP", "INITUSDT", "USDT", bid=0.1570, ask=0.1572, mark=0.1571, index=0.1570, prem_pct=0.05, fr_pct=0.01, interval_h=8),
        },
    )
    v_pos = classify_index_change_direction(
        jump_ex="binance",
        snap=snap_pos_prem,
        idx_devs={"binance": 14.6, "okx": 0.0},
        pre_idx_dev=0.0,
        post_idx_dev=14.6,
        delta_idx=14.6,
        pre_perp_dev=0.0,
        post_perp_dev=0.0,
    )
    assert v_pos.regime == "IGNITION_UP_LATE"
    assert "未达深度负溢价" in v_pos.action

    # 3) 起爆型·对冲空腿处于 -1.5%/1h 极端负费率黑洞 -> 禁止空 P
    snap_fr_trap = RadarSymbolSnapshot(
        symbol="INIT",
        ts=1000.0,
        perps={
            "binance": RadarPerpQuote("binance", "INITUSDT", "INITUSDT", "USDT", bid=0.1570, ask=0.1572, mark=0.1571, index=0.1800, prem_pct=-12.7, fr_pct=-1.0, interval_h=4),
            "okx": RadarPerpQuote("okx", "INIT-USDT-SWAP", "INITUSDT", "USDT", bid=0.1570, ask=0.1572, mark=0.1571, index=0.1570, prem_pct=-0.2, fr_pct=-1.5, interval_h=1),
        },
    )
    v_trap = classify_index_change_direction(
        jump_ex="binance",
        snap=snap_fr_trap,
        idx_devs={"binance": 14.6, "okx": 0.0},
        pre_idx_dev=0.0,
        post_idx_dev=14.6,
        delta_idx=14.6,
        pre_perp_dev=0.0,
        post_perp_dev=0.0,
    )
    assert v_trap.regime == "IGNITION_UP_LATE"
    assert "负费率过重" in v_trap.action

    # 4) 起爆型·向下拉偏对称通过
    snap_down = RadarSymbolSnapshot(
        symbol="INIT",
        ts=1000.0,
        perps={
            "binance": RadarPerpQuote("binance", "INITUSDT", "INITUSDT", "USDT", bid=0.1570, ask=0.1572, mark=0.1571, index=0.1400, prem_pct=12.2, fr_pct=0.5, interval_h=4),
            "okx": RadarPerpQuote("okx", "INIT-USDT-SWAP", "INITUSDT", "USDT", bid=0.1570, ask=0.1572, mark=0.1571, index=0.1570, prem_pct=0.0, fr_pct=0.01, interval_h=8),
        },
    )
    v_down = classify_index_change_direction(
        jump_ex="binance",
        snap=snap_down,
        idx_devs={"binance": -10.8, "okx": 0.0},
        pre_idx_dev=0.0,
        post_idx_dev=-10.8,
        delta_idx=-10.8,
        pre_perp_dev=0.0,
        post_perp_dev=0.0,
    )
    assert v_down.regime == "IGNITION_DOWN"
    assert "多 OKX / 空 Binance" in v_down.action

    # 5) 终结型·虚高回归（裸价差 > 0 喊立刻点启；裸价差 <= 0 触发 b75984a 观望护栏）
    snap_term_pos = RadarSymbolSnapshot(
        symbol="INIT",
        ts=1000.0,
        perps={
            "binance": RadarPerpQuote("binance", "INITUSDT", "INITUSDT", "USDT", bid=0.1750, ask=0.1755, mark=0.1752, index=0.1575, prem_pct=11.2),
            "okx": RadarPerpQuote("okx", "INIT-USDT-SWAP", "INITUSDT", "USDT", bid=0.1570, ask=0.1572, mark=0.1571, index=0.1570, prem_pct=0.05),
        },
    )
    v_term_pos = classify_index_change_direction(
        jump_ex="binance",
        snap=snap_term_pos,
        idx_devs={"binance": 0.3, "okx": 0.0},
        pre_idx_dev=14.6,
        post_idx_dev=0.3,
        delta_idx=-14.3,
        pre_perp_dev=11.0,
        post_perp_dev=11.0,
    )
    assert v_term_pos.regime == "TERMINATION_HIGH"
    assert "立刻点启【多 OKX / 空 Binance】" in v_term_pos.action

    snap_term_neg = RadarSymbolSnapshot(
        symbol="INIT",
        ts=1000.0,
        perps={
            "binance": RadarPerpQuote("binance", "INITUSDT", "INITUSDT", "USDT", bid=0.1565, ask=0.1568, mark=0.1566, index=0.1570, prem_pct=-0.2),
            "okx": RadarPerpQuote("okx", "INIT-USDT-SWAP", "INITUSDT", "USDT", bid=0.1570, ask=0.1572, mark=0.1571, index=0.1570, prem_pct=0.05),
        },
    )
    v_term_neg = classify_index_change_direction(
        jump_ex="binance",
        snap=snap_term_neg,
        idx_devs={"binance": 0.0, "okx": 0.0},
        pre_idx_dev=14.6,
        post_idx_dev=0.0,
        delta_idx=-14.6,
        pre_perp_dev=11.0,
        post_perp_dev=-0.3,
    )
    assert v_term_neg.regime == "TERMINATION_HIGH"
    assert "立刻点启" not in v_term_neg.action
    assert "未转正" in v_term_neg.action


# ---------------------------------------------------------------------------
# 3. P0-1 exchange_errors 精准粒度 + 新鲜度 + USDC FX + TradFi/HIP-3 + 现货流动性
# ---------------------------------------------------------------------------


def test_p0_1_exact_exchange_error_keys_fx_and_spot_liquidity() -> None:
    now = datetime(2026, 12, 22, 3, 0, 0, tzinfo=UTC)
    markets = [
        # binance:future 报错 -> 仅剔除 binance future，不误杀其他所
        _mk_market("binance", symbol="COINUSDT", base="COIN", timestamp=now),
        _mk_market("okx", symbol="COINUSDT", base="COIN", raw_symbol="COIN-USDT-SWAP", timestamp=now),
        _mk_market("bybit", symbol="COINUSDT", base="COIN", timestamp=now),
        # hyperliquid 单币报错仅剔除 BAD，不误杀 COIN
        _mk_market(
            "hyperliquid",
            symbol="COINUSDT",
            base="COIN",
            raw_symbol="COIN",
            original_quote_currency="USDC",
            quote_conversion_source="binance-usdc",
            quote_conversion_rate=1.0002,
            quote_conversion_valid_until=now + timedelta(seconds=30),
            timestamp=now,
        ),
        _mk_market(
            "hyperliquid",
            symbol="BADUSDT",
            base="BAD",
            raw_symbol="BAD",
            original_quote_currency="USDC",
            quote_conversion_source="binance-usdc",
            quote_conversion_rate=1.0002,
            timestamp=now,
        ),
        # 未校验 USDC FX 的合约严禁静默回退 1.0
        _mk_market(
            "gate",
            symbol="COINUSDC",
            base="COIN",
            quote="USDC",
            original_quote_currency="USDC",
            quote_conversion_source=None,
            quote_conversion_rate=1.0,
            timestamp=now,
        ),
        # HIP-3 与 TradFi 一律剔除
        _mk_market("hyperliquid", symbol="COINUSDT", base="COIN", dex="xyz", timestamp=now),
        _mk_market("bybit", symbol="NVDAUSDT", base="NVDA", tradfi_underlying_type="stock", timestamp=now),
        _mk_market("okx", symbol="NVDAUSDT", base="NVDA", tradfi_underlying_type="stock", timestamp=now),
        # 现货：okx:spot 报错被剔除；bitget 无 volume_24h 被剔除；gate 正常高成交额保留
        _mk_market("okx", symbol="COINUSDT", base="COIN", market_type=MarketType.SPOT, bid=0.20, ask=0.201, volume_24h_usdt=200_000.0, timestamp=now),
        _mk_market("bitget", symbol="COINUSDT", base="COIN", market_type=MarketType.SPOT, bid=0.20, ask=0.201, volume_24h_usdt=None, timestamp=now),
        _mk_market("gate", symbol="COINUSDT", base="COIN", market_type=MarketType.SPOT, bid=0.20, ask=0.201, volume_24h_usdt=120_000.0, timestamp=now),
    ]
    snaps = extract_radar_market_snapshots(
        markets,
        now_dt=now,
        exchange_errors={
            "binance:future": "timeout",
            "okx:spot": "spot err",
            "hyperliquid:future:BAD": "l2book err",
        },
    )
    assert "NVDA" not in snaps
    assert "BAD" not in snaps
    coin = snaps["COIN"]
    assert set(coin.perps.keys()) == {"okx", "bybit", "hyperliquid"}
    assert set(coin.spots.keys()) == {"gate"}


# ---------------------------------------------------------------------------
# 4. P0-2 倍率合约（未缩放 & 已 Alias 0.001 缩放）REST index 归一 + 只读副本 + ValueError 负缓存
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_2_multiplier_alias_rest_normalization_and_value_error_neg_cache() -> None:
    # 1) 未缩放 1000PEPEUSDT
    n1 = normalize_rest_index_price(
        0.010,
        raw_symbol="1000PEPEUSDT",
        symbol="1000PEPEUSDT",
        symbol_alias_original_symbol=None,
        symbol_alias_price_multiplier=1.0,
    )
    assert n1 == pytest.approx(0.00001, rel=1e-6)

    # 2) 已由 symbol_aliases.py 预缩放（multiplier=0.001, symbol="PEPEUSDT"）
    n2 = normalize_rest_index_price(
        0.010,
        raw_symbol="1000PEPE_USDT",
        symbol="PEPEUSDT",
        symbol_alias_original_symbol="1000PEPEUSDT",
        symbol_alias_price_multiplier=0.001,
    )
    assert n2 == pytest.approx(0.00001, rel=1e-6)

    # 3) prepare_component_query_market 构造只读副本，绝不原地修改原 MarketSnapshot
    orig = _mk_market(
        "bybit",
        symbol="PEPEUSDT",
        base="PEPE",
        raw_symbol="1000PEPEUSDT",
        symbol_alias_original_symbol="1000PEPEUSDT",
        symbol_alias_price_multiplier=0.001,
    )
    copied = prepare_component_query_market(orig)
    assert copied.symbol == "1000PEPEUSDT"
    assert orig.symbol == "PEPEUSDT"  # 原快照不可变

    # 4) ValueError 进入 30m 负缓存，第 2 拍不再重复请求
    db = await connect_database(":memory:", uri=False)
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)
        okx_err = _StubCompProvider("okx", lambda m: ValueError("Only USDT symbols are supported"))
        bybit_ok = _StubCompProvider(
            "bybit",
            lambda m: _comp_snap("bybit", m.symbol, [("binance", "1000PEPEUSDT", 1.0)], index_price=0.010),
        )
        svc = ArbSentinelService(
            store=SnapshotStore(),
            settings_repo=repo,
            index_component_provider=MultiIndexComponentProvider([okx_err, bybit_ok]),
            mono_fn=lambda: 500.0,
        )
        comp_mkts = {"PEPE": {"okx": orig, "bybit": orig}}
        res1 = await svc._poll_components_detailed(["PEPE"], comp_mkts, ignored_exchanges=frozenset())
        assert "bybit" in res1["PEPE"]
        assert bybit_ok.calls[0].symbol == "1000PEPEUSDT"  # 传入的是还原后的原始合约名
        assert len(okx_err.calls) == 1
        assert ("okx", "1000PEPEUSDT") in svc._unsupported_comp_until

        # 第 2 拍应命中负缓存，不再调用 okx_err
        await svc._poll_components_detailed(["PEPE"], comp_mkts, ignored_exchanges=frozenset())
        assert len(okx_err.calls) == 1
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 5. P1-1 OKX 10s 缓存滞后（REST 复核否决 + 3 所防连累）& P2-3 两阶段风暴熔断
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_1_okx_lag_rest_rejection_and_3venue_immunity() -> None:
    db = await connect_database(":memory:", uri=False)
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)
        store = SnapshotStore()
        notifier = _StubNotifier(succeed=True)
        t0 = datetime(2026, 12, 22, 4, 0, 0, tzinfo=UTC)
        cur_dt = [t0]
        cur_mono = [2000.0]

        # OKX live REST 返回已经追平到 1.0500（证明 SnapshotStore 中的 1.0000 仅为 10s 缓存滞后）
        okx_prov = _StubCompProvider(
            "okx",
            lambda m: _comp_snap("okx", m.symbol, [("okx", "LAG-USDT", 0.5), ("binance", "LAGUSDT", 0.5)], index_price=1.0500),
        )
        bn_prov = _StubCompProvider(
            "binance",
            lambda m: _comp_snap("binance", m.symbol, [("okx", "LAG-USDT", 0.5), ("binance", "LAGUSDT", 0.5)], index_price=1.0500),
        )
        svc = ArbSentinelService(
            store=store,
            settings_repo=repo,
            index_component_provider=MultiIndexComponentProvider([okx_prov, bn_prov]),
            feishu_notifier=notifier,
            now_fn=lambda: cur_dt[0],
            mono_fn=lambda: cur_mono[0],
        )

        # 前 4 拍基线：3 所（BN + Gate + OKX）均 1.0000
        for step in range(4):
            cur_dt[0] = t0 + timedelta(seconds=step * 5)
            cur_mono[0] = 2000.0 + step * 5.0
            store.set_all_markets(
                [
                    _mk_market("binance", symbol="LAGUSDT", base="LAG", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
                    _mk_market("gate", symbol="LAGUSDT", base="LAG", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
                    _mk_market("okx", symbol="LAGUSDT", base="LAG", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
                ]
            )
            await svc.run_once()

        # 大盘急涨 +5%：BN 与 Gate 同步 1.0500，OKX 10s 缓存停在 1.0000（连 2 拍 -4.76%）
        for step in range(2):
            cur_dt[0] = t0 + timedelta(seconds=20 + step * 5)
            cur_mono[0] = 2020.0 + step * 5.0
            store.set_all_markets(
                [
                    _mk_market("binance", symbol="LAGUSDT", base="LAG", index_price=1.05, mark_price=1.05, bid=1.049, ask=1.051, timestamp=cur_dt[0]),
                    _mk_market("gate", symbol="LAGUSDT", base="LAG", index_price=1.05, mark_price=1.05, bid=1.049, ask=1.051, timestamp=cur_dt[0]),
                    _mk_market("okx", symbol="LAGUSDT", base="LAG", index_price=1.00, mark_price=1.05, bid=1.049, ask=1.051, timestamp=cur_dt[0]),
                ]
            )
            await svc.run_once()

        # P1-1 第一道防线：BN 与 Gate 互相一致 (<=0.8%) 不被 OKX 连累；OKX 自身停在 1.00 (my_ret=0%) 被主动位移门禁拦截（仅热池留底，Tier-1 零触发 0 推送）
        assert len(notifier.sent) == 0
        assert svc.radar._tracks[("LAG", "binance")].step_streak == 0
        assert svc.radar._tracks[("LAG", "gate")].step_streak == 0
        assert svc.radar._tracks[("LAG", "okx")].step_streak == 0
        assert svc.radar._tracks[("LAG", "okx")].verify_cooldown_until == 0.0

        # P1-1 第二道防线（REST 实时复核杀滞后）：OKX 快照自身短暂跳到 1.095（+4.3%），但 live REST 返回 1.0500 -> 单飞否决并写入 120s 冷却
        for step in range(4):
            cur_dt[0] = t0 + timedelta(seconds=100 + step * 5)
            cur_mono[0] = 2100.0 + step * 5.0
            store.set_all_markets(
                [
                    _mk_market("binance", symbol="LAG2USDT", base="LAG2", index_price=1.05, mark_price=1.05, bid=1.049, ask=1.051, timestamp=cur_dt[0]),
                    _mk_market("gate", symbol="LAG2USDT", base="LAG2", index_price=1.05, mark_price=1.05, bid=1.049, ask=1.051, timestamp=cur_dt[0]),
                    _mk_market("okx", symbol="LAG2USDT", base="LAG2", index_price=1.05, mark_price=1.05, bid=1.049, ask=1.051, timestamp=cur_dt[0]),
                ]
            )
            await svc.run_once()
        for step in range(2):
            cur_dt[0] = t0 + timedelta(seconds=120 + step * 5)
            cur_mono[0] = 2120.0 + step * 5.0
            store.set_all_markets(
                [
                    _mk_market("binance", symbol="LAG2USDT", base="LAG2", index_price=1.05, mark_price=1.05, bid=1.049, ask=1.051, timestamp=cur_dt[0]),
                    _mk_market("gate", symbol="LAG2USDT", base="LAG2", index_price=1.05, mark_price=1.05, bid=1.049, ask=1.051, timestamp=cur_dt[0]),
                    _mk_market("okx", symbol="LAG2USDT", base="LAG2", index_price=1.095, mark_price=1.05, bid=1.049, ask=1.051, timestamp=cur_dt[0]),
                ]
            )
            await svc.run_once()
        assert any(m.base == "LAG2" for m in okx_prov.calls)
        assert len(notifier.sent) == 0
        assert svc.radar._tracks[("LAG2", "okx")].verify_cooldown_until > cur_mono[0]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p2_3_two_phase_exchange_storm_breaker() -> None:
    db = await connect_database(":memory:", uri=False)
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)
        store = SnapshotStore()
        notifier = _StubNotifier(succeed=True)
        t0 = datetime(2026, 12, 22, 5, 0, 0, tzinfo=UTC)
        cur_dt = [t0]
        cur_mono = [3000.0]

        gate_prov = _StubCompProvider(
            "gate",
            lambda m: _comp_snap("gate", m.symbol, [("gate", m.symbol, 1.0)], index_price=1.10),
        )
        bn_prov = _StubCompProvider(
            "binance",
            lambda m: _comp_snap(
                "binance",
                m.symbol,
                [("binance", m.symbol, 0.5), ("binance_future", m.symbol, 0.5)],
                index_price=1.15,
            ),
        )
        svc = ArbSentinelService(
            store=store,
            settings_repo=repo,
            index_component_provider=MultiIndexComponentProvider([gate_prov, bn_prov]),
            feishu_notifier=notifier,
            now_fn=lambda: cur_dt[0],
            mono_fn=lambda: cur_mono[0],
        )

        # 4 个币在 Gate 同时异常 + 1 个币 REAL 在 Binance 真实起爆
        syms = ["S1", "S2", "S3", "S4", "REAL"]
        for step in range(4):
            cur_dt[0] = t0 + timedelta(seconds=step * 5)
            cur_mono[0] = 3000.0 + step * 5.0
            mkts = []
            for s in syms:
                for ex in ("gate", "binance", "bybit"):
                    mkts.append(
                        _mk_market(ex, symbol=f"{s}USDT", base=s, index_price=1.0, mark_price=1.0, bid=1.0, ask=1.001, timestamp=cur_dt[0])
                    )
            store.set_all_markets(mkts)
            await svc.run_once()

        for step in range(2):
            cur_dt[0] = t0 + timedelta(seconds=20 + step * 5)
            cur_mono[0] = 3020.0 + step * 5.0
            mkts = []
            for s in ("S1", "S2", "S3", "S4"):
                mkts.append(_mk_market("gate", symbol=f"{s}USDT", base=s, index_price=1.10, mark_price=1.0, bid=1.0, ask=1.001, timestamp=cur_dt[0]))
                mkts.append(_mk_market("binance", symbol=f"{s}USDT", base=s, index_price=1.0, mark_price=1.0, bid=1.0, ask=1.001, timestamp=cur_dt[0]))
                mkts.append(_mk_market("bybit", symbol=f"{s}USDT", base=s, index_price=1.0, mark_price=1.0, bid=1.0, ask=1.001, timestamp=cur_dt[0]))
            mkts.append(_mk_market("binance", symbol="REALUSDT", base="REAL", index_price=1.15, mark_price=1.0, bid=1.0, ask=1.001, timestamp=cur_dt[0]))
            mkts.append(_mk_market("gate", symbol="REALUSDT", base="REAL", index_price=1.0, mark_price=1.0, bid=1.0, ask=1.001, timestamp=cur_dt[0]))
            mkts.append(_mk_market("bybit", symbol="REALUSDT", base="REAL", index_price=1.0, mark_price=1.0, bid=1.0, ask=1.001, timestamp=cur_dt[0]))
            store.set_all_markets(mkts)
            await svc.run_once()

        # Gate 4 币同拍越线触发两阶段风暴熔断（0 推送、暂停 60s、streak 清零）；Binance REAL 正常直推 P0！
        assert "gate" in svc.radar.serialize_status(now_m=cur_mono[0])["storm_paused_exchanges"]
        assert all(svc.radar._tracks[(s, "gate")].step_streak == 0 for s in ("S1", "S2", "S3", "S4"))
        assert len(notifier.sent) == 1
        assert notifier.sent[0]["symbol"] == "REALUSDT"
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 6. P1-2 来源别名（okex->okx）、SWAP/PERP 衍生品识别与 pair_sig 换对
# ---------------------------------------------------------------------------


def test_p1_2_constituent_aliases_derivative_suffix_and_pair_sig() -> None:
    w_okex = normalize_constituent_weights([IndexComponent(source="OKEx", symbol="INIT-USDT", weight=0.5), IndexComponent(source="MXC", symbol="INIT_USDT", weight=0.5)])
    w_okx = normalize_constituent_weights([IndexComponent(source="okx", symbol="INIT-USDT", weight=0.5), IndexComponent(source="mexc", symbol="INIT_USDT", weight=0.5)])
    assert w_okex == {"okx": 50.0, "mexc": 50.0}
    assert w_okex == w_okx
    anom, _ = has_cold_constituent_anomaly(w_okex, [w_okx])
    assert anom is False

    # 同所切换成 SWAP 合约自动归类为 okx_future
    w_swap = normalize_constituent_weights(
        [
            IndexComponent(source="okx", symbol="INIT-USDT", weight=0.5),
            IndexComponent(source="okx", symbol="INIT-USDT-SWAP", weight=0.5),
        ]
    )
    assert w_swap == {"okx": 50.0, "okx_future": 50.0}
    anom_swap, reason = has_cold_constituent_anomaly(w_swap, [w_okx])
    assert anom_swap is True and "okx_future" in reason

    # 同源 USDT -> USDC 换对可通过 pair_sig 识别
    sig1 = extract_constituent_pair_signature([IndexComponent(source="gate.io", symbol="INIT_USDT", weight=1.0)])
    sig2 = extract_constituent_pair_signature([IndexComponent(source="gate.io", symbol="INIT_USDC", weight=1.0)])
    assert sig1 != sig2

    # G0：通用衍生品/现货后缀归一化 + 严格区分 weight==0.0（显式剔除）与 None（未知）
    assert normalize_constituent_source("BinanceFutures") == "binance_future"
    assert normalize_constituent_source("BitgetFutures") == "bitget_future"
    assert normalize_constituent_source("OKExSwap") == "okx_future"
    assert normalize_constituent_source("GateIoPerp") == "gate_future"
    assert normalize_constituent_source("BinanceSpot") == "binance"
    assert normalize_constituent_source("bitfinex_perp") == "bitfinex_future"
    assert normalize_constituent_source("BybitLinear") == "bybit_future"
    assert normalize_constituent_source("BinanceUSDTM") == "binance_future"
    assert normalize_constituent_source("Bitget_UMCBL") == "bitget_future"
    assert normalize_constituent_source("Gate.io") == "gate"
    assert normalize_constituent_source("HuobiPro") == "htx"

    w_zero_vs_none = normalize_constituent_weights(
        [
            IndexComponent(source="BinanceFutures", symbol="INITUSDT", weight=0.0),
            IndexComponent(source="BitgetFutures", symbol="INITUSDT", weight=0.0),
            IndexComponent(source="Gate", symbol="INIT_USDT", weight=0.5),
            IndexComponent(source="OKX", symbol="INIT-USDT", weight=0.5),
            IndexComponent(source="KuCoin", symbol="INIT-USDT", weight=None),
        ]
    )
    assert w_zero_vs_none == {
        "binance_future": 0.0,
        "bitget_future": 0.0,
        "gate": 50.0,
        "okx": 50.0,
    }
    assert "kucoin" not in w_zero_vs_none


# ---------------------------------------------------------------------------
# 7. Layer 2 Auto-Hotlist（10 币上限 / 迟滞退池 / 30s 改表 P0 vs P1）& P1-5 [转固定]零盲窗接力
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hotlist_lifecycle_30s_diff_p0_vs_p1_and_promote_handoff() -> None:
    db = await connect_database(":memory:", uri=False)
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)
        store = SnapshotStore()
        notifier = _StubNotifier(succeed=True)
        t0 = datetime(2026, 12, 22, 6, 0, 0, tzinfo=UTC)
        cur_dt = [t0]
        cur_mono = [5000.0]

        bn_weights = {"HOT": [("binance", "HOTUSDT", 0.34), ("okx", "HOT-USDT", 0.33), ("bybit", "HOTUSDT", 0.33)]}
        bn_idx_px = {"HOT": 0.200}
        bn_prov = _StubCompProvider(
            "binance",
            lambda m: _comp_snap(
                "binance",
                m.symbol,
                bn_weights.get(m.base, [("binance", m.symbol, 1.0)]),
                index_price=bn_idx_px.get(m.base, 0.200),
            ),
        )
        svc = ArbSentinelService(
            store=store,
            settings_repo=repo,
            index_component_provider=MultiIndexComponentProvider([bn_prov]),
            feishu_notifier=notifier,
            now_fn=lambda: cur_dt[0],
            mono_fn=lambda: cur_mono[0],
        )

        # 连续 2 拍满足前兆（现货 +16% + 溢价 -6%）入热池并首次纯内存留底成分
        for step in range(2):
            cur_dt[0] = t0 + timedelta(seconds=step * 5)
            cur_mono[0] = 5000.0 + step * 5.0
            store.set_all_markets(
                [
                    _mk_market("binance", symbol="HOTUSDT", base="HOT", index_price=0.200, mark_price=0.188, bid=0.188, ask=0.189, prem_pct=-6.0, timestamp=cur_dt[0]) if False else _mk_market("binance", symbol="HOTUSDT", base="HOT", index_price=0.200, mark_price=0.188, bid=0.188, ask=0.189, premium_index_pct=-6.0, timestamp=cur_dt[0]),
                    _mk_market("okx", symbol="HOTUSDT", base="HOT", index_price=0.200, mark_price=0.199, bid=0.199, ask=0.200, premium_index_pct=-0.5, timestamp=cur_dt[0]),
                    _mk_market("gate", symbol="HOTUSDT", base="HOT", market_type=MarketType.SPOT, bid=0.232, ask=0.233, volume_24h_usdt=250_000.0, timestamp=cur_dt[0]),
                ]
            )
            await svc.run_once()

        assert "HOT" in svc.radar._hotlist
        assert svc.radar._hotlist["HOT"].comp_ref["binance"] == {"binance": 34.0, "okx": 33.0, "bybit": 33.0}
        assert len(notifier.sent) == 0

        # +31s：常规小幅权重调整（okx 33%->41%, bybit 33%->25%，指数与盘口未拉偏）-> 第 1 轮挂待确认（10s 快速复核），第 2 轮确认报 P1 降噪
        cur_dt[0] = t0 + timedelta(seconds=36)
        cur_mono[0] = 5036.0
        bn_weights["HOT"] = [("binance", "HOTUSDT", 0.34), ("okx", "HOT-USDT", 0.41), ("bybit", "HOTUSDT", 0.25)]
        store.set_all_markets(
            [
                _mk_market("binance", symbol="HOTUSDT", base="HOT", index_price=0.200, mark_price=0.199, bid=0.199, ask=0.200, premium_index_pct=-0.5, timestamp=cur_dt[0]),
                _mk_market("okx", symbol="HOTUSDT", base="HOT", index_price=0.200, mark_price=0.199, bid=0.199, ask=0.200, premium_index_pct=-0.5, timestamp=cur_dt[0]),
                _mk_market("gate", symbol="HOTUSDT", base="HOT", market_type=MarketType.SPOT, bid=0.232, ask=0.233, volume_24h_usdt=250_000.0, timestamp=cur_dt[0]),
            ]
        )
        await svc.run_once()
        assert len(notifier.sent) == 0  # 第 1 轮待复核，防单拍接口抖动
        assert "binance" in svc.radar._hotlist["HOT"].comp_pending_diff

        # +11s 快速复核第 2 轮仍保持变动 -> 确认发出 P1
        cur_dt[0] = t0 + timedelta(seconds=47)
        cur_mono[0] = 5047.0
        store.set_all_markets(
            [
                _mk_market("binance", symbol="HOTUSDT", base="HOT", index_price=0.200, mark_price=0.199, bid=0.199, ask=0.200, premium_index_pct=-0.5, timestamp=cur_dt[0]),
                _mk_market("okx", symbol="HOTUSDT", base="HOT", index_price=0.200, mark_price=0.199, bid=0.199, ask=0.200, premium_index_pct=-0.5, timestamp=cur_dt[0]),
                _mk_market("gate", symbol="HOTUSDT", base="HOT", market_type=MarketType.SPOT, bid=0.232, ask=0.233, volume_24h_usdt=250_000.0, timestamp=cur_dt[0]),
            ]
        )
        await svc.run_once()
        assert len(notifier.sent) == 1
        assert notifier.sent[0]["kind"] == "price_watch"
        assert notifier.sent[0]["level"] == "normal"
        assert "旧成分" in notifier.sent[0]["text"] and "新成分" in notifier.sent[0]["text"]

        # P1-5：[转固定] 手动哨兵，零盲窗继承热池旧成分；切入 binance_future 后第 1 轮挂待确认并在 8s 快速复核第 2 轮实锤报 S1 P0
        _, saved, prev = await repo.upsert_arb_sentinel_watch(ArbSentinelWatchItem(symbol="HOT"))
        svc.on_watch_upserted(saved, prev_item=prev)
        assert "HOT" not in svc.radar._hotlist
        assert svc._states["HOT"].comp_ref["binance"] == {"binance": 34.0, "okx": 41.0, "bybit": 25.0}

        cur_dt[0] = t0 + timedelta(seconds=53)
        cur_mono[0] = 5053.0
        bn_weights["HOT"] = [("binance", "HOTUSDT", 0.50), ("binance_future", "HOTUSDT", 0.50)]
        store.set_all_markets(
            [
                _mk_market("binance", symbol="HOTUSDT", base="HOT", index_price=0.220, mark_price=0.200, bid=0.200, ask=0.201, timestamp=cur_dt[0]),
                _mk_market("okx", symbol="HOTUSDT", base="HOT", index_price=0.200, mark_price=0.199, bid=0.199, ask=0.200, timestamp=cur_dt[0]),
            ]
        )
        await svc.run_once()
        assert [m for m in notifier.sent if "指数成分异动" in m["text"]] == []
        assert "binance" in svc._states["HOT"].comp_pending_diff

        # 8s 快速复核第 2 轮确认触发 S1 P0
        cur_dt[0] = t0 + timedelta(seconds=62)
        cur_mono[0] = 5062.0
        store.set_all_markets(
            [
                _mk_market("binance", symbol="HOTUSDT", base="HOT", index_price=0.220, mark_price=0.200, bid=0.200, ask=0.201, timestamp=cur_dt[0]),
                _mk_market("okx", symbol="HOTUSDT", base="HOT", index_price=0.200, mark_price=0.199, bid=0.199, ask=0.200, timestamp=cur_dt[0]),
            ]
        )
        await svc.run_once()
        s1_msgs = [m for m in notifier.sent if "指数成分异动" in m["text"]]
        assert len(s1_msgs) == 1
        assert s1_msgs[0]["level"] == "urgent"
        assert "+binance_future(50.0%)" in s1_msgs[0]["text"]

        # 热池 10 币容量上限与 10m 退池验证
        cur_mono[0] = 6000.0
        cur_dt[0] = t0 + timedelta(seconds=1000)
        for pass_i in range(2):
            cur_mono[0] += 5.0
            cur_dt[0] += timedelta(seconds=5)
            mkts = []
            for idx in range(12):
                s = f"CAP{idx}"
                mkts.append(_mk_market("binance", symbol=f"{s}USDT", base=s, index_price=1.05 + idx * 0.01, mark_price=1.0, bid=1.0, ask=1.001, timestamp=cur_dt[0]))
                mkts.append(_mk_market("okx", symbol=f"{s}USDT", base=s, index_price=1.0, mark_price=1.0, bid=1.0, ask=1.001, timestamp=cur_dt[0]))
            store.set_all_markets(mkts)
            await svc.run_once(run_manual=False, run_radar=True)
        assert len(svc.radar._hotlist) == MAX_AUTO_HOTLIST_SYMBOLS

        # 全市场恢复平静并维持超过 600s -> 自动退池释放内存
        for dt_offset in (5.0, HOTLIST_EXIT_HOLD_SECONDS + 10.0):
            cur_mono[0] += dt_offset
            cur_dt[0] += timedelta(seconds=dt_offset)
            mkts = []
            for idx in range(12):
                s = f"CAP{idx}"
                mkts.append(_mk_market("binance", symbol=f"{s}USDT", base=s, index_price=1.0, mark_price=1.0, bid=1.0, ask=1.001, timestamp=cur_dt[0]))
                mkts.append(_mk_market("okx", symbol=f"{s}USDT", base=s, index_price=1.0, mark_price=1.0, bid=1.0, ask=1.001, timestamp=cur_dt[0]))
            store.set_all_markets(mkts)
            await svc.run_once(run_manual=False, run_radar=True)
        assert len(svc.radar._hotlist) == 0
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 8. P0-3 关雷达非空库真 0 拷贝 + P1-5 投递失败不提交 + 401/403/200 鉴权与静音联动 + cache_census
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_3_disabled_radar_zero_copy_on_nonempty_store_and_delivery_retry() -> None:
    db = await connect_database(":memory:", uri=False)
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)
        await repo.set_arb_sentinel_radar_enabled(False)

        calls = 0

        class _CountingStore(SnapshotStore):
            def get_all_markets(self):
                nonlocal calls
                calls += 1
                return super().get_all_markets()

        c_store = _CountingStore()
        c_store.set_all_markets([_mk_market("binance"), _mk_market("okx")])
        svc = ArbSentinelService(store=c_store, settings_repo=repo)
        assert await svc.run_once() is True
        assert calls == 0  # 关雷达且 0 手动哨兵，即使 store 非空也严格 0 拷贝！

        # P1-5：投递失败不写冷却与基线，次拍重试成功
        await repo.set_arb_sentinel_radar_enabled(True)
        svc.on_radar_enabled_changed(True)
        t0 = datetime(2026, 12, 22, 7, 0, 0, tzinfo=UTC)
        cur_dt = [t0]
        cur_mono = [8000.0]
        notifier = _StubNotifier(succeed=False)
        bn_prov = _StubCompProvider(
            "binance",
            lambda m: _comp_snap("binance", m.symbol, [("binance", "RTYUSDT", 0.5), ("binance_future", "RTYUSDT", 0.5)], index_price=1.12),
        )
        svc2 = ArbSentinelService(
            store=SnapshotStore(),
            settings_repo=repo,
            index_component_provider=MultiIndexComponentProvider([bn_prov]),
            feishu_notifier=notifier,
            now_fn=lambda: cur_dt[0],
            mono_fn=lambda: cur_mono[0],
        )
        for step in range(4):
            cur_dt[0] = t0 + timedelta(seconds=step * 5)
            cur_mono[0] = 8000.0 + step * 5.0
            svc2.store.set_all_markets([
                _mk_market("binance", symbol="RTYUSDT", base="RTY", index_price=1.0, mark_price=1.0, bid=1.0, ask=1.001, timestamp=cur_dt[0]),
                _mk_market("okx", symbol="RTYUSDT", base="RTY", index_price=1.0, mark_price=1.0, bid=1.0, ask=1.001, timestamp=cur_dt[0]),
                _mk_market("bybit", symbol="RTYUSDT", base="RTY", index_price=1.0, mark_price=1.0, bid=1.0, ask=1.001, timestamp=cur_dt[0]),
            ])
            await svc2.run_once()
        # 2 拍跳变但首拍投递失败 -> 冷却未写入
        for step in range(2):
            cur_dt[0] = t0 + timedelta(seconds=20 + step * 5)
            cur_mono[0] = 8020.0 + step * 5.0
            svc2.store.set_all_markets([
                _mk_market("binance", symbol="RTYUSDT", base="RTY", index_price=1.12, mark_price=1.0, bid=1.0, ask=1.001, timestamp=cur_dt[0]),
                _mk_market("okx", symbol="RTYUSDT", base="RTY", index_price=1.0, mark_price=1.0, bid=1.0, ask=1.001, timestamp=cur_dt[0]),
                _mk_market("bybit", symbol="RTYUSDT", base="RTY", index_price=1.0, mark_price=1.0, bid=1.0, ask=1.001, timestamp=cur_dt[0]),
            ])
            await svc2.run_once()
        assert len(notifier.sent) == 1
        assert svc2.radar._tracks[("RTY", "binance")].alert_cooldown_until == 0.0
        # 未确认投递时严禁写入雷达晋升保护期与事件记录（即使 RTY 因 12% 指数差被热池自然纳管）
        assert "RTY" in svc2.radar._hotlist
        assert svc2.radar._hotlist["RTY"].promoted_until_mono == 0.0
        assert svc2.radar._hotlist["RTY"].last_event_summary is None

        # 恢复通道后次拍重试成功并提交冷却与热池晋升保护期
        notifier.succeed = True
        cur_dt[0] = t0 + timedelta(seconds=30)
        cur_mono[0] = 8030.0
        svc2.store.set_all_markets([
            _mk_market("binance", symbol="RTYUSDT", base="RTY", index_price=1.12, mark_price=1.0, bid=1.0, ask=1.001, timestamp=cur_dt[0]),
            _mk_market("okx", symbol="RTYUSDT", base="RTY", index_price=1.0, mark_price=1.0, bid=1.0, ask=1.001, timestamp=cur_dt[0]),
            _mk_market("bybit", symbol="RTYUSDT", base="RTY", index_price=1.0, mark_price=1.0, bid=1.0, ask=1.001, timestamp=cur_dt[0]),
        ])
        await svc2.run_once()
        assert len(notifier.sent) == 2
        assert svc2.radar._tracks[("RTY", "binance")].alert_cooldown_until > cur_mono[0]
        assert svc2.radar._hotlist["RTY"].promoted_until_mono > cur_mono[0]
        assert svc2.radar._hotlist["RTY"].last_event_summary is not None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_routes_radar_settings_auth_mute_eviction_and_cache_census(tmp_path) -> None:
    db_path = tmp_path / "radar_v2.db"
    settings = Settings(
        database_url=f"sqlite:///{db_path.as_posix()}",
        dashboard_auth_disabled=False,
        dashboard_password="StrongPassword!123",
        dashboard_totp_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        dashboard_api_token="a" * 64,
        environment="production",
        memory_probe_enabled=False,
    )
    app = create_app(settings=settings, start_collector=False, start_background_workers=False)

    with TestClient(app) as client:
        # 1) 未登录 401
        r_unauth = client.post("/api/triage/sentinels/radar/settings", json={"enabled": False})
        assert r_unauth.status_code == 401

        auth_store: AuthStore = app.state.auth_store
        now_ts = time.time()
        full_tok = "f2" * 32
        mobile_tok = "b3" * 32
        await auth_store.db.execute(
            "INSERT INTO auth_sessions (id_hash, created_at, expires_at, last_seen_at, ip, user_agent, scope) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (session_hash(mobile_tok), now_ts, now_ts + 3600, now_ts, "127.0.0.1", "astro-mobile", "mobile_readonly"),
        )
        await auth_store.db.execute(
            "INSERT INTO auth_sessions (id_hash, created_at, expires_at, last_seen_at, ip, user_agent, scope) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (session_hash(full_tok), now_ts, now_ts + 3600, now_ts, "127.0.0.1", "Chrome", "full"),
        )
        await auth_store.db.commit()

        # 2) 手机只读会话 403
        client.cookies.set(COOKIE_NAME, mobile_tok)
        r_mob = client.post("/api/triage/sentinels/radar/settings", json={"enabled": False})
        assert r_mob.status_code == 403

        # 3) 完整登录会话：总开关切换 + 持久化 + 清空热池
        client.cookies.set(COOKIE_NAME, full_tok)
        svc: ArbSentinelService = app.state.arb_sentinel_service
        # 往热池塞一条虚拟条目验证静音即时驱逐与关闭清空
        svc.radar.promote_to_hotlist(
            "NOISE",
            RadarSymbolSnapshot(
                symbol="NOISE",
                ts=now_ts,
                perps={
                    "binance": RadarPerpQuote("binance", "NOISEUSDT", "NOISEUSDT", "USDT", bid=1.0, ask=1.001, index=1.05),
                    "okx": RadarPerpQuote("okx", "NOISE-USDT-SWAP", "NOISEUSDT", "USDT", bid=1.0, ask=1.001, index=1.0),
                },
            ),
            fetched={},
            now_dt=datetime.now(UTC),
            now_m=100.0,
            all_idx_devs={},
        )
        r_list = client.get("/api/triage/sentinels")
        assert r_list.status_code == 200
        body = r_list.json()
        assert body["radar"]["enabled"] is True
        assert [h["symbol"] for h in body["radar"]["hotlist"]] == ["NOISE"]

        # P1-3 / YAGNI-3：调用现成 POST /api/triage/mute 静音 NOISEUSDT 24h -> 即刻从热池移出
        r_mute = client.post(
            "/api/triage/mute",
            json={"symbol": "NOISEUSDT", "duration_hours": 24, "reason": "改表雷达一键静音"},
        )
        assert r_mute.status_code == 200
        r_after_mute = client.get("/api/triage/sentinels")
        assert r_after_mute.json()["radar"]["hotlist"] == []

        # 关闭雷达总开关 -> 200 并持久化
        r_off = client.post("/api/triage/sentinels/radar/settings", json={"enabled": False})
        assert r_off.status_code == 200
        assert r_off.json()["radar"]["enabled"] is False
        assert svc.radar.enabled is False

        # 重新开启总开关
        r_on = client.post("/api/triage/sentinels/radar/settings", json={"enabled": True})
        assert r_on.status_code == 200
        assert r_on.json()["radar"]["enabled"] is True

        # 4) cache_census 全量登记 5 个雷达容器且均非 missing
        for path in (
            "arb_sentinel_service.radar._tracks",
            "arb_sentinel_service.radar._hotlist",
            "arb_sentinel_service.radar._hotlist_entry_streak",
            "arb_sentinel_service.radar._exchange_storm",
            "arb_sentinel_service.radar._recent_alerts",
        ):
            assert path in cache_census.SERVICE_PATHS
        targets = cache_census.build_census_targets(app.state)
        by_name = {t.name: t for t in targets}
        for path in (
            "arb_sentinel_service.radar._tracks",
            "arb_sentinel_service.radar._hotlist",
            "arb_sentinel_service.radar._hotlist_entry_streak",
            "arb_sentinel_service.radar._exchange_storm",
            "arb_sentinel_service.radar._recent_alerts",
        ):
            assert by_name[path].getter() is not None


# ---------------------------------------------------------------------------
# 9. L2 Carbon 红队回归：P0 冷却解耦/撤表止损/禁覆写 comp_ref + P1 倍率>1/excluded/单所静音/Fail-Closed + P2 orig_q/retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_redteam_p0_cooldown_decoupling_reversal_and_no_silent_comp_overwrite() -> None:
    db = await connect_database(":memory:", uri=False)
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)
        store = SnapshotStore()
        notifier = _StubNotifier(succeed=True)
        t0 = datetime(2026, 12, 22, 9, 0, 0, tzinfo=UTC)
        cur_dt = [t0]
        cur_mono = [9000.0]

        bn_rows = [("binance", "REVUSDT", 0.5), ("okx", "REV-USDT", 0.5)]
        bn_rest_idx = [1.04]
        bn_prov = _StubCompProvider(
            "binance",
            lambda m: _comp_snap("binance", m.symbol, bn_rows, index_price=bn_rest_idx[0]),
        )
        okx_prov = _StubCompProvider(
            "okx",
            lambda m: _comp_snap("okx", m.symbol, [("binance", "REVUSDT", 0.5), ("okx", "REV-USDT", 0.5)], index_price=1.00),
        )
        svc = ArbSentinelService(
            store=store,
            settings_repo=repo,
            index_component_provider=MultiIndexComponentProvider([bn_prov, okx_prov]),
            feishu_notifier=notifier,
            now_fn=lambda: cur_dt[0],
            mono_fn=lambda: cur_mono[0],
        )

        # 1) 基线 4 拍 1.00 -> 2 拍隐式 +4% 跳变（静态成分未变 -> 发 P1，写 alert_cooldown_until=+300s，但不写 comp_alert_cooldown_until）
        for step in range(4):
            cur_dt[0] = t0 + timedelta(seconds=step * 5)
            cur_mono[0] = 9000.0 + step * 5.0
            store.set_all_markets([
                _mk_market("binance", symbol="REVUSDT", base="REV", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
                _mk_market("okx", symbol="REVUSDT", base="REV", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
                _mk_market("bybit", symbol="REVUSDT", base="REV", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
            ])
            await svc.run_once()

        for step in range(2):
            cur_dt[0] = t0 + timedelta(seconds=20 + step * 5)
            cur_mono[0] = 9020.0 + step * 5.0
            store.set_all_markets([
                _mk_market("binance", symbol="REVUSDT", base="REV", index_price=1.04, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
                _mk_market("okx", symbol="REVUSDT", base="REV", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
                _mk_market("bybit", symbol="REVUSDT", base="REV", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
            ])
            await svc.run_once()

        assert len(notifier.sent) == 1
        assert notifier.sent[0]["level"] == "normal"  # P1 隐式跳变
        tr = svc.radar._tracks[("REV", "binance")]
        assert tr.alert_cooldown_until > cur_mono[0] + 200.0
        assert tr.comp_alert_cooldown_until == 0.0  # 未污染成分冷却！

        # 2) 仅 35s 后（远在 300s 冷却内），币安发生真实显式改表（+binance_future 50%）-> 第 1 轮待复核，10s 后第 2 轮实锤报 P0，严禁被 300s 压制或覆写吞掉！
        bn_rows[:] = [("binance", "REVUSDT", 0.5), ("binance_future", "REVUSDT", 0.5)]
        bn_rest_idx[0] = 1.12
        cur_dt[0] = t0 + timedelta(seconds=60)
        cur_mono[0] = 9060.0
        store.set_all_markets([
            _mk_market("binance", symbol="REVUSDT", base="REV", index_price=1.12, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
            _mk_market("okx", symbol="REVUSDT", base="REV", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
            _mk_market("bybit", symbol="REVUSDT", base="REV", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
        ])
        await svc.run_once()
        assert len(notifier.sent) == 1  # 第 1 轮待复核

        # +11s 快速复核第 2 轮仍为新成分 -> 实锤报 P0
        cur_dt[0] = t0 + timedelta(seconds=71)
        cur_mono[0] = 9071.0
        store.set_all_markets([
            _mk_market("binance", symbol="REVUSDT", base="REV", index_price=1.12, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
            _mk_market("okx", symbol="REVUSDT", base="REV", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
            _mk_market("bybit", symbol="REVUSDT", base="REV", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
        ])
        await svc.run_once()
        assert len(notifier.sent) == 2
        assert notifier.sent[1]["level"] == "urgent"
        assert "binance_future" in notifier.sent[1]["text"]

        # 3) 45s 成分冷却期内若再次变更（含连续 2 轮），严禁静默覆写 entry.comp_ref
        saved_ref = dict(svc.radar._hotlist["REV"].comp_ref["binance"])
        bn_rows[:] = [("binance", "REVUSDT", 0.34), ("okx", "REV-USDT", 0.33), ("bybit", "REVUSDT", 0.33)]
        for dt_s, m_s in ((80, 9080.0), (92, 9092.0)):
            svc.radar._hotlist["REV"].next_comp_poll_mono = 0.0
            cur_dt[0] = t0 + timedelta(seconds=dt_s)
            cur_mono[0] = m_s
            store.set_all_markets([
                _mk_market("binance", symbol="REVUSDT", base="REV", index_price=1.12, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
                _mk_market("okx", symbol="REVUSDT", base="REV", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
                _mk_market("bybit", symbol="REVUSDT", base="REV", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
            ])
            await svc.run_once()
        assert svc.radar._hotlist["REV"].comp_ref["binance"] == saved_ref  # 绝不被静默覆写！

        # 4) 反向撤表止损（从 +12% 骤跌回 0%，仍在 300s alert_cooldown 内但过 30s 防抖）-> 绕过 300s 冷却即刻触发反向单飞 P0！
        for step in range(4):
            cur_dt[0] = t0 + timedelta(seconds=105 + step * 5)
            cur_mono[0] = 9105.0 + step * 5.0
            svc.radar._hotlist["REV"].next_comp_poll_mono = cur_mono[0] + 100.0
            store.set_all_markets([
                _mk_market("binance", symbol="REVUSDT", base="REV", index_price=1.12, mark_price=1.10, bid=1.10, ask=1.101, timestamp=cur_dt[0]),
                _mk_market("okx", symbol="REVUSDT", base="REV", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
                _mk_market("bybit", symbol="REVUSDT", base="REV", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
            ])
            await svc.run_once()
        bn_rest_idx[0] = 1.00
        for step in range(2):
            cur_dt[0] = t0 + timedelta(seconds=125 + step * 5)
            cur_mono[0] = 9125.0 + step * 5.0
            svc.radar._hotlist["REV"].next_comp_poll_mono = cur_mono[0] + 100.0
            store.set_all_markets([
                _mk_market("binance", symbol="REVUSDT", base="REV", index_price=1.00, mark_price=1.10, bid=1.10, ask=1.101, timestamp=cur_dt[0]),
                _mk_market("okx", symbol="REVUSDT", base="REV", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
                _mk_market("bybit", symbol="REVUSDT", base="REV", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=cur_dt[0]),
            ])
            await svc.run_once()
        assert len(notifier.sent) == 3
        assert notifier.sent[2]["level"] == "urgent"
        assert "🎯 终结型·吃回归" in notifier.sent[2]["text"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_redteam_p1_p2_multiplier_gt1_excluded_sym_venue_mute_fail_closed_and_usdc_comp() -> None:
    # P1-A：multiplier > 1.0（如 OKX ANTHROPIC 预乘 10x）REST 原价正确乘回 10.0，绝不制造 -90% 假崩盘
    norm_gt1 = normalize_rest_index_price(
        10.0,
        raw_symbol="ANTHROPIC-USDT-SWAP",
        symbol="ANTHROPICUSDT",
        symbol_alias_original_symbol="ANTHROPIC-USDT-SWAP",
        symbol_alias_price_multiplier=10.0,
    )
    assert norm_gt1 == pytest.approx(100.0, rel=1e-6)

    # P1-B：excluded_symbols + 单所单币静音 (INIT, gate) + Fail-Closed 异常回退 + P2-A CEX USDC orig_q 过滤
    db = await connect_database(":memory:", uri=False)
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)
        now_dt = datetime.now(UTC).replace(microsecond=0)
        await repo.set_risk_settings(
            RiskSettings(
                excluded_symbols=["SCAMUSDT"],
                big_spread_alert_mutes=[
                    BigSpreadMute(
                        symbol="INITUSDT",
                        buy_exchange="gate",
                        sell_exchange="*",
                        both_directions=True,
                        until=now_dt + timedelta(hours=24),
                        note="单所单币拉黑",
                        created_at=now_dt,
                    )
                ],
            )
        )
        store = SnapshotStore()
        store.set_all_markets([
            # SCAM 被 excluded_symbols 全局排除
            _mk_market("binance", symbol="SCAMUSDT", base="SCAM", index_price=1.20, mark_price=1.0, bid=1.0, ask=1.001, timestamp=now_dt),
            _mk_market("okx", symbol="SCAMUSDT", base="SCAM", index_price=1.00, mark_price=1.0, bid=1.0, ask=1.001, timestamp=now_dt),
            # INIT 在 gate 被单所拉黑，仅留 binance & okx
            _mk_market("gate", symbol="INITUSDT", base="INIT", index_price=1.30, mark_price=1.0, bid=1.0, ask=1.001, timestamp=now_dt),
            _mk_market("binance", symbol="INITUSDT", base="INIT", index_price=1.00, mark_price=1.0, bid=1.0, ask=1.001, timestamp=now_dt),
            _mk_market("okx", symbol="INITUSDT", base="INIT", index_price=1.00, mark_price=1.0, bid=1.0, ask=1.001, timestamp=now_dt),
        ])
        svc = ArbSentinelService(store=store, settings_repo=repo, now_fn=lambda: now_dt, mono_fn=lambda: 100.0)
        await svc.run_once()
        assert ("SCAM", "binance") not in svc.radar._tracks
        assert ("INIT", "gate") not in svc.radar._tracks
        assert ("INIT", "binance") in svc.radar._tracks

        # 模拟 get_risk_settings() 瞬时异常 -> Fail-Closed 仍保持黑名单生效，绝不放开 SCAM 或 (INIT, gate)
        async def _boom():
            raise RuntimeError("sqlite busy")

        repo.get_risk_settings = _boom  # type: ignore[method-assign]
        await svc.run_once()
        assert ("SCAM", "binance") not in svc.radar._tracks
        assert ("INIT", "gate") not in svc.radar._tracks

        # P2-A：CEX USDC 永续且 original_quote_currency=None 时不得进入 comp_markets
        from app.services.arb_sentinel import extract_symbol_views_batch

        _, _, comp_mkts = extract_symbol_views_batch(
            [
                _mk_market(
                    "okx",
                    symbol="SOLUSDC",
                    base="SOL",
                    quote="USDC",
                    original_quote_currency=None,
                    timestamp=now_dt,
                )
            ],
            {"SOL"},
            now_dt=now_dt,
        )
        assert "okx" not in comp_mkts["SOL"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_hotlist_two_poll_debounce_suppresses_single_gate_drop_jitter() -> None:
    """自动热池 30s 成分轮询遇到 Gate 单拍偶发丢 bybit_future（16.7%→0%→16.7%）必须 0 误报且恢复常规节拍。"""
    db = await connect_database(":memory:", uri=False)
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)
        store = SnapshotStore()
        notifier = _StubNotifier(succeed=True)
        t0 = datetime(2026, 12, 23, 3, 0, 0, tzinfo=UTC)
        cur_dt = [t0]
        cur_mono = [12000.0]

        normal_gate = [
            ("binance", "JITUSDT", 0.333),
            ("okx", "JIT-USDT", 0.25),
            ("bitget", "JITUSDT", 0.25),
            ("bybitfutures", "JITUSDT", 0.167),
        ]
        dropped_gate = [
            ("binance", "JITUSDT", 0.40),
            ("okx", "JIT-USDT", 0.30),
            ("bitget", "JITUSDT", 0.30),
        ]
        gate_rows = list(normal_gate)
        gate_prov = _StubCompProvider(
            "gate",
            lambda m: _comp_snap("gate", m.symbol, gate_rows, index_price=0.20),
        )
        svc = ArbSentinelService(
            store=store,
            settings_repo=repo,
            index_component_provider=MultiIndexComponentProvider([gate_prov]),
            feishu_notifier=notifier,
            now_fn=lambda: cur_dt[0],
            mono_fn=lambda: cur_mono[0],
        )

        # 连续 2 拍入热池并完成正常成分留底
        for step in range(2):
            cur_dt[0] = t0 + timedelta(seconds=step * 5)
            cur_mono[0] = 12000.0 + step * 5.0
            store.set_all_markets(
                [
                    _mk_market("gate", symbol="JITUSDT", base="JIT", index_price=0.200, mark_price=0.188, bid=0.188, ask=0.189, premium_index_pct=-6.0, timestamp=cur_dt[0]),
                    _mk_market("binance", symbol="JITUSDT", base="JIT", index_price=0.200, mark_price=0.199, bid=0.199, ask=0.200, premium_index_pct=-0.5, timestamp=cur_dt[0]),
                    _mk_market("okx", symbol="JITUSDT", base="JIT", market_type=MarketType.SPOT, bid=0.232, ask=0.233, volume_24h_usdt=250_000.0, timestamp=cur_dt[0]),
                ]
            )
            await svc.run_once()
        assert "JIT" in svc.radar._hotlist
        baseline = dict(svc.radar._hotlist["JIT"].comp_ref["gate"])
        assert "bybit_future" in baseline

        # +31s：Gate 单拍偶发丢 bybitfutures -> 挂待确认并 10s 快速复核，0 误报
        gate_rows[:] = dropped_gate
        cur_dt[0] = t0 + timedelta(seconds=36)
        cur_mono[0] = 12036.0
        store.set_all_markets(
            [
                _mk_market("gate", symbol="JITUSDT", base="JIT", index_price=0.200, mark_price=0.188, bid=0.188, ask=0.189, premium_index_pct=-6.0, timestamp=cur_dt[0]),
                _mk_market("binance", symbol="JITUSDT", base="JIT", index_price=0.200, mark_price=0.199, bid=0.199, ask=0.200, premium_index_pct=-0.5, timestamp=cur_dt[0]),
                _mk_market("okx", symbol="JITUSDT", base="JIT", market_type=MarketType.SPOT, bid=0.232, ask=0.233, volume_24h_usdt=250_000.0, timestamp=cur_dt[0]),
            ]
        )
        await svc.run_once()
        assert notifier.sent == []
        assert "gate" in svc.radar._hotlist["JIT"].comp_pending_diff
        assert svc.radar._hotlist["JIT"].next_comp_poll_mono <= 12036.0 + 10.5

        # +11s 复核：Gate 恢复正常 -> 清除待确认，基线未脏，0 误报
        gate_rows[:] = normal_gate
        cur_dt[0] = t0 + timedelta(seconds=47)
        cur_mono[0] = 12047.0
        store.set_all_markets(
            [
                _mk_market("gate", symbol="JITUSDT", base="JIT", index_price=0.200, mark_price=0.188, bid=0.188, ask=0.189, premium_index_pct=-6.0, timestamp=cur_dt[0]),
                _mk_market("binance", symbol="JITUSDT", base="JIT", index_price=0.200, mark_price=0.199, bid=0.199, ask=0.200, premium_index_pct=-0.5, timestamp=cur_dt[0]),
                _mk_market("okx", symbol="JITUSDT", base="JIT", market_type=MarketType.SPOT, bid=0.232, ask=0.233, volume_24h_usdt=250_000.0, timestamp=cur_dt[0]),
            ]
        )
        await svc.run_once()
        assert notifier.sent == []
        assert "gate" not in svc.radar._hotlist["JIT"].comp_pending_diff
        assert svc.radar._hotlist["JIT"].comp_ref["gate"] == baseline
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_hotlist_debounce_redteam_normalized_cross_glitch_promote_preserve_and_timeout_recheck() -> None:
    """红队回归：
    1) 100% 归一化下两轮不同源单拍偶发丢源（先丢 bybitfutures、次拍丢 okx）不得因公共源被动缩放误判连 2 轮；
    2) 单所 REST 超时（仅他所返回）不得丢失该所 10s 快速复核节拍；
    3) 单飞晋升 promote_to_hotlist 不得静默覆写热池兄弟所的 comp_ref 与 comp_pending_diff。
    """
    from app.services.arb_sentinel_radar import (
        ArbSentinelRadarEngine,
        FetchedComponentInfo,
        RadarPerpQuote,
        RadarSymbolSnapshot,
    )

    radar = ArbSentinelRadarEngine()
    now_dt = datetime(2026, 12, 23, 4, 0, 0, tzinfo=UTC)
    snap = RadarSymbolSnapshot(
        symbol="REDT",
        ts=now_dt.timestamp(),
        perps={
            "gate": RadarPerpQuote("gate", "REDT_USDT", "REDTUSDT", "USDT", bid=1.0, ask=1.001, index=1.0, mark=1.0, prem_pct=-6.0),
            "binance": RadarPerpQuote("binance", "REDTUSDT", "REDTUSDT", "USDT", bid=1.0, ask=1.001, index=1.0, mark=1.0, prem_pct=-0.5),
            "okx": RadarPerpQuote("okx", "REDT-USDT-SWAP", "REDTUSDT", "USDT", bid=1.0, ask=1.001, index=1.0, mark=1.0, prem_pct=-0.5),
        },
    )
    gate_base = {"binance": 33.33, "okx": 25.0, "bitget": 25.0, "bybitfutures": 16.67}
    bn_base = {"binance": 50.0, "okx": 50.0}
    radar.promote_to_hotlist(
        "REDT",
        snap,
        fetched={
            "gate": FetchedComponentInfo(weights=gate_base, pair_sig=frozenset(), raw_index_price=1.0),
            "binance": FetchedComponentInfo(weights=bn_base, pair_sig=frozenset(), raw_index_price=1.0),
        },
        now_dt=now_dt,
        now_m=1000.0,
        all_idx_devs={},
    )
    entry = radar._hotlist["REDT"]
    assert entry.comp_ref["gate"] == gate_base
    assert entry.comp_ref["binance"] == bn_base

    # 1) 第 1 拍 Gate 偶发丢 bybitfutures（公共源被动缩放 +6.7%/+5%/+5%）-> streak=1 挂待确认
    drop_bybit = {"binance": 40.0, "okx": 30.0, "bitget": 30.0}
    plans1 = radar.evaluate_hotlist_poll_result(
        "REDT",
        snap,
        {"gate": FetchedComponentInfo(weights=drop_bybit, pair_sig=frozenset(), raw_index_price=1.0)},
        idx_devs={},
        now_dt=now_dt,
        now_m=1030.0,
    )
    assert plans1 == []
    assert entry.comp_pending_diff["gate"][0] == frozenset({"-:bybitfutures"})
    assert entry.comp_pending_diff["gate"][1] == 1
    assert entry.next_comp_poll_mono == pytest.approx(1040.0)

    # 2) 单所 REST 超时：Gate 缺席，仅 binance 返回正常 -> 仍保持 Gate 10s 快速复核，不得退回 30s
    plans_timeout = radar.evaluate_hotlist_poll_result(
        "REDT",
        snap,
        {"binance": FetchedComponentInfo(weights=bn_base, pair_sig=frozenset(), raw_index_price=1.0)},
        idx_devs={},
        now_dt=now_dt,
        now_m=1040.0,
    )
    assert plans_timeout == []
    assert "gate" in entry.comp_pending_diff
    assert entry.next_comp_poll_mono == pytest.approx(1050.0)

    # 3) 第 2 拍 Gate 换丢 okx（bybitfutures 恢复，binance/bitget 仍被动缩放）-> 签名无交集，重置 streak=1，0 误报
    drop_okx = {"binance": 44.44, "bitget": 33.33, "bybitfutures": 22.22}
    plans2 = radar.evaluate_hotlist_poll_result(
        "REDT",
        snap,
        {"gate": FetchedComponentInfo(weights=drop_okx, pair_sig=frozenset(), raw_index_price=1.0)},
        idx_devs={},
        now_dt=now_dt,
        now_m=1050.0,
    )
    assert plans2 == []
    assert entry.comp_pending_diff["gate"][0] == frozenset({"-:okx"})
    assert entry.comp_pending_diff["gate"][1] == 1

    # 4) 此时 binance 触发单飞实锤并调用 promote_to_hotlist(commit_exchanges={"binance"})：
    #    binance 基线更新，但兄弟所 gate 的 comp_ref 与 comp_pending_diff 及 10s 复核节拍必须完整保留！
    bn_new = {"binance": 50.0, "binance_future": 50.0}
    radar.promote_to_hotlist(
        "REDT",
        snap,
        fetched={
            "binance": FetchedComponentInfo(weights=bn_new, pair_sig=frozenset(), raw_index_price=1.10),
            "gate": FetchedComponentInfo(weights=drop_okx, pair_sig=frozenset(), raw_index_price=1.0),
        },
        now_dt=now_dt,
        now_m=1055.0,
        all_idx_devs={},
        commit_exchanges=frozenset({"binance"}),
    )
    assert entry.comp_ref["binance"] == bn_new
    assert entry.comp_ref["gate"] == gate_base
    assert "gate" in entry.comp_pending_diff
    assert entry.next_comp_poll_mono <= 1065.0


# ---------------------------------------------------------------------------
# 11. 跨资产/倍率假跳变防线（[CAT] 美股 $380 vs 1000CAT $0.008）与 P0 三档降噪回归
# ---------------------------------------------------------------------------


def test_cross_asset_price_cluster_and_rest_sanity_block_cat_collision() -> None:
    """根治 [CAT] +4769368% 假跳变：跨资产非 crypto、未核验美股碰撞、单腿错位 index、现货 8x 护栏与 REST 失真。"""
    from app.services.arb_sentinel import extract_symbol_views_batch
    from app.services.arb_sentinel_radar import ArbSentinelRadarEngine, FetchedComponentInfo, StepJumpCandidate

    now_dt = datetime(2026, 12, 23, 9, 0, 0, tzinfo=UTC)

    # 1) 多所加密 1000CAT ($0.008 -> 1x $0.000008) 与 Bitget 未标注美股 CATUSDT ($380) 同名碰撞：
    #    无论雷达还是手动哨兵都必须选出加密主簇，剔除 $380 美股；且保留 Bitget 真正的 1000CATUSDT
    markets = [
        _mk_market("binance", symbol="1000CATUSDT", base="1000CAT", index_price=0.0080, mark_price=0.0080, bid=0.0080, ask=0.00801, volume_24h_usdt=2_000_000.0, timestamp=now_dt),
        _mk_market("bybit", symbol="1000CATUSDT", base="1000CAT", index_price=0.0080, mark_price=0.0080, bid=0.0080, ask=0.00801, volume_24h_usdt=1_500_000.0, timestamp=now_dt),
        _mk_market("bitget", symbol="CATUSDT", base="CAT", index_price=380.0, mark_price=380.0, bid=380.0, ask=380.2, volume_24h_usdt=5_000_000.0, timestamp=now_dt),
        _mk_market("bitget", symbol="1000CATUSDT", base="1000CAT", index_price=0.00805, mark_price=0.00805, bid=0.00805, ask=0.00806, volume_24h_usdt=800_000.0, timestamp=now_dt),
        # 异资产 $380 现货被剔除；真实 3x 孤岛现货 (+200%) 在 8x 护栏内保留
        _mk_market("bitget", symbol="CATUSDT", base="CAT", market_type=MarketType.SPOT, bid=380.0, ask=380.2, volume_24h_usdt=500_000.0, timestamp=now_dt),
        _mk_market("gate", symbol="CATUSDT", base="CAT", market_type=MarketType.SPOT, bid=0.000024, ask=0.0000241, volume_24h_usdt=200_000.0, timestamp=now_dt),
    ]
    snaps = extract_radar_market_snapshots(markets, now_dt=now_dt)
    assert "CAT" in snaps
    cat_snap = snaps["CAT"]
    assert set(cat_snap.perps) == {"binance", "bybit", "bitget"}
    assert cat_snap.perps["bitget"].raw_symbol == "1000CATUSDT"
    assert cat_snap.perps["bitget"].mid == pytest.approx(0.000008055, rel=1e-3)
    assert "bitget" not in cat_snap.spots  # $380 异资产现货被剔除
    assert "gate" in cat_snap.spots  # +200% 真实孤岛现货保留

    # 手动哨兵同步复用价格一致簇（P1-1）
    views, _, _ = extract_symbol_views_batch(markets, target_symbols={"CAT"}, now_dt=now_dt)
    assert views["CAT"].perps["bitget"].raw_symbol == "1000CATUSDT"
    assert "bitget" not in views["CAT"].spots

    # 2) 仅 2 所且 1 美股 ($380) + 1 加密 ($0.000008)：一致簇仅 1 所 < 2，雷达直接跳过
    two_venue_collision = [
        _mk_market("binance", symbol="1000CATUSDT", base="1000CAT", index_price=0.0080, mark_price=0.0080, bid=0.0080, ask=0.00801, timestamp=now_dt),
        _mk_market("bitget", symbol="CATUSDT", base="CAT", index_price=380.0, mark_price=380.0, bid=380.0, ask=380.2, timestamp=now_dt),
    ]
    assert "CAT" not in extract_radar_market_snapshots(two_venue_collision, now_dt=now_dt)

    # 3) 显式 asset_kind="equity" / contract_kind="valuation" 过滤 + 单腿 1000x 损坏 index_price 清洗
    mixed_bad = [
        _mk_market("binance", symbol="NVDAUSDT", base="NVDA", index_price=130.0, mark_price=130.0, bid=130.0, ask=130.1, timestamp=now_dt).model_copy(update={"asset_kind": "equity"}),
        _mk_market("bitget", symbol="NVDAUSDT", base="NVDA", index_price=130.0, mark_price=130.0, bid=130.0, ask=130.1, timestamp=now_dt).model_copy(update={"asset_kind": "equity"}),
        _mk_market("binance", symbol="BADIDXUSDT", base="BADIDX", index_price=1.0, mark_price=1.0, bid=1.0, ask=1.001, timestamp=now_dt),
        _mk_market("bitget", symbol="BADIDXUSDT", base="BADIDX", index_price=1000.0, mark_price=1.0, bid=1.0, ask=1.001, timestamp=now_dt),
    ]
    snaps_bad = extract_radar_market_snapshots(mixed_bad, now_dt=now_dt)
    assert "NVDA" not in snaps_bad
    assert snaps_bad["BADIDX"].perps["bitget"].index is None

    # 4) 单飞评估门禁 3：REST 返回 1000x 失真指数被忽略；若计算后 delta_idx 仍 >150% 直接拦截并置冷却+清连拍
    radar = ArbSentinelRadarEngine()
    radar.set_p0_mode("all")
    snap_ok = extract_radar_market_snapshots(
        [
            _mk_market("binance", symbol="SANUSDT", base="SAN", index_price=1.0, mark_price=1.0, bid=1.0, ask=1.001, timestamp=now_dt),
            _mk_market("bitget", symbol="SANUSDT", base="SAN", index_price=1.05, mark_price=1.0, bid=1.0, ask=1.001, timestamp=now_dt),
        ],
        now_dt=now_dt,
    )["SAN"]
    # REST 1000x 失真应被忽略，沿用快照 +5% 跳变而非变成 +99900%
    cand_normal = StepJumpCandidate(
        symbol="SAN", exchange="bitget", base_idx_dev=0.0, post_idx_dev=5.0, delta_idx=5.0,
        base_perp_dev=0.0, post_perp_dev=0.0, self_ret_pct=5.0, streak=2,
    )
    plan_rest_sanitized = radar.evaluate_singleflight_result(
        cand_normal,
        snap_ok,
        {"bitget": FetchedComponentInfo(weights={"bitget": 100.0}, pair_sig=frozenset(), raw_index_price=1050.0)},
        idx_devs={"binance": 0.0, "bitget": 5.0},
        now_dt=now_dt,
        now_m=1000.0,
    )
    assert plan_rest_sanitized is not None
    assert "+5.0%" in plan_rest_sanitized.title

    # 若快照本身携带 >150% 极端跳变，门禁 3 拦截并写 verify_cooldown_until + 清 step_streak
    tr_san = radar._get_or_create_track("SAN", "bitget", 1000.0)
    tr_san.step_streak = 4
    cand_huge = StepJumpCandidate(
        symbol="SAN", exchange="bitget", base_idx_dev=0.0, post_idx_dev=250.0, delta_idx=250.0,
        base_perp_dev=0.0, post_perp_dev=0.0, self_ret_pct=250.0, streak=4,
    )
    blocked = radar.evaluate_singleflight_result(
        cand_huge,
        snap_ok,
        {"bitget": FetchedComponentInfo(weights={"bitget": 100.0}, pair_sig=frozenset(), raw_index_price=None)},
        idx_devs={"binance": 0.0, "bitget": 250.0},
        now_dt=now_dt,
        now_m=1000.0,
    )
    assert blocked is None
    assert tr_san.step_streak == 0
    assert tr_san.verify_cooldown_until > 1000.0


@pytest.mark.asyncio
async def test_radar_p0_modes_actionable_gating_stoploss_exemption_and_hotlist_p1_cooldown() -> None:
    """验证三档模式（actionable_only/p1_only/all）、非操作降 P1、起爆后撤表止损豁免、热池 P1 300s 独立冷却及接口兼容。"""
    from app.models.arb_sentinel import ArbSentinelRadarSettingsRequest, ArbSentinelWatchStore
    from app.services.arb_sentinel_radar import ArbSentinelRadarEngine, FetchedComponentInfo, StepJumpCandidate

    now_dt = datetime(2026, 12, 23, 9, 30, 0, tzinfo=UTC)

    # 0) 模型向后兼容：旧 JSON 无 radar_p0_mode 默认 actionable_only；请求体不能全空
    legacy_store = ArbSentinelWatchStore.model_validate({"version": 1, "radar_enabled": True, "items": {}})
    assert legacy_store.radar_p0_mode == "actionable_only"
    with pytest.raises(ValueError):
        ArbSentinelRadarSettingsRequest()
    assert ArbSentinelRadarSettingsRequest(enabled=False).p0_mode is None
    assert ArbSentinelRadarSettingsRequest(p0_mode="p1_only").enabled is None

    # 1) 默认 actionable_only：
    #    - 成分调整 / 已砸平 / 盘口受限 / 微弱吃回归 (+0.3% < 0.8%) 一律降为 P1
    radar = ArbSentinelRadarEngine()
    assert radar.p0_mode == "actionable_only"
    snap_flat = extract_radar_market_snapshots(
        [
            _mk_market("binance", symbol="NOISEUSDT", base="NOISE", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=now_dt),
            _mk_market("bybit", symbol="NOISEUSDT", base="NOISE", index_price=1.03, mark_price=1.029, bid=1.029, ask=1.030, timestamp=now_dt),
            _mk_market("okx", symbol="NOISEUSDT", base="NOISE", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=now_dt),
        ],
        now_dt=now_dt,
    )["NOISE"]
    # 盘口已追上（IGNITION_UP_LATE：溢价未达负溢价且吃单成本高）-> actionable=False -> 降 P1
    cand_late = StepJumpCandidate(
        symbol="NOISE", exchange="bybit", base_idx_dev=0.0, post_idx_dev=3.0, delta_idx=3.0,
        base_perp_dev=0.0, post_perp_dev=2.9, self_ret_pct=3.0, streak=2,
    )
    plan_late = radar.evaluate_singleflight_result(
        cand_late,
        snap_flat,
        {"bybit": FetchedComponentInfo(weights={"bybit": 100.0}, pair_sig=frozenset(), raw_index_price=1.03)},
        idx_devs={"binance": 0.0, "okx": 0.0, "bybit": 3.0},
        now_dt=now_dt,
        now_m=2000.0,
    )
    assert plan_late is not None
    assert plan_late.regime == "IGNITION_UP_LATE"
    assert plan_late.level == "normal"
    assert plan_late.kind == "price_watch"
    assert "P1 指数跳变" in plan_late.title

    # 切为 all 模式 -> 同一冷币异常事件恢复发 P0，且不递增 revision 也不清热池
    rev_before = radar.revision
    radar.set_p0_mode("all")
    assert radar.revision == rev_before
    plan_all = radar.evaluate_singleflight_result(
        cand_late,
        snap_flat,
        {"bybit": FetchedComponentInfo(weights={"bybit": 100.0}, pair_sig=frozenset(), raw_index_price=1.03)},
        idx_devs={"binance": 0.0, "okx": 0.0, "bybit": 3.0},
        now_dt=now_dt,
        now_m=2001.0,
    )
    assert plan_all is not None
    assert plan_all.level == "urgent"
    assert "P0 改表雷达" in plan_all.title

    # 2) P0-2 起爆后撤表止损保护：先在 actionable_only 发出真起爆 P0，60s 后突发撤表即使已砸平（best_sp <= 0）也必须豁免发 P0 止损！
    radar.set_p0_mode("actionable_only")
    snap_ign = extract_radar_market_snapshots(
        [
            _mk_market("binance", symbol="STOPUSDT", base="STOP", index_price=1.10, mark_price=1.00, bid=1.00, ask=1.001, timestamp=now_dt),
            _mk_market("okx", symbol="STOPUSDT", base="STOP", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=now_dt),
            _mk_market("bybit", symbol="STOPUSDT", base="STOP", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=now_dt),
        ],
        now_dt=now_dt,
    )["STOP"]
    cand_ign = StepJumpCandidate(
        symbol="STOP", exchange="binance", base_idx_dev=0.0, post_idx_dev=10.0, delta_idx=10.0,
        base_perp_dev=0.0, post_perp_dev=0.0, self_ret_pct=10.0, streak=2,
    )
    plan_ign = radar.evaluate_singleflight_result(
        cand_ign,
        snap_ign,
        {"binance": FetchedComponentInfo(weights={"binance": 100.0}, pair_sig=frozenset(), raw_index_price=1.10)},
        idx_devs={"binance": 10.0, "okx": 0.0, "bybit": 0.0},
        now_dt=now_dt,
        now_m=3000.0,
    )
    assert plan_ign is not None and plan_ign.level == "urgent" and plan_ign.regime == "IGNITION_UP"
    plan_ign.commit()

    # 60s 后反向撤回且盘口已砸平（best_sp = -0.1% <= 0 -> 终结型·已砸平）-> 豁免降级仍发 P0 止损！
    snap_slammed = extract_radar_market_snapshots(
        [
            _mk_market("binance", symbol="STOPUSDT", base="STOP", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=now_dt),
            _mk_market("okx", symbol="STOPUSDT", base="STOP", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=now_dt),
            _mk_market("bybit", symbol="STOPUSDT", base="STOP", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=now_dt),
        ],
        now_dt=now_dt,
    )["STOP"]
    cand_rev = StepJumpCandidate(
        symbol="STOP", exchange="binance", base_idx_dev=10.0, post_idx_dev=0.0, delta_idx=-10.0,
        base_perp_dev=0.0, post_perp_dev=0.0, self_ret_pct=-9.1, streak=2,
    )
    plan_rev = radar.evaluate_singleflight_result(
        cand_rev,
        snap_slammed,
        {"binance": FetchedComponentInfo(weights={"binance": 50.0, "okx": 50.0}, pair_sig=frozenset(), raw_index_price=1.00)},
        idx_devs={"binance": 0.0, "okx": 0.0, "bybit": 0.0},
        now_dt=now_dt,
        now_m=3060.0,
    )
    assert plan_rev is not None
    assert plan_rev.regime == "TERMINATION_HIGH"
    assert "已砸平" in plan_rev.title
    assert plan_rev.level == "urgent"  # 止损豁免生效！
    plan_rev.commit()

    # p1_only 模式：连真起爆也全部降 P1
    radar.set_p0_mode("p1_only")
    plan_p1_only = radar.evaluate_singleflight_result(
        cand_ign,
        snap_ign,
        {"binance": FetchedComponentInfo(weights={"binance": 100.0}, pair_sig=frozenset(), raw_index_price=1.10)},
        idx_devs={"binance": 10.0, "okx": 0.0, "bybit": 0.0},
        now_dt=now_dt,
        now_m=3500.0,
    )
    assert plan_p1_only is not None and plan_p1_only.level == "normal" and "P1 指数跳变" in plan_p1_only.title

    # 3) 热池 single_dom(>=80%) 微调降 P1 + P1 独立 300s 冷却绝不阻塞 50s 后的真 P0 起爆改表（P1-3）
    radar.set_p0_mode("actionable_only")
    snap_hot = extract_radar_market_snapshots(
        [
            _mk_market("gate", symbol="BTWUSDT", base="BTW", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=now_dt),
            _mk_market("bybit", symbol="BTWUSDT", base="BTW", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=now_dt),
        ],
        now_dt=now_dt,
    )["BTW"]
    radar.promote_to_hotlist(
        "BTW",
        snap_hot,
        fetched={"gate": FetchedComponentInfo(weights={"binancealpha": 82.0, "gate": 18.0}, pair_sig=frozenset(), raw_index_price=1.00)},
        now_dt=now_dt,
        now_m=4000.0,
        all_idx_devs={"BTW": {"gate": 0.0, "bybit": 0.0}},
    )
    # 连续 2 轮 single_dom 微调（82% -> 89%，无价差偏离）-> 降为 P1 成分微调，写 300s p1_comp_cooldown_until
    w_tweak1 = {"binancealpha": 89.0, "gate": 11.0}
    assert radar.evaluate_hotlist_poll_result(
        "BTW", snap_hot, {"gate": FetchedComponentInfo(weights=w_tweak1, pair_sig=frozenset(), raw_index_price=1.00)},
        idx_devs={"gate": 0.0, "bybit": 0.0}, now_dt=now_dt, now_m=4030.0,
    ) == []
    p1_plans = radar.evaluate_hotlist_poll_result(
        "BTW", snap_hot, {"gate": FetchedComponentInfo(weights=w_tweak1, pair_sig=frozenset(), raw_index_price=1.00)},
        idx_devs={"gate": 0.0, "bybit": 0.0}, now_dt=now_dt, now_m=4041.0,
    )
    assert len(p1_plans) == 1
    assert p1_plans[0].level == "normal"
    assert "P1 成分微调" in p1_plans[0].title
    p1_plans[0].commit()

    # 30s 后再微调（89% -> 95%，无偏离）-> 被 P1 300s 独立冷却拦下，不刷屏
    w_tweak2 = {"binancealpha": 95.0, "gate": 5.0}
    assert radar.evaluate_hotlist_poll_result(
        "BTW", snap_hot, {"gate": FetchedComponentInfo(weights=w_tweak2, pair_sig=frozenset(), raw_index_price=1.00)},
        idx_devs={"gate": 0.0, "bybit": 0.0}, now_dt=now_dt, now_m=4070.0,
    ) == []
    assert radar.evaluate_hotlist_poll_result(
        "BTW", snap_hot, {"gate": FetchedComponentInfo(weights=w_tweak2, pair_sig=frozenset(), raw_index_price=1.00)},
        idx_devs={"gate": 0.0, "bybit": 0.0}, now_dt=now_dt, now_m=4081.0,
    ) == []

    # 仍在 P1 300s 冷却内（4095s），Gate 突发真起爆改表（指数跳 +10%，负溢价 -9.1%，吃单成本 +0.1%）-> 必须立即放行报 P0！
    snap_hot_boom = extract_radar_market_snapshots(
        [
            _mk_market("gate", symbol="BTWUSDT", base="BTW", index_price=1.10, mark_price=1.00, bid=1.00, ask=1.001, timestamp=now_dt),
            _mk_market("bybit", symbol="BTWUSDT", base="BTW", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=now_dt),
        ],
        now_dt=now_dt,
    )["BTW"]
    w_boom = {"gate_future": 100.0}
    assert radar.evaluate_hotlist_poll_result(
        "BTW", snap_hot_boom, {"gate": FetchedComponentInfo(weights=w_boom, pair_sig=frozenset(), raw_index_price=1.10)},
        idx_devs={"gate": 10.0, "bybit": 0.0}, now_dt=now_dt, now_m=4095.0,
    ) == []
    p0_plans = radar.evaluate_hotlist_poll_result(
        "BTW", snap_hot_boom, {"gate": FetchedComponentInfo(weights=w_boom, pair_sig=frozenset(), raw_index_price=1.10)},
        idx_devs={"gate": 10.0, "bybit": 0.0}, now_dt=now_dt, now_m=4106.0,
    )
    assert len(p0_plans) == 1
    assert p0_plans[0].level == "urgent"
    assert "P0 热池改表" in p0_plans[0].title

    # 4) 持久化与设置更新（不丢热池且落库生效）
    db = await connect_database(":memory:", uri=False)
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)
        saved_mode = await repo.set_arb_sentinel_radar_settings(p0_mode="p1_only")
        assert saved_mode.radar_enabled is True
        assert saved_mode.radar_p0_mode == "p1_only"
        reloaded = await repo.get_arb_sentinel_store()
        assert reloaded.radar_p0_mode == "p1_only"
        saved_off = await repo.set_arb_sentinel_radar_enabled(False)
        assert saved_off.radar_enabled is False
        assert saved_off.radar_p0_mode == "p1_only"  # 仅改 enabled 不丢失 p0_mode

        # 5) 红队回归：冷启动未加载 watch cache 时先切 p0_mode，不得盲置 _cache_loaded=True 吞掉库内手动盯盘项
        await repo.upsert_arb_sentinel_watch(ArbSentinelWatchItem(symbol="INIT"))
        svc_cold = ArbSentinelService(
            store=SnapshotStore(),
            settings_repo=repo,
            index_component_provider=None,
            feishu_notifier=None,
        )
        assert svc_cold._cache_loaded is False
        svc_cold.on_radar_settings_changed(p0_mode="actionable_only")
        assert svc_cold._cache_loaded is False  # 必须保持未加载，确保后续 load_watch_cache 载入 INIT
        await svc_cold.load_watch_cache()
        assert "INIT" in svc_cold._watch_cache
    finally:
        await db.close()

    # 6) 红队回归：单飞起爆 P0 写入 300s 冷却后，若热池 P1 微调携带微弱负噪声 (-0.1%)，绝不覆写 last_alert_delta_sign 阻断后续撤表止损破冷却
    radar_sl = ArbSentinelRadarEngine()
    snap_sl0 = extract_radar_market_snapshots(
        [
            _mk_market("binance", symbol="SLTESTUSDT", base="SLTEST", index_price=1.10, mark_price=1.00, bid=1.00, ask=1.001, timestamp=now_dt),
            _mk_market("okx", symbol="SLTESTUSDT", base="SLTEST", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=now_dt),
        ],
        now_dt=now_dt,
    )["SLTEST"]
    cand_sl_ign = StepJumpCandidate(
        symbol="SLTEST", exchange="binance", base_idx_dev=0.0, post_idx_dev=10.0, delta_idx=10.0,
        base_perp_dev=0.0, post_perp_dev=0.0, self_ret_pct=10.0, streak=2,
    )
    p_ign = radar_sl.evaluate_singleflight_result(
        cand_sl_ign, snap_sl0,
        {"binance": FetchedComponentInfo(weights={"binance": 82.0, "okx": 18.0}, pair_sig=frozenset(), raw_index_price=1.10)},
        idx_devs={"binance": 10.0, "okx": 0.0}, now_dt=now_dt, now_m=5000.0,
    )
    assert p_ign is not None and p_ign.level == "urgent"
    p_ign.commit()
    tr_sl = radar_sl._tracks[("SLTEST", "binance")]
    assert tr_sl.last_alert_delta_sign == 1
    assert tr_sl.last_p0_ignition_sign == 1

    # 30s 后热池发生 1 次 P1 微调且指数轻微回撤 -0.1%（1.10 -> 1.099）-> 绝不覆写 last_alert_delta_sign！
    snap_sl_tweak = extract_radar_market_snapshots(
        [
            _mk_market("binance", symbol="SLTESTUSDT", base="SLTEST", index_price=1.099, mark_price=1.00, bid=1.00, ask=1.001, timestamp=now_dt),
            _mk_market("okx", symbol="SLTESTUSDT", base="SLTEST", index_price=1.00, mark_price=1.00, bid=1.00, ask=1.001, timestamp=now_dt),
        ],
        now_dt=now_dt,
    )["SLTEST"]
    w_sl_tweak = {"binance": 88.0, "okx": 12.0}
    radar_sl.evaluate_hotlist_poll_result(
        "SLTEST", snap_sl_tweak, {"binance": FetchedComponentInfo(weights=w_sl_tweak, pair_sig=frozenset(), raw_index_price=1.099)},
        idx_devs={"binance": 9.9, "okx": 0.0}, now_dt=now_dt, now_m=5030.0,
    )
    p1_tweak = radar_sl.evaluate_hotlist_poll_result(
        "SLTEST", snap_sl_tweak, {"binance": FetchedComponentInfo(weights=w_sl_tweak, pair_sig=frozenset(), raw_index_price=1.099)},
        idx_devs={"binance": 9.9, "okx": 0.0}, now_dt=now_dt, now_m=5041.0,
    )
    assert len(p1_tweak) == 1 and p1_tweak[0].level == "normal"
    p1_tweak[0].commit()
    assert tr_sl.last_alert_delta_sign == 1  # 未被热池 P1 的 -0.1% 噪声翻成 -1！
    assert tr_sl.last_alert_mono == 5000.0
