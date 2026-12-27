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
    # Huice v2.3 m03 中点分母：2*(0.07638-0.07410)/(0.07638+0.07410)*100 = 3.0303%
    assert res.top_open_pct is not None and abs(res.top_open_pct - 3.0303) < 0.01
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


@pytest.mark.asyncio
async def test_unified_trap_hard_blocks_equilibrium_and_disables_all_presets():
    """跨引擎联合回归：BARDUSDT 高溢价错配僵局必须同时触发顶栏 RED_BLOCKED + 平衡点 UNATTRACTIVE/全禁一键预设 + 4h保守阶梯。"""
    now = datetime(2026, 12, 16, 9, 1, 0, tzinfo=UTC)
    mem = RollingPremiumFundingMemory()
    mem.observe_markets(_mk_bard_markets(now - timedelta(minutes=10), bybit_fr=-1.56), now=now - timedelta(minutes=10))
    mkts = _mk_bard_markets(
        now,
        bybit_fr=0.0012,
        bybit_next_time=datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC),
        okx_ask=0.07425,
        bybit_bid=0.07634,
    )
    opp = build_directional_opportunity(mkts[0], mkts[1], mode="FF", buy_fee_pct=0.075, sell_fee_pct=0.075, validate_identity=False)
    baseline = RollingSpreadBaseline()
    for i in range(40):
        baseline.observe(
            baseline_route_key("FF", "BARDUSDT", "okx", "future", "bybit", "future"),
            2.95 + (i % 4) * 0.12,
            now_s=int((now - timedelta(minutes=600 - i * 15)).timestamp()),
        )

    class FakeAdapter:
        def __init__(self, name: str, bid: float, ask: float):
            self.name = name
            self.bid = bid
            self.ask = ask

        async def fetch_order_book(self, symbol, market_type, raw_symbol, limit=20):
            return OrderBookSnapshot(
                exchange=self.name,
                market_type=market_type,
                symbol=symbol,
                raw_symbol=raw_symbol,
                bids=[OrderBookLevel(price=self.bid, size=100_000.0)],
                asks=[OrderBookLevel(price=self.ask, size=100_000.0)],
                timestamp=now,
            )

    class FakePairQuery:
        async def query(self, *_args, **_kwargs):
            from app.models.pair_spread import PairSpreadPoint
            pts = [
                PairSpreadPoint(
                    bucket_at=now - timedelta(minutes=i * 15),
                    leg1_close=1.0,
                    leg2_close=1.0 + (0.50 + (i % 6) * 0.45) / 100.0,
                    spread_abs=(0.50 + (i % 6) * 0.45) / 100.0,
                    spread_pct=0.50 + (i % 6) * 0.45,
                )
                for i in range(96)
            ]
            return SimpleNamespace(points=pts)

        async def aclose(self):
            return None

    validator = OrderBookDepthValidator(
        adapters=[FakeAdapter("okx", 0.07420, 0.07425), FakeAdapter("bybit", 0.07634, 0.07640)]
    )
    app_state = SimpleNamespace(
        snapshot_store=SimpleNamespace(get_all_markets=lambda: mkts, get_opportunities=lambda: [opp]),
        orderbook_validator=validator,
        pair_spread_query_service_factory=lambda: FakePairQuery(),
        history_repo=None,
        settings_repo=None,
        announcement_repo=None,
        astro_client=None,
        settings=SimpleNamespace(mobile_max_leverage=10),
    )
    svc = TriageDossierService(
        baseline=baseline,
        event_intel=EventIntelContextReader(""),
        premium_funding_memory=mem,
    )
    dossier = await svc.build_dossier(
        app_state,
        DossierRouteSpec("BARDUSDT", "FF", "okx", MarketType.FUTURE, "bybit", MarketType.FUTURE),
        now=now,
    )
    assert dossier["verdict"]["level"] == "RED_BLOCKED"
    assert dossier["regime_analysis"]["code"] == "PRICED_IN_FUNDING_TRAP"
    eq = dossier["equilibrium_analysis"]
    assert eq["action_zone"] == "UNATTRACTIVE"
    assert eq["direction_verdict"] == "NEITHER_ATTRACTIVE"
    assert eq["presets"] and all(p["allow_one_click"] is False for p in eq["presets"])
    assert eq["reverse_evaluation"]["can_recommend"] is False
    # 阶梯必须采用 4h 保守资费叠加且滑点非负
    assert dossier["depth_ladder"]["top_open_pct"] is not None
    assert dossier["depth_ladder"]["tiers"][0]["slippage_loss_pct"] >= 0.0
    assert dossier["depth_ladder"]["tiers"][0]["funding_edge_pct"] < -3.0


