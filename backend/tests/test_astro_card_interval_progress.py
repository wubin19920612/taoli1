"""Astro 卡片与详情抽屉透出资费周期切换进度专项测试。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import MappingProxyType, SimpleNamespace

import pytest

from app.models.market import MarketSnapshot, MarketType
from app.models.settings import FeeSettings
from app.models.web_astro_cards import WebAstroCard, WebAstroIntervalTransition
from app.runtime.cache_census import SERVICE_PATHS
from app.services.astro_card_projection import project_web_astro_card
from app.services.funding_interval_transition import (
    MAX_PINNED_KEYS,
    PINNED_KEY_TTL_SECONDS,
    FundingHistoryPoint,
    FundingIntervalTransitionTracker,
)
from app.services.web_astro_cards import WebAstroCardService


def _mk_future(
    *,
    exchange: str,
    symbol: str = "BTWUSDT",
    raw_symbol: str | None = None,
    bid: float = 1.000,
    ask: float = 1.002,
    funding_rate_pct: float = -0.01,
    funding_interval_hours: int = 1,
    funding_cap_pct: float = 2.0,
    funding_floor_pct: float = -2.0,
    volume_24h_usdt: float = 1_000_000.0,
    now: datetime | None = None,
    funding_next_time: datetime | None = None,
    market_type: MarketType = MarketType.FUTURE,
) -> MarketSnapshot:
    ts = now or datetime(2026, 12, 22, 14, 55, 0, tzinfo=UTC)
    next_t = funding_next_time or (
        ts.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    )
    return MarketSnapshot(
        exchange=exchange,
        symbol=symbol,
        base=symbol.removesuffix("USDT"),
        raw_symbol=raw_symbol or symbol,
        market_type=market_type,
        bid=bid,
        ask=ask,
        mark_price=0.5 * (bid + ask),
        index_price=0.5 * (bid + ask),
        premium_index_pct=-0.01 if abs(funding_rate_pct) <= 0.025 else -0.4,
        funding_rate_pct=funding_rate_pct,
        funding_interval_hours=funding_interval_hours if market_type == MarketType.FUTURE else None,
        funding_next_time=next_t if market_type == MarketType.FUTURE else None,
        funding_cap_pct=funding_cap_pct if market_type == MarketType.FUTURE else None,
        funding_floor_pct=funding_floor_pct if market_type == MarketType.FUTURE else None,
        volume_24h_usdt=volume_24h_usdt,
        timestamp=ts,
    )


def _mk_pair(
    *,
    name: str = "BTW",
    pair_type: str = "FF",
    buy_ex: str = "gc-gate",
    sell_ex: str = "gc-bybit",
    status: bool = True,
) -> dict:
    return {
        "id": f"card-{name}-{buy_ex}-{sell_ex}",
        "name": name,
        "type": pair_type,
        "buyEx": buy_ex,
        "sellEx": sell_ex,
        "status": status,
        "disableOpen": False,
        "disableClose": False,
        "openPosition": "1.2",
        "closePosition": "0.4",
        "maxTradeUSDT": "100",
        "minNotional": "20",
        "maxNotional": "30",
        "leverage": "3",
        "aExPosition": "0",
        "bExPosition": "0",
    }


def _hourly_history(end_hour_utc: datetime, rates: list[float]) -> list[FundingHistoryPoint]:
    n = len(rates)
    pts: list[FundingHistoryPoint] = []
    for idx, rate in enumerate(rates):
        dt = end_hour_utc - timedelta(hours=(n - 1 - idx))
        pts.append(FundingHistoryPoint(ts_ms=int(dt.timestamp() * 1000), rate_pct=rate))
    return pts


def _lookup_for(*markets: MarketSnapshot):
    def _lookup(leg):
        out = []
        leg_sym = (leg.symbol or "").upper()
        for m in markets:
            if m.exchange == leg.exchange and m.market_type == leg.market_type:
                if m.symbol.upper() in {leg_sym, f"{leg_sym}USDT"} or m.base.upper() == leg_sym:
                    out.append(m)
        return out

    return _lookup


def test_bybit_0_of_16_blocked_and_14_of_16_imminent_with_8h_rationality_guard() -> None:
    now = datetime(2026, 12, 22, 14, 55, 0, tzinfo=UTC)  # 22:55 CST
    last_hour = datetime(2026, 12, 22, 14, 0, 0, tzinfo=UTC)
    gate_4h = _mk_future(
        exchange="gate",
        symbol="BTWUSDT",
        raw_symbol="BTW_USDT",
        bid=1.000,
        ask=1.001,
        funding_rate_pct=-0.70,
        funding_interval_hours=4,
        funding_next_time=datetime(2026, 12, 22, 16, 0, 0, tzinfo=UTC),
        now=now,
    )
    bybit_1h_blocked = _mk_future(
        exchange="bybit",
        symbol="BTWUSDT",
        raw_symbol="BTWUSDT",
        bid=1.015,
        ask=1.016,
        funding_rate_pct=-0.041,
        funding_interval_hours=1,
        now=now,
    )
    tracker = FundingIntervalTransitionTracker(enabled=True)
    tracker.seed_history(
        "bybit",
        "BTWUSDT",
        _hourly_history(last_hour, [-0.27, -0.20]),
        default_interval_hours=4,
        default_interval_assumed=False,
        now=now,
    )
    sym_idx = MappingProxyType({"BTWUSDT": (gate_4h, bybit_1h_blocked)})

    card_blocked = project_web_astro_card(
        _mk_pair(),
        _lookup_for(gate_4h, bybit_1h_blocked),
        now=now,
        fee_settings=FeeSettings(),
        interval_transition_tracker=tracker,
        symbol_index=sym_idx,
    )
    # 买腿 Gate 4h 稳态省略为 None；卖腿 Bybit 1h 暴露 0/16 阻断态
    assert card_blocked.interval_transition_a is None
    assert card_blocked.interval_transition_b is not None
    assert card_blocked.interval_transition_b.phase == "REVERTING"
    assert card_blocked.interval_transition_b.settled_streak == 0
    assert card_blocked.interval_transition_b.required_streak == 16
    assert card_blocked.interval_transition_b.current_bar_qualifies is False
    assert "0/16h" in card_blocked.interval_transition_b.badge_text
    assert card_blocked.rationality is not None
    assert card_blocked.rationality.includes_interval_switch is False

    # 场景 2：当期费率合格但仅 2/16h（距切回 14h > 8h），P0-2 严守 8h 窗口绝不提前篡改稳态
    bybit_1h_ok = _mk_future(
        exchange="bybit",
        symbol="BTWUSDT",
        raw_symbol="BTWUSDT",
        bid=1.015,
        ask=1.016,
        funding_rate_pct=-0.010,
        funding_interval_hours=1,
        now=now,
    )
    tracker.seed_history(
        "bybit",
        "BTWUSDT",
        _hourly_history(last_hour, [-0.10, -0.01, -0.01]),
        default_interval_hours=4,
        default_interval_assumed=False,
        now=now,
    )
    card_early = project_web_astro_card(
        _mk_pair(),
        _lookup_for(gate_4h, bybit_1h_ok),
        now=now,
        fee_settings=FeeSettings(),
        interval_transition_tracker=tracker,
        symbol_index=MappingProxyType({"BTWUSDT": (gate_4h, bybit_1h_ok)}),
    )
    assert card_early.interval_transition_b is not None
    assert card_early.interval_transition_b.settled_streak == 2
    assert card_early.rationality is not None
    assert card_early.rationality.includes_interval_switch is False

    # 场景 3：14/16h 临近切回（距切回 ~2h <= 8h），rationality 必须联动 includes_interval_switch=True
    tracker.seed_history(
        "bybit",
        "BTWUSDT",
        _hourly_history(last_hour, [-0.01] * 14),
        default_interval_hours=4,
        default_interval_assumed=False,
        now=now,
    )
    card_imminent = project_web_astro_card(
        _mk_pair(),
        _lookup_for(gate_4h, bybit_1h_ok),
        now=now,
        fee_settings=FeeSettings(),
        interval_transition_tracker=tracker,
        symbol_index=MappingProxyType({"BTWUSDT": (gate_4h, bybit_1h_ok)}),
    )
    assert card_imminent.interval_transition_b is not None
    assert card_imminent.interval_transition_b.settled_streak == 14
    assert card_imminent.interval_transition_b.urgency == "imminent"
    assert card_imminent.interval_transition_b.badge_tone == "orange"
    assert card_imminent.interval_transition_b.earliest_switch_cst is not None
    assert card_imminent.rationality is not None
    assert card_imminent.rationality.includes_interval_switch is True
    assert "bybit 1h→4h" in card_imminent.rationality.interval_switch_note


def test_aster_stuck_1h_lag_bn_and_stale_peer_filtering_and_spot_leg() -> None:
    now = datetime(2026, 12, 22, 14, 55, 0, tzinfo=UTC)
    last_hour = datetime(2026, 12, 22, 14, 0, 0, tzinfo=UTC)
    aster_1h = _mk_future(
        exchange="aster",
        symbol="XYZUSDT",
        raw_symbol="XYZUSDT",
        bid=1.000,
        ask=1.001,
        funding_rate_pct=-0.02,
        funding_interval_hours=1,
        now=now,
    )
    bn_4h_fresh = _mk_future(
        exchange="binance",
        symbol="XYZUSDT",
        raw_symbol="XYZUSDT",
        bid=1.010,
        ask=1.011,
        funding_rate_pct=0.005,
        funding_interval_hours=4,
        now=now,
    )
    bn_4h_stale = _mk_future(
        exchange="binance",
        symbol="XYZUSDT",
        raw_symbol="XYZUSDT",
        bid=1.010,
        ask=1.011,
        funding_rate_pct=0.005,
        funding_interval_hours=4,
        now=now - timedelta(minutes=10),
    )
    bn_spot = _mk_future(
        exchange="binance",
        symbol="XYZUSDT",
        raw_symbol="XYZUSDT",
        bid=1.000,
        ask=1.001,
        market_type=MarketType.SPOT,
        now=now,
    )
    tracker = FundingIntervalTransitionTracker(enabled=True)
    tracker.seed_history(
        "binance",
        "XYZUSDT",
        _hourly_history(last_hour, [-0.5, -0.01, -0.01]),
        default_interval_hours=4,
        bn_was_1h_recently=True,
        now=now,
    )

    # P0-1：验证 7 态含 STUCK_1H_LAG_BN（不抛 ValidationError，且现货买腿恒为 None）
    card_sf = project_web_astro_card(
        _mk_pair(name="XYZ", pair_type="SF", buy_ex="binance", sell_ex="aster"),
        _lookup_for(bn_spot, aster_1h),
        now=now,
        stale_after=120.0,
        interval_transition_tracker=tracker,
        symbol_index=MappingProxyType({"XYZUSDT": (bn_spot, aster_1h, bn_4h_fresh)}),
    )
    assert card_sf.interval_transition_a is None
    assert card_sf.interval_transition_b is not None
    assert card_sf.interval_transition_b.phase == "STUCK_1H_LAG_BN"
    assert card_sf.interval_transition_b.badge_tone == "purple"

    # P1-1：若 BN 对端已过期（>120s），须被过滤，Aster 无有效 BN 对端时退回 STABLE（DTO 省略为 None），绝不误判 STUCK_1H_LAG_BN
    card_stale_peer = project_web_astro_card(
        _mk_pair(name="XYZ", pair_type="SF", buy_ex="binance", sell_ex="aster"),
        _lookup_for(bn_spot, aster_1h),
        now=now,
        stale_after=120.0,
        interval_transition_tracker=tracker,
        symbol_index=MappingProxyType({"XYZUSDT": (bn_spot, aster_1h, bn_4h_stale)}),
    )
    assert card_stale_peer.interval_transition_b is None


def test_pin_priority_keys_ttl_cap_and_bitget_bn_anchor_promotion() -> None:
    now = datetime(2026, 12, 22, 14, 55, 0, tzinfo=UTC)
    tracker = FundingIntervalTransitionTracker(enabled=True, max_fast_pool=10)
    assert "interval_transition_tracker._pinned_keys" in SERVICE_PATHS

    # 造 15 个高成交额普通 1h 市场，再造 1 个极低成交额冷门 Bitget 1h + Binance 1h（已在候选池但 vol 极低）
    markets: list[MarketSnapshot] = []
    for i in range(15):
        markets.append(
            _mk_future(
                exchange="bybit",
                symbol=f"TOP{i}USDT",
                raw_symbol=f"TOP{i}USDT",
                volume_24h_usdt=50_000_000.0 - i * 1_000_000.0,
                funding_interval_hours=1,
                now=now,
            )
        )
    cold_bg = _mk_future(
        exchange="bitget",
        symbol="COLDUSDT",
        raw_symbol="COLDUSDT",
        volume_24h_usdt=100.0,
        funding_interval_hours=1,
        now=now,
    )
    cold_bn = _mk_future(
        exchange="binance",
        symbol="COLDUSDT",
        raw_symbol="COLDUSDT",
        volume_24h_usdt=50.0,
        funding_interval_hours=1,
        now=now,
    )
    markets.extend([cold_bg, cold_bn])

    # 未置顶前：冷门 Bitget 和冷门 BN 均被截断在 10 席外
    pool_before = {(ex, raw) for ex, raw, _ in tracker.select_fast_pool(markets, now=now, now_mono=1000.0)}
    assert ("bitget", "COLDUSDT") not in pool_before
    assert ("binance", "COLDUSDT") not in pool_before

    # P0-3：仅置顶 Bitget 1h 腿，其对应的低成交额 BN 1h 锚定腿也必须继承 prio=1 一起进入 A 池
    tracker.pin_priority_keys([("bitget", "COLDUSDT")], now_mono=1000.0)
    pool_pinned = {(ex, raw) for ex, raw, _ in tracker.select_fast_pool(markets, now=now, now_mono=1010.0)}
    assert ("bitget", "COLDUSDT") in pool_pinned
    assert ("binance", "COLDUSDT") in pool_pinned

    # TTL 过期后自动退回普通排序
    pool_expired = {
        (ex, raw)
        for ex, raw, _ in tracker.select_fast_pool(
            markets, now=now, now_mono=1000.0 + PINNED_KEY_TTL_SECONDS + 10.0
        )
    }
    assert ("bitget", "COLDUSDT") not in pool_expired

    # 32 席有界上限 + 最高优先级项留存
    keys = [("bybit", f"PIN{i}USDT") for i in range(MAX_PINNED_KEYS + 10)]
    tracker.pin_priority_keys(keys, now_mono=5000.0)
    assert len(tracker._pinned_keys) == MAX_PINNED_KEYS
    assert ("bybit", "PIN0USDT") in tracker._pinned_keys
    assert ("bybit", f"PIN{MAX_PINNED_KEYS + 9}USDT") not in tracker._pinned_keys


def test_okx_4h_history_fallback_and_negative_cache_and_gc_pin_normalization() -> None:
    now = datetime(2026, 12, 22, 14, 55, 0, tzinfo=UTC)
    last_hour = datetime(2026, 12, 22, 14, 0, 0, tzinfo=UTC)
    tracker = FundingIntervalTransitionTracker(enabled=True)

    # P1-2 #3：probe 缓存过期后，只要 _history_cache 仍记录 default_interval_hours=8，仍留在 A 池
    tracker.seed_history(
        "okx",
        "OLD8H-USDT-SWAP",
        _hourly_history(last_hour, [-0.01] * 4),
        default_interval_hours=8,
        default_interval_assumed=False,
        now=now,
    )
    okx_4h = _mk_future(
        exchange="okx",
        symbol="OLD8HUSDT",
        raw_symbol="OLD8H-USDT-SWAP",
        funding_interval_hours=4,
        now=now,
    )
    pool = {(ex, raw) for ex, raw, _ in tracker.select_fast_pool([okx_4h], now=now, now_mono=100.0)}
    assert ("okx", "OLD8H-USDT-SWAP") in pool

    # P1-2 #1/#2：has_fresh_okx_4h_probe 区分 None 负缓存，避免 20s 循环饿死与挤占 32 席
    tracker._put_okx_4h_probe("STEADY4H-USDT-SWAP", 4)
    tracker._put_okx_4h_probe("ERR-USDT-SWAP", None, ttl_seconds=600.0)
    assert tracker.has_fresh_okx_4h_probe("STEADY4H-USDT-SWAP") is True
    assert tracker.has_fresh_okx_4h_probe("ERR-USDT-SWAP") is True
    assert tracker.has_fresh_okx_4h_probe("UNPROBED-USDT-SWAP") is False

    # P0-3 #1：_pin_interval_transition_targets 正确剥离 gc-、归一化 bitgetr、跳过现货腿与已确认稳态 okx 4h
    fake_state = SimpleNamespace(interval_transition_tracker=tracker)
    svc = WebAstroCardService.__new__(WebAstroCardService)
    svc.state = fake_state

    cards = [
        WebAstroCard(
            id="c-1",
            name="BTW-BTW",
            type="FF",
            buy_ex="gc-gate",
            sell_ex="gc-bybit",
            raw_symbol_a="BTW_USDT",
            raw_symbol_b="BTWUSDT",
            funding_interval_h_a=4,
            funding_interval_h_b=1,
            status=True,
        ),
        WebAstroCard(
            id="c-2",
            name="FOO-FOO",
            type="SF",
            buy_ex="binance",
            sell_ex="bitgetr",
            raw_symbol_a="FOOUSDT",
            raw_symbol_b="FOOUSDT",
            funding_interval_h_a=1,
            funding_interval_h_b=1,
            status=False,
        ),
        WebAstroCard(
            id="c-3",
            name="OKX4-OKX4",
            type="FF",
            buy_ex="gc-okx",
            sell_ex="gc-okx",
            raw_symbol_a="STEADY4H-USDT-SWAP",
            raw_symbol_b="UNPROBED-USDT-SWAP",
            funding_interval_h_a=4,
            funding_interval_h_b=4,
            status=False,
        ),
    ]
    svc._pin_interval_transition_targets(cards)
    pinned = set(tracker._pinned_keys.keys())
    assert ("bybit", "BTWUSDT") in pinned
    assert ("bitget", "FOOUSDT") in pinned
    assert ("binance", "FOOUSDT") not in pinned  # SF 买腿是现货必须跳过
    assert ("okx", "STEADY4H-USDT-SWAP") not in pinned  # 已确认稳态 4h 跳过防挤占
    assert ("okx", "UNPROBED-USDT-SWAP") in pinned  # 未探测 okx 4h 进入低优先位等待探测


@pytest.mark.asyncio
async def test_probe_pinned_okx_4h_negative_cache_prevents_retry_storm() -> None:
    now = datetime(2026, 12, 22, 14, 55, 0, tzinfo=UTC)
    tracker = FundingIntervalTransitionTracker(enabled=True)
    calls: list[str] = []

    async def _boom(exchange, raw_symbol, *, now, okx_4h_probe=False):  # noqa: ARG001
        calls.append(raw_symbol)
        raise RuntimeError("boom")

    tracker._fetch_single_page_history = _boom  # type: ignore[method-assign]
    tracker.pin_priority_keys([("okx", "FAIL-USDT-SWAP"), ("okx", "NEXT-USDT-SWAP")])
    m1 = _mk_future(exchange="okx", symbol="FAILUSDT", raw_symbol="FAIL-USDT-SWAP", funding_interval_hours=4, now=now)
    m2 = _mk_future(exchange="okx", symbol="NEXTUSDT", raw_symbol="NEXT-USDT-SWAP", funding_interval_hours=4, now=now)

    # 第 1 拍探测最多 1 个（FAIL），异常后写入 10m 负缓存；第 2 拍绝不重复撞 FAIL，顺利推进到 NEXT
    n1 = await tracker.probe_pinned_okx_4h([m1, m2], now=now, max_probes=1)
    assert n1 == 1
    assert calls == ["FAIL-USDT-SWAP"]
    assert tracker.has_fresh_okx_4h_probe("FAIL-USDT-SWAP") is True

    n2 = await tracker.probe_pinned_okx_4h([m1, m2], now=now, max_probes=1)
    assert n2 == 1
    assert calls == ["FAIL-USDT-SWAP", "NEXT-USDT-SWAP"]

    n3 = await tracker.probe_pinned_okx_4h([m1, m2], now=now, max_probes=2)
    assert n3 == 0
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_redteam_fail_open_projection_okx_8h_short_circuit_and_disabled_guards() -> None:
    now = datetime(2026, 12, 22, 14, 55, 0, tzinfo=UTC)
    last_hour = datetime(2026, 12, 22, 14, 0, 0, tzinfo=UTC)
    gate_4h = _mk_future(exchange="gate", symbol="BTWUSDT", raw_symbol="BTW_USDT", funding_interval_hours=4, now=now)
    bybit_1h = _mk_future(exchange="bybit", symbol="BTWUSDT", raw_symbol="BTWUSDT", funding_interval_hours=1, now=now)

    # P1-1：tracker 抛错、未知 phase/tone 或浮点 window_required_hours 绝不抛穿 project_web_astro_card
    class _BrokenTracker:
        enabled = True

        def get_leg_state(self, *args, **kwargs):  # noqa: ANN002, ANN003
            raise RuntimeError("tracker crash")

    card_broken = project_web_astro_card(
        _mk_pair(),
        _lookup_for(gate_4h, bybit_1h),
        now=now,
        interval_transition_tracker=_BrokenTracker(),
    )
    assert card_broken.interval_transition_a is None
    assert card_broken.interval_transition_b is None
    assert card_broken.rationality is not None

    class _WeirdTracker:
        enabled = True

        def get_leg_state(self, leg, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
            if leg.exchange == "gate":
                return SimpleNamespace(
                    phase="FUTURE_UNKNOWN_PHASE",
                    to_dict=lambda: {"phase": "FUTURE_UNKNOWN_PHASE", "badge_text": "新态"},
                )
            return SimpleNamespace(
                phase="REVERTING",
                to_dict=lambda: {
                    "phase": "REVERTING",
                    "badge_text": "待回4h · 6/12h",
                    "badge_tone": "magenta_unknown",
                    "window_qualified_hours": 6.5,
                    "window_required_hours": 12.0,
                    "history_ready": True,
                },
            )

    card_weird = project_web_astro_card(
        _mk_pair(),
        _lookup_for(gate_4h, bybit_1h),
        now=now,
        interval_transition_tracker=_WeirdTracker(),
    )
    assert card_weird.interval_transition_a is None  # 未知 phase fail-open 省略
    assert card_weird.interval_transition_b is not None
    assert card_weird.interval_transition_b.badge_tone == "default"  # 未知 tone 归一 default
    assert card_weird.interval_transition_b.window_required_hours == 12.0

    # P1-2：已确认 8h 历史的 OKX 合约，在 probe 缓存为空/过期时直接短路返回 8，不重探也不被洗白
    tracker = FundingIntervalTransitionTracker(enabled=True)
    probe_calls: list[str] = []

    async def _empty_fetch(exchange, raw_symbol, *, now, okx_4h_probe=False):  # noqa: ARG001
        probe_calls.append(raw_symbol)
        return []

    tracker._fetch_single_page_history = _empty_fetch  # type: ignore[method-assign]
    tracker.seed_history(
        "okx",
        "CONF8H-USDT-SWAP",
        _hourly_history(last_hour, [-0.01] * 4),
        default_interval_hours=8,
        default_interval_assumed=False,
        now=now,
    )
    assert tracker.get_cached_okx_4h_default("CONF8H-USDT-SWAP") == 8
    assert tracker.has_fresh_okx_4h_probe("CONF8H-USDT-SWAP") is True
    assert await tracker.ensure_okx_4h_default_probed("CONF8H-USDT-SWAP", now=now) == 8
    assert probe_calls == []

    # 空返回 not pts 写入 10m 短负缓存而非 6h 长锁
    assert await tracker.ensure_okx_4h_default_probed("EMPTY-USDT-SWAP", now=now) is None
    assert probe_calls == ["EMPTY-USDT-SWAP"]
    ts_mono, val = tracker._okx_4h_probe_cache["EMPTY-USDT-SWAP"]
    assert val is None
    assert tracker.has_fresh_okx_4h_probe("EMPTY-USDT-SWAP", now_mono=ts_mono + 6 * 3600.0 + 1.0) is False

    # P2：enabled=False 时 pin_priority_keys 与 ensure_okx_4h_default_probed 均立即早退
    disabled = FundingIntervalTransitionTracker(enabled=False)
    disabled._fetch_single_page_history = _empty_fetch  # type: ignore[method-assign]
    disabled.pin_priority_keys([("bybit", "BTWUSDT")])
    assert len(disabled._pinned_keys) == 0
    assert await disabled.ensure_okx_4h_default_probed("NEW-USDT-SWAP", now=now) is None
    assert probe_calls == ["EMPTY-USDT-SWAP"]

