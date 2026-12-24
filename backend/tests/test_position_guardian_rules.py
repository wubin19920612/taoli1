"""G1：持仓事件保镖（Position Guardian）确定性规则引擎、状态机与重启恢复全分支单测。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.db.database import connect_database
from app.db.repositories import MobileAlertRepository
from app.db.schema import initialize_schema
from app.models.market import MarketSnapshot, MarketType
from app.models.web_astro_cards import WebAstroCard, WebAstroCardRiskMetrics
from app.services.arb_sentinel import ArbSentinelService, SymbolSentinelState
from app.services.guardian_rules import (
    AnnouncementInput,
    DwVenueInput,
    EventIntelFlagInput,
    GuardianEvalInput,
    canonical_venue,
    compute_recommended_slippage_buffer,
    evaluate_position_guardian,
)
from app.services.position_guardian import (
    INCOMPLETE_PERSIST_SECONDS,
    PositionGuardianService,
)
from app.services.shared_constituent_sampler import (
    LegConstituentProfile,
    SharedConstituentSampler,
    build_leg_constituent_profile,
)


def _ok_prof(ex: str, weights: dict[str, float], age_s: float = 5.0) -> LegConstituentProfile:
    return build_leg_constituent_profile(ex, weights, observed_age_s=age_s, status="ok", source_origin="test")


def _base_input(**overrides) -> GuardianEvalInput:
    defaults = dict(
        card_id="card-init-1",
        card_name="INIT-FF",
        pair_type="FF",
        ratio_mode=False,
        buy_ex="gc-binance",
        sell_ex="gc-gate",
        symbol_a="INITUSDT",
        symbol_b="INITUSDT",
        raw_symbol_a="INITUSDT",
        raw_symbol_b="INIT_USDT",
        dex_a=None,
        dex_b=None,
        status=True,
        disable_open=False,
        disable_close=False,
        holding=True,
        qty_a=10000.0,
        qty_b=10000.0,
        avg_open_a=0.60,
        avg_open_b=0.606,
        leg_a_notional=6000.0,
        leg_b_notional=6000.0,
        close_spread_now=1.0,
        real_open_spread=1.0,
        open_condition_pct=1.0,
        close_condition_pct=0.2,
        book_width_pct=0.3,
        stale=False,
        snapshot_age_s=2.0,
        funding_rate_a=0.0,
        funding_interval_h_a=4.0,
        funding_rate_b=0.01,
        funding_interval_h_b=4.0,
        leg_a_constituents=_ok_prof("binance", {"binance": 40.0, "okx": 30.0, "gate": 30.0}),
        leg_b_constituents=_ok_prof("gate", {"binance": 40.0, "okx": 30.0, "gate": 30.0}),
        now=datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC),
    )
    defaults.update(overrides)
    return GuardianEvalInput(**defaults)


def test_init_golden_replay_and_ab_mirror_inversion() -> None:
    """INIT 2026-12-24 黄金回放（必中 R1-A + R2-A + fast_pass_red）+ A/B 镜像反演。"""
    bn_lpp = _ok_prof("binance", {"binance_future": 100.0})
    gate_zeroed = _ok_prof(
        "gate",
        {"binance_future": 0.0, "bitget_future": 0.0, "gate": 60.0, "okx": 40.0},
    )
    init_inp = _base_input(
        close_spread_now=11.6,
        real_open_spread=1.0,
        funding_rate_a=0.0,
        funding_interval_h_a=4.0,
        funding_rate_b=-0.55,
        funding_interval_h_b=4.0,
        leg_a_constituents=bn_lpp,
        leg_b_constituents=gate_zeroed,
    )
    out = evaluate_position_guardian(init_inp)
    assert out.verdict == "EXIT_NOW"
    assert out.severity == "red"
    assert out.anchor_severed is True
    assert out.fast_pass_red is True
    assert out.accounting.adverse_dev_pct == pytest.approx(10.6, abs=1e-4)
    assert out.accounting.f24_pct == pytest.approx(-3.3, abs=1e-4)
    assert out.accounting.bleed_24h_usdt == pytest.approx(-198.0, abs=0.5)
    rule_codes = {e.rule_code for e in out.evidences if e.severity == "red"}
    assert "R1-A" in rule_codes
    assert "R2-A" in rule_codes

    # A/B 镜像反演：Long Gate / Short Binance，价差 -11.6%（顺风），F24=+3.3%（收息）→ 仅 R1-B 🟡（可借顺风止盈），绝不误报 🔴
    mirror_inp = _base_input(
        buy_ex="gc-gate",
        sell_ex="gc-binance",
        raw_symbol_a="INIT_USDT",
        raw_symbol_b="INITUSDT",
        close_spread_now=-11.6,
        real_open_spread=-1.0,
        funding_rate_a=-0.55,
        funding_interval_h_a=4.0,
        funding_rate_b=0.0,
        funding_interval_h_b=4.0,
        leg_a_constituents=gate_zeroed,
        leg_b_constituents=bn_lpp,
    )
    m_out = evaluate_position_guardian(mirror_inp)
    assert m_out.verdict == "WATCH_REDUCE"
    assert m_out.severity == "yellow"
    assert m_out.fast_pass_red is False
    assert m_out.accounting.f24_pct == pytest.approx(3.3, abs=1e-4)
    assert any(e.rule_code == "R1-B" and "可借顺风止盈" in e.detail for e in m_out.evidences)
    assert not any(e.severity == "red" for e in m_out.evidences)


def test_r2_funding_mirror_and_8h_interval_acceleration() -> None:
    """R2 双向镜像反演 + 付费腿 8h 内缩频折算。"""
    # 无断锚但纯资费流血 -3.3%/24h -> R2-A 🔴
    bleed = evaluate_position_guardian(
        _base_input(funding_rate_a=0.0, funding_rate_b=-0.55, funding_interval_h_b=4.0)
    )
    assert bleed.verdict == "EXIT_NOW"
    assert any(e.rule_code == "R2-A" for e in bleed.evidences)

    # 镜像：多头吃负费率 -> +3.3%/24h -> R2-C 🟢 FAVORABLE_HOLD
    earn = evaluate_position_guardian(
        _base_input(funding_rate_a=-0.55, funding_interval_h_a=4.0, funding_rate_b=0.0)
    )
    assert earn.verdict == "FAVORABLE_HOLD"
    assert any(e.rule_code == "R2-C" for e in earn.evidences)

    # 付费腿 B 实时 -0.3%/4h (F24=-1.8%？改为 -0.1%/4h -> 实时 F24=-0.6% 仅 🟡，但 8h 内缩至 1h -> F24=-2.4% 升 🔴)
    accel = evaluate_position_guardian(
        _base_input(
            funding_rate_a=0.0,
            funding_rate_b=-0.10,
            funding_interval_h_b=4.0,
            interval_transition_b_phase="ESCALATING",
            interval_transition_b_target_h=1,
            interval_transition_b_within_8h=True,
        )
    )
    assert accel.verdict == "EXIT_NOW"
    assert accel.accounting.f24_pct == pytest.approx(-2.4, abs=1e-4)


def test_gc_wide_spread_does_not_false_red_without_second_key() -> None:
    """gc-* 宽价差常态卡（实开 +4.5%，现 +5.2%，adverse_dev=+0.7% < 2%）断锚仅 🟡 不误炸 🔴。"""
    out = evaluate_position_guardian(
        _base_input(
            close_spread_now=5.2,
            real_open_spread=4.5,
            funding_rate_a=0.0,
            funding_rate_b=0.01,
            leg_a_constituents=_ok_prof("binance", {"binance_future": 100.0}),
        )
    )
    assert out.anchor_severed is True
    assert out.verdict == "WATCH_REDUCE"
    assert not any(e.severity == "red" for e in out.evidences)


def test_r4_four_directional_corridors_mirror_and_live_refutation() -> None:
    """R4 四向充提效应 + A/B 镜像反演 + R4-⑤ 实时 API 验真降级。"""
    now = datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC)

    # R4-①: B 充币关 + B 偏贵 +3%，adverse_dev=+0.5% -> 🟡；adverse_dev=+2.5% -> 🔴
    r4_1_y = evaluate_position_guardian(
        _base_input(
            close_spread_now=3.0,
            real_open_spread=2.5,
            dw_b=DwVenueInput("gate", "ok", "disabled", "enabled"),
        )
    )
    assert r4_1_y.verdict == "WATCH_REDUCE"
    r4_1_r = evaluate_position_guardian(
        _base_input(
            close_spread_now=3.5,
            real_open_spread=1.0,
            dw_b=DwVenueInput("gate", "ok", "disabled", "enabled"),
        )
    )
    assert r4_1_r.verdict == "EXIT_NOW"

    # R4-②: SF 卡 A(现货) 提币关 + A 偏贱 (close_spread_now=+3.0%) + adverse_dev=+2.2% -> 🔴
    r4_2 = evaluate_position_guardian(
        _base_input(
            pair_type="SF",
            close_spread_now=3.0,
            real_open_spread=0.8,
            leg_a_constituents=LegConstituentProfile("binance", "exempt_spot", source_origin="exempt"),
            leg_b_constituents=_ok_prof("gate", {"binance": 50.0, "gate": 50.0}),
            dw_a=DwVenueInput("binance", "ok", "enabled", "disabled"),
        )
    )
    assert r4_2.verdict == "EXIT_NOW"
    assert any(e.rule_code == "R4" and e.severity == "red" for e in r4_2.evidences)

    # R4-③ vs R4-④ 镜像反演：同一所 Gate 偏贵 4% 时恢复充币
    # Long BN / Short Gate (+4%): 🟢 FAVORABLE_HOLD
    r4_3 = evaluate_position_guardian(
        _base_input(
            close_spread_now=4.0,
            real_open_spread=4.0,
            dw_b=DwVenueInput("gate", "ok", "enabled", "enabled", deposit_just_resumed=True),
        )
    )
    assert r4_3.verdict == "FAVORABLE_HOLD"
    assert any(e.rule_code == "R4" and e.severity == "green" for e in r4_3.evidences)

    # 镜像 Long Gate / Short BN (-4%): 🔴 EXIT_NOW + 单拍直通
    r4_4 = evaluate_position_guardian(
        _base_input(
            buy_ex="gc-gate",
            sell_ex="gc-binance",
            close_spread_now=-4.0,
            real_open_spread=-4.0,
            dw_a=DwVenueInput("gate", "ok", "enabled", "enabled", deposit_just_resumed=True),
        )
    )
    assert r4_4.verdict == "EXIT_NOW"
    assert r4_4.fast_pass_red is True
    assert any(e.rule_code == "R4" and e.severity == "red" for e in r4_4.evidences)

    # R4-⑤: 公告 >6h 前暂停充币，但实时 API 确认已恢复 -> 降为历史参考（不报警）
    old_ann = AnnouncementInput(
        id="ann-corridor-1",
        exchange="gate",
        kind="other",
        title="Gate Suspends INITUSDT Deposits for Wallet Maintenance",
        symbols=("INITUSDT",),
        published_at=now - timedelta(hours=8),
    )
    r4_5 = evaluate_position_guardian(
        _base_input(
            close_spread_now=3.5,
            real_open_spread=1.0,
            dw_b=DwVenueInput("gate", "ok", "enabled", "enabled"),
            announcements=(old_ann,),
            now=now,
        )
    )
    assert r4_5.verdict == "NEUTRAL_HOLD"
    assert any(e.rule_code == "R4-HIST" and e.severity == "info" for e in r4_5.evidences)


def test_r0_fail_closed_and_non_critical_degradation() -> None:
    """R0 Fail-Closed：关键源缺失绝不输出 🟢/中性，已有 🔴/🟡 保留并标 data_degraded；非关键源不阻 🟢。"""
    # 1) CEX 永续腿成分缺失 >120s，本应 🟢 的顺风卡必须输出 DATA_INCOMPLETE
    stale_comp = evaluate_position_guardian(
        _base_input(
            funding_rate_a=-0.20,
            funding_interval_h_a=4.0,
            funding_rate_b=0.0,
            leg_b_constituents=LegConstituentProfile("gate", "missing_or_stale", observed_age_s=180.0),
        )
    )
    assert stale_comp.verdict == "DATA_INCOMPLETE"
    assert stale_comp.data_degraded is True

    # 2) HL / 现货 / unsupported_404 豁免，不阻 🟢
    exempt_ok = evaluate_position_guardian(
        _base_input(
            sell_ex="hyperliquid",
            funding_rate_a=-0.20,
            funding_interval_h_a=4.0,
            funding_rate_b=0.0,
            leg_b_constituents=LegConstituentProfile("hyperliquid", "exempt_hl"),
            event_intel_configured=True,
            event_intel_stale=True,  # non-critical
            announcements_age_s=300.0,  # non-critical
            dw_stale=True,  # non-critical
        )
    )
    assert exempt_ok.verdict == "FAVORABLE_HOLD"
    assert exempt_ok.data_degraded is False
    assert len(exempt_ok.degraded_reasons) >= 2

    # 3) 关键源缺失但已命中 🔴（资费严重流血）-> 保留 🔴 并标 data_degraded=True
    keep_red = evaluate_position_guardian(
        _base_input(
            funding_rate_a=0.0,
            funding_rate_b=-0.60,
            funding_interval_h_b=4.0,
            leg_b_constituents=LegConstituentProfile("gate", "missing_or_stale", observed_age_s=200.0),
        )
    )
    assert keep_red.verdict == "EXIT_NOW"
    assert keep_red.data_degraded is True


def test_r3_d3_anti_collision_noise_dedup_and_fr_heterogeneous_card() -> None:
    """R3（D3 远期下架直判 🔴）、撞币 BASE_ONLY 封顶 🟡、噪声滤除、双源去重、FR 异名卡各腿匹配。"""
    now = datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC)

    # 1) D3=①：14 天后生效的合约下架公告一律直判 🔴 + fast_pass_red
    far_delist = AnnouncementInput(
        id="ann-del-14d",
        exchange="gate",
        kind="delisting",
        title="Gate Will Delist INITUSDT Perpetual Futures Contract",
        symbols=("INITUSDT",),
        market_type="futures",
        published_at=now - timedelta(hours=2),
        event_time=now + timedelta(days=14),
        url="https://gate.io/ann/1",
    )
    out_d3 = evaluate_position_guardian(_base_input(announcements=(far_delist,), now=now))
    assert out_d3.verdict == "EXIT_NOW"
    assert out_d3.fast_pass_red is True
    assert any(e.rule_code == "R3" and e.severity == "red" for e in out_d3.evidences)

    # 2) 短词黑名单 AI 无合约语境词 -> BASE_ONLY 封顶 🟡，绝不误炸 🔴
    amb_ann = AnnouncementInput(
        id="ann-ai-amb",
        exchange="gate",
        kind="delisting",
        title="Gate removes AI themed tool",
        symbols=(),
        published_at=now - timedelta(hours=1),
    )
    out_ai = evaluate_position_guardian(
        _base_input(
            card_name="AI-FF",
            symbol_a="AIUSDT",
            symbol_b="AIUSDT",
            raw_symbol_a="AIUSDT",
            raw_symbol_b="AI_USDT",
            announcements=(amb_ann,),
            now=now,
        )
    )
    assert out_ai.verdict == "WATCH_REDUCE"
    assert not any(e.severity == "red" for e in out_ai.evidences)

    # 3) 活动 / 暂缓下架 / 杠杆代币 / 币本位 -> 全部屏蔽
    noise_anns = (
        AnnouncementInput(id="n1", exchange="gate", kind="delisting", title="Gate Postpones Delisting of INITUSDT Perpetual", symbols=("INITUSDT",), published_at=now),
        AnnouncementInput(id="n2", exchange="gate", kind="delisting", title="Gate Delists INIT3L Leveraged Token ETF", symbols=("INIT3L",), published_at=now),
        AnnouncementInput(id="n3", exchange="gate", kind="delisting", title="Gate Delists INITUSD Coin-Margined Inverse Perpetual", symbols=("INITUSD",), published_at=now),
        AnnouncementInput(id="n4", exchange="gate", kind="other", title="INITUSDT Trading Competition Share 50,000 USDT Prize Pool", symbols=("INITUSDT",), published_at=now),
    )
    out_clean = evaluate_position_guardian(_base_input(announcements=noise_anns, now=now))
    assert out_clean.verdict == "NEUTRAL_HOLD"

    # 4) FR 异名卡（ETH/BTC）：B 腿 BTC 遭下架命中 SHORT_LEG 🔴，且不因 ETH≠BTC 报断锚
    btc_delist = AnnouncementInput(
        id="ann-btc-del",
        exchange="gate",
        kind="delisting",
        title="Gate Will Delist BTCUSDT Perpetual Contract",
        symbols=("BTCUSDT",),
        market_type="futures",
        published_at=now - timedelta(hours=1),
    )
    out_fr = evaluate_position_guardian(
        _base_input(
            card_name="ETH-BTC-FR",
            pair_type="FR",
            ratio_mode=True,
            symbol_a="ETHUSDT",
            symbol_b="BTCUSDT",
            raw_symbol_a="ETHUSDT",
            raw_symbol_b="BTC_USDT",
            leg_a_constituents=_ok_prof("binance", {"binance": 50.0, "coinbase": 50.0}),
            leg_b_constituents=_ok_prof("gate", {"okx": 50.0, "kraken": 50.0}),
            announcements=(btc_delist,),
            now=now,
        )
    )
    assert out_fr.anchor_severed is False  # FR 异名卡不做同标的重叠度断锚
    assert out_fr.verdict == "EXIT_NOW"
    assert any(e.rule_code == "R3" and e.hit_scope == "SHORT_LEG" for e in out_fr.evidences)

    # 5) 双源去重：Event-Intel + 公告命中同一 venue/base/funding_rule 合并为 event_intel+announcement
    ei_flag = EventIntelFlagInput(
        code="FUNDING_CAP_CHANGE",
        severity="warning",
        title="Gate 费率上限变更",
        detail="Gate 将 INIT 费率上限扩至 ±2%",
        venue="gate",
        asset="INIT",
    )
    ann_fr = AnnouncementInput(
        id="ann-fr-1",
        exchange="gate",
        kind="other",
        title="Gate Adjusts Funding Rate Cap for INITUSDT Perpetual",
        symbols=("INITUSDT",),
        published_at=now - timedelta(hours=1),
        url="https://gate.io/ann/fr",
    )
    out_dedup = evaluate_position_guardian(
        _base_input(
            funding_rate_b=-0.05,  # B 为付费腿
            event_intel_configured=True,
            event_intel_flags=(ei_flag,),
            announcements=(ann_fr,),
            now=now,
        )
    )
    fr_evs = [e for e in out_dedup.evidences if e.dedup_key == "gate|INIT|funding_rule"]
    assert len(fr_evs) == 1
    assert fr_evs[0].source == "event_intel+announcement"
    assert fr_evs[0].url == "https://gate.io/ann/fr"


def test_r5_liq_no_double_push_and_imbalance_streak() -> None:
    """R5 LiqRisk 仅展示不重复推送；单腿归零 🔴；名义失衡首拍 🟡、连 2 拍 🔴。"""
    liq_only = evaluate_position_guardian(_base_input(liq_level="danger", worst_liq_dist_pct=3.5))
    assert liq_only.verdict == "EXIT_NOW"
    assert liq_only.pushable_verdict == "NEUTRAL_HOLD"  # 不触发 Guardian 推送，防与 LiqRisk 双响

    single_leg = evaluate_position_guardian(_base_input(qty_a=100.0, qty_b=0.0, leg_b_notional=0.0))
    assert single_leg.verdict == "EXIT_NOW"
    assert single_leg.pushable_verdict == "EXIT_NOW"

    imb_1 = evaluate_position_guardian(_base_input(leg_a_notional=6000.0, leg_b_notional=4000.0, imbalance_streak=0))
    assert imb_1.verdict == "WATCH_REDUCE"
    imb_2 = evaluate_position_guardian(_base_input(leg_a_notional=6000.0, leg_b_notional=4000.0, imbalance_streak=1))
    assert imb_2.verdict == "EXIT_NOW"


@pytest.mark.asyncio
async def test_guardian_state_machine_push_routing_and_restart_cooldown_restore() -> None:
    """状态机：单拍直通、2 拍确认、900s 冷却 + 3% 恶化穿透、10m DATA_INCOMPLETE、PingDeck 路由与重启冷却恢复。"""
    db = await connect_database(":memory:", uri=False)
    try:
        await initialize_schema(db)
        mobile_repo = MobileAlertRepository(db)
        now_box = [datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC)]
        mono_box = [10_000.0]

        sent: list[dict] = []

        class _StubNotifier:
            can_send_text = True

            async def send_text_confirmed(self, text: str, *, kind=None, symbol=None, level="normal", record_timeout=3.0) -> bool:
                sent.append({"text": text, "kind": kind, "symbol": symbol, "level": level})
                title = text.splitlines()[0]
                await mobile_repo.record(kind=kind or "price_watch", title=title, body=text, level=level, symbol=symbol)
                return True

        # 预先写入一条 120s 前的 [持仓保镖] 重启前告警记录
        await db.execute(
            "INSERT INTO mobile_alert_events(created_at, kind, title, body, level, symbol, card_name) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                now_box[0].timestamp() - 120.0,
                "card_control",
                "🚨 [持仓保镖] RESTART-CARD 建议立即平仓 [R2-A]",
                "body",
                "urgent",
                "BTCUSDT",
                "RESTART-CARD",
            ),
        )
        await db.commit()

        state = SimpleNamespace(
            db=db,
            mobile_alert_repo=mobile_repo,
            feishu_notifier=_StubNotifier(),
        )
        svc = PositionGuardianService(
            app_state=state,
            enabled=True,
            push_enabled=True,
            now_fn=lambda: now_box[0],
            mono_fn=lambda: mono_box[0],
        )
        restored = await svc.restore_cooldowns_from_db()
        assert restored == 1

        # 1) 验证 RESTART-CARD 在冷却期内不会立即重推（防重启风暴）
        card_restart = WebAstroCard(id="c-restart", name="RESTART-CARD", buy_ex="gc-binance", sell_ex="gc-gate", holding=True, qty_a=1.0, qty_b=1.0)
        st_r = svc._get_or_create_alert_state("c-restart", "RESTART-CARD", mono_box[0])
        out_r2 = evaluate_position_guardian(_base_input(card_id="c-restart", card_name="RESTART-CARD", funding_rate_b=-0.55, funding_interval_h_b=4.0))
        # 连 2 拍，由于重启前 120s 已推过且未过 900s 冷却，被抑制
        assert svc._step_card_push_state(out_r2, card_restart, st_r, mono_box[0]) is None
        assert svc._step_card_push_state(out_r2, card_restart, st_r, mono_box[0] + 15.0) is None

        # 2) 验证新卡单拍直通（R1-A adverse_dev=10.6%）走 card_control + urgent + <=4 行 KV
        card_init = WebAstroCard(id="c-init", name="INIT-FF", buy_ex="gc-binance", sell_ex="gc-gate", symbol_a="INITUSDT", holding=True, qty_a=100.0, qty_b=100.0)
        st_i = svc._get_or_create_alert_state("c-init", "INIT-FF", mono_box[0])
        out_init = evaluate_position_guardian(
            _base_input(
                card_id="c-init",
                close_spread_now=11.6,
                real_open_spread=1.0,
                funding_rate_b=-0.55,
                leg_a_constituents=_ok_prof("binance", {"binance_future": 100.0}),
            )
        )
        push1 = svc._step_card_push_state(out_init, card_init, st_i, mono_box[0])
        assert push1 is not None
        assert push1.kind == "card_control" and push1.level == "urgent"
        assert await svc._deliver_pushes([push1]) == 1
        assert len(sent[-1]["text"].splitlines()) <= 5  # 1 标题 + <=4 行 KV

        # 3) 冷却内同主因小波动被抑制，但再恶化 >=3% 立即穿透冷却
        out_init_same = evaluate_position_guardian(
            _base_input(
                card_id="c-init",
                close_spread_now=12.5,
                real_open_spread=1.0,
                funding_rate_b=-0.55,
                leg_a_constituents=_ok_prof("binance", {"binance_future": 100.0}),
            )
        )
        assert svc._step_card_push_state(out_init_same, card_init, st_i, mono_box[0] + 60.0) is None

        out_init_worse = evaluate_position_guardian(
            _base_input(
                card_id="c-init",
                close_spread_now=15.0,  # +3.4% 恶化突破 3.0% 穿透线
                real_open_spread=1.0,
                funding_rate_b=-0.55,
                leg_a_constituents=_ok_prof("binance", {"binance_future": 100.0}),
            )
        )
        push_break = svc._step_card_push_state(out_init_worse, card_init, st_i, mono_box[0] + 75.0)
        assert push_break is not None and push_break.kind == "card_control"

        # 4) DATA_INCOMPLETE 持续 <10m 不推，>=10m 推 1 次 price_watch+normal，6h 内不再推
        card_inc = WebAstroCard(id="c-inc", name="INC-FF", buy_ex="binance", sell_ex="gate", holding=True, qty_a=10.0, qty_b=10.0)
        st_inc = svc._get_or_create_alert_state("c-inc", "INC-FF", mono_box[0])
        out_inc = evaluate_position_guardian(
            _base_input(
                card_id="c-inc",
                card_name="INC-FF",
                leg_b_constituents=LegConstituentProfile("gate", "missing_or_stale", observed_age_s=200.0),
            )
        )
        assert svc._step_card_push_state(out_inc, card_inc, st_inc, mono_box[0]) is None
        assert svc._step_card_push_state(out_inc, card_inc, st_inc, mono_box[0] + 300.0) is None
        push_inc = svc._step_card_push_state(out_inc, card_inc, st_inc, mono_box[0] + INCOMPLETE_PERSIST_SECONDS + 5.0)
        assert push_inc is not None and push_inc.kind == "price_watch" and push_inc.level == "normal"
        push_inc.commit()
        assert svc._step_card_push_state(out_inc, card_inc, st_inc, mono_box[0] + INCOMPLETE_PERSIST_SECONDS + 100.0) is None
    finally:
        await db.close()


def test_canonical_venue_and_slippage_buffer_helpers() -> None:
    assert canonical_venue("gc-binance") == ("binance", True)
    assert canonical_venue("gc-hl") == ("hyperliquid", True)
    assert canonical_venue("OKEx") == ("okx", False)
    assert compute_recommended_slippage_buffer(None) == (0.50, True)
    assert compute_recommended_slippage_buffer(0.0) == (0.25, False)
    assert compute_recommended_slippage_buffer(0.5) == (0.50, False)
    assert compute_recommended_slippage_buffer(5.0) == (1.50, False)