@pytest.mark.asyncio
async def test_unified_funding_override_preserves_reverse_500_ladder_and_top_open():
    """跨引擎联合回归：_apply_funding_override 在首次与命中缓存时均须完整保留反向 500U 真实盘口与 top_open_pct。"""
    now = datetime(2026, 12, 16, 9, 15, 0, tzinfo=UTC)
    calls = 0

    class FakeAdapter:
        def __init__(self, name: str, bid: float, ask: float):
            self.name = name
            self.bid = bid
            self.ask = ask

        async def fetch_order_book(self, symbol, market_type, raw_symbol, limit=20):
            nonlocal calls
            calls += 1
            return OrderBookSnapshot(
                exchange=self.name,
                market_type=market_type,
                symbol=symbol,
                raw_symbol=raw_symbol,
                bids=[OrderBookLevel(price=self.bid, size=10_000.0)],
                asks=[OrderBookLevel(price=self.ask, size=10_000.0)],
                timestamp=now,
            )

    buy_m = _mk_market("okx", "BARDUSDT", 0.999, 1.000, now=now)
    sell_m = _mk_market("bybit", "BARDUSDT", 1.020, 1.022, now=now)
    opp = build_directional_opportunity(buy_m, sell_m, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)
    validator = OrderBookDepthValidator(
        adapters=[FakeAdapter("okx", 0.999, 1.000), FakeAdapter("bybit", 1.020, 1.022)]
    )
    r1 = await validator.evaluate_notional_ladder(opp, RiskSettings(), notionals=(200.0, 500.0), funding_edge_override_pct=-4.5)
    r2 = await validator.evaluate_notional_ladder(opp, RiskSettings(), notionals=(200.0, 500.0), funding_edge_override_pct=-2.0)
    assert calls == 2  # 第二次走缓存
    for r, expected_f in ((r1, -4.5), (r2, -2.0)):
        assert r.ok is True
        # Huice v2.3 m03 中点分母：2*(1.020-1.000)/(1.020+1.000)*100 = 1.9802%
        assert r.top_open_pct == pytest.approx(1.9802, abs=1e-3)
        assert r.reverse_fully_filled is True
        assert r.reverse_buy_vwap == pytest.approx(1.022)
        assert r.reverse_sell_vwap == pytest.approx(0.999)
        assert r.reverse_min_depth_usdt is not None and r.reverse_min_depth_usdt > 500.0
        assert r.tiers[0].funding_edge_pct == pytest.approx(expected_f)


