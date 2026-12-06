"""只读期权扫描与盘口核验接口。"""

from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request

from app.models.options_put import OptionsOrderBookResponse, OptionsPutScanResponse, ScanParams
from app.services.options.providers.base import (
    OptionsUpstreamError,
    UnknownContract,
    UnsupportedMarket,
)

router = APIRouter(prefix="/options/put")


@router.get("/scan", response_model=OptionsPutScanResponse)
async def scan(request: Request, params: Annotated[ScanParams, Query()]):
    try:
        return await request.app.state.options_put_service.scan(params)
    except UnsupportedMarket as exc:
        raise HTTPException(400, str(exc)) from exc
    except OptionsUpstreamError as exc:
        raise HTTPException(502, str(exc)) from exc


@router.get("/depth", response_model=OptionsOrderBookResponse)
async def depth(
    request: Request,
    symbol: Annotated[str, Query(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9.-]+$")],
    exchange: str = "binance",
    underlying: str = "BTC",
    limit: int = 10,
    sell_qty: Annotated[Decimal | None, Query(gt=0, max_digits=24, decimal_places=12)] = None,
):
    if limit not in (10, 20, 50, 100):
        raise HTTPException(400, "盘口档数支持 10、20、50、100")
    try:
        return await request.app.state.options_put_service.depth(
            exchange,
            underlying,
            symbol,
            limit,
            sell_qty,
        )
    except UnsupportedMarket as exc:
        raise HTTPException(400, str(exc)) from exc
    except UnknownContract as exc:
        raise HTTPException(404, str(exc)) from exc
    except OptionsUpstreamError as exc:
        raise HTTPException(502, str(exc)) from exc
