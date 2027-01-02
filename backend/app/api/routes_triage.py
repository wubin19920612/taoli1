"""半自动一屏研判工作台 API（队列、6 区块研判单与一键 2h/24h 静音）。"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import logging
from math import isfinite
import re
import time
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.params import Param
from fastapi.responses import Response
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from app.api import mobile_index_components
from app.runtime.cache_epochs import (
    build_json_or_304_response,
    compute_weak_etag,
    current_triage_signals_epoch,
    triage_signals_write_guard,
)
from app.runtime.json_codec import decode_json_bytes, encode_json_bytes
from app.runtime.perf_flags import perf_triage_ttl_ms
from app.api.routes_instruments import _market_age_seconds
from app.core.security import client_ip
from app.models.mobile import MobileTriageIndexComponentsResponse
from app.models.arb_sentinel import (
    ArbSentinelRadarSettingsRequest,
    ArbSentinelUpsertRequest,
    MAX_ARB_SENTINEL_SYMBOLS,
    normalize_sentinel_symbol,
)
from app.models.market import MarketSnapshot, MarketType
from app.models.settings import (
    BigSpreadMute,
    BigSpreadMuteRoute,
    MAX_TRIAGE_PINNED_ROUTES,
    TriagePinnedRoute,
    canonical_triage_route_key,
    effective_leg_hl_dex,
    exchange_rule_matches,
    is_valid_triage_venue_key,
    normalize_mute_symbol,
    normalize_triage_hl_dex,
)
from app.services.arb_sentinel import ArbSentinelService
from app.services.astro_card_projection import (
    WS_BOOK_UPSTREAM_MAX_AGE_SECONDS,
    _funding_bounds,
    _premium_metric_with_denoise,
    _timestamp_age_seconds,
    apply_live_bbo_overlay,
    is_market_display_fresh as _is_market_display_fresh,
)
from app.services.big_spread_alert import route_is_muted
from app.services.delisting_context import DELISTING_FLAG_CODE, DelistingContextIndex
from app.services.dividend_context import (
    DIVIDEND_FLAG_CODE,
    DIVIDEND_PREPRICE_FLAG_CODE,
    DividendContextIndex,
)
from app.services.event_intel_context import EventIntelContextReader
from app.services.huice_v23_shadow import (
    LEGACY_ENGINE_VERSION,
    LEGACY_PARAMS_HASH,
    HuiceV23ShadowEvaluator,
)
from app.services.mobile_summary import difference, executable_price, spread_pct
from app.services.semi_signal_engine import (
    RollingSpreadBaseline,
    SemiSignalEngine,
    SemiSignalRepository,
    _sig_has_surviving_alt_route,
)
from app.services.symbol_aliases import build_symbol_alias_groups, canonicalize_triage_mute_symbol
from app.services.triage_dossier import DossierRouteSpec, TriageDossierService
from app.services.triage_snapshots import ALLOWED_REPLAY_HOURS, build_triage_snapshots_payload

router = APIRouter(prefix="/triage")
_logger = logging.getLogger(__name__)


def _triage_service(request: Request) -> TriageDossierService:
    svc = getattr(request.app.state, "triage_dossier_service", None)
    if svc is None:
        baseline = getattr(request.app.state, "semi_spread_baseline", None) or RollingSpreadBaseline()
        intel = getattr(request.app.state, "event_intel_context", None) or EventIntelContextReader()
        delisting = getattr(request.app.state, "delisting_context", None)
        dividend = getattr(request.app.state, "dividend_context", None)
        pf_mem = getattr(request.app.state, "premium_funding_memory", None)
        fr_idx = getattr(request.app.state, "funding_rule_index", None)
        open_gate = getattr(request.app.state, "exchange_open_gate", None)
        iv_tracker = getattr(request.app.state, "interval_transition_tracker", None)
        svc = TriageDossierService(
            baseline=baseline,
            event_intel=intel,
            delisting_index=delisting,
            dividend_index=dividend,
            premium_funding_memory=pf_mem,
            funding_rule_index=fr_idx,
            open_gate_index=open_gate,
            interval_transition_tracker=iv_tracker,
        )
        request.app.state.triage_dossier_service = svc
    return svc


def _normalize_route_exchange(exchange: Any) -> str:
    ex = str(exchange or "").strip().lower()
    return "hyperliquid" if ex == "hl" else ex


def _normalize_route_market_type(market_type: Any) -> str:
    if isinstance(market_type, MarketType):
        return market_type.value
    return str(market_type or "future").strip().lower() or "future"


def _normalize_route_hl_dex(exchange: str, hl_dex: Any, raw_symbol: Any = None) -> str:
    norm_ex = _normalize_route_exchange(exchange)
    return normalize_triage_hl_dex(norm_ex, str(hl_dex or "").strip() or None, str(raw_symbol or "").strip() or None) or ""


def _infer_leg_market_type(raw_mt: Any, pair_type: str, leg_idx: int) -> str:
    if isinstance(raw_mt, MarketType):
        return raw_mt.value
    cleaned = str(raw_mt or "").strip().lower()
    if cleaned in {"spot", "future"}:
        return cleaned
    pt = str(pair_type or "").strip().upper()
    if len(pt) > leg_idx and pt[leg_idx] == "S":
        return "spot"
    return "future"


def _parse_route_key_legs(raw_key: str) -> tuple[str, str, str, str, str, str, str] | None:
    """解析 semi:... 与 canonical_triage_route_key（剥离 :arch: 后缀），返回七元规范腿元组。"""
    base = str(raw_key or "").split(":arch:", 1)[0].strip()
    if not base:
        return None
    if "->" in base:
        left, right = base.split("->", 1)
        lp = left.split(":", 4)
        rp = right.split(":", 3)
        if len(lp) >= 4 and len(rp) >= 3:
            b_ex = _normalize_route_exchange(lp[1])
            s_ex = _normalize_route_exchange(rp[0])
            b_raw = lp[4] if len(lp) > 4 else None
            s_raw = rp[3] if len(rp) > 3 else None
            return (
                lp[0].strip().upper(),
                b_ex,
                _normalize_route_market_type(lp[2]),
                _normalize_route_hl_dex(b_ex, lp[3], b_raw),
                s_ex,
                _normalize_route_market_type(rp[1]),
                _normalize_route_hl_dex(s_ex, rp[2], s_raw),
            )
        return None
    if base.lower().startswith("semi:"):
        parts = base.split(":")
        if len(parts) >= 10:
            b_ex = _normalize_route_exchange(parts[4])
            s_ex = _normalize_route_exchange(parts[7])
            return (
                parts[2].strip().upper(),
                b_ex,
                _normalize_route_market_type(parts[5]),
                _normalize_route_hl_dex(b_ex, parts[6]),
                s_ex,
                _normalize_route_market_type(parts[8]),
                _normalize_route_hl_dex(s_ex, parts[9]),
            )
    return None


def _signal_route_legs(sig: dict[str, Any]) -> tuple[str, str, str, str, str, str, str] | None:
    route = sig.get("route") if isinstance(sig.get("route"), dict) else {}
    b_ex = _normalize_route_exchange(route.get("buy_exchange"))
    s_ex = _normalize_route_exchange(route.get("sell_exchange"))
    sym = str(route.get("symbol") or sig.get("symbol") or "").strip().upper()
    sig_pt = str(route.get("pair_type") or sig.get("pair_type") or "").strip().upper()
    if sym and b_ex and s_ex:
        b_mt = _infer_leg_market_type(route.get("buy_market_type"), sig_pt, 0)
        s_mt = _infer_leg_market_type(route.get("sell_market_type"), sig_pt, 1)
        return (
            sym,
            b_ex,
            b_mt,
            _normalize_route_hl_dex(b_ex, route.get("buy_hl_dex"), route.get("buy_raw_symbol")),
            s_ex,
            s_mt,
            _normalize_route_hl_dex(s_ex, route.get("sell_hl_dex"), route.get("sell_raw_symbol")),
        )
    return _parse_route_key_legs(str(sig.get("signal_key") or ""))


def _signal_matches_explicit_route(
    sig: dict[str, Any],
    *,
    symbol: str,
    pair_type: str | None,
    buy_exchange: str,
    buy_market_type: str,
    sell_exchange: str,
    sell_market_type: str,
    buy_hl_dex: str | None = None,
    sell_hl_dex: str | None = None,
    buy_raw_symbol: str | None = None,
    sell_raw_symbol: str | None = None,
) -> bool:
    route = sig.get("route") if isinstance(sig.get("route"), dict) else {}
    sig_sym = str(route.get("symbol") or sig.get("symbol") or "").strip().upper()
    if sig_sym != symbol.strip().upper():
        return False
    exp_buy_ex = _normalize_route_exchange(buy_exchange)
    exp_sell_ex = _normalize_route_exchange(sell_exchange)
    sig_buy_ex = _normalize_route_exchange(route.get("buy_exchange"))
    sig_sell_ex = _normalize_route_exchange(route.get("sell_exchange"))
    if sig_buy_ex != exp_buy_ex or sig_sell_ex != exp_sell_ex:
        return False
    sig_pt = str(route.get("pair_type") or sig.get("pair_type") or "").strip().upper()
    exp_buy_mt = _normalize_route_market_type(buy_market_type)
    exp_sell_mt = _normalize_route_market_type(sell_market_type)
    sig_buy_mt = _infer_leg_market_type(route.get("buy_market_type"), sig_pt, 0)
    sig_sell_mt = _infer_leg_market_type(route.get("sell_market_type"), sig_pt, 1)
    if sig_buy_mt != exp_buy_mt or sig_sell_mt != exp_sell_mt:
        return False
    if _normalize_route_hl_dex(sig_buy_ex, route.get("buy_hl_dex"), route.get("buy_raw_symbol")) != _normalize_route_hl_dex(
        exp_buy_ex, buy_hl_dex, buy_raw_symbol
    ):
        return False
    if _normalize_route_hl_dex(sig_sell_ex, route.get("sell_hl_dex"), route.get("sell_raw_symbol")) != _normalize_route_hl_dex(
        exp_sell_ex, sell_hl_dex, sell_raw_symbol
    ):
        return False
    exp_pt = str(pair_type or "").strip().upper()
    # 以双腿 market_type 等价为准：双合约下 FF 与 FR 等价；显式含 spot 腿时不让默认 pair_type="FF" 否决匹配的 SF/FS/SS
    if exp_pt and sig_pt:
        if exp_buy_mt == "future" and exp_sell_mt == "future":
            norm_exp = "FF" if exp_pt in {"FF", "FR"} else exp_pt
            norm_sig = "FF" if sig_pt in {"FF", "FR"} else sig_pt
            if norm_sig != norm_exp:
                return False
        elif exp_pt not in {"FF", "FR"} and sig_pt != exp_pt:
            return False
    return True


def _feedback_signal_matches(
    sig: dict[str, Any] | None,
    *,
    sym_u: str,
    req_tier: str | None,
    req_primary_route_key: str | None,
) -> bool:
    if not isinstance(sig, dict):
        return False
    sig_sym = str(sig.get("symbol") or "").strip().upper()
    if sig_sym and sig_sym != sym_u:
        return False
    sig_metrics = sig.get("metrics") if isinstance(sig.get("metrics"), dict) else {}
    sig_qtier = str(sig.get("queue_tier") or sig_metrics.get("queue_tier") or "").strip().upper()
    if req_tier in {"S", "J"} and (sig_qtier == "O" or str(sig.get("tier") or "").strip().upper() == "WATCH"):
        return False
    req_rk = str(req_primary_route_key or "").strip()
    sig_rk = str(sig.get("signal_key") or "").strip()
    if req_rk and not req_rk.startswith("MANUAL:"):
        req_legs = _parse_route_key_legs(req_rk)
        sig_legs = _signal_route_legs(sig)
        if req_legs is not None and sig_legs is not None:
            if req_legs != sig_legs:
                return False
        elif sig_rk:
            norm_req_rk = req_rk.split(":arch:", 1)[0].strip().lower()
            norm_sig_rk = sig_rk.split(":arch:", 1)[0].strip().lower()
            if norm_req_rk != norm_sig_rk:
                return False
    return True


def _matches_route_fields(
    route_obj: dict,
    *,
    sym_u: str,
    buy_ex: str,
    buy_mt: str,
    sell_ex: str,
    sell_mt: str,
    buy_hl_dex: str | None = None,
    sell_hl_dex: str | None = None,
    buy_raw_symbol: str | None = None,
    sell_raw_symbol: str | None = None,
) -> bool:
    if str(route_obj.get("symbol") or "").strip().upper() != sym_u:
        return False
    norm_buy_ex = _normalize_route_exchange(buy_ex)
    norm_sell_ex = _normalize_route_exchange(sell_ex)
    obj_buy_ex = _normalize_route_exchange(route_obj.get("buy_exchange"))
    obj_sell_ex = _normalize_route_exchange(route_obj.get("sell_exchange"))
    if obj_buy_ex != norm_buy_ex:
        return False
    if obj_sell_ex != norm_sell_ex:
        return False
    if str(route_obj.get("buy_market_type") or "future").strip().lower() != buy_mt:
        return False
    if str(route_obj.get("sell_market_type") or "future").strip().lower() != sell_mt:
        return False
    if norm_buy_ex == "hyperliquid":
        if _normalize_route_hl_dex(obj_buy_ex, route_obj.get("buy_hl_dex"), route_obj.get("buy_raw_symbol")) != _normalize_route_hl_dex(
            norm_buy_ex, buy_hl_dex, buy_raw_symbol
        ):
            return False
    elif buy_hl_dex and (str(route_obj.get("buy_hl_dex") or "").strip().lower() != buy_hl_dex.strip().lower()):
        return False
    if norm_sell_ex == "hyperliquid":
        if _normalize_route_hl_dex(obj_sell_ex, route_obj.get("sell_hl_dex"), route_obj.get("sell_raw_symbol")) != _normalize_route_hl_dex(
            norm_sell_ex, sell_hl_dex, sell_raw_symbol
        ):
            return False
    elif sell_hl_dex and (str(route_obj.get("sell_hl_dex") or "").strip().lower() != sell_hl_dex.strip().lower()):
        return False
    return True


def _extract_trigger_mode_from_signals(
    signals: list[dict],
    *,
    sym_u: str,
    buy_ex: str,
    buy_mt: str,
    sell_ex: str,
    sell_mt: str,
    buy_hl_dex: str | None = None,
    sell_hl_dex: str | None = None,
) -> str | None:
    for sig in signals:
        if str(sig.get("strategy_type") or "").strip().upper() != "FUNDING_CARRY":
            continue
        metrics = sig.get("metrics") if isinstance(sig.get("metrics"), dict) else {}
        sig_tm = str(metrics.get("trigger_mode") or "").strip().upper() or None
        route = sig.get("route") if isinstance(sig.get("route"), dict) else {}
        route_with_sym = {**route, "symbol": route.get("symbol") or sig.get("symbol")}
        if _matches_route_fields(
            route_with_sym,
            sym_u=sym_u,
            buy_ex=buy_ex,
            buy_mt=buy_mt,
            sell_ex=sell_ex,
            sell_mt=sell_mt,
            buy_hl_dex=buy_hl_dex,
            sell_hl_dex=sell_hl_dex,
        ):
            if sig_tm:
                return sig_tm
        alt_routes = metrics.get("alt_routes")
        if isinstance(alt_routes, list):
            for alt in alt_routes:
                if not isinstance(alt, dict):
                    continue
                if _matches_route_fields(
                    alt,
                    sym_u=sym_u,
                    buy_ex=buy_ex,
                    buy_mt=buy_mt,
                    sell_ex=sell_ex,
                    sell_mt=sell_mt,
                    buy_hl_dex=buy_hl_dex,
                    sell_hl_dex=sell_hl_dex,
                ):
                    alt_tm = str(alt.get("trigger_mode") or "").strip().upper() or sig_tm
                    if alt_tm:
                        return alt_tm
    return None


async def _infer_funding_trigger_mode(
    request: Request,
    *,
    symbol: str,
    buy_exchange: str,
    buy_market_type: str,
    sell_exchange: str,
    sell_market_type: str,
    buy_hl_dex: str | None = None,
    sell_hl_dex: str | None = None,
    buy_raw_symbol: str | None = None,
    sell_raw_symbol: str | None = None,
) -> str | None:
    """零前端改动下，纯路线参数切换 alt_routes 或 WATCH 缓存回退时自动回查活跃/观察信号推断 trigger_mode。"""
    sym_u = symbol.strip().upper()
    buy_ex = _normalize_route_exchange(buy_exchange)
    sell_ex = _normalize_route_exchange(sell_exchange)
    buy_mt = buy_market_type.strip().lower()
    sell_mt = sell_market_type.strip().lower()
    norm_buy_dex = normalize_triage_hl_dex(buy_ex, buy_hl_dex, buy_raw_symbol)
    norm_sell_dex = normalize_triage_hl_dex(sell_ex, sell_hl_dex, sell_raw_symbol)

    # 1) 优先查活跃 DB 信号（短超时保护，确保现役主推或 alt_routes 精确匹配）
    repo: SemiSignalRepository | None = getattr(request.app.state, "semi_signal_repo", None)
    if repo is not None:
        list_recent = getattr(repo, "list_recent", None)
        if callable(list_recent):
            try:
                now_ms = int(datetime.now(UTC).timestamp() * 1000)
                active_sigs = await asyncio.wait_for(
                    list_recent(active_only=True, limit=50, now_ms=now_ms),
                    timeout=0.8,
                )
                inferred = _extract_trigger_mode_from_signals(
                    active_sigs,
                    sym_u=sym_u,
                    buy_ex=buy_ex,
                    buy_mt=buy_mt,
                    sell_ex=sell_ex,
                    sell_mt=sell_mt,
                    buy_hl_dex=norm_buy_dex,
                    sell_hl_dex=norm_sell_dex,
                )
                if inferred:
                    return inferred
            except Exception:  # noqa: BLE001 - 推断降级绝不阻断研判主链路
                pass

    # 2) 再零锁查内存 WATCH 队列与近期有界缓存
    engine: SemiSignalEngine | None = getattr(request.app.state, "semi_signal_engine", None)
    if engine is not None:
        watch_list = list(getattr(engine, "watch_queue", ()) or ())
        inferred = _extract_trigger_mode_from_signals(
            watch_list,
            sym_u=sym_u,
            buy_ex=buy_ex,
            buy_mt=buy_mt,
            sell_ex=sell_ex,
            sell_mt=sell_mt,
            buy_hl_dex=norm_buy_dex,
            sell_hl_dex=norm_sell_dex,
        )
        if inferred:
            return inferred
        recent_map = getattr(engine, "_recent_watch_by_id", None)
        if isinstance(recent_map, dict) and recent_map:
            recent_sigs = [entry[1] for entry in reversed(list(recent_map.values())) if isinstance(entry, tuple) and len(entry) >= 2 and isinstance(entry[1], dict)]
            inferred = _extract_trigger_mode_from_signals(
                recent_sigs,
                sym_u=sym_u,
                buy_ex=buy_ex,
                buy_mt=buy_mt,
                sell_ex=sell_ex,
                sell_mt=sell_mt,
                buy_hl_dex=norm_buy_dex,
                sell_hl_dex=norm_sell_dex,
            )
            if inferred:
                return inferred
    return None


async def resolve_dossier_spec(
    request: Request,
    *,
    signal_id: str | None = None,
    draft_id: str | None = None,
    symbol: str | None = None,
    pair_type: str = "FF",
    buy_exchange: str | None = None,
    buy_market_type: str = "future",
    sell_exchange: str | None = None,
    sell_market_type: str = "future",
    buy_raw_symbol: str | None = None,
    sell_raw_symbol: str | None = None,
    buy_hl_dex: str | None = None,
    sell_hl_dex: str | None = None,
    strategy_type: str = "SPREAD_REVERSION",
    trigger_mode: str | None = None,
) -> DossierRouteSpec:
    has_route_fallback = bool(symbol and buy_exchange and sell_exchange)
    if signal_id:
        def _accept_sig(candidate: dict | None) -> bool:
            if not isinstance(candidate, dict):
                return False
            if not has_route_fallback:
                return True
            return _signal_matches_explicit_route(
                candidate,
                symbol=symbol or "",
                pair_type=pair_type,
                buy_exchange=buy_exchange or "",
                buy_market_type=buy_market_type,
                sell_exchange=sell_exchange or "",
                sell_market_type=sell_market_type,
                buy_hl_dex=buy_hl_dex,
                sell_hl_dex=sell_hl_dex,
                buy_raw_symbol=buy_raw_symbol,
                sell_raw_symbol=sell_raw_symbol,
            )

        sig: dict | None = None
        engine: SemiSignalEngine | None = getattr(request.app.state, "semi_signal_engine", None)
        if engine is not None:
            # 优先零锁查内存 WATCH 队列与近期缓存；若命中路线与显式请求不一致，绝不采纳并继续穿透查 SQLite 真身
            finder = getattr(engine, "get_watch_signal", None)
            if callable(finder):
                mem_sig = finder(signal_id)
            else:
                mem_sig = next((item for item in engine.watch_queue if item["signal_id"] == signal_id), None)
            if _accept_sig(mem_sig):
                sig = mem_sig
        if sig is None and signal_id.startswith("v23:"):
            shadow_svc: HuiceV23ShadowEvaluator | None = getattr(request.app.state, "huice_v23_shadow", None)
            if shadow_svc is not None:
                v23_sig = next(
                    (item for item in shadow_svc.get_active_queue_signals(limit=100) if item.get("signal_id") == signal_id),
                    None,
                )
                if _accept_sig(v23_sig):
                    sig = v23_sig
        if sig is None and not signal_id.startswith("promoted:"):
            repo: SemiSignalRepository | None = getattr(request.app.state, "semi_signal_repo", None)
            if repo is not None:
                try:
                    if has_route_fallback:
                        db_sig = await asyncio.wait_for(repo.get(signal_id), timeout=1.5)
                    else:
                        db_sig = await repo.get(signal_id)
                except TimeoutError:
                    db_sig = None
                if _accept_sig(db_sig):
                    sig = db_sig
        if sig is not None:
            route = sig["route"]
            sig_metrics = sig.get("metrics") if isinstance(sig.get("metrics"), dict) else {}
            resolved_trigger_mode = (
                str(sig_metrics.get("trigger_mode") or "").strip().upper()
                or str(trigger_mode or "").strip().upper()
                or None
            )
            return DossierRouteSpec(
                symbol=str(route.get("symbol") or sig["symbol"]),
                pair_type=str(route.get("pair_type") or sig["pair_type"]),
                buy_exchange=str(route["buy_exchange"]),
                buy_market_type=MarketType(str(route.get("buy_market_type") or "future")),
                sell_exchange=str(route["sell_exchange"]),
                sell_market_type=MarketType(str(route.get("sell_market_type") or "future")),
                buy_raw_symbol=route.get("buy_raw_symbol"),
                sell_raw_symbol=route.get("sell_raw_symbol"),
                buy_hl_dex=route.get("buy_hl_dex"),
                sell_hl_dex=route.get("sell_hl_dex"),
                strategy_type=str(sig.get("strategy_type") or strategy_type),
                signal_id=signal_id,
                trigger_mode=resolved_trigger_mode,
            )
        if not has_route_fallback:
            raise HTTPException(status_code=404, detail="未找到对应的半自动信号")
    elif draft_id:
        store = getattr(request.app.state, "astro_draft_store", None)
        rec = await store.get_async(draft_id) if store is not None else None
        if rec is None:
            raise HTTPException(status_code=404, detail="未找到对应的 Astro 草案")
        plan = rec.plan
        pair = rec.authoritative_pair
        ptype = str(pair.get("type") or plan.get("pair_type") or "FR").upper()
        buy_mkt = MarketType.SPOT if ptype.startswith("S") else MarketType.FUTURE
        sell_mkt = MarketType.SPOT if (len(ptype) >= 2 and ptype[1] == "S") else MarketType.FUTURE
        raw_buy_ex = str(plan.get("buy_exchange") or pair.get("buyEx") or "").removeprefix("gc-")
        raw_sell_ex = str(plan.get("sell_exchange") or pair.get("sellEx") or "").removeprefix("gc-")
        raw_buy_ex = "hyperliquid" if raw_buy_ex == "hl" else raw_buy_ex
        raw_sell_ex = "hyperliquid" if raw_sell_ex == "hl" else raw_sell_ex
        sym = str(plan.get("symbol") or str(pair.get("name", "")).split("-", 1)[0])
        if sym and not sym.upper().endswith(("USDT", "USDC", "USD")):
            sym = f"{sym.upper()}USDT"
        intent = str(plan.get("strategy_intent") or "").strip().upper()
        mapped_strategy = (
            "EVENT_DRIVEN"
            if rec.source == "event_intel_hmac"
            else (intent if intent in {"SPREAD_REVERSION", "FUNDING_CARRY", "EVENT_DRIVEN"} else strategy_type)
        )
        return DossierRouteSpec(
            symbol=sym,
            pair_type=ptype,
            buy_exchange=raw_buy_ex,
            buy_market_type=buy_mkt,
            sell_exchange=raw_sell_ex,
            sell_market_type=sell_mkt,
            buy_raw_symbol=plan.get("buy_raw_symbol"),
            sell_raw_symbol=plan.get("sell_raw_symbol"),
            buy_hl_dex=plan.get("buy_hl_dex") or pair.get("aHlDex"),
            sell_hl_dex=plan.get("sell_hl_dex") or pair.get("bHlDex"),
            strategy_type=mapped_strategy,
            draft_id=draft_id,
        )

    if not (symbol and buy_exchange and sell_exchange):
        raise HTTPException(status_code=422, detail="必须提供 signal_id、draft_id 或完整路线参数 (symbol, buy_exchange, sell_exchange)")
    try:
        b_mt = MarketType(buy_market_type.lower())
        s_mt = MarketType(sell_market_type.lower())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="market_type 仅支持 spot 或 future") from exc
    norm_buy_ex = _normalize_route_exchange(buy_exchange)
    norm_sell_ex = _normalize_route_exchange(sell_exchange)
    norm_buy_hl_dex = normalize_triage_hl_dex(norm_buy_ex, buy_hl_dex, buy_raw_symbol)
    norm_sell_hl_dex = normalize_triage_hl_dex(norm_sell_ex, sell_hl_dex, sell_raw_symbol)
    norm_pair_type = pair_type.strip().upper()
    if (b_mt == MarketType.SPOT or s_mt == MarketType.SPOT) and norm_pair_type in {"", "FF", "FR"}:
        norm_pair_type = (
            "SS"
            if (b_mt == MarketType.SPOT and s_mt == MarketType.SPOT)
            else ("SF" if b_mt == MarketType.SPOT else "FS")
        )
    resolved_tm = str(trigger_mode or "").strip().upper() or None
    if resolved_tm is None and str(strategy_type or "").strip().upper() == "FUNDING_CARRY":
        resolved_tm = await _infer_funding_trigger_mode(
            request,
            symbol=symbol,
            buy_exchange=norm_buy_ex,
            buy_market_type=b_mt.value,
            sell_exchange=norm_sell_ex,
            sell_market_type=s_mt.value,
            buy_hl_dex=norm_buy_hl_dex,
            sell_hl_dex=norm_sell_hl_dex,
            buy_raw_symbol=buy_raw_symbol,
            sell_raw_symbol=sell_raw_symbol,
        )
    return DossierRouteSpec(
        symbol=symbol.strip().upper(),
        pair_type=norm_pair_type,
        buy_exchange=norm_buy_ex,
        buy_market_type=b_mt,
        sell_exchange=norm_sell_ex,
        sell_market_type=s_mt,
        buy_raw_symbol=buy_raw_symbol,
        sell_raw_symbol=sell_raw_symbol,
        buy_hl_dex=norm_buy_hl_dex,
        sell_hl_dex=norm_sell_hl_dex,
        strategy_type=strategy_type,
        trigger_mode=resolved_tm,
    )


_EXCHANGE_NAME_RE = re.compile(r"^[a-z0-9_-]{1,32}$")


class TriageMuteRequest(BaseModel):
    symbol: str = Field(default="", max_length=40)
    exchange: str | None = Field(default=None, max_length=64)
    buy_exchange: str = Field(default="*", max_length=64)
    sell_exchange: str = Field(default="*", max_length=64)
    duration_hours: int | None = Field(default=2, ge=1, le=8760)
    permanent: bool = False
    both_directions: bool = True
    reason: str = Field(default="研判台一键屏蔽", max_length=120)

    @model_validator(mode="before")
    @classmethod
    def _ignore_duration_when_permanent(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("permanent") is True:
            return {**data, "duration_hours": None}
        return data

    @field_validator("duration_hours", mode="before")
    @classmethod
    def _strict_int_hours(cls, value: Any) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("duration_hours 必须是 1 到 8760 之间的正整数小时")
        return value


class TriageUnmuteRequest(BaseModel):
    symbol: str = Field(default="", max_length=40)
    exchange: str | None = Field(default=None, max_length=64)
    buy_exchange: str = Field(default="*", max_length=64)
    sell_exchange: str = Field(default="*", max_length=64)


_VALID_FEEDBACK_REJECT_REASONS = frozenset(
    {
        "",
        "SLIPPAGE_DEPTH",
        "FUNDING_FLIP",
        "CAP_RULE_TRAP",
        "THIN_EDGE",
        "EXCH_RESTRICTED",
    }
)


class TriageFeedbackLabelRequest(BaseModel):
    signal_id: str | None = Field(default=None, max_length=128)
    group_key: str | None = Field(default=None, max_length=128)
    wave_id: str | None = Field(default=None, max_length=64)
    symbol: str = Field(..., min_length=1, max_length=40)
    tier: Literal["S", "J", "O", "DROPPED"] | None = None
    family: str | None = Field(default=None, max_length=32)
    h_star: str | None = Field(default=None, max_length=16)
    v_star: float | None = None
    score: float | None = None
    primary_route_key: str | None = Field(default=None, max_length=200)
    label: Literal["APPROVE", "REJECT", "PREFER"]
    reason: str = Field(default="", max_length=32)
    preferred_route_key: str | None = Field(default=None, max_length=200)
    preferred_over: list[str] | None = Field(default=None, max_length=16)
    client_event_id: str | None = Field(default=None, max_length=64)
    source: Literal["web", "app"] = "web"

    @field_validator("reason")
    @classmethod
    def _validate_reason(cls, value: str) -> str:
        norm = (value or "").strip().upper()
        if norm not in _VALID_FEEDBACK_REJECT_REASONS:
            raise ValueError(f"Unsupported reject reason: {value!r}")
        return norm


class TriageWatchlistRequest(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=40)
    watched: bool = True


class TriageDisfavoredExchangeRequest(BaseModel):
    exchange: str = Field(..., min_length=1, max_length=32)
    disfavored: bool = True


class TriagePinnedRouteInput(BaseModel):
    route_key: str | None = Field(default=None, max_length=400)
    symbol: str = Field(default="", max_length=40)
    pair_type: str = Field(default="FF", max_length=8)
    buy_exchange: str = Field(default="", max_length=32)
    buy_market_type: str = Field(default="future", max_length=16)
    buy_raw_symbol: str | None = Field(default=None, max_length=80)
    buy_hl_dex: str | None = Field(default=None, max_length=40)
    sell_exchange: str = Field(default="", max_length=32)
    sell_market_type: str = Field(default="future", max_length=16)
    sell_raw_symbol: str | None = Field(default=None, max_length=80)
    sell_hl_dex: str | None = Field(default=None, max_length=40)


class TriagePinnedRouteRequest(BaseModel):
    route: TriagePinnedRouteInput
    pinned: bool = True


def _normalize_valid_exchange(raw: str | None) -> str:
    ex = (raw or "").strip().lower()
    if not is_valid_triage_venue_key(ex):
        raise HTTPException(
            status_code=422,
            detail="交易所名称无效（支持交易所名如 gate 或 Hyperliquid 子 DEX 如 hyperliquid:xyz）",
        )
    return ex


def _serialize_exchange_mute(exchange: str) -> dict:
    ex = exchange.strip().lower()
    return {
        "symbol": "*",
        "exchange": ex,
        "buy_exchange": ex,
        "sell_exchange": "*",
        "both_directions": True,
        "permanent": True,
        "scope": "exchange",
        "until": None,
        "note": "永久屏蔽该交易所全部半自动提醒",
        "created_at": "",
    }


def _resolve_triage_mute_scope(item: BigSpreadMute) -> Literal["symbol", "exchange_symbol", "route"]:
    if item.buy_exchange == "*" and item.sell_exchange == "*":
        return "symbol"
    if (item.buy_exchange == "*") != (item.sell_exchange == "*"):
        return "exchange_symbol"
    return "route"


def _serialize_triage_mute(item: BigSpreadMute) -> dict:
    is_perm = item.until is None
    scope = _resolve_triage_mute_scope(item)
    return {
        "symbol": item.symbol,
        # 仅 scope="exchange" 整所黑名单填充 exchange，确保旧版客户端不将单所单币误判为整所拉黑
        "exchange": None,
        "buy_exchange": item.buy_exchange,
        "sell_exchange": item.sell_exchange,
        "both_directions": bool(item.both_directions),
        "permanent": is_perm,
        "scope": scope,
        "until": item.until.isoformat() if item.until is not None else None,
        "note": item.note,
        "created_at": item.created_at.isoformat(),
    }


def _serialize_active_triage_mutes(
    mutes: list[BigSpreadMute],
    now: datetime,
    muted_exchanges: list[str] | None = None,
) -> list[dict]:
    ex_items = [_serialize_exchange_mute(ex) for ex in (muted_exchanges or []) if ex and ex.strip()]
    active = [m for m in mutes if m.is_active(now)]
    active.sort(key=lambda m: (0 if m.until is None else 1, -m.created_at.timestamp()))
    return [*ex_items, *(_serialize_triage_mute(m) for m in active)]


def _default_excluded_exchanges(request: Request) -> list[str]:
    engine: SemiSignalEngine | None = getattr(request.app.state, "semi_signal_engine", None)
    if engine is not None:
        return sorted(engine.excluded_signal_exchanges)
    settings = getattr(request.app.state, "settings", None)
    if settings is not None and hasattr(settings, "semi_signal_excluded_exchange_set"):
        return sorted(settings.semi_signal_excluded_exchange_set)
    return []


def _enrich_signal_delisting_flag(
    sig: dict,
    delisting: DelistingContextIndex | None,
    now: datetime,
) -> dict:
    if delisting is None:
        return sig
    existing_flags = sig.get("red_flags")
    if isinstance(existing_flags, list) and any(
        isinstance(f, dict) and f.get("code") == DELISTING_FLAG_CODE for f in existing_flags
    ):
        return sig
    route = sig.get("route") or {}
    flag = delisting.build_red_flag(
        str(route.get("symbol") or sig.get("symbol") or ""),
        buy_exchange=str(route.get("buy_exchange") or ""),
        buy_market_type=str(route.get("buy_market_type") or "future"),
        sell_exchange=str(route.get("sell_exchange") or ""),
        sell_market_type=str(route.get("sell_market_type") or "future"),
        buy_raw_symbol=route.get("buy_raw_symbol"),
        sell_raw_symbol=route.get("sell_raw_symbol"),
        now=now,
    )
    if flag is None:
        return sig
    merged_flags = [flag, *(existing_flags if isinstance(existing_flags, list) else [])]
    return {**sig, "red_flags": merged_flags}


def _enrich_signal_dividend_flag(
    sig: dict,
    dividend: DividendContextIndex | None,
    now: datetime,
    *,
    store: Any = None,
) -> dict:
    if dividend is None:
        return sig
    existing_flags = sig.get("red_flags") if isinstance(sig.get("red_flags"), list) else []
    if any(
        isinstance(f, dict) and f.get("code") in {DIVIDEND_FLAG_CODE, DIVIDEND_PREPRICE_FLAG_CODE}
        for f in existing_flags
    ):
        return sig
    route = sig.get("route") or {}
    metrics = sig.get("metrics") if isinstance(sig.get("metrics"), dict) else {}
    sym = str(route.get("symbol") or sig.get("symbol") or "")
    ref_px: float | None = None
    if store is not None:
        try:
            sell_raw = _lookup_live_leg_market(
                store,
                symbol=sym,
                exchange=str(route.get("sell_exchange") or ""),
                market_type=str(route.get("sell_market_type") or "future"),
                raw_symbol=route.get("sell_raw_symbol"),
                hl_dex=route.get("sell_hl_dex"),
            )
            buy_raw = _lookup_live_leg_market(
                store,
                symbol=sym,
                exchange=str(route.get("buy_exchange") or ""),
                market_type=str(route.get("buy_market_type") or "future"),
                raw_symbol=route.get("buy_raw_symbol"),
                hl_dex=route.get("buy_hl_dex"),
            )
            for _cand_px in (
                sell_raw.index_price if sell_raw is not None else None,
                buy_raw.index_price if buy_raw is not None else None,
                sell_raw.mark_price if sell_raw is not None else None,
                buy_raw.mark_price if buy_raw is not None else None,
            ):
                num = _finite_metric_float(_cand_px)
                if num is not None and num > 0:
                    ref_px = num
                    break
        except Exception:  # noqa: BLE001
            ref_px = None
    div_res = dividend.evaluate_route(
        sym,
        buy_exchange=str(route.get("buy_exchange") or ""),
        buy_market_type=str(route.get("buy_market_type") or "future"),
        buy_raw_symbol=route.get("buy_raw_symbol"),
        buy_hl_dex=route.get("buy_hl_dex"),
        sell_exchange=str(route.get("sell_exchange") or ""),
        sell_market_type=str(route.get("sell_market_type") or "future"),
        sell_raw_symbol=route.get("sell_raw_symbol"),
        sell_hl_dex=route.get("sell_hl_dex"),
        buy_premium_pct=_finite_metric_float(metrics.get("buy_premium_pct")),
        sell_premium_pct=_finite_metric_float(metrics.get("sell_premium_pct")),
        buy_funding_rate_pct=_finite_metric_float(metrics.get("buy_funding_rate_pct")),
        sell_funding_rate_pct=_finite_metric_float(metrics.get("sell_funding_rate_pct")),
        buy_funding_interval_hours=_finite_metric_float(metrics.get("buy_funding_interval_hours")),
        sell_funding_interval_hours=_finite_metric_float(metrics.get("sell_funding_interval_hours")),
        open_spread_pct=_finite_metric_float(metrics.get("open_spread_pct")),
        ref_price=ref_px,
        now=now,
    )
    flag = div_res.to_red_flag()
    if flag is None:
        return sig
    cleaned = [f for f in existing_flags if not (isinstance(f, dict) and f.get("code") == "CORP_ACTION_DIVIDEND")]
    return {**sig, "red_flags": [flag, *cleaned]}


def _finite_metric_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if isfinite(num) else None


def _format_interval_metric(raw_hours: float) -> int | float:
    return int(round(raw_hours)) if abs(raw_hours - round(raw_hours)) < 1e-6 else round(raw_hours, 2)


def _utc_timestamp_key(ts: datetime | None) -> datetime:
    if not isinstance(ts, datetime):
        return datetime.min.replace(tzinfo=UTC)
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)


def _lookup_live_leg_market(
    store: Any,
    *,
    symbol: str,
    exchange: str,
    market_type: str,
    raw_symbol: Any,
    hl_dex: Any,
) -> MarketSnapshot | None:
    """按路线 O(1) 零 I/O 查找实时内存快照；Hyperliquid 严格锁定具体 DEX 与 raw_symbol。"""
    ex_low = exchange.strip().lower()
    mt_low = market_type.strip().lower()
    if not ex_low or not mt_low:
        return None
    if raw_symbol is not None and not isinstance(raw_symbol, str):
        return None
    if hl_dex is not None and not isinstance(hl_dex, str):
        return None
    raw = raw_symbol.strip() if isinstance(raw_symbol, str) else ""
    dex_raw = hl_dex.strip().lower() if isinstance(hl_dex, str) else ""
    find_fn = getattr(store, "find_market", None)
    if raw and callable(find_fn):
        if ex_low == "hyperliquid":
            if not dex_raw and ":" in raw:
                dex_raw = raw.partition(":")[0].strip().lower()
            if dex_raw:
                hit = find_fn(ex_low, mt_low, raw, dex=dex_raw)
                if hit is None and dex_raw == "main":
                    hit = find_fn(ex_low, mt_low, raw, dex="")
                return hit
            return find_fn(ex_low, mt_low, raw, dex="main") or find_fn(ex_low, mt_low, raw, dex="")
        return find_fn(ex_low, mt_low, raw, dex=(dex_raw if dex_raw else None))
    if raw:
        return None
    # 仅兼容历史信号缺少 raw_symbol 的情况，避免误配 1000x 异名合约或跨 HL DEX 串线
    idx_fn = getattr(store, "get_instrument_symbol_index", None)
    rows = idx_fn().get(symbol.strip().upper(), ()) if callable(idx_fn) else ()
    if not rows:
        return None
    matches = [
        m
        for m in rows
        if m.exchange.lower() == ex_low
        and (
            m.market_type.value.lower()
            if isinstance(m.market_type, MarketType)
            else str(m.market_type).lower()
        )
        == mt_low
        and (
            ex_low != "hyperliquid"
            or ((m.dex or "main").lower() == (dex_raw if dex_raw else "main"))
        )
    ]
    return max(matches, key=lambda m: _utc_timestamp_key(m.timestamp), default=None)


OFFLINE_PIN_STALE_GRACE_SECONDS = 180.0


def _sync_hl_bbo_pins_from_routes(app_state: Any, pinned_routes: list[TriagePinnedRoute]) -> None:
    """非阻塞将队列固定卡中的 Hyperliquid 永续标的置顶至 WS 订阅池与 HIP-3 优先刷新集。"""
    hl_stream = getattr(app_state, "hyperliquid_bbo_stream", None)
    pin_fn = getattr(hl_stream, "pin_coins", None)
    if not callable(pin_fn):
        return
    coins: list[str] = []
    seen: set[str] = set()
    for pin in pinned_routes:
        legs = (
            (pin.buy_exchange, pin.buy_market_type, pin.buy_raw_symbol, pin.buy_hl_dex),
            (pin.sell_exchange, pin.sell_market_type, pin.sell_raw_symbol, pin.sell_hl_dex),
        )
        for ex, mtype, raw_sym, hl_dex in legs:
            norm_ex = (ex or "").strip().lower().removeprefix("gc-")
            if norm_ex not in ("hyperliquid", "hl", "hyper") or mtype != "future":
                continue
            coin = (raw_sym or "").strip()
            if not coin:
                base = (pin.symbol or "").strip().upper().removesuffix("USDT")
                dex = (hl_dex or "").strip().lower()
                coin = f"{dex}:{base}" if (base and dex and dex != "main") else base
            if coin and not coin.startswith("@") and "/" not in coin and coin not in seen:
                seen.add(coin)
                coins.append(coin)
    try:
        pin_fn(coins, replace=True, source="triage")
    except Exception:  # noqa: BLE001 - 置顶同步异常绝不拖挂队列主链路
        _logger.debug("Hyperliquid BBO pin_coins (triage) failed", exc_info=False)


def _apply_leg_display_metrics(
    patch: dict[str, Any],
    *,
    prefix: str,
    mkt: MarketSnapshot,
    is_spot: bool,
    pf_mem: Any,
    now_dt: datetime,
) -> None:
    if is_spot:
        patch[f"{prefix}_premium_pct"] = None
        patch[f"{prefix}_funding_rate_pct"] = None
        patch[f"{prefix}_funding_interval_hours"] = None
        patch[f"{prefix}_funding_cap_pct"] = None
        patch[f"{prefix}_funding_floor_pct"] = None
        return
    prem, _raw, src, _den = _premium_metric_with_denoise(mkt, memory=pf_mem, now=now_dt)
    if src != "missing" and prem is not None and isfinite(prem):
        patch[f"{prefix}_premium_pct"] = round(float(prem), 4)
    rate = _finite_metric_float(mkt.funding_rate_pct)
    if rate is not None:
        patch[f"{prefix}_funding_rate_pct"] = round(rate, 4)
    iv = _finite_metric_float(mkt.funding_interval_hours)
    if iv is not None and iv > 0:
        patch[f"{prefix}_funding_interval_hours"] = _format_interval_metric(iv)
    cap, floor = _funding_bounds(mkt)
    if cap is not None or floor is not None:
        patch[f"{prefix}_funding_cap_pct"] = cap
        patch[f"{prefix}_funding_floor_pct"] = floor


def _enrich_signal_live_metrics(
    sig: dict,
    *,
    app_state: Any,
    store: Any,
    pf_mem: Any,
    now_dt: datetime,
    stale_after: float,
    allow_stale_grace: bool = False,
) -> dict:
    """零 I/O 内存快照实时覆盖队列 metrics（Web 与 App 共享入口，双腿齐鲜才覆盖差值，异常 fail-open 回退）。"""
    try:
        orig_metrics = sig.get("metrics") if isinstance(sig.get("metrics"), dict) else {}
        route = sig.get("route") if isinstance(sig.get("route"), dict) else {}
        symbol = str(route.get("symbol") or sig.get("symbol") or "")
        buy_ex = str(route.get("buy_exchange") or "")
        sell_ex = str(route.get("sell_exchange") or "")
        buy_mt = str(route.get("buy_market_type") or "future").strip().lower()
        sell_mt = str(route.get("sell_market_type") or "future").strip().lower()
        buy_is_spot = buy_mt == "spot"
        sell_is_spot = sell_mt == "spot"

        buy_mkt: MarketSnapshot | None = None
        sell_mkt: MarketSnapshot | None = None
        stale_ages: list[float] = []
        if store is not None:
            raw_buy = _lookup_live_leg_market(
                store,
                symbol=symbol,
                exchange=buy_ex,
                market_type=buy_mt,
                raw_symbol=route.get("buy_raw_symbol"),
                hl_dex=route.get("buy_hl_dex"),
            )
            if raw_buy is not None:
                fresh_b, age_b = _is_market_display_fresh(raw_buy, now_dt, stale_after)
                if fresh_b:
                    buy_mkt = apply_live_bbo_overlay(raw_buy, app_state=app_state, now=now_dt, stale_after=stale_after)
                elif allow_stale_grace:
                    effective_age_b = max(age_b, _timestamp_age_seconds(raw_buy.timestamp, now_dt))
                    if effective_age_b <= OFFLINE_PIN_STALE_GRACE_SECONDS:
                        buy_mkt = raw_buy
                        stale_ages.append(effective_age_b)
            raw_sell = _lookup_live_leg_market(
                store,
                symbol=symbol,
                exchange=sell_ex,
                market_type=sell_mt,
                raw_symbol=route.get("sell_raw_symbol"),
                hl_dex=route.get("sell_hl_dex"),
            )
            if raw_sell is not None:
                fresh_s, age_s = _is_market_display_fresh(raw_sell, now_dt, stale_after)
                if fresh_s:
                    sell_mkt = apply_live_bbo_overlay(raw_sell, app_state=app_state, now=now_dt, stale_after=stale_after)
                elif allow_stale_grace:
                    effective_age_s = max(age_s, _timestamp_age_seconds(raw_sell.timestamp, now_dt))
                    if effective_age_s <= OFFLINE_PIN_STALE_GRACE_SECONDS:
                        sell_mkt = raw_sell
                        stale_ages.append(effective_age_s)

        patch: dict[str, Any] = {}
        both_live = buy_mkt is not None and sell_mkt is not None

        if both_live:
            assert buy_mkt is not None and sell_mkt is not None
            buy_open = executable_price(buy_mkt, "ask")
            sell_open = executable_price(sell_mkt, "bid")
            buy_close = executable_price(buy_mkt, "bid")
            sell_close = executable_price(sell_mkt, "ask")
            if (
                buy_open is not None
                and sell_open is not None
                and max(buy_open, sell_open) / min(buy_open, sell_open) <= 5.0
            ):
                patch["open_spread_pct"] = round(spread_pct(buy_open, sell_open), 4)
            if (
                buy_close is not None
                and sell_close is not None
                and max(buy_close, sell_close) / min(buy_close, sell_close) <= 5.0
            ):
                patch["close_spread_pct"] = round(spread_pct(buy_close, sell_close), 4)

            # 仅双腿均命中且在新鲜/宽限窗内时才覆盖溢价/费率与差值，杜绝单腿实时值与旧腿跨时刻相减
            _apply_leg_display_metrics(patch, prefix="buy", mkt=buy_mkt, is_spot=buy_is_spot, pf_mem=pf_mem, now_dt=now_dt)
            _apply_leg_display_metrics(patch, prefix="sell", mkt=sell_mkt, is_spot=sell_is_spot, pf_mem=pf_mem, now_dt=now_dt)

            live_pair_prem_ready = (
                not buy_is_spot
                and not sell_is_spot
                and "buy_premium_pct" in patch
                and "sell_premium_pct" in patch
            )
            if buy_is_spot or sell_is_spot:
                patch["premium_diff_pct"] = None
            elif live_pair_prem_ready:
                patch["premium_diff_pct"] = round(
                    float(patch["sell_premium_pct"]) - float(patch["buy_premium_pct"]),
                    4,
                )
            elif "premium_diff_pct" not in orig_metrics:
                fb_bp = _finite_metric_float(orig_metrics.get("buy_premium_pct"))
                fb_sp = _finite_metric_float(orig_metrics.get("sell_premium_pct"))
                patch["premium_diff_pct"] = round(fb_sp - fb_bp, 4) if (fb_bp is not None and fb_sp is not None) else None

            live_pair_rate_ready = (
                (buy_is_spot or "buy_funding_rate_pct" in patch)
                and (sell_is_spot or "sell_funding_rate_pct" in patch)
            )
            if live_pair_rate_ready:
                eff_buy_rate = 0.0 if buy_is_spot else _finite_metric_float(patch.get("buy_funding_rate_pct"))
                eff_sell_rate = 0.0 if sell_is_spot else _finite_metric_float(patch.get("sell_funding_rate_pct"))
                funding_diff = difference(eff_sell_rate, eff_buy_rate)
                if funding_diff is not None and isfinite(funding_diff):
                    patch["funding_diff_pct"] = round(float(funding_diff), 5)
            elif "funding_diff_pct" not in orig_metrics:
                fb_br = 0.0 if buy_is_spot else _finite_metric_float(orig_metrics.get("buy_funding_rate_pct"))
                fb_sr = 0.0 if sell_is_spot else _finite_metric_float(orig_metrics.get("sell_funding_rate_pct"))
                fb_diff = difference(fb_sr, fb_br)
                patch["funding_diff_pct"] = round(float(fb_diff), 5) if (fb_diff is not None and isfinite(fb_diff)) else None
            if allow_stale_grace and stale_ages:
                patch["quote_stale"] = True
                patch["quote_stale_age_s"] = int(round(max(stale_ages)))
        else:
            # 离队固定卡单腿可用时保留可用腿的费率/溢价，不整卡抹白
            if allow_stale_grace:
                if buy_mkt is not None:
                    _apply_leg_display_metrics(patch, prefix="buy", mkt=buy_mkt, is_spot=buy_is_spot, pf_mem=pf_mem, now_dt=now_dt)
                if sell_mkt is not None:
                    _apply_leg_display_metrics(patch, prefix="sell", mkt=sell_mkt, is_spot=sell_is_spot, pf_mem=pf_mem, now_dt=now_dt)
                if stale_ages and (buy_mkt is not None or sell_mkt is not None):
                    patch["quote_stale"] = True
                    patch["quote_stale_age_s"] = int(round(max(stale_ages)))
            # 回退路径：保持原同刻快照不变，仅清洗现货腿并补齐同刻缺失差值
            if buy_is_spot:
                if orig_metrics.get("buy_premium_pct") is not None:
                    patch["buy_premium_pct"] = None
                if orig_metrics.get("buy_funding_rate_pct") is not None:
                    patch["buy_funding_rate_pct"] = None
                if orig_metrics.get("buy_funding_interval_hours") is not None:
                    patch["buy_funding_interval_hours"] = None
                if orig_metrics.get("buy_funding_cap_pct") is not None:
                    patch["buy_funding_cap_pct"] = None
                if orig_metrics.get("buy_funding_floor_pct") is not None:
                    patch["buy_funding_floor_pct"] = None
            if sell_is_spot:
                if orig_metrics.get("sell_premium_pct") is not None:
                    patch["sell_premium_pct"] = None
                if orig_metrics.get("sell_funding_rate_pct") is not None:
                    patch["sell_funding_rate_pct"] = None
                if orig_metrics.get("sell_funding_interval_hours") is not None:
                    patch["sell_funding_interval_hours"] = None
                if orig_metrics.get("sell_funding_cap_pct") is not None:
                    patch["sell_funding_cap_pct"] = None
                if orig_metrics.get("sell_funding_floor_pct") is not None:
                    patch["sell_funding_floor_pct"] = None
            if buy_is_spot or sell_is_spot:
                if orig_metrics.get("premium_diff_pct") is not None or "premium_diff_pct" not in orig_metrics:
                    patch["premium_diff_pct"] = None
            elif "premium_diff_pct" not in orig_metrics:
                fb_bp = _finite_metric_float(orig_metrics.get("buy_premium_pct"))
                fb_sp = _finite_metric_float(orig_metrics.get("sell_premium_pct"))
                patch["premium_diff_pct"] = round(fb_sp - fb_bp, 4) if (fb_bp is not None and fb_sp is not None) else None
            if "funding_diff_pct" not in orig_metrics:
                fb_br = 0.0 if buy_is_spot else _finite_metric_float(orig_metrics.get("buy_funding_rate_pct"))
                fb_sr = 0.0 if sell_is_spot else _finite_metric_float(orig_metrics.get("sell_funding_rate_pct"))
                fb_diff = difference(fb_sr, fb_br)
                patch["funding_diff_pct"] = round(float(fb_diff), 5) if (fb_diff is not None and isfinite(fb_diff)) else None

        if not patch:
            return sig
        return {**sig, "metrics": {**orig_metrics, **patch}}
    except Exception:  # noqa: BLE001 - 单条信号实时补齐异常不得拖挂整个队列接口
        _logger.warning("队列信号实时快照补齐降级 signal_id=%s", sig.get("signal_id"), exc_info=True)
        return sig


def _canonical_route_key_from_dict(route_obj: dict, *, fallback_symbol: str = "") -> str:
    return canonical_triage_route_key(
        symbol=str(route_obj.get("symbol") or fallback_symbol or ""),
        buy_exchange=str(route_obj.get("buy_exchange") or ""),
        buy_market_type=str(route_obj.get("buy_market_type") or "future"),
        buy_raw_symbol=route_obj.get("buy_raw_symbol") if isinstance(route_obj.get("buy_raw_symbol"), str) else None,
        buy_hl_dex=route_obj.get("buy_hl_dex") if isinstance(route_obj.get("buy_hl_dex"), str) else None,
        sell_exchange=str(route_obj.get("sell_exchange") or ""),
        sell_market_type=str(route_obj.get("sell_market_type") or "future"),
        sell_raw_symbol=route_obj.get("sell_raw_symbol") if isinstance(route_obj.get("sell_raw_symbol"), str) else None,
        sell_hl_dex=route_obj.get("sell_hl_dex") if isinstance(route_obj.get("sell_hl_dex"), str) else None,
    )


def _build_offline_pinned_signal(
    pin: TriagePinnedRoute,
    *,
    app_state: Any,
    store: Any,
    pf_mem: Any,
    delisting: DelistingContextIndex | None,
    now_dt: datetime,
    now_ms: int,
    stale_after: float,
) -> dict:
    """为暂离算法队列的固定交易对零 I/O 实时拼装同结构 2A 卡片（行情缺则降级显示 —）。"""
    base_metrics: dict[str, Any] = {}
    if store is not None:
        try:
            buy_raw = _lookup_live_leg_market(
                store,
                symbol=pin.symbol,
                exchange=pin.buy_exchange,
                market_type=pin.buy_market_type,
                raw_symbol=pin.buy_raw_symbol,
                hl_dex=pin.buy_hl_dex,
            )
            sell_raw = _lookup_live_leg_market(
                store,
                symbol=pin.symbol,
                exchange=pin.sell_exchange,
                market_type=pin.sell_market_type,
                raw_symbol=pin.sell_raw_symbol,
                hl_dex=pin.sell_hl_dex,
            )
            vols: list[float] = []
            if buy_raw is not None:
                fresh_b, age_b = _is_market_display_fresh(buy_raw, now_dt, stale_after)
                if fresh_b or max(age_b, _timestamp_age_seconds(buy_raw.timestamp, now_dt)) <= OFFLINE_PIN_STALE_GRACE_SECONDS:
                    b_vol = _finite_metric_float(buy_raw.volume_24h_usdt)
                    if b_vol is not None and b_vol >= 0:
                        base_metrics["buy_volume_24h_usdt"] = round(b_vol, 2)
                        vols.append(b_vol)
            if sell_raw is not None:
                fresh_s, age_s = _is_market_display_fresh(sell_raw, now_dt, stale_after)
                if fresh_s or max(age_s, _timestamp_age_seconds(sell_raw.timestamp, now_dt)) <= OFFLINE_PIN_STALE_GRACE_SECONDS:
                    s_vol = _finite_metric_float(sell_raw.volume_24h_usdt)
                    if s_vol is not None and s_vol >= 0:
                        base_metrics["sell_volume_24h_usdt"] = round(s_vol, 2)
                        vols.append(s_vol)
            if vols:
                base_metrics["volume_24h_usdt"] = round(min(vols), 2)
        except Exception:  # noqa: BLE001 - 单条离队固定卡成交额拼装降级不影响整体
            pass

    item: dict[str, Any] = {
        "signal_id": f"pin:{pin.route_key}",
        "signal_key": pin.route_key,
        "route_key": pin.route_key,
        "strategy_type": "PINNED_OFFLINE",
        "tier": "PINNED",
        "pinned": True,
        "pinned_at_ms": pin.pinned_at_ms,
        "pinned_source": "offline",
        "symbol": pin.symbol,
        "pair_type": pin.pair_type,
        "route": {
            "symbol": pin.symbol,
            "pair_type": pin.pair_type,
            "buy_exchange": pin.buy_exchange,
            "buy_market_type": pin.buy_market_type,
            "buy_raw_symbol": pin.buy_raw_symbol,
            "buy_hl_dex": pin.buy_hl_dex,
            "sell_exchange": pin.sell_exchange,
            "sell_market_type": pin.sell_market_type,
            "sell_raw_symbol": pin.sell_raw_symbol,
            "sell_hl_dex": pin.sell_hl_dex,
        },
        "metrics": base_metrics,
        "red_flags": [],
        "score": 0.0,
        "status": "PINNED",
        "expires_at_ms": 0,
        "created_at_ms": pin.pinned_at_ms,
        "updated_at_ms": now_ms,
    }
    if delisting is not None:
        item = _enrich_signal_delisting_flag(item, delisting, now_dt)
    enriched = _enrich_signal_live_metrics(
        item,
        app_state=app_state,
        store=store,
        pf_mem=pf_mem,
        now_dt=now_dt,
        stale_after=stale_after,
        allow_stale_grace=True,
    )
    dividend_ctx: DividendContextIndex | None = getattr(app_state, "dividend_context", None)
    if dividend_ctx is not None:
        enriched = _enrich_signal_dividend_flag(enriched, dividend_ctx, now_dt, store=store)
    return enriched


_PROMOTED_STALE_METRIC_KEYS = (
    "open_spread_pct",
    "close_spread_pct",
    "executable_open_pct",
    "buy_premium_pct",
    "sell_premium_pct",
    "premium_diff_pct",
    "buy_funding_rate_pct",
    "sell_funding_rate_pct",
    "funding_diff_pct",
    "buy_funding_interval_hours",
    "sell_funding_interval_hours",
    "buy_funding_cap_pct",
    "sell_funding_cap_pct",
    "buy_funding_floor_pct",
    "sell_funding_floor_pct",
    "buy_volume_24h_usdt",
    "sell_volume_24h_usdt",
    "volume_24h_usdt",
    "min_volume_24h_usdt",
    "net_edge_pct",
    "conservative_net_edge_pct",
    "expected_4h_net_funding_pct",
    "reversion_net_edge_pct",
    "max_positive_edge_usdt",
    "cap_summary",
    "pareto_style_tag",
    "has_pareto_companion",
)


def _is_dict_route_muted(
    route_obj: dict[str, Any] | None,
    *,
    fallback_symbol: str,
    risk_settings: Any,
    now_dt: datetime,
) -> bool:
    if risk_settings is None or not isinstance(route_obj, dict):
        return False
    sym = str(route_obj.get("symbol") or fallback_symbol or "").strip().upper()
    buy_ex = str(route_obj.get("buy_exchange") or "").strip().lower()
    sell_ex = str(route_obj.get("sell_exchange") or "").strip().lower()
    if not (sym and buy_ex and sell_ex):
        return False
    try:
        return route_is_muted(
            sym,
            buy_ex,
            sell_ex,
            risk_settings,
            now_dt,
            buy_hl_dex=route_obj.get("buy_hl_dex") if isinstance(route_obj.get("buy_hl_dex"), str) else None,
            sell_hl_dex=route_obj.get("sell_hl_dex") if isinstance(route_obj.get("sell_hl_dex"), str) else None,
            buy_raw_symbol=route_obj.get("buy_raw_symbol") if isinstance(route_obj.get("buy_raw_symbol"), str) else None,
            sell_raw_symbol=route_obj.get("sell_raw_symbol") if isinstance(route_obj.get("sell_raw_symbol"), str) else None,
        )
    except Exception:  # noqa: BLE001
        return False


def _filter_and_promote_muted_signals(
    signals: list[dict],
    *,
    risk_settings: Any | None,
    now_dt: datetime,
) -> list[dict]:
    """按最新静音规则即时过滤队列卡片（严格单向 both_directions=False 与 hl:<dex>）；主路线被屏蔽但有存活备选时立即原地提拔首条备选。"""
    if risk_settings is None or not signals:
        return signals
    out: list[dict] = []
    for sig in signals:
        if not isinstance(sig, dict):
            continue
        sym = str(sig.get("symbol") or "")
        route = sig.get("route") if isinstance(sig.get("route"), dict) else {}
        orig_metrics = sig.get("metrics") if isinstance(sig.get("metrics"), dict) else {}
        raw_alts = orig_metrics.get("alt_routes")
        alt_list = [a for a in raw_alts if isinstance(a, dict)] if isinstance(raw_alts, list) else []
        surviving_alts = [
            a
            for a in alt_list
            if not _is_dict_route_muted(a, fallback_symbol=sym, risk_settings=risk_settings, now_dt=now_dt)
        ]
        raw_frontier = sig.get("frontier")
        frontier_list = [f for f in raw_frontier if isinstance(f, dict)] if isinstance(raw_frontier, list) else None
        surviving_frontier = (
            [
                f
                for f in frontier_list
                if not _is_dict_route_muted(f, fallback_symbol=sym, risk_settings=risk_settings, now_dt=now_dt)
            ]
            if frontier_list is not None
            else None
        )
        primary_muted = _is_dict_route_muted(
            route,
            fallback_symbol=sym,
            risk_settings=risk_settings,
            now_dt=now_dt,
        )
        if not primary_muted:
            changed = len(surviving_alts) != len(alt_list) or (
                surviving_frontier is not None and frontier_list is not None and len(surviving_frontier) != len(frontier_list)
            )
            if not changed:
                out.append(sig)
            else:
                patched = dict(sig)
                if len(surviving_alts) != len(alt_list):
                    patched["metrics"] = {**orig_metrics, "alt_routes": surviving_alts}
                if surviving_frontier is not None:
                    patched["frontier"] = surviving_frontier
                out.append(patched)
            continue

        if not surviving_alts:
            continue

        # 主路线已被屏蔽但仍有存活备选：立即原地提拔首条未屏蔽备选并更换 signal_id，防点进详情/建卡劫持回旧静音主路线
        promoted = surviving_alts[0]
        rest_alts = surviving_alts[1:]
        new_sym = str(promoted.get("symbol") or route.get("symbol") or sym).strip().upper()
        new_pair_type = str(promoted.get("pair_type") or route.get("pair_type") or sig.get("pair_type") or "FF").strip().upper()
        new_route: dict[str, Any] = {
            "symbol": new_sym,
            "pair_type": new_pair_type,
            "buy_exchange": str(promoted.get("buy_exchange") or "").strip().lower(),
            "buy_market_type": str(promoted.get("buy_market_type") or "future").strip().lower(),
            "buy_raw_symbol": promoted.get("buy_raw_symbol"),
            "buy_hl_dex": promoted.get("buy_hl_dex"),
            "sell_exchange": str(promoted.get("sell_exchange") or "").strip().lower(),
            "sell_market_type": str(promoted.get("sell_market_type") or "future").strip().lower(),
            "sell_raw_symbol": promoted.get("sell_raw_symbol"),
            "sell_hl_dex": promoted.get("sell_hl_dex"),
        }
        promoted_rk = _canonical_route_key_from_dict(new_route, fallback_symbol=new_sym)
        orig_sig_id = str(sig.get("signal_id") or "")
        short_hash = hashlib.sha1(promoted_rk.encode("utf-8")).hexdigest()[:10]
        new_metrics = {k: v for k, v in orig_metrics.items() if k not in _PROMOTED_STALE_METRIC_KEYS}
        new_metrics["alt_routes"] = rest_alts
        open_val = _finite_metric_float(promoted.get("executable_open_pct"))
        if open_val is not None:
            new_metrics["open_spread_pct"] = open_val
            new_metrics["executable_open_pct"] = open_val
        for copy_key in (
            "net_edge_pct",
            "expected_4h_net_funding_pct",
            "reversion_net_edge_pct",
            "max_positive_edge_usdt",
            "trigger_mode",
            "cap_summary",
            "eval_track",
            "eval_track_reason",
            "short_window_scalp",
            "scalp_window_minutes",
            "scalp_zero_funding_net_pct",
        ):
            if promoted.get(copy_key) is not None:
                new_metrics[copy_key] = promoted[copy_key]
        if promoted.get("net_edge_pct") is not None:
            new_metrics["conservative_net_edge_pct"] = promoted["net_edge_pct"]
        if promoted.get("style_tag"):
            new_metrics["pareto_style_tag"] = promoted["style_tag"]
        promoted_score = _finite_metric_float(promoted.get("score"))
        patched_sig: dict[str, Any] = {
            **sig,
            "signal_id": f"promoted:{orig_sig_id}:{short_hash}",
            "promoted_from_signal_id": orig_sig_id,
            "signal_key": str(promoted.get("signal_key") or promoted_rk),
            "route_key": promoted_rk,
            "symbol": new_sym,
            "pair_type": new_pair_type,
            "route": new_route,
            "metrics": new_metrics,
        }
        if promoted_score is not None:
            patched_sig["score"] = promoted_score
        if surviving_frontier is not None:
            patched_sig["frontier"] = surviving_frontier
        if promoted.get("strategy_type"):
            patched_sig["strategy_type"] = str(promoted["strategy_type"])
        out.append(patched_sig)
    return out


_SIGNALS_CACHE_MAX_ENTRIES = 32
_SIGNALS_CACHE_MAX_TOTAL_BYTES = 4 * 1024 * 1024
_SIGNALS_INFLIGHT_MAX_ENTRIES = 32


@dataclass(frozen=True, slots=True)
class _CachedTriageSignalsEntry:
    created_mono: float
    token: tuple[object, ...]
    raw_bytes: bytes
    etag: str


@dataclass
class _SignalsInFlightEntry:
    task: asyncio.Task[tuple[dict[str, Any], bytes, str]]
    waiters: int = 0


def _unwrap_query_param(val: Any, default: Any) -> Any:
    if isinstance(val, Param):
        return val.default
    return default if val is None else val


def _invalidate_triage_signals_cache(request: Request) -> None:
    svc = getattr(request.app.state, "triage_dossier_service", None)
    if svc is not None:
        cache = getattr(svc, "_signals_response_cache", None)
        if isinstance(cache, dict):
            cache.clear()


def _current_signals_state_token(request: Request) -> tuple[object, ...]:
    app_state = request.app.state
    settings_repo = getattr(app_state, "settings_repo", None)
    delisting = getattr(app_state, "delisting_context", None)
    dividend = getattr(app_state, "dividend_context", None)
    shadow_svc = getattr(app_state, "huice_v23_shadow", None)
    engine = getattr(app_state, "semi_signal_engine", None)
    watch_q = getattr(engine, "watch_queue", None) if engine is not None else None
    return (
        current_triage_signals_epoch(),
        getattr(settings_repo, "risk_epoch", 0),
        getattr(settings_repo, "triage_pinned_epoch", 0),
        getattr(delisting, "version", 0),
        getattr(dividend, "version", 0),
        getattr(shadow_svc, "mode", "off"),
        id(getattr(shadow_svc, "_latest_comparison", None)) if shadow_svc is not None else 0,
        id(watch_q) if watch_q is not None else 0,
        len(watch_q) if isinstance(watch_q, (list, tuple)) else 0,
    )


async def _compute_triage_signals_payload(
    request: Request,
    *,
    active_only: bool = True,
    include_watch: bool = True,
    limit: int = 50,
    include_shadow: bool = True,
) -> dict[str, Any]:
    now_dt = datetime.now(UTC)
    now_ms = int(now_dt.timestamp() * 1000)
    repo: SemiSignalRepository | None = getattr(request.app.state, "semi_signal_repo", None)
    engine: SemiSignalEngine | None = getattr(request.app.state, "semi_signal_engine", None)
    intel: EventIntelContextReader | None = getattr(request.app.state, "event_intel_context", None)
    delisting: DelistingContextIndex | None = getattr(request.app.state, "delisting_context", None)
    dividend: DividendContextIndex | None = getattr(request.app.state, "dividend_context", None)
    ann_repo = getattr(request.app.state, "announcement_repo", None)
    store = getattr(request.app.state, "snapshot_store", None)
    pf_mem = getattr(request.app.state, "premium_funding_memory", None)
    settings_repo = getattr(request.app.state, "settings_repo", None)
    cached_risk = getattr(settings_repo, "_cached_risk_settings", None)
    if cached_risk is None and settings_repo is not None:
        try:
            cached_risk = await settings_repo.get_risk_settings()
        except Exception:  # noqa: BLE001
            cached_risk = None
    stale_after = float(getattr(cached_risk, "stale_after_seconds", 120.0) or 120.0)
    watched_symbols = {
        str(s).strip().upper()
        for s in (getattr(cached_risk, "triage_watched_symbols", ()) or ())
        if str(s).strip()
    }
    disfavored_exchanges = [
        str(ex).strip().lower()
        for ex in (getattr(cached_risk, "triage_disfavored_exchanges", ()) or ())
        if str(ex).strip()
    ]
    pinned_routes: list[TriagePinnedRoute] = []
    get_pinned = getattr(settings_repo, "get_triage_pinned_routes", None)
    if callable(get_pinned):
        try:
            pinned_routes = list(await get_pinned())
        except Exception:  # noqa: BLE001 - 固定列表读取异常绝不拖挂队列主链路
            _logger.warning("读取固定交易对列表降级", exc_info=True)
            pinned_routes = []
    pinned_by_key = {p.route_key: p for p in pinned_routes}
    _sync_hl_bbo_pins_from_routes(request.app.state, pinned_routes)

    if delisting is not None and ann_repo is not None:
        try:
            await asyncio.wait_for(delisting.refresh_if_stale(ann_repo, now=now_dt), timeout=0.5)
        except Exception:  # noqa: BLE001
            pass
    if dividend is not None:
        dividend.update_aliases(list(getattr(cached_risk, "symbol_aliases", ()) or ()))
        if ann_repo is not None:
            try:
                await asyncio.wait_for(dividend.refresh_if_stale(ann_repo, now=now_dt), timeout=0.5)
            except Exception:  # noqa: BLE001
                pass

    actionable = await repo.list_recent(active_only=active_only, limit=limit, now_ms=now_ms) if repo is not None else []
    watch = engine.watch_queue[:limit] if (include_watch and engine is not None) else []
    actionable = _filter_and_promote_muted_signals(actionable, risk_settings=cached_risk, now_dt=now_dt)
    watch = _filter_and_promote_muted_signals(watch, risk_settings=cached_risk, now_dt=now_dt)
    if delisting is not None:
        actionable = [_enrich_signal_delisting_flag(item, delisting, now_dt) for item in actionable]
        watch = [_enrich_signal_delisting_flag(item, delisting, now_dt) for item in watch]
    actionable = [
        _enrich_signal_live_metrics(
            item,
            app_state=request.app.state,
            store=store,
            pf_mem=pf_mem,
            now_dt=now_dt,
            stale_after=stale_after,
        )
        for item in actionable
    ]
    watch = [
        _enrich_signal_live_metrics(
            item,
            app_state=request.app.state,
            store=store,
            pf_mem=pf_mem,
            now_dt=now_dt,
            stale_after=stale_after,
        )
        for item in watch
    ]
    # 派息/疑似抢跑补标严格放在实时指标刷新之后，使用最新溢价、费率与参考价
    if dividend is not None:
        actionable = [_enrich_signal_dividend_flag(item, dividend, now_dt, store=store) for item in actionable]
        watch = [_enrich_signal_dividend_flag(item, dividend, now_dt, store=store) for item in watch]

    ambush_svc = getattr(request.app.state, "structural_ambush_service", None)

    def _inject_queue_meta(item: dict) -> dict:
        sym_u = str(item.get("symbol") or "").strip().upper()
        route = item.get("route") if isinstance(item.get("route"), dict) else {}
        rk = _canonical_route_key_from_dict(route, fallback_symbol=sym_u)
        m = item.get("metrics") if isinstance(item.get("metrics"), dict) else {}
        q_tier = item.get("queue_tier") or m.get("queue_tier")
        is_watched = sym_u in watched_symbols
        is_pinned = rk in pinned_by_key
        eng_ver = str(item.get("engine_version") or m.get("engine_version") or LEGACY_ENGINE_VERSION)
        p_hash = str(item.get("params_hash") or m.get("params_hash") or LEGACY_PARAMS_HASH)
        sub_track = item.get("sub_track") or m.get("sub_track") or m.get("trigger_mode") or item.get("strategy_type")
        sub_badge = item.get("sub_track_badge") or m.get("sub_track_badge")
        cracks = ambush_svc.get_cracks_for_route(rk) if (ambush_svc is not None and rk) else None
        patched = {
            **item,
            "watched": is_watched,
            "pinned": is_pinned,
            "route_key": rk,
            "engine_version": eng_ver,
            "params_hash": p_hash,
            "sub_track": str(sub_track) if sub_track else None,
            "sub_track_badge": str(sub_badge) if sub_badge else None,
            "structural_cracks": cracks,
        }
        if q_tier is not None and not patched.get("queue_tier"):
            patched["queue_tier"] = str(q_tier)
        if is_pinned:
            patched["pinned_at_ms"] = pinned_by_key[rk].pinned_at_ms
        return patched

    shadow_svc: HuiceV23ShadowEvaluator | None = getattr(request.app.state, "huice_v23_shadow", None)
    huice_mode = shadow_svc.mode if shadow_svc is not None else "off"
    if shadow_svc is not None and huice_mode == "active":
        v23_active_raw = shadow_svc.get_active_queue_signals(limit=limit, risk_settings=cached_risk, now=now_dt)
        if delisting is not None:
            v23_active_raw = [_enrich_signal_delisting_flag(item, delisting, now_dt) for item in v23_active_raw]
        v23_active_raw = [
            _enrich_signal_live_metrics(
                item,
                app_state=request.app.state,
                store=store,
                pf_mem=pf_mem,
                now_dt=now_dt,
                stale_after=stale_after,
            )
            for item in v23_active_raw
        ]
        if dividend is not None:
            v23_active_raw = [_enrich_signal_dividend_flag(item, dividend, now_dt, store=store) for item in v23_active_raw]
        actionable = [_inject_queue_meta(item) for item in v23_active_raw]
    else:
        actionable = [_inject_queue_meta(item) for item in actionable]
    watch = [_inject_queue_meta(item) for item in watch]

    # 仅存在 S/J 统一分层信号时启用分层置顶（S 绿卡 > J 黄卡 > 兼容旧记录），无分层时严格保留原序兼容旧客户端/单测
    has_tiered = any(
        str(item.get("queue_tier") or (item.get("metrics") or {}).get("queue_tier") or "").upper() in {"S", "J"}
        for item in actionable
    )
    if has_tiered:
        def _actionable_sort_key(item: dict) -> tuple[int, float, float]:
            qt = str(item.get("queue_tier") or (item.get("metrics") or {}).get("queue_tier") or "").upper()
            rank = 0 if qt == "S" else (1 if qt == "J" else 2)
            if rank == 2:
                return (2, 0.0, 0.0)
            v_raw = item.get("v_star")
            if v_raw is None and isinstance(item.get("metrics"), dict):
                v_raw = item["metrics"].get("v_star")
            v_val = float(v_raw) if isinstance(v_raw, (int, float)) and isfinite(float(v_raw)) else -1e9
            score_val = float(item.get("score") or 0.0)
            return (rank, -v_val, -score_val)

        actionable.sort(key=_actionable_sort_key)

    live_by_key: dict[str, tuple[str, dict]] = {}
    for item in actionable:
        rk = str(item.get("route_key") or "")
        if rk and rk not in live_by_key:
            live_by_key[rk] = ("actionable", item)
    for item in watch:
        rk = str(item.get("route_key") or "")
        if rk and rk not in live_by_key:
            live_by_key[rk] = ("watch", item)

    pinned_items: list[dict] = []
    for pin in pinned_routes:
        live_hit = live_by_key.get(pin.route_key)
        if live_hit is not None:
            src_layer, live_sig = live_hit
            pinned_items.append(
                {
                    **live_sig,
                    "pinned": True,
                    "pinned_at_ms": pin.pinned_at_ms,
                    "pinned_source": src_layer,
                    "route_key": pin.route_key,
                }
            )
        else:
            pinned_items.append(
                _build_offline_pinned_signal(
                    pin,
                    app_state=request.app.state,
                    store=store,
                    pf_mem=pf_mem,
                    delisting=delisting,
                    now_dt=now_dt,
                    now_ms=now_ms,
                    stale_after=stale_after,
                )
            )

    ambush_summary_count = (
        ambush_svc.get_summary_count(risk_settings=cached_risk, now_dt=now_dt)
        if ambush_svc is not None
        else 0
    )

    return {
        "generated_at_ms": now_ms,
        "event_intel_health": intel.health(now_ms=now_ms) if intel is not None else {"configured": False, "stale": False},
        "actionable": actionable,
        "watch": watch,
        "pinned": pinned_items,
        "watched_symbols": sorted(watched_symbols),
        "disfavored_exchanges": disfavored_exchanges,
        "alias_groups": build_symbol_alias_groups(list(getattr(cached_risk, "symbol_aliases", ()) or ())),
        "huice_v23_mode": huice_mode,
        "huice_v23_shadow": (
            shadow_svc.get_comparison_payload(risk_settings=cached_risk, now=now_dt)
            if (include_shadow and shadow_svc is not None)
            else None
        ),
        "ambush_summary": {"count": ambush_summary_count},
    }


async def _resolve_triage_signals_bundle(
    request: Request,
    *,
    active_only: bool,
    include_watch: bool,
    limit: int,
    include_shadow: bool,
) -> tuple[dict[str, Any] | None, bytes, str]:
    ttl_s = perf_triage_ttl_ms() / 1000.0
    token_snap = _current_signals_state_token(request)
    param_key = (bool(active_only), bool(include_watch), int(limit), bool(include_shadow))
    dossier_svc = _triage_service(request)
    cache = getattr(dossier_svc, "_signals_response_cache", None)
    if not isinstance(cache, OrderedDict):
        cache = OrderedDict()
        dossier_svc._signals_response_cache = cache
    inflight = getattr(dossier_svc, "_signals_inflight", None)
    if not isinstance(inflight, dict):
        inflight = {}
        dossier_svc._signals_inflight = inflight

    if ttl_s > 0.0:
        hit = cache.get(param_key)
        if isinstance(hit, _CachedTriageSignalsEntry):
            if hit.token == token_snap and (time.monotonic() - hit.created_mono) < ttl_s:
                cache.move_to_end(param_key)
                return None, hit.raw_bytes, hit.etag
            cache.pop(param_key, None)

    inflight_key = (token_snap, param_key)
    flight = inflight.get(inflight_key)
    if not isinstance(flight, _SignalsInFlightEntry):
        if len(inflight) >= _SIGNALS_INFLIGHT_MAX_ENTRIES:
            computed = await _compute_triage_signals_payload(
                request,
                active_only=bool(active_only),
                include_watch=bool(include_watch),
                limit=int(limit),
                include_shadow=bool(include_shadow),
            )
            encoded = encode_json_bytes(computed)
            return computed, encoded, compute_weak_etag(encoded)

        flight_ref: _SignalsInFlightEntry | None = None

        async def _produce() -> tuple[dict[str, Any], bytes, str]:
            try:
                computed = await _compute_triage_signals_payload(
                    request,
                    active_only=bool(active_only),
                    include_watch=bool(include_watch),
                    limit=int(limit),
                    include_shadow=bool(include_shadow),
                )
                encoded = encode_json_bytes(computed)
                tag = compute_weak_etag(encoded)
                if (
                    ttl_s > 0.0
                    and len(encoded) <= _SIGNALS_CACHE_MAX_TOTAL_BYTES
                    and _current_signals_state_token(request) == token_snap
                ):
                    cache[param_key] = _CachedTriageSignalsEntry(
                        created_mono=time.monotonic(),
                        token=token_snap,
                        raw_bytes=encoded,
                        etag=tag,
                    )
                    cache.move_to_end(param_key)
                    while len(cache) > _SIGNALS_CACHE_MAX_ENTRIES:
                        cache.popitem(last=False)
                    total_bytes = sum(
                        len(v.raw_bytes)
                        for v in cache.values()
                        if isinstance(v, _CachedTriageSignalsEntry)
                    )
                    while cache and total_bytes > _SIGNALS_CACHE_MAX_TOTAL_BYTES:
                        _, evicted = cache.popitem(last=False)
                        if isinstance(evicted, _CachedTriageSignalsEntry):
                            total_bytes -= len(evicted.raw_bytes)
                return computed, encoded, tag
            finally:
                if flight_ref is not None and inflight.get(inflight_key) is flight_ref:
                    inflight.pop(inflight_key, None)

        flight_ref = _SignalsInFlightEntry(task=asyncio.create_task(_produce()), waiters=0)
        inflight[inflight_key] = flight_ref
        flight = flight_ref

    flight.waiters += 1
    try:
        computed_payload, raw_bytes, etag = await asyncio.shield(flight.task)
    finally:
        flight.waiters -= 1
        if flight.waiters <= 0 and inflight.get(inflight_key) is flight:
            inflight.pop(inflight_key, None)
            if not flight.task.done():
                flight.task.cancel()
    return computed_payload, raw_bytes, etag


async def list_triage_signals(
    request: Request,
    active_only: bool = Query(default=True),
    include_watch: bool = Query(default=True),
    limit: int = Query(default=50, ge=1, le=200),
    include_shadow: bool = Query(default=True),
) -> dict:
    """Python 侧直接调用入口：共享 Single-Flight 与有界响应缓存，每次返回独立反序列化 dict 防调用方原地修改。"""
    _, raw_bytes, _ = await _resolve_triage_signals_bundle(
        request,
        active_only=bool(_unwrap_query_param(active_only, True)),
        include_watch=bool(_unwrap_query_param(include_watch, True)),
        limit=int(_unwrap_query_param(limit, 50)),
        include_shadow=bool(_unwrap_query_param(include_shadow, True)),
    )
    return decode_json_bytes(raw_bytes)


async def build_triage_signals_http_response(
    request: Request,
    *,
    active_only: bool = True,
    include_watch: bool = True,
    limit: int = 50,
    include_shadow: bool = True,
) -> Response:
    _, raw_bytes, etag = await _resolve_triage_signals_bundle(
        request,
        active_only=bool(_unwrap_query_param(active_only, True)),
        include_watch=bool(_unwrap_query_param(include_watch, True)),
        limit=int(_unwrap_query_param(limit, 50)),
        include_shadow=bool(_unwrap_query_param(include_shadow, True)),
    )
    return build_json_or_304_response(
        raw_bytes,
        etag=etag,
        if_none_match=request.headers.get("if-none-match"),
    )


@router.get("/signals")
async def get_triage_signals_http(
    request: Request,
    active_only: bool = Query(default=True),
    include_watch: bool = Query(default=True),
    limit: int = Query(default=50, ge=1, le=200),
    include_shadow: bool = Query(default=True),
) -> Response:
    return await build_triage_signals_http_response(
        request,
        active_only=active_only,
        include_watch=include_watch,
        limit=limit,
        include_shadow=include_shadow,
    )


@router.get("/ambush")
async def get_triage_ambush(
    request: Request,
    filter: str = Query(default="all"),
    limit: int = Query(default=60, ge=1, le=80),
) -> dict:
    """#T068 只读查询结构埋伏池（纯内存 O(80) + #T064 按剧本方向过滤，零 SQL）。"""
    now_dt = datetime.now(UTC)
    ambush_svc = getattr(request.app.state, "structural_ambush_service", None)
    if ambush_svc is None:
        return {
            "items": [],
            "summary": {"count": 0, "a_ready": 0, "b_ready": 0, "muted_hidden": 0},
            "warming_up": True,
            "generated_at_ms": int(now_dt.timestamp() * 1000),
            "schema_version": 1,
        }
    settings_repo = getattr(request.app.state, "settings_repo", None)
    cached_risk = getattr(settings_repo, "_cached_risk_settings", None)
    if cached_risk is None and settings_repo is not None:
        try:
            cached_risk = await settings_repo.get_risk_settings()
        except Exception:  # noqa: BLE001
            cached_risk = None
    board = ambush_svc.get_board(
        filter_mode=filter,
        limit=limit,
        risk_settings=cached_risk,
        now_dt=now_dt,
    )
    return board.model_dump(mode="json")


