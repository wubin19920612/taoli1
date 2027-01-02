from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import unicodedata
from collections.abc import Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from urllib.parse import urlsplit

import aiosqlite

from app.db.database import isolated_write_transaction
from app.runtime.perf_flags import (
    alert_events_retention_days,
    db_retention_enabled,
    shadow_trades_retention_days,
)
from app.models.alert import AlertEvent, AlertRule
from app.models.account_connection import (
    AccountConnectionExchange,
    StoredAccountConnection,
)
from app.models.announcement import (
    AnnouncementAssetResearch,
    AnnouncementEventScheduleItem,
    AnnouncementKind,
    AnnouncementSettings,
    ExchangeAnnouncement,
)
from app.models.history import OpportunityHistoryRow
from app.models.index_component import (
    IndexComponent,
    IndexComponentAutoWatchItem,
    IndexComponentAutoWatchSettings,
    IndexComponentNotificationSettings,
    IndexComponentChange,
    IndexComponentSnapshot,
    IndexComponentTrendFollowup,
    IndexComponentWatchItem,
    index_watch_symbol,
)
from app.models.market import MarketType
from app.models.mobile import EqnNewsSettings
from app.models.opportunity import Opportunity, OpportunityType
from app.services.shadow_ledger import STRATEGY_VERSION
from app.models.astro_preadd import AstroPreaddSettings
from app.models.arb_sentinel import (
    ARB_SENTINEL_SETTINGS_KEY,
    ArbSentinelUpsertRequest,
    ArbSentinelWatchItem,
    ArbSentinelWatchStore,
    MAX_ARB_SENTINEL_SYMBOLS,
    RadarP0Mode,
    normalize_sentinel_symbol,
)
from app.models.position_liq_risk import (
    LIQ_RISK_CONFIG_SETTINGS_KEY,
    LiqRiskMonitorConfig,
)
from app.models.funding_arbitrage import FundingArbitrageSettings
from app.models.phone_alert import PhonePriceAlertEvent, PhonePriceAlertRule
from app.models.settings import (
    AlertMessageTemplateSettings,
    AstroAutomationSettings,
    AstroCardSettings,
    BigSpreadMute,
    BigSpreadMuteRoute,
    FloatingWatchPositionMutation,
    FloatingWatchMutation,
    FloatingWatchSettings,
    MAX_FLOATING_WATCH_HIDDEN_POSITIONS,
    MAX_FLOATING_WATCH_PAIRS,
    MAX_FLOATING_WATCH_SYMBOLS,
    MAX_TRIAGE_PINNED_ROUTES,
    RiskSettings,
    TRIAGE_PINNED_ROUTES_SETTINGS_KEY,
    TriagePinnedRoute,
    TriagePinnedRoutesSettings,
)

PERCENT_SCALE = 10_000
_DEFAULT_AUTO_VACUUM_MAX_DB_BYTES = 256 * 1024 * 1024
_TEMP_STORE_MODES = {0: "DEFAULT", 1: "FILE", 2: "MEMORY"}
logger = logging.getLogger(__name__)


async def _chunked_rowid_delete(
    db: aiosqlite.Connection,
    *,
    table: str,
    where_sql: str,
    params: Sequence[object],
    batch_size: int = 1000,
    sleep_seconds: float = 0.05,
    lock: asyncio.Lock | None = None,
    max_batches: int | None = None,
) -> int:
    """在连接既有写锁内执行 LIMIT 1000 分批 rowid 删除，批间让出事件循环 50ms。"""
    limit = max(1, int(batch_size))
    batch_cap = max(1, int(max_batches)) if max_batches is not None else None
    sql = (
        f"DELETE FROM {table} "
        f"WHERE rowid IN (SELECT rowid FROM {table} WHERE {where_sql} LIMIT ?)"
    )
    query_params = (*params, limit)
    total_deleted = 0
    batches_run = 0
    while True:
        if lock is not None:
            async with lock:
                cursor = await db.execute(sql, query_params)
                batch_deleted = cursor.rowcount if (cursor.rowcount is not None and cursor.rowcount > 0) else 0
                await db.commit()
        else:
            cursor = await db.execute(sql, query_params)
            batch_deleted = cursor.rowcount if (cursor.rowcount is not None and cursor.rowcount > 0) else 0
            await db.commit()
        total_deleted += batch_deleted
        batches_run += 1
        if batch_deleted < limit or (batch_cap is not None and batches_run >= batch_cap):
            break
        if sleep_seconds > 0:
            await asyncio.sleep(sleep_seconds)
    return total_deleted


async def maybe_incremental_vacuum(
    db: aiosqlite.Connection,
    *,
    max_pages: int = 500,
    lock: asyncio.Lock | None = None,
) -> bool:
    """当数据库 PRAGMA auto_vacuum == 2 (INCREMENTAL) 时，在既有写锁内轻量回收空闲页（禁止无锁 checkpoint 或在线全量 VACUUM）。"""
    if not db_retention_enabled():
        return False

    async def _run() -> bool:
        if db.in_transaction:
            return False
        async with db.execute("PRAGMA auto_vacuum") as cursor:
            row = await cursor.fetchone()
        mode = int(row[0]) if (row is not None and row[0] is not None) else 0
        if mode != 2 or db.in_transaction:
            return False
        pages = max(1, int(max_pages))
        async with db.execute(f"PRAGMA incremental_vacuum({pages})") as vac_cursor:
            await vac_cursor.fetchall()
        return True

    if lock is not None:
        async with lock:
            return await _run()
    return await _run()


class ShadowTradeRepository:
    """Dedicated shadow connection in production; one transaction per batch."""

    def __init__(self, db, *, lock: asyncio.Lock | None = None):
        self.db = db
        self.lock = lock if lock is not None else asyncio.Lock()

    async def save_batch(self, rows):
        values = [(r["id"], r["opportunity_id"], r["variant"], r["symbol"],
                   r["opened_at"], r["closed_at"], int(r["fake_flag"]),
                   json.dumps(r, separators=(",", ":"), allow_nan=False)) for r in rows]
        async with self.lock:
            # Releasing an outermost savepoint commits the whole batch; rollback
            # to it cannot discard writes that preceded this batch (memory tests
            # may share a connection). Production uses a dedicated connection.
            await self.db.execute("SAVEPOINT shadow_batch")
            try:
                await self.db.executemany("""
                    INSERT INTO shadow_trades
                    (id, opportunity_id, variant, symbol, opened_at, closed_at, fake_flag, payload)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET closed_at=excluded.closed_at, payload=excluded.payload
                """, values)
                await self.db.execute("RELEASE SAVEPOINT shadow_batch")
            except BaseException:
                await self.db.execute("ROLLBACK TO SAVEPOINT shadow_batch")
                await self.db.execute("RELEASE SAVEPOINT shadow_batch")
                raise

    async def restore(self, now):
        async with self.db.execute("SELECT payload FROM shadow_trades WHERE closed_at IS NULL") as cursor:
            rows = [json.loads(r["payload"]) for r in await cursor.fetchall()]
        retired = []
        current = []
        for row in rows:
            if row.get("strategy_version") == "shadow-v1":
                row.update(exit_reason="retired", closed_at=now.isoformat(), net_bps=None)
                retired.append(row)
            else:
                current.append(row)
        # Use the existing bounded transactional writer. Interrupted retirement
        # is idempotent: already committed rows are closed and retain their time.
        for offset in range(0, len(retired), 200):
            await self.save_batch(retired[offset:offset + 200])
        cutoff = (now - timedelta(minutes=10)).isoformat()
        async with self.db.execute("""SELECT opportunity_id, MAX(closed_at) AS closed_at
            FROM shadow_trades WHERE closed_at >= ?
            AND COALESCE(json_extract(payload, '$.exit_reason'), '') != 'retired'
            GROUP BY opportunity_id""", (cutoff,)) as cursor:
            cooldowns = {r["opportunity_id"]: datetime.fromisoformat(r["closed_at"]).timestamp()
                         for r in await cursor.fetchall()}
        return current, cooldowns

    async def list_trades(self, limit=100, status=None):
        where = " WHERE closed_at IS NULL" if status == "open" else " WHERE closed_at IS NOT NULL" if status == "closed" else ""
        async with self.db.execute(
            "SELECT payload FROM shadow_trades" + where + " ORDER BY opened_at DESC, id LIMIT ?", (limit,),
        ) as cursor:
            rows = [json.loads(r["payload"]) for r in await cursor.fetchall()]
        for row in rows:
            row.pop("tracking", None)
        return rows

    async def count_open(self):
        async with self.db.execute("SELECT COUNT(*) FROM shadow_trades WHERE closed_at IS NULL") as cursor:
            return (await cursor.fetchone())[0]

    async def closed_events(self, since, until, include_fake=False, strategy_version=STRATEGY_VERSION):
        # Statistics do not need recovery state or full market metadata. Project
        # only event fields rather than decoding every multi-kilobyte payload.
        fields = ("net_bps", "spread_bps", "slippage_bps", "fees_bps", "funding_bps",
                  "pair", "spread_tier", "liquidity", "routes", "executable", "strategy_version")
        projection = ", ".join(f"json_extract(payload, '$.{name}') AS {name}" for name in fields)
        query = f"SELECT id, symbol, closed_at, variant, fake_flag, {projection} FROM shadow_trades WHERE closed_at >= ? AND closed_at <= ?"
        query += " AND json_extract(payload, '$.strategy_version') = ?"
        query += " AND COALESCE(json_extract(payload, '$.exit_reason'), '') != 'retired'"
        if not include_fake:
            query += " AND fake_flag = 0"
        query += " ORDER BY closed_at, id"
        async with self.db.execute(query, (since.isoformat(), until.isoformat(), strategy_version)) as cursor:
            rows = [dict(r) for r in await cursor.fetchall()]
        for row in rows:
            row["fake_flag"] = bool(row["fake_flag"])
            row["executable"] = bool(row["executable"])
        return rows

    async def prune(
        self,
        now,
        retention_days: int | None = None,
        *,
        batch_size: int = 1000,
        sleep_seconds: float = 0.05,
        max_batches: int | None = None,
    ) -> int:
        if not db_retention_enabled():
            return 0
        eff_days = (
            shadow_trades_retention_days(14)
            if retention_days is None
            else max(1, int(retention_days))
        )
        cutoff_iso = (now - timedelta(days=eff_days)).isoformat()
        # 严格限制 closed_at IS NOT NULL AND closed_at < ?，100% 保护所有 OPEN（closed_at IS NULL）影子持仓
        return await _chunked_rowid_delete(
            self.db,
            table="shadow_trades",
            where_sql="closed_at IS NOT NULL AND closed_at < ?",
            params=(cutoff_iso,),
            batch_size=batch_size,
            sleep_seconds=sleep_seconds,
            lock=self.lock,
            max_batches=max_batches,
        )


RISK_LABEL_BITS = {
    "LOW_VOLUME": 1 << 0,
    "STALE_DATA": 1 << 1,
    "HUGE_SPREAD_VERIFY": 1 << 2,
    "WIDE_SPREAD": 1 << 3,
    "SAME_TICKER_RISK": 1 << 4,
    "FUNDING_AGAINST": 1 << 5,
    "MARK_INDEX_DEVIATION": 1 << 6,
    "MISSING_FUNDING": 1 << 7,
    "THIN_ORDER_BOOK": 1 << 8,
    "EDGE_AFTER_SLIPPAGE_TOO_SMALL": 1 << 9,
    "TRANSIENT_SIGNAL": 1 << 10,
    "MARKET_VALIDATION_BLOCKED": 1 << 11,
}
RISK_LABELS_BY_BIT = {value: key for key, value in RISK_LABEL_BITS.items()}


def _scale_percent(value: float | None) -> int | None:
    if value is None:
        return None
    return round(value * PERCENT_SCALE)


def _unscale_percent(value: int | None) -> float | None:
    if value is None:
        return None
    return value / PERCENT_SCALE


def _risk_label_mask(labels: list[str]) -> int:
    mask = 0
    for label in labels:
        mask |= RISK_LABEL_BITS.get(label, 0)
    return mask


def _risk_labels_from_mask(mask: int) -> list[str]:
    return [
        label
        for bit, label in sorted(RISK_LABELS_BY_BIT.items())
        if mask & bit
    ]


def _serialize_datetime(value) -> str | None:
    if value is None:
        return None
    return value.isoformat()


def _deserialize_datetime(value) -> str | None:
    return value


def _event_schedule_json(announcement: ExchangeAnnouncement) -> str:
    return json.dumps(
        [
            AnnouncementEventScheduleItem.model_validate(item).model_dump(mode="json", exclude_none=True)
            for item in announcement.event_schedule
        ],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _event_schedule_from_json(value: str | None) -> list[dict[str, object]]:
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict)]


def _asset_research_json(announcement: ExchangeAnnouncement) -> str:
    return json.dumps(
        [
            AnnouncementAssetResearch.model_validate(item).model_dump(
                mode="json",
                exclude_none=True,
            )
            for item in announcement.asset_research
        ],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _asset_research_from_json(value: str | None) -> list[dict[str, object]]:
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict)]


