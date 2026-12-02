import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI

from app.main import (
    _latest_signal_validation_failure,
    _run_alert_loop,
)
from app.models.alert import AlertEvent, AlertRule
from app.models.astro import AstroAlertActionResult
from app.models.market import MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.orderbook import DepthValidationResult
from app.models.settings import (
    AlertMessageTemplateSettings,
    AstroCardSettings,
    RiskSettings,
)
from app.services.alert_delivery_store import AlertDeliveryStore
from app.services.alert_engine import AlertEngine, AlertMatch
from app.services.alert_messages import build_alert_message
from app.services.opportunity_trade_availability import OpportunityTradeAvailabilityReport
from app.services.snapshot_store import SnapshotStore


def test_latest_signal_recheck_uses_favorable_funding_threshold() -> None:
    rule = AlertRule(name="FF funding", types=["FF"], min_open_spread_pct=1.0)
    latest = opportunity().model_copy(
        update={
            "open_spread_pct": 0.9,
            "fee_adjusted_open_pct": 0.75,
            "funding_rate_buy_pct": 0.01,
            "funding_rate_sell_pct": 0.04,
            "risk_labels": [],
        }
    )
    match = AlertMatch(rule, latest, [])

    assert _latest_signal_validation_failure(match, latest, RiskSettings(), datetime.now(UTC)) is None
    reversed_funding = latest.model_copy(
        update={"funding_rate_buy_pct": 0.05, "funding_rate_sell_pct": -0.01}
    )
    assert "1.000%" in (_latest_signal_validation_failure(match, reversed_funding, RiskSettings(), datetime.now(UTC)) or "")


def test_latest_signal_recheck_blocks_sf_when_funding_turns_negative() -> None:
    rule = AlertRule(name="SF funding", types=["SF"], min_open_spread_pct=0.5)
    initial = opportunity().model_copy(
        update={
            "type": OpportunityType.SF,
            "buy_market_type": MarketType.SPOT,
            "funding_rate_buy_pct": None,
            "funding_rate_sell_pct": 0.02,
            "net_funding_pct": 0.02,
        }
    )
    latest = initial.model_copy(
        update={"funding_rate_sell_pct": -0.02, "net_funding_pct": -0.02}
    )
    match = AlertMatch(rule, initial, [])

    assert _latest_signal_validation_failure(match, initial, RiskSettings(), datetime.now(UTC)) is None
    assert "资金费率已转负" in (
        _latest_signal_validation_failure(match, latest, RiskSettings(), datetime.now(UTC)) or ""
    )


def opportunity() -> Opportunity:
    return Opportunity(
        id="opp-1",
        type=OpportunityType.FF,
        symbol="BTCUSDT",
        buy_exchange="binance",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="okx",
        sell_market_type=MarketType.FUTURE,
        open_spread_pct=0.8,
        close_spread_pct=0.5,
        fee_adjusted_open_pct=0.6,
        spread_width_pct=0.3,
        buy_bid=99,
        buy_ask=100,
        sell_bid=100.8,
        sell_ask=101,
        buy_volume_24h_usdt=10_000_000,
        sell_volume_24h_usdt=12_000_000,
        funding_rate_buy_pct=0.01,
        funding_rate_sell_pct=-0.02,
        net_funding_pct=-0.03,
        mark_index_diff_buy_pct=0.01,
        mark_index_diff_sell_pct=0.02,
        risk_labels=[],
        last_seen_at=datetime.now(UTC),
    )


class FakeRuleRepo:
    def __init__(self, rules: list[AlertRule]):
        self.rules = rules

    async def list(self) -> list[AlertRule]:
        return self.rules


class FakeEventRepo:
    def __init__(self, stop_event: asyncio.Event):
        self.stop_event = stop_event
        self.events: list[AlertEvent] = []

    async def create(self, event: AlertEvent) -> AlertEvent:
        self.events.append(event)
        self.stop_event.set()
        return event


class CountingEventRepo:
    def __init__(self, stop_event: asyncio.Event, target_count: int):
        self.stop_event = stop_event
        self.target_count = target_count
        self.events: list[AlertEvent] = []

    async def create(self, event: AlertEvent) -> AlertEvent:
        self.events.append(event)
        if len(self.events) >= self.target_count:
            self.stop_event.set()
        return event


class FakeSettingsRepo:
    def __init__(
        self,
        astro_card_settings: AstroCardSettings | None = None,
        alert_template: AlertMessageTemplateSettings | None = None,
        risk_settings: RiskSettings | None = None,
    ):
        self.astro_card_settings = astro_card_settings
        self.alert_template = alert_template or AlertMessageTemplateSettings(format="detailed")
        self.risk_settings = risk_settings or RiskSettings()

    async def get_risk_settings(self) -> RiskSettings:
        return self.risk_settings

    async def get_alert_message_template(self) -> AlertMessageTemplateSettings:
        return self.alert_template

    async def find_astro_card_settings(self) -> AstroCardSettings | None:
        return self.astro_card_settings


class DeliveryRecordingEngine(AlertEngine):
    def __init__(self) -> None:
        super().__init__()
        self.delivery_statuses: list[str] = []

    def record_delivery_result(self, match: AlertMatch, status: str, **kwargs) -> None:
        super().record_delivery_result(match, status, **kwargs)
        self.delivery_statuses.append(status)


class FakeAlertEngine(DeliveryRecordingEngine):
    def __init__(self, match: AlertMatch):
        super().__init__()
        self.match = match
        self.seen_opportunity_ids: list[str] = []

    def evaluate(self, opportunities: list[Opportunity], rules: list[AlertRule], **kwargs) -> list[AlertMatch]:
        self.seen_opportunity_ids = [item.id for item in opportunities]
        return [self.match]


