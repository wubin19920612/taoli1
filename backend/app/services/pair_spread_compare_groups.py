from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from datetime import UTC

import aiosqlite

from app.models.pair_spread import (
    MAX_PAIR_SPREAD_COMPARE_GROUPS,
    PairSpreadCompareGroup,
)

logger = logging.getLogger(__name__)

PAIR_SPREAD_COMPARE_GROUPS_SETTINGS_KEY = "pair_spread_compare_groups_v1"


class PairSpreadCompareGroupBusyError(RuntimeError):
    pass


class PairSpreadCompareGroupRepository:
    """复用 app_settings 持久化多对价差对比组（零 DB 迁移，硬上限 24 组 / 每组 2-6 条）。"""

    def __init__(self, db: aiosqlite.Connection, *, write_lock: asyncio.Lock | None = None) -> None:
        self.db = db
        self._lock = write_lock or asyncio.Lock()

    async def list(self) -> list[PairSpreadCompareGroup]:
        async with self._lock:
            return await self._list_unlocked()

    async def _list_unlocked(self) -> list[PairSpreadCompareGroup]:
        async with self.db.execute(
            "SELECT payload FROM app_settings WHERE key = ?",
            (PAIR_SPREAD_COMPARE_GROUPS_SETTINGS_KEY,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return []
        try:
            raw = json.loads(row["payload"])
        except Exception:  # noqa: BLE001
            logger.warning("Failed to parse %s JSON payload; returning empty list", PAIR_SPREAD_COMPARE_GROUPS_SETTINGS_KEY)
            return []
        if not isinstance(raw, list):
            return []
        groups: list[PairSpreadCompareGroup] = []
        for entry in raw:
            try:
                groups.append(PairSpreadCompareGroup.model_validate(entry))
            except Exception:  # noqa: BLE001
                logger.warning("Skipping invalid compare group entry in %s", PAIR_SPREAD_COMPARE_GROUPS_SETTINGS_KEY)
        groups.sort(key=lambda item: item.saved_at.astimezone(UTC), reverse=True)
        return groups[:MAX_PAIR_SPREAD_COMPARE_GROUPS]

    async def _save_unlocked(self, groups: list[PairSpreadCompareGroup]) -> None:
        ordered = sorted(
            groups,
            key=lambda item: item.saved_at.astimezone(UTC),
            reverse=True,
        )[:MAX_PAIR_SPREAD_COMPARE_GROUPS]
        payload = json.dumps(
            [item.model_dump(mode="json", by_alias=True) for item in ordered],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        try:
            await self.db.execute("BEGIN IMMEDIATE")
            try:
                await self.db.execute(
                    """
                    INSERT INTO app_settings (key, payload)
                    VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET payload = excluded.payload
                    """,
                    (PAIR_SPREAD_COMPARE_GROUPS_SETTINGS_KEY, payload),
                )
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
        except sqlite3.OperationalError as exc:
            if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) in {
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_LOCKED,
            }:
                raise PairSpreadCompareGroupBusyError("compare groups database is busy") from exc
            raise

    async def upsert(self, group: PairSpreadCompareGroup) -> PairSpreadCompareGroup:
        async with self._lock:
            existing = await self._list_unlocked()
            next_items: list[PairSpreadCompareGroup] = []
            replaced = False
            for item in existing:
                if item.id == group.id:
                    next_items.append(group)
                    replaced = True
                else:
                    next_items.append(item)
            if not replaced:
                next_items.append(group)
            await self._save_unlocked(next_items)
            return group

    async def delete(self, group_id: str) -> None:
        async with self._lock:
            existing = await self._list_unlocked()
            filtered = [item for item in existing if item.id != group_id]
            if len(filtered) == len(existing):
                return
            await self._save_unlocked(filtered)
