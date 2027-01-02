from app.api import routes_auth
from app.db.auth import AuthStore
import asyncio
import json
import logging
import math
import os
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import AsyncIterator, Iterator
from uuid import NAMESPACE_URL, uuid4, uuid5
from zoneinfo import ZoneInfo

import aiosqlite
import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app.runtime.gc_pause import GcPauseMonitor
from app.runtime.gc_tuning import start_gc_tuning
from app.runtime.loop_stall_watchdog import LoopStallWatchdog
from app.runtime.supervisor import TaskSupervisor, beat

from app.api import (
    routes_account_connections,
    routes_account_positions,
    routes_announcements,
    routes_astro,
    routes_arb_mvp,
    routes_live_exec,
    routes_admin,
    routes_alerts,
    routes_features,
    routes_funding_arbitrage,
    routes_gate_twap,
    routes_health,
    routes_history,
    routes_hyperliquid_trade_status,
    routes_index_components,
    routes_instruments,
    routes_liq_risk,
    routes_opportunities,
    routes_options_monitor,
    routes_options_put,
    routes_options_radar,
    routes_pair_spread,
    routes_premium_index,
    routes_phone_alerts,
    routes_settings,
    routes_market_identities,
    routes_mobile,
    routes_mobile_admin,
    routes_mobile_pair,
    routes_trade_availability,
    routes_triage,
    routes_web_astro_cards,
    stream,
)
from app.core.config import Settings, get_settings
from app.core.security import SessionScopeMiddleware, require_dashboard_password
from app.db.database import connect_database
from app.db.repositories import (
    AccountConnectionRepository,
    AlertEventRepository,
    MobileAlertRepository,
    MobileOpsRepository,
    MobilePinsRepository,
    MobilePriceWatchRepository,
    MobilePushRepository,
    AnnouncementRepository,
    IndexComponentRepository,
    AlertRuleRepository,
    OpportunityHistoryRepository,
    PhonePriceAlertEventRepository,
    PhonePriceAlertRuleRepository,
    SettingsRepository,
    ShadowTradeRepository,
    maybe_incremental_vacuum,
)
from app.runtime.perf_flags import (
    alert_events_retention_days,
    db_retention_enabled,
    semi_snapshots_retention_days,
    shadow_trades_retention_days,
)
from app.db.schema import initialize_schema
from app.exchanges.base import DEFAULT_HEADERS, DEFAULT_LIMITS
from app.exchanges.hyperliquid import HyperliquidAdapter
from app.exchanges.hyperliquid_bbo import HyperliquidBboStream
from app.exchanges.gate import GateAdapter
from app.services.gate_bbo_runtime import GateBboRuntime
from app.services.astro_card_attempts import AstroCardAttemptRepository
from app.services.astro_card_live_bbo import AstroCardLiveBboService
from app.services.web_astro_cards import WebAstroCardService
from app.db.ah_close_anchor_repo import AhCloseAnchorRepository
from app.db.bn_offhours_funding_repo import BnOffhoursFundingRepository
from app.db.market_identity_repository import MarketIdentityRepository
from app.db.options_monitor_repo import OptionsMonitorRepository, connect_options_monitor_db
from app.services.market_validation_review import AlertFilterChanged, MarketValidationService
from app.services.market_identity_catalog import OfficialMarketIdentityCatalog
from app.models.alert import AlertEvent
from app.models.market import MarketType
from app.models.orderbook import DepthValidationResult
from app.models.phone_alert import PhonePriceAlertEvent
from app.models.settings import AlertMessageTemplateSettings, AstroCardSettings, FeeSettings, RiskSettings, normalize_mute_symbol
from app.services.account_positions import AccountPositionService, GateAccountPositionProvider
from app.services.account_connections import AccountConnectionService
from app.services.alert_delivery_store import AlertDeliveryState, AlertDeliveryStore
from app.services.alert_engine import (
    AlertEngine,
    AlertMatch,
    filter_opportunities_by_alert_rules,
    observations_are_stable,
    required_open_spread_pct,
    suppresses_sf_negative_funding,
)
from app.services.alert_messages import build_alert_message, build_alert_rating_header, build_big_spread_message
from app.services.alert_reject import AlertRejectLogger
from app.services.big_spread_alert import (
    BIG_SPREAD_RULE_ID, BigSpreadAlertEngine, big_spread_eligible, big_spread_is_muted,
    SYMBOL_KEY_PREFIX, symbol_delivery_key,
)
from app.services.alert_metrics import observe_alert_metrics
from app.services.announcements import (
    AnnouncementMonitor,
    default_announcement_provider,
    run_announcement_enrichment_loop,
    run_announcement_loop,
)
from app.services.arb_sentinel import ArbSentinelService, SENTINEL_TASK_NAME
from app.services.position_liq_monitor import (
    LiquidationRiskMonitorService,
    POSITION_LIQ_MONITOR_TASK_NAME,
)
from app.services.position_guardian import (
    POSITION_GUARDIAN_TASK_NAME,
    PositionGuardianService,
)
from app.services.structural_ambush import (
    STRUCTURAL_AMBUSH_TASK_NAME,
    StructuralAmbushService,
)
from app.services.shared_constituent_sampler import SharedConstituentSampler
from app.services.astro_alerts import AstroAlertService
from app.services.astro_card_gate_monitor import ASTRO_CARD_GATE_TASK_NAME, AstroCardGateMonitor
from app.services.astro_client import AstroClientError, AstroSdkClient, AstroSdkConfig
from app.services.astro_drafts import AstroDraftStore
from app.services.arb_regime_analyzer import FundingRuleChangeIndex, RollingPremiumFundingMemory
from app.services.delisting_context import DelistingContextIndex
from app.services.dividend_context import DividendContextIndex
from app.services.event_intel_context import EventIntelContextReader
from app.services.exchange_open_gate import ExchangeOpenGateIndex
from app.services.fake_opportunity import FakeOpportunityScorer
from app.services.funding_interval_transition import FundingIntervalTransitionTracker
from app.services.huice_v23_shadow import HuiceV23ShadowEvaluator
from app.services.semi_feedback_store import SemiFeedbackStore
from app.services.semi_signal_engine import (
    RollingSpreadBaseline,
    SemiSignalDispatcher,
    SemiSignalEngine,
    SemiSignalRepository,
)
from app.services.triage_dossier import TriageDossierService
from app.services.astro_planner import AstroPairPlanner, AstroPlannerConfig
from app.services.astro_preadd import AstroPreaddService
from app.services.astro_trade_journal import (
    AstroTradeJournalRepository,
    AstroTradeJournalService,
)
from app.services.astro_trade_reconciler import AstroTradeReconcilerService
from app.services.collector import MarketCollector, default_exchange_adapters, run_collector_loop
from app.services.data_filters import filter_opportunities
from app.services.feishu import FeishuConfig, FeishuNotifier
from app.services.eqn_news import EqnNewsMonitor
from app.services.mobile_inbox import MobileInbox
from app.services.fcm import FcmClient
from app.services.mobile_card_control import MobileCardControl
from app.services.mobile_price_watch import MobilePriceWatch
from app.services.mobile_push import MobilePushService
from app.services.mobile_summary import summary as build_mobile_summary
from app.services.gate_crossex_hyperliquid import GateCrossExHyperliquidCatalog
from app.services.gate_twap import GateTwapClient, GateTwapJobManager
from app.services.history import OpportunityHistoryRecorder
from app.services.hyperliquid_trade_status import (
    HyperliquidTradeStatusMonitor,
    HyperliquidTradeStatusService,
    HyperliquidTradeStatusWatchRepository,
)
from app.services.index_components import (
    IndexComponentAutoWatchService,
    BinanceIndexComponentProvider,
    BitgetIndexComponentProvider,
    BybitIndexComponentProvider,
    EmptyIndexComponentProvider,
    GateIndexComponentProvider,
    IndexComponentMonitor,
    MultiIndexComponentProvider,
    OKXIndexComponentProvider,
)
from app.services.instrument_market_cap import InstrumentMarketCapService
from app.services.instrument_statistics import InstrumentStatisticsService
from app.services.orderbook_validator import OrderBookDepthValidator
from app.services.options.cache import OptionsPutService
from app.services.options.monitor_service import MONITOR_TASK_NAME, OptionsRadarMonitor
from app.services.options.radar_service import OptionsRadarService
from app.services.opportunity_trade_availability import (
    OpportunityTradeAvailabilityReport,
    build_opportunity_trade_availability_report,
)
from app.services.pair_spread_cache import PairSpreadSharedCache
from app.services.pair_spread_funding_recorder import PairSpreadFundingRecorder, PairSpreadFundingRepository
from app.services.pair_spread_compare_groups import PairSpreadCompareGroupRepository
from app.services.pair_spread_presets import PairSpreadPresetRepository
from app.services.pair_spread_query import PAIR_SPREAD_TIMEOUT, PairSpreadQueryService
from app.services.phone_price_alerts import PhonePriceAlertEngine, build_phone_price_alert_message
from app.services.premium_index_query import PremiumIndexQueryService
from app.services.ah_close_anchor import AhCloseAnchorMonitor
from app.services.binance_tradfi_schedule import BinanceTradingScheduleCache
from app.services.bn_offhours_funding import BnOffhoursFundingMonitor
from app.services.market_sessions import parse_date_csv
from app.services.multi_exchange_premium import MultiExchangePremiumMonitor
from app.services.risk_labels import effective_open_edge_pct, known_volume_24h_usdt
from app.services.snapshot_store import SnapshotStore
from app.services.snapshot_consumers import LatestSnapshotSlot, SnapshotConsumer
from app.services.service_control import DockerServiceController, ServiceControlConfig
from app.services.shadow_runtime import ShadowRuntime
from app.api import routes_shadow
from app.services.trade_availability import (
    TradeAvailabilityMonitor,
    TradeAvailabilityService,
    TradeAvailabilityWatchRepository,
)

logger = logging.getLogger(__name__)
BIG_SPREAD_PHONE_KEY_PREFIX = "big_spread:phone:"
alert_timing_logger = logging.getLogger("alert_timing")
alert_timing_logger.setLevel(logging.INFO)
alert_timing_logger.propagate = False
if not alert_timing_logger.handlers:
    # Emit plain JSON even when the application's root logger filters out INFO.
    alert_timing_logger.addHandler(logging.StreamHandler())
def _sqlite_path(settings: Settings) -> str:
    return settings.sqlite_path


def _ensure_database_parent(path: str) -> None:
    if path == ":memory:":
        return
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)


async def _refresh_astro_runtime_settings(app: FastAPI, settings_repo: SettingsRepository | None) -> None:
    astro_alert_service: AstroAlertService | None = getattr(
        app.state,
        "astro_alert_service",
        None,
    )
    if astro_alert_service is None:
        return
    if not hasattr(astro_alert_service, "card_settings"):
        return
    fallback_settings = getattr(
        getattr(app.state, "settings", None),
        "astro_card_settings",
        getattr(astro_alert_service, "card_settings", None),
    )
    fallback_automation = getattr(
        getattr(app.state, "settings", None),
        "astro_automation_settings",
        None,
    )
    if settings_repo is None:
        astro_alert_service.card_settings = fallback_settings
        if fallback_automation is not None:
            astro_alert_service.alert_auto_create_enabled = fallback_automation.alert_auto_create
            astro_alert_service.allow_same_name_variants = (
                fallback_automation.allow_same_name_variants
            )
        return
    find_settings = getattr(settings_repo, "find_astro_card_settings", None)
    stored = await find_settings() if find_settings is not None else None
    astro_alert_service.card_settings = stored or fallback_settings
    find_automation = getattr(settings_repo, "find_astro_automation_settings", None)
    stored_automation = await find_automation() if find_automation is not None else None
    if stored_automation is not None:
        astro_alert_service.alert_auto_create_enabled = stored_automation.alert_auto_create
        astro_alert_service.allow_same_name_variants = (
            stored_automation.allow_same_name_variants
        )
    elif fallback_automation is not None:
        astro_alert_service.alert_auto_create_enabled = fallback_automation.alert_auto_create
        astro_alert_service.allow_same_name_variants = (
            fallback_automation.allow_same_name_variants
        )


def _find_latest_opportunity(app: FastAPI, opportunity_id: str):
    store = getattr(app.state, "snapshot_store", None)
    if store is None:
        return None
    return next((item for item in store.get_opportunities() if item.id == opportunity_id), None)


def _opportunity_premiums(app: FastAPI, opportunity) -> tuple[float | None, float | None]:
    """零请求从内存 snapshot_store 读取两腿原生溢价指数；缺失返回 None 由模板回退。"""
    store = getattr(app.state, "snapshot_store", None)
    find_market = getattr(store, "find_market", None) if store is not None else None
    if find_market is None:
        return None, None
    values: list[float | None] = []
    for side in ("buy", "sell"):
        market_type = getattr(opportunity, f"{side}_market_type", None)
        if market_type == MarketType.SPOT:
            values.append(None)
            continue
        exchange = getattr(opportunity, f"{side}_exchange", "") or ""
        raw_symbol = getattr(opportunity, f"{side}_raw_symbol", None) or getattr(opportunity, "symbol", "")
        dex = getattr(opportunity, f"{side}_dex", None) or None
        snap = find_market(exchange, market_type, raw_symbol, dex=dex) if (exchange and raw_symbol) else None
        if snap is None and isinstance(dex, str) and dex.lower() == "main" and exchange and raw_symbol:
            snap = find_market(exchange, market_type, raw_symbol, dex=None)
        prem = getattr(snap, "premium_index_pct", None) if snap is not None else None
        values.append(float(prem) if (prem is not None and math.isfinite(float(prem))) else None)
    return values[0], values[1]