class EchoAlertEngine(DeliveryRecordingEngine):
    def __init__(self, rule: AlertRule):
        super().__init__()
        self.rule = rule
        self.seen_opportunity_ids: list[str] = []

    def evaluate(self, opportunities: list[Opportunity], rules: list[AlertRule], **kwargs) -> list[AlertMatch]:
        self.seen_opportunity_ids = [item.id for item in opportunities]
        return [AlertMatch(self.rule, opportunities[0], [])] if opportunities else []


class AllMatchesAlertEngine(DeliveryRecordingEngine):
    def __init__(self, rule: AlertRule):
        super().__init__()
        self.rule = rule
        self.seen_opportunity_ids: list[str] = []

    def evaluate(self, opportunities: list[Opportunity], rules: list[AlertRule], **kwargs) -> list[AlertMatch]:
        self.seen_opportunity_ids = [item.id for item in opportunities]
        return [AlertMatch(self.rule, item, []) for item in opportunities]


class FakeLimitedAlertEngine(DeliveryRecordingEngine):
    def __init__(self, matches: list[AlertMatch]):
        super().__init__()
        self.matches = matches

    def evaluate(self, opportunities: list[Opportunity], rules: list[AlertRule], **kwargs) -> list[AlertMatch]:
        return self.matches[:3]


class RevalidatingSnapshotStore:
    def __init__(self, first: Opportunity, latest: Opportunity):
        self.first = first
        self.latest = latest
        self.calls = 0

    def get_opportunities(self) -> list[Opportunity]:
        self.calls += 1
        return [self.first] if self.calls == 1 else [self.latest]


class FakeFeishuNotifier:
    def __init__(self):
        self.sent_texts: list[str | None] = []

    async def send_alert(self, *args, **kwargs) -> None:
        self.sent_texts.append(kwargs.get("prebuilt_text"))


class FailingFeishuNotifier:
    async def send_alert(self, *args, **kwargs) -> None:
        raise RuntimeError("Feishu unavailable")


class FakeAstroAlertService:
    def __init__(self):
        self.card_settings: AstroCardSettings | None = None
        self.calls: list[str] = []

    async def handle_alert(self, opportunity: Opportunity, *, card_settings_override=None) -> AstroAlertActionResult:
        self.calls.append(opportunity.id)
        return AstroAlertActionResult(
            enabled=True,
            status="created",
            action="add",
            message="已创建暂停卡片 BTC-BTC FR binance->okx，禁开=true",
            pair_name="BTC-BTC",
            pair_type="FR",
        )


class ExistingAstroAlertService(FakeAstroAlertService):
    async def handle_alert(self, opportunity: Opportunity, *, card_settings_override=None) -> AstroAlertActionResult:
        self.calls.append(opportunity.id)
        return AstroAlertActionResult(
            enabled=True,
            status="skipped",
            action="existing",
            message="已跳过，Astro 已存在卡片 BTC-BTC FR binance->okx",
            pair_name="BTC-BTC",
            pair_type="FR",
        )


class FakeOrderBookValidator:
    def __init__(self, result: DepthValidationResult):
        self.result = result
        self.calls: list[tuple[Opportunity, RiskSettings, AstroCardSettings | None, float | None]] = []

    async def validate(
        self,
        opportunity: Opportunity,
        risk_settings: RiskSettings,
        card_settings: AstroCardSettings | None = None,
        override_notional_usdt: float | None = None,
    ) -> DepthValidationResult:
        self.calls.append((opportunity, risk_settings, card_settings, override_notional_usdt))
        return self.result


class FailingAstroAlertService:
    async def handle_alert(self, opportunity: Opportunity, *, card_settings_override=None) -> AstroAlertActionResult:
        raise RuntimeError("unexpected astro failure")


class BlankExceptionAstroAlertService:
    async def handle_alert(self, opportunity: Opportunity, *, card_settings_override=None) -> AstroAlertActionResult:
        raise TimeoutError()


@pytest.mark.asyncio
async def test_alert_loop_filters_candidates_by_alert_rules_before_evaluation() -> None:
    stop_event = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    low_edge = opportunity().model_copy(
        update={
            "id": "low-edge",
            "symbol": "LOWEDGEUSDT",
            "open_spread_pct": 0.40,
            "fee_adjusted_open_pct": 0.30,
        }
    )
    high_edge = opportunity().model_copy(
        update={
            "id": "high-edge",
            "symbol": "HIGHEDGEUSDT",
            "open_spread_pct": 0.70,
            "fee_adjusted_open_pct": 0.60,
            "net_funding_pct": 0.00,
        }
    )
    store = SnapshotStore()
    store.set_opportunities([low_edge, high_edge])
    rule = AlertRule(
        id="rule-1",
        name="threshold",
        types=["FF"],
        min_open_spread_pct=0.5,
        min_fee_adjusted_open_pct=0.5,
        min_volume_24h_usdt=1_000_000,
        consecutive_hits=1,
    )
    event_repo = FakeEventRepo(stop_event)
    alert_engine = FakeAlertEngine(AlertMatch(rule, high_edge, []))

    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = event_repo
    app.state.settings_repo = FakeSettingsRepo(
    )
    app.state.snapshot_store = store
    app.state.alert_engine = alert_engine
    app.state.feishu_notifier = FakeFeishuNotifier()
    app.state.astro_alert_service = FakeAstroAlertService()

    await asyncio.wait_for(_run_alert_loop(app, 60, stop_event), timeout=2)

    assert alert_engine.seen_opportunity_ids == ["high-edge"]


