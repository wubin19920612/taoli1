"""持仓事件保镖（Position Guardian）常驻调度服务：数据装配、告警状态机、PingDeck 推送与平仓后追踪。

硬边界（严格落实 L3 蓝图 §2.2 / §2.3 / §3.4 / §4.4）：
- 零新 httpx 客户端 / 零 HL 额外权重 / 零 radar.db 写入（仅 30s 只读公告时间窗查询 + 启动 1 次只读冷却恢复）；
- 全量有界容器（5 个容器全部登记于 cache_census.py:SERVICE_PATHS）：
  - _reports_by_card_id (<=128，整字典原子替换)
  - _alert_states (<=256，24h TTL)
  - _ann_by_base (<=256，每币 <=12 条)
  - _active_safe_closes (<=64)
  - _prev_anchor_state (<=128)
- 报告对象全标量（slots=True），严禁持有 MarketSnapshot / OrderBookSnapshot 引用；
- GET /api/astro/cards 热路径仅 O(1) 读取 _reports_by_card_id.get(card_id)，零 I/O。
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import logging
from math import isfinite
import re
import time
from typing import Any

from app.models.announcement import AnnouncementKind, ExchangeAnnouncement
from app.models.market import MarketSnapshot, MarketType
from app.models.position_guardian import (
    GuardianAccountingView,
    GuardianSafeCloseHint,
    GuardianVerdict,
    SafeCloseTrackStatus,
    WebAstroGuardianBadge,
    WebAstroGuardianDossier,
)
from app.models.web_astro_cards import WebAstroCard
from app.runtime.supervisor import beat
from app.services.delisting_context import _expand_base_keys
from app.services.guardian_rules import (
    AmbushGuardianEvalInput,
    AnnouncementInput,
    DwVenueInput,
    EventIntelFlagInput,
    GuardianEvalInput,
    GuardianEvalOutput,
    canonical_venue,
    evaluate_ambush_open_guardian,
    evaluate_position_guardian,
    sanitize_ambush_text,
)
from app.services.huice_v23.m09_guardian_r6_r7_r8_and_feedback_loop import (
    AdverseDevRollingWindow,
)
from app.services.liq_stress_model import extract_canonical_base_and_multiplier
from app.services.position_liq_monitor import _format_pingdeck_alert
from app.services.shared_constituent_sampler import (
    LegConstituentProfile,
    SharedConstituentSampler,
    canonical_exchange_name,
)
from app.services.trade_availability import TRIAGE_TRANSFER_EXCHANGES

logger = logging.getLogger(__name__)

POSITION_GUARDIAN_TASK_NAME = "position-guardian-loop"
ACTIVE_POLL_INTERVAL_SECONDS = 15.0
IDLE_POLL_INTERVAL_SECONDS = 30.0
TICK_TIMEOUT_SECONDS = 10.0

REPORTS_MAX_ENTRIES = 128
ALERT_STATES_MAX_ENTRIES = 256
ALERT_STATES_TTL_SECONDS = 86_400.0
ANN_INDEX_MAX_BASES = 256
ANN_PER_BASE_LIMIT = 12
ANN_REFRESH_INTERVAL_SECONDS = 30.0
ACTIVE_SAFE_CLOSES_MAX_ENTRIES = 64
PREV_ANCHOR_STATE_MAX_ENTRIES = 128

DW_REFRESH_INTERVAL_SECONDS = 60.0
DW_MAX_COINS_PER_TICK = 2
DW_PER_EXCHANGE_TIMEOUT_SECONDS = 3.0

RED_COOLDOWN_SECONDS = 900.0
RED_BREAKTHROUGH_ADVERSE_DELTA_PCT = 3.0
YELLOW_COOLDOWN_SECONDS = 1800.0
INCOMPLETE_PERSIST_SECONDS = 600.0
INCOMPLETE_COOLDOWN_SECONDS = 21_600.0
RESTART_COOLDOWN_LOOKBACK_SECONDS = 14_400.0

SAFE_CLOSE_RESIDUAL_FIRST_SECONDS = 90.0
SAFE_CLOSE_RESIDUAL_INTERVAL_SECONDS = 300.0
SAFE_CLOSE_RESIDUAL_MAX_ALERTS = 3
SAFE_CLOSE_HYGIENE_TTL_SECONDS = 1800.0

AMBUSH_STATES_MAX_ENTRIES = 128
AMBUSH_RED_COOLDOWN_SECONDS = 3600.0
AMBUSH_YELLOW_COOLDOWN_SECONDS = 7200.0

_GUARDIAN_TITLE_CARD_RE = re.compile(r"\[持仓保镖\]\s+([^\s｜|]+)")
_AMBUSH_TITLE_CARD_RE = re.compile(r"\[埋伏卡预警\]\s+([^\s｜|]+)")
_AMBUSH_TITLE_RULE_RE = re.compile(r"\[(A[1-4]_[A-Z_]+)\]")


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _verdict_rank(v: str) -> int:
    return {
        "EXIT_NOW": 3,
        "WATCH_REDUCE": 2,
        "DATA_INCOMPLETE": 1,
        "FAVORABLE_HOLD": 0,
        "NEUTRAL_HOLD": 0,
        "": 0,
    }.get(v, 0)


@dataclass(frozen=True, slots=True)
class StoredGuardianReport:
    """驻留于 _reports_by_card_id 的全标量报告对象（零持有 MarketSnapshot）。"""

    card_id: str
    card_name: str
    badge: WebAstroGuardianBadge
    dossier: WebAstroGuardianDossier
    evaluated_mono: float


@dataclass(slots=True)
class GuardianCardAlertState:
    """单张持仓卡的推送防抖、冷却、充提历史与失衡计数状态（slots=True）。"""

    card_id: str
    card_name: str = ""
    pending_verdict: str = ""
    pending_streak: int = 0
    active_verdict: str = ""  # 已成功推送的活跃告警级别："EXIT_NOW" | "WATCH_REDUCE" | "DATA_INCOMPLETE" | ""
    downgrade_streak: int = 0
    zero_position_streak: int = 0
    imbalance_streak: int = 0
    incomplete_since_mono: float | None = None

    last_red_sent_mono: float = 0.0
    last_red_reason_key: str = ""
    last_red_adverse_dev: float | None = None
    last_red_hard_keys: tuple[str, ...] = ()
    last_yellow_sent_mono: float = 0.0
    last_incomplete_sent_mono: float = 0.0

    prev_deposit_state_a: str = ""
    prev_deposit_state_b: str = ""
    last_dw_refresh_mono: float = 0.0
    last_touched_mono: float = 0.0
    adverse_window: AdverseDevRollingWindow = field(default_factory=AdverseDevRollingWindow)
    peak_hourly_net_fr_pct: float | None = None


@dataclass(slots=True)
class PrevAnchorState:
    """单卡跨拍锚定恢复识别与前拍价差（slots=True）。"""

    was_severed: bool = False
    restored_streak: int = 0
    prev_close_spread: float | None = None
    last_touched_mono: float = 0.0


@dataclass(slots=True)
class AmbushCardAlertState:
    """#T069 单张空仓运行埋伏卡的独立防抖、冷却与静默回收状态（与持仓状态 100% 隔离）。"""

    card_id: str
    card_name: str = ""
    missing_streak: int = 0
    a4_streak: int = 0
    active_severity: str = ""  # "red" | "yellow" | ""
    active_rule: str = ""
    last_sent_by_key: dict[tuple[str, str], float] = field(default_factory=dict)
    last_touched_mono: float = 0.0


@dataclass(slots=True)
class AmbushPrevAnchorState:
    """#T069 空仓埋伏卡跨拍指数成分基线（用于 A3 单锚降幅 ≥30% 与新增归零源判定）。"""

    active_weights_a: dict[str, float] | None = None
    active_weights_b: dict[str, float] | None = None
    zeroed_a: tuple[str, ...] = ()
    zeroed_b: tuple[str, ...] = ()
    last_touched_mono: float = 0.0


@dataclass(slots=True)
class ActiveSafeCloseRecord:
    """一键安全平仓提交后的平仓进度追踪与残仓/卫生提醒记录（slots=True）。"""

    card_id: str
    card_name: str
    symbol: str
    op_id: str
    target_close_pct: float
    started_mono: float
    zero_streak: int = 0
    status: SafeCloseTrackStatus = "closing"
    completed_mono: float = 0.0
    residual_alert_count: int = 0
    last_residual_alert_mono: float = 0.0
    hygiene_message: str = ""


@dataclass(slots=True)
class _PendingGuardianPush:
    card_id: str
    card_name: str
    symbol: str | None
    kind: str  # "card_control" | "price_watch"
    level: str  # "urgent" | "normal"
    title: str
    kv_rows: list[tuple[str, str]]
    commit: Callable[[], None]


