from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.db.database import connect_database
from app.db.schema import initialize_schema
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.settings import RiskSettings
from app.services.event_intel_context import EventIntelContextReader
from app.services.orderbook_validator import NotionalLadderResult, NotionalTierEvaluation
from app.services.semi_signal_engine import (
    RollingSpreadBaseline,
    SemiSignalEngine,
    SemiSignalRepository,
    SemiSignalThresholds,
    baseline_route_key,
    render_semi_signal_pingdeck_payload,
)


class _StubDepthValidator:
    def __init__(self, *, exec_open: float = 1.35, cost: float = 0.12, max_cap: float = 2500.0) -> None:
        self.exec_open = exec_open
        self.cost = cost
        self.max_cap = max_cap

    async def evaluate_notional_ladder(
        self,
        opp: Opportunity,
        risk_settings: RiskSettings,
        *,
        notionals=(100.0, 500.0, 1000.0, 2000.0),
        leg_timeout_seconds: float = 2.0,
        funding_edge_override_pct: float | None = None,
    ) -> NotionalLadderResult:
        funding_edge = (
            float(funding_edge_override_pct)
            if funding_edge_override_pct is not None
            else (
                (opp.funding_rate_sell_pct or 0.0) - (opp.funding_rate_buy_pct or 0.0)
                if (opp.funding_rate_buy_pct is not None and opp.funding_rate_sell_pct is not None)
                else 0.0
            )
        )
        spread_net = self.exec_open - self.cost
        tiers = tuple(
            NotionalTierEvaluation(
                notional_usdt=float(n),
                buy_filled_usdt=float(n),
                sell_filled_usdt=float(n),
                fully_filled=True,
                buy_vwap=opp.buy_ask,
                sell_vwap=opp.sell_bid,
                executable_open_pct=self.exec_open,
                slippage_loss_pct=0.02,
                cost_pct=self.cost,
                funding_edge_pct=funding_edge,
                net_edge_pct=spread_net + funding_edge,
                spread_net_edge_pct=spread_net,
            )
            for n in notionals
        )
        return NotionalLadderResult(
            ok=True,
            fetched_at_ms=1_765_882_680_000,
            price_band_pct=0.25,
            tiers=tiers,
            buy_depth_usdt=5000.0,
            sell_depth_usdt=5000.0,
            min_depth_usdt=5000.0,
            buy_book_age_ms=50,
            sell_book_age_ms=50,
            max_positive_edge_usdt=self.max_cap,
        )


def _mk_sig(
    *,
    symbol: str = "CLOUSDT",
    strategy: str = "SPREAD_REVERSION",
    pair_type: str = "FF",
    buy_ex: str = "bybit",
    buy_mt: str = "future",
    sell_ex: str = "binance",
    sell_mt: str = "future",
    metrics: dict[str, Any] | None = None,
    red_flags: list[dict[str, Any]] | None = None,
    score: float = 82.0,
    now_ms: int = 1_765_882_680_000,  # 2025-12-16 11:18:00 UTC = 19:18 UTC+8
) -> dict[str, Any]:
    base_metrics: dict[str, Any] = {
        "executable_open_pct": 1.35,
        "conservative_net_edge_pct": 0.92,
        "max_positive_edge_usdt": 2500.0,
    }
    if metrics:
        base_metrics.update(metrics)
    return {
        "signal_id": "sig-clo-001",
        "signal_key": f"semi:{strategy.lower()}:{symbol}:{pair_type}:{buy_ex}:{buy_mt}:main:{sell_ex}:{sell_mt}:main",
        "strategy_type": strategy,
        "symbol": symbol,
        "pair_type": pair_type,
        "route": {
            "symbol": symbol,
            "pair_type": pair_type,
            "buy_exchange": buy_ex,
            "buy_market_type": buy_mt,
            "sell_exchange": sell_ex,
            "sell_market_type": sell_mt,
        },
        "metrics": base_metrics,
        "red_flags": red_flags or [],
        "score": score,
        "source_version": 1,
        "expires_at_ms": now_ms + 180_000,
    }


def _field_by_label(payload: dict[str, Any], label: str) -> dict[str, Any] | None:
    return next((f for f in payload["card"]["fields"] if f.get("label") == label), None)


