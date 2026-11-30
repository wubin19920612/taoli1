import asyncio
import json

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.core.security import require_authentication

router = APIRouter()


async def _event_stream(request: Request):
    last_payload = ""
    last_version: tuple[int | None, int | None, int | None] | None = None
    last_errors: dict[str, str] | None = None
    while True:
        if await request.is_disconnected():
            break
        # Recheck even when the snapshot is unchanged. Never send an auth error
        # or credentials over an already established stream; just close it.
        try:
            await require_authentication(request)
        except HTTPException:
            break
        store = request.app.state.snapshot_store
        current_version = (
            getattr(store, "generation", None),
            getattr(store, "opportunities_version", None),
            getattr(store, "markets_version", None),
        )
        exchange_errors = store.get_exchange_errors()
        if (
            last_version is not None
            and current_version != (None, None, None)
            and current_version == last_version
            and exchange_errors == last_errors
        ):
            await asyncio.sleep(2)
            continue
        last_version = current_version
        last_errors = exchange_errors
        markets_count = (
            store.sizes()["markets"]
            if hasattr(store, "sizes")
            else len(store.get_markets())
        )
        payload = json.dumps(
            {
                "opportunities": [
                    item.model_dump(mode="json") for item in store.get_opportunities()[:200]
                ],
                "markets_count": markets_count,
                "exchange_errors": exchange_errors,
            },
            separators=(",", ":"),
        )
        if payload != last_payload:
            last_payload = payload
            yield f"event: snapshot\ndata: {payload}\n\n"
        await asyncio.sleep(2)


@router.get("/stream")
async def stream(request: Request) -> StreamingResponse:
    return StreamingResponse(_event_stream(request), media_type="text/event-stream")