@pytest.mark.asyncio
async def test_unified_collapse_lag_and_twap_ramping_bidirectional_enrichment():
    """跨引擎联合回归：1) PREMIUM_COLLAPSE_LAG 向平衡点注入 60m 联动 rationale；2) TWAP 爬升预警反哺顶栏防上绿下红。"""
    now = datetime(2026, 12, 16, 9, 6, 0, tzinfo=UTC)  # 刚过 09:00 6 分钟（progress=0.10）
    # 场景 A：60m 前极端溢价 -8%，当前归零 -0.15%，价差仍在 +2.8% -> PREMIUM_COLLAPSE_LAG
    mem = RollingPremiumFundingMemory()
    mkts_old = [
        _mk_market("bitget", "BARDUSDT", 0.92, 0.921, fr=-0.8, iv=4, cap=1.0, floor=-1.0, prem=-8.2, next_time=now + timedelta(hours=3), now=now - timedelta(minutes=25)),
        _mk_market("gate", "BARDUSDT", 0.95, 0.951, fr=-0.8, iv=4, cap=1.0, floor=-1.0, prem=-6.0, next_time=now + timedelta(hours=3), now=now - timedelta(minutes=25)),
    ]
    mem.observe_markets(mkts_old, now=now - timedelta(minutes=25))
    mkts_now = [
        _mk_market("bitget", "BARDUSDT", 0.999, 1.000, fr=-0.05, iv=4, cap=1.0, floor=-1.0, prem=-0.15, next_time=now + timedelta(hours=3), now=now),
        _mk_market("gate", "BARDUSDT", 1.028, 1.029, fr=-0.05, iv=4, cap=1.0, floor=-1.0, prem=-0.10, next_time=now + timedelta(hours=3), now=now),
    ]
    mem.observe_markets(mkts_now, now=now)
    opp_a = build_directional_opportunity(mkts_now[0], mkts_now[1], mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)
    app_state_a = SimpleNamespace(
        snapshot_store=SimpleNamespace(get_all_markets=lambda: mkts_now, get_opportunities=lambda: [opp_a]),
        orderbook_validator=None, history_repo=None, settings_repo=None, announcement_repo=None,
        astro_client=None, settings=SimpleNamespace(mobile_max_leverage=10),
    )
    svc_a = TriageDossierService(baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader(""), premium_funding_memory=mem)
    d_a = await svc_a.build_dossier(app_state_a, DossierRouteSpec("BARDUSDT", "FF", "bitget", MarketType.FUTURE, "gate", MarketType.FUTURE), now=now)
    assert d_a["regime_analysis"]["code"] == "PREMIUM_COLLAPSE_LAG"
    assert any("60m 溢价动态联动" in r for r in d_a["equilibrium_analysis"]["rationale"])

    # 场景 B：周期初 TWAP 爬升（sell_leg 1h 周期刚过 6m，表面 -0.10%，溢价 -3.0% -> projected 远恶于表面），顶栏必含 TWAP_RAMPING_WARNING 且不可亮绿灯
    mkts_b = [
        _mk_market("okx", "BARDUSDT", 0.999, 1.000, fr=0.01, iv=8, cap=1.5, floor=-1.5, prem=0.0, next_time=now + timedelta(hours=7), now=now),
        _mk_market("binance", "BARDUSDT", 1.015, 1.016, fr=-0.10, iv=1, cap=2.0, floor=-2.0, prem=-3.0, next_time=now + timedelta(minutes=54), now=now),
    ]
    opp_b = build_directional_opportunity(mkts_b[0], mkts_b[1], mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)
    app_state_b = SimpleNamespace(
        snapshot_store=SimpleNamespace(get_all_markets=lambda: mkts_b, get_opportunities=lambda: [opp_b]),
        orderbook_validator=None, history_repo=None, settings_repo=None, announcement_repo=None,
        astro_client=None, settings=SimpleNamespace(mobile_max_leverage=10),
    )
    svc_b = TriageDossierService(baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader(""))
    d_b = await svc_b.build_dossier(app_state_b, DossierRouteSpec("BARDUSDT", "FF", "okx", MarketType.FUTURE, "binance", MarketType.FUTURE), now=now)
    assert d_b["equilibrium_analysis"]["sell_leg_funding"]["twap_ramping_warning"] is True
    assert d_b["verdict"]["level"] != "GREEN_FOCUS"
    assert any(f["code"] == "TWAP_RAMPING_WARNING" for f in d_b["verdict"]["soft_warnings"])


def test_unified_six_exchange_superset_feeds_regime_cap_detection():
    """跨引擎联合回归：6 所超集的 Bitget/Hyperliquid cap/floor/premium 字段直接驱动 arb_regime_analyzer 触顶与错配判定。"""
    now = datetime(2026, 12, 16, 9, 20, 0, tzinfo=UTC)
    bg = _mk_market("bitget", "BARDUSDT", 0.999, 1.000, fr=-1.0, iv=4, cap=1.0, floor=-1.0, prem=-11.5, next_time=now + timedelta(hours=3), now=now)
    hl = _mk_market("hyperliquid", "BARDUSDT", 1.032, 1.033, fr=-3.8, iv=1, cap=4.0, floor=-4.0, prem=-9.2, next_time=now + timedelta(minutes=40), now=now)
    opp = build_directional_opportunity(bg, hl, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)
    res = analyze_arb_regime(
        symbol="BARDUSDT",
        buy_exchange="bitget",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="hyperliquid",
        sell_market_type=MarketType.FUTURE,
        markets=[bg, hl],
        opp=opp,
        baseline_p50_pct=3.1,
        now=now,
    )
    assert res.buy_leg.is_capped is True
    assert res.buy_leg.cap_source == "exchange"
    assert res.sell_leg.is_capped is True
    assert res.sell_leg.cap_source == "exchange"
    assert res.code == "PRICED_IN_FUNDING_TRAP"
    assert res.interval_mismatch == "4h vs 1h"


