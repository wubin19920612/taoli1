"""期权雷达二期只读路由：市场状态、卖 Put、卖 Call、买方优选、双所比价、套利扫描与盘口核验。"""

import logging
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request

from app.models.options_arb import (
    CalendarArbParams,
    CalendarArbResponse,
    CrossArbParams,
    CrossArbResponse,
    ParityArbParams,
    ParityArbResponse,
)
from app.models.options_radar import (
    BuyScanParams,
    BuyScanResponse,
    CompareScanParams,
    CompareScanResponse,
    MarketRegimeResponse,
    RadarDepthResponse,
    RadarSellPutScanParams,
    RadarSellPutScanResponse,
    SellCallScanParams,
    SellCallScanResponse,
)
from app.services.options.providers.base import (
    OptionsUpstreamError,
    UnknownContract,
    UnsupportedMarket,
)

router = APIRouter(prefix="/options/radar")
logger = logging.getLogger(__name__)


def _raise_upstream(label: str, exc: OptionsUpstreamError) -> None:
    logger.warning("期权雷达 %s 上游失败：%s", label, type(exc).__name__)
    raise HTTPException(502, f"{label}暂不可用，请稍后重试") from exc


@router.get("/regime", response_model=MarketRegimeResponse)
async def regime(
    request: Request,
    underlying: str = "BTC",
    force: bool = False,
):
    try:
        return await request.app.state.options_radar_service.get_regime(
            underlying, force=force
        )
    except UnsupportedMarket as exc:
        raise HTTPException(400, "不支持该交易所或期权标的") from exc
    except OptionsUpstreamError as exc:
        _raise_upstream("市场波动率行情", exc)


@router.get("/sell-put", response_model=RadarSellPutScanResponse)
async def sell_put(
    request: Request,
    params: Annotated[RadarSellPutScanParams, Query()],
):
    try:
        return await request.app.state.options_radar_service.scan_sell_put(params)
    except UnsupportedMarket as exc:
        raise HTTPException(400, "不支持该交易所或期权标的") from exc
    except OptionsUpstreamError as exc:
        _raise_upstream("卖 Put 期权行情", exc)


@router.get("/sell-call", response_model=SellCallScanResponse)
async def sell_call(
    request: Request,
    params: Annotated[SellCallScanParams, Query()],
):
    try:
        return await request.app.state.options_radar_service.scan_sell_call(params)
    except UnsupportedMarket as exc:
        raise HTTPException(400, "不支持该交易所或期权标的") from exc
    except OptionsUpstreamError as exc:
        _raise_upstream("卖 Call 期权行情", exc)


@router.get("/buy", response_model=BuyScanResponse)
async def buy(
    request: Request,
    params: Annotated[BuyScanParams, Query()],
):
    try:
        return await request.app.state.options_radar_service.scan_buy(params)
    except UnsupportedMarket as exc:
        raise HTTPException(400, "不支持该交易所或期权标的") from exc
    except OptionsUpstreamError as exc:
        _raise_upstream("买方期权行情", exc)


@router.get("/compare", response_model=CompareScanResponse)
async def compare(
    request: Request,
    params: Annotated[CompareScanParams, Query()],
):
    try:
        return await request.app.state.options_radar_service.scan_compare(params)
    except UnsupportedMarket as exc:
        raise HTTPException(400, "不支持该交易所或期权标的") from exc
    except OptionsUpstreamError as exc:
        _raise_upstream("跨所比价行情", exc)


@router.get("/arb/cross-exchange", response_model=CrossArbResponse)
async def arb_cross_exchange(
    request: Request,
    params: Annotated[CrossArbParams, Query()],
):
    try:
        return await request.app.state.options_radar_service.scan_arb_cross_exchange(params)
    except UnsupportedMarket as exc:
        raise HTTPException(400, "不支持该交易所或期权标的") from exc
    except OptionsUpstreamError as exc:
        _raise_upstream("跨所套利期权行情", exc)


@router.get("/arb/parity-perp", response_model=ParityArbResponse)
async def arb_parity_perp(
    request: Request,
    params: Annotated[ParityArbParams, Query()],
):
    try:
        return await request.app.state.options_radar_service.scan_arb_parity_perp(params)
    except UnsupportedMarket as exc:
        raise HTTPException(400, "不支持该交易所或期权标的") from exc
    except OptionsUpstreamError as exc:
        _raise_upstream("平价套利行情", exc)


@router.get("/arb/calendar", response_model=CalendarArbResponse)
async def arb_calendar(
    request: Request,
    params: Annotated[CalendarArbParams, Query()],
):
    try:
        return await request.app.state.options_radar_service.scan_arb_calendar(params)
    except UnsupportedMarket as exc:
        raise HTTPException(400, "不支持该交易所或期权标的") from exc
    except OptionsUpstreamError as exc:
        _raise_upstream("日历套利期权行情", exc)


@router.get("/depth", response_model=RadarDepthResponse)
async def depth(
    request: Request,
    symbol: Annotated[str, Query(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9._-]+$")],
    exchange: str = "binance",
    underlying: str = "BTC",
    limit: int = 10,
    order_side: Literal["sell", "buy"] = "sell",
    order_qty: Annotated[Decimal | None, Query(gt=0, max_digits=24, decimal_places=12)] = None,
):
    if limit not in (10, 20, 50, 100):
        raise HTTPException(400, "盘口档数支持 10、20、50、100")
    try:
        return await request.app.state.options_radar_service.depth(
            exchange,
            underlying,
            symbol,
            limit,
            order_side=order_side,
            order_qty=order_qty,
        )
    except UnsupportedMarket as exc:
        raise HTTPException(400, "不支持该交易所或期权标的") from exc
    except UnknownContract as exc:
        raise HTTPException(404, "合约不在当前标的活跃链中") from exc
    except OptionsUpstreamError as exc:
        _raise_upstream("期权盘口深度", exc)
