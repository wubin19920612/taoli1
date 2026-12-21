from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request, Response

from app.core.security import require_authentication
from app.models.settings import RiskSettings
from app.services.data_filters import (
    excluded_symbol_set,
    filter_exchange_errors,
    ignored_exchange_set,
    normalize_exchange,
    normalize_symbol,
)
from app.services.market_sessions import is_opportunity_tradable
from app.services.pair_spread_query import realtime_cache_stats

router = APIRouter()


async def _risk_settings(request: Request) -> RiskSettings:
    repo = getattr(request.app.state, "settings_repo", None)
    if repo is None:
        return RiskSettings()
    return await repo.get_risk_settings()


def _exchange_states(
    request: Request,
    settings: RiskSettings,
    *,
    ignored_exchanges: set[str] | None = None,
) -> dict[str, dict[str, object]]:
    collector = getattr(request.app.state, "market_collector", None)
    if collector is None:
        return {}
    states = collector.exchange_states()
    ignored = ignored_exchanges if ignored_exchanges is not None else ignored_exchange_set(settings)
    return {
        exchange: state
        for exchange, state in states.items()
        if normalize_exchange(exchange) not in ignored
    }


@router.get("/health")
async def health(request: Request, response: Response) -> dict:
    # The same URL has public and authenticated representations; do not cache it.
    response.headers["Cache-Control"] = "no-store"
    try:
        await require_authentication(request, allow_development_bypass=False)
    except HTTPException:
        return {"status": "ok"}
    store = request.app.state.snapshot_store
    settings = await _risk_settings(request)
    excluded = excluded_symbol_set(settings)
    ignored = ignored_exchange_set(settings)
    if not excluded and not ignored and hasattr(store, "sizes"):
        markets_count = store.sizes()["markets"]
    else:
        markets_count = sum(
            1
            for market in store.get_markets()
            if (not excluded or normalize_symbol(market.symbol) not in excluded)
            and (not ignored or normalize_exchange(market.exchange) not in ignored)
        )
    current = datetime.now(UTC)
    opportunities_count = sum(
        1
        for item in store.get_opportunities()
        if (not excluded or normalize_symbol(item.symbol) not in excluded)
        and (
            not ignored
            or (
                normalize_exchange(item.buy_exchange) not in ignored
                and normalize_exchange(item.sell_exchange) not in ignored
            )
        )
        and is_opportunity_tradable(item, current)
    )
    result = {
        "status": "ok",
        "markets": markets_count,
        "opportunities": opportunities_count,
        "exchange_errors": filter_exchange_errors(store.get_exchange_errors(), settings),
        "exchange_states": _exchange_states(request, settings, ignored_exchanges=ignored),
    }
    runtime = getattr(request.app.state, "gate_bbo_runtime", None)
    if runtime is not None:
        result["gate_bbo"] = runtime.status()
    return result


@router.get("/health/live")
async def live() -> dict:
    return {"status": "ok"}


@router.get("/health/ready")
async def ready(request: Request, response: Response) -> dict:
    state = request.app.state
    reasons = []
    if state.start_collector:
        tasks = state.task_supervisor.snapshot()
        for name in ("market-collector", "alert-loop"):
            if tasks.get(name, {}).get("state") != "running":
                reasons.append(f"{name} is not running")
        published_at = state.snapshot_store.published_at
        max_age = 3 * state.settings.poll_interval_seconds + 30
        age = (datetime.now(UTC) - published_at).total_seconds() if published_at else None
        if age is None or not 0 <= age < max_age:
            reasons.append("snapshot is missing or stale")
    response.status_code = 503 if reasons else 200
    return {"status": "not_ready" if reasons else "ready"}


@router.get("/health/detail")
async def detail(
    request: Request,
) -> dict:
    state = request.app.state
    collector = state.market_collector
    now = datetime.now(UTC)
    exchanges = {}
    if collector is not None:
        states = collector.exchange_states()
        for name in dict.fromkeys([adapter.name for adapter in collector.adapters] + list(states)):
            poll_state = states.get(name, {})
            last_success = poll_state.get("last_success_at")
            exchanges[name] = {
                **poll_state,
                "last_success_at": last_success,
                "data_age_seconds": (
                    max(0.0, (now - last_success).total_seconds()) if last_success else None
                ),
            }
    result = {
        "tasks": state.task_supervisor.snapshot(),
        "snapshot": {
            "generation": state.snapshot_store.generation,
            "published_at": state.snapshot_store.published_at,
        },
        "collector_timings": collector.stage_timings.snapshot() if collector else None,
        "exchanges": exchanges,
        "event_loop_lag": state.task_supervisor.loop_lag.snapshot(),
        "realtime_caches": realtime_cache_stats(),
    }
    try:
        result["snapshot_consumers"] = {
            name: {**consumer.stats(), **consumer.slot.stats()}
            for name, consumer in getattr(state, "snapshot_consumers", {}).items()
        }
    except Exception:
        pass
    if collector is not None:
        try:
            result["collector_runtime"] = collector.runtime_stats()
        except Exception:
            pass
    live_bbo = getattr(state, "astro_card_live_bbo", None)
    if live_bbo is not None:
        try:
            result["astro_card_live_bbo"] = live_bbo.status()
        except Exception:
            pass
    return result