def _latest_signal_validation_failure(
    match: AlertMatch,
    latest,
    settings: RiskSettings,
    now: datetime,
) -> str | None:
    if latest is None:
        return "最新快照中已找不到该机会"
    if suppresses_sf_negative_funding(match.rule, latest):
        return "SF 卖出侧资金费率已转负"
    required_spread = required_open_spread_pct(match.rule, latest)
    if latest.open_spread_pct + 1e-9 < required_spread:
        return (
            f"开仓价差 {latest.open_spread_pct:.3f}% 低于规则阈值 "
            f"{required_spread:.3f}%"
        )
    effective_edge = effective_open_edge_pct(latest, settings)
    required_edge = max(match.rule.min_fee_adjusted_open_pct, settings.min_effective_open_pct)
    if effective_edge + 1e-9 < required_edge:
        return (
            f"滑点后有效收益 {effective_edge:.3f}% 低于最低要求 "
            f"{required_edge:.3f}%"
        )
    min_volume = known_volume_24h_usdt(latest)
    if min_volume is not None and min_volume < match.rule.min_volume_24h_usdt:
        return (
            f"24h 成交额 {min_volume:.0f} USDT 低于规则阈值 "
            f"{match.rule.min_volume_24h_usdt:.0f} USDT"
        )
    if (now - latest.last_seen_at).total_seconds() > match.rule.max_data_age_seconds:
        return "最新行情数据已过期"
    excluded_labels = set(latest.risk_labels).intersection(match.rule.excluded_risk_labels)
    if excluded_labels:
        return f"最新机会包含已排除的风险标签：{', '.join(sorted(excluded_labels))}"

    observations = list(match.observations)
    if not observations or observations[-1].open_spread_pct != latest.open_spread_pct:
        observations.append(observe_alert_metrics(latest, now))
    if not observations_are_stable(observations, settings):
        return "最近几次观察中开仓价差衰减过快"
    return None


def _signed_pct(value: float) -> str:
    return f"{value:+.3f}%"


def _format_order_book_validation_failure(result: DepthValidationResult) -> str:
    details = "；".join(result.blockers) if result.blockers else "深度校验未通过"
    metrics: list[str] = [f"验证金额 {result.target_notional_usdt:.2f} USDT"]
    if result.price_band_pct is not None:
        metrics.append(f"价格带 {result.price_band_pct:.3f}%")
    if result.required_depth_usdt is not None:
        metrics.append(f"要求深度 {result.required_depth_usdt:.2f} USDT")
    if result.min_depth_usdt is not None:
        metrics.append(f"最小价格带深度 {result.min_depth_usdt:.2f} USDT")
    if result.executable_open_pct is not None:
        metrics.append(f"实际可成交开仓价差 {_signed_pct(result.executable_open_pct)}")
    if result.cost_pct is not None:
        metrics.append(f"成本修正 {_signed_pct(-result.cost_pct)}")
    if result.funding_edge_pct is not None:
        metrics.append(f"资金费边际 {_signed_pct(result.funding_edge_pct)}")
    if result.slippage_buffer_pct is not None:
        metrics.append(f"滑点缓冲 {_signed_pct(-result.slippage_buffer_pct)}")
    if result.effective_executable_edge_pct is not None:
        metrics.append(f"实际可成交有效收益 {_signed_pct(result.effective_executable_edge_pct)}")
    return f"{details}（{'，'.join(metrics)}）"


def _astro_plan_validation_failure(
    opportunity,
    card_settings: AstroCardSettings | None,
    *,
    open_gate_index=None,
    astro_card_gate_monitor=None,
) -> str | None:
    plan = AstroPairPlanner(
        AstroPlannerConfig.from_card_settings(card_settings or AstroCardSettings())
    ).plan(
        opportunity,
        open_gate_index=open_gate_index,
        astro_card_gate_monitor=astro_card_gate_monitor,
    )
    if plan.can_submit:
        return None
    return "; ".join(plan.blockers) if plan.blockers else "Astro pair cannot be submitted"


def _astro_card_settings_for_opportunity(
    astro_alert_service: AstroAlertService,
    opportunity,
) -> AstroCardSettings | None:
    return getattr(astro_alert_service, "card_settings", None)


def _exception_message(exc: BaseException) -> str:
    text = str(exc).strip()
    return text if text else exc.__class__.__name__


async def _close_state_resources(app: FastAPI, *names: str) -> None:
    for name in names:
        resource = getattr(app.state, name, None)
        if resource is None:
            continue
        close = getattr(resource, "aclose", None)
        if close is None:
            continue
        try:
            await close()
        except Exception:  # noqa: BLE001 - close every resource during shutdown.
            logger.exception("failed to close app state resource %s", name)


def _start_background_task(
    supervisor: TaskSupervisor,
    coro_factory,
    *,
    name: str,
) -> None:
    supervisor.start(
        name, coro_factory, restart=True,
        critical=name in {"market-collector", "alert-loop"},
    )


async def _order_book_validation_failure(
    app: FastAPI,
    opportunity,
    risk_settings: RiskSettings,
    card_settings: AstroCardSettings | None,
    override_notional_usdt: float | None = None,
) -> str | None:
    validator = getattr(app.state, "orderbook_validator", None)
    if validator is None:
        return None
    result = await validator.validate(
        opportunity,
        risk_settings=risk_settings,
        card_settings=card_settings,
        override_notional_usdt=override_notional_usdt,
    )
    if result.passed:
        return None
    return _format_order_book_validation_failure(result)


_DEFAULT_ORDER_BOOK_VALIDATION_FAILURE = _order_book_validation_failure


async def _restore_alert_delivery_state(app: FastAPI) -> None:
    store: AlertDeliveryStore = app.state.alert_delivery_store
    engine: AlertEngine = app.state.alert_engine
    now = datetime.now(UTC)
    # Failure to load must prevent the loop from starting with empty cooldowns.
    states = await store.load_all()
    # Phone receipts belong to a separate nightly quota, never route cooldowns.
    states = [state for state in states if not state.key.startswith(BIG_SPREAD_PHONE_KEY_PREFIX)]
    big_engine = app.state.big_spread_alert_engine = BigSpreadAlertEngine()
    unknown_keys = engine.restore([s for s in states if not s.key.startswith("big_spread:")], now)
    unknown_keys += big_engine.restore([s for s in states if s.key.startswith("big_spread:")], now)
    loaded_by_key = {state.key: state for state in states}
    for key in unknown_keys:
        delivery_engine = big_engine if key.startswith("big_spread:") else engine
        state = delivery_engine.export_state(key)
        if state.last_sent_at is None:
            # The bounded fast engine may evict old keys, but their interrupted
            # delivery still needs an audit event and a durable cooldown.
            state = AlertDeliveryState(key=key, last_sent_at=loaded_by_key[key].pending_since)
        if key.startswith(SYMBOL_KEY_PREFIX):
            # The route checkpoint owns the audit event; this is only its shared cooldown.
            try:
                await store.record(key, state.last_sent_at, state.retry_after, state.retry_attempts)
            except Exception:
                logger.exception("recovered symbol cooldown write failed: %s", key)
            continue
        rule_id, _, opportunity_id = key.partition(":")
        event = AlertEvent(
            # Stable across crashes between event insertion and clearing pending.
            id=uuid5(
                NAMESPACE_URL, f"alert-delivery-unknown:{key}:{state.last_sent_at.isoformat()}",
            ).hex,
            rule_id=rule_id,
            opportunity_id=opportunity_id,
            symbol="未知",
            status="unknown",
            # This existing prefix keeps the history API from rebuilding the message.
            message=(
                "【需评估】\n上次发送过程中进程退出，结果未知，按已发送处理，不重发"
                f"\n告警键：{key}"
            ),
            created_at=now,
        )
        try:
            await app.state.alert_event_repo.create(event)
        except sqlite3.IntegrityError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY:
                logger.exception("unknown alert event write failed: %s", key)
                continue
            # The same recovery event was committed before an earlier crash.
        except Exception:
            logger.exception("unknown alert event write failed: %s", key)
            continue
        try:
            await store.record(key, state.last_sent_at, state.retry_after, state.retry_attempts)
        except Exception:
            logger.exception("recovered alert delivery state write failed: %s", key)


def _big_spread_phone_night(settings: RiskSettings, now: datetime) -> str | None:
    local = now.astimezone(ZoneInfo("Asia/Shanghai"))
    start, end = settings.big_spread_phone_start_hour, settings.big_spread_phone_end_hour
    if start < end and not start <= local.hour < end:
        return None
    if start > end and not (local.hour >= start or local.hour < end):
        return None
    # Equal hours mean 24 hours starting at that hour, also across midnight.
    night = local.date() - timedelta(days=local.hour < start)
    return night.isoformat()


async def _maybe_send_big_spread_phone(
    app: FastAPI,
    match: AlertMatch,
    settings: RiskSettings,
    message: str,
    event: AlertEvent,
    delivery_store: AlertDeliveryStore,
    write_lock: asyncio.Lock,
) -> None:
    if (not settings.big_spread_phone_enabled or settings.big_spread_phone_max_per_night == 0
            or not match.opportunity.open_spread_pct >= settings.big_spread_phone_min_spread_pct):
        return
    # Different symbols run concurrently. Hold this dedicated lock across quota
    # checking, sending and recording, without holding the shared DB write lock over I/O.
    if not hasattr(app.state, "big_spread_phone_lock"):
        app.state.big_spread_phone_lock = asyncio.Lock()
    async with app.state.big_spread_phone_lock:
        now = datetime.now(UTC)
        night = _big_spread_phone_night(settings, now)
        if night is None:
            return
        if settings.big_spread_phone_new_symbol_days > 0:
            try:
                async with delivery_store.db.execute(
                    """
                    SELECT 1 FROM alert_events
                    WHERE rule_id = ? AND symbol = ? AND status IN ('sent', 'muted')
                      AND created_at >= ? AND created_at <= ? AND id != ?
                    LIMIT 1
                    """,
                    (BIG_SPREAD_RULE_ID, event.symbol,
                     (now - timedelta(days=settings.big_spread_phone_new_symbol_days)).isoformat(),
                     now.isoformat(), event.id),
                ) as cursor:
                    if await cursor.fetchone() is not None:
                        return
            except Exception as exc:
                # History must be known before waking anyone; never log DB details.
                logger.warning("%s", type(exc).__name__)
                return
        prefix = f"{BIG_SPREAD_PHONE_KEY_PREFIX}{night}:"
        key = f"{prefix}{normalize_mute_symbol(match.opportunity.symbol)}"
        async with write_lock:
            states = await delivery_store.load_all()
        # One successful symbol receipt is one call; deriving the count avoids
        # a second checkpoint that could disagree after an interrupted write.
        sent_keys = {
            state.key for state in states
            if state.key.startswith(prefix) and state.last_sent_at is not None
        }
        sent_keys.update(
            saved for saved in getattr(app.state, "big_spread_phone_sent_keys", set())
            if saved.startswith(prefix)
        )
        app.state.big_spread_phone_sent_keys = sent_keys
        if key in sent_keys or len(sent_keys) >= settings.big_spread_phone_max_per_night:
            return
        lines = message.splitlines()
        await app.state.feishu_notifier.send_phone_urgent_text("\n".join([lines[0], lines[1], lines[-1]]))
        # Keep the successful call in memory even if its durable write fails.
        sent_keys.add(key)
        async with write_lock:
            await delivery_store.record(key, now, None, 0)