@pytest.mark.asyncio
async def test_alert_loop_appends_astro_result_and_trade_status_to_feishu_and_event_message(
    monkeypatch,
) -> None:
    stop_event = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    rule = AlertRule(
        id="rule-1",
        name="FF spread",
        types=["FF"],
        min_open_spread_pct=0.5,
        min_fee_adjusted_open_pct=0.25,
        min_volume_24h_usdt=1_000_000,
        consecutive_hits=1,
    )
    opp = opportunity()
    store = SnapshotStore()
    store.set_opportunities([opp])
    event_repo = FakeEventRepo(stop_event)
    feishu = FakeFeishuNotifier()

    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = event_repo
    app.state.settings_repo = FakeSettingsRepo()
    app.state.snapshot_store = store
    alert_engine = FakeAlertEngine(AlertMatch(rule, opp, []))
    app.state.alert_engine = alert_engine
    app.state.feishu_notifier = feishu
    astro = FakeAstroAlertService()
    snapshot = AstroCardSettings(futures_card_type="FR", leverage=3)
    astro.card_settings = snapshot
    astro.handle_alert = AsyncMock(wraps=astro.handle_alert)
    app.state.astro_alert_service = astro
    app.state.trade_availability_service = object()

    async def report(*args, **kwargs):
        return OpportunityTradeAvailabilityReport(
            text="【交易与充提状态】\n开仓路径：不可用（买入腿开多 公开受限）",
            opening_restricted=True,
        )

    monkeypatch.setattr("app.main.build_opportunity_trade_availability_report", report)

    await asyncio.wait_for(_run_alert_loop(app, 60, stop_event), timeout=2)

    assert astro.handle_alert.await_args.kwargs["card_settings_override"] is snapshot
    assert "Astro: 已创建暂停卡片 BTC-BTC FR binance->okx，禁开=true" in event_repo.events[0].message
    assert "【交易与充提状态】" in event_repo.events[0].message
    assert "开仓路径：不可用" in event_repo.events[0].message
    assert event_repo.events[0].message.startswith("【需评估】BTCUSDT FF binance→okx")
    assert feishu.sent_texts[0] is not None
    assert "Astro: 已创建暂停卡片 BTC-BTC FR binance->okx，禁开=true" in feishu.sent_texts[0]
    assert "【交易与充提状态】" in feishu.sent_texts[0]
    assert alert_engine.delivery_statuses == ["sent"]


@pytest.mark.asyncio
async def test_alert_loop_sends_compact_message_with_card_result() -> None:
    stop_event = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    rule = AlertRule(name="FF spread", min_open_spread_pct=0.5)
    opp = opportunity()
    store = SnapshotStore()
    store.set_opportunities([opp])
    events = FakeEventRepo(stop_event)
    notifier = FakeFeishuNotifier()
    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = events
    app.state.settings_repo = FakeSettingsRepo(
        alert_template=AlertMessageTemplateSettings(format="compact")
    )
    app.state.snapshot_store = store
    app.state.alert_engine = FakeAlertEngine(AlertMatch(rule, opp, []))
    app.state.feishu_notifier = notifier
    app.state.astro_alert_service = FakeAstroAlertService()

    await asyncio.wait_for(_run_alert_loop(app, 60, stop_event), timeout=2)

    text = events.events[0].message
    assert notifier.sent_texts == [text]
    assert "盘口价差：开仓 0.800% / 平仓 0.500%" in text
    assert "资金费率：当前" in text
    assert "24h成交额：买 10,000,000 USDT / 卖 12,000,000 USDT" in text
    assert text.endswith("卡片：已创建")
    assert "【告警触发】" not in text
    assert "【规则参数】" not in text
    assert "【连续监测】" not in text


@pytest.mark.asyncio
async def test_alert_loop_mutes_when_live_feishu_send_is_disabled() -> None:
    stop_event = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    rule = AlertRule(
        id="rule-live-send-disabled",
        name="FF spread",
        types=["FF"],
        min_open_spread_pct=0.5,
        min_fee_adjusted_open_pct=0.25,
        min_volume_24h_usdt=1_000_000,
        consecutive_hits=1,
    )
    opp = opportunity()
    store = SnapshotStore()
    store.set_opportunities([opp])
    event_repo = FakeEventRepo(stop_event)
    feishu = FakeFeishuNotifier()

    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = event_repo
    app.state.settings_repo = FakeSettingsRepo()
    app.state.snapshot_store = store
    alert_engine = FakeAlertEngine(AlertMatch(rule, opp, []))
    app.state.alert_engine = alert_engine
    app.state.feishu_notifier = feishu
    app.state.feishu_live_send_enabled = False

    await asyncio.wait_for(_run_alert_loop(app, 60, stop_event), timeout=2)

    assert feishu.sent_texts == []
    assert event_repo.events[0].status == "muted"
    assert "飞书实时发送未启用" in event_repo.events[0].message
    assert alert_engine.delivery_statuses == ["muted"]


@pytest.mark.asyncio
async def test_alert_loop_retries_failed_delivery_without_success_cooldown() -> None:
    stop_event = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    rule = AlertRule(name="FF spread", types=["FF"], consecutive_hits=1)
    opp = opportunity()
    store = SnapshotStore()
    store.set_opportunities([opp])
    event_repo = FakeEventRepo(stop_event)
    alert_engine = FakeAlertEngine(AlertMatch(rule, opp, []))

    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = event_repo
    app.state.settings_repo = FakeSettingsRepo()
    app.state.snapshot_store = store
    app.state.alert_engine = alert_engine
    app.state.feishu_notifier = FailingFeishuNotifier()

    await asyncio.wait_for(_run_alert_loop(app, 60, stop_event), timeout=2)

    assert event_repo.events[0].status == "failed"
    assert alert_engine.delivery_statuses == ["failed"]