@pytest.mark.asyncio
async def test_spread_reversion_end_to_end_populates_and_renders_favorable_funding() -> None:
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        baseline = RollingSpreadBaseline()
        # 2026-12-16 11:18:00 UTC (19:18 UTC+8); 42 分钟后为 12:00 UTC (20:00 UTC+8)
        now = datetime(2026, 12, 16, 11, 18, 0, tzinfo=UTC)
        settle_t = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
        rk = baseline_route_key("FF", "CLOUSDT", "bybit", "future", "binance", "future")
        for i in range(6):
            baseline.observe(rk, 0.25, int((now - timedelta(hours=3) + timedelta(minutes=20 * i)).timestamp()))

        opp = Opportunity(
            id="opp-clo-ff",
            type=OpportunityType.FF,
            symbol="CLOUSDT",
            buy_exchange="bybit",
            buy_market_type=MarketType.FUTURE,
            buy_raw_symbol="CLOUSDT",
            sell_exchange="binance",
            sell_market_type=MarketType.FUTURE,
            sell_raw_symbol="CLOUSDT",
            open_spread_pct=1.40,
            close_spread_pct=0.20,
            fee_adjusted_open_pct=1.28,
            spread_width_pct=1.20,
            buy_bid=0.999,
            buy_ask=1.000,
            sell_bid=1.014,
            sell_ask=1.015,
            buy_volume_24h_usdt=8_000_000.0,
            sell_volume_24h_usdt=12_000_000.0,
            funding_rate_buy_pct=-0.12,
            funding_rate_sell_pct=0.03,
            funding_next_time_buy=settle_t,
            funding_next_time_sell=settle_t,
            buy_funding_interval_hours=4,
            sell_funding_interval_hours=4,
            net_funding_pct=0.15,
            net_funding_hourly_pct=0.0375,
            risk_labels=[],
            last_seen_at=now,
            executable=True,
        )
        markets = [
            MarketSnapshot(
                exchange="bybit",
                market_type=MarketType.FUTURE,
                symbol="CLOUSDT",
                base="CLO",
                raw_symbol="CLOUSDT",
                bid=0.999,
                ask=1.000,
                volume_24h_usdt=8_000_000.0,
                funding_rate_pct=-0.12,
                funding_interval_hours=4,
                funding_next_time=settle_t,
                timestamp=now,
            ),
            MarketSnapshot(
                exchange="binance",
                market_type=MarketType.FUTURE,
                symbol="CLOUSDT",
                base="CLO",
                raw_symbol="CLOUSDT",
                bid=1.014,
                ask=1.015,
                volume_24h_usdt=12_000_000.0,
                funding_rate_pct=0.03,
                funding_interval_hours=4,
                funding_next_time=settle_t,
                timestamp=now,
            ),
            MarketSnapshot(
                exchange="okx",
                market_type=MarketType.FUTURE,
                symbol="CLOUSDT",
                base="CLO",
                raw_symbol="CLO-USDT-SWAP",
                bid=1.013,
                ask=1.014,
                volume_24h_usdt=6_000_000.0,
                funding_rate_pct=0.02,
                funding_interval_hours=4,
                funding_next_time=settle_t,
                timestamp=now,
            ),
        ]

        engine = SemiSignalEngine(
            baseline=baseline,
            event_intel=EventIntelContextReader(),
            orderbook_validator=_StubDepthValidator(),  # type: ignore[arg-type]
            repo=repo,
            thresholds=SemiSignalThresholds(),
        )
        actionable = await engine.evaluate_spread_opportunities([opp], markets, RiskSettings(), now=now)
        assert len(actionable) == 1
        stored = await repo.get(actionable[0].signal_id)
        assert stored is not None

        m = stored["metrics"]
        assert m["buy_funding_rate_pct"] == pytest.approx(-0.12)
        assert m["sell_funding_rate_pct"] == pytest.approx(0.03)
        assert m["buy_funding_interval_hours"] == 4
        assert m["sell_funding_interval_hours"] == 4
        assert m["buy_next_settlement_time"] == settle_t.isoformat()
        assert m["sell_next_settlement_time"] == settle_t.isoformat()
        assert m["hourly_net_funding_pct"] == pytest.approx(0.0375)
        assert m["expected_4h_net_funding_pct"] == pytest.approx(0.15)
        assert m["immediate_settlement_net_cashflow_pct"] == pytest.approx(0.15)
        assert m["next_funding_edge_pct"] == pytest.approx(0.15)
        assert m["minutes_to_settlement"] == pytest.approx(42.0)

        payload = render_semi_signal_pingdeck_payload(
            stored,
            is_dismiss=False,
            web_base_url="https://taoli.example",
            now_ms=int(now.timestamp() * 1000),
        )
        assert len(payload["card"]["metrics"]) == 4
        assert [m["label"] for m in payload["card"]["metrics"]] == [
            "开仓价差",
            "平仓价差",
            "可吃深度",
            "24h 成交额 (买 / 卖)",
        ]
        assert "顺吃资费 +0.15%(+0.037%/h) [买-0.12%/4h 卖+0.03%/4h · 42m后结]" in payload["body"]
        assert payload["card"]["markdown"] != payload["body"]
        assert "| 方向 | 交易所 | 当前资费 | 周期 · 下次结算 | 溢价指数 |" in payload["card"]["markdown"]
        assert "| 买 (多) | Bybit 合约 | -0.12% (收) | 4h · 20:00 (42m) |" in payload["card"]["markdown"]
        assert "| 卖 (空) | Binance 合约 | +0.03% (收) | 4h · 20:00 (42m) |" in payload["card"]["markdown"]

        fields = payload["card"]["fields"]
        assert all(f["short"] is True for f in fields)
        net_f = _field_by_label(payload, "单次净资费")
        assert net_f is not None
        assert net_f["tone"] == "success"
        assert "+0.15%（顺风收息）" == net_f["value"]
        assert _field_by_label(payload, "两所指数差") is not None

        assert payload["card"]["tags"][-1] == {"text": "顺吃资费", "color": "green"}
    finally:
        await db.close()