@pytest.mark.asyncio
async def test_audit_p1_1_funding_carry_reset_guard_updates_real_candidate_fields_without_attr_error(tmp_path):
    """P1-1 回归：evaluate_funding_opportunities 防抖须改写 *_next_funding_pct 并阻断假顺风，绝不抛 AttributeError。"""
    now = datetime(2026, 12, 16, 9, 2, 0, tzinfo=UTC)  # 刚过 09:00 2 分钟（bybit 1h 刚重置归零）
    mem = RollingPremiumFundingMemory()
    old_mkts = [
        _mk_market("okx", "RESETUSDT", 1.000, 1.001, fr=-0.80, iv=1, cap=2.0, floor=-2.0, prem=-1.5, next_time=now + timedelta(minutes=58), now=now - timedelta(minutes=10)),
        _mk_market("bybit", "RESETUSDT", 1.002, 1.003, fr=-1.20, iv=1, cap=2.0, floor=-2.0, prem=-3.2, next_time=now + timedelta(minutes=58), now=now - timedelta(minutes=10)),
    ]
    mem.observe_markets(old_mkts, now=now - timedelta(minutes=10))
    # 09:02 时刻：bybit(空腿) 刚重置瞬时表面归零 +0.01%（溢价仍 -3.2%），看起来好像 okx(-0.80) -> bybit(+0.01) 有 +0.81% 假顺风！
    cur_mkts = [
        _mk_market("okx", "RESETUSDT", 1.000, 1.001, fr=-0.80, iv=1, cap=2.0, floor=-2.0, prem=-1.5, next_time=now + timedelta(minutes=58), now=now),
        _mk_market("bybit", "RESETUSDT", 1.002, 1.003, fr=0.01, iv=1, cap=2.0, floor=-2.0, prem=-3.2, next_time=now + timedelta(minutes=58), now=now),
    ]
    db = await connect_database(str(tmp_path / "p1_1.db"))
    try:
        await initialize_schema(db)
        repo = SemiSignalRepository(db)
        engine = SemiSignalEngine(
            repo=repo,
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            premium_funding_memory=mem,
        )
        emitted = await engine.evaluate_funding_opportunities(
            cur_mkts,
            risk_settings=RiskSettings(),
            now=now,
        )
        assert not any(
            s["symbol"] == "RESETUSDT"
            and s["route"]["buy_exchange"] == "okx"
            and s["route"]["sell_exchange"] == "bybit"
            for s in emitted
        )
    finally:
        await db.close()


def test_audit_p1_2_twap_ramping_at_6m46s_aligns_regime_with_equilibrium_trap():
    """P1-2 回归：实盘 BARDUSDT 过整点 6m46s，周期初表面费率仍低(-0.233%)但溢价极深(-12.74%)，双引擎同源检出 TRAP。"""
    now = datetime(2026, 12, 16, 9, 6, 46, tzinfo=UTC)
    okx = _mk_market(
        "okx", "BARDUSDT", 0.07420, 0.07425,
        fr=-0.622, iv=4, cap=1.0, floor=-1.0, prem=-14.38,
        next_time=datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC), now=now,
    )
    bn = _mk_market(
        "binance", "BARDUSDT", 0.07575, 0.07580,
        fr=-0.233, iv=1, cap=2.0, floor=-2.0, prem=-12.74,
        next_time=datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC), now=now,
    )
    opp = build_directional_opportunity(okx, bn, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)
    res = analyze_arb_regime(
        symbol="BARDUSDT",
        buy_exchange="okx",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="binance",
        sell_market_type=MarketType.FUTURE,
        markets=[okx, bn],
        opp=opp,
        baseline_p50_pct=2.0,
        now=now,
    )
    assert res.sell_leg.twap_ramping_suspected is True
    assert res.sell_leg.reset_suspected is False
    # 按实盘校验的 Binance 1h (÷8 + alpha^1) 同源折算：0.1128*(-0.233%) + 0.8872*(-1.586%) ≈ -1.434%
    assert res.sell_leg.effective_funding_rate_pct is not None and -1.65 <= res.sell_leg.effective_funding_rate_pct <= -1.40
    assert res.expected_4h_net_funding_pct is not None and res.expected_4h_net_funding_pct <= -5.0
    assert res.code == "PRICED_IN_FUNDING_TRAP"