class PositionGuardianService:
    """持仓事件保镖常驻服务。"""

    def __init__(
        self,
        *,
        app_state: Any,
        shared_constituent_sampler: SharedConstituentSampler | None = None,
        enabled: bool = True,
        push_enabled: bool = False,
        active_poll_seconds: float = ACTIVE_POLL_INTERVAL_SECONDS,
        idle_poll_seconds: float = IDLE_POLL_INTERVAL_SECONDS,
        safe_close_max_buffer_pct: float = 3.0,
        now_fn: Callable[[], datetime] | None = None,
        mono_fn: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.state = app_state
        self.shared_constituent_sampler = shared_constituent_sampler or SharedConstituentSampler(
            index_component_provider=getattr(app_state, "index_component_provider", None),
            arb_sentinel_service=getattr(app_state, "arb_sentinel_service", None),
            mono_fn=mono_fn,
        )
        self.enabled = bool(enabled)
        self.push_enabled = bool(push_enabled)
        self.active_poll_seconds = max(5.0, float(active_poll_seconds))
        self.idle_poll_seconds = max(self.active_poll_seconds, float(idle_poll_seconds))
        self.safe_close_max_buffer_pct = float(safe_close_max_buffer_pct)
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._mono_fn = mono_fn or time.monotonic
        self._sleep_fn = sleep_fn or asyncio.sleep

        # 以下 7 个容器全部显式登记于 app.runtime.cache_census:SERVICE_PATHS
        self._reports_by_card_id: dict[str, StoredGuardianReport] = {}
        self._alert_states: OrderedDict[str, GuardianCardAlertState] = OrderedDict()
        self._ann_by_base: dict[str, tuple[AnnouncementInput, ...]] = {}
        self._active_safe_closes: OrderedDict[str, ActiveSafeCloseRecord] = OrderedDict()
        self._prev_anchor_state: OrderedDict[str, PrevAnchorState] = OrderedDict()
        self._ambush_alert_states: OrderedDict[str, AmbushCardAlertState] = OrderedDict()
        self._ambush_prev_anchor_state: OrderedDict[str, AmbushPrevAnchorState] = OrderedDict()

        self._ann_last_refresh_mono: float = 0.0
        self._cooldowns_restored: bool = False
        self._last_tick_holding_count: int = 0
        self._last_tick_ambush_count: int = 0
        self._wakeup_event = asyncio.Event()

    def notify_wakeup(self) -> None:
        self._wakeup_event.set()

    # ------------------------------------------------------------------
    # O(1) 纯内存只读查询（供 GET /api/astro/cards 与 /guardian 热路径调用）
    # ------------------------------------------------------------------

    def get_badge(self, card_id: str | None) -> WebAstroGuardianBadge | None:
        if not card_id:
            return None
        rep = self._reports_by_card_id.get(card_id)
        if rep is None:
            return None
        if rep.badge.watch_role == "ambush_open" and rep.badge.severity not in ("red", "yellow"):
            return None
        return rep.badge

    def get_dossier(self, card_id: str | None) -> WebAstroGuardianDossier | None:
        if not card_id:
            return None
        rep = self._reports_by_card_id.get(card_id)
        return rep.dossier if rep is not None else None

    def get_active_safe_close(self, card_id: str | None) -> ActiveSafeCloseRecord | None:
        if not card_id:
            return None
        return self._active_safe_closes.get(card_id)

    # ------------------------------------------------------------------
    # 平仓后跟踪登记与 diverged 告警通知
    # ------------------------------------------------------------------

    def register_safe_close(
        self,
        *,
        card_id: str,
        card_name: str,
        symbol: str,
        target_close_pct: float,
        op_id: str,
    ) -> None:
        now_m = self._mono_fn()
        rec = ActiveSafeCloseRecord(
            card_id=card_id,
            card_name=card_name,
            symbol=symbol,
            op_id=op_id,
            target_close_pct=round(float(target_close_pct), 4),
            started_mono=now_m,
            status="closing",
        )
        self._active_safe_closes[card_id] = rec
        self._active_safe_closes.move_to_end(card_id)
        while len(self._active_safe_closes) > ACTIVE_SAFE_CLOSES_MAX_ENTRIES:
            self._active_safe_closes.popitem(last=False)
        self.notify_wakeup()

    async def notify_safe_close_diverged(
        self,
        *,
        card_id: str,
        card_name: str,
        op_id: str,
        symbol: str | None = None,
    ) -> bool:
        """对账发现 safe_close 被外部改动（diverged）时推送 🟡 提醒，绝不自动补写。"""
        if not self.push_enabled:
            return False
        title = f"⚠️ [持仓保镖] {card_name} 配置被外部修改"
        kv_rows = [
            ("卡片", card_name),
            ("对账结论", "diverged（远端与预期指纹不一致）"),
            ("操作号", op_id),
            ("建议", "已解锁阻塞且不自动补写，请核对最新配置"),
        ]
        return await self._deliver_single_push(
            kind="price_watch",
            level="normal",
            symbol=symbol,
            title=title,
            kv_rows=kv_rows,
        )

    # ------------------------------------------------------------------
    # 启动只读冷却恢复（防重启告警风暴，零新连接、零写库）
    # ------------------------------------------------------------------

    async def restore_cooldowns_from_db(self) -> int:
        """启动时只读查近 4h mobile_alert_events 标题含 [持仓保镖] 记录，恢复冷却时间戳。"""
        if self._cooldowns_restored:
            return 0
        self._cooldowns_restored = True
        repo = getattr(self.state, "mobile_alert_repo", None)
        db = getattr(repo, "db", None) if repo is not None else getattr(self.state, "db", None)
        if db is None:
            return 0
        now_dt = _as_utc(self._now_fn()) or datetime.now(UTC)
        now_ts = now_dt.timestamp()
        cutoff_ts = now_ts - RESTART_COOLDOWN_LOOKBACK_SECONDS
        now_m = self._mono_fn()
        restored = 0
        try:
            async with db.execute(
                """
                SELECT created_at, kind, level, title, card_name
                FROM mobile_alert_events
                WHERE created_at >= ?
                  AND (title LIKE '%[持仓保镖]%' OR title LIKE '%[埋伏卡预警]%')
                ORDER BY created_at DESC
                LIMIT 200
                """,
                (cutoff_ts,),
            ) as cursor:
                rows = await cursor.fetchall()
        except Exception as exc:  # noqa: BLE001 - 恢复失败降级继续启动
            logger.debug("position_guardian restore_cooldowns failed: %s", type(exc).__name__)
            return 0

        for row in rows:
            try:
                created_at = float(row["created_at"])
                title = str(row["title"] or "")
                kind = str(row["kind"] or "")
                level = str(row["level"] or "")
                card_name = str(row["card_name"] or "").strip()
            except Exception:  # noqa: BLE001
                continue
            age_s = max(0.0, now_ts - created_at)
            sent_mono = max(0.001, now_m - age_s)

            if "[埋伏卡预警]" in title:
                if not card_name:
                    m_amb = _AMBUSH_TITLE_CARD_RE.search(title)
                    if m_amb:
                        card_name = m_amb.group(1).strip()
                if not card_name:
                    continue
                seed_key = f"__restored__:{card_name}"
                ast = self._ambush_alert_states.get(seed_key)
                if ast is None:
                    ast = AmbushCardAlertState(
                        card_id=seed_key,
                        card_name=card_name,
                        last_touched_mono=now_m,
                    )
                    self._ambush_alert_states[seed_key] = ast
                is_red_amb = (kind == "card_control" and level == "urgent") or ("🚨" in title)
                sev_amb = "red" if is_red_amb else "yellow"
                m_rule = _AMBUSH_TITLE_RULE_RE.search(title)
                rule_amb = m_rule.group(1) if m_rule else ""
                for rk in ((rule_amb, sev_amb), ("", sev_amb)):
                    prev_t = ast.last_sent_by_key.get(rk, 0.0)
                    if sent_mono > prev_t:
                        ast.last_sent_by_key[rk] = sent_mono
                if sev_amb == "red" or not ast.active_severity:
                    ast.active_severity = sev_amb
                    if rule_amb:
                        ast.active_rule = rule_amb
                restored += 1
                continue

            if not card_name:
                m = _GUARDIAN_TITLE_CARD_RE.search(title)
                if m:
                    card_name = m.group(1).strip()
            if not card_name:
                continue
            seed_key = f"__restored__:{card_name}"
            st = self._alert_states.get(seed_key)
            if st is None:
                st = GuardianCardAlertState(
                    card_id=seed_key,
                    card_name=card_name,
                    last_touched_mono=now_m,
                )
                self._alert_states[seed_key] = st
            is_red = (kind == "card_control" and level == "urgent") or ("🚨" in title)
            is_incomplete = "信息不全" in title or "⚪" in title
            if is_red:
                st.last_red_sent_mono = max(st.last_red_sent_mono, sent_mono)
                st.active_verdict = "EXIT_NOW"
            elif is_incomplete:
                st.last_incomplete_sent_mono = max(st.last_incomplete_sent_mono, sent_mono)
            elif "⚠️" in title or "警戒" in title:
                st.last_yellow_sent_mono = max(st.last_yellow_sent_mono, sent_mono)
                if not st.active_verdict:
                    st.active_verdict = "WATCH_REDUCE"
            restored += 1

        self._prune_bounded_states(now_m)
        return restored

    def _get_or_create_alert_state(
        self,
        card_id: str,
        card_name: str,
        now_m: float,
    ) -> GuardianCardAlertState:
        st = self._alert_states.get(card_id)
        if st is None:
            # 若存在启动恢复的同名种子状态，迁移至真实 card_id
            seed_key = f"__restored__:{card_name}"
            seed = self._alert_states.pop(seed_key, None) if card_name else None
            if seed is not None:
                seed.card_id = card_id
                seed.last_touched_mono = now_m
                st = seed
            else:
                st = GuardianCardAlertState(
                    card_id=card_id,
                    card_name=card_name,
                    last_touched_mono=now_m,
                )
            self._alert_states[card_id] = st
        else:
            st.card_name = card_name or st.card_name
            st.last_touched_mono = now_m
            self._alert_states.move_to_end(card_id)
        while len(self._alert_states) > ALERT_STATES_MAX_ENTRIES:
            self._alert_states.popitem(last=False)
        return st

    def _prune_bounded_states(self, now_m: float) -> None:
        cutoff = now_m - ALERT_STATES_TTL_SECONDS
        for k in [k for k, v in self._alert_states.items() if v.last_touched_mono < cutoff]:
            self._alert_states.pop(k, None)
        while len(self._alert_states) > ALERT_STATES_MAX_ENTRIES:
            self._alert_states.popitem(last=False)
        for k in [k for k, v in self._prev_anchor_state.items() if v.last_touched_mono < cutoff]:
            self._prev_anchor_state.pop(k, None)
        while len(self._prev_anchor_state) > PREV_ANCHOR_STATE_MAX_ENTRIES:
            self._prev_anchor_state.popitem(last=False)
        for k in [k for k, v in self._ambush_alert_states.items() if v.last_touched_mono < cutoff]:
            self._ambush_alert_states.pop(k, None)
        while len(self._ambush_alert_states) > AMBUSH_STATES_MAX_ENTRIES:
            self._ambush_alert_states.popitem(last=False)
        for k in [k for k, v in self._ambush_prev_anchor_state.items() if v.last_touched_mono < cutoff]:
            self._ambush_prev_anchor_state.pop(k, None)
        while len(self._ambush_prev_anchor_state) > AMBUSH_STATES_MAX_ENTRIES:
            self._ambush_prev_anchor_state.popitem(last=False)
        while len(self._active_safe_closes) > ACTIVE_SAFE_CLOSES_MAX_ENTRIES:
            self._active_safe_closes.popitem(last=False)

    def _get_or_create_ambush_state(
        self,
        card_id: str,
        card_name: str,
        now_m: float,
    ) -> AmbushCardAlertState:
        st = self._ambush_alert_states.get(card_id)
        if st is None:
            seed_key = f"__restored__:{card_name}"
            seed = self._ambush_alert_states.pop(seed_key, None) if card_name else None
            if seed is not None:
                seed.card_id = card_id
                seed.last_touched_mono = now_m
                st = seed
            else:
                st = AmbushCardAlertState(
                    card_id=card_id,
                    card_name=card_name,
                    last_touched_mono=now_m,
                )
            self._ambush_alert_states[card_id] = st
        else:
            st.card_name = card_name or st.card_name
            st.last_touched_mono = now_m
            self._ambush_alert_states.move_to_end(card_id)
        while len(self._ambush_alert_states) > AMBUSH_STATES_MAX_ENTRIES:
            self._ambush_alert_states.popitem(last=False)
        return st

    # ------------------------------------------------------------------
    # 30s 时间窗只读公告索引（零自增 ID 水位线 / 零写库 / 释放游标）
    # ------------------------------------------------------------------

    async def _refresh_announcements_if_due(self, now_dt: datetime, now_m: float) -> float | None:
        if self._ann_last_refresh_mono > 0.0 and (now_m - self._ann_last_refresh_mono) < ANN_REFRESH_INTERVAL_SECONDS:
            return round(max(0.0, now_m - self._ann_last_refresh_mono), 1)
        ann_repo = getattr(self.state, "announcement_repo", None)
        db = getattr(ann_repo, "db", None) if ann_repo is not None else getattr(self.state, "db", None)
        if db is None:
            return None
        pub_since = (now_dt - timedelta(days=14)).isoformat()
        evt_since = (now_dt - timedelta(hours=72)).isoformat()
        rows: list[Any] = []
        try:
            async with db.execute(
                """
                SELECT id, exchange, kind, title, title_zh, category, symbols_json,
                       market_type, published_at, event_time, url, source
                FROM exchange_announcements
                WHERE alert_status != 'duplicate'
                  AND (
                    julianday(published_at) >= julianday(?)
                    OR (event_time IS NOT NULL AND julianday(event_time) >= julianday(?))
                  )
                ORDER BY julianday(published_at) DESC
                LIMIT 400
                """,
                (pub_since, evt_since),
            ) as cursor:
                rows = list(await cursor.fetchall())
        except Exception as exc:  # noqa: BLE001
            logger.debug("position_guardian announcement query failed: %s", type(exc).__name__)
            if self._ann_last_refresh_mono > 0.0:
                return round(max(0.0, now_m - self._ann_last_refresh_mono), 1)
            return None

        # 同步吸收 DelistingContext 已有下架条目（若存在）
        new_index: dict[str, list[AnnouncementInput]] = {}
        seen_ids_by_base: dict[str, set[str]] = {}
        import json as _json

        def _parse_iso(raw: Any) -> datetime | None:
            if not raw:
                return None
            if isinstance(raw, datetime):
                return _as_utc(raw)
            try:
                return _as_utc(datetime.fromisoformat(str(raw).replace("Z", "+00:00")))
            except ValueError:
                return None

        for r in rows:
            ann_id = str(r["id"] or "")
            raw_syms_json = r["symbols_json"]
            syms: tuple[str, ...] = ()
            if isinstance(raw_syms_json, str) and raw_syms_json.strip():
                try:
                    parsed = _json.loads(raw_syms_json)
                    if isinstance(parsed, list):
                        syms = tuple(str(s).strip() for s in parsed if s and str(s).strip())
                except ValueError:
                    syms = ()
            item = AnnouncementInput(
                id=ann_id,
                exchange=str(r["exchange"] or "").strip().lower(),
                kind=str(r["kind"] or "other").strip().lower(),
                title=str(r["title"] or ""),
                title_zh=str(r["title_zh"]) if r["title_zh"] else None,
                category=str(r["category"]) if r["category"] else None,
                symbols=syms,
                market_type=str(r["market_type"]) if r["market_type"] else None,
                published_at=_parse_iso(r["published_at"]),
                event_time=_parse_iso(r["event_time"]),
                url=str(r["url"]) if r["url"] else None,
                source=str(r["source"] or ""),
            )
            bases: set[str] = set()
            for s in syms:
                b, _ = extract_canonical_base_and_multiplier(s)
                if b:
                    bases.update(_expand_base_keys(b))
            for b in bases:
                if len(new_index) >= ANN_INDEX_MAX_BASES and b not in new_index:
                    continue
                bucket = new_index.setdefault(b, [])
                seen = seen_ids_by_base.setdefault(b, set())
                if ann_id in seen or len(bucket) >= ANN_PER_BASE_LIMIT:
                    continue
                seen.add(ann_id)
                bucket.append(item)
        del rows, seen_ids_by_base

        # 整字典原子替换，严格受限 ANN_INDEX_MAX_BASES & ANN_PER_BASE_LIMIT
        self._ann_by_base = {
            k: tuple(v[:ANN_PER_BASE_LIMIT])
            for k, v in list(new_index.items())[:ANN_INDEX_MAX_BASES]
        }
        del new_index
        self._ann_last_refresh_mono = now_m
        return 0.0

    def _lookup_announcements_for_card(self, base_a: str, base_b: str) -> tuple[AnnouncementInput, ...]:
        out: list[AnnouncementInput] = []
        seen: set[str] = set()
        keys: list[str] = []
        for b in (base_a, base_b):
            if b:
                for ek in _expand_base_keys(b):
                    if ek not in keys:
                        keys.append(ek)
        for k in keys:
            for item in self._ann_by_base.get(k, ()):
                if item.id not in seen:
                    seen.add(item.id)
                    out.append(item)
        return tuple(out)

    # ------------------------------------------------------------------
    # 单拍行情辅助查找（仅本拍临时使用，await/sleep 前显式 del）
    # ------------------------------------------------------------------

    def _find_market_for_leg(
        self,
        *,
        exchange: str,
        market_type: MarketType,
        raw_symbol: str | None,
        symbol: str | None,
        dex: str | None,
    ) -> MarketSnapshot | None:
        store = getattr(self.state, "snapshot_store", None)
        if store is None:
            return None
        canon_ex = canonical_exchange_name(exchange)
        find_fn = getattr(store, "find_market", None)
        if callable(find_fn) and raw_symbol:
            found = find_fn(canon_ex, market_type, raw_symbol, dex=dex)
            if found is not None:
                return found
            if dex and dex.lower() == "main":
                found = find_fn(canon_ex, market_type, raw_symbol, dex=None)
                if found is not None:
                    return found
        idx_fn = getattr(store, "get_instrument_symbol_index", None)
        if callable(idx_fn) and symbol:
            sym_u = symbol.strip().upper()
            for row in idx_fn().get(sym_u, ()):
                if (
                    getattr(row, "exchange", "").strip().lower() == canon_ex
                    and getattr(row, "market_type", None) == market_type
                ):
                    return row
        return None

    async def _resolve_dw_for_cards(
        self,
        cards: list[WebAstroCard],
        now_m: float,
    ) -> dict[str, dict[str, DwVenueInput]]:
        """复用 ArbSentinel 与 TradeAvailabilityService 充提缓存；仅含现货或 |价差|>=2% 时按 60s 周期每拍最多刷新 2 币。"""
        out: dict[str, dict[str, DwVenueInput]] = {}
        sentinel = getattr(self.state, "arb_sentinel_service", None)
        sentinel_states = getattr(sentinel, "_states", None) if sentinel is not None else None
        ta = getattr(self.state, "trade_availability_service", None)

        due_bases: list[str] = []
        seen_due: set[str] = set()
        for card in cards:
            base_a, _ = extract_canonical_base_and_multiplier(card.raw_symbol_a or card.symbol_a or card.name)
            base_b, _ = extract_canonical_base_and_multiplier(card.raw_symbol_b or card.symbol_b or card.name)
            st = self._alert_states.get(card.id or "")
            pt = (card.type or "FF").strip().upper()
            has_spot = ("S" in pt)
            wide_spread = card.close_spread_now is not None and abs(card.close_spread_now) >= 2.0

            for b in (base_a, base_b):
                if not b:
                    continue
                if isinstance(sentinel_states, dict) and b in sentinel_states:
                    s_dw = getattr(sentinel_states[b], "latest_dw_venues", None)
                    if isinstance(s_dw, dict) and s_dw:
                        bmap = out.setdefault(b, {})
                        for ex_k, dv in s_dw.items():
                            bmap[ex_k] = DwVenueInput(
                                exchange=dv.exchange,
                                query_status=dv.query_status,
                                deposit_state=dv.deposit_state,
                                withdraw_state=dv.withdraw_state,
                            )
                if (
                    ta is not None
                    and (has_spot or wide_spread)
                    and b not in seen_due
                    and (st is None or (now_m - st.last_dw_refresh_mono) >= DW_REFRESH_INTERVAL_SECONDS)
                ):
                    seen_due.add(b)
                    due_bases.append(b)

        refresh_batch = due_bases[:DW_MAX_COINS_PER_TICK]
        if ta is not None and refresh_batch:
            fetch_fn = getattr(ta, "fetch_spot_transfers_summary", None)
            if callable(fetch_fn):
                async def _poll_one(sym_base: str) -> tuple[str, dict[str, DwVenueInput]]:
                    try:
                        summary = await asyncio.wait_for(
                            fetch_fn(
                                f"{sym_base}USDT",
                                exchanges=TRIAGE_TRANSFER_EXCHANGES,
                                per_exchange_timeout=DW_PER_EXCHANGE_TIMEOUT_SECONDS,
                                cache_seconds=DW_REFRESH_INTERVAL_SECONDS,
                            ),
                            timeout=DW_PER_EXCHANGE_TIMEOUT_SECONDS + 1.0,
                        )
                    except Exception:  # noqa: BLE001
                        return sym_base, {}
                    venues_raw = summary.get("venues") if isinstance(summary, dict) else None
                    if not isinstance(venues_raw, list):
                        return sym_base, {}
                    parsed: dict[str, DwVenueInput] = {}
                    for row in venues_raw:
                        if not isinstance(row, dict):
                            continue
                        ex = canonical_exchange_name(str(row.get("exchange") or ""))
                        if not ex:
                            continue
                        parsed[ex] = DwVenueInput(
                            exchange=ex,
                            query_status=str(row.get("query_status") or "error"),
                            deposit_state=str(row.get("deposit_state") or "unknown"),
                            withdraw_state=str(row.get("withdraw_state") or "unknown"),
                        )
                    return sym_base, parsed

                dw_fetched = await asyncio.gather(*(_poll_one(b) for b in refresh_batch))
                for sym_base, parsed in dw_fetched:
                    if parsed:
                        out.setdefault(sym_base, {}).update(parsed)
                refreshed_set = set(refresh_batch)
                for card in cards:
                    if not card.id:
                        continue
                    b_a, _ = extract_canonical_base_and_multiplier(card.raw_symbol_a or card.symbol_a or card.name)
                    b_b, _ = extract_canonical_base_and_multiplier(card.raw_symbol_b or card.symbol_b or card.name)
                    if b_a in refreshed_set or b_b in refreshed_set:
                        st = self._get_or_create_alert_state(card.id, card.name, now_m)
                        st.last_dw_refresh_mono = now_m

        return out

    def _read_event_intel(
        self,
        *,
        card: WebAstroCard,
        base_a: str,
        base_b: str,
        canon_a: str,
        canon_b: str,
        now_ms: int,
    ) -> tuple[bool, bool, float | None, tuple[EventIntelFlagInput, ...]]:
        reader = getattr(self.state, "event_intel_reader", None)
        if reader is None or not getattr(reader, "configured", False):
            return False, False, None, ()
        flags: list[EventIntelFlagInput] = []
        any_stale = False
        worst_age: float | None = None
        seen_keys: set[tuple[str, str, str]] = set()
        bases = [b for b in dict.fromkeys((base_a, base_b)) if b]
        for b in bases:
            try:
                ctx = reader.get_symbol_context(
                    f"{b}USDT",
                    exchanges=(canon_a, canon_b),
                    buy_raw_symbol=card.raw_symbol_a,
                    sell_raw_symbol=card.raw_symbol_b,
                    buy_hl_dex=card.dex_a,
                    sell_hl_dex=card.dex_b,
                    now_ms=now_ms,
                )
            except Exception:  # noqa: BLE001
                any_stale = True
                continue
            if ctx.stale:
                any_stale = True
            if ctx.stale_age_seconds is not None:
                worst_age = ctx.stale_age_seconds if worst_age is None else max(worst_age, ctx.stale_age_seconds)
            for rf in ctx.red_flags:
                if rf.code == "EVENT_INTEL_STALE":
                    continue
                k = (rf.code, rf.venue, b)
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                flags.append(
                    EventIntelFlagInput(
                        code=rf.code,
                        severity=rf.severity,
                        title=rf.title,
                        detail=rf.detail,
                        venue=rf.venue,
                        asset=b,
                        expires_at_ms=rf.expires_at_ms,
                    )
                )
        return True, any_stale, worst_age, tuple(flags)

    # ------------------------------------------------------------------
    # 推送状态机步进 + 平仓后跟踪状态机
    # ------------------------------------------------------------------

    def _step_card_push_state(
        self,
        out: GuardianEvalOutput,
        card: WebAstroCard,
        st: GuardianCardAlertState,
        now_m: float,
    ) -> _PendingGuardianPush | None:
        """按 §3.4 推送状态机推进单卡：单拍直通 / 2 拍确认 / 3 拍降级消警 / 冷却穿透。"""
        v = out.pushable_verdict
        sym_tag = card.symbol_a or card.symbol_b or card.name
        st.zero_position_streak = 0

        # 维护连续名义失衡拍数
        if (
            card.holding
            and card.qty_a > 0
            and card.qty_b > 0
            and out.accounting.notional_imbalance_pct is not None
            and out.accounting.notional_imbalance_pct > 20.0
        ):
            st.imbalance_streak += 1
        else:
            st.imbalance_streak = 0

        # 处理 DATA_INCOMPLETE 持续计时（>=10m 推一次，每 6h 最多 1 次）
        if v == "DATA_INCOMPLETE":
            if st.incomplete_since_mono is None:
                st.incomplete_since_mono = now_m
            st.pending_verdict = ""
            st.pending_streak = 0
            persisted_s = now_m - st.incomplete_since_mono
            cooldown_ok = (st.last_incomplete_sent_mono <= 0.0) or (
                (now_m - st.last_incomplete_sent_mono) >= INCOMPLETE_COOLDOWN_SECONDS
            )
            if persisted_s >= INCOMPLETE_PERSIST_SECONDS and cooldown_ok:
                title = f"⚪ [持仓保镖] {card.name} 关键数据源缺失已超10分钟"
                kv_rows = [
                    ("卡片", f"{card.name} ({card.buy_ex}/{card.sell_ex})"),
                    ("状态", "关键数据源持续缺失/陈旧"),
                    ("原因", out.primary_reason or "投影或指数成分超时"),
                    ("建议", "请人工核对交易所盘口与成分状态"),
                ]

                def _commit_inc(_st: GuardianCardAlertState = st, _t: float = now_m) -> None:
                    _st.last_incomplete_sent_mono = _t
                    if not _st.active_verdict:
                        _st.active_verdict = "DATA_INCOMPLETE"

                return _PendingGuardianPush(
                    card_id=out.card_id,
                    card_name=out.card_name,
                    symbol=sym_tag,
                    kind="price_watch",
                    level="normal",
                    title=title,
                    kv_rows=kv_rows,
                    commit=_commit_inc,
                )
            return None
        else:
            st.incomplete_since_mono = None

        # 🔴 EXIT_NOW 或 🟡 WATCH_REDUCE
        if v in ("EXIT_NOW", "WATCH_REDUCE"):
            st.downgrade_streak = 0
            if v == "EXIT_NOW" and out.fast_pass_red:
                st.pending_verdict = "EXIT_NOW"
                st.pending_streak = 2
            elif st.pending_verdict == v or (_verdict_rank(st.pending_verdict) >= _verdict_rank(v) and st.pending_verdict):
                st.pending_streak += 1
                st.pending_verdict = v
            else:
                st.pending_verdict = v
                st.pending_streak = 1

            required = 1 if (v == "EXIT_NOW" and out.fast_pass_red) else 2
            if st.pending_streak < required:
                return None

            if v == "EXIT_NOW":
                reason_key = f"{out.primary_rule}:{out.primary_reason[:40]}"
                elapsed = (now_m - st.last_red_sent_mono) if st.last_red_sent_mono > 0.0 else float("inf")
                upgrading = st.active_verdict != "EXIT_NOW"
                adverse_breakthrough = (
                    out.accounting.adverse_dev_pct is not None
                    and st.last_red_adverse_dev is not None
                    and (out.accounting.adverse_dev_pct - st.last_red_adverse_dev) >= RED_BREAKTHROUGH_ADVERSE_DELTA_PCT
                )
                new_hard_event = bool(set(out.hard_event_keys) - set(st.last_red_hard_keys))
                different_reason = bool(st.last_red_reason_key and reason_key != st.last_red_reason_key)
                if (
                    not upgrading
                    and not adverse_breakthrough
                    and not new_hard_event
                    and not different_reason
                    and elapsed < RED_COOLDOWN_SECONDS
                ):
                    return None

                bleed_str = (
                    f"{out.accounting.bleed_24h_usdt:+.0f}U/天 (F24 {out.accounting.f24_pct:+.2f}%)"
                    if (out.accounting.bleed_24h_usdt is not None and out.accounting.f24_pct is not None)
                    else (f"F24 {out.accounting.f24_pct:+.2f}%" if out.accounting.f24_pct is not None else "--")
                )
                spread_str = (
                    f"现{out.accounting.close_spread_now:+.2f}% (偏离{out.accounting.adverse_dev_pct:+.2f}%)"
                    if (out.accounting.close_spread_now is not None and out.accounting.adverse_dev_pct is not None)
                    else (f"现{out.accounting.close_spread_now:+.2f}%" if out.accounting.close_spread_now is not None else "--")
                )
                title = f"🚨 [持仓保镖] {card.name} 建议立即平仓 [{out.primary_rule}]"
                kv_rows = [
                    ("主因", out.primary_reason),
                    ("价差", spread_str),
                    ("资费", bleed_str),
                    ("操作", "打开卡片抽屉→一键安全平仓"),
                ]

                def _commit_red(
                    _st: GuardianCardAlertState = st,
                    _t: float = now_m,
                    _rk: str = reason_key,
                    _adv: float | None = out.accounting.adverse_dev_pct,
                    _hk: tuple[str, ...] = out.hard_event_keys,
                ) -> None:
                    _st.active_verdict = "EXIT_NOW"
                    _st.last_red_sent_mono = _t
                    _st.last_red_reason_key = _rk
                    _st.last_red_adverse_dev = _adv
                    _st.last_red_hard_keys = _hk
                    _st.downgrade_streak = 0

                return _PendingGuardianPush(
                    card_id=out.card_id,
                    card_name=out.card_name,
                    symbol=sym_tag,
                    kind="card_control",
                    level="urgent",
                    title=title,
                    kv_rows=kv_rows,
                    commit=_commit_red,
                )

            # WATCH_REDUCE (🟡)
            if st.active_verdict == "EXIT_NOW":
                # 从 🔴 降级到 🟡 需连续 3 拍确认，暂不直接降级覆盖
                st.downgrade_streak += 1
                if st.downgrade_streak < 3:
                    return None
                st.active_verdict = "WATCH_REDUCE"
                st.downgrade_streak = 0

            elapsed_y = (now_m - st.last_yellow_sent_mono) if st.last_yellow_sent_mono > 0.0 else float("inf")
            if st.active_verdict == "WATCH_REDUCE" and elapsed_y < YELLOW_COOLDOWN_SECONDS:
                return None

            title = f"⚠️ [持仓保镖] {card.name} 警戒观察 [{out.primary_rule}]"
            kv_rows = [
                ("主因", out.primary_reason),
                ("价差", f"{out.accounting.close_spread_now:+.2f}%" if out.accounting.close_spread_now is not None else "--"),
                ("日流血", f"{out.accounting.bleed_24h_usdt:+.0f}U" if out.accounting.bleed_24h_usdt is not None else "--"),
                ("建议", "关注盘口与体检页，择机减仓"),
            ]

            def _commit_yellow(_st: GuardianCardAlertState = st, _t: float = now_m) -> None:
                _st.active_verdict = "WATCH_REDUCE"
                _st.last_yellow_sent_mono = _t
                _st.downgrade_streak = 0

            return _PendingGuardianPush(
                card_id=out.card_id,
                card_name=out.card_name,
                symbol=sym_tag,
                kind="price_watch",
                level="normal",
                title=title,
                kv_rows=kv_rows,
                commit=_commit_yellow,
            )

        # 安全/利好/中性态：若此前处于活跃告警，连续 3 拍确认消警并推 1 次
        st.pending_verdict = ""
        st.pending_streak = 0
        if st.active_verdict in ("EXIT_NOW", "WATCH_REDUCE"):
            st.downgrade_streak += 1
            if st.downgrade_streak >= 3:
                prev_v = st.active_verdict
                title = f"✅ [持仓保镖] {card.name} 风险解除（已消警）"
                kv_rows = [
                    ("原级别", "建议平仓" if prev_v == "EXIT_NOW" else "警戒观察"),
                    ("当前", "顺风利好" if v == "FAVORABLE_HOLD" else "平稳持有"),
                    ("价差", f"{out.accounting.close_spread_now:+.2f}%" if out.accounting.close_spread_now is not None else "--"),
                    ("说明", "连续 3 拍确认风险已消退"),
                ]

                def _commit_rec(_st: GuardianCardAlertState = st) -> None:
                    _st.active_verdict = ""
                    _st.downgrade_streak = 0
                    _st.last_red_reason_key = ""
                    _st.last_red_adverse_dev = None
                    _st.last_red_hard_keys = ()

                return _PendingGuardianPush(
                    card_id=out.card_id,
                    card_name=out.card_name,
                    symbol=sym_tag,
                    kind="price_watch",
                    level="normal",
                    title=title,
                    kv_rows=kv_rows,
                    commit=_commit_rec,
                )
        elif st.active_verdict == "DATA_INCOMPLETE":
            st.active_verdict = ""
            st.downgrade_streak = 0
        return None

    def _step_safe_close_tracking(
        self,
        *,
        holding_cards_by_id: dict[str, WebAstroCard],
        all_card_status_by_id: dict[str, tuple[str, bool, bool]],
        now_m: float,
        now_ms: int,
    ) -> tuple[list[_PendingGuardianPush], dict[str, StoredGuardianReport]]:
        """追踪活跃 Safe Close：双腿归零连 2 拍推完成 + 卫生横幅；90s 仍持仓推残仓（每 5m 最多 3 次）。"""
        pushes: list[_PendingGuardianPush] = []
        hygiene_reports: dict[str, StoredGuardianReport] = {}

        for cid, rec in list(self._active_safe_closes.items()):
            card_info = all_card_status_by_id.get(cid)
            if card_info is None:
                # 卡片已消失或已被删除
                self._active_safe_closes.pop(cid, None)
                continue
            cname, is_enabled, is_holding = card_info
            rec.card_name = cname or rec.card_name

            if rec.status == "completed_hygiene":
                # 用户已点击 L0 停卡，或超过 30m 自动清除卫生横幅
                if (not is_enabled and not is_holding) or (now_m - rec.completed_mono > SAFE_CLOSE_HYGIENE_TTL_SECONDS):
                    self._active_safe_closes.pop(cid, None)
                    continue
                if is_holding:
                    # 外部重新开了仓，退出卫生态
                    self._active_safe_closes.pop(cid, None)
                    continue
                hygiene_reports[cid] = self._build_hygiene_report(rec, now_m=now_m, now_ms=now_ms)
                continue

            # 仍在平仓中
            if not is_holding:
                rec.zero_streak += 1
                if rec.zero_streak >= 2:
                    msg = f"安全平仓已清零（当前状态仍为启用+禁开），建议点击「⏸ 一键停卡」归档暂停"
                    rec.status = "completed_hygiene"
                    rec.completed_mono = now_m
                    rec.hygiene_message = msg
                    hygiene_reports[cid] = self._build_hygiene_report(rec, now_m=now_m, now_ms=now_ms)

                    def _commit_done() -> None:
                        pass

                    pushes.append(
                        _PendingGuardianPush(
                            card_id=cid,
                            card_name=rec.card_name,
                            symbol=rec.symbol,
                            kind="price_watch",
                            level="normal",
                            title=f"✅ [持仓保镖] {rec.card_name} 安全平仓完成",
                            kv_rows=[
                                ("状态", "双腿持仓连续 2 拍归零"),
                                ("目标价差", f"{rec.target_close_pct:+.2f}%"),
                                ("下一步", "请在网页点「一键停卡」(不自动写)"),
                            ],
                            commit=_commit_done,
                        )
                    )
            else:
                rec.zero_streak = 0
                elapsed = now_m - rec.started_mono
                if elapsed >= SAFE_CLOSE_RESIDUAL_FIRST_SECONDS and rec.residual_alert_count < SAFE_CLOSE_RESIDUAL_MAX_ALERTS:
                    since_last = (
                        (now_m - rec.last_residual_alert_mono)
                        if rec.last_residual_alert_mono > 0.0
                        else float("inf")
                    )
                    if since_last >= SAFE_CLOSE_RESIDUAL_INTERVAL_SECONDS:
                        hcard = holding_cards_by_id.get(cid)
                        ntl_txt = f"{hcard.notional_usdt:.1f}U" if hcard is not None else "--"
                        sp_txt = (
                            f"{hcard.close_spread_now:+.2f}%"
                            if (hcard is not None and hcard.close_spread_now is not None)
                            else "--"
                        )
                        rec.status = "residual_warn"
                        next_idx = rec.residual_alert_count + 1

                        def _commit_res(_r: ActiveSafeCloseRecord = rec, _t: float = now_m) -> None:
                            _r.residual_alert_count += 1
                            _r.last_residual_alert_mono = _t

                        pushes.append(
                            _PendingGuardianPush(
                                card_id=cid,
                                card_name=rec.card_name,
                                symbol=rec.symbol,
                                kind="price_watch",
                                level="normal",
                                title=f"⏳ [持仓保镖] {rec.card_name} 平仓后 {int(elapsed)}s 仍有残仓 ({next_idx}/{SAFE_CLOSE_RESIDUAL_MAX_ALERTS})",
                                kv_rows=[
                                    ("剩余名义", ntl_txt),
                                    ("实时平仓价差", sp_txt),
                                    ("保护带目标", f"{rec.target_close_pct:+.2f}%"),
                                    ("建议", "盘口偏离保护带，请核查是否调宽滑点或手工拆单"),
                                ],
                                commit=_commit_res,
                            )
                        )

        return pushes, hygiene_reports

    def _build_hygiene_report(
        self,
        rec: ActiveSafeCloseRecord,
        *,
        now_m: float,
        now_ms: int,
    ) -> StoredGuardianReport:
        badge = WebAstroGuardianBadge(
            verdict="NEUTRAL_HOLD",
            severity="neutral",
            label="",
            primary_rule="SAFE_CLOSE_DONE",
            primary_reason=rec.hygiene_message,
            post_close_hygiene=True,
            hygiene_message=rec.hygiene_message,
            evaluated_at_ms=now_ms,
        )
        dossier = WebAstroGuardianDossier(
            card_id=rec.card_id,
            card_name=rec.card_name,
            holding=False,
            verdict="NEUTRAL_HOLD",
            severity="neutral",
            action_headline="✅ 安全平仓已清零（待停卡归档）",
            action_detail=rec.hygiene_message,
            primary_rule="SAFE_CLOSE_DONE",
            primary_reason=rec.hygiene_message,
            accounting=GuardianAccountingView(target_close_pct=rec.target_close_pct),
            safe_close=GuardianSafeCloseHint(
                eligible=False,
                block_code="CARD_HAS_NO_POSITION",
                block_reason="双腿已平清，请点击「⏸ 一键停卡」暂停卡片",
                max_buffer_pct=self.safe_close_max_buffer_pct,
                active_safe_close_status="completed_hygiene",
                hygiene_message=rec.hygiene_message,
            ),
            evaluated_at_ms=now_ms,
        )
        return StoredGuardianReport(
            card_id=rec.card_id,
            card_name=rec.card_name,
            badge=badge,
            dossier=dossier,
            evaluated_mono=now_m,
        )

    async def _deliver_single_push(
        self,
        *,
        kind: str,
        level: str,
        symbol: str | None,
        title: str,
        kv_rows: list[tuple[str, str]],
    ) -> bool:
        notifier = getattr(self.state, "feishu_notifier", None)
        if notifier is None or not getattr(notifier, "can_send_text", False):
            return False
        text = _format_pingdeck_alert(title, kv_rows)
        try:
            return bool(
                await notifier.send_text_confirmed(
                    text,
                    kind=kind,
                    symbol=symbol,
                    level=level,
                    record_timeout=3.0,
                )
            )
        except Exception:  # noqa: BLE001
            logger.warning("position_guardian push delivery failed title=%s", title[:60], exc_info=False)
            return False

    async def _deliver_pushes(self, pushes: list[_PendingGuardianPush]) -> int:
        if not pushes or not self.push_enabled:
            return 0
        sent = 0
        for p in pushes:
            ok = await self._deliver_single_push(
                kind=p.kind,
                level=p.level,
                symbol=p.symbol,
                title=p.title,
                kv_rows=p.kv_rows,
            )
            if ok:
                p.commit()
                sent += 1
        return sent

    # ------------------------------------------------------------------
    # 主单拍评估（run_once）与调度循环（run_loop）
    # ------------------------------------------------------------------

    async def run_once(self) -> bool:
        """执行单拍持仓体检、状态更新与按需推送（整拍在 run_loop 中受 10s 硬超时约束）。"""
        if not self.enabled:
            return True
        if not self._cooldowns_restored:
            await self.restore_cooldowns_from_db()

        now_dt = _as_utc(self._now_fn()) or datetime.now(UTC)
        now_m = self._mono_fn()
        now_ms = int(now_dt.timestamp() * 1000)

        web_svc = getattr(self.state, "web_astro_card_service", None)
        if web_svc is None:
            return True
        proj_fn = getattr(web_svc, "project_holding_cards_for_guardian", None)
        if not callable(proj_fn):
            return True

        try:
            proj_result = await proj_fn()
        except Exception as exc:  # noqa: BLE001
            logger.debug("position_guardian projection failed: %s", type(exc).__name__)
            return False

        # proj_result: (holding_cards, raw_pairs_by_id, all_card_status_by_id)
        holding_cards: list[WebAstroCard]
        raw_pairs_by_id: dict[str, Any]
        all_card_status_by_id: dict[str, tuple[str, bool, bool]]
        holding_cards, raw_pairs_by_id, all_card_status_by_id = proj_result

        self._last_tick_holding_count = len(holding_cards)
        holding_ids = {c.id for c in holding_cards if c.id}
        holding_by_id = {c.id: c for c in holding_cards if c.id}

        # 1. 静默清退双腿连续 2 拍归零的非活跃追踪告警状态
        for cid, st in list(self._alert_states.items()):
            if cid.startswith("__restored__:"):
                continue
            if cid not in holding_ids:
                st.zero_position_streak += 1
                if st.zero_position_streak >= 2:
                    self._alert_states.pop(cid, None)
                    self._prev_anchor_state.pop(cid, None)

        # 2. 更新 Safe Close 平仓后追踪（即便是 0 持仓也要完成卫生横幅转换）
        sc_pushes, hygiene_reports = self._step_safe_close_tracking(
            holding_cards_by_id=holding_by_id,
            all_card_status_by_id=all_card_status_by_id,
            now_m=now_m,
            now_ms=now_ms,
        )

        # #T069：卡片一旦进入 holding_ids，立即清除其空仓埋伏状态，确保持仓链路以空白状态接管
        for hid in holding_ids:
            self._ambush_alert_states.pop(hid, None)
            self._ambush_prev_anchor_state.pop(hid, None)

        new_reports: dict[str, StoredGuardianReport] = dict(hygiene_reports)
        pending_pushes: list[_PendingGuardianPush] = list(sc_pushes)
        ann_age_s: float | None = None

        if holding_cards:
            # 3. 30s 时间窗只读公告刷新 + 批量成分采样 + 按需充提刷新
            ann_age_s = await self._refresh_announcements_if_due(now_dt, now_m)

            # 构造批量成分请求（临时 MarketSnapshot 在 resolve_legs_batch 完成后立即 del）
            leg_requests: list[tuple[str, str, MarketType, str | None, str | None, MarketSnapshot | None]] = []
            for card in holding_cards:
                pt = (card.type or "FF").strip().upper()
                mt_a = MarketType.SPOT if pt in ("SF", "SS") else MarketType.FUTURE
                mt_b = MarketType.SPOT if pt in ("FS", "SS") else MarketType.FUTURE
                mkt_a = self._find_market_for_leg(
                    exchange=card.buy_ex,
                    market_type=mt_a,
                    raw_symbol=card.raw_symbol_a,
                    symbol=card.symbol_a,
                    dex=card.dex_a,
                )
                mkt_b = self._find_market_for_leg(
                    exchange=card.sell_ex,
                    market_type=mt_b,
                    raw_symbol=card.raw_symbol_b,
                    symbol=card.symbol_b,
                    dex=card.dex_b,
                )
                leg_requests.append((card.buy_ex, card.symbol_a or card.name, mt_a, card.dex_a, card.raw_symbol_a, mkt_a))
                leg_requests.append((card.sell_ex, card.symbol_b or card.name, mt_b, card.dex_b, card.raw_symbol_b, mkt_b))

            # 同步最新 index_component_provider / arb_sentinel_service 引用（lifespan 可能在启动后挂载）
            if self.shared_constituent_sampler.index_component_provider is None:
                self.shared_constituent_sampler.index_component_provider = getattr(
                    self.state, "index_component_provider", None
                )
            if self.shared_constituent_sampler.arb_sentinel_service is None:
                self.shared_constituent_sampler.arb_sentinel_service = getattr(
                    self.state, "arb_sentinel_service", None
                )

            leg_profiles: list[LegConstituentProfile] = await self.shared_constituent_sampler.resolve_legs_batch(
                leg_requests
            )
            del leg_requests

            dw_by_base = await self._resolve_dw_for_cards(holding_cards, now_m)

            liq_monitor = getattr(self.state, "position_liq_monitor", None)
            liq_snap_fn = getattr(liq_monitor, "snapshot_for_card", None) if liq_monitor is not None else None

            # 导入安全平仓资格校验纯函数（延迟导入避免循环依赖）
            from app.services.astro_card_core import check_safe_close_eligibility

            for idx, card in enumerate(holding_cards):
                if not card.id:
                    continue
                prof_a = leg_profiles[2 * idx]
                prof_b = leg_profiles[2 * idx + 1]
                canon_a, _ = canonical_venue(card.buy_ex)
                canon_b, _ = canonical_venue(card.sell_ex)
                base_a, _ = extract_canonical_base_and_multiplier(card.raw_symbol_a or card.symbol_a or card.name)
                base_b, _ = extract_canonical_base_and_multiplier(card.raw_symbol_b or card.symbol_b or card.name)

                st = self._get_or_create_alert_state(card.id, card.name, now_m)
                prev_anc = self._prev_anchor_state.get(card.id)

                # 组装 DW（检测 deposit_just_resumed）
                raw_dw_a = dw_by_base.get(base_a, {}).get(canon_a)
                raw_dw_b = dw_by_base.get(base_b, {}).get(canon_b)
                dw_a_inp: DwVenueInput | None = None
                if raw_dw_a is not None:
                    just_resumed_a = (
                        st.prev_deposit_state_a == "disabled"
                        and raw_dw_a.deposit_state in ("enabled", "partial")
                    )
                    dw_a_inp = DwVenueInput(
                        exchange=raw_dw_a.exchange,
                        query_status=raw_dw_a.query_status,
                        deposit_state=raw_dw_a.deposit_state,
                        withdraw_state=raw_dw_a.withdraw_state,
                        deposit_just_resumed=just_resumed_a,
                    )
                    if raw_dw_a.query_status == "ok" and raw_dw_a.deposit_state != "unknown":
                        st.prev_deposit_state_a = raw_dw_a.deposit_state

                dw_b_inp: DwVenueInput | None = None
                if raw_dw_b is not None:
                    just_resumed_b = (
                        st.prev_deposit_state_b == "disabled"
                        and raw_dw_b.deposit_state in ("enabled", "partial")
                    )
                    dw_b_inp = DwVenueInput(
                        exchange=raw_dw_b.exchange,
                        query_status=raw_dw_b.query_status,
                        deposit_state=raw_dw_b.deposit_state,
                        withdraw_state=raw_dw_b.withdraw_state,
                        deposit_just_resumed=just_resumed_b,
                    )
                    if raw_dw_b.query_status == "ok" and raw_dw_b.deposit_state != "unknown":
                        st.prev_deposit_state_b = raw_dw_b.deposit_state

                ei_cfg, ei_stale, ei_age, ei_flags = self._read_event_intel(
                    card=card,
                    base_a=base_a,
                    base_b=base_b,
                    canon_a=canon_a,
                    canon_b=canon_b,
                    now_ms=now_ms,
                )

                anns = self._lookup_announcements_for_card(base_a, base_b)

                # 只读 LiqRisk 快照（回退 card.risk）
                liq_level = card.risk.liq_level
                worst_liq_dist = card.risk.worst_liq_dist_pct
                spot_sev = card.risk.spot_exit_limit_severity
                spot_brief = card.risk.spot_exit_limit_brief
                if callable(liq_snap_fn):
                    try:
                        lsnap = liq_snap_fn(card.id)
                        if lsnap is not None:
                            if lsnap.liq_level != "unknown":
                                liq_level = lsnap.liq_level
                            if lsnap.worst_liq_dist_pct is not None:
                                worst_liq_dist = lsnap.worst_liq_dist_pct
                            if lsnap.spot_exit_limit_severity is not None:
                                spot_sev = lsnap.spot_exit_limit_severity
                                spot_brief = lsnap.spot_exit_limit_brief
                    except Exception:  # noqa: BLE001
                        pass

                # 计算 real_open_spread（复用均价，回退 open_condition_pct 在规则引擎内处理）
                real_open_spread: float | None = None
                if card.avg_open_a is not None and card.avg_open_b is not None and card.avg_open_a > 0 and card.avg_open_b > 0:
                    from app.services.mobile_summary import spread_pct as _spread_pct

                    if card.ratio_mode and card.effective_ratio_scale:
                        try:
                            sc = float(card.effective_ratio_scale)
                            if isfinite(sc) and sc > 0:
                                real_open_spread = round(_spread_pct(card.avg_open_a, card.avg_open_b * sc), 4)
                        except ValueError:
                            real_open_spread = None
                    else:
                        real_open_spread = round(_spread_pct(card.avg_open_a, card.avg_open_b), 4)

                rat = card.rationality
                tr_a = card.interval_transition_a
                tr_b = card.interval_transition_b
                raw_pair = raw_pairs_by_id.get(card.id)
                if raw_pair is not None:
                    sc_ok, sc_code, sc_reason, _sc_imb = check_safe_close_eligibility(
                        raw_pair,
                        mark_price_a=card.mark_price_a,
                        mark_price_b=card.mark_price_b,
                    )
                else:
                    sc_ok, sc_code, sc_reason = False, "POSITION_DATA_UNVERIFIED", "原始卡片数据不可用"

                sc_rec = self._active_safe_closes.get(card.id)
                sc_status: SafeCloseTrackStatus = sc_rec.status if sc_rec is not None else "none"
                sc_hygiene = sc_rec.hygiene_message if sc_rec is not None else ""

                eval_inp = GuardianEvalInput(
                    card_id=card.id,
                    card_name=card.name,
                    pair_type=card.type,
                    ratio_mode=card.ratio_mode,
                    buy_ex=card.buy_ex,
                    sell_ex=card.sell_ex,
                    symbol_a=card.symbol_a,
                    symbol_b=card.symbol_b,
                    raw_symbol_a=card.raw_symbol_a,
                    raw_symbol_b=card.raw_symbol_b,
                    dex_a=card.dex_a,
                    dex_b=card.dex_b,
                    status=card.status,
                    disable_open=card.disable_open,
                    disable_close=card.disable_close,
                    holding=card.holding,
                    qty_a=card.qty_a,
                    qty_b=card.qty_b,
                    avg_open_a=card.avg_open_a,
                    avg_open_b=card.avg_open_b,
                    leg_a_notional=(card.leg_a_mark_notional if card.leg_a_mark_notional is not None else card.leg_a_notional),
                    leg_b_notional=(card.leg_b_mark_notional if card.leg_b_mark_notional is not None else card.leg_b_notional),
                    close_spread_now=card.close_spread_now,
                    real_open_spread=real_open_spread,
                    open_condition_pct=card.open_condition_pct,
                    close_condition_pct=card.close_condition_pct,
                    book_width_pct=(rat.book_width_pct if rat is not None else None),
                    stale=card.stale,
                    snapshot_age_s=card.snapshot_age_s,
                    projection_error=card.metric_error,
                    funding_rate_a=card.funding_rate_a,
                    funding_interval_h_a=float(card.funding_interval_h_a) if card.funding_interval_h_a else None,
                    projected_funding_rate_a=(rat.projected_funding_rate_a if rat is not None else None),
                    funding_rate_b=card.funding_rate_b,
                    funding_interval_h_b=float(card.funding_interval_h_b) if card.funding_interval_h_b else None,
                    projected_funding_rate_b=(rat.projected_funding_rate_b if rat is not None else None),
                    interval_transition_a_phase=(tr_a.phase if tr_a is not None else None),
                    interval_transition_a_target_h=(tr_a.target_interval_hours if tr_a is not None else None),
                    interval_transition_a_within_8h=bool(rat.includes_interval_switch) if rat is not None else False,
                    interval_transition_a_switch_at_ms=(tr_a.earliest_switch_at_ms if tr_a is not None else None),
                    interval_transition_b_phase=(tr_b.phase if tr_b is not None else None),
                    interval_transition_b_target_h=(tr_b.target_interval_hours if tr_b is not None else None),
                    interval_transition_b_within_8h=bool(rat.includes_interval_switch) if rat is not None else False,
                    interval_transition_b_switch_at_ms=(tr_b.earliest_switch_at_ms if tr_b is not None else None),
                    leg_a_constituents=prof_a,
                    leg_b_constituents=prof_b,
                    dw_a=dw_a_inp,
                    dw_b=dw_b_inp,
                    dw_stale=(dw_a_inp is None and dw_b_inp is None),
                    event_intel_configured=ei_cfg,
                    event_intel_stale=ei_stale,
                    event_intel_age_s=ei_age,
                    event_intel_flags=ei_flags,
                    announcements=anns,
                    announcements_age_s=ann_age_s,
                    liq_level=liq_level,
                    worst_liq_dist_pct=worst_liq_dist,
                    spot_exit_limit_severity=spot_sev,
                    spot_exit_limit_brief=spot_brief,
                    now=now_dt,
                    imbalance_streak=st.imbalance_streak,
                    anchor_restored_streak=(prev_anc.restored_streak if prev_anc is not None else 0),
                    prev_close_spread=(prev_anc.prev_close_spread if prev_anc is not None else None),
                    safe_close_max_buffer_pct=self.safe_close_max_buffer_pct,
                    hard_event_always_red=True,
                    safe_close_eligible=sc_ok,
                    safe_close_block_code=sc_code,
                    safe_close_block_reason=sc_reason,
                    active_safe_close_status=sc_status,
                    hygiene_message=sc_hygiene,
                    **self._build_v23_eval_extras(card, st, real_open_spread, now_dt, now_m),
                )

                out = evaluate_position_guardian(eval_inp)
                # 更新 Huice v2.3 m09 60m 有界逆向偏离环形窗与峰值小时净息
                if out.accounting.adverse_dev_pct is not None:
                    st.adverse_window.push(now_m, float(out.accounting.adverse_dev_pct))
                if out.accounting.f24_pct is not None:
                    hr_net = float(out.accounting.f24_pct) / 24.0
                    if st.peak_hourly_net_fr_pct is None or hr_net > st.peak_hourly_net_fr_pct:
                        st.peak_hourly_net_fr_pct = hr_net

                # 更新锚定恢复跨拍状态
                anc = self._prev_anchor_state.get(card.id)
                if anc is None:
                    anc = PrevAnchorState(last_touched_mono=now_m)
                    self._prev_anchor_state[card.id] = anc
                else:
                    self._prev_anchor_state.move_to_end(card.id)
                anc.last_touched_mono = now_m
                if out.anchor_severed:
                    anc.was_severed = True
                    anc.restored_streak = 0
                else:
                    if anc.was_severed:
                        anc.restored_streak += 1
                        if anc.restored_streak >= 3:
                            anc.was_severed = False
                    else:
                        anc.restored_streak = 0
                anc.prev_close_spread = card.close_spread_now

                if len(new_reports) < REPORTS_MAX_ENTRIES:
                    new_reports[card.id] = StoredGuardianReport(
                        card_id=card.id,
                        card_name=card.name,
                        badge=out.to_badge(),
                        dossier=out.to_dossier(),
                        evaluated_mono=now_m,
                    )

                push_msg = self._step_card_push_state(out, card, st, now_m)
                if push_msg is not None:
                    pending_pushes.append(push_msg)

            del leg_profiles, dw_by_base

        # 3. 持仓报告整字典原子替换 + 零延迟优先投递持仓推送（严格隔离埋伏链路，绝不阻塞或影响持仓保镖）
        self._reports_by_card_id = new_reports
        self._prune_bounded_states(now_m)
        del holding_cards, raw_pairs_by_id, all_card_status_by_id, holding_by_id

        await self._deliver_pushes(pending_pushes)

        # 4. #T069 空仓运行中埋伏卡防接飞刀预警（独立后置异常隔离，失败绝不影响当拍持仓报告与推送）
        try:
            ambush_reports: dict[str, StoredGuardianReport] = {}
            ambush_pushes = await self._run_ambush_open_phase(
                web_svc=web_svc,
                holding_ids=holding_ids,
                new_reports=ambush_reports,
                now_dt=now_dt,
                now_m=now_m,
                now_ms=now_ms,
            )
            if ambush_reports:
                merged_reports = dict(self._reports_by_card_id)
                for cid, rep in ambush_reports.items():
                    if cid not in holding_ids and len(merged_reports) < REPORTS_MAX_ENTRIES:
                        merged_reports[cid] = rep
                self._reports_by_card_id = merged_reports
            self._prune_bounded_states(now_m)
            if ambush_pushes:
                await self._deliver_pushes(ambush_pushes)
        except Exception:  # noqa: BLE001
            logger.exception("position-guardian ambush-open phase failed (holding phase unaffected)")

        return True

    def _step_ambush_push_state(
        self,
        out: GuardianEvalOutput,
        card: WebAstroCard,
        st: AmbushCardAlertState,
        now_m: float,
    ) -> tuple[_PendingGuardianPush | None, bool]:
        """#T069 空仓埋伏卡防飞刀推送状态机：返回 (push_or_none, report_confirmed)。"""
        st.missing_streak = 0
        has_a4 = any(ev.rule_code == "A4_FUNDING_BURN" and ev.severity in ("red", "yellow") for ev in out.evidences)
        if has_a4:
            st.a4_streak += 1
        else:
            st.a4_streak = 0

        if out.severity not in ("red", "yellow") or not out.primary_rule:
            # 空仓链路 incomplete 永不推送；恢复正常静默清活跃态，不推解除消息
            st.active_severity = ""
            st.active_rule = ""
            return None, True

        # A4 连续 2 拍确认（仅当主雷是 A4 且连续拍数 < 2 时等待第二拍确认）
        if out.primary_rule == "A4_FUNDING_BURN" and st.a4_streak < 2:
            return None, False

        rule_code = out.primary_rule
        sev = out.severity
        dedup_k = (rule_code, sev)
        cooldown_s = AMBUSH_RED_COOLDOWN_SECONDS if sev == "red" else AMBUSH_YELLOW_COOLDOWN_SECONDS
        upgrading_to_red = (sev == "red" and st.active_severity == "yellow")

        last_sent = max(
            st.last_sent_by_key.get(dedup_k, 0.0),
            st.last_sent_by_key.get(("", sev), 0.0),
        )
        elapsed = (now_m - last_sent) if last_sent > 0.0 else float("inf")
        if not upgrading_to_red and elapsed < cooldown_s:
            st.active_severity = sev
            st.active_rule = rule_code
            return None, True

        open_str = (
            f"{card.open_condition_pct:+.2f}%"
            if card.open_condition_pct is not None and isfinite(card.open_condition_pct)
            else "--"
        )
        reason_txt = sanitize_ambush_text(out.primary_reason or rule_code)
        sym_tag = card.symbol_a or card.symbol_b or card.name

        if sev == "red":
            title = sanitize_ambush_text(f"🚨 [埋伏卡预警] {card.name} 空仓埋伏卡命中硬雷 [{rule_code}]")
            kv_rows = [
                ("卡片", f"{card.name} ({card.buy_ex}→{card.sell_ex} 空仓运行·开≥{open_str})"),
                ("雷因", reason_txt),
                ("风险", "脉冲触线将直接成交接飞刀"),
                ("建议", "请打开 Astro 卡片页手动关闭开仓或暂停该卡（系统只读，不会自动修改卡片）"),
            ]
            kind = "card_control"
            level = "urgent"
        else:
            title = sanitize_ambush_text(f"⚠️ [埋伏卡预警] {card.name} 空仓埋伏卡风险预警 [{rule_code}]")
            kv_rows = [
                ("卡片", f"{card.name} ({card.buy_ex}→{card.sell_ex} 空仓运行·开≥{open_str})"),
                ("雷因", reason_txt),
                ("建议", "请留意开仓条件，必要时打开 Astro 卡片页手动关闭开仓或暂停该卡（系统只读）"),
            ]
            kind = "price_watch"
            level = "normal"

        def _commit_ambush(
            _st: AmbushCardAlertState = st,
            _t: float = now_m,
            _dk: tuple[str, str] = dedup_k,
            _sev: str = sev,
            _rc: str = rule_code,
        ) -> None:
            _st.active_severity = _sev
            _st.active_rule = _rc
            _st.last_sent_by_key[_dk] = _t
            if len(_st.last_sent_by_key) > 16:
                oldest = min(_st.last_sent_by_key, key=lambda k: _st.last_sent_by_key[k])
                _st.last_sent_by_key.pop(oldest, None)

        return (
            _PendingGuardianPush(
                card_id=out.card_id,
                card_name=out.card_name,
                symbol=sym_tag,
                kind=kind,
                level=level,
                title=title,
                kv_rows=kv_rows,
                commit=_commit_ambush,
            ),
            True,
        )

    def _read_hip3_trade_state(self, exchange: str, raw_symbol: str | None, dex: str | None) -> str:
        canon, _ = canonical_venue(exchange)
        if canon != "hyperliquid":
            return ""
        hl_svc = getattr(self.state, "hyperliquid_trade_status_service", None)
        if hl_svc is None:
            return ""
        cache = getattr(hl_svc, "_cache", None)
        if not isinstance(cache, dict) or not raw_symbol:
            return ""
        raw_u = raw_symbol.strip().upper()
        dex_l = (dex or ("main" if ":" not in raw_u else raw_u.split(":", 1)[0])).strip().lower()
        for entry in cache.values():
            val = entry[1] if isinstance(entry, tuple) and len(entry) >= 2 else entry
            if not isinstance(val, dict):
                continue
            markets = val.get("markets")
            if not isinstance(markets, list):
                continue
            for item in markets:
                if not isinstance(item, dict):
                    continue
                if str(item.get("raw_symbol") or "").strip().upper() == raw_u or (
                    str(item.get("dex") or "").strip().lower() == dex_l
                    and str(item.get("symbol") or "").strip().upper() == raw_u.split(":", 1)[-1]
                ):
                    if item.get("is_delisted"):
                        return "DELISTED"
                    open_long = item.get("open_long")
                    open_short = item.get("open_short")
                    if (
                        isinstance(open_long, dict)
                        and open_long.get("state") == "blocked"
                        and isinstance(open_short, dict)
                        and open_short.get("state") == "blocked"
                    ):
                        return "CLOSE_ONLY"
        return ""

    async def _run_ambush_open_phase(
        self,
        *,
        web_svc: Any,
        holding_ids: set[str],
        new_reports: dict[str, StoredGuardianReport],
        now_dt: datetime,
        now_m: float,
        now_ms: int,
    ) -> list[_PendingGuardianPush]:
        proj_ambush_fn = getattr(web_svc, "project_ambush_open_cards_for_guardian", None)
        if not callable(proj_ambush_fn):
            self._last_tick_ambush_count = 0
            return []

        try:
            ambush_cards, _ambush_raw = await proj_ambush_fn()
        except Exception as exc:  # noqa: BLE001
            logger.debug("position_guardian ambush projection failed: %s", type(exc).__name__)
            return []

        # 防御性排除任何已进 holding_ids 的卡片
        ambush_cards = [c for c in ambush_cards if c.id and c.id not in holding_ids and not c.holding]
        self._last_tick_ambush_count = len(ambush_cards)
        ambush_ids = {c.id for c in ambush_cards if c.id}

        # 独立回收循环（镜像持仓回收，跳过 __restored__:，连续 2 拍不在 ambush_ids 静默 pop，不发解除推送）
        for cid, ast in list(self._ambush_alert_states.items()):
            if cid.startswith("__restored__:"):
                continue
            if cid not in ambush_ids:
                ast.missing_streak += 1
                if ast.missing_streak >= 2:
                    self._ambush_alert_states.pop(cid, None)
                    self._ambush_prev_anchor_state.pop(cid, None)

        if not ambush_cards:
            return []

        # 确保公告索引已刷新（无持仓时也必须刷新）
        await self._refresh_announcements_if_due(now_dt, now_m)

        # 提取临时行情标量并构造批量成分请求（resolve 后立即释放 MarketSnapshot 引用）
        leg_requests: list[tuple[str, str, MarketType, str | None, str | None, MarketSnapshot | None]] = []
        mkt_scalars: list[dict[str, Any]] = []
        for card in ambush_cards:
            pt = (card.type or "FF").strip().upper()
            mt_a = MarketType.SPOT if pt in ("SF", "SS") else MarketType.FUTURE
            mt_b = MarketType.SPOT if pt in ("FS", "SS") else MarketType.FUTURE
            mkt_a = self._find_market_for_leg(
                exchange=card.buy_ex,
                market_type=mt_a,
                raw_symbol=card.raw_symbol_a,
                symbol=card.symbol_a,
                dex=card.dex_a,
            )
            mkt_b = self._find_market_for_leg(
                exchange=card.sell_ex,
                market_type=mt_b,
                raw_symbol=card.raw_symbol_b,
                symbol=card.symbol_b,
                dex=card.dex_b,
            )
            leg_requests.append((card.buy_ex, card.symbol_a or card.name, mt_a, card.dex_a, card.raw_symbol_a, mkt_a))
            leg_requests.append((card.sell_ex, card.symbol_b or card.name, mt_b, card.dex_b, card.raw_symbol_b, mkt_b))

            def _tta_min(nxt_dt: datetime | None) -> float | None:
                u = _as_utc(nxt_dt)
                if u is None:
                    return None
                return max(0.0, (u - now_dt).total_seconds() / 60.0)

            next_dt_a = getattr(mkt_a, "funding_next_time", None) or card.next_funding_at_a
            next_dt_b = getattr(mkt_b, "funding_next_time", None) or card.next_funding_at_b
            mkt_scalars.append(
                {
                    "mt_a": mt_a,
                    "mt_b": mt_b,
                    "funding_rate_a": card.funding_rate_a if card.funding_rate_a is not None else getattr(mkt_a, "funding_rate_pct", None),
                    "funding_next_rate_a": getattr(mkt_a, "funding_next_rate_pct", None),
                    "funding_interval_h_a": (
                        float(card.funding_interval_h_a)
                        if card.funding_interval_h_a
                        else (
                            float(mkt_a.funding_interval_hours)
                            if (mkt_a is not None and mkt_a.funding_interval_hours)
                            else None
                        )
                    ),
                    "tta_a": _tta_min(next_dt_a),
                    "funding_rate_b": card.funding_rate_b if card.funding_rate_b is not None else getattr(mkt_b, "funding_rate_pct", None),
                    "funding_next_rate_b": getattr(mkt_b, "funding_next_rate_pct", None),
                    "funding_interval_h_b": (
                        float(card.funding_interval_h_b)
                        if card.funding_interval_h_b
                        else (
                            float(mkt_b.funding_interval_hours)
                            if (mkt_b is not None and mkt_b.funding_interval_hours)
                            else None
                        )
                    ),
                    "tta_b": _tta_min(next_dt_b),
                    "index_price_a": getattr(mkt_a, "index_price", None),
                    "index_price_b": getattr(mkt_b, "index_price", None),
                    "mult_a": float(getattr(mkt_a, "symbol_alias_price_multiplier", 1.0) or 1.0),
                    "mult_b": float(getattr(mkt_b, "symbol_alias_price_multiplier", 1.0) or 1.0),
                    "prem_a": card.premium_pct_a if card.premium_pct_a is not None else getattr(mkt_a, "premium_index_pct", None),
                    "prem_b": card.premium_pct_b if card.premium_pct_b is not None else getattr(mkt_b, "premium_index_pct", None),
                    "ref_price": card.mark_price_a or getattr(mkt_a, "mark_price", None) or getattr(mkt_a, "bid", None),
                }
            )
            del mkt_a, mkt_b

        if self.shared_constituent_sampler.index_component_provider is None:
            self.shared_constituent_sampler.index_component_provider = getattr(
                self.state, "index_component_provider", None
            )
        if self.shared_constituent_sampler.arb_sentinel_service is None:
            self.shared_constituent_sampler.arb_sentinel_service = getattr(
                self.state, "arb_sentinel_service", None
            )

        # 埋伏腿严格只读既有缓存/ArbSentinel（max_fetches_override=0），零新增外部 REST 采集权重
        leg_profiles: list[LegConstituentProfile] = await self.shared_constituent_sampler.resolve_legs_batch(
            leg_requests,
            max_fetches_override=0,
        )
        del leg_requests

        delist_ctx = getattr(self.state, "delisting_context", None)
        div_ctx = getattr(self.state, "dividend_context", None)
        pushes: list[_PendingGuardianPush] = []

        for idx, card in enumerate(ambush_cards):
            if not card.id:
                continue
            sc = mkt_scalars[idx]
            prof_a = leg_profiles[2 * idx]
            prof_b = leg_profiles[2 * idx + 1]
            canon_a, _ = canonical_venue(card.buy_ex)
            canon_b, _ = canonical_venue(card.sell_ex)
            base_a, _ = extract_canonical_base_and_multiplier(card.raw_symbol_a or card.symbol_a or card.name)
            base_b, _ = extract_canonical_base_and_multiplier(card.raw_symbol_b or card.symbol_b or card.name)

            ast = self._get_or_create_ambush_state(card.id, card.name, now_m)
            prev_anc = self._ambush_prev_anchor_state.get(card.id)

            _, _, _, ei_flags = self._read_event_intel(
                card=card,
                base_a=base_a,
                base_b=base_b,
                canon_a=canon_a,
                canon_b=canon_b,
                now_ms=now_ms,
            )
            anns = self._lookup_announcements_for_card(base_a, base_b)

            # A1: delisting_context 路线命中
            delist_on_route = False
            delist_hours: float | None = None
            delist_title = ""
            delist_detail = ""
            if delist_ctx is not None and hasattr(delist_ctx, "build_red_flag"):
                try:
                    dflag = delist_ctx.build_red_flag(
                        card.symbol_a or card.name,
                        buy_exchange=canon_a,
                        buy_market_type=sc["mt_a"].value,
                        sell_exchange=canon_b,
                        sell_market_type=sc["mt_b"].value,
                        buy_raw_symbol=card.raw_symbol_a,
                        sell_raw_symbol=card.raw_symbol_b,
                        now=now_dt,
                        has_holding=False,
                    )
                    if isinstance(dflag, dict) and dflag.get("on_route_leg"):
                        delist_on_route = True
                        if dflag.get("hours_to_delist") is not None:
                            delist_hours = float(dflag["hours_to_delist"])
                        delist_title = str(dflag.get("title") or "")
                        delist_detail = str(dflag.get("detail") or "")
                except Exception:  # noqa: BLE001
                    pass

            # A2: dividend_context.evaluate_route
            div_triggered = False
            div_code = ""
            div_label = ""
            div_summary = ""
            div_asymmetric = False
            div_est_yield: float | None = None
            if div_ctx is not None and hasattr(div_ctx, "evaluate_route"):
                try:
                    dres = div_ctx.evaluate_route(
                        card.symbol_a or card.name,
                        buy_exchange=canon_a,
                        buy_market_type=sc["mt_a"].value,
                        buy_raw_symbol=card.raw_symbol_a,
                        buy_hl_dex=card.dex_a,
                        sell_exchange=canon_b,
                        sell_market_type=sc["mt_b"].value,
                        sell_raw_symbol=card.raw_symbol_b,
                        sell_hl_dex=card.dex_b,
                        buy_premium_pct=sc["prem_a"],
                        sell_premium_pct=sc["prem_b"],
                        buy_funding_rate_pct=sc["funding_rate_a"],
                        sell_funding_rate_pct=sc["funding_rate_b"],
                        buy_funding_interval_hours=sc["funding_interval_h_a"],
                        sell_funding_interval_hours=sc["funding_interval_h_b"],
                        open_spread_pct=card.open_spread_now,
                        ref_price=sc["ref_price"],
                        now=now_dt,
                    )
                    if getattr(dres, "triggered", False):
                        div_triggered = True
                        div_code = str(getattr(dres, "code", "") or "")
                        div_label = str(getattr(dres, "label", "") or "")
                        div_summary = str(getattr(dres, "summary", "") or "")
                        leg_cmp = getattr(dres, "leg_comparison", None)
                        if isinstance(leg_cmp, dict):
                            div_asymmetric = bool(leg_cmp.get("asymmetric"))
                        est_y = getattr(dres, "estimated_yield_pct", None)
                        if est_y is not None and isfinite(float(est_y)):
                            div_est_yield = float(est_y)
                except Exception:  # noqa: BLE001
                    pass

            eval_inp = AmbushGuardianEvalInput(
                card_id=card.id,
                card_name=card.name,
                pair_type=card.type,
                ratio_mode=card.ratio_mode,
                buy_ex=card.buy_ex,
                sell_ex=card.sell_ex,
                symbol_a=card.symbol_a,
                symbol_b=card.symbol_b,
                raw_symbol_a=card.raw_symbol_a,
                raw_symbol_b=card.raw_symbol_b,
                dex_a=card.dex_a,
                dex_b=card.dex_b,
                status=card.status,
                disable_open=card.disable_open,
                disable_close=card.disable_close,
                open_condition_pct=card.open_condition_pct,
                close_condition_pct=card.close_condition_pct,
                open_spread_now=card.open_spread_now,
                close_spread_now=card.close_spread_now,
                stale=card.stale,
                snapshot_age_s=card.snapshot_age_s,
                projection_error=card.metric_error,
                funding_rate_a=sc["funding_rate_a"],
                funding_next_rate_a=sc["funding_next_rate_a"],
                funding_interval_h_a=sc["funding_interval_h_a"],
                tta_minutes_a=sc["tta_a"],
                funding_rate_b=sc["funding_rate_b"],
                funding_next_rate_b=sc["funding_next_rate_b"],
                funding_interval_h_b=sc["funding_interval_h_b"],
                tta_minutes_b=sc["tta_b"],
                index_price_a=sc["index_price_a"],
                index_price_b=sc["index_price_b"],
                price_multiplier_a=sc["mult_a"],
                price_multiplier_b=sc["mult_b"],
                leg_a_constituents=prof_a,
                leg_b_constituents=prof_b,
                prev_active_weights_a=(
                    tuple(prev_anc.active_weights_a.items())
                    if (prev_anc is not None and prev_anc.active_weights_a is not None)
                    else None
                ),
                prev_active_weights_b=(
                    tuple(prev_anc.active_weights_b.items())
                    if (prev_anc is not None and prev_anc.active_weights_b is not None)
                    else None
                ),
                prev_zeroed_a=(prev_anc.zeroed_a if prev_anc is not None else ()),
                prev_zeroed_b=(prev_anc.zeroed_b if prev_anc is not None else ()),
                delisting_on_route=delist_on_route,
                delisting_hours=delist_hours,
                delisting_title=delist_title,
                delisting_detail=delist_detail,
                hip3_trade_state_a=self._read_hip3_trade_state(card.buy_ex, card.raw_symbol_a, card.dex_a),
                hip3_trade_state_b=self._read_hip3_trade_state(card.sell_ex, card.raw_symbol_b, card.dex_b),
                event_intel_flags=ei_flags,
                announcements=anns,
                dividend_triggered=div_triggered,
                dividend_code=div_code,
                dividend_label=div_label,
                dividend_summary=div_summary,
                dividend_asymmetric=div_asymmetric,
                dividend_estimated_yield_pct=div_est_yield,
                now=now_dt,
            )

            out = evaluate_ambush_open_guardian(eval_inp)

            # 更新独立的 _ambush_prev_anchor_state（仅在 status=="ok" 时刷新基线）
            anc = self._ambush_prev_anchor_state.get(card.id)
            if anc is None:
                anc = AmbushPrevAnchorState(last_touched_mono=now_m)
                self._ambush_prev_anchor_state[card.id] = anc
            else:
                self._ambush_prev_anchor_state.move_to_end(card.id)
            anc.last_touched_mono = now_m
            if prof_a is not None and prof_a.status == "ok":
                anc.active_weights_a = prof_a.active_weights_dict()
                anc.zeroed_a = tuple(prof_a.zeroed_sources)
            if prof_b is not None and prof_b.status == "ok":
                anc.active_weights_b = prof_b.active_weights_dict()
                anc.zeroed_b = tuple(prof_b.zeroed_sources)

            push_msg, confirmed = self._step_ambush_push_state(out, card, ast, now_m)
            if push_msg is not None:
                pushes.append(push_msg)

            if (
                confirmed
                and out.severity in ("red", "yellow")
                and card.id not in new_reports
                and len(new_reports) < REPORTS_MAX_ENTRIES
            ):
                new_reports[card.id] = StoredGuardianReport(
                    card_id=card.id,
                    card_name=card.name,
                    badge=out.to_badge(),
                    dossier=out.to_dossier(),
                    evaluated_mono=now_m,
                )

        del ambush_cards, leg_profiles, mkt_scalars
        return pushes

    def _build_v23_eval_extras(
        self,
        card: WebAstroCard,
        st: GuardianCardAlertState,
        real_open_spread: float | None,
        now_dt: datetime,
        now_m: float,
    ) -> dict[str, Any]:
        """提取 Huice v2.3 m01/m09 所需的 60m 环形窗统计、开仓策略上下文与 12h 永续下架倒计时。"""
        _ = (real_open_spread, now_m)
        adv_min, adv_peak, adv_span = st.adverse_window.stats()
        opened_at_ms: int | None = None
        locked_first_settle_ms: int | None = None
        open_strat: str | None = None
        open_tmode: str | None = None
        journal = getattr(self.state, "astro_trade_journal", None)
        if journal is not None and card.id:
            open_rounds = getattr(journal, "_open_rounds", None)
            if isinstance(open_rounds, dict):
                ost = open_rounds.get(card.id)
                if ost is not None:
                    opened_at_ms = getattr(ost, "opened_at_ms", None)
                    locked_first_settle_ms = getattr(ost, "locked_first_settle_ms", None)
                    open_strat = getattr(ost, "open_signal_strategy", None)
                    open_tmode = getattr(ost, "open_signal_trigger_mode", None)
        hours_to_delist: float | None = None
        delist_ctx = getattr(self.state, "delisting_context", None)
        if delist_ctx is not None:
            try:
                buy_mt = "spot" if (card.type or "").upper().startswith("S") else "future"
                sell_mt = "spot" if len((card.type or "")) >= 2 and (card.type or "").upper()[1] == "S" else "future"
                flag = delist_ctx.build_red_flag(
                    card.symbol_a or card.name,
                    buy_exchange=canonical_venue(card.buy_ex)[0],
                    buy_market_type=buy_mt,
                    sell_exchange=canonical_venue(card.sell_ex)[0],
                    sell_market_type=sell_mt,
                    buy_raw_symbol=card.raw_symbol_a,
                    sell_raw_symbol=card.raw_symbol_b,
                    now=now_dt,
                    has_holding=True,
                )
                if isinstance(flag, dict) and flag.get("force_exit_12h") and flag.get("hours_to_delist") is not None:
                    hours_to_delist = float(flag["hours_to_delist"])
            except Exception:  # noqa: BLE001
                hours_to_delist = None
        return {
            "opened_at_ms": opened_at_ms,
            "locked_first_settle_ms": locked_first_settle_ms,
            "open_signal_strategy": open_strat,
            "open_signal_trigger_mode": open_tmode,
            "adverse_60m_min_pct": adv_min,
            "adverse_60m_peak_pct": adv_peak,
            "adverse_60m_span_minutes": adv_span,
            "peak_hourly_net_fr_pct": st.peak_hourly_net_fr_pct,
            "hours_to_route_perp_delist": hours_to_delist,
        }

    async def _sleep_or_wakeup(self, stop_event: asyncio.Event, timeout: float) -> None:
        if stop_event.is_set():
            return
        if self._wakeup_event.is_set():
            self._wakeup_event.clear()
            return
        stop_task = asyncio.create_task(stop_event.wait())
        wake_task = asyncio.create_task(self._wakeup_event.wait())
        try:
            done, pending = await asyncio.wait(
                (stop_task, wake_task),
                timeout=max(0.5, timeout),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if wake_task in done:
                self._wakeup_event.clear()
        except asyncio.CancelledError:
            stop_task.cancel()
            wake_task.cancel()
            await asyncio.gather(stop_task, wake_task, return_exceptions=True)
            raise

    async def run_loop(self, stop_event: asyncio.Event) -> None:
        """后台调度循环：有持仓 15s、无持仓 30s，整拍超时 10s 直接丢弃不堆积。"""
        while not stop_event.is_set():
            t0 = self._mono_fn()
            ok = True
            try:
                ok = await asyncio.wait_for(self.run_once(), timeout=TICK_TIMEOUT_SECONDS)
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                ok = False
                logger.warning("position-guardian-loop tick timed out (>%.1fs), dropped", TICK_TIMEOUT_SECONDS)
            except Exception:  # noqa: BLE001
                ok = False
                logger.exception("position-guardian-loop tick failed")
            beat(POSITION_GUARDIAN_TASK_NAME, ok)

            interval = (
                self.active_poll_seconds
                if (self._last_tick_holding_count > 0 or self._last_tick_ambush_count > 0 or self._active_safe_closes)
                else self.idle_poll_seconds
            )
            elapsed = self._mono_fn() - t0
            await self._sleep_or_wakeup(stop_event, max(1.0, interval - elapsed))