def test_pingdeck_mixed_interval_adverse_funding_shows_danger_and_per_leg_clocks() -> None:
    now = datetime(2026, 12, 16, 8, 42, 0, tzinfo=UTC)  # 16:42 UTC+8
    now_ms = int(now.timestamp() * 1000)
    buy_t = datetime(2026, 12, 16, 9, 0, 0, tzinfo=UTC)   # 17:00 UTC+8 (18m)
    sell_t = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)  # 20:00 UTC+8 (3h18m)

    sig = _mk_sig(
        now_ms=now_ms,
        metrics={
            "buy_funding_rate_pct": 0.15,
            "sell_funding_rate_pct": 0.01,
            "buy_funding_interval_hours": 1,
            "sell_funding_interval_hours": 4,
            "buy_next_settlement_time": buy_t.isoformat(),
            "sell_next_settlement_time": sell_t.isoformat(),
            "funding_interval_mismatch": "1h vs 4h",
            "hourly_net_funding_pct": -0.1475,
            "expected_4h_net_funding_pct": -0.59,
            "immediate_settlement_net_cashflow_pct": -0.15,
        },
    )
    payload = render_semi_signal_pingdeck_payload(sig, is_dismiss=False, now_ms=now_ms)
    assert "反手贴费 -0.59%/4h(-0.147%/h) [买+0.15%/1h 卖+0.01%/4h · 买18m后结]" in payload["body"]

    net_f = _field_by_label(payload, "单次净资费")
    assert net_f is not None
    assert net_f["tone"] == "danger"
    assert "-0.147%/h（反手贴费·1h vs 4h）" == net_f["value"]
    assert "| 买 (多) | Bybit 合约 | +0.15% (付) | 1h · 17:00 (18m) |" in payload["card"]["markdown"]
    assert "| 卖 (空) | Binance 合约 | +0.01% (收) | 4h · 20:00 (3h18m) |" in payload["card"]["markdown"]
    assert payload["card"]["tags"][-1] == {"text": "反手贴费", "color": "red"}


def test_pingdeck_near_term_adverse_even_when_4h_positive_never_falsely_favorable() -> None:
    now = datetime(2026, 12, 16, 11, 45, 0, tzinfo=UTC)  # 19:45 UTC+8
    now_ms = int(now.timestamp() * 1000)
    settle_t = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)  # 20:00 UTC+8 (15m)

    # 买 1h -0.05% (每小时收 +0.05%)，卖 4h -0.12% (每小时付 -0.03%) -> 小时净 +0.02%/h, 4h 净 +0.08%
    # 但 15m 后双腿同结，近端实结净现金流为 -0.12 - (-0.05) = -0.07%（先贴费）
    sig = _mk_sig(
        now_ms=now_ms,
        metrics={
            "buy_funding_rate_pct": -0.05,
            "sell_funding_rate_pct": -0.12,
            "buy_funding_interval_hours": 1,
            "sell_funding_interval_hours": 4,
            "buy_next_settlement_time": settle_t.isoformat(),
            "sell_next_settlement_time": settle_t.isoformat(),
            "hourly_net_funding_pct": 0.02,
            "expected_4h_net_funding_pct": 0.08,
        },
    )
    payload = render_semi_signal_pingdeck_payload(sig, is_dismiss=False, now_ms=now_ms)
    assert "近端贴费 近端-0.07%(4h+0.08% · +0.020%/h)" in payload["body"]
    assert "顺吃资费" not in payload["body"]

    net_f = _field_by_label(payload, "单次净资费")
    assert net_f is not None
    assert net_f["tone"] == "warning"
    assert "近端-0.07%" in net_f["value"] and "近端贴费" in net_f["value"] and "1h vs 4h" in net_f["value"]
    assert payload["card"]["tags"][-1] == {"text": "近端贴费", "color": "orange"}