@router.get("/huice-v23-shadow")
async def get_huice_v23_shadow_comparison(request: Request) -> dict:
    """只读查询 Huice v2.3 双轨影子实时对照快照（① 旧推·新拦 / ② 新旧双命中 / ③ 旧漏·v2.3 新增）。"""
    shadow_svc: HuiceV23ShadowEvaluator | None = getattr(request.app.state, "huice_v23_shadow", None)
    if shadow_svc is None:
        return {"enabled": False, "mode": "off", "summary": {"mode": "off"}, "legacy_only_blocked": [], "both_matched": [], "v23_only_added": []}
    settings_repo = getattr(request.app.state, "settings_repo", None)
    cached_risk = getattr(settings_repo, "_cached_risk_settings", None)
    if cached_risk is None and settings_repo is not None:
        try:
            cached_risk = await settings_repo.get_risk_settings()
        except Exception:  # noqa: BLE001
            cached_risk = None
    return shadow_svc.get_comparison_payload(risk_settings=cached_risk, now=datetime.now(UTC))


@router.get("/snapshots")
async def get_triage_snapshots(
    request: Request,
    hours: int = Query(default=24),
    limit: int = Query(default=120, ge=1, le=300),
) -> dict:
    """只读查询「待判信号快照回溯与通知验真」（复用 semi_snapshots + semi_outcomes，零 DB 迁移 / 零额外 REST）。"""
    if hours not in ALLOWED_REPLAY_HOURS:
        raise HTTPException(status_code=422, detail="hours 仅支持 6 / 24 / 72")
    fb_store = getattr(request.app.state, "semi_feedback_store", None)
    db = getattr(fb_store, "db", None)
    repo: SemiSignalRepository | None = getattr(request.app.state, "semi_signal_repo", None)
    if db is None and repo is not None:
        db = getattr(repo, "db", None)
    store = getattr(request.app.state, "snapshot_store", None)
    pf_mem = getattr(request.app.state, "premium_funding_memory", None)
    shadow_svc: HuiceV23ShadowEvaluator | None = getattr(request.app.state, "huice_v23_shadow", None)
    settings_repo = getattr(request.app.state, "settings_repo", None)
    cached_risk = getattr(settings_repo, "_cached_risk_settings", None)
    if cached_risk is None and settings_repo is not None:
        try:
            cached_risk = await settings_repo.get_risk_settings()
        except Exception:  # noqa: BLE001
            cached_risk = None
    stale_after = float(getattr(cached_risk, "stale_after_seconds", 120.0) or 120.0)
    now_ms = int(time.time() * 1000)

    legacy_keys: set[str] = set()
    if repo is not None:
        try:
            active_rows = await repo.list_recent(active_only=True, limit=200, now_ms=now_ms)
            for item in active_rows:
                route = item.get("route") if isinstance(item.get("route"), dict) else {}
                sym_u = str(item.get("symbol") or route.get("symbol") or "").strip().upper()
                rk = _canonical_route_key_from_dict(route, fallback_symbol=sym_u)
                if rk:
                    legacy_keys.add(rk)
        except Exception:  # noqa: BLE001 - 队列态瞬时读失败不阻断历史快照回溯
            _logger.warning("get_triage_snapshots failed to read active legacy routes", exc_info=True)

    return await build_triage_snapshots_payload(
        db=db,
        hours=hours,
        limit=limit,
        now_ms=now_ms,
        app_state=request.app.state,
        store=store,
        pf_mem=pf_mem,
        feedback_store=fb_store,
        shadow_svc=shadow_svc,
        legacy_actionable_keys=frozenset(legacy_keys),
        stale_after=stale_after,
        lookup_leg_market=_lookup_live_leg_market,
        is_market_fresh=_is_market_display_fresh,
        apply_bbo_overlay=apply_live_bbo_overlay,
        timestamp_age_seconds=_timestamp_age_seconds,
        premium_fn=_premium_metric_with_denoise,
    )


