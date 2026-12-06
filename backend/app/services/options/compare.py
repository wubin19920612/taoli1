"""无 I/O 的 Binance vs OKX 买卖双视角期权比价引擎。"""

from collections.abc import Iterable
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, Decimal, localcontext

from app.models.options_put import ChainSnapshot, Quote
from app.models.options_radar import (
    CompareContractRow,
    CompareScanParams,
    CompareScanResponse,
    CompareSummary,
    ExchangeLegSnapshot,
    Side,
)
from app.services.options.common import calc_open_fee, classify_expiry, resolve_fee_schedule

D = Decimal
DAY = 86_400_000
MAX_SNAPSHOT_GAP_MS = 30_000

OKX_INVERSE_NOTE = "按当前指数折 USD≈USDT 1:1 估算开仓净价；OKX 为币本位反向结算"
SNAPSHOT_GAP_NOTE = "双所快照时间差超过 30 秒，暂不判定最优"
STALE_NOTE = "行情陈旧，暂不判定最优"


def _positive(value: Decimal | None) -> Decimal | None:
    return value if value is not None and value > 0 else None


def _abs_delta(delta: float | None, side: Side) -> float | None:
    if delta is None:
        return None
    if side == "PUT":
        return abs(delta) if -1 <= delta <= 0 else None
    return delta if 0 <= delta <= 1 else None


def _spread_ok(leg: ExchangeLegSnapshot, max_spread_pct: Decimal) -> bool:
    return leg.spread_pct is not None and D(0) <= leg.spread_pct <= max_spread_pct


def _leg_in_filter(
    leg: ExchangeLegSnapshot | None, side: Side, params: CompareScanParams
) -> bool:
    if leg is None:
        return False
    abs_delta = _abs_delta(leg.delta, side)
    if abs_delta is None or not params.min_abs_delta <= abs_delta <= params.max_abs_delta:
        return False
    return _spread_ok(leg, params.max_spread_pct)


