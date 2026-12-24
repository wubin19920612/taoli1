"""半自动机会队列重构（P0-b）：不可变三表存储（semi_snapshots / semi_labels / semi_outcomes）与 MFE/MAE 后验追踪器。

核心工程不变量：
1. 零 .rollback()：USER_ACTION + semi_labels 走 SQLite 单语句 INSTEAD OF INSERT 视图触发器 `semi_user_label_tx`，
   彻底杜绝跨 await 事务撕裂与外键断裂；
2. ENTER / TIER_CHANGE / PRIMARY_SWITCH / CLOSE 同步直写 `semi_snapshots`；
   MATERIAL / SETTLE / NEG_SAMPLE 走 10s / 500 行有界批量缓冲队列；
3. 负样本修偏抽样：80% 边界抽样（0.20% <= V* < 0.45%）+ 20% 硬拒探索，每日上限 <= 200 条；
4. SemiOutcomeTracker 随 P0 同步上线：零新增网络请求，复用每 5s 内存行情，记录 {15, 60, 240, 480}m 的
   pnl_end / funding_realized / settled_n / mfe_pct / mfe_ts / mae_pct / mae_ts，内存上限 2000 且重启自恢复；
5. 所有内存容器严格有界并登记至 cache_census.py。
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import gzip
import json
import logging
from math import isfinite
from pathlib import Path
import time
from typing import Any, Sequence
from uuid import uuid4

import aiosqlite

from app.models.market import MarketSnapshot, MarketType
from app.services.semi_queue_valuator import PARAMS_HASH

logger = logging.getLogger(__name__)

OUTCOME_HORIZONS_MINUTES: tuple[int, ...] = (15, 60, 240, 480)
MAX_BATCH_BUFFER_ROWS = 500
BATCH_FLUSH_INTERVAL_SECONDS = 10.0
MAX_OUTCOME_TRACKERS = 2_000
MAX_DAILY_NEG_SAMPLES = 200
MAX_DAILY_BOUNDARY_NEG = 160  # 80% 边界抽样
MAX_DAILY_EXPLORE_NEG = 40    # 20% 硬拒探索

# 5 选 1 拒因枚举（与前端 UI 一致）
VALID_REJECT_REASONS: frozenset[str] = frozenset(
    {
        "SLIPPAGE_DEPTH",    # 滑点/深度虚
        "FUNDING_FLIP",      # 资费将反
        "CAP_RULE_TRAP",     # 封顶/规则坑
        "THIN_EDGE",         # 净利太薄
        "EXCH_RESTRICTED",   # 交易所受限
        "",
    }
)
VALID_LABELS: frozenset[str] = frozenset(
    {"APPROVE", "REJECT", "PREFER", "MUTE_WEAK_NEG", "JOURNAL_OPEN"}
)


def _sanitize_json_val(obj: Any) -> Any:
    """递归将非有限 float（NaN/±Inf）清洗为 None，避免 json.dumps(allow_nan=False) 抛错打断主循环。"""
    if isinstance(obj, float):
        return obj if isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize_json_val(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json_val(v) for v in obj]
    return obj


def _safe_json(obj: Any) -> str:
    return json.dumps(_sanitize_json_val(obj), ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _utc_day(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC).strftime("%Y-%m-%d")


@dataclass
class _BufferedSnapshot:
    ts_ms: int
    event: str
    group_key: str
    wave_id: str
    signal_id: str | None
    symbol: str
    tier: str
    family: str
    h_star: str
    v_star: float
    score: float
    primary_route_key: str
    params_hash: str
    features_json: str


@dataclass
class OutcomeTrackerItem:
    snapshot_id: int
    ts_ms: int
    symbol: str
    buy_exchange: str
    buy_market_type: str
    sell_exchange: str
    sell_market_type: str
    buy_raw_symbol: str | None
    sell_raw_symbol: str | None
    buy_hl_dex: str | None
    sell_hl_dex: str | None
    entry_open_spread_pct: float
    entry_cost_pct: float
    approx: int = 0
    done_horizons: set[int] = field(default_factory=set)
    # 累计已过结算点的实际资费现金流
    funding_realized: float = 0.0
    settled_n: int = 0
    last_buy_next_ms: int | None = None
    last_sell_next_ms: int | None = None
    # 越过结算点前缓存的当期费率（避免跨期后误用新一期预测费率错期入账）
    last_buy_rate_pct: float | None = None
    last_sell_rate_pct: float | None = None
    # 全程极值（相对于建仓时刻含资费与平仓成本的实时净收益）
    mfe_pct: float | None = None
    mfe_ts: int | None = None
    mae_pct: float | None = None
    mae_ts: int | None = None
    last_pnl_pct: float | None = None
    # 每个 horizon 独立追踪的极值（确保 15m 的 MFE 不会混入 60m 后才发生的行情）
    horizon_mfe: dict[int, tuple[float, int]] = field(default_factory=dict)
    horizon_mae: dict[int, tuple[float, int]] = field(default_factory=dict)


class SemiOutcomeTracker:
    """P0 同步上线的纯内存 MFE/MAE 后验追踪器（上限 2,000 条，零额外网络请求，支持重启恢复）。"""

    def __init__(
        self,
        db: aiosqlite.Connection,
        *,
        max_items: int = MAX_OUTCOME_TRACKERS,
        db_lock: asyncio.Lock | None = None,
    ) -> None:
        self.db = db
        self.max_items = max(16, int(max_items))
        self._items: OrderedDict[int, OutcomeTrackerItem] = OrderedDict()
        self._lock = db_lock if db_lock is not None else asyncio.Lock()

    @property
    def tracked_count(self) -> int:
        return len(self._items)

    def register(
        self,
        *,
        snapshot_id: int,
        ts_ms: int,
        symbol: str,
        buy_exchange: str,
        buy_market_type: str,
        sell_exchange: str,
        sell_market_type: str,
        buy_raw_symbol: str | None = None,
        sell_raw_symbol: str | None = None,
        buy_hl_dex: str | None = None,
        sell_hl_dex: str | None = None,
        entry_open_spread_pct: float,
        entry_cost_pct: float,
        approx: int = 0,
        done_horizons: set[int] | None = None,
    ) -> None:
        if snapshot_id in self._items:
            return
        while len(self._items) >= self.max_items:
            self._items.popitem(last=False)
        self._items[snapshot_id] = OutcomeTrackerItem(
            snapshot_id=snapshot_id,
            ts_ms=ts_ms,
            symbol=symbol.strip().upper(),
            buy_exchange=buy_exchange.strip().lower(),
            buy_market_type=buy_market_type.strip().lower(),
            sell_exchange=sell_exchange.strip().lower(),
            sell_market_type=sell_market_type.strip().lower(),
            buy_raw_symbol=buy_raw_symbol,
            sell_raw_symbol=sell_raw_symbol,
            buy_hl_dex=buy_hl_dex,
            sell_hl_dex=sell_hl_dex,
            entry_open_spread_pct=float(entry_open_spread_pct),
            entry_cost_pct=max(0.0, float(entry_cost_pct)),
            approx=int(approx),
            done_horizons=set(done_horizons or ()),
        )

    @staticmethod
    def _match_leg(
        by_sym: dict[str, list[MarketSnapshot]],
        *,
        symbol: str,
        exchange: str,
        market_type: str,
        raw_symbol: str | None,
        hl_dex: str | None,
    ) -> MarketSnapshot | None:
        rows = by_sym.get(symbol)
        if not rows:
            return None
        dex_norm = (hl_dex or "main").strip().lower() if exchange == "hyperliquid" else ""
        raw_up = (raw_symbol or "").strip().upper()
        best: MarketSnapshot | None = None
        for m in rows:
            if m.exchange.lower() != exchange or m.market_type.value != market_type:
                continue
            if raw_up and m.raw_symbol.upper() != raw_up:
                continue
            if exchange == "hyperliquid" and ((m.dex or "main").lower() != dex_norm):
                continue
            if best is None or m.timestamp > best.timestamp:
                best = m
        return best

    async def restore_pending_from_db(self, *, now_ms: int | None = None) -> int:
        """重启自恢复近 8h 内未写齐 4 个 horizon 的快照（标记 approx=1）。"""
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        cutoff = ts - (OUTCOME_HORIZONS_MINUTES[-1] * 60_000) - 300_000
        restored = 0
        async with self.db.execute(
            """
            SELECT s.id, s.ts_ms, s.symbol, s.features_json
            FROM semi_snapshots s
            WHERE s.ts_ms >= ?
              AND s.event IN ('ENTER', 'USER_ACTION', 'SETTLE')
            ORDER BY s.ts_ms DESC
            LIMIT ?
            """,
            (cutoff, self.max_items),
        ) as cur:
            snap_rows = await cur.fetchall()
        if not snap_rows:
            return 0
        snap_ids = [int(r["id"]) for r in snap_rows]
        done_by_id: dict[int, set[int]] = {}
        placeholders = ",".join("?" for _ in snap_ids)
        async with self.db.execute(
            f"SELECT snapshot_id, horizon_m FROM semi_outcomes WHERE snapshot_id IN ({placeholders})",
            snap_ids,
        ) as cur:
            for r in await cur.fetchall():
                done_by_id.setdefault(int(r["snapshot_id"]), set()).add(int(r["horizon_m"]))
        for r in snap_rows:
            sid = int(r["id"])
            done = done_by_id.get(sid, set())
            if len(done) >= len(OUTCOME_HORIZONS_MINUTES):
                continue
            try:
                feat = json.loads(r["features_json"]) if r["features_json"] else {}
            except Exception:  # noqa: BLE001
                continue
            route = feat.get("route") if isinstance(feat, dict) else None
            if not isinstance(route, dict):
                continue
            b_ex = str(route.get("buy_exchange") or "")
            s_ex = str(route.get("sell_exchange") or "")
            if not b_ex or not s_ex:
                continue
            entry_open = float(feat.get("open_exec_pct") or feat.get("open_spread_pct") or 0.0)
            entry_cost = float(feat.get("cost_pct") or 0.15)
            self.register(
                snapshot_id=sid,
                ts_ms=int(r["ts_ms"]),
                symbol=str(r["symbol"]),
                buy_exchange=b_ex,
                buy_market_type=str(route.get("buy_market_type") or "future"),
                sell_exchange=s_ex,
                sell_market_type=str(route.get("sell_market_type") or "future"),
                buy_raw_symbol=route.get("buy_raw_symbol"),
                sell_raw_symbol=route.get("sell_raw_symbol"),
                buy_hl_dex=route.get("buy_hl_dex"),
                sell_hl_dex=route.get("sell_hl_dex"),
                entry_open_spread_pct=entry_open,
                entry_cost_pct=entry_cost,
                approx=1,
                done_horizons=done,
            )
            restored += 1
        return restored

    async def on_markets_tick(
        self,
        markets: Sequence[MarketSnapshot],
        *,
        now_ms: int | None = None,
    ) -> int:
        """每 5s 复用内存行情更新在途样本的 MFE/MAE、跨结算实结资费，并将到期 horizon 批量落库。"""
        if not self._items:
            return 0
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        by_sym: dict[str, list[MarketSnapshot]] = {}
        tracked_syms = {it.symbol for it in self._items.values()}
        for m in markets:
            su = m.symbol.upper()
            if su in tracked_syms:
                by_sym.setdefault(su, []).append(m)

        to_write: list[tuple[Any, ...]] = []
        finished_ids: list[int] = []

        for sid, item in list(self._items.items()):
            b_mkt = self._match_leg(
                by_sym,
                symbol=item.symbol,
                exchange=item.buy_exchange,
                market_type=item.buy_market_type,
                raw_symbol=item.buy_raw_symbol,
                hl_dex=item.buy_hl_dex,
            )
            s_mkt = self._match_leg(
                by_sym,
                symbol=item.symbol,
                exchange=item.sell_exchange,
                market_type=item.sell_market_type,
                raw_symbol=item.sell_raw_symbol,
                hl_dex=item.sell_hl_dex,
            )
            # 跨结算检测：若 funding_next_time 向后推进，说明刚过一次真实结算点；优先用跨期前缓存的当期费率防错期
            for is_buy, mkt in ((True, b_mkt), (False, s_mkt)):
                if mkt is None or mkt.market_type != MarketType.FUTURE or mkt.funding_next_time is None:
                    continue
                nt_dt = mkt.funding_next_time
                nt_utc = nt_dt.replace(tzinfo=UTC) if nt_dt.tzinfo is None else nt_dt.astimezone(UTC)
                nt_ms = int(nt_utc.timestamp() * 1000)
                cur_rate = (
                    float(mkt.funding_rate_pct)
                    if (mkt.funding_rate_pct is not None and isfinite(mkt.funding_rate_pct))
                    else None
                )
                prev_nt = item.last_buy_next_ms if is_buy else item.last_sell_next_ms
                prev_rate = item.last_buy_rate_pct if is_buy else item.last_sell_rate_pct
                if prev_nt is not None and nt_ms > prev_nt + 60_000 and ts >= prev_nt - 30_000:
                    settled_rate = prev_rate if prev_rate is not None else (cur_rate if cur_rate is not None else 0.0)
                    item.funding_realized += (-settled_rate if is_buy else settled_rate)
                    item.settled_n += 1
                if is_buy:
                    item.last_buy_next_ms = nt_ms
                    if cur_rate is not None:
                        item.last_buy_rate_pct = cur_rate
                else:
                    item.last_sell_next_ms = nt_ms
                    if cur_rate is not None:
                        item.last_sell_rate_pct = cur_rate

            if (
                b_mkt is not None
                and s_mkt is not None
                and isfinite(b_mkt.bid)
                and isfinite(s_mkt.ask)
                and b_mkt.bid > 0
                and s_mkt.ask > 0
            ):
                # 实时平仓价差 close_spread = 2*(sell_ask - buy_bid)/(sell_ask + buy_bid)*100
                close_spread = 2.0 * (s_mkt.ask - b_mkt.bid) / (s_mkt.ask + b_mkt.bid) * 100.0
                # 实时总盈亏 = (入场开仓价差 - 当前平仓价差) + 已实结资费 - 入场往返摩擦成本
                live_pnl = (item.entry_open_spread_pct - close_spread) + item.funding_realized - item.entry_cost_pct
                if isfinite(live_pnl):
                    item.last_pnl_pct = live_pnl
                    if item.mfe_pct is None or live_pnl > item.mfe_pct:
                        item.mfe_pct = live_pnl
                        item.mfe_ts = ts
                    if item.mae_pct is None or live_pnl < item.mae_pct:
                        item.mae_pct = live_pnl
                        item.mae_ts = ts
                    for h_m in OUTCOME_HORIZONS_MINUTES:
                        if h_m in item.done_horizons:
                            continue
                        due_ms = item.ts_ms + h_m * 60_000
                        if ts <= due_ms + 30_000:
                            cur_mfe = item.horizon_mfe.get(h_m)
                            if cur_mfe is None or live_pnl > cur_mfe[0]:
                                item.horizon_mfe[h_m] = (live_pnl, ts)
                            cur_mae = item.horizon_mae.get(h_m)
                            if cur_mae is None or live_pnl < cur_mae[0]:
                                item.horizon_mae[h_m] = (live_pnl, ts)

            for h_m in OUTCOME_HORIZONS_MINUTES:
                if h_m in item.done_horizons:
                    continue
                due_ms = item.ts_ms + h_m * 60_000
                if ts >= due_ms:
                    late_s = max(0.0, (ts - due_ms) / 1000.0)
                    h_mfe = item.horizon_mfe.get(h_m)
                    h_mae = item.horizon_mae.get(h_m)
                    mfe_val = h_mfe[0] if h_mfe is not None else item.mfe_pct
                    mfe_t = h_mfe[1] if h_mfe is not None else item.mfe_ts
                    mae_val = h_mae[0] if h_mae is not None else item.mae_pct
                    mae_t = h_mae[1] if h_mae is not None else item.mae_ts
                    to_write.append(
                        (
                            sid,
                            h_m,
                            ts,
                            round(item.last_pnl_pct, 4) if item.last_pnl_pct is not None else None,
                            round(item.funding_realized, 4),
                            int(item.settled_n),
                            round(mfe_val, 4) if mfe_val is not None else None,
                            mfe_t,
                            round(mae_val, 4) if mae_val is not None else None,
                            mae_t,
                            int(item.approx),
                            round(late_s, 1),
                        )
                    )
                    item.done_horizons.add(h_m)

            if len(item.done_horizons) >= len(OUTCOME_HORIZONS_MINUTES):
                finished_ids.append(sid)

        written = 0
        if to_write:
            async with self._lock:
                await self.db.executemany(
                    """
                    INSERT OR IGNORE INTO semi_outcomes (
                      snapshot_id, horizon_m, recorded_at_ms, pnl_end,
                      funding_realized, settled_n, mfe_pct, mfe_ts,
                      mae_pct, mae_ts, approx, late_s
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    to_write,
                )
                await self.db.commit()
                written = len(to_write)
        for sid in finished_ids:
            self._items.pop(sid, None)
        return written