def attach_huice_v23_dossier_eval(
    request: Request,
    spec: DossierRouteSpec,
    dossier: dict,
) -> dict:
    """为 Web/Mobile 研判单统一挂载 Huice v2.3 评估结果（优先按 dossier.route 已解析 raw_symbol 查表）。"""
    shadow_svc: HuiceV23ShadowEvaluator | None = getattr(request.app.state, "huice_v23_shadow", None)
    if shadow_svc is None or not isinstance(dossier, dict):
        return dossier
    route_out = dossier.get("route") if isinstance(dossier.get("route"), dict) else {}
    buy_ex = str(route_out.get("buy_exchange") or spec.buy_exchange)
    sell_ex = str(route_out.get("sell_exchange") or spec.sell_exchange)
    buy_mt = str(route_out.get("buy_market_type") or spec.buy_market_type.value)
    sell_mt = str(route_out.get("sell_market_type") or spec.sell_market_type.value)
    buy_raw = route_out.get("buy_raw_symbol") or spec.buy_raw_symbol
    sell_raw = route_out.get("sell_raw_symbol") or spec.sell_raw_symbol
    buy_dex = route_out.get("buy_hl_dex") or spec.buy_hl_dex
    sell_dex = route_out.get("sell_hl_dex") or spec.sell_hl_dex
    if buy_ex.strip().lower() == "hyperliquid" and not buy_dex:
        buy_dex = "main"
    if sell_ex.strip().lower() == "hyperliquid" and not sell_dex:
        sell_dex = "main"
    rk = canonical_triage_route_key(
        symbol=str(route_out.get("symbol") or spec.symbol),
        buy_exchange=buy_ex,
        buy_market_type=buy_mt,
        buy_raw_symbol=buy_raw,
        buy_hl_dex=buy_dex,
        sell_exchange=sell_ex,
        sell_market_type=sell_mt,
        sell_raw_symbol=sell_raw,
        sell_hl_dex=sell_dex,
    )
    v23_eval = shadow_svc.lookup_route_eval(rk)
    if v23_eval is None:
        rk_spec = canonical_triage_route_key(
            symbol=spec.symbol,
            buy_exchange=spec.buy_exchange,
            buy_market_type=spec.buy_market_type.value,
            buy_raw_symbol=spec.buy_raw_symbol,
            buy_hl_dex=spec.buy_hl_dex,
            sell_exchange=spec.sell_exchange,
            sell_market_type=spec.sell_market_type.value,
            sell_raw_symbol=spec.sell_raw_symbol,
            sell_hl_dex=spec.sell_hl_dex,
        )
        v23_eval = shadow_svc.lookup_route_eval(rk_spec)
    dossier["huice_v23_mode"] = shadow_svc.mode
    dossier["huice_v23_eval"] = v23_eval
    return dossier


