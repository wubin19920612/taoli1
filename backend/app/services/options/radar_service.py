"""期权雷达二期服务装配层：共享链单飞缓存、聚合基准与永续参考并分发各策略纯函数引擎。"""

import asyncio
import logging
import time
from collections.abc import Callable, Iterable
from decimal import ROUND_DOWN, Decimal, localcontext
from typing import Literal

from app.models.options_arb import (
    CalendarArbParams,
    CalendarArbResponse,
    CrossArbParams,
    CrossArbResponse,
    ParityArbParams,
    ParityArbResponse,
    PerpLegSummary,
)
from app.models.options_put import Basis, ChainSnapshot, D, PutContract, Quote, ScanParams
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
from app.services.options.analytics import build_scan
from app.services.options.arb_calendar import build_calendar_arb
from app.services.options.arb_cross import build_cross_exchange_arb
from app.services.options.arb_parity import build_parity_perp_arb
from app.services.options.buy_analytics import build_buy_scan
from app.services.options.cache import OptionsPutService
from app.services.options.common import calc_open_fee, resolve_fee_schedule, round_to_tick
from app.services.options.compare import build_exchange_compare
from app.services.options.providers.base import OptionsUpstreamError, UnsupportedMarket
from app.services.options.providers.perp import PerpReferenceProvider
from app.services.options.providers.volatility import (
    VolatilityBenchmarkProvider,
    VolatilityBenchmarkSnapshot,
)
from app.services.options.regime import build_market_regime, extract_deribit_term_ivs
from app.services.options.sell_call import build_sell_call_scan

SUPPORTED_UNDERLYINGS = frozenset({"BTC", "ETH"})

OKX_SELL_PUT_SETTLEMENT_NOTICE = (
    "OKX 币本位反向结算：币本位卖 Put 不构成足额 0 杠杆 USDT 担保，"
    "大跌时币本位赔付非线性扩大；USD 金额按当前指数近似 1:1 折算（仅计开仓费）。"
)
BINANCE_SELL_PUT_SETTLEMENT_NOTICE = (
    "Binance USDT 正向现金结算：按 K×unit 100% 现金担保、0 杠杆估算"
    "（仅计开仓费，到期 16:00 现金交割）。"
)
_MIN_PREMIUM_QUANT = D("0.000000000001")
logger = logging.getLogger(__name__)


def _positive(value: Decimal | None) -> Decimal | None:
    return value if value is not None and value.is_finite() and value > 0 else None


def _upstream_warning(label: str, exc: Exception) -> str:
    """将上游异常收敛为固定脱敏中文告警，服务端日志仅记录受控异常类型。"""
    logger.warning("期权雷达上游降级：%s (%s)", label, type(exc).__name__)
    return f"{label}暂不可用"


def _sanitize_perp_warnings(warnings: Iterable[str]) -> list[str]:
    """脱敏并按首次出现顺序去重永续提供器告警，防止异常 URL 或堆栈透出。"""
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in warnings:
        text = raw.strip() if isinstance(raw, str) else ""
        if not text:
            continue
        lower = text.lower()
        if (
            "://" in lower
            or "\n" in text
            or "\r" in text
            or "traceback" in lower
            or len(text) > 120
        ):
            text = "永续参考行情部分字段降级"
        if text not in seen:
            seen.add(text)
            cleaned.append(text)
    return cleaned


def _rethrow_base_exceptions(results: Iterable[object]) -> None:
    """并发 gather 后优先透传 CancelledError 等非 Exception 基类异常，绝不吞掉取消信号。"""
    for item in results:
        if isinstance(item, asyncio.CancelledError):
            raise item
        if isinstance(item, BaseException) and not isinstance(item, Exception):
            raise item


def _empty_benchmark(underlying: str, now_ms: int) -> VolatilityBenchmarkSnapshot:
    return VolatilityBenchmarkSnapshot(
        underlying=underlying,
        as_of_ms=now_ms,
        spot_candles=(),
        dvol_daily=(),
        dvol_latest=None,
        dvol_latest_ms=None,
        deribit_hv_15d=None,
        deribit_summaries=(),
        partial_warnings=(),
    )


def _benchmark_has_data(snapshot: VolatilityBenchmarkSnapshot) -> bool:
    return bool(
        snapshot.spot_candles
        or snapshot.dvol_daily
        or snapshot.dvol_latest is not None
        or snapshot.deribit_hv_15d is not None
        or snapshot.deribit_summaries
    )