def test_pingdeck_8h_same_interval_outside_4h_window_and_neutral_zero_formatting() -> None:
    now = datetime(2026, 12, 16, 11, 0, 0, tzinfo=UTC)  # 19:00 UTC+8
    now_ms = int(now.timestamp() * 1000)
    settle_t = datetime(2026, 12, 16, 16, 0, 0, tzinfo=UTC)  # 00:00 UTC+8 (5h 后)

    # 8h 同周期顺吃，但 4h 窗口内结算 0 次 (expected_4h == 0.0)
    sig_fav = _mk_sig(
        now_ms=now_ms,
        metrics={
            "buy_funding_rate_pct": -0.10,
            "sell_funding_rate_pct": 0.10,
            "buy_funding_interval_hours": 8,
            "sell_funding_interval_hours": 8,
            "buy_next_settlement_time": settle_t.isoformat(),
            "sell_next_settlement_time": settle_t.isoformat(),
            "hourly_net_funding_pct": 0.025,
            "expected_4h_net_funding_pct": 0.0,
        },
    )
    p_fav = render_semi_signal_pingdeck_payload(sig_fav, is_dismiss=False, now_ms=now_ms)
    assert "顺吃资费 +0.20%(+0.025%/h) [买-0.10%/8h 卖+0.10%/8h · 5h后结]" in p_fav["body"]
    assert _field_by_label(p_fav, "单次净资费")["tone"] == "success"  # type: ignore[index]

    # 同周期资费中性 + 负零消除
    sig_neu = _mk_sig(
        now_ms=now_ms,
        metrics={
            "buy_funding_rate_pct": 0.01,
            "sell_funding_rate_pct": 0.01,
            "buy_funding_interval_hours": 8,
            "sell_funding_interval_hours": 8,
            "buy_next_settlement_time": settle_t.isoformat(),
            "sell_next_settlement_time": settle_t.isoformat(),
            "hourly_net_funding_pct": -0.0001,
            "expected_4h_net_funding_pct": -0.0001,
        },
    )
    p_neu = render_semi_signal_pingdeck_payload(sig_neu, is_dismiss=False, now_ms=now_ms)
    assert "资费中性 0.00%(0.000%/h)" in p_neu["body"]
    assert "-0.000%/h" not in p_neu["body"]
    assert "-0.00%" not in p_neu["body"]
    assert _field_by_label(p_neu, "单次净资费")["tone"] == "muted"  # type: ignore[index]
    assert all(t["text"] not in {"顺吃资费", "反手贴费", "近端贴费"} for t in p_neu["card"]["tags"])


def test_pingdeck_sf_spot_leg_and_reset_suspected_marker() -> None:
    now = datetime(2026, 12, 16, 11, 35, 0, tzinfo=UTC)  # 19:35 UTC+8
    now_ms = int(now.timestamp() * 1000)
    settle_t = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)  # 20:00 UTC+8 (25m)

    # SF 买现货卖合约（卖负费率 -> 反手贴费 + 防抖标）
    sig_sf_adv = _mk_sig(
        pair_type="SF",
        buy_ex="binance",
        buy_mt="spot",
        sell_ex="bybit",
        sell_mt="future",
        now_ms=now_ms,
        metrics={
            "sell_funding_rate_pct": -0.20,
            "sell_funding_interval_hours": 1,
            "sell_next_settlement_time": settle_t.isoformat(),
            "sell_funding_reset_suspected": True,
            "expected_4h_net_funding_pct": -0.80,
        },
    )
    p_adv = render_semi_signal_pingdeck_payload(sig_sf_adv, is_dismiss=False, now_ms=now_ms)
    assert "反手贴费 -0.20%(-0.200%/h) [买现货 卖-0.20%/1h · 25m后结]" in p_adv["body"]
    assert "| 买 (多) | Binance 现货 | 免息 | — | 现货 |" in p_adv["card"]["markdown"]
    assert "| 卖 (空) | Bybit 合约 | -0.20% (付·防抖) | 1h · 20:00 (25m) |" in p_adv["card"]["markdown"]

    # SF 买现货卖正费率合约 -> 顺吃资费
    sig_sf_fav = _mk_sig(
        pair_type="SF",
        buy_ex="binance",
        buy_mt="spot",
        sell_ex="bybit",
        sell_mt="future",
        now_ms=now_ms,
        metrics={
            "sell_funding_rate_pct": 0.18,
            "sell_funding_interval_hours": 4,
            "sell_next_settlement_time": settle_t.isoformat(),
        },
    )
    p_fav = render_semi_signal_pingdeck_payload(sig_sf_fav, is_dismiss=False, now_ms=now_ms)
    assert "顺吃资费 +0.18%(+0.045%/h) [买现货 卖+0.18%/4h · 25m后结]" in p_fav["body"]
    assert _field_by_label(p_fav, "单次净资费")["tone"] == "success"  # type: ignore[index]