class SemiFeedbackStore:
    """不可变三表存储仓库：同步关键快照 + 10s/500 行批量缓冲 + 单语句原子打标 + 负样本抽样 + 冷归档。"""

    def __init__(self, db: aiosqlite.Connection, *, db_lock: asyncio.Lock | None = None) -> None:
        self.db = db
        self._write_lock = db_lock if db_lock is not None else asyncio.Lock()
        self._buffer: deque[_BufferedSnapshot] = deque(maxlen=MAX_BATCH_BUFFER_ROWS)
        self._last_flush_mono: float = time.monotonic()
        # 每日负样本修偏配额计数器：day_str -> [boundary_count, explore_count]
        self._neg_sample_counts: OrderedDict[str, list[int]] = OrderedDict()
        # 硬拒因内存计数器（供研判台 / 验收排查用，有界）
        self._reject_counters: OrderedDict[str, int] = OrderedDict()
        # group_key -> 最新落库 snapshot_id（便于交易日志与快速回溯）
        self._latest_snapshot_by_group: OrderedDict[str, int] = OrderedDict()
        self.outcome_tracker = SemiOutcomeTracker(db, db_lock=self._write_lock)

    def record_reject_reason(self, code: str) -> None:
        if not code:
            return
        self._reject_counters[code] = self._reject_counters.get(code, 0) + 1
        self._reject_counters.move_to_end(code)
        while len(self._reject_counters) > 64:
            self._reject_counters.popitem(last=False)

    def latest_snapshot_id_for_group(self, group_key: str) -> int | None:
        return self._latest_snapshot_by_group.get(group_key)

    def _remember_latest_snapshot(self, group_key: str, snapshot_id: int) -> None:
        while len(self._latest_snapshot_by_group) >= 512 and group_key not in self._latest_snapshot_by_group:
            self._latest_snapshot_by_group.popitem(last=False)
        self._latest_snapshot_by_group[group_key] = snapshot_id
        self._latest_snapshot_by_group.move_to_end(group_key)

    async def write_snapshot_sync(
        self,
        *,
        event: str,
        group_key: str,
        wave_id: str,
        signal_id: str | None,
        symbol: str,
        tier: str,
        family: str,
        h_star: str,
        v_star: float,
        score: float,
        primary_route_key: str,
        features: dict[str, Any],
        params_hash: str = PARAMS_HASH,
        register_outcome: bool = False,
        ts_ms: int | None = None,
    ) -> int:
        """同步直写关键快照（ENTER / TIER_CHANGE / PRIMARY_SWITCH / CLOSE）。"""
        ts = ts_ms if ts_ms is not None else int(time.time() * 1000)
        feat_str = _safe_json(features)
        async with self._write_lock:
            cur = await self.db.execute(
                """
                INSERT INTO semi_snapshots (
                  ts_ms, event, group_key, wave_id, signal_id, symbol, tier, family,
                  h_star, v_star, score, primary_route_key, params_hash, features_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    event,
                    group_key,
                    wave_id,
                    signal_id,
                    symbol.strip().upper(),
                    tier,
                    family,
                    h_star,
                    round(float(v_star), 4),
                    round(float(score), 2),
                    primary_route_key,
                    params_hash,
                    feat_str,
                ),
            )
            await self.db.commit()
            snap_id = int(cur.lastrowid or 0)
        if snap_id > 0:
            self._remember_latest_snapshot(group_key, snap_id)
            if register_outcome:
                self._maybe_register_outcome(snap_id, ts, symbol, features)
        return snap_id

    def _maybe_register_outcome(self, snap_id: int, ts_ms: int, symbol: str, features: dict[str, Any]) -> None:
        route = features.get("route")
        if not isinstance(route, dict):
            return
        b_ex = str(route.get("buy_exchange") or "")
        s_ex = str(route.get("sell_exchange") or "")
        if not b_ex or not s_ex:
            return
        entry_open = float(features.get("open_exec_pct") or features.get("open_spread_pct") or 0.0)
        entry_cost = float(features.get("cost_pct") or 0.15)
        self.outcome_tracker.register(
            snapshot_id=snap_id,
            ts_ms=ts_ms,
            symbol=symbol,
            buy_exchange=b_ex,
            buy_market_type=str(route.get("buy_market_type") or "future"),
            sell_exchange=s_ex,
            sell_market_type=str(route.get("sell_market_type") or "future"),
            buy_raw_symbol=route.get("buy_raw_symbol"),
            sell_raw_symbol=route.get("sell_raw_symbol"),
            buy_hl_dex=route.get("buy_hl_dex"),
            sell_hl_dex=route.get("sell_hl_dex"),
            entry_open_spread_pct=entry_open,
            entry_cost_pct=entry_cost,
        )

    def enqueue_buffered_snapshot(
        self,
        *,
        event: str,
        group_key: str,
        wave_id: str,
        signal_id: str | None,
        symbol: str,
        tier: str,
        family: str,
        h_star: str,
        v_star: float,
        score: float,
        primary_route_key: str,
        features: dict[str, Any],
        params_hash: str = PARAMS_HASH,
        neg_bucket: str | None = None,  # "boundary" | "explore" | None
        ts_ms: int | None = None,
    ) -> bool:
        """将 MATERIAL / SETTLE / NEG_SAMPLE 放入 10s/500 行批量缓冲（负样本严格执行日 <=200 抽样预算）。"""
        ts = ts_ms if ts_ms is not None else int(time.time() * 1000)
        if event == "NEG_SAMPLE":
            day = _utc_day(ts)
            counts = self._neg_sample_counts.get(day)
            if counts is None:
                counts = [0, 0]
                self._neg_sample_counts[day] = counts
                while len(self._neg_sample_counts) > 7:
                    self._neg_sample_counts.popitem(last=False)
            if (counts[0] + counts[1]) >= MAX_DAILY_NEG_SAMPLES:
                return False
            if neg_bucket == "explore":
                if counts[1] >= MAX_DAILY_EXPLORE_NEG:
                    return False
                counts[1] += 1
            else:
                if counts[0] >= MAX_DAILY_BOUNDARY_NEG:
                    return False
                counts[0] += 1

        self._buffer.append(
            _BufferedSnapshot(
                ts_ms=ts,
                event=event,
                group_key=group_key,
                wave_id=wave_id,
                signal_id=signal_id,
                symbol=symbol.strip().upper(),
                tier=tier,
                family=family,
                h_star=h_star,
                v_star=round(float(v_star), 4),
                score=round(float(score), 2),
                primary_route_key=primary_route_key,
                params_hash=params_hash,
                features_json=_safe_json(features),
            )
        )
        return True

    async def flush_buffer_if_due(self, *, force: bool = False) -> int:
        if not self._buffer:
            return 0
        now_m = time.monotonic()
        if (
            not force
            and len(self._buffer) < MAX_BATCH_BUFFER_ROWS
            and (now_m - self._last_flush_mono) < BATCH_FLUSH_INTERVAL_SECONDS
        ):
            return 0
        batch: list[_BufferedSnapshot] = []
        while self._buffer:
            batch.append(self._buffer.popleft())
        if not batch:
            return 0
        rows = [
            (
                b.ts_ms, b.event, b.group_key, b.wave_id, b.signal_id, b.symbol, b.tier,
                b.family, b.h_star, b.v_star, b.score, b.primary_route_key, b.params_hash, b.features_json,
            )
            for b in batch
        ]
        try:
            async with self._write_lock:
                await self.db.executemany(
                    """
                    INSERT INTO semi_snapshots (
                      ts_ms, event, group_key, wave_id, signal_id, symbol, tier, family,
                      h_star, v_star, score, primary_route_key, params_hash, features_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
                await self.db.commit()
        except Exception:  # noqa: BLE001 - 失败批次原序放回 buffer 队首防静默丢数
            for item in reversed(batch):
                if len(self._buffer) >= MAX_BATCH_BUFFER_ROWS:
                    break
                self._buffer.appendleft(item)
            logger.warning("semi_feedback_store flush_buffer_if_due failed, re-queued %d rows", len(batch), exc_info=True)
            return 0
        self._last_flush_mono = now_m
        return len(rows)

    async def record_user_label_atomic(
        self,
        *,
        group_key: str,
        wave_id: str,
        signal_id: str | None,
        symbol: str,
        tier: str,
        family: str,
        h_star: str,
        v_star: float,
        score: float,
        primary_route_key: str,
        features: dict[str, Any],
        source: str,
        label: str,
        weight: float = 1.0,
        reason: str = "",
        preferred_route_key: str | None = None,
        preferred_over: Sequence[str] | None = None,
        journal_id: str | None = None,
        label_lag_s: float | None = None,
        client_event_id: str | None = None,
        params_hash: str = PARAMS_HASH,
        ts_ms: int | None = None,
    ) -> tuple[int, int]:
        """单语句原子事务写入 USER_ACTION 快照 + semi_labels（彻底防外键断裂、零 rollback），支持 client_event_id 幂等去重并注册 MFE/MAE 追踪。"""
        label_u = label.strip().upper()
        if label_u not in VALID_LABELS:
            raise ValueError(f"Unsupported label: {label!r}")
        reason_u = reason.strip().upper()
        if reason_u and reason_u not in VALID_REJECT_REASONS:
            raise ValueError(f"Unsupported reject reason: {reason!r}")
        tier_norm = tier if tier in {"S", "J", "O", "DROPPED"} else "J"
        ts = ts_ms if ts_ms is not None else int(time.time() * 1000)
        client_ev_id = (client_event_id or "").strip() or uuid4().hex
        feat_str = _safe_json(features)
        pref_over_str = _safe_json(list(preferred_over)) if preferred_over else None

        async with self._write_lock:
            if client_event_id and client_event_id.strip():
                async with self.db.execute(
                    """
                    SELECT s.id AS snapshot_id, l.id AS label_id
                    FROM semi_snapshots s
                    JOIN semi_labels l ON l.snapshot_id = s.id
                    WHERE s.client_event_id = ?
                    ORDER BY l.id DESC
                    LIMIT 1
                    """,
                    (client_ev_id,),
                ) as cur_dup:
                    dup_row = await cur_dup.fetchone()
                if dup_row is not None:
                    return int(dup_row["snapshot_id"]), int(dup_row["label_id"])
            await self.db.execute(
                """
                INSERT INTO semi_user_label_tx (
                  ts_ms, group_key, wave_id, signal_id, symbol, tier, family, h_star,
                  v_star, score, primary_route_key, params_hash, features_json, client_event_id,
                  source, label, weight, reason, preferred_route_key, preferred_over_json,
                  journal_id, label_lag_s
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    group_key,
                    wave_id,
                    signal_id,
                    symbol.strip().upper(),
                    tier_norm,
                    family or "HYBRID",
                    h_star or "4h",
                    round(float(v_star), 4),
                    round(float(score), 2),
                    primary_route_key,
                    params_hash,
                    feat_str,
                    client_ev_id,
                    source.strip() or "web_2a",
                    label_u,
                    float(weight),
                    reason_u,
                    preferred_route_key,
                    pref_over_str,
                    journal_id,
                    round(float(label_lag_s), 1) if (label_lag_s is not None and isfinite(label_lag_s)) else None,
                ),
            )
            await self.db.commit()
            async with self.db.execute(
                """
                SELECT s.id AS snapshot_id, l.id AS label_id
                FROM semi_snapshots s
                JOIN semi_labels l ON l.snapshot_id = s.id
                WHERE s.client_event_id = ?
                ORDER BY l.id DESC
                LIMIT 1
                """,
                (client_ev_id,),
            ) as cur:
                row = await cur.fetchone()
        snap_id = int(row["snapshot_id"]) if row is not None else 0
        label_id = int(row["label_id"]) if row is not None else 0
        if snap_id > 0:
            self._remember_latest_snapshot(group_key, snap_id)
            self._maybe_register_outcome(snap_id, ts, symbol, features)
        return snap_id, label_id

    async def archive_and_prune_old_snapshots(
        self,
        *,
        archive_dir: Path | None = None,
        retention_days: int = 30,
        batch_limit: int = 2_000,
        now_ms: int | None = None,
    ) -> int:
        """每日低峰冷归档与分批清理：带标签 / journal / S 强信号永久保留，其余超 30 天导出 .jsonl.gz 后分批删除。"""
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        cutoff = ts - int(max(1, retention_days)) * 86_400_000
        async with self.db.execute(
            """
            SELECT s.*
            FROM semi_snapshots s
            WHERE s.ts_ms < ?
              AND s.tier != 'S'
              AND NOT EXISTS (SELECT 1 FROM semi_labels l WHERE l.snapshot_id = s.id)
            ORDER BY s.id ASC
            LIMIT ?
            """,
            (cutoff, int(batch_limit)),
        ) as cur:
            rows = await cur.fetchall()
        if not rows:
            return 0
        if archive_dir is not None:
            archive_dir.mkdir(parents=True, exist_ok=True)
            day_tag = _utc_day(ts)
            gz_path = archive_dir / f"semi_snapshots_{day_tag}.jsonl.gz"
            with gzip.open(gz_path, "at", encoding="utf-8") as fh:
                for r in rows:
                    fh.write(_safe_json(dict(r)) + "\n")
        ids = [int(r["id"]) for r in rows]
        placeholders = ",".join("?" for _ in ids)
        async with self._write_lock:
            await self.db.execute(
                f"DELETE FROM semi_outcomes WHERE snapshot_id IN ({placeholders})",
                ids,
            )
            await self.db.execute(
                f"DELETE FROM semi_snapshots WHERE id IN ({placeholders})",
                ids,
            )
            await self.db.commit()
        return len(ids)