def _scale_min_premium_for_chain(
    min_premium_usdt: Decimal,
    active_puts: list[Quote],
) -> Decimal:
    """当活跃 PUT 合约面值单一且小于 1 币（如 OKX 0.01/0.1）时折算为单张门槛，实现跨所同量纲筛选。"""
    if not active_puts or min_premium_usdt <= 0:
        return min_premium_usdt
    units = {q.instrument.unit for q in active_puts}
    if len(units) > 1:
        raise OptionsUpstreamError("期权链包含混合合约乘数，无法应用统一单币权利金门槛")
    single_unit = next(iter(units))
    if not (D(0) < single_unit < D(1)):
        return min_premium_usdt
    with localcontext(prec=128):
        scaled = (min_premium_usdt * single_unit).normalize()
        exponent = scaled.as_tuple().exponent
        if isinstance(exponent, int) and exponent < -12:
            scaled = scaled.quantize(_MIN_PREMIUM_QUANT, rounding=ROUND_DOWN)
        return scaled


def _calc_inverse_put_meta(
    quote: Quote,
    row: PutContract,
    *,
    spot: Decimal,
    price_basis: Basis,
    fee_rate: Decimal,
    fee_cap: Decimal,
) -> tuple[Decimal | None, dict[str, float | None]]:
    """为币本位反向 PUT 合约按原生 tick 重算建议限价并导出原生报价字段。"""
    inst = quote.instrument
    nbid = _positive(quote.native_bid)
    nask = _positive(quote.native_ask)
    nmark = _positive(quote.native_mark)
    nmid = (nbid + nask) / 2 if nbid is not None and nask is not None and nask >= nbid else None

    native_refs = [n for n in (nmid, nmark) if n is not None and n > 0]
    raw_native = max(nbid or D(0), min(native_refs)) if native_refs else nbid
    if raw_native is not None and raw_native <= 0:
        raw_native = None

    ntick = _positive(inst.native_tick_size)
    missing_tick = ntick is None
    suggested_native = round_to_tick(raw_native, ntick, direction="down") if ntick else None
    suggested_usd = (
        suggested_native * spot if suggested_native is not None and spot > 0 else None
    )

    native_price = {"bid": nbid, "mid": nmid, "mark": nmark}[price_basis]
    native_fee: Decimal | None = None
    if row.premium is not None and row.premium > 0 and spot > 0:
        _, native_fee, _, _ = calc_open_fee(
            spot=spot,
            unit=inst.unit,
            price_usd=row.premium,
            fee_rate=fee_rate,
            fee_cap_ratio=fee_cap,
            settlement_type="inverse",
            native_price=native_price,
        )

    meta: dict[str, float | None] = {
        "native_bid": float(nbid) if nbid is not None else None,
        "native_ask": float(nask) if nask is not None else None,
        "native_mark": float(nmark) if nmark is not None else None,
        "native_fee": float(native_fee) if native_fee is not None else None,
        "suggested_limit_native": (
            float(suggested_native) if suggested_native is not None else None
        ),
    }
    return suggested_usd, meta, missing_tick


