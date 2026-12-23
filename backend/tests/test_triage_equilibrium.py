"""L3 高盈亏比平衡点与终值资费博弈引擎专项验收单测。"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from math import isfinite
from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import pytest

from app.db.repositories import OpportunityHistoryRepository
from app.db.schema import initialize_schema
from app.exchanges.binance import BinanceAdapter
from app.exchanges.bitget import BitgetAdapter
from app.exchanges.bybit import BybitAdapter
from app.exchanges.gate import GateAdapter
from app.exchanges.hyperliquid import HyperliquidAdapter
from app.exchanges.okx import OKXAdapter
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import OpportunityType
from app.models.orderbook import OrderBookLevel, OrderBookSnapshot
from app.models.settings import AstroCardSettings, BigSpreadMute, FeeSettings, RiskSettings
from app.services.binance_tradfi_schedule import (
    BinanceTradingScheduleSnapshot,
    TradfiSessionInterval,
)
from app.services.event_intel_context import EventIntelContextReader
from app.services.orderbook_validator import (
    NotionalLadderResult,
    NotionalTierEvaluation,
    OrderBookDepthValidator,
)
from app.services.semi_param_recommender import recommend_astro_params
from app.services.semi_signal_engine import RollingSpreadBaseline
from app.services.spread_engine import build_directional_opportunity
from app.services.triage_dossier import DossierRouteSpec, TriageDossierService
from app.services.triage_equilibrium import (
    RawSpreadSample,
    analyze_route_equilibrium,
    normalize_target_rr,
    project_leg_funding,
)


def _mk_snap(
    exchange: str,
    *,
    symbol: str = "BARDUSDT",
    bid: float = 1.0,
    ask: float = 1.0005,
    market_type: MarketType = MarketType.FUTURE,
    funding_rate_pct: float | None = 0.01,
    funding_next_rate_pct: float | None = None,
    funding_interval_hours: int | None = 8,
    funding_next_time: datetime | None = None,
    funding_cap_pct: float | None = None,
    funding_floor_pct: float | None = None,
    premium_index_pct: float | None = None,
    funding_formula_type: str | None = None,
    funding_method: str | None = None,
    mark_price: float | None = None,
    index_price: float | None = None,
    now: datetime | None = None,
    raw_symbol: str | None = None,
    dex: str | None = None,
    price_mult: float = 1.0,
    is_estimated: bool = False,
    quote_kind: str = "book",
    tradfi_underlying_type: str | None = None,
) -> MarketSnapshot:
    ts = now or datetime(2026, 12, 16, 8, 6, 46, tzinfo=UTC)
    return MarketSnapshot(
        symbol=symbol,
        base=symbol.removesuffix("USDT"),
        quote="USDT",
        exchange=exchange,
        market_type=market_type,
        bid=bid,
        ask=ask,
        bid_size=50_000.0,
        ask_size=50_000.0,
        volume_24h_usdt=10_000_000.0,
        funding_rate_pct=funding_rate_pct,
        funding_next_rate_pct=funding_next_rate_pct,
        funding_interval_hours=funding_interval_hours,
        funding_next_time=funding_next_time,
        funding_cap_pct=funding_cap_pct,
        funding_floor_pct=funding_floor_pct,
        premium_index_pct=premium_index_pct,
        funding_formula_type=funding_formula_type,
        funding_method=funding_method,
        mark_price=mark_price,
        index_price=index_price,
        timestamp=ts,
        raw_symbol=raw_symbol or symbol,
        dex=dex,
        symbol_alias_price_multiplier=price_mult,
        is_estimated=is_estimated,
        quote_kind=quote_kind,
        tradfi_underlying_type=tradfi_underlying_type,
        asset_id=f"asset:{symbol}",
        identity_status="verified",
        unit_status="verified",
        identity_checked=True,
        binding_valid_until=ts + timedelta(hours=24),
    )


def _mk_ladder(
    *,
    buy_vwap: float,
    sell_vwap: float,
    rev_buy_vwap: float | None = None,
    rev_sell_vwap: float | None = None,
    fully_filled: bool = True,
    rev_fully_filled: bool = True,
) -> NotionalLadderResult:
    exec_open = (sell_vwap - buy_vwap) / buy_vwap * 100.0
    return NotionalLadderResult(
        ok=True,
        fetched_at_ms=1_700_000_000_000,
        price_band_pct=0.5,
        buy_depth_usdt=10_000.0,
        sell_depth_usdt=10_000.0,
        min_depth_usdt=10_000.0,
        buy_book_age_ms=100,
        sell_book_age_ms=100,
        max_positive_edge_usdt=5_000.0,
        tiers=(
            NotionalTierEvaluation(
                notional_usdt=500.0,
                buy_filled_usdt=500.0 if fully_filled else 200.0,
                sell_filled_usdt=500.0 if fully_filled else 200.0,
                fully_filled=fully_filled,
                buy_vwap=buy_vwap,
                sell_vwap=sell_vwap,
                executable_open_pct=exec_open,
                slippage_loss_pct=0.05,
                cost_pct=0.15,
                funding_edge_pct=0.0,
                net_edge_pct=exec_open - 0.15,
                spread_net_edge_pct=exec_open - 0.15,
            ),
        ),
        reverse_ref_notional_usdt=500.0 if rev_buy_vwap is not None else None,
        reverse_buy_vwap=rev_buy_vwap,
        reverse_sell_vwap=rev_sell_vwap,
        reverse_fully_filled=rev_fully_filled if rev_buy_vwap is not None else False,
        reverse_min_depth_usdt=8_000.0 if rev_buy_vwap is not None else None,
    )


def _mk_history(
    now: datetime,
    *,
    count: int = 100,
    step_minutes: int = 10,
    center: float = 0.25,
    amp: float = 0.65,
    book_width: float = 0.08,
) -> list[RawSpreadSample]:
    """构造无截断、覆盖 >= 16h 的周期波动历史样本。"""
    import math

    out: list[RawSpreadSample] = []
    start = now - timedelta(minutes=count * step_minutes)
    for i in range(count):
        ts = start + timedelta(minutes=i * step_minutes)
        val = center + amp * math.sin(i * 0.45)
        out.append(
            RawSpreadSample(
                ts_ms=int(ts.timestamp() * 1000),
                open_spread_pct=val,
                close_spread_pct=val + book_width,
            )
        )
    return out


def test_bard_screenshot_three_cards_terminal_funding_and_reverse_verdict():
    """复现用户截图 BARD 三张卡（4h/1% OKX vs 1h/2% Bybit/Bitget/Binance，刚过整点 6m46s）。"""
    now = datetime(2026, 12, 16, 8, 6, 46, tzinfo=UTC)
    next_1h = now + timedelta(minutes=53, seconds=14)
    next_4h = now + timedelta(hours=3, minutes=53, seconds=14)

    okx_leg = _mk_snap(
        "okx",
        bid=0.9998,
        ask=1.0000,
        funding_rate_pct=-0.622,
        funding_interval_hours=4,
        funding_next_time=next_4h,
        funding_cap_pct=1.0,
        funding_floor_pct=-1.0,
        premium_index_pct=-14.3816,
        funding_formula_type="withRate",
        now=now,
    )
    bybit_leg = _mk_snap(
        "bybit",
        bid=1.02255,
        ask=1.02275,
        funding_rate_pct=-1.452,
        funding_interval_hours=1,
        funding_next_time=next_1h,
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
        mark_price=1.0226,
        index_price=1.0226 / (1.0 - 0.118081),
        now=now,
    )
    bitget_leg = _mk_snap(
        "bitget",
        bid=1.0142,
        ask=1.0158,
        funding_rate_pct=-0.223,
        funding_interval_hours=1,
        funding_next_time=next_1h,
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
        mark_price=1.015,
        index_price=1.015 / (1.0 - 0.092557),
        now=now,
    )
    binance_leg = _mk_snap(
        "binance",
        bid=1.0184,
        ask=1.0193,
        funding_rate_pct=-0.233,
        funding_interval_hours=1,
        funding_next_time=next_1h,
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
        mark_price=1.0188,
        index_price=1.0188 / (1.0 - 0.127445),
        now=now,
    )
    peers = (okx_leg, bybit_leg, bitget_leg, binance_leg)
    hist = _mk_history(now, count=96, step_minutes=15, center=0.8, amp=1.0, book_width=0.10)

    # 1) 重点验证 okx -> binance（表面绿字 +0.389%，实为周期初进度条陷阱！）
    opp_bn = build_directional_opportunity(okx_leg, binance_leg, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05)
    ladder_bn = _mk_ladder(
        buy_vwap=1.0002,
        sell_vwap=1.0182,
        rev_buy_vwap=1.0195,
        rev_sell_vwap=0.9996,
    )
    eq_bn = analyze_route_equilibrium(
        opp=opp_bn,
        buy_leg=okx_leg,
        sell_leg=binance_leg,
        peer_markets=peers,
        raw_history=hist,
        history_source="exchange_light_kline",
        ladder=ladder_bn,
        now=now,
        target_rr=2.0,
    )
    # 关键断言：绝不被表面 -0.233% 骗进去，按实盘校验的 Binance 1h (÷8) 终值应落在 [-1.65%, -1.40%]（2026-12-16 09:00 实盘结算 -1.5123%）并触发进度条预警
    assert -1.65 <= eq_bn.sell_leg_funding.projected_current_rate_pct <= -1.40
    assert eq_bn.sell_leg_funding.twap_ramping_warning is True
    assert eq_bn.buy_leg_funding.projected_current_rate_pct <= -0.95
    assert eq_bn.action_zone == "UNATTRACTIVE"
    assert eq_bn.current_reward_pct < 0
    # 按实盘 1h 资费 (~1.45%) 校准后保本线约 2.66%，仍显著高于实时价差 1.82% (+0.83%)
    assert eq_bn.breakeven_open_pct > opp_bn.open_spread_pct + 0.70
    assert eq_bn.recommended_open_pct > opp_bn.open_spread_pct + 5.0
    # 快枪档因达上限 80%+ 挤兑风险与重刀逆风，必须降级禁一键带入
    scalp = next(p for p in eq_bn.presets if p.key == "PRE_SETTLEMENT_SCALP")
    assert scalp.allow_one_click is False
    assert scalp.requires_manual_close_ack is True
    # 同币横向 PK 应覆盖 bybit / bitget / binance 三条路线
    pk_sells = {row["sell_exchange"] for row in eq_bn.peer_comparison}
    assert {"bybit", "bitget", "binance"}.issubset(pk_sells)
    # 推荐器在 UNATTRACTIVE 下也必须守住保本底线且 close_pct == expected_exit_pct
    rec_bn = recommend_astro_params(opp_bn, strategy_type="SPREAD_REVERSION", ladder=ladder_bn, equilibrium=eq_bn)
    assert rec_bn.close_spread_pct == round(eq_bn.expected_exit_pct, 4)
    assert rec_bn.open_spread_pct >= round(eq_bn.breakeven_open_pct + 0.15, 4)

    # 2) 当正向价差收敛到 +0.60%（低基差入场）且 1h 深度负溢价触及 -2% 上限时，反手吃 4h 资费应明确判为 REVERSE_BETTER
    binance_tight = _mk_snap(
        "binance",
        bid=1.0060,
        ask=1.0064,
        funding_rate_pct=-0.233,
        funding_interval_hours=1,
        funding_next_time=next_1h,
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
        mark_price=1.0062,
        index_price=1.0062 / (1.0 - 0.35),
        now=now,
    )
    opp_tight = build_directional_opportunity(okx_leg, binance_tight, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05)
    ladder_tight = _mk_ladder(buy_vwap=1.0001, sell_vwap=1.0059, rev_buy_vwap=1.0066, rev_sell_vwap=0.9997)
    hist_tight = _mk_history(now, count=96, step_minutes=15, center=0.5, amp=0.4, book_width=0.05)
    eq_tight = analyze_route_equilibrium(
        opp=opp_tight,
        buy_leg=okx_leg,
        sell_leg=binance_tight,
        peer_markets=(okx_leg, binance_tight),
        raw_history=hist_tight,
        history_source="exchange_light_kline",
        ladder=ladder_tight,
        now=now,
        target_rr=2.0,
    )
    assert eq_tight.action_zone == "UNATTRACTIVE"
    assert eq_tight.reverse_evaluation["status"] == "ok"
    assert eq_tight.reverse_evaluation["reward_pct"] > 1.5
    assert eq_tight.reverse_evaluation["rr_ratio"] >= 1.2
    assert eq_tight.direction_verdict == "REVERSE_BETTER"
    assert eq_tight.reverse_evaluation["reverse_target_query"]["strategy_type"] == "FUNDING_CARRY"


def test_funding_formulas_okx_gate_hl_binance_offhours_and_smooth_continuity():
    """验证 OKX withRate/noRate/next_period、Gate 当期口径、HL /8 折算、Binance 休市半溢价与无 alpha=0.40 断崖。"""
    now = datetime(2026, 12, 16, 8, 20, 0, tzinfo=UTC)

    # OKX withRate vs noRate（-1.6% 溢价、4h、cap=1.5%：withRate 除以 2 约 -0.775%，noRate 不除直达 -1.5%）
    okx_with = _mk_snap(
        "okx",
        funding_rate_pct=-0.75,
        funding_interval_hours=4,
        funding_next_time=now + timedelta(hours=3, minutes=40),
        funding_cap_pct=1.5,
        funding_floor_pct=-1.5,
        premium_index_pct=-1.6,
        funding_formula_type="withRate",
        now=now,
    )
    okx_no = okx_with.model_copy(update={"funding_formula_type": "noRate"})
    p_with = project_leg_funding(okx_with, side="short", now=now)
    p_no = project_leg_funding(okx_no, side="short", now=now)
    assert abs(p_with.steady_rate_pct - (-0.775)) < 0.01
    assert abs(p_no.steady_rate_pct - (-1.5)) < 0.01

    # OKX next_period：funding_next_time 指向下下期 (+7h40m)，必须折叠回当期 (+3h40m) 并锁死当期费率
    okx_locked = _mk_snap(
        "okx",
        funding_rate_pct=-0.42,
        funding_next_rate_pct=-1.20,
        funding_interval_hours=4,
        funding_next_time=now + timedelta(hours=7, minutes=40),
        funding_cap_pct=1.5,
        funding_floor_pct=-1.5,
        premium_index_pct=-10.0,
        funding_formula_type="withRate",
        funding_method="next_period",
        now=now,
    )
    p_locked = project_leg_funding(okx_locked, side="long", now=now)
    assert p_locked.current_locked is True
    assert p_locked.projected_current_rate_pct == pytest.approx(-0.42)
    assert 215.0 <= (p_locked.minutes_to_settlement or 0) <= 225.0

    # Gate：当期为 -1.8%，indicative 为 -0.05%，绝不可错取 indicative
    gate_leg = _mk_snap(
        "gate",
        funding_rate_pct=-1.80,
        funding_next_rate_pct=-0.05,
        funding_interval_hours=1,
        funding_next_time=now + timedelta(minutes=10),
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
        mark_price=1.0,
        index_price=1.02,
        now=now,
    )
    p_gate = project_leg_funding(gate_leg, side="short", now=now)
    assert p_gate.reported_rate_pct == pytest.approx(-1.80)
    assert p_gate.projected_current_rate_pct <= -1.50

    # Hyperliquid：premium=-4.0%（8h 口径）按小时折算必须 /8 ≈ -0.49375%，且 next_time=None 自动补齐整点
    hl_leg = _mk_snap(
        "hyperliquid",
        funding_rate_pct=-0.45,
        funding_interval_hours=1,
        funding_next_time=None,
        funding_cap_pct=4.0,
        funding_floor_pct=-4.0,
        premium_index_pct=-4.0,
        raw_symbol="xyz:NVDA",
        dex="xyz",
        now=now,
    )
    p_hl = project_leg_funding(hl_leg, side="short", now=now)
    assert p_hl.next_settlement_at is not None
    assert abs(p_hl.steady_rate_pct - (-0.49375)) < 0.01

    # 连续性验证（消除 alpha=0.40 断崖跳变）：每分钟步进相邻变化应平缓 < 0.08%
    vals: list[float] = []
    for minute in range(18, 32):
        alpha = minute / 60.0
        t_cur = datetime(2026, 12, 16, 8, minute, 0, tzinfo=UTC)
        bn = _mk_snap(
            "binance",
            funding_rate_pct=-2.0 * alpha,
            funding_interval_hours=1,
            funding_next_time=datetime(2026, 12, 16, 9, 0, 0, tzinfo=UTC),
            funding_cap_pct=2.0,
            funding_floor_pct=-2.0,
            mark_price=0.90,
            index_price=1.00,
            now=t_cur,
        )
        vals.append(project_leg_funding(bn, side="short", now=t_cur).projected_current_rate_pct)
    max_step = max(abs(vals[i] - vals[i - 1]) for i in range(1, len(vals)))
    assert max_step < 0.08

    # Binance TradFi 休市半溢价
    sched = BinanceTradingScheduleSnapshot(
        fetched_at_utc=now,
        update_time_utc=now,
        schedules_by_market={
            "EQUITY": (
                TradfiSessionInterval(
                    start_utc=now - timedelta(hours=1),
                    end_utc=now + timedelta(hours=1),
                    session_type="NO_TRADING",
                ),
            )
        },
    )
    bn_tradfi = _mk_snap(
        "binance",
        symbol="NVDAUSDT",
        funding_rate_pct=-0.20,
        funding_interval_hours=4,
        funding_next_time=now + timedelta(hours=3),
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
        mark_price=0.98,
        index_price=1.00,
        tradfi_underlying_type="EQUITY",
        now=now,
    )
    p_tf = project_leg_funding(bn_tradfi, side="short", now=now, trading_schedule=sched)
    assert p_tf.offhours_half_premium is True
    assert abs((p_tf.premium_index_pct or 0.0) - (-1.0)) < 0.05


def test_p0_2_dynamic_risk_no_collapse_and_p0_1_censored_history_guard():
    """验证 P0-2（创新高 Risk 不塌陷且禁 ENTER_NOW）与 P0-1（截断/短历史禁一键预设）。"""
    now = datetime(2026, 12, 16, 8, 30, 0, tzinfo=UTC)
    next_t = now + timedelta(hours=4)
    # 创新高场景：历史在 [0.1%, 1.2%]，现价暴走至 +3.5%
    buy_m = _mk_snap("okx", bid=1.0000, ask=1.0002, funding_rate_pct=0.01, funding_interval_hours=8, funding_next_time=next_t, now=now)
    sell_m = _mk_snap("binance", bid=1.0358, ask=1.0362, funding_rate_pct=0.01, funding_interval_hours=8, funding_next_time=next_t, now=now)
    opp = build_directional_opportunity(buy_m, sell_m, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05)
    ladder = _mk_ladder(buy_vwap=1.0003, sell_vwap=1.0357, rev_buy_vwap=1.0363, rev_sell_vwap=0.9999)
    hist = _mk_history(now, count=96, step_minutes=15, center=0.5, amp=0.6, book_width=0.05)

    eq_high = analyze_route_equilibrium(
        opp=opp,
        buy_leg=buy_m,
        sell_leg=sell_m,
        raw_history=hist,
        history_source="exchange_light_kline",
        ladder=ladder,
        now=now,
        target_rr=2.0,
    )
    assert eq_high.current_risk_pct >= 0.20 * abs(opp.open_spread_pct)
    assert eq_high.action_zone != "ENTER_NOW"  # 创新高绝不可诱发 ENTER_NOW
    assert isfinite(eq_high.tail_risk_pct) and eq_high.tail_risk_pct >= 0.0

    # P0-1：全部样本 >= 0.5% 左截断（local_opportunity_history）→ 降级只读，所有预设 allow_one_click=False
    censored_hist = [
        RawSpreadSample(
            ts_ms=int((now - timedelta(minutes=i * 15)).timestamp() * 1000),
            open_spread_pct=0.65 + (i % 5) * 0.15,
            close_spread_pct=0.72 + (i % 5) * 0.15,
        )
        for i in range(40)
    ]
    eq_censored = analyze_route_equilibrium(
        opp=opp,
        buy_leg=buy_m,
        sell_leg=sell_m,
        raw_history=censored_hist,
        history_source="local_opportunity_history",
        censored_below_pct=0.5,
        ladder=ladder,
        now=now,
        target_rr=2.0,
    )
    assert eq_censored.history_reliable is False
    assert eq_censored.history_confidence == "censored"
    assert eq_censored.action_zone != "ENTER_NOW"
    assert all(not p.allow_one_click for p in eq_censored.presets)


def test_p0_3_reverse_missing_book_degraded_and_sf_reverse_blocked_and_hard_flag_circuit_breaker():
    """验证缺反向盘口禁 REVERSE_BETTER、SF 反手阻断、硬红灯不可收敛熔断。"""
    now = datetime(2026, 12, 16, 8, 10, 0, tzinfo=UTC)
    next_1h = now + timedelta(minutes=50)
    next_4h = now + timedelta(hours=3, minutes=50)
    okx_m = _mk_snap("okx", bid=0.9998, ask=1.0000, funding_rate_pct=-0.6, funding_interval_hours=4, funding_next_time=next_4h, funding_cap_pct=1.0, funding_floor_pct=-1.0, premium_index_pct=-12.0, now=now)
    bn_m = _mk_snap("binance", bid=1.0050, ask=1.0054, funding_rate_pct=-0.3, funding_interval_hours=1, funding_next_time=next_1h, funding_cap_pct=2.0, funding_floor_pct=-2.0, mark_price=1.0, index_price=1.12, now=now)
    opp = build_directional_opportunity(okx_m, bn_m, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05)
    hist = _mk_history(now, count=96, step_minutes=15, center=0.5, amp=0.4)

    # 1) 无反向盘口 VWAP 时必须 degraded 且严禁 REVERSE_BETTER
    ladder_no_rev = _mk_ladder(buy_vwap=1.0001, sell_vwap=1.0049, rev_buy_vwap=None, rev_sell_vwap=None)
    eq_no_rev = analyze_route_equilibrium(
        opp=opp, buy_leg=okx_m, sell_leg=bn_m, raw_history=hist, history_source="exchange_light_kline", ladder=ladder_no_rev, now=now
    )
    assert eq_no_rev.reverse_evaluation["status"] == "degraded"
    assert eq_no_rev.reverse_evaluation["can_recommend"] is False
    assert eq_no_rev.direction_verdict != "REVERSE_BETTER"

    # 2) 硬红灯/退市熔断
    ladder_full = _mk_ladder(buy_vwap=1.0001, sell_vwap=1.0049, rev_buy_vwap=1.0055, rev_sell_vwap=0.9997)
    eq_blocked = analyze_route_equilibrium(
        opp=opp,
        buy_leg=okx_m,
        sell_leg=bn_m,
        raw_history=hist,
        history_source="exchange_light_kline",
        ladder=ladder_full,
        now=now,
        hard_blocked=True,
        non_convergent_reason="标的命中退市公告",
    )
    assert eq_blocked.action_zone == "UNATTRACTIVE"
    assert eq_blocked.direction_verdict == "NEITHER_ATTRACTIVE"
    assert all(not p.allow_one_click for p in eq_blocked.presets)

    # 3) 正向 SF（买现货卖合约）反手绝不输出 REVERSE_BETTER
    spot_m = _mk_snap("binance", market_type=MarketType.SPOT, bid=0.9998, ask=1.0000, funding_rate_pct=None, funding_interval_hours=None, now=now)
    opp_sf = build_directional_opportunity(spot_m, bn_m, mode="SF", buy_fee_pct=0.1, sell_fee_pct=0.05)
    eq_sf = analyze_route_equilibrium(
        opp=opp_sf, buy_leg=spot_m, sell_leg=bn_m, raw_history=hist, history_source="exchange_light_kline", ladder=ladder_full, now=now
    )
    assert eq_sf.reverse_evaluation["status"] == "unsupported_sf"
    assert eq_sf.direction_verdict != "REVERSE_BETTER"


@pytest.mark.asyncio
async def test_p0_1_history_repo_route_sql_filter_avoids_10_route_crowding(tmp_path: Path):
    """验证 P0-1：同币 10 条路线挤占 500 行时，按单路线 SQL 过滤能取回本路线全量记录。"""
    db_path = tmp_path / "hist.db"
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        await initialize_schema(db)
        repo = OpportunityHistoryRepository(db)
        base_now = datetime(2026, 12, 16, 8, 0, 0, tzinfo=UTC)
        rows = []
        # 写入 60 条目标路线（横跨 20h）与 600 条其他 9 条路线噪声（集中在最近 2h）
        for i in range(60):
            ts = base_now - timedelta(minutes=i * 20)
            b = _mk_snap("okx", bid=1.0, ask=1.0001, now=ts)
            s = _mk_snap("bybit", bid=1.01, ask=1.0105, now=ts)
            opp = build_directional_opportunity(b, s, mode="FF")
            rows.append(repo.row_from_opportunity(opp, ts))
        for j in range(600):
            ts = base_now - timedelta(seconds=j * 10)
            other_ex = f"ex{j % 9}"
            b = _mk_snap(other_ex, bid=1.0, ask=1.0001, now=ts)
            s = _mk_snap("binance", bid=1.02, ask=1.0205, now=ts)
            opp = build_directional_opportunity(b, s, mode="FF")
            rows.append(repo.row_from_opportunity(opp, ts))
        await repo.insert_many(rows)

        # 旧式仅按 symbol 取 500 行会被 600 条噪声彻底淹没
        crowded = await repo.list(symbol="BARDUSDT", since=base_now - timedelta(hours=24), limit=500)
        crowded_target = [r for r in crowded if r.buy_exchange == "okx" and r.sell_exchange == "bybit"]
        assert len(crowded_target) < 15

        # 新式按精确路线 SQL WHERE 过滤，60 条目标记录 100% 完整取回
        scoped = await repo.list(
            symbol="BARDUSDT",
            buy_exchange="okx",
            sell_exchange="bybit",
            buy_market_type="future",
            sell_market_type="future",
            since=base_now - timedelta(hours=24),
            limit=500,
        )
        assert len(scoped) == 60


@pytest.mark.asyncio
async def test_p0_6_and_p2_4_dossier_immutable_cache_concurrent_target_rr_and_inflight_coalesce():
    """验证 P0-6 + P2-4：同路线并发不同 target_rr 只采集 1 次、不互相篡改 dict、强刷冷却期也能正确投影。"""
    now = datetime(2026, 12, 16, 8, 15, 0, tzinfo=UTC)
    next_t = now + timedelta(hours=4)
    okx_m = _mk_snap("okx", bid=1.0000, ask=1.0002, funding_rate_pct=0.01, funding_interval_hours=8, funding_next_time=next_t, now=now)
    bn_m = _mk_snap("binance", bid=1.0180, ask=1.0184, funding_rate_pct=0.01, funding_interval_hours=8, funding_next_time=next_t, now=now)
    opp = build_directional_opportunity(okx_m, bn_m, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05)

    depth_calls = 0

    class FakeValidator:
        async def evaluate_notional_ladder(self, *_args, **_kwargs):
            nonlocal depth_calls
            depth_calls += 1
            await asyncio.sleep(0.05)
            return _mk_ladder(buy_vwap=1.0003, sell_vwap=1.0179, rev_buy_vwap=1.0185, rev_sell_vwap=0.9999)

    class FakePairQuery:
        async def query(self, *_args, **_kwargs):
            from app.models.pair_spread import PairSpreadPoint
            pts = [
                PairSpreadPoint(
                    bucket_at=now - timedelta(minutes=i * 15),
                    leg1_close=1.0,
                    leg2_close=1.0 + (0.30 + (i % 7) * 0.25) / 100.0,
                    spread_abs=(0.30 + (i % 7) * 0.25) / 100.0,
                    spread_pct=0.30 + (i % 7) * 0.25,
                )
                for i in range(96)
            ]
            return SimpleNamespace(points=pts)

        async def aclose(self):
            return None

    app_state = SimpleNamespace(
        snapshot_store=SimpleNamespace(get_all_markets=lambda: [okx_m, bn_m], get_opportunities=lambda: [opp]),
        orderbook_validator=FakeValidator(),
        pair_spread_query_service_factory=lambda: FakePairQuery(),
        history_repo=None,
        settings_repo=None,
        announcement_repo=None,
        astro_client=None,
        settings=SimpleNamespace(mobile_max_leverage=5),
    )

    svc = TriageDossierService(baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader())
    spec_a = DossierRouteSpec(
        symbol="BARDUSDT", pair_type="FF", buy_exchange="okx", buy_market_type=MarketType.FUTURE,
        sell_exchange="binance", sell_market_type=MarketType.FUTURE, signal_id="sig-a",
    )
    spec_b = DossierRouteSpec(
        symbol="BARDUSDT", pair_type="FF", buy_exchange="okx", buy_market_type=MarketType.FUTURE,
        sell_exchange="binance", sell_market_type=MarketType.FUTURE, signal_id="sig-b",
    )

    # 并发以不同 target_rr 请求同一路线 → in-flight 合并仅调 1 次 depth
    d1, d2 = await asyncio.gather(
        svc.build_dossier(app_state, spec_a, target_rr=1.5, now=now),
        svc.build_dossier(app_state, spec_b, target_rr=3.0, now=now),
    )
    assert depth_calls == 1
    assert d1 is not d2
    assert d1["signal_id"] == "sig-a"
    assert d2["signal_id"] == "sig-b"
    assert d1["equilibrium_analysis"]["target_rr"] == 1.5
    assert d2["equilibrium_analysis"]["target_rr"] == 3.0
    assert d2["equilibrium_analysis"]["recommended_open_pct"] > d1["equilibrium_analysis"]["recommended_open_pct"]

    # 强刷 + 1s 冷却期内切 target_rr=2.5 仍应走投影层，不返回旧 3.0
    await svc.build_dossier(app_state, spec_a, target_rr=2.0, force_refresh=True, now=now)
    d3 = await svc.build_dossier(app_state, spec_a, target_rr=2.5, force_refresh=True, now=now)
    assert d3["equilibrium_analysis"]["target_rr"] == 2.5
    assert depth_calls == 2


@pytest.mark.asyncio
async def test_orderbook_validator_computes_free_reverse_500_ladder():
    """验证 OrderBookDepthValidator 在同一次双腿抓单上免费算出反向 500U 档真实盘口（零额外请求）。"""
    now = datetime(2026, 12, 16, 8, 20, 0, tzinfo=UTC)
    calls = 0

    class FakeAdapter:
        def __init__(self, name: str, bid_p: float, ask_p: float):
            self.name = name
            self.bid_p = bid_p
            self.ask_p = ask_p

        async def fetch_order_book(self, symbol, market_type, raw_symbol, limit=20):
            nonlocal calls
            calls += 1
            return OrderBookSnapshot(
                exchange=self.name,
                market_type=market_type,
                symbol=symbol,
                raw_symbol=raw_symbol,
                bids=[OrderBookLevel(price=self.bid_p, size=5_000.0)],
                asks=[OrderBookLevel(price=self.ask_p, size=5_000.0)],
                timestamp=now,
            )

    buy_m = _mk_snap("okx", bid=0.999, ask=1.000, now=now)
    sell_m = _mk_snap("binance", bid=1.015, ask=1.016, now=now)
    opp = build_directional_opportunity(buy_m, sell_m, mode="FF")
    validator = OrderBookDepthValidator(
        adapters=[FakeAdapter("okx", 0.999, 1.000), FakeAdapter("binance", 1.015, 1.016)]
    )
    res = await validator.evaluate_notional_ladder(opp, RiskSettings(), notionals=(200.0, 500.0))
    assert calls == 2  # 仅拉取一次买腿+卖腿
    assert res.ok is True
    assert res.reverse_fully_filled is True
    assert res.reverse_buy_vwap == pytest.approx(1.016)
    assert res.reverse_sell_vwap == pytest.approx(0.999)


@pytest.mark.asyncio
async def test_exchange_adapters_parse_funding_cap_floor_and_premium_without_extra_requests():
    """验证六大所适配器零新增请求解析 funding_cap_pct / funding_floor_pct / premium_index_pct。"""
    # Binance
    bn = BinanceAdapter()
    async def _bn_json(url: str):
        if "bookTicker" in url:
            return [{"symbol": "BARDUSDT", "bidPrice": "1.0", "bidQty": "100", "askPrice": "1.01", "askQty": "100", "time": 1700000000000}]
        if "premiumIndex" in url:
            return [{"symbol": "BARDUSDT", "lastFundingRate": "-0.00233", "nextFundingTime": 1700003600000, "markPrice": "1.0", "indexPrice": "1.12", "time": 1700000000000}]
        if "fundingInfo" in url:
            return [{"symbol": "BARDUSDT", "fundingIntervalHours": 1, "adjustedFundingRateCap": "0.02", "adjustedFundingRateFloor": "-0.02"}]
        if "24hr" in url:
            return [{"symbol": "BARDUSDT", "quoteVolume": "1000000"}]
        return {"symbols": [{"symbol": "BARDUSDT", "contractType": "PERPETUAL", "status": "TRADING"}]}
    bn.get_json = _bn_json  # type: ignore[method-assign]
    bn_rows = await bn.fetch_future_tickers()
    assert len(bn_rows) == 1
    assert bn_rows[0].funding_cap_pct == pytest.approx(2.0)
    assert bn_rows[0].funding_floor_pct == pytest.approx(-2.0)

    # Bybit
    bb = BybitAdapter()
    bb_rows = bb._parse(
        [{"symbol": "BARDUSDT", "bid1Price": "1.0", "ask1Price": "1.01", "fundingRate": "-0.01452", "fundingIntervalHour": "1", "fundingCap": "0.02", "markPrice": "1.0", "indexPrice": "1.12"}],
        MarketType.FUTURE,
    )
    assert bb_rows[0].funding_cap_pct == pytest.approx(2.0)
    assert bb_rows[0].funding_floor_pct == pytest.approx(-2.0)

    # OKX（含 formulaType / method / premium / 周期记忆兜底）
    okx = OKXAdapter()
    okx_round = 0
    async def _okx_json(url: str):
        nonlocal okx_round
        if "market/tickers" in url:
            return {"data": [{"instId": "BARD-USDT-SWAP", "bidPx": "1.0", "askPx": "1.01", "volCcyQuote24h": "5000000"}]}
        if "public/funding-rate" in url:
            okx_round += 1
            if okx_round == 1:
                return {"data": [{"instId": "BARD-USDT-SWAP", "fundingRate": "-0.00622", "nextFundingRate": "", "fundingTime": "1700000000000", "nextFundingTime": "1700014400000", "maxFundingRate": "0.01", "minFundingRate": "-0.01", "premium": "-0.143816", "formulaType": "withRate", "method": "current_period"}]}
            # 第 2 轮缺失 nextFundingTime，不应盲退 8h，应沿用记住的 4h！
            return {"data": [{"instId": "BARD-USDT-SWAP", "fundingRate": "-0.00622", "nextFundingRate": "", "fundingTime": "1700000000000", "nextFundingTime": "", "maxFundingRate": "0.01", "minFundingRate": "-0.01", "premium": "-0.143816", "formulaType": "withRate", "method": "current_period"}]}
        return {"data": [{"instId": "BARD-USDT-SWAP", "ctVal": "1", "ctMult": "1"}]}
    okx.get_json = _okx_json  # type: ignore[method-assign]
    okx_r1 = await okx.fetch_future_tickers()
    assert okx_r1[0].funding_interval_hours == 4
    assert okx_r1[0].funding_cap_pct == pytest.approx(1.0)
    assert okx_r1[0].premium_index_pct == pytest.approx(-14.3816)
    assert okx_r1[0].funding_formula_type == "withRate"
    okx_r2 = await okx.fetch_future_tickers()
    assert okx_r2[0].funding_interval_hours == 4

    # Bitget
    bg = BitgetAdapter()
    async def _bg_json(url: str):
        if "mix/market/tickers" in url:
            return {"data": [{"symbol": "BARDUSDT", "bidPr": "1.0", "askPr": "1.01", "markPrice": "1.0", "indexPrice": "1.1", "usdtVolume": "1000000"}]}
        if "current-fund-rate" in url:
            return {"data": [{"symbol": "BARDUSDT", "fundingRate": "-0.00223", "fundingRateInterval": "1", "maxFundingRate": "0.02", "minFundingRate": "-0.02", "nextUpdate": "1700003600000"}]}
        return {"data": [{"symbol": "BARDUSDT", "sizeMultiplier": "1"}]}
    bg.get_json = _bg_json  # type: ignore[method-assign]
    bg_rows = await bg.fetch_future_tickers()
    assert bg_rows[0].funding_cap_pct == pytest.approx(2.0)
    assert bg_rows[0].funding_floor_pct == pytest.approx(-2.0)

    # Gate
    gt = GateAdapter()
    async def _gt_json(url: str):
        if "futures/usdt/tickers" in url:
            return [{"contract": "BARD_USDT", "highest_bid": "1.0", "lowest_ask": "1.01", "funding_rate": "-0.015", "funding_rate_indicative": "-0.001", "funding_interval": 3600, "mark_price": "1.0", "index_price": "1.1", "volume_24h_quote": "1000000"}]
        return [{"name": "BARD_USDT", "funding_interval": 3600, "funding_rate_limit": "0.02", "quanto_multiplier": "1"}]
    gt.get_json = _gt_json  # type: ignore[method-assign]
    gt_rows = await gt.fetch_future_tickers()
    assert gt_rows[0].funding_cap_pct == pytest.approx(2.0)
    assert gt_rows[0].funding_floor_pct == pytest.approx(-2.0)

    # Hyperliquid
    hl = HyperliquidAdapter()
    hl_rows = hl._parse_perp_rows(
        [{"name": "BARD"}],
        [{"midPx": "1.0", "markPx": "1.0", "oraclePx": "1.04", "funding": "-0.0045", "premium": "-0.04", "dayNtlVlm": "5000000"}],
    )
    assert hl_rows[0].funding_cap_pct == pytest.approx(4.0)
    assert hl_rows[0].premium_index_pct == pytest.approx(-4.0)


def test_normalize_target_rr_whitelist():
    assert normalize_target_rr(None) == 2.0
    assert normalize_target_rr(1.2) == 1.5
    assert normalize_target_rr(2.1) == 2.0
    assert normalize_target_rr(2.6) == 2.5
    assert normalize_target_rr(4.5) == 3.0


def test_fr_cross_multiplier_notional_weight_and_direction_mutual_exclusion():
    """验证 FR 跨倍率合约归一权重不爆炸，以及常态高价差脉冲下正向与反手期望互斥。"""
    now = datetime(2026, 12, 16, 8, 10, 0, tzinfo=UTC)
    next_8h = now + timedelta(hours=4)
    # 1000PEPE 经 symbol_aliases 归一化后 bid/ask 为单币同尺度价，symbol_alias_price_multiplier=0.001
    buy_m = _mk_snap(
        "okx",
        symbol="PEPEUSDT",
        raw_symbol="1000PEPE-USDT-SWAP",
        bid=0.009995,
        ask=0.010000,
        price_mult=0.001,
        funding_rate_pct=0.01,
        funding_interval_hours=8,
        funding_next_time=next_8h,
        now=now,
    )
    sell_m = _mk_snap(
        "binance",
        symbol="PEPEUSDT",
        raw_symbol="PEPEUSDT",
        bid=0.01025,
        ask=0.01026,
        price_mult=1.0,
        funding_rate_pct=0.01,
        funding_interval_hours=8,
        funding_next_time=next_8h,
        now=now,
    )
    opp = build_directional_opportunity(buy_m, sell_m, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05)
    ladder = _mk_ladder(buy_vwap=0.010001, sell_vwap=0.010249, rev_buy_vwap=0.010261, rev_sell_vwap=0.009994)
    # 模拟常态窄幅波动 + 偶发 2.8% 历史脉冲（当前 2.47% 位于脉冲高位且未创历史新极值）
    hist = _mk_history(now, count=96, step_minutes=15, center=0.1, amp=0.45, book_width=0.10)
    hist[15] = RawSpreadSample(ts_ms=hist[15].ts_ms, open_spread_pct=2.80, close_spread_pct=2.90)
    hist[55] = RawSpreadSample(ts_ms=hist[55].ts_ms, open_spread_pct=2.75, close_spread_pct=2.85)

    eq = analyze_route_equilibrium(
        opp=opp,
        buy_leg=buy_m,
        sell_leg=sell_m,
        raw_history=hist,
        history_source="exchange_light_kline",
        ladder=ladder,
        now=now,
        target_rr=2.0,
    )
    # 跨倍率归一后名义权重应接近 1.0，绝不是 1000x
    assert 0.95 <= eq.buy_leg_funding.notional_weight <= 1.05
    assert 0.95 <= eq.sell_leg_funding.notional_weight <= 1.05
    # 常态正向价差回归占优（ENTER_NOW），反手为负期望（严格互斥）
    assert eq.current_reward_pct > 0
    assert eq.reverse_evaluation["reward_pct"] < 0
    assert eq.action_zone == "ENTER_NOW"
    assert eq.direction_verdict == "CURRENT_BETTER"


def test_negative_open_preset_blocks_one_click_on_spread_reversion_and_requires_ack_on_funding_carry():
    """L3 红队回归：负开仓价差强制 disable_close=True；非 FUNDING_CARRY 路线禁一键带入，FUNDING_CARRY 必须要求手平勾选。"""
    from app.services.triage_equilibrium import _build_safe_preset

    reversion_preset = _build_safe_preset(
        key="BALANCED",
        label="平衡推荐 (2.0x)",
        target_rr=2.0,
        open_pct=-0.45,
        close_pct=-0.80,
        breakeven_open_pct=-0.95,
        cross_settlement_breakeven_pct=-0.70,
        reward_pct=0.50,
        risk_pct=0.25,
        allow_one_click=True,
        strategy_type="SPREAD_REVERSION",
    )
    assert reversion_preset.disable_close is True
    assert reversion_preset.strategy_intent == "REVERSE_FUNDING_CAPTURE"
    assert reversion_preset.allow_one_click is False
    assert reversion_preset.requires_manual_close_ack is True
    assert "disable_close=True" in reversion_preset.disabled_reason

    carry_preset = _build_safe_preset(
        key="BALANCED",
        label="平衡推荐 (2.0x)",
        target_rr=2.0,
        open_pct=-0.45,
        close_pct=-0.80,
        breakeven_open_pct=-0.95,
        cross_settlement_breakeven_pct=-0.70,
        reward_pct=0.50,
        risk_pct=0.25,
        allow_one_click=True,
        strategy_type="FUNDING_CARRY",
    )
    assert carry_preset.disable_close is True
    assert carry_preset.strategy_intent == "REVERSE_FUNDING_CAPTURE"
    assert carry_preset.allow_one_click is True
    assert carry_preset.requires_manual_close_ack is True
    assert "disable_close=True" in carry_preset.note