def test_audit_p1_3_okx_next_period_folds_settlement_time_and_skips_reset():
    """P1-3 回归：OKX next_period 下下期时间戳必须折叠回 (0, interval] 并计入当期结算，且当期已锁死不误触发 reset_suspected。"""
    now = datetime(2026, 12, 16, 8, 2, 0, tzinfo=UTC)  # 刚过 08:00 2 分钟
    okx = _mk_market(
        "okx", "BARDUSDT", 0.999, 1.000,
        fr=-0.02, iv=4, cap=1.0, floor=-1.0, prem=-2.5,
        next_time=datetime(2026, 12, 16, 16, 0, 0, tzinfo=UTC),  # 下下期（距今 7h58m）
        now=now,
    ).model_copy(update={"funding_method": "next_period"})
    bn = _mk_market(
        "binance", "BARDUSDT", 1.010, 1.011,
        fr=-0.50, iv=4, cap=2.0, floor=-2.0, prem=-2.0,
        next_time=datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC),
        now=now,
    )
    opp = build_directional_opportunity(okx, bn, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)
    res = analyze_arb_regime(
        symbol="BARDUSDT",
        buy_exchange="okx",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="binance",
        sell_market_type=MarketType.FUTURE,
        markets=[okx, bn],
        opp=opp,
        now=now,
    )
    # 7h58m 折叠回 3h58m = 238m，绝非 478m
    assert res.buy_leg.minutes_to_settlement is not None
    assert 235.0 <= res.buy_leg.minutes_to_settlement <= 241.0
    assert res.buy_leg.reset_suspected is False
    assert res.buy_leg.effective_funding_rate_pct == pytest.approx(-0.02)


@pytest.mark.asyncio
async def test_audit_p1_4_unbiased_kline_p50_overrides_biased_cold_start_baseline():
    """P1-4 回归：无截断轻 K 线 24h P50(+0.05%) 应覆盖左截断/冷启动内存基线 P50(+1.80%)，不误报高 P50 / 跌破 P50。"""
    now = datetime(2026, 12, 16, 9, 30, 0, tzinfo=UTC)
    okx = _mk_market("okx", "SOLUSDT", 99.95, 100.00, fr=0.01, iv=8, cap=1.5, floor=-1.5, prem=0.02, next_time=now + timedelta(hours=6), now=now)
    bn = _mk_market("binance", "SOLUSDT", 101.40, 101.45, fr=0.01, iv=8, cap=1.5, floor=-1.5, prem=0.05, next_time=now + timedelta(hours=6), now=now)
    opp = build_directional_opportunity(okx, bn, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)

    # 模拟冷启动内存基线仅采了 2 个刚拉起的高价差样本（P50 = +1.80%，偏高且 <30m）
    baseline = RollingSpreadBaseline()
    rk = baseline_route_key("FF", "SOLUSDT", "okx", "future", "binance", "future")
    baseline.observe(rk, 1.80, now_s=int((now - timedelta(minutes=4)).timestamp()))
    baseline.observe(rk, 1.85, now_s=int((now - timedelta(minutes=2)).timestamp()))

    class FakePairQuery:
        async def query(self, *_args, **_kwargs):
            from app.models.pair_spread import PairSpreadPoint
            pts = [
                PairSpreadPoint(
                    bucket_at=now - timedelta(minutes=i * 15),
                    leg1_close=1.0,
                    leg2_close=1.0 + (0.05 + (i % 3) * 0.02) / 100.0,
                    spread_abs=(0.05 + (i % 3) * 0.02) / 100.0,
                    spread_pct=0.05 + (i % 3) * 0.02,
                )
                for i in range(96)
            ]
            return SimpleNamespace(points=pts)

        async def aclose(self):
            return None

    app_state = SimpleNamespace(
        snapshot_store=SimpleNamespace(get_all_markets=lambda: [okx, bn], get_opportunities=lambda: [opp]),
        orderbook_validator=None,
        pair_spread_query_service_factory=lambda: FakePairQuery(),
        history_repo=None,
        settings_repo=None,
        announcement_repo=None,
        astro_client=None,
        settings=SimpleNamespace(mobile_max_leverage=10),
    )
    svc = TriageDossierService(baseline=baseline, event_intel=EventIntelContextReader(""))
    d = await svc.build_dossier(
        app_state,
        DossierRouteSpec("SOLUSDT", "FF", "okx", MarketType.FUTURE, "binance", MarketType.FUTURE),
        now=now,
    )
    assert d["regime_analysis"]["structural_high_p50"] is False
    assert d["regime_analysis"]["below_baseline_p50"] is False
    warn_codes = {w["code"] for w in d["verdict"]["soft_warnings"]}
    assert HIGH_P50_FLAG_CODE not in warn_codes
    assert BELOW_P50_FLAG_CODE not in warn_codes


