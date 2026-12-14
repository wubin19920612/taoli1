"""应急 WS 租约。仅协调线程修改，物理占用和退订 ACK 屏障由 WsBooks 管理。"""
from collections import Counter
from dataclasses import dataclass, field, replace
import math
import time

from .policy import Instrument
from .ws_books import LEASE_EXCHANGES


REQUESTED = "REQUESTED"
WARMING = "WARMING"
READY = "READY"
BOUND = "BOUND"
PINNED = "PINNED"
DRAINING = "DRAINING"
FAILED = "FAILED"
FREE = "FREE"


@dataclass(slots=True)
class Lease:
    lease_id: int
    generation: int
    keys: tuple[str, ...]
    insts: tuple[Instrument, ...]
    created_at: float
    expires_at: float
    started_mono: float
    owner_pair_id: str | None = None
    state: str = REQUESTED
    ready_keys: set[str] = field(default_factory=set)
    ttl_s: float = 60.0
    w7_gen: int = 0
    expires_mono: float = 0.0

    def is_expired(self, now, mono) -> bool:
        return now >= self.expires_at or (self.expires_mono > 0 and mono >= self.expires_mono)

    @property
    def unbound(self):
        return self.state in (WARMING, READY)


@dataclass(frozen=True, slots=True)
class LeaseEvent:
    lease_id: int
    generation: int
    kind: str
    keys: tuple[str, ...]
    owner_pair_id: str | None
    reason: str


class LeaseTable:
    def __init__(self, ws_books, *, capacity_total=184, max_emergency_slots=16,
                 warming_timeout_s=8.0, default_ttl_s=60.0, clock=time.time, mono=time.monotonic):
        self.ws_books = ws_books
        self.capacity_total = capacity_total
        self.max_emergency_slots = max_emergency_slots
        self.warming_timeout_s = warming_timeout_s
        self.default_ttl_s = default_ttl_s
        self._clock = clock
        self._mono = mono
        self._leases = {}
        self._released = Counter()

    def _active_keys(self):
        return {key for lease in self._leases.values() for key in lease.keys}

    def request(self, insts, *, owner_pair_id=None, ttl_s=None, w7_gen=0) -> Lease | None:
        ttl = self.default_ttl_s if ttl_s is None else ttl_s
        try:
            insts = tuple(insts)
            if not insts or not math.isfinite(ttl) or ttl <= 0:
                return None
            ttl = float(ttl)
            if any(not isinstance(i, Instrument) or i.market.exchange not in LEASE_EXCHANGES for i in insts):
                return None
            keys = {i.market.key for i in insts}
        except (TypeError, AttributeError, ValueError, OverflowError):
            return None
        # 同一物理槽的多代引用只占一份配额。
        if len(keys | self._active_keys()) > self.max_emergency_slots:
            return None
        insts = tuple(replace(i) for i in insts)
        now, started = self._clock(), self._mono()
        grant = self.ws_books.try_lease(insts, ttl_s=ttl, capacity_total=self.capacity_total)
        if grant is None:
            return None
        lease = Lease(grant.generation, grant.generation, grant.keys, insts, now, now + ttl,
                      started, owner_pair_id, ttl_s=ttl, w7_gen=w7_gen, expires_mono=started + ttl)
        lease.state = WARMING
        self._leases[lease.lease_id] = lease
        return lease

    @staticmethod
    def _event(lease, reason):
        return LeaseEvent(lease.lease_id, lease.generation, lease.state, lease.keys,
                          lease.owner_pair_id, reason)

    def tick(self, now, *, max_age=1.0, max_skew_ms=500.0) -> list[LeaseEvent]:
        events = []
        mono = self._mono()
        # 同槽多代共享本拍读数，避免重复取 WS 锁或得到相互矛盾的就绪结果。
        ready = {}
        for lease in tuple(self._leases.values()):
            if lease.unbound and lease.is_expired(now, mono):
                events.append(self._drain(lease, "ttl_expired"))
                continue
            for inst in lease.insts:
                key = inst.market.key
                if key not in ready:
                    ready[key] = self.ws_books.lease_ready(
                        inst, now, max_age=max_age, max_skew_ms=max_skew_ms) is not None
            lease.ready_keys = {key for key in lease.keys if ready[key]}
            elapsed = max(mono - lease.started_mono, now - lease.created_at)
            if lease.state == WARMING and elapsed > self.warming_timeout_s:
                lease.state = FAILED
                events.append(self._event(lease, "warming_timeout"))
                events.append(self._drain(lease, "warming_timeout"))
            elif lease.state == WARMING and len(lease.ready_keys) == len(lease.keys):
                lease.state = READY
                events.append(self._event(lease, "books_ready"))
        return events

    def bind(self, lease_id, pair_id, *, now=None, mono=None) -> bool:
        lease = self._leases.get(lease_id)
        if lease is None or pair_id is None or lease.owner_pair_id not in (None, pair_id):
            return False
        if lease.is_expired(self._clock() if now is None else now, self._mono() if mono is None else mono):
            return False
        if lease.state in (BOUND, PINNED):
            return True
        if lease.state != READY or len(lease.ready_keys) != len(lease.keys):
            return False
        lease.owner_pair_id = pair_id
        lease.state = BOUND
        return True

    def pin(self, lease_id, pair_id) -> bool:
        lease = self._leases.get(lease_id)
        if lease is None or lease.state not in (BOUND, PINNED) or lease.owner_pair_id != pair_id:
            return False
        lease.state = PINNED
        return True

    def _drain(self, lease, reason):
        lease.state = DRAINING
        event = self._event(lease, reason)
        self.ws_books.release_lease(lease.generation)
        # 逻辑引用已释放，物理槽仍由 WsBooks 计入 unsub_pending，直到 ACK。
        del self._leases[lease.lease_id]
        lease.state = FREE
        self._released[reason] += 1
        return event

    def release(self, lease_id, reason="done") -> bool:
        lease = self._leases.get(lease_id)
        if lease is None:
            return False
        self._drain(lease, reason)
        return True

    def release_unbound(self, reason="mem_hard") -> int:
        ids = [lease.lease_id for lease in self._leases.values() if lease.unbound]
        return sum(self.release(lease_id, reason) for lease_id in ids)

    def find_by_pair(self, pair_id) -> list[Lease]:
        return [lease for lease in self._leases.values() if lease.owner_pair_id == pair_id]

    def ready_leases(self) -> list[Lease]:
        return [lease for lease in self._leases.values()
                if lease.state == READY and len(lease.ready_keys) == len(lease.keys)]

    def snapshot_metrics(self) -> dict:
        return dict(active_leases=len(self._leases), active_slots=len(self._active_keys()),
                    states=dict(Counter(lease.state for lease in self._leases.values())),
                    released=dict(self._released))