async def _process_alert_match(
    app: FastAPI,
    match: AlertMatch,
    settings: RiskSettings,
    alert_template: AlertMessageTemplateSettings,
    delivery_store: AlertDeliveryStore,
    event_repo: AlertEventRepository,
    write_lock: asyncio.Lock,
    app_settings: Settings,
) -> bool:
    # Only fixed metadata and durations belong in this log, never messages/settings.
    key = f"{match.rule.id}:{match.opportunity.id}"
    is_big_spread = match.rule.id == BIG_SPREAD_RULE_ID
    supersede_legacy_spread = bool(
        getattr(app_settings, "semi_signal_supersede_legacy_spread_push", False)
    )
    delivery_engine = app.state.big_spread_alert_engine if is_big_spread else app.state.alert_engine
    delivery_keys = [key]
    if is_big_spread and settings.big_spread_alert_symbol_cooldown_seconds > 0:
        delivery_keys.append(symbol_delivery_key(match.opportunity.symbol))
    started = monotonic()
    durations: dict[str, float | None] = {
        "diag_ms": None, "orderbook_ms": None, "astro_ms": None, "feishu_ms": None,
    }
    timeouts: list[str] = []

    @contextmanager
    def timed(stage: str) -> Iterator[None]:
        stage_started = monotonic()
        try:
            yield
        finally:
            durations[f"{stage}_ms"] = (monotonic() - stage_started) * 1000

    status = "sent"
    try:
        # 切流接管非大价差旧规则：前置短路跳过 20s 外部诊断与自动建卡，按正常冷却抑制 60s 重试刷库
        if supersede_legacy_spread and not is_big_spread:
            status = "muted"
            event = AlertEvent(
                rule_id=match.rule.id,
                opportunity_id=match.opportunity.id,
                symbol=match.opportunity.symbol,
                status=status,
                message=f"已由半自动 semi-opp 接管：{match.opportunity.symbol}（{match.rule.name}）",
                created_at=datetime.now(UTC),
            )
            delivery_engine.record_delivery_result(match, "sent", now=event.created_at)
            state_write_ok = True
            try:
                async with write_lock:
                    for delivery_key in delivery_keys:
                        state = delivery_engine.export_state(delivery_key)
                        await delivery_store.record(
                            delivery_key, state.last_sent_at, state.retry_after, state.retry_attempts,
                        )
            except Exception:
                logger.exception("alert delivery state write failed: %s", key)
                status = "state_write_failed"
                state_write_ok = False
            try:
                async with write_lock:
                    await event_repo.create(event)
            except Exception:
                logger.exception("alert event write failed: %s", key)
                status = "event_write_failed"
                return False
            return state_write_ok

        card_summary = "未创建（自动建卡未启用）"
        card_condition_failure = False
        existing_card_skipped = False
        signal_condition_failure = False
        latest_opportunity = _find_latest_opportunity(app, match.opportunity.id)
        if is_big_spread:
            message = ""
        else:
            opp_for_msg = latest_opportunity or match.opportunity
            buy_prem, sell_prem = _opportunity_premiums(app, opp_for_msg)
            message = build_alert_message(
                match.rule,
                opp_for_msg,
                observations=match.observations,
                template=alert_template,
                include_rating=False,
                buy_premium_pct=buy_prem,
                sell_premium_pct=sell_prem,
            )
        availability_report = None
        trade_availability_service = getattr(
            app.state,
            "trade_availability_service",
            None,
        )
        if trade_availability_service is not None and not supersede_legacy_spread:
            try:
                with timed("diag"):
                    availability_report = await asyncio.wait_for(
                        build_opportunity_trade_availability_report(
                            trade_availability_service,
                            latest_opportunity or match.opportunity,
                        ),
                        timeout=getattr(app_settings, "alert_diagnostic_timeout_seconds", 20.0),
                    )
            except Exception as exc:  # Keep the original alert deliverable.
                logger.exception("trade availability alert enrichment failed")
                diagnostic_error = _exception_message(exc)
                if isinstance(exc, TimeoutError):
                    timeouts.append("diag")
                    diagnostic_error = "超时"
                availability_report = OpportunityTradeAvailabilityReport(
                    text=(
                        "【交易与充提状态】\n"
                        f"诊断：未知（{diagnostic_error}）\n"
                        "口径：诊断失败不等于交易或充提关闭；未发送探测订单。"
                    ),
                    opening_restricted=True,
                )
            latest_opportunity = _find_latest_opportunity(app, match.opportunity.id)
            if not is_big_spread:
                opp_for_msg = latest_opportunity or match.opportunity
                buy_prem, sell_prem = _opportunity_premiums(app, opp_for_msg)
                message = build_alert_message(
                    match.rule,
                    opp_for_msg,
                    observations=match.observations,
                    template=alert_template,
                    include_rating=False,
                    buy_premium_pct=buy_prem,
                    sell_premium_pct=sell_prem,
                )
            message = f"{message}\n\n{availability_report.text}"
        # Diagnostics may await network I/O. Honor newly saved mutes before card creation.
        if is_big_spread and getattr(app.state, "settings_repo", None) is not None:
            settings = await app.state.settings_repo.get_risk_settings()
        now_after_diag = datetime.now(UTC)
        fast_eligibility_failed = is_big_spread and (
            latest_opportunity is None
            or not big_spread_eligible(latest_opportunity, match.rule, settings, now_after_diag)
        )
        validation_failure = _latest_signal_validation_failure(
            match,
            latest_opportunity,
            settings,
            now_after_diag,
        )
        if fast_eligibility_failed:
            validation_failure = "最新机会已被路线屏蔽，或不满足大价差提醒的类型、黑名单、成交额、时效或身份条件"
        if validation_failure is not None:
            signal_condition_failure = True
            card_summary = "未创建（最新信号校验未通过）"
            message = (
                f"{message}\n\n"
                f"Astro: 最新信号校验未通过：{validation_failure}"
            )
        astro_alert_service: AstroAlertService | None = getattr(
            app.state,
            "astro_alert_service",
            None,
        )
        astro_processing_failed = False
        if (astro_alert_service is not None and not signal_condition_failure
                and not supersede_legacy_spread
                and (not is_big_spread or settings.big_spread_alert_auto_create)):
            try:
                card_settings = _astro_card_settings_for_opportunity(
                    astro_alert_service,
                    latest_opportunity,
                )
                if is_big_spread:
                    card_settings = (card_settings or AstroCardSettings()).model_copy(
                        update={"open_enabled": False},
                    )
                plan_failure = _astro_plan_validation_failure(
                    latest_opportunity,
                    card_settings,
                    open_gate_index=getattr(app.state, "exchange_open_gate", None),
                    astro_card_gate_monitor=getattr(app.state, "astro_card_gate_monitor", None),
                )
                if plan_failure is not None:
                    card_condition_failure = True
                    card_summary = "未创建（卡片参数校验未通过）"
                    message = (
                        f"{message}\n\n"
                        f"Astro: 卡片参数校验未通过：{plan_failure}"
                    )
                else:
                    order_book_timed_out = False
                    try:
                        with timed("orderbook"):
                            order_book_failure = await asyncio.wait_for(
                                _order_book_validation_failure(
                                    app,
                                    latest_opportunity,
                                    settings,
                                    card_settings,
                                ),
                                timeout=getattr(app_settings, "alert_orderbook_timeout_seconds", 15.0),
                            )
                    except TimeoutError:
                        order_book_timed_out = True
                        timeouts.append("orderbook")
                    if order_book_timed_out:
                        card_condition_failure = True
                        card_summary = "未创建（订单簿校验超时）"
                        message = f"{message}\n\nAstro: 订单簿校验超时"
                    elif order_book_failure is not None:
                        card_condition_failure = True
                        card_summary = "未创建（订单簿校验未通过）"
                        message = (
                            f"{message}\n\n"
                            f"Astro: 订单簿校验未通过：{order_book_failure}"
                        )
                    else:
                        orderbook_ran = (
                            getattr(app.state, "orderbook_validator", None) is not None
                            or _order_book_validation_failure is not _DEFAULT_ORDER_BOOK_VALIDATION_FAILURE
                        )
                        refreshed_opportunity = (
                            _find_latest_opportunity(app, match.opportunity.id)
                            if orderbook_ran
                            else latest_opportunity
                        )
                        if orderbook_ran:
                            latest_opportunity = refreshed_opportunity
                            if not is_big_spread:
                                opp_for_msg = latest_opportunity or match.opportunity
                                buy_prem, sell_prem = _opportunity_premiums(app, opp_for_msg)
                                message = build_alert_message(
                                    match.rule,
                                    opp_for_msg,
                                    observations=match.observations,
                                    template=alert_template,
                                    include_rating=False,
                                    buy_premium_pct=buy_prem,
                                    sell_premium_pct=sell_prem,
                                )
                                if availability_report is not None:
                                    message = f"{message}\n\n{availability_report.text}"
                        if is_big_spread and getattr(app.state, "settings_repo", None) is not None:
                            settings = await app.state.settings_repo.get_risk_settings()
                        recheck_now = datetime.now(UTC)
                        recheck_muted = is_big_spread and big_spread_is_muted(
                            refreshed_opportunity or match.opportunity, settings, recheck_now,
                        )
                        recheck_fast_failed = is_big_spread and (
                            recheck_muted
                            or refreshed_opportunity is None
                            or not big_spread_eligible(
                                refreshed_opportunity, match.rule, settings, recheck_now,
                            )
                        )
                        recheck_signal_failure = (
                            _latest_signal_validation_failure(
                                match,
                                refreshed_opportunity,
                                settings,
                                recheck_now,
                            )
                            if (orderbook_ran or is_big_spread)
                            else None
                        )
                        if recheck_fast_failed:
                            fast_eligibility_failed = True
                            recheck_signal_failure = (
                                "最新机会已被路线屏蔽，或不满足大价差提醒的类型、黑名单、成交额、时效或身份条件"
                            )
                        if recheck_signal_failure is not None:
                            signal_condition_failure = True
                            card_summary = "未创建（最新信号校验未通过）"
                            message = (
                                f"{message}\n\n"
                                f"Astro: 最新信号校验未通过：{recheck_signal_failure}"
                            )
                        elif is_big_spread and not settings.big_spread_alert_auto_create:
                            card_summary = "未创建（自动建卡未启用）"
                        else:
                            recheck_plan_failure = _astro_plan_validation_failure(
                                refreshed_opportunity,
                                card_settings,
                                open_gate_index=getattr(app.state, "exchange_open_gate", None),
                                astro_card_gate_monitor=getattr(app.state, "astro_card_gate_monitor", None),
                            )
                            if recheck_plan_failure is not None:
                                card_condition_failure = True
                                card_summary = "未创建（卡片参数校验未通过）"
                                message = (
                                    f"{message}\n\n"
                                    f"Astro: 卡片参数校验未通过：{recheck_plan_failure}"
                                )
                            else:
                                # No outer wait_for: cancelling add can leave an S7-B attempt
                                # unknown. Astro already enforces its own HTTP timeout.
                                with timed("astro"):
                                    if is_big_spread:
                                        astro_result = await astro_alert_service.handle_big_spread_alert(
                                            refreshed_opportunity, card_settings_override=card_settings,
                                        )
                                    else:
                                        astro_result = await astro_alert_service.handle_alert(
                                            refreshed_opportunity, card_settings_override=card_settings,
                                        )
                                if astro_result.status == "skipped" and astro_result.action in {
                                    "unsupported",
                                    "conflict",
                                }:
                                    card_condition_failure = True
                                if astro_result.status == "skipped" and astro_result.action == "existing":
                                    existing_card_skipped = True
                                if astro_result.status == "created":
                                    card_summary = "已建卡（未开仓，需手动开启）" if is_big_spread else "已创建"
                                    if is_big_spread:
                                        # A missing variant can be added alongside an already-open card.
                                        existing_summary = next(
                                            (part for part in astro_result.message.split("；")
                                             if part.startswith("已有卡片 ")),
                                            None,
                                        )
                                        if existing_summary:
                                            card_summary += f"；{existing_summary}"
                                elif astro_result.status == "updated":
                                    card_summary = "已更新"
                                elif astro_result.action == "existing":
                                    card_summary = astro_result.message if is_big_spread else "已有卡片"
                                else:
                                    card_summary = f"未创建（{astro_result.message[:80]}）"
                                message = f"{message}\n\n{astro_result.format_message()}"
            except Exception as exc:  # noqa: BLE001 - keep alert delivery independent.
                logger.exception("astro alert follow-up failed")
                astro_processing_failed = True
                card_summary = "未创建（Astro 处理失败）"
                message = f"{message}\n\nAstro: 处理失败，{_exception_message(exc)}"
        rating_header = build_alert_rating_header(
            match.rule,
            latest_opportunity or match.opportunity,
            include_reason=(
                alert_template.include_funding
                and alert_template.include_volume
                and alert_template.include_risk
            ),
            validation_failed=(
                signal_condition_failure
                or card_condition_failure
                or existing_card_skipped
                or astro_processing_failed
                or (
                    availability_report is not None
                    and availability_report.opening_restricted
                )
            ),
        )
        if is_big_spread:
            buy_prem, sell_prem = _opportunity_premiums(app, match.opportunity)
            message = build_big_spread_message(
                match.rule, match.opportunity,
                huge_spread_pct=settings.huge_spread_pct,
                card_summary=card_summary,
                availability_report=availability_report,
                buy_premium_pct=buy_prem,
                sell_premium_pct=sell_prem,
            )
        else:
            message = f"{rating_header}\n\n{message}"
        if alert_template.format == "compact" and not is_big_spread:
            opp_for_msg = latest_opportunity or match.opportunity
            buy_prem, sell_prem = _opportunity_premiums(app, opp_for_msg)
            message = build_alert_message(
                match.rule,
                opp_for_msg,
                template=alert_template,
                buy_premium_pct=buy_prem,
                sell_premium_pct=sell_prem,
            )
            message += f"\n卡片：{card_summary}"
            if availability_report is not None and availability_report.opening_restricted:
                message += "\n交易状态：需核实开仓可用性"
        if is_big_spread and getattr(app.state, "settings_repo", None) is not None:
            latest_settings = await app.state.settings_repo.get_risk_settings()
            if big_spread_is_muted(latest_opportunity or match.opportunity, latest_settings, datetime.now(UTC)):
                fast_eligibility_failed = True
                message += "；路线已屏蔽（big_spread_muted）"
        delisting_ctx: DelistingContextIndex | None = getattr(app.state, "delisting_context", None)
        if delisting_ctx is not None:
            ann_repo = getattr(app.state, "announcement_repo", None)
            if ann_repo is not None:
                try:
                    await asyncio.wait_for(
                        delisting_ctx.refresh_if_stale(ann_repo, now=datetime.now(UTC)),
                        timeout=0.4,
                    )
                except Exception:  # noqa: BLE001 - 告警链路下架索引刷新降级绝不阻断发送
                    pass
            target_opp = latest_opportunity or match.opportunity
            delist_note = delisting_ctx.format_alert_line(
                target_opp.symbol,
                buy_exchange=target_opp.buy_exchange,
                buy_market_type=target_opp.buy_market_type.value,
                sell_exchange=target_opp.sell_exchange,
                sell_market_type=target_opp.sell_market_type.value,
                buy_raw_symbol=target_opp.buy_raw_symbol,
                sell_raw_symbol=target_opp.sell_raw_symbol,
            )
            if delist_note:
                message = f"{message}；{delist_note}" if is_big_spread else f"{message}\n{delist_note}"
        clean_phone_message: str | None = None
        if fast_eligibility_failed or (not is_big_spread and (signal_condition_failure or existing_card_skipped)):
            status = "muted"
        elif supersede_legacy_spread:
            status = "muted"
            clean_phone_message = message
            message += "；已由半自动 semi-opp 接管" if is_big_spread else "\n\n已由半自动 semi-opp 接管"
        elif not is_big_spread and alert_template.suppress_when_card_conditions_fail and card_condition_failure:
            status = "muted"
        elif not getattr(app.state, "feishu_live_send_enabled", True):
            status = "muted"
            message += "；飞书实时发送未启用" if is_big_spread else "\n\n飞书实时发送未启用"
        else:
            try:
                async with write_lock:
                    for delivery_key in delivery_keys:
                        await delivery_store.mark_pending(delivery_key, datetime.now(UTC))
            except Exception:
                logger.exception("alert delivery pending write failed: %s", key)
                status = "pending_write_failed"
                return False
            try:
                delivery_message = (
                    f"⚠️ {message}"
                    if is_big_spread and card_summary.startswith("未创建") else message
                )
                # Feishu also has an HTTP timeout; do not cancel an in-flight send
                # with a new stage deadline or hold the database lock across it.
                with timed("feishu"):
                    await app.state.feishu_notifier.send_alert(
                        match.rule,
                        match.opportunity,
                        observations=match.observations,
                        template=alert_template,
                        prebuilt_text=delivery_message,
                    )
                message = delivery_message
                if not is_big_spread:
                    sent_ids = getattr(app.state, "alert_round_sent_ids", None)
                    if sent_ids is not None:
                        sent_ids.add(match.opportunity.id)
            except Exception as exc:  # noqa: BLE001 - preserve event even when webhook fails.
                status = "failed"
                if is_big_spread:
                    logger.error("big spread Feishu send failed: %s (%s)", key, type(exc).__name__)
                else:
                    message = f"{message}\n\n飞书发送失败：{exc}"
        event = AlertEvent(
            rule_id=match.rule.id,
            opportunity_id=match.opportunity.id,
            symbol=match.opportunity.symbol,
            status=status,
            message=message,
            created_at=datetime.now(UTC),
        )
        # 切流接管的大价差进入正常冷却（非 60s 退避重试），同时事件审计仍保留 muted 状态
        cooldown_status = (
            "sent"
            if (supersede_legacy_spread and not fast_eligibility_failed and status == "muted")
            else status
        )
        delivery_engine.record_delivery_result(match, cooldown_status, now=event.created_at)
        state_write_ok = True
        try:
            async with write_lock:
                for delivery_key in delivery_keys:
                    state = delivery_engine.export_state(delivery_key)
                    await delivery_store.record(
                        delivery_key, state.last_sent_at, state.retry_after, state.retry_attempts,
                    )
        except Exception:
            # The send already happened; still keep its audit event.
            logger.exception("alert delivery state write failed: %s", key)
            status = "state_write_failed"
            state_write_ok = False
        if is_big_spread and (
            status == "sent" or (supersede_legacy_spread and not fast_eligibility_failed)
        ):
            try:
                await _maybe_send_big_spread_phone(
                    app,
                    match,
                    settings,
                    clean_phone_message if clean_phone_message is not None else message,
                    event,
                    delivery_store,
                    write_lock,
                )
            except Exception as exc:
                # The text/card have already succeeded. Phone failures must never
                # change their status or leak multi-line SDK details/tracebacks.
                logger.warning("big spread phone urgent failed (%s)", type(exc).__name__)
                event.message += "；电话加急失败"
        try:
            async with write_lock:
                await event_repo.create(event)
        except Exception:
            logger.exception("alert event write failed: %s", key)
            status = "event_write_failed"
            return False
        return state_write_ok
    except asyncio.CancelledError:
        status = "cancelled"
        raise
    except Exception:
        status = "failed"
        logger.exception("alert match processing failed: %s", key)
        return False
    finally:
        alert_timing_logger.info(json.dumps(
            {"alert_timing": 1, "key": key, "symbol": match.opportunity.symbol,
             "status": status, **durations, "total_ms": (monotonic() - started) * 1000,
             "timeouts": timeouts},
            separators=(",", ":"),
        ))


