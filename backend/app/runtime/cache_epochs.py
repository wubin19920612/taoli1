"""高频轮询 API 零脏读双 bump 写世代追踪器与安全弱 ETag / 304 响应构建器。

零脏读不变量（Double-Bump Write Invalidation）：
1. 任何相关写操作在进入时 `epoch += 1`，并在 `finally:` 退出时再次 `epoch += 1`。
2. 只读请求在读取上游/数据库前记录 `epoch_snap = current_*_epoch()`；
   计算完成准备回填缓存时，仅当 `current_*_epoch() == epoch_snap` 才允许写入缓存。
3. 即使并发 GET 在写操作中途启动并完成，写操作结束时的 `finally` bump 也会使该中间代次条目立即永久失效。
"""
from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager

from fastapi.responses import Response

from app.runtime.perf_flags import perf_http_etag_enabled

_astro_cards_epoch: int = 0
_astro_drafts_epoch: int = 0
_triage_signals_epoch: int = 0
_mobile_pins_epoch: int = 0


def current_astro_cards_epoch() -> int:
    return _astro_cards_epoch


def bump_astro_cards_epoch() -> int:
    global _astro_cards_epoch
    _astro_cards_epoch += 1
    return _astro_cards_epoch


def current_astro_drafts_epoch() -> int:
    return _astro_drafts_epoch


def bump_astro_drafts_epoch() -> int:
    global _astro_drafts_epoch, _astro_cards_epoch, _triage_signals_epoch
    _astro_drafts_epoch += 1
    _astro_cards_epoch += 1
    _triage_signals_epoch += 1
    return _astro_drafts_epoch


def current_triage_signals_epoch() -> int:
    return _triage_signals_epoch


def bump_triage_signals_epoch() -> int:
    global _triage_signals_epoch
    _triage_signals_epoch += 1
    return _triage_signals_epoch


def current_mobile_pins_epoch() -> int:
    return _mobile_pins_epoch


def bump_mobile_pins_epoch() -> int:
    global _mobile_pins_epoch
    _mobile_pins_epoch += 1
    return _mobile_pins_epoch


@contextmanager
def mobile_pins_write_guard() -> Iterator[None]:
    bump_mobile_pins_epoch()
    try:
        yield
    finally:
        bump_mobile_pins_epoch()


@contextmanager
def astro_cards_write_guard() -> Iterator[None]:
    bump_astro_cards_epoch()
    try:
        yield
    finally:
        bump_astro_cards_epoch()


@contextmanager
def astro_drafts_write_guard() -> Iterator[None]:
    bump_astro_drafts_epoch()
    try:
        yield
    finally:
        bump_astro_drafts_epoch()


@contextmanager
def triage_signals_write_guard() -> Iterator[None]:
    bump_triage_signals_epoch()
    try:
        yield
    finally:
        bump_triage_signals_epoch()


def compute_weak_etag(raw_bytes: bytes) -> str:
    digest = hashlib.blake2b(raw_bytes, digest_size=8).hexdigest()
    return f'W/"{digest}"'


def if_none_match_matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match or not etag:
        return False
    for raw_token in if_none_match.split(","):
        token = raw_token.strip()
        if token == etag:
            return True
    return False


def build_json_or_304_response(
    raw_bytes: bytes,
    *,
    etag: str,
    if_none_match: str | None = None,
    allow_etag: bool = True,
) -> Response:
    if allow_etag and perf_http_etag_enabled():
        headers = {
            "ETag": etag,
            "Cache-Control": "private, no-cache, must-revalidate",
            "Vary": "Cookie",
        }
        if if_none_match_matches(if_none_match, etag):
            return Response(status_code=304, headers=headers)
        return Response(
            content=raw_bytes,
            status_code=200,
            media_type="application/json",
            headers=headers,
        )
    return Response(
        content=raw_bytes,
        status_code=200,
        media_type="application/json",
    )