@router.get("/dossier")
async def get_triage_dossier(
    request: Request,
    signal_id: str | None = Query(default=None),
    draft_id: str | None = Query(default=None),
    symbol: str | None = Query(default=None),
    pair_type: str = Query(default="FF"),
    buy_exchange: str | None = Query(default=None),
    buy_market_type: str = Query(default="future"),
    sell_exchange: str | None = Query(default=None),
    sell_market_type: str = Query(default="future"),
    buy_raw_symbol: str | None = Query(default=None),
    sell_raw_symbol: str | None = Query(default=None),
    buy_hl_dex: str | None = Query(default=None),
    sell_hl_dex: str | None = Query(default=None),
    strategy_type: str = Query(default="SPREAD_REVERSION"),
    trigger_mode: str | None = Query(default=None),
    hours: int = Query(default=24, ge=6, le=72),
    target_rr: float = Query(default=2.0, ge=1.0, le=5.0),
    force_refresh: bool = Query(default=False),
) -> dict:
    spec = await resolve_dossier_spec(
        request,
        signal_id=signal_id,
        draft_id=draft_id,
        symbol=symbol,
        pair_type=pair_type,
        buy_exchange=buy_exchange,
        buy_market_type=buy_market_type,
        sell_exchange=sell_exchange,
        sell_market_type=sell_market_type,
        buy_raw_symbol=buy_raw_symbol,
        sell_raw_symbol=sell_raw_symbol,
        buy_hl_dex=buy_hl_dex,
        sell_hl_dex=sell_hl_dex,
        strategy_type=strategy_type,
        trigger_mode=trigger_mode,
    )
    dossier = await _triage_service(request).build_dossier(
        request.app.state,
        spec,
        hours=hours,
        target_rr=target_rr,
        force_refresh=force_refresh,
    )
    return attach_huice_v23_dossier_eval(request, spec, dossier)


