import asyncio
import atexit
from collections import OrderedDict
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import sqlite3
from threading import Lock
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request

from app.db.repositories import ShadowTradeRepository
from app.services.shadow_stats import DIMENSIONS, buckets
from app.services.shadow_ledger import STRATEGY_VERSION

router = APIRouter(prefix="/shadow", tags=["shadow"])
_ORIGINAL_CONNECT = sqlite3.connect
_ORIGINAL_REPOSITORY = ShadowTradeRepository
_ORIGINAL_LIST_TRADES = ShadowTradeRepository.list_trades
_ORIGINAL_REPOSITORY_INIT = ShadowTradeRepository.__init__


class _SyncCursor:
    def __init__(self, rows: list[sqlite3.Row]):
        self._rows = rows

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def fetchall(self):
        return self._rows

    async def fetchone(self):
        return self._rows[0] if self._rows else None


class _SyncReadOnlyDb:
    """将同步只读 sqlite3 适配为 ShadowTradeRepository 只读接口，消除每请求建事件循环与 aiosqlite 线程。"""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    def execute(self, sql: str, parameters=()):
        cursor = self._conn.execute(sql, parameters)
        try:
            rows = cursor.fetchall()
        finally:
            cursor.close()
        return _SyncCursor(rows)


_ORIG_SYNC_RO_EXECUTE = _SyncReadOnlyDb.execute


def _configure_read_only(db):
    db.row_factory = sqlite3.Row
    for pragma in ("PRAGMA query_only=ON", "PRAGMA cache_size=-512", "PRAGMA busy_timeout=5000"):
        cursor = db.execute(pragma)
        if cursor is not None and hasattr(cursor, "close"):
            cursor.close()


def _read_from_db(db, method, args):
    coro = getattr(ShadowTradeRepository(_SyncReadOnlyDb(db)), method)(*args)
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    finally:
        coro.close()
    raise RuntimeError("Shadow read unexpectedly suspended")


def _read_once(path, method, args):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        _configure_read_only(db)
        return _read_from_db(db, method, args)


def _read_hooks_are_original():
    return (
        sqlite3.connect is _ORIGINAL_CONNECT
        and ShadowTradeRepository is _ORIGINAL_REPOSITORY
        and ShadowTradeRepository.__init__ is _ORIGINAL_REPOSITORY_INIT
        and ShadowTradeRepository.list_trades is _ORIGINAL_LIST_TRADES
        and _SyncReadOnlyDb.execute is _ORIG_SYNC_RO_EXECUTE
    )


def _fast_read_enabled():
    return os.environ.get("TAOLI_CPU_GC_FAST_PATH", "1") != "0"