@pytest.mark.asyncio
async def test_funding_carry_end_to_end_populates_and_renders_leg_funding() -> None:
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        now = datetime(2026, 12, 16, 11, 25, 0, tzinfo=UTC)  # 19:25 UTC+8
        settle_t = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)  # 20:00 UTC+8 (35m)
        markets = [
            MarketSnapshot(
                exchange="bybit",
                market_type=MarketType.FUTURE,
                symbol="CLOUSDT",
                base="CLO",
                raw_symbol="CLOUSDT",
                bid=1.000,
                ask=1.0002,
                bid_size=150_000.0,
                ask_size=150_000.0,
                volume_24h_usdt=8_000_000.0,
                funding_rate_pct=-0.35,
                funding_next_rate_pct=-0.35,
                funding_interval_hours=4,
                funding_next_time=settle_t,
                timestamp=now,
            ),
            MarketSnapshot(
                exchange="binance",
                market_type=MarketType.FUTURE,
                symbol="CLOUSDT",
                base="CLO",
                raw_symbol="CLOUSDT",
                bid=1.001,
                ask=1.0012,
                bid_size=180_000.0,
                ask_size=180_000.0,
                volume_24h_usdt=10_000_000.0,
                funding_rate_pct=0.10,
                funding_next_rate_pct=0.10,
                funding_interval_hours=4,
                funding_next_time=settle_t,
                timestamp=now,
            ),
        ]
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(),
            repo=repo,
        )
        res = await engine.evaluate_funding_opportunities(markets, RiskSettings(), now=now)
        assert len(res) == 1
        stored = await repo.get(res[0].signal_id)
        assert stored is not None
        assert stored["metrics"]["buy_funding_rate_pct"] == pytest.approx(-0.35)
        assert stored["metrics"]["sell_funding_rate_pct"] == pytest.approx(0.10)
        assert stored["metrics"]["buy_funding_interval_hours"] == 4
        assert stored["metrics"]["sell_funding_interval_hours"] == 4
        assert stored["metrics"]["hourly_net_funding_pct"] == pytest.approx(0.1125)

        payload = render_semi_signal_pingdeck_payload(
            stored, is_dismiss=False, now_ms=int(now.timestamp() * 1000)
        )
        assert "顺吃资费 近端+0.45%(+0.113%/h) [买-0.35%/4h 卖+0.10%/4h · 35m后结]" in payload["body"] or (
            "顺吃资费 近端+0.45%(+0.112%/h) [买-0.35%/4h 卖+0.10%/4h · 35m后结]" in payload["body"]
        )
        assert "| 买 (多) | Bybit 合约 | -0.35% (收) | 4h · 20:00 (35m) |" in payload["card"]["markdown"]
        assert "| 卖 (空) | Binance 合约 | +0.10% (收) | 4h · 20:00 (35m) |" in payload["card"]["markdown"]
    finally:
        await db.close()


def test_pingdeck_legacy_missing_delayed_delisting_and_dismiss_boundaries() -> None:
    now = datetime(2026, 12, 16, 12, 2, 0, tzinfo=UTC)  # 刚过 12:00 UTC 整点 2 分钟
    now_ms = int(now.timestamp() * 1000)

    # 1) 仅有默认占位 funding_edge_pct=0.0 的旧信号 -> 不伪造资费中性
    sig_placeholder = _mk_sig(now_ms=now_ms, metrics={"funding_edge_pct": 0.0})
    p_placeholder = render_semi_signal_pingdeck_payload(sig_placeholder, is_dismiss=False, now_ms=now_ms)
    assert _field_by_label(p_placeholder, "单次净资费")["value"] == "—"  # type: ignore[index]

    # 2) 旧信号仅有显著非零 funding_edge_pct -> 优雅展示方向但不造空双腿费率
    sig_legacy = _mk_sig(now_ms=now_ms, metrics={"funding_edge_pct": -0.30})
    p_legacy = render_semi_signal_pingdeck_payload(sig_legacy, is_dismiss=False, now_ms=now_ms)
    assert "反手贴费 -0.30%" in p_legacy["body"]
    dir_leg = _field_by_label(p_legacy, "单次净资费")
    assert dir_leg is not None and dir_leg["tone"] == "danger"
    assert "| 卖 (空) | Binance 合约 | — |" in p_legacy["card"]["markdown"]

    # 3) 单腿缺失费率 -> 不当成 0 算顺吃，标资费待补
    sig_partial = _mk_sig(
        now_ms=now_ms,
        metrics={
            "buy_funding_rate_pct": -0.25,
            "buy_funding_interval_hours": 4,
            "sell_funding_interval_hours": 4,
        },
    )
    p_partial = render_semi_signal_pingdeck_payload(sig_partial, is_dismiss=False, now_ms=now_ms)
    dir_part = _field_by_label(p_partial, "单次净资费")
    assert dir_part is not None and dir_part["value"] == "资费待补" and dir_part["tone"] == "muted"
    assert "| 卖 (空) | Binance 合约 | — | 4h |" in p_partial["card"]["markdown"]

    # 4) 推送延迟越过旧 next_settlement_time -> 按周期推进到下一结算点，无负倒计时；且不破下架币 fields[0]/tags[0] 契约
    stale_t = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)  # 已过期 2m，4h 周期应推进至 16:00 UTC (00:00 UTC+8, 剩 3h58m)
    sig_delist = _mk_sig(
        now_ms=now_ms,
        metrics={
            "funding_rate_buy_pct": -0.08,  # 兼容 Opportunity 风格别名字段
            "funding_rate_sell_pct": 0.04,
            "buy_funding_interval_hours": 4,
            "sell_funding_interval_hours": 4,
            "funding_next_time_buy": stale_t.isoformat(),
            "funding_next_time_sell": stale_t.isoformat(),
        },
        red_flags=[{"code": "DELISTING_ANNOUNCED", "severity": "warning", "title": "下架提醒", "detail": "将下架"}],
    )
    p_delist = render_semi_signal_pingdeck_payload(sig_delist, is_dismiss=False, now_ms=now_ms)
    assert p_delist["card"]["fields"][0]["label"] == "⚠️ 下架提醒"
    assert p_delist["card"]["tags"][0] == {"text": "下架币", "color": "red"}
    assert "3h58m后结" in p_delist["body"]
    assert "4h · 00:00 (3h58m)" in p_delist["card"]["markdown"]

    # 5) 撤旧载荷不受影响
    p_dismiss = render_semi_signal_pingdeck_payload(sig_delist, is_dismiss=True, now_ms=now_ms)
    assert p_dismiss["dismiss"] is True
    assert _field_by_label(p_dismiss, "单次净资费") is None


