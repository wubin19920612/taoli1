"""套利结构判别引擎（arb_regime_analyzer）、真盘口非负滑点基准与严控绿灯门禁专项测试。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.db.database import connect_database
from app.db.repositories import AnnouncementRepository, SettingsRepository
from app.db.schema import initialize_schema
from app.exchanges.binance import BinanceAdapter
from app.exchanges.bybit import BybitAdapter
from app.exchanges.okx import OKXAdapter
from app.models.announcement import AnnouncementKind, ExchangeAnnouncement
from app.models.market import MarketSnapshot, MarketType
from app.models.orderbook import OrderBookLevel, OrderBookSnapshot
from app.models.settings import RiskSettings
from app.services.arb_regime_analyzer import (
    BELOW_P50_FLAG_CODE,
    BOTH_OUTLIER_FLAG_CODE,
    FUNDING_RULE_CHANGE_FLAG_CODE,
    FundingRuleChangeIndex,
    HIGH_P50_FLAG_CODE,
    QUOTE_STALE_FLAG_CODE,
    RollingPremiumFundingMemory,
    TRAP_FLAG_CODE,
    analyze_arb_regime,
    build_spot_median_map,
    resolve_leg_premium_pct,
)
from app.services.event_intel_context import EventIntelContextReader
from app.services.orderbook_validator import OrderBookDepthValidator
from app.services.semi_signal_engine import (
    RollingSpreadBaseline,
    SemiSignalEngine,
    SemiSignalRepository,
    baseline_route_key,
)
from app.services.spread_engine import build_directional_opportunity
from app.services.triage_dossier import DossierRouteSpec, TriageDossierService


def _mk_market(
    exchange: str,
    symbol: str,
    bid: float,
    ask: float,
    *,
    market_type: MarketType = MarketType.FUTURE,
    vol: float = 8_000_000.0,
    fr: float | None = 0.01,
    iv: int | None = 8,
    next_time: datetime | None = None,
    cap: float | None = None,
    floor: float | None = None,
    prem: float | None = None,
    mark: float | None = None,
    index: float | None = None,
    now: datetime | None = None,
) -> MarketSnapshot:
    ts = now or datetime(2026, 12, 16, 9, 0, 36, tzinfo=UTC)
    return MarketSnapshot(
        symbol=symbol,
        base=symbol.removesuffix("USDT"),
        quote="USDT",
        exchange=exchange,
        market_type=market_type,
        bid=bid,
        ask=ask,
        bid_size=10_000.0,
        ask_size=10_000.0,
        volume_24h_usdt=vol,
        funding_rate_pct=fr if market_type == MarketType.FUTURE else None,
        funding_interval_hours=iv if market_type == MarketType.FUTURE else None,
        funding_next_time=next_time if market_type == MarketType.FUTURE else None,
        funding_cap_pct=cap if market_type == MarketType.FUTURE else None,
        funding_floor_pct=floor if market_type == MarketType.FUTURE else None,
        premium_index_pct=prem if market_type == MarketType.FUTURE else None,
        mark_price=mark if market_type == MarketType.FUTURE else None,
        index_price=index if market_type == MarketType.FUTURE else None,
        timestamp=ts,
        raw_symbol=f"{symbol.removesuffix('USDT')}-USDT-SWAP" if (exchange == "okx" and market_type == MarketType.FUTURE) else symbol,
    )


def _mk_bard_markets(
    now: datetime,
    *,
    bybit_fr: float = -2.0,
    bybit_next_time: datetime | None = None,
    okx_ask: float = 0.07425,
    bybit_bid: float = 0.07740,
) -> list[MarketSnapshot]:
    return [
        _mk_market(
            "okx", "BARDUSDT", okx_ask - 0.0001, okx_ask,
            fr=-1.0, iv=4, next_time=datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC),
            cap=1.0, floor=-1.0, prem=-16.77, now=now,
        ),
        _mk_market(
            "bybit", "BARDUSDT", bybit_bid, bybit_bid + 0.0001,
            fr=bybit_fr, iv=1, next_time=bybit_next_time or datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC),
            cap=2.0, floor=-2.0, mark=0.07732, index=0.08848, now=now,
        ),
        _mk_market("okx", "BARDUSDT", 0.0875, 0.0877, market_type=MarketType.SPOT, now=now),
        _mk_market("bybit", "BARDUSDT", 0.0886, 0.0888, market_type=MarketType.SPOT, now=now),
    ]


class _StaticAdapter:
    def __init__(self, name: str, book: OrderBookSnapshot | None) -> None:
        self.name = name
        self._book = book

    async def fetch_order_book(self, symbol, market_type, raw_symbol, limit=20):
        return self._book


@pytest.mark.asyncio
async def test_orderbook_ladder_non_negative_same_book_slippage_and_empty_guard() -> None:
    """验证滑点严格以同批 depth20 顶档为基准（杜绝跨快照负滑点 -0.31%）、后置资费覆盖不污染盘口缓存、空盘口不抛 IndexError。"""
    now = datetime(2026, 12, 16, 9, 0, 36, tzinfo=UTC)
    # 模拟 1m10s 前旧快照开仓 +2.78%，而实时 depth20 顶档已拉大到 +3.08%
    buy_m = _mk_market("okx", "BARDUSDT", 0.07420, 0.07425, now=now - timedelta(seconds=70))
    sell_m = _mk_market("bybit", "BARDUSDT", 0.07634, 0.07640, now=now - timedelta(seconds=70))
    opp = build_directional_opportunity(buy_m, sell_m, mode="FF", buy_fee_pct=0.075, sell_fee_pct=0.075, validate_identity=False)
    assert round(opp.open_spread_pct, 2) == 2.78

    buy_book = OrderBookSnapshot(
        exchange="okx", market_type=MarketType.FUTURE, symbol="BARDUSDT", raw_symbol="BARD-USDT-SWAP",
        bids=[OrderBookLevel(price=0.07400, size=20000.0)],
        asks=[
            OrderBookLevel(price=0.07410, size=8000.0),   # ~593U
            OrderBookLevel(price=0.07415, size=10000.0),  # ~741U (+0.07% 在 0.15% band 内)
            OrderBookLevel(price=0.07420, size=30000.0),  # ~2226U (+0.13% 在 0.15% band 内)
        ],
        timestamp=now,
    )
    sell_book = OrderBookSnapshot(
        exchange="bybit", market_type=MarketType.FUTURE, symbol="BARDUSDT", raw_symbol="BARDUSDT",
        bids=[
            OrderBookLevel(price=0.07638, size=8000.0),   # ~611U -> top_open = (0.07638-0.07410)/0.07410 = +3.0769%
            OrderBookLevel(price=0.07633, size=10000.0),
            OrderBookLevel(price=0.07628, size=30000.0),
        ],
        asks=[OrderBookLevel(price=0.07650, size=20000.0)],
        timestamp=now,
    )
    validator = OrderBookDepthValidator([_StaticAdapter("okx", buy_book), _StaticAdapter("bybit", sell_book)])
    risk = RiskSettings()
    res = await validator.evaluate_notional_ladder(opp, risk, notionals=(200.0, 500.0, 1000.0, 3000.0))
    assert res.ok is True
    assert res.top_open_pct is not None and abs(res.top_open_pct - 3.0769) < 0.01
    # 200U 和 500U 全吃顶档，滑点必为 0.00%（绝不能出现负滑点 -0.31%）
    assert res.tiers[0].slippage_loss_pct == 0.0
    assert res.tiers[1].slippage_loss_pct == 0.0
    assert res.tiers[2].slippage_loss_pct is not None and res.tiers[2].slippage_loss_pct > 0.0
    assert res.tiers[3].slippage_loss_pct is not None and res.tiers[3].slippage_loss_pct > res.tiers[2].slippage_loss_pct

    # 后置资费覆盖不影响盘口缓存，且准确更新含息净边际
    res_over = await validator.evaluate_notional_ladder(
        opp, risk, notionals=(200.0, 500.0, 1000.0, 3000.0), funding_edge_override_pct=-7.0
    )
    assert res_over.tiers[0].funding_edge_pct == -7.0
    assert res_over.tiers[0].net_edge_pct is not None and res_over.tiers[0].net_edge_pct < -3.5

    # 空盘口安全返回 ok=False，严禁抛 IndexError
    empty_book = OrderBookSnapshot(
        exchange="okx", market_type=MarketType.FUTURE, symbol="BARDUSDT", raw_symbol="BARD-USDT-SWAP",
        bids=[], asks=[], timestamp=now,
    )
    empty_validator = OrderBookDepthValidator([_StaticAdapter("okx", empty_book), _StaticAdapter("bybit", sell_book)])
    res_empty = await empty_validator.evaluate_notional_ladder(opp, risk, notionals=(200.0,))
    assert res_empty.ok is False and res_empty.top_open_pct is None


@pytest.mark.asyncio
async def test_bardusdt_live_trap_settlement_reset_guard_and_reconcile_dismiss() -> None:
    """复盘 2026-12-16 BARDUSDT（16:58 与 17:00:36 整点重置假顺风）：全链路判 PRICED_IN_FUNDING_TRAP、拦推、红警并巡检撤旧。"""
    t_pre = datetime(2026, 12, 16, 8, 55, 0, tzinfo=UTC)
    t_reset = datetime(2026, 12, 16, 9, 0, 36, tzinfo=UTC)  # 北京 17:00:36 刚结完 36s

    mem = RollingPremiumFundingMemory()
    mem.observe_markets(_mk_bard_markets(t_pre - timedelta(minutes=25), bybit_fr=-1.55), now=t_pre - timedelta(minutes=25))
    mem.observe_markets(_mk_bard_markets(t_pre, bybit_fr=-1.56), now=t_pre)

    # 17:00:36 瞬间：Bybit 重置成 +0.0012%，但溢价仍 -12.61%，OKX 仍 -16.77% / 4h -1.0%
    mkts_reset = _mk_bard_markets(t_reset, bybit_fr=0.0012, bybit_next_time=datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC), okx_ask=0.07425, bybit_bid=0.07634)
    opp_reset = build_directional_opportunity(mkts_reset[0], mkts_reset[1], mode="FF", buy_fee_pct=0.075, sell_fee_pct=0.075, validate_identity=False)
    regime = analyze_arb_regime(
        symbol="BARDUSDT", buy_exchange="okx", buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit", sell_market_type=MarketType.FUTURE,
        markets=mkts_reset, opp=opp_reset, baseline_p50_pct=3.52, delta_from_p50_pct=opp_reset.open_spread_pct - 3.52,
        memory=mem, now=t_reset,
    )
    assert regime.code == "PRICED_IN_FUNDING_TRAP"
    assert regime.direction_advice == "AVOID_BOTH"
    assert regime.sell_leg.reset_suspected is True
    assert regime.sell_leg.effective_funding_rate_pct == pytest.approx(-1.56, abs=0.01)
    assert regime.buy_leg.is_capped is True and regime.buy_leg.cap_source == "exchange"
    assert regime.interval_mismatch == "4h vs 1h"
    assert regime.hourly_net_funding_pct is not None and regime.hourly_net_funding_pct < -1.2
    assert regime.expected_4h_net_funding_pct is not None and regime.expected_4h_net_funding_pct < -5.0
    assert regime.ladder_funding_override_pct is not None and regime.ladder_funding_override_pct < -5.0
    assert regime.spot_spread_pct is not None and abs(regime.spot_spread_pct - 1.02) < 0.25

    # 验证信号引擎不推 ACTIONABLE，并在活跃信号转入陷阱时自动撤旧
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        baseline = RollingSpreadBaseline()
        rk = baseline_route_key("FF", "BARDUSDT", "okx", "future", "bybit", "future")
        for i in range(4):
            baseline.observe(rk, 3.52, int((t_reset - timedelta(minutes=60 - i * 15)).timestamp()))

        engine = SemiSignalEngine(
            baseline=baseline, event_intel=EventIntelContextReader(""), repo=repo, premium_funding_memory=mem,
        )
        # 先模拟 16:58 冲高到 +4.6% 的 BARDUSDT
        mkts_high = _mk_bard_markets(t_reset, bybit_fr=-2.0, okx_ask=0.07400, bybit_bid=0.07750)
        opp_high = build_directional_opportunity(mkts_high[0], mkts_high[1], mode="FF", buy_fee_pct=0.075, sell_fee_pct=0.075, validate_identity=False)
        actionable = await engine.evaluate_spread_opportunities([opp_high], mkts_high, RiskSettings(), now=t_reset)
        assert actionable == []
        assert any(
            w.symbol == "BARDUSDT" and any(f["code"] == TRAP_FLAG_CODE for f in w.red_flags)
            for w in engine._watch_queue
        )

        # 模拟一条先前已入库的活跃 BARDUSDT 信号，巡检发现已转入 PRICED_IN_FUNDING_TRAP 时必须立刻撤旧
        from app.services.semi_signal_engine import SemiAutoSignalCandidate, signal_key_for_route
        now_ms = int(t_reset.timestamp() * 1000)
        fake_active = SemiAutoSignalCandidate(
            signal_id="bard-active-1",
            signal_key=signal_key_for_route("SPREAD_REVERSION", "FF", "BARDUSDT", "okx", "future", "bybit", "future"),
            strategy_type="SPREAD_REVERSION", tier="ACTIONABLE", symbol="BARDUSDT", pair_type="FF",
            route={"symbol": "BARDUSDT", "pair_type": "FF", "buy_exchange": "okx", "buy_market_type": "future", "sell_exchange": "bybit", "sell_market_type": "future"},
            metrics={"open_spread_pct": 4.5}, red_flags=(), score=80.0,
            expires_at_ms=now_ms + 180_000, created_at_ms=now_ms - 30_000,
        )
        await repo.upsert_actionable(fake_active, now_ms=now_ms)
        dismissed = await engine.reconcile_active_signals([opp_high], markets=mkts_high, risk_settings=RiskSettings(), now=t_reset)
        assert dismissed == 1
        rec = await repo.get("bard-active-1")
        assert rec is not None and rec["status"] == "INVALIDATED" and "僵局" in rec["dismiss_reason"]

        # 验证研判详情页直接 RED_BLOCKED 且返回完整 regime_analysis
        dossier_svc = TriageDossierService(
            baseline=baseline, event_intel=EventIntelContextReader(""), premium_funding_memory=mem,
        )
        app_state = SimpleNamespace(
            snapshot_store=SimpleNamespace(get_all_markets=lambda: mkts_reset, get_opportunities=lambda: [opp_reset]),
            settings_repo=SettingsRepository(db),
            orderbook_validator=None,
            history_repo=None,
            announcement_repo=AnnouncementRepository(db),
            astro_client=None,
            fake_opportunity_scorer=None,
            market_collector=None,
            settings=SimpleNamespace(mobile_max_leverage=10),
        )
        dossier = await dossier_svc.build_dossier(
            app_state,
            DossierRouteSpec("BARDUSDT", "FF", "okx", MarketType.FUTURE, "bybit", MarketType.FUTURE),
            now=t_reset,
        )
        assert dossier["verdict"]["level"] == "RED_BLOCKED"
        assert any(f["code"] == TRAP_FLAG_CODE for f in dossier["verdict"]["hard_flags"])
        assert dossier["regime_analysis"]["code"] == "PRICED_IN_FUNDING_TRAP"
        assert dossier["regime_analysis"]["direction_advice"] == "AVOID_BOTH"
    finally:
        await db.close()


def test_regime_dag_all_golden_windows_exemption_and_symmetry() -> None:
    """验证：①爆仓大肉豁免 ②极正逼空对称拦截 ③冷启拦截 ④溢价骤降滞后正开不锁死 ⑤溢价初起双向区分 ⑥周期变更正交叠加 ⑦仅现货中位兜底。"""
    now = datetime(2026, 12, 16, 10, 0, 30, tzinfo=UTC)

    # 1) 爆仓大肉豁免（P50=1.2%, 4h资费=-1.2%, 突发爆仓插针 open=+7.5% → 净赚+6.15% 不得误杀成僵局）
    m_buy = _mk_market("okx", "SPIKEUSDT", 1.000, 1.000, fr=-0.2, iv=4, prem=-2.5, now=now)
    m_sell = _mk_market("bybit", "SPIKEUSDT", 1.078, 1.079, fr=-0.35, iv=1, prem=-1.6, now=now)
    opp_spike = build_directional_opportunity(m_buy, m_sell, mode="FF", buy_fee_pct=0.075, sell_fee_pct=0.075, validate_identity=False)
    r_spike = analyze_arb_regime(
        symbol="SPIKEUSDT", buy_exchange="okx", buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit", sell_market_type=MarketType.FUTURE,
        markets=[m_buy, m_sell], opp=opp_spike, baseline_p50_pct=1.2, delta_from_p50_pct=opp_spike.open_spread_pct - 1.2,
        now=now,
    )
    assert r_spike.code != "PRICED_IN_FUNDING_TRAP"

    # 2) 极正逼空对称拦截（买腿 1h +2.0% 付息 vs 卖腿 4h +1.0% 收息，4h净亏-7% 且价差+3.2%）
    m_sq_b = _mk_market("bybit", "SQUEEZEUSDT", 1.000, 1.000, fr=2.0, iv=1, next_time=now + timedelta(minutes=40), cap=2.0, floor=-2.0, prem=None, now=now)
    m_sq_s = _mk_market("okx", "SQUEEZEUSDT", 1.033, 1.034, fr=1.0, iv=4, next_time=now + timedelta(hours=2), cap=1.0, floor=-1.0, prem=None, now=now)
    opp_sq = build_directional_opportunity(m_sq_b, m_sq_s, mode="FF", buy_fee_pct=0.075, sell_fee_pct=0.075, validate_identity=False)
    r_sq = analyze_arb_regime(
        symbol="SQUEEZEUSDT", buy_exchange="bybit", buy_market_type=MarketType.FUTURE,
        sell_exchange="okx", sell_market_type=MarketType.FUTURE,
        markets=[m_sq_b, m_sq_s], opp=opp_sq, baseline_p50_pct=3.0, now=now,
    )
    assert r_sq.code == "PRICED_IN_FUNDING_TRAP" and r_sq.direction_advice == "AVOID_BOTH"

    # 3) 冷启无记忆且无 P50：溢价 -12% + open(3%) + 4h(-7%) <= 0 → 直接判陷阱
    mkts_cold = _mk_bard_markets(now, bybit_fr=-2.0, okx_ask=0.07425, bybit_bid=0.07660)
    opp_cold = build_directional_opportunity(mkts_cold[0], mkts_cold[1], mode="FF", buy_fee_pct=0.075, sell_fee_pct=0.075, validate_identity=False)
    r_cold = analyze_arb_regime(
        symbol="BARDUSDT", buy_exchange="okx", buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit", sell_market_type=MarketType.FUTURE,
        markets=mkts_cold, opp=opp_cold, baseline_p50_pct=None, memory=None, now=now,
    )
    assert r_cold.code == "PRICED_IN_FUNDING_TRAP"

    # 4) 黄金窗口 1：PREMIUM_COLLAPSE_LAG（30m 前溢价 -12%，现溢价骤降至 -0.15%，即使刚过整点 raw_fr=-0.04% 也不锁死！）
    mem_col = RollingPremiumFundingMemory()
    mem_col.observe_markets([
        _mk_market("okx", "LAGUSDT", 1.0, 1.0, fr=-1.0, iv=4, prem=-12.0, now=now - timedelta(minutes=30)),
        _mk_market("bybit", "LAGUSDT", 1.035, 1.036, fr=-2.0, iv=1, prem=-10.0, now=now - timedelta(minutes=30)),
    ], now=now - timedelta(minutes=30))
    m_col_b = _mk_market("okx", "LAGUSDT", 1.000, 1.000, fr=-0.05, iv=4, next_time=now + timedelta(hours=3, minutes=59), prem=-0.15, now=now)
    m_col_s = _mk_market("bybit", "LAGUSDT", 1.028, 1.029, fr=-0.04, iv=1, next_time=now + timedelta(minutes=59, seconds=30), prem=-0.12, now=now)
    opp_col = build_directional_opportunity(m_col_b, m_col_s, mode="FF", buy_fee_pct=0.075, sell_fee_pct=0.075, validate_identity=False)
    r_col = analyze_arb_regime(
        symbol="LAGUSDT", buy_exchange="okx", buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit", sell_market_type=MarketType.FUTURE,
        markets=[m_col_b, m_col_s], opp=opp_col, baseline_p50_pct=3.5, memory=mem_col, now=now,
    )
    assert r_col.sell_leg.reset_suspected is False  # 真溢价崩塌不得误触发防抖锁死
    assert r_col.code == "PREMIUM_COLLAPSE_LAG" and r_col.direction_advice == "OPEN_FORWARD"

    # 5) 黄金窗口 2：PREMIUM_SURGE_LAG 方向对称（逆风标 WATCH_REVERSE，顺风标 WATCH_FORWARD_CARRY）
    mem_srg = RollingPremiumFundingMemory()
    mem_srg.observe_markets([
        _mk_market("okx", "SRGUSDT", 1.0, 1.0, fr=-0.01, iv=4, prem=-0.1, now=now - timedelta(minutes=25)),
        _mk_market("bybit", "SRGUSDT", 1.002, 1.003, fr=-0.02, iv=1, prem=-0.1, now=now - timedelta(minutes=25)),
    ], now=now - timedelta(minutes=25))
    # 5a: 卖腿 1h 刚飙出 -0.8% 负资费，价差仍仅 +0.20% → 关注反开
    ms_b = _mk_market("okx", "SRGUSDT", 1.000, 1.000, fr=-0.05, iv=4, prem=-0.4, now=now)
    ms_s = _mk_market("bybit", "SRGUSDT", 1.002, 1.003, fr=-0.80, iv=1, prem=-2.2, now=now)
    opp_srg_rev = build_directional_opportunity(ms_b, ms_s, mode="FF", validate_identity=False)
    r_srg_rev = analyze_arb_regime(
        symbol="SRGUSDT", buy_exchange="okx", buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit", sell_market_type=MarketType.FUTURE,
        markets=[ms_b, ms_s], opp=opp_srg_rev, memory=mem_srg, now=now,
    )
    assert r_srg_rev.code == "PREMIUM_SURGE_LAG" and r_srg_rev.direction_advice == "WATCH_REVERSE"

    # 5b: 反方向（本方向即顺息正开：买腿 1h -0.8% 收息，价差仍仅 -0.1% → WATCH_FORWARD_CARRY，绝不误提示反开！）
    opp_srg_fwd = build_directional_opportunity(ms_s, ms_b, mode="FF", validate_identity=False)
    r_srg_fwd = analyze_arb_regime(
        symbol="SRGUSDT", buy_exchange="bybit", buy_market_type=MarketType.FUTURE,
        sell_exchange="okx", sell_market_type=MarketType.FUTURE,
        markets=[ms_b, ms_s], opp=opp_srg_fwd, memory=mem_srg, now=now,
    )
    assert r_srg_fwd.code == "PREMIUM_SURGE_LAG" and r_srg_fwd.direction_advice == "WATCH_FORWARD_CARRY"

    # 6) 黄金窗口 3：FundingRuleChangeIndex 精准匹配周期/上限公告、排除股息分红，且正交不覆盖主风险态
    fr_idx = FundingRuleChangeIndex()
    fr_idx.load_announcements([
        ExchangeAnnouncement(
            id="a1", exchange="bitget", announcement_id="1", kind=AnnouncementKind.OTHER,
            title="Bitget to adjust funding rate interval for ARKUSDT perpetual futures",
            title_zh="关于 ARKUSDT永续合约资金费率时间周期调整的公告",
            url="https://bitget.com/1", source="official", symbols=["ARKUSDT"],
            published_at=now - timedelta(hours=6), fetched_at=now,
        ),
        ExchangeAnnouncement(
            id="a2", exchange="binance", announcement_id="2", kind=AnnouncementKind.OTHER,
            title="Notice of Updates on Special Dividend Funding Amount of EWYUSDT",
            title_zh="关于 EWYUSDT 永续合约特别分红资金金额更新的通知",
            url="https://binance.com/2", source="official", symbols=["EWYUSDT"],
            published_at=now - timedelta(hours=2), fetched_at=now,
        ),
        ExchangeAnnouncement(
            id="a3", exchange="bybit", announcement_id="3", kind=AnnouncementKind.OTHER,
            title="Changes to Funding Rate Limits for BARDUSDT Perpetual Contracts",
            title_zh="BARDUSDT 永续合约资金费率限额调整",
            url="https://bybit.com/3", source="official", symbols=["BARDUSDT"],
            published_at=now - timedelta(hours=3), fetched_at=now,
        ),
    ], now=now)
    assert len(fr_idx.match_symbol("ARKUSDT", buy_exchange="bitget", sell_exchange="binance", now=now)) == 1
    assert fr_idx.match_symbol("EWYUSDT", buy_exchange="binance", sell_exchange="bybit", now=now) == []  # 股息不误归类
    # 正交验证：BARDUSDT 同时命中限额公告与僵局时，主状态仍为 PRICED_IN_FUNDING_TRAP，同时 rule_change_active=True
    r_ortho = analyze_arb_regime(
        symbol="BARDUSDT", buy_exchange="okx", buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit", sell_market_type=MarketType.FUTURE,
        markets=mkts_cold, opp=opp_cold, baseline_p50_pct=3.5, funding_rule_index=fr_idx, now=now,
    )
    assert r_ortho.code == "PRICED_IN_FUNDING_TRAP" and r_ortho.rule_change_active is True

    # 7) 溢价兜底只认现货中位，绝不被集体贴水永续污染
    perp_only = [
        _mk_market("binance", "NOPUSDT", 0.88, 0.881, prem=None, mark=None, index=None, now=now),
        _mk_market("bybit", "NOPUSDT", 0.88, 0.881, prem=None, mark=None, index=None, now=now),
        _mk_market("okx", "NOPUSDT", 0.87, 0.871, prem=None, mark=None, index=None, now=now),
    ]
    spot_meds = build_spot_median_map(perp_only, now=now)
    assert "NOPUSDT" not in spot_meds
    p_val, p_src = resolve_leg_premium_pct(perp_only[2], spot_median_price=spot_meds.get("NOPUSDT"))
    assert p_val is None and p_src == "unavailable"


@pytest.mark.asyncio
async def test_dossier_strict_green_light_gates_and_collapse_exemption() -> None:
    """验证详情页绿灯收严（陈旧报价/跌破P50/高P50/双腿偏离均降黄灯），且 PREMIUM_COLLAPSE_LAG 豁免旧高 P50 冲突告警。"""
    now = datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC)
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        baseline = RollingSpreadBaseline()
        rk = baseline_route_key("FF", "TESTUSDT", "okx", "future", "bybit", "future")
        for i in range(4):
            baseline.observe(rk, 2.50, int((now - timedelta(minutes=60 - i * 15)).timestamp()))

        # 报价陈旧 70s + 当前开仓 +1.8% 跌破 P50(2.5%) + P50=2.5% 结构性偏高
        m_b = _mk_market("okx", "TESTUSDT", 1.000, 1.000, fr=0.01, iv=8, prem=-0.2, now=now - timedelta(seconds=70))
        m_s = _mk_market("bybit", "TESTUSDT", 1.018, 1.019, fr=0.01, iv=8, prem=-0.2, now=now - timedelta(seconds=70))
        opp = build_directional_opportunity(m_b, m_s, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)

        buy_book = OrderBookSnapshot(
            exchange="okx", market_type=MarketType.FUTURE, symbol="TESTUSDT", raw_symbol="TEST-USDT-SWAP",
            bids=[OrderBookLevel(price=0.999, size=5000)], asks=[OrderBookLevel(price=1.000, size=5000)], timestamp=now,
        )
        sell_book = OrderBookSnapshot(
            exchange="bybit", market_type=MarketType.FUTURE, symbol="TESTUSDT", raw_symbol="TESTUSDT",
            bids=[OrderBookLevel(price=1.018, size=5000)], asks=[OrderBookLevel(price=1.019, size=5000)], timestamp=now,
        )
        validator = OrderBookDepthValidator([_StaticAdapter("okx", buy_book), _StaticAdapter("bybit", sell_book)])

        dossier_svc = TriageDossierService(baseline=baseline, event_intel=EventIntelContextReader(""))
        app_state = SimpleNamespace(
            snapshot_store=SimpleNamespace(get_all_markets=lambda: [m_b, m_s], get_opportunities=lambda: [opp]),
            settings_repo=SettingsRepository(db),
            orderbook_validator=validator,
            history_repo=None,
            announcement_repo=AnnouncementRepository(db),
            astro_client=None,
            fake_opportunity_scorer=None,
            market_collector=None,
            settings=SimpleNamespace(mobile_max_leverage=10),
        )
        d = await dossier_svc.build_dossier(
            app_state, DossierRouteSpec("TESTUSDT", "FF", "okx", MarketType.FUTURE, "bybit", MarketType.FUTURE), now=now
        )
        codes = {w["code"] for w in d["verdict"]["soft_warnings"]}
        assert d["verdict"]["level"] == "AMBER_CAUTION"
        assert QUOTE_STALE_FLAG_CODE in codes
        assert HIGH_P50_FLAG_CODE in codes
        assert BELOW_P50_FLAG_CODE in codes

        # PREMIUM_COLLAPSE_LAG 场景：新鲜报价下豁免 HIGH_P50 / BELOW_P50
        mem = RollingPremiumFundingMemory()
        mem.observe_markets([
            _mk_market("okx", "TESTUSDT", 1.0, 1.0, fr=-1.0, iv=4, prem=-10.0, now=now - timedelta(minutes=25)),
            _mk_market("bybit", "TESTUSDT", 1.03, 1.031, fr=-1.5, iv=1, prem=-9.0, now=now - timedelta(minutes=25)),
        ], now=now - timedelta(minutes=25))
        m_b_fresh = _mk_market("okx", "TESTUSDT", 1.000, 1.000, fr=-0.02, iv=4, prem=-0.1, now=now)
        m_s_fresh = _mk_market("bybit", "TESTUSDT", 1.018, 1.019, fr=-0.02, iv=1, prem=-0.1, now=now)
        opp_fresh = build_directional_opportunity(m_b_fresh, m_s_fresh, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)
        dossier_svc2 = TriageDossierService(baseline=baseline, event_intel=EventIntelContextReader(""), premium_funding_memory=mem)
        app_state2 = SimpleNamespace(**{**app_state.__dict__, "snapshot_store": SimpleNamespace(get_all_markets=lambda: [m_b_fresh, m_s_fresh], get_opportunities=lambda: [opp_fresh])})
        d2 = await dossier_svc2.build_dossier(
            app_state2, DossierRouteSpec("TESTUSDT", "FF", "okx", MarketType.FUTURE, "bybit", MarketType.FUTURE), now=now
        )
        codes2 = {w["code"] for w in d2["verdict"]["soft_warnings"]}
        assert d2["regime_analysis"]["code"] == "PREMIUM_COLLAPSE_LAG"
        assert HIGH_P50_FLAG_CODE not in codes2 and BELOW_P50_FLAG_CODE not in codes2
        assert d2["verdict"]["level"] == "GREEN_FOCUS"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_exchange_adapters_parse_cap_floor_and_premium_zero_extra_http() -> None:
    """验证 OKX / Bybit / Binance 从既有接口零额外请求解析 funding_cap_pct / funding_floor_pct / premium_index_pct。"""
    # OKX
    okx = OKXAdapter()
    async def _okx_get(url: str):
        if "tickers" in url:
            return {"data": [{"instId": "BARD-USDT-SWAP", "bidPx": "0.074", "askPx": "0.0742", "volCcyQuote24h": "7000000"}]}
        if "funding-rate" in url:
            return {"data": [{"instId": "BARD-USDT-SWAP", "fundingRate": "-0.01", "maxFundingRate": "0.01", "minFundingRate": "-0.01", "premium": "-0.1677", "fundingTime": "1797422400000", "nextFundingTime": "1797436800000"}]}
        return {"data": []}
    okx.get_json = _okx_get  # type: ignore[method-assign]
    okx_rows = await okx.fetch_future_tickers()
    assert len(okx_rows) == 1
    assert okx_rows[0].funding_cap_pct == pytest.approx(1.0)
    assert okx_rows[0].funding_floor_pct == pytest.approx(-1.0)
    assert okx_rows[0].premium_index_pct == pytest.approx(-16.77)

    # Bybit
    bybit = BybitAdapter()
    bybit_rows = bybit._parse([{"symbol": "BARDUSDT", "bid1Price": "0.076", "ask1Price": "0.0762", "fundingRate": "-0.02", "fundingCap": "0.02", "fundingIntervalHour": "1", "markPrice": "0.0773", "indexPrice": "0.0885"}], MarketType.FUTURE)
    assert len(bybit_rows) == 1
    assert bybit_rows[0].funding_cap_pct == pytest.approx(2.0)
    assert bybit_rows[0].funding_floor_pct == pytest.approx(-2.0)

    # Binance（仅特殊调整合约有 cap/floor，常规合约留 None 不伪造）
    bn = BinanceAdapter()
    async def _bn_get(url: str):
        if "bookTicker" in url:
            return [{"symbol": "BARDUSDT", "bidPrice": "0.076", "askPrice": "0.0762"}, {"symbol": "BTCUSDT", "bidPrice": "90000", "askPrice": "90001"}]
        if "premiumIndex" in url:
            return [{"symbol": "BARDUSDT", "lastFundingRate": "-0.02", "markPrice": "0.077", "indexPrice": "0.088"}, {"symbol": "BTCUSDT", "lastFundingRate": "0.0001", "markPrice": "90000", "indexPrice": "90000"}]
        if "fundingInfo" in url:
            return [{"symbol": "BARDUSDT", "fundingIntervalHours": 1, "adjustedFundingRateCap": "0.02", "adjustedFundingRateFloor": "-0.02"}]
        if "ticker/24hr" in url:
            return []
        return {"symbols": []}
    bn.get_json = _bn_get  # type: ignore[method-assign]
    bn_rows = {r.symbol: r for r in await bn.fetch_future_tickers()}
    assert bn_rows["BARDUSDT"].funding_cap_pct == pytest.approx(2.0)
    assert bn_rows["BARDUSDT"].funding_floor_pct == pytest.approx(-2.0)
    assert bn_rows["BARDUSDT"].funding_interval_hours == 1
    assert bn_rows["BTCUSDT"].funding_cap_pct is None and bn_rows["BTCUSDT"].funding_interval_hours == 8


@pytest.mark.asyncio
async def test_redteam_audit_fixes_sub4h_drag_reset_immediate_surge_guard_and_sql_filter() -> None:
    """红队盲审 5 项回归：双 1h 高频 4h 扣减、整点重置不穿透近端结算与资费流、SURGE 排除 collapsing/高P50、SQL 过滤与最新排序。"""
    now = datetime(2026, 12, 16, 9, 0, 36, tzinfo=UTC)

    # 1) 双 1h 同周期逆风（无 interval_mismatch）也必须启用 4h 保守扣减
    m_1h_b = _mk_market("binance", "FASTUSDT", 1.0, 1.0, fr=-0.2, iv=1, next_time=now + timedelta(minutes=40), prem=-1.0, now=now)
    m_1h_s = _mk_market("bybit", "FASTUSDT", 1.01, 1.011, fr=-0.8, iv=1, next_time=now + timedelta(minutes=40), prem=-2.5, now=now)
    opp_1h = build_directional_opportunity(m_1h_b, m_1h_s, mode="FF", validate_identity=False)
    r_1h = analyze_arb_regime(
        symbol="FASTUSDT", buy_exchange="binance", buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit", sell_market_type=MarketType.FUTURE,
        markets=[m_1h_b, m_1h_s], opp=opp_1h, now=now,
    )
    assert r_1h.interval_mismatch is None
    assert r_1h.ladder_funding_override_pct is not None and r_1h.ladder_funding_override_pct <= -2.0
    assert r_1h.conservative_funding_drag_pct is not None and r_1h.conservative_funding_drag_pct <= -2.0

    # 2) PREMIUM_SURGE_LAG 严禁在 collapsing 或高 P50 下误判；且 surging 配 0.15%/h 能真实命中（非死分支）
    mem_col = RollingPremiumFundingMemory()
    mem_col.observe_markets([
        _mk_market("okx", "COLUSDT", 1.0, 1.0, fr=-1.0, iv=4, prem=-10.0, now=now - timedelta(minutes=30)),
        _mk_market("bybit", "COLUSDT", 1.005, 1.006, fr=-1.8, iv=1, prem=-9.0, now=now - timedelta(minutes=30)),
    ], now=now - timedelta(minutes=30))
    mc_b = _mk_market("okx", "COLUSDT", 1.0, 1.0, fr=-0.1, iv=4, prem=-0.2, now=now)
    mc_s = _mk_market("bybit", "COLUSDT", 1.004, 1.005, fr=-0.6, iv=1, prem=-0.3, now=now)
    opp_col_low = build_directional_opportunity(mc_b, mc_s, mode="FF", validate_identity=False)
    r_col_low = analyze_arb_regime(
        symbol="COLUSDT", buy_exchange="okx", buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit", sell_market_type=MarketType.FUTURE,
        markets=[mc_b, mc_s], opp=opp_col_low, baseline_p50_pct=0.2, memory=mem_col, now=now,
    )
    assert r_col_low.premium_trend == "collapsing"
    assert r_col_low.code != "PREMIUM_SURGE_LAG"

    mem_srg = RollingPremiumFundingMemory()
    mem_srg.observe_markets([
        _mk_market("okx", "MIDSRGUSDT", 1.0, 1.0, fr=0.01, iv=4, prem=0.05, now=now - timedelta(minutes=20)),
        _mk_market("bybit", "MIDSRGUSDT", 1.002, 1.003, fr=0.01, iv=1, prem=0.05, now=now - timedelta(minutes=20)),
    ], now=now - timedelta(minutes=20))
    ms_b = _mk_market("okx", "MIDSRGUSDT", 1.0, 1.0, fr=0.20, iv=1, prem=2.1, now=now)
    ms_s = _mk_market("bybit", "MIDSRGUSDT", 1.002, 1.003, fr=0.04, iv=1, prem=0.3, now=now)
    opp_midsrg = build_directional_opportunity(ms_b, ms_s, mode="FF", validate_identity=False)
    r_midsrg = analyze_arb_regime(
        symbol="MIDSRGUSDT", buy_exchange="okx", buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit", sell_market_type=MarketType.FUTURE,
        markets=[ms_b, ms_s], opp=opp_midsrg, baseline_p50_pct=0.2, memory=mem_srg, now=now,
    )
    assert r_midsrg.code == "PREMIUM_SURGE_LAG" and r_midsrg.direction_advice == "WATCH_REVERSE"
    assert "买腿高正费" in r_midsrg.headline

    # 3) 整点重置防抖在 TriageDossier.funding_and_events.immediate_settlement 中不得渲染 ok=True 绿框，且 SQL 过滤噪声公告+按最新排序
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        ann_repo = AnnouncementRepository(db)
        # 写入大量普通 kind='other' 活动噪声 + 2 条资费规则变更公告（验证 SQL 关键词过滤与降序最新在前）
        for i in range(10):
            await ann_repo.create_if_new(ExchangeAnnouncement(
                id=f"noise-{i}", exchange="binance", announcement_id=f"n-{i}", kind=AnnouncementKind.OTHER,
                title=f"Binance Promo Event #{i}", url="https://bn/n", source="official",
                symbols=["BARDUSDT"], published_at=now - timedelta(minutes=i + 1), fetched_at=now,
            ))
        await ann_repo.create_if_new(ExchangeAnnouncement(
            id="fr-old", exchange="binance", announcement_id="f-1", kind=AnnouncementKind.OTHER,
            title="Update on Capped Funding Rate for BARDUSDT", url="https://bn/f1", source="official",
            symbols=["BARDUSDT"], published_at=now - timedelta(hours=12), fetched_at=now,
        ))
        await ann_repo.create_if_new(ExchangeAnnouncement(
            id="fr-new", exchange="binance", announcement_id="f-2", kind=AnnouncementKind.OTHER,
            title="Adjust Funding Rate Settlement Frequency for BARDUSDT", url="https://bn/f2", source="official",
            symbols=["BARDUSDT"], published_at=now - timedelta(hours=1), fetched_at=now,
        ))
        rows = await ann_repo.list_recent_funding_rule_changes(published_since=now - timedelta(hours=72), limit=5)
        assert len(rows) == 2 and all("funding" in r.title.lower() for r in rows)
        fr_idx = FundingRuleChangeIndex()
        await fr_idx.refresh_if_stale(ann_repo, now=now, force=True)
        matched = fr_idx.match_symbol("BARDUSDT", buy_exchange="okx", sell_exchange="binance", now=now)
        assert len(matched) == 2 and "Settlement Frequency" in matched[0]["title"]  # 最新在前

        mem_bard = RollingPremiumFundingMemory()
        mem_bard.observe_markets(_mk_bard_markets(now - timedelta(minutes=10), bybit_fr=-1.56), now=now - timedelta(minutes=10))
        mkts_reset = _mk_bard_markets(now, bybit_fr=0.0012, bybit_next_time=datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC), okx_ask=0.07425, bybit_bid=0.07634)
        opp_reset = build_directional_opportunity(mkts_reset[0], mkts_reset[1], mode="FF", buy_fee_pct=0.075, sell_fee_pct=0.075, validate_identity=False)
        dossier_svc = TriageDossierService(
            baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader(""),
            premium_funding_memory=mem_bard, funding_rule_index=fr_idx,
        )
        app_state = SimpleNamespace(
            snapshot_store=SimpleNamespace(get_all_markets=lambda: mkts_reset, get_opportunities=lambda: [opp_reset]),
            settings_repo=SettingsRepository(db),
            orderbook_validator=None, history_repo=None, announcement_repo=ann_repo,
            astro_client=None, fake_opportunity_scorer=None, market_collector=None,
            settings=SimpleNamespace(mobile_max_leverage=10),
        )
        d_reset = await dossier_svc.build_dossier(
            app_state, DossierRouteSpec("BARDUSDT", "FF", "okx", MarketType.FUTURE, "bybit", MarketType.FUTURE), now=now
        )
        imm = d_reset["funding_and_events"]["immediate_settlement"]
        assert imm is None or imm["ok"] is False
    finally:
        await db.close()

