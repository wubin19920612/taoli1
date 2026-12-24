"""半自动研判 4 条实盘漏推线索「1 + 2 双轨打标」专项验收测试（冻结蓝图 v1 全量 12 项）。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import get_settings
from app.db.database import connect_database
from app.db.schema import initialize_schema
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity
from app.models.settings import RiskSettings
from app.services.arb_regime_analyzer import RollingPremiumFundingMemory, TRAP_FLAG_CODE, analyze_arb_regime
from app.services.event_intel_context import EventIntelContextReader
from app.services.orderbook_validator import NotionalLadderResult, NotionalTierEvaluation
from app.services.semi_signal_engine import (
    BASELINE_BUCKET_SECONDS,
    CONFLUENCE_EPOCH_TAG,
    CONFLUENCE_SYMMETRIC_DEEP_FLAG_CODE,
    CONFLUENCE_TWAP_LAG_FLAG_CODE,
    EVAL_TRACK_STANDARD,
    EVAL_TRACK_TRIAL,
    HIGH_P50_ZERO_FUNDING_FLAG_CODE,
    RollingSpreadBaseline,
    SHORT_WINDOW_SCALP_FLAG_CODE,
    SemiAutoSignalCandidate,
    SemiSignalEngine,
    SemiSignalRepository,
    SemiSignalThresholds,
    baseline_route_key,
    render_semi_signal_pingdeck_payload,
    signal_key_for_route,
)
from app.services.spread_engine import build_directional_opportunity
from app.services.triage_equilibrium import (
    LegFundingProjection,
    check_same_sign_cap_symmetry,
    project_leg_funding,
    simulate_funding_timeline,
)


def _mk_future(
    exchange: str,
    symbol: str,
    *,
    bid: float,
    ask: float,
    funding_rate_pct: float,
    funding_next_rate_pct: float | None = None,
    funding_interval_hours: int = 1,
    next_time: datetime,
    now: datetime,
    premium_index_pct: float | None = None,
    index_price: float | None = 1.0,
    mark_price: float | None = None,
    volume_24h_usdt: float = 5_000_000.0,
    funding_cap_pct: float | None = 2.0,
    funding_floor_pct: float | None = -2.0,
    raw_symbol: str | None = None,
    dex: str | None = None,
) -> MarketSnapshot:
    mid = 0.5 * (bid + ask)
    return MarketSnapshot(
        symbol=symbol,
        base=symbol.removesuffix("USDT"),
        quote="USDT",
        exchange=exchange,
        market_type=MarketType.FUTURE,
        bid=bid,
        ask=ask,
        bid_size=50_000.0,
        ask_size=50_000.0,
        volume_24h_usdt=volume_24h_usdt,
        funding_rate_pct=funding_rate_pct,
        funding_next_rate_pct=funding_next_rate_pct if funding_next_rate_pct is not None else funding_rate_pct,
        funding_interval_hours=funding_interval_hours,
        funding_next_time=next_time,
        mark_price=mark_price if mark_price is not None else mid,
        index_price=index_price,
        premium_index_pct=premium_index_pct,
        funding_cap_pct=funding_cap_pct,
        funding_floor_pct=funding_floor_pct,
        timestamp=now,
        raw_symbol=raw_symbol or symbol,
        dex=dex,
    )


def _mk_ff_opp(buy_mkt: MarketSnapshot, sell_mkt: MarketSnapshot, *, fee: float = 0.05) -> Opportunity:
    opp = build_directional_opportunity(
        buy_mkt,
        sell_mkt,
        mode="FF",
        buy_fee_pct=fee,
        sell_fee_pct=fee,
        safety_slippage_pct=0.05,
        validate_identity=False,
    )
    assert opp is not None
    return opp


def _seed_pf_memory(
    mem: RollingPremiumFundingMemory,
    markets: list[MarketSnapshot],
    *,
    now: datetime,
    buckets: int = 20,
) -> None:
    for i in range(buckets):
        t = now - timedelta(minutes=(buckets - 1 - i))
        mem.observe_markets([m.model_copy(update={"timestamp": t}) for m in markets], now=t)


def _seed_baseline_buckets(
    baseline: RollingSpreadBaseline,
    rk: str,
    values: list[float],
    *,
    now: datetime,
    end_offset_buckets: int = 1,
) -> None:
    """从最旧到最新写入已闭合历史 15m 桶（默认最新桶落在 cur_bucket - 1）。"""
    cur_bucket = int(now.timestamp()) // BASELINE_BUCKET_SECONDS
    n = len(values)
    for idx, val in enumerate(values):
        b = cur_bucket - end_offset_buckets - (n - 1 - idx)
        baseline.observe(rk, val, b * BASELINE_BUCKET_SECONDS + 10)


class _StubLadderValidator:
    """可控 depth20 阶梯存根，完整记录传入的 funding_edge_override_pct。"""

    def __init__(
        self,
        *,
        book_width_pct: float = 0.12,
        cost_pct: float = 0.15,
        cap_usdt: float = 2_000.0,
        override_open_by_key: dict[tuple[str, str], float] | None = None,
        funding_edge_pct: float = 0.0,
    ) -> None:
        self.book_width_pct = book_width_pct
        self.cost_pct = cost_pct
        self.cap_usdt = cap_usdt
        self.override_open_by_key = override_open_by_key or {}
        self.funding_edge_pct = funding_edge_pct
        self.calls: list[tuple[str, str, float | None]] = []

    async def evaluate_notional_ladder(
        self,
        opp: Opportunity,
        risk_settings: RiskSettings,
        *,
        notionals=(100.0, 500.0, 1000.0, 2000.0),
        leg_timeout_seconds: float = 2.0,
        funding_edge_override_pct: float | None = None,
    ) -> NotionalLadderResult:
        key = (opp.buy_exchange.lower(), opp.sell_exchange.lower())
        self.calls.append((key[0], key[1], funding_edge_override_pct))
        eff_open = float(self.override_open_by_key.get(key, opp.open_spread_pct))
        eff_close = eff_open + self.book_width_pct
        eff_funding = float(funding_edge_override_pct) if funding_edge_override_pct is not None else self.funding_edge_pct
        tiers = tuple(
            NotionalTierEvaluation(
                notional_usdt=float(n),
                buy_filled_usdt=float(n),
                sell_filled_usdt=float(n),
                fully_filled=True,
                buy_vwap=1.0,
                sell_vwap=1.0 * (1.0 + eff_open / 100.0),
                executable_open_pct=eff_open,
                slippage_loss_pct=0.02,
                cost_pct=self.cost_pct,
                funding_edge_pct=eff_funding,
                net_edge_pct=eff_open - self.cost_pct + eff_funding,
                spread_net_edge_pct=eff_open - self.cost_pct,
            )
            for n in notionals
        )
        max_pos = self.cap_usdt if any((t.net_edge_pct or 0.0) > 0.0 for t in tiers) else 0.0
        rev_buy_vwap = 1.0 * (1.0 + eff_close / 100.0)
        rev_sell_vwap = 1.0
        return NotionalLadderResult(
            ok=True,
            fetched_at_ms=0,
            price_band_pct=0.5,
            buy_depth_usdt=max(500.0, self.cap_usdt),
            sell_depth_usdt=max(500.0, self.cap_usdt),
            min_depth_usdt=max(500.0, self.cap_usdt),
            buy_book_age_ms=100,
            sell_book_age_ms=100,
            max_positive_edge_usdt=max_pos,
            tiers=tiers,
            reverse_ref_notional_usdt=500.0,
            reverse_buy_vwap=rev_buy_vwap,
            reverse_sell_vwap=rev_sell_vwap,
            reverse_fully_filled=True,
            reverse_min_depth_usdt=max(500.0, self.cap_usdt),
        )


def _mk_proj(
    *,
    exchange: str = "binance",
    side: str = "long",
    interval_hours: int | None = 1,
    next_settlement_at: datetime | None,
    steady_rate_pct: float = -2.0,
    projected_current_rate_pct: float | None = None,
    floor_pct: float | None = -2.0,
    cap_pct: float | None = 2.0,
    cap_source: str = "exchange",
    market_type: str = "future",
    current_locked: bool = False,
) -> LegFundingProjection:
    return LegFundingProjection(
        exchange=exchange,
        market_type=market_type,
        side=side,
        interval_hours=interval_hours,
        next_settlement_at=next_settlement_at,
        minutes_to_settlement=30.0 if next_settlement_at is not None else None,
        progress_ratio=0.5,
        reported_rate_pct=steady_rate_pct,
        projected_current_rate_pct=projected_current_rate_pct if projected_current_rate_pct is not None else steady_rate_pct,
        steady_rate_pct=steady_rate_pct,
        premium_index_pct=-5.0 if steady_rate_pct < 0 else 5.0,
        premium_source="exchange_premium",
        cap_pct=cap_pct,
        floor_pct=floor_pct,
        cap_source=cap_source,
        formula_family="cex_standard",
        current_locked=current_locked,
        twap_ramping_warning=False,
        offhours_half_premium=False,
        near_cap_squeeze=False,
        interval_rebound_warning=False,
        notional_weight=1.0,
    )


def _field(payload: dict[str, Any], label: str) -> dict[str, Any] | None:
    return next((f for f in payload["card"]["fields"] if f.get("label") == label), None)


# =====================================================================
# ① 线索 1 正样本（#002 18:00 DIA bitget→binance 1h ±2%）
# =====================================================================
@pytest.mark.asyncio
async def test_01_clue1_sym_deep_positive_dia_bitget_to_binance() -> None:
    now = datetime(2026, 12, 24, 10, 15, 0, tzinfo=UTC)  # 18:15 UTC+8
    settle = datetime(2026, 12, 24, 11, 0, 0, tzinfo=UTC)  # 45m 后
    bg = _mk_future(
        "bitget",
        "DIAUSDT",
        bid=0.999,
        ask=1.000,
        funding_rate_pct=-2.00,
        funding_interval_hours=1,
        next_time=settle,
        now=now,
        premium_index_pct=-3.50,
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
        index_price=1.00,
    )
    bn = _mk_future(
        "binance",
        "DIAUSDT",
        bid=1.012,
        ask=1.013,
        funding_rate_pct=-1.75,
        funding_interval_hours=1,
        next_time=settle,
        now=now,
        premium_index_pct=-1.75,
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
        index_price=1.00,
    )
    opp = _mk_ff_opp(bg, bn)
    mem = RollingPremiumFundingMemory()
    _seed_pf_memory(mem, [bg, bn], now=now, buckets=22)

    # 1) 研判台 4h 时间轴启用共模衰减，不报假逆风
    regime = analyze_arb_regime(
        symbol="DIAUSDT",
        buy_exchange="bitget",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="binance",
        sell_market_type=MarketType.FUTURE,
        markets=[bg, bn],
        opp=opp,
        buy_market=bg,
        sell_market=bn,
        memory=mem,
        now=now,
        denoise_instant_premium=True,
    )
    assert regime.projected_4h_net_funding_pct is not None and regime.projected_4h_net_funding_pct > 0.0

    # 2) 共振引擎全链路 ACTIONABLE（track_1_standard / sym_deep_carry）且 reconcile 保活
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            orderbook_validator=_StubLadderValidator(),  # type: ignore[arg-type]
            repo=repo,
            premium_funding_memory=mem,
            semi_confluence_mode="active",
        )
        res = await engine.evaluate_confluence_opportunities([opp], [bg, bn], RiskSettings(), now=now)
        assert len(res) == 1
        sig = res[0]
        assert sig.tier == "ACTIONABLE"
        assert sig.metrics["eval_track"] == EVAL_TRACK_STANDARD
        assert sig.metrics["eval_track_reason"] == "sym_deep_carry"
        assert sig.metrics["expected_8h_net_funding_pct"] > 0.0
        assert any(f["code"] == CONFLUENCE_SYMMETRIC_DEEP_FLAG_CODE for f in sig.red_flags)

        dismissed = await engine.reconcile_active_signals(
            [opp], markets=[bg, bn], risk_settings=RiskSettings(), now=now + timedelta(seconds=10)
        )
        assert dismissed == 0
    finally:
        await db.close()


# =====================================================================
# ② 线索 1 负样本 + 共模衰减数学零 30× 虚增 + OKX idx==1 锁死
# =====================================================================
def test_02_clue1_negative_symmetry_and_no_30x_inflation() -> None:
    now = datetime(2026, 12, 24, 10, 15, 0, tzinfo=UTC)
    settle = now + timedelta(minutes=45)

    # ±2% vs ±5%（付息腿更宽）-> False
    assert not check_same_sign_cap_symmetry(
        _mk_proj(next_settlement_at=settle, steady_rate_pct=-2.0, floor_pct=-2.0, cap_pct=2.0),
        _mk_proj(exchange="bybit", side="short", next_settlement_at=settle, steady_rate_pct=-1.8, floor_pct=-5.0, cap_pct=5.0),
    )
    # 4h vs 1h -> False
    assert not check_same_sign_cap_symmetry(
        _mk_proj(interval_hours=4, next_settlement_at=settle, steady_rate_pct=-1.5),
        _mk_proj(side="short", interval_hours=1, next_settlement_at=settle, steady_rate_pct=-1.2),
    )
    # 双 1h ±4%（超过 max_bound_pct=2.5）-> False
    assert not check_same_sign_cap_symmetry(
        _mk_proj(exchange="hyperliquid", next_settlement_at=settle, steady_rate_pct=-2.0, floor_pct=-4.0, cap_pct=4.0, cap_source="protocol_default"),
        _mk_proj(exchange="hyperliquid", side="short", next_settlement_at=settle, steady_rate_pct=-1.5, floor_pct=-4.0, cap_pct=4.0, cap_source="protocol_default"),
        max_bound_pct=2.5,
    )
    # assumed cap -> False
    assert not check_same_sign_cap_symmetry(
        _mk_proj(next_settlement_at=settle, steady_rate_pct=-2.0, cap_source="assumed"),
        _mk_proj(side="short", next_settlement_at=settle, steady_rate_pct=-1.5, cap_source="exchange"),
    )
    # 付息侧临切 1h / JUST_ESCALATED / CAP_EXPANDED -> False
    for tr in (
        SimpleNamespace(phase="ESCALATING", urgency="imminent"),
        SimpleNamespace(phase="JUST_ESCALATED", urgency="normal"),
        SimpleNamespace(phase="CAP_EXPANDED", urgency="normal"),
    ):
        assert not check_same_sign_cap_symmetry(
            _mk_proj(next_settlement_at=settle, steady_rate_pct=-2.0),
            _mk_proj(side="short", next_settlement_at=settle, steady_rate_pct=-1.5),
            sell_transition=tr,
        )

    # 数学验证（P0-2）：买 -15%（封顶 -2.0%）卖 -1.95%（稳态净息仅 +0.05%），共模衰减单期净息严格 <= +0.05%
    buy_m = _mk_future("bitget", "XUSDT", bid=1.0, ask=1.001, funding_rate_pct=-2.0, next_time=settle, now=now, premium_index_pct=-15.0)
    sell_m = _mk_future("binance", "XUSDT", bid=1.01, ask=1.011, funding_rate_pct=-1.95, next_time=settle, now=now, premium_index_pct=-1.95)
    bp = _mk_proj(exchange="bitget", side="long", next_settlement_at=settle, steady_rate_pct=-2.0, projected_current_rate_pct=-2.0)
    sp = _mk_proj(exchange="binance", side="short", next_settlement_at=settle, steady_rate_pct=-1.95, projected_current_rate_pct=-1.95)
    tl = simulate_funding_timeline(bp, sp, buy_m, sell_m, now=now, horizon_hours=8, symmetric_common_mode_decay=True)
    assert len(tl) >= 4
    for ev in tl:
        assert ev.net_cf_pct <= 0.05 + 1e-9
    # 远期（dh > 1h）应严格按 steady_net * gamma_common < 0.05 衰减
    assert tl[-1].net_cf_pct < 0.05 and tl[-1].net_cf_pct > 0.0

    # OKX idx==1 current_locked：idx==1 维持非对称原逻辑（付息腿未共模衰减），自 idx>=2 起启用共模衰减
    buy_okx = buy_m.model_copy(update={"exchange": "okx", "funding_next_rate_pct": -1.90})
    bp_okx = _mk_proj(exchange="okx", side="long", next_settlement_at=settle, steady_rate_pct=-2.0, projected_current_rate_pct=-2.0, current_locked=True)
    tl_okx = simulate_funding_timeline(bp_okx, sp, buy_okx, sell_m, now=now, horizon_hours=6, symmetric_common_mode_decay=True)
    assert tl_okx[1].sell_leg_rate_pct == pytest.approx(-1.95)  # idx==1 未启用共模衰减，付息腿保守不缩
    assert tl_okx[2].sell_leg_rate_pct > -1.95  # idx==2 起双腿共模衰减
    assert abs(tl_okx[2].buy_leg_rate_pct) < 2.0


# =====================================================================
# ③ 线索 2 正样本（#002 16:58 首期 -0.125% -> 次期 +0.29%）+ reconcile 缺溢价保活
# =====================================================================
@pytest.mark.asyncio
async def test_03_clue2_positive_twap_lag_and_reconcile_missing_premium() -> None:
    now = datetime(2026, 12, 24, 8, 58, 0, tzinfo=UTC)  # 16:58 UTC+8
    settle = datetime(2026, 12, 24, 9, 0, 0, tzinfo=UTC)  # 2m 后，progress≈97% 锁死 reported 终值
    bg = _mk_future(
        "bitget",
        "DIAUSDT",
        bid=0.999,
        ask=1.000,
        funding_rate_pct=-0.05,
        funding_next_rate_pct=-0.05,
        funding_interval_hours=1,
        next_time=settle,
        now=now,
        premium_index_pct=-2.50,  # 稳态 ≈ -0.306%，次期净息约 +0.29%
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
    )
    bn = _mk_future(
        "binance",
        "DIAUSDT",
        bid=1.011,
        ask=1.012,
        funding_rate_pct=-0.175,
        funding_next_rate_pct=-0.175,
        funding_interval_hours=1,
        next_time=settle,
        now=now,
        premium_index_pct=-0.20,  # 稳态 ≈ -0.20%, gap = +0.75% >= 0.50%
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
    )
    opp = _mk_ff_opp(bg, bn)
    mem = RollingPremiumFundingMemory()
    _seed_pf_memory(mem, [bg, bn], now=now, buckets=22)

    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            orderbook_validator=_StubLadderValidator(),  # type: ignore[arg-type]
            repo=repo,
            premium_funding_memory=mem,
            semi_confluence_mode="active",
        )
        res = await engine.evaluate_confluence_opportunities([opp], [bg, bn], RiskSettings(), now=now)
        assert len(res) == 1
        sig = res[0]
        assert sig.metrics["eval_track"] == EVAL_TRACK_TRIAL
        assert sig.metrics["eval_track_reason"] == "trial_twap_lag_first_settle"
        assert sig.metrics["immediate_settlement_net_cashflow_pct"] < 0.0
        assert any(f["code"] == CONFLUENCE_TWAP_LAG_FLAG_CODE for f in sig.red_flags)

        # reconcile 单拍缺失溢价（premium_index_pct=None）但传了稳态？这里用带 mark/index 缺失或原生溢价置空但保留上次内存溢价 -> 不误撤
        bg_no_prem = bg.model_copy(update={"premium_index_pct": None, "mark_price": None, "index_price": None, "funding_rate_pct": -0.05})
        bn_no_prem = bn.model_copy(update={"premium_index_pct": None, "mark_price": None, "index_price": None, "funding_rate_pct": -0.175})
        # 用新建无内存引擎直接验证 reconcile 滞回绝不卡 premium_gap！
        engine_cold = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            semi_confluence_mode="active",
        )
        # 即使无 premium_gap，用 reported 与稳态差构造首期暂负次期正：这里给 bg/bn mark_price/index_price 以便稳态仍正，同时验证无 premium_gap 时不因缺溢价被撤
        bg_rec = bg.model_copy(update={"premium_index_pct": None})
        bn_rec = bn.model_copy(update={"premium_index_pct": None})
        assert bg_no_prem is not None and bn_no_prem is not None
        dismissed = await engine_cold.reconcile_active_signals(
            [opp], markets=[bg_rec, bn_rec], risk_settings=RiskSettings(), now=now + timedelta(seconds=10)
        )
        assert dismissed == 0
    finally:
        await db.close()


# =====================================================================
# ④ 线索 2 负样本（跨周期先结负息、首期<-0.25%、扣首期基差<0.80%、次期仍负）
# =====================================================================
@pytest.mark.asyncio
async def test_04_clue2_negative_guards() -> None:
    now = datetime(2026, 12, 24, 8, 58, 0, tzinfo=UTC)
    settle = datetime(2026, 12, 24, 9, 0, 0, tzinfo=UTC)
    engine = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=_StubLadderValidator(),  # type: ignore[arg-type]
        semi_confluence_mode="active",
    )

    # 1) 买 8h 卖 1h 单边先结负息
    b1 = _mk_future("okx", "AUSDT", bid=1.0, ask=1.001, funding_rate_pct=-0.80, funding_interval_hours=8, next_time=now + timedelta(hours=4), now=now, premium_index_pct=-1.2)
    s1 = _mk_future("binance", "AUSDT", bid=1.015, ask=1.016, funding_rate_pct=-0.10, funding_interval_hours=1, next_time=settle, now=now, premium_index_pct=-0.2)
    assert await engine.evaluate_confluence_opportunities([_mk_ff_opp(b1, s1)], [b1, s1], RiskSettings(), now=now) == []

    # 2) 首期 < -0.25%
    b2 = _mk_future("bitget", "BUSDT", bid=1.0, ask=1.001, funding_rate_pct=0.05, funding_interval_hours=1, next_time=settle, now=now, premium_index_pct=-1.0)
    s2 = _mk_future("binance", "BUSDT", bid=1.015, ask=1.016, funding_rate_pct=-0.25, funding_interval_hours=1, next_time=settle, now=now, premium_index_pct=-0.2)
    assert await engine.evaluate_confluence_opportunities([_mk_ff_opp(b2, s2)], [b2, s2], RiskSettings(), now=now) == []

    # 3) 扣首期基差 < 0.80%（open≈0.89% + imm=-0.15% = 0.74% < 0.80%）
    b3 = _mk_future("bitget", "CUSDT", bid=1.0, ask=1.000, funding_rate_pct=-0.05, funding_interval_hours=1, next_time=settle, now=now, premium_index_pct=-1.0)
    s3 = _mk_future("binance", "CUSDT", bid=1.009, ask=1.010, funding_rate_pct=-0.20, funding_interval_hours=1, next_time=settle, now=now, premium_index_pct=-0.2)
    assert await engine.evaluate_confluence_opportunities([_mk_ff_opp(b3, s3)], [b3, s3], RiskSettings(), now=now) == []

    # 4) 次期仍负（买腿稳态并不高于卖腿）
    b4 = _mk_future("bitget", "DUSDT", bid=1.0, ask=1.000, funding_rate_pct=-0.05, funding_interval_hours=1, next_time=settle, now=now, premium_index_pct=-0.30)
    s4 = _mk_future("binance", "DUSDT", bid=1.015, ask=1.016, funding_rate_pct=-0.20, funding_interval_hours=1, next_time=settle, now=now, premium_index_pct=-0.35)
    assert await engine.evaluate_confluence_opportunities([_mk_ff_opp(b4, s4)], [b4, s4], RiskSettings(), now=now) == []


# =====================================================================
# ⑤ 线索 3 正样本（#006 INIT okx→hl + #007 DIA gate→binance）全链路
# =====================================================================
@pytest.mark.asyncio
async def test_05_clue3_positive_short_window_scalp_end_to_end() -> None:
    now = datetime(2026, 12, 24, 10, 20, 0, tzinfo=UTC)  # 距整点结算 40m
    settle_1h = datetime(2026, 12, 24, 11, 0, 0, tzinfo=UTC)
    settle_4h = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)

    # #006 INIT okx(4h ±1.5%, 未触顶) -> hl(1h ±4%)
    init_okx = _mk_future("okx", "INITUSDT", bid=0.999, ask=1.000, funding_rate_pct=-0.50, funding_interval_hours=4, next_time=settle_4h, now=now, premium_index_pct=-0.60, funding_cap_pct=1.5, funding_floor_pct=-1.5)
    init_hl = _mk_future("hyperliquid", "INITUSDT", bid=1.031, ask=1.032, funding_rate_pct=-0.80, funding_interval_hours=1, next_time=settle_1h, now=now, premium_index_pct=-3.00, funding_cap_pct=4.0, funding_floor_pct=-4.0)
    init_opp = _mk_ff_opp(init_okx, init_hl)

    # #007 DIA gate(1h ±2%) -> binance(1h ±2%)，4h 逆风(-2.8%)击穿可回归空间后走空窗短平快
    dia_gate = _mk_future("gate", "DIAUSDT", bid=0.999, ask=1.000, funding_rate_pct=-0.40, funding_interval_hours=1, next_time=settle_1h, now=now, premium_index_pct=-1.00, funding_cap_pct=2.0, funding_floor_pct=-2.0)
    dia_bn = _mk_future("binance", "DIAUSDT", bid=1.028, ask=1.029, funding_rate_pct=-1.10, funding_interval_hours=1, next_time=settle_1h, now=now, premium_index_pct=-3.50, funding_cap_pct=2.0, funding_floor_pct=-2.0)
    dia_opp = _mk_ff_opp(dia_gate, dia_bn)

    baseline = RollingSpreadBaseline()
    _seed_baseline_buckets(baseline, baseline_route_key("FF", "INITUSDT", "okx", "future", "hyperliquid", "future"), [0.50] * 10, now=now)
    _seed_baseline_buckets(baseline, baseline_route_key("FF", "DIAUSDT", "gate", "future", "binance", "future"), [0.50] * 10, now=now)

    validator = _StubLadderValidator(book_width_pct=0.10, cost_pct=0.15, cap_usdt=2_000.0)
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        engine = SemiSignalEngine(
            baseline=baseline,
            event_intel=EventIntelContextReader(""),
            orderbook_validator=validator,  # type: ignore[arg-type]
            repo=repo,
        )
        res = await engine.evaluate_spread_opportunities(
            [init_opp, dia_opp], [init_okx, init_hl, dia_gate, dia_bn], RiskSettings(), now=now
        )
        assert len(res) == 2
        # 确认盘口验深传了 funding_edge_override_pct = 0.0
        assert all(ov == 0.0 for _, _, ov in validator.calls)

        by_sym = {s.symbol: s for s in res}
        for sym in ("INITUSDT", "DIAUSDT"):
            sig = by_sym[sym]
            assert sig.tier == "ACTIONABLE"
            assert sig.metrics["eval_track"] == EVAL_TRACK_TRIAL
            assert sig.metrics["eval_track_reason"] == "trial_short_window_scalp"
            assert sig.metrics["short_window_scalp"] is True
            assert sig.metrics["scalp_zero_funding_net_pct"] > 0.80
            # conservative_net_edge_pct 严格保留原审计契约（含 4h 负资费，小于零息净边际）
            assert sig.metrics["conservative_net_edge_pct"] < sig.metrics["scalp_zero_funding_net_pct"]
            assert any(f["code"] == SHORT_WINDOW_SCALP_FLAG_CODE for f in sig.red_flags)
            assert not any(f["code"] == TRAP_FLAG_CODE for f in sig.red_flags)

            stored = await repo.get(sig.signal_id)
            assert stored is not None
            payload = render_semi_signal_pingdeck_payload(stored, is_dismiss=False, now_ms=int(now.timestamp() * 1000))
            assert "空窗净空间" in payload["body"]
            assert _field(payload, "结算空窗") is not None
            assert _field(payload, "评估口径") is not None
            assert {"text": "口径2·试跑", "color": "orange"} in payload["card"]["tags"]
    finally:
        await db.close()


# =====================================================================
# ⑥ 线索 3 负样本（封顶错配杀猪盘 + 错相 3m -3% 尾险 + 15m 滞回 + <10m 无连坐撤旧）
# =====================================================================
@pytest.mark.asyncio
async def test_06_clue3_negative_cap_mismatch_tail_60m_and_hysteresis() -> None:
    now = datetime(2026, 12, 24, 10, 20, 0, tzinfo=UTC)
    settle_1h = datetime(2026, 12, 24, 11, 0, 0, tzinfo=UTC)

    # 1) DIA gate(±2% 触顶) -> bybit(±5%) 杀猪盘必须拦死
    cap_g = _mk_future("gate", "DIAUSDT", bid=0.999, ask=1.000, funding_rate_pct=-1.90, funding_interval_hours=1, next_time=settle_1h, now=now, premium_index_pct=-2.50, funding_cap_pct=2.0, funding_floor_pct=-2.0)
    cap_b = _mk_future("bybit", "DIAUSDT", bid=1.040, ask=1.041, funding_rate_pct=-3.50, funding_interval_hours=1, next_time=settle_1h, now=now, premium_index_pct=-4.50, funding_cap_pct=5.0, funding_floor_pct=-5.0)
    cap_opp = _mk_ff_opp(cap_g, cap_b)

    # 2) 错相 3m 卖腿 -3.0%（同周期 ±4% 未触顶但 60m 聚合尾险 -3.0% < -1.00%）必须拦死
    stagger_b = _mk_future("okx", "ZUSDT", bid=0.999, ask=1.000, funding_rate_pct=-0.20, funding_interval_hours=1, next_time=settle_1h, now=now, premium_index_pct=-1.60, funding_cap_pct=4.0, funding_floor_pct=-4.0)
    stagger_s = _mk_future("bybit", "ZUSDT", bid=1.035, ask=1.036, funding_rate_pct=-3.00, funding_interval_hours=1, next_time=settle_1h + timedelta(minutes=3), now=now, premium_index_pct=-24.0, funding_cap_pct=4.0, funding_floor_pct=-4.0)
    stagger_opp = _mk_ff_opp(stagger_b, stagger_s)

    baseline = RollingSpreadBaseline()
    _seed_baseline_buckets(baseline, baseline_route_key("FF", "DIAUSDT", "gate", "future", "bybit", "future"), [0.50] * 10, now=now)
    _seed_baseline_buckets(baseline, baseline_route_key("FF", "ZUSDT", "okx", "future", "bybit", "future"), [0.50] * 10, now=now)

    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        engine = SemiSignalEngine(
            baseline=baseline,
            event_intel=EventIntelContextReader(""),
            orderbook_validator=_StubLadderValidator(),  # type: ignore[arg-type]
            repo=repo,
        )
        blocked_res = await engine.evaluate_spread_opportunities(
            [cap_opp, stagger_opp], [cap_g, cap_b, stagger_b, stagger_s], RiskSettings(), now=now
        )
        assert blocked_res == []

        # 3) 15m 滞回期不被 coarse_blocked_keys 误杀；<10m 1 拍硬撤且 blocked_legs=None
        ok_b = _mk_future("okx", "INITUSDT", bid=0.999, ask=1.000, funding_rate_pct=-0.50, funding_interval_hours=4, next_time=now + timedelta(minutes=15), now=now, premium_index_pct=-0.60, funding_cap_pct=1.5, funding_floor_pct=-1.5)
        ok_s = _mk_future("hyperliquid", "INITUSDT", bid=1.031, ask=1.032, funding_rate_pct=-0.80, funding_interval_hours=1, next_time=now + timedelta(minutes=15), now=now, premium_index_pct=-3.00, funding_cap_pct=4.0, funding_floor_pct=-4.0)
        ok_opp = _mk_ff_opp(ok_b, ok_s)
        _seed_baseline_buckets(baseline, baseline_route_key("FF", "INITUSDT", "okx", "future", "hyperliquid", "future"), [0.50] * 10, now=now)
        # 先在剩 30m 建活跃信号
        init_30_b = ok_b.model_copy(update={"funding_next_time": now + timedelta(minutes=30)})
        init_30_s = ok_s.model_copy(update={"funding_next_time": now + timedelta(minutes=30)})
        init_30_opp = _mk_ff_opp(init_30_b, init_30_s)
        created = await engine.evaluate_spread_opportunities([init_30_opp], [init_30_b, init_30_s], RiskSettings(), now=now)
        assert len(created) == 1
        sig_id = created[0].signal_id

        # 15m 滞回期再 evaluate：不得触发撤旧
        res_15m = await engine.evaluate_spread_opportunities([ok_opp], [ok_b, ok_s], RiskSettings(), now=now + timedelta(seconds=5))
        assert len(res_15m) == 1
        row_15m = await repo.get(sig_id)
        assert row_15m is not None and row_15m["status"] == "ACTIVE"

        # <10m 自然关窗（在 180s TTL 内）：reconcile 1 拍硬撤且 blocked_legs=None
        t_9m = now + timedelta(seconds=10)
        b_9m = init_30_b.model_copy(update={"timestamp": t_9m, "funding_next_time": now + timedelta(minutes=9)})
        s_9m = init_30_s.model_copy(update={"timestamp": t_9m, "funding_next_time": now + timedelta(minutes=9)})
        opp_9m = _mk_ff_opp(b_9m, s_9m)
        dismissed = await engine.reconcile_active_signals([opp_9m], markets=[b_9m, s_9m], risk_settings=RiskSettings(), now=t_9m)
        assert dismissed == 1
        row_end = await repo.get(sig_id)
        assert row_end is not None and row_end["status"] == "INVALIDATED"
        assert not (row_end["metrics"].get("_last_delivered_blocked_legs"))
    finally:
        await db.close()


# =====================================================================
# ⑦ 线索 3 防抢主推 + per_sym_cap=2 风格互补 + PingDeck 同币权衡备选
# =====================================================================
@pytest.mark.asyncio
async def test_07_clue3_track1_priority_and_pingdeck_alt_route() -> None:
    now = datetime(2026, 12, 24, 10, 20, 0, tzinfo=UTC)
    settle_1h = datetime(2026, 12, 24, 11, 0, 0, tzinfo=UTC)

    # 路线 A（口径 2 空窗线，~3.2% 价差，tail_60m≈-0.85% 过尾险，4h 逆风击穿空间 -> 走空窗短平快）：gate -> binance
    a_b = _mk_future("gate", "ALTUSDT", bid=0.999, ask=1.000, funding_rate_pct=-0.10, funding_interval_hours=1, next_time=settle_1h, now=now, premium_index_pct=-0.80, funding_cap_pct=2.0, funding_floor_pct=-2.0)
    a_s = _mk_future("binance", "ALTUSDT", bid=1.033, ask=1.034, funding_rate_pct=-0.95, funding_interval_hours=1, next_time=settle_1h, now=now, premium_index_pct=-7.60, funding_cap_pct=2.0, funding_floor_pct=-2.0)
    a_opp = _mk_ff_opp(a_b, a_s)

    # 路线 B（另一条高逆风空窗线，~3.0% 价差，验证第 2 槽不被它挤占）
    b_b = _mk_future("bitget", "ALTUSDT", bid=0.999, ask=1.000, funding_rate_pct=-0.10, funding_interval_hours=1, next_time=settle_1h, now=now, premium_index_pct=-0.80, funding_cap_pct=2.0, funding_floor_pct=-2.0)
    b_s = _mk_future("okx", "ALTUSDT", bid=1.031, ask=1.032, funding_rate_pct=-0.95, funding_interval_hours=1, next_time=settle_1h, now=now, premium_index_pct=-7.60, funding_cap_pct=2.0, funding_floor_pct=-2.0)
    b_opp = _mk_ff_opp(b_b, b_s)

    # 路线 C（口径 1 健康零资费线，1.6% 价差，约 50+ 分 >= 30.0）：bybit -> mexc
    c_b = _mk_future("bybit", "ALTUSDT", bid=0.999, ask=1.000, funding_rate_pct=0.0, funding_interval_hours=4, next_time=now + timedelta(hours=2), now=now, premium_index_pct=0.0)
    c_s = _mk_future("mexc", "ALTUSDT", bid=1.017, ask=1.018, funding_rate_pct=0.0, funding_interval_hours=4, next_time=now + timedelta(hours=2), now=now, premium_index_pct=0.0)
    c_opp = _mk_ff_opp(c_b, c_s)

    baseline = RollingSpreadBaseline()
    for ex1, ex2 in (("gate", "binance"), ("bitget", "okx"), ("bybit", "mexc")):
        _seed_baseline_buckets(baseline, baseline_route_key("FF", "ALTUSDT", ex1, "future", ex2, "future"), [0.40] * 10, now=now)

    validator = _StubLadderValidator(book_width_pct=0.10, cost_pct=0.15, cap_usdt=2_000.0)
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        engine = SemiSignalEngine(
            baseline=baseline,
            event_intel=EventIntelContextReader(""),
            orderbook_validator=validator,  # type: ignore[arg-type]
            repo=repo,
        )
        res = await engine.evaluate_spread_opportunities(
            [a_opp, b_opp, c_opp], [a_b, a_s, b_b, b_s, c_b, c_s], RiskSettings(), now=now
        )
        assert len(res) == 1
        # 严格验证 per_sym_cap == 2 且第 2 槽被健康口径 1（bybit→mexc）互补抢到
        assert len(validator.calls) == 2
        winner = res[0]
        assert winner.route["buy_exchange"] == "bybit" and winner.route["sell_exchange"] == "mexc"
        assert winner.metrics["eval_track"] == EVAL_TRACK_STANDARD
        alts = winner.metrics.get("alt_routes") or []
        assert len(alts) == 1
        assert alts[0]["buy_exchange"] == "gate" and alts[0]["sell_exchange"] == "binance"
        assert alts[0]["eval_track"] == EVAL_TRACK_TRIAL

        stored = await repo.get(winner.signal_id)
        assert stored is not None
        payload = render_semi_signal_pingdeck_payload(stored, is_dismiss=False, now_ms=int(now.timestamp() * 1000))
        alt_f = _field(payload, "同币权衡备选")
        assert alt_f is not None
        assert "[2·试跑]" in alt_f["value"]
        assert "gate→binance" in alt_f["value"]
        assert _field(payload, "评估口径") is not None
    finally:
        await db.close()


# =====================================================================
# ⑧ 线索 4 正样本（#005 INIT binance→gate）+ 回落 3.83% 后 3 拍撤旧
# =====================================================================
@pytest.mark.asyncio
async def test_08_clue4_positive_high_p50_zero_funding_and_3tick_dismiss() -> None:
    now = datetime(2026, 12, 24, 12, 10, 0, tzinfo=UTC)
    settle = now + timedelta(hours=2)
    rk = baseline_route_key("FF", "INITUSDT", "binance", "future", "gate", "future")
    baseline = RollingSpreadBaseline()
    # 构造 24h 历史含 >4h 前高位拉高 24h P50/P90 + 近 4h 已闭合 8 桶围绕 3.83%
    _seed_baseline_buckets(baseline, rk, [4.90] * 12, now=now, end_offset_buckets=17)
    _seed_baseline_buckets(baseline, rk, [3.83] * 8, now=now, end_offset_buckets=1)
    st = baseline.stats(rk, current_spread_pct=4.27, now_s=int(now.timestamp()))
    assert st.p50 is not None and st.p50 >= 4.0
    assert st.p90 is not None and st.p90 > 4.27  # 常规 24h P90 未突破
    assert st.recent_4h_count == 8
    assert st.recent_4h_p50 == pytest.approx(3.83, abs=0.02)

    bn = _mk_future("binance", "INITUSDT", bid=0.999, ask=1.000, funding_rate_pct=0.0, funding_interval_hours=4, next_time=settle, now=now, premium_index_pct=0.20)
    gt = _mk_future("gate", "INITUSDT", bid=1.0436, ask=1.0446, funding_rate_pct=0.0, funding_interval_hours=4, next_time=settle, now=now, premium_index_pct=0.25)
    opp = _mk_ff_opp(bn, gt)
    assert opp.open_spread_pct == pytest.approx(4.27, abs=0.03)

    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        engine = SemiSignalEngine(
            baseline=baseline,
            event_intel=EventIntelContextReader(""),
            orderbook_validator=_StubLadderValidator(cost_pct=0.10),  # type: ignore[arg-type]
            repo=repo,
        )
        res = await engine.evaluate_spread_opportunities([opp], [bn, gt], RiskSettings(), now=now)
        assert len(res) == 1
        sig = res[0]
        assert sig.metrics["eval_track"] == EVAL_TRACK_TRIAL
        assert sig.metrics["eval_track_reason"] == "trial_high_p50_zero_funding"
        assert sig.metrics["effective_p50_pct"] == pytest.approx(3.83, abs=0.02)
        assert any(f["code"] == HIGH_P50_ZERO_FUNDING_FLAG_CODE for f in sig.red_flags)

        # 回落至 3.83% 后连续 3 拍撤旧
        gt_drop = gt.model_copy(update={"bid": 1.0390, "ask": 1.0400})
        opp_drop = _mk_ff_opp(bn, gt_drop)
        assert await engine.reconcile_active_signals([opp_drop], markets=[bn, gt_drop], risk_settings=RiskSettings(), now=now + timedelta(seconds=5)) == 0
        assert await engine.reconcile_active_signals([opp_drop], markets=[bn, gt_drop], risk_settings=RiskSettings(), now=now + timedelta(seconds=10)) == 0
        assert await engine.reconcile_active_signals([opp_drop], markets=[bn, gt_drop], risk_settings=RiskSettings(), now=now + timedelta(seconds=15)) == 1
    finally:
        await db.close()


# =====================================================================
# ⑨ 线索 4 死高原 + 当前桶 EMA 防自噬 + >15m 持续脱锚 + 有逆风资费不放行
# =====================================================================
@pytest.mark.asyncio
async def test_09_clue4_dead_plateau_ema_autophagy_depeg_and_headwind() -> None:
    now = datetime(2026, 12, 24, 12, 10, 0, tzinfo=UTC)
    settle = now + timedelta(hours=2)
    rk = baseline_route_key("FF", "PLATUSDT", "binance", "future", "gate", "future")

    # 1) 恒定死高原 +4.00% ± 0.03% -> 100% 拦死
    bl_plat = RollingSpreadBaseline()
    _seed_baseline_buckets(bl_plat, rk, [4.00] * 16, now=now)
    b1 = _mk_future("binance", "PLATUSDT", bid=0.999, ask=1.000, funding_rate_pct=0.0, funding_interval_hours=4, next_time=settle, now=now, premium_index_pct=0.1)
    s1 = _mk_future("gate", "PLATUSDT", bid=1.0411, ask=1.0421, funding_rate_pct=0.0, funding_interval_hours=4, next_time=settle, now=now, premium_index_pct=0.1)
    eng_plat = SemiSignalEngine(baseline=bl_plat, event_intel=EventIntelContextReader(""), orderbook_validator=_StubLadderValidator())  # type: ignore[arg-type]
    assert await eng_plat.evaluate_spread_opportunities([_mk_ff_opp(b1, s1)], [b1, s1], RiskSettings(), now=now) == []

    # 2) 当前 15m 桶 EMA 写入高值绝不抬高已闭合 recent_4h_p90（P1-4 防自噬）
    bl_ema = RollingSpreadBaseline()
    _seed_baseline_buckets(bl_ema, rk, [3.80] * 8, now=now)
    st_before = bl_ema.stats(rk, now_s=int(now.timestamp()))
    for sec in (0, 30, 60, 90):
        bl_ema.observe(rk, 6.50, int(now.timestamp()) + sec)
    st_after = bl_ema.stats(rk, now_s=int(now.timestamp()) + 90)
    assert st_after.recent_4h_p90 == pytest.approx(st_before.recent_4h_p90)  # type: ignore[arg-type]

    # 3) 持续 >15m（900s）触发 PERSISTENT_STRUCTURAL_DEPEG 硬红灯压入 WATCH
    bl_depeg = RollingSpreadBaseline()
    rk_d = baseline_route_key("FF", "DEPEGUSDT", "binance", "future", "gate", "future")
    _seed_baseline_buckets(bl_depeg, rk_d, [4.90] * 12, now=now, end_offset_buckets=17)
    _seed_baseline_buckets(bl_depeg, rk_d, [3.83] * 8, now=now, end_offset_buckets=1)
    eng_depeg = SemiSignalEngine(baseline=bl_depeg, event_intel=EventIntelContextReader(""), orderbook_validator=_StubLadderValidator(cost_pct=0.10))  # type: ignore[arg-type]
    bd = _mk_future("binance", "DEPEGUSDT", bid=0.999, ask=1.000, funding_rate_pct=0.0, funding_interval_hours=4, next_time=settle, now=now, premium_index_pct=0.2)
    sd = _mk_future("gate", "DEPEGUSDT", bid=1.0436, ask=1.0446, funding_rate_pct=0.0, funding_interval_hours=4, next_time=settle, now=now, premium_index_pct=0.25)
    od = _mk_ff_opp(bd, sd)
    eng_depeg._breakout_state[rk_d] = (int((now - timedelta(seconds=950)).timestamp()), int((now - timedelta(seconds=10)).timestamp()))
    assert await eng_depeg.evaluate_spread_opportunities([od], [bd, sd], RiskSettings(), now=now) == []
    assert any(
        any(f["code"] == "PERSISTENT_STRUCTURAL_DEPEG" for f in w.red_flags)
        for w in eng_depeg._spread_watch_queue
    )

    # 4) 有逆风资费不放行
    bl_hw = RollingSpreadBaseline()
    rk_hw = baseline_route_key("FF", "HWUSDT", "binance", "future", "gate", "future")
    _seed_baseline_buckets(bl_hw, rk_hw, [4.90] * 12, now=now, end_offset_buckets=17)
    _seed_baseline_buckets(bl_hw, rk_hw, [3.83] * 8, now=now, end_offset_buckets=1)
    eng_hw = SemiSignalEngine(baseline=bl_hw, event_intel=EventIntelContextReader(""), orderbook_validator=_StubLadderValidator(cost_pct=0.10))  # type: ignore[arg-type]
    bh = _mk_future("binance", "HWUSDT", bid=0.999, ask=1.000, funding_rate_pct=0.15, funding_interval_hours=4, next_time=settle, now=now, premium_index_pct=0.2)
    sh = _mk_future("gate", "HWUSDT", bid=1.0436, ask=1.0446, funding_rate_pct=-0.10, funding_interval_hours=4, next_time=settle, now=now, premium_index_pct=0.2)
    assert await eng_hw.evaluate_spread_opportunities([_mk_ff_opp(bh, sh)], [bh, sh], RiskSettings(), now=now) == []


# =====================================================================
# ⑩ 总开关 SEMI_RELAXED_TRIAL_ENABLED=false 关闭 2A/2B/2C，口径 1 100% 正常
# =====================================================================
@pytest.mark.asyncio
async def test_10_global_switch_disables_track2_preserves_track1() -> None:
    now = datetime(2026, 12, 24, 10, 20, 0, tzinfo=UTC)
    settle_1h = datetime(2026, 12, 24, 11, 0, 0, tzinfo=UTC)
    settle_2m = now + timedelta(minutes=2)

    # 2A 样本
    bg_2a = _mk_future("bitget", "DIAUSDT", bid=0.999, ask=1.000, funding_rate_pct=-0.05, funding_interval_hours=1, next_time=settle_2m, now=now, premium_index_pct=-0.95)
    bn_2a = _mk_future("binance", "DIAUSDT", bid=1.011, ask=1.012, funding_rate_pct=-0.175, funding_interval_hours=1, next_time=settle_2m, now=now, premium_index_pct=-0.20)
    # 2B 样本（4h 逆风 -2.8% 击穿可回归空间）
    gt_2b = _mk_future("gate", "SCALPUSDT", bid=0.999, ask=1.000, funding_rate_pct=-0.40, funding_interval_hours=1, next_time=settle_1h, now=now, premium_index_pct=-1.00)
    bn_2b = _mk_future("binance", "SCALPUSDT", bid=1.028, ask=1.029, funding_rate_pct=-1.10, funding_interval_hours=1, next_time=settle_1h, now=now, premium_index_pct=-3.50)
    # 2C 样本
    bn_2c = _mk_future("binance", "WAVEUSDT", bid=0.999, ask=1.000, funding_rate_pct=0.0, funding_interval_hours=4, next_time=now + timedelta(hours=2), now=now, premium_index_pct=0.20)
    gt_2c = _mk_future("gate", "WAVEUSDT", bid=1.0436, ask=1.0446, funding_rate_pct=0.0, funding_interval_hours=4, next_time=now + timedelta(hours=2), now=now, premium_index_pct=0.25)
    # 口径 1 线索 1 样本（sym_deep_carry）
    bg_t1 = _mk_future("bitget", "SYMUSDT", bid=0.999, ask=1.000, funding_rate_pct=-2.00, funding_interval_hours=1, next_time=settle_1h, now=now, premium_index_pct=-3.50)
    bn_t1 = _mk_future("binance", "SYMUSDT", bid=1.012, ask=1.013, funding_rate_pct=-1.75, funding_interval_hours=1, next_time=settle_1h, now=now, premium_index_pct=-1.75)

    baseline = RollingSpreadBaseline()
    _seed_baseline_buckets(baseline, baseline_route_key("FF", "SCALPUSDT", "gate", "future", "binance", "future"), [0.50] * 10, now=now)
    wave_rk = baseline_route_key("FF", "WAVEUSDT", "binance", "future", "gate", "future")
    _seed_baseline_buckets(baseline, wave_rk, [4.90] * 12, now=now, end_offset_buckets=17)
    _seed_baseline_buckets(baseline, wave_rk, [3.83] * 8, now=now, end_offset_buckets=1)
    mem = RollingPremiumFundingMemory()
    _seed_pf_memory(mem, [bg_2a, bn_2a, bg_t1, bn_t1], now=now, buckets=22)

    engine_off = SemiSignalEngine(
        baseline=baseline,
        event_intel=EventIntelContextReader(""),
        orderbook_validator=_StubLadderValidator(cost_pct=0.10),  # type: ignore[arg-type]
        premium_funding_memory=mem,
        semi_confluence_mode="active",
        semi_relaxed_trial_enabled=False,
    )
    # 2B + 2C 全部静默关闭
    assert await engine_off.evaluate_spread_opportunities(
        [_mk_ff_opp(gt_2b, bn_2b), _mk_ff_opp(bn_2c, gt_2c)], [gt_2b, bn_2b, bn_2c, gt_2c], RiskSettings(), now=now
    ) == []
    # 2A 静默关闭，口径 1（sym_deep_carry）100% 正常放行
    conf_res = await engine_off.evaluate_confluence_opportunities(
        [_mk_ff_opp(bg_2a, bn_2a), _mk_ff_opp(bg_t1, bn_t1)], [bg_2a, bn_2a, bg_t1, bn_t1], RiskSettings(), now=now
    )
    assert [c.symbol for c in conf_res] == ["SYMUSDT"]
    assert conf_res[0].metrics["eval_track"] == EVAL_TRACK_STANDARD
    assert conf_res[0].metrics["eval_track_reason"] == "sym_deep_carry"


# =====================================================================
# ⑪ PingDeck 字段、eval_track 持久化契约及空窗升级/冷却破窗同量纲比对
# =====================================================================
@pytest.mark.asyncio
async def test_11_pingdeck_persistence_and_scalp_upgrade_cooldown_parity() -> None:
    now_ms = int(datetime(2026, 12, 24, 10, 20, 0, tzinfo=UTC).timestamp() * 1000)
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        sig_key = signal_key_for_route("SPREAD_REVERSION", "FF", "DIAUSDT", "gate", "future", "binance", "future")
        cand1 = SemiAutoSignalCandidate(
            signal_id="sig_scalp_1",
            signal_key=sig_key,
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="DIAUSDT",
            pair_type="FF",
            route={"symbol": "DIAUSDT", "pair_type": "FF", "buy_exchange": "gate", "buy_market_type": "future", "sell_exchange": "binance", "sell_market_type": "future"},
            metrics={
                "open_spread_pct": 2.50,
                "executable_open_pct": 2.50,
                "conservative_net_edge_pct": -1.20,  # 审计原契约（负值）
                "scalp_zero_funding_net_pct": 2.35,  # 空窗同量纲净边际
                "expected_4h_net_funding_pct": -3.55,
                "scalp_window_minutes": 38.0,
                "short_window_scalp": True,
                "eval_track": EVAL_TRACK_TRIAL,
                "eval_track_reason": "trial_short_window_scalp",
                "alt_routes": [
                    {
                        "buy_exchange": "okx",
                        "sell_exchange": "bybit",
                        "executable_open_pct": 1.80,
                        "expected_4h_net_funding_pct": -0.05,
                        "eval_track": EVAL_TRACK_STANDARD,
                    }
                ],
            },
            red_flags=({"code": SHORT_WINDOW_SCALP_FLAG_CODE, "severity": "warning", "title": "结算空窗短平快"},),
            score=62.0,
            expires_at_ms=now_ms + 180_000,
            created_at_ms=now_ms,
        )
        import json
        await repo.upsert_actionable(cand1, now_ms=now_ms)
        stored = await repo.get("sig_scalp_1")
        assert stored is not None
        assert stored["metrics"]["eval_track"] == EVAL_TRACK_TRIAL
        assert stored["metrics"]["eval_track_reason"] == "trial_short_window_scalp"
        async with db.execute("SELECT metrics_json FROM semi_signals WHERE signal_id = ?", ("sig_scalp_1",)) as cur:
            raw_m1 = json.loads((await cur.fetchone())["metrics_json"])
        assert raw_m1["_last_pushed_net_edge_pct"] == pytest.approx(2.35)

        payload = render_semi_signal_pingdeck_payload(stored, is_dismiss=False, now_ms=now_ms)
        assert payload["metadata"]["eval_track"] == EVAL_TRACK_TRIAL
        assert payload["metadata"]["eval_track_reason"] == "trial_short_window_scalp"
        assert "空窗净空间 +2.35% (4h含息 -3.55%)" in payload["body"]
        eval_f = _field(payload, "评估口径")
        assert eval_f is not None and "口径2·试跑" in eval_f["value"] and "trial_short_window_scalp" in eval_f["value"]
        alt_f = _field(payload, "同币权衡备选")
        assert alt_f is not None and "[1·标准]" in alt_f["value"] and "okx→bybit" in alt_f["value"]

        # 同量纲在线升级：+0.40% 扩口（2.35 -> 2.75，虽然 conservative_net_edge_pct 仍为 -0.80）应递增 source_version
        cand2 = SemiAutoSignalCandidate(
            **{
                **cand1.__dict__,
                "signal_id": "sig_scalp_2",
                "metrics": {**cand1.metrics, "conservative_net_edge_pct": -0.80, "scalp_zero_funding_net_pct": 2.75},
            }
        )
        await repo.upsert_actionable(cand2, now_ms=now_ms + 40_000)
        stored2 = await repo.get("sig_scalp_1")
        assert stored2 is not None
        assert stored2["source_version"] == 2
        async with db.execute("SELECT metrics_json FROM semi_signals WHERE signal_id = ?", ("sig_scalp_1",)) as cur:
            raw_m2 = json.loads((await cur.fetchone())["metrics_json"])
        assert raw_m2["_last_pushed_net_edge_pct"] == pytest.approx(2.75)
    finally:
        await db.close()


# =====================================================================
# ⑫ 环境变量 SEMI_RELAXED_TRIAL_ENABLED 默认值与解析契约
# =====================================================================
def test_12_config_env_semi_relaxed_trial_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        monkeypatch.delenv("SEMI_RELAXED_TRIAL_ENABLED", raising=False)
        get_settings.cache_clear()
        assert get_settings().semi_relaxed_trial_enabled is True
        monkeypatch.setenv("SEMI_RELAXED_TRIAL_ENABLED", "false")
        get_settings.cache_clear()
        assert get_settings().semi_relaxed_trial_enabled is False
        monkeypatch.setenv("SEMI_RELAXED_TRIAL_ENABLED", "0")
        get_settings.cache_clear()
        assert get_settings().semi_relaxed_trial_enabled is False
        monkeypatch.setenv("SEMI_RELAXED_TRIAL_ENABLED", "true")
        get_settings.cache_clear()
        assert get_settings().semi_relaxed_trial_enabled is True
    finally:
        monkeypatch.delenv("SEMI_RELAXED_TRIAL_ENABLED", raising=False)
        get_settings.cache_clear()