def _dedup_notes(items: Iterable[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _validate_chain_identity(
    chain: ChainSnapshot | None,
    *,
    expected_exchange: str,
    expected_underlying: str,
    warnings: list[str],
) -> ChainSnapshot | None:
    """校验链快照的交易所与标的是否与请求一致，不匹配则忽略该侧行情。"""
    if chain is None:
        return None
    actual_exchange = chain.exchange.strip().lower()
    actual_underlying = chain.underlying.strip().upper()
    exp_exchange = expected_exchange.lower()
    exp_underlying = expected_underlying.upper()
    if actual_exchange != exp_exchange or actual_underlying != exp_underlying:
        label = "Binance" if exp_exchange == "binance" else "OKX"
        warnings.append(
            f"{label} 快照身份不匹配（收到 {chain.exchange}/{chain.underlying}，"
            f"期望 {exp_exchange}/{exp_underlying}），已忽略该侧行情"
        )
        return None
    return chain


def _build_leg(
    q: Quote,
    chain: ChainSnapshot,
    *,
    exchange_key: str,
    fee_rate: Decimal,
    fee_cap_ratio: Decimal,
    days: Decimal,
) -> ExchangeLegSnapshot:
    i = q.instrument
    spot = chain.index_price
    bid, ask, mark = _positive(q.bid), _positive(q.ask), _positive(q.mark)
    native_bid = _positive(q.native_bid)
    native_ask = _positive(q.native_ask)
    native_mark = _positive(q.native_mark)
    spread = (ask - bid) / ask * 100 if ask is not None and bid is not None else None

    sell_fee: Decimal | None = None
    net_sell: Decimal | None = None
    sell_net_apr: Decimal | None = None
    if bid is not None and spot > 0:
        sell_fee, _, _, _ = calc_open_fee(
            spot=spot,
            unit=D(1),
            price_usd=bid,
            fee_rate=fee_rate,
            fee_cap_ratio=fee_cap_ratio,
            settlement_type=i.settlement_type,
            native_price=native_bid,
        )
        net_sell = bid - sell_fee
        denom = i.strike if i.side == "PUT" else spot
        if net_sell > 0 and denom > 0 and days > 0:
            sell_net_apr = (net_sell / denom) * 100 * (D(365) / days)

    buy_fee: Decimal | None = None
    net_buy: Decimal | None = None
    if ask is not None and spot > 0:
        buy_fee, _, _, _ = calc_open_fee(
            spot=spot,
            unit=D(1),
            price_usd=ask,
            fee_rate=fee_rate,
            fee_cap_ratio=fee_cap_ratio,
            settlement_type=i.settlement_type,
            native_price=native_ask,
        )
        net_buy = ask + buy_fee

    settlement_notice = (
        "OKX 币本位反向结算"
        if i.settlement_type == "inverse"
        else "Binance USDT 正向现金结算"
    )
    return ExchangeLegSnapshot(
        exchange=exchange_key,
        symbol=i.symbol,
        as_of_ms=chain.as_of_ms,
        index_price=spot,
        unit=i.unit,
        settlement_type=i.settlement_type,
        settle_currency=i.settle_currency,
        quote_currency=i.quote_currency,
        settlement_notice=settlement_notice,
        bid=bid,
        ask=ask,
        mark=mark,
        native_bid=native_bid,
        native_ask=native_ask,
        native_mark=native_mark,
        spread_pct=spread,
        bid_iv=q.bid_iv,
        ask_iv=q.ask_iv,
        mark_iv=q.mark_iv,
        delta=q.delta,
        volume=q.volume,
        open_interest_usd=q.open_interest_usd,
        fee_rate=fee_rate,
        fee_cap_ratio=fee_cap_ratio,
        sell_fee_per_unit=sell_fee,
        buy_fee_per_unit=buy_fee,
        net_sell_price_usd=net_sell,
        net_buy_price_usd=net_buy,
        sell_net_apr_pct=sell_net_apr,
    )


def _index_chain(
    chain: ChainSnapshot | None,
    *,
    exchange_key: str,
    params: CompareScanParams,
    now_ms: int,
) -> dict[tuple[int, Decimal, Side], tuple[ExchangeLegSnapshot, Decimal]]:
    if chain is None:
        return {}
    fee_rate, fee_cap_ratio = resolve_fee_schedule(exchange_key)
    indexed: dict[tuple[int, Decimal, Side], tuple[ExchangeLegSnapshot, Decimal]] = {}
    for q in chain.quotes:
        i = q.instrument
        if i.expiry_ms <= now_ms:
            continue
        if params.side is not None and i.side != params.side:
            continue
        days = D(i.expiry_ms - now_ms) / DAY
        dte_days = float(days)
        if not params.min_dte_days <= dte_days <= params.max_dte_days:
            continue
        _, _, is_major_expiry = classify_expiry(i.expiry_ms)
        if params.only_major_expiries and not is_major_expiry:
            continue
        key = (i.expiry_ms, i.strike, i.side)
        leg = _build_leg(
            q,
            chain,
            exchange_key=exchange_key,
            fee_rate=fee_rate,
            fee_cap_ratio=fee_cap_ratio,
            days=days,
        )
        indexed[key] = (leg, i.strike)
    return indexed


def _row_sort_key(row: CompareContractRow, perspective: str):
    is_matched = row.binance is not None and row.okx is not None
    metric = row.sell_advantage_usdt if perspective == "sell" else row.buy_saving_usdt
    return (
        not is_matched,
        metric is None,
        -(metric if metric is not None else D(0)),
        row.expiry_ms,
        row.strike,
        row.side,
    )


def build_exchange_compare(
    *,
    underlying: str,
    params: CompareScanParams,
    binance_chain: ChainSnapshot | None,
    okx_chain: ChainSnapshot | None,
    deribit_term_ivs: dict[int, float | None] | None = None,
    now_ms: int,
    stale: bool = False,
    extra_warnings: Iterable[str] = (),
) -> CompareScanResponse:
    """按精确 (expiry_ms, strike, side) 对齐 Binance 与 OKX 并计算买卖双视角开仓净价对比。"""
    with localcontext() as ctx:
        ctx.prec = 128
        ctx.rounding = ROUND_DOWN

        warnings: list[str] = list(extra_warnings)
        target_underlying = underlying.strip().upper()
        binance_chain = _validate_chain_identity(
            binance_chain,
            expected_exchange="binance",
            expected_underlying=target_underlying,
            warnings=warnings,
        )
        okx_chain = _validate_chain_identity(
            okx_chain,
            expected_exchange="okx",
            expected_underlying=target_underlying,
            warnings=warnings,
        )

        if binance_chain is None and okx_chain is None:
            warnings.append("Binance 与 OKX 期权链均暂不可用")
        elif binance_chain is None:
            warnings.append("Binance 期权链暂不可用，当前仅展示 OKX 行情")
        elif okx_chain is None:
            warnings.append("OKX 期权链暂不可用，当前仅展示 Binance 行情")

        if binance_chain is not None:
            warnings.extend(binance_chain.partial_warnings)
        if okx_chain is not None:
            warnings.extend(okx_chain.partial_warnings)
        if stale and (binance_chain is not None or okx_chain is not None):
            warnings.append("行情陈旧，已暂停最优交易所判定")

        snapshot_gap_ms: int | None = None
        if binance_chain is not None and okx_chain is not None:
            snapshot_gap_ms = abs(binance_chain.as_of_ms - okx_chain.as_of_ms)
            as_of_ms = max(binance_chain.as_of_ms, okx_chain.as_of_ms)
            if snapshot_gap_ms > MAX_SNAPSHOT_GAP_MS:
                warnings.append("双所快照时间差超过 30 秒，已暂停最优交易所判定")
        elif binance_chain is not None:
            as_of_ms = binance_chain.as_of_ms
        elif okx_chain is not None:
            as_of_ms = okx_chain.as_of_ms
        else:
            as_of_ms = now_ms

        bn_map = _index_chain(binance_chain, exchange_key="binance", params=params, now_ms=now_ms)
        okx_map = _index_chain(okx_chain, exchange_key="okx", params=params, now_ms=now_ms)
        all_keys = sorted(set(bn_map) | set(okx_map))

        gap_ok = snapshot_gap_ms is not None and snapshot_gap_ms <= MAX_SNAPSHOT_GAP_MS
        deribit_map = deribit_term_ivs or {}
        rows: list[CompareContractRow] = []

        for key in all_keys:
            expiry_ms, strike, side = key
            bn_entry = bn_map.get(key)
            okx_entry = okx_map.get(key)
            bn = bn_entry[0] if bn_entry is not None else None
            okx = okx_entry[0] if okx_entry is not None else None

            if not (_leg_in_filter(bn, side, params) or _leg_in_filter(okx, side, params)):
                continue

            expiry_date, expiry_type, is_major_expiry = classify_expiry(expiry_ms)
            dte_days = (expiry_ms - now_ms) / DAY
            notes: list[str] = []

            # iv_diff_pts 与全站 skew_abs / term_spread_vs_30d / binance_vs_deribit_pts 保持一致，
            # 采用小数制（例如 60% - 50% = 0.10），展示层统一换算为波动率百分点。
            iv_diff_pts: float | None = None
            best_sell: str | None = None
            sell_adv_usdt: Decimal | None = None
            sell_adv_pct: Decimal | None = None
            best_buy: str | None = None
            buy_sav_usdt: Decimal | None = None
            buy_sav_pct: Decimal | None = None

            if bn is None or okx is None:
                notes.append(
                    "仅 Binance 有匹配合约，暂不判定最优"
                    if bn is not None
                    else "仅 OKX 有匹配合约，暂不判定最优"
                )
                if stale:
                    notes.append(STALE_NOTE)
            elif stale or not gap_ok:
                if stale:
                    notes.append(STALE_NOTE)
                if not gap_ok:
                    notes.append(SNAPSHOT_GAP_NOTE)
            else:
                if bn.mark_iv is not None and okx.mark_iv is not None:
                    # 保持小数制（0.60 - 0.50 = 0.10），与前端 formatOptionPoints 单位约定一致。
                    diff = (D(str(bn.mark_iv)) - D(str(okx.mark_iv))).quantize(
                        D("0.000000000001"), rounding=ROUND_HALF_EVEN
                    )
                    iv_diff_pts = float(diff)

                spreads_ok = _spread_ok(bn, params.max_spread_pct) and _spread_ok(
                    okx, params.max_spread_pct
                )
                has_both_sell = (
                    bn.net_sell_price_usd is not None
                    and bn.net_sell_price_usd > 0
                    and okx.net_sell_price_usd is not None
                    and okx.net_sell_price_usd > 0
                )
                has_both_buy = (
                    bn.net_buy_price_usd is not None
                    and bn.net_buy_price_usd > 0
                    and okx.net_buy_price_usd is not None
                    and okx.net_buy_price_usd > 0
                )

                if has_both_sell and spreads_ok:
                    bn_sell, okx_sell = bn.net_sell_price_usd, okx.net_sell_price_usd
                    sell_adv_usdt = abs(bn_sell - okx_sell)
                    sell_adv_pct = sell_adv_usdt / min(bn_sell, okx_sell) * 100
                    if bn_sell > okx_sell:
                        best_sell = "binance"
                    elif okx_sell > bn_sell:
                        best_sell = "okx"
                    else:
                        notes.append("双所卖方开仓净价持平")
                elif not has_both_sell:
                    notes.append("任一侧缺少有效买一报价，暂不判定卖方最优")
                else:
                    notes.append("任一侧点差超限或缺少有效双边盘口，暂不判定卖方最优")

                if has_both_buy and spreads_ok:
                    bn_buy, okx_buy = bn.net_buy_price_usd, okx.net_buy_price_usd
                    buy_sav_usdt = abs(bn_buy - okx_buy)
                    buy_sav_pct = buy_sav_usdt / max(bn_buy, okx_buy) * 100
                    if bn_buy < okx_buy:
                        best_buy = "binance"
                    elif okx_buy < bn_buy:
                        best_buy = "okx"
                    else:
                        notes.append("双所买方开仓净成本持平")
                elif not has_both_buy:
                    notes.append("任一侧缺少有效卖一报价，暂不判定买方最优")
                else:
                    notes.append("任一侧点差超限或缺少有效双边盘口，暂不判定买方最优")

            if okx is not None and okx.settlement_type == "inverse":
                notes.append(OKX_INVERSE_NOTE)

            rows.append(
                CompareContractRow(
                    expiry_ms=expiry_ms,
                    expiry_date=expiry_date,
                    expiry_type=expiry_type,
                    is_major_expiry=is_major_expiry,
                    dte_days=dte_days,
                    strike=strike,
                    side=side,
                    binance=bn,
                    okx=okx,
                    deribit_atm_iv=deribit_map.get(expiry_ms),
                    iv_diff_pts=iv_diff_pts,
                    best_sell_exchange=best_sell,
                    sell_advantage_usdt=sell_adv_usdt,
                    sell_advantage_pct=sell_adv_pct,
                    best_buy_exchange=best_buy,
                    buy_saving_usdt=buy_sav_usdt,
                    buy_saving_pct=buy_sav_pct,
                    comparison_notes=_dedup_notes(notes),
                )
            )

        rows.sort(key=lambda r: _row_sort_key(r, params.perspective))

        summary = CompareSummary(
            matched_count=sum(1 for r in rows if r.binance is not None and r.okx is not None),
            binance_only_count=sum(1 for r in rows if r.binance is not None and r.okx is None),
            okx_only_count=sum(1 for r in rows if r.binance is None and r.okx is not None),
            snapshot_gap_ms=snapshot_gap_ms,
            binance_better_sell_count=sum(
                1 for r in rows if r.best_sell_exchange == "binance"
            ),
            okx_better_sell_count=sum(1 for r in rows if r.best_sell_exchange == "okx"),
            max_sell_advantage_usdt=max(
                (r.sell_advantage_usdt for r in rows if r.sell_advantage_usdt is not None),
                default=None,
            ),
            binance_better_buy_count=sum(1 for r in rows if r.best_buy_exchange == "binance"),
            okx_better_buy_count=sum(1 for r in rows if r.best_buy_exchange == "okx"),
            max_buy_saving_usdt=max(
                (r.buy_saving_usdt for r in rows if r.buy_saving_usdt is not None),
                default=None,
            ),
        )

        return CompareScanResponse(
            underlying=target_underlying,
            as_of_ms=as_of_ms,
            stale=stale,
            partial_warnings=_dedup_notes(warnings),
            summary=summary,
            rows=rows,
        )