def test_audit_p1_1_single_leg_missing_rate_with_placeholder_funding_edge_never_neutral() -> None:
    """P1-1 回归：真实 SPREAD_REVERSION 单腿缺费率且 ref_tier 写入 funding_edge_pct=0.0 时必须标「资费待补」。"""
    now = datetime(2026, 12, 16, 11, 20, 0, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)
    buy_t = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    sell_t = datetime(2026, 12, 16, 15, 0, 0, tzinfo=UTC)

    # Case A: 同刻结算，卖腿缺费率 + 占位 funding_edge_pct=0.0
    sig_same = _mk_sig(
        now_ms=now_ms,
        metrics={
            "funding_edge_pct": 0.0,
            "buy_funding_rate_pct": -0.25,
            "buy_funding_interval_hours": 4,
            "sell_funding_interval_hours": 4,
            "buy_next_settlement_time": buy_t.isoformat(),
            "sell_next_settlement_time": buy_t.isoformat(),
        },
    )
    p_same = render_semi_signal_pingdeck_payload(sig_same, is_dismiss=False, now_ms=now_ms)
    dir_same = _field_by_label(p_same, "单次净资费")
    assert dir_same is not None
    assert dir_same["value"] == "资费待补"
    assert "资费中性" not in dir_same["value"]
    assert dir_same["tone"] == "muted"

    # Case B: 买腿先结单独收息，但卖腿缺费率（未知风险）+ 占位 0.0 -> 绝不误标绿色顺吃资费
    sig_early = _mk_sig(
        now_ms=now_ms,
        metrics={
            "funding_edge_pct": 0.0,
            "buy_funding_rate_pct": -0.25,
            "buy_funding_interval_hours": 1,
            "sell_funding_interval_hours": 4,
            "buy_next_settlement_time": buy_t.isoformat(),
            "sell_next_settlement_time": sell_t.isoformat(),
        },
    )
    p_early = render_semi_signal_pingdeck_payload(sig_early, is_dismiss=False, now_ms=now_ms)
    dir_early = _field_by_label(p_early, "单次净资费")
    assert dir_early is not None
    assert dir_early["value"] == "资费待补"
    assert "顺吃资费" not in p_early["body"]
    assert dir_early["tone"] == "muted"


def test_audit_p1_2_delayed_push_crossing_settlement_recomputes_immediate_and_4h() -> None:
    """P1-2 回归：推送重试越过买腿收息整点进入下一期双腿同结贴费点，禁止沿用过期正 immediate_net 误标顺吃。"""
    # 11:55 落库时：买 1h -0.10%(12:00结) 先结单收 +0.10%，卖 4h -0.25%(13:00结)
    # 延迟至 12:02 推送：买推进到 13:00 与卖同结 -> 近端现金流翻转为 -0.25 - (-0.10) = -0.15%
    push_now = datetime(2026, 12, 16, 12, 2, 0, tzinfo=UTC)
    push_ms = int(push_now.timestamp() * 1000)
    stale_buy_t = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    sell_t = datetime(2026, 12, 16, 13, 0, 0, tzinfo=UTC)

    sig = _mk_sig(
        now_ms=push_ms,
        metrics={
            "buy_funding_rate_pct": -0.10,
            "sell_funding_rate_pct": -0.25,
            "buy_funding_interval_hours": 1,
            "sell_funding_interval_hours": 4,
            "buy_next_settlement_time": stale_buy_t.isoformat(),
            "sell_next_settlement_time": sell_t.isoformat(),
            "hourly_net_funding_pct": 0.0375,
            "expected_4h_net_funding_pct": 0.25,  # 11:55 时的过期 4h 估算
            "immediate_settlement_net_cashflow_pct": 0.10,  # 11:55 时的过期正近端现金流
        },
    )
    payload = render_semi_signal_pingdeck_payload(sig, is_dismiss=False, now_ms=push_ms)
    assert "近端贴费 近端-0.15%(4h+0.15% · +0.037%/h)" in payload["body"]
    assert "顺吃资费" not in payload["body"]
    dir_f = _field_by_label(payload, "单次净资费")
    assert dir_f is not None
    assert dir_f["tone"] == "warning"
    assert "近端-0.15%" in dir_f["value"] and "近端贴费" in dir_f["value"]

    # 无双腿明细但原 next_settlement_time 已过期 -> 废弃过期 immediate_net 与 exp_4h
    sig_expired_legacy = _mk_sig(
        now_ms=push_ms,
        metrics={
            "next_settlement_time": stale_buy_t.isoformat(),
            "immediate_settlement_net_cashflow_pct": 0.30,
            "expected_4h_net_funding_pct": 0.30,
            "minutes_to_settlement": 10.0,
        },
    )
    p_exp = render_semi_signal_pingdeck_payload(sig_expired_legacy, is_dismiss=False, now_ms=push_ms)
    assert _field_by_label(p_exp, "单次净资费")["value"] == "—"  # type: ignore[index]