@pytest.mark.asyncio
async def test_alert_loop_refreshes_astro_card_settings_before_auto_create() -> None:
    stop_event = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    rule = AlertRule(
        id="rule-1",
        name="FF spread",
        types=["FF"],
        min_open_spread_pct=0.5,
        min_fee_adjusted_open_pct=0.25,
        min_volume_24h_usdt=1_000_000,
        consecutive_hits=1,
    )
    opp = opportunity()
    store = SnapshotStore()
    store.set_opportunities([opp])
    event_repo = FakeEventRepo(stop_event)
    service = FakeAstroAlertService()

    app.state.settings = type(
        "Settings",
        (),
        {"astro_card_settings": AstroCardSettings(max_trade_usdt=10)},
    )()
    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = event_repo
    app.state.settings_repo = FakeSettingsRepo(AstroCardSettings(max_trade_usdt=77))
    app.state.snapshot_store = store
    app.state.alert_engine = FakeAlertEngine(AlertMatch(rule, opp, []))
    app.state.feishu_notifier = FakeFeishuNotifier()
    app.state.astro_alert_service = service

    await asyncio.wait_for(_run_alert_loop(app, 60, stop_event), timeout=2)

    assert service.card_settings is not None
    assert service.card_settings.max_trade_usdt == 77


@pytest.mark.asyncio
@pytest.mark.parametrize("big", [False, True])
async def test_card_settings_snapshot_survives_concurrent_change_during_orderbook(monkeypatch, big):
    from app.main import _astro_plan_validation_failure

    stop = asyncio.Event()
    checking_depth = asyncio.Event()
    settings_changed = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    rule = AlertRule(id="regular", name="FF", types=["FF"], min_open_spread_pct=50 if big else 0.5,
                     consecutive_hits=1)
    opp = opportunity().model_copy(update={"open_spread_pct": 4.2, "fee_adjusted_open_pct": 4.0})
    app.state.snapshot_store = SnapshotStore()
    app.state.snapshot_store.set_opportunities([opp])
    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = FakeEventRepo(stop)
    app.state.alert_engine = AlertEngine()
    app.state.feishu_notifier = FakeFeishuNotifier()
    app.state.settings_repo = FakeSettingsRepo(
        AstroCardSettings(futures_card_type="FF", open_enabled=True),
        risk_settings=RiskSettings(big_spread_alert_enabled=big, big_spread_alert_hits=1,
                                   big_spread_alert_pct=3, big_spread_alert_auto_create=True),
    )
    service = app.state.astro_alert_service = FakeAstroAlertService()
    submit = AsyncMock(wraps=service.handle_alert)
    setattr(service, "handle_big_spread_alert" if big else "handle_alert", submit)
    plan = Mock(wraps=_astro_plan_validation_failure)
    monkeypatch.setattr("app.main._astro_plan_validation_failure", plan)

    async def validate_depth(app, opportunity, risk_settings, card_settings):
        checking_depth.set()
        await settings_changed.wait()

    depth = AsyncMock(side_effect=validate_depth)
    monkeypatch.setattr("app.main._order_book_validation_failure", depth)

    async def edit_settings():
        await checking_depth.wait()
        service.card_settings = service.card_settings.model_copy(update={"futures_card_type": "FR"})
        settings_changed.set()

    await asyncio.wait_for(asyncio.gather(_run_alert_loop(app, 60, stop), edit_settings()), timeout=2)
    submit.assert_awaited_once()
    snapshot = submit.await_args.kwargs["card_settings_override"]
    assert snapshot.futures_card_type == "FF" and snapshot.open_enabled is (not big)
    assert plan.call_count == 2
    assert all(call.args[1] is snapshot for call in plan.call_args_list)
    assert depth.await_args.args[3] is snapshot


@pytest.mark.asyncio
async def test_alert_loop_only_sends_three_selected_matches_per_symbol() -> None:
    stop_event = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    rule = AlertRule(
        id="rule-1",
        name="FF spread",
        types=["FF"],
        min_open_spread_pct=0.5,
        min_fee_adjusted_open_pct=0.25,
        min_volume_24h_usdt=1_000_000,
        consecutive_hits=1,
    )
    matches = [
        AlertMatch(rule, opportunity().model_copy(update={"id": f"opp-{index}"}), [])
        for index in range(5)
    ]
    store = SnapshotStore()
    store.set_opportunities([match.opportunity for match in matches])
    event_repo = CountingEventRepo(stop_event, target_count=3)
    service = FakeAstroAlertService()

    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = event_repo
    app.state.settings_repo = FakeSettingsRepo()
    app.state.snapshot_store = store
    app.state.alert_engine = FakeLimitedAlertEngine(matches)
    app.state.feishu_notifier = FakeFeishuNotifier()
    app.state.astro_alert_service = service

    await asyncio.wait_for(_run_alert_loop(app, 60, stop_event), timeout=2)

    assert [event.opportunity_id for event in event_repo.events] == ["opp-0", "opp-1", "opp-2"]
    assert service.calls == ["opp-0", "opp-1", "opp-2"]


@pytest.mark.asyncio
async def test_alert_loop_skips_astro_create_when_latest_signal_collapsed() -> None:
    stop_event = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    rule = AlertRule(
        id="rule-1",
        name="FF spread",
        types=["FF"],
        min_open_spread_pct=0.5,
        min_fee_adjusted_open_pct=0.25,
        min_volume_24h_usdt=1_000_000,
        consecutive_hits=1,
    )
    original = opportunity()
    collapsed = original.model_copy(
        update={
            "open_spread_pct": 0.10,
            "fee_adjusted_open_pct": -0.05,
            "last_seen_at": datetime.now(UTC),
        }
    )
    event_repo = FakeEventRepo(stop_event)
    service = FakeAstroAlertService()
    feishu = FakeFeishuNotifier()

    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = event_repo
    app.state.settings_repo = FakeSettingsRepo()
    app.state.snapshot_store = RevalidatingSnapshotStore(original, collapsed)
    app.state.alert_engine = FakeAlertEngine(AlertMatch(rule, original, []))
    app.state.feishu_notifier = feishu
    app.state.astro_alert_service = service

    await asyncio.wait_for(_run_alert_loop(app, 60, stop_event), timeout=2)

    assert service.calls == []
    assert event_repo.events[0].status == "muted"
    assert "开仓价差：0.100%" in event_repo.events[0].message
    assert "Astro: 最新信号校验未通过" in event_repo.events[0].message
    assert feishu.sent_texts == []


