"""Astro 安全暂停卡短 TTL 草案暂存服务（白名单字段、字节限额、按路线共享锁与在途保护）。"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import time
from typing import Any
from uuid import uuid4

from app.tools.astro_pause_card import validate_and_recompute_plan

MAX_DRAFT_PAYLOAD_BYTES = 32_768

_WHITELIST_PLAN_KEYS = frozenset({
    "event_id",
    "revision",
    "pair_type",
    "pair_name",
    "strategy_intent",
    "buy_exchange",
    "buy_raw_symbol",
    "sell_exchange",
    "sell_raw_symbol",
    "open_spread_pct",
    "close_spread_pct",
    "open_position",
    "close_position",
    "status",
    "disable_open",
    "disable_close",
    "formula_version",
    "max_trade_usdt",
    "leverage",
    "min_notional",
    "max_notional",
    "buy_hl_dex",
    "sell_hl_dex",
    "expires_at_ms",
    "draft_hash",
    "draft_sig",
})


def route_key_for_pair(pair: dict[str, Any]) -> tuple[str, ...]:
    """规范化 Astro 路线键（保留双侧具体 DEX），用于跨草案 ID 共享提交锁防并发双写。"""
    return (
        str(pair.get("name", "")).upper(),
        str(pair.get("type", "")).upper(),
        str(pair.get("buyEx", "")).lower(),
        str(pair.get("sellEx", "")).lower(),
        str(pair.get("aHlDex", "") or "").lower(),
        str(pair.get("bHlDex", "") or "").lower(),
    )


@dataclass
class AstroDraftRecord:
    draft_id: str
    plan: dict[str, Any]
    authoritative_pair: dict[str, Any]
    created_at_ms: int
    expires_at_ms: int
    status: str = "pending"  # pending | submitting | confirmed | failed | unknown | expired
    result_message: str = ""
    confirmed_at_ms: int | None = None
    in_flight_refs: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    @property
    def is_protected(self) -> bool:
        return self.in_flight_refs > 0 or self.status in ("submitting", "unknown")

    def is_expired(self, now_ms: int | None = None) -> bool:
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        return self.expires_at_ms <= ts

    def to_public_dict(self, *, now_ms: int | None = None) -> dict[str, Any]:
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        expired = self.is_expired(ts)
        effective_status = "expired" if (self.status == "pending" and expired) else self.status
        return {
            "draft_id": self.draft_id,
            "event_id": self.plan.get("event_id"),
            "revision": self.plan.get("revision"),
            "pair_name": self.authoritative_pair.get("name"),
            "buy_raw_symbol": self.plan.get("buy_raw_symbol"),
            "sell_raw_symbol": self.plan.get("sell_raw_symbol"),
            "buy_hl_dex": self.plan.get("buy_hl_dex"),
            "sell_hl_dex": self.plan.get("sell_hl_dex"),
            "strategy_intent": self.plan.get("strategy_intent"),
            "open_spread_pct": str(self.plan.get("open_spread_pct")),
            "close_spread_pct": str(self.plan.get("close_spread_pct")),
            "authoritative_pair": dict(self.authoritative_pair),
            "created_at_ms": self.created_at_ms,
            "expires_at_ms": self.expires_at_ms,
            "remaining_sec": max(0, int((self.expires_at_ms - ts) / 1000)),
            "expired": expired,
            "status": effective_status,
            "result_message": self.result_message,
            "confirmed_at_ms": self.confirmed_at_ms,
        }


class AstroDraftStore:
    """有界内存短 TTL 草案池（最多 200 条，保护在途/未明记录绝不被淘汰，按路线共享锁防双写）。"""

    def __init__(self, *, max_items: int = 200, max_ttl_ms: int = 3_600_000) -> None:
        self._max_items = max(16, max_items)
        self._max_ttl_ms = max(60_000, max_ttl_ms)
        self._items: dict[str, AstroDraftRecord] = {}
        self._route_locks: dict[tuple[str, ...], asyncio.Lock] = {}

    def route_lock(self, pair: dict[str, Any]) -> asyncio.Lock:
        key = route_key_for_pair(pair)
        if len(self._route_locks) > 512:
            for k in [k for k, lk in self._route_locks.items() if not lk.locked()][:256]:
                self._route_locks.pop(k, None)
        lk = self._route_locks.get(key)
        if lk is None:
            lk = asyncio.Lock()
            self._route_locks[key] = lk
        return lk

    def _evict_if_needed(self, now_ms: int) -> bool:
        expired_ids = [
            did
            for did, rec in self._items.items()
            if not rec.is_protected and rec.expires_at_ms + 300_000 <= now_ms
        ]
        for did in expired_ids:
            self._items.pop(did, None)
        while len(self._items) >= self._max_items:
            evictable = [r for r in self._items.values() if not r.is_protected]
            if not evictable:
                return False
            oldest = min(evictable, key=lambda r: r.created_at_ms)
            self._items.pop(oldest.draft_id, None)
        return True

    def create(
        self,
        plan: dict[str, Any],
        *,
        now_ms: int | None = None,
        hmac_secret: str = "",
    ) -> tuple[AstroDraftRecord | None, tuple[str, ...]]:
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        # 校验原始载荷字节上限并仅保留白名单契约字段，防止超大任意键常驻内存
        raw_bytes = len(json.dumps(plan, ensure_ascii=False, default=str).encode("utf-8"))
        if raw_bytes > MAX_DRAFT_PAYLOAD_BYTES:
            return None, (f"草案载荷超过大小上限 ({raw_bytes} > {MAX_DRAFT_PAYLOAD_BYTES} bytes)",)

        clean_plan = {k: plan[k] for k in _WHITELIST_PLAN_KEYS if k in plan}
        outcome = validate_and_recompute_plan(clean_plan, now_ms=ts, hmac_secret=hmac_secret)
        if not outcome.ok or outcome.authoritative_pair is None:
            return None, outcome.errors

        exp = int(clean_plan["expires_at_ms"])
        if exp - ts > self._max_ttl_ms:
            return None, (f"草案有效期超限（最大允许 {self._max_ttl_ms // 1000}s）",)

        if not self._evict_if_needed(ts):
            return None, ("草案池已满且全部记录均处于提交/未明保护态，请稍后重试",)

        draft_id = uuid4().hex[:16]
        rec = AstroDraftRecord(
            draft_id=draft_id,
            plan=clean_plan,
            authoritative_pair=dict(outcome.authoritative_pair),
            created_at_ms=ts,
            expires_at_ms=exp,
        )
        self._items[draft_id] = rec
        return rec, ()

    def get(self, draft_id: str) -> AstroDraftRecord | None:
        return self._items.get(draft_id)

    def list_recent(self, *, limit: int = 50, now_ms: int | None = None) -> list[dict[str, Any]]:
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        ordered = sorted(self._items.values(), key=lambda r: r.created_at_ms, reverse=True)
        return [r.to_public_dict(now_ms=ts) for r in ordered[: max(1, min(limit, 200))]]