def test_pure_spread_impulse_strict_gates_block_dirty_signals_and_pass_clean_ones() -> None:
    """回测校准回归：严卡单腿绝对/小时资费、结算周期错配、当前/60m溢价峰值>1%及|P50|>0.5%，并放行真纯脉冲。"""
    now = datetime(2026, 12, 18, 12, 30, 0, tzinfo=UTC)

    def _run(
        *,
        b_fr: float | None = 0.01,
        s_fr: float | None = 0.02,
        b_iv: int = 8,
        s_iv: int = 8,
        b_prem: float | None = 0.15,
        s_prem: float | None = 0.25,
        p50: float | None = 0.10,
        open_px_sell: float = 1.0085,
        b_cap: float | None = 2.0,
        s_cap: float | None = 2.0,
        memory: RollingPremiumFundingMemory | None = None,
    ):
        mb = _mk_market(
            "binance", "PUREUSDT", 0.9995, 1.0000,
            fr=b_fr, iv=b_iv, cap=b_cap, floor=(-b_cap if b_cap else None),
            prem=b_prem, next_time=now + timedelta(hours=max(1, b_iv) - 0.5), now=now,
        )
        ms = _mk_market(
            "bybit", "PUREUSDT", open_px_sell, open_px_sell + 0.0005,
            fr=s_fr, iv=s_iv, cap=s_cap, floor=(-s_cap if s_cap else None),
            prem=s_prem, next_time=now + timedelta(hours=max(1, s_iv) - 0.5), now=now,
        )
        opp = build_directional_opportunity(mb, ms, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)
        return analyze_arb_regime(
            symbol="PUREUSDT",
            buy_exchange="binance",
            buy_market_type=MarketType.FUTURE,
            sell_exchange="bybit",
            sell_market_type=MarketType.FUTURE,
            markets=[mb, ms],
            opp=opp,
            baseline_p50_pct=p50,
            strategy_type="SPREAD_REVERSION",
            memory=memory,
            now=now,
        )

    # 1) 干净纯价差脉冲（如 EGLD/ARX）：单腿资费 <=0.50%、小时 <=0.10%、溢价 <=1.0%、|P50|<=0.50%、同周期 -> PURE_SPREAD_IMPULSE
    clean = _run(b_fr=0.05, s_fr=0.32, b_iv=8, s_iv=8, b_prem=0.18, s_prem=0.56, p50=0.05)
    assert clean.code == "PURE_SPREAD_IMPULSE"
    assert clean.direction_advice == "OPEN_FORWARD"
    assert clean.confidence == "high"

    # 2) 双腿同时 -2.0% 极度畸形资费（净资费抵消为 0，原 NOTUSDT 漏洞）-> 严禁标纯脉冲
    both_extreme = _run(b_fr=-2.0, s_fr=-2.0, b_iv=8, s_iv=8, b_prem=-0.4, s_prem=-0.5, p50=0.25)
    assert both_extreme.code == "MANUAL_REVIEW"
    assert any("单腿资费偏高" in r or "逼近/触及上限" in r for r in both_extreme.reasons)

    # 3) 1h 高频单腿 0.25%/1h（单次虽 <=0.50% 但小时费率 0.25%/h > 0.10%/h）-> 拦截
    fast_1h = _run(b_fr=-0.25, s_fr=-0.25, b_iv=1, s_iv=1, b_prem=-0.30, s_prem=-0.35, p50=0.10)
    assert fast_1h.code == "MANUAL_REVIEW"
    assert any("单腿小时资费偏高" in r for r in fast_1h.reasons)

    # 4) 结算周期错配（1h vs 8h，哪怕当前净资费差很小）-> 拦截
    iv_mis = _run(b_fr=0.01, s_fr=0.08, b_iv=1, s_iv=8, b_prem=0.20, s_prem=0.30, p50=0.10)
    assert iv_mis.code == "MANUAL_REVIEW"
    assert any("结算周期错配" in r for r in iv_mis.reasons)

    # 5) 溢价指数 > 1.00%（原 BTWUSDT 1.32% 误放行漏洞）-> 拦截
    high_prem = _run(b_fr=0.05, s_fr=0.08, b_iv=8, s_iv=8, b_prem=0.20, s_prem=1.25, p50=0.20)
    assert high_prem.code == "MANUAL_REVIEW"
    assert any("溢价偏高" in r for r in high_prem.reasons)

    # 6) 近 60m 溢价峰值曾超 1.00%（当前虽短瞬回抽到 0.45%，记忆中峰值 1.35%）-> 拦截
    mem_peak = RollingPremiumFundingMemory()
    mem_peak.observe_markets([
        _mk_market("binance", "PUREUSDT", 1.0, 1.0, fr=0.05, iv=8, prem=0.20, now=now - timedelta(minutes=20)),
        _mk_market("bybit", "PUREUSDT", 1.008, 1.009, fr=0.08, iv=8, prem=1.35, now=now - timedelta(minutes=20)),
    ], now=now - timedelta(minutes=20))
    peak_blocked = _run(b_fr=0.05, s_fr=0.08, b_iv=8, s_iv=8, b_prem=0.20, s_prem=0.45, p50=0.20, memory=mem_peak)
    assert peak_blocked.code == "MANUAL_REVIEW"
    assert any("溢价偏高" in r for r in peak_blocked.reasons)

    # 7) 高基线 P50 = +0.75%（介于 0.50% 与 1.00% 之间，structural_high_p50 仍保持 False 不破旧契约，但禁标纯脉冲）
    mid_p50 = _run(b_fr=0.01, s_fr=0.02, b_iv=8, s_iv=8, b_prem=0.10, s_prem=0.20, p50=0.75, open_px_sell=1.012)
    assert mid_p50.structural_high_p50 is False
    assert mid_p50.code == "MANUAL_REVIEW"
    assert any("常态基线P50" in r for r in mid_p50.reasons)

    # 8) 强顺风但净资费差过大（buy=-0.45%/4h vs sell=+0.15%/4h -> hourly_net=+0.15%/h）-> 属于资费结构驱动非纯脉冲
    huge_tailwind = _run(b_fr=-0.36, s_fr=0.12, b_iv=4, s_iv=4, b_prem=-0.20, s_prem=0.20, p50=0.10)
    assert huge_tailwind.code == "MANUAL_REVIEW"
    assert any("净资费差偏大" in r for r in huge_tailwind.reasons)

    # 9) 缺失单腿资费时若其余干净可保持 medium 置信度
    missing_fr = _run(b_fr=None, s_fr=0.02, b_iv=8, s_iv=8, b_prem=0.10, s_prem=0.20, p50=0.10)
    assert missing_fr.code == "PURE_SPREAD_IMPULSE"
    assert missing_fr.confidence == "medium"