@pytest.mark.asyncio
async def test_alert_loop_mutes_sf_when_latest_funding_turns_negative() -> None:
    stop_event = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    rule = AlertRule(name="SF spread", types=["SF"], min_open_spread_pct=0.5, consecutive_hits=1)
    original = opportunity().model_copy(
        update={
            "type": OpportunityType.SF,
            "buy_market_type": MarketType.SPOT,
            "funding_rate_buy_pct": None,
            "funding_rate_sell_pct": 0.02,
            "net_funding_pct": 0.02,
        }
    )
    latest = original.model_copy(
        update={"funding_rate_sell_pct": -0.02, "net_funding_pct": -0.02}
    )
    event_repo = FakeEventRepo(stop_event)
    feishu = FakeFeishuNotifier()
    alert_engine = FakeAlertEngine(AlertMatch(rule, original, []))

    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = event_repo
    app.state.settings_repo = FakeSettingsRepo()
    app.state.snapshot_store = RevalidatingSnapshotStore(original, latest)
    app.state.alert_engine = alert_engine
    app.state.feishu_notifier = feishu

    await asyncio.wait_for(_run_alert_loop(app, 60, stop_event), timeout=2)

    assert event_repo.events[0].status == "muted"
    assert "资金费率已转负" in event_repo.events[0].message
    assert feishu.sent_texts == []
    assert alert_engine.delivery_statuses == ["muted"]


@pytest.mark.asyncio
async def test_alert_loop_rating_and_message_use_same_latest_snapshot() -> None:
    stop_event = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    rule = AlertRule(name="FF spread", min_open_spread_pct=0.5)
    original = opportunity().model_copy(update={
        "buy_funding_interval_hours": 8,
        "sell_funding_interval_hours": 8,
        "funding_rate_sell_pct": 0.05,
        "net_funding_pct": 0.04,
        "net_funding_next_pct": 0.04,
    })
    latest = original.model_copy(update={
        "open_spread_pct": 0.65,
        "fee_adjusted_open_pct": 0.45,
        "funding_rate_sell_pct": 0.01,
        "net_funding_pct": 0,
        "net_funding_next_pct": 0,
    })
    events = FakeEventRepo(stop_event)
    notifier = FakeFeishuNotifier()
    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = events
    app.state.settings_repo = FakeSettingsRepo()
    app.state.snapshot_store = RevalidatingSnapshotStore(original, latest)
    app.state.alert_engine = FakeAlertEngine(AlertMatch(rule, original, []))
    app.state.feishu_notifier = notifier
    app.state.astro_alert_service = FakeAstroAlertService()

    await asyncio.wait_for(_run_alert_loop(app, 60, stop_event), timeout=2)

    assert build_alert_message(rule, original).startswith("【强烈推荐】")
    assert events.events[0].message.startswith("【推荐】BTCUSDT FF binance→okx")
    assert "开仓价差：0.650%" in events.events[0].message
    assert "资金费率差（周期）：当前 0.00% / 预测 0.00%" in events.events[0].message
    assert notifier.sent_texts == [events.events[0].message]


@pytest.mark.asyncio
async def test_alert_loop_skips_astro_create_when_order_book_validation_fails() -> None:
    stop_event = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    rule = AlertRule(
        id="rule-1",
        name="FF spread",
        types=["FF"],
        min_open_spread_pct=0.5,
        min_fee_adjusted_open_pct=0.25,
        min_volume_24h_usdt=1_000_000,
        consecutive_hits=1,
    )
    opp = opportunity()
    store = SnapshotStore()
    store.set_opportunities([opp])
    event_repo = FakeEventRepo(stop_event)
    service = FakeAstroAlertService()
    feishu = FakeFeishuNotifier()
    validator = FakeOrderBookValidator(
        DepthValidationResult(
            passed=False,
            target_notional_usdt=1000,
            buy_filled_usdt=300,
            sell_filled_usdt=1000,
            buy_vwap=100,
            sell_vwap=100.8,
            quoted_open_pct=0.8,
            executable_open_pct=0.2,
            cost_pct=0.2,
            funding_edge_pct=-0.05,
            slippage_buffer_pct=0.05,
            effective_executable_edge_pct=-0.1,
            slippage_loss_pct=0.6,
            blockers=["买入侧深度不足：300.00/1000.00 USDT"],
            warnings=[],
        )
    )

    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = event_repo
    app.state.settings_repo = FakeSettingsRepo(AstroCardSettings(max_trade_usdt=50))
    app.state.snapshot_store = store
    app.state.alert_engine = FakeAlertEngine(AlertMatch(rule, opp, []))
    app.state.feishu_notifier = feishu
    app.state.astro_alert_service = service
    app.state.orderbook_validator = validator

    await asyncio.wait_for(_run_alert_loop(app, 60, stop_event), timeout=2)

    assert service.calls == []
    assert validator.calls[0][0].id == "opp-1"
    assert validator.calls[0][2] is not None
    assert validator.calls[0][2].max_trade_usdt == 50
    assert event_repo.events[0].status == "sent"
    assert "Astro: 订单簿校验未通过" in event_repo.events[0].message
    assert event_repo.events[0].message.startswith("【需评估】BTCUSDT FF binance→okx")
    assert "评级依据：最新信号或建卡校验未通过" in event_repo.events[0].message
    assert feishu.sent_texts[0] is not None
    assert "Astro: 订单簿校验未通过" in feishu.sent_texts[0]
    assert "买入侧深度不足" in event_repo.events[0].message
    assert "实际可成交开仓价差 +0.200%" in event_repo.events[0].message
    assert "成本修正 -0.200%" in event_repo.events[0].message
    assert "资金费边际 -0.050%" in event_repo.events[0].message
    assert "滑点缓冲 -0.050%" in event_repo.events[0].message
    assert "实际可成交有效收益 -0.100%" in event_repo.events[0].message


