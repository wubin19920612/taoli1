"""无 I/O 的跨所同合约期权套利扫描引擎（Binance vs OKX，128 位 Decimal）。"""

import heapq
from collections.abc import Iterable
from decimal import Decimal, localcontext
from math import isfinite

from app.models.options_arb import (
    CrossArbCandidate,
    CrossArbParams,
    CrossArbResponse,
    CrossArbSummary,
    Side,
)
from app.models.options_put import ChainSnapshot, Quote
from app.services.options.common import calc_open_fee, classify_expiry, resolve_fee_schedule

D = Decimal
DAY_MS = 86_400_000
MAX_SNAPSHOT_GAP_MS = 30_000
MAX_SNAPSHOT_AGE_MS = 30_000
MIN_APR_DTE_DAYS = D("0.25")
TOP_LIMIT = 40
INVERSE_USD_MAX_DEVIATION = D("0.05")


class _CrossHeapItem:
    """最小堆包装器：弹出排序键最差的候选项以流式保留 Top N。"""

    __slots__ = ("candidate", "sort_key")

    def __init__(
        self,
        sort_key: tuple[bool, Decimal, int, Decimal, Side, str],
        candidate: CrossArbCandidate,
    ) -> None:
        self.sort_key = sort_key
        self.candidate = candidate

    def __lt__(self, other: "_CrossHeapItem") -> bool:
        return self.sort_key > other.sort_key


def _positive(value: Decimal | None) -> Decimal | None:
    return (
        value
        if isinstance(value, Decimal) and value.is_finite() and value > 0
        else None
    )


def _valid_iv(value: float | None) -> float | None:
    return value if value is not None and isfinite(value) and 0.001 < value <= 5.0 else None


def _abs_delta(delta: float | None, side: Side) -> float | None:
    if delta is None or not isfinite(delta):
        return None
    if side == "CALL" and 0.0 <= delta <= 1.0:
        return abs(delta)
    if side == "PUT" and -1.0 <= delta <= 0.0:
        return abs(delta)
    return None


def _spread_pct(bid: Decimal | None, ask: Decimal | None) -> Decimal | None:
    if bid is None or ask is None or bid <= 0 or ask <= 0 or bid > ask:
        return None
    return (ask - bid) / ask * D(100)


def _mid_spread_pct(bid: Decimal | None, ask: Decimal | None) -> Decimal | None:
    if bid is None or ask is None or bid <= 0 or ask <= 0 or bid > ask:
        return None
    mid = (ask + bid) / D(2)
    if mid <= 0:
        return None
    return (ask - bid) / mid * D(100)


def _is_valid_instrument_identity(
    quote: Quote,
    *,
    expected_exchange: str,
    expected_underlying: str,
) -> bool:
    """逐腿校验合约 symbol 归属标的与计价/结算币一致性。"""
    inst = quote.instrument
    if inst.side not in ("CALL", "PUT"):
        return False
    if not isinstance(inst.symbol, str) or not inst.symbol.strip():
        return False
    symbol = inst.symbol.strip().upper()
    und = expected_underlying
    if expected_exchange == "binance":
        if not symbol.startswith(f"{und}-") or symbol.startswith((f"{und}-USD-", f"{und}-USDT-")):
            return False
    elif expected_exchange == "okx":
        if not symbol.startswith((f"{und}-USD-", f"{und}-USDT-")):
            return False
    else:
        if not symbol.startswith(f"{und}-"):
            return False

    settle_ccy = inst.settle_currency.strip().upper() if isinstance(inst.settle_currency, str) else ""
    quote_ccy = inst.quote_currency.strip().upper() if isinstance(inst.quote_currency, str) else ""
    if inst.settlement_type == "linear":
        return settle_ccy in ("USDT", "USD") and quote_ccy in ("USDT", "USD")
    if inst.settlement_type == "inverse":
        return settle_ccy == und and quote_ccy in (und, "USD")
    return False