class _AlertFilterTiming:
    """One local aggregation window per alert loop; no per-opportunity log traffic."""

    def __init__(self):
        self.started = monotonic()
        self.samples = []
        self.recomputed = 0
        self.retries = 0
        self.skipped = 0

    def record(self, filter_ms, recomputed, *, retries=0, skipped=False):
        from statistics import median

        self.samples.append(filter_ms)
        self.recomputed += recomputed
        self.retries += retries
        self.skipped += int(skipped)
        now = monotonic()
        if now - self.started < 300:
            return
        alert_timing_logger.info(json.dumps({"alert_filter_timing": {
            "count": len(self.samples),
            "filter_ms": {"p50": median(self.samples), "max": max(self.samples)},
            "recomputed": self.recomputed,
            "retries": self.retries,
            "skipped": self.skipped,
        }}, separators=(",", ":")))
        self.started = now
        self.samples.clear()
        self.recomputed = 0
        self.retries = 0
        self.skipped = 0


async def _run_alert_loop(app: FastAPI, interval_seconds: float, stop_event: asyncio.Event) -> None:
    last_delivery_prune: datetime | None = None
    filter_timing = _AlertFilterTiming()
    write_lock = asyncio.Lock()
    if not hasattr(app.state, "big_spread_alert_engine"):
        app.state.big_spread_alert_engine = BigSpreadAlertEngine()
    reject_logger = AlertRejectLogger()
    app_settings = getattr(app.state, "settings", Settings())
    while not stop_event.is_set():
        try:
            repo: AlertRuleRepository = app.state.alert_rule_repo
            event_repo: AlertEventRepository = app.state.alert_event_repo
            settings_repo: SettingsRepository | None = getattr(
                app.state,
                "settings_repo",
                None,
            )
            rules = await repo.list()
            settings = await settings_repo.get_risk_settings() if settings_repo is not None else RiskSettings()
            delivery_store: AlertDeliveryStore = app.state.alert_delivery_store
            prune_now = datetime.now(UTC)
            if last_delivery_prune is None or prune_now - last_delivery_prune >= timedelta(days=1):
                retention = max(
                    timedelta(days=7),
                    timedelta(seconds=max(settings.big_spread_alert_cooldown_seconds,
                                          settings.big_spread_alert_symbol_cooldown_seconds,
                                          max((rule.cooldown_seconds for rule in rules), default=0)))
                    + timedelta(days=1),
                )
                try:
                    await delivery_store.prune(prune_now - retention)
                except Exception:
                    logger.exception("alert delivery state prune failed")
                last_delivery_prune = prune_now
            alert_template = (
                await settings_repo.get_alert_message_template()
                if settings_repo is not None
                else AlertMessageTemplateSettings()
            )
            await _refresh_astro_runtime_settings(app, settings_repo)
            now = datetime.now(UTC)
            filter_started = monotonic()
            identity_validator = getattr(app.state, "market_validation", None)
            recomputed = 0
            for retries in range(3):  # Initial attempt plus at most two immediate retries.
                raw_opportunities = app.state.snapshot_store.get_opportunities()
                opportunities = filter_opportunities(
                    raw_opportunities, settings,
                )
                before_identity_ids = {item.id for item in opportunities}
                try:
                    if identity_validator is not None:
                        opportunities = await identity_validator.filter_opportunities_async(
                            opportunities, settings,
                        )
                except AlertFilterChanged:
                    recomputed += identity_validator.last_filter_recomputed
                    if retries < 2:
                        continue
                    filter_timing.record(
                        (monotonic() - filter_started) * 1000, recomputed,
                        retries=retries, skipped=True,
                    )
                    raise
                if identity_validator is not None:
                    recomputed += identity_validator.last_filter_recomputed
                break
            filter_timing.record(
                (monotonic() - filter_started) * 1000, recomputed,
                retries=retries, skipped=False,
            )
            fast_opportunities = opportunities
            identity_rejected_ids = before_identity_ids - {item.id for item in opportunities}
            opportunities = filter_opportunities_by_alert_rules(
                opportunities,
                rules,
                settings,
                now=now,
            )
            matches = app.state.alert_engine.evaluate(opportunities, rules, now=now, risk_settings=settings)
            qualified_by_id = {item.id: item for item in fast_opportunities}
            reject_logger.log_round(
                [qualified_by_id.get(item.id, item) for item in raw_opportunities],
                rules, settings, app.state.alert_engine, matches, now,
                identity_rejected_ids=identity_rejected_ids,
            )
            try:
                matches += app.state.big_spread_alert_engine.evaluate(
                    fast_opportunities, rules, now=now, risk_settings=settings,
                )
            except Exception:
                logger.exception("big spread alert evaluation failed")
            app.state.alert_round_sent_ids = set()
            concurrency = getattr(
                app_settings, "alert_match_concurrency", Settings.alert_match_concurrency,
            )
            semaphore = asyncio.Semaphore(concurrency)
            matches_by_symbol: dict[str, list[AlertMatch]] = {}
            for match in matches:
                matches_by_symbol.setdefault(match.opportunity.symbol, []).append(match)
            # At concurrency=1 preserve even interleaved symbols in the original order.
            groups = [matches] if concurrency == 1 else list(matches_by_symbol.values())

            async def process_bounded(group: list[AlertMatch]) -> bool:
                async with semaphore:
                    group_ok = True
                    for match in group:
                        if (match.rule.id == BIG_SPREAD_RULE_ID
                                and match.opportunity.id in app.state.alert_round_sent_ids):
                            continue
                        try:
                            match_ok = await _process_alert_match(
                                app, match, settings, alert_template,
                                delivery_store, event_repo, write_lock,
                                app_settings,
                            )
                        except Exception:
                            if match.rule.id != BIG_SPREAD_RULE_ID:
                                raise
                            logger.exception("big spread alert processing failed")
                            match_ok = False
                        group_ok = group_ok and match_ok
                    return group_ok

            # First-seen symbol order preserves ordinary match order at admission;
            # keeping the permit for the whole group serializes same-symbol matches.
            tasks = [asyncio.create_task(process_bounded(group)) for group in groups]
            try:
                results = await asyncio.gather(*tasks)
            except asyncio.CancelledError:
                # gather does not cancel siblings when a child itself is cancelled.
                # Drain them before leaving the round so no match is orphaned.
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
        except AlertFilterChanged:
            beat("alert-loop", ok=False)
            logger.warning("alert filtering skipped after 2 retries: mapping or snapshot kept changing")
        except Exception:
            beat("alert-loop", ok=False)
            logger.exception("alert loop failed")
        else:
            beat("alert-loop", ok=all(results))
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except TimeoutError:
            continue


async def _send_index_component_alert(app: FastAPI, message: str) -> None:
    notifier = getattr(app.state, "feishu_notifier", None)
    if notifier is None:
        return
    await notifier.send_text(message)


