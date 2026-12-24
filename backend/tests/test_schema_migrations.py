"""G3：SQLite astro_card_ops kind CHECK 约束迁移全形态回归测试（4-kind / 5-kind / 残留 __mig 自愈 / 零 rollback）。"""
from __future__ import annotations

import aiosqlite
import pytest

from app.db.schema import initialize_schema


async def _assert_post_migration(db: aiosqlite.Connection, expected_old_id: str) -> None:
    async with db.execute(
        "SELECT name FROM sqlite_master WHERE name='astro_card_ops__mig'"
    ) as cur:
        assert await cur.fetchone() is None

    async with db.execute(
        "SELECT id, diff_hash, kind FROM astro_card_ops WHERE id=?",
        (expected_old_id,),
    ) as cur:
        old_row = await cur.fetchone()
    assert old_row is not None
    assert old_row["diff_hash"] == ""

    # 校验允许写入 'delete' 与 'safe_close'
    await db.execute(
        """
        INSERT INTO astro_card_ops(
          id, idempotency_key, created_at_ms, updated_at_ms, source, card_id, card_name, kind, status
        ) VALUES ('op_new_sc', 'idem_new_sc', 3000, 3000, 'web', 'c1', 'INIT', 'safe_close', 'confirmed')
        """
    )
    await db.execute(
        """
        INSERT INTO astro_card_ops(
          id, idempotency_key, created_at_ms, updated_at_ms, source, card_id, card_name, kind, status
        ) VALUES ('op_new_del', 'idem_new_del', 3001, 3001, 'web', 'c1', 'INIT', 'delete', 'confirmed')
        """
    )
    await db.commit()

    # 非法 kind 仍受 CHECK 约束拦截
    with pytest.raises(aiosqlite.IntegrityError):
        await db.execute(
            """
            INSERT INTO astro_card_ops(
              id, idempotency_key, created_at_ms, updated_at_ms, source, card_id, card_name, kind, status
            ) VALUES ('op_bad', 'idem_bad', 3002, 3002, 'web', 'c1', 'INIT', 'invalid_kind', 'confirmed')
            """
        )

    async with db.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='astro_card_ops'"
    ) as cur:
        idx_names = {r["name"] for r in await cur.fetchall()}
    assert "idx_astro_card_ops_card_status" in idx_names
    assert "idx_astro_card_ops_created" in idx_names


@pytest.mark.asyncio
async def test_migrate_from_4_kind_legacy_db_with_leftover_mig(tmp_path) -> None:
    db_path = tmp_path / "legacy_4kind.db"
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        await db.executescript(
            """
            CREATE TABLE astro_card_ops (
              id TEXT PRIMARY KEY,
              idempotency_key TEXT NOT NULL UNIQUE,
              created_at_ms INTEGER NOT NULL,
              updated_at_ms INTEGER NOT NULL,
              source TEXT NOT NULL CHECK(source IN ('web','web_l0','mobile_kill')),
              session_hash_prefix TEXT NOT NULL DEFAULT '',
              client_ip TEXT NOT NULL DEFAULT '',
              browser_label TEXT NOT NULL DEFAULT '',
              card_id TEXT NOT NULL DEFAULT '',
              card_name TEXT NOT NULL DEFAULT '',
              pair_type TEXT NOT NULL DEFAULT '',
              kind TEXT NOT NULL CHECK(kind IN ('control','params','switch','reconcile')),
              risk_level TEXT NOT NULL DEFAULT 'L0',
              risk_flag_codes TEXT NOT NULL DEFAULT '[]',
              holding_at_write INTEGER NOT NULL DEFAULT 0,
              diff_json TEXT NOT NULL DEFAULT '[]',
              before_fp TEXT NOT NULL DEFAULT '',
              after_fp TEXT NOT NULL DEFAULT '',
              status TEXT NOT NULL CHECK(status IN ('submitting','confirmed','confirmed_by_recheck','failed','unknown','not_applied','diverged')),
              error_code TEXT NOT NULL DEFAULT '',
              message TEXT NOT NULL DEFAULT ''
            );
            INSERT INTO astro_card_ops(
              id, idempotency_key, created_at_ms, updated_at_ms, source, card_id, card_name, kind, status
            ) VALUES ('op_legacy_4', 'idem_legacy_4', 1000, 1000, 'web', 'c1', 'INIT', 'params', 'confirmed');
            CREATE TABLE astro_card_ops__mig (junk INTEGER);
            INSERT INTO astro_card_ops__mig VALUES (42);
            """
        )
        await db.commit()

        await initialize_schema(db)
        await initialize_schema(db)  # 幂等重跑
        await _assert_post_migration(db, "op_legacy_4")


