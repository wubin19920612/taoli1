"""Astro 实盘开/加/减/平仓自动留档服务与 SQLite 仓库（复用 mobile_db，零新增连接）。

核心不变量：
1. 全部双表写入走 SQLite 单语句 INSTEAD OF INSERT 视图触发器（与 mobile_ops_switch_change 同构），
   零 SAVEPOINT、零跨 await 事务窗口、零 .rollback()，彻底免疫兄弟仓库并发 commit() 与取消泄漏。
2. 触发器内部带行级状态与唯一索引幂等门禁（仅新建 OPEN 才写 OPEN 流水，仅 OPEN 轮次才写 mid/close 流水）；
   所有状态转换坚持先落库成功后推进内存位。
3. 严守 fail-closed：仅当 summary._astro_fetch_ok is True 时推进状态机，绝不因 Astro 断连或空包误判平仓。
4. 持仓稳态期零高频 SQLite 写放大；记录开仓 realized_profit 基线防止卡片历史累计值跨轮污染单轮 est_pnl_usdt，
   通过字段级粘性最后一帧 + 15 分钟低频心跳 + 优雅退出 flush 防止平仓归零。
5. 全部内存容器有界（上限 512 键，淘汰豁免在途持仓卡）并登记至 cache_census.SERVICE_PATHS。
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
import logging
from math import isfinite
from typing import Any
from uuid import uuid4

import aiosqlite

from app.api.routes_instruments import _market_age_seconds
from app.models.market import MarketSnapshot, MarketType
from app.models.mobile import MobileCard, MobileSummary
from app.services.astro_card_projection import (
    _aligned_index_diff_pct,
    _hourly_funding_pct,
    _normalized_base_symbol,
    _premium_metric_with_denoise,
    build_market_lookup_from_state,
    load_risk_settings_from_state,
)
from app.services.astro_thresholds import is_ratio_pair_type
from app.services.mobile_summary import (
    Leg,
    positive,
    spread_pct,
)

logger = logging.getLogger(__name__)

MAX_TRACKED_CARDS = 512
HEARTBEAT_FLUSH_INTERVAL_MS = 900_000  # 15 分钟低频同步浮盈与极值
MAX_STARTUP_COLLECTOR_DEFERS = 2  # 启动首拍最多宽限 2 拍（~20s）待行情灌入
DEFAULT_RETENTION_DAYS = 180
DEFAULT_MAX_CLOSED_ROUNDS = 2_000
DEFAULT_MAX_FILL_EVENTS = 10_000
MISSING_CLOSE_STREAK_SINGLE = 2
MISSING_CLOSE_STREAK_ALL_EMPTY = 3
MALFORMED_CARD_ERROR = "卡片数据格式异常"


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if isfinite(f) else None


def _safe_json_loads(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:  # noqa: BLE001 - 单行脏 JSON 绝不拖垮只读查询
        return {}


def _safe_json_dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _qty_changed(before: float, after: float) -> bool:
    """0 与非 0 之间严格判变不吞微仓；非 0 间以极小相对/绝对容差滤除浮点抖动。"""
    if bool(before) != bool(after):
        return True
    return abs(after - before) > max(1e-12, 1e-9 * max(abs(before), abs(after)))


def _avg_changed(before: float | None, after: float | None) -> bool:
    if after is None:
        return False
    if before is None:
        return True
    return abs(after - before) > max(1e-12, 1e-6 * max(abs(before), abs(after)))


def _classify_fill_event(
    qty_a_before: float,
    qty_b_before: float,
    qty_a_after: float,
    qty_b_after: float,
) -> str:
    """与 mobile_push._events 同源的开/加/减/平/调仓分类。"""
    held_before = bool(qty_a_before or qty_b_before)
    held_after = bool(qty_a_after or qty_b_after)
    if not held_before and held_after:
        return "OPEN"
    if held_before and not held_after:
        return "CLOSE"
    delta_a = qty_a_after - qty_a_before
    delta_b = qty_b_after - qty_b_before
    if min(delta_a, delta_b) >= 0:
        return "ADD"
    if max(delta_a, delta_b) <= 0:
        return "REDUCE"
    return "REBALANCE"


def _normalize_exchange(raw: str | None) -> str:
    venue = (raw or "").strip().lower().removeprefix("gc-")
    return {"hl": "hyperliquid", "bitgetr": "bitget"}.get(venue, venue)


def _normalize_hl_dex(exchange: str, dex: str | None) -> str:
    if exchange != "hyperliquid":
        return ""
    cleaned = (dex or "").strip().lower()
    return cleaned or "main"


def _canonical_base(raw_symbol: str | None) -> str:
    text = (raw_symbol or "").strip().upper()
    if not text:
        return ""
    if ":" in text:
        _, _, text = text.partition(":")
    text = text.translate(str.maketrans("", "", "-_/"))
    for quote in ("USDT", "USDC", "USD"):
        if text.endswith(quote) and len(text) > len(quote):
            text = text[: -len(quote)]
            break
    for prefix in ("1000000", "100000", "10000", "1000"):
        if text.startswith(prefix) and len(text) > len(prefix):
            text = text[len(prefix) :]
            break
    return text


def build_symbol_filter_candidates(query: str) -> tuple[str, ...]:
    """构建确定性大写候选集，用于 IN (...) 精确筛选，规避 LIKE 串币与通配符风险。"""
    raw = query.strip().upper().translate(str.maketrans("", "", "-_/"))
    if not raw:
        return ()
    base = _canonical_base(raw)
    cands: list[str] = [raw]
    if base:
        for item in (
            base,
            f"{base}USDT",
            f"{base}USDC",
            f"{base}USD",
            f"1000{base}",
            f"1000{base}USDT",
            f"1000{base}USDC",
            f"10000{base}",
            f"10000{base}USDT",
            f"1000000{base}",
            f"1000000{base}USDT",
        ):
            if item not in cands:
                cands.append(item)
    return tuple(cands)


def _card_market_types(pair_type: str | None) -> tuple[MarketType, MarketType]:
    kind = (pair_type or "FF").strip().upper()
    t_a = MarketType.SPOT if kind[:1] == "S" else MarketType.FUTURE
    t_b = MarketType.SPOT if kind[1:2] == "S" else MarketType.FUTURE
    return t_a, t_b


def _legs_from_card(card: MobileCard) -> tuple[Leg, Leg] | None:
    if not card.symbol_a or not card.symbol_b:
        return None
    ex_a = _normalize_exchange(card.buy_ex)
    ex_b = _normalize_exchange(card.sell_ex)
    if not ex_a or not ex_b:
        return None
    mt_a, mt_b = _card_market_types(card.type)
    dex_a = (card.dex_a or "").strip().lower() if ex_a == "hyperliquid" else ""
    dex_b = (card.dex_b or "").strip().lower() if ex_b == "hyperliquid" else ""
    return (
        Leg(ex_a, mt_a, card.symbol_a.strip().upper(), dex_a),
        Leg(ex_b, mt_b, card.symbol_b.strip().upper(), dex_b),
    )


def _round_or_none(value: float | None, digits: int = 4) -> float | None:
    val = _finite(value)
    return round(val, digits) if val is not None else None


def _compute_open_spread(
    card: MobileCard,
    market_a: MarketSnapshot | None,
    market_b: MarketSnapshot | None,
) -> tuple[float | None, str, float | None, float | None, float, float]:
    """计算开仓价差：(effective_spread, source, fill_spread, book_spread, mult_a, mult_b)。"""
    book_spread = _round_or_none(card.open_spread_now, 4)
    mult_a = positive(market_a.symbol_alias_price_multiplier) if market_a is not None else None
    mult_b = positive(market_b.symbol_alias_price_multiplier) if market_b is not None else None
    eff_mult_a = mult_a or 1.0
    eff_mult_b = mult_b or 1.0

    fill_spread: float | None = None
    if not is_ratio_pair_type(card.type):
        avg_a = positive(card.avg_open_a)
        avg_b = positive(card.avg_open_b)
        if avg_a is not None and avg_b is not None:
            adj_a = avg_a * eff_mult_a
            adj_b = avg_b * eff_mult_b
            if adj_a > 0 and adj_b > 0 and max(adj_a, adj_b) / min(adj_a, adj_b) < 5.0:
                fill_spread = _round_or_none(spread_pct(adj_a, adj_b), 4)

    if fill_spread is not None:
        return fill_spread, "AVG_OPEN_FILL", fill_spread, book_spread, eff_mult_a, eff_mult_b
    if book_spread is not None:
        return book_spread, "OPEN_TICK_BOOK", None, book_spread, eff_mult_a, eff_mult_b
    return None, "MISSING", None, None, eff_mult_a, eff_mult_b


def _serialize_leg_market(
    market: MarketSnapshot | None,
    *,
    now: datetime,
    memory: Any,
) -> dict[str, Any] | None:
    if market is None:
        return None
    prem_eff, prem_raw, prem_src, _ = _premium_metric_with_denoise(
        market, memory=memory, now=now
    )
    age_s = _market_age_seconds(market, now)
    return {
        "exchange": market.exchange,
        "market_type": market.market_type.value,
        "symbol": market.symbol,
        "raw_symbol": market.raw_symbol,
        "dex": market.dex,
        "bid": _finite(market.bid),
        "ask": _finite(market.ask),
        "mark_price": _finite(market.mark_price),
        "index_price": _finite(market.index_price),
        "premium_pct": prem_eff,
        "premium_raw_pct": prem_raw,
        "premium_source": prem_src,
        "funding_rate_pct": _round_or_none(market.funding_rate_pct, 6),
        "funding_next_rate_pct": _round_or_none(market.funding_next_rate_pct, 6),
        "funding_interval_hours": market.funding_interval_hours,
        "funding_next_time": (
            market.funding_next_time.isoformat() if market.funding_next_time is not None else None
        ),
        "funding_cap_pct": _round_or_none(market.funding_cap_pct, 4),
        "funding_floor_pct": _round_or_none(market.funding_floor_pct, 4),
        "volume_24h_usdt": _round_or_none(market.volume_24h_usdt, 2),
        "alias_multiplier": positive(market.symbol_alias_price_multiplier) or 1.0,
        "age_s": round(age_s, 1) if isfinite(age_s) else None,
    }


def _match_active_signals(
    card: MobileCard,
    active_signals: list[dict[str, Any]],
    market_a: MarketSnapshot | None,
    market_b: MarketSnapshot | None,
) -> list[dict[str, Any]]:
    """匹配当前活跃 semi_signals（exact_route 严格校验 canonical base、双腿交易所、类型与 HL DEX）。"""
    if not active_signals:
        return []
    card_bases: set[str] = set()
    for candidate in (
        card.symbol_a,
        card.symbol_b,
        card.name,
        _normalized_base_symbol(market_a) if market_a is not None else None,
        _normalized_base_symbol(market_b) if market_b is not None else None,
    ):
        b = _canonical_base(candidate)
        if b:
            card_bases.add(b)
    if not card_bases:
        return []

    ex_a = _normalize_exchange(card.buy_ex)
    ex_b = _normalize_exchange(card.sell_ex)
    mt_a, mt_b = _card_market_types(card.type)
    dex_a = _normalize_hl_dex(ex_a, card.dex_a or (market_a.dex if market_a is not None else None))
    dex_b = _normalize_hl_dex(ex_b, card.dex_b or (market_b.dex if market_b is not None else None))

    exact_matches: list[tuple[float, dict[str, Any]]] = []
    symbol_matches: list[tuple[float, dict[str, Any]]] = []

    for sig in active_signals:
        if not isinstance(sig, dict):
            continue
        route = sig.get("route")
        if not isinstance(route, dict):
            route = {}
        sig_base = _canonical_base(route.get("symbol") or sig.get("symbol"))
        if not sig_base or sig_base not in card_bases:
            continue

        sig_buy_ex = _normalize_exchange(route.get("buy_exchange"))
        sig_sell_ex = _normalize_exchange(route.get("sell_exchange"))
        sig_buy_mt = str(route.get("buy_market_type") or "").strip().lower()
        sig_sell_mt = str(route.get("sell_market_type") or "").strip().lower()
        if not sig_buy_mt or not sig_sell_mt:
            fallback_a, fallback_b = _card_market_types(route.get("pair_type") or sig.get("pair_type"))
            sig_buy_mt = sig_buy_mt or fallback_a.value
            sig_sell_mt = sig_sell_mt or fallback_b.value
        sig_dex_a = _normalize_hl_dex(sig_buy_ex, route.get("buy_hl_dex") or route.get("buy_dex"))
        sig_dex_b = _normalize_hl_dex(sig_sell_ex, route.get("sell_hl_dex") or route.get("sell_dex"))

        is_exact = (
            sig_buy_ex == ex_a
            and sig_sell_ex == ex_b
            and sig_buy_mt == mt_a.value
            and sig_sell_mt == mt_b.value
            and sig_dex_a == dex_a
            and sig_dex_b == dex_b
        )
        metrics = sig.get("metrics") if isinstance(sig.get("metrics"), dict) else {}
        trigger_mode = str(metrics.get("trigger_mode") or "").strip() or None
        raw_flags = sig.get("red_flags") if isinstance(sig.get("red_flags"), list) else []
        flag_codes = [
            str(item.get("code"))
            for item in raw_flags
            if isinstance(item, dict) and item.get("code")
        ][:8]
        score = _finite(sig.get("score")) or 0.0
        summary = {
            "signal_id": str(sig.get("signal_id") or ""),
            "strategy_type": str(sig.get("strategy_type") or ""),
            "trigger_mode": trigger_mode,
            "score": round(score, 2),
            "match_level": "exact_route" if is_exact else "same_symbol",
            "open_spread_pct": _round_or_none(
                metrics.get("executable_open_pct", metrics.get("open_spread_pct")), 4
            ),
            "red_flag_codes": flag_codes,
        }
        if is_exact:
            exact_matches.append((score, summary))
        else:
            symbol_matches.append((score, summary))

    exact_matches.sort(key=lambda item: item[0], reverse=True)
    symbol_matches.sort(key=lambda item: item[0], reverse=True)
    ordered = [item[1] for item in exact_matches] + [item[1] for item in symbol_matches]
    return ordered[:3]


@dataclass(slots=True)
class _HoldingFrame:
    """持仓卡字段级粘性最后一帧（仅基础标量，防行情单拍老化抹零浮盈与价差）。"""

    qty_a: float
    qty_b: float
    avg_open_a: float | None
    avg_open_b: float | None
    notional_usdt: float
    unrealized_usdt: float | None
    astro_profit: float | None
    realized_profit: float | None
    open_spread_now: float | None
    close_spread_now: float | None
    open_condition: float | None
    close_condition: float | None
    funding_a: float | None
    funding_b: float | None
    funding_diff: float | None
    observed_at_ms: int
    quote_observed_at_ms: int | None

    def to_snapshot_dict(self) -> dict[str, Any]:
        return {
            "qty_a": self.qty_a,
            "qty_b": self.qty_b,
            "avg_open_a": self.avg_open_a,
            "avg_open_b": self.avg_open_b,
            "notional_usdt": round(self.notional_usdt, 2),
            "unrealized_usdt": _round_or_none(self.unrealized_usdt, 4),
            "astro_profit": _round_or_none(self.astro_profit, 4),
            "realized_profit": _round_or_none(self.realized_profit, 4),
            "open_spread_now": _round_or_none(self.open_spread_now, 4),
            "close_spread_now": _round_or_none(self.close_spread_now, 4),
            "open_condition": _round_or_none(self.open_condition, 4),
            "close_condition": _round_or_none(self.close_condition, 4),
            "funding_a": _round_or_none(self.funding_a, 6),
            "funding_b": _round_or_none(self.funding_b, 6),
            "funding_diff": _round_or_none(self.funding_diff, 6),
            "observed_at_ms": self.observed_at_ms,
            "quote_observed_at_ms": self.quote_observed_at_ms,
        }


@dataclass(slots=True)
class _OpenRoundState:
    """在途 OPEN 轮次内存态（仅存基础标量，不持有大对象引用）。"""

    round_id: str
    card_id: str
    card_name: str
    pair_type: str
    buy_ex: str
    sell_ex: str
    symbol_a: str | None
    symbol_b: str | None
    opened_at_ms: int
    open_spread_pct: float | None
    open_avg_a: float | None
    open_avg_b: float | None
    last_qty_a: float
    last_qty_b: float
    last_avg_open_a: float | None
    last_avg_open_b: float | None
    last_notional_usdt: float
    peak_notional_usdt: float
    last_unrealized_usdt: float | None
    max_unrealized_usdt: float | None
    min_unrealized_usdt: float | None
    baseline_realized_profit: float | None
    last_db_sync_ms: int
    open_signal_strategy: str | None = None
    open_signal_trigger_mode: str | None = None
    open_snapshot_id: int | None = None
    locked_first_settle_ms: int | None = None


class _TickSnapshotContext:
    """拍级惰性行情与活跃信号上下文：无变仓拍零加载，同拍多卡变仓共享一次查询。"""

    def __init__(self, app_state: Any, now: datetime) -> None:
        self._app_state = app_state
        self._now = now
        self._lookup_loaded = False
        self._lookup: Callable[[Leg], list[MarketSnapshot]] | None = None
        self._stale_after: float = 120.0
        self._signals_loaded = False
        self._active_signals: list[dict[str, Any]] = []

    async def resolve_markets(
        self, card: MobileCard
    ) -> tuple[MarketSnapshot | None, MarketSnapshot | None]:
        legs = _legs_from_card(card)
        if legs is None or self._app_state is None:
            return None, None
        if not self._lookup_loaded:
            self._lookup_loaded = True
            try:
                risk = await load_risk_settings_from_state(self._app_state)
                self._stale_after = float(getattr(risk, "stale_after_seconds", 120.0) or 120.0)
                self._lookup = build_market_lookup_from_state(
                    self._app_state,
                    risk,
                    now=self._now,
                    stale_after=self._stale_after,
                )
            except Exception:  # noqa: BLE001 - fail-open，行情加载异常绝不阻断留档
                logger.warning("Astro 留档加载行情上下文失败", exc_info=True)
                self._lookup = None
        if self._lookup is None:
            return None, None
        selected: list[MarketSnapshot | None] = []
        for leg in legs:
            try:
                rows = self._lookup(leg)
            except Exception:  # noqa: BLE001
                rows = []
            match = next(
                (row for row in rows if _market_age_seconds(row, self._now) <= self._stale_after),
                rows[0] if rows else None,
            )
            selected.append(match)
        return selected[0], selected[1]

    async def get_active_signals(self) -> list[dict[str, Any]]:
        if not self._signals_loaded:
            self._signals_loaded = True
            repo = getattr(self._app_state, "semi_signal_repo", None) if self._app_state is not None else None
            if repo is not None:
                try:
                    now_ms = int(self._now.timestamp() * 1000)
                    nonblocking = getattr(repo, "list_active_nonblocking", None)
                    if callable(nonblocking):
                        self._active_signals = await nonblocking(
                            limit=100, lock_timeout_s=0.2, now_ms=now_ms
                        )
                    else:
                        self._active_signals = await repo.list_recent(
                            active_only=True, limit=100, now_ms=now_ms
                        )
                except Exception:  # noqa: BLE001 - fail-open
                    logger.warning("Astro 留档加载活跃信号失败", exc_info=True)
                    self._active_signals = []
        return self._active_signals


class AstroTradeJournalRepository:
    """复用 mobile_db 的双表原子持久化仓库（单语句 VIEW+TRIGGER，零 SAVEPOINT，零 .rollback()）。"""

    def __init__(
        self,
        db: aiosqlite.Connection,
        *,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        max_closed_rounds: int = DEFAULT_MAX_CLOSED_ROUNDS,
        max_fill_events: int = DEFAULT_MAX_FILL_EVENTS,
    ) -> None:
        self.db = db
        self.retention_days = max(1, int(retention_days))
        self.max_closed_rounds = max(50, int(max_closed_rounds))
        self.max_fill_events = max(200, int(max_fill_events))
        self._lock = asyncio.Lock()

    async def _commit_if_needed(self) -> None:
        # 文件库 mobile_db 使用 isolation_level=None（autocommit，in_transaction 为 False），
        # 仅在 :memory: 共享连接等非 autocommit 模式下提交当前语句，绝不向 autocommit 连接发多余提交。
        if getattr(self.db, "isolation_level", None) is not None and self.db.in_transaction:
            await self.db.commit()

    async def list_open_rounds(self) -> list[dict[str, Any]]:
        async with self._lock:
            rows = await self.db.execute_fetchall(
                "SELECT * FROM astro_trade_rounds WHERE status = 'OPEN' ORDER BY opened_at_ms ASC"
            )
            return [dict(row) for row in rows]

    async def record_open_round_and_event(
        self,
        *,
        round_payload: dict[str, Any],
        event_payload: dict[str, Any],
    ) -> dict[str, Any]:
        """单语句原子建轮次 + 记开仓流水；撞单卡 OPEN 唯一索引时幂等自愈且绝不重插 OPEN 流水。"""
        async with self._lock:
            await self.db.execute(
                """
                INSERT INTO astro_trade_round_open_tx (
                    round_id, card_id, card_name, pair_type, buy_ex, sell_ex,
                    symbol_a, symbol_b, open_source, opened_at_ms,
                    open_signal_id, open_signal_strategy, open_signal_trigger_mode,
                    open_avg_a, open_avg_b, peak_notional_usdt,
                    last_qty_a, last_qty_b, last_avg_open_a, last_avg_open_b,
                    last_notional_usdt, last_unrealized_usdt,
                    max_unrealized_usdt, min_unrealized_usdt,
                    open_spread_pct, open_snapshot_json, updated_at_ms,
                    event_id, event_type, close_spread_pct, leg_imbalance, card_state
                ) VALUES (
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?,
                    ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?, ?
                )
                """,
                (
                    round_payload["round_id"],
                    round_payload["card_id"],
                    round_payload["card_name"],
                    round_payload["pair_type"],
                    round_payload["buy_ex"],
                    round_payload["sell_ex"],
                    round_payload["symbol_a"],
                    round_payload["symbol_b"],
                    round_payload["open_source"],
                    round_payload["opened_at_ms"],
                    round_payload["open_signal_id"],
                    round_payload["open_signal_strategy"],
                    round_payload["open_signal_trigger_mode"],
                    round_payload["open_avg_a"],
                    round_payload["open_avg_b"],
                    round_payload["peak_notional_usdt"],
                    round_payload["last_qty_a"],
                    round_payload["last_qty_b"],
                    round_payload["last_avg_open_a"],
                    round_payload["last_avg_open_b"],
                    round_payload["last_notional_usdt"],
                    round_payload["last_unrealized_usdt"],
                    round_payload["max_unrealized_usdt"],
                    round_payload["min_unrealized_usdt"],
                    round_payload["open_spread_pct"],
                    round_payload["open_snapshot_json"],
                    round_payload["updated_at_ms"],
                    event_payload["event_id"],
                    event_payload["event_type"],
                    event_payload["close_spread_pct"],
                    1 if event_payload["leg_imbalance"] else 0,
                    event_payload["card_state"],
                ),
            )
            await self._commit_if_needed()

            async with self.db.execute(
                """
                SELECT round_id, opened_at_ms, open_spread_pct, open_avg_a, open_avg_b,
                       peak_notional_usdt, last_unrealized_usdt, max_unrealized_usdt,
                       min_unrealized_usdt, open_snapshot_json
                FROM astro_trade_rounds
                WHERE card_id = ? AND status = 'OPEN'
                """,
                (round_payload["card_id"],),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                raise RuntimeError("astro_trade_rounds OPEN 轮次未持久化")
            persisted = dict(row)
            if str(persisted["round_id"]) != str(round_payload["round_id"]):
                # 冲突命中既有 OPEN 轮次：同步最新仓位/峰值/浮盈，不递增 fill_count、不重插流水
                await self.db.execute(
                    """
                    UPDATE astro_trade_rounds
                    SET card_name = ?,
                        last_qty_a = ?,
                        last_qty_b = ?,
                        last_avg_open_a = COALESCE(?, last_avg_open_a),
                        last_avg_open_b = COALESCE(?, last_avg_open_b),
                        last_notional_usdt = ?,
                        peak_notional_usdt = MAX(peak_notional_usdt, ?),
                        last_unrealized_usdt = COALESCE(?, last_unrealized_usdt),
                        max_unrealized_usdt = CASE
                            WHEN ? IS NULL THEN max_unrealized_usdt
                            WHEN max_unrealized_usdt IS NULL THEN ?
                            ELSE MAX(max_unrealized_usdt, ?)
                        END,
                        min_unrealized_usdt = CASE
                            WHEN ? IS NULL THEN min_unrealized_usdt
                            WHEN min_unrealized_usdt IS NULL THEN ?
                            ELSE MIN(min_unrealized_usdt, ?)
                        END,
                        updated_at_ms = ?
                    WHERE round_id = ? AND status = 'OPEN'
                    """,
                    (
                        round_payload["card_name"],
                        round_payload["last_qty_a"],
                        round_payload["last_qty_b"],
                        round_payload["last_avg_open_a"],
                        round_payload["last_avg_open_b"],
                        round_payload["last_notional_usdt"],
                        round_payload["peak_notional_usdt"],
                        round_payload["last_unrealized_usdt"],
                        round_payload["max_unrealized_usdt"],
                        round_payload["max_unrealized_usdt"],
                        round_payload["max_unrealized_usdt"],
                        round_payload["min_unrealized_usdt"],
                        round_payload["min_unrealized_usdt"],
                        round_payload["min_unrealized_usdt"],
                        round_payload["updated_at_ms"],
                        str(persisted["round_id"]),
                    ),
                )
                await self._commit_if_needed()
                async with self.db.execute(
                    """
                    SELECT round_id, opened_at_ms, open_spread_pct, open_avg_a, open_avg_b,
                           peak_notional_usdt, last_unrealized_usdt, max_unrealized_usdt,
                           min_unrealized_usdt, open_snapshot_json
                    FROM astro_trade_rounds
                    WHERE round_id = ?
                    """,
                    (str(persisted["round_id"]),),
                ) as cur2:
                    updated_row = await cur2.fetchone()
                    if updated_row is not None:
                        persisted = dict(updated_row)
            return persisted

    async def set_open_snapshot_id(self, round_id: str, snapshot_id: int) -> None:
        """幂等回填交易轮次关联的 semi_snapshots.id（零 rollback，不干扰开仓触发器）。"""
        if not round_id or snapshot_id <= 0:
            return
        async with self._lock:
            await self.db.execute(
                "UPDATE astro_trade_rounds SET open_snapshot_id = ? WHERE round_id = ? AND open_snapshot_id IS NULL",
                (int(snapshot_id), round_id),
            )
            await self._commit_if_needed()

    async def record_mid_round_event(
        self,
        *,
        round_id: str,
        card_name: str,
        event_type: str,
        qty_a: float,
        qty_b: float,
        avg_open_a: float | None,
        avg_open_b: float | None,
        notional_usdt: float,
        peak_notional_usdt: float,
        last_unrealized_usdt: float | None,
        max_unrealized_usdt: float | None,
        min_unrealized_usdt: float | None,
        updated_at_ms: int,
        event_payload: dict[str, Any],
    ) -> None:
        """单语句原子更新在途 OPEN 轮次（ADD/REDUCE/REBALANCE）并写入流水（非 OPEN 零写入）。"""
        add_inc = 1 if event_type == "ADD" else 0
        reduce_inc = 1 if event_type == "REDUCE" else 0

        async with self._lock:
            await self.db.execute(
                """
                INSERT INTO astro_trade_round_mid_tx (
                    round_id, card_id, card_name, add_inc, reduce_inc,
                    qty_a_before, qty_b_before, qty_a_after, qty_b_after,
                    delta_a, delta_b, avg_open_a, avg_open_b,
                    notional_after, peak_notional_usdt,
                    last_unrealized_usdt, max_unrealized_usdt, min_unrealized_usdt,
                    updated_at_ms, event_id, event_type,
                    open_spread_pct, close_spread_pct, leg_imbalance, card_state, snapshot_json
                ) VALUES (
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?, ?
                )
                """,
                (
                    round_id,
                    event_payload["card_id"],
                    card_name,
                    add_inc,
                    reduce_inc,
                    event_payload["qty_a_before"],
                    event_payload["qty_b_before"],
                    qty_a,
                    qty_b,
                    event_payload["delta_a"],
                    event_payload["delta_b"],
                    avg_open_a,
                    avg_open_b,
                    notional_usdt,
                    peak_notional_usdt,
                    last_unrealized_usdt,
                    max_unrealized_usdt,
                    min_unrealized_usdt,
                    updated_at_ms,
                    event_payload["event_id"],
                    event_type,
                    event_payload["open_spread_pct"],
                    event_payload["close_spread_pct"],
                    1 if event_payload["leg_imbalance"] else 0,
                    event_payload["card_state"],
                    event_payload["snapshot_json"],
                ),
            )
            await self._commit_if_needed()

    async def record_close_round_and_event(
        self,
        *,
        round_id: str,
        status: str,
        closed_at_ms: int,
        close_reason: str,
        peak_notional_usdt: float,
        last_unrealized_usdt: float | None,
        max_unrealized_usdt: float | None,
        min_unrealized_usdt: float | None,
        close_spread_pct: float | None,
        close_realized_profit: float | None,
        est_pnl_usdt: float | None,
        est_spread_capture_pct: float | None,
        close_snapshot_json: str,
        event_payload: dict[str, Any],
    ) -> None:
        """单语句原子收口 OPEN 轮次（CLOSED / CLOSED_DISAPPEARED）并写入平仓流水（非 OPEN 零写入）。"""
        async with self._lock:
            await self.db.execute(
                """
                INSERT INTO astro_trade_round_close_tx (
                    round_id, card_id, status, closed_at_ms, close_reason,
                    peak_notional_usdt, last_unrealized_usdt,
                    max_unrealized_usdt, min_unrealized_usdt,
                    close_spread_pct, close_realized_profit,
                    est_pnl_usdt, est_spread_capture_pct, close_snapshot_json,
                    event_id, event_type, qty_a_before, qty_b_before,
                    avg_open_a, avg_open_b, open_spread_pct, card_state
                ) VALUES (
                    ?, ?, ?, ?, ?,
                    ?, ?,
                    ?, ?,
                    ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?
                )
                """,
                (
                    round_id,
                    event_payload["card_id"],
                    status,
                    closed_at_ms,
                    close_reason,
                    peak_notional_usdt,
                    last_unrealized_usdt,
                    max_unrealized_usdt,
                    min_unrealized_usdt,
                    close_spread_pct,
                    close_realized_profit,
                    est_pnl_usdt,
                    est_spread_capture_pct,
                    close_snapshot_json,
                    event_payload["event_id"],
                    event_payload["event_type"],
                    event_payload["qty_a_before"],
                    event_payload["qty_b_before"],
                    event_payload["avg_open_a"],
                    event_payload["avg_open_b"],
                    event_payload["open_spread_pct"],
                    event_payload["card_state"],
                ),
            )
            await self._commit_if_needed()

    async def sync_open_round_state(
        self,
        *,
        round_id: str,
        last_avg_open_a: float | None,
        last_avg_open_b: float | None,
        last_notional_usdt: float,
        peak_notional_usdt: float,
        last_unrealized_usdt: float | None,
        max_unrealized_usdt: float | None,
        min_unrealized_usdt: float | None,
        updated_at_ms: int,
    ) -> None:
        """低频心跳或优雅退出时同步在途轮次均价与浮盈极值（单条原子 UPDATE，不写流水）。"""
        async with self._lock:
            await self.db.execute(
                """
                UPDATE astro_trade_rounds
                SET last_avg_open_a = COALESCE(?, last_avg_open_a),
                    last_avg_open_b = COALESCE(?, last_avg_open_b),
                    last_notional_usdt = ?,
                    peak_notional_usdt = MAX(peak_notional_usdt, ?),
                    last_unrealized_usdt = COALESCE(?, last_unrealized_usdt),
                    max_unrealized_usdt = CASE
                        WHEN ? IS NULL THEN max_unrealized_usdt
                        WHEN max_unrealized_usdt IS NULL THEN ?
                        ELSE MAX(max_unrealized_usdt, ?)
                    END,
                    min_unrealized_usdt = CASE
                        WHEN ? IS NULL THEN min_unrealized_usdt
                        WHEN min_unrealized_usdt IS NULL THEN ?
                        ELSE MIN(min_unrealized_usdt, ?)
                    END,
                    updated_at_ms = ?
                WHERE round_id = ? AND status = 'OPEN'
                """,
                (
                    last_avg_open_a,
                    last_avg_open_b,
                    last_notional_usdt,
                    peak_notional_usdt,
                    last_unrealized_usdt,
                    max_unrealized_usdt,
                    max_unrealized_usdt,
                    max_unrealized_usdt,
                    min_unrealized_usdt,
                    min_unrealized_usdt,
                    min_unrealized_usdt,
                    updated_at_ms,
                    round_id,
                ),
            )
            await self._commit_if_needed()

    async def prune(self, now: datetime) -> tuple[int, int]:
        """按留存天数与条数上限修剪历史记录（幂等单语句逐步提交）；永不删除 OPEN 轮次及其流水。"""
        cutoff_ms = int((now - timedelta(days=self.retention_days)).timestamp() * 1000)

        async with self._lock:
            deleted_rounds = 0
            deleted_events = 0

            async with self.db.execute(
                """
                DELETE FROM astro_trade_rounds
                WHERE status != 'OPEN' AND COALESCE(closed_at_ms, updated_at_ms) < ?
                """,
                (cutoff_ms,),
            ) as cur:
                deleted_rounds += max(0, cur.rowcount or 0)
            await self._commit_if_needed()

            async with self.db.execute(
                """
                DELETE FROM astro_trade_rounds
                WHERE round_id IN (
                    SELECT round_id FROM astro_trade_rounds
                    WHERE status != 'OPEN'
                    ORDER BY COALESCE(closed_at_ms, updated_at_ms) DESC, opened_at_ms DESC
                    LIMIT -1 OFFSET ?
                )
                """,
                (self.max_closed_rounds,),
            ) as cur:
                deleted_rounds += max(0, cur.rowcount or 0)
            await self._commit_if_needed()

            async with self.db.execute(
                """
                DELETE FROM astro_fill_events
                WHERE round_id NOT IN (SELECT round_id FROM astro_trade_rounds)
                """
            ) as cur:
                deleted_events += max(0, cur.rowcount or 0)
            await self._commit_if_needed()

            async with self.db.execute(
                """
                DELETE FROM astro_fill_events
                WHERE observed_at_ms < ?
                  AND round_id NOT IN (SELECT round_id FROM astro_trade_rounds WHERE status = 'OPEN')
                """,
                (cutoff_ms,),
            ) as cur:
                deleted_events += max(0, cur.rowcount or 0)
            await self._commit_if_needed()

            async with self.db.execute(
                """
                DELETE FROM astro_fill_events
                WHERE event_id IN (
                    SELECT event_id FROM astro_fill_events
                    WHERE round_id NOT IN (SELECT round_id FROM astro_trade_rounds WHERE status = 'OPEN')
                    ORDER BY observed_at_ms DESC
                    LIMIT -1 OFFSET ?
                )
                """,
                (self.max_fill_events,),
            ) as cur:
                deleted_events += max(0, cur.rowcount or 0)
            await self._commit_if_needed()

            return deleted_rounds, deleted_events

    async def query_journal(
        self,
        *,
        status: str = "ALL",
        card_id: str | None = None,
        round_id: str | None = None,
        symbol: str | None = None,
        strategy: str | None = None,
        limit: int = 50,
        offset: int = 0,
        include_events: bool = False,
    ) -> dict[str, Any]:
        """只读分页查询轮次、三态闭合计数及按需批量展开流水（单次 IN 查询零 N+1）。"""
        clauses: list[str] = []
        params: list[Any] = []

        if status and status != "ALL":
            clauses.append("status = ?")
            params.append(status)
        if card_id and card_id.strip():
            clauses.append("card_id = ?")
            params.append(card_id.strip())
        if round_id and round_id.strip():
            clauses.append("round_id = ?")
            params.append(round_id.strip())
        if symbol and symbol.strip():
            candidates = build_symbol_filter_candidates(symbol)
            if candidates:
                ph = ",".join("?" for _ in candidates)
                clauses.append(
                    f"(UPPER(card_name) IN ({ph}) OR UPPER(COALESCE(symbol_a,'')) IN ({ph}) OR UPPER(COALESCE(symbol_b,'')) IN ({ph}))"
                )
                params.extend(candidates)
                params.extend(candidates)
                params.extend(candidates)
        if strategy and strategy.strip():
            strat_u = strategy.strip().upper()
            clauses.append(
                "(UPPER(COALESCE(open_signal_strategy,'')) = ? OR UPPER(COALESCE(open_signal_trigger_mode,'')) = ?)"
            )
            params.extend((strat_u, strat_u))

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_limit = max(1, min(int(limit), 200))
        safe_offset = max(0, min(int(offset), 10_000))

        async with self._lock:
            async with self.db.execute(
                f"""
                SELECT
                    COUNT(*) AS total,
                    COALESCE(SUM(CASE WHEN status = 'OPEN' THEN 1 ELSE 0 END), 0) AS open_count,
                    COALESCE(SUM(CASE WHEN status = 'CLOSED' THEN 1 ELSE 0 END), 0) AS closed_count,
                    COALESCE(SUM(CASE WHEN status = 'CLOSED_DISAPPEARED' THEN 1 ELSE 0 END), 0) AS disappeared_count
                FROM astro_trade_rounds
                {where_sql}
                """,
                params,
            ) as cur:
                agg = await cur.fetchone()

            rows = await self.db.execute_fetchall(
                f"""
                SELECT * FROM astro_trade_rounds
                {where_sql}
                ORDER BY CASE WHEN status = 'OPEN' THEN 0 ELSE 1 END,
                         COALESCE(closed_at_ms, opened_at_ms) DESC,
                         opened_at_ms DESC
                LIMIT ? OFFSET ?
                """,
                (*params, safe_limit, safe_offset),
            )

            events_by_round: dict[str, list[dict[str, Any]]] = {}
            if include_events and rows:
                round_ids = [str(row["round_id"]) for row in rows]
                ph = ",".join("?" for _ in round_ids)
                event_rows = await self.db.execute_fetchall(
                    f"""
                    SELECT * FROM astro_fill_events
                    WHERE round_id IN ({ph})
                    ORDER BY observed_at_ms ASC, event_id ASC
                    """,
                    round_ids,
                )
                for ev in event_rows:
                    ev_dict = {
                        "event_id": str(ev["event_id"]),
                        "round_id": str(ev["round_id"]),
                        "card_id": str(ev["card_id"]),
                        "event_type": str(ev["event_type"]),
                        "observed_at_ms": int(ev["observed_at_ms"]),
                        "qty_a_before": float(ev["qty_a_before"]),
                        "qty_b_before": float(ev["qty_b_before"]),
                        "qty_a_after": float(ev["qty_a_after"]),
                        "qty_b_after": float(ev["qty_b_after"]),
                        "delta_a": float(ev["delta_a"]),
                        "delta_b": float(ev["delta_b"]),
                        "avg_open_a": _finite(ev["avg_open_a"]),
                        "avg_open_b": _finite(ev["avg_open_b"]),
                        "notional_after": float(ev["notional_after"]),
                        "unrealized_usdt": _finite(ev["unrealized_usdt"]),
                        "open_spread_pct": _finite(ev["open_spread_pct"]),
                        "close_spread_pct": _finite(ev["close_spread_pct"]),
                        "leg_imbalance": bool(ev["leg_imbalance"]),
                        "card_state": str(ev["card_state"] or ""),
                        "snapshot": _safe_json_loads(ev["snapshot_json"]),
                    }
                    events_by_round.setdefault(ev_dict["round_id"], []).append(ev_dict)

        items: list[dict[str, Any]] = []
        for row in rows:
            opened_ms = int(row["opened_at_ms"])
            closed_ms = int(row["closed_at_ms"]) if row["closed_at_ms"] is not None else None
            duration_s = (
                round(max(0.0, (closed_ms - opened_ms) / 1000.0), 1)
                if closed_ms is not None
                else None
            )
            rid = str(row["round_id"])
            items.append(
                {
                    "round_id": rid,
                    "card_id": str(row["card_id"]),
                    "card_name": str(row["card_name"]),
                    "pair_type": str(row["pair_type"]),
                    "buy_ex": str(row["buy_ex"]),
                    "sell_ex": str(row["sell_ex"]),
                    "symbol_a": row["symbol_a"],
                    "symbol_b": row["symbol_b"],
                    "status": str(row["status"]),
                    "open_source": str(row["open_source"]),
                    "opened_at_ms": opened_ms,
                    "closed_at_ms": closed_ms,
                    "close_reason": row["close_reason"],
                    "duration_s": duration_s,
                    "fill_count": int(row["fill_count"]),
                    "add_count": int(row["add_count"]),
                    "reduce_count": int(row["reduce_count"]),
                    "open_signal_id": row["open_signal_id"],
                    "open_snapshot_id": (
                        int(row["open_snapshot_id"])
                        if ("open_snapshot_id" in row.keys() and row["open_snapshot_id"] is not None)
                        else None
                    ),
                    "open_signal_strategy": row["open_signal_strategy"],
                    "open_signal_trigger_mode": row["open_signal_trigger_mode"],
                    "open_avg_a": _finite(row["open_avg_a"]),
                    "open_avg_b": _finite(row["open_avg_b"]),
                    "peak_notional_usdt": round(float(row["peak_notional_usdt"]), 2),
                    "last_qty_a": float(row["last_qty_a"]),
                    "last_qty_b": float(row["last_qty_b"]),
                    "last_avg_open_a": _finite(row["last_avg_open_a"]),
                    "last_avg_open_b": _finite(row["last_avg_open_b"]),
                    "last_notional_usdt": round(float(row["last_notional_usdt"]), 2),
                    "last_unrealized_usdt": _finite(row["last_unrealized_usdt"]),
                    "max_unrealized_usdt": _finite(row["max_unrealized_usdt"]),
                    "min_unrealized_usdt": _finite(row["min_unrealized_usdt"]),
                    "open_spread_pct": _finite(row["open_spread_pct"]),
                    "close_spread_pct": _finite(row["close_spread_pct"]),
                    "close_realized_profit": _finite(row["close_realized_profit"]),
                    "est_pnl_usdt": _finite(row["est_pnl_usdt"]),
                    "est_spread_capture_pct": _finite(row["est_spread_capture_pct"]),
                    "open_snapshot": _safe_json_loads(row["open_snapshot_json"]),
                    "close_snapshot": (
                        _safe_json_loads(row["close_snapshot_json"])
                        if row["close_snapshot_json"] is not None
                        else None
                    ),
                    "updated_at_ms": int(row["updated_at_ms"]),
                    "events": events_by_round.get(rid, []),
                }
            )

        return {
            "total": int(agg["total"]) if agg is not None else 0,
            "open_count": int(agg["open_count"]) if agg is not None else 0,
            "closed_count": int(agg["closed_count"]) if agg is not None else 0,
            "disappeared_count": int(agg["disappeared_count"]) if agg is not None else 0,
            "items": items,
        }


class AstroTradeJournalService:
    """Astro 实盘自动留档状态机（10s 复用轮询，零新增 Astro 请求）。"""

    def __init__(
        self,
        repo: AstroTradeJournalRepository,
        app_state: Any = None,
        *,
        is_astro_configured: Callable[[], bool] | None = None,
        now_fn: Callable[[], datetime] | None = None,
        wait_for_collector: bool = False,
    ) -> None:
        self.repo = repo
        self.app_state = app_state
        self._is_astro_configured = is_astro_configured or (lambda: True)
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._wait_for_collector = bool(wait_for_collector)
        self._initialized = False
        self._startup_defer_count = 0
        # 4 个显式有界内存容器，登记于 cache_census.SERVICE_PATHS
        self._open_rounds: dict[str, _OpenRoundState] = {}
        self._last_positions: dict[str, tuple[float, float]] = {}
        self._last_holding_frames: dict[str, _HoldingFrame] = {}
        self._missing_streaks: dict[str, int] = {}

    def should_scan(self) -> bool:
        """无手机设备或关 FCM 时，只要配置了 Astro SDK 或存在未平仓轮次即保持扫描。"""
        try:
            configured = bool(self._is_astro_configured())
        except Exception:  # noqa: BLE001
            configured = False
        return configured or bool(self._open_rounds)

    def _should_defer_startup_for_collector(self) -> bool:
        if self._initialized or not self._wait_for_collector:
            return False
        if self._startup_defer_count >= MAX_STARTUP_COLLECTOR_DEFERS:
            return False
        store = getattr(self.app_state, "snapshot_store", None) if self.app_state is not None else None
        if store is None:
            return False
        get_all = getattr(store, "get_all_markets", None)
        if not callable(get_all):
            return False
        try:
            has_markets = bool(get_all())
        except Exception:  # noqa: BLE001
            return False
        if not has_markets:
            self._startup_defer_count += 1
            return True
        return False

    async def observe_summary(self, summary: MobileSummary | Any) -> None:
        """消费单次 MobileSummary 快照推进状态机（严格 fail-closed）。"""
        if getattr(summary, "_astro_fetch_ok", False) is not True:
            return
        if self._should_defer_startup_for_collector():
            return

        now = self._now_fn()
        now_ms = int(now.timestamp() * 1000)
        raw_cards = getattr(summary, "cards", None)
        if not isinstance(raw_cards, list):
            return

        cards_by_id: dict[str, MobileCard] = {}
        for card in raw_cards:
            card_id = getattr(card, "id", None)
            if isinstance(card_id, str) and card_id:
                cards_by_id[card_id] = card

        tick_ctx = _TickSnapshotContext(self.app_state, now)

        if not self._initialized:
            await self._initialize_from_db(cards_by_id, now, now_ms, tick_ctx)
            self._prune_memory_containers(cards_by_id)
            return

        # 1) 凡出现在列表中的卡先清除缺失防抖计数（即便存在 metric_error 也不得误计缺失）
        for card_id in cards_by_id:
            self._missing_streaks.pop(card_id, None)

        # 2) 处理当前列表中每张有效卡片
        for card_id, card in cards_by_id.items():
            if getattr(card, "metric_error", "") == MALFORMED_CARD_ERROR:
                continue
            await self._process_card_tick(card_id, card, now, now_ms, tick_ctx)

        # 3) 处理仍在 _open_rounds 中但本拍未出现的卡片（单卡 2 拍 / 全空 3 拍防抖）
        required_streak = (
            MISSING_CLOSE_STREAK_ALL_EMPTY if len(cards_by_id) == 0 else MISSING_CLOSE_STREAK_SINGLE
        )
        for missing_id in list(self._open_rounds.keys()):
            if missing_id in cards_by_id:
                continue
            streak = self._missing_streaks.get(missing_id, 0) + 1
            self._missing_streaks[missing_id] = streak
            if streak >= required_streak:
                await self._close_disappeared_round(missing_id, now, now_ms)

        self._prune_memory_containers(cards_by_id)

    async def _initialize_from_db(
        self,
        cards_by_id: dict[str, MobileCard],
        now: datetime,
        now_ms: int,
        tick_ctx: _TickSnapshotContext,
    ) -> None:
        db_open_rows = await self.repo.list_open_rounds()
        db_open_by_card: dict[str, dict[str, Any]] = {
            str(row["card_id"]): row for row in db_open_rows
        }

        # 先按 DB 状态重建内存（DB 中已有 OPEN 轮次）
        for card_id, row in db_open_by_card.items():
            state = self._row_to_open_state(row, now_ms)
            self._open_rounds[card_id] = state
            self._last_positions[card_id] = (state.last_qty_a, state.last_qty_b)
            self._last_holding_frames[card_id] = _HoldingFrame(
                qty_a=state.last_qty_a,
                qty_b=state.last_qty_b,
                avg_open_a=state.last_avg_open_a,
                avg_open_b=state.last_avg_open_b,
                notional_usdt=state.last_notional_usdt,
                unrealized_usdt=state.last_unrealized_usdt,
                astro_profit=None,
                realized_profit=None,
                open_spread_now=state.open_spread_pct,
                close_spread_now=None,
                open_condition=None,
                close_condition=None,
                funding_a=None,
                funding_b=None,
                funding_diff=None,
                observed_at_ms=int(row["updated_at_ms"]),
                quote_observed_at_ms=int(row["updated_at_ms"]),
            )

        # 对账 5 种冷启动/重启场景
        for card_id, card in cards_by_id.items():
            if getattr(card, "metric_error", "") == MALFORMED_CARD_ERROR:
                continue
            qty_a = float(card.qty_a or 0.0)
            qty_b = float(card.qty_b or 0.0)
            holding = bool(qty_a or qty_b)
            open_state = self._open_rounds.get(card_id)

            if open_state is not None:
                if holding:
                    # 场景 1：DB 有 OPEN + 仍持仓
                    if _qty_changed(open_state.last_qty_a, qty_a) or _qty_changed(
                        open_state.last_qty_b, qty_b
                    ):
                        await self._record_mid_change(open_state, card, now, now_ms, tick_ctx)
                    else:
                        frame = self._update_sticky_frame(card_id, card, now_ms)
                        self._update_extrema(open_state, card, frame)
                        avg_drifted = _avg_changed(open_state.last_avg_open_a, card.avg_open_a) or _avg_changed(
                            open_state.last_avg_open_b, card.avg_open_b
                        )
                        if avg_drifted:
                            open_state.last_avg_open_a = positive(card.avg_open_a) or open_state.last_avg_open_a
                            open_state.last_avg_open_b = positive(card.avg_open_b) or open_state.last_avg_open_b
                            open_state.last_notional_usdt = float(card.notional_usdt or 0.0)
                            open_state.peak_notional_usdt = max(
                                open_state.peak_notional_usdt, open_state.last_notional_usdt
                            )
                            await self.repo.sync_open_round_state(
                                round_id=open_state.round_id,
                                last_avg_open_a=open_state.last_avg_open_a,
                                last_avg_open_b=open_state.last_avg_open_b,
                                last_notional_usdt=open_state.last_notional_usdt,
                                peak_notional_usdt=open_state.peak_notional_usdt,
                                last_unrealized_usdt=frame.unrealized_usdt,
                                max_unrealized_usdt=open_state.max_unrealized_usdt,
                                min_unrealized_usdt=open_state.min_unrealized_usdt,
                                updated_at_ms=now_ms,
                            )
                            open_state.last_db_sync_ms = now_ms
                        self._last_positions[card_id] = (qty_a, qty_b)
                else:
                    # 场景 2：DB 有 OPEN + 停机期间已平仓
                    await self._close_flat_round(
                        open_state,
                        card,
                        now,
                        now_ms,
                        tick_ctx,
                        close_reason="FLAT_DURING_RESTART",
                    )
            else:
                if holding:
                    # 场景 4：DB 无 OPEN + 线上已持仓（首启恢复）
                    await self._open_new_round(
                        card,
                        now,
                        now_ms,
                        tick_ctx,
                        open_source="RECOVERED_ON_STARTUP",
                        event_type="RECOVERED_OPEN",
                    )
                else:
                    # 场景 5：DB 无 OPEN + 空仓，仅建内存基线
                    self._last_positions[card_id] = (0.0, 0.0)

        # 场景 3：DB 有 OPEN + 当前列表未出现该卡，计入缺失第 1 拍
        for missing_id in list(self._open_rounds.keys()):
            if missing_id not in cards_by_id:
                self._missing_streaks[missing_id] = 1

        self._initialized = True

    async def _process_card_tick(
        self,
        card_id: str,
        card: MobileCard,
        now: datetime,
        now_ms: int,
        tick_ctx: _TickSnapshotContext,
    ) -> None:
        qty_a = float(card.qty_a or 0.0)
        qty_b = float(card.qty_b or 0.0)
        holding = bool(qty_a or qty_b)
        open_state = self._open_rounds.get(card_id)

        if open_state is None:
            if holding:
                await self._open_new_round(
                    card,
                    now,
                    now_ms,
                    tick_ctx,
                    open_source="LIVE_OPEN",
                    event_type="OPEN",
                )
            else:
                self._last_positions[card_id] = (0.0, 0.0)
                self._last_holding_frames.pop(card_id, None)
            return

        if not holding:
            await self._close_flat_round(
                open_state,
                card,
                now,
                now_ms,
                tick_ctx,
                close_reason="FLAT",
            )
            return

        if _qty_changed(open_state.last_qty_a, qty_a) or _qty_changed(open_state.last_qty_b, qty_b):
            await self._record_mid_change(open_state, card, now, now_ms, tick_ctx)
            return

        # 持仓稳态：仅内存更新粘性最后一帧 + 极低频 15m 心跳同步
        frame = self._update_sticky_frame(card_id, card, now_ms)
        self._update_extrema(open_state, card, frame)
        avg_drifted = _avg_changed(open_state.last_avg_open_a, card.avg_open_a) or _avg_changed(
            open_state.last_avg_open_b, card.avg_open_b
        )
        if avg_drifted:
            open_state.last_avg_open_a = positive(card.avg_open_a) or open_state.last_avg_open_a
            open_state.last_avg_open_b = positive(card.avg_open_b) or open_state.last_avg_open_b
            open_state.last_notional_usdt = float(card.notional_usdt or 0.0)
            open_state.peak_notional_usdt = max(
                open_state.peak_notional_usdt, open_state.last_notional_usdt
            )
        if avg_drifted or (now_ms - open_state.last_db_sync_ms >= HEARTBEAT_FLUSH_INTERVAL_MS):
            await self.repo.sync_open_round_state(
                round_id=open_state.round_id,
                last_avg_open_a=open_state.last_avg_open_a,
                last_avg_open_b=open_state.last_avg_open_b,
                last_notional_usdt=open_state.last_notional_usdt,
                peak_notional_usdt=open_state.peak_notional_usdt,
                last_unrealized_usdt=frame.unrealized_usdt,
                max_unrealized_usdt=open_state.max_unrealized_usdt,
                min_unrealized_usdt=open_state.min_unrealized_usdt,
                updated_at_ms=now_ms,
            )
            open_state.last_db_sync_ms = now_ms

    async def _build_event_snapshot(
        self,
        card: MobileCard,
        now: datetime,
        tick_ctx: _TickSnapshotContext,
        *,
        include_signals: bool,
        extra: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], MarketSnapshot | None, MarketSnapshot | None, list[dict[str, Any]]]:
        market_a, market_b = await tick_ctx.resolve_markets(card)
        memory = (
            getattr(self.app_state, "premium_funding_memory", None)
            if self.app_state is not None
            else None
        )
        leg_a_dict = _serialize_leg_market(market_a, now=now, memory=memory)
        leg_b_dict = _serialize_leg_market(market_b, now=now, memory=memory)
        index_diff = (
            _round_or_none(_aligned_index_diff_pct(market_a, market_b, current_now=now), 4)
            if (market_a is not None and market_b is not None)
            else None
        )
        hr_a = _hourly_funding_pct(market_a)
        hr_b = _hourly_funding_pct(market_b)
        net_hr = (
            _round_or_none(hr_b - hr_a, 6)
            if (hr_a is not None and hr_b is not None)
            else None
        )
        book_width = (
            _round_or_none(card.close_spread_now - card.open_spread_now, 4)
            if (
                _finite(card.open_spread_now) is not None
                and _finite(card.close_spread_now) is not None
            )
            else None
        )
        matched_signals: list[dict[str, Any]] = []
        if include_signals:
            active_signals = await tick_ctx.get_active_signals()
            matched_signals = _match_active_signals(card, active_signals, market_a, market_b)

        payload: dict[str, Any] = {
            "card": {
                "name": card.name,
                "type": card.type,
                "buy_ex": card.buy_ex,
                "sell_ex": card.sell_ex,
                "raw_symbol_a": card.raw_symbol_a,
                "raw_symbol_b": card.raw_symbol_b,
                "dex_a": card.dex_a,
                "dex_b": card.dex_b,
                "state": card.state,
                "open_condition_pct": _round_or_none(card.open_condition, 4),
                "close_condition_pct": _round_or_none(card.close_condition, 4),
                "leverage": card.leverage,
                "max_trade_usdt": _finite(card.max_trade_usdt),
                "astro_profit": _round_or_none(card.astro_profit, 4),
                "realized_profit": _round_or_none(card.realized_profit, 4),
                "quote_age_s": _round_or_none(card.quote_age_s, 1),
            },
            "pair_metrics": {
                "open_spread_pct": _round_or_none(card.open_spread_now, 4),
                "close_spread_pct": _round_or_none(card.close_spread_now, 4),
                "book_width_pct": book_width,
                "index_diff_pct": index_diff,
                "funding_a": _round_or_none(card.funding_a, 6),
                "funding_b": _round_or_none(card.funding_b, 6),
                "funding_diff": _round_or_none(card.funding_diff, 6),
                "net_funding_hourly_pct": net_hr,
            },
            "leg_a": leg_a_dict,
            "leg_b": leg_b_dict,
            "active_signals": matched_signals,
        }
        if extra:
            payload.update(extra)
        return payload, market_a, market_b, matched_signals

    async def _open_new_round(
        self,
        card: MobileCard,
        now: datetime,
        now_ms: int,
        tick_ctx: _TickSnapshotContext,
        *,
        open_source: str,
        event_type: str,
    ) -> None:
        card_id = str(card.id)
        qty_a = float(card.qty_a or 0.0)
        qty_b = float(card.qty_b or 0.0)
        avg_a = positive(card.avg_open_a)
        avg_b = positive(card.avg_open_b)
        notional = float(card.notional_usdt or 0.0)
        unrealized = _finite(card.unrealized_usdt)

        baseline_realized = _finite(card.realized_profit)
        snapshot, market_a, market_b, matched_signals = await self._build_event_snapshot(
            card, now, tick_ctx, include_signals=True
        )
        open_spread, open_src, fill_spread, book_spread, mult_a, mult_b = _compute_open_spread(
            card, market_a, market_b
        )
        snapshot["open_spread_source"] = open_src
        snapshot["open_fill_spread_pct"] = fill_spread
        snapshot["open_book_spread_pct"] = book_spread
        snapshot["alias_mult_a"] = mult_a
        top_sig = matched_signals[0] if matched_signals else None
        open_sig_strat = str(top_sig["strategy_type"]) if (top_sig and top_sig.get("strategy_type")) else None
        open_sig_tm = str(top_sig["trigger_mode"]) if (top_sig and top_sig.get("trigger_mode")) else None
        locked_settle_ms: int | None = None
        for m_leg in (market_a, market_b):
            if m_leg is not None and m_leg.funding_next_time is not None:
                nt = m_leg.funding_next_time
                nt_u = nt.replace(tzinfo=UTC) if nt.tzinfo is None else nt.astimezone(UTC)
                nt_ms = int(nt_u.timestamp() * 1000)
                if nt_ms >= now_ms and (locked_settle_ms is None or nt_ms < locked_settle_ms):
                    locked_settle_ms = nt_ms
        snapshot["alias_mult_b"] = mult_b
        snapshot["baseline_realized_profit"] = _round_or_none(baseline_realized, 4)
        snapshot["open_signal_strategy"] = open_sig_strat
        snapshot["open_signal_trigger_mode"] = open_sig_tm
        snapshot["locked_first_settle_ms"] = locked_settle_ms
        snapshot_json = _safe_json_dumps(snapshot)

        proposed_round_id = uuid4().hex
        round_payload = {
            "round_id": proposed_round_id,
            "card_id": card_id,
            "card_name": card.name,
            "pair_type": card.type,
            "buy_ex": card.buy_ex,
            "sell_ex": card.sell_ex,
            "symbol_a": card.symbol_a,
            "symbol_b": card.symbol_b,
            "open_source": open_source,
            "opened_at_ms": now_ms,
            "open_signal_id": top_sig["signal_id"] if top_sig else None,
            "open_signal_strategy": top_sig["strategy_type"] if top_sig else None,
            "open_signal_trigger_mode": top_sig["trigger_mode"] if top_sig else None,
            "open_avg_a": avg_a,
            "open_avg_b": avg_b,
            "peak_notional_usdt": notional,
            "last_qty_a": qty_a,
            "last_qty_b": qty_b,
            "last_avg_open_a": avg_a,
            "last_avg_open_b": avg_b,
            "last_notional_usdt": notional,
            "last_unrealized_usdt": unrealized,
            "max_unrealized_usdt": unrealized,
            "min_unrealized_usdt": unrealized,
            "open_spread_pct": open_spread,
            "open_snapshot_json": snapshot_json,
            "updated_at_ms": now_ms,
        }
        event_payload = {
            "event_id": uuid4().hex,
            "card_id": card_id,
            "event_type": event_type,
            "observed_at_ms": now_ms,
            "qty_a_before": 0.0,
            "qty_b_before": 0.0,
            "qty_a_after": qty_a,
            "qty_b_after": qty_b,
            "delta_a": qty_a,
            "delta_b": qty_b,
            "avg_open_a": avg_a,
            "avg_open_b": avg_b,
            "notional_after": notional,
            "unrealized_usdt": unrealized,
            "open_spread_pct": open_spread,
            "close_spread_pct": _round_or_none(card.close_spread_now, 4),
            "leg_imbalance": bool(card.leg_imbalance),
            "card_state": card.state,
            "snapshot_json": snapshot_json,
        }

        # 先 DB 原子双写成功后才推进内存位
        persisted = await self.repo.record_open_round_and_event(
            round_payload=round_payload,
            event_payload=event_payload,
        )
        # P0-b：仅本次新开轮次（persisted.round_id == proposed_round_id）才写入 JOURNAL_OPEN 标签并关联快照，防重复打标
        feedback_store = getattr(self.app_state, "semi_feedback_store", None)
        linked_snap_id: int | None = None
        if feedback_store is not None and str(persisted["round_id"]) == str(proposed_round_id):
            try:
                sig_id_str = str(top_sig["signal_id"]) if top_sig else None
                sig_sym = _canonical_base(card.symbol_a or card.name)
                if sig_sym and not sig_sym.endswith("USDT"):
                    sig_sym = f"{sig_sym}USDT"
                engine_ref = getattr(self.app_state, "semi_signal_engine", None)
                active_wave = (
                    engine_ref.thesis_fsm.get_active(sig_sym)
                    if (engine_ref is not None and hasattr(engine_ref, "thesis_fsm") and sig_sym)
                    else None
                )
                grp_key = active_wave.group_key if active_wave is not None else f"{sig_sym or card.name}:journal"
                wave_id = active_wave.wave_id if active_wave is not None else "journal"
                tier_val = active_wave.tier if active_wave is not None else "J"
                fam_val = active_wave.family if active_wave is not None else (
                    str(top_sig["strategy_type"]) if top_sig else "HYBRID"
                )
                h_val = active_wave.h_star if active_wave is not None else "4h"
                v_val = float(active_wave.v_star) if active_wave is not None else float(open_spread or 0.0)
                route_key_val = (
                    active_wave.primary_route_key
                    if active_wave is not None
                    else f"{card.type}:{sig_sym}:{_normalize_exchange(card.buy_ex)}:{_normalize_exchange(card.sell_ex)}"
                )
                snap_id, _lbl_id = await feedback_store.record_user_label_atomic(
                    group_key=grp_key,
                    wave_id=wave_id,
                    signal_id=sig_id_str,
                    symbol=sig_sym or card.name,
                    tier=tier_val,
                    family=fam_val,
                    h_star=h_val,
                    v_star=v_val,
                    score=float(top_sig.get("score") or 50.0) if isinstance(top_sig, dict) else 50.0,
                    primary_route_key=route_key_val,
                    features={
                        "open_exec_pct": open_spread or 0.0,
                        "cost_pct": 0.15,
                        "route": {
                            "buy_exchange": _normalize_exchange(card.buy_ex),
                            "buy_market_type": _card_market_types(card.type)[0].value,
                            "buy_raw_symbol": card.symbol_a,
                            "sell_exchange": _normalize_exchange(card.sell_ex),
                            "sell_market_type": _card_market_types(card.type)[1].value,
                            "sell_raw_symbol": card.symbol_b,
                        },
                        "card_id": card_id,
                        "card_name": card.name,
                    },
                    source="journal",
                    label="JOURNAL_OPEN",
                    weight=1.0,
                    journal_id=str(persisted["round_id"]),
                    client_event_id=f"jopen:{proposed_round_id}",
                    ts_ms=now_ms,
                )
                if snap_id > 0:
                    linked_snap_id = int(snap_id)
                    await self.repo.set_open_snapshot_id(str(persisted["round_id"]), snap_id)
            except Exception:  # noqa: BLE001 - 反馈留档异常绝不阻断实盘交易日志主链路
                logger.warning("AstroTradeJournal link snapshot failed round_id=%s", persisted.get("round_id"), exc_info=True)
        persisted_open_snap = _safe_json_loads(persisted.get("open_snapshot_json"))
        persisted_baseline_realized = _finite(persisted_open_snap.get("baseline_realized_profit"))
        if persisted_baseline_realized is None and str(persisted["round_id"]) == proposed_round_id:
            persisted_baseline_realized = baseline_realized
        self._open_rounds[card_id] = _OpenRoundState(
            round_id=str(persisted["round_id"]),
            card_id=card_id,
            card_name=card.name,
            pair_type=card.type,
            buy_ex=card.buy_ex,
            sell_ex=card.sell_ex,
            symbol_a=card.symbol_a,
            symbol_b=card.symbol_b,
            opened_at_ms=int(persisted["opened_at_ms"]),
            open_spread_pct=_finite(persisted["open_spread_pct"]),
            open_avg_a=_finite(persisted["open_avg_a"]),
            open_avg_b=_finite(persisted["open_avg_b"]),
            last_qty_a=qty_a,
            last_qty_b=qty_b,
            last_avg_open_a=avg_a,
            last_avg_open_b=avg_b,
            last_notional_usdt=notional,
            peak_notional_usdt=float(persisted["peak_notional_usdt"]),
            last_unrealized_usdt=_finite(persisted["last_unrealized_usdt"]),
            max_unrealized_usdt=_finite(persisted["max_unrealized_usdt"]),
            min_unrealized_usdt=_finite(persisted["min_unrealized_usdt"]),
            baseline_realized_profit=persisted_baseline_realized,
            last_db_sync_ms=now_ms,
            open_signal_strategy=open_sig_strat,
            open_signal_trigger_mode=open_sig_tm,
            open_snapshot_id=linked_snap_id or (
                int(persisted["open_snapshot_id"])
                if persisted.get("open_snapshot_id") is not None
                else None
            ),
            locked_first_settle_ms=(
                int(persisted_open_snap["locked_first_settle_ms"])
                if persisted_open_snap.get("locked_first_settle_ms") is not None
                else locked_settle_ms
            ),
        )
        self._last_positions[card_id] = (qty_a, qty_b)
        self._update_sticky_frame(card_id, card, now_ms, reset=True)

    async def _record_mid_change(
        self,
        open_state: _OpenRoundState,
        card: MobileCard,
        now: datetime,
        now_ms: int,
        tick_ctx: _TickSnapshotContext,
    ) -> None:
        card_id = open_state.card_id
        qty_a_before, qty_b_before = open_state.last_qty_a, open_state.last_qty_b
        qty_a_after = float(card.qty_a or 0.0)
        qty_b_after = float(card.qty_b or 0.0)
        event_type = _classify_fill_event(qty_a_before, qty_b_before, qty_a_after, qty_b_after)
        avg_a = positive(card.avg_open_a)
        avg_b = positive(card.avg_open_b)
        notional = float(card.notional_usdt or 0.0)
        new_peak = max(open_state.peak_notional_usdt, notional)
        unrealized = _finite(card.unrealized_usdt)
        prev_frame = self._last_holding_frames.get(card_id)
        eff_unrealized = unrealized if unrealized is not None else (
            prev_frame.unrealized_usdt if prev_frame is not None else open_state.last_unrealized_usdt
        )
        new_max_u = (
            max(open_state.max_unrealized_usdt, eff_unrealized)
            if (open_state.max_unrealized_usdt is not None and eff_unrealized is not None)
            else (eff_unrealized if eff_unrealized is not None else open_state.max_unrealized_usdt)
        )
        new_min_u = (
            min(open_state.min_unrealized_usdt, eff_unrealized)
            if (open_state.min_unrealized_usdt is not None and eff_unrealized is not None)
            else (eff_unrealized if eff_unrealized is not None else open_state.min_unrealized_usdt)
        )

        snapshot, _, _, _ = await self._build_event_snapshot(
            card, now, tick_ctx, include_signals=False
        )
        snapshot_json = _safe_json_dumps(snapshot)
        event_payload = {
            "event_id": uuid4().hex,
            "card_id": card_id,
            "event_type": event_type,
            "observed_at_ms": now_ms,
            "qty_a_before": qty_a_before,
            "qty_b_before": qty_b_before,
            "qty_a_after": qty_a_after,
            "qty_b_after": qty_b_after,
            "delta_a": qty_a_after - qty_a_before,
            "delta_b": qty_b_after - qty_b_before,
            "avg_open_a": avg_a,
            "avg_open_b": avg_b,
            "notional_after": notional,
            "unrealized_usdt": eff_unrealized,
            "open_spread_pct": _round_or_none(card.open_spread_now, 4),
            "close_spread_pct": _round_or_none(card.close_spread_now, 4),
            "leg_imbalance": bool(card.leg_imbalance),
            "card_state": card.state,
            "snapshot_json": snapshot_json,
        }

        # 先 DB 原子双写成功后才推进内存位
        await self.repo.record_mid_round_event(
            round_id=open_state.round_id,
            card_name=card.name,
            event_type=event_type,
            qty_a=qty_a_after,
            qty_b=qty_b_after,
            avg_open_a=avg_a,
            avg_open_b=avg_b,
            notional_usdt=notional,
            peak_notional_usdt=new_peak,
            last_unrealized_usdt=eff_unrealized,
            max_unrealized_usdt=new_max_u,
            min_unrealized_usdt=new_min_u,
            updated_at_ms=now_ms,
            event_payload=event_payload,
        )

        open_state.card_name = card.name
        open_state.open_avg_a = open_state.open_avg_a or avg_a
        open_state.open_avg_b = open_state.open_avg_b or avg_b
        open_state.last_qty_a = qty_a_after
        open_state.last_qty_b = qty_b_after
        open_state.last_avg_open_a = avg_a or open_state.last_avg_open_a
        open_state.last_avg_open_b = avg_b or open_state.last_avg_open_b
        open_state.last_notional_usdt = notional
        open_state.peak_notional_usdt = new_peak
        open_state.last_unrealized_usdt = eff_unrealized
        open_state.max_unrealized_usdt = new_max_u
        open_state.min_unrealized_usdt = new_min_u
        open_state.last_db_sync_ms = now_ms
        self._last_positions[card_id] = (qty_a_after, qty_b_after)
        self._update_sticky_frame(card_id, card, now_ms)

    async def _close_flat_round(
        self,
        open_state: _OpenRoundState,
        card: MobileCard,
        now: datetime,
        now_ms: int,
        tick_ctx: _TickSnapshotContext,
        *,
        close_reason: str,
    ) -> None:
        card_id = open_state.card_id
        frame = self._last_holding_frames.get(card_id)
        close_tick_spread = _round_or_none(card.close_spread_now, 4)
        frame_close_spread = _round_or_none(frame.close_spread_now, 4) if frame is not None else None
        if close_tick_spread is not None:
            close_spread = close_tick_spread
            close_spread_source = "CLOSE_TICK_BOOK"
        elif frame_close_spread is not None:
            close_spread = frame_close_spread
            close_spread_source = "LAST_HOLDING_FRAME"
        else:
            close_spread = None
            close_spread_source = "MISSING"

        # 仅采信平仓当拍相对开仓基线发生真实变动的 realized_profit，防止卡面历史累计值跨轮污染本轮盈亏
        raw_close_realized = _finite(card.realized_profit)
        baseline_realized = open_state.baseline_realized_profit
        round_realized: float | None = None
        realized_source: str | None = None
        if raw_close_realized is not None:
            if baseline_realized is None:
                round_realized = raw_close_realized
                realized_source = "realized_profit"
            elif abs(raw_close_realized - baseline_realized) > 1e-6:
                round_realized = raw_close_realized - baseline_realized
                realized_source = "realized_profit_delta"

        last_unrealized = (
            frame.unrealized_usdt
            if (frame is not None and frame.unrealized_usdt is not None)
            else open_state.last_unrealized_usdt
        )
        if round_realized is not None and realized_source is not None:
            est_pnl = _round_or_none(round_realized, 4)
            est_pnl_source = realized_source
        elif last_unrealized is not None:
            est_pnl = _round_or_none(last_unrealized, 4)
            est_pnl_source = "last_frame_unrealized"
        else:
            est_pnl = None
            est_pnl_source = "missing"

        est_capture = (
            round(open_state.open_spread_pct - close_spread, 4)
            if (open_state.open_spread_pct is not None and close_spread is not None)
            else None
        )

        extra = {
            "close_reason": close_reason,
            "close_spread_source": close_spread_source,
            "est_pnl_source": est_pnl_source,
            "baseline_realized_profit": _round_or_none(baseline_realized, 4),
            "raw_close_realized_profit": _round_or_none(raw_close_realized, 4),
            "last_holding_frame": frame.to_snapshot_dict() if frame is not None else None,
        }
        snapshot, _, _, _ = await self._build_event_snapshot(
            card, now, tick_ctx, include_signals=True, extra=extra
        )
        snapshot_json = _safe_json_dumps(snapshot)

        event_payload = {
            "event_id": uuid4().hex,
            "card_id": card_id,
            "event_type": "CLOSE",
            "observed_at_ms": now_ms,
            "qty_a_before": open_state.last_qty_a,
            "qty_b_before": open_state.last_qty_b,
            "qty_a_after": 0.0,
            "qty_b_after": 0.0,
            "delta_a": -open_state.last_qty_a,
            "delta_b": -open_state.last_qty_b,
            "avg_open_a": frame.avg_open_a if frame is not None else open_state.last_avg_open_a,
            "avg_open_b": frame.avg_open_b if frame is not None else open_state.last_avg_open_b,
            "notional_after": 0.0,
            "unrealized_usdt": last_unrealized,
            "open_spread_pct": _round_or_none(card.open_spread_now, 4),
            "close_spread_pct": close_spread,
            "leg_imbalance": False,
            "card_state": card.state,
            "snapshot_json": snapshot_json,
        }

        await self.repo.record_close_round_and_event(
            round_id=open_state.round_id,
            status="CLOSED",
            closed_at_ms=now_ms,
            close_reason=close_reason,
            peak_notional_usdt=open_state.peak_notional_usdt,
            last_unrealized_usdt=last_unrealized,
            max_unrealized_usdt=open_state.max_unrealized_usdt,
            min_unrealized_usdt=open_state.min_unrealized_usdt,
            close_spread_pct=close_spread,
            close_realized_profit=_round_or_none(round_realized, 4),
            est_pnl_usdt=est_pnl,
            est_spread_capture_pct=est_capture,
            close_snapshot_json=snapshot_json,
            event_payload=event_payload,
        )

        # Huice v2.3 m09：平仓闭环回写 semi_feedback_store (event="CLOSE")
        feedback_store = getattr(self.app_state, "semi_feedback_store", None)
        if feedback_store is not None and open_state.open_snapshot_id is not None:
            try:
                from app.services.huice_v23.m09_guardian_r6_r7_r8_and_feedback_loop import (
                    build_feedback_close_payload,
                )

                close_fb = build_feedback_close_payload(
                    card_id=card_id,
                    open_snapshot_id=int(open_state.open_snapshot_id),
                    exit_rule=close_reason or "MANUAL_OR_TARGET_CLOSE",
                    realized_pnl_usdt=float(est_pnl if est_pnl is not None else (round_realized or 0.0)),
                    opened_at_ms=open_state.opened_at_ms,
                    closed_at_ms=now_ms,
                    open_signal_strategy=open_state.open_signal_strategy,
                    open_signal_trigger_mode=open_state.open_signal_trigger_mode,
                )
                sig_sym = _canonical_base(open_state.symbol_a or open_state.card_name)
                if sig_sym and not sig_sym.endswith("USDT"):
                    sig_sym = f"{sig_sym}USDT"
                feedback_store.enqueue_buffered_snapshot(
                    event="CLOSE",
                    group_key=f"journal:{open_state.round_id}",
                    wave_id=open_state.round_id,
                    signal_id=None,
                    symbol=sig_sym or open_state.card_name,
                    tier="S",
                    family=open_state.open_signal_strategy or "STANDARD",
                    h_star="4h",
                    v_star=0.0,
                    score=0.0,
                    primary_route_key=f"{open_state.buy_ex}->{open_state.sell_ex}",
                    features=close_fb,
                    ts_ms=now_ms,
                )
            except Exception:  # noqa: BLE001
                logger.warning("AstroTradeJournal CLOSE_DISAPPEARED feedback writeback failed round_id=%s", open_state.round_id, exc_info=True)

        self._open_rounds.pop(card_id, None)
        self._last_holding_frames.pop(card_id, None)
        self._missing_streaks.pop(card_id, None)
        self._last_positions[card_id] = (0.0, 0.0)

    async def _close_disappeared_round(
        self, card_id: str, now: datetime, now_ms: int
    ) -> None:
        open_state = self._open_rounds.get(card_id)
        if open_state is None:
            return
        frame = self._last_holding_frames.get(card_id)
        close_spread = _round_or_none(frame.close_spread_now, 4) if frame is not None else None
        close_spread_source = "LAST_HOLDING_FRAME" if close_spread is not None else "MISSING"
        # CARD_REMOVED 未观测到平仓成交，严禁采信持仓期卡面历史 realized_profit，一律回退本轮最后浮盈
        last_unrealized = (
            frame.unrealized_usdt
            if (frame is not None and frame.unrealized_usdt is not None)
            else open_state.last_unrealized_usdt
        )
        if last_unrealized is not None:
            est_pnl = _round_or_none(last_unrealized, 4)
            est_pnl_source = "last_frame_unrealized"
        else:
            est_pnl = None
            est_pnl_source = "missing"
        est_capture = (
            round(open_state.open_spread_pct - close_spread, 4)
            if (open_state.open_spread_pct is not None and close_spread is not None)
            else None
        )
        snapshot = {
            "close_reason": "CARD_REMOVED",
            "close_spread_source": close_spread_source,
            "est_pnl_source": est_pnl_source,
            "baseline_realized_profit": _round_or_none(open_state.baseline_realized_profit, 4),
            "observed_at_utc": now.isoformat(),
            "last_holding_frame": frame.to_snapshot_dict() if frame is not None else None,
        }
        snapshot_json = _safe_json_dumps(snapshot)
        event_payload = {
            "event_id": uuid4().hex,
            "card_id": card_id,
            "event_type": "CLOSE_DISAPPEARED",
            "observed_at_ms": now_ms,
            "qty_a_before": open_state.last_qty_a,
            "qty_b_before": open_state.last_qty_b,
            "qty_a_after": 0.0,
            "qty_b_after": 0.0,
            "delta_a": -open_state.last_qty_a,
            "delta_b": -open_state.last_qty_b,
            "avg_open_a": frame.avg_open_a if frame is not None else open_state.last_avg_open_a,
            "avg_open_b": frame.avg_open_b if frame is not None else open_state.last_avg_open_b,
            "notional_after": 0.0,
            "unrealized_usdt": last_unrealized,
            "open_spread_pct": frame.open_spread_now if frame is not None else None,
            "close_spread_pct": close_spread,
            "leg_imbalance": False,
            "card_state": "removed",
            "snapshot_json": snapshot_json,
        }

        await self.repo.record_close_round_and_event(
            round_id=open_state.round_id,
            status="CLOSED_DISAPPEARED",
            closed_at_ms=now_ms,
            close_reason="CARD_REMOVED",
            peak_notional_usdt=open_state.peak_notional_usdt,
            last_unrealized_usdt=last_unrealized,
            max_unrealized_usdt=open_state.max_unrealized_usdt,
            min_unrealized_usdt=open_state.min_unrealized_usdt,
            close_spread_pct=close_spread,
            close_realized_profit=None,
            est_pnl_usdt=est_pnl,
            est_spread_capture_pct=est_capture,
            close_snapshot_json=snapshot_json,
            event_payload=event_payload,
        )

        # Huice v2.3 m09：CARD_REMOVED 平仓闭环回写 semi_feedback_store (event="CLOSE")
        feedback_store = getattr(self.app_state, "semi_feedback_store", None)
        if feedback_store is not None and open_state.open_snapshot_id is not None:
            try:
                from app.services.huice_v23.m09_guardian_r6_r7_r8_and_feedback_loop import (
                    build_feedback_close_payload,
                )

                close_fb = build_feedback_close_payload(
                    card_id=card_id,
                    open_snapshot_id=int(open_state.open_snapshot_id),
                    exit_rule="CARD_REMOVED",
                    realized_pnl_usdt=float(est_pnl if est_pnl is not None else 0.0),
                    opened_at_ms=open_state.opened_at_ms,
                    closed_at_ms=now_ms,
                    open_signal_strategy=open_state.open_signal_strategy,
                    open_signal_trigger_mode=open_state.open_signal_trigger_mode,
                )
                sig_sym = _canonical_base(open_state.symbol_a or open_state.card_name)
                if sig_sym and not sig_sym.endswith("USDT"):
                    sig_sym = f"{sig_sym}USDT"
                feedback_store.enqueue_buffered_snapshot(
                    event="CLOSE",
                    group_key=f"journal:{open_state.round_id}",
                    wave_id=open_state.round_id,
                    signal_id=None,
                    symbol=sig_sym or open_state.card_name,
                    tier="S",
                    family=open_state.open_signal_strategy or "STANDARD",
                    h_star="4h",
                    v_star=0.0,
                    score=0.0,
                    primary_route_key=f"{open_state.buy_ex}->{open_state.sell_ex}",
                    features=close_fb,
                    ts_ms=now_ms,
                )
            except Exception:  # noqa: BLE001
                logger.warning("AstroTradeJournal CLOSE_DISAPPEARED feedback writeback failed round_id=%s", open_state.round_id, exc_info=True)

        self._open_rounds.pop(card_id, None)
        self._last_holding_frames.pop(card_id, None)
        self._missing_streaks.pop(card_id, None)
        self._last_positions.pop(card_id, None)

    def _update_sticky_frame(
        self,
        card_id: str,
        card: MobileCard,
        now_ms: int,
        *,
        reset: bool = False,
    ) -> _HoldingFrame:
        """字段级非空粘性更新：行情单拍瞬时老化为 None 时保留上一拍已知有效值。"""
        prev = None if reset else self._last_holding_frames.get(card_id)
        cur_unrealized = _finite(card.unrealized_usdt)
        cur_close_spread = _finite(card.close_spread_now)
        cur_open_spread = _finite(card.open_spread_now)
        cur_avg_a = positive(card.avg_open_a)
        cur_avg_b = positive(card.avg_open_b)
        cur_astro_profit = _finite(card.astro_profit)
        cur_realized = _finite(card.realized_profit)
        cur_open_cond = _finite(card.open_condition)
        cur_close_cond = _finite(card.close_condition)
        cur_funding_a = _finite(card.funding_a)
        cur_funding_b = _finite(card.funding_b)
        cur_funding_diff = _finite(card.funding_diff)

        has_fresh_quote = (cur_unrealized is not None) or (cur_close_spread is not None)
        quote_ts = now_ms if has_fresh_quote else (prev.quote_observed_at_ms if prev is not None else None)

        frame = _HoldingFrame(
            qty_a=float(card.qty_a or 0.0),
            qty_b=float(card.qty_b or 0.0),
            avg_open_a=cur_avg_a if cur_avg_a is not None else (prev.avg_open_a if prev else None),
            avg_open_b=cur_avg_b if cur_avg_b is not None else (prev.avg_open_b if prev else None),
            notional_usdt=float(card.notional_usdt or 0.0),
            unrealized_usdt=(
                cur_unrealized
                if cur_unrealized is not None
                else (prev.unrealized_usdt if prev else None)
            ),
            astro_profit=(
                cur_astro_profit
                if cur_astro_profit is not None
                else (prev.astro_profit if prev else None)
            ),
            realized_profit=(
                cur_realized
                if cur_realized is not None
                else (prev.realized_profit if prev else None)
            ),
            open_spread_now=(
                cur_open_spread
                if cur_open_spread is not None
                else (prev.open_spread_now if prev else None)
            ),
            close_spread_now=(
                cur_close_spread
                if cur_close_spread is not None
                else (prev.close_spread_now if prev else None)
            ),
            open_condition=(
                cur_open_cond
                if cur_open_cond is not None
                else (prev.open_condition if prev else None)
            ),
            close_condition=(
                cur_close_cond
                if cur_close_cond is not None
                else (prev.close_condition if prev else None)
            ),
            funding_a=(
                cur_funding_a if cur_funding_a is not None else (prev.funding_a if prev else None)
            ),
            funding_b=(
                cur_funding_b if cur_funding_b is not None else (prev.funding_b if prev else None)
            ),
            funding_diff=(
                cur_funding_diff
                if cur_funding_diff is not None
                else (prev.funding_diff if prev else None)
            ),
            observed_at_ms=now_ms,
            quote_observed_at_ms=quote_ts,
        )
        self._last_holding_frames[card_id] = frame
        return frame

    @staticmethod
    def _update_extrema(
        open_state: _OpenRoundState, card: MobileCard, frame: _HoldingFrame
    ) -> None:
        notional = float(card.notional_usdt or 0.0)
        if notional > open_state.peak_notional_usdt:
            open_state.peak_notional_usdt = notional
        u = frame.unrealized_usdt
        if u is not None:
            open_state.last_unrealized_usdt = u
            if open_state.max_unrealized_usdt is None or u > open_state.max_unrealized_usdt:
                open_state.max_unrealized_usdt = u
            if open_state.min_unrealized_usdt is None or u < open_state.min_unrealized_usdt:
                open_state.min_unrealized_usdt = u

    @staticmethod
    def _row_to_open_state(row: Mapping[str, Any], now_ms: int) -> _OpenRoundState:
        open_snap = _safe_json_loads(row["open_snapshot_json"])
        return _OpenRoundState(
            round_id=str(row["round_id"]),
            card_id=str(row["card_id"]),
            card_name=str(row["card_name"]),
            pair_type=str(row["pair_type"]),
            buy_ex=str(row["buy_ex"]),
            sell_ex=str(row["sell_ex"]),
            symbol_a=row["symbol_a"],
            symbol_b=row["symbol_b"],
            opened_at_ms=int(row["opened_at_ms"]),
            open_spread_pct=_finite(row["open_spread_pct"]),
            open_avg_a=_finite(row["open_avg_a"]),
            open_avg_b=_finite(row["open_avg_b"]),
            last_qty_a=float(row["last_qty_a"]),
            last_qty_b=float(row["last_qty_b"]),
            last_avg_open_a=_finite(row["last_avg_open_a"]),
            last_avg_open_b=_finite(row["last_avg_open_b"]),
            last_notional_usdt=float(row["last_notional_usdt"]),
            peak_notional_usdt=float(row["peak_notional_usdt"]),
            last_unrealized_usdt=_finite(row["last_unrealized_usdt"]),
            max_unrealized_usdt=_finite(row["max_unrealized_usdt"]),
            min_unrealized_usdt=_finite(row["min_unrealized_usdt"]),
            baseline_realized_profit=_finite(open_snap.get("baseline_realized_profit")),
            last_db_sync_ms=now_ms,
            open_signal_strategy=(
                str(row["open_signal_strategy"])
                if "open_signal_strategy" in row.keys() and row["open_signal_strategy"]
                else (str(open_snap.get("open_signal_strategy")) if open_snap.get("open_signal_strategy") else None)
            ),
            open_signal_trigger_mode=(
                str(row["open_signal_trigger_mode"])
                if "open_signal_trigger_mode" in row.keys() and row["open_signal_trigger_mode"]
                else (
                    str(open_snap.get("open_signal_trigger_mode"))
                    if open_snap.get("open_signal_trigger_mode")
                    else None
                )
            ),
            open_snapshot_id=(
                int(row["open_snapshot_id"])
                if "open_snapshot_id" in row.keys() and row["open_snapshot_id"] is not None
                else (
                    int(open_snap["open_snapshot_id"])
                    if open_snap.get("open_snapshot_id") is not None
                    else None
                )
            ),
            locked_first_settle_ms=(
                int(open_snap["locked_first_settle_ms"])
                if open_snap.get("locked_first_settle_ms") is not None
                else None
            ),
        )

    def _prune_memory_containers(self, current_cards: dict[str, MobileCard]) -> None:
        """有界修剪：永远豁免在途 _open_rounds 及本拍持仓卡，防止误造新开仓。"""
        protected = set(self._open_rounds.keys()) | {
            cid for cid, card in current_cards.items() if bool(card.qty_a or card.qty_b)
        }
        # 清理已离开卡表且无 OPEN 轮次的陈旧空仓记录
        for cid in list(self._last_positions.keys()):
            if cid not in current_cards and cid not in protected:
                self._last_positions.pop(cid, None)
        for cid in list(self._last_holding_frames.keys()):
            if cid not in protected:
                self._last_holding_frames.pop(cid, None)
        for cid in list(self._missing_streaks.keys()):
            if cid not in self._open_rounds:
                self._missing_streaks.pop(cid, None)

        # 硬上限 512 键：仅淘汰非受保护的空仓卡
        if len(self._last_positions) > MAX_TRACKED_CARDS:
            for cid in list(self._last_positions.keys()):
                if len(self._last_positions) <= MAX_TRACKED_CARDS:
                    break
                if cid not in protected:
                    self._last_positions.pop(cid, None)

    async def flush_open_frames(self) -> int:
        """进程优雅退出时将内存中所有在途轮次最新浮盈/极值持久化至 DB（零报错冒泡）。"""
        if not self._initialized or not self._open_rounds:
            return 0
        now_ms = int(self._now_fn().timestamp() * 1000)
        flushed = 0
        for card_id, state in list(self._open_rounds.items()):
            frame = self._last_holding_frames.get(card_id)
            try:
                await self.repo.sync_open_round_state(
                    round_id=state.round_id,
                    last_avg_open_a=state.last_avg_open_a,
                    last_avg_open_b=state.last_avg_open_b,
                    last_notional_usdt=state.last_notional_usdt,
                    peak_notional_usdt=state.peak_notional_usdt,
                    last_unrealized_usdt=(
                        frame.unrealized_usdt if frame is not None else state.last_unrealized_usdt
                    ),
                    max_unrealized_usdt=state.max_unrealized_usdt,
                    min_unrealized_usdt=state.min_unrealized_usdt,
                    updated_at_ms=now_ms,
                )
                state.last_db_sync_ms = now_ms
                flushed += 1
            except Exception:  # noqa: BLE001 - 优雅退出永不阻断连接关闭链
                logger.warning("Astro 留档退出 flush 失败: card_id=%s", card_id, exc_info=True)
        return flushed