def _resolve_quote_prices(
    quote: Quote,
    *,
    spot: Decimal,
    max_spread_pct: Decimal,
) -> tuple[Decimal, Decimal, Decimal, Decimal | None, Decimal | None] | None:
    """统一校验单腿盘口与点差：反向合约以原币盘口校验并统一按 spot 折算 USD。"""
    if quote.instrument.settlement_type == "inverse":
        native_bid = _positive(quote.native_bid)
        native_ask = _positive(quote.native_ask)
        if native_bid is None or native_ask is None or native_bid > native_ask:
            return None
        spread_pct = _mid_spread_pct(native_bid, native_ask)
        if spread_pct is None or not (D(0) <= spread_pct <= max_spread_pct):
            return None
        bid_usd = _positive(native_bid * spot)
        ask_usd = _positive(native_ask * spot)
        if bid_usd is None or ask_usd is None:
            return None
        raw_bid: Decimal | None = None
        if quote.bid is not None:
            raw_bid = _positive(quote.bid)
            if raw_bid is None or abs(raw_bid - bid_usd) / bid_usd > INVERSE_USD_MAX_DEVIATION:
                return None
        raw_ask: Decimal | None = None
        if quote.ask is not None:
            raw_ask = _positive(quote.ask)
            if raw_ask is None or abs(raw_ask - ask_usd) / ask_usd > INVERSE_USD_MAX_DEVIATION:
                return None
        if raw_bid is not None and raw_ask is not None and raw_bid > raw_ask:
            return None
        return bid_usd, ask_usd, spread_pct, native_bid, native_ask

    bid_usd = _positive(quote.bid)
    ask_usd = _positive(quote.ask)
    if bid_usd is None or ask_usd is None or bid_usd > ask_usd:
        return None
    spread_pct = _spread_pct(bid_usd, ask_usd)
    if spread_pct is None or not (D(0) <= spread_pct <= max_spread_pct):
        return None
    return bid_usd, ask_usd, spread_pct, None, None


def _dedup(items: Iterable[str]) -> list[str]:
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
    """校验链快照的交易所、标的与现货指数有效性，不匹配则忽略该侧行情。"""
    if chain is None:
        return None
    label = "Binance" if expected_exchange == "binance" else "OKX"
    actual_exchange = chain.exchange.strip().lower()
    actual_underlying = chain.underlying.strip().upper()
    if actual_exchange != expected_exchange or actual_underlying != expected_underlying:
        warnings.append(
            f"{label} 快照身份不匹配（收到 {chain.exchange}/{chain.underlying}，"
            f"期望 {expected_exchange}/{expected_underlying}），已忽略该侧行情"
        )
        return None
    if _positive(chain.index_price) is None:
        warnings.append(f"{label} 快照现货指数无效，已忽略该侧行情")
        return None
    return chain


def _index_active_quotes(
    chain: ChainSnapshot,
    *,
    expected_exchange: str,
    expected_underlying: str,
    now_ms: int,
    label: str,
    warnings: list[str],
) -> dict[tuple[int, Decimal, Side], Quote]:
    """建键前校验规格与身份，按唯一键 (expiry_ms, strike, side) 索引未到期合约。"""
    indexed: dict[tuple[int, Decimal, Side], Quote] = {}
    duplicated: set[tuple[int, Decimal, Side]] = set()
    dup_samples: list[str] = []
    invalid_identity_count = 0
    invalid_identity_samples: list[str] = []
    invalid_spec_count = 0

    for quote in chain.quotes:
        inst = quote.instrument
        if isinstance(inst.expiry_ms, bool) or not isinstance(inst.expiry_ms, int):
            invalid_spec_count += 1
            continue
        if inst.expiry_ms <= now_ms:
            continue
        if _positive(inst.strike) is None or _positive(inst.unit) is None:
            invalid_spec_count += 1
            continue
        if not _is_valid_instrument_identity(
            quote,
            expected_exchange=expected_exchange,
            expected_underlying=expected_underlying,
        ):
            invalid_identity_count += 1
            if len(invalid_identity_samples) < 3 and isinstance(inst.symbol, str):
                invalid_identity_samples.append(inst.symbol)
            continue

        key = (inst.expiry_ms, inst.strike, inst.side)
        if key in duplicated:
            continue
        if key in indexed:
            duplicated.add(key)
            del indexed[key]
            if len(dup_samples) < 3:
                dup_samples.append(inst.symbol)
            continue
        indexed[key] = quote

    if invalid_spec_count:
        warnings.append(f"{label} 链存在 {invalid_spec_count} 个执行价或合约单位无效的合约，已跳过")
    if invalid_identity_count:
        sample_text = "、".join(invalid_identity_samples)
        suffix = f"（如 {sample_text}）" if sample_text else ""
        warnings.append(
            f"{label} 链存在 {invalid_identity_count} 个标的或结算币身份不匹配的合约{suffix}，已跳过"
        )
    if duplicated:
        sample_text = "、".join(dup_samples)
        warnings.append(
            f"{label} 链存在 {len(duplicated)} 个重复合约键（如 {sample_text}），"
            "已跳过以避免多对多误配"
        )
    return indexed