@pytest.mark.asyncio
async def test_migrate_from_5_kind_delete_db_to_6_kind_safe_close(tmp_path) -> None:
    db_path = tmp_path / "legacy_5kind.db"
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        await db.executescript(
            """
            CREATE TABLE astro_card_ops (
              id TEXT PRIMARY KEY,
              idempotency_key TEXT NOT NULL UNIQUE,
              created_at_ms INTEGER NOT NULL,
              updated_at_ms INTEGER NOT NULL,
              source TEXT NOT NULL CHECK(source IN ('web','web_l0','mobile_kill')),
              session_hash_prefix TEXT NOT NULL DEFAULT '',
              client_ip TEXT NOT NULL DEFAULT '',
              browser_label TEXT NOT NULL DEFAULT '',
              card_id TEXT NOT NULL DEFAULT '',
              card_name TEXT NOT NULL DEFAULT '',
              pair_type TEXT NOT NULL DEFAULT '',
              kind TEXT NOT NULL CHECK(kind IN ('control','params','switch','reconcile','delete')),
              risk_level TEXT NOT NULL DEFAULT 'L0',
              risk_flag_codes TEXT NOT NULL DEFAULT '[]',
              holding_at_write INTEGER NOT NULL DEFAULT 0,
              diff_json TEXT NOT NULL DEFAULT '[]',
              diff_hash TEXT NOT NULL DEFAULT '',
              before_fp TEXT NOT NULL DEFAULT '',
              after_fp TEXT NOT NULL DEFAULT '',
              status TEXT NOT NULL CHECK(status IN ('submitting','confirmed','confirmed_by_recheck','failed','unknown','not_applied','diverged')),
              error_code TEXT NOT NULL DEFAULT '',
              message TEXT NOT NULL DEFAULT ''
            );
            INSERT INTO astro_card_ops(
              id, idempotency_key, created_at_ms, updated_at_ms, source, card_id, card_name, kind, status
            ) VALUES ('op_legacy_5', 'idem_legacy_5', 2000, 2000, 'web', 'c2', 'BTC', 'delete', 'confirmed');
            """
        )
        await db.commit()

        await initialize_schema(db)
        await initialize_schema(db)
        await _assert_post_migration(db, "op_legacy_5")


@pytest.mark.asyncio
async def test_6_kind_db_self_heals_leftover_mig_and_missing_indexes(tmp_path) -> None:
    db_path = tmp_path / "already_6kind.db"
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        await initialize_schema(db)
        await db.executescript(
            """
            INSERT INTO astro_card_ops(
              id, idempotency_key, created_at_ms, updated_at_ms, source, card_id, card_name, kind, status
            ) VALUES ('op_existing_6', 'idem_existing_6', 2500, 2500, 'web', 'c3', 'ETH', 'safe_close', 'confirmed');
            CREATE TABLE astro_card_ops__mig (junk INTEGER);
            DROP INDEX IF EXISTS idx_astro_card_ops_card_status;
            DROP INDEX IF EXISTS idx_astro_card_ops_created;
            """
        )
        await db.commit()

        await initialize_schema(db)
        await _assert_post_migration(db, "op_existing_6")
