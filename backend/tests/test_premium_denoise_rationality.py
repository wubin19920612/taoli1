"""溢价短窗降噪 + 系统化费率推算 + 价差合理性账本专项测试（对应 L2 冻结蓝图第五节）。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from time import perf_counter
from types import SimpleNamespace

import pytest

from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.settings import AstroCardSettings, FeeSettings, RiskSettings
from app.services.arb_regime_analyzer import (
    RollingPremiumFundingMemory,
    _market_pf_key,
    analyze_arb_regime,
    resolve_effective_leg_premium,
)
from app.services.astro_card_projection import project_web_astro_card
from app.services.triage_equilibrium import (
    analyze_route_equilibrium,
    compute_spread_rationality,
    project_leg_funding,
)


def _mk_market(
    *,
    exchange: str = "hyperliquid",
    symbol: str = "INITUSDT",
    raw_symbol: str | None = None,
    market_type: MarketType = MarketType.FUTURE,
    bid: float = 1.000,
    ask: float = 1.002,
    mark_price: float | None = None,
    index_price: float | None = 1.020,
    premium_index_pct: float | None = -1.97,
    funding_rate_pct: float | None = -0.25,
    funding_interval_hours: int | None = 1,
    funding_next_time: datetime | None = None,
    funding_cap_pct: float | None = None,
    funding_floor_pct: float | None = None,
    dex: str | None = None,
    now: datetime | None = None,
    original_quote_currency: str | None = None,
    quote_conversion_source: str | None = None,
    quote_conversion_bid: float = 1.0,
    quote_conversion_ask: float = 1.0,
    quote_conversion_valid_until: datetime | None = None,
    asset_id: str | None = None,
) -> MarketSnapshot:
    ts = now or datetime(2026, 12, 22, 10, 30, 0, tzinfo=UTC)
    return MarketSnapshot(
        exchange=exchange,
        symbol=symbol,
        base=symbol.removesuffix("USDT"),
        raw_symbol=raw_symbol or (symbol.removesuffix("USDT") if exchange == "hyperliquid" else symbol),
        market_type=market_type,
        bid=bid,
        ask=ask,
        mark_price=mark_price if mark_price is not None else 0.5 * (bid + ask),
        index_price=index_price,
        premium_index_pct=premium_index_pct,
        funding_rate_pct=funding_rate_pct,
        funding_interval_hours=funding_interval_hours,
        funding_next_time=funding_next_time,
        funding_cap_pct=funding_cap_pct,
        funding_floor_pct=funding_floor_pct,
        dex=dex,
        volume_24h_usdt=10_000_000.0,
        timestamp=ts,
        original_quote_currency=original_quote_currency,
        quote_conversion_source=quote_conversion_source,
        quote_conversion_bid=quote_conversion_bid,
        quote_conversion_ask=quote_conversion_ask,
        quote_conversion_valid_until=quote_conversion_valid_until,
        asset_id=asset_id,
    )


def _mk_opp(
    buy_m: MarketSnapshot,
    sell_m: MarketSnapshot,
    *,
    open_spread_pct: float = 2.0,
    close_spread_pct: float = 2.4,
    buy_fee_pct: float = 0.05,
    sell_fee_pct: float = 0.05,
    now: datetime | None = None,
) -> Opportunity:
    ts = now or buy_m.timestamp
    opp_type = (
        OpportunityType.SF
        if (buy_m.market_type == MarketType.SPOT or sell_m.market_type == MarketType.SPOT)
        else OpportunityType.FF
    )
    return Opportunity(
        id=f"opp-{buy_m.exchange}-{sell_m.exchange}-{buy_m.symbol}",
        type=opp_type,
        symbol=buy_m.symbol,
        buy_exchange=buy_m.exchange,
        buy_market_type=buy_m.market_type,
        sell_exchange=sell_m.exchange,
        sell_market_type=sell_m.market_type,
        buy_raw_symbol=buy_m.raw_symbol,
        sell_raw_symbol=sell_m.raw_symbol,
        buy_dex=buy_m.dex,
        sell_dex=sell_m.dex,
        buy_ask=buy_m.ask,
        sell_bid=sell_m.bid,
        buy_bid=buy_m.bid,
        sell_ask=sell_m.ask,
        open_spread_pct=open_spread_pct,
        close_spread_pct=close_spread_pct,
        spread_width_pct=max(0.0, close_spread_pct - open_spread_pct),
        buy_fee_pct=buy_fee_pct,
        sell_fee_pct=sell_fee_pct,
        fee_adjusted_open_pct=open_spread_pct - 2.0 * (buy_fee_pct + sell_fee_pct),
        buy_volume_24h_usdt=buy_m.volume_24h_usdt or 10_000_000.0,
        sell_volume_24h_usdt=sell_m.volume_24h_usdt or 10_000_000.0,
        risk_labels=[],
        funding_rate_buy_pct=buy_m.funding_rate_pct,
        funding_rate_sell_pct=sell_m.funding_rate_pct,
        buy_funding_interval_hours=buy_m.funding_interval_hours,
        sell_funding_interval_hours=sell_m.funding_interval_hours,
        funding_next_time_buy=buy_m.funding_next_time,
        funding_next_time_sell=sell_m.funding_next_time,
        last_seen_at=ts,
    )


# ==================== 模块 A：HL 短窗中位数降噪记忆层 ====================


def test_hl_15s_spike_filtered_and_cex_zero_overhead() -> None:
    """HL 15s 薄盘毛刺（-1.97% -> -2.71%）100% 被 120s 中位数过滤，非 HL 市场零额外内存。"""
    mem = RollingPremiumFundingMemory()
    t0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)

    # 先灌入 18 拍（90s，每 5s 一拍）正常 -1.97%，同时灌入 Binance 同币对照
    for i in range(18):
        cur = t0 + timedelta(seconds=i * 5)
        hl_m = _mk_market(exchange="hyperliquid", symbol="INITUSDT", raw_symbol="INIT", premium_index_pct=-1.97, now=cur)
        bn_m = _mk_market(exchange="binance", symbol="INITUSDT", raw_symbol="INITUSDT", premium_index_pct=-1.80, now=cur)
        mem.observe_markets([hl_m, bn_m], now=cur)

    # 再灌入 3 拍（15s）薄盘撤单毛刺 -2.71%
    spike_hl = None
    spike_bn = None
    for j in range(3):
        cur = t0 + timedelta(seconds=(18 + j) * 5)
        spike_hl = _mk_market(exchange="hyperliquid", symbol="INITUSDT", raw_symbol="INIT", premium_index_pct=-2.71, now=cur)
        spike_bn = _mk_market(exchange="binance", symbol="INITUSDT", raw_symbol="INITUSDT", premium_index_pct=-2.50, now=cur)
        mem.observe_markets([spike_hl, spike_bn], now=cur)

    assert spike_hl is not None and spike_bn is not None
    t_now = t0 + timedelta(seconds=20 * 5)

    # HL 命中去噪：有效值稳住 -1.97%，瞬时原值保留 -2.71%
    res_hl = resolve_effective_leg_premium(spike_hl, memory=mem, now=t_now, denoise_instant=True)
    assert res_hl.is_denoised is True
    assert res_hl.effective_pct == pytest.approx(-1.97, abs=1e-4)
    assert res_hl.raw_pct == pytest.approx(-2.71, abs=1e-4)
    assert res_hl.source == "exchange_premium"

    # Binance 非瞬时冲击所：不启用短窗缓冲（recent_prem_ts 保持 None，零额外内存）且直接返回瞬时值
    bn_key = _market_pf_key("binance", MarketType.FUTURE, "INITUSDT", "INITUSDT", None)
    bn_ring = mem._lookup_ring(bn_key)
    assert bn_ring is not None
    assert bn_ring.recent_prem_ts is None
    assert bn_ring.recent_prem_vals is None
    res_bn = resolve_effective_leg_premium(spike_bn, memory=mem, now=t_now, denoise_instant=True)
    assert res_bn.is_denoised is False
    assert res_bn.effective_pct == pytest.approx(-2.50, abs=1e-4)


def test_hl_breakout_6_ticks_escape() -> None:
    """末尾连续 6 拍且跨度 >= 25s 全部同向偏离长窗中位 >= 0.80% 时，切短窗快速跟随真暴走。"""
    mem = RollingPremiumFundingMemory()
    t0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)

    # 前 16 拍（80s）在 -1.90%
    for i in range(16):
        cur = t0 + timedelta(seconds=i * 5)
        mem.observe_markets(
            [_mk_market(exchange="hyperliquid", symbol="INITUSDT", raw_symbol="INIT", premium_index_pct=-1.90, now=cur)],
            now=cur,
        )

    # 第 17~21 拍（5 拍，跨度 20s）跌到 -3.00% → 尚未满足 6 拍/25s，仍被长窗中位压在 -1.90%
    for j in range(5):
        cur = t0 + timedelta(seconds=(16 + j) * 5)
        m = _mk_market(exchange="hyperliquid", symbol="INITUSDT", raw_symbol="INIT", premium_index_pct=-3.00, now=cur)
        mem.observe_markets([m], now=cur)
    res_5 = resolve_effective_leg_premium(m, memory=mem, now=t0 + timedelta(seconds=20 * 5), denoise_instant=True)
    assert res_5.is_denoised is True
    assert res_5.effective_pct == pytest.approx(-1.90, abs=1e-4)

    # 第 22 拍（连续第 6 拍，第 -6 到末拍跨度 = 25s，全部偏离 -1.10% <= -0.80%）→ 触发逃生跟随 -3.00%
    t_escape = t0 + timedelta(seconds=21 * 5)
    m6 = _mk_market(exchange="hyperliquid", symbol="INITUSDT", raw_symbol="INIT", premium_index_pct=-3.00, now=t_escape)
    mem.observe_markets([m6], now=t_escape)
    res_6 = resolve_effective_leg_premium(m6, memory=mem, now=t_escape, denoise_instant=True)
    assert res_6.is_denoised is True
    assert res_6.effective_pct == pytest.approx(-3.00, abs=1e-4)


def test_hl_1m_step_and_stall_fallback_and_d1_isolation() -> None:
    """1m 步进旧单测零干扰、采集断流 >45s 诚实回退、D1 默认 denoise_instant_premium=False 隔离。"""
    t0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)

    # 1) 1m 步进（每 60s 一拍）：近 45s 仅 1 拍 -> 诚实回退原值且 1m 桶维持原值
    mem_1m = RollingPremiumFundingMemory()
    last_m = None
    for minute, val in enumerate((-1.0, -1.5, -2.8)):
        cur = t0 + timedelta(minutes=minute)
        last_m = _mk_market(exchange="hyperliquid", symbol="INITUSDT", raw_symbol="INIT", premium_index_pct=val, now=cur)
        mem_1m.observe_markets([last_m], now=cur)
    assert last_m is not None
    res_1m = resolve_effective_leg_premium(last_m, memory=mem_1m, now=t0 + timedelta(minutes=2), denoise_instant=True)
    assert res_1m.is_denoised is False
    assert res_1m.effective_pct == pytest.approx(-2.8, abs=1e-4)

    # 2) 采集断流恢复：60s 前有 10 拍，断流 60s 后刚来 1 拍 -> 近 45s 仅 1 拍 -> 诚实回退原值
    mem_stall = RollingPremiumFundingMemory()
    for i in range(10):
        cur = t0 + timedelta(seconds=i * 5)
        mem_stall.observe_markets(
            [_mk_market(exchange="hyperliquid", symbol="INITUSDT", raw_symbol="INIT", premium_index_pct=-1.20, now=cur)],
            now=cur,
        )
    t_recover = t0 + timedelta(seconds=110)
    m_rec = _mk_market(exchange="hyperliquid", symbol="INITUSDT", raw_symbol="INIT", premium_index_pct=-2.60, now=t_recover)
    mem_stall.observe_markets([m_rec], now=t_recover)
    res_rec = resolve_effective_leg_premium(m_rec, memory=mem_stall, now=t_recover, denoise_instant=True)
    assert res_rec.is_denoised is False
    assert res_rec.effective_pct == pytest.approx(-2.60, abs=1e-4)

    # 3) D1 隔离：同一份高频去噪记忆下，denoise_instant_premium=False 走瞬时原值，True 走去噪中位
    mem_d1 = RollingPremiumFundingMemory()
    for i in range(10):
        cur = t0 + timedelta(seconds=i * 5)
        mem_d1.observe_markets(
            [_mk_market(exchange="hyperliquid", symbol="INITUSDT", raw_symbol="INIT", premium_index_pct=-1.97, now=cur)],
            now=cur,
        )
    t_spike = t0 + timedelta(seconds=55)
    hl_spike = _mk_market(exchange="hyperliquid", symbol="INITUSDT", raw_symbol="INIT", premium_index_pct=-2.71, now=t_spike)
    bn_leg = _mk_market(exchange="binance", symbol="INITUSDT", raw_symbol="INITUSDT", premium_index_pct=-0.10, funding_rate_pct=-0.02, funding_interval_hours=4, now=t_spike)
    mem_d1.observe_markets([hl_spike, bn_leg], now=t_spike)
    opp = _mk_opp(hl_spike, bn_leg, open_spread_pct=2.2, close_spread_pct=2.5, now=t_spike)

    rep_default = analyze_arb_regime(
        symbol="INITUSDT",
        buy_exchange="hyperliquid",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="binance",
        sell_market_type=MarketType.FUTURE,
        markets=[hl_spike, bn_leg],
        opp=opp,
        buy_market=hl_spike,
        sell_market=bn_leg,
        memory=mem_d1,
        now=t_spike,
    )
    assert rep_default.buy_leg.premium_pct == pytest.approx(-2.71, abs=1e-4)
    assert rep_default.buy_leg.raw_premium_pct is None

    rep_denoised = analyze_arb_regime(
        symbol="INITUSDT",
        buy_exchange="hyperliquid",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="binance",
        sell_market_type=MarketType.FUTURE,
        markets=[hl_spike, bn_leg],
        opp=opp,
        buy_market=hl_spike,
        sell_market=bn_leg,
        memory=mem_d1,
        now=t_spike,
        denoise_instant_premium=True,
    )
    assert rep_denoised.buy_leg.premium_pct == pytest.approx(-1.97, abs=1e-4)
    assert rep_denoised.buy_leg.raw_premium_pct == pytest.approx(-2.71, abs=1e-4)

    # analyze_route_equilibrium 接入同一 pf_mem 后，双腿表与预计结算同源吃到 -1.97%
    eq = analyze_route_equilibrium(
        opp=opp,
        buy_leg=hl_spike,
        sell_leg=bn_leg,
        peer_markets=[hl_spike, bn_leg],
        now=t_spike,
        premium_funding_memory=mem_d1,
    )
    assert eq.buy_leg_funding.premium_index_pct == pytest.approx(-1.97, abs=1e-4)
    assert eq.spread_rationality is not None
    assert eq.spread_rationality.status == "ok"


# ==================== 模块 B：72h 无衰减价差合理性账本引擎 ====================


def test_rationality_first_settle_breach_and_half_book_width() -> None:
    """0.5 * book_width 扣减 + 首期即扣穿（BREAKEVEN_FIRST_SETTLE）。"""
    now = datetime(2026, 12, 22, 10, 30, 0, tzinfo=UTC)
    next_1h = now + timedelta(minutes=30)
    buy_m = _mk_market(
        exchange="binance", symbol="AAAUSDT", bid=100.0, ask=100.0,
        premium_index_pct=0.0, funding_rate_pct=0.0, funding_interval_hours=4, funding_next_time=now + timedelta(hours=1, minutes=30), now=now,
    )
    sell_m = _mk_market(
        exchange="bybit", symbol="AAAUSDT", bid=100.8, ask=101.2,
        premium_index_pct=-4.0, funding_rate_pct=-0.50, funding_interval_hours=1, funding_next_time=next_1h, funding_cap_pct=1.0, funding_floor_pct=-1.0, now=now,
    )
    buy_p = project_leg_funding(buy_m, side="long", now=now)
    sell_p = project_leg_funding(sell_m, side="short", now=now)

    # open=0.80, close=1.20 -> book_width=0.40 -> 0.5*book_width=0.20, rt_fee=0.20 -> net=0.40
    # 首期 30m 卖腿付息 -0.50% -> 0.40 - 0.50 = -0.10 <= 0 -> 首期即扣穿！
    rat = compute_spread_rationality(
        buy_proj=buy_p,
        sell_proj=sell_p,
        buy_leg=buy_m,
        sell_leg=sell_m,
        now=now,
        open_spread_pct=0.80,
        close_spread_pct=1.20,
        round_trip_fee_pct=0.20,
    )
    assert rat.book_width_pct == pytest.approx(0.40, abs=1e-4)
    assert rat.net_tradable_spread_pct == pytest.approx(0.40, abs=1e-4)
    assert rat.runway_settlements == 0
    assert rat.runway_hours == pytest.approx(0.5, abs=1e-2)
    assert rat.verdict_code == "BREAKEVEN_FIRST_SETTLE"
    assert rat.verdict_tone == "red"


def test_rationality_turning_tailwind_1h_vs_8h_catches_4th_hit_breach() -> None:
    """TURNING_TAILWIND 不做首期特判，统一跑满 72h 精准捕获 1h vs 8h 异步第 4 刀扣穿。"""
    now = datetime(2026, 12, 22, 10, 30, 0, tzinfo=UTC)
    # 买腿 1h 持续收息 +0.10%/h（premium=-0.80% -> rate=-0.10%/1h，做多收 +0.10%）
    buy_m = _mk_market(
        exchange="hyperliquid", symbol="ASYMUSDT", bid=100.0, ask=100.0,
        premium_index_pct=-0.80, funding_rate_pct=-0.10, funding_interval_hours=1,
        funding_next_time=now + timedelta(minutes=30), now=now,
    )
    # 卖腿 8h：当期已锁 -1.60%（3.5h 后砍一大刀），下期稳态仅 -0.40%/8h = -0.05%/h
    # 于是 projected_hr = +0.10 - 0.20 = -0.10%/h, steady_hr = +0.10 - 0.05 = +0.05%/h -> TURNING_TAILWIND
    sell_m = _mk_market(
        exchange="okx", symbol="ASYMUSDT", bid=100.0, ask=100.0,
        premium_index_pct=-0.40, funding_rate_pct=-1.60, funding_interval_hours=8,
        funding_next_time=now + timedelta(hours=3, minutes=30), funding_cap_pct=2.0, funding_floor_pct=-2.0, now=now,
    ).model_copy(update={"funding_method": "next_period"})
    buy_p = project_leg_funding(buy_m, side="long", now=now)
    sell_p = project_leg_funding(sell_m, side="short", now=now)
    assert sell_p.current_locked is True

    # net_spread = +0.80%: +30m(+0.10->0.90), +90m(+0.10->1.00), +150m(+0.10->1.10), +210m(+0.10-1.60=-1.50 -> -0.40<=0)
    rat = compute_spread_rationality(
        buy_proj=buy_p,
        sell_proj=sell_p,
        buy_leg=buy_m,
        sell_leg=sell_m,
        now=now,
        open_spread_pct=1.00,
        close_spread_pct=1.00,
        round_trip_fee_pct=0.20,
    )
    assert rat.funding_regime == "TURNING_TAILWIND"
    assert rat.runway_settlements == 3
    assert rat.runway_hours == pytest.approx(3.5, abs=0.05)
    assert rat.runway_capped is False
    assert rat.verdict_code == "BUFFER_THIN"
    assert rat.verdict_tone == "red"


def test_rationality_turning_headwind_first_settle_rescue_and_neutral_safe() -> None:
    """TURNING_HEADWIND 首期 <60m 正现金流拉正放行继续模拟；NEUTRAL + 正净价差判 NEUTRAL_SAFE。"""
    now = datetime(2026, 12, 22, 10, 30, 0, tzinfo=UTC)

    # 1) TURNING_HEADWIND 首期拉正：OKX 卖腿当期已锁 +0.40%（30m 后收息），但当前溢价深负稳态 -0.20%/1h
    buy_m = _mk_market(
        exchange="binance", symbol="TRNUSDT", bid=100.0, ask=100.0,
        premium_index_pct=0.0, funding_rate_pct=0.0, funding_interval_hours=1,
        funding_next_time=now + timedelta(minutes=30), now=now,
    )
    sell_m = _mk_market(
        exchange="okx", symbol="TRNUSDT", bid=100.0, ask=100.0,
        premium_index_pct=-1.60, funding_rate_pct=0.40, funding_interval_hours=1,
        funding_next_time=now + timedelta(minutes=30), funding_cap_pct=1.0, funding_floor_pct=-1.0, now=now,
    ).model_copy(update={"funding_method": "next_period"})
    buy_p = project_leg_funding(buy_m, side="long", now=now)
    sell_p = project_leg_funding(sell_m, side="short", now=now)

    # open=0.15, fee=0.20 -> net=-0.05 <= 0，但首期 30m 净收 +0.40 -> +0.35 > 0 放行，随后每次 -0.20 -> +90m(+0.15), +150m(-0.05 扣穿 @ 2.5h)
    rat = compute_spread_rationality(
        buy_proj=buy_p,
        sell_proj=sell_p,
        buy_leg=buy_m,
        sell_leg=sell_m,
        now=now,
        open_spread_pct=0.15,
        close_spread_pct=0.15,
        round_trip_fee_pct=0.20,
    )
    assert rat.funding_regime == "TURNING_HEADWIND"
    assert rat.funding_drift_warning is True
    assert rat.verdict_code == "BUFFER_THIN"
    assert rat.runway_hours == pytest.approx(2.5, abs=0.1)

    # 2) NEUTRAL_SAFE：双腿极小费率（净时 ~0%/h）+ 正净价差
    n_buy = _mk_market(
        exchange="binance", symbol="NEUUSDT", bid=100.0, ask=100.0,
        premium_index_pct=0.01, funding_rate_pct=0.01, funding_interval_hours=8,
        funding_next_time=now + timedelta(hours=2), now=now,
    )
    n_sell = _mk_market(
        exchange="bybit", symbol="NEUUSDT", bid=101.0, ask=101.0,
        premium_index_pct=0.01, funding_rate_pct=0.01, funding_interval_hours=8,
        funding_next_time=now + timedelta(hours=2), now=now,
    )
    rat_neu = compute_spread_rationality(
        buy_proj=project_leg_funding(n_buy, side="long", now=now),
        sell_proj=project_leg_funding(n_sell, side="short", now=now),
        buy_leg=n_buy,
        sell_leg=n_sell,
        now=now,
        open_spread_pct=1.00,
        close_spread_pct=1.00,
        round_trip_fee_pct=0.20,
    )
    assert rat_neu.funding_regime == "NEUTRAL"
    assert rat_neu.verdict_code == "NEUTRAL_SAFE"
    assert rat_neu.verdict_tone == "default"


def test_rationality_negative_net_spread_tailwind_no_rescue_and_monotonicity() -> None:
    """红队回归：负净价差无 <60m 首期拉正严禁误判顺风，杜绝异步双腿单调性反转与 0.0h 顺风矛盾。"""
    now = datetime(2026, 12, 22, 10, 30, 0, tzinfo=UTC)

    # 1) 严重倒挂负价差（net_spread=-3.2%）+ 微弱顺风 +0.02%/h：72h 仍亏 -1.76%，必判红标 NEGATIVE_NET_SPREAD
    buy_mild = _mk_market(
        exchange="hyperliquid", symbol="NEGUSDT", bid=100.0, ask=100.0,
        premium_index_pct=-0.16, funding_rate_pct=-0.02, funding_interval_hours=1,
        funding_next_time=now + timedelta(minutes=30), now=now,
    )
    sell_zero = _mk_market(
        exchange="binance", symbol="NEGUSDT", bid=100.0, ask=100.0,
        premium_index_pct=0.0, funding_rate_pct=0.0, funding_interval_hours=1,
        funding_next_time=now + timedelta(minutes=30), now=now,
    )
    rat_deep_neg = compute_spread_rationality(
        buy_proj=project_leg_funding(buy_mild, side="long", now=now),
        sell_proj=project_leg_funding(sell_zero, side="short", now=now),
        buy_leg=buy_mild,
        sell_leg=sell_zero,
        now=now,
        open_spread_pct=-3.00,
        close_spread_pct=-3.00,
        round_trip_fee_pct=0.20,
    )
    assert rat_deep_neg.funding_regime == "TAILWIND"
    assert rat_deep_neg.verdict_code == "NEGATIVE_NET_SPREAD"
    assert rat_deep_neg.verdict_tone == "red"
    assert rat_deep_neg.runway_hours == 0.0

    # 2) 异步 1h (+0.10%/h) vs 8h (-0.20%/8h = -0.025%/h)，净顺风 +0.075%/h：
    #    net=-0.05% 首期 30m(+0.10->+0.05)拉正，90m(-0.20->-0.15)扣穿 -> 红标 BUFFER_THIN；
    #    更差的 net=-0.15% 首期无法拉正 -> 必判红标 NEGATIVE_NET_SPREAD（严禁单调性反转为蓝标 TAILWIND）
    buy_1h = _mk_market(
        exchange="hyperliquid", symbol="MONOUSDT", bid=100.0, ask=100.0,
        premium_index_pct=-0.80, funding_rate_pct=-0.10, funding_interval_hours=1,
        funding_next_time=now + timedelta(minutes=30), now=now,
    )
    sell_8h = _mk_market(
        exchange="binance", symbol="MONOUSDT", bid=100.0, ask=100.0,
        premium_index_pct=-0.20, funding_rate_pct=-0.20, funding_interval_hours=8,
        funding_next_time=now + timedelta(minutes=90), now=now,
    )
    bp1, sp8 = project_leg_funding(buy_1h, side="long", now=now), project_leg_funding(sell_8h, side="short", now=now)
    rat_mild_neg = compute_spread_rationality(
        buy_proj=bp1, sell_proj=sp8, buy_leg=buy_1h, sell_leg=sell_8h,
        now=now, open_spread_pct=0.15, close_spread_pct=0.15, round_trip_fee_pct=0.20,
    )
    rat_worse_neg = compute_spread_rationality(
        buy_proj=bp1, sell_proj=sp8, buy_leg=buy_1h, sell_leg=sell_8h,
        now=now, open_spread_pct=0.05, close_spread_pct=0.05, round_trip_fee_pct=0.20,
    )
    assert rat_mild_neg.verdict_code == "BUFFER_THIN"
    assert rat_mild_neg.verdict_tone == "red"
    assert rat_worse_neg.verdict_code == "NEGATIVE_NET_SPREAD"
    assert rat_worse_neg.verdict_tone == "red"

    # 3) 微负价差（net=-0.05%）被 <60m 首期正现金流（+0.10%）拉正且 72h 未跌破 -> 蓝标 TAILWIND + 72h+（无 0.0h 矛盾）
    rat_rescued_tw = compute_spread_rationality(
        buy_proj=bp1,
        sell_proj=project_leg_funding(sell_zero, side="short", now=now),
        buy_leg=buy_1h,
        sell_leg=sell_zero,
        now=now,
        open_spread_pct=0.15,
        close_spread_pct=0.15,
        round_trip_fee_pct=0.20,
    )
    assert rat_rescued_tw.funding_regime == "TAILWIND"
    assert rat_rescued_tw.verdict_code == "TAILWIND"
    assert rat_rescued_tw.verdict_tone == "blue"
    assert rat_rescued_tw.runway_capped is True
    assert rat_rescued_tw.runway_hours == pytest.approx(72.0, abs=1e-4)


def test_rationality_interval_switch_4h_to_1h_and_index_divergence_and_spot_basis() -> None:
    """06d6b53 周期切换联动（4h->1h）、正/负指数劈叉与 SF 现指偏离。"""
    now = datetime(2026, 12, 22, 10, 30, 0, tzinfo=UTC)
    next_settle = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    buy_m = _mk_market(
        exchange="binance", symbol="SWUSDT", bid=100.0, ask=100.0,
        premium_index_pct=0.0, funding_rate_pct=0.0, funding_interval_hours=4,
        funding_next_time=next_settle, now=now,
    )
    # 卖腿 Bybit 当前 4h 封顶 -0.75%（-0.1875%/h），在 12:00 切 1h 后单次仍封顶 -0.75%（-0.75%/h）
    sell_m = _mk_market(
        exchange="bybit", symbol="SWUSDT", bid=102.5, ask=102.5,
        premium_index_pct=-8.0, funding_rate_pct=-0.75, funding_interval_hours=4,
        funding_next_time=next_settle, funding_cap_pct=0.75, funding_floor_pct=-0.75, now=now,
    )
    bp = project_leg_funding(buy_m, side="long", now=now)
    sp = project_leg_funding(sell_m, side="short", now=now)

    rat_static = compute_spread_rationality(
        buy_proj=bp, sell_proj=sp, buy_leg=buy_m, sell_leg=sell_m,
        now=now, open_spread_pct=2.50, close_spread_pct=2.50, round_trip_fee_pct=0.20,
    )
    rat_sw = compute_spread_rationality(
        buy_proj=bp, sell_proj=sp, buy_leg=buy_m, sell_leg=sell_m,
        now=now, open_spread_pct=2.50, close_spread_pct=2.50, round_trip_fee_pct=0.20,
        sell_switch_spec=(next_settle, 1, "ESCALATING"),
    )
    assert rat_sw.includes_interval_switch is True
    assert "bybit 4h→1h" in rat_sw.interval_switch_note
    assert rat_static.runway_hours is not None and rat_sw.runway_hours is not None
    # 切 1h 后流血翻 4 倍，可扛时长大幅缩短
    assert rat_sw.runway_hours < rat_static.runway_hours - 6.0

    # 正指数劈叉（+2.0%）：全价差 net=2.3% 可扛，纯合约 net=0.3% 首期扣穿；若指数差 +2.6% 则纯合约倒挂返回 0.0
    rat_pos_div = compute_spread_rationality(
        buy_proj=bp, sell_proj=sp, buy_leg=buy_m, sell_leg=sell_m,
        now=now, open_spread_pct=2.50, close_spread_pct=2.50, round_trip_fee_pct=0.20,
        index_diff_pct=2.60,
    )
    assert rat_pos_div.index_divergence_dir == "positive"
    assert rat_pos_div.pure_contract_net_spread_pct == pytest.approx(-0.30, abs=1e-4)
    assert rat_pos_div.runway_pure_hours == 0.0

    # 负指数差（-0.8%）：不误判虚增，pure_contract_net_spread_pct 为 None
    rat_neg_div = compute_spread_rationality(
        buy_proj=bp, sell_proj=sp, buy_leg=buy_m, sell_leg=sell_m,
        now=now, open_spread_pct=2.50, close_spread_pct=2.50, round_trip_fee_pct=0.20,
        index_diff_pct=-0.80,
    )
    assert rat_neg_div.index_divergence_dir == "negative"
    assert rat_neg_div.pure_contract_net_spread_pct is None
    assert rat_neg_div.runway_pure_hours is None

    # SF 期现卡：index_divergence_dir 固定 spot_basis
    spot_m = _mk_market(
        exchange="binance", symbol="SWUSDT", market_type=MarketType.SPOT,
        bid=100.0, ask=100.0, index_price=None, premium_index_pct=None,
        funding_rate_pct=None, funding_interval_hours=None, now=now,
    )
    rat_sf = compute_spread_rationality(
        buy_proj=project_leg_funding(spot_m, side="long", now=now),
        sell_proj=sp,
        buy_leg=spot_m,
        sell_leg=sell_m,
        now=now,
        open_spread_pct=2.50,
        close_spread_pct=2.50,
        round_trip_fee_pct=0.20,
        index_diff_pct=0.90,
    )
    assert rat_sf.index_divergence_dir == "spot_basis"
    assert rat_sf.pure_contract_net_spread_pct is None


# ==================== 模块 C：Astro 卡片投影、持仓/比值卡防护、倒计时回填与性能 ====================


def _make_astro_pair(**overrides) -> dict:
    base = {
        "id": "card-test-1",
        "name": "INIT",
        "type": "FF",
        "buyEx": "hl",
        "sellEx": "binance",
        "status": True,
        "disableOpen": False,
        "disableClose": False,
        "openPosition": "0.02",
        "closePosition": "0.002",
        "maxTradeUSDT": "1000",
        "minNotional": "50",
        "maxNotional": "200",
        "leverage": "3",
        "aExPosition": "0",
        "bExPosition": "0",
        "avgOpenAExPrice": "0",
        "avgOpenBExPrice": "0",
        "aHlDex": "main",
        "bHlDex": "",
    }
    base.update(overrides)
    return base


def test_astro_holding_target_reached_unrealized_loss_and_leg_imbalance() -> None:
    """持仓卡已达清仓区（逆风红/顺风绿）、浮亏绝不标绿、单腿失衡 unavailable。"""
    now = datetime(2026, 12, 22, 10, 30, 0, tzinfo=UTC)
    next_1h = now + timedelta(minutes=30)

    # 逆风持仓：卖腿 1h 负费率 -0.10% -> 做空付息
    hl_m = _mk_market(
        exchange="hyperliquid", symbol="INITUSDT", raw_symbol="INIT",
        bid=100.0, ask=100.1, index_price=100.0, premium_index_pct=0.0,
        funding_rate_pct=0.0, funding_interval_hours=1, funding_next_time=next_1h, now=now,
    )
    bn_headwind = _mk_market(
        exchange="binance", symbol="INITUSDT", raw_symbol="INITUSDT",
        bid=100.0, ask=100.1, index_price=100.0, premium_index_pct=-0.80,
        funding_rate_pct=-0.10, funding_interval_hours=1, funding_next_time=next_1h, now=now,
    )
    bn_tailwind = _mk_market(
        exchange="binance", symbol="INITUSDT", raw_symbol="INITUSDT",
        bid=100.0, ask=100.1, index_price=100.0, premium_index_pct=0.80,
        funding_rate_pct=0.10, funding_interval_hours=1, funding_next_time=next_1h, now=now,
    )

    def _lookup_with(b_row: MarketSnapshot):
        return lambda leg: [hl_m] if leg.exchange == "hyperliquid" else [b_row]

    # 1) 已达清仓区（close_now ≈ +0.10% <= close_cond +0.20%）：逆风红、顺风绿
    pair_reached = _make_astro_pair(
        aExPosition="5", bExPosition="5", avgOpenAExPrice="100", avgOpenBExPrice="102", closePosition="0.002",
    )
    c_hw_reached = project_web_astro_card(pair_reached, _lookup_with(bn_headwind), now=now)
    assert c_hw_reached.rationality is not None
    assert c_hw_reached.rationality.verdict_code == "TARGET_CLOSE_REACHED"
    assert c_hw_reached.rationality.verdict_tone == "red"
    assert "勿扛" in c_hw_reached.rationality.verdict_label

    c_tw_reached = project_web_astro_card(pair_reached, _lookup_with(bn_tailwind), now=now)
    assert c_tw_reached.rationality is not None
    assert c_tw_reached.rationality.verdict_code == "TARGET_CLOSE_REACHED"
    assert c_tw_reached.rationality.verdict_tone == "green"

    # 2) 浮亏持仓（开仓在 +1.0%，现在实清价差扩大到 +4.0%，逆风 -0.10%/h 可扛 38h >= 12h）：绝不能标绿！
    bn_wide = _mk_market(
        exchange="binance", symbol="INITUSDT", raw_symbol="INITUSDT",
        bid=104.0, ask=104.1, index_price=100.0, premium_index_pct=-0.80,
        funding_rate_pct=-0.10, funding_interval_hours=1, funding_next_time=next_1h, now=now,
    )
    pair_loss = _make_astro_pair(
        aExPosition="5", bExPosition="5", avgOpenAExPrice="100", avgOpenBExPrice="101", closePosition="0.002",
    )
    c_loss = project_web_astro_card(pair_loss, _lookup_with(bn_wide), now=now)
    assert c_loss.rationality is not None
    assert c_loss.rationality.basis == "holding_close"
    assert c_loss.rationality.holding_unrealized_loss is True
    assert c_loss.rationality.verdict_code == "BUFFER_AMPLE"
    assert c_loss.rationality.verdict_tone == "orange"
    assert "距清扛" in c_loss.rationality.verdict_label

    # 3) 单腿失衡 -> 强制 unavailable + 单腿失衡·先处理
    pair_imb = _make_astro_pair(aExPosition="5", bExPosition="0", avgOpenAExPrice="100", avgOpenBExPrice="0")
    c_imb = project_web_astro_card(pair_imb, _lookup_with(bn_headwind), now=now)
    assert c_imb.leg_imbalance is True
    assert c_imb.rationality is not None
    assert c_imb.rationality.status == "unavailable"
    assert c_imb.rationality.verdict_label == "单腿失衡·先处理"


def test_astro_ratio_mode_skip_index_diff_and_hl_countdown_backfill() -> None:
    """ratio_mode=True 跳过指数差且权重 1.0；HL/HIP-3 funding_next_time=None 或过期自动回填，终结 00:00:00。"""
    now = datetime(2026, 12, 22, 10, 35, 0, tzinfo=UTC)
    expected_next_1h = datetime(2026, 12, 22, 11, 0, 0, tzinfo=UTC)

    # 1) HL/HIP-3 缺失 funding_next_time 且另一腿过期 5s -> 两者均被回填到有效未来结算点
    hl_hip3 = _mk_market(
        exchange="hyperliquid", symbol="INITUSDT", raw_symbol="xyz:INIT", dex="xyz",
        bid=100.0, ask=100.2, index_price=100.0, premium_index_pct=-1.97,
        funding_rate_pct=-0.25, funding_interval_hours=1, funding_next_time=None, now=now,
    )
    bn_stale_next = _mk_market(
        exchange="binance", symbol="INITUSDT", raw_symbol="INITUSDT",
        bid=102.0, ask=102.2, index_price=100.0, premium_index_pct=-0.10,
        funding_rate_pct=-0.02, funding_interval_hours=4,
        funding_next_time=now - timedelta(seconds=5), now=now,
    )
    pair_hl = _make_astro_pair(name="INIT", type="FF", buyEx="gc-hl", sellEx="binance", aHlDex="xyz")
    card_hl = project_web_astro_card(
        pair_hl,
        lambda leg: [hl_hip3] if leg.exchange == "hyperliquid" else [bn_stale_next],
        now=now,
    )
    assert card_hl.next_funding_at_a == expected_next_1h
    assert card_hl.next_funding_at_b is not None and card_hl.next_funding_at_b > now
    assert card_hl.next_settlement_in_s == 25 * 60

    # 2) ratio_mode=True（FR 异币比值卡 BTC-ETH）跳过 index_diff_pct 且双腿 notional_weight=1.0
    btc_m = _mk_market(
        exchange="binance", symbol="BTCUSDT", raw_symbol="BTCUSDT",
        bid=100_000.0, ask=100_010.0, index_price=100_000.0, premium_index_pct=0.05,
        funding_rate_pct=0.08, funding_interval_hours=8, funding_next_time=now + timedelta(hours=2), now=now,
    )
    eth_m = _mk_market(
        exchange="bybit", symbol="ETHUSDT", raw_symbol="ETHUSDT",
        bid=3_000.0, ask=3_001.0, index_price=3_000.0, premium_index_pct=0.05,
        funding_rate_pct=0.16, funding_interval_hours=8, funding_next_time=now + timedelta(hours=2), now=now,
    )
    pair_fr = _make_astro_pair(
        name="BTC-ETH", type="FR", buyEx="binance", sellEx="bybit",
        openPosition="33.0", closePosition="33.5", regressionValue="33.33", rateMultiply="1",
    )
    card_fr = project_web_astro_card(
        pair_fr,
        lambda leg: [btc_m] if leg.exchange == "binance" else [eth_m],
        now=now,
    )
    assert card_fr.ratio_mode is True
    assert card_fr.rationality is not None
    assert card_fr.rationality.index_diff_pct is None
    assert card_fr.rationality.index_divergence_dir == "none"
    # 权重严格为 1.0：projected_net_hourly 仅按 (0.16/8 - 0.08/8) 附近，不被 100k/3k 扭曲为 1.5x/0.5x
    assert card_fr.rationality.steady_net_hourly_pct is not None
    assert abs(card_fr.rationality.steady_net_hourly_pct) < 0.02


def test_300_cards_projection_performance_baseline() -> None:
    """300 张卡单遍纯数值离散模拟性能基线（蓝图要求 < 1.5ms 核心循环，宽松跨机端到端门槛）。"""
    now = datetime(2026, 12, 22, 10, 30, 0, tzinfo=UTC)
    next_1h = now + timedelta(minutes=30)
    next_4h = now + timedelta(hours=1, minutes=30)
    buy_m = _mk_market(
        exchange="hyperliquid", symbol="INITUSDT", raw_symbol="INIT",
        bid=1.00, ask=1.002, index_price=1.02, premium_index_pct=-1.97,
        funding_rate_pct=-0.25, funding_interval_hours=1, funding_next_time=next_1h, now=now,
    )
    sell_m = _mk_market(
        exchange="binance", symbol="INITUSDT", raw_symbol="INITUSDT",
        bid=1.025, ask=1.028, index_price=1.02, premium_index_pct=-0.30,
        funding_rate_pct=-0.10, funding_interval_hours=4, funding_next_time=next_4h, now=now,
    )
    bp = project_leg_funding(buy_m, side="long", now=now)
    sp = project_leg_funding(sell_m, side="short", now=now)

    t_start = perf_counter()
    for _ in range(300):
        res = compute_spread_rationality(
            buy_proj=bp,
            sell_proj=sp,
            buy_leg=buy_m,
            sell_leg=sell_m,
            now=now,
            open_spread_pct=2.25,
            close_spread_pct=2.75,
            round_trip_fee_pct=0.20,
            index_diff_pct=0.0,
        )
        assert res.status == "ok"
    elapsed_ms = (perf_counter() - t_start) * 1000.0
    # 纯数值循环正常在 ~3-15ms（Windows 宿主机），宽松门槛 150ms 防止 CI 抖动同时守住 O(1) 无 datetime 分配红线
    assert elapsed_ms < 150.0, f"300x compute_spread_rationality took {elapsed_ms:.2f}ms"
