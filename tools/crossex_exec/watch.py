"""有向原始市场对的内存盯盘状态。调度由协调器逐轮推进。"""
from dataclasses import dataclass


MAX_WATCH_CANDIDATES = 8
WATCH_OFFSETS = (1.0, 3.0, 6.0, 10.0)
RECOVERABLE = {'review_rejected', 'size_too_small', 'book_skew', 'book_stale', 'not_single_venue_outlier'}


@dataclass
class WatchCandidate:
    trigger_id: str
    key: tuple[str, str]
    payload: dict
    claimed_at: float
    expires_at: float
    config_version: int
    pause_epoch: tuple[int, int]
    last_reason: str
    attempts: int = 1

    @property
    def next_at(self):
        return self.claimed_at + WATCH_OFFSETS[self.attempts - 1]