def _build_radar_sell_put(
    snapshot: ChainSnapshot,
    params: RadarSellPutScanParams,
    *,
    fee_rate: Decimal,
    fee_cap: Decimal,
    now_ms: int,
    stale: bool,
) -> RadarSellPutScanResponse:
    """在后台线程内完成卖 Put 计算、OKX 同量纲过滤与原生 tick 建议限价覆写。"""
    active_puts = [
        q
        for q in snapshot.quotes
        if q.instrument.side == "PUT" and q.instrument.expiry_ms > now_ms
    ]
    put_settlements = {q.instrument.settlement_type for q in active_puts}
    if len(put_settlements) > 1:
        raise OptionsUpstreamError("期权链包含混合结算类型，暂不支持扫描")
    if put_settlements:
        is_inverse = next(iter(put_settlements)) == "inverse"
    else:
        is_inverse = snapshot.exchange.lower() == "okx"
    effective_min_premium = _scale_min_premium_for_chain(params.min_premium_usdt, active_puts)
    scan_params = ScanParams.model_validate(
        params.model_dump(exclude={"fee_rate", "fee_cap_ratio", "min_premium_usdt"})
        | {
            "fee_rate": fee_rate,
            "fee_cap_ratio": fee_cap,
            "min_premium_usdt": effective_min_premium,
        }
    )
    base_scan = build_scan(snapshot, scan_params, now_ms=now_ms, stale=stale)

    native_quotes: dict[str, dict[str, float | None]] = {}
    partial_warnings = list(base_scan.partial_warnings)
    if is_inverse:
        quote_by_symbol = {q.instrument.symbol: q for q in active_puts}
        suggested_usd_by_symbol: dict[str, Decimal | None] = {}
        missing_native_tick = False
        with localcontext(prec=128):
            for contract in base_scan.contracts:
                quote = quote_by_symbol.get(contract.symbol)
                if quote is None:
                    suggested_usd_by_symbol[contract.symbol] = None
                    contract.suggested_limit_price = None
                    continue
                suggested_usd, meta, miss_tick = _calc_inverse_put_meta(
                    quote,
                    contract,
                    spot=snapshot.index_price,
                    price_basis=params.price_basis,
                    fee_rate=fee_rate,
                    fee_cap=fee_cap,
                )
                missing_native_tick = missing_native_tick or miss_tick
                suggested_usd_by_symbol[contract.symbol] = suggested_usd
                contract.suggested_limit_price = suggested_usd
                native_quotes[contract.symbol] = meta
        if missing_native_tick:
            partial_warnings.append("部分币本位合约缺少原生价格步长，已省略对应建议限价")

        # recommendations 内持有的合约是 model_copy 副本，必须同步覆写建议限价。
        for rec in base_scan.recommendations.values():
            if rec.contract is not None:
                rec.contract.suggested_limit_price = suggested_usd_by_symbol.get(
                    rec.contract.symbol
                )
            if rec.fallback_contract is not None:
                rec.fallback_contract.suggested_limit_price = suggested_usd_by_symbol.get(
                    rec.fallback_contract.symbol
                )

        underlying = snapshot.underlying.upper()
        settlement_type: Literal["linear", "inverse"] = "inverse"
        settle_currency = underlying
        quote_currency = underlying
        collateral_guarantee_mode: Literal[
            "full_usdt_zero_leverage", "inverse_coin_margined_warning"
        ] = "inverse_coin_margined_warning"
        settlement_notice = OKX_SELL_PUT_SETTLEMENT_NOTICE
    else:
        settlement_type = "linear"
        settle_currency = "USDT"
        quote_currency = "USDT"
        collateral_guarantee_mode = "full_usdt_zero_leverage"
        settlement_notice = BINANCE_SELL_PUT_SETTLEMENT_NOTICE

    return RadarSellPutScanResponse(
        exchange=base_scan.exchange,
        underlying=base_scan.underlying,
        as_of_ms=base_scan.as_of_ms,
        index_time_ms=base_scan.index_time_ms,
        index_price=base_scan.index_price,
        price_basis=base_scan.price_basis,
        stale=base_scan.stale,
        partial_warnings=partial_warnings,
        anchor_30d_atm_iv=base_scan.anchor_30d_atm_iv,
        term_structure=base_scan.term_structure,
        contracts=base_scan.contracts,
        recommendations=base_scan.recommendations,
        matrix=base_scan.matrix,
        pyramid=base_scan.pyramid,
        settlement_type=settlement_type,
        settle_currency=settle_currency,
        quote_currency=quote_currency,
        settlement_notice=settlement_notice,
        fee_rate_used=fee_rate,
        fee_cap_ratio_used=fee_cap,
        collateral_guarantee_mode=collateral_guarantee_mode,
        native_quotes=native_quotes,
    )