def _evaluate_freshness(
    *,
    binance_chain: ChainSnapshot | None,
    okx_chain: ChainSnapshot | None,
    now_ms: int,
    stale: bool,
) -> tuple[bool, str | None, int | None]:
    """双维度新鲜度硬门禁：同时校验缓存陈旧标志、双所时间差与各自相对当前时刻年龄。"""
    if binance_chain is None and okx_chain is None:
        return False, "Binance 与 OKX 期权链均不可用", None
    if binance_chain is None:
        return False, "缺少 Binance 期权链快照", None
    if okx_chain is None:
        return False, "缺少 OKX 期权链快照", None

    snapshot_gap_ms = abs(binance_chain.as_of_ms - okx_chain.as_of_ms)
    bn_age_ms = now_ms - binance_chain.as_of_ms
    okx_age_ms = now_ms - okx_chain.as_of_ms
    reasons: list[str] = []

    if stale:
        reasons.append("行情快照来自陈旧降级缓存")
    if snapshot_gap_ms > MAX_SNAPSHOT_GAP_MS:
        reasons.append(f"双所快照时间差达 {snapshot_gap_ms / 1000:.1f} 秒（上限 30 秒）")
    if bn_age_ms > MAX_SNAPSHOT_AGE_MS:
        reasons.append(f"Binance 快照已滞后 {bn_age_ms / 1000:.1f} 秒（上限 30 秒）")
    elif bn_age_ms < 0:
        reasons.append(f"Binance 快照时间戳超前当前时间 {-bn_age_ms / 1000:.1f} 秒")
    if okx_age_ms > MAX_SNAPSHOT_AGE_MS:
        reasons.append(f"OKX 快照已滞后 {okx_age_ms / 1000:.1f} 秒（上限 30 秒）")
    elif okx_age_ms < 0:
        reasons.append(f"OKX 快照时间戳超前当前时间 {-okx_age_ms / 1000:.1f} 秒")

    if reasons:
        return False, "；".join(reasons), snapshot_gap_ms
    return True, None, snapshot_gap_ms


def _calc_score(
    *,
    edge_pct_of_spot: Decimal,
    sell_spread_pct: Decimal,
    buy_spread_pct: Decimal,
    abs_coin_flow: Decimal,
    max_coin_exposure: Decimal,
) -> float:
    edge_f = float(edge_pct_of_spot)
    edge_term = max(-50.0, min(60.0, edge_f * 100.0)) if isfinite(edge_f) else 0.0
    spread_f = float(sell_spread_pct + buy_spread_pct)
    spread_penalty = min(20.0, max(0.0, spread_f * 0.5)) if isfinite(spread_f) else 20.0
    exposure_ratio = (
        float(abs_coin_flow / max_coin_exposure) if max_coin_exposure > 0 else 0.0
    )
    exposure_penalty = (
        min(15.0, max(0.0, exposure_ratio) * 15.0) if isfinite(exposure_ratio) else 15.0
    )
    raw_score = 40.0 + edge_term - spread_penalty - exposure_penalty
    if not isfinite(raw_score):
        return 0.0
    return round(max(0.0, min(100.0, raw_score)), 2)


