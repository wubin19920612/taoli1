import asyncio
import logging
import sqlite3

import pytest

from app.core.config import get_settings
from app.db import repositories as repositories_module
from app.db.database import connect_database
from app.db.repositories import OpportunityHistoryRepository


async def _temp_store(db) -> int:
    async with db.execute("PRAGMA temp_store") as cursor:
        return int((await cursor.fetchone())[0])


@pytest.mark.asyncio
async def test_vacuum_switches_temp_store_to_file_and_restores_memory(tmp_path):
    db = await connect_database(str(tmp_path / "vacuum_file.db"))
    statements: list[str] = []
    try:
        assert await _temp_store(db) == 2
        await db.execute("CREATE TABLE payload (id INTEGER PRIMARY KEY, body BLOB)")
        await db.executemany(
            "INSERT INTO payload VALUES (?, zeroblob(1048576))",
            [(i,) for i in range(4)],
        )
        await db.commit()
        await db.execute("DELETE FROM payload WHERE id < 2")
        await db.commit()

        await db.set_trace_callback(statements.append)
        await OpportunityHistoryRepository(db).vacuum()
        await db.set_trace_callback(None)

        idx_file = statements.index("PRAGMA temp_store=FILE")
        idx_vac = statements.index("VACUUM")
        idx_mem = statements.index("PRAGMA temp_store=MEMORY")
        assert idx_file < idx_vac < idx_mem
        assert await _temp_store(db) == 2
        async with db.execute("PRAGMA integrity_check") as cursor:
            assert (await cursor.fetchone())[0] == "ok"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_vacuum_restores_temp_store_when_vacuum_raises(tmp_path):
    db = await connect_database(str(tmp_path / "vacuum_err.db"))
    try:
        assert await _temp_store(db) == 2
        await db.execute("CREATE TABLE payload (id INTEGER PRIMARY KEY)")
        await db.commit()
        await db.execute("INSERT INTO payload VALUES (1)")
        assert db.in_transaction

        with pytest.raises(sqlite3.OperationalError):
            await OpportunityHistoryRepository(db).vacuum()

        assert await _temp_store(db) == 2
        await db.rollback()
    finally:
        await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_on_sql", ["PRAGMA temp_store=FILE", "VACUUM"])
