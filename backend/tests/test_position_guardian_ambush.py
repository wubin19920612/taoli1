"""#T069 空仓运行中埋伏卡防接飞刀预警全量单元测试（覆盖 G-12 ~ G-15）。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from app.models.position_guardian import WebAstroGuardianBadge
from app.models.web_astro_cards import WebAstroCard
from app.services.dividend_context import DividendGuardResult
from app.services.guardian_rules import (
    AmbushGuardianEvalInput,
    AnnouncementInput,
    EventIntelFlagInput,
    GuardianEvalInput,
    evaluate_ambush_open_guardian,
    evaluate_position_guardian,
)
from app.services.position_guardian import PositionGuardianService
from app.services.shared_constituent_sampler import LegConstituentProfile
from app.services.web_astro_cards import WebAstroCardService


def _now() -> datetime:
    return datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)


def _ok_profile(ex: str, weights: dict[str, float], zeroed: tuple[str, ...] = (), self_fut: float = 0.0) -> LegConstituentProfile:
    return LegConstituentProfile(
        exchange=ex,
        status="ok",
        source_origin="test",
        active_weights=tuple(sorted(weights.items())),
        zeroed_sources=zeroed,
        self_future_weight_pct=self_fut,
        total_deriv_weight_pct=self_fut,
        dominant_source=max(weights, key=weights.get) if weights else None,
        observed_age_s=5.0,
    )


def _base_ambush_input(**overrides) -> AmbushGuardianEvalInput:
    defaults = dict(
        card_id="amb-1",
        card_name="TEST",
        pair_type="FF",
        ratio_mode=False,
        buy_ex="gate",
        sell_ex="binance",
        symbol_a="TESTUSDT",
        symbol_b="TESTUSDT",
        raw_symbol_a="TEST_USDT",
        raw_symbol_b="TESTUSDT",
        dex_a=None,
        dex_b=None,
        status=True,
        disable_open=False,
        disable_close=False,
        open_condition_pct=2.0,
        close_condition_pct=0.5,
        open_spread_now=0.6,
        close_spread_now=0.4,
        funding_rate_a=0.01,
        funding_next_rate_a=0.01,
        funding_interval_h_a=4.0,
        tta_minutes_a=180.0,
        funding_rate_b=0.01,
        funding_next_rate_b=0.01,
        funding_interval_h_b=4.0,
        tta_minutes_b=180.0,
        index_price_a=100.0,
        index_price_b=100.05,
        leg_a_constituents=_ok_profile("gate", {"binance": 50.0, "okx": 50.0}),
        leg_b_constituents=_ok_profile("binance", {"binance": 50.0, "okx": 50.0}),
        now=_now(),
    )
    defaults.update(overrides)
    return AmbushGuardianEvalInput(**defaults)


def _assert_no_forbidden_close_words(text: str) -> None:
    low = text.lower()
    assert "safe close" not in low, f"forbidden wording in: {text}"
    assert "安全平仓" not in text, f"forbidden wording in: {text}"
    assert "平仓" not in text, f"forbidden wording in: {text}"


# ======================================================================
# G-13: 四类硬雷边界单测
# ======================================================================


def test_g13_a1_delist_72h_and_hip3_and_fuzzy_boundaries() -> None:
    now = _now()
    # 1) 精确下架 <= 72h -> 红
    out_red = evaluate_ambush_open_guardian(
        _base_ambush_input(
            delisting_on_route=True,
            delisting_hours=48.0,
            delisting_title="下架币：Gate(合约 48h后)",
            delisting_detail="含平仓提示字样也会被净化",
        )
    )
    assert out_red.verdict == "WATCH_REDUCE"
    assert out_red.severity == "red"
    assert out_red.ambush_rule == "A1_DELIST"
    assert out_red.watch_role == "ambush_open"
    _assert_no_forbidden_close_words(out_red.action_headline + out_red.action_detail + out_red.primary_reason)
    badge = out_red.to_badge()
    assert badge.verdict == "WATCH_REDUCE" and badge.severity == "red"
    assert badge.watch_role == "ambush_open" and badge.ambush_rule == "A1_DELIST"
    assert badge.label == "埋伏有雷·建议暂停开仓"
    assert out_red.safe_close.eligible is False and out_red.safe_close.block_code == "AMBUSH_EMPTY_POSITION"

    # 2) > 72h -> 黄
    out_yellow = evaluate_ambush_open_guardian(
        _base_ambush_input(delisting_on_route=True, delisting_hours=80.0)
    )
    assert out_yellow.verdict == "WATCH_REDUCE" and out_yellow.severity == "yellow"
    assert out_yellow.ambush_rule == "A1_DELIST"
    assert out_yellow.to_badge().label == "埋伏警戒·建议核查"

    # 3) BASE_ONLY 模糊短词公告 -> 黄
    ann_fuzzy = AnnouncementInput(
        id="ann-fuzzy",
        exchange="binance",
        kind="delisting",
        title="Notice regarding AI adjustment",
        symbols=("AI",),
        published_at=now - timedelta(hours=1),
    )
    out_fuzzy = evaluate_ambush_open_guardian(
        _base_ambush_input(
            card_name="AI",
            symbol_a="AIUSDT",
            symbol_b="AIUSDT",
            raw_symbol_a="AI_USDT",
            raw_symbol_b="AIUSDT",
            announcements=(ann_fuzzy,),
        )
    )
    assert out_fuzzy.severity == "yellow" and out_fuzzy.ambush_rule == "A1_DELIST"

    # 4) HIP-3 CLOSE_ONLY / HALTED -> 红
    out_hip3 = evaluate_ambush_open_guardian(
        _base_ambush_input(buy_ex="hl", dex_a="xyz", hip3_trade_state_a="CLOSE_ONLY")
    )
    assert out_hip3.severity == "red" and out_hip3.ambush_rule == "A1_DELIST"


def test_g13_a2_dividend_window_and_preprice_suspect() -> None:
    # 1) DIVIDEND_WINDOW + 补息不对称 -> 红
    out_asym = evaluate_ambush_open_guardian(
        _base_ambush_input(
            dividend_triggered=True,
            dividend_code="DIVIDEND_WINDOW",
            dividend_label="派息窗口",
            dividend_summary="双腿补息不对称",
            dividend_asymmetric=True,
            dividend_estimated_yield_pct=0.10,
        )
    )
    assert out_asym.severity == "red" and out_asym.ambush_rule == "A2_DIVIDEND"

    # 2) DIVIDEND_WINDOW + 对称但股息率 >= 0.5*max(0.5, open=2.0)=1.0% -> 红；0.8% -> 黄
    out_y_red = evaluate_ambush_open_guardian(
        _base_ambush_input(
            open_condition_pct=2.0,
            dividend_triggered=True,
            dividend_code="DIVIDEND_WINDOW",
            dividend_asymmetric=False,
            dividend_estimated_yield_pct=1.05,
        )
    )
    assert out_y_red.severity == "red" and out_y_red.ambush_rule == "A2_DIVIDEND"

    out_y_yel = evaluate_ambush_open_guardian(
        _base_ambush_input(
            open_condition_pct=2.0,
            dividend_triggered=True,
            dividend_code="DIVIDEND_WINDOW",
            dividend_asymmetric=False,
            dividend_estimated_yield_pct=0.80,
        )
    )
    assert out_y_yel.severity == "yellow" and out_y_yel.ambush_rule == "A2_DIVIDEND"

    # 3) DIVIDEND_PREPRICE_SUSPECT：价差 >= 0.7*open -> 红；< 0.7*open -> 黄
    out_p_red = evaluate_ambush_open_guardian(
        _base_ambush_input(
            open_condition_pct=2.0,
            open_spread_now=1.45,
            dividend_triggered=True,
            dividend_code="DIVIDEND_PREPRICE_SUSPECT",
        )
    )
    assert out_p_red.severity == "red" and out_p_red.ambush_rule == "A2_DIVIDEND"

    out_p_yel = evaluate_ambush_open_guardian(
        _base_ambush_input(
            open_condition_pct=2.0,
            open_spread_now=1.10,
            dividend_triggered=True,
            dividend_code="DIVIDEND_PREPRICE_SUSPECT",
        )
    )
    assert out_p_yel.severity == "yellow" and out_p_yel.ambush_rule == "A2_DIVIDEND"


def test_g13_a3_anchor_drop_30pct_boundary_and_exclusions() -> None:
    # 断锚（重叠 <25%）+ 单锚降幅 30% -> 红；降幅 29% 且 Δ_idx < 0.50 -> 不报红
    prof_a_now = _ok_profile("gate", {"gate": 80.0, "binance": 20.0})
    prof_b_now = _ok_profile("binance", {"binance": 100.0})

    out_drop_30 = evaluate_ambush_open_guardian(
        _base_ambush_input(
            leg_a_constituents=prof_a_now,
            leg_b_constituents=prof_b_now,
            prev_active_weights_a=(("binance", 50.0), ("gate", 50.0)),
            index_price_a=100.0,
            index_price_b=100.1,
        )
    )
    assert out_drop_30.severity == "red" and out_drop_30.ambush_rule == "A3_ANCHOR"

    out_drop_29 = evaluate_ambush_open_guardian(
        _base_ambush_input(
            leg_a_constituents=prof_a_now,
            leg_b_constituents=prof_b_now,
            prev_active_weights_a=(("binance", 49.0), ("gate", 51.0)),
            index_price_a=100.0,
            index_price_b=100.1,
        )
    )
    assert out_drop_29.severity == "neutral"

    # 静态低重叠 + Δ_idx in [0.50, 0.80) -> 黄；Δ_idx >= 0.80 -> 红
    out_idx_yel = evaluate_ambush_open_guardian(
        _base_ambush_input(
            leg_a_constituents=prof_a_now,
            leg_b_constituents=prof_b_now,
            index_price_a=100.0,
            index_price_b=100.65,
        )
    )
    assert out_idx_yel.severity == "yellow" and out_idx_yel.ambush_rule == "A3_ANCHOR"

    out_idx_red = evaluate_ambush_open_guardian(
        _base_ambush_input(
            leg_a_constituents=prof_a_now,
            leg_b_constituents=prof_b_now,
            index_price_a=100.0,
            index_price_b=100.90,
        )
    )
    assert out_idx_red.severity == "red" and out_idx_red.ambush_rule == "A3_ANCHOR"

    # missing_or_stale / unsupported_404 不触发 A3
    prof_stale = LegConstituentProfile(
        exchange="gate", status="missing_or_stale", source_origin="none"
    )
    prof_404 = LegConstituentProfile(
        exchange="binance", status="unsupported_404", source_origin="none"
    )
    out_excl = evaluate_ambush_open_guardian(
        _base_ambush_input(
            leg_a_constituents=prof_stale,
            leg_b_constituents=prof_404,
            index_price_a=100.0,
            index_price_b=101.2,
        )
    )
    assert out_excl.severity == "neutral"


def test_g13_a4_funding_burn_floor_disable_close_and_immediate_settle() -> None:
    # 1) 窄网格卡微息 0.0075%/h -> B_eat=0.03% << 0.60% 绝对地板 -> 不报
    out_tiny = evaluate_ambush_open_guardian(
        _base_ambush_input(
            open_condition_pct=0.20,
            close_condition_pct=0.05,
            funding_rate_a=0.0075,
            funding_next_rate_a=0.0075,
            funding_interval_h_a=1.0,
            funding_rate_b=0.0,
            funding_next_rate_b=0.0,
            funding_interval_h_b=1.0,
        )
    )
    assert out_tiny.verdict == "NEUTRAL_HOLD" and out_tiny.severity == "neutral"

    # 2) disable_close=True 倒挂卡（open=2.0, close=3.0）按 M=max(0.50, 2.0)=2.0 算，不因 edge<=0 永久误报
    # red_th = max(0.90, 0.75*2.0=1.50, 0.60*2.0=1.20) = 1.50; yellow_th = max(0.60, 0.50*2.0=1.00) = 1.00
    out_dc_ok = evaluate_ambush_open_guardian(
        _base_ambush_input(
            open_condition_pct=2.0,
            close_condition_pct=3.0,
            disable_close=True,
            funding_rate_a=0.20,  # 4h eat = 0.80% < 1.00%
            funding_next_rate_a=0.20,
            funding_interval_h_a=1.0,
            funding_rate_b=0.0,
            funding_next_rate_b=0.0,
            funding_interval_h_b=1.0,
        )
    )
    assert out_dc_ok.severity == "neutral"

    out_dc_yel = evaluate_ambush_open_guardian(
        _base_ambush_input(
            open_condition_pct=2.0,
            close_condition_pct=3.0,
            disable_close=True,
            funding_rate_a=0.30,  # 4h eat = 1.20% in [1.00, 1.50)
            funding_next_rate_a=0.30,
            funding_interval_h_a=1.0,
            funding_rate_b=0.0,
            funding_next_rate_b=0.0,
            funding_interval_h_b=1.0,
        )
    )
    assert out_dc_yel.severity == "yellow" and out_dc_yel.ambush_rule == "A4_FUNDING_BURN"

    # 3) 临近结算 <= 60m 整期硬扣 F_imm 触发红
    out_imm = evaluate_ambush_open_guardian(
        _base_ambush_input(
            open_condition_pct=1.0,
            close_condition_pct=0.2,  # M=0.80, red_th=max(0.90, 0.60, 0.60)=0.90
            funding_rate_a=0.10,
            funding_next_rate_a=0.10,
            funding_interval_h_a=8.0,
            funding_rate_b=-1.05,  # 空腿负费率付费，tta=20m <= 60m -> -F_imm=1.05 >= 0.90
            funding_next_rate_b=-1.05,
            funding_interval_h_b=8.0,
            tta_minutes_b=20.0,
        )
    )
    assert out_imm.severity == "red" and out_imm.ambush_rule == "A4_FUNDING_BURN"

    # 4) 资费缺失 -> incomplete，pushable_verdict=NEUTRAL_HOLD（绝不推送）
    out_inc = evaluate_ambush_open_guardian(
        _base_ambush_input(funding_rate_a=None, funding_next_rate_a=None)
    )
    assert out_inc.verdict == "DATA_INCOMPLETE" and out_inc.severity == "incomplete"
    assert out_inc.pushable_verdict == "NEUTRAL_HOLD"


# ======================================================================
# G-12 & G-14: 选卡、独立状态隔离、2 拍确认、空仓转持仓不吞首警、重启冷却恢复
# ======================================================================


def _make_web_card(
    card_id: str,
    name: str,
    *,
    holding: bool = False,
    status: bool = True,
    disable_open: bool = False,
    open_pct: float = 1.5,
    close_pct: float = 0.4,
    funding_a: float = 0.01,
    funding_b: float = 0.01,
    interval_a: int = 1,
    interval_b: int = 1,
) -> WebAstroCard:
    return WebAstroCard(
        id=card_id,
        name=name,
        type="FF",
        buy_ex="gate",
        sell_ex="binance",
        symbol_a=f"{name}USDT",
        symbol_b=f"{name}USDT",
        raw_symbol_a=f"{name}_USDT",
        raw_symbol_b=f"{name}USDT",
        status=status,
        disable_open=disable_open,
        disable_close=False,
        holding=holding,
        qty_a=10.0 if holding else 0.0,
        qty_b=10.0 if holding else 0.0,
        avg_open_a=10.0 if holding else None,
        avg_open_b=10.2 if holding else None,
        open_condition_pct=open_pct,
        close_condition_pct=close_pct,
        open_spread_now=0.5,
        close_spread_now=0.4,
        funding_rate_a=funding_a,
        funding_rate_b=funding_b,
        funding_interval_h_a=interval_a,
        funding_interval_h_b=interval_b,
    )


@pytest.mark.asyncio
async def test_g12_project_ambush_selection_excludes_paused_and_disable_open_and_infinity() -> None:
    pairs = [
        # 1) 暂停卡 status=False -> 跳过
        {"id": "p1", "name": "PAUSED", "type": "FF", "buyEx": "gate", "sellEx": "binance", "status": False, "disableOpen": False, "openPosition": "0.02", "aExPosition": "0", "bExPosition": "0"},
        # 2) 禁开卡 disableOpen=True -> 跳过
        {"id": "p2", "name": "DISOPEN", "type": "FF", "buyEx": "gate", "sellEx": "binance", "status": True, "disableOpen": True, "openPosition": "0.02", "aExPosition": "0", "bExPosition": "0"},
        # 3) openPosition=Infinity -> 跳过
        {"id": "p3", "name": "INF", "type": "FF", "buyEx": "gate", "sellEx": "binance", "status": True, "disableOpen": False, "openPosition": "Infinity", "aExPosition": "0", "bExPosition": "0"},
        # 4) 持仓卡 holding=True -> 跳过（归持仓保镖管）
        {"id": "p4", "name": "HOLD", "type": "FF", "buyEx": "gate", "sellEx": "binance", "status": True, "disableOpen": False, "openPosition": "0.02", "aExPosition": "10", "bExPosition": "10"},
        # 5) 正常空仓运行埋伏卡 -> 选中
        {"id": "p5", "name": "LIVE1", "type": "FF", "buyEx": "gate", "sellEx": "binance", "status": True, "disableOpen": False, "openPosition": "0.025", "closePosition": "0.005", "aExPosition": "0", "bExPosition": "0"},
        # 6) stepOpen 空仓运行埋伏卡（基础 openPosition="0" 但有有效 stepOpen）-> 选中
        {"id": "p6", "name": "STEP1", "type": "FF", "buyEx": "gate", "sellEx": "binance", "status": True, "disableOpen": False, "openPosition": "0", "closePosition": "0.005", "stepOpen": [{"position": 0.02, "limit": 300}, {"position": 0.03, "limit": 600}], "aExPosition": "0", "bExPosition": "0"},
    ]
    fake_client = SimpleNamespace(
        config=SimpleNamespace(configured=True),
        list_pairs_cached_readonly=AsyncMock(return_value=tuple(pairs)),
    )
    fake_state = SimpleNamespace(
        astro_client=fake_client,
        settings=SimpleNamespace(web_astro_est_mmr_pct=5.0),
        snapshot_store=None,
        risk_settings_repo=None,
    )
    svc = WebAstroCardService(None, fake_state)  # type: ignore[arg-type]
    svc._load_risk_settings_for_list = AsyncMock(return_value=SimpleNamespace(stale_after_seconds=120.0))  # type: ignore[method-assign]
    svc._unresolved_ops_by_card = AsyncMock(return_value={})  # type: ignore[method-assign]

    cards, raw_by_id = await svc.project_ambush_open_cards_for_guardian()
    assert [c.id for c in cards] == ["p5", "p6"]
    assert set(raw_by_id.keys()) == {"p5", "p6"}


@pytest.mark.asyncio
async def test_g12_g13_g14_isolation_a4_two_ticks_transition_and_restore() -> None:
    now_clock = [datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)]
    mono_clock = [1000.0]
    sent_pushes: list[dict] = []

    class FakeNotifier:
        can_send_text = True

        async def send_text_confirmed(self, text: str, *, kind: str, symbol: str | None, level: str, record_timeout: float = 3.0) -> bool:
            sent_pushes.append({"text": text, "kind": kind, "symbol": symbol, "level": level})
            return True

    holding_list: list[WebAstroCard] = []
    ambush_list: list[WebAstroCard] = [
        _make_web_card("c-amb", "BURN", open_pct=1.5, close_pct=0.5, funding_a=0.35, funding_b=0.0, interval_a=1, interval_b=1),
    ]

    class FakeWebSvc:
        async def project_holding_cards_for_guardian(self):
            all_st = {c.id: (c.name, c.status, c.holding) for c in [*holding_list, *ambush_list]}
            return list(holding_list), {c.id: {"id": c.id, "name": c.name, "aExPosition": "10", "bExPosition": "10"} for c in holding_list}, all_st

        async def project_ambush_open_cards_for_guardian(self):
            return list(ambush_list), {}

    class FakeSampler:
        index_component_provider = None
        arb_sentinel_service = None
        seen_overrides: list[int | None] = []

        async def resolve_legs_batch(self, reqs, *, max_fetches_override: int | None = None):
            self.seen_overrides.append(max_fetches_override)
            return [_ok_profile("gate" if i % 2 == 0 else "binance", {"binance": 50.0, "okx": 50.0}) for i in range(len(reqs))]

    fake_div = SimpleNamespace(evaluate_route=lambda *a, **kw: DividendGuardResult(triggered=False))
    state = SimpleNamespace(
        web_astro_card_service=FakeWebSvc(),
        feishu_notifier=FakeNotifier(),
        dividend_context=fake_div,
        delisting_context=None,
        event_intel_reader=None,
        snapshot_store=None,
    )
    svc = PositionGuardianService(
        app_state=state,
        shared_constituent_sampler=FakeSampler(),  # type: ignore[arg-type]
        enabled=True,
        push_enabled=True,
        now_fn=lambda: now_clock[0],
        mono_fn=lambda: mono_clock[0],
    )
    svc._cooldowns_restored = True

    # Tick 1: A4 首次命中（4h eat = 1.40% >= red_th 0.90%）-> 必须等待第 2 拍确认，不推送且不乱挂红胶囊
    await svc.run_once()
    assert len(sent_pushes) == 0
    assert "c-amb" in svc._ambush_alert_states
    assert "c-amb" not in svc._alert_states

    # Tick 2: A4 连续第 2 拍命中 -> 确认并推送 1 条 urgent [埋伏卡预警]，且跨拍不被持仓回收循环清除
    mono_clock[0] += 15.0
    await svc.run_once()
    assert len(sent_pushes) == 1
    assert sent_pushes[0]["level"] == "urgent"
    assert "[埋伏卡预警]" in sent_pushes[0]["text"]
    assert "[A4_FUNDING_BURN]" in sent_pushes[0]["text"]
    _assert_no_forbidden_close_words(sent_pushes[0]["text"])
    badge = svc.get_badge("c-amb")
    assert badge is not None and badge.verdict == "WATCH_REDUCE" and badge.severity == "red"
    assert badge.watch_role == "ambush_open" and badge.ambush_rule == "A4_FUNDING_BURN"

    # Tick 3 & 4: 仍在冷却内（3600s），状态不被持仓循环误清，无推送风暴
    for _ in range(3):
        mono_clock[0] += 15.0
        await svc.run_once()
    assert len(sent_pushes) == 1
    assert "c-amb" in svc._ambush_alert_states

    # 空仓转持仓：c-amb 变成 holding=True 并出现下架硬事件 -> ambush 状态立即 pop，持仓首条告警不被吞！
    ambush_list.clear()
    holding_card = _make_web_card("c-amb", "BURN", holding=True, open_pct=1.5, close_pct=0.5, funding_a=0.35, funding_b=0.0, interval_a=1, interval_b=1)
    holding_list.append(holding_card)
    state.event_intel_reader = SimpleNamespace(
        configured=True,
        get_symbol_context=lambda *a, **kw: SimpleNamespace(
            stale=False,
            stale_age_seconds=1.0,
            red_flags=[
                SimpleNamespace(
                    code="DEPEG_FREEZE",
                    severity="hard",
                    title="脱锚冻结",
                    detail="锚定冻结",
                    venue="gate",
                    expires_at_ms=None,
                )
            ],
        ),
    )
    mono_clock[0] += 15.0
    await svc.run_once()
    assert "c-amb" not in svc._ambush_alert_states
    assert "c-amb" in svc._alert_states
    assert len(sent_pushes) == 2
    assert "[持仓保镖]" in sent_pushes[1]["text"]

    # G-14: 重启冷却恢复：[埋伏卡预警] 进 _ambush_alert_states，[持仓保镖] 进 _alert_states，互不污染
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await db.execute(
            """
            CREATE TABLE mobile_alert_events (
                created_at REAL, kind TEXT, level TEXT, title TEXT, card_name TEXT
            )
            """
        )
        ts_now = now_clock[0].timestamp()
        await db.execute(
            "INSERT INTO mobile_alert_events VALUES (?, ?, ?, ?, ?)",
            (ts_now - 600, "card_control", "urgent", "🚨 [埋伏卡预警] SOL 空仓埋伏卡命中硬雷 [A1_DELIST]", "SOL"),
        )
        await db.execute(
            "INSERT INTO mobile_alert_events VALUES (?, ?, ?, ?, ?)",
            (ts_now - 300, "card_control", "urgent", "🚨 [持仓保镖] BTC 建议立即平仓 [R3]", "BTC"),
        )
        await db.commit()
        svc2 = PositionGuardianService(
            app_state=SimpleNamespace(db=db),
            shared_constituent_sampler=FakeSampler(),  # type: ignore[arg-type]
            now_fn=lambda: now_clock[0],
            mono_fn=lambda: mono_clock[0],
        )
        restored = await svc2.restore_cooldowns_from_db()
        assert restored == 2
        assert "__restored__:SOL" in svc2._ambush_alert_states
        assert "__restored__:SOL" not in svc2._alert_states
        assert "__restored__:BTC" in svc2._alert_states
        assert "__restored__:BTC" not in svc2._ambush_alert_states


def test_g15_holding_badge_json_only_adds_default_fields() -> None:
    out = evaluate_position_guardian(
        GuardianEvalInput(
            card_id="h1",
            card_name="ETH",
            pair_type="FF",
            ratio_mode=False,
            buy_ex="gate",
            sell_ex="binance",
            symbol_a="ETHUSDT",
            symbol_b="ETHUSDT",
            raw_symbol_a="ETH_USDT",
            raw_symbol_b="ETHUSDT",
            dex_a=None,
            dex_b=None,
            status=True,
            disable_open=False,
            disable_close=False,
            holding=True,
            qty_a=1.0,
            qty_b=1.0,
            avg_open_a=3000.0,
            avg_open_b=3030.0,
            leg_a_notional=3000.0,
            leg_b_notional=3030.0,
            close_spread_now=0.5,
            real_open_spread=1.0,
            open_condition_pct=1.0,
            close_condition_pct=0.2,
            book_width_pct=0.05,
            stale=False,
            snapshot_age_s=2.0,
            funding_rate_a=0.01,
            funding_interval_h_a=8.0,
            funding_rate_b=0.01,
            funding_interval_h_b=8.0,
            leg_a_constituents=_ok_profile("gate", {"binance": 50.0, "okx": 50.0}),
            leg_b_constituents=_ok_profile("binance", {"binance": 50.0, "okx": 50.0}),
            now=_now(),
        )
    )
    badge = out.to_badge()
    assert isinstance(badge, WebAstroGuardianBadge)
    dumped = badge.model_dump()
    assert dumped["watch_role"] == "holding"
    assert dumped["ambush_rule"] == ""


@pytest.mark.asyncio
async def test_p1_3_ambush_exception_does_not_block_or_drop_holding_report_and_push() -> None:
    """Opus P1-3 回归：埋伏阶段异常绝不能影响或延迟当拍持仓报告发布与持仓推送。"""
    now_dt = _now()
    events: list[str] = []

    class RecordingNotifier:
        can_send_text = True

        async def send_text_confirmed(self, text: str, *, kind: str, symbol: str | None, level: str, record_timeout: float = 3.0) -> bool:
            events.append(f"push:{text[:24]}")
            return True

    holding_card = _make_web_card("h-btc", "BTC", holding=True, open_pct=1.0, close_pct=0.2)

    class ExplodingAmbushWebSvc:
        async def project_holding_cards_for_guardian(self):
            return [holding_card], {"h-btc": {"id": "h-btc", "name": "BTC", "aExPosition": "1", "bExPosition": "1"}}, {"h-btc": ("BTC", True, True)}

        async def project_ambush_open_cards_for_guardian(self):
            events.append("ambush_called")
            raise RuntimeError("simulated ambush projection crash")

    class ZeroRestSampler:
        index_component_provider = None
        arb_sentinel_service = None

        async def resolve_legs_batch(self, reqs, *, max_fetches_override: int | None = None):
            return [_ok_profile("gate" if i % 2 == 0 else "binance", {"binance": 50.0, "okx": 50.0}) for i in range(len(reqs))]

    state = SimpleNamespace(
        web_astro_card_service=ExplodingAmbushWebSvc(),
        feishu_notifier=RecordingNotifier(),
        dividend_context=SimpleNamespace(evaluate_route=lambda *a, **kw: DividendGuardResult(triggered=False)),
        delisting_context=None,
        event_intel_reader=SimpleNamespace(
            configured=True,
            get_symbol_context=lambda *a, **kw: SimpleNamespace(
                stale=False,
                stale_age_seconds=1.0,
                red_flags=[
                    SimpleNamespace(
                        code="DEPEG_FREEZE",
                        severity="hard",
                        title="脱锚冻结",
                        detail="锚定冻结",
                        venue="gate",
                        expires_at_ms=None,
                    )
                ],
            ),
        ),
        snapshot_store=None,
    )
    svc = PositionGuardianService(
        app_state=state,
        shared_constituent_sampler=ZeroRestSampler(),  # type: ignore[arg-type]
        enabled=True,
        push_enabled=True,
        now_fn=lambda: now_dt,
        mono_fn=lambda: 1000.0,
    )
    svc._cooldowns_restored = True

    ok = await svc.run_once()
    assert ok is True
    # 持仓报告已发布且持仓推送排在埋伏调用之前送达
    assert svc.get_badge("h-btc") is not None
    assert svc.get_badge("h-btc").watch_role == "holding"
    assert len(events) >= 2
    assert events[0].startswith("push:🚨 [持仓保镖]")
    assert events[1] == "ambush_called"


@pytest.mark.asyncio
async def test_p2_3_shared_sampler_zero_external_rest_when_max_fetches_zero() -> None:
    """Opus P2-3 回归：max_fetches_override=0 时只读缓存/哨兵，绝不触发外部 REST 补拉。"""
    from app.models.market import MarketSnapshot, MarketType
    from app.services.shared_constituent_sampler import SharedConstituentSampler

    fetch_calls = 0

    class CountingProvider:
        async def fetch_weights(self, *args, **kwargs):
            nonlocal fetch_calls
            fetch_calls += 1
            return {"binance": 100.0}

    sampler = SharedConstituentSampler()
    sampler._providers_by_exchange = lambda: {"gate": CountingProvider()}  # type: ignore[method-assign]
    mkt = MarketSnapshot(
        exchange="gate",
        symbol="SOLUSDT",
        base="SOL",
        raw_symbol="SOL_USDT",
        market_type=MarketType.FUTURE,
        bid=100.0,
        ask=100.1,
        timestamp=_now(),
    )
    res = await sampler.resolve_legs_batch(
        [("gate", "SOLUSDT", MarketType.FUTURE, None, "SOL_USDT", mkt)],
        max_fetches_override=0,
    )
    assert fetch_calls == 0
    assert len(res) == 1
    assert res[0].status == "missing_or_stale"