def _candidate_sort_key(
    candidate: CrossArbCandidate,
) -> tuple[bool, Decimal, int, Decimal, Side, str]:
    return (
        not candidate.executable_flag,
        -candidate.spot_hedged_edge_usd,
        candidate.expiry_ms,
        candidate.strike,
        candidate.side,
        candidate.direction,
    )


def _push_top(
    heap: list[_CrossHeapItem],
    candidate: CrossArbCandidate,
) -> None:
    item = _CrossHeapItem(_candidate_sort_key(candidate), candidate)
    if len(heap) < TOP_LIMIT:
        heapq.heappush(heap, item)
    elif item.sort_key < heap[0].sort_key:
        heapq.heapreplace(heap, item)


def build_cross_exchange_arb(
    *,
    underlying: str,
    params: CrossArbParams,
    binance_chain: ChainSnapshot | None,
    okx_chain: ChainSnapshot | None,
    now_ms: int,
    stale: bool = False,
    extra_warnings: Iterable[str] = (),
) -> CrossArbResponse:
    """按精确 (expiry_ms, strike, side) 对齐双所期权链并扫描跨所套利机会。"""
    with localcontext() as ctx:
        ctx.prec = 128

        target_underlying = underlying.strip().upper()
        warnings: list[str] = list(extra_warnings)
        bn_chain = _validate_chain_identity(
            binance_chain,
            expected_exchange="binance",
            expected_underlying=target_underlying,
            warnings=warnings,
        )
        okx_valid = _validate_chain_identity(
            okx_chain,
            expected_exchange="okx",
            expected_underlying=target_underlying,
            warnings=warnings,
        )

        if bn_chain is not None:
            warnings.extend(bn_chain.partial_warnings)
        if okx_valid is not None:
            warnings.extend(okx_valid.partial_warnings)

        freshness_ok, freshness_reason, snapshot_gap_ms = _evaluate_freshness(
            binance_chain=bn_chain,
            okx_chain=okx_valid,
            now_ms=now_ms,
            stale=stale,
        )
        if not freshness_ok and freshness_reason:
            warnings.append(f"跨所套利新鲜度门禁未通过：{freshness_reason}")

        if bn_chain is not None and okx_valid is not None:
            as_of_ms = max(bn_chain.as_of_ms, okx_valid.as_of_ms)
        elif bn_chain is not None:
            as_of_ms = bn_chain.as_of_ms
        elif okx_valid is not None:
            as_of_ms = okx_valid.as_of_ms
        else:
            as_of_ms = now_ms

        if bn_chain is None or okx_valid is None:
            summary = CrossArbSummary(
                matched_count=0,
                positive_open_edge_count=0,
                positive_hedged_edge_count=0,
                max_spot_hedged_edge_usd=None,
                binance_as_of_ms=bn_chain.as_of_ms if bn_chain is not None else None,
                okx_as_of_ms=okx_valid.as_of_ms if okx_valid is not None else None,
                snapshot_gap_ms=snapshot_gap_ms,
                freshness_ok=False,
                freshness_reason=freshness_reason,
            )
            return CrossArbResponse(
                underlying=target_underlying,
                as_of_ms=as_of_ms,
                stale=stale,
                partial_warnings=_dedup(warnings),
                summary=summary,
                opportunities=[],
            )

        bn_map = _index_active_quotes(
            bn_chain,
            expected_exchange="binance",
            expected_underlying=target_underlying,
            now_ms=now_ms,
            label="Binance",
            warnings=warnings,
        )
        okx_map = _index_active_quotes(
            okx_valid,
            expected_exchange="okx",
            expected_underlying=target_underlying,
            now_ms=now_ms,
            label="OKX",
            warnings=warnings,
        )

        bn_fee_rate, bn_fee_cap = resolve_fee_schedule("binance")
        okx_fee_rate, okx_fee_cap = resolve_fee_schedule("okx")
        bn_spot = bn_chain.index_price
        okx_spot = okx_valid.index_price
        ref_spot = (bn_spot + okx_spot) / D(2)
        min_dte_ms = D(str(params.min_dte_days)) * D(DAY_MS)
        max_dte_ms = D(str(params.max_dte_days)) * D(DAY_MS)

        if len(bn_map) <= len(okx_map):
            matched_iter = (
                (key, bn_q, okx_map[key])
                for key, bn_q in bn_map.items()
                if key in okx_map
            )
        else:
            matched_iter = (
                (key, bn_map[key], okx_q)
                for key, okx_q in okx_map.items()
                if key in bn_map
            )

        matched_count = 0
        positive_open_edge_count = 0
        positive_hedged_edge_count = 0
        max_spot_hedged_edge_usd: Decimal | None = None
        top_heap: list[_CrossHeapItem] = []

        for key, bn_q, okx_q in matched_iter:
            expiry_ms, strike, side = key
            if params.side is not None and side != params.side:
                continue
            rem_ms = D(expiry_ms - now_ms)
            if not (min_dte_ms <= rem_ms <= max_dte_ms):
                continue
            days = rem_ms / D(DAY_MS)
            dte_days = float(days)
            if not isfinite(dte_days):
                continue
            expiry_date, expiry_type, is_major_expiry = classify_expiry(expiry_ms)
            if params.only_major_expiries and not is_major_expiry:
                continue

            bn_abs_d = _abs_delta(bn_q.delta, side)
            okx_abs_d = _abs_delta(okx_q.delta, side)
            if bn_abs_d is not None and okx_abs_d is not None:
                avg_d = (bn_abs_d + okx_abs_d) / 2.0
                abs_delta: float | None = avg_d if isfinite(avg_d) else None
            else:
                abs_delta = bn_abs_d if bn_abs_d is not None else okx_abs_d
            if abs_delta is None:
                if params.max_abs_delta < 1.0:
                    continue
            elif abs_delta > params.max_abs_delta:
                continue

            bn_prices = _resolve_quote_prices(
                bn_q,
                spot=bn_spot,
                max_spread_pct=params.max_spread_pct,
            )
            okx_prices = _resolve_quote_prices(
                okx_q,
                spot=okx_spot,
                max_spread_pct=params.max_spread_pct,
            )
            if bn_prices is None or okx_prices is None:
                continue
            bn_bid, bn_ask, bn_spread, bn_native_bid, bn_native_ask = bn_prices
            okx_bid, okx_ask, okx_spread, okx_native_bid, okx_native_ask = okx_prices

            matched_count += 1
            bn_inst = bn_q.instrument
            okx_inst = okx_q.instrument
            bn_mark_iv = _valid_iv(bn_q.mark_iv)
            okx_mark_iv = _valid_iv(okx_q.mark_iv)
            iv_diff_pts: float | None = None
            if bn_mark_iv is not None and okx_mark_iv is not None:
                raw_iv_diff = bn_mark_iv - okx_mark_iv
                if isfinite(raw_iv_diff):
                    iv_diff_pts = raw_iv_diff

            okx_is_inverse = okx_inst.settlement_type == "inverse"

            direction_specs = (
                (
                    "sell_binance_buy_okx",
                    "binance",
                    "okx",
                    bn_inst,
                    okx_inst,
                    bn_bid,
                    okx_ask,
                    bn_spread,
                    okx_spread,
                    bn_spot,
                    okx_spot,
                    bn_fee_rate,
                    bn_fee_cap,
                    okx_fee_rate,
                    okx_fee_cap,
                    bn_native_bid,
                    okx_native_ask,
                    okx_native_ask,
                ),
                (
                    "sell_okx_buy_binance",
                    "okx",
                    "binance",
                    okx_inst,
                    bn_inst,
                    okx_bid,
                    bn_ask,
                    okx_spread,
                    bn_spread,
                    okx_spot,
                    bn_spot,
                    okx_fee_rate,
                    okx_fee_cap,
                    bn_fee_rate,
                    bn_fee_cap,
                    okx_native_bid,
                    bn_native_ask,
                    okx_native_bid,
                ),
            )

            for (
                direction,
                sell_ex,
                buy_ex,
                sell_inst,
                buy_inst,
                sell_bid_usd,
                buy_ask_usd,
                sell_spread_pct,
                buy_spread_pct,
                sell_spot,
                buy_spot,
                sell_rate,
                sell_cap,
                buy_rate,
                buy_cap,
                sell_native,
                buy_native,
                okx_native_px,
            ) in direction_specs:
                sell_open_fee_usd, sell_fee_native, _, _ = calc_open_fee(
                    spot=sell_spot,
                    unit=D(1),
                    price_usd=sell_bid_usd,
                    fee_rate=sell_rate,
                    fee_cap_ratio=sell_cap,
                    settlement_type=sell_inst.settlement_type,
                    native_price=sell_native,
                )
                buy_open_fee_usd, buy_fee_native, _, _ = calc_open_fee(
                    spot=buy_spot,
                    unit=D(1),
                    price_usd=buy_ask_usd,
                    fee_rate=buy_rate,
                    fee_cap_ratio=buy_cap,
                    settlement_type=buy_inst.settlement_type,
                    native_price=buy_native,
                )

                if okx_is_inverse:
                    okx_fee_native = buy_fee_native if buy_ex == "okx" else sell_fee_native
                    if (
                        okx_native_px is None
                        or okx_fee_native is None
                        or not okx_fee_native.is_finite()
                        or okx_fee_native < 0
                    ):
                        continue
                    if okx_fee_rate > 0 and okx_fee_cap > 0 and okx_fee_native <= 0:
                        continue
                    okx_signed_coin_flow = (
                        -okx_native_px - okx_fee_native
                        if buy_ex == "okx"
                        else okx_native_px - okx_fee_native
                    )
                    if not okx_signed_coin_flow.is_finite():
                        continue
                else:
                    okx_signed_coin_flow = D(0)

                abs_coin_flow = abs(okx_signed_coin_flow)
                if abs_coin_flow > params.max_coin_exposure:
                    continue

                gross_spread_usd = sell_bid_usd - buy_ask_usd
                net_open_edge_usd = gross_spread_usd - sell_open_fee_usd - buy_open_fee_usd
                spot_1pct_coin_exposure_usd = abs_coin_flow * okx_spot * D("0.01")
                spot_fx_hedge_fee_usd = abs_coin_flow * okx_spot * params.spot_hedge_fee_rate
                spot_hedged_edge_usd = net_open_edge_usd - spot_fx_hedge_fee_usd

                if not (
                    gross_spread_usd.is_finite()
                    and net_open_edge_usd.is_finite()
                    and spot_hedged_edge_usd.is_finite()
                ):
                    continue
                if spot_hedged_edge_usd < params.min_net_edge_usd:
                    continue

                if net_open_edge_usd > 0:
                    positive_open_edge_count += 1
                if spot_hedged_edge_usd > 0:
                    positive_hedged_edge_count += 1
                if (
                    max_spot_hedged_edge_usd is None
                    or spot_hedged_edge_usd > max_spot_hedged_edge_usd
                ):
                    max_spot_hedged_edge_usd = spot_hedged_edge_usd

                edge_pct_of_spot = spot_hedged_edge_usd / ref_spot * D(100)
                est_ref_apr_pct = (
                    edge_pct_of_spot * D(365) / days if days >= MIN_APR_DTE_DAYS else None
                )

                risk_notes: list[str] = []
                if not freshness_ok and freshness_reason:
                    risk_notes.append(f"行情新鲜度未通过，仅观察不可执行：{freshness_reason}")
                if abs_delta is None:
                    risk_notes.append(
                        "双所 Delta 均缺失或无效，未校验 |Delta| 门禁（当前上限 max_abs_delta=1.0）"
                    )
                if okx_signed_coin_flow < 0:
                    risk_notes.append(
                        f"买 OKX 净支出 {abs_coin_flow:.4f} {target_underlying}/币名义（含币本位开仓费），"
                        "需即刻买入现货锁汇，未锁汇时承受标的上涨敞口"
                    )
                elif okx_signed_coin_flow > 0:
                    risk_notes.append(
                        f"卖 OKX 净收取 {abs_coin_flow:.4f} {target_underlying}/币名义（已扣币本位开仓费），"
                        "需即刻卖出现货锁汇，未锁汇时承受标的下跌敞口"
                    )
                if okx_is_inverse and abs_coin_flow > 0:
                    risk_notes.append(
                        "锁汇净边际按同刻指数价加单边费率估算，未计现货实际买卖盘点差"
                        "（买币吃 ask / 卖币吃 bid），微利机会锁汇后可能转负"
                    )
                risk_notes.append(
                    "Binance 30 分钟 TWAP USDT 交割与 OKX 币本位指数存在结算指数价差"
                    "与行权临界针风险"
                )
                risk_notes.append(
                    "跨所独立保证金不互抵，卖腿需单独满足开仓资格并防范双边追加保证金"
                )

                score = _calc_score(
                    edge_pct_of_spot=edge_pct_of_spot,
                    sell_spread_pct=sell_spread_pct,
                    buy_spread_pct=buy_spread_pct,
                    abs_coin_flow=abs_coin_flow,
                    max_coin_exposure=params.max_coin_exposure,
                )

                candidate = CrossArbCandidate(
                    expiry_date=expiry_date,
                    expiry_ms=expiry_ms,
                    expiry_type=expiry_type,
                    is_major_expiry=is_major_expiry,
                    dte_days=dte_days,
                    strike=strike,
                    side=side,
                    direction=direction,
                    sell_exchange=sell_ex,
                    buy_exchange=buy_ex,
                    sell_symbol=sell_inst.symbol,
                    buy_symbol=buy_inst.symbol,
                    sell_unit=sell_inst.unit,
                    buy_unit=buy_inst.unit,
                    sell_bid_usd=sell_bid_usd,
                    buy_ask_usd=buy_ask_usd,
                    okx_native_price=okx_native_px if okx_is_inverse else None,
                    okx_quote_currency=okx_inst.quote_currency,
                    sell_open_fee_usd=sell_open_fee_usd,
                    buy_open_fee_usd=buy_open_fee_usd,
                    gross_spread_usd=gross_spread_usd,
                    net_open_edge_usd=net_open_edge_usd,
                    okx_signed_coin_flow=okx_signed_coin_flow,
                    spot_1pct_coin_exposure_usd=spot_1pct_coin_exposure_usd,
                    spot_fx_hedge_fee_usd=spot_fx_hedge_fee_usd,
                    spot_hedged_edge_usd=spot_hedged_edge_usd,
                    edge_pct_of_spot=edge_pct_of_spot,
                    est_ref_apr_pct=est_ref_apr_pct,
                    sell_spread_pct=sell_spread_pct,
                    buy_spread_pct=buy_spread_pct,
                    bn_mark_iv=bn_mark_iv,
                    okx_mark_iv=okx_mark_iv,
                    iv_diff_pts=iv_diff_pts,
                    abs_delta=abs_delta,
                    score=score,
                    executable_flag=freshness_ok,
                    risk_notes=risk_notes,
                )
                _push_top(top_heap, candidate)

        opportunities = [
            item.candidate
            for item in sorted(top_heap, key=lambda item: item.sort_key)
        ]
        summary = CrossArbSummary(
            matched_count=matched_count,
            positive_open_edge_count=positive_open_edge_count,
            positive_hedged_edge_count=positive_hedged_edge_count,
            max_spot_hedged_edge_usd=max_spot_hedged_edge_usd,
            binance_as_of_ms=bn_chain.as_of_ms,
            okx_as_of_ms=okx_valid.as_of_ms,
            snapshot_gap_ms=snapshot_gap_ms,
            freshness_ok=freshness_ok,
            freshness_reason=freshness_reason,
        )
        return CrossArbResponse(
            underlying=target_underlying,
            as_of_ms=as_of_ms,
            stale=stale,
            partial_warnings=_dedup(warnings),
            summary=summary,
            opportunities=opportunities,
        )
