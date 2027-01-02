"""全栈性能优化运行时特性开关与可调预算参数（支持 .env 与单测 monkeypatch 即时生效）。"""
from __future__ import annotations

import math
import os


def _bool_flag(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _int_param(name: str, default: int, *, minimum: int = 0, maximum: int = 100_000_000) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        return default
    return max(minimum, min(maximum, val))


def _float_param(name: str, default: float, *, minimum: float = 0.0, maximum: float = 1_000_000.0) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw.strip())
    except ValueError:
        return default
    if not math.isfinite(val):
        return default
    return max(minimum, min(maximum, val))


def perf_event_intel_index_enabled() -> bool:
    return _bool_flag("TAOLI_PERF_EVENT_INTEL_INDEX", True)


def perf_regime_dedup_enabled() -> bool:
    return _bool_flag("TAOLI_PERF_REGIME_DEDUP", True)


def perf_v23_memo_enabled() -> bool:
    return _bool_flag("TAOLI_PERF_V23_MEMO", True)


def perf_v23_tick_seconds() -> float:
    return _float_param("TAOLI_PERF_V23_TICK_SECONDS", 5.0, minimum=1.0, maximum=300.0)


def perf_yield_ms() -> float:
    return _float_param("TAOLI_PERF_YIELD_MS", 15.0, minimum=1.0, maximum=200.0)


def perf_orjson_enabled() -> bool:
    return _bool_flag("TAOLI_PERF_ORJSON", True)


def perf_json_offload_bytes() -> int:
    return _int_param("TAOLI_PERF_JSON_OFFLOAD_BYTES", 131072, minimum=4096, maximum=67_108_864)


def perf_astro_cards_ttl_ms() -> int:
    return _int_param("TAOLI_PERF_ASTRO_CARDS_TTL_MS", 1500, minimum=0, maximum=30_000)


def perf_triage_ttl_ms() -> int:
    return _int_param("TAOLI_PERF_TRIAGE_TTL_MS", 1000, minimum=0, maximum=30_000)


def perf_http_etag_enabled() -> bool:
    return _bool_flag("TAOLI_PERF_HTTP_ETAG", True)


def perf_mobile_astro_cards_serialized_enabled() -> bool:
    return _bool_flag("TAOLI_PERF_MOBILE_ASTRO_CARDS_SERIALIZED", True)


def perf_mobile_summary_ttl_ms() -> int:
    return _int_param("TAOLI_PERF_MOBILE_SUMMARY_TTL_MS", 1000, minimum=0, maximum=1500)


def db_retention_enabled() -> bool:
    return _bool_flag("TAOLI_DB_RETENTION_ENABLED", True)


def shadow_trades_retention_days(default: int = 14) -> int:
    raw = os.getenv("SHADOW_TRADES_RETENTION_DAYS")
    if raw is not None and raw.strip():
        return _int_param("SHADOW_TRADES_RETENTION_DAYS", default, minimum=1, maximum=365)
    return max(1, int(default))


def alert_events_retention_days(default: int = 30) -> int:
    return _int_param("ALERT_EVENTS_RETENTION_DAYS", default, minimum=1, maximum=365)


def semi_snapshots_retention_days(default: int = 7) -> int:
    return _int_param("SEMI_SNAPSHOTS_RETENTION_DAYS", default, minimum=1, maximum=365)