@pytest.mark.asyncio
async def test_alert_loop_downgrades_strong_rating_when_order_book_validation_fails() -> None:
    stop_event = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    rule = AlertRule(name="high volume spread", min_volume_24h_usdt=1_000_000)
    opp = opportunity().model_copy(update={
        "funding_rate_sell_pct": 0.05,
        "net_funding_pct": 0.04,
        "net_funding_next_pct": 0.04,
        "buy_funding_interval_hours": 8,
        "sell_funding_interval_hours": 8,
    })
    store = SnapshotStore()
    store.set_opportunities([opp])
    events = FakeEventRepo(stop_event)
    notifier = FakeFeishuNotifier()
    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = events
    app.state.settings_repo = FakeSettingsRepo()
    app.state.snapshot_store = store
    app.state.alert_engine = FakeAlertEngine(AlertMatch(rule, opp, []))
    app.state.feishu_notifier = notifier
    app.state.astro_alert_service = FakeAstroAlertService()
    app.state.orderbook_validator = FakeOrderBookValidator(DepthValidationResult(
        passed=False, target_notional_usdt=20, buy_filled_usdt=20, sell_filled_usdt=20,
        buy_vwap=100, sell_vwap=100.1, quoted_open_pct=0.8,
        executable_open_pct=0.1, effective_executable_edge_pct=-0.2,
        slippage_loss_pct=0.7,
        blockers=["实际可成交有效收益不足"], warnings=[],
    ))

    await asyncio.wait_for(_run_alert_loop(app, 60, stop_event), timeout=2)

    assert build_alert_message(rule, opp).startswith("【强烈推荐】")
    assert events.events[0].message.startswith("【需评估】BTCUSDT FF binance→okx")
    assert "实际可成交有效收益不足" in events.events[0].message
    assert notifier.sent_texts[0] == events.events[0].message


@pytest.mark.asyncio
async def test_alert_loop_mutes_when_astro_card_already_exists() -> None:
    stop_event = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    rule = AlertRule(
        id="rule-1",
        name="FF spread",
        types=["FF"],
        min_open_spread_pct=0.5,
        min_fee_adjusted_open_pct=0.25,
        min_volume_24h_usdt=1_000_000,
        consecutive_hits=1,
    )
    opp = opportunity()
    store = SnapshotStore()
    store.set_opportunities([opp])
    event_repo = FakeEventRepo(stop_event)
    service = ExistingAstroAlertService()
    feishu = FakeFeishuNotifier()

    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = event_repo
    app.state.settings_repo = FakeSettingsRepo()
    app.state.snapshot_store = store
    app.state.alert_engine = FakeAlertEngine(AlertMatch(rule, opp, []))
    app.state.feishu_notifier = feishu
    app.state.astro_alert_service = service

    await asyncio.wait_for(_run_alert_loop(app, 60, stop_event), timeout=2)

    assert service.calls == ["opp-1"]
    assert event_repo.events[0].status == "muted"
    assert "已存在卡片" in event_repo.events[0].message
    assert feishu.sent_texts == []


@pytest.mark.asyncio
async def test_alert_loop_mutes_when_astro_plan_cannot_create_card_and_filter_enabled() -> None:
    stop_event = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    rule = AlertRule(
        id="rule-ss",
        name="SS spread",
        types=["SS"],
        min_open_spread_pct=0.5,
        min_fee_adjusted_open_pct=0.25,
        min_volume_24h_usdt=1_000_000,
        consecutive_hits=1,
    )
    opp = opportunity().model_copy(
        update={
            "type": OpportunityType.SS,
            "buy_market_type": MarketType.SPOT,
            "sell_market_type": MarketType.SPOT,
        }
    )
    store = SnapshotStore()
    store.set_opportunities([opp])
    event_repo = FakeEventRepo(stop_event)
    service = FakeAstroAlertService()
    feishu = FakeFeishuNotifier()

    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = event_repo
    app.state.settings_repo = FakeSettingsRepo(
        alert_template=AlertMessageTemplateSettings(
            format="detailed", suppress_when_card_conditions_fail=True
        )
    )
    app.state.snapshot_store = store
    app.state.alert_engine = FakeAlertEngine(AlertMatch(rule, opp, []))
    app.state.feishu_notifier = feishu
    app.state.astro_alert_service = service

    await asyncio.wait_for(_run_alert_loop(app, 60, stop_event), timeout=2)

    assert service.calls == []
    assert event_repo.events[0].status == "muted"
    assert "Astro: 卡片参数校验未通过" in event_repo.events[0].message
    assert "SS" in event_repo.events[0].message
    assert feishu.sent_texts == []


@pytest.mark.asyncio
async def test_alert_loop_keeps_alert_when_astro_service_raises() -> None:
    stop_event = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    rule = AlertRule(
        id="rule-1",
        name="FF spread",
        types=["FF"],
        min_open_spread_pct=0.5,
        min_fee_adjusted_open_pct=0.25,
        min_volume_24h_usdt=1_000_000,
        consecutive_hits=1,
    )
    opp = opportunity()
    store = SnapshotStore()
    store.set_opportunities([opp])
    event_repo = FakeEventRepo(stop_event)
    feishu = FakeFeishuNotifier()

    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = event_repo
    app.state.settings_repo = FakeSettingsRepo()
    app.state.snapshot_store = store
    app.state.alert_engine = FakeAlertEngine(AlertMatch(rule, opp, []))
    app.state.feishu_notifier = feishu
    app.state.astro_alert_service = FailingAstroAlertService()

    await asyncio.wait_for(_run_alert_loop(app, 60, stop_event), timeout=2)

    assert event_repo.events[0].status == "sent"
    assert "Astro: 处理失败，unexpected astro failure" in event_repo.events[0].message
    assert "评级依据：最新信号或建卡校验未通过" in event_repo.events[0].message
    assert feishu.sent_texts[0] is not None
    assert "Astro: 处理失败，unexpected astro failure" in feishu.sent_texts[0]


