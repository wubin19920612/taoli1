"""半自动一屏研判工作台 API（队列、6 区块研判单与一键 2h/24h 静音）。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import time
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.models.market import MarketType
from app.models.settings import BigSpreadMute, normalize_mute_symbol
from app.services.event_intel_context import EventIntelContextReader
from app.services.semi_signal_engine import RollingSpreadBaseline, SemiSignalEngine, SemiSignalRepository
from app.services.triage_dossier import DossierRouteSpec, TriageDossierService

router = APIRouter(prefix="/triage")


def _triage_service(request: Request) -> TriageDossierService:
    svc = getattr(request.app.state, "triage_dossier_service", None)
    if svc is None:
        baseline = getattr(request.app.state, "semi_spread_baseline", None) or RollingSpreadBaseline()
        intel = getattr(request.app.state, "event_intel_context", None) or EventIntelContextReader()
        svc = TriageDossierService(baseline=baseline, event_intel=intel)
        request.app.state.triage_dossier_service = svc
    return svc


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
) -> DossierRouteSpec:
    if signal_id:
        repo: SemiSignalRepository | None = getattr(request.app.state, "semi_signal_repo", None)
        sig = await repo.get(signal_id) if repo is not None else None
        if sig is None:
            engine: SemiSignalEngine | None = getattr(request.app.state, "semi_signal_engine", None)
            if engine is not None:
                sig = next((item for item in engine.watch_queue if item["signal_id"] == signal_id), None)
        if sig is None:
            raise HTTPException(status_code=404, detail="未找到对应的半自动信号")
        route = sig["route"]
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
        )

    if draft_id:
        store = getattr(request.app.state, "astro_draft_store", None)
        rec = await store.get_async(draft_id) if store is not None else None
        if rec is None:
            raise HTTPException(status_code=404, detail="未找到对应的 Astro 草案")
        plan = rec.plan
        pair = rec.authoritative_pair
        ptype = str(pair.get("type") or plan.get("pair_type") or "FR").upper()
        buy_mkt = MarketType.SPOT if ptype == "SF" else MarketType.FUTURE
        raw_buy_ex = str(plan.get("buy_exchange") or pair.get("buyEx") or "").removeprefix("gc-")
        raw_sell_ex = str(plan.get("sell_exchange") or pair.get("sellEx") or "").removeprefix("gc-")
        raw_buy_ex = "hyperliquid" if raw_buy_ex == "hl" else raw_buy_ex
        raw_sell_ex = "hyperliquid" if raw_sell_ex == "hl" else raw_sell_ex
        sym = str(plan.get("symbol") or str(pair.get("name", "")).split("-", 1)[0])
        if sym and not sym.upper().endswith(("USDT", "USDC", "USD")):
            sym = f"{sym.upper()}USDT"
        return DossierRouteSpec(
            symbol=sym,
            pair_type=ptype,
            buy_exchange=raw_buy_ex,
            buy_market_type=buy_mkt,
            sell_exchange=raw_sell_ex,
            sell_market_type=MarketType.FUTURE,
            buy_raw_symbol=plan.get("buy_raw_symbol"),
            sell_raw_symbol=plan.get("sell_raw_symbol"),
            buy_hl_dex=plan.get("buy_hl_dex") or pair.get("aHlDex"),
            sell_hl_dex=plan.get("sell_hl_dex") or pair.get("bHlDex"),
            strategy_type="EVENT_DRIVEN" if rec.source == "event_intel_hmac" else strategy_type,
            draft_id=draft_id,
        )

    if not (symbol and buy_exchange and sell_exchange):
        raise HTTPException(status_code=422, detail="必须提供 signal_id、draft_id 或完整路线参数 (symbol, buy_exchange, sell_exchange)")
    try:
        b_mt = MarketType(buy_market_type.lower())
        s_mt = MarketType(sell_market_type.lower())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="market_type 仅支持 spot 或 future") from exc
    return DossierRouteSpec(
        symbol=symbol.strip().upper(),
        pair_type=pair_type.strip().upper(),
        buy_exchange=buy_exchange.strip().lower(),
        buy_market_type=b_mt,
        sell_exchange=sell_exchange.strip().lower(),
        sell_market_type=s_mt,
        buy_raw_symbol=buy_raw_symbol,
        sell_raw_symbol=sell_raw_symbol,
        buy_hl_dex=buy_hl_dex,
        sell_hl_dex=sell_hl_dex,
        strategy_type=strategy_type,
    )


class TriageMuteRequest(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=40)
    buy_exchange: str = Field(default="*", max_length=32)
    sell_exchange: str = Field(default="*", max_length=32)
    duration_hours: Literal[2, 24] = 2
    both_directions: bool = True
    reason: str = Field(default="研判台一键静音", max_length=120)


@router.get("/signals")
async def list_triage_signals(
    request: Request,
    active_only: bool = Query(default=True),
    include_watch: bool = Query(default=True),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict:
    now_ms = int(time.time() * 1000)
    repo: SemiSignalRepository | None = getattr(request.app.state, "semi_signal_repo", None)
    engine: SemiSignalEngine | None = getattr(request.app.state, "semi_signal_engine", None)
    intel: EventIntelContextReader | None = getattr(request.app.state, "event_intel_context", None)

    actionable = await repo.list_recent(active_only=active_only, limit=limit, now_ms=now_ms) if repo is not None else []
    watch = engine.watch_queue[:limit] if (include_watch and engine is not None) else []
    return {
        "generated_at_ms": now_ms,
        "event_intel_health": intel.health(now_ms=now_ms) if intel is not None else {"configured": False, "stale": False},
        "actionable": actionable,
        "watch": watch,
    }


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
    hours: int = Query(default=24, ge=6, le=72),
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
    )
    return await _triage_service(request).build_dossier(
        request.app.state, spec, hours=hours, force_refresh=force_refresh
    )


@router.post("/mute")
async def mute_triage_route(payload: TriageMuteRequest, request: Request) -> dict:
    """复用既有 RiskSettings.big_spread_alert_mutes 执行一键 2h/24h 静音，并同步撤旧匹配活跃信号。"""
    settings_repo = getattr(request.app.state, "settings_repo", None)
    if settings_repo is None:
        raise HTTPException(status_code=503, detail="Settings repository is not ready")

    now = datetime.now(UTC)
    now_ms = int(now.timestamp() * 1000)
    expires_at = now + timedelta(hours=int(payload.duration_hours))
    sym = normalize_mute_symbol(payload.symbol)
    buy_ex = payload.buy_exchange.strip().lower() or "*"
    sell_ex = payload.sell_exchange.strip().lower() or "*"

    risk = await settings_repo.get_risk_settings()
    active_mutes = [m for m in risk.big_spread_alert_mutes if m.is_active(now)]
    active_mutes = [
        m
        for m in active_mutes
        if not (m.symbol == sym and m.buy_exchange == buy_ex and m.sell_exchange == sell_ex)
    ]
    new_mute = BigSpreadMute(
        symbol=sym,
        buy_exchange=buy_ex,
        sell_exchange=sell_ex,
        both_directions=payload.both_directions,
        until=expires_at,
        note=payload.reason,
        created_at=now,
    )
    updated_risk = risk.model_copy(update={"big_spread_alert_mutes": [*active_mutes, new_mute]})
    await settings_repo.set_risk_settings(updated_risk)

    dismissed = 0
    repo: SemiSignalRepository | None = getattr(request.app.state, "semi_signal_repo", None)
    if repo is not None:
        dismissed = await repo.mark_dismiss_matching_symbol(
            sym,
            buy_exchange=buy_ex,
            sell_exchange=sell_ex,
            reason=f"{payload.reason}（{payload.duration_hours}h）",
            now_ms=now_ms,
        )
    return {
        "ok": True,
        "symbol": sym,
        "buy_exchange": buy_ex,
        "sell_exchange": sell_ex,
        "expires_at": expires_at.isoformat(),
        "dismissed_signals": dismissed,
    }