async def test_vacuum_restores_temp_store_when_cancelled(tmp_path, cancel_on_sql):
    db = await connect_database(str(tmp_path / f"vacuum_cancel_{cancel_on_sql.split()[-1]}.db"))
    try:
        assert await _temp_store(db) == 2
        real_execute = db.execute
        entered = asyncio.Event()
        release = asyncio.Event()

        class _ProxyDB:
            def __getattr__(self, name):
                return getattr(db, name)

            def execute(self, sql, *args, **kwargs):
                if sql == cancel_on_sql:
                    async def _delayed():
                        entered.set()
                        try:
                            await release.wait()
                        finally:
                            # 模拟底层 aiosqlite 线程已入队执行了该语句。
                            await real_execute(sql, *args, **kwargs)
                    return _delayed()
                return real_execute(sql, *args, **kwargs)

        repo = OpportunityHistoryRepository(_ProxyDB())
        task = asyncio.create_task(repo.vacuum())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not repo._vacuum_lock.locked()
        assert await _temp_store(db) == 2
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_vacuum_preserves_operational_error_if_cancelled_during_restore(tmp_path):
    db = await connect_database(str(tmp_path / "vacuum_err_cancel.db"))
    try:
        assert await _temp_store(db) == 2
        await db.execute("CREATE TABLE payload (id INTEGER PRIMARY KEY)")
        await db.commit()
        await db.execute("INSERT INTO payload VALUES (1)")

        real_execute = db.execute
        restore_started = asyncio.Event()
        restore_gate = asyncio.Event()

        class _ProxyDB:
            def __getattr__(self, name):
                return getattr(db, name)

            def execute(self, sql, *args, **kwargs):
                if sql == "PRAGMA temp_store=MEMORY":
                    async def _slow_restore():
                        restore_started.set()
                        await restore_gate.wait()
                        return await real_execute(sql, *args, **kwargs)
                    return _slow_restore()
                return real_execute(sql, *args, **kwargs)

        repo = OpportunityHistoryRepository(_ProxyDB())
        task = asyncio.create_task(repo.vacuum())
        await restore_started.wait()
        task.cancel()
        await asyncio.sleep(0)
        restore_gate.set()
        with pytest.raises(sqlite3.OperationalError):
            await task
        assert await _temp_store(db) == 2
        await db.rollback()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_concurrent_vacuum_if_beneficial_runs_vacuum_once(tmp_path):
    db = await connect_database(str(tmp_path / "concurrent_vac.db"))
    trace: list[str] = []
    try:
        await db.execute("CREATE TABLE payload (id INTEGER PRIMARY KEY, body BLOB)")
        await db.executemany(
            "INSERT INTO payload VALUES (?, zeroblob(1048576))",
            [(i,) for i in range(32)],
        )
        await db.commit()
        await db.execute("DELETE FROM payload WHERE id < 20")
        await db.commit()

        await db.set_trace_callback(trace.append)
        repo = OpportunityHistoryRepository(db)
        results = await asyncio.gather(repo.vacuum_if_beneficial(), repo.vacuum_if_beneficial())
        await db.set_trace_callback(None)

        assert sorted(results) == [False, True]
        assert trace.count("VACUUM") == 1
        assert await _temp_store(db) == 2
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_auto_vacuum_skips_when_db_exceeds_safe_online_limit_and_throttles_logs(
    tmp_path, caplog, monkeypatch,
):
    db = await connect_database(str(tmp_path / "large_skip.db"))
    statements: list[str] = []
    now = [1000.0]
    monkeypatch.setattr(repositories_module.time, "monotonic", lambda: now[0])
    try:
        await db.execute("CREATE TABLE payload (id INTEGER PRIMARY KEY, body BLOB)")
        await db.executemany(
            "INSERT INTO payload VALUES (?, zeroblob(1048576))",
            [(i,) for i in range(32)],
        )
        await db.commit()
        await db.execute("DELETE FROM payload WHERE id < 20")
        await db.commit()

        # 设置较小的在线自动 VACUUM 上限，模拟生产大库（如 772 MiB）触发保护。
        repo = OpportunityHistoryRepository(db, max_auto_vacuum_bytes=16 * 1024 * 1024)
        await db.set_trace_callback(statements.append)
        with caplog.at_level(logging.WARNING):
            assert await repo.vacuum_if_beneficial() is False
            now[0] += 3599.0
            assert await repo.vacuum_if_beneficial() is False
            now[0] += 1.0
            assert await repo.vacuum_if_beneficial() is False
        await db.set_trace_callback(None)

        assert "VACUUM" not in statements
        skip_logs = [rec for rec in caplog.records if "Skipping automatic online VACUUM" in rec.message]
        # 3600 秒内不重复刷屏，满 3600 秒后允许再次记录。
        assert len(skip_logs) == 2

        # 显式调用 vacuum() 仍可执行，且安全切到 temp_store=FILE 后恢复 MEMORY。
        await repo.vacuum()
        assert await _temp_store(db) == 2
        async with db.execute("PRAGMA freelist_count") as cursor:
            assert int((await cursor.fetchone())[0]) == 0
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_auto_vacuum_zero_and_invalid_ceilings(tmp_path, caplog):
    db = await connect_database(str(tmp_path / "zero_limit.db"))
    try:
        await db.execute("CREATE TABLE payload (id INTEGER PRIMARY KEY, body BLOB)")
        await db.executemany(
            "INSERT INTO payload VALUES (?, zeroblob(1048576))",
            [(i,) for i in range(32)],
        )
        await db.commit()
        await db.execute("DELETE FROM payload WHERE id < 20")
        await db.commit()

        with caplog.at_level(logging.WARNING):
            bad_repo = OpportunityHistoryRepository(db, max_auto_vacuum_bytes=-1)
        assert bad_repo.max_auto_vacuum_bytes == 256 * 1024 * 1024

        repo = OpportunityHistoryRepository(db, max_auto_vacuum_bytes=0)
        assert await repo.vacuum_if_beneficial() is True
        assert await _temp_store(db) == 2
    finally:
        await db.close()


def test_history_auto_vacuum_max_db_bytes_env(monkeypatch, caplog):
    try:
        monkeypatch.delenv("HISTORY_AUTO_VACUUM_MAX_DB_BYTES", raising=False)
        get_settings.cache_clear()
        assert get_settings().history_auto_vacuum_max_db_bytes == 256 * 1024 * 1024

        monkeypatch.setenv("HISTORY_AUTO_VACUUM_MAX_DB_BYTES", "  ")
        get_settings.cache_clear()
        assert get_settings().history_auto_vacuum_max_db_bytes == 256 * 1024 * 1024

        with caplog.at_level(logging.WARNING):
            monkeypatch.setenv("HISTORY_AUTO_VACUUM_MAX_DB_BYTES", "not-a-number")
            get_settings.cache_clear()
            assert get_settings().history_auto_vacuum_max_db_bytes == 256 * 1024 * 1024

            monkeypatch.setenv("HISTORY_AUTO_VACUUM_MAX_DB_BYTES", "-10")
            get_settings.cache_clear()
            assert get_settings().history_auto_vacuum_max_db_bytes == 256 * 1024 * 1024

        monkeypatch.setenv("HISTORY_AUTO_VACUUM_MAX_DB_BYTES", "134217728")
        get_settings.cache_clear()
        assert get_settings().history_auto_vacuum_max_db_bytes == 134217728

        monkeypatch.setenv("HISTORY_AUTO_VACUUM_MAX_DB_BYTES", "0")
        get_settings.cache_clear()
        assert get_settings().history_auto_vacuum_max_db_bytes == 0
    finally:
        get_settings.cache_clear()