class _CommittedReadCache:
    def __init__(self):
        self.lock = Lock()
        self.db: sqlite3.Connection | None = None
        self.file_key = None
        self.version = None
        self.results = OrderedDict()

    def _close(self):
        db, self.db = self.db, None
        self.file_key = self.version = None
        self.results.clear()
        if db is not None:
            db.close()

    def clear(self):
        with self.lock:
            self._close()

    def read(self, path, method, args):
        with self.lock:
            try:
                if not _fast_read_enabled():
                    self._close()
                    return _read_once(path, method, args)
                if not _read_hooks_are_original():
                    self._close()
                    return _read_once(path, method, args)
                resolved = Path(path).resolve()
                stat_before = resolved.stat()
                file_key = (resolved, stat_before.st_dev, stat_before.st_ino)
                if file_key != self.file_key:
                    self._close()
                    parent_before = resolved.parent.stat()
                    self.db = sqlite3.connect(
                        resolved.as_uri() + "?mode=ro", uri=True, check_same_thread=False,
                    )
                    try:
                        stat_after = resolved.stat()
                        parent_after = resolved.parent.stat()
                    except FileNotFoundError:
                        self._close()
                        return _read_once(path, method, args)
                    # A rename away and back can preserve the file's inode while
                    # still changing its metadata or the containing directory.
                    if (
                        (stat_after.st_dev, stat_after.st_ino) != file_key[1:]
                        or stat_after.st_size != stat_before.st_size
                        or stat_after.st_mtime_ns != stat_before.st_mtime_ns
                        or stat_after.st_ctime_ns != stat_before.st_ctime_ns
                        or (parent_after.st_dev, parent_after.st_ino)
                        != (parent_before.st_dev, parent_before.st_ino)
                        or parent_after.st_mtime_ns != parent_before.st_mtime_ns
                        or parent_after.st_ctime_ns != parent_before.st_ctime_ns
                    ):
                        self._close()
                        return _read_once(path, method, args)
                    _configure_read_only(self.db)
                    self.file_key = file_key

                with closing(self.db.execute("PRAGMA data_version")) as cursor:
                    data_version = cursor.fetchone()[0]
                try:
                    wal_stat = resolved.with_name(resolved.name + "-wal").stat()
                    wal_sig = (wal_stat.st_mtime_ns, wal_stat.st_size)
                except FileNotFoundError:
                    wal_sig = None
                version = (data_version, wal_sig)
                if version != self.version:
                    self.results.clear()
                    self.version = version

                if method != "list_trades":
                    return _read_from_db(self.db, method, args)
                key = (method, args)
                if key not in self.results:
                    self.results[key] = _read_from_db(self.db, method, args)
                    if len(self.results) > 16:
                        self.results.popitem(last=False)
                self.results.move_to_end(key)
                return deepcopy(self.results[key])
            except Exception:
                self._close()
                raise


_READ_CACHE = _CommittedReadCache()


def _clear_read_cache():
    _READ_CACHE.clear()


atexit.register(_clear_read_cache)


async def _shutdown_read_cache():
    await asyncio.to_thread(_clear_read_cache)


router.add_event_handler("shutdown", _shutdown_read_cache)


def runtime(request):
    return request.app.state.shadow_runtime


def repository(request):
    if not runtime(request).status()["ready"]:
        raise HTTPException(503, "影子账本数据库尚未就绪")
    return True


async def read_committed(request, method, *args):
    use_cache = _fast_read_enabled() and _read_hooks_are_original()
    if not use_cache:
        await asyncio.to_thread(_clear_read_cache)
    repository(request)  # Keep the existing not-ready response.
    read = _READ_CACHE.read if use_cache else _read_once
    try:
        return await asyncio.to_thread(read, runtime(request).settings.sqlite_path, method, args)
    except Exception:
        runtime(request).error("read_" + method)
        raise HTTPException(503, "影子账本读取暂不可用") from None


@router.get("/status")
async def status(request: Request):
    return runtime(request).status()


@router.get("/trades")
async def trades(request: Request, limit: int = Query(100, ge=1, le=500),
                 status: Literal["open", "closed"] | None = None):
    if not runtime(request).settings.shadow_enabled:
        return []
    return await read_committed(request, "list_trades", limit, status)


@router.get("/buckets")
async def get_buckets(request: Request, dims: str = "variant,pair", since: datetime | None = None,
                      until: datetime | None = None, include_fake: bool = False,
                      strategy_version: str = STRATEGY_VERSION):
    dimensions = [s.strip() for s in dims.split(",") if s.strip()]
    if not set(dimensions) <= DIMENSIONS or len(dimensions) != len(set(dimensions)):
        raise HTTPException(400, "无效或重复的统计维度")
    now = datetime.now(UTC)
    since, until = since or now - timedelta(days=30), until or now
    if since.tzinfo is None or until.tzinfo is None or since > until:
        raise HTTPException(400, "时间范围必须包含时区且起点不晚于终点")
    if not runtime(request).settings.shadow_enabled:
        return []
    repository(request)
    try:
        return await runtime(request).statistics(since.astimezone(UTC), until.astimezone(UTC),
                                                dimensions, include_fake, strategy_version)
    except HTTPException:
        raise
    except Exception:
        runtime(request).error("statistics")
        raise HTTPException(503, "影子账本统计暂不可用") from None