@pytest.mark.asyncio
async def test_alert_loop_includes_exception_type_when_astro_error_text_is_blank() -> None:
    stop_event = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    rule = AlertRule(
        id="rule-1",
        name="FF spread",
        types=["FF"],
        min_open_spread_pct=0.5,
        min_fee_adjusted_open_pct=0.25,
        min_volume_24h_usdt=1_000_000,
        consecutive_hits=1,
    )
    opp = opportunity()
    store = SnapshotStore()
    store.set_opportunities([opp])
    event_repo = FakeEventRepo(stop_event)
    feishu = FakeFeishuNotifier()

    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = event_repo
    app.state.settings_repo = FakeSettingsRepo()
    app.state.snapshot_store = store
    app.state.alert_engine = FakeAlertEngine(AlertMatch(rule, opp, []))
    app.state.feishu_notifier = feishu
    app.state.astro_alert_service = BlankExceptionAstroAlertService()

    await asyncio.wait_for(_run_alert_loop(app, 60, stop_event), timeout=2)

    assert event_repo.events[0].status == "sent"
    assert "Astro: 处理失败，TimeoutError" in event_repo.events[0].message
    assert feishu.sent_texts[0] is not None
    assert "Astro: 处理失败，TimeoutError" in feishu.sent_texts[0]


@pytest.mark.asyncio
async def test_all_eligible_matches_use_regular_alerts_in_evaluation_order() -> None:
    stop_event = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    lower_edge = opportunity().model_copy(
        update={
            "id": "lower-edge",
            "symbol": "LOWERUSDT",
            "open_spread_pct": 0.60,
            "fee_adjusted_open_pct": 0.50,
            "funding_rate_buy_pct": 0.0,
            "funding_rate_sell_pct": 0.02,
            "net_funding_pct": 0.02,
        }
    )
    higher_edge = opportunity().model_copy(
        update={
            "id": "higher-edge",
            "symbol": "HIGHERUSDT",
            "open_spread_pct": 0.80,
            "fee_adjusted_open_pct": 0.70,
            "funding_rate_buy_pct": 0.0,
            "funding_rate_sell_pct": 0.04,
            "net_funding_pct": 0.04,
        }
    )
    rule = AlertRule(
        id="rule-1",
        name="threshold",
        types=["FF"],
        min_open_spread_pct=0.5,
        min_fee_adjusted_open_pct=0.25,
        min_volume_24h_usdt=1_000_000,
        consecutive_hits=1,
    )
    store = SnapshotStore()
    store.set_opportunities([lower_edge, higher_edge])
    event_repo = CountingEventRepo(stop_event, target_count=2)
    alert_engine = AllMatchesAlertEngine(rule)
    service = FakeAstroAlertService()

    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = event_repo
    app.state.settings_repo = FakeSettingsRepo()
    app.state.snapshot_store = store
    app.state.alert_engine = alert_engine
    app.state.feishu_notifier = FakeFeishuNotifier()
    app.state.astro_alert_service = service

    await asyncio.wait_for(_run_alert_loop(app, 60, stop_event), timeout=2)

    assert alert_engine.seen_opportunity_ids == ["lower-edge", "higher-edge"]
    assert [event.opportunity_id for event in event_repo.events] == ["lower-edge", "higher-edge"]
    assert service.calls == ["lower-edge", "higher-edge"]


@pytest.mark.asyncio
async def test_alert_loop_skips_astro_create_when_spread_drops_during_slow_diagnostic(
    monkeypatch,
) -> None:
    from app.core.config import Settings
    from app.services.astro_alerts import AstroAlertService

    stop_event = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    rule = AlertRule(
        id="rule-slow-diag",
        name="FF spread",
        types=["FF"],
        min_open_spread_pct=0.5,
        min_fee_adjusted_open_pct=0.25,
        min_volume_24h_usdt=1_000_000,
        consecutive_hits=1,
    )
    initial = opportunity()
    dropped = initial.model_copy(
        update={
            "open_spread_pct": 0.35,
            "fee_adjusted_open_pct": 0.15,
            "last_seen_at": datetime.now(UTC),
        }
    )
    store = SnapshotStore()
    store.set_opportunities([initial])
    event_repo = FakeEventRepo(stop_event)
    feishu = FakeFeishuNotifier()
    astro_client = AsyncMock()
    astro_service = AstroAlertService(
        astro_client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
    )

    async def slow_report(_service, _item):
        await asyncio.sleep(0)
        store.set_opportunities([dropped])
        return OpportunityTradeAvailabilityReport(
            text="【交易与充提状态】\n开仓路径：可用",
            opening_restricted=False,
        )

    monkeypatch.setattr("app.main.build_opportunity_trade_availability_report", slow_report)

    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = event_repo
    app.state.settings_repo = FakeSettingsRepo()
    app.state.snapshot_store = store
    app.state.alert_engine = FakeAlertEngine(AlertMatch(rule, initial, []))
    app.state.feishu_notifier = feishu
    app.state.astro_alert_service = astro_service
    app.state.trade_availability_service = object()

    await asyncio.wait_for(_run_alert_loop(app, 60, stop_event), timeout=2)

    astro_client.list_pairs.assert_not_awaited()
    astro_client.add_pair.assert_not_awaited()
    assert event_repo.events[0].status == "muted"
    assert "0.350%" in event_repo.events[0].message
    assert "Astro: 最新信号校验未通过" in event_repo.events[0].message
    assert feishu.sent_texts == []