@router.get("/price-performance")
async def get_triage_price_performance(
    request: Request,
    signal_id: str | None = Query(default=None),
    draft_id: str | None = Query(default=None),
    symbol: str | None = Query(default=None),
    pair_type: str = Query(default="FF"),
    buy_exchange: str | None = Query(default=None),
    buy_market_type: str = Query(default="future"),
    sell_exchange: str | None = Query(default=None),
    sell_market_type: str = Query(default="future"),
    buy_raw_symbol: str | None = Query(default=None),
    sell_raw_symbol: str | None = Query(default=None),
    buy_hl_dex: str | None = Query(default=None),
    sell_hl_dex: str | None = Query(default=None),
    strategy_type: str = Query(default="SPREAD_REVERSION"),
    trigger_mode: str | None = Query(default=None),
    hours: int = Query(default=72, ge=1, le=72),
) -> dict:
    """轻量按需查询双腿 1h/4h/24h 涨跌幅与 24h/72h 累计涨跌幅走势（切 72h 不重跑研判主链路）。"""
    spec = await resolve_dossier_spec(
        request,
        signal_id=signal_id,
        draft_id=draft_id,
        symbol=symbol,
        pair_type=pair_type,
        buy_exchange=buy_exchange,
        buy_market_type=buy_market_type,
        sell_exchange=sell_exchange,
        sell_market_type=sell_market_type,
        buy_raw_symbol=buy_raw_symbol,
        sell_raw_symbol=sell_raw_symbol,
        buy_hl_dex=buy_hl_dex,
        sell_hl_dex=sell_hl_dex,
        strategy_type=strategy_type,
        trigger_mode=trigger_mode,
    )
    return await _triage_service(request).fetch_price_performance(
        request.app.state,
        spec,
        hours=hours,
    )


