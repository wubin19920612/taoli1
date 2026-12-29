"""待判信号快照回溯与通知验真聚合服务（#T062，零新增 DB 表 / 零额外 REST 权重）。

复用现有 `semi_snapshots` + `semi_outcomes` 与 `SemiOutcomeTracker` 内存态：
- 仅筛选进过「待判」的可做信号（tier in {'S', 'J'}），严格排除观察池 O 级、NEG_SAMPLE 与 USER_ACTION；
- 按 (symbol, primary_route_key) 做 10 分钟闪退重进合并防抖，追踪首次进入、最后可见/退出、持续时长与峰值价差；
- 融合内存实时盘口（零 I/O）与已落库实结资费/MFE/MAE 计算「若当时进场至今估算净盈亏」与 4 档通知有效性结论。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
import json
from math import isfinite
import time
from typing import Any, Callable, Mapping, Sequence

import aiosqlite

from app.models.market import MarketSnapshot, MarketType
from app.models.settings import canonical_triage_route_key
from app.services.mobile_summary import executable_price, spread_pct

SNAPSHOT_DEBOUNCE_MS = 10 * 60 * 1000  # 10 分钟闪退重进防抖窗口
MAX_SNAPSHOT_SCAN_ROWS = 5_000
STILL_HIGH_MIN_OPEN_PCT = 0.80
STILL_HIGH_RETENTION_RATIO = 0.55
EFFECTIVE_PNL_THRESHOLD_PCT = 0.30
OFFLINE_GRACE_SECONDS = 180.0
ALLOWED_REPLAY_HOURS: frozenset[int] = frozenset({6, 24, 72})
_QUERY_EVENTS: tuple[str, ...] = ("ENTER", "TIER_CHANGE", "PRIMARY_SWITCH", "CLOSE", "MATERIAL", "SETTLE")
_VERDICT_LABELS: dict[str, str] = {
    "IN_QUEUE": "仍在窗口",
    "EFFECTIVE": "通知有效",
    "STILL_HIGH": "仍在高位",
    "FALSE_PULSE": "假脉冲",
}
_VENUE_SHORT_MAP: dict[str, str] = {
    "binance": "BN",
    "bybit": "BY",
    "bitget": "BG",
    "okx": "OKX",
    "gate": "Gate",
    "hyperliquid": "HL",
    "lighter": "LT",
    "aster": "AST",
}


def _finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if isfinite(f) else None


def _round_opt(val: float | None, digits: int = 4) -> float | None:
    return round(val, digits) if (val is not None and isfinite(val)) else None


def _short_venue(exchange: str | None, hl_dex: str | None = None, raw_symbol: str | None = None) -> str:
    ex = (exchange or "").strip().lower().removeprefix("gc-")
    label = _VENUE_SHORT_MAP.get(ex, ex.upper() or "?")
    if ex == "hyperliquid":
        dex = (hl_dex or "").strip().lower()
        if not dex and raw_symbol and ":" in raw_symbol:
            dex = raw_symbol.partition(":")[0].strip().lower()
        if dex and dex != "main":
            return f"HL:{dex}"
    return label


def format_compact_route_label(route: Mapping[str, Any]) -> str:
    b_ex = str(route.get("buy_exchange") or "")
    s_ex = str(route.get("sell_exchange") or "")
    b_mt = str(route.get("buy_market_type") or "future").strip().lower()
    s_mt = str(route.get("sell_market_type") or "future").strip().lower()
    b_lbl = _short_venue(b_ex, route.get("buy_hl_dex"), route.get("buy_raw_symbol"))
    s_lbl = _short_venue(s_ex, route.get("sell_hl_dex"), route.get("sell_raw_symbol"))
    if b_mt == "spot":
        b_lbl = f"{b_lbl}现"
    if s_mt == "spot":
        s_lbl = f"{s_lbl}现"
    return f"{b_lbl} → {s_lbl}"


def _route_key_from_dict(route: Mapping[str, Any], *, symbol: str, fallback: str = "") -> str:
    b_ex = str(route.get("buy_exchange") or "").strip().lower()
    s_ex = str(route.get("sell_exchange") or "").strip().lower()
    if not b_ex or not s_ex:
        return fallback
    return canonical_triage_route_key(
        symbol=str(route.get("symbol") or symbol).strip().upper(),
        buy_exchange=b_ex,
        buy_market_type=str(route.get("buy_market_type") or "future").strip().lower(),
        buy_raw_symbol=route.get("buy_raw_symbol"),
        buy_hl_dex=route.get("buy_hl_dex"),
        sell_exchange=s_ex,
        sell_market_type=str(route.get("sell_market_type") or "future").strip().lower(),
        sell_raw_symbol=route.get("sell_raw_symbol"),
        sell_hl_dex=route.get("sell_hl_dex"),
    )


def _normalize_route_dict(raw_route: Mapping[str, Any] | None, *, symbol: str) -> dict[str, Any]:
    r = raw_route if isinstance(raw_route, Mapping) else {}
    b_mt = str(r.get("buy_market_type") or "future").strip().lower()
    s_mt = str(r.get("sell_market_type") or "future").strip().lower()
    pair_type = str(r.get("pair_type") or ("SF" if (b_mt == "spot" or s_mt == "spot") else "FF")).strip().upper()
    return {
        "symbol": symbol,
        "pair_type": pair_type,
        "buy_exchange": str(r.get("buy_exchange") or "").strip().lower(),
        "buy_market_type": b_mt,
        "buy_raw_symbol": r.get("buy_raw_symbol"),
        "buy_hl_dex": r.get("buy_hl_dex"),
        "sell_exchange": str(r.get("sell_exchange") or "").strip().lower(),
        "sell_market_type": s_mt,
        "sell_raw_symbol": r.get("sell_raw_symbol"),
        "sell_hl_dex": r.get("sell_hl_dex"),
    }


def _safe_parse_features(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _source_from_flags(has_legacy: bool, has_v23: bool, tier: str) -> tuple[str, str]:
    if has_legacy and has_v23:
        return "both", f"双中·{tier}"
    if has_v23:
        return "v23_only", f"v2.3·{tier}"
    return "legacy_only", f"仅旧·{tier}"


def _classify_verdict(
    *,
    in_queue: bool,
    est_pnl_now_pct: float | None,
    mfe_pct: float | None,
    entry_open_spread_pct: float | None,
    now_open_spread_pct: float | None,
) -> tuple[str, str]:
    if in_queue:
        return "IN_QUEUE", _VERDICT_LABELS["IN_QUEUE"]
    if (
        (est_pnl_now_pct is not None and est_pnl_now_pct >= EFFECTIVE_PNL_THRESHOLD_PCT)
        or (mfe_pct is not None and mfe_pct >= EFFECTIVE_PNL_THRESHOLD_PCT)
    ):
        return "EFFECTIVE", _VERDICT_LABELS["EFFECTIVE"]
    if (
        now_open_spread_pct is not None
        and now_open_spread_pct >= STILL_HIGH_MIN_OPEN_PCT
        and (
            entry_open_spread_pct is None
            or entry_open_spread_pct <= 0.0
            or now_open_spread_pct >= entry_open_spread_pct * STILL_HIGH_RETENTION_RATIO
        )
    ):
        return "STILL_HIGH", _VERDICT_LABELS["STILL_HIGH"]
    return "FALSE_PULSE", _VERDICT_LABELS["FALSE_PULSE"]


def _extract_row_open_spread(feat: Mapping[str, Any]) -> float | None:
    for key in ("open_exec_pct", "open_spread_pct"):
        val = _finite_float(feat.get(key))
        if val is not None:
            return val
    return None


def _extract_row_peak_spread(feat: Mapping[str, Any]) -> float | None:
    vals = [
        _finite_float(feat.get("peak_open_spread_pct")),
        _finite_float(feat.get("open_exec_pct")),
        _finite_float(feat.get("open_spread_pct")),
    ]
    finite_vals = [v for v in vals if v is not None]
    return max(finite_vals) if finite_vals else None


def _compute_live_quote(
    route: Mapping[str, Any],
    *,
    app_state: Any,
    store: Any,
    pf_mem: Any,
    now_dt: datetime,
    stale_after: float,
    in_queue: bool,
    lookup_leg_market: Callable[..., MarketSnapshot | None],
    is_market_fresh: Callable[[MarketSnapshot, datetime, float], tuple[bool, float]],
    apply_bbo_overlay: Callable[..., MarketSnapshot],
    timestamp_age_seconds: Callable[[datetime | None, datetime], float],
    premium_fn: Callable[..., tuple[float | None, float | None, str, bool]],
) -> dict[str, Any]:
    empty = {
        "open_spread_pct": None,
        "close_spread_pct": None,
        "buy_premium_pct": None,
        "sell_premium_pct": None,
        "premium_diff_pct": None,
        "buy_funding_rate_pct": None,
        "sell_funding_rate_pct": None,
        "buy_funding_interval_hours": None,
        "sell_funding_interval_hours": None,
        "net_funding_hourly_pct": None,
        "in_queue": in_queue,
        "stale": False,
    }
    if store is None:
        return empty
    b_ex = str(route.get("buy_exchange") or "")
    s_ex = str(route.get("sell_exchange") or "")
    if not b_ex or not s_ex:
        return empty
    symbol = str(route.get("symbol") or "")
    b_mt = str(route.get("buy_market_type") or "future").strip().lower()
    s_mt = str(route.get("sell_market_type") or "future").strip().lower()
    buy_is_spot = b_mt == "spot"
    sell_is_spot = s_mt == "spot"

    stale = False
    buy_mkt: MarketSnapshot | None = None
    sell_mkt: MarketSnapshot | None = None

    for is_buy, ex, mt, raw_sym, hl_dex in (
        (True, b_ex, b_mt, route.get("buy_raw_symbol"), route.get("buy_hl_dex")),
        (False, s_ex, s_mt, route.get("sell_raw_symbol"), route.get("sell_hl_dex")),
    ):
        raw = lookup_leg_market(
            store,
            symbol=symbol,
            exchange=ex,
            market_type=mt,
            raw_symbol=raw_sym,
            hl_dex=hl_dex,
        )
        if raw is None:
            return empty
        fresh, age_s = is_market_fresh(raw, now_dt, stale_after)
        if fresh:
            mkt = apply_bbo_overlay(raw, app_state=app_state, now=now_dt, stale_after=stale_after)
        else:
            eff_age = max(age_s, timestamp_age_seconds(raw.timestamp, now_dt))
            if eff_age > OFFLINE_GRACE_SECONDS:
                return empty
            mkt = raw
            stale = True
        if is_buy:
            buy_mkt = mkt
        else:
            sell_mkt = mkt

    if buy_mkt is None or sell_mkt is None:
        return empty

    out = dict(empty)
    out["stale"] = stale

    b_ask = executable_price(buy_mkt, "ask")
    s_bid = executable_price(sell_mkt, "bid")
    b_bid = executable_price(buy_mkt, "bid")
    s_ask = executable_price(sell_mkt, "ask")
    if b_ask is not None and s_bid is not None and min(b_ask, s_bid) > 0 and max(b_ask, s_bid) / min(b_ask, s_bid) <= 5.0:
        out["open_spread_pct"] = _round_opt(spread_pct(b_ask, s_bid), 4)
    if b_bid is not None and s_ask is not None and min(b_bid, s_ask) > 0 and max(b_bid, s_ask) / min(b_bid, s_ask) <= 5.0:
        out["close_spread_pct"] = _round_opt(spread_pct(b_bid, s_ask), 4)

    def _fill_leg(prefix: str, mkt: MarketSnapshot, is_spot: bool) -> tuple[float | None, float | None]:
        if is_spot or mkt.market_type == MarketType.SPOT:
            return None, None
        prem, _raw, src, _den = premium_fn(mkt, memory=pf_mem, now=now_dt)
        if src != "missing" and prem is not None and isfinite(prem):
            out[f"{prefix}_premium_pct"] = round(float(prem), 4)
        rate = _finite_float(mkt.funding_rate_pct)
        iv = _finite_float(mkt.funding_interval_hours)
        if rate is not None:
            out[f"{prefix}_funding_rate_pct"] = round(rate, 4)
        if iv is not None and iv > 0:
            out[f"{prefix}_funding_interval_hours"] = int(round(iv)) if abs(iv - round(iv)) < 1e-6 else round(iv, 2)
        return rate, (iv if iv is not None and iv > 0 else 8.0)

    b_rate, b_iv = _fill_leg("buy", buy_mkt, buy_is_spot)
    s_rate, s_iv = _fill_leg("sell", sell_mkt, sell_is_spot)

    if not buy_is_spot and not sell_is_spot:
        bp = out["buy_premium_pct"]
        sp = out["sell_premium_pct"]
        if bp is not None and sp is not None:
            out["premium_diff_pct"] = round(float(sp) - float(bp), 4)

    hourly_terms: list[float] = []
    if not buy_is_spot and b_rate is not None and b_iv:
        hourly_terms.append(-b_rate / b_iv)
    if not sell_is_spot and s_rate is not None and s_iv:
        hourly_terms.append(s_rate / s_iv)
    if hourly_terms:
        out["net_funding_hourly_pct"] = round(sum(hourly_terms), 4)

    return out


async def build_triage_snapshots_payload(
    *,
    db: aiosqlite.Connection | None,
    hours: int = 24,
    limit: int = 120,
    now_ms: int | None = None,
    app_state: Any = None,
    store: Any = None,
    pf_mem: Any = None,
    feedback_store: Any = None,
    shadow_svc: Any = None,
    legacy_actionable_keys: frozenset[str] = frozenset(),
    stale_after: float = 30.0,
    lookup_leg_market: Callable[..., MarketSnapshot | None],
    is_market_fresh: Callable[[MarketSnapshot, datetime, float], tuple[bool, float]],
    apply_bbo_overlay: Callable[..., MarketSnapshot],
    timestamp_age_seconds: Callable[[datetime | None, datetime], float],
    premium_fn: Callable[..., tuple[float | None, float | None, str, bool]],
) -> dict[str, Any]:
    """构建只读「待判信号快照回溯与通知验真」响应体（Web / Mobile 共享真源）。"""
    eff_hours = int(hours)
    if eff_hours not in ALLOWED_REPLAY_HOURS:
        raise ValueError(f"Unsupported hours: {hours!r}")
    eff_limit = max(1, min(300, int(limit)))
    ts_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    now_dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC)
    cutoff_ms = ts_ms - eff_hours * 3_600_000

    empty_resp = {
        "generated_at_ms": ts_ms,
        "hours": eff_hours,
        "limit": eff_limit,
        "truncated": False,
        "summary": {
            "symbol_count": 0,
            "occurrence_count": 0,
            "in_queue_count": 0,
            "effective_count": 0,
            "still_high_count": 0,
            "false_pulse_count": 0,
            "evaluated_count": 0,
            "effective_rate_pct": 0.0,
        },
        "groups": [],
        "occurrences": [],
    }
    if db is None:
        return empty_resp

    # 提取当前影子引擎的在队分类（零写操作，仅读内存态；严格过滤 watch 与 O 级）
    comp = shadow_svc.get_comparison_payload() if shadow_svc is not None and hasattr(shadow_svc, "get_comparison_payload") else {}
    both_live_keys: set[str] = set()
    v23_only_live_keys: set[str] = set()
    legacy_blocked_live_keys: set[str] = set()
    v23_mode = str((comp.get("mode") if isinstance(comp, Mapping) else "") or getattr(shadow_svc, "mode", "off") or "off").lower()
    if isinstance(comp, Mapping) and comp.get("enabled"):
        for row in comp.get("both_matched") or ():
            if not isinstance(row, Mapping) or not row.get("route_key"):
                continue
            rk_row = str(row["route_key"])
            leg_q = str(((row.get("legacy") if isinstance(row.get("legacy"), Mapping) else {}) or {}).get("legacy_queue") or "").lower()
            v23_tier = str(((row.get("v23") if isinstance(row.get("v23"), Mapping) else {}) or {}).get("tier") or "").upper()
            if leg_q == "actionable" and v23_tier in {"S", "J"}:
                both_live_keys.add(rk_row)
            elif v23_tier in {"S", "J"}:
                # 旧仅 watch 但 v2.3 评为 S/J -> 归入 v2.3 独有可做
                v23_only_live_keys.add(rk_row)
        for row in comp.get("v23_only_added") or ():
            if not isinstance(row, Mapping):
                continue
            v23_obj = row.get("v23") if isinstance(row.get("v23"), Mapping) else {}
            if str(v23_obj.get("tier") or "").upper() in {"S", "J"} and row.get("route_key"):
                v23_only_live_keys.add(str(row["route_key"]))
        for row in comp.get("legacy_only_blocked") or ():
            if not isinstance(row, Mapping) or not row.get("route_key"):
                continue
            leg_q = str(((row.get("legacy") if isinstance(row.get("legacy"), Mapping) else {}) or {}).get("legacy_queue") or "").lower()
            if leg_q == "actionable":
                legacy_blocked_live_keys.add(str(row["route_key"]))

    live_v23_waves = (
        shadow_svc.get_snapshot_wave_overlay()
        if shadow_svc is not None and hasattr(shadow_svc, "get_snapshot_wave_overlay")
        else {}
    )
    if v23_mode == "active":
        # active 接管模式下仅认 v2.3 S/J 放行路线，排除已被 v2.3 拦截的旧键
        active_queue_keys = set(both_live_keys) | set(v23_only_live_keys)
    else:
        active_queue_keys = set(legacy_actionable_keys) | set(both_live_keys) | set(v23_only_live_keys)

    # 查询最近时间窗内关键生命周期快照（严排 NEG_SAMPLE / USER_ACTION）
    placeholders = ",".join("?" for _ in _QUERY_EVENTS)
    async with db.execute(
        f"""
        SELECT id, ts_ms, event, group_key, wave_id, signal_id, symbol, tier, family,
               h_star, v_star, score, primary_route_key, features_json
        FROM semi_snapshots
        WHERE event IN ({placeholders}) AND ts_ms >= ?
        ORDER BY ts_ms DESC, id DESC
        LIMIT ?
        """,
        (*_QUERY_EVENTS, cutoff_ms, MAX_SNAPSHOT_SCAN_ROWS),
    ) as cur:
        raw_rows = await cur.fetchall()

    if not raw_rows:
        return empty_resp

    # 反序按时间升序做 10m 防抖波次合并
    ordered_rows = list(reversed(raw_rows))
    occurrences_asc: list[dict[str, Any]] = []
    open_by_pair: dict[tuple[str, str], dict[str, Any]] = {}
    by_wave_id: dict[str, dict[str, Any]] = {}

    for row in ordered_rows:
        snap_id = int(row["id"])
        r_ts = int(row["ts_ms"])
        event = str(row["event"] or "").upper()
        wave_id = str(row["wave_id"] or "")
        symbol = str(row["symbol"] or "").strip().upper()
        tier = str(row["tier"] or "").upper()
        raw_route_key = str(row["primary_route_key"] or "").strip()
        feat = _safe_parse_features(row["features_json"])
        route = _normalize_route_dict(feat.get("route"), symbol=symbol)
        route_key = _route_key_from_dict(route, symbol=symbol, fallback=raw_route_key)
        pair_key = (symbol, route_key)
        is_v23_src = str(feat.get("source_engine") or "").strip().lower() == "v23_shadow" or wave_id.startswith("v23:")

        if event == "CLOSE":
            target = by_wave_id.get(wave_id) if wave_id else None
            if target is None:
                cand = open_by_pair.get(pair_key)
                if cand is not None and (r_ts - cand["last_seen_ms"]) <= SNAPSHOT_DEBOUNCE_MS:
                    target = cand
            if target is not None:
                target["snapshot_ids"].append(snap_id)
                target["last_seen_ms"] = max(target["last_seen_ms"], r_ts)
                target["exited_at_ms"] = max(target["exited_at_ms"] or 0, r_ts)
                peak_c = _extract_row_peak_spread(feat)
                if peak_c is not None:
                    target["peak_open_spread_pct"] = (
                        max(target["peak_open_spread_pct"], peak_c)
                        if target["peak_open_spread_pct"] is not None
                        else peak_c
                    )
                if feat.get("close_reason") and not target["close_reason"]:
                    target["close_reason"] = str(feat.get("close_reason"))
            continue

        # 严格过滤：只记录进过待判的 S / J 级，严禁 O 级或 DROPPED 建波次
        if tier not in {"S", "J"}:
            continue

        existing = open_by_pair.get(pair_key)
        if existing is not None and (r_ts - existing["last_seen_ms"]) <= SNAPSHOT_DEBOUNCE_MS:
            occ = existing
            occ["snapshot_ids"].append(snap_id)
            occ["last_seen_ms"] = max(occ["last_seen_ms"], r_ts)
            if event in {"ENTER", "TIER_CHANGE", "PRIMARY_SWITCH", "SETTLE"}:
                occ["exited_at_ms"] = None
            if tier == "S":
                occ["tier"] = "S"
            occ["has_v23"] = occ["has_v23"] or is_v23_src
            occ["has_legacy"] = occ["has_legacy"] or (not is_v23_src)
            peak_val = _extract_row_peak_spread(feat)
            if peak_val is not None:
                occ["peak_open_spread_pct"] = (
                    max(occ["peak_open_spread_pct"], peak_val)
                    if occ["peak_open_spread_pct"] is not None
                    else peak_val
                )
            if occ["entry_open_spread_pct"] is None:
                occ["entry_open_spread_pct"] = _extract_row_open_spread(feat)
            if not occ["route"].get("buy_exchange") and route.get("buy_exchange"):
                occ["route"] = route
            if not occ["sub_track"] and feat.get("sub_track"):
                occ["sub_track"] = str(feat.get("sub_track"))
            if not occ["sub_track_badge"] and feat.get("sub_track_badge"):
                occ["sub_track_badge"] = str(feat.get("sub_track_badge"))
            if occ["entry_carry_8h_pct"] is None and _finite_float(feat.get("carry_8h_pct")) is not None:
                occ["entry_carry_8h_pct"] = _finite_float(feat.get("carry_8h_pct"))
            if wave_id:
                by_wave_id[wave_id] = occ
        else:
            entry_open = _extract_row_open_spread(feat)
            entry_peak = _extract_row_peak_spread(feat)
            entry_cost = _finite_float(feat.get("cost_pct"))
            occ = {
                "id": f"{wave_id or snap_id}:{snap_id}",
                "snapshot_id": snap_id,
                "snapshot_ids": [snap_id],
                "wave_id": wave_id,
                "signal_id": str(row["signal_id"]) if row["signal_id"] else None,
                "symbol": symbol,
                "pair_type": route["pair_type"],
                "route_key": route_key,
                "route": route,
                "first_seen_ms": r_ts,
                "last_seen_ms": r_ts,
                "exited_at_ms": None,
                "tier": tier,
                "has_v23": is_v23_src,
                "has_legacy": not is_v23_src,
                "sub_track": str(feat.get("sub_track")) if feat.get("sub_track") else None,
                "sub_track_badge": str(feat.get("sub_track_badge")) if feat.get("sub_track_badge") else None,
                "entry_open_spread_pct": entry_open,
                "peak_open_spread_pct": entry_peak,
                "entry_cost_pct": max(0.0, entry_cost) if entry_cost is not None else 0.15,
                "entry_carry_8h_pct": _finite_float(feat.get("carry_8h_pct")),
                "close_reason": None,
                "v_star": _finite_float(row["v_star"]),
                "h_star": str(row["h_star"] or ""),
            }
            occurrences_asc.append(occ)
            open_by_pair[pair_key] = occ
            if wave_id:
                by_wave_id[wave_id] = occ

    if not occurrences_asc:
        return empty_resp

    # 融合 v2.3 内存态的实时峰值与最后活跃时间（避免尚未落盘 CLOSE 时的滞后）
    for occ in occurrences_asc:
        rk = occ["route_key"]
        ov = live_v23_waves.get(rk)
        if isinstance(ov, Mapping) and ov.get("wave_id") == occ["wave_id"]:
            ov_last = ov.get("last_seen_ms")
            if isinstance(ov_last, (int, float)) and ov_last > occ["last_seen_ms"]:
                occ["last_seen_ms"] = int(ov_last)
            ov_peak = _finite_float(ov.get("peak_open_spread_pct"))
            if ov_peak is not None:
                occ["peak_open_spread_pct"] = (
                    max(occ["peak_open_spread_pct"], ov_peak)
                    if occ["peak_open_spread_pct"] is not None
                    else ov_peak
                )
            if ov.get("active"):
                occ["exited_at_ms"] = None

    # 为同标的所有出现按时间升序编排 #1..#N
    sym_seq_counter: dict[str, int] = defaultdict(int)
    for occ in occurrences_asc:
        sym_seq_counter[occ["symbol"]] += 1
        occ["group_seq"] = sym_seq_counter[occ["symbol"]]

    # 按时间倒序截断到 eff_limit（同时保留每组最新状态）
    truncated = len(occurrences_asc) > eff_limit
    selected_desc = list(reversed(occurrences_asc))[:eff_limit]

    # 识别每个 (symbol, route_key) 的「最新一次出现」，仅最新一次且路线仍在待判队列才标 IN_QUEUE
    latest_occ_id_by_route: dict[tuple[str, str], str] = {}
    for occ in selected_desc:
        pk = (occ["symbol"], occ["route_key"])
        if pk not in latest_occ_id_by_route:
            latest_occ_id_by_route[pk] = occ["id"]

    # 批量读取 semi_outcomes 已落库实结资费 / MFE / MAE
    all_snap_ids = sorted({sid for occ in selected_desc for sid in occ["snapshot_ids"]})
    outcomes_by_snap: dict[int, list[Mapping[str, Any]]] = defaultdict(list)
    for i in range(0, len(all_snap_ids), 500):
        chunk = all_snap_ids[i : i + 500]
        ph = ",".join("?" for _ in chunk)
        async with db.execute(
            f"""
            SELECT snapshot_id, horizon_m, pnl_end, funding_realized, settled_n, mfe_pct, mae_pct
            FROM semi_outcomes
            WHERE snapshot_id IN ({ph})
            ORDER BY horizon_m ASC
            """,
            chunk,
        ) as cur:
            for o_row in await cur.fetchall():
                outcomes_by_snap[int(o_row["snapshot_id"])].append(dict(o_row))

    tracker = getattr(feedback_store, "outcome_tracker", None)
    tracker_items = getattr(tracker, "_items", None)
    tracker_map = tracker_items if isinstance(tracker_items, Mapping) else {}

    # 对唯一路线去重计算实时内存盘口（零额外 REST）
    live_quote_cache: dict[tuple[str, str], dict[str, Any]] = {}
    final_occurrences: list[dict[str, Any]] = []

    for occ in selected_desc:
        rk = occ["route_key"]
        pk = (occ["symbol"], rk)
        is_latest_for_route = latest_occ_id_by_route.get(pk) == occ["id"]
        in_queue = bool(is_latest_for_route and rk in active_queue_keys)

        live_q = live_quote_cache.get(pk)
        if live_q is None:
            live_q = _compute_live_quote(
                occ["route"],
                app_state=app_state,
                store=store,
                pf_mem=pf_mem,
                now_dt=now_dt,
                stale_after=stale_after,
                in_queue=in_queue,
                lookup_leg_market=lookup_leg_market,
                is_market_fresh=is_market_fresh,
                apply_bbo_overlay=apply_bbo_overlay,
                timestamp_age_seconds=timestamp_age_seconds,
                premium_fn=premium_fn,
            )
            live_quote_cache[pk] = live_q
        elif in_queue and not live_q["in_queue"]:
            live_q["in_queue"] = True

        # 锁定波次首个具备 tracker / semi_outcomes 的基准 snapshot_id，严防后续重进/SETTLE 覆盖首单资费或混入不同入场价差的 MFE
        anchor_sid = occ["snapshot_id"]
        for sid in occ["snapshot_ids"]:
            if sid in tracker_map or sid in outcomes_by_snap:
                anchor_sid = sid
                break

        mfe_candidates: list[float] = []
        mae_candidates: list[float] = []
        best_funding: float | None = None
        best_settled_n: int = 0
        fallback_pnl: float | None = None
        t_item = tracker_map.get(anchor_sid)
        if t_item is not None:
            t_mfe = _finite_float(getattr(t_item, "mfe_pct", None))
            t_mae = _finite_float(getattr(t_item, "mae_pct", None))
            if t_mfe is not None:
                mfe_candidates.append(t_mfe)
            if t_mae is not None:
                mae_candidates.append(t_mae)
            t_fund = _finite_float(getattr(t_item, "funding_realized", None))
            if t_fund is not None:
                best_funding = t_fund
            best_settled_n = max(best_settled_n, int(getattr(t_item, "settled_n", 0) or 0))
            t_last = _finite_float(getattr(t_item, "last_pnl_pct", None))
            if t_last is not None:
                fallback_pnl = t_last

        for o_row in outcomes_by_snap.get(anchor_sid, ()):
            o_mfe = _finite_float(o_row.get("mfe_pct"))
            o_mae = _finite_float(o_row.get("mae_pct"))
            if o_mfe is not None:
                mfe_candidates.append(o_mfe)
            if o_mae is not None:
                mae_candidates.append(o_mae)
            if t_item is None:
                o_fund = _finite_float(o_row.get("funding_realized"))
                if o_fund is not None:
                    best_funding = o_fund
                best_settled_n = max(best_settled_n, int(o_row.get("settled_n") or 0))
            # outcomes_by_snap 已按 horizon_m ASC 排序；持续覆写以确保回退取最大 horizon 的最新 pnl_end
            o_pnl = _finite_float(o_row.get("pnl_end"))
            if o_pnl is not None:
                fallback_pnl = o_pnl

        funding_realized = best_funding if best_funding is not None else 0.0
        entry_open = occ["entry_open_spread_pct"]
        entry_cost = occ["entry_cost_pct"]
        now_open = live_q["open_spread_pct"]
        now_close = live_q["close_spread_pct"]

        if entry_open is not None and now_close is not None:
            est_pnl_now = (entry_open - now_close) + funding_realized - entry_cost
        else:
            est_pnl_now = fallback_pnl

        if est_pnl_now is not None and isfinite(est_pnl_now):
            mfe_candidates.append(est_pnl_now)
            mae_candidates.append(est_pnl_now)

        mfe_pct = max(mfe_candidates) if mfe_candidates else None
        mae_pct = min(mae_candidates) if mae_candidates else None

        peak_open = occ["peak_open_spread_pct"]
        if in_queue and now_open is not None:
            peak_open = max(peak_open, now_open) if peak_open is not None else now_open

        has_legacy = occ["has_legacy"]
        has_v23 = occ["has_v23"]
        if in_queue:
            if rk in both_live_keys:
                has_legacy = True
                has_v23 = True
            elif rk in v23_only_live_keys:
                has_v23 = True
            elif rk in legacy_blocked_live_keys or rk in legacy_actionable_keys:
                has_legacy = True
        source_kind, source_label = _source_from_flags(has_legacy, has_v23, occ["tier"])

        verdict, verdict_label = _classify_verdict(
            in_queue=in_queue,
            est_pnl_now_pct=est_pnl_now,
            mfe_pct=mfe_pct,
            entry_open_spread_pct=entry_open,
            now_open_spread_pct=now_open,
        )

        end_ms = ts_ms if in_queue else max(occ["last_seen_ms"], occ["exited_at_ms"] or occ["last_seen_ms"])
        duration_s = max(0, int((end_ms - occ["first_seen_ms"]) / 1000))

        final_occurrences.append(
            {
                "id": occ["id"],
                "snapshot_id": occ["snapshot_id"],
                "wave_id": occ["wave_id"],
                "signal_id": occ["signal_id"],
                "symbol": occ["symbol"],
                "pair_type": occ["pair_type"],
                "route_key": rk,
                "route_label": format_compact_route_label(occ["route"]),
                "route": occ["route"],
                "first_seen_ms": occ["first_seen_ms"],
                "last_seen_ms": occ["last_seen_ms"],
                "exited_at_ms": None if in_queue else occ["exited_at_ms"],
                "duration_s": duration_s,
                "in_queue": in_queue,
                "tier": occ["tier"],
                "source_kind": source_kind,
                "source_label": source_label,
                "sub_track": occ["sub_track"],
                "sub_track_badge": occ["sub_track_badge"],
                "entry_open_spread_pct": _round_opt(entry_open, 4),
                "peak_open_spread_pct": _round_opt(peak_open, 4),
                "entry_cost_pct": _round_opt(entry_cost, 4),
                "entry_carry_8h_pct": _round_opt(occ["entry_carry_8h_pct"], 4),
                "now_open_spread_pct": now_open,
                "now_close_spread_pct": now_close,
                "now_premium_diff_pct": live_q["premium_diff_pct"],
                "now_net_funding_hourly_pct": live_q["net_funding_hourly_pct"],
                "now_stale": bool(live_q["stale"]),
                "funding_realized_pct": round(funding_realized, 4),
                "settled_n": best_settled_n,
                "est_pnl_now_pct": _round_opt(est_pnl_now, 4),
                "mfe_pct": _round_opt(mfe_pct, 4),
                "mae_pct": _round_opt(mae_pct, 4),
                "verdict": verdict,
                "verdict_label": verdict_label,
                "close_reason": occ["close_reason"],
                "group_seq": occ["group_seq"],
            }
        )

    # 按标的聚合（保留组内倒序，同时将仍在队的标的和最新出现的标的靠前排）
    grouped_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in final_occurrences:
        grouped_map[item["symbol"]].append(item)

    groups: list[dict[str, Any]] = []
    for sym, items in grouped_map.items():
        # 优先选取组内在队项作为代表路线，严格保证卡头 verdict/route 与底部 live strip/in_queue 完全同源
        primary = next((x for x in items if x["in_queue"]), items[0])
        pk = (sym, primary["route_key"])
        raw_now_info = live_quote_cache.get(pk) or {
            "open_spread_pct": primary["now_open_spread_pct"],
            "close_spread_pct": primary["now_close_spread_pct"],
            "buy_premium_pct": None,
            "sell_premium_pct": None,
            "premium_diff_pct": primary["now_premium_diff_pct"],
            "buy_funding_rate_pct": None,
            "sell_funding_rate_pct": None,
            "buy_funding_interval_hours": None,
            "sell_funding_interval_hours": None,
            "net_funding_hourly_pct": primary["now_net_funding_hourly_pct"],
            "in_queue": primary["in_queue"],
            "stale": primary["now_stale"],
        }
        primary_in_queue = bool(primary["in_queue"])
        spread_delta = None
        if primary["entry_open_spread_pct"] is not None and primary["now_close_spread_pct"] is not None:
            spread_delta = round(primary["entry_open_spread_pct"] - primary["now_close_spread_pct"], 4)
        groups.append(
            {
                "symbol": sym,
                "primary_route_key": primary["route_key"],
                "route_label": primary["route_label"],
                "route": primary["route"],
                "occurrence_count": len(items),
                "latest_ts_ms": max(int(x["first_seen_ms"]) for x in items),
                "in_queue": primary_in_queue,
                "verdict": primary["verdict"],
                "verdict_label": primary["verdict_label"],
                "latest_open_spread_pct": primary["entry_open_spread_pct"],
                "now_open_spread_pct": raw_now_info["open_spread_pct"],
                "now_close_spread_pct": raw_now_info["close_spread_pct"],
                "spread_delta_pct": spread_delta,
                "now": {**raw_now_info, "in_queue": primary_in_queue},
                "occurrences": items,
            }
        )

    groups.sort(key=lambda g: (0 if g["in_queue"] else 1, -int(g["latest_ts_ms"])))

    in_queue_cnt = sum(1 for o in final_occurrences if o["verdict"] == "IN_QUEUE")
    effective_cnt = sum(1 for o in final_occurrences if o["verdict"] == "EFFECTIVE")
    still_high_cnt = sum(1 for o in final_occurrences if o["verdict"] == "STILL_HIGH")
    false_pulse_cnt = sum(1 for o in final_occurrences if o["verdict"] == "FALSE_PULSE")
    total_cnt = len(final_occurrences)
    eval_cnt = max(0, total_cnt - in_queue_cnt)
    eff_rate = round(effective_cnt / total_cnt * 100.0, 1) if total_cnt > 0 else 0.0

    return {
        "generated_at_ms": ts_ms,
        "hours": eff_hours,
        "limit": eff_limit,
        "truncated": truncated,
        "summary": {
            "symbol_count": len(groups),
            "occurrence_count": total_cnt,
            "in_queue_count": in_queue_cnt,
            "effective_count": effective_cnt,
            "still_high_count": still_high_cnt,
            "false_pulse_count": false_pulse_cnt,
            "evaluated_count": eval_cnt,
            "effective_rate_pct": eff_rate,
        },
        "groups": groups,
        "occurrences": final_occurrences,
    }