class OptionsRadarService:
    """期权雷达二期统一服务：复用 OptionsPutService 单飞链缓存并组合波动率基准与永续参考提供器。"""

    SUPPORTED_UNDERLYINGS = SUPPORTED_UNDERLYINGS

    def __init__(
        self,
        put_service: OptionsPutService,
        benchmark_provider: VolatilityBenchmarkProvider | None = None,
        perp_provider: PerpReferenceProvider | None = None,
        *,
        wall: Callable[[], float] = time.time,
        close_injected_providers: bool = True,
    ) -> None:
        self.put_service = put_service
        self._owns_benchmark_provider = benchmark_provider is None
        self._owns_perp_provider = perp_provider is None
        self._close_injected_providers = close_injected_providers
        self.benchmark_provider = (
            VolatilityBenchmarkProvider(wall=wall)
            if benchmark_provider is None
            else benchmark_provider
        )
        self.perp_provider = (
            PerpReferenceProvider(wall=wall) if perp_provider is None else perp_provider
        )
        self.wall = wall
        self._close_task: asyncio.Task[None] | None = None

    @classmethod
    def _validate_underlying(cls, underlying: str) -> str:
        symbol = underlying.strip().upper()
        if symbol not in cls.SUPPORTED_UNDERLYINGS:
            raise UnsupportedMarket("不支持该期权标的")
        return symbol

    def _resolve_market(self, exchange: str, underlying: str) -> tuple[str, str]:
        """规范化并在任何网络外呼前校验交易所与支持的期权标的。"""
        ex = exchange.strip().lower()
        sym = self._validate_underlying(underlying)
        provider = self.put_service.registry.resolve(ex, sym)
        return provider.exchange, sym

    async def get_regime(
        self, underlying: str, *, force: bool = False
    ) -> MarketRegimeResponse:
        symbol = self._validate_underlying(underlying)
        results = await asyncio.gather(
            self.benchmark_provider.fetch_benchmark(symbol, force=force),
            self.put_service.get_chain("binance", symbol, force=force),
            self.put_service.get_chain("okx", symbol, force=force),
            return_exceptions=True,
        )
        for item in results:
            if isinstance(item, asyncio.CancelledError):
                raise item
            if isinstance(item, BaseException) and not isinstance(item, Exception):
                raise item

        bench_res, bn_res, okx_res = results
        now_ms = int(self.wall() * 1000)
        extra_warnings: list[str] = []

        bench_failed = False
        if isinstance(bench_res, Exception):
            bench_failed = True
            benchmark = _empty_benchmark(symbol, now_ms)
            bench_stale = False
            extra_warnings.append(_upstream_warning("波动率基准数据", bench_res))
        else:
            benchmark, bench_stale = bench_res

        bn_failed = False
        if isinstance(bn_res, Exception):
            bn_failed = True
            binance_chain: ChainSnapshot | None = None
            bn_stale = False
            extra_warnings.append(_upstream_warning("Binance 期权链", bn_res))
        else:
            binance_chain, bn_stale = bn_res

        okx_failed = False
        if isinstance(okx_res, Exception):
            okx_failed = True
            okx_chain: ChainSnapshot | None = None
            okx_stale = False
            extra_warnings.append(_upstream_warning("OKX 期权链", okx_res))
        else:
            okx_chain, okx_stale = okx_res

        bench_has_data = not bench_failed and _benchmark_has_data(benchmark)
        if bn_failed and okx_failed and not bench_has_data:
            raise OptionsUpstreamError("波动率基准与双所期权链均不可用")

        stale = any((bench_stale if bench_has_data else False, bn_stale, okx_stale))
        return await asyncio.to_thread(
            build_market_regime,
            underlying=symbol,
            now_ms=now_ms,
            benchmark=benchmark,
            binance_chain=binance_chain,
            okx_chain=okx_chain,
            stale=stale,
            extra_warnings=extra_warnings,
        )

    async def scan_sell_put(
        self, params: RadarSellPutScanParams
    ) -> RadarSellPutScanResponse:
        snapshot, stale = await self.put_service.get_chain(
            params.exchange, params.underlying, force=params.force
        )
        fee_rate, fee_cap = resolve_fee_schedule(
            snapshot.exchange, params.fee_rate, params.fee_cap_ratio
        )
        now_ms = int(self.wall() * 1000)
        return await asyncio.to_thread(
            _build_radar_sell_put,
            snapshot,
            params,
            fee_rate=fee_rate,
            fee_cap=fee_cap,
            now_ms=now_ms,
            stale=stale,
        )

    async def scan_sell_call(self, params: SellCallScanParams) -> SellCallScanResponse:
        snapshot, stale = await self.put_service.get_chain(
            params.exchange, params.underlying, force=params.force
        )
        now_ms = int(self.wall() * 1000)
        return await asyncio.to_thread(
            build_sell_call_scan, snapshot, params, now_ms=now_ms, stale=stale
        )

    async def scan_buy(self, params: BuyScanParams) -> BuyScanResponse:
        snapshot, stale = await self.put_service.get_chain(
            params.exchange, params.underlying, force=params.force
        )
        now_ms = int(self.wall() * 1000)
        return await asyncio.to_thread(
            build_buy_scan, snapshot, params, now_ms=now_ms, stale=stale
        )

    async def scan_compare(self, params: CompareScanParams) -> CompareScanResponse:
        symbol = self._validate_underlying(params.underlying)
        results = await asyncio.gather(
            self.put_service.get_chain("binance", symbol, force=params.force),
            self.put_service.get_chain("okx", symbol, force=params.force),
            self.benchmark_provider.fetch_benchmark(symbol, force=params.force),
            return_exceptions=True,
        )
        for item in results:
            if isinstance(item, asyncio.CancelledError):
                raise item
            if isinstance(item, BaseException) and not isinstance(item, Exception):
                raise item

        bn_res, okx_res, bench_res = results
        extra_warnings: list[str] = []

        if isinstance(bn_res, Exception):
            binance_chain: ChainSnapshot | None = None
            bn_stale = False
            extra_warnings.append(_upstream_warning("Binance 期权链", bn_res))
        else:
            binance_chain, bn_stale = bn_res

        if isinstance(okx_res, Exception):
            okx_chain: ChainSnapshot | None = None
            okx_stale = False
            extra_warnings.append(_upstream_warning("OKX 期权链", okx_res))
        else:
            okx_chain, okx_stale = okx_res

        if binance_chain is None and okx_chain is None:
            raise OptionsUpstreamError("Binance 与 OKX 期权链均暂不可用")

        deribit_summaries = None
        if isinstance(bench_res, Exception):
            extra_warnings.append(_upstream_warning("Deribit 期限基准", bench_res))
        else:
            bench_snap, _bench_stale = bench_res
            deribit_summaries = bench_snap.deribit_summaries or None
            if deribit_summaries is None:
                for warning in bench_snap.partial_warnings:
                    if "全链汇总" in warning:
                        extra_warnings.append(warning)

        # 比价 stale 严格仅由 Binance/OKX 链决定，不传导 Deribit 基准的 stale。
        compare_stale = bn_stale or okx_stale
        now_ms = int(self.wall() * 1000)

        def _compute_compare() -> CompareScanResponse:
            compare_warnings = list(extra_warnings)
            deribit_term_ivs: dict[int, float | None] | None = None
            if deribit_summaries:
                try:
                    deribit_term_ivs = extract_deribit_term_ivs(
                        deribit_summaries, now_ms=now_ms
                    )
                except (ValueError, TypeError, KeyError, AttributeError) as exc:
                    logger.warning("Deribit 期限基准解析失败：%s", exc)
                    compare_warnings.append("Deribit 期限基准暂不可用")
            return build_exchange_compare(
                underlying=symbol,
                params=params,
                binance_chain=binance_chain,
                okx_chain=okx_chain,
                deribit_term_ivs=deribit_term_ivs,
                now_ms=now_ms,
                stale=compare_stale,
                extra_warnings=compare_warnings,
            )

        return await asyncio.to_thread(_compute_compare)

    async def scan_arb_cross_exchange(
        self, params: CrossArbParams
    ) -> CrossArbResponse:
        """跨所同合约套利扫描：并发复用双所期权链缓存，零永续外呼。"""
        bn_ex, symbol = self._resolve_market("binance", params.underlying)
        okx_ex, _ = self._resolve_market("okx", symbol)
        results = await asyncio.gather(
            self.put_service.get_chain(bn_ex, symbol, force=params.force),
            self.put_service.get_chain(okx_ex, symbol, force=params.force),
            return_exceptions=True,
        )
        _rethrow_base_exceptions(results)
        bn_res, okx_res = results
        if isinstance(bn_res, UnsupportedMarket):
            raise bn_res
        if isinstance(okx_res, UnsupportedMarket):
            raise okx_res
        extra_warnings: list[str] = []

        if isinstance(bn_res, Exception):
            binance_chain: ChainSnapshot | None = None
            bn_stale = False
            extra_warnings.append(_upstream_warning("Binance 期权链", bn_res))
        else:
            binance_chain, bn_stale = bn_res

        if isinstance(okx_res, Exception):
            okx_chain: ChainSnapshot | None = None
            okx_stale = False
            extra_warnings.append(_upstream_warning("OKX 期权链", okx_res))
        else:
            okx_chain, okx_stale = okx_res

        if binance_chain is None and okx_chain is None:
            raise OptionsUpstreamError("Binance 与 OKX 期权链均暂不可用")

        now_ms = int(self.wall() * 1000)
        return await asyncio.to_thread(
            build_cross_exchange_arb,
            underlying=symbol,
            params=params,
            binance_chain=binance_chain,
            okx_chain=okx_chain,
            now_ms=now_ms,
            stale=bn_stale or okx_stale,
            extra_warnings=extra_warnings,
        )

    async def scan_arb_parity_perp(
        self, params: ParityArbParams
    ) -> ParityArbResponse:
        """平价合成永续扫描：并发拉取所选交易所期权链与对应永续行情，永续失败局部降级。"""
        exchange, symbol = self._resolve_market(params.exchange, params.underlying)
        results = await asyncio.gather(
            self.put_service.get_chain(exchange, symbol, force=params.force),
            self.perp_provider.fetch_perp(exchange, symbol, force=params.force),
            return_exceptions=True,
        )
        _rethrow_base_exceptions(results)
        chain_res, perp_res = results

        if isinstance(chain_res, UnsupportedMarket):
            raise chain_res
        if isinstance(chain_res, OptionsUpstreamError):
            raise chain_res
        if isinstance(chain_res, Exception):
            logger.warning("平价套利拉取期权链异常：%s", type(chain_res).__name__)
            raise OptionsUpstreamError("期权链暂不可用") from chain_res
        snapshot, chain_stale = chain_res

        extra_warnings: list[str] = []
        if isinstance(perp_res, Exception):
            perp_summary: PerpLegSummary | None = None
            perp_stale = False
            extra_warnings.append(_upstream_warning("永续参考行情", perp_res))
        else:
            perp_summary, perp_stale, perp_warnings = perp_res
            extra_warnings.extend(_sanitize_perp_warnings(perp_warnings))

        now_ms = int(self.wall() * 1000)
        return await asyncio.to_thread(
            build_parity_perp_arb,
            snapshot=snapshot,
            perp=perp_summary,
            params=params,
            now_ms=now_ms,
            stale=chain_stale,
            perp_stale=perp_stale,
            extra_warnings=extra_warnings,
        )

    async def scan_arb_calendar(
        self, params: CalendarArbParams
    ) -> CalendarArbResponse:
        """日历倒挂扫描：仅复用所选单所期权链缓存，绝不触发永续或他所外呼。"""
        exchange, symbol = self._resolve_market(params.exchange, params.underlying)
        try:
            snapshot, stale = await self.put_service.get_chain(
                exchange, symbol, force=params.force
            )
        except (UnsupportedMarket, OptionsUpstreamError):
            raise
        except Exception as exc:
            logger.warning("日历套利拉取期权链异常：%s", type(exc).__name__)
            raise OptionsUpstreamError("期权链暂不可用") from exc
        now_ms = int(self.wall() * 1000)
        return await asyncio.to_thread(
            build_calendar_arb,
            snapshot=snapshot,
            params=params,
            now_ms=now_ms,
            stale=stale,
        )

    async def depth(
        self,
        exchange: str,
        underlying: str,
        symbol: str,
        limit: int,
        *,
        order_side: Literal["sell", "buy"] = "sell",
        order_qty: Decimal | None = None,
    ) -> RadarDepthResponse:
        # 显式先校验市场注册表，确保无效输入在任何盘口调用前即被拒绝。
        self.put_service.registry.resolve(exchange, underlying)
        return await self.put_service.radar_depth(
            exchange,
            underlying,
            symbol,
            limit,
            order_side=order_side,
            order_qty=order_qty,
        )

    async def _do_close(self) -> None:
        targets: list[tuple[str, object]] = []
        if self._close_injected_providers or self._owns_benchmark_provider:
            targets.append(("波动率基准提供器", self.benchmark_provider))
        if self._close_injected_providers or self._owns_perp_provider:
            targets.append(("永续参考提供器", self.perp_provider))
        for label, provider in targets:
            try:
                await provider.aclose()  # type: ignore[attr-defined]
            except Exception as exc:  # noqa: BLE001
                logger.warning("关闭%s失败：%s", label, type(exc).__name__)

    async def aclose(self) -> None:
        """单飞受取消保护关闭自身持有（或托管）的提供器，顺序/并发调用均严格幂等。"""
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._do_close())
        await asyncio.shield(self._close_task)