def test_audit_p1_3_missing_interval_ff_never_treats_raw_diff_or_lcm_as_single_cycle() -> None:
    """P1-3 回归：FF 任一腿缺失 interval_hours 时，严禁将原值差或 LCM 折算值当同周期单次净资费并误判顺吃。"""
    now = datetime(2026, 12, 16, 11, 20, 0, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)

    sig = _mk_sig(
        now_ms=now_ms,
        metrics={
            "buy_funding_rate_pct": -0.20,
            "sell_funding_rate_pct": 0.10,
            "buy_funding_interval_hours": None,
            "sell_funding_interval_hours": 4,
            "next_funding_edge_pct": 0.30,
            "net_funding_pct": 0.30,
        },
    )
    payload = render_semi_signal_pingdeck_payload(sig, is_dismiss=False, now_ms=now_ms)
    dir_f = _field_by_label(payload, "单次净资费")
    assert dir_f is not None
    assert dir_f["value"] == "资费待补"
    assert "顺吃资费" not in payload["body"]
    assert dir_f["tone"] == "muted"


def test_audit_p2_dirty_inputs_and_legacy_funding_carry_without_leg_rates() -> None:
    """P2-1 & P2-2 回归：极端脏值绝不抛穿推送；旧 FUNDING_CARRY 仅有周期无单腿费率时不造空双腿字段。"""
    now = datetime(2026, 12, 16, 11, 20, 0, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)

    # P2-1: 极端脏数据（极小/极大周期、越界年份、非 dict route/metrics、NaN/Inf/脏字符串）不抛异常
    dirty_sig: dict[str, Any] = {
        "signal_id": "sig-dirty-001",
        "signal_key": "semi:spread_reversion:BTCUSDT:FF:bybit:future:main:binance:future:main",
        "strategy_type": "SPREAD_REVERSION",
        "symbol": "BTCUSDT",
        "pair_type": "FF",
        "route": "not-a-dict",
        "metrics": {
            "executable_open_pct": "bad-num",
            "conservative_net_edge_pct": float("nan"),
            "max_positive_edge_usdt": float("inf"),
            "buy_funding_rate_pct": -0.10,
            "sell_funding_rate_pct": 0.10,
            "buy_funding_interval_hours": 1e-300,
            "sell_funding_interval_hours": 1e11,
            "buy_next_settlement_time": "9999-12-31T23:59:59+00:00",
            "sell_next_settlement_time": "0001-01-01T00:00:00+00:00",
        },
        "red_flags": [],
        "score": "nan",
        "source_version": 1,
        "expires_at_ms": now_ms + 60_000,
    }
    p_dirty = render_semi_signal_pingdeck_payload(dirty_sig, is_dismiss=False, now_ms=now_ms)
    assert p_dirty["kind"] == "card"
    assert p_dirty["message_key"] == dirty_sig["signal_key"]

    # P2-2: 旧持久化 FUNDING_CARRY（仅有周期 + 近端现金流 + 倒计时，无单腿费率）-> 只展示方向与倒计时，不生造「缺失/4h」双腿字段
    legacy_fc = _mk_sig(
        strategy="FUNDING_CARRY",
        now_ms=now_ms,
        metrics={
            "immediate_settlement_net_cashflow_pct": 0.25,
            "minutes_to_settlement": 35.0,
            "next_funding_edge_pct": 0.25,
            "long_funding_interval_hours": 4,
            "short_funding_interval_hours": 4,
        },
    )
    p_fc = render_semi_signal_pingdeck_payload(legacy_fc, is_dismiss=False, now_ms=now_ms)
    assert "顺吃资费 近端+0.25% [35m后结]" in p_fc["body"]
    assert "缺失" not in p_fc["body"]
    assert _field_by_label(p_fc, "单次净资费") is not None
    assert "4h · (35m)" in p_fc["card"]["markdown"] or "4h · 35m" in p_fc["card"]["markdown"] or "| 买 (多) | Bybit 合约 | — |" in p_fc["card"]["markdown"]


