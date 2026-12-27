"""已开持仓爆仓风险监控与分级提醒常驻服务（实盘真相源 + GC 双情景 + 零侵入 PingDeck）。

硬边界：
- 严禁导入 ccxt；
- 单池共享 httpx.AsyncClient（单请求超时 6.0s，全局并发上限 3）；
- 零 SQLite Schema 迁移（配置持久化于 app_settings["liq_risk_monitor_config_v1"]）；
- 所有常驻内存容器有界（告警状态表 OrderedDict maxsize=256 / 24h TTL）并全量登记 cache_census.py；
- 空仓自动降频：CEX 连续 3 拍空仓降频 120s，HL 降频 180s；出现对应所 holding Astro 卡立即下一拍唤醒回 20s；
- HL 多 DEX 串行间隔 >= 1.5s，零 metaAndAssetCtxs，并联动主站 HyperliquidAdapter 429 限频保护；
- 极危直通 P0（单拍直发突破冷却）、标准 P0/P1（连续 2 拍确认，恢复迟滞 3 拍）、平仓消失 3 拍消警、数据陈旧 3 拍/120s P1 中断提醒；
- 100% 复用 PingDeck 已注册路由（P0: card_control+urgent -> taoli-critical；P1/消警/中断: price_watch+normal -> taoli-price），
  正文严守「1 行标题 + <= 4 行 KV（值 <= 36 字符）」。
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import logging
from math import isfinite
import time
from typing import Any

import httpx

from app.db.repositories import SettingsRepository
from app.exchanges.base import DEFAULT_HEADERS, DEFAULT_LIMITS
from app.models.account_connection import (
    AccountConnectionExchange,
    AccountConnectionSecretPayload,
    StoredAccountConnection,
)
from app.models.market import MarketType
from app.models.position_liq_risk import (
    AccountMarginView,
    LiqRiskConfigUpdateRequest,
    LiqRiskMonitorConfig,
    LiqRiskOverviewResponse,
    LiqRiskSeverity,
    LiqRiskSummaryView,
    LiqStressView,
    SpotExitLimitRiskView,
    VenuePositionRiskView,
)
from app.runtime.supervisor import beat
from app.services.exchange_open_gate import (
    _normalize_leverage_exchange,
    _normalize_okx_spot_inst_id,
    _safe_price_multiplier,
)
from app.services.liq_stress_model import (
    AccountMarginSnapshot,
    CrossStressResult,
    VenuePositionRisk,
    compute_cross_stress,
    extract_canonical_base_and_multiplier,
)
from app.services.mobile_summary import legs_for, number, positive, select_default_hyperliquid_dex, text_field
from app.services.orderbook_validator import evaluate_compliant_liquidity
from app.services.position_liq_fetchers import (
    DEFAULT_REQUEST_TIMEOUT,
    fetch_binance_risk,
    fetch_bitget_risk,
    fetch_bybit_risk,
    fetch_gate_crossex_risk,
    fetch_gate_native_risk,
    fetch_hyperliquid_risk,
    fetch_okx_risk,
)

logger = logging.getLogger(__name__)

POSITION_LIQ_MONITOR_TASK_NAME = "position-liq-monitor-loop"
DEFAULT_POLL_INTERVAL_SECONDS = 20.0
IDLE_SLEEP_SECONDS = 30.0
EMPTY_CEX_POLL_INTERVAL_SECONDS = 120.0
EMPTY_HL_POLL_INTERVAL_SECONDS = 180.0
EMPTY_STREAK_FOR_SLOWDOWN = 3
HL_DEX_SERIAL_GAP_SECONDS = 1.5
MAX_CONCURRENT_POLLS = 3
STALE_AGE_SECONDS = 120.0
STALE_FAILURE_TICKS = 3
MANUAL_REFRESH_COOLDOWN_SECONDS = 5.0

P0_COOLDOWN_SECONDS = 600.0
P1_COOLDOWN_SECONDS = 1800.0
STALE_COOLDOWN_SECONDS = 1800.0
ALERT_STATE_MAX_ENTRIES = 256
ALERT_STATE_TTL_SECONDS = 86_400.0

SPOT_EXIT_RISKS_MAX_ENTRIES = 64
SPOT_EXIT_PROBE_CONCURRENCY = 3
SPOT_EXIT_PROBE_TIMEOUT_SECONDS = 1.5
SPOT_EXIT_P0_HEADROOM_PCT = 0.5
SPOT_EXIT_P1_HEADROOM_PCT = 1.5
SPOT_EXIT_RECOVERY_HEADROOM_PCT = 2.5
SPOT_EXIT_SUPPORTED_EXCHANGES = frozenset({"bybit", "okx"})

SEVERITY_SAFE = 0
SEVERITY_P1 = 1
SEVERITY_P0 = 2
SEVERITY_CRITICAL = 3

_EXCHANGE_SHORT = {
    "gate_crossex": "GC",
    "binance": "BN",
    "okx": "OKX",
    "bybit": "Bybit",
    "bitget": "Bitget",
    "gate": "Gate",
    "hyperliquid": "HL",
}


def _ex_short(ex: str) -> str:
    return _EXCHANGE_SHORT.get((ex or "").strip().lower(), ex or "?")


def _trim_kv(value: str, max_len: int = 36) -> str:
    s = " ".join((value or "").split()).strip()
    if len(s) <= max_len:
        return s
    return s[: max_len - 1] + "…"


def _fmt_price(v: float | None) -> str:
    if v is None or not isfinite(v):
        return "--"
    av = abs(v)
    if av >= 1000:
        return f"{v:.2f}"
    if av >= 1:
        return f"{v:.4f}"
    if av >= 0.01:
        return f"{v:.5f}"
    return f"{v:.6g}"


def _severity_to_label(level: int) -> LiqRiskSeverity:
    if level >= SEVERITY_CRITICAL:
        return "critical"
    if level == SEVERITY_P0:
        return "danger"
    if level == SEVERITY_P1:
        return "warn"
    return "safe"


def _format_pingdeck_alert(title: str, kv_rows: list[tuple[str, str]]) -> str:
    """按 taoli1_bridge.py 通用卡片契约构建：1 行标题 + <=4 行 KV（键无空格 <=18 字，值 <=36 字）。"""
    clean_title = " ".join(title.split()).strip()[:120]
    lines = [clean_title]
    for raw_k, raw_v in kv_rows[:4]:
        k = "".join(raw_k.split()).replace(":", "").replace("：", "")[:18]
        v = _trim_kv(raw_v, 36)
        if k and v:
            lines.append(f"{k}：{v}")
    return "\n".join(lines)


@dataclass(slots=True)
class AccountPollScheduleState:
    consecutive_empty_ticks: int = 0
    consecutive_failures: int = 0
    next_poll_mono: float = 0.0
    last_success_mono: float = 0.0
    last_success_ts: float = 0.0
    last_known_has_positions: bool = False


@dataclass(slots=True)
class LiqAlertKeyState:
    pending_level: int = 0
    pending_streak: int = 0
    active_level: int = 0  # 已实际发出告警的最高活跃档位 (1=P1, 2=P0, 3=Critical)
    safe_streak: int = 0
    last_sent_mono: float = 0.0
    last_sent_level: int = 0
    last_touched_mono: float = 0.0
    # 供平仓消失消警使用的人类可读摘要
    label: str = ""
    symbol: str = ""
    exchange: str = ""


@dataclass(slots=True)
class MatchedLegLiveRisk:
    position: VenuePositionRisk
    account: AccountMarginSnapshot
    stress: CrossStressResult | None
    stale: bool


@dataclass(frozen=True, slots=True)
class SpotExitLimitRiskSnapshot:
    """在持现货平仓限价风险只读快照（仅含轻量标量，严禁驻留 MarketSnapshot/OrderBookSnapshot）。"""

    key: str
    exchange: str
    raw_symbol: str
    canonical_base: str
    close_side: str  # "sell" | "buy"
    source_kind: str  # "astro_card" | "account_balance" | "both"
    related_label: str
    holding_usd: float | None
    reference_price: float | None
    limit_price: float | None
    headroom_pct: float | None
    compliant_depth_usdt: float | None
    min_required_depth_usdt: float
    severity_int: int  # 0=safe, 1=P1, 2=P0, 3=CRITICAL
    reason: str
    updated_at: float
    updated_mono: float


@dataclass(frozen=True, slots=True)
class CardLiqGuardianSnapshot:
    """供 PositionGuardianService 只读消费的单卡强平与现货退路墙纯标量快照（零 HTTP）。"""

    card_id: str
    liq_level: LiqRiskSeverity
    worst_liq_dist_pct: float | None = None
    account_mmr_pct: float | None = None
    spot_exit_limit_severity: str | None = None
    spot_exit_limit_brief: str | None = None
    stale: bool = False


@dataclass(slots=True)
class _PendingAlertMessage:
    key: str
    target_level: int  # 0 表示消警，1=P1，2=P0，3=Critical
    is_recovery: bool
    is_stale_notice: bool
    kind: str  # "card_control" | "price_watch"
    level: str  # "urgent" | "normal"
    symbol: str | None
    title: str
    kv_rows: list[tuple[str, str]]
    commit: Callable[[], None]


class LiquidationRiskMonitorService:
    """已开持仓爆仓风险常驻监控、双情景计算、状态机推送与 O(1) 卡片叠加数据源。"""

    def __init__(
        self,
        *,
        account_connection_service: Any,
        settings_repo: SettingsRepository | None = None,
        snapshot_store: Any = None,
        astro_client: Any = None,
        feishu_notifier: Any = None,
        hyperliquid_adapter: Any = None,
        open_gate_index: Any = None,
        order_book_fetcher: Callable[[str, str, MarketType, str, int], Awaitable[Any]] | None = None,
        http_client: httpx.AsyncClient | None = None,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT,
        hl_dex_gap_seconds: float = HL_DEX_SERIAL_GAP_SECONDS,
        clock: Callable[[], float] | None = None,
        now_fn: Callable[[], datetime] | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.account_connection_service = account_connection_service
        self.settings_repo = settings_repo
        self.snapshot_store = snapshot_store
        self.astro_client = astro_client
        self.feishu_notifier = feishu_notifier
        self.hyperliquid_adapter = hyperliquid_adapter
        self.open_gate_index = open_gate_index
        self._order_book_fetcher = order_book_fetcher

        self._http_client = http_client
        self._owns_client = http_client is None
        self.poll_interval_seconds = float(poll_interval_seconds)
        self.request_timeout_seconds = float(request_timeout_seconds)
        self.hl_dex_gap_seconds = float(hl_dex_gap_seconds)
        self._clock = clock or time.monotonic
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._sleep_fn = sleep_fn or asyncio.sleep

        self._config: LiqRiskMonitorConfig = LiqRiskMonitorConfig()
        self._config_loaded: bool = False
        self._wakeup_event = asyncio.Event()
        self._poll_lock = asyncio.Lock()

        # 全部纳入 cache_census.py 显式路径盘点（在 __init__ 急切初始化为空）
        self._account_snapshots: dict[tuple[str, str], AccountMarginSnapshot] = {}
        self._position_risks: dict[tuple[str, str], list[VenuePositionRisk]] = {}
        self._stress_results: dict[tuple[str, str], CrossStressResult] = {}
        self._alert_states: OrderedDict[str, LiqAlertKeyState] = OrderedDict()
        self._poll_states: dict[tuple[str, str], AccountPollScheduleState] = {}
        self._spot_exit_risks: OrderedDict[str, SpotExitLimitRiskSnapshot] = OrderedDict()

        # 6 元组快速内存索引（仅指向 _position_risks 内的同一 slots 对象，每拍原子重建）
        # key: (exchange, sub_exchange, canonical_base, side, dex or "") -> list[(AccountMarginSnapshot, VenuePositionRisk, CrossStressResult | None)]
        self._leg_index: dict[
            tuple[str, str, str, str, str],
            list[tuple[AccountMarginSnapshot, VenuePositionRisk, CrossStressResult | None]],
        ] = {}
        self._hl_local_rate_limited_until: float = 0.0
        self._last_manual_refresh_mono: float | None = None
        self._latest_astro_pairs: list[dict[str, Any]] = []
        self._astro_pairs_authoritative: bool = False

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.request_timeout_seconds),
                limits=DEFAULT_LIMITS,
                headers=DEFAULT_HEADERS,
                follow_redirects=True,
            )
        return self._http_client

    async def aclose(self) -> None:
        if self._http_client is not None and self._owns_client:
            await self._http_client.aclose()
            self._http_client = None

    async def load_config(self) -> LiqRiskMonitorConfig:
        if self.settings_repo is not None:
            try:
                self._config = await self.settings_repo.get_liq_risk_config()
            except Exception:  # noqa: BLE001
                logger.warning("Failed to load liq_risk_monitor_config_v1; keeping cached config")
        self._config_loaded = True
        return self._config

    @property
    def config(self) -> LiqRiskMonitorConfig:
        return self._config

    async def update_config(self, req: LiqRiskConfigUpdateRequest) -> LiqRiskMonitorConfig:
        if not self._config_loaded:
            await self.load_config()
        updates: dict[str, Any] = {}
        for field_name in (
            "enabled",
            "theoretical_push_enabled",
            "mmr_p1_pct",
            "mmr_p0_pct",
            "mmr_critical_pct",
            "liq_dist_p1_pct",
            "liq_dist_p0_pct",
            "liq_dist_critical_pct",
            "gc_scenario_a_p1_pct",
            "gc_scenario_a_p0_pct",
            "gc_scenario_a_critical_pct",
            "gc_spread_p1_pct",
            "gc_spread_p0_pct",
        ):
            val = getattr(req, field_name)
            if val is not None:
                updates[field_name] = val
        if req.mute_hours is not None:
            if req.mute_hours <= 0.0:
                updates["muted_until"] = None
            else:
                updates["muted_until"] = self._now_fn() + timedelta(hours=float(req.mute_hours))
        merged_data = self._config.model_dump()
        merged_data.update(updates)
        next_cfg = LiqRiskMonitorConfig.model_validate(merged_data)
        if self.settings_repo is not None:
            next_cfg = await self.settings_repo.set_liq_risk_config(next_cfg)
        self._config = next_cfg
        self._config_loaded = True
        self._wakeup_event.set()
        return next_cfg

    def is_muted(self, now_dt: datetime | None = None) -> bool:
        until = self._config.muted_until
        if until is None:
            return False
        cur = now_dt or self._now_fn()
        if until.tzinfo is None:
            until = until.replace(tzinfo=UTC)
        if cur.tzinfo is None:
            cur = cur.replace(tzinfo=UTC)
        return cur < until

    def _lookup_coin_usd_price(self, coin: str) -> float | None:
        """零 HTTP 复用 SnapshotStore 查找非稳定币现价（供 Gate CrossEx 非稳定币敞口折算）。"""
        store = self.snapshot_store
        if store is None:
            return None
        target = f"{coin.strip().upper()}USDT"
        index_getter = getattr(store, "get_instrument_symbol_index", None)
        rows = index_getter().get(target, ()) if callable(index_getter) else ()
        for row in rows:
            px = getattr(row, "mark_price", None) or getattr(row, "bid", None)
            if isinstance(px, (int, float)) and isfinite(px) and px > 0.0:
                return float(px)
        return None

    def _lookup_hl_mark_price(self, dex: str, raw_coin: str) -> float | None:
        """零 HTTP 复用 SnapshotStore 查找 Hyperliquid 标记价（严禁调用 metaAndAssetCtxs）。"""
        store = self.snapshot_store
        if store is None:
            return None
        norm_dex = (dex or "main").strip().lower() or "main"
        coin_up = (raw_coin or "").strip().upper()
        if not coin_up:
            return None
        pure_coin = coin_up.split(":", 1)[-1]
        candidates = (f"{pure_coin}USDT", f"{pure_coin}USDC", pure_coin)
        index_getter = getattr(store, "get_instrument_symbol_index", None)
        if callable(index_getter):
            by_sym = index_getter()
            for sym in candidates:
                for row in by_sym.get(sym, ()):
                    if getattr(row, "exchange", "") != "hyperliquid":
                        continue
                    if getattr(row, "market_type", None) != MarketType.FUTURE:
                        continue
                    row_dex = (getattr(row, "dex", None) or "main").strip().lower() or "main"
                    if row_dex != norm_dex:
                        continue
                    # Huice v2.3 m08 P0-C3：严禁回退乘过 FX 的 row.bid 与原生 liqPx 混币，仅用同源未折算 mark_price
                    px = getattr(row, "mark_price", None)
                    if isinstance(px, (int, float)) and isfinite(px) and px > 0.0:
                        return float(px)
                    raw_bid = getattr(row, "bid", None)
                    if isinstance(raw_bid, (int, float)) and isfinite(raw_bid) and raw_bid > 0.0:
                        fx_r = getattr(row, "quote_conversion_rate", None)
                        fx_src = getattr(row, "quote_conversion_source", None)
                        if fx_src and isinstance(fx_r, (int, float)) and isfinite(fx_r) and fx_r > 0.0:
                            return float(raw_bid) / float(fx_r)
                        return float(raw_bid)
        return None

    def _is_hl_rate_limited(self, now_mono: float) -> bool:
        if now_mono < self._hl_local_rate_limited_until:
            return True
        adapter = self.hyperliquid_adapter
        if adapter is not None:
            until = getattr(adapter, "_rate_limited_until", 0.0)
            if isinstance(until, (int, float)) and now_mono < float(until):
                return True
        return False

    def _note_hl_rate_limit(self, now_mono: float) -> None:
        self._hl_local_rate_limited_until = max(self._hl_local_rate_limited_until, now_mono + 30.0)
        adapter = self.hyperliquid_adapter
        if adapter is not None:
            note_fn = getattr(adapter, "_note_rate_limit", None)
            if callable(note_fn):
                try:
                    note_fn(now_mono)
                except Exception:  # noqa: BLE001
                    pass

    def _infer_hl_dex_from_store(self, symbol: str) -> str:
        """Astro 卡片未显式填 HlDex 时，零 HTTP 从 SnapshotStore 推断真实 HL DEX（支持 xyz 等 HIP-3）。"""
        store = self.snapshot_store
        if store is None or not symbol:
            return "main"
        sym_up = symbol.strip().upper()
        index_getter = getattr(store, "get_instrument_symbol_index", None)
        rows = index_getter().get(sym_up, ()) if callable(index_getter) else ()
        dexes: list[str] = []
        for row in rows:
            if getattr(row, "exchange", "") != "hyperliquid":
                continue
            if getattr(row, "market_type", None) != MarketType.FUTURE:
                continue
            d = getattr(row, "dex", None)
            if not d:
                raw_s = str(getattr(row, "raw_symbol", "") or "")
                if ":" in raw_s:
                    d = raw_s.split(":", 1)[0]
            dexes.append((d or "main").strip().lower() or "main")
        return select_default_hyperliquid_dex(dexes) if dexes else "main"

    async def _discover_holding_venues_from_astro(self) -> tuple[bool, set[str], set[str]]:
        """只读复用 Astro 卡片缓存，提取：(是否有任意持仓卡, 活跃交易所集合, 活跃 HL DEX 集合)。"""
        client = self.astro_client
        if client is None or not getattr(getattr(client, "config", None), "configured", False):
            self._latest_astro_pairs = []
            self._astro_pairs_authoritative = False
            return False, set(), set()
        # Huice v2.3 m08 P0-C4：优先调用只读刷新缓存接口，避免读取陈旧 _pairs_cache
        pairs = None
        readonly_fn = getattr(client, "list_pairs_cached_readonly", None)
        list_fn = readonly_fn if callable(readonly_fn) else getattr(client, "list_pairs_cached", None)
        if callable(list_fn):
            try:
                pairs = await asyncio.wait_for(list_fn(), timeout=3.0)
            except Exception:  # noqa: BLE001
                pairs = getattr(client, "_pairs_cache", None)
        else:
            pairs = getattr(client, "_pairs_cache", None)
        if not isinstance(pairs, list):
            self._latest_astro_pairs = []
            self._astro_pairs_authoritative = False
            return False, set(), set()

        self._latest_astro_pairs = [p for p in pairs if isinstance(p, dict)]
        self._astro_pairs_authoritative = True
        has_any_holding = False
        holding_exchanges: set[str] = set()
        holding_hl_dexes: set[str] = set()
        for pair in self._latest_astro_pairs:
            qty_a = abs(number(pair.get("aExPosition")) or 0.0)
            qty_b = abs(number(pair.get("bExPosition")) or 0.0)
            if not (qty_a > 0.0 or qty_b > 0.0):
                continue
            has_any_holding = True
            buy_raw = text_field(pair, "buyEx").strip().lower()
            sell_raw = text_field(pair, "sellEx").strip().lower()
            if (qty_a > 0.0 and buy_raw.startswith("gc-")) or (qty_b > 0.0 and sell_raw.startswith("gc-")):
                holding_exchanges.add("gate_crossex")
            legs = legs_for(pair)
            for idx, leg in enumerate(legs):
                leg_qty = qty_a if idx == 0 else qty_b
                if leg_qty <= 0.0:
                    continue
                raw_ex = buy_raw if idx == 0 else sell_raw
                if leg.market_type == MarketType.SPOT:
                    spot_ex = _normalize_leverage_exchange(raw_ex or leg.exchange)
                    if spot_ex in SPOT_EXIT_SUPPORTED_EXCHANGES:
                        holding_exchanges.add(spot_ex)
                    continue
                if leg.market_type != MarketType.FUTURE:
                    continue
                if raw_ex.startswith("gc-"):
                    holding_exchanges.add("gate_crossex")
                else:
                    holding_exchanges.add(leg.exchange)
                    if leg.exchange == "hyperliquid":
                        inferred_dex = (
                            leg.dex.strip().lower()
                            if leg.dex and leg.dex.strip()
                            else self._infer_hl_dex_from_store(leg.symbol)
                        )
                        holding_hl_dexes.add(inferred_dex or "main")
        return has_any_holding, holding_exchanges, holding_hl_dexes

    def _get_or_create_alert_state(self, key: str, now_mono: float) -> LiqAlertKeyState:
        st = self._alert_states.get(key)
        if st is None:
            st = LiqAlertKeyState(last_touched_mono=now_mono)
            self._alert_states[key] = st
        else:
            st.last_touched_mono = now_mono
            self._alert_states.move_to_end(key)
        while len(self._alert_states) > ALERT_STATE_MAX_ENTRIES:
            self._alert_states.popitem(last=False)
        return st

    def _prune_alert_states(self, now_mono: float) -> None:
        cutoff = now_mono - ALERT_STATE_TTL_SECONDS
        stale_keys = [
            k
            for k, v in self._alert_states.items()
            if v.last_touched_mono < cutoff
        ]
        for k in stale_keys:
            self._alert_states.pop(k, None)
        while len(self._alert_states) > ALERT_STATE_MAX_ENTRIES:
            self._alert_states.popitem(last=False)

    def _evaluate_account_severity(
        self,
        snap: AccountMarginSnapshot,
        stress: CrossStressResult | None,
    ) -> tuple[int, list[str]]:
        """返回 (severity_int, reasons)。"""
        if snap.status != "ok":
            return SEVERITY_SAFE, []
        cfg = self._config
        sev = SEVERITY_SAFE
        reasons: list[str] = []

        mmr = snap.mmr_usage_pct
        if mmr is not None and isfinite(mmr):
            if mmr >= cfg.mmr_critical_pct:
                sev = max(sev, SEVERITY_CRITICAL)
                reasons.append(f"整户MMR {mmr:.1f}%>=极危{cfg.mmr_critical_pct:.0f}%")
            elif mmr >= cfg.mmr_p0_pct:
                sev = max(sev, SEVERITY_P0)
                reasons.append(f"整户MMR {mmr:.1f}%>={cfg.mmr_p0_pct:.0f}%")
            elif mmr >= cfg.mmr_p1_pct:
                sev = max(sev, SEVERITY_P1)
                reasons.append(f"整户MMR {mmr:.1f}%>={cfg.mmr_p1_pct:.0f}%")

        # Huice v2.3 m08 P0-C1：解禁全 7 路（BN/OKX/Bybit/Bitget/Gate/HL/GC）全仓情景 A 与情景 B 告警
        if stress is not None and stress.exposure_direction != "empty":
            venue_prefix = "GC" if snap.exchange == "gate_crossex" else snap.exchange.upper()
            if stress.exposure_direction == "breached":
                sev = max(sev, SEVERITY_CRITICAL)
                reasons.append(f"{venue_prefix}全仓净值<=维持保证金")
            else:
                if stress.scenario_a_up_pct is not None:
                    up = stress.scenario_a_up_pct
                    if up < cfg.gc_scenario_a_critical_pct:
                        sev = max(sev, SEVERITY_CRITICAL)
                        reasons.append(f"抗涨+{up:.1f}%<极危{cfg.gc_scenario_a_critical_pct:.0f}%")
                    elif up < cfg.gc_scenario_a_p0_pct:
                        sev = max(sev, SEVERITY_P0)
                        reasons.append(f"抗涨+{up:.1f}%<{cfg.gc_scenario_a_p0_pct:.0f}%")
                    elif up < cfg.gc_scenario_a_p1_pct:
                        sev = max(sev, SEVERITY_P1)
                        reasons.append(f"抗涨+{up:.1f}%<{cfg.gc_scenario_a_p1_pct:.0f}%")
                if stress.scenario_a_down_pct is not None:
                    down_abs = abs(stress.scenario_a_down_pct)
                    if down_abs < cfg.gc_scenario_a_critical_pct:
                        sev = max(sev, SEVERITY_CRITICAL)
                        reasons.append(f"抗跌-{down_abs:.1f}%<极危{cfg.gc_scenario_a_critical_pct:.0f}%")
                    elif down_abs < cfg.gc_scenario_a_p0_pct:
                        sev = max(sev, SEVERITY_P0)
                        reasons.append(f"抗跌-{down_abs:.1f}%<{cfg.gc_scenario_a_p0_pct:.0f}%")
                    elif down_abs < cfg.gc_scenario_a_p1_pct:
                        sev = max(sev, SEVERITY_P1)
                        reasons.append(f"抗跌-{down_abs:.1f}%<{cfg.gc_scenario_a_p1_pct:.0f}%")
                if stress.scenario_b_account_spread_pct is not None:
                    sp = stress.scenario_b_account_spread_pct
                    if sp < cfg.gc_spread_p0_pct:
                        sev = max(sev, SEVERITY_P0)
                        reasons.append(f"整户抗扩{sp:.1f}%<{cfg.gc_spread_p0_pct:.0f}%")
                    elif sp < cfg.gc_spread_p1_pct:
                        sev = max(sev, SEVERITY_P1)
                        reasons.append(f"整户抗扩{sp:.1f}%<{cfg.gc_spread_p1_pct:.0f}%")

        return sev, reasons

    def _evaluate_position_severity(self, pos: VenuePositionRisk) -> int:
        dist = pos.liq_dist_pct
        if dist is None or not isfinite(dist):
            return SEVERITY_SAFE
        cfg = self._config
        if dist <= cfg.liq_dist_critical_pct:
            return SEVERITY_CRITICAL
        if dist <= cfg.liq_dist_p0_pct:
            return SEVERITY_P0
        if dist <= cfg.liq_dist_p1_pct:
            return SEVERITY_P1
        return SEVERITY_SAFE

    def _step_alert_state(
        self,
        key: str,
        observed_level: int,
        *,
        now_mono: float,
        label: str,
        symbol: str | None,
        exchange: str,
        build_alert_content: Callable[[int], tuple[str, list[tuple[str, str]]]],
        build_recovery_content: Callable[[], tuple[str, list[tuple[str, str]]]],
    ) -> _PendingAlertMessage | None:
        """统一分层状态机步进：极危单拍直通突破冷却、P0/P1 2 拍确认、3 拍恢复迟滞与 P0 消警。"""
        st = self._get_or_create_alert_state(key, now_mono)
        st.label = label
        if symbol:
            st.symbol = symbol
        st.exchange = exchange

        if observed_level > SEVERITY_SAFE:
            st.safe_streak = 0
            # 计算当前档位连续确认拍数（向上跨档继承累计危险拍或重计）
            if observed_level == SEVERITY_CRITICAL:
                st.pending_level = SEVERITY_CRITICAL
                st.pending_streak = 1
            elif st.pending_level >= observed_level:
                st.pending_streak += 1
                st.pending_level = observed_level
            else:
                # 若此前已连续处在 P1，本拍升级 P0：需要连续 2 拍达到 P0 才确认 P0
                st.pending_level = observed_level
                st.pending_streak = 1

            required_ticks = 1 if observed_level == SEVERITY_CRITICAL else 2
            if st.pending_streak < required_ticks:
                return None

            cooldown = P0_COOLDOWN_SECONDS if observed_level >= SEVERITY_P0 else P1_COOLDOWN_SECONDS
            elapsed = now_mono - st.last_sent_mono if st.last_sent_mono > 0.0 else float("inf")
            # 跨入极危档或从更低档升级，立即突破冷却直发！
            upgrading = observed_level > st.last_sent_level
            if not upgrading and elapsed < cooldown:
                return None

            title, kv_rows = build_alert_content(observed_level)
            is_urgent = observed_level >= SEVERITY_P0

            def _commit_alert(
                _st: LiqAlertKeyState = st,
                _lvl: int = observed_level,
                _t: float = now_mono,
            ) -> None:
                _st.active_level = max(_st.active_level, _lvl)
                _st.last_sent_level = _lvl
                _st.last_sent_mono = _t
                _st.safe_streak = 0

            return _PendingAlertMessage(
                key=key,
                target_level=observed_level,
                is_recovery=False,
                is_stale_notice=False,
                kind="card_control" if is_urgent else "price_watch",
                level="urgent" if is_urgent else "normal",
                symbol=symbol,
                title=title,
                kv_rows=kv_rows,
                commit=_commit_alert,
            )

        # observed_level == SEVERITY_SAFE
        st.pending_level = 0
        st.pending_streak = 0
        if st.active_level > SEVERITY_SAFE:
            st.safe_streak += 1
            if st.safe_streak >= 3:
                if st.active_level >= SEVERITY_P0:
                    title, kv_rows = build_recovery_content()

                    def _commit_recovery(_st: LiqAlertKeyState = st) -> None:
                        _st.active_level = 0
                        _st.last_sent_level = 0
                        _st.safe_streak = 0
                        _st.pending_level = 0
                        _st.pending_streak = 0

                    return _PendingAlertMessage(
                        key=key,
                        target_level=0,
                        is_recovery=True,
                        is_stale_notice=False,
                        kind="price_watch",
                        level="normal",
                        symbol=symbol or st.symbol or None,
                        title=title,
                        kv_rows=kv_rows,
                        commit=_commit_recovery,
                    )
                # P1 恢复满 3 拍静默清除，减少噪声
                st.active_level = 0
                st.last_sent_level = 0
                st.safe_streak = 0
        return None

    def _maybe_build_stale_notice(
        self,
        acct_key: tuple[str, str],
        snap: AccountMarginSnapshot,
        sched: AccountPollScheduleState,
        now_mono: float,
    ) -> _PendingAlertMessage | None:
        age = (now_mono - sched.last_success_mono) if sched.last_success_mono > 0.0 else None
        is_stale = sched.consecutive_failures >= STALE_FAILURE_TICKS or (
            age is not None and age > STALE_AGE_SECONDS
        )
        stale_key = f"stale:{acct_key[0]}:{acct_key[1]}"
        if not is_stale:
            existing = self._alert_states.get(stale_key)
            if existing is not None:
                existing.active_level = 0
                existing.last_sent_level = 0
            return None

        st = self._get_or_create_alert_state(stale_key, now_mono)
        elapsed = now_mono - st.last_sent_mono if st.last_sent_mono > 0.0 else float("inf")
        if elapsed < STALE_COOLDOWN_SECONDS:
            return None

        ex_name = _ex_short(snap.exchange)
        dex_tag = f"({snap.dex})" if snap.dex and snap.dex != "main" else ""
        title = f"⚠️【P1 监控中断】{ex_name}{dex_tag} {snap.account_label} 强平数据陈旧"
        age_text = f"{int(age)}s" if age is not None else "尚无成功快照"
        kv_rows = [
            ("账户", f"{ex_name} · {snap.account_label}"),
            ("异常状态", snap.status or "error"),
            ("连续失败", f"{sched.consecutive_failures} 拍 / 账龄 {age_text}"),
            ("说明", snap.error_message or "查询失败，请核对只读 Key 或网络"),
        ]

        def _commit_stale(_st: LiqAlertKeyState = st, _t: float = now_mono) -> None:
            _st.active_level = SEVERITY_P1
            _st.last_sent_level = SEVERITY_P1
            _st.last_sent_mono = _t

        return _PendingAlertMessage(
            key=stale_key,
            target_level=SEVERITY_P1,
            is_recovery=False,
            is_stale_notice=True,
            kind="price_watch",
            level="normal",
            symbol=None,
            title=title,
            kv_rows=kv_rows,
            commit=_commit_stale,
        )

    def _evaluate_all_alerts(
        self,
        evaluated_keys: set[tuple[str, str]],
        now_mono: float,
    ) -> list[_PendingAlertMessage]:
        pending: list[_PendingAlertMessage] = []
        self._prune_alert_states(now_mono)

        for acct_key in evaluated_keys:
            snap = self._account_snapshots.get(acct_key)
            sched = self._poll_states.get(acct_key)
            if snap is None or sched is None:
                continue

            stale_msg = self._maybe_build_stale_notice(acct_key, snap, sched, now_mono)
            if stale_msg is not None:
                pending.append(stale_msg)

            age = (now_mono - sched.last_success_mono) if sched.last_success_mono > 0.0 else float("inf")
            acct_is_fresh_ok = snap.status == "ok" and age <= STALE_AGE_SECONDS
            if not acct_is_fresh_ok:
                # 数据非 ok 或已陈旧：严禁计入安全拍、严禁误消警！
                continue

            positions = self._position_risks.get(acct_key, [])
            stress = self._stress_results.get(acct_key)
            acct_alert_key = f"acct:{acct_key[0]}:{acct_key[1]}"
            acct_sev, acct_reasons = self._evaluate_account_severity(snap, stress)
            ex_name = _ex_short(snap.exchange)
            dex_tag = f"({snap.dex})" if snap.dex and snap.dex != "main" else ""

            def _build_acct_alert(
                lvl: int,
                _snap: AccountMarginSnapshot = snap,
                _stress: CrossStressResult | None = stress,
                _reasons: list[str] = acct_reasons,
                _ex: str = ex_name,
                _dex: str = dex_tag,
                _pos_cnt: int = len(positions),
            ) -> tuple[str, list[tuple[str, str]]]:
                prefix = "🚨【极危直通】" if lvl >= SEVERITY_CRITICAL else ("🔴【P0 爆仓危急】" if lvl == SEVERITY_P0 else "⚠️【P1 爆仓预警】")
                mmr_s = f"{_snap.mmr_usage_pct:.1f}%" if _snap.mmr_usage_pct is not None else "--"
                t = f"{prefix}{_ex}{_dex} {_snap.account_label} MMR {mmr_s}"
                rows: list[tuple[str, str]] = [
                    ("整户MMR", f"{mmr_s}（权益 {_snap.equity_usd or 0:.0f}U / 持仓 {_pos_cnt}）"),
                ]
                if _stress is not None and _stress.exposure_direction != "empty":
                    a_text = (
                        f"抗跌 {_stress.scenario_a_down_pct:.1f}%"
                        if _stress.scenario_a_down_pct is not None
                        else _stress.scenario_a_up_label
                    )
                    b_text = (
                        f"{_stress.scenario_b_account_spread_pct:.1f}%"
                        if _stress.scenario_b_account_spread_pct is not None
                        else "--"
                    )
                    rows.append(("GC双情景", f"同向 {a_text} / 抗扩 {b_text}"))
                if _reasons:
                    rows.append(("触发依据", "；".join(_reasons)))
                rows.append(("处置建议", "立即核对仓位并补保证金或降杠杆"))
                return t, rows

            def _build_acct_recovery(
                _snap: AccountMarginSnapshot = snap,
                _ex: str = ex_name,
                _dex: str = dex_tag,
            ) -> tuple[str, list[tuple[str, str]]]:
                mmr_s = f"{_snap.mmr_usage_pct:.1f}%" if _snap.mmr_usage_pct is not None else "--"
                return (
                    f"✅【强平消警】{_ex}{_dex} {_snap.account_label} 风险回落安全区",
                    [
                        ("整户MMR", f"{mmr_s}（连续 3 拍安全）"),
                        ("账户权益", f"{_snap.equity_usd or 0:.0f} U"),
                    ],
                )

            if snap.mmr_usage_pct is not None and isfinite(snap.mmr_usage_pct):
                acct_msg = self._step_alert_state(
                    acct_alert_key,
                    acct_sev,
                    now_mono=now_mono,
                    label=f"{ex_name}{dex_tag} {snap.account_label}",
                    symbol=None,
                    exchange=snap.exchange,
                    build_alert_content=_build_acct_alert,
                    build_recovery_content=_build_acct_recovery,
                )
                if acct_msg is not None:
                    pending.append(acct_msg)

            # 实盘单仓级监控（含手工单，不依赖 Astro 卡片）
            active_pos_keys: set[str] = set()
            for pos in positions:
                pos_key = f"pos:{acct_key[0]}:{acct_key[1]}:{pos.raw_symbol}:{pos.side}"
                active_pos_keys.add(pos_key)
                pos_sev = self._evaluate_position_severity(pos)
                if pos.liq_dist_pct is None and pos_key not in self._alert_states:
                    continue
                side_cn = "多" if pos.side == "long" else "空"
                sym_tag = f"{pos.canonical_base}USDT" if pos.canonical_base else pos.raw_symbol

                def _build_pos_alert(
                    lvl: int,
                    _pos: VenuePositionRisk = pos,
                    _snap: AccountMarginSnapshot = snap,
                    _ex: str = ex_name,
                    _dex: str = dex_tag,
                    _side_cn: str = side_cn,
                ) -> tuple[str, list[tuple[str, str]]]:
                    prefix = "🚨【极危直通】" if lvl >= SEVERITY_CRITICAL else ("🔴【P0 单仓强平】" if lvl == SEVERITY_P0 else "⚠️【P1 单仓预警】")
                    dist_s = f"{_pos.liq_dist_pct:.1f}%" if _pos.liq_dist_pct is not None else "--"
                    t = f"{prefix}{_ex}{_dex} {_pos.raw_symbol}({_side_cn}) 距强平 {dist_s}"
                    mode_cn = "逐仓" if _pos.margin_mode == "isolated" else "全仓"
                    mmr_line = f"{_pos.position_mmr_pct:.1f}%" if _pos.position_mmr_pct is not None else "--"
                    rows = [
                        ("账户模式", f"{_snap.account_label} · {mode_cn}（名义 {_pos.notional_usd or 0:.0f}U）"),
                        ("标记/强平", f"{_fmt_price(_pos.mark_price)} / {_fmt_price(_pos.liq_price)}"),
                        ("距强平/MMR", f"{dist_s} / 单仓MMR {mmr_line}"),
                        ("处置建议", "立即补保证金或减仓防插针强平"),
                    ]
                    return t, rows

                def _build_pos_recovery(
                    _pos: VenuePositionRisk = pos,
                    _ex: str = ex_name,
                    _dex: str = dex_tag,
                    _side_cn: str = side_cn,
                ) -> tuple[str, list[tuple[str, str]]]:
                    dist_s = f"{_pos.liq_dist_pct:.1f}%" if _pos.liq_dist_pct is not None else "--"
                    return (
                        f"✅【强平消警】{_ex}{_dex} {_pos.raw_symbol}({_side_cn}) 恢复安全距离",
                        [
                            ("当前距强平", f"{dist_s}（连续 3 拍安全）"),
                            ("标记/强平", f"{_fmt_price(_pos.mark_price)} / {_fmt_price(_pos.liq_price)}"),
                        ],
                    )

                pos_msg = self._step_alert_state(
                    pos_key,
                    pos_sev,
                    now_mono=now_mono,
                    label=f"{ex_name}{dex_tag} {pos.raw_symbol}({side_cn})",
                    symbol=sym_tag,
                    exchange=snap.exchange,
                    build_alert_content=_build_pos_alert,
                    build_recovery_content=_build_pos_recovery,
                )
                if pos_msg is not None:
                    pending.append(pos_msg)

            # P0-5 平仓消失消警闭环：仅当账户本拍 ok 且非陈旧时，消失仓位计入安全拍，满 3 拍消警并清状态
            pos_prefix = f"pos:{acct_key[0]}:{acct_key[1]}:"
            disappeared_keys = [
                k
                for k, v in list(self._alert_states.items())
                if k.startswith(pos_prefix) and k not in active_pos_keys and v.active_level > SEVERITY_SAFE
            ]
            for dkey in disappeared_keys:
                dst = self._alert_states[dkey]

                def _build_closed_recovery(
                    _label: str = dst.label or dkey,
                    _acct: str = snap.account_label,
                ) -> tuple[str, list[tuple[str, str]]]:
                    return (
                        f"✅【强平消警】{_label} 已平仓归零",
                        [
                            ("账户", _acct),
                            ("状态", "持仓已连续 3 拍归零，强平风险解除"),
                        ],
                    )

                rec_msg = self._step_alert_state(
                    dkey,
                    SEVERITY_SAFE,
                    now_mono=now_mono,
                    label=dst.label,
                    symbol=dst.symbol or None,
                    exchange=snap.exchange,
                    build_alert_content=lambda _lvl: ("", []),
                    build_recovery_content=_build_closed_recovery,
                )
                if rec_msg is not None:
                    pending.append(rec_msg)

        # D2 可选开关：仅当用户显式开启 theoretical_push_enabled 且 Astro 列表权威可用时，评估理论逐仓强平与消警
        if self._config.theoretical_push_enabled and self._astro_pairs_authoritative:
            pending.extend(self._evaluate_theoretical_card_alerts(now_mono))

        return pending

    def _lookup_leg_mark_price(self, exchange: str, symbol: str, dex: str | None) -> float | None:
        store = self.snapshot_store
        if store is None or not symbol:
            return None
        sym_up = symbol.strip().upper()
        ex_low = exchange.strip().lower()
        dex_low = (dex or "main").strip().lower() if ex_low == "hyperliquid" else ""
        index_getter = getattr(store, "get_instrument_symbol_index", None)
        rows = index_getter().get(sym_up, ()) if callable(index_getter) else ()
        for row in rows:
            if getattr(row, "exchange", "") != ex_low or getattr(row, "market_type", None) != MarketType.FUTURE:
                continue
            if ex_low == "hyperliquid":
                row_dex = (getattr(row, "dex", None) or "main").strip().lower() or "main"
                if row_dex != dex_low:
                    continue
            px = getattr(row, "mark_price", None) or getattr(row, "bid", None)
            if isinstance(px, (int, float)) and isfinite(px) and px > 0.0:
                return float(px)
        return None

    def _evaluate_theoretical_card_alerts(self, now_mono: float) -> list[_PendingAlertMessage]:
        """仅在 theoretical_push_enabled=True 时生效：对未命中实盘的持仓永续腿走理论估推送。"""
        out: list[_PendingAlertMessage] = []
        active_theo_keys: set[str] = set()
        for pair in self._latest_astro_pairs:
            qty_a = abs(number(pair.get("aExPosition")) or 0.0)
            qty_b = abs(number(pair.get("bExPosition")) or 0.0)
            if not (qty_a > 0.0 or qty_b > 0.0):
                continue
            legs = legs_for(pair)
            if len(legs) < 2:
                continue
            card_id = text_field(pair, "id") or text_field(pair, "name")
            card_name = text_field(pair, "name") or card_id
            lev = positive(pair.get("leverage"))
            buy_raw = text_field(pair, "buyEx").strip().lower()
            sell_raw = text_field(pair, "sellEx").strip().lower()
            avg_a = positive(pair.get("avgOpenAExPrice"))
            avg_b = positive(pair.get("avgOpenBExPrice"))
            for idx, (leg, qty, avg_px, raw_ex, side) in enumerate((
                (legs[0], qty_a, avg_a, buy_raw, "long"),
                (legs[1], qty_b, avg_b, sell_raw, "short"),
            )):
                if qty <= 0.0 or leg.market_type != MarketType.FUTURE:
                    continue
                tkey = f"theo:{card_id}:{idx}"
                ex_key = "gate_crossex" if raw_ex.startswith("gc-") else leg.exchange
                dex_val = (
                    (leg.dex or self._infer_hl_dex_from_store(leg.symbol))
                    if leg.exchange == "hyperliquid"
                    else None
                )
                from app.services.liq_stress_model import extract_canonical_base_and_multiplier

                base, mult = extract_canonical_base_and_multiplier(leg.symbol)
                if self.match_leg_position(
                    exchange=ex_key,
                    sub_exchange=leg.exchange,
                    canonical_base=base,
                    multiplier=mult,
                    side=side,
                    dex=dex_val,
                ) is not None:
                    # 已切入实盘接管：静默移交清除理论态，严禁误发“已平仓归零”假消警
                    self._alert_states.pop(tkey, None)
                    active_theo_keys.add(tkey)
                    continue
                if lev is None or lev < 1.0 or avg_px is None:
                    active_theo_keys.add(tkey)
                    continue
                mark_px = self._lookup_leg_mark_price(leg.exchange, leg.symbol, dex_val)
                if mark_px is None or mark_px <= 0.0:
                    # 临时缺行情：保留理论态，不计安全拍亦不误消警
                    active_theo_keys.add(tkey)
                    continue
                mmr = 0.01
                if side == "long":
                    liq_px = max(0.0, avg_px * (1.0 - 1.0 / lev + mmr))
                    dist = round((mark_px - liq_px) / mark_px * 100.0, 2)
                else:
                    liq_px = avg_px * (1.0 + 1.0 / lev - mmr)
                    dist = round((liq_px - mark_px) / mark_px * 100.0, 2)
                cfg = self._config
                sev = SEVERITY_SAFE
                if dist <= cfg.liq_dist_critical_pct:
                    sev = SEVERITY_CRITICAL
                elif dist <= cfg.liq_dist_p0_pct:
                    sev = SEVERITY_P0
                elif dist <= cfg.liq_dist_p1_pct:
                    sev = SEVERITY_P1
                active_theo_keys.add(tkey)
                side_cn = "多" if side == "long" else "空"
                msg = self._step_alert_state(
                    tkey,
                    sev,
                    now_mono=now_mono,
                    label=f"{card_name}({_ex_short(leg.exchange)}{side_cn})",
                    symbol=leg.symbol,
                    exchange=leg.exchange,
                    build_alert_content=lambda lvl, _cn=card_name, _ex=_ex_short(leg.exchange), _sc=side_cn, _d=dist, _mp=mark_px, _lp=liq_px: (
                        f"{'🚨【极危理论估】' if lvl >= SEVERITY_CRITICAL else ('🔴【P0 理论强平】' if lvl == SEVERITY_P0 else '⚠️【P1 理论强平】')}{_cn} {_ex}({_sc}) 距强平 {_d:.1f}%",
                        [
                            ("数据口径", "理论逐仓估算（未配只读 Key）"),
                            ("标记/估强平", f"{_fmt_price(_mp)} / {_fmt_price(_lp)}"),
                            ("建议", "配置只读 API Key 获取实盘强平与整户 MMR"),
                        ],
                    ),
                    build_recovery_content=lambda _cn=card_name, _ex=_ex_short(leg.exchange), _sc=side_cn, _d=dist: (
                        f"✅【理论强平消警】{_cn} {_ex}({_sc}) 恢复安全距离",
                        [("当前距强平", f"{_d:.1f}%（连续 3 拍安全）")],
                    ),
                )
                if msg is not None:
                    out.append(msg)

        for k, st in list(self._alert_states.items()):
            if k.startswith("theo:") and k not in active_theo_keys and st.active_level > SEVERITY_SAFE:
                rec = self._step_alert_state(
                    k,
                    SEVERITY_SAFE,
                    now_mono=now_mono,
                    label=st.label,
                    symbol=st.symbol or None,
                    exchange=st.exchange,
                    build_alert_content=lambda _lvl: ("", []),
                    build_recovery_content=lambda _lbl=st.label or k: (
                        f"✅【理论强平消警】{_lbl} 已平仓归零",
                        [("状态", "卡片持仓连续 3 拍归零")],
                    ),
                )
                if rec is not None:
                    out.append(rec)
        return out

    async def _deliver_pending_alerts(self, messages: list[_PendingAlertMessage]) -> None:
        if not messages:
            return
        if not self._config.enabled or self.is_muted():
            # 静音或禁用期间静默提交恢复态，防止静音结束后诈尸假消警或永久卡死 active_level
            for msg in messages:
                if msg.is_recovery:
                    msg.commit()
            return
        notifier = self.feishu_notifier
        if notifier is None or not getattr(notifier, "can_send_text", False):
            return
        for msg in messages:
            text = _format_pingdeck_alert(msg.title, msg.kv_rows)
            try:
                delivered = await notifier.send_text_confirmed(
                    text,
                    kind=msg.kind,
                    symbol=msg.symbol,
                    level=msg.level,
                    record_timeout=3.0,
                )
            except Exception:  # noqa: BLE001
                logger.warning("position_liq_monitor delivery failed for key=%s", msg.key, exc_info=False)
                continue
            if delivered:
                msg.commit()

    def _resolve_spot_market_and_raw(
        self,
        exchange: str,
        canonical_base: str,
        symbol_hint: str | None = None,
    ) -> tuple[Any | None, str]:
        """精确解析现货 MarketSnapshot 与交易所原始 raw_symbol（OKX 兜底 BASE-USDT，杜绝 51001）。"""
        ex_low = exchange.strip().lower()
        base = canonical_base.strip().upper()
        sym_candidates: list[str] = []
        if symbol_hint:
            sh = symbol_hint.strip().upper()
            if sh:
                sym_candidates.append(sh)
                if not sh.endswith("USDT"):
                    sym_candidates.append(f"{sh}USDT")
        if base:
            sym_u = f"{base}USDT"
            if sym_u not in sym_candidates:
                sym_candidates.append(sym_u)

        store = self.snapshot_store
        if store is not None:
            index_getter = getattr(store, "get_instrument_symbol_index", None)
            if callable(index_getter):
                by_sym = index_getter()
                for cand in sym_candidates:
                    for row in by_sym.get(cand, ()):
                        if (
                            getattr(row, "exchange", "").lower() == ex_low
                            and getattr(row, "market_type", None) == MarketType.SPOT
                        ):
                            raw_s = str(getattr(row, "raw_symbol", "") or "").strip().upper()
                            if ex_low == "okx" and raw_s:
                                raw_s = _normalize_okx_spot_inst_id(raw_s)
                            if raw_s:
                                return row, raw_s
            get_mkts = getattr(store, "get_markets", None)
            if callable(get_mkts):
                sym_set = set(sym_candidates)
                for row in get_mkts():
                    if (
                        getattr(row, "exchange", "").lower() == ex_low
                        and getattr(row, "market_type", None) == MarketType.SPOT
                        and getattr(row, "symbol", "").upper() in sym_set
                    ):
                        raw_s = str(getattr(row, "raw_symbol", "") or "").strip().upper()
                        if ex_low == "okx" and raw_s:
                            raw_s = _normalize_okx_spot_inst_id(raw_s)
                        if raw_s:
                            return row, raw_s

        fallback_raw = f"{base}-USDT" if ex_low == "okx" else f"{base}USDT"
        return None, fallback_raw

    def _short_bases_and_astro_spot_cards(self) -> tuple[dict[str, set[str]], dict[str, list[str]]]:
        """汇总所有已连账户（含 GC 子持仓）永续空单币种，及全部 Astro SF/FS/SS 卡片币种。"""
        short_bases: dict[str, set[str]] = {}
        for acct_key, positions in self._position_risks.items():
            snap = self._account_snapshots.get(acct_key)
            if snap is None or snap.status != "ok":
                continue
            for pos in positions:
                if pos.side != "short" or not pos.canonical_base:
                    continue
                if pos.exchange == "okx" and pos.inst_type not in ("SWAP", "FUTURES"):
                    continue
                venue_tag = (
                    f"GC({_ex_short(pos.sub_exchange)})"
                    if pos.exchange == "gate_crossex"
                    else _ex_short(pos.sub_exchange)
                )
                short_bases.setdefault(pos.canonical_base.upper(), set()).add(venue_tag)

        astro_spot_cards: dict[str, list[str]] = {}
        for pair in self._latest_astro_pairs:
            ptype = text_field(pair, "type").strip().upper()
            if ptype not in {"SF", "FS", "SS"}:
                continue
            card_name = text_field(pair, "name") or text_field(pair, "id") or ptype
            legs = legs_for(pair)
            bases: set[str] = set()
            for leg in legs:
                b, _ = extract_canonical_base_and_multiplier(leg.symbol)
                if b:
                    bases.add(b.upper())
            if not bases:
                b, _ = extract_canonical_base_and_multiplier(card_name.split("-", 1)[0])
                if b:
                    bases.add(b.upper())
            for b in bases:
                cards = astro_spot_cards.setdefault(b, [])
                if card_name not in cards:
                    cards.append(card_name)
        return short_bases, astro_spot_cards

    def _has_paired_spot_holding(
        self,
        snap: AccountMarginSnapshot,
        short_bases: dict[str, set[str]],
        astro_spot_cards: dict[str, list[str]],
    ) -> bool:
        if snap.status != "ok" or snap.exchange not in SPOT_EXIT_SUPPORTED_EXCHANGES or not snap.spot_holdings:
            return False
        for h in snap.spot_holdings:
            base = h.coin.strip().upper()
            if base and (base in short_bases or base in astro_spot_cards):
                return True
        return False

    def _collect_spot_exit_targets(self, now_mono: float) -> list[dict[str, Any]]:
        """发现全部需要监控的在持现货退路目标：来源① Astro 持仓卡现货腿（免密）+ 来源② 配对空单的 Bybit UTA / OKX 余额。"""
        short_bases, astro_spot_cards = self._short_bases_and_astro_spot_cards()
        targets: dict[str, dict[str, Any]] = {}

        # 来源 ①：Astro 活跃持仓卡（零 API Key 亦可工作）
        for pair in self._latest_astro_pairs:
            qty_a = abs(number(pair.get("aExPosition")) or 0.0)
            qty_b = abs(number(pair.get("bExPosition")) or 0.0)
            if not (qty_a > 0.0 or qty_b > 0.0):
                continue
            legs = legs_for(pair)
            if not legs:
                continue
            card_name = text_field(pair, "name") or text_field(pair, "id") or "Astro卡"
            ptype = text_field(pair, "type").strip().upper()
            buy_raw = text_field(pair, "buyEx").strip().lower()
            sell_raw = text_field(pair, "sellEx").strip().lower()
            avg_a = positive(pair.get("avgOpenAExPrice"))
            avg_b = positive(pair.get("avgOpenBExPrice"))
            for idx, leg in enumerate(legs):
                leg_qty = qty_a if idx == 0 else qty_b
                if leg_qty <= 0.0 or leg.market_type != MarketType.SPOT:
                    continue
                raw_ex = buy_raw if idx == 0 else sell_raw
                ex_norm = _normalize_leverage_exchange(raw_ex or leg.exchange)
                if ex_norm not in SPOT_EXIT_SUPPORTED_EXCHANGES:
                    continue
                close_side = "sell" if idx == 0 else "buy"
                base, _ = extract_canonical_base_and_multiplier(leg.symbol)
                if not base:
                    base, _ = extract_canonical_base_and_multiplier(card_name.split("-", 1)[0])
                if not base:
                    continue
                mkt, raw_sym = self._resolve_spot_market_and_raw(ex_norm, base, leg.symbol)
                avg_px = avg_a if idx == 0 else avg_b
                ref_est = avg_px or (
                    (getattr(mkt, "bid", None) if close_side == "sell" else getattr(mkt, "ask", None))
                    if mkt is not None
                    else None
                )
                hold_usd = round(leg_qty * float(ref_est), 2) if (ref_est is not None and ref_est > 0) else None
                key = f"{ex_norm}:{raw_sym}:{close_side}"
                card_tag = f"Astro卡 {card_name}-{ptype}" if ptype and not card_name.upper().endswith(ptype) else f"Astro卡 {card_name}"
                entry = targets.get(key)
                if entry is None:
                    targets[key] = {
                        "key": key,
                        "exchange": ex_norm,
                        "raw_symbol": raw_sym,
                        "canonical_base": base,
                        "close_side": close_side,
                        "source_kind": "astro_card",
                        "holding_usd": hold_usd,
                        "market": mkt,
                        "tags": [card_tag],
                    }
                else:
                    if hold_usd is not None:
                        entry["holding_usd"] = max(entry["holding_usd"] or 0.0, hold_usd)
                    if card_tag not in entry["tags"]:
                        entry["tags"].append(card_tag)

        # 来源 ②：Bybit UTA / OKX 实盘只读余额（严格配对过滤：须有同币永续空单或同币 Astro SF/FS/SS 卡）
        for acct_key, snap in self._account_snapshots.items():
            if snap.status != "ok" or snap.exchange not in SPOT_EXIT_SUPPORTED_EXCHANGES or not snap.spot_holdings:
                continue
            if self._is_snapshot_stale(acct_key, now_mono):
                continue
            for h in snap.spot_holdings:
                base = h.coin.strip().upper()
                if not base:
                    continue
                paired_venues = short_bases.get(base, set())
                paired_cards = astro_spot_cards.get(base, [])
                if not paired_venues and not paired_cards:
                    continue
                mkt, raw_sym = self._resolve_spot_market_and_raw(snap.exchange, base)
                key = f"{snap.exchange}:{raw_sym}:sell"
                venue_desc = "/".join(sorted(paired_venues)) + "空单" if paired_venues else ""
                bal_tag = venue_desc or f"{_ex_short(snap.exchange)}现货余额"
                entry = targets.get(key)
                if entry is None:
                    tags: list[str] = []
                    if paired_cards:
                        tags.append(f"Astro卡 {paired_cards[0]}")
                    if bal_tag and bal_tag not in tags:
                        tags.append(bal_tag)
                    targets[key] = {
                        "key": key,
                        "exchange": snap.exchange,
                        "raw_symbol": raw_sym,
                        "canonical_base": base,
                        "close_side": "sell",
                        "source_kind": "account_balance",
                        "holding_usd": h.usd_value,
                        "market": mkt,
                        "tags": tags,
                    }
                else:
                    entry["source_kind"] = "both"
                    entry["holding_usd"] = max(entry["holding_usd"] or 0.0, h.usd_value)
                    if bal_tag and bal_tag not in entry["tags"]:
                        entry["tags"].append(bal_tag)

        # 补充关联永续空单标签（供 Astro 来源也展示对手空单所）
        for entry in targets.values():
            base = entry["canonical_base"]
            pv = short_bases.get(base)
            if pv:
                short_tag = f"{'/'.join(sorted(pv))}空单"
                if short_tag not in entry["tags"]:
                    entry["tags"].append(short_tag)
            entry["related_label"] = " / ".join(entry["tags"][:2]) or f"{_ex_short(entry['exchange'])}现货"

        return list(targets.values())[:SPOT_EXIT_RISKS_MAX_ENTRIES]

    def _step_spot_exit_alert_state(
        self,
        key: str,
        observed_level: int,
        *,
        is_fully_safe: bool,
        now_mono: float,
        label: str,
        symbol: str,
        exchange: str,
        build_alert_content: Callable[[int], tuple[str, list[tuple[str, str]]]],
        build_recovery_content: Callable[[], tuple[str, list[tuple[str, str]]]],
    ) -> _PendingAlertMessage | None:
        """现货退路单调迟滞状态机（P0-3：1.5%/2.5% 无重叠迟滞带；恢复绝不清冷却；仅 P0/CRITICAL 升级可破冷却）。"""
        st = self._get_or_create_alert_state(key, now_mono)
        st.label = label
        st.symbol = symbol
        st.exchange = exchange

        if observed_level > SEVERITY_SAFE:
            st.safe_streak = 0
            if observed_level == SEVERITY_CRITICAL:
                st.pending_level = SEVERITY_CRITICAL
                st.pending_streak = 1
            elif st.pending_level >= observed_level:
                st.pending_streak += 1
                st.pending_level = observed_level
            else:
                st.pending_level = observed_level
                st.pending_streak = 1

            required_ticks = 1 if observed_level == SEVERITY_CRITICAL else 2
            if st.pending_streak < required_ticks:
                return None

            cooldown = P0_COOLDOWN_SECONDS if observed_level >= SEVERITY_P0 else P1_COOLDOWN_SECONDS
            elapsed = now_mono - st.last_sent_mono if st.last_sent_mono > 0.0 else float("inf")
            # P0-3 冷却纪律：仅升级至 P0/CRITICAL 允许突破冷却；P1 复发严格遵守 1800s 冷却！
            can_bypass_cooldown = (observed_level >= SEVERITY_P0) and (observed_level > st.last_sent_level)
            if not can_bypass_cooldown and elapsed < cooldown:
                return None

            title, kv_rows = build_alert_content(observed_level)
            is_urgent = observed_level >= SEVERITY_P0

            def _commit_alert(
                _st: LiqAlertKeyState = st,
                _lvl: int = observed_level,
                _t: float = now_mono,
            ) -> None:
                _st.active_level = max(_st.active_level, _lvl)
                _st.last_sent_level = _lvl
                _st.last_sent_mono = _t
                _st.safe_streak = 0

            return _PendingAlertMessage(
                key=key,
                target_level=observed_level,
                is_recovery=False,
                is_stale_notice=False,
                kind="card_control" if is_urgent else "price_watch",
                level="urgent" if is_urgent else "normal",
                symbol=symbol,
                title=title,
                kv_rows=kv_rows,
                commit=_commit_alert,
            )

        # observed_level == SEVERITY_SAFE
        st.pending_level = 0
        st.pending_streak = 0
        if not is_fully_safe:
            # 处于 [1.5%, 2.5%) 迟滞缓冲带或探针缺失：既不发新警，也不推进安全恢复拍
            return None
        if st.active_level > SEVERITY_SAFE:
            st.safe_streak += 1
            if st.safe_streak >= 3:
                if st.active_level >= SEVERITY_P0:
                    title, kv_rows = build_recovery_content()

                    def _commit_recovery(_st: LiqAlertKeyState = st) -> None:
                        # 严禁清零 last_sent_mono，防止震荡期间 P1 绕过 1800s 冷却刷屏
                        _st.active_level = 0
                        _st.last_sent_level = 0
                        _st.safe_streak = 0
                        _st.pending_level = 0
                        _st.pending_streak = 0

                    return _PendingAlertMessage(
                        key=key,
                        target_level=0,
                        is_recovery=True,
                        is_stale_notice=False,
                        kind="price_watch",
                        level="normal",
                        symbol=symbol or st.symbol or None,
                        title=title,
                        kv_rows=kv_rows,
                        commit=_commit_recovery,
                    )
                # P1 恢复满 3 拍静默清除 active_level，保留 last_sent_mono
                st.active_level = 0
                st.last_sent_level = 0
                st.safe_streak = 0
        return None

    async def _evaluate_spot_exit_risks(
        self,
        now_mono: float,
        *,
        evaluate_alerts: bool = True,
    ) -> list[_PendingAlertMessage]:
        """独立持仓现货退路限价监测阶段（零 API Key 亦可对 Astro 卡工作，零独立盘口缓存容器）。"""
        if self.open_gate_index is None:
            self._spot_exit_risks.clear()
            return []

        targets = self._collect_spot_exit_targets(now_mono)
        now_dt = self._now_fn()
        now_ts = now_dt.timestamp()
        sem = asyncio.Semaphore(SPOT_EXIT_PROBE_CONCURRENCY)

        async def _eval_one(target: dict[str, Any]) -> tuple[SpotExitLimitRiskSnapshot, bool]:
            ex = str(target["exchange"])
            raw_sym = str(target["raw_symbol"])
            base = str(target["canonical_base"])
            close_side = str(target["close_side"])
            mkt = target["market"]
            holding_usd: float | None = target["holding_usd"]
            min_req_depth = (
                min(holding_usd * 0.25, 200.0)
                if (holding_usd is not None and holding_usd > 0.0)
                else 200.0
            )

            # P0-2：无 opp 的持仓监控统一还原至交易所原始报价空间评估（price_multiplier=1.0）
            raw_ref_px: float | None = None
            raw_top_size: float | None = None
            raw_index: float | None = None
            raw_mid: float | None = None
            if mkt is not None:
                mult = _safe_price_multiplier(getattr(mkt, "symbol_alias_price_multiplier", 1.0))
                orig_q = str(getattr(mkt, "original_quote_currency", None) or "").strip().upper()
                fx_raw = getattr(mkt, "quote_conversion_rate", 1.0)
                fx = float(fx_raw) if (orig_q and orig_q != "USDT" and fx_raw and isfinite(fx_raw) and fx_raw > 0) else 1.0
                scale = mult * fx
                b_raw = getattr(mkt, "bid", None)
                a_raw = getattr(mkt, "ask", None)
                raw_bid = (float(b_raw) / scale) if (b_raw is not None and isfinite(b_raw) and b_raw > 0) else None
                raw_ask = (float(a_raw) / scale) if (a_raw is not None and isfinite(a_raw) and a_raw > 0) else None
                raw_ref_px = raw_bid if close_side == "sell" else raw_ask
                sz_raw = getattr(mkt, "bid_size", None) if close_side == "sell" else getattr(mkt, "ask_size", None)
                if sz_raw is not None and isfinite(sz_raw) and sz_raw > 0:
                    raw_top_size = float(sz_raw) * mult
                idx_raw = getattr(mkt, "index_price", None)
                if idx_raw is not None and isfinite(idx_raw) and idx_raw > 0:
                    raw_index = float(idx_raw) / scale
                if raw_bid is not None and raw_ask is not None:
                    raw_mid = (raw_bid + raw_ask) * 0.5
                else:
                    raw_mid = raw_ref_px

            probe = None
            async with sem:
                try:
                    probe = await asyncio.wait_for(
                        self.open_gate_index.probe_leg_live(
                            ex,
                            MarketType.SPOT,
                            raw_sym,
                            timeout_seconds=SPOT_EXIT_PROBE_TIMEOUT_SECONDS,
                        ),
                        timeout=SPOT_EXIT_PROBE_TIMEOUT_SECONDS + 0.3,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    probe = None

            verdict = self.open_gate_index.evaluate_close_leg(
                exchange=ex,
                market_type=MarketType.SPOT,
                raw_symbol=raw_sym,
                close_side=close_side,
                reference_price=raw_ref_px,
                index_price=raw_index,
                spot_mid_price=raw_mid,
                live_probe=probe,
                price_multiplier=1.0,
                now=now_dt,
            )
            limit_px = verdict.limit_price
            headroom = verdict.headroom_pct

            # YAGNI-2：零独立盘口缓存，先数学恒等式与 bid_size O(1) 短路，仅压线薄买一时直调 5 档即用即弃
            compliant_depth: float | None = None
            if headroom is not None and limit_px is not None:
                if headroom < 0.0:
                    compliant_depth = 0.0
                else:
                    top_notional = (
                        raw_ref_px * raw_top_size
                        if (raw_ref_px is not None and raw_top_size is not None and raw_top_size > 0)
                        else None
                    )
                    if top_notional is not None and top_notional >= min_req_depth:
                        compliant_depth = round(top_notional, 2)
                    elif headroom < SPOT_EXIT_P1_HEADROOM_PCT and self._order_book_fetcher is not None:
                        book = None
                        try:
                            book = await asyncio.wait_for(
                                self._order_book_fetcher(ex, f"{base}USDT", MarketType.SPOT, raw_sym, 5),
                                timeout=SPOT_EXIT_PROBE_TIMEOUT_SECONDS,
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception:  # noqa: BLE001
                            book = None
                        if book is not None:
                            book_levels = book.bids if close_side == "sell" else book.asks
                            liq = evaluate_compliant_liquidity(
                                book_levels,
                                side="bid" if close_side == "sell" else "ask",
                                limit_price=limit_px,
                            )
                            if liq is not None:
                                compliant_depth = round(liq.compliant_depth_usdt, 2)
                        if compliant_depth is None and top_notional is not None:
                            compliant_depth = round(top_notional, 2)
                    elif top_notional is not None:
                        compliant_depth = round(top_notional, 2)

            # 严格单调不交叠分级（P0-3）；非权威估算（探针超时降级）严禁判定 is_fully_safe 推进消警，防假绿灯/假消警
            sev = SEVERITY_SAFE
            is_fully_safe = False
            reason = verdict.detail
            if headroom is not None:
                if headroom <= 0.0 or (compliant_depth is not None and compliant_depth <= 0.0):
                    sev = SEVERITY_CRITICAL
                    reason = (
                        f"{'买一跌破最低卖价' if close_side == 'sell' else '卖一突破最高买价'}"
                        f"（余量 {headroom:+.2f}%，合规可吃 ${compliant_depth or 0:.0f}）"
                    )
                elif headroom <= SPOT_EXIT_P0_HEADROOM_PCT or (
                    compliant_depth is not None and compliant_depth < min_req_depth
                ):
                    sev = SEVERITY_P0
                    reason = (
                        f"紧贴限价红线或合规深度不足"
                        f"（余量 {headroom:+.2f}%，合规可吃 ${compliant_depth if compliant_depth is not None else 0:.0f} < ${min_req_depth:.0f}）"
                    )
                elif headroom < SPOT_EXIT_P1_HEADROOM_PCT:
                    sev = SEVERITY_P1
                    reason = f"逼近现货限价墙（余量 {headroom:+.2f}% < {SPOT_EXIT_P1_HEADROOM_PCT:.1f}%）"
                elif verdict.state == "tight":
                    # 例如 Bybit bybit_spot_xy 探针降级且价格落入动态限价风险区：不得误报绿灯或推进消警
                    sev = SEVERITY_P1
                    reason = verdict.detail or f"现货限价动态风险区（估算余量 {headroom:+.2f}%，待实时探针确认）"
                elif verdict.authoritative and headroom >= SPOT_EXIT_RECOVERY_HEADROOM_PCT and (
                    compliant_depth is None or compliant_depth >= min_req_depth
                ):
                    is_fully_safe = True
                    reason = f"安全（余量 {headroom:+.2f}%）"
                else:
                    # [1.5%, 2.5%) 迟滞缓冲带或非权威估算降级态：不触发新告警，亦绝不清活跃告警
                    is_fully_safe = False
                    reason = (
                        f"探针降级估算观察中（估算余量 {headroom:+.2f}%，未推进消警）"
                        if not verdict.authoritative
                        else f"观察缓冲带（余量 {headroom:+.2f}%）"
                    )
            elif verdict.state == "blocked":
                sev = SEVERITY_CRITICAL
            elif verdict.state == "tight":
                sev = SEVERITY_P1
            if verdict.state == "blocked" and sev < SEVERITY_CRITICAL:
                sev = SEVERITY_CRITICAL
                is_fully_safe = False

            snap_obj = SpotExitLimitRiskSnapshot(
                key=str(target["key"]),
                exchange=ex,
                raw_symbol=raw_sym,
                canonical_base=base,
                close_side=close_side,
                source_kind=str(target["source_kind"]),
                related_label=str(target["related_label"]),
                holding_usd=holding_usd,
                reference_price=raw_ref_px,
                limit_price=limit_px,
                headroom_pct=round(headroom, 3) if headroom is not None else None,
                compliant_depth_usdt=compliant_depth,
                min_required_depth_usdt=round(min_req_depth, 2),
                severity_int=sev,
                reason=reason,
                updated_at=now_ts,
                updated_mono=now_mono,
            )
            return snap_obj, is_fully_safe

        eval_results = (
            await asyncio.gather(*(_eval_one(t) for t in targets))
            if targets
            else []
        )

        # 原子刷新有界容器 _spot_exit_risks（<= 64 条）
        next_map: OrderedDict[str, SpotExitLimitRiskSnapshot] = OrderedDict()
        safety_by_key: dict[str, bool] = {}
        for snap_obj, is_safe in eval_results[:SPOT_EXIT_RISKS_MAX_ENTRIES]:
            next_map[snap_obj.key] = snap_obj
            safety_by_key[snap_obj.key] = is_safe
        self._spot_exit_risks.clear()
        self._spot_exit_risks.update(next_map)

        if not evaluate_alerts:
            return []

        pending: list[_PendingAlertMessage] = []
        active_alert_keys: set[str] = set()
        for snap_obj in self._spot_exit_risks.values():
            akey = f"spot_exit:{snap_obj.key}"
            active_alert_keys.add(akey)
            ex_name = _ex_short(snap_obj.exchange)
            sym_tag = f"{snap_obj.canonical_base}USDT"
            is_sell = snap_obj.close_side == "sell"
            op_char = "<" if is_sell else ">"
            hr_s = f"{snap_obj.headroom_pct:+.1f}%" if snap_obj.headroom_pct is not None else "--"
            comp_s = f"${snap_obj.compliant_depth_usdt:.0f}" if snap_obj.compliant_depth_usdt is not None else "--"
            hold_s = f"~${snap_obj.holding_usd:.0f}" if snap_obj.holding_usd is not None else "--"

            def _build_spot_alert(
                lvl: int,
                _s: SpotExitLimitRiskSnapshot = snap_obj,
                _ex: str = ex_name,
                _sell: bool = is_sell,
                _op: str = op_char,
                _hr: str = hr_s,
                _comp: str = comp_s,
                _hold: str = hold_s,
            ) -> tuple[str, list[tuple[str, str]]]:
                if _sell:
                    state_txt = "买一跌破限价" if (_s.headroom_pct is not None and _s.headroom_pct <= 0.0) else "逼近最低卖价"
                    t = f"⚠️ [现货卖出受限] {_ex} {_s.raw_symbol} {state_txt}"
                    depth_key = "买量"
                    advice = "现货暂无法卖出，切勿先平合约空单"
                else:
                    state_txt = "卖一突破限价" if (_s.headroom_pct is not None and _s.headroom_pct <= 0.0) else "逼近最高买价"
                    t = f"⚠️ [现货买回受限] {_ex} {_s.raw_symbol} {state_txt}"
                    depth_key = "卖量"
                    advice = "现货暂无法买回，切勿先平合约多单"
                book_val = _trim_kv(f"{_fmt_price(_s.reference_price)} {_op} 限{_fmt_price(_s.limit_price)} ({_hr})", 32)
                rows = [
                    ("盘口", book_val),
                    (depth_key, f"合规可吃 {_comp} / 持仓 {_hold}"),
                    ("关联", _s.related_label),
                    ("建议", advice),
                ]
                return t, rows

            def _build_spot_recovery(
                _s: SpotExitLimitRiskSnapshot = snap_obj,
                _ex: str = ex_name,
                _sell: bool = is_sell,
                _hr: str = hr_s,
                _comp: str = comp_s,
            ) -> tuple[str, list[tuple[str, str]]]:
                action_zh = "卖出" if _sell else "买回"
                return (
                    f"✅ [现货{action_zh}恢复] {_ex} {_s.raw_symbol} 脱离限价区",
                    [
                        ("盘口", f"余量 {_hr}（连续 3 拍 >= 2.5%）"),
                        ("买量" if _sell else "卖量", f"合规可吃 {_comp}"),
                        ("关联", _s.related_label),
                    ],
                )

            msg = self._step_spot_exit_alert_state(
                akey,
                snap_obj.severity_int,
                is_fully_safe=safety_by_key.get(snap_obj.key, False),
                now_mono=now_mono,
                label=f"{ex_name} {snap_obj.raw_symbol}",
                symbol=sym_tag,
                exchange=snap_obj.exchange,
                build_alert_content=_build_spot_alert,
                build_recovery_content=_build_spot_recovery,
            )
            if msg is not None:
                pending.append(msg)

        # 平仓消失连续 3 拍自动消警
        for k, st in list(self._alert_states.items()):
            if k.startswith("spot_exit:") and k not in active_alert_keys and st.active_level > SEVERITY_SAFE:
                rec = self._step_spot_exit_alert_state(
                    k,
                    SEVERITY_SAFE,
                    is_fully_safe=True,
                    now_mono=now_mono,
                    label=st.label,
                    symbol=st.symbol or "",
                    exchange=st.exchange,
                    build_alert_content=lambda _lvl: ("", []),
                    build_recovery_content=lambda _lbl=st.label or k: (
                        f"✅ [现货退路消警] {_lbl} 持仓已平清",
                        [("状态", "在持现货连续 3 拍消失，限价卡死风险解除")],
                    ),
                )
                if rec is not None:
                    pending.append(rec)
        return pending

    def match_spot_exit_risk(
        self,
        *,
        exchange: str,
        raw_symbol: str | None = None,
        canonical_base: str = "",
        close_side: str = "sell",
    ) -> SpotExitLimitRiskSnapshot | None:
        """供 Astro 卡片投影 O(1) 查询在持现货平仓限价风险（仅返回 warn/danger/critical，健康返回 None）。"""
        ex_norm = _normalize_leverage_exchange(exchange)
        if ex_norm not in SPOT_EXIT_SUPPORTED_EXCHANGES or not self._spot_exit_risks:
            return None
        raw_u = (raw_symbol or "").strip().upper()
        if ex_norm == "okx" and raw_u:
            raw_u = _normalize_okx_spot_inst_id(raw_u)
        base_u = canonical_base.strip().upper()
        best: SpotExitLimitRiskSnapshot | None = None
        for snap in self._spot_exit_risks.values():
            if snap.severity_int <= SEVERITY_SAFE:
                continue
            if snap.exchange != ex_norm or snap.close_side != close_side:
                continue
            if raw_u and snap.raw_symbol.upper() == raw_u:
                return snap
            if base_u and snap.canonical_base.upper() == base_u:
                if best is None or snap.severity_int > best.severity_int:
                    best = snap
        return best

    def _rebuild_leg_index(self) -> None:
        """O(1) 卡片 6 元组匹配索引（原子替换，不持有任何外部原始 JSON）。"""
        index: dict[
            tuple[str, str, str, str, str],
            list[tuple[AccountMarginSnapshot, VenuePositionRisk, CrossStressResult | None]],
        ] = {}
        for acct_key, positions in self._position_risks.items():
            snap = self._account_snapshots.get(acct_key)
            if snap is None:
                continue
            stress = self._stress_results.get(acct_key)
            for pos in positions:
                # OKX 账户查询不限死 SWAP，但匹配 Astro 永续卡时仅匹配合约（过滤现货/期权）
                if pos.exchange == "okx" and pos.inst_type not in ("SWAP", "FUTURES"):
                    continue
                dex_norm = (pos.dex or "main").strip().lower() if pos.sub_exchange == "hyperliquid" else ""
                k = (
                    pos.exchange.lower(),
                    pos.sub_exchange.lower(),
                    pos.canonical_base.upper(),
                    pos.side.lower(),
                    dex_norm,
                )
                index.setdefault(k, []).append((snap, pos, stress))
        self._leg_index = index

    def _is_snapshot_stale(self, acct_key: tuple[str, str], now_mono: float | None = None) -> bool:
        now = self._clock() if now_mono is None else now_mono
        snap = self._account_snapshots.get(acct_key)
        sched = self._poll_states.get(acct_key)
        if snap is None:
            return True
        if snap.status != "ok":
            return True
        if sched is not None:
            if sched.consecutive_failures >= STALE_FAILURE_TICKS:
                return True
            if sched.last_success_mono > 0.0 and (now - sched.last_success_mono) > STALE_AGE_SECONDS:
                return True
        elif snap.fetched_mono > 0.0 and (now - snap.fetched_mono) > STALE_AGE_SECONDS:
            return True
        return False

    def match_leg_position(
        self,
        *,
        exchange: str,
        sub_exchange: str,
        canonical_base: str,
        multiplier: float,
        side: str,
        dex: str | None = None,
    ) -> MatchedLegLiveRisk | None:
        """O(1) 只读 6 元组匹配：(exchange, sub_exchange, canonical_base, multiplier_aligned, side, dex)。

        多账号同币同向均命中时，优先倍率完全一致，随后取最险仓位：
        - 有实盘 liq_dist_pct 者按距离最小优先；
        - 全仓共享无单价者按所属账户 mmr_usage_pct 最大优先。
        """
        ex = (exchange or "").strip().lower()
        sub = (sub_exchange or ex).strip().lower()
        base = (canonical_base or "").strip().upper()
        s = (side or "").strip().lower()
        dex_norm = (dex or "main").strip().lower() if sub == "hyperliquid" else ""
        if not ex or not base or s not in ("long", "short"):
            return None
        candidates = self._leg_index.get((ex, sub, base, s, dex_norm))
        if not candidates:
            return None

        # 倍率精确一致优先；若仅存在 1000PEPE vs PEPE 别名换算同底仓，也允许兜底命中
        exact_mult = [
            item
            for item in candidates
            if abs(item[1].multiplier - multiplier) <= 1e-6 * max(1.0, multiplier)
        ]
        pool = exact_mult or candidates
        now_m = self._clock()

        def _danger_rank(
            entry: tuple[AccountMarginSnapshot, VenuePositionRisk, CrossStressResult | None],
        ) -> tuple[int, float, float]:
            snap, pos, _ = entry
            acct_key = (snap.connection_id, snap.dex or "")
            stale = self._is_snapshot_stale(acct_key, now_m)
            # 非陈旧优先；同类下最险（距强平最小 / 账户 MMR 最大）排最前
            if pos.liq_dist_pct is not None and isfinite(pos.liq_dist_pct):
                return (1 if stale else 0, float(pos.liq_dist_pct), -(snap.mmr_usage_pct or 0.0))
            return (1 if stale else 0, 1e9, -(snap.mmr_usage_pct if snap.mmr_usage_pct is not None else -1.0))

        best_snap, best_pos, best_stress = min(pool, key=_danger_rank)
        acct_key = (best_snap.connection_id, best_snap.dex or "")
        return MatchedLegLiveRisk(
            position=best_pos,
            account=best_snap,
            stress=best_stress,
            stale=self._is_snapshot_stale(acct_key, now_m),
        )

    def get_gc_account_for_card(self) -> tuple[AccountMarginSnapshot, CrossStressResult | None, bool] | None:
        """若存在已启用的 Gate CrossEx 账户，返回最险 GC 账户快照、双情景结果及陈旧标记。"""
        now_m = self._clock()
        gc_entries = [
            (k, snap)
            for k, snap in self._account_snapshots.items()
            if snap.exchange == "gate_crossex"
        ]
        if not gc_entries:
            return None
        gc_entries.sort(
            key=lambda item: (
                0 if item[1].status == "ok" else 1,
                -(item[1].mmr_usage_pct if item[1].mmr_usage_pct is not None else -1.0),
            )
        )
        key, snap = gc_entries[0]
        return snap, self._stress_results.get(key), self._is_snapshot_stale(key, now_m)

    def snapshot_for_card(self, card_id: str) -> CardLiqGuardianSnapshot | None:
        """纯内存 O(1) 只读快照：按 card_id 返回该卡当前强平档位与现货退路限价墙状态（零 HTTP、零写态）。"""
        cid = (card_id or "").strip()
        if not cid:
            return None
        pair = next((p for p in self._latest_astro_pairs if p.get("id") == cid), None)
        if pair is None:
            return None

        qty_a = abs(number(pair.get("aExPosition")) or 0.0)
        qty_b = abs(number(pair.get("bExPosition")) or 0.0)
        buy_raw = text_field(pair, "buyEx").strip().lower()
        sell_raw = text_field(pair, "sellEx").strip().lower()
        legs = legs_for(pair)
        if not legs:
            return None

        sev_order = {"safe": 0, "unknown": 1, "warn": 2, "danger": 3, "breached": 4, "critical": 4}
        worst_level: LiqRiskSeverity = "unknown"
        dists: list[float] = []
        mmrs: list[float] = []
        any_stale = False
        spot_sev: str | None = None
        spot_brief: str | None = None
        spot_rank = {"warn": 1, "danger": 2, "critical": 3}

        for idx, leg in enumerate(legs):
            leg_qty = qty_a if idx == 0 else qty_b
            if leg_qty <= 0.0:
                continue
            raw_ex = buy_raw if idx == 0 else sell_raw
            side = "long" if idx == 0 else "short"
            base, mult = extract_canonical_base_and_multiplier(leg.symbol)
            if leg.market_type == MarketType.SPOT:
                close_side = "sell" if idx == 0 else "buy"
                hit = self.match_spot_exit_risk(
                    exchange=raw_ex or leg.exchange,
                    raw_symbol=None,
                    canonical_base=base,
                    close_side=close_side,
                )
                if hit is not None:
                    s_lbl = "critical" if hit.severity_int >= 3 else ("danger" if hit.severity_int == 2 else "warn")
                    if spot_sev is None or spot_rank[s_lbl] > spot_rank[spot_sev]:
                        spot_sev = s_lbl
                        action_zh = "卖出" if hit.close_side == "sell" else "买回"
                        hr_txt = f"{hit.headroom_pct:+.1f}%" if hit.headroom_pct is not None else "--"
                        comp_txt = f"${hit.compliant_depth_usdt:.0f}" if hit.compliant_depth_usdt is not None else "--"
                        spot_brief = f"现货{action_zh}受限 · 余量 {hr_txt} · 合规 {comp_txt}"
                continue

            is_gc = raw_ex.startswith("gc-")
            ex_key = "gate_crossex" if is_gc else leg.exchange
            sub_ex = leg.exchange
            dex = (
                leg.dex.strip().lower()
                if (sub_ex == "hyperliquid" and leg.dex and leg.dex.strip())
                else (self._infer_hl_dex_from_store(leg.symbol) if sub_ex == "hyperliquid" else None)
            )
            matched = self.match_leg_position(
                exchange=ex_key,
                sub_exchange=sub_ex,
                canonical_base=base,
                multiplier=mult,
                side=side,
                dex=dex,
            )
            if matched is None:
                continue
            if matched.stale:
                any_stale = True
            acct = matched.account
            pos = matched.position
            if acct.mmr_usage_pct is not None and isfinite(acct.mmr_usage_pct):
                mmrs.append(float(acct.mmr_usage_pct))
            if pos.liq_dist_pct is not None and isfinite(pos.liq_dist_pct):
                dists.append(float(pos.liq_dist_pct))
                p_lvl = _severity_to_label(self._evaluate_position_severity(pos))
                if pos.liq_dist_pct <= 0.0:
                    p_lvl = "critical"
            else:
                a_sev, _ = self._evaluate_account_severity(acct, matched.stress)
                p_lvl = _severity_to_label(a_sev)
            if sev_order.get(p_lvl, 0) > sev_order.get(worst_level, 0):
                worst_level = p_lvl

        normalized_level: LiqRiskSeverity = "danger" if worst_level == "critical" else worst_level
        if dists and min(dists) <= 0.0:
            normalized_level = "critical"
        return CardLiqGuardianSnapshot(
            card_id=cid,
            liq_level=normalized_level,
            worst_liq_dist_pct=round(min(dists), 2) if dists else None,
            account_mmr_pct=round(max(mmrs), 2) if mmrs else None,
            spot_exit_limit_severity=spot_sev,
            spot_exit_limit_brief=spot_brief,
            stale=any_stale,
        )

    async def _poll_single_target(
        self,
        conn: StoredAccountConnection,
        creds: AccountConnectionSecretPayload,
        *,
        dex_override: str | None = None,
    ) -> tuple[AccountMarginSnapshot, list[VenuePositionRisk]]:
        client = self._get_http_client()
        ex = conn.exchange
        if ex == AccountConnectionExchange.GATE_CROSSEX:
            return await fetch_gate_crossex_risk(
                client,
                connection_id=conn.id,
                account_label=conn.account_label,
                creds=creds,
                price_lookup=self._lookup_coin_usd_price,
                timeout=self.request_timeout_seconds,
            )
        if ex == AccountConnectionExchange.BINANCE:
            return await fetch_binance_risk(
                client,
                connection_id=conn.id,
                account_label=conn.account_label,
                creds=creds,
                timeout=self.request_timeout_seconds,
            )
        if ex == AccountConnectionExchange.OKX:
            return await fetch_okx_risk(
                client,
                connection_id=conn.id,
                account_label=conn.account_label,
                creds=creds,
                timeout=self.request_timeout_seconds,
            )
        if ex == AccountConnectionExchange.BYBIT:
            return await fetch_bybit_risk(
                client,
                connection_id=conn.id,
                account_label=conn.account_label,
                creds=creds,
                timeout=self.request_timeout_seconds,
            )
        if ex == AccountConnectionExchange.BITGET:
            return await fetch_bitget_risk(
                client,
                connection_id=conn.id,
                account_label=conn.account_label,
                creds=creds,
                timeout=self.request_timeout_seconds,
            )
        if ex == AccountConnectionExchange.GATE:
            return await fetch_gate_native_risk(
                client,
                connection_id=conn.id,
                account_label=conn.account_label,
                creds=creds,
                timeout=self.request_timeout_seconds,
            )
        if ex == AccountConnectionExchange.HYPERLIQUID:
            target_dex = (dex_override or conn.dex or "main").strip().lower() or "main"
            return await fetch_hyperliquid_risk(
                client,
                connection_id=conn.id,
                account_label=conn.account_label,
                public_address=creds.public_address,
                dex=target_dex,
                hl_mark_lookup=self._lookup_hl_mark_price,
                on_rate_limit=lambda: self._note_hl_rate_limit(self._clock()),
                timeout=self.request_timeout_seconds,
            )
        return (
            AccountMarginSnapshot(
                connection_id=conn.id,
                exchange=str(ex),
                account_label=conn.account_label,
                status="error",
                error_message="暂不支持的交易所类型",
                fetched_at=time.time(),
                fetched_mono=self._clock(),
            ),
            [],
        )

    def _apply_poll_outcome(
        self,
        acct_key: tuple[str, str],
        snap: AccountMarginSnapshot,
        positions: list[VenuePositionRisk],
        *,
        has_holding_card_for_target: bool,
        now_mono: float,
        advance_schedule: bool = True,
    ) -> None:
        sched = self._poll_states.setdefault(acct_key, AccountPollScheduleState())
        is_hl = snap.exchange == "hyperliquid"
        if snap.status == "ok":
            sched.consecutive_failures = 0
            sched.last_success_mono = now_mono
            sched.last_success_ts = snap.fetched_at
            sched.last_known_has_positions = bool(positions)
            if advance_schedule:
                if not positions and not has_holding_card_for_target:
                    sched.consecutive_empty_ticks += 1
                else:
                    sched.consecutive_empty_ticks = 0

                if sched.consecutive_empty_ticks >= EMPTY_STREAK_FOR_SLOWDOWN:
                    interval = EMPTY_HL_POLL_INTERVAL_SECONDS if is_hl else EMPTY_CEX_POLL_INTERVAL_SECONDS
                else:
                    interval = self.poll_interval_seconds
                sched.next_poll_mono = now_mono + interval

            self._account_snapshots[acct_key] = snap
            self._position_risks[acct_key] = positions
            self._stress_results[acct_key] = compute_cross_stress(snap, positions)
        else:
            if advance_schedule:
                sched.consecutive_failures += 1
                backoff = 60.0 if snap.status == "rate_limited" else self.poll_interval_seconds
                sched.next_poll_mono = now_mono + backoff
            elif snap.status == "rate_limited":
                # 手动刷新触发 429 时仍必须落实 60s 退避，但不推进非限频调度以防饿死后台告警评估
                sched.next_poll_mono = max(sched.next_poll_mono, now_mono + 60.0)
            prev = self._account_snapshots.get(acct_key)
            if prev is None:
                self._account_snapshots[acct_key] = snap
                self._position_risks.setdefault(acct_key, [])
            else:
                # 保留最近一次成功数值以供审视，同时把 status 与 error_message 标异常，绝不伪造安全
                self._account_snapshots[acct_key] = AccountMarginSnapshot(
                    connection_id=prev.connection_id,
                    exchange=prev.exchange,
                    account_label=snap.account_label or prev.account_label,
                    dex=prev.dex,
                    account_mode=snap.account_mode or prev.account_mode,
                    equity_usd=prev.equity_usd,
                    cross_equity_usd=prev.cross_equity_usd,
                    maintenance_margin_usd=prev.maintenance_margin_usd,
                    cross_mm_usd=prev.cross_mm_usd,
                    mmr_usage_pct=prev.mmr_usage_pct,
                    isolated_reserve_usd=prev.isolated_reserve_usd,
                    non_stable_net_usd=prev.non_stable_net_usd,
                    has_unpriced_non_stable=prev.has_unpriced_non_stable,
                    has_liabilities=prev.has_liabilities,
                    status=snap.status,
                    error_message=snap.error_message,
                    fetched_at=prev.fetched_at,
                    fetched_mono=prev.fetched_mono,
                    spot_holdings=prev.spot_holdings,
                )

    async def manual_refresh(self) -> bool:
        """API ?refresh=true 专用入口：5s 节流保护、不穿透限频退避、仅刷新快照不推进告警与轮询调度。"""
        now_m = self._clock()
        if (
            self._last_manual_refresh_mono is not None
            and (now_m - self._last_manual_refresh_mono) < MANUAL_REFRESH_COOLDOWN_SECONDS
        ):
            return True
        self._last_manual_refresh_mono = now_m
        return await self.run_once(force_all=True, evaluate_alerts=False, respect_rate_limit_backoff=True)

    async def run_once(
        self,
        *,
        force_all: bool = False,
        evaluate_alerts: bool = True,
        respect_rate_limit_backoff: bool = False,
    ) -> bool:
        """执行单拍采样、双情景重算与分层告警状态机（供后台循环与单测直接驱动）。"""
        async with self._poll_lock:
            if not self._config_loaded:
                await self.load_config()

            conn_svc = self.account_connection_service
            enabled_pairs: list[tuple[StoredAccountConnection, AccountConnectionSecretPayload]] = []
            if conn_svc is not None:
                list_fn = getattr(conn_svc, "list_enabled_connections_with_credentials", None)
                if callable(list_fn):
                    try:
                        enabled_pairs = list(await list_fn())
                    except Exception:  # noqa: BLE001
                        logger.warning("position_liq_monitor failed to list enabled connections", exc_info=False)
                        return False

            has_any_holding, holding_exchanges, holding_hl_dexes = await self._discover_holding_venues_from_astro()
            if not enabled_pairs:
                # 无启用连接：清理陈旧账户内存态，但独立执行免密 Astro 持仓卡现货退路限价监测（P0-4）
                self._account_snapshots.clear()
                self._position_risks.clear()
                self._stress_results.clear()
                self._poll_states.clear()
                self._leg_index = {}
                now_no_key = self._clock()
                pending_no_key: list[_PendingAlertMessage] = []
                if evaluate_alerts and self._config.theoretical_push_enabled and self._astro_pairs_authoritative:
                    pending_no_key.extend(self._evaluate_theoretical_card_alerts(now_no_key))
                spot_alerts = await self._evaluate_spot_exit_risks(now_no_key, evaluate_alerts=evaluate_alerts)
                if evaluate_alerts:
                    pending_no_key.extend(spot_alerts)
                    await self._deliver_pending_alerts(pending_no_key)
                return True

            # 组装全部监控目标 (conn, creds, dex_or_none)，HL 额外发现活跃持仓卡及仍有实盘残仓/未消警活跃告警的子 DEX
            cex_targets: list[tuple[tuple[str, str], StoredAccountConnection, AccountConnectionSecretPayload, str | None]] = []
            hl_targets: list[tuple[tuple[str, str], StoredAccountConnection, AccountConnectionSecretPayload, str]] = []
            active_keys: set[tuple[str, str]] = set()
            seen_hl_addr_dex: set[tuple[str, str]] = set()

            for conn, creds in enabled_pairs:
                if conn.exchange in (AccountConnectionExchange.BYBIT, AccountConnectionExchange.OKX):
                    if not (conn.include_futures or conn.include_spot):
                        continue
                elif not conn.include_futures:
                    continue
                if conn.exchange == AccountConnectionExchange.HYPERLIQUID:
                    base_dex = (conn.dex or "main").strip().lower() or "main"
                    dex_candidates = [base_dex]
                    for extra_dex in sorted(holding_hl_dexes):
                        if extra_dex not in dex_candidates:
                            dex_candidates.append(extra_dex)
                    # Huice v2.3 m08 P0-C4：纳入已发现的 HL 子 DEX（如 xyz 等 HIP-3）做 180s 周期巡检，消除手工/无卡子 DEX 盲区
                    if self.hyperliquid_adapter is not None:
                        known_dex_map = getattr(self.hyperliquid_adapter, "_perp_dex_rows_by_dex", None)
                        if isinstance(known_dex_map, dict):
                            for k_dex in sorted(known_dex_map.keys()):
                                norm_k = str(k_dex or "").strip().lower()
                                if norm_k and norm_k not in dex_candidates:
                                    dex_candidates.append(norm_k)
                    # 保留链上仍有实盘持仓或尚有未消警活跃告警（active_level>0）的已发现子 DEX，防止删卡/关仓后失明或漏消警
                    for existing_cid, existing_dex in list(self._account_snapshots):
                        if existing_cid != conn.id or not existing_dex or existing_dex in dex_candidates:
                            continue
                        has_live_pos = bool(self._position_risks.get((existing_cid, existing_dex)))
                        acct_prefix = f"acct:{existing_cid}:{existing_dex}"
                        pos_prefix = f"pos:{existing_cid}:{existing_dex}:"
                        has_active_alert = any(
                            v.active_level > SEVERITY_SAFE
                            for k, v in self._alert_states.items()
                            if k == acct_prefix or k.startswith(pos_prefix)
                        )
                        if has_live_pos or has_active_alert:
                            dex_candidates.append(existing_dex)
                    for d in dex_candidates:
                        addr_key = (creds.public_address.lower(), d)
                        if addr_key in seen_hl_addr_dex:
                            continue
                        seen_hl_addr_dex.add(addr_key)
                        acct_key = (conn.id, d)
                        active_keys.add(acct_key)
                        hl_targets.append((acct_key, conn, creds, d))
                else:
                    acct_key = (conn.id, "")
                    active_keys.add(acct_key)
                    cex_targets.append((acct_key, conn, creds, None))

            # 精确清理已删除/禁用的连接内存快照
            for stale_k in list(self._account_snapshots):
                if stale_k not in active_keys:
                    self._account_snapshots.pop(stale_k, None)
                    self._position_risks.pop(stale_k, None)
                    self._stress_results.pop(stale_k, None)
                    self._poll_states.pop(stale_k, None)

            now_mono = self._clock()
            due_cex: list[tuple[tuple[str, str], StoredAccountConnection, AccountConnectionSecretPayload, str | None, bool]] = []
            for acct_key, conn, creds, dex_ov in cex_targets:
                has_hold = conn.exchange.value in holding_exchanges
                sched = self._poll_states.setdefault(acct_key, AccountPollScheduleState())
                prev_snap = self._account_snapshots.get(acct_key)
                in_rl_backoff = (
                    respect_rate_limit_backoff
                    and prev_snap is not None
                    and prev_snap.status == "rate_limited"
                    and now_mono < sched.next_poll_mono
                )
                if in_rl_backoff:
                    continue
                # 唤醒逻辑：此前处于空仓降频，一旦 Astro 出现对应所新持仓卡立刻清零降频计数并本拍立即查
                if has_hold and sched.consecutive_empty_ticks >= EMPTY_STREAK_FOR_SLOWDOWN:
                    sched.consecutive_empty_ticks = 0
                    sched.next_poll_mono = 0.0
                if force_all or now_mono >= sched.next_poll_mono:
                    due_cex.append((acct_key, conn, creds, dex_ov, has_hold))

            due_hl: list[tuple[tuple[str, str], StoredAccountConnection, AccountConnectionSecretPayload, str, bool]] = []
            for acct_key, conn, creds, target_dex in hl_targets:
                has_hold = ("hyperliquid" in holding_exchanges) and (target_dex in holding_hl_dexes)
                sched = self._poll_states.setdefault(acct_key, AccountPollScheduleState())
                prev_snap = self._account_snapshots.get(acct_key)
                in_rl_backoff = (
                    respect_rate_limit_backoff
                    and prev_snap is not None
                    and prev_snap.status == "rate_limited"
                    and now_mono < sched.next_poll_mono
                )
                if in_rl_backoff:
                    continue
                if has_hold and sched.consecutive_empty_ticks >= EMPTY_STREAK_FOR_SLOWDOWN:
                    sched.consecutive_empty_ticks = 0
                    sched.next_poll_mono = 0.0
                if force_all or now_mono >= sched.next_poll_mono:
                    due_hl.append((acct_key, conn, creds, target_dex, has_hold))

            # 1) CEX 并发受 Semaphore(3) 限流，且单账号异常严格隔离不拖垮同拍其他账户
            sem = asyncio.Semaphore(MAX_CONCURRENT_POLLS)

            async def _run_cex(
                item: tuple[tuple[str, str], StoredAccountConnection, AccountConnectionSecretPayload, str | None, bool],
            ) -> tuple[tuple[str, str], AccountMarginSnapshot, list[VenuePositionRisk], bool]:
                acct_key, conn, creds, dex_ov, has_hold = item
                async with sem:
                    try:
                        snap, pos = await self._poll_single_target(conn, creds, dex_override=dex_ov)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - 单账户异常严格隔离
                        logger.warning(
                            "position_liq_monitor poll failed exchange=%s conn=%s err=%s",
                            conn.exchange.value,
                            conn.id,
                            type(exc).__name__,
                        )
                        snap = AccountMarginSnapshot(
                            connection_id=conn.id,
                            exchange=conn.exchange.value,
                            account_label=conn.account_label,
                            dex=dex_ov,
                            status="error",
                            error_message=f"查询异常: {type(exc).__name__}",
                            fetched_at=time.time(),
                            fetched_mono=self._clock(),
                        )
                        pos = []
                return acct_key, snap, pos, has_hold

            # 2) HL 多 DEX 严格串行且相邻间隔 >= 1.5s，并受主站 HL 限频保护与异常隔离
            async def _run_hl_serial() -> list[tuple[tuple[str, str], AccountMarginSnapshot, list[VenuePositionRisk], bool]]:
                results: list[tuple[tuple[str, str], AccountMarginSnapshot, list[VenuePositionRisk], bool]] = []
                for idx, (acct_key, conn, creds, target_dex, has_hold) in enumerate(due_hl):
                    if idx > 0 and self.hl_dex_gap_seconds > 0.0:
                        await self._sleep_fn(self.hl_dex_gap_seconds)
                    cur_mono = self._clock()
                    if self._is_hl_rate_limited(cur_mono):
                        results.append(
                            (
                                acct_key,
                                AccountMarginSnapshot(
                                    connection_id=conn.id,
                                    exchange="hyperliquid",
                                    account_label=conn.account_label,
                                    dex=target_dex,
                                    status="rate_limited",
                                    error_message="主站 Hyperliquid 429 冷却中，暂缓本拍轮询",
                                    fetched_at=time.time(),
                                    fetched_mono=cur_mono,
                                ),
                                [],
                                has_hold,
                            )
                        )
                        continue
                    try:
                        snap, pos = await self._poll_single_target(conn, creds, dex_override=target_dex)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - 单 DEX 异常严格隔离
                        logger.warning(
                            "position_liq_monitor HL poll failed dex=%s conn=%s err=%s",
                            target_dex,
                            conn.id,
                            type(exc).__name__,
                        )
                        snap = AccountMarginSnapshot(
                            connection_id=conn.id,
                            exchange="hyperliquid",
                            account_label=conn.account_label,
                            dex=target_dex,
                            status="error",
                            error_message=f"Hyperliquid 查询异常: {type(exc).__name__}",
                            fetched_at=time.time(),
                            fetched_mono=self._clock(),
                        )
                        pos = []
                    results.append((acct_key, snap, pos, has_hold))
                return results

            cex_results, hl_results = await asyncio.gather(
                asyncio.gather(*(_run_cex(item) for item in due_cex)) if due_cex else asyncio.sleep(0, result=[]),
                _run_hl_serial() if due_hl else asyncio.sleep(0, result=[]),
            )

            post_mono = self._clock()
            polled_keys: set[tuple[str, str]] = set()
            # 先同步最新持仓列表再判定配对现货（确保本拍新开空单立刻维持对侧现货账户 20s 轮询）
            all_polled = [*cex_results, *hl_results]
            for acct_key, snap, pos, _ in all_polled:
                if snap.status == "ok":
                    self._account_snapshots[acct_key] = snap
                    self._position_risks[acct_key] = pos
            short_bases_now, astro_spot_cards_now = self._short_bases_and_astro_spot_cards()
            for acct_key, snap, pos, has_hold in all_polled:
                polled_keys.add(acct_key)
                effective_hold = has_hold or self._has_paired_spot_holding(snap, short_bases_now, astro_spot_cards_now)
                self._apply_poll_outcome(
                    acct_key,
                    snap,
                    pos,
                    has_holding_card_for_target=effective_hold,
                    now_mono=post_mono,
                    advance_schedule=evaluate_alerts,
                )

            self._rebuild_leg_index()
            spot_alerts = await self._evaluate_spot_exit_risks(post_mono, evaluate_alerts=evaluate_alerts)

            if evaluate_alerts:
                # 仅对本拍实际采样过（或已超时陈旧）的活跃键推进状态机，避免对降频休眠中的健康账户重复计数确认拍
                stale_due_keys = {
                    k
                    for k in active_keys
                    if k not in polled_keys
                    and (sched := self._poll_states.get(k)) is not None
                    and sched.last_success_mono > 0.0
                    and (post_mono - sched.last_success_mono) > STALE_AGE_SECONDS
                }
                eval_keys = polled_keys | stale_due_keys
                pending_alerts = self._evaluate_all_alerts(eval_keys, post_mono)
                pending_alerts.extend(spot_alerts)
                await self._deliver_pending_alerts(pending_alerts)
            return True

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
                timeout=max(0.2, timeout),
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
        while not stop_event.is_set():
            t0 = self._clock()
            ok = True
            try:
                ok = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                ok = False
                logger.exception("position-liq-monitor-loop tick failed")
            beat(POSITION_LIQ_MONITOR_TASK_NAME, ok)

            if not self._account_snapshots and not self._spot_exit_risks:
                await self._sleep_or_wakeup(stop_event, IDLE_SLEEP_SECONDS)
            else:
                elapsed = self._clock() - t0
                remaining = max(1.0, self.poll_interval_seconds - elapsed)
                await self._sleep_or_wakeup(stop_event, remaining)

    def build_overview(self) -> LiqRiskOverviewResponse:
        now_dt = self._now_fn()
        now_mono = self._clock()
        account_views: list[AccountMarginView] = []
        position_views: list[VenuePositionRiskView] = []
        severity_rank = {"critical": 4, "danger": 3, "warn": 2, "unknown": 1, "safe": 0}
        highest_level: LiqRiskSeverity = "safe"

        for acct_key, snap in self._account_snapshots.items():
            positions = self._position_risks.get(acct_key, [])
            stress = self._stress_results.get(acct_key)
            sched = self._poll_states.get(acct_key)
            stale = self._is_snapshot_stale(acct_key, now_mono)
            age_s: float | None = None
            if sched is not None and sched.last_success_mono > 0.0:
                age_s = round(max(0.0, now_mono - sched.last_success_mono), 1)
            elif snap.fetched_mono > 0.0:
                age_s = round(max(0.0, now_mono - snap.fetched_mono), 1)

            if stale or snap.status != "ok" or snap.mmr_usage_pct is None:
                acct_level: LiqRiskSeverity = "unknown"
            else:
                sev_int, _ = self._evaluate_account_severity(snap, stress)
                acct_level = _severity_to_label(sev_int)

            if severity_rank[acct_level] > severity_rank[highest_level]:
                highest_level = acct_level

            stress_view = (
                LiqStressView(
                    cross_equity_usd=stress.cross_equity_usd,
                    cross_mm_usd=stress.cross_mm_usd,
                    isolated_reserve_usd=stress.isolated_reserve_usd,
                    long_notional_usd=stress.long_notional_usd,
                    short_notional_usd=stress.short_notional_usd,
                    non_stable_net_usd=stress.non_stable_net_usd,
                    net_exposure_usd=stress.net_exposure_usd,
                    exposure_direction=stress.exposure_direction,  # type: ignore[arg-type]
                    scenario_a_up_pct=stress.scenario_a_up_pct,
                    scenario_a_up_label=stress.scenario_a_up_label,
                    scenario_a_down_pct=stress.scenario_a_down_pct,
                    scenario_b_account_spread_pct=stress.scenario_b_account_spread_pct,
                    weighted_short_mmr_pct=round(stress.weighted_short_mmr * 100.0, 2),
                    effective_one_side_notional_usd=stress.effective_one_side_notional_usd,
                    has_unpriced_non_stable=stress.has_unpriced_non_stable,
                    has_liabilities=stress.has_liabilities,
                    caveat_note=stress.caveat_note,
                )
                if stress is not None
                else None
            )

            account_views.append(
                AccountMarginView(
                    connection_id=snap.connection_id,
                    exchange=snap.exchange,
                    account_label=snap.account_label,
                    dex=snap.dex,
                    account_mode=snap.account_mode,
                    equity_usd=snap.equity_usd,
                    cross_equity_usd=snap.cross_equity_usd,
                    maintenance_margin_usd=snap.maintenance_margin_usd,
                    cross_mm_usd=snap.cross_mm_usd,
                    mmr_usage_pct=snap.mmr_usage_pct,
                    isolated_reserve_usd=snap.isolated_reserve_usd,
                    non_stable_net_usd=snap.non_stable_net_usd,
                    has_unpriced_non_stable=snap.has_unpriced_non_stable,
                    has_liabilities=snap.has_liabilities,
                    status=snap.status,  # type: ignore[arg-type]
                    stale=stale,
                    age_seconds=age_s,
                    error_message=snap.error_message,
                    position_count=len(positions),
                    risk_level=acct_level,
                    stress=stress_view,
                    fetched_at=(
                        datetime.fromtimestamp(snap.fetched_at, tz=UTC)
                        if snap.fetched_at > 0.0
                        else None
                    ),
                )
            )

            for pos in positions:
                if stale or snap.status != "ok":
                    p_lvl: LiqRiskSeverity = "unknown"
                elif pos.liq_dist_pct is not None:
                    p_lvl = _severity_to_label(self._evaluate_position_severity(pos))
                else:
                    # 全仓无单价：绑定所属账户真实风险级别，严禁伪标 safe
                    p_lvl = acct_level
                if severity_rank[p_lvl] > severity_rank[highest_level]:
                    highest_level = p_lvl
                position_views.append(
                    VenuePositionRiskView(
                        connection_id=pos.connection_id,
                        exchange=pos.exchange,
                        sub_exchange=pos.sub_exchange,
                        account_label=pos.account_label or snap.account_label,
                        raw_symbol=pos.raw_symbol,
                        canonical_base=pos.canonical_base,
                        multiplier=pos.multiplier,
                        dex=pos.dex,
                        side="short" if pos.side == "short" else "long",
                        margin_mode="isolated" if pos.margin_mode == "isolated" else "cross",
                        qty=pos.qty,
                        entry_price=pos.entry_price,
                        mark_price=pos.mark_price,
                        notional_usd=pos.notional_usd,
                        unrealized_pnl_usd=pos.unrealized_pnl_usd,
                        leverage=pos.leverage,
                        liq_price=pos.liq_price,
                        liq_dist_pct=pos.liq_dist_pct,
                        position_mm_usd=pos.position_mm_usd,
                        position_mmr_pct=pos.position_mmr_pct,
                        account_mmr_pct=snap.mmr_usage_pct,
                        risk_level=p_lvl,
                        stale=stale,
                    )
                )

        # 账户按风险严重度 + MMR 降序排列，GC 优先展示
        account_views.sort(
            key=lambda a: (
                0 if a.exchange == "gate_crossex" else 1,
                -severity_rank[a.risk_level],
                -(a.mmr_usage_pct if a.mmr_usage_pct is not None else -1.0),
                a.account_label,
            )
        )
        # 持仓按风险严重度 + 距强平升序排列
        position_views.sort(
            key=lambda p: (
                -severity_rank[p.risk_level],
                p.liq_dist_pct if p.liq_dist_pct is not None else 1e9,
                -(p.notional_usd or 0.0),
            )
        )

        spot_exit_views: list[SpotExitLimitRiskView] = []
        for s_snap in self._spot_exit_risks.values():
            s_lvl = _severity_to_label(s_snap.severity_int)
            if severity_rank[s_lvl] > severity_rank[highest_level]:
                highest_level = s_lvl
            spot_exit_views.append(
                SpotExitLimitRiskView(
                    key=s_snap.key,
                    exchange=s_snap.exchange,
                    raw_symbol=s_snap.raw_symbol,
                    canonical_base=s_snap.canonical_base,
                    close_side="buy" if s_snap.close_side == "buy" else "sell",
                    source_kind=s_snap.source_kind,  # type: ignore[arg-type]
                    related_label=s_snap.related_label,
                    holding_usd=s_snap.holding_usd,
                    reference_price=s_snap.reference_price,
                    limit_price=s_snap.limit_price,
                    headroom_pct=s_snap.headroom_pct,
                    compliant_depth_usdt=s_snap.compliant_depth_usdt,
                    min_required_depth_usdt=s_snap.min_required_depth_usdt,
                    risk_level=s_lvl,
                    reason=s_snap.reason,
                    updated_at=(
                        datetime.fromtimestamp(s_snap.updated_at, tz=UTC)
                        if s_snap.updated_at > 0.0
                        else None
                    ),
                )
            )
        spot_exit_views.sort(
            key=lambda item: (
                -severity_rank[item.risk_level],
                item.headroom_pct if item.headroom_pct is not None else 1e9,
                item.raw_symbol,
            )
        )
        spot_exit_risk_count = sum(
            1 for item in spot_exit_views if item.risk_level in ("warn", "danger", "critical")
        )

        gc_acct = next((a for a in account_views if a.exchange == "gate_crossex"), None)
        other_accts = [a for a in account_views if a.exchange != "gate_crossex"]
        worst_other = other_accts[0] if other_accts else None
        worst_pos = next((p for p in position_views if p.liq_dist_pct is not None), None) or (
            position_views[0] if position_views else None
        )
        stale_count = sum(1 for a in account_views if a.stale or a.status != "ok")

        summary = LiqRiskSummaryView(
            has_configured_accounts=len(account_views) > 0,
            account_count=len(account_views),
            total_positions=len(position_views),
            stale_count=stale_count,
            spot_exit_risk_count=spot_exit_risk_count,
            highest_level=highest_level,
            gc_account=gc_acct,
            worst_other_account=worst_other,
            worst_position=worst_pos,
        )
        return LiqRiskOverviewResponse(
            enabled=self._config.enabled,
            is_muted=self.is_muted(now_dt),
            muted_until=self._config.muted_until,
            config=self._config,
            summary=summary,
            accounts=account_views,
            risky_positions=position_views,
            spot_exit_risks=spot_exit_views,
            updated_at=now_dt,
        )