@pytest.mark.asyncio
async def test_semi_signal_engine_downgrades_thin_book_exec_at_or_below_p50_to_watch() -> None:
    """回测校准回归：BBO 看似突破 0.90%，但 500U 实深 executable_open_pct(0.38%) <= 24h P50(0.42%) 时必降级 WATCH；实深>P50 正常放行。"""
    from app.models.settings import RiskSettings
    from app.services.orderbook_validator import NotionalLadderResult, NotionalTierEvaluation
    from app.services.semi_signal_engine import SemiSignalEngine, SemiSignalRepository

    now = datetime(2026, 12, 18, 12, 30, 0, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        baseline = RollingSpreadBaseline()
        rk = baseline_route_key("FF", "RUNEUSDT", "binance", "future", "bybit", "future")
        for i in range(40):
            baseline.observe(rk, 0.42, int((now - timedelta(minutes=60 - i)).timestamp()))

        def _mk_validator(exec_open: float):
            class _Validator:
                async def evaluate_notional_ladder(self, opp, risk_settings, **_kwargs):
                    tier500 = NotionalTierEvaluation(
                        notional_usdt=500.0,
                        buy_filled_usdt=500.0,
                        sell_filled_usdt=500.0,
                        fully_filled=True,
                        buy_vwap=1.0025,
                        sell_vwap=1.0063,
                        executable_open_pct=exec_open,
                        slippage_loss_pct=max(0.0, 0.90 - exec_open),
                        cost_pct=0.10,
                        funding_edge_pct=0.0,
                        net_edge_pct=exec_open - 0.10,
                        spread_net_edge_pct=exec_open - 0.10,
                    )
                    return NotionalLadderResult(
                        ok=True,
                        fetched_at_ms=now_ms,
                        price_band_pct=0.5,
                        buy_depth_usdt=5000.0,
                        sell_depth_usdt=5000.0,
                        min_depth_usdt=5000.0,
                        buy_book_age_ms=100,
                        sell_book_age_ms=100,
                        max_positive_edge_usdt=1200.0,
                        tiers=(tier500,),
                        top_open_pct=0.90,
                        top_buy_ask=1.000,
                        top_sell_bid=1.009,
                    )
            return _Validator()

        mb = _mk_market("binance", "RUNEUSDT", 0.9995, 1.0000, fr=0.01, iv=8, prem=0.05, now=now)
        ms = _mk_market("bybit", "RUNEUSDT", 1.0090, 1.0095, fr=0.01, iv=8, prem=0.05, now=now)
        m3 = _mk_market("okx", "RUNEUSDT", 1.0000, 1.0005, fr=0.01, iv=8, prem=0.05, now=now)
        mb = mb.model_copy(update={"volume_24h_usdt": 5_000_000.0})
        ms = ms.model_copy(update={"volume_24h_usdt": 5_000_000.0})
        m3 = m3.model_copy(update={"volume_24h_usdt": 5_000_000.0})
        opp = build_directional_opportunity(mb, ms, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)

        # 1) 薄盘口 500U 实深 0.38% <= P50 0.42% -> 必须降级 WATCH，不得作为 ACTIONABLE 推送
        eng_thin = SemiSignalEngine(
            repo=repo,
            baseline=baseline,
            event_intel=EventIntelContextReader(""),
            orderbook_validator=_mk_validator(0.38),
        )
        act_thin = await eng_thin.evaluate_spread_opportunities(
            [opp],
            markets=[mb, ms, m3],
            risk_settings=RiskSettings(),
            now=now,
        )
        assert act_thin == []
        assert any(c.symbol == "RUNEUSDT" and c.tier == "WATCH" for c in eng_thin._watch_queue)

        # 2) 实深 0.72% > P50 0.42% -> 正常进入 ACTIONABLE 且标为 PURE_SPREAD_IMPULSE
        eng_ok = SemiSignalEngine(
            repo=repo,
            baseline=baseline,
            event_intel=EventIntelContextReader(""),
            orderbook_validator=_mk_validator(0.72),
        )
        act_ok = await eng_ok.evaluate_spread_opportunities(
            [opp],
            markets=[mb, ms, m3],
            risk_settings=RiskSettings(),
            now=now + timedelta(seconds=5),
        )
        assert len(act_ok) == 1
        assert act_ok[0].metrics["regime_code"] == "PURE_SPREAD_IMPULSE"
    finally:
        await db.close()