def _component_json(components: list[IndexComponent]) -> str:
    return json.dumps(
        [item.model_dump(mode="json", exclude_none=True) for item in components],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _components_from_json(value: str) -> list[IndexComponent]:
    parsed = json.loads(value)
    if not isinstance(parsed, list):
        return []
    return [
        IndexComponent.model_validate(item)
        for item in parsed
        if isinstance(item, dict)
    ]


class AlertRuleRepository:
    def __init__(self, db: aiosqlite.Connection):
        self.db = db

    async def create(self, rule: AlertRule) -> AlertRule:
        payload = rule.model_dump_json()
        await self.db.execute(
            "INSERT INTO alert_rules (id, payload) VALUES (?, ?)",
            (rule.id, payload),
        )
        await self.db.commit()
        return rule

    async def list(self) -> list[AlertRule]:
        cursor = await self.db.execute("SELECT payload FROM alert_rules ORDER BY created_at")
        rows = await cursor.fetchall()
        return [AlertRule.model_validate_json(row["payload"]) for row in rows]

    async def get(self, rule_id: str) -> AlertRule | None:
        cursor = await self.db.execute("SELECT payload FROM alert_rules WHERE id = ?", (rule_id,))
        row = await cursor.fetchone()
        if row is None:
            return None
        return AlertRule.model_validate_json(row["payload"])

    async def upsert(self, rule: AlertRule) -> AlertRule:
        payload = rule.model_dump_json()
        await self.db.execute(
            """
            INSERT INTO alert_rules (id, payload, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(id) DO UPDATE SET payload = excluded.payload, updated_at = CURRENT_TIMESTAMP
            """,
            (rule.id, payload),
        )
        await self.db.commit()
        return rule

    async def delete(self, rule_id: str) -> None:
        await self.db.execute("DELETE FROM alert_rules WHERE id = ?", (rule_id,))
        await self.db.commit()


class MobilePushRepository:
    _CREATE_TABLE = """
        CREATE TABLE IF NOT EXISTS mobile_push_devices (
            token_hash TEXT PRIMARY KEY NOT NULL, token TEXT NOT NULL,
            session_hash TEXT NOT NULL, kinds TEXT NOT NULL, threshold_pp REAL NOT NULL,
            created_at REAL NOT NULL, updated_at REAL NOT NULL, last_error TEXT
        )
    """
    _CURRENT_DEVICE = " WHERE token_hash=? AND session_hash=? AND updated_at=?"

    def __init__(self, db: aiosqlite.Connection, auth_db=None):
        self.db = db
        self.auth_db = auth_db or db
        self._ready = False
        self._lock = asyncio.Lock()
        self._pending_tokens: dict[str, str] = {}

    @staticmethod
    def _token_hash(token: str) -> str:
        return sha256(token.encode()).hexdigest()

    async def _ensure_schema(self):
        if self._ready:
            return
        async with self._lock:
            if self._ready:
                return
            await self.db.create_function("mobile_push_token", 1, self._pending_tokens.get)
            await self.db.execute("SAVEPOINT mobile_push_schema")
            try:
                await self.db.execute(self._CREATE_TABLE)
                columns = await self.db.execute_fetchall("PRAGMA table_info(mobile_push_devices)")
                if "token_hash" not in {column[1] for column in columns}:
                    await self.db.create_function("mobile_push_sha256", 1, self._token_hash)
                    await self.db.execute(
                        "ALTER TABLE mobile_push_devices RENAME TO mobile_push_devices_legacy"
                    )
                    await self.db.execute(self._CREATE_TABLE)
                    await self.db.execute("""
                        INSERT INTO mobile_push_devices (
                            token_hash, token, session_hash, kinds, threshold_pp,
                            created_at, updated_at, last_error
                        )
                        SELECT mobile_push_sha256(token), token, session_hash, kinds,
                               threshold_pp, created_at, updated_at, last_error
                        FROM mobile_push_devices_legacy
                    """)
                    await self.db.execute("DROP TABLE mobile_push_devices_legacy")
            except BaseException:
                await self.db.execute("ROLLBACK TO mobile_push_schema")
                raise
            finally:
                await self.db.execute("RELEASE mobile_push_schema")
            self._ready = True

    async def register(self, token, session_hash, kinds, threshold_pp):
        await self._ensure_schema()
        token_hash = self._token_hash(token)
        async with self._lock:
            now = datetime.now(UTC).timestamp()
            # Bind only the hash. SQLite obtains the device token inside the
            # statement, so driver debug logs and SQL traces omit the secret.
            self._pending_tokens[token_hash] = token
            try:
                await self.db.execute("""
                    INSERT INTO mobile_push_devices (
                        token_hash, token, session_hash, kinds, threshold_pp, created_at, updated_at
                    )
                    VALUES (?, mobile_push_token(?), ?, ?, ?, ?, ?)
                    ON CONFLICT(token_hash) DO UPDATE SET
                        session_hash=excluded.session_hash, kinds=excluded.kinds,
                        threshold_pp=excluded.threshold_pp, updated_at=excluded.updated_at,
                        last_error=NULL
                """, (token_hash, token_hash, session_hash, json.dumps(kinds), threshold_pp, now, now))
                await self.db.commit()
            finally:
                self._pending_tokens.pop(token_hash, None)

    async def remove(self, token, session_hash):
        await self._ensure_schema()
        await self.db.execute(
            "DELETE FROM mobile_push_devices WHERE token_hash=? AND session_hash=?",
            (self._token_hash(token), session_hash),
        )
        await self.db.commit()

    async def record_result(self, device, reason, invalid):
        await self._ensure_schema()
        # A slow FCM response can arrive after the phone registers a new session or preferences.
        match = (device["token_hash"], device["session_hash"], device["updated_at"])
        if invalid:
            await self.db.execute("DELETE FROM mobile_push_devices" + self._CURRENT_DEVICE, match)
        else:
            await self.db.execute(
                "UPDATE mobile_push_devices SET last_error=?" + self._CURRENT_DEVICE, (reason, *match)
            )
        await self.db.commit()

    async def get(self, token, session_hash):
        await self._ensure_schema()
        async with self.db.execute(
            "SELECT * FROM mobile_push_devices WHERE token_hash=? AND session_hash=?",
            (self._token_hash(token), session_hash),
        ) as cursor:
            return await cursor.fetchone()

    async def scan(self):
        await self._ensure_schema()
        rows = await self.db.execute_fetchall("SELECT * FROM mobile_push_devices")
        if not rows:
            return []
        sessions = await self.auth_db.execute_fetchall(
            "SELECT id_hash FROM auth_sessions WHERE revoked_at IS NULL AND expires_at>?",
            (datetime.now(UTC).timestamp(),),
        )
        active = {row[0] for row in sessions}
        expired = [
            (row["token_hash"], row["session_hash"], row["updated_at"])
            for row in rows if row["session_hash"] not in active
        ]
        if expired:
            await self.db.executemany("DELETE FROM mobile_push_devices" + self._CURRENT_DEVICE, expired)
            await self.db.commit()
        return [dict(r) | {"kinds": json.loads(r["kinds"])} for r in rows if r["session_hash"] in active]


class MobileOpsRepository:
    def __init__(self, db: aiosqlite.Connection):
        self.db = db

    async def runtime_switch(self):
        rows = await self.db.execute_fetchall(
            "SELECT enabled, changed_at, changed_by FROM mobile_ops_switch WHERE singleton = 1"
        )
        if not rows:
            return True, None, None
        enabled, changed_at, changed_by = rows[0]
        return enabled == 1, changed_at, changed_by

    async def change_runtime_switch(self, enabled, now, source, title, body) -> bool:
        # The predicate, persistence and audit insert execute as one SQLite statement.
        rows = await self.db.execute_fetchall(
            """INSERT INTO mobile_ops_switch_change(enabled, changed_at, changed_by, title, body)
               SELECT ?, ?, ?, ?, ?
               WHERE COALESCE((SELECT enabled FROM mobile_ops_switch WHERE singleton = 1), 1) <> ?
               RETURNING enabled""",
            (enabled, now, source, title, body, enabled),
        )
        await self.db.commit()
        return bool(rows)

    async def devices(self) -> list[dict]:
        rows = await self.db.execute_fetchall(
            "SELECT device_id, label, created_at FROM mobile_ops_devices "
            "WHERE revoked_at IS NULL ORDER BY created_at, device_id"
        )
        return [dict(row) for row in rows]

    async def add_device(self, device_id: str, public_key: str, label: str, now: float) -> bool:
        # One statement reserves the slot even when other processes bind concurrently.
        async with self.db.execute(
            "INSERT INTO mobile_ops_devices (device_id, public_key, label, created_at) "
            "SELECT ?, ?, ?, ? WHERE (SELECT COUNT(*) FROM mobile_ops_devices WHERE revoked_at IS NULL) < 3",
            (device_id, public_key, label, now),
        ) as cursor:
            added = cursor.rowcount == 1
        await self.db.commit()
        return added

    async def active_public_key(self, device_id: str) -> str | None:
        rows = await self.db.execute_fetchall(
            "SELECT public_key FROM mobile_ops_devices WHERE device_id = ? AND revoked_at IS NULL", (device_id,)
        )
        return rows[0][0] if rows else None

    async def revoke_device(self, device_id: str, now: float) -> bool:
        async with self.db.execute(
            "UPDATE mobile_ops_devices SET revoked_at = ? WHERE device_id = ? AND revoked_at IS NULL",
            (now, device_id),
        ) as cursor:
            revoked = cursor.rowcount == 1
        await self.db.commit()
        return revoked

    async def unlock_minutes(self) -> int:
        rows = await self.db.execute_fetchall("SELECT unlock_minutes FROM mobile_ops_settings WHERE singleton = 1")
        return rows[0][0]

    async def set_unlock_minutes(self, minutes: int) -> None:
        await self.db.execute("UPDATE mobile_ops_settings SET unlock_minutes = ? WHERE singleton = 1", (minutes,))
        await self.db.commit()

    async def draft_create_require_unlock(self) -> bool:
        """读取手机端建暂停卡是否需要二次验证（app_settings 零迁移，缺省 False）。"""
        rows = await self.db.execute_fetchall(
            "SELECT payload FROM app_settings WHERE key = ?",
            ("mobile_draft_create_require_unlock",),
        )
        if not rows:
            return False
        raw = rows[0][0]
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(parsed, dict):
            val = parsed.get("draft_create_require_unlock")
            if isinstance(val, bool):
                return val
        raise ValueError("mobile_draft_create_require_unlock payload invalid")

    async def set_draft_create_require_unlock(self, required: bool) -> None:
        """持久化手机端建暂停卡二次验证开关至 app_settings（零 DB 迁移）。"""
        payload = json.dumps({"draft_create_require_unlock": bool(required)})
        await self.db.execute(
            """
            INSERT INTO app_settings (key, payload)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET payload = excluded.payload
            """,
            ("mobile_draft_create_require_unlock", payload),
        )
        await self.db.commit()


class MobilePinsRepository:
    def __init__(self, db: aiosqlite.Connection):
        self.db = db

    async def list(self) -> dict[str, float]:
        rows = await self.db.execute_fetchall("SELECT card_id, pinned_at FROM mobile_card_pins")
        return dict(rows)

    async def pin(self, card_id: str) -> bool:
        from app.runtime.cache_epochs import mobile_pins_write_guard

        # Keep the capacity check and upsert atomic across concurrent writers.
        with mobile_pins_write_guard():
            async with self.db.execute(
                """
                INSERT INTO mobile_card_pins (card_id, pinned_at)
                SELECT :card_id, :now
                WHERE EXISTS (SELECT 1 FROM mobile_card_pins WHERE card_id = :card_id)
                   OR (SELECT COUNT(*) FROM mobile_card_pins) < 200
                ON CONFLICT(card_id) DO UPDATE SET pinned_at = excluded.pinned_at
                """,
                {"card_id": card_id, "now": time.time()},
            ) as cursor:
                changed = cursor.rowcount == 1
            await self.db.commit()
            return changed

    async def unpin(self, card_id: str) -> None:
        from app.runtime.cache_epochs import mobile_pins_write_guard

        with mobile_pins_write_guard():
            await self.db.execute("DELETE FROM mobile_card_pins WHERE card_id = ?", (card_id,))
            await self.db.commit()


class MobileAlertRepository:
    def __init__(self, db: aiosqlite.Connection):
        self.db = db

    async def record(self, *, kind, title, body, level, symbol=None, card_name=None):
        await self.db.execute(
            "INSERT INTO mobile_alert_events (created_at, kind, title, body, level, symbol, card_name)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (datetime.now(UTC).timestamp(), kind, title, body[:2000], level, symbol, card_name),
        )
        await self.db.commit()

    async def list(self, since: float, limit: int, *, group: str = "all"):
        news_alert_kinds = ("announcement", "eqn_news")
        sql = "SELECT * FROM mobile_alert_events WHERE created_at > ?"
        params = (since,)
        if group != "all":
            membership = "IN" if group == "news" else "NOT IN"
            sql += f" AND kind {membership} (?, ?)"
            params += news_alert_kinds
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        async with self.db.execute(sql, (*params, limit)) as cursor:
            return [dict(row) for row in await cursor.fetchall()]

    async def prune(
        self,
        now: datetime,
        *,
        retention_days: int | None = None,
        batch_size: int = 1000,
        sleep_seconds: float = 0.05,
        max_batches: int | None = None,
    ) -> int:
        if not db_retention_enabled():
            return 0
        eff_days = (
            alert_events_retention_days(30)
            if retention_days is None
            else max(1, int(retention_days))
        )
        cutoff = (now - timedelta(days=eff_days)).timestamp()
        return await _chunked_rowid_delete(
            self.db,
            table="mobile_alert_events",
            where_sql="created_at < ?",
            params=(cutoff,),
            batch_size=batch_size,
            sleep_seconds=sleep_seconds,
            max_batches=max_batches,
        )


class AlertEventRepository:
    def __init__(self, db: aiosqlite.Connection, *, db_lock: asyncio.Lock | None = None):
        self.db = db
        self._db_lock = db_lock

    async def create(self, event: AlertEvent) -> AlertEvent:
        async def _insert() -> None:
            await self.db.execute(
                """
                INSERT INTO alert_events (id, rule_id, opportunity_id, symbol, status, message, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.id,
                    event.rule_id,
                    event.opportunity_id,
                    event.symbol,
                    event.status,
                    event.message,
                    event.created_at.isoformat(),
                ),
            )
            await self.db.commit()

        if self._db_lock is not None:
            async with self._db_lock:
                await _insert()
        else:
            await _insert()
        return event

    async def list(self, limit: int = 100) -> list[AlertEvent]:
        cursor = await self.db.execute(
            "SELECT * FROM alert_events ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
        rows = await cursor.fetchall()
        return [
            AlertEvent(
                id=row["id"],
                rule_id=row["rule_id"],
                opportunity_id=row["opportunity_id"],
                symbol=row["symbol"],
                status=row["status"],
                message=row["message"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    async def prune(
        self,
        before: datetime,
        *,
        batch_size: int = 1000,
        sleep_seconds: float = 0.05,
        max_batches: int | None = None,
    ) -> int:
        if not db_retention_enabled():
            return 0
        return await _chunked_rowid_delete(
            self.db,
            table="alert_events",
            where_sql="created_at < ?",
            params=(before.isoformat(),),
            batch_size=batch_size,
            sleep_seconds=sleep_seconds,
            lock=self._db_lock,
            max_batches=max_batches,
        )


class PhonePriceAlertRuleRepository:
    def __init__(self, db: aiosqlite.Connection):
        self.db = db

    async def create(self, rule: PhonePriceAlertRule) -> PhonePriceAlertRule:
        payload = rule.model_dump_json()
        await self.db.execute(
            "INSERT INTO phone_price_alert_rules (id, payload) VALUES (?, ?)",
            (rule.id, payload),
        )
        await self.db.commit()
        return rule

    async def list(self) -> list[PhonePriceAlertRule]:
        cursor = await self.db.execute(
            "SELECT payload FROM phone_price_alert_rules ORDER BY created_at"
        )
        rows = await cursor.fetchall()
        return [PhonePriceAlertRule.model_validate_json(row["payload"]) for row in rows]

    async def get(self, rule_id: str) -> PhonePriceAlertRule | None:
        cursor = await self.db.execute(
            "SELECT payload FROM phone_price_alert_rules WHERE id = ?",
            (rule_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return PhonePriceAlertRule.model_validate_json(row["payload"])

    async def upsert(self, rule: PhonePriceAlertRule) -> PhonePriceAlertRule:
        payload = rule.model_dump_json()
        await self.db.execute(
            """
            INSERT INTO phone_price_alert_rules (id, payload, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(id) DO UPDATE SET payload = excluded.payload, updated_at = CURRENT_TIMESTAMP
            """,
            (rule.id, payload),
        )
        await self.db.commit()
        return rule

    async def delete(self, rule_id: str) -> None:
        await self.db.execute("DELETE FROM phone_price_alert_rules WHERE id = ?", (rule_id,))
        await self.db.commit()


class PhonePriceAlertEventRepository:
    def __init__(self, db: aiosqlite.Connection, *, db_lock: asyncio.Lock | None = None):
        self.db = db
        self._db_lock = db_lock

    async def create(self, event: PhonePriceAlertEvent) -> PhonePriceAlertEvent:
        async def _insert() -> None:
            await self.db.execute(
                """
                INSERT INTO phone_price_alert_events (
                  id, rule_id, symbol, exchange, market_type, price_field, condition,
                  target_price, observed_price, status, message, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.id,
                    event.rule_id,
                    event.symbol,
                    event.exchange,
                    event.market_type.value,
                    event.price_field.value,
                    event.condition.value,
                    event.target_price,
                    event.observed_price,
                    event.status,
                    event.message,
                    event.created_at.isoformat(),
                ),
            )
            await self.db.commit()

        if self._db_lock is not None:
            async with self._db_lock:
                await _insert()
        else:
            await _insert()
        return event

    async def list(self, limit: int = 100) -> list[PhonePriceAlertEvent]:
        cursor = await self.db.execute(
            "SELECT * FROM phone_price_alert_events ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
        rows = await cursor.fetchall()
        return [
            PhonePriceAlertEvent(
                id=row["id"],
                rule_id=row["rule_id"],
                symbol=row["symbol"],
                exchange=row["exchange"],
                market_type=MarketType(row["market_type"]),
                price_field=row["price_field"],
                condition=row["condition"],
                target_price=row["target_price"],
                observed_price=row["observed_price"],
                status=row["status"],
                message=row["message"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    async def prune(
        self,
        before: datetime,
        *,
        batch_size: int = 1000,
        sleep_seconds: float = 0.05,
        max_batches: int | None = None,
    ) -> int:
        if not db_retention_enabled():
            return 0
        return await _chunked_rowid_delete(
            self.db,
            table="phone_price_alert_events",
            where_sql="created_at < ?",
            params=(before.isoformat(),),
            batch_size=batch_size,
            sleep_seconds=sleep_seconds,
            lock=self._db_lock,
            max_batches=max_batches,
        )


class IndexComponentRepository:
    def __init__(self, db: aiosqlite.Connection):
        self.db = db

    async def record_index_prices(self, samples: list[tuple[str, str, datetime, float]]) -> None:
        if not samples:
            return
        await self.db.executemany(
            """INSERT OR IGNORE INTO index_component_price_samples
               (exchange, symbol, bucket_at, observed_at, index_price) VALUES (?, ?, ?, ?, ?)""",
            [(exchange, symbol, observed_at.replace(second=0, microsecond=0).isoformat(),
              observed_at.isoformat(), price)
             for exchange, symbol, observed_at, price in samples],
        )
        await self.db.commit()

    async def list_index_prices(
        self, exchange: str, symbol: str, since: datetime, until: datetime
    ) -> list[tuple[datetime, float]]:
        cursor = await self.db.execute(
            """SELECT observed_at, index_price FROM index_component_price_samples
               WHERE exchange = ? AND symbol = ? AND observed_at >= ? AND observed_at <= ?
               ORDER BY observed_at""",
            (exchange, index_watch_symbol(symbol), since.isoformat(), until.isoformat()),
        )
        return [(datetime.fromisoformat(row["observed_at"]), row["index_price"])
                for row in await cursor.fetchall()]

    async def prune_index_prices(self, before: datetime) -> None:
        await self.db.execute(
            "DELETE FROM index_component_price_samples WHERE observed_at < ?",
            (before.isoformat(),),
        )
        await self.db.execute(
            """DELETE FROM index_component_trend_followups
               WHERE status != 'pending' AND due_at < ?""",
            ((before - timedelta(days=7)).isoformat(),),
        )
        await self.db.commit()

    async def queue_trend_followup(
        self, change: IndexComponentChange, detected_at: datetime, baseline_price: float
    ) -> None:
        due_at = detected_at + timedelta(minutes=15)
        await self.db.execute(
            """INSERT INTO index_component_trend_followups
               (change_id, exchange, symbol, detected_at, due_at, baseline_price)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (change.id, change.exchange, index_watch_symbol(change.symbol),
             detected_at.isoformat(), due_at.isoformat(), baseline_price),
        )
        await self.db.commit()

    async def list_due_trend_followups(self, now: datetime) -> list[IndexComponentTrendFollowup]:
        cursor = await self.db.execute(
            """SELECT change_id, exchange, symbol, detected_at, due_at, baseline_price
               FROM index_component_trend_followups
               WHERE status = 'pending' AND due_at <= ?
               ORDER BY due_at LIMIT 100""",
            (now.isoformat(),),
        )
        return [IndexComponentTrendFollowup(
            change_id=row["change_id"], exchange=row["exchange"], symbol=row["symbol"],
            detected_at=datetime.fromisoformat(row["detected_at"]),
            due_at=datetime.fromisoformat(row["due_at"]), baseline_price=row["baseline_price"],
        ) for row in await cursor.fetchall()]

    async def finish_trend_followup(self, change_id: str, status: str) -> None:
        await self.db.execute(
            "UPDATE index_component_trend_followups SET status = ? WHERE change_id = ?",
            (status, change_id),
        )
        await self.db.commit()

    async def get_snapshot(self, exchange: str, symbol: str) -> IndexComponentSnapshot | None:
        cursor = await self.db.execute(
            """
            SELECT * FROM index_component_snapshots
            WHERE exchange = ? AND symbol = ?
            """,
            (exchange.strip().lower(), symbol.strip().upper()),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return self._snapshot_from_db(row)

    async def upsert_snapshot(self, snapshot: IndexComponentSnapshot) -> IndexComponentSnapshot:
        await self.db.execute(
            """
            INSERT INTO index_component_snapshots (
              exchange, symbol, component_hash, components_json, source, observed_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(exchange, symbol) DO UPDATE SET
              component_hash = excluded.component_hash,
              components_json = excluded.components_json,
              source = excluded.source,
              observed_at = excluded.observed_at,
              updated_at = CURRENT_TIMESTAMP
            """,
            (
                snapshot.exchange,
                snapshot.symbol,
                snapshot.component_hash,
                _component_json(snapshot.components),
                snapshot.source,
                snapshot.observed_at.isoformat(),
            ),
        )
        await self.db.commit()
        return snapshot

    async def create_change(
        self,
        *,
        baseline: IndexComponentSnapshot,
        current: IndexComponentSnapshot,
        added_components: list[IndexComponent],
        removed_components: list[IndexComponent],
        changed_components: list[IndexComponent],
        alert_status: str,
    ) -> IndexComponentChange:
        change = IndexComponentChange(
            exchange=current.exchange,
            symbol=current.symbol,
            old_hash=baseline.component_hash,
            new_hash=current.component_hash,
            old_components=baseline.components,
            new_components=current.components,
            added_components=added_components,
            removed_components=removed_components,
            changed_components=changed_components,
            source=current.source,
            alert_status=alert_status,
            created_at=current.observed_at,
        )
        await self.db.execute(
            """
            INSERT INTO index_component_changes (
              id, exchange, symbol, old_hash, new_hash,
              old_components_json, new_components_json,
              added_components_json, removed_components_json, changed_components_json,
              source, alert_status, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                change.id,
                change.exchange,
                change.symbol,
                change.old_hash,
                change.new_hash,
                _component_json(change.old_components),
                _component_json(change.new_components),
                _component_json(change.added_components),
                _component_json(change.removed_components),
                _component_json(change.changed_components),
                change.source,
                change.alert_status,
                change.created_at.isoformat(),
            ),
        )
        await self.db.commit()
        return change

    async def update_change_alert_status(self, change_id: str, alert_status: str) -> None:
        await self.db.execute(
            "UPDATE index_component_changes SET alert_status = ? WHERE id = ?",
            (alert_status, change_id),
        )
        await self.db.commit()

    async def list_snapshots_exact(
        self,
        symbols: Sequence[str],
    ) -> list[IndexComponentSnapshot]:
        normalized = list(dict.fromkeys(s.strip().upper() for s in symbols if s and s.strip()))
        if not normalized:
            return []
        placeholders = ",".join("?" for _ in normalized)
        cursor = await self.db.execute(
            f"""
            SELECT * FROM index_component_snapshots
            WHERE symbol IN ({placeholders})
            ORDER BY observed_at DESC
            """,
            normalized,
        )
        rows = await cursor.fetchall()
        return [self._snapshot_from_db(row) for row in rows]

    async def list_changes_exact(
        self,
        symbols: Sequence[str],
        *,
        since_iso: str,
        limit: int = 20,
    ) -> list[IndexComponentChange]:
        normalized = list(dict.fromkeys(s.strip().upper() for s in symbols if s and s.strip()))
        if not normalized:
            return []
        bounded_limit = max(1, min(int(limit), 100))
        placeholders = ",".join("?" for _ in normalized)
        cursor = await self.db.execute(
            f"""
            SELECT * FROM index_component_changes
            WHERE symbol IN ({placeholders}) AND created_at >= ?
            ORDER BY created_at DESC
            LIMIT ?
            """,
            [*normalized, since_iso, bounded_limit],
        )
        rows = await cursor.fetchall()
        return [self._change_from_db(row) for row in rows]

    async def list_changes(
        self,
        *,
        symbol: str | None = None,
        exchange: str | None = None,
        limit: int = 100,
    ) -> list[IndexComponentChange]:
        clauses: list[str] = []
        params: list[object] = []
        if symbol:
            clauses.append("symbol LIKE ?")
            params.append(f"%{symbol.strip().upper()}%")
        if exchange:
            clauses.append("exchange = ?")
            params.append(exchange.strip().lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        cursor = await self.db.execute(
            f"""
            SELECT * FROM index_component_changes
            {where}
            ORDER BY created_at DESC
            LIMIT ?
            """,
            params,
        )
        rows = await cursor.fetchall()
        return [self._change_from_db(row) for row in rows]

    async def list_snapshots(
        self,
        *,
        symbol: str | None = None,
        exchange: str | None = None,
        limit: int = 500,
    ) -> list[IndexComponentSnapshot]:
        clauses: list[str] = []
        params: list[object] = []
        if symbol:
            clauses.append("symbol LIKE ?")
            params.append(f"%{symbol.strip().upper()}%")
        if exchange:
            clauses.append("exchange = ?")
            params.append(exchange.strip().lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        cursor = await self.db.execute(
            f"""
            SELECT * FROM index_component_snapshots
            {where}
            ORDER BY observed_at DESC
            LIMIT ?
            """,
            params,
        )
        rows = await cursor.fetchall()
        return [self._snapshot_from_db(row) for row in rows]

    async def list_watch_items(self) -> list[IndexComponentWatchItem]:
        cursor = await self.db.execute(
            """
            SELECT * FROM index_component_watchlist
            ORDER BY created_at DESC
            """
        )
        rows = await cursor.fetchall()
        return [self._watch_item_from_db(row) for row in rows]

    async def create_watch_item(self, item: IndexComponentWatchItem) -> IndexComponentWatchItem:
        await self.db.execute(
            """
            INSERT INTO index_component_watchlist (id, symbol, note, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
              note = excluded.note
            """,
            (
                item.id,
                item.symbol,
                item.note,
                item.created_at.isoformat(),
            ),
        )
        await self.db.commit()
        return item

    async def delete_watch_item(self, item_id: str) -> None:
        await self.db.execute(
            "DELETE FROM index_component_watchlist WHERE id = ?",
            (item_id,),
        )
        await self.db.commit()

    async def list_auto_watch_items(self) -> list[IndexComponentAutoWatchItem]:
        cursor = await self.db.execute(
            "SELECT source, symbol FROM index_component_auto_watchlist ORDER BY symbol, source"
        )
        return [IndexComponentAutoWatchItem(**row) for row in await cursor.fetchall()]

    async def replace_auto_watch_source(self, source: str, symbols: set[str]) -> None:
        normalized = {index_watch_symbol(symbol) for symbol in symbols}
        cursor = await self.db.execute(
            "SELECT symbol FROM index_component_auto_watchlist WHERE source = ?", (source,)
        )
        current = {row["symbol"] for row in await cursor.fetchall()}
        if current == normalized:
            return
        await self.db.executemany(
            "DELETE FROM index_component_auto_watchlist WHERE source = ? AND symbol = ?",
            [(source, symbol) for symbol in current - normalized],
        )
        await self.db.executemany(
            "INSERT INTO index_component_auto_watchlist (source, symbol) VALUES (?, ?)",
            [(source, symbol) for symbol in normalized - current],
        )
        await self.db.commit()

    async def clear_auto_watch_items(self) -> None:
        await self.db.execute("DELETE FROM index_component_auto_watchlist")
        await self.db.commit()

    async def is_symbol_watched(self, symbol: str) -> bool:
        watched_items = await self.list_watch_items()
        auto_items = await self.list_auto_watch_items()
        normalized = index_watch_symbol(symbol)
        return any(
            index_watch_symbol(item.symbol) == normalized
            for item in [*watched_items, *auto_items]
        )

    def _snapshot_from_db(self, row: aiosqlite.Row) -> IndexComponentSnapshot:
        return IndexComponentSnapshot(
            exchange=row["exchange"],
            symbol=row["symbol"],
            component_hash=row["component_hash"],
            components=_components_from_json(row["components_json"]),
            source=row["source"],
            observed_at=row["observed_at"],
        )

    def _change_from_db(self, row: aiosqlite.Row) -> IndexComponentChange:
        return IndexComponentChange(
            id=row["id"],
            exchange=row["exchange"],
            symbol=row["symbol"],
            old_hash=row["old_hash"],
            new_hash=row["new_hash"],
            old_components=_components_from_json(row["old_components_json"]),
            new_components=_components_from_json(row["new_components_json"]),
            added_components=_components_from_json(row["added_components_json"]),
            removed_components=_components_from_json(row["removed_components_json"]),
            changed_components=_components_from_json(row["changed_components_json"]),
            source=row["source"],
            alert_status=row["alert_status"],
            created_at=row["created_at"],
        )

    def _watch_item_from_db(self, row: aiosqlite.Row) -> IndexComponentWatchItem:
        return IndexComponentWatchItem(
            id=row["id"],
            symbol=row["symbol"],
            note=row["note"],
            created_at=row["created_at"],
        )


class AnnouncementRepository:
    def __init__(self, db: aiosqlite.Connection):
        self.db = db

    async def find_cross_source_duplicate(
        self, announcement: ExchangeAnnouncement,
    ) -> ExchangeAnnouncement | None:
        def normalize_url(value: str | None) -> str:
            if not value:
                return ""
            try:
                parsed = urlsplit(value)
            except ValueError:
                return ""
            host = parsed.netloc.lower().removeprefix("www.")
            segments = parsed.path.rstrip("/").split("/")
            path = "/".join(
                segment for index, segment in enumerate(segments)
                if index == len(segments) - 1
                or not re.fullmatch(r"[a-z]{2}(-[a-z]{2,4})?", segment, re.IGNORECASE)
            )
            return host + path

        def normalize_title(value: str | None) -> str:
            return "".join(
                char for char in (value or "").lower()
                if not char.isspace() and not unicodedata.category(char).startswith("P")
            )

        url_key = normalize_url(announcement.url)
        titles = {normalize_title(announcement.title), normalize_title(announcement.title_zh)} - {""}
        published_at = announcement.published_at
        if published_at.tzinfo is None:
            published_at = published_at.replace(tzinfo=UTC)
        cursor = await self.db.execute(
            """
            SELECT * FROM exchange_announcements
            WHERE exchange = ? AND source != ?
              AND julianday(published_at) BETWEEN julianday(?) AND julianday(?)
            ORDER BY julianday(fetched_at), rowid
            """,
            (announcement.exchange, announcement.source,
             (published_at - timedelta(hours=6)).isoformat(),
             (published_at + timedelta(hours=6)).isoformat()),
        )
        for row in await cursor.fetchall():
            if (url_key and normalize_url(row["url"]) == url_key) or titles.intersection({
                normalize_title(row["title"]), normalize_title(row["title_zh"]),
            }):
                return self._announcement_from_db(row)
        return None

    async def create_if_new(self, announcement: ExchangeAnnouncement) -> ExchangeAnnouncement | None:
        cursor = await self.db.execute(
            """
            INSERT OR IGNORE INTO exchange_announcements (
              id, exchange, announcement_id, kind, title, url, source, category,
              symbols_json, market_type, event_time, event_schedule_json, summary,
              asset_research_json, published_at, fetched_at, alert_status, event_reminder_status,
              event_reminder_sent_at, title_zh, url_zh
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                announcement.id,
                announcement.exchange,
                announcement.announcement_id,
                announcement.kind.value,
                announcement.title,
                announcement.url,
                announcement.source,
                announcement.category,
                json.dumps(announcement.symbols, ensure_ascii=False, sort_keys=True),
                announcement.market_type,
                _serialize_datetime(announcement.event_time),
                _event_schedule_json(announcement),
                announcement.summary,
                _asset_research_json(announcement),
                announcement.published_at.isoformat(),
                announcement.fetched_at.isoformat(),
                announcement.alert_status,
                announcement.event_reminder_status,
                _serialize_datetime(announcement.event_reminder_sent_at),
                announcement.title_zh,
                announcement.url_zh,
            ),
        )
        await self.db.commit()
        if cursor.rowcount == 0:
            await self._enrich_existing_metadata(announcement)
            return None
        return announcement

    async def _enrich_existing_metadata(self, announcement: ExchangeAnnouncement) -> None:
        symbols_json = json.dumps(announcement.symbols, ensure_ascii=False, sort_keys=True)
        event_time = _serialize_datetime(announcement.event_time)
        event_schedule_json = _event_schedule_json(announcement)
        clear_unverified_bybit_time = (
            announcement.exchange == "bybit"
            and announcement.kind == AnnouncementKind.LISTING
            and event_time is None
            and announcement.event_reminder_status == "not_applicable"
        )
        await self.db.execute(
            """
            UPDATE exchange_announcements
            SET
              title_zh = COALESCE(?, title_zh),
              url_zh = COALESCE(?, url_zh),
              symbols_json = CASE WHEN ? != '[]' THEN ? ELSE symbols_json END,
              market_type = COALESCE(?, market_type),
              event_time = CASE WHEN ? THEN NULL ELSE COALESCE(?, event_time) END,
              event_schedule_json = CASE WHEN ? THEN ? WHEN ? != '[]' THEN ? ELSE event_schedule_json END,
              summary = CASE
                WHEN ? THEN ?
                WHEN ? IS NOT NULL AND (? IS NOT NULL OR ? != '[]' OR summary IS NULL) THEN ?
                ELSE summary
              END,
              asset_research_json = CASE
                WHEN ? != '[]' THEN ?
                ELSE asset_research_json
              END,
              event_reminder_status = CASE
                WHEN alert_status = 'duplicate' THEN 'not_applicable'
                WHEN ? AND event_reminder_status != 'sent' THEN 'not_applicable'
                WHEN ? IS NOT NULL AND ? = 'pending' AND event_reminder_status != 'sent' THEN 'pending'
                ELSE event_reminder_status
              END
            WHERE exchange = ? AND source = ? AND announcement_id = ?
            """,
            (
                announcement.title_zh,
                announcement.url_zh,
                symbols_json,
                symbols_json,
                announcement.market_type,
                clear_unverified_bybit_time,
                event_time,
                clear_unverified_bybit_time,
                event_schedule_json,
                event_schedule_json,
                event_schedule_json,
                clear_unverified_bybit_time,
                announcement.summary,
                announcement.summary,
                event_time,
                event_schedule_json,
                announcement.summary,
                _asset_research_json(announcement),
                _asset_research_json(announcement),
                clear_unverified_bybit_time,
                event_time,
                announcement.event_reminder_status,
                announcement.exchange,
                announcement.source,
                announcement.announcement_id,
            ),
        )
        await self.db.commit()

    async def update_alert_status(self, announcement_id: str, alert_status: str) -> None:
        await self.db.execute(
            "UPDATE exchange_announcements SET alert_status = ? WHERE id = ?",
            (alert_status, announcement_id),
        )
        await self.db.commit()

    async def get_by_identity(
        self,
        *,
        exchange: str,
        source: str,
        announcement_id: str,
    ) -> ExchangeAnnouncement | None:
        cursor = await self.db.execute(
            """
            SELECT * FROM exchange_announcements
            WHERE exchange = ? AND source = ? AND announcement_id = ?
            LIMIT 1
            """,
            (exchange.strip().lower(), source, announcement_id),
        )
        row = await cursor.fetchone()
        return self._announcement_from_db(row) if row is not None else None

    async def update_asset_research(
        self,
        announcement_id: str,
        asset_research: list[AnnouncementAssetResearch],
    ) -> None:
        await self.db.execute(
            "UPDATE exchange_announcements SET asset_research_json = ? WHERE id = ?",
            (
                json.dumps(
                    [
                        item.model_dump(mode="json", exclude_none=True)
                        for item in asset_research
                    ],
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                announcement_id,
            ),
        )
        await self.db.commit()

    async def update_event_reminder_status(
        self,
        announcement_id: str,
        event_reminder_status: str,
        *,
        sent_at: datetime | None = None,
    ) -> None:
        await self.db.execute(
            """
            UPDATE exchange_announcements
            SET event_reminder_status = ?, event_reminder_sent_at = ?
            WHERE id = ?
            """,
            (event_reminder_status, _serialize_datetime(sent_at), announcement_id),
        )
        await self.db.commit()

    async def has_any(self) -> bool:
        cursor = await self.db.execute("SELECT 1 FROM exchange_announcements LIMIT 1")
        row = await cursor.fetchone()
        return row is not None

    async def latest_published_at(self, *, exchange: str, source: str) -> datetime | None:
        cursor = await self.db.execute(
            """
            SELECT MAX(published_at) AS published_at
            FROM exchange_announcements
            WHERE exchange = ? AND source = ?
            """,
            (exchange.strip().lower(), source.strip().lower()),
        )
        row = await cursor.fetchone()
        value = row["published_at"] if row is not None else None
        if not value:
            return None
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)

    async def get_provider_state(self, key: str) -> dict[str, object] | None:
        cursor = await self.db.execute(
            "SELECT payload FROM announcement_provider_state WHERE key = ?",
            (key,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload"])
        return payload if isinstance(payload, dict) else None

    async def set_provider_state(self, key: str, payload: dict[str, object]) -> None:
        await self.db.execute(
            """
            INSERT INTO announcement_provider_state (key, payload, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET
              payload = excluded.payload,
              updated_at = CURRENT_TIMESTAMP
            """,
            (key, json.dumps(payload, ensure_ascii=False, sort_keys=True)),
        )
        await self.db.commit()

    async def list(
        self,
        *,
        exchange: str | None = None,
        kind: AnnouncementKind | str | None = None,
        limit: int = 100,
        demote_baseline: bool = False,
    ) -> list[ExchangeAnnouncement]:
        clauses: list[str] = ["alert_status != 'duplicate'"]
        params: list[object] = []
        if exchange:
            clauses.append("exchange = ?")
            params.append(exchange.strip().lower())
        if kind:
            kind_value = kind.value if isinstance(kind, AnnouncementKind) else str(kind)
            clauses.append("kind = ?")
            params.append(kind_value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        baseline_order = (
            "CASE WHEN category LIKE '%:baseline' THEN 1 ELSE 0 END, " if demote_baseline else ""
        )
        params.append(limit)
        cursor = await self.db.execute(
            f"""
            SELECT * FROM exchange_announcements
            {where}
            ORDER BY {baseline_order}published_at DESC, fetched_at DESC
            LIMIT ?
            """,
            params,
        )
        rows = await cursor.fetchall()
        return [self._announcement_from_db(row) for row in rows]

    async def list_recent_delistings(
        self,
        *,
        published_since: datetime,
        event_since: datetime,
        limit: int = 300,
    ) -> list[ExchangeAnnouncement]:
        """查询近一段窗口内或仍临近/刚过下架时间的全部下架公告（含跨源 duplicate 官网行以补全完整标的与精确下架时间）。"""
        pub_dt = published_since.replace(tzinfo=UTC) if published_since.tzinfo is None else published_since.astimezone(UTC)
        evt_dt = event_since.replace(tzinfo=UTC) if event_since.tzinfo is None else event_since.astimezone(UTC)
        cursor = await self.db.execute(
            """
            SELECT * FROM exchange_announcements
            WHERE kind = ?
              AND (
                julianday(published_at) >= julianday(?)
                OR (event_time IS NOT NULL AND julianday(event_time) >= julianday(?))
              )
            ORDER BY julianday(published_at) DESC, julianday(fetched_at) DESC
            LIMIT ?
            """,
            (
                AnnouncementKind.DELISTING.value,
                pub_dt.isoformat(),
                evt_dt.isoformat(),
                max(1, min(int(limit), 500)),
            ),
        )
        rows = await cursor.fetchall()
        return [self._announcement_from_db(row) for row in rows]

    async def list_recent_funding_rule_changes(
        self,
        *,
        published_since: datetime,
        limit: int = 150,
    ) -> list[ExchangeAnnouncement]:
        """查询近一段窗口内的非下架公告（用于资费周期/费率上限变更轻索引，30s 缓存防热路径查库）。"""
        pub_dt = published_since.replace(tzinfo=UTC) if published_since.tzinfo is None else published_since.astimezone(UTC)
        cursor = await self.db.execute(
            """
            SELECT * FROM exchange_announcements
            WHERE kind = ?
              AND julianday(published_at) >= julianday(?)
              AND (
                LOWER(title) LIKE '%funding%'
                OR LOWER(COALESCE(title_zh, '')) LIKE '%资金费%'
                OR LOWER(COALESCE(title_zh, '')) LIKE '%资费%'
              )
            ORDER BY julianday(published_at) DESC, julianday(fetched_at) DESC
            LIMIT ?
            """,
            (
                AnnouncementKind.OTHER.value,
                pub_dt.isoformat(),
                max(1, min(int(limit), 300)),
            ),
        )
        rows = await cursor.fetchall()
        return [self._announcement_from_db(row) for row in rows]

    async def list_recent_dividends(
        self,
        *,
        published_since: datetime,
        event_since: datetime | None = None,
        limit: int = 300,
    ) -> list[ExchangeAnnouncement]:
        """查询近一段窗口内的股票/ETF 派息、分红调整、除息、合股拆股公告（不限 kind，零 DB 迁移）。"""
        pub_dt = published_since.replace(tzinfo=UTC) if published_since.tzinfo is None else published_since.astimezone(UTC)
        evt_dt = (
            (event_since.replace(tzinfo=UTC) if event_since.tzinfo is None else event_since.astimezone(UTC))
            if event_since is not None
            else pub_dt
        )
        cursor = await self.db.execute(
            """
            SELECT * FROM exchange_announcements
            WHERE (
                julianday(published_at) >= julianday(?)
                OR (event_time IS NOT NULL AND julianday(event_time) >= julianday(?))
              )
              AND (
                LOWER(title) LIKE '%dividend%'
                OR LOWER(title) LIKE '%ex-dividend%'
                OR LOWER(title) LIKE '%excise distribution%'
                OR LOWER(title) LIKE '%cash distribution%'
                OR LOWER(title) LIKE '%special distribution%'
                OR LOWER(title) LIKE '%dividend distribution%'
                OR LOWER(title) LIKE '%capital gain%distribution%'
                OR LOWER(title) LIKE '%tokenstock%'
                OR LOWER(title) LIKE '%stock split%'
                OR LOWER(title) LIKE '%reverse split%'
                OR LOWER(title) LIKE '%share consolidation%'
                OR LOWER(title) LIKE '%stock consolidation%'
                OR LOWER(title || ' ' || COALESCE(title_zh, '')) LIKE '%派息%'
                OR LOWER(title || ' ' || COALESCE(title_zh, '')) LIKE '%分红%'
                OR LOWER(title || ' ' || COALESCE(title_zh, '')) LIKE '%除息%'
                OR LOWER(title || ' ' || COALESCE(title_zh, '')) LIKE '%股息%'
                OR LOWER(title || ' ' || COALESCE(title_zh, '')) LIKE '%红利分配%'
                OR LOWER(title || ' ' || COALESCE(title_zh, '')) LIKE '%收益分配%'
                OR LOWER(title || ' ' || COALESCE(title_zh, '')) LIKE '%份额合并%'
                OR LOWER(title || ' ' || COALESCE(title_zh, '')) LIKE '%拆股%'
                OR LOWER(title || ' ' || COALESCE(title_zh, '')) LIKE '%合股%'
                OR LOWER(title || ' ' || COALESCE(title_zh, '')) LIKE '%股票分割%'
              )
            ORDER BY julianday(published_at) DESC, julianday(fetched_at) DESC
            LIMIT ?
            """,
            (
                pub_dt.isoformat(),
                evt_dt.isoformat(),
                max(1, min(int(limit), 500)),
            ),
        )
        rows = await cursor.fetchall()
        return [self._announcement_from_db(row) for row in rows]

    async def list_due_event_reminders(
        self,
        *,
        exchanges: set[str],
        reminder_due_before: datetime,
        now: datetime,
        limit: int = 100,
    ) -> list[ExchangeAnnouncement]:
        if not exchanges:
            return []
        placeholders = ",".join("?" for _ in exchanges)
        params: list[object] = [
            now.isoformat(),
            reminder_due_before.isoformat(),
            *sorted(exchanges),
            limit,
        ]
        cursor = await self.db.execute(
            f"""
            SELECT * FROM exchange_announcements
            WHERE event_time IS NOT NULL
              AND event_time > ?
              AND event_time <= ?
              AND event_reminder_status = 'pending'
              AND alert_status != 'duplicate'
              AND kind IN ('listing', 'delisting')
              AND exchange IN ({placeholders})
            ORDER BY event_time ASC, published_at DESC
            LIMIT ?
            """,
            params,
        )
        rows = await cursor.fetchall()
        return [self._announcement_from_db(row) for row in rows]

    def _announcement_from_db(self, row: aiosqlite.Row) -> ExchangeAnnouncement:
        symbols = json.loads(row["symbols_json"]) if "symbols_json" in row.keys() else []
        if not isinstance(symbols, list):
            symbols = []
        return ExchangeAnnouncement(
            id=row["id"],
            exchange=row["exchange"],
            announcement_id=row["announcement_id"],
            kind=AnnouncementKind(row["kind"]),
            title=row["title"],
            url=row["url"],
            source=row["source"],
            title_zh=row["title_zh"] if "title_zh" in row.keys() else None,
            url_zh=row["url_zh"] if "url_zh" in row.keys() else None,
            category=row["category"],
            symbols=symbols,
            market_type=row["market_type"] if "market_type" in row.keys() else None,
            event_time=row["event_time"] if "event_time" in row.keys() else None,
            event_schedule=(
                _event_schedule_from_json(row["event_schedule_json"])
                if "event_schedule_json" in row.keys()
                else []
            ),
            summary=row["summary"] if "summary" in row.keys() else None,
            asset_research=(
                _asset_research_from_json(row["asset_research_json"])
                if "asset_research_json" in row.keys()
                else []
            ),
            published_at=row["published_at"],
            fetched_at=row["fetched_at"],
            alert_status=row["alert_status"],
            event_reminder_status=(
                row["event_reminder_status"] if "event_reminder_status" in row.keys() else "not_applicable"
            ),
            event_reminder_sent_at=(
                row["event_reminder_sent_at"] if "event_reminder_sent_at" in row.keys() else None
            ),
        )


class MobilePriceWatchRepository:
    """The worker and API may use separate connections to the same settings row."""

    def __init__(self, db: aiosqlite.Connection):
        self.db = db

    async def read(self) -> str | None:
        async with self.db.execute("SELECT payload FROM app_settings WHERE key='mobile_price_watch'") as cursor:
            row = await cursor.fetchone()
        return row["payload"] if row else None

    @asynccontextmanager
    async def replacing(self, previous: str | None, payload: str, events: list[dict]):
        """Commit the guarded write only after the caller has accepted the change."""
        async with isolated_write_transaction(self.db):
            yield await self._write(previous, payload, events)

    async def _write(self, previous: str | None, payload: str, events: list[dict]) -> bool:
        async with self.db.execute("""
            INSERT INTO app_settings(key, payload)
            SELECT 'mobile_price_watch', ? WHERE (SELECT payload FROM app_settings WHERE key='mobile_price_watch') IS ?
            ON CONFLICT(key) DO UPDATE SET payload=excluded.payload
        """, (payload, previous)) as cursor:
            if cursor.rowcount == 0:
                return False
        if events:
            await self.db.executemany("""
                INSERT INTO mobile_alert_events(created_at, title, body, symbol, kind, level)
                VALUES (:created_at, :title, :body, :symbol, 'price_watch', 'urgent')
            """, events)
        return True


class SettingsRepository:
    async def get_eqn_news_cursors(self) -> dict[str, int | None]:
        async with self.db.execute("SELECT payload FROM app_settings WHERE key='eqn_news'") as cursor:
            row = await cursor.fetchone()
        return json.loads(row["payload"]) if row else {}

    async def replace_eqn_news_cursors(
        self, previous: dict[str, int | None], updated: dict[str, int | None],
    ) -> bool:
        # The API and poller can use separate processes sharing this database.
        # Only commit progress for the subscription snapshot that produced it.
        cursor = await self.db.execute(
            """INSERT INTO app_settings (key, payload) VALUES ('eqn_news', ?)
               ON CONFLICT(key) DO UPDATE SET payload=excluded.payload
               WHERE app_settings.payload=?""",
            (json.dumps(updated), json.dumps(previous)),
        )
        await self.db.commit()
        return cursor.rowcount == 1

    async def set_eqn_news_settings(self, settings: EqnNewsSettings) -> None:
        while True:
            previous = await self.get_eqn_news_cursors()
            updated = {key: previous.get(key) for key in settings.channels}
            if await self.replace_eqn_news_cursors(previous, updated):
                return

    async def get_arb_mvp_default_max_position_usd(self) -> float:
        cursor = await self.db.execute(
            "SELECT payload FROM app_settings WHERE key = ?", ("arb_mvp_default_max_position_usd",)
        )
        row = await cursor.fetchone()
        return float(json.loads(row["payload"])) if row is not None else 100.0

    async def set_arb_mvp_default_max_position_usd(self, value: float) -> None:
        await self.db.execute(
            "INSERT INTO app_settings (key, payload) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET payload = excluded.payload",
            ("arb_mvp_default_max_position_usd", json.dumps(value, allow_nan=False)),
        )
        await self.db.commit()

    def __init__(self, db: aiosqlite.Connection):
        self.db = db
        self._floating_watch_lock = asyncio.Lock()
        # Share the risk read/modify/write lock across repositories on this connection.
        if not hasattr(db, "_risk_settings_lock"):
            db._risk_settings_lock = asyncio.Lock()
        self._risk_settings_lock = db._risk_settings_lock
        if not hasattr(db, "_arb_sentinel_lock"):
            db._arb_sentinel_lock = asyncio.Lock()
        self._arb_sentinel_lock = db._arb_sentinel_lock
        if not hasattr(db, "_liq_risk_config_lock"):
            db._liq_risk_config_lock = asyncio.Lock()
        self._liq_risk_config_lock = db._liq_risk_config_lock
        if not hasattr(db, "_triage_pinned_routes_lock"):
            db._triage_pinned_routes_lock = asyncio.Lock()
        self._triage_pinned_routes_lock = db._triage_pinned_routes_lock
        self._cached_risk_raw_payload: str | None = None
        self._cached_risk_settings: RiskSettings | None = None
        self._cached_alert_template_raw_payload: str | None = None
        self._cached_alert_template_settings: AlertMessageTemplateSettings | None = None
        self._cached_triage_pinned_raw_payload: str | None = None
        self._cached_triage_pinned_routes: list[TriagePinnedRoute] | None = None
        self._cached_funding_arb_raw_payload: str | None = None
        self._cached_funding_arb_settings: FundingArbitrageSettings | None = None
        for epoch_attr in ("_risk_epoch", "_triage_pinned_epoch", "_funding_arb_epoch", "_floating_watch_epoch"):
            if not hasattr(db, epoch_attr):
                setattr(db, epoch_attr, 0)

    @property
    def risk_epoch(self) -> int:
        return int(getattr(self.db, "_risk_epoch", 0))

    @property
    def triage_pinned_epoch(self) -> int:
        return int(getattr(self.db, "_triage_pinned_epoch", 0))

    @property
    def funding_arb_epoch(self) -> int:
        return int(getattr(self.db, "_funding_arb_epoch", 0))

    @property
    def floating_watch_epoch(self) -> int:
        return int(getattr(self.db, "_floating_watch_epoch", 0))

    def _bump_db_epoch(self, attr: str) -> None:
        setattr(self.db, attr, int(getattr(self.db, attr, 0)) + 1)

    async def get_index_component_notification_settings(self) -> IndexComponentNotificationSettings:
        cursor = await self.db.execute(
            "SELECT payload FROM app_settings WHERE key = ?", ("index_component_notifications",)
        )
        row = await cursor.fetchone()
        return (
            IndexComponentNotificationSettings.model_validate_json(row["payload"])
            if row is not None else IndexComponentNotificationSettings()
        )

    async def set_index_component_notification_settings(
        self, settings: IndexComponentNotificationSettings
    ) -> IndexComponentNotificationSettings:
        await self.db.execute(
            """INSERT INTO app_settings (key, payload) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET payload = excluded.payload""",
            ("index_component_notifications", settings.model_dump_json()),
        )
        await self.db.commit()
        return settings

    async def get_index_component_auto_watch_settings(self) -> IndexComponentAutoWatchSettings:
        cursor = await self.db.execute(
            "SELECT payload FROM app_settings WHERE key = ?", ("index_component_auto_watch",)
        )
        row = await cursor.fetchone()
        return (
            IndexComponentAutoWatchSettings.model_validate_json(row["payload"])
            if row is not None else IndexComponentAutoWatchSettings()
        )

    async def set_index_component_auto_watch_settings(
        self, settings: IndexComponentAutoWatchSettings
    ) -> IndexComponentAutoWatchSettings:
        await self.db.execute(
            """INSERT INTO app_settings (key, payload) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET payload = excluded.payload""",
            ("index_component_auto_watch", settings.model_dump_json()),
        )
        await self.db.commit()
        return settings

    async def get_floating_watch_settings(self) -> FloatingWatchSettings:
        cursor = await self.db.execute(
            "SELECT payload FROM app_settings WHERE key = ?",
            ("floating_watch",),
        )
        row = await cursor.fetchone()
        if row is None:
            return FloatingWatchSettings()
        return FloatingWatchSettings.model_validate(json.loads(row["payload"]))

    async def mutate_floating_watch_settings(
        self,
        mutation: FloatingWatchMutation,
    ) -> FloatingWatchSettings:
        async with self._floating_watch_lock:
            settings = await self.get_floating_watch_settings()
            symbols = list(settings.symbols)
            pair_ids = list(settings.pair_ids)
            target = symbols if mutation.item_type == "symbol" else pair_ids
            limit = (
                MAX_FLOATING_WATCH_SYMBOLS
                if mutation.item_type == "symbol"
                else MAX_FLOATING_WATCH_PAIRS
            )
            if mutation.action == "add" and mutation.value not in target:
                if len(target) >= limit:
                    item_label = "标的" if mutation.item_type == "symbol" else "交易对"
                    raise ValueError(f"浮窗最多关注 {limit} 个{item_label}")
                target.append(mutation.value)
            elif mutation.action == "remove":
                target[:] = [item for item in target if item != mutation.value]
            updated = FloatingWatchSettings(
                symbols=symbols,
                pair_ids=pair_ids,
                hidden_positions=settings.hidden_positions,
            )
            await self.db.execute(
                """
                INSERT INTO app_settings (key, payload)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET payload = excluded.payload
                """,
                ("floating_watch", updated.model_dump_json()),
            )
            await self.db.commit()
            self._bump_db_epoch("_floating_watch_epoch")
            return updated

    async def mutate_floating_watch_position_settings(
        self,
        mutation: FloatingWatchPositionMutation,
    ) -> FloatingWatchSettings:
        async with self._floating_watch_lock:
            settings = await self.get_floating_watch_settings()
            hidden_positions = list(settings.hidden_positions)
            if mutation.action == "add":
                hidden_positions = [
                    item for item in hidden_positions if item.id != mutation.position.id
                ]
                if len(hidden_positions) >= MAX_FLOATING_WATCH_HIDDEN_POSITIONS:
                    raise ValueError(
                        f"浮窗最多屏蔽 {MAX_FLOATING_WATCH_HIDDEN_POSITIONS} 个持仓身份"
                    )
                hidden_positions.append(mutation.position)
            else:
                hidden_positions = [
                    item for item in hidden_positions if item.id != mutation.position.id
                ]
            updated = settings.model_copy(update={"hidden_positions": hidden_positions})
            await self.db.execute(
                """
                INSERT INTO app_settings (key, payload)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET payload = excluded.payload
                """,
                ("floating_watch", updated.model_dump_json()),
            )
            await self.db.commit()
            self._bump_db_epoch("_floating_watch_epoch")
            return updated

    async def get_risk_settings(self, *, persist_cleanup: bool = True) -> RiskSettings:
        async with self._risk_settings_lock:
            return await self._get_risk_settings_unlocked(persist_cleanup=persist_cleanup)

    async def _get_risk_settings_unlocked(self, *, persist_cleanup: bool = True) -> RiskSettings:
        cursor = await self.db.execute("SELECT payload FROM app_settings WHERE key = ?", ("risk",))
        row = await cursor.fetchone()
        if row is None:
            self._cached_risk_raw_payload = None
            self._cached_risk_settings = None
            return RiskSettings()
        raw_payload = row["payload"]
        if (
            self._cached_risk_settings is not None
            and raw_payload == self._cached_risk_raw_payload
        ):
            from app.models import settings as settings_models

            mutes = self._cached_risk_settings.big_spread_alert_mutes
            if not mutes or all(
                item.is_active(settings_models.datetime.now(UTC)) for item in mutes
            ):
                return self._cached_risk_settings.model_copy(deep=True)
        payload = json.loads(raw_payload)
        settings = RiskSettings.model_validate(payload)
        if len(payload.get("big_spread_alert_mutes", [])) != len(settings.big_spread_alert_mutes):
            if persist_cleanup:
                return await self._save_risk_settings_unlocked(settings)
            return settings.model_copy(deep=True)
        self._cached_risk_raw_payload = raw_payload
        self._cached_risk_settings = settings
        return settings.model_copy(deep=True)

    async def set_risk_settings(self, settings: RiskSettings) -> RiskSettings:
        async with self._risk_settings_lock:
            payload = settings.model_dump()
            need_mutes = "big_spread_alert_mutes" not in settings.model_fields_set
            need_triage_ex = "triage_muted_exchanges" not in settings.model_fields_set
            if need_mutes or need_triage_ex:
                current = await self._get_risk_settings_unlocked()
                if need_mutes:
                    payload["big_spread_alert_mutes"] = current.big_spread_alert_mutes
                if need_triage_ex:
                    payload["triage_muted_exchanges"] = current.triage_muted_exchanges
            return await self._save_risk_settings_unlocked(RiskSettings.model_validate(payload))

    async def _save_risk_settings_unlocked(self, settings: RiskSettings) -> RiskSettings:
        from app.runtime.cache_epochs import bump_astro_cards_epoch, triage_signals_write_guard

        raw_payload = settings.model_dump_json()
        bump_astro_cards_epoch()
        with triage_signals_write_guard():
            try:
                async with isolated_write_transaction(self.db):
                    await self.db.execute(
                        """
                        INSERT INTO app_settings (key, payload)
                        VALUES (?, ?)
                        ON CONFLICT(key) DO UPDATE SET payload = excluded.payload
                        """,
                        ("risk", raw_payload),
                    )
                self._cached_risk_raw_payload = raw_payload
                self._cached_risk_settings = settings.model_copy(deep=True)
                self._bump_db_epoch("_risk_epoch")
                return settings.model_copy(deep=True)
            finally:
                bump_astro_cards_epoch()

    async def mutate_big_spread_mutes(
        self, route: BigSpreadMuteRoute, *, mute: BigSpreadMute | None = None,
    ) -> list[BigSpreadMute]:
        mutes, _ = await self.mutate_big_spread_mutes_atomic(route, mute=mute)
        return mutes

    async def mutate_big_spread_mutes_atomic(
        self,
        route: BigSpreadMuteRoute,
        *,
        mute: BigSpreadMute | None = None,
        dedupe_reverse_bidirectional: bool = False,
        dedupe_reverse_unidirectional: bool = False,
    ) -> tuple[list[BigSpreadMute], bool]:
        """持锁原子增删屏蔽/黑名单条目，返回 (最新生效列表, 是否移除了既有匹配项)。"""
        async with self._risk_settings_lock:
            settings = await self._get_risk_settings_unlocked()
            rev_key = (
                (route.symbol, route.sell_exchange, route.buy_exchange)
                if (
                    dedupe_reverse_bidirectional
                    and route.buy_exchange != route.sell_exchange
                )
                else None
            )
            mutes: list[BigSpreadMute] = []
            removed = False
            for item in settings.big_spread_alert_mutes:
                if item.route_key == route.route_key:
                    removed = True
                    continue
                if (
                    rev_key is not None
                    and (
                        item.both_directions
                        or (mute is not None and mute.both_directions)
                        or dedupe_reverse_unidirectional
                    )
                    and item.route_key == rev_key
                ):
                    removed = True
                    continue
                mutes.append(item)
            if mute is not None:
                mutes.append(mute)
            payload = settings.model_dump()
            payload["big_spread_alert_mutes"] = mutes
            updated = RiskSettings.model_validate(payload)
            saved = await self._save_risk_settings_unlocked(updated)
            return saved.big_spread_alert_mutes, removed

    async def mutate_triage_muted_exchanges_atomic(
        self,
        exchange: str,
        *,
        add: bool,
    ) -> tuple[RiskSettings, bool]:
        """持锁原子增删半自动研判交易所黑名单，返回 (最新 RiskSettings, 是否实际变更/移除)。"""
        ex = exchange.strip().lower()
        async with self._risk_settings_lock:
            settings = await self._get_risk_settings_unlocked()
            current = list(settings.triage_muted_exchanges)
            existed = ex in current
            if add:
                next_list = current if existed else [*current, ex]
                changed = not existed
            else:
                next_list = [item for item in current if item != ex]
                changed = existed
            payload = settings.model_dump()
            payload["triage_muted_exchanges"] = next_list
            updated = RiskSettings.model_validate(payload)
            saved = await self._save_risk_settings_unlocked(updated)
            return saved, changed

    async def mutate_triage_disfavored_exchanges_atomic(
        self,
        exchange: str,
        *,
        add: bool,
    ) -> tuple[RiskSettings, bool]:
        """持锁原子增删半自动研判「不常用交易所 (disfavored)」两级偏好，返回 (最新 RiskSettings, 是否变更)。"""
        ex = exchange.strip().lower()
        async with self._risk_settings_lock:
            settings = await self._get_risk_settings_unlocked()
            current = list(settings.triage_disfavored_exchanges)
            existed = ex in current
            if add:
                next_list = current if existed else [*current, ex]
                changed = not existed
            else:
                next_list = [item for item in current if item != ex]
                changed = existed
            payload = settings.model_dump()
            payload["triage_disfavored_exchanges"] = next_list
            updated = RiskSettings.model_validate(payload)
            saved = await self._save_risk_settings_unlocked(updated)
            return saved, changed

    async def mutate_triage_watched_symbols_atomic(
        self,
        symbol: str,
        *,
        add: bool,
    ) -> tuple[RiskSettings, bool]:
        """持锁原子增删半自动研判「⭐关注单币」名单（J 层关注币享 S 级推送），返回 (最新 RiskSettings, 是否变更)。"""
        sym = symbol.strip().upper()
        async with self._risk_settings_lock:
            settings = await self._get_risk_settings_unlocked()
            current = list(settings.triage_watched_symbols)
            existed = sym in current
            if add:
                next_list = current if existed else [*current, sym]
                changed = not existed
            else:
                next_list = [item for item in current if item != sym]
                changed = existed
            payload = settings.model_dump()
            payload["triage_watched_symbols"] = next_list
            updated = RiskSettings.model_validate(payload)
            saved = await self._save_risk_settings_unlocked(updated)
            return saved, changed

    async def _get_triage_pinned_routes_unlocked(self) -> list[TriagePinnedRoute]:
        cursor = await self.db.execute(
            "SELECT payload FROM app_settings WHERE key = ?",
            (TRIAGE_PINNED_ROUTES_SETTINGS_KEY,),
        )
        row = await cursor.fetchone()
        if row is None:
            self._cached_triage_pinned_raw_payload = None
            self._cached_triage_pinned_routes = None
            return []
        raw_payload = row["payload"]
        if (
            self._cached_triage_pinned_routes is not None
            and raw_payload == self._cached_triage_pinned_raw_payload
        ):
            return [item.model_copy(deep=True) for item in self._cached_triage_pinned_routes]
        parsed = TriagePinnedRoutesSettings.model_validate(json.loads(raw_payload))
        self._cached_triage_pinned_raw_payload = raw_payload
        self._cached_triage_pinned_routes = parsed.routes
        return [item.model_copy(deep=True) for item in parsed.routes]

    async def get_triage_pinned_routes(self) -> list[TriagePinnedRoute]:
        """读取研判队列云端固定交易对列表（app_settings 零 DB 迁移 + 原文缓存防高频反序列化）。"""
        return await self._get_triage_pinned_routes_unlocked()

    async def mutate_triage_pinned_routes_atomic(
        self,
        *,
        route: TriagePinnedRoute | None = None,
        route_key: str | None = None,
        pinned: bool,
    ) -> tuple[list[TriagePinnedRoute], bool]:
        """持锁原子固定/取消固定交易对（幂等去重、上限 50 条、最新固定排最前）。"""
        target_key = route.route_key if route is not None else (route_key or "").strip()
        if not target_key:
            raise ValueError("缺少有效 route_key")
        async with self._triage_pinned_routes_lock:
            current = await self._get_triage_pinned_routes_unlocked()
            existed = any(item.route_key == target_key for item in current)
            if pinned:
                if route is None:
                    raise ValueError("固定交易对缺少完整路线信息")
                if existed:
                    return current, False
                if len(current) >= MAX_TRIAGE_PINNED_ROUTES:
                    raise ValueError(f"固定交易对最多 {MAX_TRIAGE_PINNED_ROUTES} 条，请先取消部分固定条目")
                next_routes = [route, *current]
                changed = True
            else:
                if not existed:
                    return current, False
                next_routes = [item for item in current if item.route_key != target_key]
                changed = True
            from app.runtime.cache_epochs import triage_signals_write_guard

            settings = TriagePinnedRoutesSettings(routes=next_routes)
            raw_payload = settings.model_dump_json()
            with triage_signals_write_guard():
                async with isolated_write_transaction(self.db):
                    await self.db.execute(
                        """
                        INSERT INTO app_settings (key, payload)
                        VALUES (?, ?)
                        ON CONFLICT(key) DO UPDATE SET payload = excluded.payload
                        """,
                        (TRIAGE_PINNED_ROUTES_SETTINGS_KEY, raw_payload),
                    )
                self._cached_triage_pinned_raw_payload = raw_payload
                self._cached_triage_pinned_routes = settings.routes
                self._bump_db_epoch("_triage_pinned_epoch")
            return [item.model_copy(deep=True) for item in settings.routes], changed

    async def get_alert_message_template(self) -> AlertMessageTemplateSettings:
        cursor = await self.db.execute(
            "SELECT payload FROM app_settings WHERE key = ?",
            ("alert_message_template",),
        )
        row = await cursor.fetchone()
        if row is None:
            self._cached_alert_template_raw_payload = None
            self._cached_alert_template_settings = None
            return AlertMessageTemplateSettings()
        raw_payload = row["payload"]
        if (
            self._cached_alert_template_settings is not None
            and raw_payload == self._cached_alert_template_raw_payload
        ):
            return self._cached_alert_template_settings.model_copy(deep=True)
        settings = AlertMessageTemplateSettings.model_validate(json.loads(raw_payload))
        self._cached_alert_template_raw_payload = raw_payload
        self._cached_alert_template_settings = settings
        return settings.model_copy(deep=True)

    async def set_alert_message_template(
        self,
        settings: AlertMessageTemplateSettings,
    ) -> AlertMessageTemplateSettings:
        raw_payload = settings.model_dump_json()
        await self.db.execute(
            """
            INSERT INTO app_settings (key, payload)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET payload = excluded.payload
            """,
            ("alert_message_template", raw_payload),
        )
        await self.db.commit()
        self._cached_alert_template_raw_payload = raw_payload
        self._cached_alert_template_settings = settings.model_copy(deep=True)
        return settings.model_copy(deep=True)

    async def get_astro_card_settings(self) -> AstroCardSettings:
        settings = await self.find_astro_card_settings()
        return settings or AstroCardSettings()

    async def find_astro_card_settings(self) -> AstroCardSettings | None:
        cursor = await self.db.execute(
            "SELECT payload FROM app_settings WHERE key = ?",
            ("astro_card",),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return AstroCardSettings.model_validate(json.loads(row["payload"]))

    async def set_astro_card_settings(
        self,
        settings: AstroCardSettings,
    ) -> AstroCardSettings:
        await self.db.execute(
            """
            INSERT INTO app_settings (key, payload)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET payload = excluded.payload
            """,
            ("astro_card", settings.model_dump_json()),
        )
        await self.db.commit()
        return settings

    async def get_astro_automation_settings(self) -> AstroAutomationSettings:
        settings = await self.find_astro_automation_settings()
        return settings or AstroAutomationSettings()

    async def find_astro_automation_settings(self) -> AstroAutomationSettings | None:
        cursor = await self.db.execute(
            "SELECT payload FROM app_settings WHERE key = ?",
            ("astro_automation",),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return AstroAutomationSettings.model_validate(json.loads(row["payload"]))

    async def set_astro_automation_settings(
        self,
        settings: AstroAutomationSettings,
    ) -> AstroAutomationSettings:
        await self.db.execute(
            """
            INSERT INTO app_settings (key, payload)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET payload = excluded.payload
            """,
            ("astro_automation", settings.model_dump_json()),
        )
        await self.db.commit()
        return settings


    async def get_funding_arbitrage_settings(self) -> FundingArbitrageSettings:
        cursor = await self.db.execute(
            "SELECT payload FROM app_settings WHERE key = ?",
            ("funding_arbitrage",),
        )
        row = await cursor.fetchone()
        if row is None:
            self._cached_funding_arb_raw_payload = None
            self._cached_funding_arb_settings = None
            return FundingArbitrageSettings()
        raw_payload = row["payload"]
        if (
            self._cached_funding_arb_settings is not None
            and raw_payload == self._cached_funding_arb_raw_payload
        ):
            return self._cached_funding_arb_settings.model_copy(deep=True)
        parsed = FundingArbitrageSettings.model_validate(json.loads(raw_payload))
        self._cached_funding_arb_raw_payload = raw_payload
        self._cached_funding_arb_settings = parsed
        return parsed.model_copy(deep=True)

    async def set_funding_arbitrage_settings(
        self,
        settings: FundingArbitrageSettings,
    ) -> FundingArbitrageSettings:
        raw_payload = settings.model_dump_json()
        await self.db.execute(
            """
            INSERT INTO app_settings (key, payload)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET payload = excluded.payload
            """,
            ("funding_arbitrage", raw_payload),
        )
        await self.db.commit()
        self._cached_funding_arb_raw_payload = raw_payload
        self._cached_funding_arb_settings = settings.model_copy(deep=True)
        self._bump_db_epoch("_funding_arb_epoch")
        return settings

    async def get_astro_preadd_settings(self) -> AstroPreaddSettings:
        cursor = await self.db.execute(
            "SELECT payload FROM app_settings WHERE key = ?", ("astro_preadd",)
        )
        row = await cursor.fetchone()
        return AstroPreaddSettings.model_validate_json(row["payload"]) if row else AstroPreaddSettings()

    async def set_astro_preadd_settings(self, settings: AstroPreaddSettings) -> AstroPreaddSettings:
        await self.db.execute(
            """
            INSERT INTO app_settings (key, payload) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET payload = excluded.payload
            """,
            ("astro_preadd", settings.model_dump_json()),
        )
        await self.db.commit()
        return settings


    async def get_announcement_settings(self) -> AnnouncementSettings:
        cursor = await self.db.execute(
            "SELECT payload FROM app_settings WHERE key = ?",
            ("announcements",),
        )
        row = await cursor.fetchone()
        if row is None:
            return AnnouncementSettings()
        payload = json.loads(row["payload"])
        settings = AnnouncementSettings.model_validate(payload)
        if "exchange_catalog_version" not in payload or settings.exchange_catalog_version < 2:
            settings = settings.model_copy(update={
                "record_exchanges": list(dict.fromkeys([
                    *settings.record_exchanges, "upbit", "bithumb", "mexc", "aster",
                ])),
                "exchange_catalog_version": 2,
            })
            # Compare-and-swap: simultaneous polling/settings reads must not
            # overwrite a user's newer save with a stale migration snapshot.
            cursor = await self.db.execute(
                "UPDATE app_settings SET payload = ? WHERE key = ? AND payload = ?",
                (settings.model_dump_json(), "announcements", row["payload"]),
            )
            await self.db.commit()
            if cursor.rowcount == 0:
                return await self.get_announcement_settings()
        return settings

    async def set_announcement_settings(
        self,
        settings: AnnouncementSettings,
    ) -> AnnouncementSettings:
        await self.db.execute(
            """
            INSERT INTO app_settings (key, payload)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET payload = excluded.payload
            """,
            ("announcements", settings.model_dump_json()),
        )
        await self.db.commit()
        return settings

    async def _get_arb_sentinel_store_unlocked(self) -> ArbSentinelWatchStore:
        cursor = await self.db.execute(
            "SELECT payload FROM app_settings WHERE key = ?",
            (ARB_SENTINEL_SETTINGS_KEY,),
        )
        row = await cursor.fetchone()
        if row is None:
            return ArbSentinelWatchStore()
        try:
            return ArbSentinelWatchStore.model_validate(json.loads(row["payload"]))
        except Exception:  # noqa: BLE001 - 损坏配置兜底为空集防阻塞主服务启动
            logger.warning("Failed to parse %s payload; falling back to empty store", ARB_SENTINEL_SETTINGS_KEY)
            return ArbSentinelWatchStore()

    async def _save_arb_sentinel_store_unlocked(self, store: ArbSentinelWatchStore) -> ArbSentinelWatchStore:
        raw_payload = store.model_dump_json()
        async with isolated_write_transaction(self.db):
            await self.db.execute(
                """
                INSERT INTO app_settings (key, payload)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET payload = excluded.payload
                """,
                (ARB_SENTINEL_SETTINGS_KEY, raw_payload),
            )
        return store

    async def get_arb_sentinel_store(self) -> ArbSentinelWatchStore:
        """读取跨所变盘哨兵全部持久化配置（零迁移复用 app_settings）。"""
        async with self._arb_sentinel_lock:
            return (await self._get_arb_sentinel_store_unlocked()).model_copy(deep=True)

    async def upsert_arb_sentinel_watch(
        self,
        item: ArbSentinelWatchItem | ArbSentinelUpsertRequest,
        *,
        reset_baseline: bool = False,
    ) -> tuple[ArbSentinelWatchStore, ArbSentinelWatchItem, ArbSentinelWatchItem | None]:
        """持连接级锁原子合并配置、强制 20 币上限并落库，返回 (全量Store, 新条目, 旧条目)。"""
        now = datetime.now(UTC)
        sym = normalize_sentinel_symbol(item.symbol)
        async with self._arb_sentinel_lock:
            store = await self._get_arb_sentinel_store_unlocked()
            prev = store.items.get(sym)
            if prev is None and len(store.items) >= MAX_ARB_SENTINEL_SYMBOLS:
                raise ValueError(f"变盘哨兵最多同时监控 {MAX_ARB_SENTINEL_SYMBOLS} 个标的")

            if isinstance(item, ArbSentinelUpsertRequest):
                cfg = item.build_config(prev.config if prev is not None else None)
                eff_reset = bool(reset_baseline or item.reset_baseline)
                eff_enabled = bool(item.enabled)
                initial_spots: dict[str, float] = {}
                initial_epoch = 0
            else:
                cfg = item.config.model_copy(deep=True)
                eff_reset = bool(reset_baseline)
                eff_enabled = bool(item.enabled)
                initial_spots = dict(item.persisted_isolated_spots)
                initial_epoch = item.baseline_epoch

            re_enabled = prev is not None and (not prev.enabled) and eff_enabled
            should_reset = bool(eff_reset or re_enabled)
            persisted_spots = (
                {}
                if should_reset
                else (dict(prev.persisted_isolated_spots) if prev is not None else initial_spots)
            )
            baseline_epoch = (
                ((prev.baseline_epoch if prev is not None else 0) + 1)
                if should_reset
                else (prev.baseline_epoch if prev is not None else initial_epoch)
            )
            saved_item = ArbSentinelWatchItem(
                symbol=sym,
                enabled=eff_enabled,
                config=cfg,
                persisted_isolated_spots=persisted_spots,
                baseline_epoch=baseline_epoch,
                created_at=prev.created_at if prev is not None else now,
                updated_at=now,
            )
            store.items[sym] = saved_item
            await self._save_arb_sentinel_store_unlocked(store)
            return (
                store.model_copy(deep=True),
                saved_item.model_copy(deep=True),
                prev.model_copy(deep=True) if prev is not None else None,
            )

    async def delete_arb_sentinel_watch(self, symbol: str) -> tuple[ArbSentinelWatchStore, bool]:
        """持连接级锁原子删除指定标的哨兵配置。"""
        sym = normalize_sentinel_symbol(symbol)
        async with self._arb_sentinel_lock:
            store = await self._get_arb_sentinel_store_unlocked()
            existed = sym in store.items
            if existed:
                del store.items[sym]
                await self._save_arb_sentinel_store_unlocked(store)
            return store.model_copy(deep=True), existed

    async def patch_sentinel_isolated_spots_if_active(
        self,
        symbol: str,
        added_spots: dict[str, float],
        *,
        removed_spots: tuple[str, ...] | list[str] | set[str] = (),
        expected_baseline_epoch: int | None = None,
    ) -> bool:
        """仅当标的仍处于启用且基线代次未变时增量回写孤岛现货基线，绝不复活已删币或覆写新配置。"""
        if not added_spots and not removed_spots:
            return False
        sym = normalize_sentinel_symbol(symbol)
        async with self._arb_sentinel_lock:
            store = await self._get_arb_sentinel_store_unlocked()
            existing = store.items.get(sym)
            if existing is None or not existing.enabled:
                return False
            if expected_baseline_epoch is not None and existing.baseline_epoch != expected_baseline_epoch:
                return False
            next_spots = dict(existing.persisted_isolated_spots)
            changed = False
            for ex_raw in removed_spots:
                ex = ex_raw.strip().lower()
                if ex in next_spots:
                    del next_spots[ex]
                    changed = True
            for ex_raw, px in added_spots.items():
                ex = ex_raw.strip().lower()
                if not ex or ex in next_spots:
                    continue
                if isinstance(px, (int, float)) and px > 0 and px == px and px != float("inf"):
                    next_spots[ex] = float(px)
                    changed = True
            if not changed:
                return False
            store.items[sym] = existing.model_copy(
                update={
                    "persisted_isolated_spots": next_spots,
                    "updated_at": datetime.now(UTC),
                }
            )
            await self._save_arb_sentinel_store_unlocked(store)
            return True

    async def set_arb_sentinel_radar_settings(
        self,
        *,
        enabled: bool | None = None,
        p0_mode: RadarP0Mode | None = None,
    ) -> ArbSentinelWatchStore:
        """持连接级锁原子更新全市场指数改表雷达总开关与 P0 推送档位（复用 app_settings，零迁移）。"""
        async with self._arb_sentinel_lock:
            store = await self._get_arb_sentinel_store_unlocked()
            updates: dict[str, Any] = {}
            if enabled is not None:
                flag = bool(enabled)
                if store.radar_enabled != flag:
                    updates["radar_enabled"] = flag
            if p0_mode is not None and store.radar_p0_mode != p0_mode:
                updates["radar_p0_mode"] = p0_mode
            if updates:
                store = store.model_copy(update=updates)
                await self._save_arb_sentinel_store_unlocked(store)
            return store.model_copy(deep=True)

    async def set_arb_sentinel_radar_enabled(self, enabled: bool) -> ArbSentinelWatchStore:
        """向后兼容封装：仅更新全市场指数改表雷达总开关。"""
        return await self.set_arb_sentinel_radar_settings(enabled=bool(enabled))

    async def get_liq_risk_config(self) -> LiqRiskMonitorConfig:
        """读取爆仓风控监控配置（零 SQLite Schema 迁移，存 app_settings）。"""
        async with self._liq_risk_config_lock:
            cursor = await self.db.execute(
                "SELECT payload FROM app_settings WHERE key = ?",
                (LIQ_RISK_CONFIG_SETTINGS_KEY,),
            )
            row = await cursor.fetchone()
            if row is None:
                return LiqRiskMonitorConfig()
            try:
                return LiqRiskMonitorConfig.model_validate(json.loads(row["payload"]))
            except Exception:  # noqa: BLE001 - 损坏配置兜底默认 D1/D2 阈值
                logger.warning("Failed to parse %s payload; falling back to defaults", LIQ_RISK_CONFIG_SETTINGS_KEY)
                return LiqRiskMonitorConfig()

    async def set_liq_risk_config(self, config: LiqRiskMonitorConfig) -> LiqRiskMonitorConfig:
        """持连接级锁原子保存爆仓风控监控配置。"""
        async with self._liq_risk_config_lock:
            raw_payload = config.model_dump_json()
            async with isolated_write_transaction(self.db):
                await self.db.execute(
                    """
                    INSERT INTO app_settings (key, payload)
                    VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET payload = excluded.payload
                    """,
                    (LIQ_RISK_CONFIG_SETTINGS_KEY, raw_payload),
                )
            return config.model_copy(deep=True)


class OpportunityHistoryRepository:
    def __init__(
        self,
        db: aiosqlite.Connection,
        *,
        max_auto_vacuum_bytes: int | None = _DEFAULT_AUTO_VACUUM_MAX_DB_BYTES,
        vacuum_lock: asyncio.Lock | None = None,
    ):
        self.db = db
        if max_auto_vacuum_bytes is None:
            self.max_auto_vacuum_bytes = None
        elif isinstance(max_auto_vacuum_bytes, bool) or not isinstance(max_auto_vacuum_bytes, int) or max_auto_vacuum_bytes < 0:
            logger.warning(
                "Invalid max_auto_vacuum_bytes=%r; falling back to default %d",
                max_auto_vacuum_bytes,
                _DEFAULT_AUTO_VACUUM_MAX_DB_BYTES,
            )
            self.max_auto_vacuum_bytes = _DEFAULT_AUTO_VACUUM_MAX_DB_BYTES
        else:
            self.max_auto_vacuum_bytes = max_auto_vacuum_bytes
        self._vacuum_lock = vacuum_lock if vacuum_lock is not None else asyncio.Lock()
        self._last_skip_log_monotonic: float | None = None

    def row_from_opportunity(
        self,
        opportunity: Opportunity,
        observed_at,
    ) -> OpportunityHistoryRow:
        return OpportunityHistoryRow(
            market_identity=opportunity.validation.model_dump(mode="json") if opportunity.validation else None,
            identity_status="verified" if opportunity.validation and opportunity.validation.identity_relation == "same" else "unverified",
            observed_at=observed_at,
            opportunity_id=opportunity.id,
            type=opportunity.type,
            symbol=opportunity.symbol,
            buy_exchange=opportunity.buy_exchange,
            buy_market_type=opportunity.buy_market_type,
            sell_exchange=opportunity.sell_exchange,
            sell_market_type=opportunity.sell_market_type,
            open_spread_pct=opportunity.open_spread_pct,
            close_spread_pct=opportunity.close_spread_pct,
            fee_adjusted_open_pct=opportunity.fee_adjusted_open_pct,
            spread_width_pct=opportunity.spread_width_pct,
            funding_rate_buy_pct=opportunity.funding_rate_buy_pct,
            funding_rate_sell_pct=opportunity.funding_rate_sell_pct,
            net_funding_pct=opportunity.net_funding_pct,
            buy_volume_24h_usdt=opportunity.buy_volume_24h_usdt,
            sell_volume_24h_usdt=opportunity.sell_volume_24h_usdt,
            funding_next_rate_buy_pct=opportunity.funding_next_rate_buy_pct,
            funding_next_rate_sell_pct=opportunity.funding_next_rate_sell_pct,
            funding_next_time_buy=opportunity.funding_next_time_buy,
            funding_next_time_sell=opportunity.funding_next_time_sell,
            net_funding_next_pct=opportunity.net_funding_next_pct,
            buy_funding_interval_hours=opportunity.buy_funding_interval_hours,
            sell_funding_interval_hours=opportunity.sell_funding_interval_hours,
            net_funding_hourly_pct=opportunity.net_funding_hourly_pct,
            net_funding_daily_pct=opportunity.net_funding_daily_pct,
            net_funding_next_hourly_pct=opportunity.net_funding_next_hourly_pct,
            net_funding_next_daily_pct=opportunity.net_funding_next_daily_pct,
            risk_labels=opportunity.risk_labels,
        )

    async def insert_many(self, rows: list[OpportunityHistoryRow]) -> int:
        if not rows:
            return 0
        if len(rows) > 1000:
            raise ValueError("History batch cannot exceed 1000 rows")

        parameters = [
            (
                row.observed_at.isoformat(),
                row.opportunity_id,
                row.type,
                row.symbol,
                row.buy_exchange,
                row.buy_market_type,
                row.sell_exchange,
                row.sell_market_type,
                _scale_percent(row.open_spread_pct),
                _scale_percent(row.close_spread_pct),
                _scale_percent(row.fee_adjusted_open_pct),
                _scale_percent(row.spread_width_pct),
                _scale_percent(row.funding_rate_buy_pct),
                _scale_percent(row.funding_rate_sell_pct),
                _scale_percent(row.funding_next_rate_buy_pct),
                _scale_percent(row.funding_next_rate_sell_pct),
                _scale_percent(row.net_funding_pct),
                _scale_percent(row.net_funding_next_pct),
                row.buy_funding_interval_hours,
                row.sell_funding_interval_hours,
                _scale_percent(row.net_funding_hourly_pct),
                _scale_percent(row.net_funding_daily_pct),
                _scale_percent(row.net_funding_next_hourly_pct),
                _scale_percent(row.net_funding_next_daily_pct),
                _serialize_datetime(row.funding_next_time_buy),
                _serialize_datetime(row.funding_next_time_sell),
                row.buy_volume_24h_usdt,
                row.sell_volume_24h_usdt,
                _risk_label_mask(row.risk_labels),
                json.dumps(row.market_identity, ensure_ascii=False) if row.market_identity else None,
            )
            for row in rows
        ]
        # One statement is atomic without rolling back other users of this connection.
        # 30 columns * 1000 rows stays below the supported SQLite variable limits.
        placeholders = "(" + ", ".join(["?"] * 30) + ")"
        values_sql = ", ".join([placeholders] * len(rows))
        await self.db.execute(
            f"""
            INSERT INTO opportunity_history (
              observed_at, opportunity_id, type, symbol,
              buy_exchange, buy_market_type, sell_exchange, sell_market_type,
              open_spread_scaled, close_spread_scaled, fee_adjusted_open_scaled,
              spread_width_scaled, funding_rate_buy_scaled, funding_rate_sell_scaled,
              funding_next_rate_buy_scaled, funding_next_rate_sell_scaled,
              net_funding_scaled, net_funding_next_scaled,
              buy_funding_interval_hours, sell_funding_interval_hours,
              net_funding_hourly_scaled, net_funding_daily_scaled,
              net_funding_next_hourly_scaled, net_funding_next_daily_scaled,
              funding_next_time_buy, funding_next_time_sell,
              buy_volume_24h_usdt, sell_volume_24h_usdt, risk_label_mask, market_identity_json
            )
            VALUES {values_sql}
            """,
            [value for row_parameters in parameters for value in row_parameters],
        )
        await self.db.commit()
        return len(rows)

    async def list(
        self,
        symbol: str | None = None,
        opportunity_id: str | None = None,
        type: str | None = None,
        buy_exchange: str | None = None,
        sell_exchange: str | None = None,
        buy_market_type: str | None = None,
        sell_market_type: str | None = None,
        since=None,
        limit: int = 1000,
        include_invalid: bool = False,
    ) -> list[OpportunityHistoryRow]:
        clauses: list[str] = []
        params: list[object] = []
        if not include_invalid:
            clauses.append("NOT EXISTS (SELECT 1 FROM market_invalid_opportunities invalid WHERE invalid.opportunity_id=opportunity_history.opportunity_id AND opportunity_history.observed_at<=invalid.observed_at)")
        if symbol:
            clauses.append("symbol = ?")
            params.append(symbol.upper())
        if opportunity_id:
            clauses.append("opportunity_id = ?")
            params.append(opportunity_id)
        if type:
            clauses.append("type = ?")
            params.append(type)
        if buy_exchange:
            clauses.append("LOWER(buy_exchange) = ?")
            params.append(buy_exchange.strip().lower())
        if sell_exchange:
            clauses.append("LOWER(sell_exchange) = ?")
            params.append(sell_exchange.strip().lower())
        if buy_market_type:
            clauses.append("LOWER(buy_market_type) = ?")
            params.append(buy_market_type.strip().lower())
        if sell_market_type:
            clauses.append("LOWER(sell_market_type) = ?")
            params.append(sell_market_type.strip().lower())
        if since:
            clauses.append("observed_at >= ?")
            params.append(since.isoformat())

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        cursor = await self.db.execute(
            f"""
            SELECT *, (SELECT reason FROM market_invalid_opportunities invalid WHERE invalid.opportunity_id=opportunity_history.opportunity_id AND opportunity_history.observed_at<=invalid.observed_at) AS invalidated_reason FROM opportunity_history
            {where}
            ORDER BY observed_at DESC, open_spread_scaled DESC
            LIMIT ?
            """,
            params,
        )
        rows = await cursor.fetchall()
        return [self._row_from_db(row) for row in rows]

    async def list_before(
        self,
        opportunity_id: str,
        before: datetime,
        limit: int = 1,
    ) -> "list[OpportunityHistoryRow]":
        cursor = await self.db.execute(
            """
            SELECT * FROM opportunity_history
            WHERE opportunity_id = ? AND observed_at <= ?
            ORDER BY observed_at DESC, open_spread_scaled DESC
            LIMIT ?
            """,
            (opportunity_id, before.isoformat(), limit),
        )
        rows = await cursor.fetchall()
        return [self._row_from_db(row) for row in rows]

    async def prune_before(self, cutoff) -> int:
        cursor = await self.db.execute(
            "DELETE FROM opportunity_history WHERE observed_at < ?",
            (cutoff.isoformat(),),
        )
        deleted = cursor.rowcount if cursor.rowcount is not None else 0
        await self.db.commit()
        return deleted

    async def _vacuum_locked(self) -> None:
        previous: int | None = None
        async with self.db.execute("PRAGMA temp_store") as cursor:
            row = await cursor.fetchone()
            if row is not None:
                previous = int(row[0])
        need_switch = previous != 1
        attempted_switch = False
        vacuum_exc: BaseException | None = None
        try:
            if need_switch:
                # 避免大库 VACUUM 在 PRAGMA temp_store=MEMORY 下将整库临时副本分配到进程匿名堆触发 OOM/Swap。
                attempted_switch = True
                await self.db.execute("PRAGMA temp_store=FILE")
            await self.db.execute("VACUUM")
        except BaseException as exc:
            vacuum_exc = exc
            raise
        finally:
            if attempted_switch and previous is not None:
                restore_mode = _TEMP_STORE_MODES.get(previous, "DEFAULT")
                restore_task = asyncio.create_task(self.db.execute(f"PRAGMA temp_store={restore_mode}"))
                cancel_during_restore: asyncio.CancelledError | None = None
                while not restore_task.done():
                    try:
                        await asyncio.shield(restore_task)
                    except asyncio.CancelledError as cancel_exc:
                        cancel_during_restore = cancel_exc
                    except Exception:
                        break
                restore_err = None if restore_task.cancelled() else restore_task.exception()
                if restore_err is not None:
                    if vacuum_exc is None and cancel_during_restore is None:
                        raise restore_err
                    logger.warning(
                        "Failed to restore PRAGMA temp_store=%s after VACUUM error",
                        restore_mode,
                        exc_info=restore_err,
                    )
                if cancel_during_restore is not None and vacuum_exc is None:
                    raise cancel_during_restore

    async def vacuum(self) -> None:
        async with self._vacuum_lock:
            await self._vacuum_locked()

    async def vacuum_if_beneficial(self) -> bool:
        """Avoid rewriting every table just to reclaim a few reusable pages.

        Auto maintenance needs at least 16 MiB and 10% of the database free,
        and skips online VACUUM when the database exceeds max_auto_vacuum_bytes
        to avoid long exclusive locks on the shared production connection.
        Explicit vacuum() remains available for an operator-requested rebuild.
        Never commit another caller's transaction to make maintenance possible.
        """
        async with self._vacuum_lock:
            if self.db.in_transaction:
                return False
            async with self.db.execute(
                """SELECT page_count, page_size, freelist_count
                   FROM pragma_page_count(), pragma_page_size(), pragma_freelist_count()"""
            ) as cursor:
                row = await cursor.fetchone()
            page_count, page_size, free_pages = row
            if free_pages * page_size < 16 * 1024 * 1024 or free_pages * 10 < page_count:
                return False
            db_bytes = page_count * page_size
            if (
                self.max_auto_vacuum_bytes is not None
                and self.max_auto_vacuum_bytes > 0
                and db_bytes > self.max_auto_vacuum_bytes
            ):
                now_mono = time.monotonic()
                if self._last_skip_log_monotonic is None or now_mono - self._last_skip_log_monotonic >= 3600.0:
                    self._last_skip_log_monotonic = now_mono
                    logger.warning(
                        "Skipping automatic online VACUUM: database size %.1f MiB exceeds safe online limit %.1f MiB "
                        "(free %.1f MiB / %.1f%%); run offline maintenance if compaction is needed",
                        db_bytes / (1024 * 1024),
                        self.max_auto_vacuum_bytes / (1024 * 1024),
                        (free_pages * page_size) / (1024 * 1024),
                        (100.0 * free_pages) / max(1, page_count),
                    )
                return False
            if self.db.in_transaction:
                return False
            await self._vacuum_locked()
            return True

    def _row_from_db(self, row: aiosqlite.Row) -> OpportunityHistoryRow:
        metadata = json.loads(row["market_identity_json"]) if row["market_identity_json"] else None
        return OpportunityHistoryRow(
            identity_status="invalidated" if row["invalidated_reason"] else "verified" if metadata and metadata.get("identity_relation") == "same" else "unverified",
            market_identity=metadata,
            observed_at=row["observed_at"],
            opportunity_id=row["opportunity_id"],
            type=OpportunityType(row["type"]),
            symbol=row["symbol"],
            buy_exchange=row["buy_exchange"],
            buy_market_type=MarketType(row["buy_market_type"]),
            sell_exchange=row["sell_exchange"],
            sell_market_type=MarketType(row["sell_market_type"]),
            open_spread_pct=_unscale_percent(row["open_spread_scaled"]) or 0,
            close_spread_pct=_unscale_percent(row["close_spread_scaled"]) or 0,
            fee_adjusted_open_pct=_unscale_percent(row["fee_adjusted_open_scaled"]) or 0,
            spread_width_pct=_unscale_percent(row["spread_width_scaled"]) or 0,
            funding_rate_buy_pct=_unscale_percent(row["funding_rate_buy_scaled"]),
            funding_rate_sell_pct=_unscale_percent(row["funding_rate_sell_scaled"]),
            funding_next_rate_buy_pct=_unscale_percent(row["funding_next_rate_buy_scaled"]),
            funding_next_rate_sell_pct=_unscale_percent(row["funding_next_rate_sell_scaled"]),
            net_funding_pct=_unscale_percent(row["net_funding_scaled"]),
            net_funding_next_pct=_unscale_percent(row["net_funding_next_scaled"]),
            buy_funding_interval_hours=row["buy_funding_interval_hours"],
            sell_funding_interval_hours=row["sell_funding_interval_hours"],
            net_funding_hourly_pct=_unscale_percent(row["net_funding_hourly_scaled"]),
            net_funding_daily_pct=_unscale_percent(row["net_funding_daily_scaled"]),
            net_funding_next_hourly_pct=_unscale_percent(row["net_funding_next_hourly_scaled"]),
            net_funding_next_daily_pct=_unscale_percent(row["net_funding_next_daily_scaled"]),
            funding_next_time_buy=_deserialize_datetime(row["funding_next_time_buy"]),
            funding_next_time_sell=_deserialize_datetime(row["funding_next_time_sell"]),
            buy_volume_24h_usdt=row["buy_volume_24h_usdt"],
            sell_volume_24h_usdt=row["sell_volume_24h_usdt"],
            risk_labels=_risk_labels_from_mask(row["risk_label_mask"]),
        )


class AccountConnectionRepository:
    def __init__(self, db: aiosqlite.Connection):
        self.db = db

    async def list(self) -> list[StoredAccountConnection]:
        cursor = await self.db.execute(
            "SELECT * FROM account_connections ORDER BY exchange, account_label, created_at"
        )
        return [self._row(item) for item in await cursor.fetchall()]

    async def get(self, connection_id: str) -> StoredAccountConnection | None:
        cursor = await self.db.execute(
            "SELECT * FROM account_connections WHERE id = ?",
            (connection_id,),
        )
        row = await cursor.fetchone()
        return self._row(row) if row is not None else None

    async def save(self, connection: StoredAccountConnection) -> StoredAccountConnection:
        await self.db.execute(
            """
            INSERT INTO account_connections (
              id, exchange, account_label, enabled, include_spot, include_futures,
              dex, credential_hint, encrypted_credentials, last_test_state,
              last_test_message, last_tested_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
              exchange = excluded.exchange,
              account_label = excluded.account_label,
              enabled = excluded.enabled,
              include_spot = excluded.include_spot,
              include_futures = excluded.include_futures,
              dex = excluded.dex,
              credential_hint = excluded.credential_hint,
              encrypted_credentials = excluded.encrypted_credentials,
              last_test_state = excluded.last_test_state,
              last_test_message = excluded.last_test_message,
              last_tested_at = excluded.last_tested_at,
              updated_at = excluded.updated_at
            """,
            (
                connection.id,
                connection.exchange.value,
                connection.account_label,
                int(connection.enabled),
                int(connection.include_spot),
                int(connection.include_futures),
                connection.dex,
                connection.credential_hint,
                connection.encrypted_credentials,
                connection.last_test_state.value if connection.last_test_state else None,
                connection.last_test_message,
                connection.last_tested_at.isoformat() if connection.last_tested_at else None,
                connection.created_at.isoformat(),
                connection.updated_at.isoformat(),
            ),
        )
        await self.db.commit()
        return connection

    async def delete(self, connection_id: str) -> bool:
        cursor = await self.db.execute(
            "DELETE FROM account_connections WHERE id = ?",
            (connection_id,),
        )
        await self.db.commit()
        return bool(cursor.rowcount)

    @staticmethod
    def _row(row: aiosqlite.Row) -> StoredAccountConnection:
        return StoredAccountConnection(
            id=row["id"],
            exchange=AccountConnectionExchange(row["exchange"]),
            account_label=row["account_label"],
            enabled=bool(row["enabled"]),
            include_spot=bool(row["include_spot"]),
            include_futures=bool(row["include_futures"]),
            dex=row["dex"],
            credential_hint=row["credential_hint"],
            encrypted_credentials=row["encrypted_credentials"],
            last_test_state=row["last_test_state"],
            last_test_message=row["last_test_message"],
            last_tested_at=row["last_tested_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