def test_pingdeck_v3_all_four_types_kpis_table_and_risk_compaction() -> None:
    """#T007 回归：覆盖价差脉冲/双正共振/周期加速/周期恢复 4 类卡片顶部 4 格硬指标、指数差红警、2x5 表与风控去数字复读。"""
    now = datetime(2026, 12, 16, 12, 28, 0, tzinfo=UTC)  # 20:28 UTC+8
    now_ms = int(now.timestamp() * 1000)
    settle_t = datetime(2026, 12, 16, 13, 0, 0, tzinfo=UTC)  # 21:00 UTC+8 (32m)

    common_metrics: dict[str, Any] = {
        "executable_open_pct": 4.06,
        "open_spread_pct": 4.06,
        "close_spread_pct": 4.32,
        "book_width_pct": 0.26,
        "max_positive_edge_usdt": 577.0,
        "baseline_p50_pct": 1.27,
        "buy_volume_24h_usdt": 6_410_000.0,
        "sell_volume_24h_usdt": 22_340_000.0,
        "buy_funding_rate_pct": -0.88,
        "sell_funding_rate_pct": -1.15,
        "buy_funding_interval_hours": 1,
        "sell_funding_interval_hours": 1,
        "buy_next_settlement_time": settle_t.isoformat(),
        "sell_next_settlement_time": settle_t.isoformat(),
        "buy_premium_pct": -7.80,
        "sell_premium_pct": -9.50,
        "buy_sell_index_diff_pct": 0.62,
        "first_triggered_at_ms": now_ms - 83 * 60_000,
        "wave_trigger_count": 13,
    }
    cases = [
        ("SPREAD_REVERSION", {}),
        ("FUNDING_CARRY", {"trigger_mode": "BASIS_FUNDING_CONFLUENCE"}),
        ("FUNDING_CARRY", {"trigger_mode": "INTERVAL_ACCEL_ARB", "transition_event_label": "Binance 4h→1h"}),
        ("FUNDING_CARRY", {"trigger_mode": "INTERVAL_REVERT_ARB", "transition_event_label": "Bybit 1h→4h"}),
    ]
    flags = [
        {"code": "DEEP_PREM_BUY", "severity": "warning", "title": "买腿 gate 深溢价易触发动态风控(-7.8%)"},
        {"code": "DEEP_PREM_SELL", "severity": "warning", "title": "卖腿 bybit 深溢价易触发动态风控(-9.5%)"},
        {"code": "INTERVAL_CHG", "severity": "warning", "title": "资费周期/上限切换"},
    ]
    for strat, extra in cases:
        sig = _mk_sig(
            strategy=strat,
            buy_ex="gate",
            sell_ex="bybit",
            metrics={**common_metrics, **extra},
            red_flags=flags,
            now_ms=now_ms,
        )
        p = render_semi_signal_pingdeck_payload(sig, is_dismiss=False, now_ms=now_ms)
        kpis = p["card"]["metrics"]
        assert [m["label"] for m in kpis] == ["开仓价差", "平仓价差", "可吃深度", "24h 成交额 (买 / 卖)"]
        assert kpis[0]["value"] == "+4.06%" and kpis[0]["delta"] == "买 Gate → 卖 Bybit"
        assert kpis[1]["value"] == "+4.32%" and kpis[1]["delta"] == "盘口宽 0.26%"
        assert kpis[2]["value"] == "577 U" and kpis[2]["delta"] == "24h 中位 +1.27%"
        assert kpis[3]["value"] == "641万 / 2234万" and kpis[3]["unit"] == "U"

        assert all(f["short"] is True for f in p["card"]["fields"])
        idx_f = _field_by_label(p, "两所指数差")
        assert idx_f is not None and idx_f["tone"] == "danger" and "0.62%" in idx_f["value"]
        net_f = _field_by_label(p, "单次净资费")
        assert net_f is not None and net_f["tone"] == "danger" and "-0.27%（反手贴费）" == net_f["value"]
        assert _field_by_label(p, "首报时间") is not None

        md = p["card"]["markdown"]
        assert md != p["body"]
        assert "可执行开仓 +4.06% |" not in md
        assert "| 方向 | 交易所 | 当前资费 | 周期 · 下次结算 | 溢价指数 |" in md
        assert "| 买 (多) | Gate 合约 | -0.88% (收) | 1h · 21:00 (32m) | -7.80% |" in md
        assert "| 卖 (空) | Bybit 合约 | -1.15% (付) | 1h · 21:00 (32m) | -9.50% |" in md
        assert "双腿深溢价风控" in md
        assert "(-7.8%)" not in md and "(-9.5%)" not in md

