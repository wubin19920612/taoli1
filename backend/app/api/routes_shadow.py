import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
import sqlite3
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request

from app.db.repositories import ShadowTradeRepository
from app.services.shadow_stats import DIMENSIONS, buckets
from app.services.shadow_ledger import STRATEGY_VERSION

router = APIRouter(prefix="/shadow", tags=["shadow"])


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


def runtime(request):
    return request.app.state.shadow_runtime


def repository(request):
    if not runtime(request).status()["ready"]:
        raise HTTPException(503, "影子账本数据库尚未就绪")
    return True


async def read_committed(request, method, *args):
    repository(request)  # Keep the existing not-ready response.
    uri = Path(runtime(request).settings.sqlite_path).resolve().as_uri() + "?mode=ro"

    def read():
        # Each request owns its read-only connection on the worker thread and closes it before returning.
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA cache_size=-512")
            db.execute("PRAGMA busy_timeout=5000")
            coro = getattr(ShadowTradeRepository(_SyncReadOnlyDb(db)), method)(*args)
            try:
                coro.send(None)
            except StopIteration as done:
                return done.value
            finally:
                coro.close()
            raise RuntimeError("Shadow read unexpectedly suspended")

    try:
        return await asyncio.to_thread(read)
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