@pytest.mark.asyncio
async def test_alert_loop_skips_astro_create_when_spread_drops_during_slow_orderbook_validation() -> None:
    from app.core.config import Settings
    from app.services.astro_alerts import AstroAlertService

    stop_event = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    rule = AlertRule(
        id="rule-slow-ob",
        name="FF spread",
        types=["FF"],
        min_open_spread_pct=0.5,
        min_fee_adjusted_open_pct=0.25,
        min_volume_24h_usdt=1_000_000,
        consecutive_hits=1,
    )
    initial = opportunity()
    dropped = initial.model_copy(
        update={
            "open_spread_pct": 0.32,
            "fee_adjusted_open_pct": 0.12,
            "last_seen_at": datetime.now(UTC),
        }
    )
    store = SnapshotStore()
    store.set_opportunities([initial])
    event_repo = FakeEventRepo(stop_event)
    feishu = FakeFeishuNotifier()
    astro_client = AsyncMock()
    astro_service = AstroAlertService(
        astro_client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
    )

    class SlowPassingOrderBookValidator:
        async def validate(self, *args, **kwargs) -> DepthValidationResult:
            await asyncio.sleep(0)
            store.set_opportunities([dropped])
            return DepthValidationResult(
                passed=True,
                target_notional_usdt=1000,
                buy_filled_usdt=1000,
                sell_filled_usdt=1000,
                buy_vwap=100,
                sell_vwap=100.8,
                quoted_open_pct=0.8,
                executable_open_pct=0.75,
                effective_executable_edge_pct=0.5,
                slippage_loss_pct=0.05,
                blockers=[],
                warnings=[],
            )

    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = event_repo
    app.state.settings_repo = FakeSettingsRepo()
    app.state.snapshot_store = store
    app.state.alert_engine = FakeAlertEngine(AlertMatch(rule, initial, []))
    app.state.feishu_notifier = feishu
    app.state.astro_alert_service = astro_service
    app.state.orderbook_validator = SlowPassingOrderBookValidator()

    await asyncio.wait_for(_run_alert_loop(app, 60, stop_event), timeout=2)

    astro_client.list_pairs.assert_not_awaited()
    astro_client.add_pair.assert_not_awaited()
    assert event_repo.events[0].status == "muted"
    assert "0.320%" in event_repo.events[0].message
    assert "Astro: 最新信号校验未通过" in event_repo.events[0].message
    assert feishu.sent_texts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["muted", "collapsed"])
async def test_big_spread_skips_astro_create_when_muted_or_collapsed_during_slow_orderbook_validation(
    reason: str,
) -> None:
    from app.models.settings import BigSpreadMute
    from app.services.big_spread_alert import BIG_SPREAD_RULE_ID, BigSpreadAlertEngine

    stop_event = asyncio.Event()
    app = FastAPI()
    app.state.alert_delivery_store = AsyncMock(spec=AlertDeliveryStore)
    rule = AlertRule(
        id="rule-1",
        name="FF spread",
        types=["FF"],
        min_open_spread_pct=50.0,
        min_fee_adjusted_open_pct=0.25,
        min_volume_24h_usdt=1_000_000,
        consecutive_hits=1,
    )
    initial = opportunity().model_copy(
        update={
            "open_spread_pct": 4.2,
            "fee_adjusted_open_pct": 4.0,
            "last_seen_at": datetime.now(UTC),
        }
    )
    store = SnapshotStore()
    store.set_opportunities([initial])
    event_repo = FakeEventRepo(stop_event)
    feishu = FakeFeishuNotifier()
    settings_repo = FakeSettingsRepo(
        risk_settings=RiskSettings(
            big_spread_alert_enabled=True,
            big_spread_alert_pct=3.0,
            big_spread_alert_hits=1,
            big_spread_alert_auto_create=True,
        )
    )
    astro_calls: list[str] = []

    class BigSpreadAstroStub(FakeAstroAlertService):
        async def handle_big_spread_alert(self, item: Opportunity, *, card_settings_override=None) -> AstroAlertActionResult:
            astro_calls.append(item.id)
            assert card_settings_override.open_enabled is False
            return await self.handle_alert(item, card_settings_override=card_settings_override)

    class SlowMutingOrderBookValidator:
        async def validate(self, *args, **kwargs) -> DepthValidationResult:
            await asyncio.sleep(0)
            if reason == "muted":
                settings_repo.risk_settings = settings_repo.risk_settings.model_copy(
                    update={
                        "big_spread_alert_mutes": [
                            BigSpreadMute(symbol="BTCUSDT", buy_exchange="binance", sell_exchange="okx")
                        ]
                    }
                )
            else:
                store.set_opportunities([
                    initial.model_copy(
                        update={
                            "open_spread_pct": 1.8,
                            "fee_adjusted_open_pct": 1.6,
                            "last_seen_at": datetime.now(UTC),
                        }
                    )
                ])
            return DepthValidationResult(
                passed=True,
                target_notional_usdt=1000,
                buy_filled_usdt=1000,
                sell_filled_usdt=1000,
                buy_vwap=100,
                sell_vwap=104.2,
                quoted_open_pct=4.2,
                executable_open_pct=4.1,
                effective_executable_edge_pct=3.8,
                slippage_loss_pct=0.1,
                blockers=[],
                warnings=[],
            )

    app.state.alert_rule_repo = FakeRuleRepo([rule])
    app.state.alert_event_repo = event_repo
    app.state.settings_repo = settings_repo
    app.state.snapshot_store = store
    app.state.alert_engine = AlertEngine()
    app.state.big_spread_alert_engine = BigSpreadAlertEngine()
    app.state.feishu_notifier = feishu
    app.state.astro_alert_service = BigSpreadAstroStub()
    app.state.orderbook_validator = SlowMutingOrderBookValidator()

    await asyncio.wait_for(_run_alert_loop(app, 60, stop_event), timeout=2)

    assert astro_calls == []
    assert event_repo.events[0].rule_id == BIG_SPREAD_RULE_ID
    assert event_repo.events[0].status == "muted"
    assert "未创建（最新信号校验未通过）" in event_repo.events[0].message
    assert feishu.sent_texts == []