@router.get("/mutes")
async def list_triage_mutes(request: Request) -> dict:
    """列出当前生效的研判屏蔽项（含交易所黑名单、永久整币/路线黑名单与临时静音，永久项优先）。"""
    settings_repo = getattr(request.app.state, "settings_repo", None)
    if settings_repo is None:
        raise HTTPException(status_code=503, detail="Settings repository is not ready")
    now = datetime.now(UTC)
    risk = await settings_repo.get_risk_settings()
    items = _serialize_active_triage_mutes(
        risk.big_spread_alert_mutes,
        now,
        muted_exchanges=risk.triage_muted_exchanges,
    )
    return {
        "items": items,
        "muted_exchanges": list(risk.triage_muted_exchanges),
        "default_excluded_exchanges": _default_excluded_exchanges(request),
        "total": len(items),
        "permanent_count": sum(1 for item in items if item["permanent"]),
    }


@router.post("/mute")
async def mute_triage_route(payload: TriageMuteRequest, request: Request) -> dict:
    """执行交易所永久黑名单、整币/路线 1-8760h 定时静音或永久黑名单（until=None），并同步撤旧活跃与 WATCH 信号。"""
    with triage_signals_write_guard():
        _invalidate_triage_signals_cache(request)
        res = await _mute_triage_route_inner(payload, request)
        _invalidate_triage_signals_cache(request)
        return res