async def _run_phone_price_alert_loop(
    app: FastAPI,
    interval_seconds: float,
    stop_event: asyncio.Event,
) -> None:
    while not stop_event.is_set():
        try:
            repo: PhonePriceAlertRuleRepository = app.state.phone_price_alert_rule_repo
            event_repo: PhonePriceAlertEventRepository = app.state.phone_price_alert_event_repo
            engine: PhonePriceAlertEngine = getattr(
                app.state,
                "phone_price_alert_engine",
                PhonePriceAlertEngine(),
            )
            app.state.phone_price_alert_engine = engine
            now = datetime.now(UTC)
            matches = engine.evaluate(
                app.state.snapshot_store.get_markets(),
                await repo.list(),
                now=now,
            )
            for match in matches:
                status = "sent"
                message = build_phone_price_alert_message(match, observed_at=now)
                try:
                    await app.state.feishu_notifier.send_phone_urgent_text(message)
                except Exception as exc:  # noqa: BLE001 - keep event history even if phone fails.
                    status = "failed"
                    message = f"{message}\n\nFeishu phone urgent failed: {exc}"
                await event_repo.create(
                    PhonePriceAlertEvent(
                        rule_id=match.rule.id,
                        symbol=match.market.symbol,
                        exchange=match.market.exchange,
                        market_type=match.market.market_type,
                        price_field=match.resolved_price_field,
                        condition=match.rule.condition,
                        target_price=match.rule.target_price,
                        observed_price=match.observed_price,
                        status=status,
                        message=message,
                        created_at=now,
                    )
                )
        except Exception:
            logger.exception("phone price alert loop failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except TimeoutError:
            continue


def create_app(
    snapshot_store: SnapshotStore | None = None,
    settings: Settings | None = None,
    start_collector: bool = False,
    start_background_workers: bool = True,
) -> FastAPI:
    if start_collector and not start_background_workers:
        raise ValueError("start_collector requires start_background_workers")
    app_settings = settings or get_settings()
    disabled = app_settings.disabled_features
    store = snapshot_store or SnapshotStore()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        stop_event = asyncio.Event()
        bn_offhours_db = None
        options_monitor_db = None
        query_http_client = httpx.AsyncClient(
            timeout=PAIR_SPREAD_TIMEOUT,
            headers=DEFAULT_HEADERS,
            follow_redirects=True,
            limits=DEFAULT_LIMITS,
            http2=False,
            trust_env=True,
        )
        pair_spread_shared_cache = PairSpreadSharedCache()
        app.state.pair_spread_shared_cache = pair_spread_shared_cache
        injected_pair_factory = False
        if app.state.pair_spread_query_service_factory is None:
            app.state.pair_spread_query_service_factory = (
                lambda: PairSpreadQueryService(
                    client=query_http_client,
                    shared_cache=pair_spread_shared_cache,
                )
            )
            injected_pair_factory = True
        injected_premium_factory = False
        if app.state.premium_index_query_service_factory is None:
            app.state.premium_index_query_service_factory = (
                lambda: PremiumIndexQueryService(
                    client=query_http_client,
                    shared_cache=pair_spread_shared_cache,
                )
            )
            injected_premium_factory = True
        injected_stats_query_service = False
        if getattr(app.state.instrument_statistics_service, "query_service", None) is None:
            app.state.instrument_statistics_service.query_service = PairSpreadQueryService(
                client=query_http_client,
                shared_cache=pair_spread_shared_cache,
            )
            injected_stats_query_service = True
        app.state.hyperliquid_bbo_stream = None
        app.state.gate_bbo_runtime = GateBboRuntime(app_settings, store)
        if getattr(app.state, "astro_card_live_bbo", None) is None:
            app.state.astro_card_live_bbo = AstroCardLiveBboService()
        if not app.state.settings.dashboard_password:
            logger.warning("DASHBOARD_PASSWORD is empty; protected API routes deny access unless explicit non-production auth bypass is enabled")
        db_path = _sqlite_path(app_settings)
        _ensure_database_parent(db_path)
        # A named memory database gives the price monitor its own transaction
        # while keeping its settings and events visible on the business connection.
        in_memory = db_path == ":memory:"
        business_path = f"file:radar-{uuid4().hex}?mode=memory&cache=shared" if in_memory else db_path
        db = await connect_database(business_path, recover_stale_snapshots=True, uri=in_memory)
        await initialize_schema(db)
        app.state.db = db
        app.state.shadow_runtime = ShadowRuntime(app_settings, store)
        await app.state.shadow_runtime.initialize(db)
        app.state.auth_store = await AuthStore.open(db_path)
        attempts_db = (
            db if db_path == ":memory:" else await connect_database(db_path, cache_size_kib=1024)
        )
        if attempts_db is not db:
            # A post-create mark that times out leaves the route unknown; wait longer.
            await attempts_db.execute("PRAGMA busy_timeout=15000")
        app.state.astro_alert_service.attempts = AstroCardAttemptRepository(attempts_db)
        drafts_db = (
            db if db_path == ":memory:" else await connect_database(db_path, cache_size_kib=1024)
        )
        if drafts_db is not db:
            await drafts_db.execute("PRAGMA busy_timeout=10000")
        app.state.astro_draft_store = AstroDraftStore(db=drafts_db)
        await app.state.astro_draft_store.initialize_from_db()
        app.state.web_astro_card_service = WebAstroCardService(
            drafts_db,
            app.state,
            db_lock=app.state.astro_draft_store._db_lock,
        )
        await app.state.web_astro_card_service.initialize()
        app.state.event_intel_context = EventIntelContextReader(
            app_settings.event_intel_export_dir,
            stale_seconds=app_settings.event_intel_stale_seconds,
        )
        excluded_semi = app_settings.semi_signal_excluded_exchange_set
        app.state.fake_opportunity_scorer = FakeOpportunityScorer(max_markets=8_000, max_series=1_000)
        app.state.semi_spread_baseline = RollingSpreadBaseline()
        await app.state.semi_spread_baseline.backfill_from_history(db, excluded_exchanges=excluded_semi)
        semi_db = (
            db if db_path == ":memory:" else await connect_database(db_path, cache_size_kib=1024)
        )
        semi_db_lock = asyncio.Lock()
        app.state.semi_signal_repo = SemiSignalRepository(semi_db, db_lock=semi_db_lock)
        app.state.semi_feedback_store = SemiFeedbackStore(semi_db, db_lock=semi_db_lock)
        try:
            await app.state.semi_feedback_store.outcome_tracker.restore_pending_from_db()
        except Exception:  # noqa: BLE001 - 后验重启恢复降级绝不阻断服务启动
            logger.exception("semi_feedback_store outcome tracker restore failed")
        app.state.semi_signal_dispatcher = SemiSignalDispatcher(
            app.state.semi_signal_repo,
            base_url=app_settings.pingdeck_base_url,
            hook_token=app_settings.pingdeck_semi_opp_token,
            web_base_url=app_settings.semi_triage_web_base_url,
            push_enabled=app_settings.semi_auto_push_enabled,
        )
        app.state.huice_v23_shadow = HuiceV23ShadowEvaluator(
            mode=app_settings.huice_v23_strategy_mode,
            account_equity_usdt=app_settings.huice_v23_account_equity_usdt,
        )
        app.state.delisting_context = DelistingContextIndex()
        app.state.dividend_context = DividendContextIndex(event_intel=app.state.event_intel_context)
        app.state.premium_funding_memory = RollingPremiumFundingMemory()
        app.state.funding_rule_index = FundingRuleChangeIndex()
        app.state.exchange_open_gate = ExchangeOpenGateIndex()
        # astro_alert_service 在 create_app() 同步阶段创建，须在此处后置注入避免构造期倒挂。
        if getattr(app.state, "astro_alert_service", None) is not None:
            app.state.astro_alert_service.open_gate_index = app.state.exchange_open_gate
            app.state.astro_alert_service.gate_monitor = getattr(app.state, "astro_card_gate_monitor", None)
        app.state.interval_transition_tracker = FundingIntervalTransitionTracker(
            store=store,
            premium_funding_memory=app.state.premium_funding_memory,
            funding_rule_index=app.state.funding_rule_index,
            enabled=app_settings.interval_transition_tracker_enabled,
        )
        app.state.triage_dossier_service = TriageDossierService(
            baseline=app.state.semi_spread_baseline,
            event_intel=app.state.event_intel_context,
            excluded_signal_exchanges=excluded_semi,
            delisting_index=app.state.delisting_context,
            dividend_index=app.state.dividend_context,
            premium_funding_memory=app.state.premium_funding_memory,
            funding_rule_index=app.state.funding_rule_index,
            open_gate_index=app.state.exchange_open_gate,
            interval_transition_tracker=app.state.interval_transition_tracker,
        )
        app.state.semi_signal_engine = SemiSignalEngine(
            baseline=app.state.semi_spread_baseline,
            event_intel=app.state.event_intel_context,
            orderbook_validator=None,
            repo=app.state.semi_signal_repo,
            excluded_signal_exchanges=excluded_semi,
            delisting_index=app.state.delisting_context,
            dividend_index=app.state.dividend_context,
            premium_funding_memory=app.state.premium_funding_memory,
            funding_rule_index=app.state.funding_rule_index,
            open_gate_index=app.state.exchange_open_gate,
            semi_confluence_mode=app_settings.semi_confluence_mode,
            interval_transition_tracker=app.state.interval_transition_tracker,
            semi_interval_transition_mode=app_settings.semi_interval_transition_mode,
            semi_relaxed_trial_enabled=app_settings.semi_relaxed_trial_enabled,
            feedback_store=app.state.semi_feedback_store,
        )
        app.state.structural_ambush_service = StructuralAmbushService(
            app_state=app.state,
            enabled=app_settings.structural_ambush_enabled,
            hydrate_delay_seconds=app_settings.structural_ambush_hydrate_delay_seconds,
            poll_interval_seconds=app_settings.structural_ambush_poll_seconds,
            keep_top_n=app_settings.history_keep_top_n,
            min_volume_crypto_usdt=app_settings.structural_ambush_min_volume_crypto_usdt,
            min_volume_hip3_usdt=app_settings.structural_ambush_min_volume_hip3_usdt,
            hip3_max_book_spread_pct=app_settings.structural_ambush_hip3_max_book_spread_pct,
        )
        main_db_retention_lock = asyncio.Lock()
        app.state.main_db_retention_lock = main_db_retention_lock
        app.state.alert_rule_repo = AlertRuleRepository(db)
        app.state.alert_event_repo = AlertEventRepository(db, db_lock=main_db_retention_lock)
        app.state.phone_price_alert_rule_repo = PhonePriceAlertRuleRepository(db)
        app.state.phone_price_alert_event_repo = PhonePriceAlertEventRepository(db, db_lock=main_db_retention_lock)
        app.state.shadow_prune_repo = ShadowTradeRepository(db, lock=main_db_retention_lock)
        mobile_db = db
        if db_path != ":memory:":
            # A timed-out aiosqlite await cannot cancel a queued SQLite statement.
            # Keep it off the delivery connection and commit the INSERT atomically.
            mobile_db = await aiosqlite.connect(db_path, isolation_level=None, timeout=0.9)
            mobile_db.row_factory = aiosqlite.Row
            await mobile_db.execute("PRAGMA synchronous=NORMAL")
            await mobile_db.execute("PRAGMA temp_store=MEMORY")
            await mobile_db.execute("PRAGMA cache_size=-1024")
        app.state.mobile_alert_repo = MobileAlertRepository(mobile_db)
        app.state.mobile_pins_repo = MobilePinsRepository(mobile_db)
        from app.services.mobile_summary import MobileSummaryCache

        app.state.mobile_summary_cache = MobileSummaryCache()
        inbox_db = await aiosqlite.connect(business_path, isolation_level=None, uri=in_memory)
        inbox_db.row_factory = aiosqlite.Row
        if not in_memory:
            await inbox_db.execute("PRAGMA synchronous=NORMAL")
            await inbox_db.execute("PRAGMA temp_store=MEMORY")
            await inbox_db.execute("PRAGMA cache_size=-1024")
        app.state.mobile_inbox = MobileInbox(inbox_db, app_settings.mobile_inbox_dir)
        app.state.mobile_push_repo = MobilePushRepository(
            mobile_db, app.state.auth_store.db if db_path == ":memory:" else None,
        )
        app.state.fcm = FcmClient(app_settings.fcm_service_account_json_b64)

        async def load_push_summary():
            request = Request({"type": "http", "app": app})
            client = app.state.astro_client
            fetch_ok = False
            try:
                use_readonly = (
                    callable(getattr(client, "list_pairs_cached_readonly", None))
                    and not (
                        getattr(client, "_pairs_readonly_cache", None) is None
                        and getattr(client, "_pairs_cache", None) is not None
                    )
                )
                pairs = await (
                    client.list_pairs_cached_readonly()
                    if use_readonly
                    else client.list_pairs_cached()
                )
                fetch_ok = True
            except AstroClientError:
                # Preserve the last positions on an Astro outage. Summary computes
                # staleness using the original publication time and collector quotes.
                pairs = getattr(client, "_pairs_readonly_cache", None)
                if pairs is None:
                    pairs = getattr(client, "_pairs_cache", None)
                if pairs is None:
                    missing = await build_mobile_summary(request, [])
                    missing.stale = True
                    missing._astro_fetch_ok = False
                    return missing
            summary_obj = await build_mobile_summary(request, pairs)
            summary_obj._astro_fetch_ok = fetch_ok
            return summary_obj

        def _is_astro_configured() -> bool:
            client = getattr(app.state, "astro_client", None)
            cfg = getattr(client, "config", None)
            return bool(getattr(cfg, "configured", False))

        app.state.astro_trade_journal_repo = AstroTradeJournalRepository(mobile_db)
        app.state.astro_trade_journal = AstroTradeJournalService(
            app.state.astro_trade_journal_repo,
            app.state,
            is_astro_configured=_is_astro_configured,
            wait_for_collector=start_collector,
        )
        app.state.mobile_push = MobilePushService(
            app.state.mobile_push_repo,
            app.state.fcm,
            load_push_summary,
            trade_journal=app.state.astro_trade_journal,
        )
        app.state.mobile_card_control = MobileCardControl(MobileOpsRepository(mobile_db), app.state)
        app.state.feishu_notifier.mobile_push = app.state.mobile_push

        async def prune_mobile_alerts(*, max_batches: int | None = None) -> bool:
            now = datetime.now(UTC)
            try:
                await app.state.astro_trade_journal_repo.prune(now)
            except Exception:
                logger.warning("Failed to prune astro trade journal history")
            if not db_retention_enabled():
                return False
            hit_batch_cap = False
            batch_limit_rows = (max_batches * 1000) if max_batches is not None else None
            alert_days = alert_events_retention_days(app_settings.alert_events_retention_days)
            try:
                deleted_mob = await app.state.mobile_alert_repo.prune(
                    now,
                    retention_days=alert_days,
                    max_batches=max_batches,
                )
                if batch_limit_rows is not None and deleted_mob >= batch_limit_rows:
                    hit_batch_cap = True
            except Exception:
                logger.warning("Failed to prune mobile alert history")
            cutoff = now - timedelta(days=alert_days)
            for repo_attr, label in (
                ("alert_event_repo", "alert event history"),
                ("phone_price_alert_event_repo", "phone price alert event history"),
            ):
                repo = getattr(app.state, repo_attr, None)
                prune_fn = getattr(repo, "prune", None)
                if callable(prune_fn):
                    try:
                        deleted_evt = await prune_fn(cutoff, max_batches=max_batches)
                        if batch_limit_rows is not None and isinstance(deleted_evt, int) and deleted_evt >= batch_limit_rows:
                            hit_batch_cap = True
                    except Exception:
                        logger.warning("Failed to prune %s", label)
            if not app_settings.shadow_enabled:
                shadow_repo = getattr(app.state, "shadow_prune_repo", None)
                if shadow_repo is not None:
                    try:
                        deleted_sh = await shadow_repo.prune(
                            now,
                            retention_days=shadow_trades_retention_days(app_settings.shadow_retention_days),
                            max_batches=max_batches,
                        )
                        if batch_limit_rows is not None and isinstance(deleted_sh, int) and deleted_sh >= batch_limit_rows:
                            hit_batch_cap = True
                    except Exception:
                        logger.warning("Failed to prune shadow trade history")
            if not hit_batch_cap:
                try:
                    await maybe_incremental_vacuum(db, max_pages=500, lock=main_db_retention_lock)
                except Exception:
                    logger.warning("Failed to run incremental vacuum on main database")
            return hit_batch_cap

        # 启动阶段最多同步裁剪 2 批（<=2000 行/表，<=50ms sleep），海量历史积压转交后台任务在就绪后继续平滑排空
        startup_backlog_remaining = await prune_mobile_alerts(max_batches=2)

        async def daily_alert_retention():
            if startup_backlog_remaining and not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=5.0)
                except TimeoutError:
                    await prune_mobile_alerts()
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=86400)
                except TimeoutError:
                    await prune_mobile_alerts()
        app.state.feishu_notifier.event_repo = app.state.mobile_alert_repo
        app.state.alert_delivery_store = AlertDeliveryStore(db)
        await _restore_alert_delivery_state(app)
        app.state.hyperliquid_trade_status_watch_repo = HyperliquidTradeStatusWatchRepository(db)
        app.state.trade_availability_watch_repo = TradeAvailabilityWatchRepository(db)
        exchange_adapters = (
            default_exchange_adapters()
            if (
                app.state.trade_availability_service is None
                or start_collector
                or (start_background_workers and app_settings.bn_offhours_funding_enabled)
            )
            else []
        )
        if start_collector:
            for adapter in exchange_adapters:
                if isinstance(adapter, GateAdapter):
                    adapter.bbo_runtime = app.state.gate_bbo_runtime
                    adapter.batch_quotes_executable = app_settings.gate_batch_quotes_executable
            if start_background_workers and app_settings.hl_bbo_enabled:
                hyperliquid_adapter = next(
                    (adapter for adapter in exchange_adapters if isinstance(adapter, HyperliquidAdapter)),
                    None,
                )
                if hyperliquid_adapter is not None:
                    bbo_stream = HyperliquidBboStream(
                        max_coins=app_settings.hl_bbo_max_coins,
                        max_age_seconds=app_settings.hl_bbo_max_age_seconds,
                    )
                    app.state.hyperliquid_bbo_stream = bbo_stream
                    hyperliquid_adapter.bbo_stream = bbo_stream
        if app.state.trade_availability_service is None:
            app.state.trade_availability_service = TradeAvailabilityService(
                store,
                exchange_adapters,
                app.state.hyperliquid_trade_status_service,
            )
        app.state.settings_repo = SettingsRepository(db)
        # Isolate watch writes from the mobile push repository's schema savepoint.
        price_watch_db = await connect_database(
            business_path, uri=in_memory, cache_size_kib=None if in_memory else 1024,
        )
        app.state.mobile_price_watch = MobilePriceWatch(
            MobilePriceWatchRepository(price_watch_db), store,
            app.state.settings_repo.get_risk_settings, app.state.mobile_push,
        )
        identity_db = (
            db if db_path == ":memory:" else await connect_database(db_path, cache_size_kib=1024)
        )
        app.state.market_identity_repo = MarketIdentityRepository(identity_db)
        app.state.market_validation = MarketValidationService(app.state.market_identity_repo, store)
        await app.state.market_validation.initialize(seed_reviewed=start_collector)
        app.state.market_identity_catalog = OfficialMarketIdentityCatalog(app.state.market_validation)
        app.state.astro_alert_service.market_validation = app.state.market_validation
        app.state.account_connection_service = AccountConnectionService(
            AccountConnectionRepository(db),
            master_key=app_settings.account_credentials_master_key,
            dashboard_password=app_settings.dashboard_password,
        )

        def _reconcile_price_lookup(coin: str) -> float | None:
            target = (coin or "").strip().upper()
            if not target:
                return None
            want = {f"{target}USDT", f"{target}USDC"}
            markets = store.get_markets() if hasattr(store, "get_markets") else []
            for m in markets:
                if getattr(m, "symbol", "") in want:
                    px = getattr(m, "mark_price", None) or getattr(m, "bid", None)
                    if isinstance(px, (int, float)) and px > 0:
                        return float(px)
            return None

        app.state.astro_trade_reconciler = AstroTradeReconcilerService(
            app.state.astro_trade_journal_repo,
            account_connection_service=app.state.account_connection_service,
            settings=app_settings,
            http_client=query_http_client,
            price_lookup=_reconcile_price_lookup,
        )
        app.state.astro_trade_journal.reconciler = app.state.astro_trade_reconciler
        if getattr(app.state, "trade_availability_service", None) is not None:
            app.state.trade_availability_service.account_connection_service = (
                app.state.account_connection_service
            )
        app.state.account_position_service.set_dynamic_provider_loader(
            app.state.account_connection_service.providers
        )
        app.state.astro_alert_service.risk_settings_loader = (
            app.state.settings_repo.get_risk_settings
        )
        preadd_notifier = getattr(app.state, "feishu_notifier", None)
        preadd_alert_sender = (
            preadd_notifier.send_text
            if (
                getattr(preadd_notifier, "can_send_text", False)
                or getattr(getattr(preadd_notifier, "config", None), "webhook_url", "")
            )
            else None
        )
        app.state.astro_preadd_service = AstroPreaddService(
            store,
            app.state.settings_repo,
            app.state.astro_alert_service,
            alert_sender=preadd_alert_sender,
        )
        app.state.history_repo = OpportunityHistoryRepository(
            db,
            max_auto_vacuum_bytes=app_settings.history_auto_vacuum_max_db_bytes,
            vacuum_lock=main_db_retention_lock,
        )
        app.state.index_component_repo = IndexComponentRepository(db)
        app.state.announcement_repo = AnnouncementRepository(db)
        text_alert_sender = (
            (lambda message: _send_index_component_alert(app, message))
            if app_settings.feishu_live_send_enabled
            else None
        )
        app.state.pair_spread_funding_recorder = PairSpreadFundingRecorder(PairSpreadFundingRepository(db))
        preset_db = (
            db if db_path == ":memory:" else await connect_database(db_path, cache_size_kib=1024)
        )
        app.state.pair_spread_preset_repo = PairSpreadPresetRepository(preset_db)
        # 共享同一连接级锁，避免预设与对比组并发读写 preset_db（或 :memory: db）时事务交错丢写。
        app.state.pair_spread_compare_group_repo = PairSpreadCompareGroupRepository(
            preset_db,
            write_lock=app.state.pair_spread_preset_repo._write_lock,
        )
        app.state.index_component_auto_watch = IndexComponentAutoWatchService(
            app.state.index_component_repo,
            app.state.settings_repo,
            app.state.pair_spread_preset_repo,
            app.state.astro_client,
        )
        app.state.hyperliquid_trade_status_monitor = HyperliquidTradeStatusMonitor(
            app.state.hyperliquid_trade_status_watch_repo,
            app.state.hyperliquid_trade_status_service,
            alert_sender=text_alert_sender,
        )
        app.state.trade_availability_monitor = TradeAvailabilityMonitor(
            app.state.trade_availability_watch_repo,
            app.state.trade_availability_service,
            alert_sender=text_alert_sender,
        )
        # 期权雷达二期 M3 监控专用 512 KiB SQLite 连接与服务（初始化失败仅降级，绝不阻断主应用）。
        try:
            options_monitor_db = await connect_options_monitor_db(business_path, uri=in_memory)
            options_monitor_repo = OptionsMonitorRepository(options_monitor_db)
            app.state.options_monitor_db = options_monitor_db
            app.state.options_monitor_repo = options_monitor_repo
            app.state.options_radar_monitor = OptionsRadarMonitor(
                options_monitor_repo,
                app.state.options_put_service,
                app.state.options_radar_service,
                app.state.feishu_notifier,
                env_monitor_enabled=app_settings.options_radar_monitor_enabled,
                env_notify_enabled=app_settings.options_radar_monitor_notify_enabled,
                feishu_live_send_enabled=app_settings.feishu_live_send_enabled,
                feishu_webhook_configured=bool(
                    app_settings.feishu_live_send_enabled
                    and app_settings.feishu_webhook_enabled
                    and app_settings.feishu_webhook_url.strip()
                ),
                feishu_journal_only=bool(
                    app_settings.feishu_live_send_enabled
                    and not app_settings.feishu_webhook_enabled
                ),
            )
        except Exception as exc:  # noqa: BLE001 - 可选监控初始化失败绝不阻断主应用启动
            logger.warning(
                "期权雷达监控初始化失败，已降级继续启动: error=%s",
                type(exc).__name__,
            )
            app.state.options_radar_monitor = None
            app.state.options_monitor_repo = None
            app.state.options_monitor_db = None
            if options_monitor_db is not None and options_monitor_db is not db:
                try:
                    await options_monitor_db.close()
                except Exception as close_exc:  # noqa: BLE001
                    logger.warning(
                        "期权雷达监控初始化失败后关闭连接异常: error=%s",
                        type(close_exc).__name__,
                    )
            options_monitor_db = None
        # Fresh supervisor per lifespan so the same app can start again after stop().
        supervisor = TaskSupervisor()
        app.state.task_supervisor = supervisor
        if start_background_workers and app_settings.memory_probe_enabled:
            supervisor.enable_memory_probe()
        supervisor.start("event-loop-lag", supervisor.loop_lag.run, restart=True, critical=False)
        gc_pause_monitor = GcPauseMonitor()
        app.state.gc_pause_monitor = gc_pause_monitor
        supervisor.start("gc-pause-log", gc_pause_monitor.run, restart=False, critical=False)
        loop_stall_watchdog = LoopStallWatchdog(gc_monitor=gc_pause_monitor)
        app.state.loop_stall_watchdog = loop_stall_watchdog
        if loop_stall_watchdog.enabled:
            supervisor.start(
                "loop-stall-watchdog", loop_stall_watchdog.run, restart=False, critical=False,
            )
        if start_background_workers:
            # 在任何后台 worker 与辅助连接启动前预完成 mobile_push_devices 建表迁移，避免与后台查询或首个 HTTP 写事务撞锁，同时保留关闭后台时的懒迁移语义
            await app.state.mobile_push_repo._ensure_schema()
            binance_adapter = next((a for a in exchange_adapters if a.name == "binance"), None)
            schedule_fetcher = getattr(binance_adapter, "fetch_trading_schedule", None)
            if schedule_fetcher is not None and (
                start_collector or app_settings.bn_offhours_funding_enabled
            ):
                async def refresh_trading_schedule():
                    while not stop_event.is_set():
                        ok = False
                        try:
                            snapshot = await app.state.binance_trading_schedule_cache.ensure_fresh(schedule_fetcher)
                            ok = snapshot is not None
                            if not ok:
                                logger.warning("No usable Binance TradFi trading schedule")
                        except Exception:
                            logger.warning("Failed to refresh Binance TradFi trading schedule", exc_info=True)
                        beat("bn-tradfi-schedule", ok)
                        try:
                            await asyncio.wait_for(stop_event.wait(), timeout=1800.0)
                        except TimeoutError:
                            pass

                _start_background_task(supervisor, refresh_trading_schedule, name="bn-tradfi-schedule")
            if app_settings.bn_offhours_funding_enabled:
                try:
                    bn_offhours_db = await connect_database(business_path, cache_size_kib=512, uri=in_memory)
                    app.state.bn_offhours_funding_monitor = BnOffhoursFundingMonitor(
                        BnOffhoursFundingRepository(bn_offhours_db),
                        store,
                        {adapter.name: adapter for adapter in exchange_adapters},
                        app.state.binance_trading_schedule_cache,
                        config=app_settings.bn_offhours_funding_config,
                        notifier=app.state.feishu_notifier,
                        settings_repo=app.state.settings_repo,
                        notify_enabled=app_settings.bn_offhours_funding_notify_enabled,
                        feishu_live_send_enabled=app_settings.feishu_live_send_enabled,
                        schedule_fetcher=schedule_fetcher,
                    )
                    _start_background_task(
                        supervisor, lambda: app.state.bn_offhours_funding_monitor.run(stop_event),
                        name="bn-offhours-funding",
                    )
                except Exception:
                    logger.exception("Failed to initialize bn-offhours-funding monitor; continuing without it")
                    app.state.bn_offhours_funding_monitor = None
                    if bn_offhours_db is not None and bn_offhours_db is not db:
                        try:
                            await bn_offhours_db.close()
                        except Exception:
                            logger.warning(
                                "Failed to close bn-offhours-funding database after init failure",
                                exc_info=True,
                            )
                    bn_offhours_db = None
            _start_background_task(supervisor, daily_alert_retention, name="mobile-alert-retention")
            eqn_news = EqnNewsMonitor(app.state.settings_repo, app.state.feishu_notifier)
            _start_background_task(supervisor, lambda: eqn_news.run(stop_event), name="eqn-news")
            _start_background_task(supervisor, lambda: app.state.mobile_push.run(stop_event), name="mobile-push")
            _start_background_task(
                supervisor, lambda: app.state.mobile_price_watch.run(stop_event), name="mobile-price-watch",
            )
            _start_background_task(
                supervisor,
                lambda: app.state.pair_spread_funding_recorder.run(stop_event),
                name="pair-spread-funding-recorder",
            )
            _start_background_task(
                supervisor,
                lambda: app.state.hyperliquid_trade_status_monitor.run(stop_event),
                name="hyperliquid-trade-status-monitor",
            )
            _start_background_task(
                supervisor,
                lambda: app.state.trade_availability_monitor.run(stop_event),
                name="trade-availability-monitor",
            )
            if (
                app_settings.options_radar_monitor_enabled
                and app.state.options_radar_monitor is not None
            ):
                _start_background_task(
                    supervisor,
                    lambda: app.state.options_radar_monitor.run_loop(stop_event),
                    name=MONITOR_TASK_NAME,
                )
        collector: MarketCollector | None = None
        announcement_provider = None
        ah_anchor_db = None
        if start_collector:
            _start_background_task(
                supervisor,
                lambda: app.state.market_identity_catalog.run(
                    stop_event,
                    startup_delay_seconds=app_settings.market_identity_catalog_startup_delay_seconds,
                ),
                name="market-identity-catalog",
            )
            if start_background_workers:
                await app.state.gate_bbo_runtime.start()
            if app.state.hyperliquid_bbo_stream is not None:
                bbo_stream = app.state.hyperliquid_bbo_stream
                _start_background_task(
                    supervisor, lambda: bbo_stream.run(stop_event), name="hyperliquid-bbo",
                )
            if start_background_workers and getattr(app.state, "astro_card_live_bbo", None) is not None:
                live_bbo_service = app.state.astro_card_live_bbo
                _start_background_task(
                    supervisor,
                    lambda: live_bbo_service.run(stop_event),
                    name="astro-card-live-bbo",
                )
            app.state.market_validation.set_adapters(exchange_adapters)
            history_recorder = OpportunityHistoryRecorder(
                app.state.history_repo,
                app_settings.history_settings,
            )
            index_component_monitor = IndexComponentMonitor(
                app.state.index_component_repo,
                alert_sender=text_alert_sender,
                auto_watch=app.state.index_component_auto_watch,
                notification_settings_loader=app.state.settings_repo.get_index_component_notification_settings,
            )
            app.state.index_component_monitor = index_component_monitor
            index_component_provider_classes = {
                "binance": BinanceIndexComponentProvider,
                "okx": OKXIndexComponentProvider,
                "bybit": BybitIndexComponentProvider,
                "bitget": BitgetIndexComponentProvider,
                "gate": GateIndexComponentProvider,
            }
            index_component_providers = [
                index_component_provider_classes[adapter.name](adapter)
                for adapter in exchange_adapters
                if adapter.name in index_component_provider_classes
            ]
            app.state.index_component_provider = (
                MultiIndexComponentProvider(index_component_providers)
                if index_component_providers
                else EmptyIndexComponentProvider()
            )
            app.state.snapshot_consumers = {}
            snapshot_slots = None
            if app_settings.collector_post_publish_mode == "background":
                history_slot = LatestSnapshotSlot()
                index_slot = LatestSnapshotSlot()
                snapshot_slots = [history_slot, index_slot]
            shadow_slot = LatestSnapshotSlot()
            use_shadow_slot = app_settings.shadow_enabled and snapshot_slots is not None
            if use_shadow_slot:
                snapshot_slots.append(shadow_slot)
            collector = MarketCollector(
                exchange_adapters,
                store,
                risk_settings_loader=app.state.settings_repo.get_risk_settings,
                history_recorder=history_recorder,
                index_component_provider=app.state.index_component_provider,
                index_component_monitor=index_component_monitor,
                poll_interval_seconds=app_settings.poll_interval_seconds,
                max_due_adapters_per_cycle=app_settings.collector_max_due_adapters_per_cycle,
                market_validation=app.state.market_validation,
                snapshot_slots=snapshot_slots,
                risk_settings_timeout_seconds=app_settings.collector_risk_settings_timeout_seconds,
                open_gate_index=app.state.exchange_open_gate,
            )
            app.state.market_collector = collector
            shadow_consumer = None
            if app_settings.shadow_enabled:
                shadow_consumer = SnapshotConsumer("shadow-ledger", shadow_slot, app.state.shadow_runtime.submit)
                _start_background_task(
                    supervisor,
                    (lambda: shadow_consumer.run(stop_event)) if use_shadow_slot
                    else (lambda: app.state.shadow_runtime.run_inline_observer(stop_event)),
                    name="shadow-ledger",
                )
                _start_background_task(supervisor, lambda: app.state.shadow_runtime.catalog.run(stop_event),
                                       name="shadow-crossex-catalog")
            if snapshot_slots is not None:
                app.state.snapshot_consumers = {
                    "history-recorder": SnapshotConsumer("history-recorder", history_slot, collector.record_history),
                    "index-components": SnapshotConsumer(
                        "index-components", index_slot, lambda s: collector.process_index_components(s.markets),
                    ),
                }
                for name, consumer in app.state.snapshot_consumers.items():
                    _start_background_task(
                        supervisor, lambda consumer=consumer: consumer.run(stop_event), name=name,
                    )
            app.state.orderbook_validator = OrderBookDepthValidator(
                exchange_adapters,
                market_validation=app.state.market_validation,
            )
            app.state.semi_signal_engine.orderbook_validator = app.state.orderbook_validator
            if exchange_adapters:
                app.state.exchange_open_gate.sync_from_adapters(exchange_adapters)
            if start_background_workers or app_settings.semi_auto_push_enabled:
                async def _run_semi_signal_loop() -> None:
                    from app.runtime.cooperative import YieldBudget
                    from app.runtime.perf_flags import perf_v23_tick_seconds, perf_yield_ms

                    last_funding_scan = 0.0
                    last_archive_prune = 0.0
                    last_v23_tick = 0.0
                    cached_f_settings: FundingArbitrageSettings | None = None
                    cached_f_epoch: int = -1
                    while not stop_event.is_set():
                        try:
                            tick_budget = YieldBudget(budget_ms=perf_yield_ms())
                            now = datetime.now(UTC)
                            risk_epoch_snap = app.state.settings_repo.risk_epoch
                            risk = await app.state.settings_repo.get_risk_settings()
                            markets, v23_lookup = store.get_all_markets_with_v23_lookup()
                            opps = store.get_opportunities()
                            await app.state.fake_opportunity_scorer.score_cooperative(
                                markets, opps, now, budget=tick_budget,
                            )
                            await tick_budget.maybe_yield()
                            try:
                                ann_repo = getattr(app.state, "announcement_repo", None)
                                await app.state.delisting_context.refresh_if_stale(ann_repo, now=now)
                                app.state.dividend_context.update_aliases(list(getattr(risk, "symbol_aliases", ()) or ()))
                                await app.state.dividend_context.refresh_if_stale(ann_repo, now=now)
                                await app.state.funding_rule_index.refresh_if_stale(ann_repo, now=now)
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                logger.exception("semi-signal-loop announcement context refresh failed")
                            await app.state.semi_signal_engine.observe_markets_cooperative(
                                markets, risk, now=now, budget=tick_budget,
                            )
                            await tick_budget.maybe_yield()
                            eval_queue_active = bool(
                                app_settings.semi_auto_push_enabled
                                or app_settings.huice_v23_strategy_mode in ("shadow", "active")
                            )
                            if eval_queue_active:
                                try:
                                    spread_sched_cache = getattr(app.state, "binance_trading_schedule_cache", None)
                                    spread_schedule = spread_sched_cache.get_cached() if spread_sched_cache is not None else None
                                    fee_settings_u = (
                                        getattr(getattr(app.state, "market_collector", None), "fee_settings", None)
                                        or FeeSettings()
                                    )
                                    # P0-b 统一机会队列接管主评估（PULSE/CARRY/HYBRID 多视界 V* + 4 维 ε-前沿 + 15 席容量 + 独立推送策略）
                                    await app.state.semi_signal_engine.evaluate_unified_queue(
                                        opps,
                                        markets,
                                        risk,
                                        fee_settings=fee_settings_u,
                                        fake_scorer=app.state.fake_opportunity_scorer,
                                        trading_schedule=spread_schedule,
                                        now=now,
                                        budget=tick_budget,
                                        _markets_already_observed=True,
                                    )
                                except asyncio.CancelledError:
                                    raise
                                except Exception:
                                    logger.exception("semi-signal-loop unified queue evaluation failed")
                                await tick_budget.maybe_yield()
                                now_m = monotonic()
                                if now_m - last_funding_scan >= 30.0:
                                    last_funding_scan = now_m
                                    fee_settings = (
                                        getattr(getattr(app.state, "market_collector", None), "fee_settings", None)
                                        or FeeSettings()
                                    )
                                    sched_cache = getattr(app.state, "binance_trading_schedule_cache", None)
                                    trading_schedule = sched_cache.get_cached() if sched_cache is not None else None
                                    # 保留周期跳变事件流补充（已做 group_key 隔离，绝不覆写统一队列活跃波次）
                                    try:
                                        if app.state.settings_repo.risk_epoch != risk_epoch_snap:
                                            risk_epoch_snap = app.state.settings_repo.risk_epoch
                                            risk = await app.state.settings_repo.get_risk_settings()
                                        await app.state.semi_signal_engine.evaluate_interval_transition_opportunities(
                                            opps,
                                            markets,
                                            risk,
                                            fee_settings=fee_settings,
                                            trading_schedule=trading_schedule,
                                            fake_scorer=app.state.fake_opportunity_scorer,
                                            now=now,
                                        )
                                    except asyncio.CancelledError:
                                        raise
                                    except Exception:
                                        logger.exception("semi-signal-loop interval transition evaluation failed")
                                if now_m - last_archive_prune >= 21_600.0:
                                    last_archive_prune = now_m
                                    try:
                                        archive_dir = os.path.join(
                                            os.path.dirname(os.path.abspath(db_path)) if db_path != ":memory:" else ".",
                                            "semi_snapshots_archive",
                                        )
                                        if db_path != ":memory:" and db_retention_enabled():
                                            await app.state.semi_feedback_store.archive_and_prune_old_snapshots(
                                                archive_dir=Path(archive_dir),
                                                retention_days=semi_snapshots_retention_days(
                                                    app_settings.semi_snapshots_retention_days
                                                ),
                                                batch_limit=20_000,
                                                now_ms=int(now.timestamp() * 1000),
                                            )
                                    except asyncio.CancelledError:
                                        raise
                                    except Exception:
                                        logger.exception("semi-signal-loop snapshot archive prune failed")
                                try:
                                    if app.state.settings_repo.risk_epoch != risk_epoch_snap:
                                        risk_epoch_snap = app.state.settings_repo.risk_epoch
                                        risk = await app.state.settings_repo.get_risk_settings()
                                    cur_f_epoch = app.state.settings_repo.funding_arb_epoch
                                    if cached_f_settings is None or cur_f_epoch != cached_f_epoch:
                                        cached_f_epoch = cur_f_epoch
                                        cached_f_settings = await app.state.settings_repo.get_funding_arbitrage_settings()
                                    f_settings = cached_f_settings
                                    fee_settings = (
                                        getattr(getattr(app.state, "market_collector", None), "fee_settings", None)
                                        or FeeSettings()
                                    )
                                    sched_cache = getattr(app.state, "binance_trading_schedule_cache", None)
                                    reconcile_schedule = sched_cache.get_cached() if sched_cache is not None else None
                                    await app.state.semi_signal_engine.reconcile_active_signals(
                                        opps,
                                        markets=markets,
                                        risk_settings=risk,
                                        funding_settings=f_settings,
                                        fee_settings=fee_settings,
                                        trading_schedule=reconcile_schedule,
                                        now=now,
                                        budget=tick_budget,
                                    )
                                    await tick_budget.maybe_yield()
                                    await app.state.semi_signal_engine.reconcile_unified_waves(
                                        opps,
                                        markets=markets,
                                        risk_settings=risk,
                                        fee_settings=fee_settings,
                                        trading_schedule=reconcile_schedule,
                                        now=now,
                                        budget=tick_budget,
                                    )
                                    await app.state.semi_feedback_store.flush_buffer_if_due()
                                except asyncio.CancelledError:
                                    raise
                                except Exception:
                                    logger.exception("semi-signal-loop reconcile failed")
                                await tick_budget.maybe_yield()
                                # Huice v2.3 双轨影子/接管引擎：同拍内存协作式计算（支持 TAOLI_PERF_V23_TICK_SECONDS 采样间隔），零外部推送
                                if app_settings.huice_v23_strategy_mode in ("shadow", "active"):
                                    v23_interval = perf_v23_tick_seconds()
                                    now_v23_m = monotonic()
                                    if last_v23_tick <= 0.0 or (now_v23_m - last_v23_tick) >= (v23_interval - 0.25):
                                        last_v23_tick = now_v23_m
                                        try:
                                            if app.state.settings_repo.risk_epoch != risk_epoch_snap:
                                                risk_epoch_snap = app.state.settings_repo.risk_epoch
                                                risk = await app.state.settings_repo.get_risk_settings()
                                            now_ms_tick = int(now.timestamp() * 1000)
                                            legacy_act = await app.state.semi_signal_repo.list_recent(
                                                active_only=True, limit=50, now_ms=now_ms_tick,
                                            )
                                            legacy_wat = list(getattr(app.state.semi_signal_engine, "watch_queue", ()) or ())
                                            await app.state.huice_v23_shadow.evaluate_tick_cooperative(
                                                opportunities=opps,
                                                markets=markets,
                                                legacy_actionable=legacy_act,
                                                legacy_watch=legacy_wat,
                                                budget=tick_budget,
                                                market_lookup=v23_lookup,
                                                baseline=app.state.semi_spread_baseline,
                                                delisting_context=app.state.delisting_context,
                                                dividend_context=app.state.dividend_context,
                                                interval_transition_tracker=app.state.interval_transition_tracker,
                                                excluded_exchanges=sorted(
                                                    getattr(app.state.semi_signal_engine, "excluded_signal_exchanges", ()) or ()
                                                ),
                                                risk_settings=risk,
                                                open_gate_index=getattr(app.state, "exchange_open_gate", None),
                                                astro_card_gate_monitor=getattr(app.state, "astro_card_gate_monitor", None),
                                                now=now,
                                            )
                                            await app.state.huice_v23_shadow.sync_actionable_snapshots(
                                                app.state.semi_feedback_store,
                                                now_ms=now_ms_tick,
                                            )
                                        except asyncio.CancelledError:
                                            raise
                                        except Exception:
                                            logger.exception("semi-signal-loop huice_v23 shadow evaluation failed")
                                # 外推门禁严格与内存队列解耦：仅当 SEMI_AUTO_PUSH_ENABLED=true 才发往 PingDeck
                                if app_settings.semi_auto_push_enabled:
                                    try:
                                        await app.state.semi_signal_dispatcher.flush_pending()
                                    except asyncio.CancelledError:
                                        raise
                                    except Exception:
                                        logger.exception("semi-signal-loop dispatch flush failed")
                            else:
                                app.state.semi_signal_engine.observe_baseline(opps, risk, now=now)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            logger.exception("semi-signal-loop tick failed")
                        try:
                            await asyncio.wait_for(stop_event.wait(), timeout=5.0)
                        except TimeoutError:
                            pass

                _start_background_task(supervisor, _run_semi_signal_loop, name="semi-signal-loop")
                if app_settings.interval_transition_tracker_enabled:
                    _start_background_task(
                        supervisor,
                        lambda: app.state.interval_transition_tracker.run(stop_event),
                        name="interval-transition-sync",
                    )
            app.state.shadow_consumer = shadow_consumer
            _start_background_task(
                supervisor,
                lambda: run_collector_loop(collector, app_settings.poll_interval_seconds, stop_event),
                name="market-collector",
            )
            _start_background_task(
                supervisor,
                lambda: app.state.astro_preadd_service.run_loop(stop_event),
                name="astro-preadd-loop",
            )
            _start_background_task(
                supervisor,
                lambda: _run_alert_loop(app, app_settings.poll_interval_seconds, stop_event),
                name="alert-loop",
            )
            if app_settings.feishu_live_send_enabled and app_settings.feishu_phone_enabled:
                _start_background_task(
                    supervisor,
                    lambda: _run_phone_price_alert_loop(
                        app,
                        app_settings.poll_interval_seconds,
                        stop_event,
                    ),
                    name="phone-price-alert-loop",
                )
            app.state.multi_exchange_premium_monitor = MultiExchangePremiumMonitor(app)
            _start_background_task(
                supervisor, lambda: app.state.multi_exchange_premium_monitor.run_loop(stop_event),
                name="multi-exchange-premium-loop",
            )
            if app_settings.ah_close_anchor_enabled:
                try:
                    ah_anchor_db = await connect_database(
                        business_path, cache_size_kib=512, uri=in_memory
                    )
                    ah_anchor_repo = AhCloseAnchorRepository(ah_anchor_db)
                    app.state.ah_close_anchor_monitor = AhCloseAnchorMonitor(
                        ah_anchor_repo,
                        store,
                        {adapter.name: adapter for adapter in exchange_adapters},
                        notifier=app.state.feishu_notifier,
                        notify_enabled=app_settings.ah_close_anchor_notify_enabled,
                        feishu_live_send_enabled=app_settings.feishu_live_send_enabled,
                        poll_interval_seconds=app_settings.ah_close_anchor_poll_seconds,
                        sse_extra_holidays=parse_date_csv(app_settings.ah_close_anchor_sse_extra_holidays),
                        hkex_extra_holidays=parse_date_csv(app_settings.ah_close_anchor_hkex_extra_holidays),
                        hkex_extra_half_days=parse_date_csv(app_settings.ah_close_anchor_hkex_extra_half_days),
                    )
                    _start_background_task(
                        supervisor,
                        lambda: app.state.ah_close_anchor_monitor.run(stop_event),
                        name="ah-close-anchor",
                    )
                except Exception:  # noqa: BLE001 - 可选监控初始化失败绝不能阻断主服务启动
                    logger.exception("Failed to initialize ah-close-anchor monitor; continuing without it")
                    if ah_anchor_db is not None and ah_anchor_db is not db:
                        await ah_anchor_db.close()
                    ah_anchor_db = None
                    app.state.ah_close_anchor_monitor = None
            announcement_monitor = AnnouncementMonitor(
                app.state.announcement_repo,
                alert_sender=text_alert_sender,
            )
            announcement_provider = default_announcement_provider(app.state.announcement_repo)
            app.state.announcement_monitor = announcement_monitor
            app.state.announcement_provider = announcement_provider
            _start_background_task(
                supervisor,
                lambda: run_announcement_loop(
                    announcement_provider,
                    announcement_monitor,
                    app.state.settings_repo.get_announcement_settings,
                    stop_event,
                ),
                name="announcement-loop",
            )
            _start_background_task(
                supervisor,
                lambda: run_announcement_enrichment_loop(
                    announcement_provider,
                    announcement_monitor,
                    app.state.settings_repo.get_announcement_settings,
                    stop_event,
                ),
                name="announcement-enrichment-loop",
            )
        app.state.arb_sentinel_service = ArbSentinelService(
            store=store,
            settings_repo=app.state.settings_repo,
            index_component_provider=getattr(app.state, "index_component_provider", None),
            trade_availability_service=getattr(app.state, "trade_availability_service", None),
            feishu_notifier=getattr(app.state, "feishu_notifier", None),
        )
        hl_adapter = next((a for a in exchange_adapters if a.name == "hyperliquid"), None)
        adapters_by_name = {a.name.lower(): a for a in exchange_adapters}

        async def _fetch_spot_exit_book(
            exchange: str,
            symbol: str,
            market_type: MarketType,
            raw_symbol: str,
            limit: int = 5,
        ):
            adapter = adapters_by_name.get(exchange.lower())
            if adapter is None:
                return None
            return await adapter.fetch_order_book(symbol, market_type, raw_symbol, limit=limit)

        app.state.position_liq_monitor = LiquidationRiskMonitorService(
            account_connection_service=app.state.account_connection_service,
            settings_repo=app.state.settings_repo,
            snapshot_store=store,
            astro_client=app.state.astro_client,
            feishu_notifier=getattr(app.state, "feishu_notifier", None),
            hyperliquid_adapter=hl_adapter,
            open_gate_index=app.state.exchange_open_gate,
            order_book_fetcher=_fetch_spot_exit_book,
        )
        app.state.shared_constituent_sampler = SharedConstituentSampler(
            index_component_provider=getattr(app.state, "index_component_provider", None),
            arb_sentinel_service=app.state.arb_sentinel_service,
        )
        app.state.position_guardian = PositionGuardianService(
            app_state=app.state,
            shared_constituent_sampler=app.state.shared_constituent_sampler,
            enabled=app_settings.position_guardian_enabled,
            push_enabled=app_settings.position_guardian_push_enabled,
            active_poll_seconds=app_settings.position_guardian_poll_seconds,
            safe_close_max_buffer_pct=app_settings.safe_close_max_buffer_pct,
        )
        if start_background_workers:
            _start_background_task(
                supervisor,
                lambda: app.state.arb_sentinel_service.run_loop(stop_event),
                name=SENTINEL_TASK_NAME,
            )
            if start_collector:
                _start_background_task(
                    supervisor,
                    lambda: app.state.position_liq_monitor.run_loop(stop_event),
                    name=POSITION_LIQ_MONITOR_TASK_NAME,
                )
                if app_settings.position_guardian_enabled:
                    _start_background_task(
                        supervisor,
                        lambda: app.state.position_guardian.run_loop(stop_event),
                        name=POSITION_GUARDIAN_TASK_NAME,
                    )
                if app_settings.structural_ambush_enabled:
                    _start_background_task(
                        supervisor,
                        lambda: app.state.structural_ambush_service.run_loop(stop_event),
                        name=STRUCTURAL_AMBUSH_TASK_NAME,
                    )
            if app_settings.astro_card_gate_monitor_enabled:
                _start_background_task(
                    supervisor,
                    lambda: app.state.astro_card_gate_monitor.run_loop(stop_event),
                    name=ASTRO_CARD_GATE_TASK_NAME,
                )
        if start_background_workers and app_settings.memory_probe_enabled:
            from app.runtime.memory_probe import MemoryProbe

            census_targets = None
            if app_settings.memory_census_enabled:
                from app.runtime.cache_census import build_census_targets

                census_targets = build_census_targets(app.state)
            memory_probe = MemoryProbe(
                store, supervisor, interval_seconds=app_settings.memory_probe_interval_seconds,
                census_targets=census_targets,
                census_interval_seconds=app_settings.memory_census_interval_seconds,
                census_max_objects=app_settings.memory_census_max_objects,
                census_budget_seconds=app_settings.memory_census_budget_seconds,
                census_target_seconds=app_settings.memory_census_target_seconds,
            )
            _start_background_task(
                supervisor, lambda: memory_probe.run(stop_event), name="memory-sampler",
            )
        if start_background_workers and app_settings.memory_tracemalloc_seconds > 0:
            from app.runtime.memory_probe import TracemallocWindow

            trace_window = TracemallocWindow(app_settings.memory_tracemalloc_seconds)
            supervisor.start("memory-tracemalloc", trace_window.run, restart=False, critical=False)
        restore_gc = start_gc_tuning(supervisor)
        try:
            yield
        finally:
            restore_gc()
            stop_event.set()
            loop_stall_watchdog.stop()
            await asyncio.gather(supervisor.stop(), routes_mobile_pair.stop_cleanup_tasks(app))
            try:
                # Both process deadlines begin together; Gate consumes no extra
                # sequential time from shadow's existing six-second budget.
                close_results = await asyncio.gather(
                    app.state.shadow_runtime.aclose(), app.state.gate_bbo_runtime.aclose(),
                    return_exceptions=True,
                )
                for name, result in zip(("shadow", "gate_bbo"), close_results):
                    if isinstance(result, BaseException):
                        if name == "shadow":
                            app.state.shadow_runtime.error("shutdown_lifespan")
                        logger.error("%s runtime shutdown failed: %s", name, type(result).__name__)
            except Exception:
                app.state.shadow_runtime.error("shutdown_lifespan")
            finally:
                await app.state.market_validation.aclose()
                if collector is not None:
                    await collector.close()
                if announcement_provider is not None:
                    await announcement_provider.aclose()
                # 先于 account_connection_service 与 query_http_client 取消后台真账对账任务，防止停机窗口误写错误
                journal_pre = getattr(app.state, "astro_trade_journal", None)
                if journal_pre is not None and hasattr(journal_pre, "cancel_reconcile_tasks"):
                    try:
                        await journal_pre.cancel_reconcile_tasks()
                    except Exception:  # noqa: BLE001
                        logger.warning("Failed to cancel astro trade reconcile tasks on shutdown", exc_info=True)
                await _close_state_resources(
                    app,
                    "astro_client",
                    "astro_card_live_bbo",
                    "astro_card_gate_monitor",
                    "service_controller",
                    # The manager owns client shutdown when present.
                    "gate_twap_manager" if app.state.gate_twap_manager is not None else "gate_twap_client",
                    "pair_spread_funding_recorder",
                    "trade_availability_service",
                    "hyperliquid_trade_status_service",
                    "exchange_open_gate",
                    "interval_transition_tracker",
                    "account_connection_service",
                    "position_liq_monitor",
                    "instrument_market_cap_service",
                    "instrument_statistics_service",
                    "options_radar_service",
                    "options_put_service",
                    "feishu_notifier",
                    "fcm",
                    "semi_signal_dispatcher",
                )
                for adapter in exchange_adapters:
                    client = getattr(adapter, "client", None)
                    if client is not None and getattr(client, "is_closed", True) is False:
                        await client.aclose()
                if injected_pair_factory:
                    app.state.pair_spread_query_service_factory = None
                if injected_premium_factory:
                    app.state.premium_index_query_service_factory = None
                if injected_stats_query_service:
                    app.state.instrument_statistics_service.query_service = None
                pair_spread_shared_cache.clear()
                app.state.pair_spread_shared_cache = None
                if not query_http_client.is_closed:
                    await query_http_client.aclose()
                await routes_live_exec.close_http_client(app)
                try:
                    if identity_db is not db:
                        await identity_db.close()
                    if preset_db is not db:
                        await preset_db.close()
                    if attempts_db is not db:
                        await attempts_db.close()
                    if drafts_db is not db:
                        await drafts_db.close()
                    fb_store = getattr(app.state, "semi_feedback_store", None)
                    if fb_store is not None:
                        try:
                            await fb_store.flush_buffer_if_due(force=True)
                        except Exception:
                            logger.warning("Failed to flush semi_feedback_store buffer on shutdown", exc_info=True)
                    if semi_db is not db:
                        await semi_db.close()
                    if ah_anchor_db is not None and ah_anchor_db is not db:
                        await ah_anchor_db.close()
                    if bn_offhours_db is not None and bn_offhours_db is not db:
                        try:
                            await bn_offhours_db.close()
                        except Exception:
                            logger.warning(
                                "Failed to close bn-offhours-funding database on shutdown",
                                exc_info=True,
                            )
                finally:
                    if options_monitor_db is not None and options_monitor_db is not db:
                        try:
                            await options_monitor_db.close()
                        except Exception as close_exc:  # noqa: BLE001
                            logger.warning(
                                "关闭期权雷达监控数据库连接失败: error=%s",
                                type(close_exc).__name__,
                            )
                    app.state.options_monitor_db = None
                    app.state.options_monitor_repo = None
                    app.state.options_radar_monitor = None
                await price_watch_db.close()
                journal = getattr(app.state, "astro_trade_journal", None)
                if journal is not None:
                    try:
                        await journal.flush_open_frames()
                    except Exception:  # noqa: BLE001
                        logger.warning("Failed to flush astro trade journal on shutdown", exc_info=True)
                if mobile_db is not db:
                    await mobile_db.close()
                await inbox_db.close()
                await app.state.auth_store.close()
                await db.close()

    app = FastAPI(title=app_settings.app_name, lifespan=lifespan)
    app.state.task_supervisor = TaskSupervisor()
    app.state.start_collector = start_collector
    app.state.settings = app_settings
    app.state.snapshot_store = store
    app.state.shadow_runtime = ShadowRuntime(app_settings, store)
    app.state.instrument_market_cap_service = InstrumentMarketCapService()
    app.state.instrument_statistics_service = InstrumentStatisticsService()
    app.state.options_put_service = OptionsPutService()
    app.state.options_radar_service = OptionsRadarService(app.state.options_put_service)
    app.state.options_monitor_db = None
    app.state.options_monitor_repo = None
    app.state.options_radar_monitor = None
    app.state.market_collector = None
    app.state.orderbook_validator = None
    app.state.interval_transition_tracker = None
    app.state.pair_spread_shared_cache = None
    app.state.pair_spread_query_service_factory = None
    app.state.premium_index_query_service_factory = None
    app.state.pair_spread_funding_recorder = None
    app.state.pair_spread_preset_repo = None
    app.state.pair_spread_compare_group_repo = None
    app.state.index_component_auto_watch = None
    app.state.hyperliquid_trade_status_watch_repo = None
    app.state.hyperliquid_trade_status_monitor = None
    app.state.trade_availability_watch_repo = None
    app.state.trade_availability_monitor = None
    app.state.trade_availability_service = None
    app.state.ah_close_anchor_monitor = None
    app.state.binance_trading_schedule_cache = BinanceTradingScheduleCache()
    app.state.bn_offhours_funding_monitor = None
    app.state.account_position_service = None
    app.state.account_connection_service = None
    app.state.alert_engine = AlertEngine()
    app.state.phone_price_alert_engine = PhonePriceAlertEngine()
    app.state.hyperliquid_trade_status_service = HyperliquidTradeStatusService()
    app.state.astro_client = AstroSdkClient(
        AstroSdkConfig(
            base_url=app_settings.astro_sdk_base_url,
            admin_prefix=app_settings.astro_admin_prefix,
            api_key=app_settings.astro_api_key,
            verify_tls=app_settings.astro_verify_tls,
            ca_bundle=app_settings.astro_ca_bundle,
            timeout_seconds=app_settings.astro_request_timeout_seconds,
        )
    )
    app.state.astro_hl_gc_catalog = GateCrossExHyperliquidCatalog()
    app.state.astro_alert_service = AstroAlertService(
        app.state.astro_client, app_settings, hl_gc_catalog=app.state.astro_hl_gc_catalog,
    )
    app.state.astro_preadd_service = None
    app.state.arb_sentinel_service = None
    app.state.position_liq_monitor = None
    app.state.shared_constituent_sampler = None
    app.state.position_guardian = None
    app.state.astro_card_live_bbo = AstroCardLiveBboService()
    app.state.astro_card_gate_monitor = AstroCardGateMonitor(app.state, settings=app_settings)
    app.state.web_astro_card_service = None
    app.state.astro_trade_journal_repo = None
    app.state.astro_trade_journal = None
    app.state.astro_trade_reconciler = None
    app.state.service_controller = DockerServiceController(
        ServiceControlConfig(
            enabled=app_settings.service_control_enabled,
            environment=app_settings.environment,
            compose_project_name=app_settings.compose_project_name,
            docker_socket_path=app_settings.service_control_docker_socket_path,
            restart_delay_seconds=app_settings.service_control_restart_delay_seconds,
        )
    )
    gate_twap_client = GateTwapClient()
    app.state.gate_twap_client = gate_twap_client
    app.state.gate_twap_manager = (
        GateTwapJobManager(gate_twap_client) if "gate_twap" not in disabled else None
    )
    app.state.account_position_service = AccountPositionService(
        [GateAccountPositionProvider(gate_twap_client)]
    )
    app.state.feishu_live_send_enabled = app_settings.feishu_live_send_enabled
    feishu_webhook_send_enabled = (
        app_settings.feishu_live_send_enabled and app_settings.feishu_webhook_enabled
    )
    feishu_journal_only = (
        app_settings.feishu_live_send_enabled and not app_settings.feishu_webhook_enabled
    )
    app.state.feishu_notifier = FeishuNotifier(
        FeishuConfig(
            webhook_url=app_settings.feishu_webhook_url if feishu_webhook_send_enabled else "",
            secret=app_settings.feishu_secret if feishu_webhook_send_enabled else "",
            app_id=app_settings.feishu_app_id if app_settings.feishu_live_send_enabled else "",
            app_secret=app_settings.feishu_app_secret if app_settings.feishu_live_send_enabled else "",
            alert_chat_id=app_settings.feishu_alert_chat_id if app_settings.feishu_live_send_enabled else "",
            phone_user_ids=[
                item.strip()
                for item in app_settings.feishu_phone_user_ids.split(",")
                if item.strip()
            ],
            phone_user_id_type=app_settings.feishu_phone_user_id_type,
            phone_enabled=app_settings.feishu_live_send_enabled and app_settings.feishu_phone_enabled,
            journal_only=feishu_journal_only,
            redact_secrets=tuple(
                s
                for s in (
                    app_settings.feishu_webhook_url if app_settings.feishu_live_send_enabled else "",
                    app_settings.feishu_secret if app_settings.feishu_live_send_enabled else "",
                    app_settings.gate_crossex_readonly_api_key,
                    app_settings.gate_crossex_readonly_api_secret,
                )
                if s
            ),
        )
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=app_settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(SessionScopeMiddleware)
    # Every API router uses the same guard; public exceptions live in security.py.
    for router in (
        routes_shadow.router,
        routes_auth.router,
        routes_features.router,
        routes_health.router,
        routes_account_connections.router,
        routes_account_positions.router,
        routes_liq_risk.router,
        routes_astro.router,
        routes_web_astro_cards.router,
        routes_arb_mvp.router,
        routes_live_exec.router,
        routes_opportunities.router,
        routes_options_put.router,
        routes_options_radar.router,
        routes_options_monitor.router,
        routes_history.router,
        routes_hyperliquid_trade_status.router,
        routes_trade_availability.router,
        routes_instruments.router,
        routes_instruments.market_cap_router,
        routes_pair_spread.router,
        routes_premium_index.router,
        routes_index_components.router,
        routes_announcements.router,
        routes_alerts.router,
        routes_phone_alerts.router,
        routes_funding_arbitrage.router,
        routes_gate_twap.router,
        routes_settings.router,
        routes_market_identities.router,
        routes_mobile.router,
        routes_mobile_admin.router,
        routes_triage.router,
        routes_admin.router,
        stream.router,
    ):
        app.include_router(router, prefix="/api", dependencies=[Depends(require_dashboard_password)])
    return app


api_app = create_app(start_background_workers=False)
app = create_app(start_collector=True)