async def _mute_triage_route_inner(payload: TriageMuteRequest, request: Request) -> dict:
    settings_repo = getattr(request.app.state, "settings_repo", None)
    if settings_repo is None:
        raise HTTPException(status_code=503, detail="Settings repository is not ready")

    now = datetime.now(UTC)
    now_ms = int(now.timestamp() * 1000)
    engine: SemiSignalEngine | None = getattr(request.app.state, "semi_signal_engine", None)
    repo: SemiSignalRepository | None = getattr(request.app.state, "semi_signal_repo", None)

    raw_symbol = payload.symbol.strip()
    raw_exchange = payload.exchange.strip() if payload.exchange is not None else ""

    # 交易所级永久黑名单（仅当 symbol 为空或 "*" 时生效，不中断 collector 行情采集与标的查询）
    if raw_exchange and raw_symbol in {"", "*"}:
        ex = _normalize_valid_exchange(raw_exchange)
        try:
            saved_risk, _ = await settings_repo.mutate_triage_muted_exchanges_atomic(ex, add=True)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail="屏蔽交易所数量已达上限（最多 64 个）") from exc
        if engine is not None:
            engine.sync_runtime_muted_exchanges(saved_risk.triage_muted_exchanges)
        sentinel_svc: ArbSentinelService | None = getattr(request.app.state, "arb_sentinel_service", None)
        if sentinel_svc is not None:
            sentinel_svc.sync_runtime_mutes(
                saved_risk.big_spread_alert_mutes,
                muted_exchanges=saved_risk.triage_muted_exchanges,
            )
        reason_text = payload.reason.strip() or "研判台永久拉黑交易所"
        dismissed = 0
        if repo is not None:
            dismissed = await repo.mark_dismiss_matching_exchange(
                ex,
                reason=f"{reason_text}（{ex}）",
                now_ms=now_ms,
                risk_settings=saved_risk,
                now=now,
            )
        pruned_watch = (
            engine.prune_watch_matching_exchange(ex, risk_settings=saved_risk, now=now)
            if engine is not None
            else 0
        )
        if engine is not None and repo is not None:
            fb_ref = getattr(request.app.state, "semi_feedback_store", None)
            for sym_u, active_w in list(engine.thesis_fsm._groups.items()):
                try:
                    w_sig = await repo.get(active_w.signal_id)
                except Exception:  # noqa: BLE001
                    continue
                if not isinstance(w_sig, dict):
                    continue
                w_route = w_sig.get("route") if isinstance(w_sig.get("route"), dict) else {}
                wb = str(w_route.get("buy_exchange") or "").lower()
                ws = str(w_route.get("sell_exchange") or "").lower()
                wb_dex = effective_leg_hl_dex(wb, w_route.get("buy_hl_dex"), w_route.get("buy_raw_symbol"))
                ws_dex = effective_leg_hl_dex(ws, w_route.get("sell_hl_dex"), w_route.get("sell_raw_symbol"))
                if not (exchange_rule_matches(ex, wb, wb_dex) or exchange_rule_matches(ex, ws, ws_dex)):
                    continue
                if _sig_has_surviving_alt_route(
                    w_sig,
                    buy_pat=ex,
                    sell_pat="*",
                    both_directions=True,
                    risk_settings=saved_risk,
                    now=now,
                ):
                    continue
                close_reason = f"{reason_text}（{ex}）"
                engine.thesis_fsm._close_wave(active_w, now_ms=now_ms, reason=close_reason)
                await repo.close_unified_wave_signal(
                    active_w.group_key,
                    status="DISMISSED",
                    reason=close_reason,
                    push_action="SILENT_DISMISS",
                    now_ms=now_ms,
                )
                if fb_ref is not None:
                    try:
                        await fb_ref.write_snapshot_sync(
                            event="CLOSE",
                            group_key=active_w.group_key,
                            wave_id=active_w.wave_id,
                            signal_id=active_w.signal_id,
                            symbol=sym_u,
                            tier="DROPPED",
                            family=active_w.family,
                            h_star=active_w.h_star,
                            v_star=active_w.v_star,
                            score=0.0,
                            primary_route_key=active_w.primary_route_key,
                            features={"close_reason": close_reason},
                            ts_ms=now_ms,
                        )
                    except Exception:  # noqa: BLE001
                        pass
        items = _serialize_active_triage_mutes(
            saved_risk.big_spread_alert_mutes,
            now,
            muted_exchanges=saved_risk.triage_muted_exchanges,
        )
        return {
            "ok": True,
            "symbol": "*",
            "exchange": ex,
            "buy_exchange": ex,
            "sell_exchange": "*",
            "both_directions": True,
            "permanent": True,
            "scope": "exchange",
            "expires_at": None,
            "dismissed_signals": dismissed,
            "pruned_watch": pruned_watch,
            "muted_exchanges": list(saved_risk.triage_muted_exchanges),
            "default_excluded_exchanges": _default_excluded_exchanges(request),
            "items": items,
        }

    is_permanent = bool(payload.permanent or payload.duration_hours is None)
    expires_at = None if is_permanent else (now + timedelta(hours=int(payload.duration_hours)))
    current_risk = await settings_repo.get_risk_settings()
    if raw_exchange:
        # 指定 symbol + exchange 时规范落盘为单交易所/子DEX+单标的双向屏蔽 (sym, ex, "*", both_directions=True)
        buy_ex = _normalize_valid_exchange(raw_exchange)
        sell_ex = "*"
        both_dirs = True
        venue_hint: str | None = buy_ex
    else:
        buy_ex = payload.buy_exchange.strip().lower() or "*"
        sell_ex = payload.sell_exchange.strip().lower() or "*"
        both_dirs = bool(payload.both_directions)
        if buy_ex != "*":
            buy_ex = _normalize_valid_exchange(buy_ex)
        if sell_ex != "*":
            sell_ex = _normalize_valid_exchange(sell_ex)
        if (buy_ex == "*") != (sell_ex == "*"):
            single_ex = sell_ex if buy_ex == "*" else buy_ex
            if both_dirs:
                buy_ex, sell_ex = single_ex, "*"
            elif buy_ex == "*":
                sell_ex = single_ex
            else:
                buy_ex = single_ex
        venue_hint = buy_ex if (buy_ex != "*" and sell_ex == "*") else (sell_ex if (sell_ex != "*" and buy_ex == "*") else None)
    sym = canonicalize_triage_mute_symbol(
        raw_symbol,
        list(current_risk.symbol_aliases),
        venue_key=venue_hint,
    )

    is_ex_sym = (buy_ex == "*") != (sell_ex == "*")
    default_reason = (
        ("研判台单所单币永久黑名单" if is_permanent else "研判台单所单币一键静音")
        if is_ex_sym
        else ("研判台永久黑名单" if is_permanent else "研判台一键静音")
    )
    reason_text = payload.reason.strip() or default_reason

    try:
        new_mute = BigSpreadMute(
            symbol=sym,
            buy_exchange=buy_ex,
            sell_exchange=sell_ex,
            both_directions=both_dirs,
            until=expires_at,
            note=reason_text,
            created_at=now,
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="屏蔽标的或交易所格式无效（标的不可为通配符 *）") from exc

    try:
        saved_mutes, _ = await settings_repo.mutate_big_spread_mutes_atomic(
            new_mute,
            mute=new_mute,
            dedupe_reverse_bidirectional=bool(new_mute.both_directions),
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="屏蔽与黑名单列表最多 500 条") from exc

    dismiss_label = f"{reason_text}（永久黑名单）" if is_permanent else f"{reason_text}（{payload.duration_hours}h）"
    if engine is not None:
        engine.sync_runtime_mutes(saved_mutes)
    sentinel_svc: ArbSentinelService | None = getattr(request.app.state, "arb_sentinel_service", None)
    if sentinel_svc is not None:
        sentinel_svc.sync_runtime_mutes(saved_mutes)
    risk_with_saved_mutes = current_risk.model_copy(update={"big_spread_alert_mutes": saved_mutes})
    dismissed = 0
    if repo is not None:
        dismissed = await repo.mark_dismiss_matching_symbol(
            new_mute.symbol,
            buy_exchange=new_mute.buy_exchange,
            sell_exchange=new_mute.sell_exchange,
            both_directions=new_mute.both_directions,
            reason=dismiss_label,
            now_ms=now_ms,
            risk_settings=risk_with_saved_mutes,
            now=now,
        )
    pruned_watch = 0
    if engine is not None:
        pruned_watch = engine.prune_watch_matching(
            new_mute.symbol,
            buy_exchange=new_mute.buy_exchange,
            sell_exchange=new_mute.sell_exchange,
            both_directions=new_mute.both_directions,
            risk_settings=risk_with_saved_mutes,
            now=now,
        )
        # 仅当静音规则覆盖该币当前主推路线（或整币屏蔽）时才收口在途统一波次，防单向次路线静音误杀整币主波次
        sym_u = new_mute.symbol.strip().upper()
        active_w = engine.thesis_fsm.get_active(sym_u)
        if active_w is not None:
            mute_hits_primary = (new_mute.buy_exchange == "*" and new_mute.sell_exchange == "*")
            if not mute_hits_primary and repo is not None:
                try:
                    w_sig = await repo.get(active_w.signal_id)
                    w_route = (w_sig.get("route") if isinstance(w_sig, dict) else None) or {}
                    wb = str(w_route.get("buy_exchange") or "").lower()
                    ws = str(w_route.get("sell_exchange") or "").lower()
                    wb_dex = effective_leg_hl_dex(wb, w_route.get("buy_hl_dex"), w_route.get("buy_raw_symbol"))
                    ws_dex = effective_leg_hl_dex(ws, w_route.get("sell_hl_dex"), w_route.get("sell_raw_symbol"))
                    b_pat = new_mute.buy_exchange
                    s_pat = new_mute.sell_exchange
                    direct = exchange_rule_matches(b_pat, wb, wb_dex) and exchange_rule_matches(s_pat, ws, ws_dex)
                    reverse = (
                        new_mute.both_directions
                        and exchange_rule_matches(b_pat, ws, ws_dex)
                        and exchange_rule_matches(s_pat, wb, wb_dex)
                    )
                    mute_hits_primary = bool(wb and ws and (direct or reverse))
                except Exception:  # noqa: BLE001
                    mute_hits_primary = False
            if mute_hits_primary and repo is not None:
                try:
                    w_sig_check = await repo.get(active_w.signal_id)
                except Exception:  # noqa: BLE001
                    w_sig_check = None
                if isinstance(w_sig_check, dict) and _sig_has_surviving_alt_route(
                    w_sig_check,
                    buy_pat=new_mute.buy_exchange,
                    sell_pat=new_mute.sell_exchange,
                    both_directions=new_mute.both_directions,
                    risk_settings=risk_with_saved_mutes,
                    now=now,
                ):
                    mute_hits_primary = False
            if mute_hits_primary:
                engine.thesis_fsm._close_wave(active_w, now_ms=now_ms, reason=dismiss_label)
                if repo is not None:
                    await repo.close_unified_wave_signal(
                        active_w.group_key,
                        status="DISMISSED",
                        reason=dismiss_label,
                        push_action="SILENT_DISMISS",
                        now_ms=now_ms,
                    )
                fb_ref = getattr(request.app.state, "semi_feedback_store", None)
                if fb_ref is not None:
                    try:
                        await fb_ref.write_snapshot_sync(
                            event="CLOSE",
                            group_key=active_w.group_key,
                            wave_id=active_w.wave_id,
                            signal_id=active_w.signal_id,
                            symbol=sym_u,
                            tier="DROPPED",
                            family=active_w.family,
                            h_star=active_w.h_star,
                            v_star=active_w.v_star,
                            score=0.0,
                            primary_route_key=active_w.primary_route_key,
                            features={"close_reason": dismiss_label},
                            ts_ms=now_ms,
                        )
                    except Exception:  # noqa: BLE001
                        pass
    # 自动馈入反馈闭环弱负样本（0.6 权重，异常降级绝不阻断静音）
    fb_store = getattr(request.app.state, "semi_feedback_store", None)
    if fb_store is not None:
        try:
            await fb_store.record_user_label_atomic(
                group_key=f"{new_mute.symbol}:mute",
                wave_id="mute",
                signal_id=None,
                symbol=new_mute.symbol,
                tier="J",
                family="PULSE",
                h_star="1h",
                v_star=0.0,
                score=0.0,
                primary_route_key=f"MUTE:{new_mute.symbol}:{new_mute.buy_exchange}->{new_mute.sell_exchange}",
                features={
                    "mute_scope": _resolve_triage_mute_scope(new_mute),
                    "permanent": is_permanent,
                    "reason": reason_text,
                    "buy_exchange": new_mute.buy_exchange,
                    "sell_exchange": new_mute.sell_exchange,
                },
                source="mute",
                label="MUTE_WEAK_NEG",
                weight=0.6,
                reason="",
                ts_ms=now_ms,
            )
        except Exception:  # noqa: BLE001
            _logger.warning("mute weak-neg feedback write skipped symbol=%s", new_mute.symbol, exc_info=True)
    latest_risk = await settings_repo.get_risk_settings()
    items = _serialize_active_triage_mutes(
        saved_mutes,
        now,
        muted_exchanges=latest_risk.triage_muted_exchanges,
    )
    return {
        "ok": True,
        "symbol": new_mute.symbol,
        "exchange": None,
        "buy_exchange": new_mute.buy_exchange,
        "sell_exchange": new_mute.sell_exchange,
        "both_directions": new_mute.both_directions,
        "permanent": is_permanent,
        "scope": _resolve_triage_mute_scope(new_mute),
        "expires_at": expires_at.isoformat() if expires_at is not None else None,
        "dismissed_signals": dismissed,
        "pruned_watch": pruned_watch,
        "muted_exchanges": list(latest_risk.triage_muted_exchanges),
        "default_excluded_exchanges": _default_excluded_exchanges(request),
        "items": items,
    }


@router.post("/mutes/remove")
async def remove_triage_mute(payload: TriageUnmuteRequest, request: Request) -> dict:
    """从交易所黑名单、永久整币/路线黑名单或临时静音列表中移除指定条目。"""
    with triage_signals_write_guard():
        _invalidate_triage_signals_cache(request)
        res = await _remove_triage_mute_inner(payload, request)
        _invalidate_triage_signals_cache(request)
        return res


async def _remove_triage_mute_inner(payload: TriageUnmuteRequest, request: Request) -> dict:
    settings_repo = getattr(request.app.state, "settings_repo", None)
    if settings_repo is None:
        raise HTTPException(status_code=503, detail="Settings repository is not ready")

    now = datetime.now(UTC)
    engine: SemiSignalEngine | None = getattr(request.app.state, "semi_signal_engine", None)

    raw_symbol = payload.symbol.strip()
    raw_exchange = payload.exchange.strip() if payload.exchange is not None else ""
    if raw_symbol in {"", "*"} and (raw_exchange or payload.buy_exchange.strip() not in {"", "*"}):
        ex = _normalize_valid_exchange(raw_exchange or payload.buy_exchange)
        saved_risk, existed = await settings_repo.mutate_triage_muted_exchanges_atomic(ex, add=False)
        if engine is not None:
            engine.sync_runtime_muted_exchanges(saved_risk.triage_muted_exchanges)
        sentinel_svc: ArbSentinelService | None = getattr(request.app.state, "arb_sentinel_service", None)
        if sentinel_svc is not None:
            sentinel_svc.sync_runtime_mutes(
                saved_risk.big_spread_alert_mutes,
                muted_exchanges=saved_risk.triage_muted_exchanges,
            )
        items = _serialize_active_triage_mutes(
            saved_risk.big_spread_alert_mutes,
            now,
            muted_exchanges=saved_risk.triage_muted_exchanges,
        )
        return {
            "ok": True,
            "removed": existed,
            "symbol": "*",
            "exchange": ex,
            "buy_exchange": ex,
            "sell_exchange": "*",
            "muted_exchanges": list(saved_risk.triage_muted_exchanges),
            "default_excluded_exchanges": _default_excluded_exchanges(request),
            "items": items,
        }

    raw_norm_sym = normalize_mute_symbol(raw_symbol)
    if raw_exchange:
        buy_ex = _normalize_valid_exchange(raw_exchange)
        sell_ex = "*"
        venue_hint = buy_ex
    else:
        buy_ex = payload.buy_exchange.strip().lower() or "*"
        sell_ex = payload.sell_exchange.strip().lower() or "*"
        if buy_ex != "*":
            buy_ex = _normalize_valid_exchange(buy_ex)
        if sell_ex != "*":
            sell_ex = _normalize_valid_exchange(sell_ex)
        venue_hint = buy_ex if (buy_ex != "*" and sell_ex == "*") else (sell_ex if (sell_ex != "*" and buy_ex == "*") else None)
    current_risk = await settings_repo.get_risk_settings()
    sym = canonicalize_triage_mute_symbol(
        raw_symbol,
        list(current_risk.symbol_aliases),
        venue_key=venue_hint,
    )
    try:
        route = BigSpreadMuteRoute(symbol=sym, buy_exchange=buy_ex, sell_exchange=sell_ex)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="移除黑名单参数格式无效") from exc

    saved_mutes, existed = await settings_repo.mutate_big_spread_mutes_atomic(
        route,
        mute=None,
        dedupe_reverse_bidirectional=True,
        dedupe_reverse_unidirectional=bool(raw_exchange),
    )
    # 兼容移除 #T048 上线前已落盘的未规范化原始别名记录
    if not existed and raw_norm_sym and raw_norm_sym != sym:
        try:
            fallback_route = BigSpreadMuteRoute(symbol=raw_norm_sym, buy_exchange=buy_ex, sell_exchange=sell_ex)
            saved_mutes, existed = await settings_repo.mutate_big_spread_mutes_atomic(
                fallback_route,
                mute=None,
                dedupe_reverse_bidirectional=True,
                dedupe_reverse_unidirectional=bool(raw_exchange),
            )
            if existed:
                route = fallback_route
        except ValidationError:
            pass
    if engine is not None:
        engine.sync_runtime_mutes(saved_mutes)
    sentinel_svc: ArbSentinelService | None = getattr(request.app.state, "arb_sentinel_service", None)
    if sentinel_svc is not None:
        sentinel_svc.sync_runtime_mutes(saved_mutes)
    latest_risk = await settings_repo.get_risk_settings()
    items = _serialize_active_triage_mutes(
        saved_mutes,
        now,
        muted_exchanges=latest_risk.triage_muted_exchanges,
    )
    return {
        "ok": True,
        "removed": existed,
        "symbol": route.symbol,
        "exchange": None,
        "buy_exchange": route.buy_exchange,
        "sell_exchange": route.sell_exchange,
        "muted_exchanges": list(latest_risk.triage_muted_exchanges),
        "default_excluded_exchanges": _default_excluded_exchanges(request),
        "items": items,
    }


@router.post("/feedback/label")
async def submit_triage_feedback_label(
    payload: TriageFeedbackLabelRequest,
    request: Request,
) -> dict:
    """P0-b 用户显式打标（✅ 会做 / ❌ 不做 + 5 选 1 拒因 / ⭐ 选这条）：单语句原子写入 USER_ACTION 快照 + semi_labels。"""
    with triage_signals_write_guard():
        _invalidate_triage_signals_cache(request)
        res = await _submit_triage_feedback_label_inner(payload, request)
        _invalidate_triage_signals_cache(request)
        return res


async def _submit_triage_feedback_label_inner(
    payload: TriageFeedbackLabelRequest,
    request: Request,
) -> dict:
    fb_store = getattr(request.app.state, "semi_feedback_store", None)
    if fb_store is None:
        raise HTTPException(status_code=503, detail="Semi feedback store is not ready")

    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    sym_u = payload.symbol.strip().upper()
    repo: SemiSignalRepository | None = getattr(request.app.state, "semi_signal_repo", None)
    engine: SemiSignalEngine | None = getattr(request.app.state, "semi_signal_engine", None)

    sig: dict | None = None
    if payload.signal_id:
        def _accept_feedback_sig(candidate: dict | None) -> bool:
            return _feedback_signal_matches(
                candidate,
                sym_u=sym_u,
                req_tier=payload.tier,
                req_primary_route_key=payload.primary_route_key,
            )

        is_synthetic_id = payload.signal_id.startswith(("promoted:", "v23:", "pin:"))
        if payload.tier in {"S", "J"}:
            # S/J 活跃态反馈优先查 SQLite 真身，避免被过期 O 层内存缓存误归因到旧路线（合成 ID 跳过无效查库）
            if repo is not None and not is_synthetic_id:
                try:
                    db_sig = await asyncio.wait_for(repo.get(payload.signal_id), timeout=1.5)
                except TimeoutError:
                    db_sig = None
                if _accept_feedback_sig(db_sig):
                    sig = db_sig
            if sig is None and engine is not None:
                mem_sig = engine.get_watch_signal(payload.signal_id)
                if _accept_feedback_sig(mem_sig):
                    sig = mem_sig
        else:
            if engine is not None:
                mem_sig = engine.get_watch_signal(payload.signal_id)
                if _accept_feedback_sig(mem_sig):
                    sig = mem_sig
            if sig is None and repo is not None and not is_synthetic_id:
                try:
                    db_sig = await asyncio.wait_for(repo.get(payload.signal_id), timeout=1.5)
                except TimeoutError:
                    db_sig = None
                if _accept_feedback_sig(db_sig):
                    sig = db_sig

    sig_metrics = (sig.get("metrics") if isinstance(sig, dict) and isinstance(sig.get("metrics"), dict) else {})
    sig_route = (sig.get("route") if isinstance(sig, dict) and isinstance(sig.get("route"), dict) else {})

    tier = (
        payload.tier
        or (str(sig.get("queue_tier") or sig_metrics.get("queue_tier") or "").upper() if sig else "")
        or "J"
    )
    if tier not in {"S", "J", "O", "DROPPED"}:
        tier = "J"
    family = (
        (payload.family or "").strip().upper()
        or (str(sig.get("family") or sig_metrics.get("family") or "").upper() if sig else "")
        or "PULSE"
    )
    h_star = (
        (payload.h_star or "").strip()
        or (str(sig.get("h_star") or sig_metrics.get("h_star") or "") if sig else "")
        or "1h"
    )
    v_star = (
        float(payload.v_star)
        if payload.v_star is not None and isfinite(payload.v_star)
        else float(
            (sig.get("v_star") if sig and sig.get("v_star") is not None else sig_metrics.get("v_star"))
            or sig_metrics.get("conservative_net_edge_pct")
            or 0.0
        )
    )
    score = (
        float(payload.score)
        if payload.score is not None and isfinite(payload.score)
        else float((sig.get("score") if sig else 0.0) or 0.0)
    )
    wave_id = (
        (payload.wave_id or "").strip()
        or (str(sig.get("wave_id") or sig_metrics.get("wave_id") or "") if sig else "")
        or "manual"
    )
    group_key = (
        (payload.group_key or "").strip()
        or (str(sig.get("group_key") or sig_metrics.get("group_key") or "") if sig else "")
        or f"{sym_u}:{wave_id}"
    )
    primary_route_key = (
        (payload.primary_route_key or "").strip()
        or (str(sig.get("signal_key") or "") if sig else "")
        or f"MANUAL:{sym_u}"
    )
    preferred_over = payload.preferred_over
    if payload.label == "PREFER" and not preferred_over and isinstance(sig, dict):
        # 自动把同币前沿其余路线写入 preferred_over 构成 pairwise 偏好数据
        frontier = sig.get("frontier") if isinstance(sig.get("frontier"), list) else []
        pref_rk = (payload.preferred_route_key or primary_route_key).strip()
        others = [
            str(item.get("route_key") or "")
            for item in frontier
            if isinstance(item, dict) and item.get("route_key") and str(item.get("route_key")) != pref_rk
        ]
        if not others and sig.get("signal_key") and str(sig["signal_key"]) != pref_rk:
            others = [str(sig["signal_key"])]
        preferred_over = others or None

    label_lag_s: float | None = None
    if isinstance(sig, dict) and sig.get("created_at_ms"):
        try:
            label_lag_s = max(0.0, (now_ms - int(sig["created_at_ms"])) / 1000.0)
        except (TypeError, ValueError):
            label_lag_s = None

    features: dict[str, Any] = {
        "route": sig_route,
        "open_exec_pct": sig_metrics.get("executable_open_pct") or sig_metrics.get("open_spread_pct") or 0.0,
        "cost_pct": sig_metrics.get("cost_pct") or 0.15,
        "defects": sig.get("defects") if isinstance(sig, dict) and isinstance(sig.get("defects"), list) else sig_metrics.get("defects", []),
        "frontier": sig.get("frontier") if isinstance(sig, dict) and isinstance(sig.get("frontier"), list) else [],
        "alt_routes": sig_metrics.get("alt_routes", []),
    }
    try:
        snap_id, label_id = await fb_store.record_user_label_atomic(
            group_key=group_key,
            wave_id=wave_id,
            signal_id=payload.signal_id,
            symbol=sym_u,
            tier=tier,
            family=family,
            h_star=h_star,
            v_star=v_star,
            score=score,
            primary_route_key=primary_route_key,
            features=features,
            source=payload.source,
            label=payload.label,
            weight=1.0,
            reason=payload.reason,
            preferred_route_key=payload.preferred_route_key,
            preferred_over=preferred_over,
            label_lag_s=label_lag_s,
            client_event_id=payload.client_event_id,
            ts_ms=now_ms,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return {
        "ok": True,
        "snapshot_id": snap_id,
        "label_id": label_id,
        "symbol": sym_u,
        "label": payload.label,
        "reason": payload.reason,
        "preferred_route_key": payload.preferred_route_key,
    }


@router.post("/pinned-routes")
async def toggle_triage_pinned_route(
    payload: TriagePinnedRouteRequest,
    request: Request,
) -> dict:
    """一键固定 / 取消固定机会队列交易对（纯 UI 云端自选，零 DB 迁移，幂等去重上限 50 条）。"""
    with triage_signals_write_guard():
        _invalidate_triage_signals_cache(request)
        res = await _toggle_triage_pinned_route_inner(payload, request)
        _invalidate_triage_signals_cache(request)
        return res


async def _toggle_triage_pinned_route_inner(
    payload: TriagePinnedRouteRequest,
    request: Request,
) -> dict:
    settings_repo = getattr(request.app.state, "settings_repo", None)
    if settings_repo is None:
        raise HTTPException(status_code=503, detail="Settings repository is not ready")

    raw_route = payload.route
    is_pin = bool(payload.pinned)
    now_ms = int(datetime.now(UTC).timestamp() * 1000)

    normalized_route: TriagePinnedRoute | None = None
    target_key: str | None = None
    if is_pin or (raw_route.symbol.strip() and raw_route.buy_exchange.strip() and raw_route.sell_exchange.strip()):
        try:
            normalized_route = TriagePinnedRoute(
                symbol=raw_route.symbol,
                pair_type=raw_route.pair_type,
                buy_exchange=raw_route.buy_exchange,
                buy_market_type=raw_route.buy_market_type,
                buy_raw_symbol=raw_route.buy_raw_symbol,
                buy_hl_dex=raw_route.buy_hl_dex,
                sell_exchange=raw_route.sell_exchange,
                sell_market_type=raw_route.sell_market_type,
                sell_raw_symbol=raw_route.sell_raw_symbol,
                sell_hl_dex=raw_route.sell_hl_dex,
                pinned_at_ms=now_ms,
            )
            target_key = normalized_route.route_key
        except ValidationError as exc:
            detail = "固定路线参数无效"
            errors = exc.errors()
            if errors:
                raw_msg = str(errors[0].get("msg") or "").strip()
                if raw_msg.startswith("Value error, "):
                    raw_msg = raw_msg[len("Value error, ") :].strip()
                if raw_msg:
                    detail = raw_msg
            raise HTTPException(status_code=422, detail=detail) from exc
    else:
        target_key = (raw_route.route_key or "").strip()
        if not target_key:
            raise HTTPException(status_code=422, detail="取消固定必须提供 route_key 或完整路线参数")

    try:
        saved_routes, changed = await settings_repo.mutate_triage_pinned_routes_atomic(
            route=normalized_route,
            route_key=target_key,
            pinned=is_pin,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"固定交易对参数校验失败（最多 {MAX_TRIAGE_PINNED_ROUTES} 条）",
        ) from exc

    if changed:
        _sync_hl_bbo_pins_from_routes(request.app.state, saved_routes)

    return {
        "ok": True,
        "route_key": target_key,
        "pinned": is_pin,
        "changed": changed,
        "pinned_routes": [item.model_dump() for item in saved_routes],
        "count": len(saved_routes),
        "max_count": MAX_TRIAGE_PINNED_ROUTES,
    }


@router.get("/index-components", response_model=MobileTriageIndexComponentsResponse)
async def get_triage_index_components(
    request: Request,
    symbol: str = Query(..., min_length=1, max_length=40),
    buy_exchange: str | None = Query(default=None),
    sell_exchange: str | None = Query(default=None),
    refresh: bool = Query(default=False),
    live_prices: bool = Query(default=True),
) -> MobileTriageIndexComponentsResponse:
    """Web 只读查询 5 所实时指数成分与单位影响拆解（与 /api/mobile/triage/index-components 同源缓存）。"""
    session_hash = getattr(request.state, "auth_session_hash", None) or f"ip:{client_ip(request)}"
    cache = mobile_index_components.get_mobile_index_component_cache(request.app.state)
    return await cache.get(
        request.app.state,
        session_hash=session_hash,
        symbol=symbol,
        buy_exchange=buy_exchange,
        sell_exchange=sell_exchange,
        refresh=refresh,
        live_prices=live_prices,
    )


@router.post("/watchlist")
async def toggle_triage_watchlist_symbol(
    payload: TriageWatchlistRequest,
    request: Request,
) -> dict:
    """切换单币 ⭐ 关注（被关注币进入 J 层时可破例推送，满足主动盯盘需求）。"""
    with triage_signals_write_guard():
        _invalidate_triage_signals_cache(request)
        res = await _toggle_triage_watchlist_symbol_inner(payload, request)
        _invalidate_triage_signals_cache(request)
        return res


async def _toggle_triage_watchlist_symbol_inner(
    payload: TriageWatchlistRequest,
    request: Request,
) -> dict:
    settings_repo = getattr(request.app.state, "settings_repo", None)
    if settings_repo is None:
        raise HTTPException(status_code=503, detail="Settings repository is not ready")
    sym = normalize_mute_symbol(payload.symbol)
    if not sym or sym == "*":
        raise HTTPException(status_code=422, detail="标的格式无效")
    try:
        saved_risk, _ = await settings_repo.mutate_triage_watched_symbols_atomic(sym, add=bool(payload.watched))
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="关注标的列表已达上限（最多 128 个）") from exc
    return {
        "ok": True,
        "symbol": sym,
        "watched": sym in saved_risk.triage_watched_symbols,
        "watched_symbols": list(saved_risk.triage_watched_symbols),
    }


@router.post("/disfavored-exchange")
async def toggle_triage_disfavored_exchange(
    payload: TriageDisfavoredExchangeRequest,
    request: Request,
) -> dict:
    """切换交易所二级软偏好 disfavored（扣 1 项重大瑕疵禁止进 S 层，但高肉仍可在 J 层可见）。"""
    with triage_signals_write_guard():
        _invalidate_triage_signals_cache(request)
        res = await _toggle_triage_disfavored_exchange_inner(payload, request)
        _invalidate_triage_signals_cache(request)
        return res


async def _toggle_triage_disfavored_exchange_inner(
    payload: TriageDisfavoredExchangeRequest,
    request: Request,
) -> dict:
    settings_repo = getattr(request.app.state, "settings_repo", None)
    if settings_repo is None:
        raise HTTPException(status_code=503, detail="Settings repository is not ready")
    ex = _normalize_valid_exchange(payload.exchange)
    try:
        saved_risk, _ = await settings_repo.mutate_triage_disfavored_exchanges_atomic(
            ex, add=bool(payload.disfavored)
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="不常用交易所数量已达上限（最多 64 个）") from exc
    return {
        "ok": True,
        "exchange": ex,
        "disfavored": ex in saved_risk.triage_disfavored_exchanges,
        "disfavored_exchanges": list(saved_risk.triage_disfavored_exchanges),
    }


def _sentinel_service_or_503(request: Request) -> ArbSentinelService:
    svc: ArbSentinelService | None = getattr(request.app.state, "arb_sentinel_service", None)
    if svc is not None:
        return svc
    settings_repo = getattr(request.app.state, "settings_repo", None)
    store = getattr(request.app.state, "snapshot_store", None)
    if settings_repo is None or store is None:
        raise HTTPException(status_code=503, detail="Arb sentinel service is not ready")
    svc = ArbSentinelService(
        store=store,
        settings_repo=settings_repo,
        index_component_provider=getattr(request.app.state, "index_component_provider", None),
        trade_availability_service=getattr(request.app.state, "trade_availability_service", None),
        feishu_notifier=getattr(request.app.state, "feishu_notifier", None),
    )
    request.app.state.arb_sentinel_service = svc
    return svc


@router.get("/sentinels")
async def list_triage_sentinels(request: Request) -> dict:
    """查询全部跨所变盘哨兵配置与实时只读运行态（自动继承鉴权与手机只读会话 403）。"""
    svc = _sentinel_service_or_503(request)
    return await svc.list_serialized()


@router.post("/sentinels")
async def upsert_triage_sentinel(payload: ArbSentinelUpsertRequest, request: Request) -> dict:
    """新增/更新/重置基线跨所变盘哨兵（<50ms 原子锁内合并落库并唤醒首拍，零同步外网调用）。"""
    svc = _sentinel_service_or_503(request)
    try:
        normalize_sentinel_symbol(payload.symbol)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        _, saved_item, prev_item = await svc.settings_repo.upsert_arb_sentinel_watch(
            payload,
            reset_baseline=bool(payload.reset_baseline),
        )
    except ValidationError as exc:
        detail = "变盘哨兵参数无效"
        errors = exc.errors()
        if errors:
            raw_msg = str(errors[0].get("msg") or "").strip()
            if raw_msg.startswith("Value error, "):
                raw_msg = raw_msg[len("Value error, ") :].strip()
            if raw_msg:
                detail = raw_msg
        raise HTTPException(status_code=422, detail=detail) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    svc.on_watch_upserted(
        saved_item,
        prev_item=prev_item,
        reset_baseline=bool(payload.reset_baseline),
    )
    listing = await svc.list_serialized()
    return {
        "ok": True,
        "item": svc.serialize_item(saved_item),
        "max_symbols": MAX_ARB_SENTINEL_SYMBOLS,
        "active_count": listing["active_count"],
        "notifier_ready": listing["notifier_ready"],
        "items": listing["items"],
        "radar": listing["radar"],
    }


@router.delete("/sentinels/{symbol}")
async def delete_triage_sentinel(symbol: str, request: Request) -> dict:
    """删除并停止指定标的的跨所变盘哨兵。"""
    svc = _sentinel_service_or_503(request)
    try:
        sym = normalize_sentinel_symbol(symbol)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    _, removed = await svc.settings_repo.delete_arb_sentinel_watch(sym)
    svc.on_watch_deleted(sym)
    listing = await svc.list_serialized()
    return {
        "ok": True,
        "removed": removed,
        "symbol": sym,
        "max_symbols": MAX_ARB_SENTINEL_SYMBOLS,
        "active_count": listing["active_count"],
        "notifier_ready": listing["notifier_ready"],
        "items": listing["items"],
        "radar": listing["radar"],
    }


@router.post("/sentinels/radar/settings")
async def update_triage_sentinel_radar_settings(
    payload: ArbSentinelRadarSettingsRequest,
    request: Request,
) -> dict:
    """更新全市场指数改表雷达总开关与 P0 推送档位（原子落库并立即同步内存）。"""
    svc = _sentinel_service_or_503(request)
    await svc.settings_repo.set_arb_sentinel_radar_settings(
        enabled=payload.enabled,
        p0_mode=payload.p0_mode,
    )
    if not svc._cache_loaded:
        await svc.load_watch_cache()
    svc.on_radar_settings_changed(enabled=payload.enabled, p0_mode=payload.p0_mode)
    listing = await svc.list_serialized()
    return {
        "ok": True,
        "radar": listing["radar"],
        "max_symbols": listing["max_symbols"],
        "active_count": listing["active_count"],
        "notifier_ready": listing["notifier_ready"],
        "items": listing["items"],
    }
